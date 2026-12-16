#!/usr/bin/env python3
"""Claude Code 调用 Codex 的薄封装：ask / write / review / resume 四个模式。

官方 `codex mcp-server` 已于 2026-09-05 被上游删除（openai/codex PR #42993），所以直接调 CLI。
prompt 一律从 stdin 读（heredoc），绕开 shell 引号。用法与坑见同目录 SKILL.md。
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

READ_ONLY = "read-only"
WORKSPACE_WRITE = "workspace-write"
STDERR_TAIL_LINES = 20
CODEX_HOME = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))


@dataclass
class RunReport:
    thread_id: str = ""
    errors: list[str] = field(default_factory=list)
    usage: dict | None = None


def find_codex_bin() -> str:
    # 独立安装（brew / npm）优先；否则用 ChatGPT.app 内置版。内置版路径随 App 更新会变，
    # App 自己把当前路径写在 config.toml 的 CODEX_CLI_PATH 里，从那读，不写死。
    on_path = shutil.which("codex")
    if on_path:
        return on_path
    config = tomllib.loads((CODEX_HOME / "config.toml").read_text())
    for server in config.get("mcp_servers", {}).values():
        bundled_path = server.get("env", {}).get("CODEX_CLI_PATH")
        if bundled_path and os.access(bundled_path, os.X_OK):
            return bundled_path
    sys.exit("找不到 codex：PATH 上没有，config.toml 里也没有可执行的 CODEX_CLI_PATH。"
             "可装独立版：brew install --cask codex")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Claude Code 调用 Codex，prompt 从 stdin 读")
    modes = parser.add_subparsers(dest="mode", required=True)
    ask = modes.add_parser("ask", help="只读：问答 / 第二意见")
    write = modes.add_parser("write", help="可写：委派改代码，必须在 git 仓内")
    review = modes.add_parser("review", help="只读：审 diff；target 与 stdin 自定义要求二选一")
    resume = modes.add_parser("resume", help="按 thread_id 续聊，默认只读")
    resume.add_argument("thread_id")
    resume.add_argument("--write", action="store_true", help="以 workspace-write 续聊")
    target = review.add_mutually_exclusive_group()
    target.add_argument("--uncommitted", action="store_true", help="staged + unstaged + untracked")
    target.add_argument("--base", help="相对某分支的改动")
    target.add_argument("--commit", help="某个 commit 引入的改动")
    for sub in (ask, write, review, resume):
        sub.add_argument("-C", dest="workdir", required=True, help="工作目录，绝对路径")
        sub.add_argument("-m", dest="model", help="覆盖 config.toml 里的默认模型")
    args = parser.parse_args()
    if not Path(args.workdir).is_absolute():
        parser.error("-C 必须是绝对路径：Bash 的 cwd 不可靠")
    if not Path(args.workdir).is_dir():
        parser.error(f"-C 目录不存在：{args.workdir}")
    return args


def review_target(args: argparse.Namespace) -> list[str]:
    if args.uncommitted:
        return ["--uncommitted"]
    elif args.base:
        return ["--base", args.base]
    elif args.commit:
        return ["--commit", args.commit]
    else:
        return []  # 不给 target：审什么由 stdin 的自定义审查要求决定


def build_command(
    args: argparse.Namespace, codex_bin: str, last_message_path: Path, has_prompt: bool
) -> tuple[list[str], str]:
    # exec resume / exec review 不认 -s 和 -C：沙箱用 -c sandbox_mode 覆盖，目录靠子进程 cwd
    if args.mode == "ask":
        sandbox = READ_ONLY
        command = [codex_bin, "exec", "-s", sandbox, "--skip-git-repo-check", "-C", args.workdir]
    elif args.mode == "write":
        # 故意不加 --skip-git-repo-check：可写只在 git 仓里跑，改坏了能回滚
        sandbox = WORKSPACE_WRITE
        command = [codex_bin, "exec", "-s", sandbox, "-C", args.workdir]
    elif args.mode == "review":
        sandbox = READ_ONLY
        command = [codex_bin, "exec", "review", "-c", f'sandbox_mode="{sandbox}"', *review_target(args)]
    else:
        sandbox = WORKSPACE_WRITE if args.write else READ_ONLY
        command = [codex_bin, "exec", "resume", args.thread_id, "-c", f'sandbox_mode="{sandbox}"']
        if not args.write:
            command.append("--skip-git-repo-check")
    command += ["--json", "-o", str(last_message_path)]
    if args.model:
        command += ["-m", args.model]
    if has_prompt:
        command.append("-")
    return command, sandbox


def summarize_events(events_path: Path) -> RunReport:
    report = RunReport()
    for line in events_path.read_text().splitlines():
        event = json.loads(line)
        kind = event["type"]
        if kind == "thread.started":
            report.thread_id = event["thread_id"]
        elif kind == "item.completed" and event["item"]["type"] == "error":
            report.errors.append(event["item"]["message"])
        elif kind == "turn.completed":
            report.usage = event["usage"]
        elif kind == "turn.failed":
            report.errors.append(event["error"]["message"])
        elif kind == "error":
            report.errors.append(event["message"])
        else:
            # 命令类 item 故意不统计：2026-11-03 实测 JSONL 会漏报命令（Codex 在一个脚本式 exec
            # 里连跑多条时只上报一条，失败的 touch 被漏掉），据此统计会报出假的「失败 0 条」
            pass
    return report


def print_report(report: RunReport, workdir: str) -> None:
    if report.thread_id:
        print(f"[codex] thread_id {report.thread_id}  续聊：resume {report.thread_id} -C {workdir}")
        rollouts = sorted(CODEX_HOME.glob(f"sessions/*/*/*/rollout-*-{report.thread_id}.jsonl"))
        if rollouts:
            print(f"[codex] 完整记录（核实它实际跑了什么以此为准）{rollouts[0]}")
        else:
            print(f"[codex] 没在 {CODEX_HOME}/sessions 找到 rollout，无法核实执行过程")
    for message in report.errors:
        print(f"[codex] 错误：{message}")
    # review 模式实测 usage 全报 0，不打印，免得误读成没花额度
    if report.usage and report.usage["input_tokens"]:
        print(f'[codex] tokens：输入 {report.usage["input_tokens"]}'
              f'（缓存命中 {report.usage["cached_input_tokens"]}）· 输出 {report.usage["output_tokens"]}')


def print_reply(last_message_path: Path) -> None:
    print("===== Codex 回复 =====")
    if last_message_path.exists():
        print(last_message_path.read_text().strip())
    else:
        print("（没有最终回复：原因见上方的错误 / stderr）")


def main() -> int:
    args = parse_args()
    # stdin 是终端时不读，免得卡住等输入
    prompt = "" if sys.stdin.isatty() else sys.stdin.read().strip()
    # codex 实测：review 的 --uncommitted / --base / --commit 与自定义要求互斥（clap 直接报错）
    if args.mode == "review" and bool(review_target(args)) == bool(prompt):
        sys.exit("review 二选一：用 --uncommitted / --base / --commit 指定审什么，或者只用 stdin 写审查要求")
    if args.mode != "review" and not prompt:
        sys.exit("prompt 为空：用 heredoc 从 stdin 传入（<<'EOF' … EOF）")
    run_dir = Path(tempfile.mkdtemp(prefix="codex-run-"))
    events_path = run_dir / "events.jsonl"
    stderr_path = run_dir / "stderr.log"
    last_message_path = run_dir / "last_message.md"
    command, sandbox = build_command(args, find_codex_bin(), last_message_path, has_prompt=bool(prompt))
    print(f"[codex] 模式 {args.mode} · 沙箱 {sandbox} · 目录 {args.workdir}")
    print(f"[codex] 过程日志 {events_path}", flush=True)
    with events_path.open("w") as events_file, stderr_path.open("w") as stderr_file:
        # 显式喂 stdin（空串也喂）：codex 在 stdin 非终端时会追加读 stdin，继承过去可能读到别的东西或卡住
        finished = subprocess.run(
            command, input=prompt, text=True, cwd=args.workdir,
            stdout=events_file, stderr=stderr_file, check=False,
        )
    print_report(summarize_events(events_path), args.workdir)
    # 失败信息也走 stdout：调用方读的是合并输出，走 stderr 会因缓冲差异乱序
    if finished.returncode != 0:
        stderr_tail = stderr_path.read_text().splitlines()[-STDERR_TAIL_LINES:]
        print(f"[codex] 退出码 {finished.returncode}，stderr 末尾：", *stderr_tail, sep="\n")
    print_reply(last_message_path)
    return finished.returncode


if __name__ == "__main__":
    sys.exit(main())
