#!/usr/bin/env python3
"""mem_kill_notice 的判定器（由同名 .sh 调用；规则、归属、去重口径见 .sh 头部注释）。

用法：mem_kill_notice.py <看门狗状态目录> <收件人> <hook 事件名>
stdout：有没报过的击杀 → 一行 hook JSON；否则什么都不输出。退出码恒为 0。
MEM_KILL_NOTICE_FAKE_CLAUDE="<pid> <启动时间>"：测试注入，代替「顺着父进程链找自己的 claude」。
"""
import datetime
import fcntl
import json
import os
import sys
import time
import traceback
from pathlib import Path

# 追加在末尾而不是插到最前：scripts/ 里的文件名不许盖住标准库
sys.path.append(str(Path(__file__).resolve().parents[1]))
import mem_watchdog  # noqa: E402 — 要先补 sys.path；-I 模式下连脚本自己的目录都不在里面

# 没有游标 = 这个收件人的第一次 Bash 调用（或看门狗刚装上），只有调用期间的击杀才可能与它有关；前台 Bash 最长跑 10 分钟
FIRST_CALL_WINDOW_SEC = 600
# bash 3.2 的 -nt 只比到整秒：游标时间往回拨 2 秒，同一秒里再来的击杀才不会被快路径漏掉（代价是接下来 2 秒内多起一次 Python）
CURSOR_BACKDATE_SEC = 2
MAX_LISTED = 5


def own_claude():
    fake = os.environ.get("MEM_KILL_NOTICE_FAKE_CLAUDE")
    if fake:
        return tuple(int(field) for field in fake.split())
    claude = mem_watchdog.nearest_claude(os.getpid())
    return claude.identity if claude else None


def take_unseen(kills_path, cursor_path):
    """返回（以前看过的那部分原文，没看过的击杀），并把游标推到末尾。整段持锁：同一个 agent 并行的几条 Bash 会同时跑到这里。"""
    cursor_path.parent.mkdir(exist_ok=True)
    read_at = time.time()
    with open(cursor_path, "a+", encoding="utf-8") as cursor:
        fcntl.flock(cursor, fcntl.LOCK_EX)
        cursor.seek(0)
        seen_bytes = cursor.read()
        raw = kills_path.read_bytes()
        complete = raw[:raw.rfind(b"\n") + 1]
        offset = int(seen_bytes or 0)
        cursor.truncate(0)
        cursor.write(str(len(complete)))
    os.utime(cursor_path, (read_at - CURSOR_BACKDATE_SEC,) * 2)
    kills = mem_watchdog.read_kills(complete[offset:])
    if not seen_bytes:
        kills = [kill for kill in kills
                 if read_at - datetime.datetime.fromisoformat(kill["time"]).timestamp() <= FIRST_CALL_WINDOW_SEC]
    return complete[:offset], kills


def reported_then_aborted(seen_raw, unseen):
    """上次报成「杀掉了」、现在又补了一条放弃记录的那些击杀的 id。两条一起读到的，read_kills 已经并成一条，不会走到这里。"""
    if not any(kill["aborted"] for kill in unseen):     # 绝大多数时候没有，不必把看过的全部重读一遍
        return set()
    reported = {kill.get("id") for kill in mem_watchdog.read_kills(seen_raw) if is_real(kill)}
    return {kill["id"] for kill in unseen if kill["aborted"] and "id" in kill} & reported     # 旧版本写的没有 id，对不上号


def describe(kill):
    if kill["aborted"]:
        return (f"[mem-watchdog::hook-only] 更正：之前报过内存看门狗杀掉了 pid {kill['pid']}，其实没有杀成，它可能还活着"
                f"（{kill['aborted']}；{kill['time']}）。命令：{kill['command']}。别按「已经被杀」处理。")
    launched_by = kill["ancestors"][-1]["command"] if kill["ancestors"] else ""
    origin = f"；拉起它的命令：{launched_by}" if launched_by else ""
    return (f"[mem-watchdog::hook-only] 内存看门狗杀掉了本会话名下的进程 pid {kill['pid']}，它占了 {kill['footprint_gb']}G"
            f"（规则 {kill['rule']}：{mem_watchdog.RULES[kill['rule']]}；{kill['time']}）。被杀命令：{kill['command']}{origin}。"
            "如果是你起的：不要原样重试，缩小输入、分块、降分辨率，或挪到云端跑。不是你起的就忽略这条。")


def is_real(kill):
    return not kill["dry_run"] and not kill["aborted"]


def main():
    state_dir, recipient, event = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
    seen_raw, unseen = take_unseen(state_dir / "kills.jsonl", state_dir / "seen" / recipient)
    retracted_ids = reported_then_aborted(seen_raw, unseen)
    news = [kill for kill in unseen if is_real(kill) or kill.get("id") in retracted_ids]
    if not news:
        return
    claude = own_claude()
    mine = [kill for kill in news if (kill["claude_pid"], kill["claude_started"]) == claude]
    if not mine:
        return
    lines = [describe(kill) for kill in mine[-MAX_LISTED:]]
    if len(mine) > MAX_LISTED:
        lines.append(f"[mem-watchdog::hook-only] 更早还有 {len(mine) - MAX_LISTED} 条，见 {state_dir / 'kills.jsonl'}")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": "\n".join(lines)}},
                     ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001 — 旁路降级：通知是附带的，出错不能影响工具调用；traceback 覆盖写进状态目录供排查
        (Path(sys.argv[1]) / "notice-error.log").write_text(traceback.format_exc(), encoding="utf-8")
