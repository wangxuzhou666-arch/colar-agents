#!/usr/bin/env python3
"""已知红名单：格式校验 + 判定。全量门、提交前快查、状态标记共用这一份判定，纯标准库，Python 3.9+。

用途
  存量的红（修不完、又不该挡住所有合并的）登记在名单里，每条带到期日。门只拦「新红」：不在名单里的红，
  和名单里已过期条目罩着的红。名单只能随修复变短；过期没还，就重新拦。

名单格式（JSON，路径见 pr-loop.json 的 known_red.path；文件不存在等于空名单）
  {"version": 1,
   "entries": [
     {"gate": "lint", "reason": "为什么红、谁在修", "renewed": "2026-12-01", "until": "2026-12-31"},
     {"gate": "tests", "reason": "…", "renewed": "2026-12-10", "until": "2027-01-09",
      "items": [{"id": "api/tests/test_a.py::test_b", "owner": "后端组"}]}
   ]}
  gate     门名，对应门结果里的 name。同一道门只许一条。
  reason   必填：为什么红、谁认领。
  renewed  登记或最近一次续期的日期（YYYY-MM-DD），不能晚于今天。
  until    到期日（含当天）。until - renewed 不得超过上限（pr-loop.json 的 known_red.max_days，默认 30 天）：
           续期 = 同时改 renewed 和 until，每次最多再给一个上限。
  items    可选，逐条认领：门里具体哪几条失败已知（id 与门结果 failed 里的写法逐字一致）、谁认领（owner）。
           有 items 的条目只罩住这几条；门红了却没给逐条失败清单时判不了，算新红。

门结果行（契约见 gate_status.py 头注）：{"name": 门名, "ok": true/false, "failed": [可选，失败条目 id], "detail": 可选}。
  ok 为 false 而 failed 缺失或为空，表示门没给逐条清单，按整道门红判。ok 为 true 时不许带 failed。

判定（judge）
  新红    红了，且没有未过期的条目罩住（只被已过期条目罩住的红也算新红）。
  已知红  红了，被未过期的条目罩住。
  已过期  今天晚于 until 的条目（不管门红不红）：续期或修掉。
  该瘦身  有明确通过证据的条目：门这一行是绿的；逐条认领时，门红了但这条不在失败清单里。没跑、没出现不算通过。
  放行只看「没有新红」。红的写法：整道门 `<门名>`，逐条 `<门名>::<id>`。

用法（命令行，提交前快查用；全量门的标记走 gate_status.py，判定是同一个 judge）
  python3 scripts/pr-loop/known_red.py --results <门结果.json> [--repo .] [--config pr-loop.json] [--today YYYY-MM-DD]
输出：stdout 一个 JSON 对象（ok、new_reds、known_reds、expired、stale）。
退出码：0 没有新红 · 1 有新红 · 2 输入读不懂（名单 / 门结果 / 配置）——调用方当「门没跑成」，不能当放行。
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
import pr_loop_config  # noqa: E402  同目录模块

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ENTRY_KEYS = frozenset({"gate", "reason", "renewed", "until", "items"})
ROW_KEYS = frozenset({"name", "ok", "failed", "detail"})


class KnownRedError(ValueError):
    """名单或门结果读不懂：调用方必须当「门没跑成」处理，不能当「没有新红」。"""


@dataclass(frozen=True)
class GateRow:
    name: str
    ok: bool
    failed: tuple[str, ...] | None   # None = 门没给逐条失败清单（或门是绿的）


@dataclass(frozen=True)
class Entry:
    gate: str
    reason: str
    renewed: date
    until: date
    items: dict[str, str] | None     # 逐条认领：id → owner；None = 罩住整道门


@dataclass(frozen=True)
class Verdict:
    new_reds: tuple[str, ...]
    known_reds: tuple[str, ...]
    expired: tuple[str, ...]
    stale: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.new_reds

    def as_dict(self) -> dict:
        return {"ok": self.ok, "new_reds": list(self.new_reds), "known_reds": list(self.known_reds),
                "expired": list(self.expired), "stale": list(self.stale)}


def parse_gate_rows(rows: object) -> list[GateRow]:
    if not isinstance(rows, list):
        raise KnownRedError("门结果的 gates 必须是数组")
    parsed = [parse_gate_row(row) for row in rows]
    names = [row.name for row in parsed]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise KnownRedError(f"门结果里同一道门出现了不止一行：{duplicates}")
    return parsed


def parse_gate_row(row: object) -> GateRow:
    if not isinstance(row, dict) or set(row) - ROW_KEYS:
        raise KnownRedError(f"门结果行要是只含 {sorted(ROW_KEYS)} 的对象：{row!r}")
    name, ok, failed = row.get("name"), row.get("ok"), row.get("failed")
    if not isinstance(name, str) or not name.strip() or not isinstance(ok, bool):
        raise KnownRedError(f"门结果行的 name 要是非空字符串、ok 要是 true/false：{row!r}")
    if failed is not None and (not isinstance(failed, list) or not all(isinstance(item, str) and item for item in failed)):
        raise KnownRedError(f"门 {name} 的 failed 要是非空字符串数组：{failed!r}")
    if ok and failed:
        raise KnownRedError(f"门 {name} 标了 ok 却列了失败条目")
    return GateRow(name, ok, tuple(failed) if failed else None)


def parse_date(value: object, field: str) -> date:
    if not isinstance(value, str) or not _DATE.match(value):
        raise KnownRedError(f"{field} 要是 YYYY-MM-DD：{value!r}")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise KnownRedError(f"{field} 不是真实日期：{value!r}") from exc


def parse_items(items: object, gate: str) -> dict[str, str]:
    if not isinstance(items, list) or not items:
        raise KnownRedError(f"{gate}.items 要是非空数组；整道门都已知就别写 items")
    claimed: dict[str, str] = {}
    for item in items:
        if not isinstance(item, dict) or set(item) != {"id", "owner"}:
            raise KnownRedError(f"{gate}.items 的每一条要是 {{\"id\", \"owner\"}}：{item!r}")
        if not all(isinstance(item[key], str) and item[key].strip() for key in ("id", "owner")):
            raise KnownRedError(f"{gate}.items 的 id 和 owner 都要是非空字符串：{item!r}")
        if item["id"] in claimed:
            raise KnownRedError(f"{gate}.items 里 {item['id']} 登记了两次")
        claimed[item["id"]] = item["owner"]
    return claimed


def parse_entry(raw: object, max_days: int, today: date) -> Entry:
    if not isinstance(raw, dict) or set(raw) - ENTRY_KEYS:
        raise KnownRedError(f"名单条目要是只含 {sorted(ENTRY_KEYS)} 的对象：{raw!r}")
    gate, reason = raw.get("gate"), raw.get("reason")
    if not isinstance(gate, str) or not gate.strip():
        raise KnownRedError(f"名单条目缺门名 gate：{raw!r}")
    if not isinstance(reason, str) or not reason.strip():
        raise KnownRedError(f"{gate}：缺 reason（为什么红、谁认领）")
    renewed = parse_date(raw.get("renewed"), f"{gate}.renewed")
    until = parse_date(raw.get("until"), f"{gate}.until")
    if renewed > today:
        raise KnownRedError(f"{gate}：renewed={renewed} 晚于今天 {today}，不能预支续期")
    if until < renewed:
        raise KnownRedError(f"{gate}：until={until} 早于 renewed={renewed}")
    if (until - renewed).days > max_days:
        raise KnownRedError(f"{gate}：until 距 renewed {(until - renewed).days} 天，超过上限 {max_days} 天")
    items = parse_items(raw["items"], gate) if "items" in raw else None
    return Entry(gate, reason, renewed, until, items)


def parse_known(raw: object, max_days: int, today: date) -> list[Entry]:
    if not isinstance(raw, dict) or raw.get("version") != 1 or not isinstance(raw.get("entries"), list):
        raise KnownRedError('名单要是 {"version": 1, "entries": [...]}')
    entries = [parse_entry(item, max_days, today) for item in raw["entries"]]
    gates = [entry.gate for entry in entries]
    duplicates = sorted({gate for gate in gates if gates.count(gate) > 1})
    if duplicates:
        raise KnownRedError(f"同一道门登记了不止一条：{duplicates}")
    return entries


def load_known(path: Path, max_days: int, today: date) -> list[Entry]:
    """文件不存在 = 空名单：所有红都是新红，只会更严。"""
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise KnownRedError(f"读不了已知红名单 {path}：{exc}") from exc
    return parse_known(raw, max_days, today)


def red_keys(row: GateRow) -> list[str]:
    if row.failed is None:
        return [row.name]
    else:
        return [f"{row.name}::{item}" for item in row.failed]


def is_covered(key: str, live: dict[str, Entry]) -> bool:
    gate, _, item = key.partition("::")
    entry = live.get(gate)
    if entry is None:
        return False
    elif entry.items is None:
        return True
    else:
        # 整道门红（没有逐条清单）时 item 为空串，逐条认领的条目罩不住它
        return item in entry.items


def stale_keys(row: GateRow, entry: Entry | None) -> list[str]:
    if entry is None:
        return []
    elif row.ok:
        return [entry.gate]
    elif entry.items is None or row.failed is None:
        return []
    else:
        return [f"{entry.gate}::{item}" for item in sorted(entry.items) if item not in row.failed]


def judge(rows: list[GateRow], entries: list[Entry], today: date) -> Verdict:
    by_gate = {entry.gate: entry for entry in entries}
    live = {gate: entry for gate, entry in by_gate.items() if today <= entry.until}
    reds = [key for row in rows if not row.ok for key in red_keys(row)]
    return Verdict(
        new_reds=tuple(key for key in reds if not is_covered(key, live)),
        known_reds=tuple(key for key in reds if is_covered(key, live)),
        expired=tuple(sorted(entry.gate for entry in entries if today > entry.until)),
        stale=tuple(sorted(key for row in rows for key in stale_keys(row, by_gate.get(row.name)))),
    )


def toplevel(start: Path) -> Path:
    completed = subprocess.run(["git", "-C", str(start), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if completed.returncode != 0:
        raise KnownRedError(f"{start} 不在 git 仓库里：{completed.stderr.strip()}")
    return Path(completed.stdout.strip())


def verdict_for(args: argparse.Namespace) -> Verdict:
    top = toplevel(args.repo)
    config = pr_loop_config.load(args.config or top / pr_loop_config.CONFIG_NAME)
    try:
        results = json.loads(args.results.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise KnownRedError(f"读不了门结果 {args.results}：{exc}") from exc
    rows = parse_gate_rows(results.get("gates") if isinstance(results, dict) else None)
    entries = load_known(top / config.known_red_path, config.known_red_max_days, args.today)
    return judge(rows, entries, args.today)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="对照已知红名单判门结果：只拦新红。")
    parser.add_argument("--results", required=True, type=Path, help="门结果 JSON（格式见 gate_status.py 头注）")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="仓里的任意路径，缺省当前目录")
    parser.add_argument("--config", type=Path, help="缺省：仓根的 pr-loop.json")
    parser.add_argument("--today", type=date.fromisoformat, default=date.today(), help="判到期用的日期，缺省今天")
    args = parser.parse_args(argv)
    try:
        verdict = verdict_for(args)
    except (KnownRedError, pr_loop_config.ConfigError) as exc:
        print(f"known_red：{exc}", file=sys.stderr)
        return 2
    print(json.dumps(verdict.as_dict(), ensure_ascii=False))
    return 0 if verdict.ok else 1


if __name__ == "__main__":
    sys.exit(main())
