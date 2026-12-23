#!/usr/bin/env bash
# 安装 / 卸载内存看门狗的 LaunchAgent（com.colar.mem-watchdog，常驻跑 scripts/mem_watchdog.py run）。
# 用法：bash install_mem_watchdog.sh [--dry-run | --uninstall]
#   --dry-run    装成空跑模式：照常判定、照常写击杀记录，不真杀。换模式就重跑一遍安装。
#
# plist 里写的是**主工作树**的脚本路径（git 公共目录的上一级），不是调用者所在的树：写进 worktree 路径的话，树一拆看门狗就静默失效。
# 用 /bin/bash 起 Python，而不是直接写 /usr/bin/python3：脚本在 ~/Desktop 下，launchd 拉起的程序读那里要过系统的隐私授权，
#   授权记在 job 的起始程序头上，本机 /bin/bash 有（磁盘清理就是这么跑的）。末尾的 `; exit $?` 不能删，
#   否则 bash 会把自己 exec 成 Python，起始程序就换人了。
# 装完等常驻进程真的拿到锁才算成功：launchctl bootstrap 只管登记，脚本起不来它照样返回 0。
set -euo pipefail

LABEL=com.colar.mem-watchdog
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"
LOG="$HOME/Library/Logs/colar-mem-watchdog.log"
START_WAIT_SEC="${MEM_WATCHDOG_START_WAIT:-15}"

dry_run=0
case "${1:-}" in
  "") ;;
  --dry-run) dry_run=1 ;;
  --uninstall)
    launchctl bootout "$DOMAIN" "$PLIST" 2>/dev/null || true
    rm -f "$PLIST"
    echo "已卸载 $LABEL"
    exit 0 ;;
  *) echo "用法：bash install_mem_watchdog.sh [--dry-run | --uninstall]" >&2; exit 2 ;;
esac

COMMON_DIR="$(git -C "$(dirname "$0")" rev-parse --path-format=absolute --git-common-dir)"
SCRIPT="$(dirname "$COMMON_DIR")/scripts/mem_watchdog.py"
[ -f "$SCRIPT" ] || { echo "主工作树里没有 ${SCRIPT}（改动还没合进主树？）" >&2; exit 1; }

mkdir -p "$(dirname "$PLIST")" "$(dirname "$LOG")"
cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string><string>-c</string>
    <string>/usr/bin/python3 "\$0" run; exit \$?</string>
    <string>$SCRIPT</string>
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
    echo "已安装并在跑：$LABEL → ${SCRIPT}，模式：${mode}；日志 ${LOG}"
    exit 0
  fi
  sleep 1
done
echo "登记了 ${LABEL}，但等了 ${START_WAIT_SEC}s 常驻进程没起来。日志末尾（${LOG}）：" >&2
tail -5 "$LOG" >&2 2>/dev/null || true
exit 1
