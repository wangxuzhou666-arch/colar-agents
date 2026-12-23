#!/usr/bin/env bash
# 安装 / 卸载内存看门狗的 LaunchAgent（com.colar.mem-watchdog，常驻跑 scripts/mem_watchdog.py run）。
# 用法：bash install_mem_watchdog.sh [--dry-run] [--ref <提交或引用>] | --uninstall
#   --dry-run    装成空跑模式：照常判定、照常写击杀记录，不真杀。换模式就重跑一遍安装。
#   --ref        上线副本停在哪个提交，默认是开发仓的 origin/main。回退到旧提交、试还没合并的改动时用。
#   --uninstall  卸掉常驻项，上线副本留着。
#
# 常驻项跑的是上线副本（默认 ~/code/colar-agents-live，用 MEM_WATCHDOG_LIVE_DIR 改），不是开发目录。看门狗会自动杀进程，被杀后
#   launchd 又会拉起它，每次都加载磁盘上当时的代码；开发目录会切分支、会改到一半，直接跑它就是带着半成品杀进程，或者根本起不来。
# 更新：先在开发仓里 git fetch（本脚本不联网，只认开发仓此刻的 origin/main），再从开发仓或它的任一工作树里重跑本脚本。
#   空跑模式和 --ref 都不沿用上一次的，要就再带上。
# 副本里不要直接改代码：有没提交的改动时本脚本拒绝更新，也不替你清理。
# 装完等常驻进程真的拿到锁才算成功：launchctl bootstrap 只管登记，脚本起不来它照样返回 0。
set -euo pipefail

LABEL=com.colar.mem-watchdog
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"
LOG="$HOME/Library/Logs/colar-mem-watchdog.log"
START_WAIT_SEC="${MEM_WATCHDOG_START_WAIT:-15}"
LIVE_DIR="${MEM_WATCHDOG_LIVE_DIR:-$HOME/code/colar-agents-live}"
SCRIPT="$LIVE_DIR/scripts/mem_watchdog.py"
USAGE="用法：bash install_mem_watchdog.sh [--dry-run] [--ref <提交或引用>] | --uninstall"

refuse() { echo "没有安装：$1" >&2; exit 1; }

dry_run=0
should_uninstall=0
ref=refs/remotes/origin/main    # 不用本地 main：没人在本地更新它，会落后于已合并的提交
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) dry_run=1 ;;
    --ref) [ $# -ge 2 ] || { echo "$USAGE" >&2; exit 2; }
           ref="$2"; shift ;;
    --uninstall) should_uninstall=1 ;;
    *) echo "$USAGE" >&2; exit 2 ;;
  esac
  shift
done

if [ "$should_uninstall" = 1 ]; then
  launchctl bootout "$DOMAIN" "$PLIST" 2>/dev/null || true
  rm -f "$PLIST"
  echo "已卸载 $LABEL"
  [ ! -e "$LIVE_DIR" ] || echo "上线副本还在，没删：$LIVE_DIR"
  exit 0
fi

COMMON_DIR="$(git -C "$(dirname "$0")" rev-parse --path-format=absolute --git-common-dir)"
DEV_REPO="$(dirname "$COMMON_DIR")"
target=$(git -C "$DEV_REPO" rev-parse --verify --quiet "$ref^{commit}") ||
  refuse "$DEV_REPO 里找不到提交 ${ref}（本脚本要从开发仓或它的工作树里跑）"
git -C "$DEV_REPO" cat-file -e "${target}:scripts/mem_watchdog.py" 2>/dev/null ||
  refuse "$ref 指向的提交 ${target:0:7} 里没有 scripts/mem_watchdog.py（改动还没合进去，或者开发仓还没 git fetch？）"

if [ -e "$LIVE_DIR" ]; then
  live_origin=$(git -C "$LIVE_DIR" remote get-url origin 2>/dev/null) || live_origin="无"
  [ "$live_origin" = "$DEV_REPO" ] ||
    refuse "$LIVE_DIR 不是这个开发仓的 clone（它的 origin：${live_origin}；应为：${DEV_REPO}）"
  # 先赋值再判断：写进 [ ] 里的话，git status 自己失败会被当成「没有改动」
  live_changes=$(git -C "$LIVE_DIR" status --porcelain)
  [ -z "$live_changes" ] || refuse "上线副本 $LIVE_DIR 里有没提交的改动，先自己处理掉：
$live_changes"
  # 按提交号取，不按分支取：origin/main 在开发仓里是远端跟踪引用，普通的 git fetch 不会带过来
  git -C "$LIVE_DIR" fetch --quiet origin "$target"
  git -C "$LIVE_DIR" checkout --detach "$target"
else
  # --revision 一步到位：分成 clone 和 checkout 两步的话，中间断掉会留下一个「满是改动」的副本，之后每次安装都被上面拒绝
  # 关掉的是 git 对 detached HEAD 的那段提示：它鼓励在这里随手改、随手提交
  git -c advice.detachedHead=false clone --quiet --revision="$target" "$DEV_REPO" "$LIVE_DIR"
fi

mkdir -p "$(dirname "$PLIST")" "$(dirname "$LOG")"
cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string><string>$SCRIPT</string><string>run</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ProcessType</key><string>Interactive</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>MEM_WATCHDOG_DRY_RUN</key><string>$dry_run</string>
  </dict>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
PLIST
plutil -lint "$PLIST" >/dev/null
launchctl bootout "$DOMAIN" "$PLIST" 2>/dev/null || true
# 重装时旧的常驻进程可能还没退干净，这时 bootstrap 会报 I/O error，隔一秒再试
for attempt in 1 2 3 4 5; do
  launchctl bootstrap "$DOMAIN" "$PLIST" && break
  [ "$attempt" = 5 ] && exit 1
  sleep 1
done

mode="真杀"
[ "$dry_run" = 1 ] && mode="空跑（只记录不杀）"
for _ in $(seq "$START_WAIT_SEC"); do
  status_line=$(/usr/bin/python3 "$SCRIPT" status --top 0 2>/dev/null | head -1 || true)
  if [ "$status_line" = "常驻：在跑" ]; then
    echo "已安装并在跑：${LABEL}，模式：${mode}；上线副本 $LIVE_DIR 停在 $(git -C "$LIVE_DIR" rev-parse --short HEAD)；日志 ${LOG}"
    exit 0
  fi
  sleep 1
done
echo "登记了 ${LABEL}，但等了 ${START_WAIT_SEC}s 常驻进程没起来。日志末尾（${LOG}）：" >&2
tail -5 "$LOG" >&2 2>/dev/null || true
exit 1
