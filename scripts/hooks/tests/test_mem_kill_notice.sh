#!/usr/bin/env bash
# mem_kill_notice.sh / .py 的判别力自证：归属、去重、快路径、空跑不报、异常静默。
#
# 跑法：bash scripts/hooks/tests/test_mem_kill_notice.sh（HOOK_BASH=/opt/homebrew/bin/bash 可换 bash 5 再跑一遍：两者 -nt 的精度不同）
# 变异验证：HOOK=<改坏的副本> bash 本脚本；副本的目录要保持 <根>/hooks/mem_kill_notice.{sh,py} + <根>/mem_watchdog.py 的相对位置。
#   变异清单和各自转红的用例见 mem_watchdog_mutants.py。
#
# payload 字段形状取自 Claude Code hooks 文档：PostToolUseFailure 没有 tool_response，错误在顶层 error 里；agent_id 只在子 agent 里出现。
set -u

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
HOOK=${HOOK:-$HERE/../mem_kill_notice.sh}
HOOK_BASH=${HOOK_BASH:-/bin/bash}
T=$(mktemp -d)
claude_pid=""
cleanup() { [ -n "$claude_pid" ] && kill -9 "$claude_pid" 2>/dev/null; rm -rf "$T"; }
trap cleanup EXIT
export MEM_WATCHDOG_DIR="$T/state"
export MEM_KILL_NOTICE_FAKE_CLAUDE="100 1"

# 数 Python 起了几次：快路径必须一次都不起
real_python=$(command -v python3)
mkdir -p "$T/stub"
printf '#!/bin/bash\necho x >> "%s/python_calls"\nexec "%s" "$@"\n' "$T" "$real_python" > "$T/stub/python3"
chmod +x "$T/stub/python3"
export PATH="$T/stub:$PATH"

pass=0
fail=0
expect() {
  local label="$1"; shift
  if "$@"; then pass=$((pass + 1)); else fail=$((fail + 1)); echo "FAIL: $label"; echo "   out: ${OUT:-<空>}"; fi
}

reset() { rm -rf "${T:?}/state"; mkdir -p "$T/state"; : > "$T/state/kills.jsonl"; }
# 追加一条击杀：$1 被杀命令 · $2 claude pid · $3 claude 启动时间 · $4 几分钟前 · $5 空跑（True / False）· $6 放弃的原因（空 = 真杀了）·
#   $7 哪一次击杀（默认每条各是一次；写 - 表示旧版本写的、没有 id）
kill_record() {
  "$real_python" - "$T/state/kills.jsonl" "$@" <<'PYEOF'
import datetime, json, sys, uuid
defaults = ["", "100", "1", "0", "False", "", uuid.uuid4().hex]
path, command, claude_pid, claude_started, minutes_ago, dry_run, aborted, kill_id = (sys.argv[1:] + defaults[len(sys.argv) - 2:])[:8]
when = datetime.datetime.now().astimezone() - datetime.timedelta(minutes=float(minutes_ago))
with open(path, "a") as kills:
    kills.write(json.dumps({**({} if kill_id == "-" else {"id": kill_id}), "time": when.isoformat(timespec="seconds"), "rule": "R1", "dry_run": dry_run == "True", "pid": 4242,
                            "footprint_gb": 7.5, "command": command, "claude_pid": int(claude_pid), "claude_started": int(claude_started),
                            "ancestors": [{"pid": 50, "command": "bash run_all.sh"}, {"pid": 49, "command": "'cd /w && bash run_all.sh'"}],
                            "pressure": 1, "free_pct": 40, "aborted": aborted or None}, ensure_ascii=False) + "\n")
PYEOF
}
payload() {  # $1 事件 · $2 agent_id（空 = 主会话）· $3 命令
  "$real_python" -c '
import json, sys
event, agent, command = sys.argv[1:]
fields = {"session_id": "sess-1", "transcript_path": "/x.jsonl", "cwd": "/w", "hook_event_name": event}
if agent: fields.update(agent_id=agent, agent_type="general-purpose")
if event == "UserPromptSubmit": fields["prompt"] = command
else: fields.update(tool_name="Bash", tool_input={"command": command}, tool_use_id="toolu_1")
if event == "PostToolUseFailure": fields.update(error="Exit code 143\nTerminated", is_interrupt=False)
if event == "PostToolUse": fields["tool_response"] = {"stdout": "ok", "stderr": "", "interrupted": False}
print(json.dumps(fields, separators=(",", ":")))' "$1" "$2" "${3:-python3 train.py}"
}
hook() {  # 参数同 payload；结果进 OUT / RC / PYTHON_CALLS
  payload "$@" > "$T/payload"
  : > "$T/python_calls"
  RC=0
  OUT=$("$HOOK_BASH" "$HOOK" < "$T/payload" 2> "$T/stderr") || RC=$?
  PYTHON_CALLS=$(grep -c x "$T/python_calls")
}
is_silent() { [ -z "$OUT" ] && [ "$RC" = 0 ] && [ ! -s "$T/stderr" ]; }
says() { grep -qF -- "$1" <<< "$OUT"; }

# ---- 1 内容与格式 ----
reset; hook PostToolUse agent-a; kill_record "python3 train.py --all"
hook PostToolUseFailure agent-a
expect "1.1 命令被杀的那一刻（非零退出 → PostToolUseFailure）就收到" says "python3 train.py --all"
cat > "$T/shape.py" <<'PYEOF'
import json, sys
notice = json.loads(sys.argv[1])["hookSpecificOutput"]
text = notice["additionalContext"]
assert notice["hookEventName"] == sys.argv[2], notice
assert text.startswith("[mem-watchdog::hook-only] ") and "\n" not in text, text
for part in ("7.5G", "R1", "单进程内存超过上限", "cd /w && bash run_all.sh", "不要原样重试", "缩小输入", "分块", "降分辨率", "云端"):
    assert part in text, part
PYEOF
expect "1.2 一行、带前缀、占用 / 规则 / 拉起它的 Bash 命令 / 去处齐全" "$real_python" "$T/shape.py" "$OUT" PostToolUseFailure
expect "1.3 退出码 0（rc=${RC}）" [ "$RC" = 0 ]
hook UserPromptSubmit ""
expect "1.4 主会话在下一次发话时收到，事件名跟着 payload 走" "$real_python" "$T/shape.py" "$OUT" UserPromptSubmit

# ---- 2 去重：每个收件人恰好一次 ----
hook PostToolUse agent-a
expect "2.1 同一个 agent 不重复收到" is_silent
hook UserPromptSubmit ""
expect "2.2 主会话也不重复收到" is_silent
hook PostToolUse agent-b
expect "2.3 同一个 claude 下的另一个 agent 各自收到一次" says "python3 train.py --all"
kill_record "python3 second.py"
hook PostToolUse agent-a
expect "2.4 新的一条照报" says "second.py"
expect "2.5 不夹带报过的旧条目" [ "$(grep -c "train.py --all" <<< "$OUT")" = 0 ]
reset; hook PostToolUse agent-p; kill_record "python3 parallel.py"
payload PostToolUse agent-p > "$T/payload"
for n in 1 2 3 4 5 6; do "$HOOK_BASH" "$HOOK" < "$T/payload" > "$T/parallel.$n" 2>/dev/null & done; wait
OUT=$(cat "$T"/parallel.*)
expect "2.6 同一个 agent 并行的 6 条 Bash 同时结束，只有一条报" [ "$(grep -o "被杀命令：python3 parallel.py" <<< "$OUT" | wc -l | tr -d ' ')" = 1 ]
missed=0
for n in 1 2 3 4 5; do
  reset; kill_record "python3 earlier.py"; hook PostToolUse agent-s; kill_record "python3 same_second_$n.py"; hook PostToolUse agent-s
  says "same_second_$n.py" || missed=$((missed + 1))
done
expect "2.7 刚看完、同一秒里又来一条，不会被文件新旧比较漏掉（漏 ${missed} / 5）" [ "$missed" = 0 ]

# ---- 3 归属 ----
reset; hook PostToolUse agent-a; kill_record "python3 other.py" 200 1
hook PostToolUseFailure agent-a
expect "3.1 别的会话名下的击杀不报" is_silent
kill_record "python3 old_session.py" 100 999
hook PostToolUseFailure agent-a
expect "3.2 pid 相同、启动时间不同的 claude 不是自己" is_silent
kill_record "python3 mine.py"
hook PostToolUseFailure agent-a
expect "3.3 夹在中间的自己那条照报" says "mine.py"

# ---- 4 空跑不报 ----
reset; hook PostToolUse agent-a; kill_record "python3 dry.py" 100 1 0 True
hook PostToolUse agent-a
expect "4.1 空跑记录不报" is_silent
kill_record "python3 dry2.py" 100 1 0 True; kill_record "python3 real.py"
hook PostToolUse agent-a
expect "4.2 空跑和真杀混在一起时只报真杀" says "real.py"
expect "4.3 上一条里没有空跑的" [ "$(grep -c "dry2.py" <<< "$OUT")" = 0 ]
reset; hook PostToolUse agent-a; kill_record "python3 spared.py" 100 1 0 False "后代里有 claude，整个放弃"
hook PostToolUse agent-a
expect "4.4 放弃的那次没杀成，不报" is_silent
kill_record "python3 spared2.py" 100 1 0 False "后代里有 claude，整个放弃"; kill_record "python3 real2.py"
hook PostToolUse agent-a
expect "4.5 放弃的和真杀的混在一起时只报真杀" [ "$(grep -c "spared" <<< "$OUT")$(grep -c "real2.py" <<< "$OUT")" = 01 ]

# 先记了「要杀」、动手途中又放弃的：同一个 id 的第二条
GAVE_UP="收到 SIGTERM 后没退出，不补 SIGKILL：后代里有 claude"
retracted() { kill_record "$1" 100 1 0 False "$GAVE_UP" "$2"; }
reset; hook PostToolUse agent-a; kill_record "python3 kept.py" 100 1 0 False "" k1; kill_record "python3 real3.py"; retracted "python3 kept.py" k1
hook PostToolUse agent-a
expect "4.6 两条一起读到：没杀成的不报，也不发更正；别的真杀照报" [ "$(grep -c "kept.py" <<< "$OUT")$(grep -c "real3.py" <<< "$OUT")$(grep -c "更正" <<< "$OUT")" = 010 ]
reset; hook PostToolUse agent-a; kill_record "python3 kept.py" 100 1 0 False "" k1
hook PostToolUseFailure agent-a
expect "4.7 放弃之前就读到了：先照报" says "杀掉了本会话名下的进程 pid 4242"
retracted "python3 kept.py" k1; kill_record "python3 real4.py"
hook PostToolUse agent-a
expect "4.8 后来读到放弃：补一句更正，带 pid、原因和命令" [ "$(grep -o "更正：[^。]*pid 4242[^。]*没有杀成[^。]*$GAVE_UP[^。]*。命令：python3 kept.py" <<< "$OUT" | wc -l | tr -d ' ')" = 1 ]
expect "4.9 同一批里的真杀照报，更正不带「杀掉了本会话」的说法" [ "$(grep -o "杀掉了本会话名下的进程" <<< "$OUT" | wc -l | tr -d ' ')$(grep -c "被杀命令：python3 real4.py" <<< "$OUT")" = 11 ]
hook PostToolUse agent-a
expect "4.10 更正只发一次" is_silent
hook PostToolUse agent-new
expect "4.11 没听说过那次击杀的收件人不收更正" [ "$(grep -c "kept.py" <<< "$OUT")$(grep -c "real4.py" <<< "$OUT")" = 01 ]
reset; hook PostToolUse agent-a; kill_record "python3 other_kept.py" 200 1 0 False "" k2; hook PostToolUse agent-a
kill_record "python3 other_kept.py" 200 1 0 False "$GAVE_UP" k2; hook PostToolUse agent-a
expect "4.12 别的会话的更正不报" is_silent
reset; hook PostToolUse agent-a; kill_record "python3 struck_twice.py" 100 1 0 False "" k3; hook PostToolUse agent-a
kill_record "python3 struck_twice.py" 100 1 0 False "后代里有 claude" k4; hook PostToolUse agent-a
expect "4.13 同一个 pid 另一次击杀的放弃记录，不算对上一次的更正" is_silent
reset; hook PostToolUse agent-a; kill_record "python3 old_format.py" 100 1 0 False "" -; hook PostToolUse agent-a
expect "4.14 旧版本写的记录没有 id：照报" says "old_format.py"
kill_record "python3 old_format.py" 100 1 0 False "$GAVE_UP" -; kill_record "python3 old_real.py" 100 1 0 False "" -; hook PostToolUse agent-a
expect "4.15 没有 id 的放弃记录对不上号：不更正，也不抵消旁边没有 id 的真杀" [ "$(grep -c "old_format" <<< "$OUT")$(grep -c "old_real.py" <<< "$OUT")" = 01 ]

# ---- 5 快路径 ----
rm -rf "$T/state"; hook PostToolUse agent-a
expect "5.1 看门狗没装过：静默，不起 Python" [ "$PYTHON_CALLS" = 0 -a -z "$OUT" ]
mkdir -p "$T/default_home/.cache"; reset; kill_record "python3 default_dir.py"; cp -R "$T/state" "$T/default_home/.cache/mem-watchdog"
OUT=$(HOME="$T/default_home" MEM_WATCHDOG_DIR='' "$HOOK_BASH" "$HOOK" < "$T/payload" 2>&1)
expect "5.5 状态目录设成空串：什么都不做，不去碰默认目录" [ -z "$OUT" -a ! -e "$T/default_home/.cache/mem-watchdog/seen" ]
OUT=$(unset MEM_WATCHDOG_DIR; HOME="$T/default_home" "$HOOK_BASH" "$HOOK" < "$T/payload" 2>&1)
expect "5.6 没设时照旧读 ~/.cache/mem-watchdog" says "default_dir.py"
reset; touch -t 202601010000 "$T/state/kills.jsonl"
hook PostToolUse agent-a
expect "5.2 每个收件人的第一次调用起一次 Python 建游标" [ "$PYTHON_CALLS" = 1 -a -z "$OUT" ]
hook PostToolUse agent-a
expect "5.3 之后没有新击杀就不起 Python（起了 ${PYTHON_CALLS} 次）" [ "$PYTHON_CALLS" = 0 -a -z "$OUT" ]
OUT=$(PATH=/nonexistent "$HOOK_BASH" "$HOOK" < "$T/payload" 2>&1)
expect "5.4 快路径不依赖任何外部命令（PATH 清空也不报 command not found）" [ -z "$OUT" ]

# ---- 6 第一次调用只看最近 10 分钟，有游标就不限时 ----
reset; kill_record "python3 long_ago.py" 100 1 20
hook PostToolUse agent-new
expect "6.1 新 agent 不会被告知它出生前很久的击杀" is_silent
hook PostToolUse agent-new
expect "6.2 上面那条就此翻篇" is_silent
reset; hook PostToolUse agent-idle; kill_record "python3 background.py" 100 1 45
hook PostToolUse agent-idle
expect "6.3 起了后台任务、隔很久才有下一次 Bash 的 agent 照样收到" says "background.py"
reset; kill_record "python3 first_call.py" 100 1 5
hook PostToolUseFailure agent-first
expect "6.4 第一次 Bash 就被杀的 agent 收得到" says "first_call.py"

# ---- 7 收件人识别 ----
reset; hook PostToolUse ""; kill_record "python3 train.py"
hook PostToolUse "" 'echo {"agent_id":"agent-z"}'
expect "7.1 主会话的命令正文里出现 agent_id 字样，照常收到" says "train.py"
expect "7.2 没被当成名叫 agent-z 的子 agent（只给主会话建了游标）" [ "$(ls "$T/state/seen")" = sess-1 ]

# ---- 8 记录文件的边角 ----
reset; hook PostToolUse agent-a
kill_record "python3 half.py"
"$real_python" - "$T/state/kills.jsonl" <<'PYEOF'
import sys
raw = open(sys.argv[1], "rb").read()
open(sys.argv[1], "wb").write(raw[:-20]); open(sys.argv[1] + ".rest", "wb").write(raw[-20:])
PYEOF
hook PostToolUse agent-a
expect "8.1 写到一半的行先不读" is_silent
cat "$T/state/kills.jsonl.rest" >> "$T/state/kills.jsonl"
hook PostToolUse agent-a
expect "8.2 那一行写完后照报" says "half.py"
reset; hook PostToolUse agent-a; for n in 1 2 3 4 5 6 7; do kill_record "python3 many_$n.py"; done
hook PostToolUse agent-a
expect "8.3 一次太多只列最近 5 条" [ "$(grep -o "many_[0-9].py" <<< "$OUT" | tr '\n' ' ')" = "many_3.py many_4.py many_5.py many_6.py many_7.py " ]
expect "8.4 并说明还有几条" says "更早还有 2 条"

# ---- 9 异常静默 ----
reset; hook PostToolUse agent-a
echo 'not json' >> "$T/state/kills.jsonl"; kill_record "python3 after_bad_line.py"
hook PostToolUse agent-a
expect "9.1 坏一行不影响后面的" says "after_bad_line.py"
echo '{"dry_run": false}' >> "$T/state/kills.jsonl"
hook PostToolUse agent-a
expect "9.2 判定器崩了也静默退出 0（rc=${RC}）" is_silent
expect "9.3 崩溃的 traceback 留了底" grep -q KeyError "$T/state/notice-error.log"
for bad in '' 'not json' '{"hook_event_name":"PostToolUse"}' '{"session_id":"../../etc"}'; do
  printf '%s' "$bad" > "$T/payload"; RC=0
  OUT=$("$HOOK_BASH" "$HOOK" < "$T/payload" 2> "$T/stderr") || RC=$?
  expect "9.4 坏 payload 静默：${bad:-<空>}" is_silent
done
kill_record "python3 x.py"; chmod 000 "$T/state/kills.jsonl"
hook PostToolUse agent-a
expect "9.5 记录读不了也静默" is_silent
chmod 600 "$T/state/kills.jsonl"

# ---- 10 真实父进程链：由名叫 claude 的进程拉起 hook，不注入 ----
unset MEM_KILL_NOTICE_FAKE_CLAUDE
cat > "$T/claude.c" <<'CEOF'
#include <stdlib.h>
#include <unistd.h>
int main(int argc, char **argv) { (void)argc; system(argv[1]); pause(); return 0; }
CEOF
if cc -o "$T/claude" "$T/claude.c"; then
  reset; payload PostToolUseFailure agent-real > "$T/payload"
  "$T/claude" "while [ ! -e '$T/go' ]; do sleep 0.05; done; '$HOOK_BASH' '$HOOK' < '$T/payload' > '$T/real_out' 2>&1; touch '$T/hook_done'" &
  claude_pid=$!
  sleep 0.3
  started=$("$real_python" -c '
import sys; sys.path.insert(0, sys.argv[1])
import mem_watchdog; print(mem_watchdog.LiveSystem().process(int(sys.argv[2])).started)' "$(dirname "$HOOK")/.." "$claude_pid")
  kill_record "python3 foreign.py" "$claude_pid" 1
  kill_record "python3 real_chain.py" "$claude_pid" "$started"
  touch "$T/go"
  for _ in $(seq 100); do [ -e "$T/hook_done" ] && break; sleep 0.1; done
  OUT=$(cat "$T/real_out")
  expect "10.1 顺着真实父进程链认出自己的 claude" says "real_chain.py"
  expect "10.2 别的 claude 的不报" [ "$(grep -c foreign.py <<< "$OUT")" = 0 ]
else
  expect "10.0 编译假 claude" false
fi

echo "mem_kill_notice: $pass 通过, $fail 失败"
[ "$fail" -eq 0 ]
