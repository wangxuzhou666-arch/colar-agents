#!/usr/bin/env python3
"""把本机全量门的结论发成 GitHub 提交状态 `local-full-gate`：门在本机跑，GitHub 的必过检查认这个标记。
纯标准库 + gh，Python 3.9+。

门结果契约（全量门命令写出的 JSON，路径见 pr-loop.json 的 full_gate.results）
  {"sha": "<被测提交的 40 位 sha，门开跑时自己记 git rev-parse HEAD>",
   "dirty": false,          # 门开跑时有没有未提交的改动（git status --porcelain --untracked-files=no 非空即 true）
   "exit_code": 1,          # 全量门整体的退出码
   "gates": [{"name": "tests", "ok": false, "failed": ["api/tests/test_a.py::test_b"], "detail": "可选，一句话"},
             {"name": "lint", "ok": true}]}
  每道门一行；failed 可选，给了才能逐条对照已知红名单的 items（行格式与判定都在 known_red.py）。

发什么：只认「完整跑完、干净工作区、被测的就是这个提交」
  不发（退出码 3）：结果文件读不到、不是 JSON 对象、sha 不是 --sha、dirty 不是 false。门没跑完、跑在脏树或别的提交上，
    这个结论不属于这个提交；同一提交上若留着更早的标记，它不变。
  发 success：上面都成立，且下面一条都没有。
  发 failure（证不了绿就发 failure）：
    · 必过门（pr-loop.json 的 required_gates）缺行：那道门可能根本没跑，只看已有的行会漏掉它；
    · exit_code 不是 0，门行里却一条红都没有：全量门自己判了红，行里看不出是哪道；
    · 有新红（相对已知红名单）；
    · exit_code 缺失或不是整数、门行格式不对、已知红名单读不懂。
  已知红不拦：exit_code 非 0 但每条红都被未过期的条目罩住，照发 success，描述里写已知红几条。

已知局限
  任何有仓库写权限的令牌都能直接发这个标记：它防的是「忘了跑」，防不住「故意不跑」。
  「只跑了子集」本脚本认不出（结果里没有这个信号）：必过门列全、门命令不接受缩小范围的参数，才算堵上。

输入：--sha <40 位 sha>、--results（缺省取配置里的路径，相对仓根）、仓根的 pr-loop.json（--repo / --config）、已知红名单。
  仓名从 origin 远端 URL 的原值解析（git config remote.origin.url，只认 github.com），不联网。
输出：stdout 一个 JSON 对象（state、description、sha、repo、posted、reasons、verdict）。--dry-run 只打印将要发的内容，不调 gh。
退出码：0 已发出（--dry-run：已打印）· 1 该发却没发出去（没装 gh、没登录、断网、提交还没推到远端、origin 不在 github.com）
  · 2 用法错、配置不合法、不在 git 仓库里 · 3 结果不属于这个提交的完整干净运行，按上面「不发」处理。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import known_red  # noqa: E402  同目录模块：门行格式与判红只有这一份
import pr_loop_config  # noqa: E402

CONTEXT = "local-full-gate"
DESCRIPTION_MAX = 140   # GitHub 拒收过长的 description（回 422）
GH_TIMEOUT_SEC = 60     # gh 卡在半开连接上时，不能让调用方一直等
_SHA = re.compile(r"^[0-9a-f]{40}$")
_GITHUB_REMOTE = re.compile(
    r"^(?:https://(?:[^@/]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$")


class NotThisRun(Exception):
    """门结果证明不了是这个提交的完整干净运行：不发标记。"""


@dataclass(frozen=True)
class Decision:
    state: str | None                     # success / failure；None = 不发
    description: str
    reasons: tuple[str, ...]
    verdict: known_red.Verdict | None


def repo_slug(remote_url: str | None) -> str | None:
    """github.com 远端 → owner/repo；不是 github.com（或没有 origin）→ None。URL 里可能带令牌，只取仓名不回显。"""
    match = _GITHUB_REMOTE.match((remote_url or "").strip())
    return f"{match.group(1)}/{match.group(2)}" if match else None


def origin_url(top: Path) -> str | None:
    """读原值而不是 git remote get-url：后者会展开 insteadOf，镜像 / 本地替身会让仓名认不出。"""
    completed = subprocess.run(["git", "-C", str(top), "config", "--get", "remote.origin.url"],
                               capture_output=True, text=True)
    return completed.stdout.strip() if completed.returncode == 0 else None


def run_record(path: Path, sha: str) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise NotThisRun(f"读不到门结果 {path}（{exc.strerror or exc}）：门多半没跑完") from exc
    except ValueError as exc:
        raise NotThisRun(f"门结果 {path} 不是合法 JSON：{exc}") from exc
    if not isinstance(raw, dict):
        raise NotThisRun(f"门结果 {path} 的顶层不是 JSON 对象")
    if raw.get("sha") != sha:
        raise NotThisRun(f"门结果记的 sha={raw.get('sha')!r}，不是被测提交 {sha}")
    if raw.get("dirty") is not False:
        raise NotThisRun(f"门结果记的 dirty={raw.get('dirty')!r}，不是在干净工作区上跑的")
    return raw


def rows_and_entries(record: dict, config: pr_loop_config.Config, top: Path,
                     today: date) -> tuple[list[known_red.GateRow], list[known_red.Entry]]:
    return (known_red.parse_gate_rows(record.get("gates")),
            known_red.load_known(top / config.known_red_path, config.known_red_max_days, today))


def doubts(record: dict, config: pr_loop_config.Config, top: Path,
           today: date) -> tuple[list[str], known_red.Verdict | None]:
    """证不了绿的原因（空 = 证得了）与判红结果；门行或名单读不懂时没有判红结果。"""
    exit_code = record.get("exit_code")
    reasons = [] if type(exit_code) is int else [f"exit_code 缺失或不是整数：{exit_code!r}"]
    try:
        rows, entries = rows_and_entries(record, config, top, today)
    except known_red.KnownRedError as exc:
        return [*reasons, f"判不了红：{exc}"], None
    verdict = known_red.judge(rows, entries, today)
    present = {row.name for row in rows}
    missing = [gate for gate in config.required_gates if gate not in present]
    if missing:
        reasons.append(f"缺必过门行 {'、'.join(missing)}")
    if exit_code != 0 and all(row.ok for row in rows):
        reasons.append(f"exit_code={exit_code} 但门行里一条红都没有")
    if verdict.new_reds:
        reasons.append(f"新红 {len(verdict.new_reds)}：{'、'.join(verdict.new_reds)}")
    return reasons, verdict


def describe(reasons: list[str], verdict: known_red.Verdict | None) -> str:
    parts = list(reasons) or ["无新红"]
    if verdict is not None:
        counts = (("已知红", verdict.known_reds), ("已过期", verdict.expired), ("名单该瘦身", verdict.stale))
        parts += [f"{label} {len(keys)}" for label, keys in counts if keys]
    return " · ".join(parts)[:DESCRIPTION_MAX]


def decide(results: Path, sha: str, config: pr_loop_config.Config, top: Path, today: date) -> Decision:
    try:
        record = run_record(results, sha)
    except NotThisRun as exc:
        return Decision(None, str(exc), (str(exc),), None)
    reasons, verdict = doubts(record, config, top, today)
    state = "failure" if reasons else "success"
    return Decision(state, describe(reasons, verdict), tuple(reasons), verdict)


def post_status(slug: str, sha: str, state: str, description: str) -> str | None:
    """发不出去返回原因，发成功返回 None。"""
    command = ["gh", "api", "--method", "POST", f"repos/{slug}/statuses/{sha}",
               "-f", f"state={state}", "-f", f"context={CONTEXT}", "-f", f"description={description}"]
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=GH_TIMEOUT_SEC,
                                   stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        return "找不到 gh 命令"
    except subprocess.TimeoutExpired:
        return f"gh {GH_TIMEOUT_SEC}s 内没返回（断网或 GitHub 无响应）"
    first = next((line.strip() for line in completed.stderr.splitlines() if line.strip()), "无输出")
    hint = "；提交多半还没推到远端，推送后重跑全量门" if "HTTP 422" in completed.stderr else ""
    return None if completed.returncode == 0 else f"gh 退出码 {completed.returncode}（{first}）{hint}"


def toplevel(start: Path) -> Path | None:
    completed = subprocess.run(["git", "-C", str(start), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return Path(completed.stdout.strip()) if completed.returncode == 0 else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把本机全量门的结论发成 GitHub 提交状态 local-full-gate。")
    parser.add_argument("--sha", required=True, help="被测提交的完整 40 位 sha")
    parser.add_argument("--results", type=Path, help="门结果 JSON；缺省取 pr-loop.json 的 full_gate.results（相对仓根）")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="仓里的任意路径，缺省当前目录")
    parser.add_argument("--config", type=Path, help="缺省：仓根的 pr-loop.json")
    parser.add_argument("--today", type=date.fromisoformat, default=date.today(), help="判已知红到期用的日期")
    parser.add_argument("--dry-run", action="store_true", help="只打印将要发的内容，不调 gh")
    args = parser.parse_args(argv)
    if not _SHA.match(args.sha):
        parser.error("--sha 要是完整的 40 位小写 sha：标记只认那一个提交")
    top = toplevel(args.repo)
    if top is None:
        print(f"gate_status：{args.repo} 不在 git 仓库里", file=sys.stderr)
        return 2
    try:
        config = pr_loop_config.load(args.config or top / pr_loop_config.CONFIG_NAME)
    except pr_loop_config.ConfigError as exc:
        print(f"gate_status：{exc}", file=sys.stderr)
        return 2
    decision = decide(args.results or top / config.full_gate_results, args.sha, config, top, args.today)
    slug = repo_slug(origin_url(top))
    report = {"state": decision.state, "context": CONTEXT, "description": decision.description, "sha": args.sha,
              "repo": slug, "reasons": list(decision.reasons),
              "verdict": decision.verdict.as_dict() if decision.verdict else None}
    if decision.state is None:
        print(json.dumps({**report, "posted": False}, ensure_ascii=False))
        print(f"gate_status：不发 {CONTEXT}：{decision.description}", file=sys.stderr)
        return 3
    elif args.dry_run:
        print(json.dumps({**report, "posted": False, "dry_run": True}, ensure_ascii=False))
        return 0
    else:
        error = "origin 远端缺失或不在 github.com 上" if slug is None else post_status(
            slug, args.sha, decision.state, decision.description)
        print(json.dumps({**report, "posted": error is None, "error": error}, ensure_ascii=False))
        return 0 if error is None else 1


if __name__ == "__main__":
    sys.exit(main())
