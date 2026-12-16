#!/usr/bin/env bash
# 每日磁盘清理（LaunchAgent com.colar.disk-cleanup 每天 04:30 跑；安装见 scripts/install_disk_cleanup.sh）。
#
# 为什么（2026-11-07 19:58 磁盘写满，Colar 2026-11-08 拍板「自动清 + 每天跑」）：
#   各会话把 TMPDIR 设到 ~/artifacts/<任务>/tmp，pytest 在每个目录各留最近 3 轮，没人清就一直攒——27 处共约 49G，
#   几天就攒出来，所以按天清、不按周。Docker 构建缓存同样只涨不降（当时 17.7G）。
#
# 清什么（只有这两样，别的一律不碰）：
#   1. ~/artifacts/*/tmp/ 下 CLEAN_AGE_DAYS（默认 2）天内没有任何文件被改过的条目。pytest-of-* 往下看一层，按每一轮
#      pytest-N 单独判（正在跑的那一轮有新文件，不会被删）；失效的 pytest-current 链接一并清。
#      「没改过」看条目里**所有**文件的 mtime，不只看目录本身：目录的 mtime 只随直接子项增删变，深处在写它不变。
#   1b. 系统临时目录（getconf DARWIN_USER_TEMP_DIR，即 /var/folders/…/T）里的 pytest-of-*（同上，按每一轮判）和 fabric-test-*。
#      没把 TMPDIR 指到 ~/artifacts 的会话，pytest 残留落在这里（2026-11-10 实测 12.1G、另有约 1.6 万个 fabric-test-session-* 目录）。
#      这里还住着别的应用的临时文件，所以只认这两种前缀，其余一概不碰。
#   2. Docker 开着时：docker builder prune -f --reserved-space 5gb（不带 -a，保留 5G cache；bash_pitfall_guard 规则 8
#      给的安全替代——本机有钉死 digest、无法复原的本地镜像，镜像一律不碰）。Docker 没开不启动它。
#   3. ~/.wt 下闲置的 worktree（2026-11-10 Colar 拍板「闲置 3 天自动拆 + 被忽略文件导出留底再拆」）。
#      为什么：拆树只在有人记得 wt rm 时发生——~/.wt 10-14 清过一次，11-10 又长回 32 棵、磁盘只剩 40G。
#      拆什么：WT_IDLE_DAYS（默认 3）天内没有任何文件被改过、且目录名不以「-<常驻名>」结尾的登记 worktree。
#      怎么拆：cd 进它所属的主仓跑 `wt rm <树> --export-ignored`。wt rm 的门照旧生效——脏树 / 游离提交 / 有进程在用 /
#        不是本仓登记的 worktree 一律拒绝（exit 2），拒绝原因写进日志等 Colar 拍板；被 git 忽略又不可再生的文件
#        （docs/index.html 这类生成物，几乎每棵树都有，不放开这道门就一棵也拆不掉）先导出到 ~/fabric-evidence/ 再拆。
#      常驻名单 WT_KEEP：织锦线级常驻树（织锦 CLAUDE.md「工作流拆线」R1）+ deploy（prepare-clean-worktree.sh 常驻复用）
#        + nightly（夜间门 runner）。**新开常驻线要把名字加进来**，否则闲置 3 天会被当临时树拆（分支不删，wt new 可重建）。
#      不碰：没有 .git 文件的目录（孤儿归 wt gc）、非目录条目。
# 不碰：~/artifacts 里 tmp 以外的产物、镜像。
#
# 用法：bash disk_cleanup.sh [--dry-run]   环境：ARTIFACTS_ROOT（默认 ~/artifacts）· CLEAN_AGE_DAYS（2）·
#       DISK_CLEANUP_LOG（默认 ~/Library/Logs/colar-disk-cleanup.log）· DISK_CLEANUP_DOCKER=0 跳过 Docker ·
#       DISK_CLEANUP_SYS_TMP（默认 getconf DARWIN_USER_TEMP_DIR；设为空跳过 1b）· WT_HOME（默认 ~/.wt）· WT_IDLE_DAYS（3）· WT_KEEP（空格分隔的常驻名）· DISK_CLEANUP_WT=0 跳过工作树
# 自证测试：bash scripts/hooks/tests/test_disk_cleanup.sh
set -u

DRY_RUN=0
[ "${1:-}" = "--dry-run" ] && DRY_RUN=1
ROOT="${ARTIFACTS_ROOT:-$HOME/artifacts}"
AGE_DAYS="${CLEAN_AGE_DAYS:-2}"
LOG="${DISK_CLEANUP_LOG:-$HOME/Library/Logs/colar-disk-cleanup.log}"
case "$AGE_DAYS" in ''|*[!0-9]*) echo "disk-cleanup: CLEAN_AGE_DAYS=$AGE_DAYS 不是非负整数" >&2; exit 1 ;; esac
SYS_TMP="${DISK_CLEANUP_SYS_TMP-$(getconf DARWIN_USER_TEMP_DIR 2>/dev/null)}"
SYS_TMP="${SYS_TMP%/}"
WT_ROOT="${WT_HOME:-$HOME/.wt}"
WT_IDLE="${WT_IDLE_DAYS:-3}"
WT_KEEP="${WT_KEEP:-dataarch capability showroom pattern orchestration deploy nightly}"
WT_BIN="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/wt"
case "$WT_IDLE" in ''|*[!0-9]*) echo "disk-cleanup: WT_IDLE_DAYS=$WT_IDLE 不是非负整数" >&2; exit 1 ;; esac
# 「最近」= 过去 AGE_DAYS 天到未来 1 天这个窗口。不能用 find -mmin -N：它把未来时间也算「最近」，而有的测试会把文件
# mtime 改到未来（2026-11-08 实测：织锦 test_gc_default_report_* 把 fabric_images 改到 2033 年，整个 7.2G 的 basetemp 永远清不掉）。
since=$(date -v-"${AGE_DAYS}"d '+%Y-%m-%d %H:%M:%S' 2>/dev/null || date -d "-${AGE_DAYS} days" '+%Y-%m-%d %H:%M:%S')
until=$(date -v+1d '+%Y-%m-%d %H:%M:%S' 2>/dev/null || date -d '+1 day' '+%Y-%m-%d %H:%M:%S')
mkdir -p "$(dirname "$LOG")"

removed=0
removed_kb=0
free_gb() { df -Pk "$HOME" | awk 'NR==2 {printf "%d", $4 / 1048576}'; }
before_gb=$(free_gb)

is_stale() {  # is_stale <路径> [起点]：条目里（含自身）没有任何东西的 mtime 落在 [起点, 明天] 窗口里；起点默认 $since
  [ -z "$(find "$1" -newermt "${2:-$since}" ! -newermt "$until" -print 2>/dev/null | head -n 1)" ]
}

in_sys_tmp() {  # in_sys_tmp <路径>：在系统临时目录的 pytest-of-*/ 之下，或是 fabric-test-* 条目；SYS_TMP 为空时一律否
  [ -n "$SYS_TMP" ] || return 1
  case "$1" in
    "$SYS_TMP"/pytest-of-*/?*|"$SYS_TMP"/fabric-test-?*) return 0 ;;
    *) return 1 ;;
  esac
}

drop() {  # drop <路径>：只删 $ROOT/<任务>/tmp/ 之下和 in_sys_tmp 认的东西，路径不对就拒绝（变量被写坏时不能被引到别处）
  case "$1" in
    "$ROOT"/*/tmp/?*) ;;
    *) in_sys_tmp "$1" || { echo "disk-cleanup: 拒绝删除 tmp 之外的路径：$1" >&2; return 1; } ;;
  esac
  local kb
  kb=$(du -sk "$1" 2>/dev/null | awk '{print $1}')
  if [ "$DRY_RUN" = 1 ]; then
    echo "  [dry-run] 会删 $1（${kb:-0}KB）"
  else
    rm -rf "$1"
  fi
  removed=$((removed + 1))
  removed_kb=$((removed_kb + ${kb:-0}))
}

sweep_pytest_runs() {  # sweep_pytest_runs <pytest-of-* 目录>：按每一轮 pytest-N 单独判（正在跑的那一轮有新文件，不删）
  local run
  for run in "$1"/*; do
    if [ -L "$run" ]; then
      [ -e "$run" ] || drop "$run"          # 失效的 pytest-current
    elif [ -e "$run" ] && is_stale "$run"; then
      drop "$run"
    fi
  done
}

for tmp in "$ROOT"/*/tmp; do
  [ -d "$tmp" ] && [ ! -L "$tmp" ] || continue
  for entry in "$tmp"/* "$tmp"/.[!.]*; do
    [ -e "$entry" ] || [ -L "$entry" ] || continue
    case "$(basename "$entry")" in
      pytest-of-*)
        [ -d "$entry" ] && [ ! -L "$entry" ] || { is_stale "$entry" && drop "$entry"; continue; }
        sweep_pytest_runs "$entry" ;;
      *)
        is_stale "$entry" && drop "$entry" ;;
    esac
  done
done

if [ -n "$SYS_TMP" ] && [ -d "$SYS_TMP" ] && [ ! -L "$SYS_TMP" ]; then
  for entry in "$SYS_TMP"/pytest-of-* "$SYS_TMP"/fabric-test-*; do
    [ -e "$entry" ] || [ -L "$entry" ] || continue
    case "$(basename "$entry")" in
      pytest-of-*) [ -d "$entry" ] && [ ! -L "$entry" ] && sweep_pytest_runs "$entry" ;;
      *)           is_stale "$entry" && drop "$entry" ;;
    esac
  done
fi

wt_removed=0
wt_refused=0
wt_since=$(date -v-"${WT_IDLE}"d '+%Y-%m-%d %H:%M:%S' 2>/dev/null || date -d "-${WT_IDLE} days" '+%Y-%m-%d %H:%M:%S')

is_resident() {  # is_resident <目录名>：以「-<常驻名>」结尾
  local name
  for name in $WT_KEEP; do
    case "$1" in *-"$name") return 0 ;; esac
  done
  return 1
}

# 主仓在 ~/Desktop（iCloud）下的 worktree，git 一读到被换成 dataless 占位的对象就挂住不返回（2026-11-10 实测：
# ~/Desktop/twotrack 的树上 git log 挂了 27 分钟）。macOS 没有 timeout(1)，用自带 perl 的 alarm：exec 后计时器保留，到点 SIGALRM 杀掉。
with_timeout() {  # with_timeout <秒> <命令...>
  perl -e 'alarm shift; exec @ARGV or die "exec: $!\n"' "$@"
}

retire_tree() {  # retire_tree <树>：在它所属的主仓里过 wt rm --export-ignored；被拒就把原因记进日志
  local tree="$1" common main out rc
  common=$(with_timeout 60 git -C "$tree" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) || {
    echo "  跳过 ${tree}：60 秒内 git 读不出它的仓（主仓在 iCloud 占位里？坏掉的 worktree？）" >> "$LOG"
    wt_refused=$((wt_refused + 1)); return; }
  main=$(dirname "$common")
  if [ "$DRY_RUN" = 1 ]; then
    echo "  [dry-run] 会试拆 ${tree}（主仓 ${main}，门不过就不拆）"
    return
  fi
  # 900 秒：wt rm 的 lsof 采样 + 导出要几十秒，留足余量；真挂住时多半卡在拆树之前的门（git status 读占位对象）
  out=$(cd "$main" && with_timeout 900 bash "$WT_BIN" rm "$tree" --export-ignored 2>&1)
  rc=$?
  if [ "$rc" = 0 ]; then
    wt_removed=$((wt_removed + 1))
    echo "  拆了 ${tree}" >> "$LOG"
  else
    wt_refused=$((wt_refused + 1))
    # 拒绝原因只留首行（wt 的第一行就是「拒绝 —— 为什么」），后面是建议命令
    echo "  没拆 ${tree}（rc=${rc}）：$(printf '%s\n' "$out" | grep -m1 -E '拒绝|没有|失败|错误' || printf '%s\n' "$out" | head -n 1)" >> "$LOG"
  fi
}

if [ "${DISK_CLEANUP_WT:-1}" = 1 ]; then
  for tree in "$WT_ROOT"/*; do
    [ -d "$tree" ] && [ ! -L "$tree" ] && [ -f "$tree/.git" ] || continue
    is_resident "$(basename "$tree")" && continue
    is_stale "$tree" "$wt_since" && retire_tree "$tree"
  done
fi

docker_note="Docker 未开，跳过"
if [ "${DISK_CLEANUP_DOCKER:-1}" = 1 ] && command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  if [ "$DRY_RUN" = 1 ]; then
    docker_note="[dry-run] 会跑 docker builder prune -f --reserved-space 5gb"
  else
    docker_note="builder prune：$(docker builder prune -f --reserved-space 5gb 2>&1 | tail -n 1)"
  fi
fi

after_gb=$(free_gb)
summary="$(date '+%Y-%m-%d %H:%M:%S') 删 ${removed} 项 ≈ $((removed_kb / 1048576))G（${ROOT}/*/tmp + 系统临时目录的 pytest-of-* / fabric-test-*，${AGE_DAYS} 天未动）；工作树拆 ${wt_removed} 棵、被拒 ${wt_refused} 棵（${WT_ROOT}，${WT_IDLE} 天未动，被拒原因见上方日志）；${docker_note}；磁盘剩 ${before_gb}G → ${after_gb}G"
[ "$DRY_RUN" = 1 ] && summary="[dry-run] $summary"
echo "$summary"
echo "$summary" >> "$LOG"
