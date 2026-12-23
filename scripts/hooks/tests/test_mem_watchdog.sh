#!/usr/bin/env bash
# scripts/mem_watchdog.py 的判别力自证：可杀集合的边界、两条击杀规则、空跑、健壮性，外加真杀的端到端。
#
# 跑法：bash scripts/hooks/tests/test_mem_watchdog.sh
# 变异验证：WATCHDOG=<改坏一条判据的副本> MEM_WATCHDOG_TEST_E2E=0 bash 本脚本。
#   E2E=0 跳过真杀那一段：改坏了边界判据的副本绝不能拿到真机上发信号。变异清单和各自转红的用例见 mem_watchdog_mutants.py。
#
# 两种用例：
#   假数据（MEM_WATCHDOG_FAKE_FILE）：进程表全是编的，信号只写进动作文件，不碰真进程。
#   端到端：现编一个叫 claude 的小程序，让它拉起 sleep 和吃 60MB 的 Python，看门狗用 MEM_WATCHDOG_ONLY_CLAUDE_PID 限定只管它的后代；
#     真发信号之前先空跑一遍，会杀的不是自己拉起的那个 pid 就不往下走。
set -u

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
WATCHDOG=${WATCHDOG:-$HERE/../../mem_watchdog.py}
PY=/usr/bin/python3
T=$(mktemp -d)
own_pids=()
cleanup() {
  local pid
  for pid in ${own_pids[@]+"${own_pids[@]}"}; do kill -9 "$pid" 2>/dev/null; done
  rm -rf "$T"
}
trap cleanup EXIT
unset MEM_WATCHDOG_TICK MEM_WATCHDOG_CAP_GB MEM_WATCHDOG_CRIT_FLOOR_GB MEM_WATCHDOG_COOLDOWN MEM_WATCHDOG_DRY_RUN MEM_WATCHDOG_ONLY_CLAUDE_PID
export MEM_WATCHDOG_DIR="$T/state"
# 真杀会弹 macOS 通知：换成桩，只留痕不打扰人
mkdir -p "$T/stub"
printf '#!/bin/bash\nprintf "%%s\\n" "$*" >> "%s/osascript.log"\n' "$T" > "$T/stub/osascript"
chmod +x "$T/stub/osascript"
export PATH="$T/stub:$PATH"

pass=0
fail=0
expect() {
  local label="$1"; shift
  if "$@"; then pass=$((pass + 1)); else fail=$((fail + 1)); echo "FAIL: $label"; fi
}

# ---- 假数据 ----
# 底座：VSCode 主进程(10) → 扩展宿主(11) → claude(100) → { MCP uv(110) → python(111)，zsh(120) → 任务 python(121) + sleep(122) }
#   另有与 claude 无关的 Chrome(500) 和用户自己的脚本(510)
cat > "$T/dsl.py" <<'PYEOF'
import json, sys
CLAUDE = "/U/.vscode/extensions/anthropic.claude-code-2.1.354-darwin-arm64/resources/native-binary/claude"
# homebrew 的解释器：自己就装在一个 Python.app 里，但不在受保护的三个目录下，必须可杀
PY = "/opt/homebrew/Cellar/python@3.14/3.14.0/Frameworks/Python.framework/Versions/3.14/Resources/Python.app/Contents/MacOS/Python"

def P(pid, ppid, mb=5, exe=PY, started=1, **more):
    return dict(pid=pid, ppid=ppid, footprint_mb=mb, exe=exe, started=started, **more)

def base(task_mb=5, sleep_mb=1, mcp_mb=66, claude_mb=90, vscode_mb=300, chrome_mb=400, user_mb=20, claude_exe=CLAUDE):
    return [P(10, 1, vscode_mb, "/Applications/Visual Studio Code.app/Contents/MacOS/Code"),
            P(11, 10, 200, "/Applications/Visual Studio Code.app/Contents/Frameworks/Code Helper (Plugin)"),
            P(100, 11, claude_mb, claude_exe),
            P(110, 100, 10, "/opt/homebrew/bin/uv"), P(111, 110, mcp_mb),
            P(120, 100, 2, "/bin/zsh"),
            P(121, 120, task_mb, command="python3 train.py --all"),
            P(122, 120, sleep_mb, "/bin/sleep"),
            P(500, 1, chrome_mb, "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            P(510, 1, user_mb, command="python3 /U/my_own.py")]

def without(processes, *pids):
    return [process for process in processes if process["pid"] not in pids]

def F(processes, pressure=1, free=60, now=0, **more):
    return dict(processes=processes, pressure=pressure, free_pct=free, now=now, **more)

json.dump({"frames": eval(sys.argv[1])}, open(sys.argv[2], "w"))
PYEOF

FAKE="$T/fake.json"
fake() {  # $1 帧列表（Python 表达式）；顺带清掉上一个用例的状态
  rm -rf "${T:?}/state" "$FAKE" "$FAKE.actions"
  "$PY" "$T/dsl.py" "$1" "$FAKE"
}
once() { RC=0; MEM_WATCHDOG_FAKE_FILE="$FAKE" "$PY" "$WATCHDOG" once --top 99 "$@" > "$T/out.json" 2> "$T/err" || RC=$?; }
resident() { RC=0; MEM_WATCHDOG_FAKE_FILE="$FAKE" "$PY" "$WATCHDOG" run > "$T/out.json" 2> "$T/err" || RC=$?; }

cat > "$T/check.py" <<'PYEOF'
import json, os, sys
root = sys.argv[2]
def lines(path):
    return [json.loads(line) for line in open(path)] if os.path.exists(path) else []
kills = lines(root + "/state/kills.jsonl")
actions = lines(root + "/fake.json.actions")
signals = [(action["signal"], action["pid"]) for action in actions if "signal" in action]
signaled = {pid for _, pid in signals}
notices = [action for action in actions if "notify" in action]
struck = [(kill["rule"], kill["pid"]) for kill in kills]
out = open(root + "/out.json").read()
once = json.loads(out) if out.startswith("{") else {}
killable = {reading["pid"] for reading in once.get("killable_top", [])}
exempt = {process["pid"] for process in once.get("exempt", [])}
aborted = [kill["pid"] for kill in kills if kill["aborted"]]
err = open(root + "/err").read()
if not eval(sys.argv[1]):
    print("   实得 rc 之外：struck=%s aborted=%s signals=%s killable=%s exempt=%s err=%s"
          % (struck, aborted, signals, sorted(killable), sorted(exempt), err[-600:]))
    sys.exit(1)
PYEOF
check() { expect "$1" "$PY" "$T/check.py" "$2" "$T"; }

# ---- A 可杀集合的边界 ----
fake '[F(base())]'; once --dry-run
check "A1 集合只有 claude 的后代：claude 自身、它的祖先、无关进程都不在" 'killable == {110, 111, 120, 121, 122}'
check "A2 认出的 claude 只有一个" 'once["claude_pids"] == [100]'
fake '[F(base(claude_mb=9000))]'; once
check "A3 claude 自己超限也不杀" 'not signals and not kills'
fake '[F(base(vscode_mb=9000))]'; once
check "A4 claude 的祖先（VSCode）超限不杀" 'not signals and not kills'
fake '[F(base(chrome_mb=9000, user_mb=9000), pressure=4)]'; once
check "A5 与 claude 无关的进程，超限加危急都不杀" 'not signals and not kills'

NESTED='base() + [P(130, 120, 9000, CLAUDE), P(131, 130, 2, "/bin/zsh"), P(132, 131, 7000)]'
fake "[F($NESTED)]"; once
check "A6 嵌套会话：内层 claude 和拉起它的 zsh 都不在集合里" 'not killable & {120, 130}'
check "A7 嵌套会话：内层的任务归内层 claude，外层不背" 'struck == [("R1", 132)] and kills[0]["claude_pid"] == 130 and signaled == {132}'
fake '[F([dict(p, footprint_mb=9000) if p["pid"] == 120 else p for p in base()] + [P(130, 120, 90, CLAUDE)])]'; once
check "A8 拉起内层会话的外壳超限也不杀（它是 claude 的祖先）" 'not signals and not kills'

for exe in /U/.nvm/lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe /U/.local/share/claude/versions/2.1.354 claude 2.1.354; do
  fake "[F(base(claude_exe='$exe'))]"; once --dry-run
  check "A9 认得 claude：${exe}（没有斜杠的是扩展更新后路径丢失、只剩短名）" 'once["claude_pids"] == [100] and 121 in killable and 100 not in killable'
done
for exe in /Applications/Claude.app/Contents/MacOS/Claude /U/bin/claude-helper /U/claude/versions/2.1.354/node /usr/bin/node; do
  fake "[F(base(claude_exe='$exe'))]"; once --dry-run
  check "A10 不是 claude：$exe" 'once["claude_pids"] == [] and not killable'
done

TWO_SESSIONS='base() + [P(200, 11, 90, CLAUDE), P(220, 200, 2, "/bin/zsh"), P(221, 220, 9000)]'
fake "[F($TWO_SESSIONS)]"; MEM_WATCHDOG_ONLY_CLAUDE_PID=100 once
check "A11 ONLY_CLAUDE_PID 之外的会话碰都不碰" 'not signals and killable == {110, 111, 120, 121, 122}'
fake "[F($TWO_SESSIONS)]"; once
check "A12 不限定时另一个会话照管，归属不串" 'struck == [("R1", 221)] and kills[0]["claude_pid"] == 200'

# ---- B 孤儿与 pid 复用 ----
fake '[F(base()), F(without(base(), 110, 111) + [P(111, 1, 9000), P(700, 111, 3)], now=2)]'; resident
check "B1 见过的后代，父进程退出后仍在集合里" 'struck == [("R1", 111)] and kills[0]["claude_pid"] == 100'
check "B2 孤儿的子进程跟着一起处理" 'signaled == {111, 700}'
fake '[F(base()), F([P(111, 1, 9000)], now=2)]'; resident
check "B3 claude 自己退出后，孤儿仍受管，归属还是原来那个" 'struck == [("R1", 111)] and kills[0]["claude_pid"] == 100'
OWN_GROUP='[dict(p) if p["pid"] == 121 else p for p in base()]'
fake "[F($OWN_GROUP), F(without(base(), 120, 121, 122) + [P(121, 1, 9000, started=99)], now=2)]"; resident
check "B4 pid 被复用（启动时间不同）不误认" 'not signals and not kills'
GONE_SHELL='without(base(), 120, 121, 122)'
fake "[F(base()), F(base() + [P(123, 120)], forked=[120]), F($GONE_SHELL + [P(123, 1, 9000)], now=2)]"; resident
check "B5 两轮之间出生、外壳随即退出的，靠 fork 那一刻看到它而受管" 'struck == [("R1", 123)] and kills[0]["claude_pid"] == 100'
fake '[F(base()), F(base() + [P(125, 100, 2, "/bin/zsh"), P(126, 125)], forked=[100]), F(base() + [P(126, 1, 9000)], now=2)]'; resident
check "B6 看到新外壳时连它已经生下的孩子一起记" 'struck == [("R1", 126)]'
fake '[F(base()), F(base() + [P(511, 510)], forked=[510]), F(base() + [P(511, 1, 9000)], now=2)]'; resident
check "B7 与 claude 无关的进程 fork 出来的不记" 'not signals and not kills'
SECOND_CLAUDE='base() + [P(200, 11, 90, CLAUDE)]'
fake "[F($SECOND_CLAUDE), F($SECOND_CLAUDE + [P(225, 200)], forked=[200]), F($SECOND_CLAUDE + [P(225, 1, 9000)], now=2)]"
MEM_WATCHDOG_ONLY_CLAUDE_PID=100 resident
check "B8 ONLY_CLAUDE_PID 之外的 claude 生的孩子不记" 'not signals and not kills'

# ---- S 安全边界：自动杀进程的底线，任何一条不成立都不能上线 ----
# S1 任何 claude 的祖先都不可杀；下手那一刻后代里冒出 claude，整个放弃并留记录
SANDWICH='[P(125, 121, 2, "/bin/bash"), P(130, 125, 90, CLAUDE), P(131, 130, 2, "/bin/zsh"), P(132, 131, 3)]'
fake "[F(base(task_mb=9000) + $SANDWICH)]"; once
check "S1.1 夹在两个 claude 之间的 python 和 bash 超限也不杀，内层会话自己的任务照管" 'not kills and not signals and not killable & {120, 121, 125, 130} and 132 in killable'
fake "[F(base(task_mb=9000, mcp_mb=1500) + $SANDWICH, pressure=4)]"; MEM_WATCHDOG_CAP_GB=99 once
check "S1.2 系统危急时也轮不到夹层里最大的那个，去杀下一个" 'struck == [("R2", 111)] and signaled == {111}'
fake '[F(base(task_mb=9000) + [P(130, 121, 90, CLAUDE, born=2)])]'; once
check "S1.3 判定之后、下手之前拉起了 claude：一个信号都不发，留一条放弃记录，不弹通知" 'aborted == [121] == [kill["pid"] for kill in kills] and not actions'
fake '[F(base(task_mb=9000, mcp_mb=8000) + [P(700, 121, 3), P(125, 121, 2, "/bin/bash", born=2), P(130, 125, 90, CLAUDE, born=2)])]'; once
check "S1.4 claude 隔着一层外壳同样整个放弃（别的后代也不动），同一轮的另一个目标照杀" 'aborted == [121] and signaled == {111}'
STUBBORN='[dict(p, ignores_term=True) if p["pid"] == 121 else p for p in base(task_mb=9000)] + [P(700, 121, 3, ignores_term=True)]'
fake "[F($STUBBORN + [P(130, 121, 90, CLAUDE, born=3)]), F($STUBBORN + [P(130, 121, 90, CLAUDE)], now=9), F(base(), now=12)]"; resident
check "S1.5 宽限期里才拉起 claude：全家都不补 SIGKILL，补一条放弃记录，不弹通知" \
  'signals == [("SIGTERM", 121), ("SIGTERM", 700)] and [kill["aborted"] is None for kill in kills] == [True, False] and not notices'
fake "[F($STUBBORN + [P(130, 121, 90, CLAUDE, born=3)]), F($STUBBORN, now=9)]"; resident
check "S1.6 那个 claude 走了以后，还超限的照杀" '("SIGKILL", 121) in signals and len(notices) == 1'

# S2 认 claude 只看可执行文件是谁，命令行和路径里有没有 claude 字样都不算
not_claude() {  # $1 编号 · $2 可执行文件 · $3 命令行
  fake "[F(base() + [P(800, 1, 20, '$2', command='$3'), P(801, 800, 9000)])]"; once
  check "S2.$1 不是 claude，它的孩子不算 claude 的后代：$3" 'once["claude_pids"] == [100] and not killable & {800, 801} and not signals'
  fake "[F(base() + [P(800, 120, 9000, '$2', command='$3')])]"; once
  check "S2.$1 不是 claude，自己超限不获豁免：$3" 'struck == [("R1", 800)] and signaled == {800}'
}
not_claude 1 /opt/homebrew/bin/python3.14 "python3 /Users/x/.claude/hooks/foo.py"
not_claude 2 /bin/bash "bash /Users/x/.claude/reminders/x.sh"
not_claude 3 /U/.nvm/versions/node/v22.1.0/bin/node "node /U/claude-something/server.js"
not_claude 4 /opt/homebrew/bin/python3.14 "python3 run.py --project claude"
not_claude 5 /U/.claude/venv/bin/python3.14 "claude"

# S3 每次发信号前重新核对身份：pid 换了主人就不发。base 里的进程 started=1，后来的主人 started=99
swap() { printf '[dict(p, gone=%s, ignores_term=True) if p["pid"] == 121 else p for p in base(task_mb=9000, mcp_mb=%s)] + [P(121, 1, 50, started=99, born=%s)]' "$1" "${2:-66}" "$1"; }
fake "[F($(swap 1.5 8000))]"; once
check "S3.1 读完占用、重扫之前换了主人：不动它也不留记录，同一轮的另一个目标照杀" 'struck == [("R1", 111)] and signaled == {111}'
fake "[F($(swap 2.5))]"; once
check "S3.2 重扫之后、SIGTERM 之前目标换了主人：不发" 'not signals'
fake '[F(base(task_mb=9000) + [P(700, 121, 3, gone=2.5), P(700, 1, 50, started=99, born=2.5)])]'; once
check "S3.3 后代在 SIGTERM 之前换了主人：只跳过它" 'signals == [("SIGTERM", 121)]'
fake "[F($(swap 3.5))]"; once
check "S3.4 SIGTERM 之后、SIGKILL 之前目标换了主人：不补 SIGKILL" 'signals == [("SIGTERM", 121)]'
fake "[F($STUBBORN + [P(701, 121, 3, ignores_term=True, gone=3.5), P(701, 1, 50, started=99, born=3.5)])]"; once
check "S3.5 后代在 SIGKILL 之前换了主人：只跳过它" 'sorted(signals) == [("SIGKILL", 121), ("SIGKILL", 700), ("SIGTERM", 121), ("SIGTERM", 700), ("SIGTERM", 701)]'
fake "[F($(swap 3) + [P(750, 121, 3, started=99, born=3)])]"; once
check "S3.6 宽限期里换了主人：新主人的孩子不会被当成目标的后代" 'signals == [("SIGTERM", 121)]'

# S4 从没直接看到过的 launchd 子进程不可杀，不靠任何推断
fake '[F(base()), F(base() + [P(123, 1, 9000)], pressure=4, now=2)]'; resident
check "S4.1 从没见过的 launchd 子进程，超限加系统危急也不杀" 'not kills and not signals'
fake '[F(base() + [P(123, 1, 9000)])]'; once
check "S4.2 单次扫描同样不把它算进来" 'not kills and 123 not in killable | exempt'

# S5 三个目录下 .app 包里的程序永不杀，别处的 .app 照杀，路径取不到的不杀
mkdir -p "$T/home"
REAL_HOME="$(cd "$T/home" && pwd -P)"     # mktemp 给的路径经过 /var → /private/var 这个链接，内核报的是解析后的
app() {  # $1 编号 · $2 yes = 必须排除 / no = 必须可杀 · $3 可执行文件
  local want='struck == [("R1", 800)] and signaled == {800} and 800 not in exempt'
  [ "$2" = yes ] && want='not kills and not signals and 800 in exempt and 800 not in killable'
  fake "[F(base() + [P(800, 120, 9000, '$3')], pressure=4)]"; HOME="$T/home" once
  check "S5.$1 $([ "$2" = yes ] && echo 不杀 || echo 照杀)：$3" "$want"
}
app 1 yes "/Applications/Numbers.app/Contents/MacOS/Numbers"
app 1 yes "/Applications/Utilities/Some Tool.app/Contents/MacOS/Some Tool"
app 1 yes "/Applications/Some IDE.app/Contents/Resources/Developer/bin/tool"
app 1 yes "/Applications/Google Chrome.app/Contents/Frameworks/Google Chrome Framework.framework/Helpers/Google Chrome Helper.app/Contents/MacOS/Google Chrome Helper"
app 2 yes "/System/Applications/TextEdit.app/Contents/MacOS/TextEdit"
app 3 yes "$REAL_HOME/Applications/JobPatrol.app/Contents/MacOS/JobPatrol"
app 3 yes "$REAL_HOME/Applications/Chrome Apps.localized/Docs.app/Contents/MacOS/app_mode_loader"
app 4 no "$REAL_HOME/Library/Caches/ms-playwright/chromium-1200/chrome-mac/Chromium.app/Contents/MacOS/Chromium"
app 4 no "/Users/someone-else/Applications/Tool.app/Contents/MacOS/Tool"
app 4 no "/opt/Applications/Tool.app/Contents/MacOS/Tool"
app 5 no "/Applications/some-toolchain/bin/python3"
app 6 yes "python3.14"
# Xcode 的工具链目录不受保护（/usr/bin 下那几个的真身），Xcode 自己仍受保护
XCODE=/Applications/Xcode.app/Contents
app 9 no "$XCODE/Developer/Library/Frameworks/Python3.framework/Versions/3.9/Resources/Python.app/Contents/MacOS/Python"
app 9 no "$XCODE/Developer/usr/bin/git"
app 9 no "$XCODE/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swift-frontend"
app 0 yes "$XCODE/MacOS/Xcode"
app 0 yes "$XCODE/Applications/Instruments.app/Contents/MacOS/Instruments"
fake '[F(base(task_mb=9000) + [P(700, 121, 3, "/Applications/Numbers.app/Contents/MacOS/Numbers"), P(701, 700, 3), P(702, 121, 3, "node"), P(703, 121, 3)])]'; once
check "S5.7 目标的后代里有被排除的：只跳过它（和路径取不到的），其余照杀，不算放弃" 'signaled == {121, 701, 703} and not aborted and struck == [("R1", 121)]'
fake '[F([dict(p, ignores_term=True) if p["pid"] == 121 else p for p in base(task_mb=9000)] + [P(700, 121, 3, "/Applications/Numbers.app/Contents/MacOS/Numbers", born=3)])]'; once
check "S5.8 宽限期里才打开的应用同样不补 SIGKILL" 'signals == [("SIGTERM", 121), ("SIGKILL", 121)]'

# ---- C R1 单进程上限 ----
fake '[F(base(task_mb=6144))]'; once
check "C1 正好等于上限不杀" 'not signals and not kills'
fake '[F(base(task_mb=6145))]'; once
check "C2 超过上限就杀，压力正常也杀" 'struck == [("R1", 121)] and signals == [("SIGTERM", 121)]'
check "C2 真杀之后照样打出判定那一刻的读数" 'once["killable_top"][0]["pid"] == 121 and once["killable_count"] == 5'
check "C3 兄弟进程、外壳、MCP 不动" 'signaled == {121}'
check "C4 真杀弹一条通知" 'len(notices) == 1 and "train.py" in notices[0]["message"]'
fake '[F(base(task_mb=9000) + [P(700, 121, 3), P(701, 700, 3)])]'; once
check "C5 目标的后代一起收掉" 'struck == [("R1", 121)] and signaled == {121, 700, 701}'
fake '[F(base(task_mb=9000, mcp_mb=8000))]'; once
check "C6 同一轮两个都超限，两个都处理" 'sorted(struck) == [("R1", 111), ("R1", 121)] and signaled == {111, 121}'
fake '[F(base(task_mb=100))]'; MEM_WATCHDOG_CAP_GB=0.05 once
check "C7 上限可调" 'sorted(struck) == [("R1", 111), ("R1", 121)] and once["cap_gb"] == 0.05'
fake '[F([dict(p, ignores_term=True) if p["pid"] == 121 else p for p in base(task_mb=9000)] + [P(700, 121, 3)])]'; once
check "C8 不理 SIGTERM 的补 SIGKILL，听话的不补" 'signals == [("SIGTERM", 121), ("SIGTERM", 700), ("SIGKILL", 121)]'

# ---- D R2 系统危急 ----
fake '[F(base(task_mb=2000, mcp_mb=1500), pressure=4, free=5)]'; once
check "D1 危急时只杀最大的一个" 'struck == [("R2", 121)] and signaled == {121}'
fake '[F(base(task_mb=5000), pressure=2, free=10)]'; once
check "D2 警告级不杀" 'not signals and not kills'
fake '[F(base(task_mb=1023), pressure=4)]'; once
check "D3 最大的也不到下限就不杀" 'not signals and not kills'
fake '[F(base(task_mb=1024), pressure=4)]'; once
check "D4 正好等于下限就杀" 'struck == [("R2", 121)]'
AFTER_FIRST='without(base(mcp_mb=1500), 121)'
fake "[F(base(task_mb=2000, mcp_mb=1500), pressure=4), F($AFTER_FIRST, pressure=4, now=9)]"; resident
check "D5 冷却期内不杀下一个" 'struck == [("R2", 121)]'
fake "[F(base(task_mb=2000, mcp_mb=1500), pressure=4), F($AFTER_FIRST, pressure=4, now=10)]"; resident
check "D6 冷却到点再杀下一个" 'struck == [("R2", 121), ("R2", 111)]'
fake '[F(base(task_mb=2000, mcp_mb=1500), pressure=4), F(without(base(mcp_mb=7000), 121), pressure=4, now=2)]'; resident
check "D7 R1 不受冷却限制" 'struck == [("R2", 121), ("R1", 111)]'
fake "[F(base(task_mb=9000, mcp_mb=1500), pressure=4), F($AFTER_FIRST, pressure=4, now=2)]"; resident
check "D8 R1 杀过之后 R2 也要等冷却" 'struck == [("R1", 121)]'
fake '[F(base(task_mb=9000), pressure=None)]'; once
check "D9 压力读不到时 R1 照常，且留日志" 'struck == [("R1", 121)] and signaled == {121} and "R2 不判" in err'
fake '[F(base(), pressure=None), F(base(), pressure=None), F(base()), F(base(), pressure=None)]'; resident
check "D10 压力一直读不到时只记一次日志，恢复后再坏才再记" 'err.count("R2 不判") == 2'

# ---- E 空跑 ----
fake '[F(base(task_mb=9000))]'; once --dry-run
check "E1 --dry-run 照常记录、标 dry_run，不发信号不弹通知" 'struck == [("R1", 121)] and kills[0]["dry_run"] is True and not actions'
fake '[F(base(task_mb=9000)), F(base(task_mb=9000), now=2), F(base(task_mb=9000), now=4)]'; MEM_WATCHDOG_DRY_RUN=1 resident
check "E2 环境变量空跑同样不发信号；常驻时同一个进程只记一条" 'struck == [("R1", 121)] and kills[0]["dry_run"] is True and not actions'
fake '[F(base(task_mb=9000))]'; once
check "E3 真杀的记录标 dry_run=false" 'kills[0]["dry_run"] is False'

# ---- F 健壮性 ----
fake '[F(base(task_mb=9000) + [P(125, 120, 9999, vanished=True)])]'; once
check "F1 读数前消失的进程略过，其余照判" 'struck == [("R1", 121)]'
expect "F2 上一条正常退出（rc=${RC}）" [ "$RC" = 0 ]
BROKEN='dict(processes=base(task_mb=9000), pressure=1)'   # 缺 free_pct：这一轮里抛 KeyError
fake "[$BROKEN, $BROKEN, $BROKEN, F(base(task_mb=9000), now=6)]"; resident
check "F3 一轮出错不退出，下一轮照杀" 'struck == [("R1", 121)]'
check "F4 同一个故障只记一次日志，带 traceback" 'err.count("这一轮出错") == 1 and "KeyError" in err'
fake '[F(base(task_mb=9000))]'; mkdir -p "$T/state/kills.jsonl"; once; rmdir "$T/state/kills.jsonl"
check "F5 记录写不进去照杀，且留日志" 'signaled == {121} and "写不进去" in err'
for bad in MEM_WATCHDOG_CAP_GB=0 MEM_WATCHDOG_CAP_GB=6G MEM_WATCHDOG_TICK=0 MEM_WATCHDOG_DRY_RUN=true; do
  fake '[F(base(task_mb=9000))]'; : > "$T/out.json"
  ( export "${bad?}"; once; exit "$RC" ); rc=$?
  expect "F6 旋钮不合法就退出、什么都不做：${bad}（rc=${rc}）" [ "$rc" = 2 ]
  check "F6 ${bad} 没有发信号" 'not actions'
done

# ---- G 记录内容 ----
WRAPPED="/bin/zsh -c source /U/.claude/shell-snapshots/snapshot-zsh-x.sh 2>/dev/null || true && setopt X && eval 'python3 train.py\n  --all' < /dev/null"
fake "[F([dict(p, command='''$WRAPPED''') if p['pid'] == 120 else p for p in base(task_mb=9000)], pressure=2, free=11)]"; once
check "G1 记录齐全：占用、所属会话、压力读数、带时区的时间" \
  'kills[0]["footprint_gb"] == 8.79 and kills[0]["claude_pid"] == 100 and (kills[0]["pressure"], kills[0]["free_pct"]) == (2, 11) and __import__("datetime").datetime.fromisoformat(kills[0]["time"]).tzinfo'
check "G2 祖先只列到 claude 为止，外壳的准备语句剥掉、压成一行" \
  'kills[0]["ancestors"] == [{"pid": 120, "command": "'"'"'python3 train.py --all'"'"' < /dev/null"}]'
fake '[F([dict(p, command="python3 " + "x" * 5000) if p["pid"] == 121 else p for p in base(task_mb=9000)])]'; once
check "G3 命令行截断" 'len(kills[0]["command"]) == 401'
expect "G4 记录文件只有本人可读（命令行可能带密钥）" [ "$(stat -f %Lp "$T/state/kills.jsonl")" = 600 ]

# ---- H 单实例与 status ----
fake '[F(base(task_mb=9000))]'; mkdir -p "$T/state"
status() { MEM_WATCHDOG_FAKE_FILE="$FAKE" "$PY" "$WATCHDOG" status 2>&1; }
expect "H1 没有常驻时 status 说没在跑" grep -q "^常驻：没在跑" <<< "$(status)"
"$PY" -c 'import fcntl,sys,time; f=open(sys.argv[1],"w"); fcntl.flock(f,fcntl.LOCK_EX); print("locked",flush=True); time.sleep(60)' "$T/state/run.lock" > "$T/locked" &
own_pids+=($!)
for _ in $(seq 50); do [ -s "$T/locked" ] && break; sleep 0.1; done
expect "H2 有常驻时 status 说在跑" grep -q "^常驻：在跑" <<< "$(status)"
resident
expect "H3 已有一个在跑，等几秒还拿不到锁就拒绝启动（rc=${RC}）" [ "$RC" = 2 ]
kill "${own_pids[0]}" 2>/dev/null
wait "${own_pids[0]}" 2>/dev/null
once
sed -i '' 's/"aborted": null/"aborted": "后代里有 claude，整个放弃"/' "$T/state/kills.jsonl"
expect "H6 status 把放弃的那次标出来" grep -q "R1（后代里有 claude，整个放弃） 8.79G pid 121" <<< "$(status)"
once
expect "H4 status 列出击杀记录和当前占用" grep -q "R1 8.79G pid 121 会话 100：python3 train.py" <<< "$(status)"
fake '[F(base())]'; mkdir -p "$T/state"; : > "$T/locked"
"$PY" -c 'import fcntl,sys,time; f=open(sys.argv[1],"w"); fcntl.flock(f,fcntl.LOCK_SH); print("locked",flush=True); time.sleep(0.6)' "$T/state/run.lock" > "$T/locked" &
for _ in $(seq 50); do [ -s "$T/locked" ] && break; sleep 0.02; done
resident
expect "H5 锁只是被短暂碰了一下（status 探活 / 旧进程正在退出），等得到，不放弃启动（rc=${RC}）" [ "$RC" = 0 ]

# ---- K 压力等级变化日志 ----
pressure_log() { cut -d' ' -f2- "$T/state/pressure.log" 2>/dev/null | tr '\n' ';'; }
fake '[F([], 1, 60), F([], 1, 55), F([], 2, 18), F([], 2, 17), F([], None), F([], 2, 16), F([], 4, 6), F([], 1, 40)]'; resident
expect "K1 只记变化，不记每轮；读不到的那轮不算变化（$(pressure_log)）" [ "$(pressure_log)" = "- 1 60;1 2 18;2 4 6;4 1 40;" ]
expect "K2 时间是带时区的 ISO" "$PY" -c 'import datetime,sys; [datetime.datetime.fromisoformat(line.split()[0]).utcoffset().total_seconds() for line in open(sys.argv[1])]' "$T/state/pressure.log"
fake '[F([], 2, 18)]'; once
expect "K3 once 不写压力日志，免得搅乱常驻进程的时间线" [ ! -e "$T/state/pressure.log" ]
fake '[F(base(task_mb=9000), 2, 18), F(base(mcp_mb=9000), 2, 18, now=2)]'; mkdir -p "$T/state/pressure.log"; resident; rmdir "$T/state/pressure.log"
check "K4 压力日志写不进去不耽误杀" 'struck == [("R1", 121), ("R1", 111)] and signaled == {121, 111}'

# ---- I 真机读数（只读，不杀） ----
"$PY" - "$WATCHDOG" "$T/mapped" <<'PYEOF'
import importlib.util, mmap, os, subprocess, sys, time
sys.path.append(os.path.dirname(os.path.abspath(sys.argv[1])))      # 它要 import 同目录的 heavy_slot
spec = importlib.util.spec_from_file_location("mem_watchdog", sys.argv[1])
module = importlib.util.module_from_spec(spec); sys.modules["mem_watchdog"] = module; spec.loader.exec_module(module)
system = module.LiveSystem()
me = system.process(os.getpid())
assert me.ppid == os.getppid() and "ython" in me.exe, me
before = system.footprint(me)
blob = b"\x01" * (30 << 20)
grown = system.footprint(me) - before
assert 28 << 20 < grown < 40 << 20, "分配 30MB，footprint 只涨了 %d" % grown
# 映射进来的文件页算进 RSS、不算进 footprint：读数要是换成了 RSS，这里会涨 30MB
with open(sys.argv[2], "wb") as mapped_file:
    mapped_file.write(b"\x01" * (30 << 20))
before = system.footprint(me)
with open(sys.argv[2], "rb") as mapped_file:
    mapped = mmap.mmap(mapped_file.fileno(), 0, prot=mmap.PROT_READ)
assert sum(mapped[offset] for offset in range(0, 30 << 20, 4096)) == (30 << 20) // 4096
assert system.footprint(me) - before < 5 << 20, "量的是 RSS，不是 footprint"
child = subprocess.Popen(["/bin/sleep", "30"], env=dict(os.environ, LEAKED_ENV="do-not-record"))
time.sleep(0.2)
command = system.command(system.process(child.pid))
child.kill();
assert command == "/bin/sleep 30", "命令行里不该有环境变量：" + command
time.sleep(0.2)
assert system.process(child.pid) is None, "僵尸进程不该算活着"
child.wait()
level, free_pct = system.pressure()
assert level in (1, 2, 4) and 0 <= free_pct <= 100, (level, free_pct)
assert system.process(1) is None, "读不到详情的 root 进程不该出现"
PYEOF
expect "I1 真机读数：进程信息、footprint 增量、命令行不带环境变量、僵尸不算活、压力读数、量的不是 RSS" [ $? = 0 ]

# ---- J 端到端真杀 ----
is_alive() { kill -0 "$1" 2>/dev/null; }
is_gone() { ! kill -0 "$1" 2>/dev/null; }
wait_until() { local n; for n in $(seq "$1"); do "${@:2}" && return 0; sleep 0.1; done; return 1; }

run_e2e() {
  # 假 claude：每读到一行，就像真的 Bash 工具那样另起一个自成会话的 zsh 去跑
  cat > "$T/claude.c" <<'CEOF'
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
extern char **environ;
int main(void) {
  char line[4096];
  signal(SIGCHLD, SIG_IGN);
  while (fgets(line, sizeof line, stdin)) {
    pid_t pid;
    posix_spawnattr_t attr;
    char *argv[] = {"/bin/zsh", "-fc", line, 0};
    posix_spawnattr_init(&attr);
    posix_spawnattr_setflags(&attr, POSIX_SPAWN_SETSID);
    posix_spawn(&pid, argv[0], 0, &attr, argv, environ);
  }
  return 0;
}
CEOF
  cc -o "$T/claude" "$T/claude.c" || { expect "J0 编译假 claude" false; return; }
  # 吃 60MB 的任务；--with-claude：再拉起一个内层 claude；--stubborn：收到 SIGTERM 先把当时的击杀记录抄一份，再生一个孩子，然后赖着不走
  cat > "$T/hog.py" <<'PYEOF'
import os, shutil, signal, subprocess, sys, time
root, name = sys.argv[1], sys.argv[2]
def on_term(_signum, _frame):
    shutil.copy(root + "/state/kills.jsonl", root + "/kills_at_term")
    child = subprocess.Popen(["/bin/sleep", "120"])
    open(root + "/late_child.pid", "w").write(str(child.pid))
if "--stubborn" in sys.argv:
    signal.signal(signal.SIGTERM, on_term)
if "--with-claude" in sys.argv:
    inner = subprocess.Popen([root + "/claude"], stdin=subprocess.PIPE)
    open(root + "/inner_claude.pid", "w").write(str(inner.pid))
blob = b"\x01" * (60 << 20)
open(root + "/" + name + ".tmp", "w").write(str(os.getpid()))
os.rename(root + "/" + name + ".tmp", root + "/" + name + ".pid")
deadline = time.time() + 120
while time.time() < deadline:
    time.sleep(1)
PYEOF
  rm -rf "${T:?}/state"
  mkfifo "$T/commands"
  "$T/claude" < "$T/commands" > /dev/null 2>&1 &
  local claude=$! sleeper hog shell middle inner
  own_pids+=("$claude")
  exec 9> "$T/commands"
  export MEM_WATCHDOG_ONLY_CLAUDE_PID="$claude" MEM_WATCHDOG_CAP_GB=0.04

  echo "echo \$\$ > $T/shell.pid; /bin/sleep 120 & echo \$! > $T/sleeper.pid; $PY $T/hog.py $T hog1 & wait" >&9
  wait_until 100 test -s "$T/hog1.pid"
  sleeper=$(cat "$T/sleeper.pid"); hog=$(cat "$T/hog1.pid"); shell=$(cat "$T/shell.pid")
  own_pids+=("$sleeper" "$hog" "$shell")

  "$PY" "$WATCHDOG" once --dry-run > "$T/out.json" 2> "$T/err"
  local planned
  planned=$("$PY" -c 'import json,sys; r=json.load(open(sys.argv[1])); print(*[k["pid"] for k in r["kills"]], "|", *sorted(x["pid"] for x in r["killable_top"]))' "$T/out.json")
  local expected="$hog | $(printf '%s\n' "$sleeper" "$hog" "$shell" | sort -n | tr '\n' ' ' | sed 's/ $//')"
  expect "J1 真机空跑：只会杀超限的那个，集合里只有假 claude 的后代（${planned}）" [ "$planned" = "$expected" ]
  [ "$planned" = "$expected" ] || { echo "   空跑结果不对，不真发信号"; return; }
  expect "J2 空跑后超限的进程还活着" is_alive "$hog"

  rm -rf "${T:?}/state"; rm -f "$T/osascript.log"
  "$PY" "$WATCHDOG" once > "$T/out.json" 2> "$T/err"
  expect "J3 超限的进程被杀" wait_until 20 is_gone "$hog"
  expect "J4 同一个外壳下的 sleep 还活着" is_alive "$sleeper"
  expect "J5 claude 还活着" is_alive "$claude"
  expect "J6 真杀调了 osascript，通知里看得见脚本名（解释器的长路径不占位置）" grep -q "上限 · Python .*/hog.py" "$T/osascript.log"
  check "J7 真机记录：规则、归属、拉起它的外壳" "struck == [('R1', $hog)] and kills[0]['claude_pid'] == $claude and kills[0]['ancestors'][0]['pid'] == $shell and 'hog.py' in kills[0]['command']"

  # 夹层：claude → zsh → 超限的 python → 内层 claude
  echo "$PY $T/hog.py $T hog3 --with-claude; true" >&9
  wait_until 100 test -s "$T/hog3.pid"
  middle=$(cat "$T/hog3.pid"); inner=$(cat "$T/inner_claude.pid"); own_pids+=("$middle" "$inner")
  rm -rf "${T:?}/state"
  "$PY" "$WATCHDOG" once --dry-run > "$T/out.json" 2> "$T/err"
  check "J14 真机夹层：中间的 python 超限也不在集合里" "not kills and $middle not in killable and $inner in once['claude_pids']"
  if [ -s "$T/state/kills.jsonl" ]; then echo "   空跑结果不对，不真发信号"; return; fi

  # 常驻：外壳只活几毫秒的孤儿（双 fork，连直接父进程都没人见过），外加赖着不走的
  rm -rf "${T:?}/state"
  MEM_WATCHDOG_TICK=1 "$PY" "$WATCHDOG" run > /dev/null 2> "$T/err" &
  local watchdog_pid=$!
  own_pids+=("$watchdog_pid")
  wait_until 50 grep -q "开始" "$T/err"
  sleep 0.5
  echo "(nohup $PY $T/hog.py $T hog2 --stubborn > /dev/null 2>&1 &)" >&9
  wait_until 100 test -s "$T/hog2.pid"
  hog=$(cat "$T/hog2.pid"); own_pids+=("$hog")
  expect "J8 nohup 双 fork 出去的孤儿也被杀，不理 SIGTERM 也没用" wait_until 80 is_gone "$hog"
  own_pids+=("$(cat "$T/late_child.pid" 2>/dev/null)")
  expect "J9 发信号之前记录已经落盘" grep -q "hog2" "$T/kills_at_term"
  expect "J10 宽限期里生的孩子一起收掉" wait_until 20 is_gone "$(cat "$T/late_child.pid")"
  expect "J11 常驻杀完还在跑" is_alive "$watchdog_pid"
  expect "J12 旁边的 sleep 始终没事" is_alive "$sleeper"
  check "J13 孤儿的归属没丢" "struck == [('R1', $hog)] and kills[0]['claude_pid'] == $claude"
  expect "J15 常驻期间，夹层的 python 和内层 claude 始终没事" is_alive "$middle"
  expect "J15 内层 claude 还活着" is_alive "$inner"
  exec 9>&-
}
if [ "${MEM_WATCHDOG_TEST_E2E:-1}" = 1 ]; then run_e2e 2>&1; else echo "（跳过端到端真杀）"; fi

echo "mem_watchdog: $pass 通过, $fail 失败"
[ "$fail" -eq 0 ]
