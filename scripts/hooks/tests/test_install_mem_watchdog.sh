#!/usr/bin/env bash
# scripts/install_mem_watchdog.sh 的自证：plist 内容对不对、常驻没起来会不会谎报成功。
#
# 跑法：bash scripts/hooks/tests/test_install_mem_watchdog.sh
# 变异验证：INSTALLER=<改坏的副本> bash 本脚本；清单见 mem_watchdog_mutants.py。
# 绝不碰真的 launchd 和 ~/Library：launchctl 是桩，HOME 指到临时目录；桩没生效就直接退出。
# 桩只在 plist 写明空跑时才真的执行里面的命令（验证那串引号拼得对），真杀模式只假装占住锁。
set -u

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SCRIPTS=$HERE/../..
INSTALLER=${INSTALLER:-$SCRIPTS/install_mem_watchdog.sh}
T=$(cd "$(mktemp -d)" && pwd -P)
cleanup() {
  local pid
  for pid in $(cat "$T/pids" 2>/dev/null); do pkill -9 -P "$pid" 2>/dev/null; kill -9 "$pid" 2>/dev/null; done
  rm -rf "$T"
}
trap cleanup EXIT
unset MEM_WATCHDOG_DIR MEM_WATCHDOG_DRY_RUN
export HOME="$T/home" STUB_ROOT="$T" MEM_WATCHDOG_START_WAIT=6
PLIST="$HOME/Library/LaunchAgents/com.colar.mem-watchdog.plist"
mkdir -p "$T/stub" "$HOME"
cat > "$T/stub/launchctl" <<'EOF'
#!/bin/bash
echo "$*" >> "$STUB_ROOT/launchctl.log"
[ "$1" = bootstrap ] || exit 0
if [ -e "$STUB_ROOT/busy" ]; then rm "$STUB_ROOT/busy"; exit 5; fi
[ -e "$STUB_ROOT/never_starts" ] && exit 0
plist="$3"
if [ "$(plutil -extract EnvironmentVariables.MEM_WATCHDOG_DRY_RUN raw "$plist")" = 1 ]; then
  args=()
  for n in 0 1 2 3; do args+=("$(plutil -extract "ProgramArguments.$n" raw "$plist")"); done
  MEM_WATCHDOG_DRY_RUN=1 "${args[@]}" > "$STUB_ROOT/resident.log" 2>&1 &
else
  mkdir -p "$HOME/.cache/mem-watchdog"
  /usr/bin/python3 -c 'import fcntl,sys,time; f=open(sys.argv[1],"w"); fcntl.flock(f,fcntl.LOCK_EX); time.sleep(60)' \
    "$HOME/.cache/mem-watchdog/run.lock" > /dev/null 2>&1 &
fi
echo $! >> "$STUB_ROOT/pids"
EOF
chmod +x "$T/stub/launchctl"
export PATH="$T/stub:$PATH"
[ "$(command -v launchctl)" = "$T/stub/launchctl" ] || { echo "launchctl 桩没生效，不往下跑"; exit 1; }

pass=0
fail=0
expect() {
  local label="$1"; shift
  if "$@"; then pass=$((pass + 1)); else fail=$((fail + 1)); echo "FAIL: $label"; echo "   out: ${OUT:-<空>}"; fi
}
plist_value() { plutil -extract "$1" raw "$PLIST" 2>/dev/null; }
stop_residents() {
  local pid
  for pid in $(cat "$T/pids" 2>/dev/null); do pkill -9 -P "$pid" 2>/dev/null; kill -9 "$pid" 2>/dev/null; done
  rm -f "$T/pids"
}
install() { RC=0; OUT=$(bash "$@" 2>&1) || RC=$?; }

# 主仓 + 一棵工作树：安装从工作树里跑
MAIN="$T/repo"
TREE="$T/tree"
gitq() { git -c core.hooksPath=/dev/null -c user.name=t -c user.email=t@t "$@" > /dev/null 2>&1; }
mkdir -p "$MAIN/scripts"
gitq -C "$MAIN" init -q
cp "$INSTALLER" "$MAIN/scripts/install_mem_watchdog.sh"
gitq -C "$MAIN" add .; gitq -C "$MAIN" commit -q -m init
gitq -C "$MAIN" worktree add -q --detach "$TREE" HEAD

install "$TREE/scripts/install_mem_watchdog.sh"
expect "主树里还没有看门狗脚本时拒绝安装（rc=${RC}）" [ "$RC" = 1 -a ! -e "$PLIST" ]
cp "$SCRIPTS/mem_watchdog.py" "$SCRIPTS/heavy_slot.py" "$MAIN/scripts/"

install "$TREE/scripts/install_mem_watchdog.sh"
expect "常驻起来了才报成功（rc=${RC}）" [ "$RC" = 0 ]
expect "说清是真杀模式" grep -q "已安装并在跑.*真杀" <<< "$OUT"
expect "plist 指向主工作树，不是调用者所在的树" [ "$(plist_value ProgramArguments.3)" = "$MAIN/scripts/mem_watchdog.py" ]
expect "登录自启" [ "$(plist_value RunAtLoad)" = true ]
expect "被杀后自动拉起" [ "$(plist_value KeepAlive)" = true ]
expect "label 对" [ "$(plist_value Label)" = com.colar.mem-watchdog ]
expect "默认不是空跑" [ "$(plist_value EnvironmentVariables.MEM_WATCHDOG_DRY_RUN)" = 0 ]
expect "日志落 ~/Library/Logs" [ "$(plist_value StandardErrorPath)" = "$HOME/Library/Logs/colar-mem-watchdog.log" ]
expect "先卸旧的再装新的" grep -q "^bootout" "$T/launchctl.log"
stop_residents

install "$TREE/scripts/install_mem_watchdog.sh" --dry-run
expect "空跑模式装得上，plist 里的命令真能跑起来（rc=${RC}）" [ "$RC" = 0 ]
expect "空跑写进 plist" [ "$(plist_value EnvironmentVariables.MEM_WATCHDOG_DRY_RUN)" = 1 ]
expect "常驻进程自己也认空跑" grep -q "空跑" "$T/resident.log"
starter=$(cat "$T/pids")
expect "起始程序一直是 bash，没有被 exec 成 python" [ "$(ps -o comm= -p "$starter")" = /bin/bash ]
stop_residents

touch "$T/busy"
install "$TREE/scripts/install_mem_watchdog.sh"
expect "旧进程没退干净、第一次登记报错时会重试（rc=${RC}）" [ "$RC" = 0 ]
stop_residents

touch "$T/never_starts"
install "$TREE/scripts/install_mem_watchdog.sh"
expect "登记成功但常驻没起来 → 报失败，不谎报（rc=${RC}）" [ "$RC" = 1 ]
expect "失败时指出日志在哪" grep -q "colar-mem-watchdog.log" <<< "$OUT"
rm "$T/never_starts"

install "$TREE/scripts/install_mem_watchdog.sh" --dryrun
expect "参数写错就退出，不按真杀装（rc=${RC}）" [ "$RC" = 2 ]
install "$TREE/scripts/install_mem_watchdog.sh" --uninstall
expect "卸载删掉 plist（rc=${RC}）" [ "$RC" = 0 -a ! -e "$PLIST" ]

echo "install_mem_watchdog: $pass 通过, $fail 失败"
[ "$fail" -eq 0 ]
