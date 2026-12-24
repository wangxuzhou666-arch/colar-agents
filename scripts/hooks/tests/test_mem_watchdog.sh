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
unset MEM_WATCHDOG_TICK MEM_WATCHDOG_COOLDOWN MEM_WATCHDOG_DRY_RUN MEM_WATCHDOG_ONLY_CLAUDE_PID
# 用例里的占用都按上限 6G、下限 1G 写，和默认值无关；默认值本身由 M 那一节去掉这两个再验
export MEM_WATCHDOG_CAP_GB=6 MEM_WATCHDOG_CRIT_FLOOR_GB=1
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
# 动手那一轮的时刻（born / gone / becomes 用）：判定扫表 1 → 读占用 1.5 → 重扫 2 → 记录落盘 2.5 → 再扫 3 → SIGTERM 3.5 → 宽限后重扫 4 → SIGKILL 4.5

FAKE="$T/fake.json"
fake() {  # $1 帧列表（Python 表达式）；顺带清掉上一个用例的状态
  rm -rf "${T:?}/state" "$FAKE" "$FAKE.actions"
  "$PY" "$T/dsl.py" "$1" "$FAKE"
}
# 限时：改坏的副本可能死循环，超时被杀 = 用例转红，不会把整套测试挂住
limited() { perl -e 'alarm shift; exec @ARGV' "$@"; }
look() { RC=0; MEM_WATCHDOG_FAKE_FILE="$FAKE" limited 30 "$PY" "$WATCHDOG" once --top 99 "$@" > "$T/out.json" 2> "$T/err" || RC=$?; }
once() { look --kill "$@"; }
resident() { RC=0; MEM_WATCHDOG_FAKE_FILE="$FAKE" limited 30 "$PY" "$WATCHDOG" run > "$T/out.json" 2> "$T/err" || RC=$?; }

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
# 先记了「要杀」、后来才放弃的那一次：前一条不带 aborted，后一条带，两条同一个 id
is_retracted = len(kills) == 2 and kills[0]["aborted"] is None and bool(kills[1]["aborted"]) and kills[0]["id"] == kills[1]["id"]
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

fake '[F(base() + [P(130, 120, 90, "claude"), P(131, 130, 3)])]'; look
check "A13 内层 claude 只剩短名（扩展更新后）：还是 claude，不当成取不到路径的普通程序列出来" 'once["claude_pids"] == [100, 130] and not {120, 130} & (killable | exempt) and 131 in killable'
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
fake "[F($STUBBORN + [P(130, 121, 90, CLAUDE, born=4)]), F($STUBBORN + [P(130, 121, 90, CLAUDE)], now=9), F(base(), now=12)]"; resident
check "S1.5 宽限期里才拉起 claude：全家都不补 SIGKILL，补一条放弃记录，不弹通知" \
  'signals == [("SIGTERM", 121), ("SIGTERM", 700)] and is_retracted and "claude" in kills[1]["aborted"] and not notices'
fake "[F($STUBBORN + [P(130, 121, 90, CLAUDE, born=4)]), F($STUBBORN, now=9)]"; resident
check "S1.6 那个 claude 走了以后，还超限的照杀，算另一次击杀" '("SIGKILL", 121) in signals and len(notices) == 1 and len({kill["id"] for kill in kills}) == 2'
fake '[F(base(task_mb=9000) + [P(700, 121, 3), P(130, 121, 90, CLAUDE, born=3)])]'; once
check "S1.7 记录落盘之后、SIGTERM 之前拉起了 claude：一个信号都不发，补一条放弃记录，不弹通知" 'not actions and is_retracted and "claude" in kills[1]["aborted"]'
fake '[F(base(task_mb=9000, mcp_mb=8000) + [P(125, 121, 2, "/bin/bash", born=3), P(130, 125, 90, CLAUDE, born=3)])]'; once
check "S1.8 同上，隔着一层外壳也算；同一轮的另一个目标照杀" 'aborted == [121] and signaled == {111}'
# 目标听话退出了，它的一个孩子赖着不走、还拉起了 claude
HEIRS='[P(700, 121, 3, ignores_term=True), P(701, 121, 3, ignores_term=True)]'
fake "[F(base(task_mb=9500) + $HEIRS + [P(130, 700, 90, CLAUDE, born=4), P(131, 130, 3, born=4)]), F(base() + [P(700, 1, 9000)], now=20)]"; resident
check "S1.9 目标已退出、某个后代成了 claude 的祖先：只跳过它和那个会话，其余照杀，不算放弃；claude 走后它还能再处理" \
  '[pid for name, pid in signals if name == "SIGKILL"] == [701] and signals[-1] == ("SIGTERM", 700) and not signaled & {130, 131} and not aborted'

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
check "S3.2 记录落盘的工夫目标换了主人：不发，补一条放弃记录" 'not actions and is_retracted and "退出" in kills[1]["aborted"]'
fake "[F($(swap 3.5))]"; once
check "S3.7 最后一次扫表之后、SIGTERM 之前目标换了主人：不发" 'not signals'
fake '[F(base(task_mb=9000) + [P(700, 121, 3, gone=3.5), P(700, 1, 50, started=99, born=3.5)])]'; once
check "S3.3 后代在 SIGTERM 之前换了主人：只跳过它" 'signals == [("SIGTERM", 121)]'
fake "[F($(swap 4.5))]"; once
check "S3.4 SIGTERM 之后、SIGKILL 之前目标换了主人：不补 SIGKILL" 'signals == [("SIGTERM", 121)]'
fake "[F($STUBBORN + [P(701, 121, 3, ignores_term=True, gone=4.5), P(701, 1, 50, started=99, born=4.5)])]"; once
check "S3.5 后代在 SIGKILL 之前换了主人：只跳过它" 'sorted(signals) == [("SIGKILL", 121), ("SIGKILL", 700), ("SIGTERM", 121), ("SIGTERM", 700), ("SIGTERM", 701)]'
fake "[F($(swap 4) + [P(750, 121, 3, started=99, born=4)])]"; once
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
check "S5.7 目标的后代里有应用：它和它的子树不发信号，取不到路径的只跳过自己，其余照杀，不算放弃" 'signaled == {121, 703} and not aborted and struck == [("R1", 121)]'
fake '[F(base(task_mb=9000) + [P(702, 121, 3, "node", becomes=[3.5, dict(exe="/opt/homebrew/bin/node")])])]'; once
check "S5.10 扫表时取不到路径的后代，发信号那一刻又取得到了：仍按扫表时的样子跳过" 'signaled == {121}'
fake '[F([dict(p, ignores_term=True) if p["pid"] == 121 else p for p in base(task_mb=9000)] + [P(700, 121, 3, "/Applications/Numbers.app/Contents/MacOS/Numbers", born=4)])]'; once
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
fake '[F([dict(p, ignores_term=True) for p in base(task_mb=9000) + [P(700, 121, 8000), P(701, 700, 3)]])]'; once
check "C9 两个目标一个套着另一个：各记一条，每个进程每种信号只收一次" \
  'sorted(struck) == [("R1", 121), ("R1", 700)] and sorted(signals) == sorted((name, pid) for name in ("SIGTERM", "SIGKILL") for pid in (121, 700, 701))'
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

# ---- M 默认阈值：上限 8G，没有 R2 ----
status() { MEM_WATCHDOG_FAKE_FILE="$FAKE" "$PY" "$WATCHDOG" status 2>&1; }
defaults() { ( unset MEM_WATCHDOG_CAP_GB MEM_WATCHDOG_CRIT_FLOOR_GB; "$@" ); }
floor_only() { ( unset MEM_WATCHDOG_CAP_GB; export MEM_WATCHDOG_CRIT_FLOOR_GB=2; "$@" ); }
fake '[F(base(task_mb=7168))]'; defaults once
check "M1 不设上限：7G 的不杀" 'once["cap_gb"] == 8 and once["kills"] == [] and not kills and not signals'
fake '[F(base(task_mb=9216))]'; defaults once
check "M2 不设上限：9G 的杀" 'struck == [("R1", 121)] and signaled == {121}'
CRISIS='[F(base(task_mb=7168), pressure=4, free=3)]'
fake "$CRISIS"; defaults once
check "M3 不设下限：系统危急、最大的有 7G 也不杀，不留记录" 'once["pressure"] == 4 and once["kills"] == [] and not kills and not actions'
check "M4 不设下限：once 的 crit_floor_gb 是 null" 'once["crit_floor_gb"] is None'
fake '[F(base(task_mb=7168), pressure=4), F(base(task_mb=7168), pressure=4, now=60)]'; defaults resident
check "M5 不设下限：常驻同样不杀，每一轮都正常跑完" 'not kills and not actions and "这一轮出错" not in err'
check "M6 不设下限：启动日志说 R2 关、上限 8G" '"单进程上限 8G，R2（系统危急时杀最大的）关\n" in err'
fake "$CRISIS"
expect "M7 不设下限：status 说 R2 关、上限 8G" grep -q "^阈值.*单进程上限 8G，R2（系统危急时杀最大的）关$" <<< "$(defaults status)"
fake "$CRISIS"; floor_only once
check "M8 只设下限：R2 照旧生效，once 报出下限" 'struck == [("R2", 121)] and signaled == {121} and (once["cap_gb"], once["crit_floor_gb"]) == (8, 2)'
fake '[F(base(task_mb=2047), pressure=4)]'; floor_only resident
check "M9 只设下限：启动日志说 R2 开和下限；不到下限的不杀" '"单进程上限 8G，R2（系统危急时杀最大的）开，下限 2G\n" in err and not kills'
expect "M10 只设下限：status 说 R2 开和下限" grep -q "^阈值.*R2（系统危急时杀最大的）开，下限 2G$" <<< "$(floor_only status)"
fake '[F(base(task_mb=100), pressure=4)]'; MEM_WATCHDOG_CRIT_FLOOR_GB=0 once
check "M11 下限设成 0 是开着、不设下限，不是关" 'struck == [("R2", 121)] and once["crit_floor_gb"] == 0'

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
variant=0
for bad in MEM_WATCHDOG_CAP_GB=0 MEM_WATCHDOG_CAP_GB=6G MEM_WATCHDOG_TICK=0 MEM_WATCHDOG_DRY_RUN=true MEM_WATCHDOG_DRY_RUN= \
  MEM_WATCHDOG_ONLY_CLAUDE_PID= MEM_WATCHDOG_ONLY_CLAUDE_PID=0 MEM_WATCHDOG_ONLY_CLAUDE_PID=abc \
  MEM_WATCHDOG_CRIT_FLOOR_GB= MEM_WATCHDOG_CRIT_FLOOR_GB=1G MEM_WATCHDOG_CRIT_FLOOR_GB=-1; do
  variant=$((variant + 1))
  fake '[F(base(task_mb=9000))]'; : > "$T/out.json"
  ( export "${bad?}"; once; exit "$RC" ); rc=$?
  expect "F6.${variant} 旋钮不合法就退出、什么都不做：${bad}（rc=${rc}）" [ "$rc" = 2 ]
  check "F6.${variant} ${bad} 没有发信号" 'not actions'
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
kill_line() { printf '{%s"time": "T", "rule": "R1", "dry_run": false, "pid": 121, "footprint_gb": 8.79, "command": "x", "claude_pid": 100, "aborted": %s}\n' "$1" "$2"; }
{ kill_line '"id": "k1", ' null; kill_line '"id": "k1", ' '"半路放弃"'; } > "$T/state/kills.jsonl"
expect "H7 同一次击杀的两条在 status 里算一条，以后一条为准" [ "$(status | grep -cE "^击杀记录：共 1 条|R1（半路放弃）")" = 2 ]
{ kill_line '' null; kill_line '' '"半路放弃"'; } > "$T/state/kills.jsonl"
expect "H8 旧版本写的记录没有 id，各算一条" grep -q "^击杀记录：共 2 条" <<< "$(status)"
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

# 判别力全靠这条：改坏的副本要是把空串当「没设」就会去读真机，所以限定一个不存在的会话、不带 --kill
RC=0; MEM_WATCHDOG_FAKE_FILE= MEM_WATCHDOG_ONLY_CLAUDE_PID=99999999 "$PY" "$WATCHDOG" once > "$T/out.json" 2> "$T/err" || RC=$?
expect "F7 假数据文件设成空串：报错退出，不退回去读真机（rc=${RC}）" [ "$RC" = 2 ]
fake '[F(base(task_mb=9000))]'; mkdir -p "$T/empty_dir_home"
HOME="$T/empty_dir_home" MEM_WATCHDOG_DIR='' look
expect "F8.1 状态目录设成空串：报错退出，不写进默认目录（rc=${RC}）" [ "$RC" = 2 -a ! -e "$T/empty_dir_home/.cache" ]
( unset MEM_WATCHDOG_DIR; HOME="$T/empty_dir_home" look )
expect "F8.2 没设时照旧用 ~/.cache/mem-watchdog" [ -s "$T/empty_dir_home/.cache/mem-watchdog/kills.jsonl" ]

# ---- L 击杀边界 ----
APP=/Applications/Numbers.app/Contents/MacOS/Numbers
patched() {  # $1 进程表表达式 · $2 pid · $3 要覆盖的字段
  printf '[dict(p, %s) if p["pid"] == %s else p for p in %s]' "$3" "$2" "$1"
}
HUGE_TASK='base(task_mb=9000)'

# L1 原地 exec：pid 和启动时间都不变
fake "[F($(patched "$HUGE_TASK" 121 'becomes=[2.5, dict(exe=CLAUDE)]'))]"; once
check "L1.1 记录落盘之后目标 exec 成 claude：一个信号都不发，补一条写明原因的放弃记录" 'not actions and is_retracted and "目标自己" in kills[1]["aborted"]'
fake "[F($(patched "$HUGE_TASK + [P(700, 121, 3)]" 121 "becomes=[1.5, dict(exe='$APP')]"))]"; once
check "L1.2 重扫时目标已经是受保护应用：它的孩子也不杀，只留一条放弃记录" 'not actions and aborted == [121] == [kill["pid"] for kill in kills] and "目标自己" in kills[0]["aborted"]'
for becomes in 'CLAUDE' "'$APP'"; do
  fake "[F($HUGE_TASK + [P(700, 121, 3, becomes=[3.5, dict(exe=$becomes)])])]"; once
  check "L1.3 后代在 SIGTERM 之前 exec 成 ${becomes##*/}：不发给它" '("SIGTERM", 121) in signals and 700 not in signaled'
  fake "[F($(patched "$HUGE_TASK + [P(700, 121, 3, ignores_term=True, becomes=[4.5, dict(exe=$becomes)])]" 121 'ignores_term=True'))]"; once
  check "L1.4 后代在 SIGKILL 之前 exec 成 ${becomes##*/}：不补给它" 'sorted(signals) == [("SIGKILL", 121), ("SIGTERM", 121), ("SIGTERM", 700)]'
  fake "[F($(patched "$HUGE_TASK + [P(700, 121, 3)]" 121 "becomes=[3.5, dict(exe=$becomes)]"))]"; once
  check "L1.5 最后一次扫表之后目标 exec 成 ${becomes##*/}：连后代一个信号都不发，补放弃记录，不弹通知" 'not actions and is_retracted'
  fake "[F($(patched "$HUGE_TASK + [P(700, 121, 3, ignores_term=True)]" 121 "ignores_term=True, becomes=[4.5, dict(exe=$becomes)]"))]"; once
  check "L1.6 SIGKILL 前一刻目标 exec 成 ${becomes##*/}：连后代都不补，补放弃记录，不弹通知" \
    'signals == [("SIGTERM", 121), ("SIGTERM", 700)] and is_retracted and not notices'
done

# L2 别的用户的进程只用来连父子关系
ROOT='P(99, 121, 3, "sudo", link_only=True)'
fake "[F($HUGE_TASK + [$ROOT, P(130, 99, 90, CLAUDE), P(131, 130, 3)])]"; once
check "L2.1 两个 claude 之间隔着 sudo：中间的脚本和外壳仍是内层会话的祖先" 'not kills and not signals and not killable & {99, 120, 121} and 131 in killable'
fake "[F($HUGE_TASK + [P(99, 121, 3, 'sudo', link_only=True, born=2), P(130, 99, 90, CLAUDE, born=2)])]"; once
check "L2.2 下手前隔着 sudo 冒出 claude：整个放弃" 'aborted == [121] and not actions'
fake "[F($HUGE_TASK + [$ROOT, P(701, 99, 3)])]"; once
check "L2.3 穿过 sudo 的后代跟着目标处理，sudo 自己不发信号、不进任何名单" 'signaled == {121, 701} and not {99, 701} & (killable | exempt) and 99 not in exempt'
fake "[F($HUGE_TASK + [P(99, 121, 3, 'claude', link_only=True)])]"; once
check "L2.4 别的用户名下的 claude 一样护住祖先，但不当会话根" 'not kills and not signals and once["claude_pids"] == [100]'
fake "[F(base() + [P(99, 100, 9000, 'sudo', link_only=True)], pressure=4)]"; once
check "L2.5 claude 直接拉起的别的用户的进程：不读占用、不可杀" 'not kills and not signals and 99 not in killable | exempt'
LAUNCHD='P(0, 0, 0, "kernel_task", link_only=True), P(1, 0, 0, "launchd", link_only=True)'
fake "[F(base() + [$LAUNCHD]), F(without(base(), 120, 121, 122) + [$LAUNCHD, P(121, 1, 9000)], now=2)]"; resident
check "L2.6 launchd 在表里时孤儿照认，记录里不把它列成祖先" 'struck == [("R1", 121)] and kills[0]["claude_pid"] == 100 and kills[0]["ancestors"] == []'

# L4 启动时间早于父进程的不是它的孩子
TORN='base() + [P(300, 120, 10, started=9000), P(301, 300, 9000, started=200)]'
fake "[F($TORN)]"; once
check "L4.1 孩子比父进程老（父 pid 复用）：不算后代" 'not kills and not signals and 301 not in killable'
fake "[F($(patched "$TORN" 301 'footprint_mb=10')), F(base() + [P(301, 1, 9000, started=200)], now=2)]"; resident
check "L4.2 读到过一次假亲子关系，不会因此记成孤儿" 'not kills and not signals'
NEWER_TASK="$(patched "$HUGE_TASK" 121 'started=500')"
fake "[F($NEWER_TASK + [P(700, 121, 3, started=200), P(99, 121, 3, 'sudo', link_only=True), P(701, 99, 3, started=200)])]"; once
check "L4.3 击杀范围里同样丢掉比目标还老的「孩子」，隔着别的用户的进程也一样" 'signaled == {121}'
OLD_PARENT='base() + [P(125, 120, 2, "/bin/zsh", started=500)]'
fake "[F($OLD_PARENT), F($OLD_PARENT + [P(126, 125, started=200)], forked=[125]), F($OLD_PARENT + [P(126, 1, 9000, started=200)], now=2)]"; resident
check "L4.4 fork 时看到的比父进程老的不记" 'not kills and not signals'
fake '[F(base()), F(base() + [P(511, 1, started=5, listed_under=120)], forked=[120]), F(base() + [P(511, 1, 9000, started=5)], now=2)]'; resident
check "L4.5 列名单后 pid 换了主人（父进程对不上）的不记" 'not kills and not signals'
fake '[F(base() + [P(123, 120)]), F(without(base(), 120, 121, 122) + [P(120, 1, started=99), P(123, 120, 9000)], now=2)]'; resident
check "L4.6 见过的后代，父 pid 被别人拿走后仍按孤儿认" 'struck == [("R1", 123)]'

# L5 中途出错，目标不能从此免杀；补过 SIGKILL 的不重复处理
TWO_STUBBORN="$(patched "$(patched 'base(task_mb=9000, mcp_mb=8000)' 121 'ignores_term=True')" 111 'ignores_term=True')"
fake "[F($TWO_STUBBORN, notify_fails=True)]"; resident
check "L5.1 通知发不出去不耽误补刀：两个目标都补到了" '{("SIGKILL", 111), ("SIGKILL", 121)} <= set(signals) and "这一轮出错" in err'
STUBBORN_TASK="$(patched "$HUGE_TASK" 121 'ignores_term=True')"
fake "[F($STUBBORN_TASK, scan_fails=4), F($STUBBORN_TASK, now=60)]"; resident
check "L5.2 宽限期后读不到进程表：下一轮重新处理" 'signals == [("SIGTERM", 121), ("SIGTERM", 121), ("SIGKILL", 121)]'
fake "[F($STUBBORN_TASK, scan_fails=3), F($STUBBORN_TASK, now=60)]"; resident
check "L5.3 记录落盘后读不到进程表：没复查过就不发信号，下一轮重新处理" 'signals == [("SIGTERM", 121), ("SIGKILL", 121)] and len(kills) == 2'
LINGERING="$(patched "$HUGE_TASK" 121 'ignores_term=True, lingers=True')"
fake "[F($LINGERING), F($LINGERING, now=5)]"; resident
check "L5.4 补过 SIGKILL、内存还没放完的：下一轮不重复记录、不重复发信号" 'struck == [("R1", 121)] and signals == [("SIGTERM", 121), ("SIGKILL", 121)]'

# L6 ppid 成环
fake "[F($(patched 'base(task_mb=9000)' 100 'ppid=121'))]"; once
expect "L6.1 claude 的祖先链成环：照常返回（rc=${RC}）" [ "$RC" = 0 ]
fake "[F($(patched 'base()' 10 'ppid=1') + [P(0, 0, 0, 'kernel_task', link_only=True), P(1, 0, 0, 'launchd', link_only=True)])]"; once
expect "L6.2 pid 0 的父进程是它自己：照常返回（rc=${RC}）" [ "$RC" = 0 ]
fake "[F($(patched "$HUGE_TASK + [P(700, 121, 3)]" 121 'becomes=[1.5, dict(ppid=700)]'))]"; once
expect "L6.3 重扫读到撕裂的 ppid、目标和后代成环：照常返回（rc=${RC}）" [ "$RC" = 0 ]
check "L6.3 环里每个进程只处理一次" 'sorted(signals) == [("SIGTERM", 121), ("SIGTERM", 700)]'

# 直接调里面的函数：跑法 inspect <限时秒数> <脚本>，脚本里 module 就是被测的那份
inspect() {
  { cat <<'PYEOF'
import importlib.util, itertools, json, os, sys
from pathlib import Path
sys.path.append(os.path.dirname(os.path.abspath(sys.argv[1])))      # 它要 import 同目录的 heavy_slot
spec = importlib.util.spec_from_file_location("mem_watchdog", sys.argv[1])
module = importlib.util.module_from_spec(spec); sys.modules["mem_watchdog"] = module; spec.loader.exec_module(module)
P, GB = module.Process, module.GB
class Table:
    """只有一张进程表的系统；要动手的用例再往上加。"""
    def __init__(self, *processes): self.table = {process.pid: process for process in processes}
    def processes(self): return dict(self.table)
    def process(self, pid): return self.table.get(pid)
    def own_pid(self): return -1
def watchdog(system, directory="."):
    return module.Watchdog(module.Config(2, 6 * GB, GB, 10, False, None), system, Path(directory))
PYEOF
    echo "$2"; } > "$T/inspect.py"
  limited "$1" "$PY" "$T/inspect.py" "$WATCHDOG" "$T"
}
inspect 8 '
A, B = P(11, 12, 1, "/bin/zsh"), P(12, 11, 1, "/bin/bash")
module.LiveSystem = lambda: Table(A, B)
assert module.nearest_claude(11) is None and module.nearest_claude(99) is None
module.LiveSystem = lambda: Table(A, P(12, 13, 1, "/bin/bash"), P(13, 13, 1, "/x/claude"))
assert module.nearest_claude(11).pid == 13 and module.nearest_claude(13).pid == 13
'
expect "L6.4 认自己的 claude 时父链成环：照常返回" [ $? = 0 ]
# 归属往下分配的循环没有防环：每个进程只有一个父进程，起点都不在环里，转不起来。穷举 3 个进程的所有接法钉住这一点，含父进程是自己
inspect 30 '
kinds = [("/x/claude", False), ("/Applications/A.app/Contents/MacOS/A", False), ("/bin/zsh", False), ("sudo", True)]
for ppids, starts, exes, is_known in itertools.product(itertools.product(range(4), repeat=3), itertools.product((1, 2), repeat=3),
                                                       itertools.product(kinds, repeat=3), (False, True)):
    table = Table(*(P(pid, ppid, 0 if link_only else started, exe, link_only)
                    for pid, ppid, started, (exe, link_only) in zip((1, 2, 3), ppids, starts, exes)))
    dog = watchdog(table)
    dog._owners = {process.identity: (99, 1) for process in table.table.values() if is_known}
    dog.observe()
'
expect "L6.5 任意接法的进程表（成环、父进程是自己、启动时间相等），扫一遍都能返回" [ $? = 0 ]
inspect 8 '
app = P(800, 1, 1, "/Applications/A.app/Contents/MacOS/A")
table = Table(app); dog = watchdog(table); dog.observe()
assert dog._apps == {app.identity}
del table.table[800]; dog.observe()
assert not dog._apps
'
expect "L10.7 应用退出后从登记里清掉，不会一直攒着" [ $? = 0 ]

# L11 一条很长的进程链、谁都不理 SIGTERM：工作量随链长线性增长。数函数调用次数，不看钟
inspect 60 '
class Chain(Table):
    def __init__(self, length):
        super().__init__(P(100, 1, 1, "/x/claude"), *(P(1000 + n, 999 + n if n else 100, 2 + n, "/bin/python3") for n in range(length)))
        self.now, self.reads, self.sent = 0, 0, []
    def process(self, pid):
        self.reads += 1
        return super().process(pid)
    def footprint(self, process): return 9 * GB if process.pid == 1000 else 1
    def command(self, process): return process.exe
    def pressure(self): return 1, 50
    def notify(self, *_): pass
    def clock(self): return self.now
    def pause(self, seconds): self.now += seconds
    def send_signal(self, pid, signum): self.sent.append((pid, int(signum)))
def cost(length):
    system, calls = Chain(length), 0
    def count(frame, event, _):
        nonlocal calls
        calls += event == "call" and frame.f_code.co_filename == module.__file__
    dog = watchdog(system, sys.argv[2])
    sys.setprofile(count); dog.run_round(); sys.setprofile(None)
    assert sorted(system.sent) == sorted((1000 + n, signum) for n in range(length) for signum in (9, 15)), "每个进程该恰好收到一次 TERM、一次 KILL"
    return calls, system.reads
(small_calls, small_reads), (large_calls, large_reads) = cost(50), cost(200)
print("   链长 50：%d 次调用 %d 次读进程；链长 200：%d 次调用 %d 次读进程" % (small_calls, small_reads, large_calls, large_reads))
assert large_calls < 5 * small_calls and large_reads < 5 * small_reads, "链长 4 倍，工作量该在 4 倍上下"
' > "$T/cost" 2>&1
cost_rc=$?      # 先存下来：下面标签里的命令替换会把 $? 盖掉
expect "L11.1 击杀的工作量随链长线性增长，每个进程每种信号只收一次（$(tail -n 1 "$T/cost")）" [ "$cost_rc" = 0 ]

# L7 从会话里手工跑时看门狗自己也是后代
fake '[F(base() + [P(900, 120, 9000)], pressure=4, own_pid=900)]'; once
check "L7.1 看门狗自己最大、系统危急：不在可杀集合里" 'not kills and not signals and killable == {110, 111, 120, 121, 122}'
fake '[F(base(task_mb=9000) + [P(900, 121, 3)], own_pid=900)]'; once
check "L7.2 看门狗是目标的后代：不给自己发信号" 'signaled == {121}'

# L8 受保护应用是边界：经它开出来的整棵子树都不算会话的
IDE="base() + [P(800, 120, 300, '$APP'), P(801, 800, 2, '/bin/zsh')]"
fake "[F($IDE + [P(802, 801, 9000)], pressure=4)]"; MEM_WATCHDOG_CRIT_FLOOR_GB=8 once
check "L8.1 应用终端里手工跑的东西不可杀" 'not kills and not signals and not {801, 802} & killable and 800 in exempt'
fake "[F($IDE + [P(130, 801, 90, CLAUDE), P(131, 130, 9000)])]"; once
check "L8.2 应用里的 claude 仍单独认，它的后代照常可杀" 'struck == [("R1", 131)] and kills[0]["claude_pid"] == 130'
fake "[F(base() + [P(800, 120, 300, '$APP')]), F($IDE, forked=[800]), F(base() + [P(801, 1, 9000)], now=2)]"; resident
check "L8.3 fork 时经应用看到的不记，应用退出后也不杀" 'not kills and not signals'
fake "[F($IDE), F(base() + [P(801, 1, 9000)], now=2)]"; resident
check "L8.4 整表扫描经应用看到的同样不记" 'not kills and not signals'
fake "[F($(patched "$HUGE_TASK + [P(700, 121, 3, ignores_term=True)]" 121 "ignores_term=True, becomes=[4, dict(exe='$APP')]"))]"; once
check "L8.5 宽限期里目标变成应用：它和它的子进程都不补 SIGKILL，补放弃记录，不弹通知" \
  'sorted(signals) == [("SIGTERM", 121), ("SIGTERM", 700)] and is_retracted and "目标自己" in kills[1]["aborted"] and not notices'
fake "[F($STUBBORN_TASK + [P(700, 121, 3, '$APP', born=4), P(701, 700, 3, born=4)])]"; once
check "L8.6 宽限期里才开的应用，它的子进程不补 SIGKILL" 'signals == [("SIGTERM", 121), ("SIGKILL", 121)]'

fake "[F($(patched "$HUGE_TASK" 120 "becomes=[1.5, dict(exe='$APP')]"))]"; once
check "L8.7 重扫时目标的上层已经是应用：放弃并留记录" 'not actions and aborted == [121] == [kill["pid"] for kill in kills]'
fake "[F($(patched "$HUGE_TASK" 120 "becomes=[2.5, dict(exe='$APP')]"))]"; once
check "L8.8 记录落盘的工夫目标的上层变成应用：不发信号，补放弃记录" 'not actions and is_retracted and "上层" in kills[1]["aborted"]'
fake "[F($(patched "$STUBBORN_TASK" 120 "becomes=[4, dict(exe='$APP')]"))]"; once
check "L8.9 宽限期里目标的上层变成应用：不补 SIGKILL，补放弃记录，不弹通知" 'signals == [("SIGTERM", 121)] and is_retracted and "上层" in kills[1]["aborted"] and not notices'
MIDDLE_APP="$(patched "$(patched "$HUGE_TASK + [P(700, 121, 3, ignores_term=True), P(701, 700, 3, ignores_term=True)]" 121 'ignores_term=True')" 700 "becomes=[4, dict(exe='$APP')]")"
fake "[F($MIDDLE_APP)]"; once
check "L8.10 宽限期里中间的后代变成应用：它和它身后的不补，目标照补，不算放弃" \
  '[pid for name, pid in signals if name == "SIGKILL"] == [121] and not aborted and len(notices) == 1'

# L10 应用运行中，包被挪走（内核报的路径跟着走）或删掉（只剩短名）
TRASHED=/U/.Trash/Numbers.app/Contents/MacOS/Numbers
OPEN_APP="base() + [P(800, 120, 300, '$APP'), P(801, 800, 2, '/bin/zsh'), P(802, 801, 5)]"
variant=0
for moved in "$TRASHED" Numbers; do
  variant=$((variant + 1))
  fake "[F($OPEN_APP), F($(patched "$OPEN_APP" 800 "exe='$moved', footprint_mb=9000"), pressure=4, now=2)]"; resident
  check "L10.1.$variant 应用本体超限加系统危急也不杀：路径变成 $moved" 'not kills and not signals'
  fake "[F($OPEN_APP), F($(patched "$(patched "$OPEN_APP" 800 "exe='$moved'")" 802 'footprint_mb=9000'), pressure=4, now=2)]"; resident
  check "L10.2.$variant 经它开出来的子树仍不可杀：路径变成 $moved" 'not kills and not signals'
  fake "[F($OPEN_APP), F($(patched "$OPEN_APP" 800 "exe='$moved'") + [P(803, 800, 3)], forked=[800], now=1), F(base() + [P(803, 1, 9000)], now=2)]"; resident
  check "L10.3.$variant 挪走之后它再 fork 的孩子不记，它退出后也不杀：路径变成 $moved" 'not kills and not signals'
done
UNSEEN_SHELL="base() + [P(800, 120, 3, '/bin/zsh')]"
fake "[F($UNSEEN_SHELL), F(base() + [P(800, 120, 300, '$APP')], forked=[800], now=1), F(base() + [P(800, 120, 9000, '$TRASHED')], now=2)]"; resident
check "L10.4 只在 fork 那一刻见过它是应用，随后被挪走：不杀" 'not kills and not signals'
fake "[F($OPEN_APP), F(base() + [P(800, 120, 9000, started=99)], now=2)]"; resident
check "L10.5 应用退出后同一个 pid 给了别的程序：照杀" 'struck == [("R1", 800)] and signaled == {800}'
fake "[F($OPEN_APP), F($(patched "$OPEN_APP" 800 "exe='/opt/homebrew/bin/helper', footprint_mb=9000"), now=2)]"; resident
check "L10.6 应用包里的启动器 exec 到包外：仍受保护（已知限制，漏杀方向）" 'not kills and not signals'
LAUNCHER="base() + [P(130, 120, 90, '$APP')]"
fake "[F($LAUNCHER), F($(patched "$LAUNCHER" 130 'exe=CLAUDE') + [P(131, 130, 9000)], now=2)]"; resident
check "L10.8 应用包里的启动器 exec 成 claude：按 claude 算，它名下的照管" 'struck == [("R1", 131)] and kills[0]["claude_pid"] == 130 and signaled == {131}'
fake "[F($LAUNCHER), F($(patched "$LAUNCHER" 130 'exe=CLAUDE') + [P(131, 130)], forked=[130], now=1), F(base() + [P(131, 1, 9000)], now=2)]"; resident
check "L10.9 同上，它 fork 的孩子照记，成了孤儿也管" 'struck == [("R1", 131)] and kills[0]["claude_pid"] == 130'

# L9 once 默认只看
fake "[F($HUGE_TASK)]"; look
check "L9.1 once 不带开关：照常判定和记录，不发信号" 'struck == [("R1", 121)] and not actions and kills[0]["dry_run"] is True and once["dry_run"] is True'
fake "[F($HUGE_TASK)]"; MEM_WATCHDOG_DRY_RUN=0 look
check "L9.2 环境变量写 0 也不能让不带开关的 once 动手" 'not actions'
fake "[F($HUGE_TASK)]"; look --kill --dry-run
check "L9.3 --kill 和 --dry-run 同时给：不杀" 'not actions'
fake "[F($HUGE_TASK)]"; MEM_WATCHDOG_DRY_RUN=1 look --kill
check "L9.4 环境变量空跑压过 --kill" 'not actions'
fake "[F($HUGE_TASK)]"; MEM_WATCHDOG_DRY_RUN=0 look --kill
check "L9.5 --kill 真杀" 'signaled == {121} and once["dry_run"] is False'

# ---- I 真机读数（只读，不杀） ----
"$PY" - "$WATCHDOG" "$T/mapped" <<'PYEOF'
import importlib.util, mmap, os, subprocess, sys, time
sys.path.append(os.path.dirname(os.path.abspath(sys.argv[1])))      # 它要 import 同目录的 heavy_slot
spec = importlib.util.spec_from_file_location("mem_watchdog", sys.argv[1])
module = importlib.util.module_from_spec(spec); sys.modules["mem_watchdog"] = module; spec.loader.exec_module(module)
system = module.LiveSystem()
me = system.process(os.getpid())
assert me.ppid == os.getppid() and "ython" in me.exe, me
assert system.own_pid() == os.getpid()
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
assert system.process(1) is None, "读不到详情的 root 进程不该当普通进程读出来"
table = system.processes()
launchd = table[1]
assert launchd.link_only and launchd.ppid == 0 and launchd.exe == "launchd" and launchd.started == 0, launchd
assert not table[os.getpid()].link_only and table[os.getpid()].ppid == os.getppid(), table[os.getpid()]
assert child.pid not in table, "已退出的不该以任何形式留在表里"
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
  "$PY" "$WATCHDOG" once --kill > "$T/out.json" 2> "$T/err"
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
