#!/usr/bin/env bash
# scripts/install_mem_watchdog.sh 的自证：上线副本停在哪个提交、什么时候拒绝更新、plist 内容对不对、常驻没起来会不会谎报成功。
#
# 跑法：bash scripts/hooks/tests/test_install_mem_watchdog.sh
# 变异验证：INSTALLER=<改坏的副本> bash 本脚本；清单见 mem_watchdog_mutants.py。
# 绝不碰真的 launchd、~/Library 和 ~/code：launchctl 是桩，HOME 指到临时目录，开发仓是现建的小仓；桩没生效就直接退出。
# 桩只在 plist 写明空跑时才真的执行里面的命令（验证从副本里起得来、import 得到 heavy_slot），真杀模式只假装占住锁。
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
unset MEM_WATCHDOG_DIR MEM_WATCHDOG_DRY_RUN MEM_WATCHDOG_LIVE_DIR
# 从 git 钩子里跑时这几个会漏进来，下面的 git 命令就全打到真仓上了
unset GIT_DIR GIT_INDEX_FILE GIT_WORK_TREE GIT_COMMON_DIR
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
  for n in $(seq 0 $(($(plutil -extract ProgramArguments raw "$plist") - 1))); do
    args+=("$(plutil -extract "ProgramArguments.$n" raw "$plist")")
  done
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

# 开发仓的替身。本地 main、origin/main、当前检出的分支故意各停在不同提交，当前检出的脚本是坏的：装错了来源立刻看得出来。
DEV="$T/repo"
TREE="$T/tree"
LIVE="$HOME/code/colar-agents-live"
OTHER="$T/other"
gitq() { git -c core.hooksPath=/dev/null -c user.name=t -c user.email=t@t "$@" > /dev/null 2>&1; }
# commit_dev <说明>：提交开发仓里现有的改动，打印提交号
commit_dev() { gitq -C "$DEV" add -A; gitq -C "$DEV" commit -m "$1"; git -C "$DEV" rev-parse HEAD; }
set_origin_main() { gitq -C "$DEV" update-ref refs/remotes/origin/main "$1"; }
head_of() { git -C "$1" rev-parse HEAD 2>/dev/null; }
launchctl_calls() { wc -l < "$T/launchctl.log" 2>/dev/null || echo 0; }
# refused <副本目录> <应停在的提交>：退出码 1，副本没挪，plist 没重写，launchd 没碰
remember() { PLIST_BEFORE=$(cat "$PLIST" 2>/dev/null); CALLS_BEFORE=$(launchctl_calls); }
refused() {
  [ "$RC" = 1 ] && [ "$(head_of "$1")" = "$2" ] && [ "$(cat "$PLIST" 2>/dev/null)" = "$PLIST_BEFORE" ] &&
    [ "$(launchctl_calls)" = "$CALLS_BEFORE" ]
}

mkdir -p "$DEV/scripts"
gitq init -b main "$DEV"
cp "$INSTALLER" "$DEV/scripts/install_mem_watchdog.sh"
NO_SCRIPT=$(commit_dev no-script)
cp "$SCRIPTS"/{mem_watchdog,heavy_slot,worker_bid,worker_route}.py "$DEV/scripts/"
mkdir "$DEV/scripts/hooks"; cp "$SCRIPTS"/hooks/{heavy_task_check,shell_segments}.py "$DEV/scripts/hooks/"
LOCAL_MAIN=$(commit_dev local-main)
gitq -C "$DEV" checkout --detach
echo 1 > "$DEV/release"; MERGED=$(commit_dev merged)
gitq -C "$DEV" checkout -b feat/wip main
echo 'raise SystemExit("开发目录里的半成品")' > "$DEV/scripts/mem_watchdog.py"
WIP=$(commit_dev wip)
gitq -C "$DEV" worktree add --detach "$TREE" HEAD
[ "$(printf '%s\n' "$NO_SCRIPT" "$LOCAL_MAIN" "$MERGED" "$WIP" | sort -u | wc -l)" -eq 4 ] ||
  { echo "替身仓没建好，不往下跑"; exit 1; }

# ---- 新建副本 ----
set_origin_main "$NO_SCRIPT"
install "$TREE/scripts/install_mem_watchdog.sh"
expect "目标提交里没有看门狗脚本时拒绝，不建副本（rc=${RC}）" [ "$RC" = 1 -a ! -e "$PLIST" -a ! -e "$LIVE" -a ! -e "$T/launchctl.log" ]
expect "说清是缺脚本" grep -q "没有 scripts/mem_watchdog.py" <<< "$OUT"

set_origin_main "$MERGED"
install "$TREE/scripts/install_mem_watchdog.sh"
expect "常驻起来了才报成功（rc=${RC}）" [ "$RC" = 0 ]
expect "说清是真杀模式" grep -q "已安装并在跑.*真杀" <<< "$OUT"
expect "说清副本在哪、停在哪个提交" grep -qF "$LIVE 停在 $(git -C "$DEV" rev-parse --short "$MERGED")" <<< "$OUT"
expect "副本停在 origin/main，不是本地 main 或当前检出的分支" [ "$(head_of "$LIVE")" = "$MERGED" ]
expect "副本不挂在任何分支上" [ "$(git -C "$LIVE" rev-parse --abbrev-ref HEAD)" = HEAD ]
expect "plist 指向上线副本，不是开发仓或工作树" [ "$(plist_value ProgramArguments.1)" = "$LIVE/scripts/mem_watchdog.py" ]
expect "plist 直接起系统 Python 跑 run" [ "$(plist_value ProgramArguments.0) $(plist_value ProgramArguments.2) $(plist_value ProgramArguments)" = "/usr/bin/python3 run 3" ]
expect "plist 里没有别的地方提到开发仓或工作树" [ "$(grep -cF -e "$DEV" -e "$TREE" "$PLIST")" = 0 ]
expect "登录自启" [ "$(plist_value RunAtLoad)" = true ]
expect "被杀后自动拉起" [ "$(plist_value KeepAlive)" = true ]
expect "label 对" [ "$(plist_value Label)" = com.colar.mem-watchdog ]
expect "默认不是空跑" [ "$(plist_value EnvironmentVariables.MEM_WATCHDOG_DRY_RUN)" = 0 ]
expect "日志落 ~/Library/Logs" [ "$(plist_value StandardErrorPath)" = "$HOME/Library/Logs/colar-mem-watchdog.log" ]
expect "先卸旧的再装新的" grep -q "^bootout" "$T/launchctl.log"
stop_residents

install "$TREE/scripts/install_mem_watchdog.sh" --dry-run
expect "空跑模式装得上，从副本里真能跑起来（rc=${RC}）" [ "$RC" = 0 ]
expect "空跑写进 plist" [ "$(plist_value EnvironmentVariables.MEM_WATCHDOG_DRY_RUN)" = 1 ]
expect "常驻进程自己也认空跑" grep -q "空跑" "$T/resident.log"
expect "跑起来以后副本还是干净的，不会挡住下次更新" [ -z "$(git -C "$LIVE" status --porcelain)" ]
stop_residents

# ---- 更新副本 ----
# 新提交要在副本建好之后再造：本地 clone 会把开发仓当时的对象全带走，先造好就验不出更新时有没有去取
gitq -C "$DEV" checkout --detach "$MERGED"
echo 2 > "$DEV/release"; MERGED_NEXT=$(commit_dev merged-next)
gitq -C "$DEV" checkout feat/wip
set_origin_main "$MERGED_NEXT"
install "$TREE/scripts/install_mem_watchdog.sh"
expect "origin/main 往前走了，重装就更新副本（rc=${RC}）" [ "$RC" = 0 -a "$(head_of "$LIVE")" = "$MERGED_NEXT" ]
expect "副本里的文件也跟着换了" [ "$(cat "$LIVE/release")" = 2 ]
stop_residents
install "$TREE/scripts/install_mem_watchdog.sh" --ref main
expect "--ref 盖过默认值，按开发仓里的引用解析（rc=${RC}）" [ "$RC" = 0 -a "$(head_of "$LIVE")" = "$LOCAL_MAIN" ]
stop_residents

remember
install "$TREE/scripts/install_mem_watchdog.sh" --ref no-such-ref
expect "--ref 找不到时拒绝，什么都不动（rc=${RC}）" refused "$LIVE" "$LOCAL_MAIN"
install "$TREE/scripts/install_mem_watchdog.sh" --ref "$NO_SCRIPT"
expect "副本已存在时，目标提交缺脚本照样拒绝（rc=${RC}）" refused "$LIVE" "$LOCAL_MAIN"

echo "# 手改" >> "$LIVE/scripts/heavy_slot.py"
install "$TREE/scripts/install_mem_watchdog.sh"
expect "副本有没提交的改动时拒绝更新（rc=${RC}）" refused "$LIVE" "$LOCAL_MAIN"
expect "手改的内容原样还在" [ "$(tail -1 "$LIVE/scripts/heavy_slot.py")" = "# 手改" ]
expect "说清是因为有没提交的改动" grep -q "没提交的改动" <<< "$OUT"
expect "列出改动的文件" grep -q "scripts/heavy_slot.py" <<< "$OUT"
gitq -C "$LIVE" checkout -- .
touch "$LIVE/scripts/json.py"
install "$TREE/scripts/install_mem_watchdog.sh"
expect "副本里多出没跟踪的文件也算改动（rc=${RC}）" refused "$LIVE" "$LOCAL_MAIN"
rm "$LIVE/scripts/json.py"

# 隔了一层镜像的 clone：目标提交它也取得到，只有核对 origin 才拦得住
gitq clone --mirror "$DEV" "$T/mirror"
gitq clone --revision="$LOCAL_MAIN" "$T/mirror" "$OTHER"
MEM_WATCHDOG_LIVE_DIR="$OTHER" install "$TREE/scripts/install_mem_watchdog.sh"
expect "副本的 origin 不是这个开发仓时拒绝（rc=${RC}）" refused "$OTHER" "$LOCAL_MAIN"
expect "说清 origin 是谁" grep -qF "origin：$T/mirror" <<< "$OUT"
mkdir "$T/plain"; echo keep > "$T/plain/file"
MEM_WATCHDOG_LIVE_DIR="$T/plain" install "$TREE/scripts/install_mem_watchdog.sh"
expect "副本位置上是个普通目录时拒绝，里面的东西不动（rc=${RC}）" [ "$RC" = 1 -a "$(cat "$T/plain/file")" = keep ]

# ---- 登记与等待 ----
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
install "$TREE/scripts/install_mem_watchdog.sh" --dry-run --ref
expect "--ref 后面没跟东西也算参数写错（rc=${RC}）" [ "$RC" = 2 ]
install "$TREE/scripts/install_mem_watchdog.sh" --uninstall
expect "卸载删掉 plist（rc=${RC}）" [ "$RC" = 0 -a ! -e "$PLIST" ]
expect "卸载不删上线副本" [ "$(head_of "$LIVE")" = "$MERGED_NEXT" ]
expect "卸载时提一句副本还在" grep -qF "没删：$LIVE" <<< "$OUT"

echo "install_mem_watchdog: $pass 通过, $fail 失败"
[ "$fail" -eq 0 ]
