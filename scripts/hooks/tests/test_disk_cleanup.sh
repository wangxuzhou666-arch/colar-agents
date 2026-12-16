#!/usr/bin/env bash
# scripts/disk_cleanup.sh 的判别力自证：该删的删、不该删的一个不碰。
#
# 跑法：bash scripts/hooks/tests/test_disk_cleanup.sh
# 变异验证：CLEANUP=<改坏的副本> bash 本脚本。已验的变异：
#   is_stale 只看条目自身的 mtime（find -maxdepth 0）→「深处有新文件的旧目录保留」红；
#   窗口改回 find -mmin -N（把未来时间算「最近」）→「全旧的目录删掉」红；
#   pytest-of-* 不往下看一层、整个按条目判 →「旧的一轮删掉」红；去掉 [ ! -L "$tmp" ] →「tmp 是链接时不顺着删」红。
#   工作树段（2026-11-10）：wt rm 去掉 --export-ignored →「闲置带忽略文件的树拆掉」「被忽略文件先导出留底」红；
#   去掉常驻名单判断 →「常驻名单里的树不拆」红；去掉闲置判断 →「最近动过的树不拆」红。
#   变异副本要和 wt 放同一目录（脚本按自身目录找 wt）。
#   系统临时目录段：「只扫两种前缀」与 drop 的白名单 in_sys_tmp 是两道互为兜底的防线，单改坏任一道测试仍绿（另一道挡住），
#   两道一起放宽 →「别的应用的旧文件不碰」红。
set -u

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
CLEANUP=${CLEANUP:-$HERE/../../disk_cleanup.sh}
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
# 工作树段默认扫 ~/.wt：先把落点钉进临时目录，任何用例漏设都碰不到真实的树（2026-11-10 首版测试漏了，对真 ~/.wt 跑了 dry-run）
export WT_HOME="$T/no-wt" WT_EVIDENCE_HOME="$T/no-evidence"
# 系统临时目录段同理：默认是真的 /var/folders/…/T
S="$T/systmp"
export DISK_CLEANUP_SYS_TMP="$S"
pass=0
fail=0
expect() {
  local label="$1"; shift
  if "$@"; then pass=$((pass + 1)); else fail=$((fail + 1)); echo "FAIL: $label"; fi
}

build() {
  rm -rf "${T:?}/root" "${T:?}/elsewhere" "${T:?}/systmp"
  mkdir -p "$S/pytest-of-colar/pytest-7/t0" "$S/pytest-of-colar/pytest-8/t0" "$S/fabric-test-session-db-old" "$S/fabric-test-new" "$S/other-app-old"
  echo x > "$S/pytest-of-colar/pytest-7/t0/f"; echo x > "$S/pytest-of-colar/pytest-8/t0/f"
  echo x > "$S/fabric-test-session-db-old/f"; echo x > "$S/fabric-test-new/f"; echo x > "$S/other-app-old/f"
  find "$S" -exec touch -h -t 202601010000 {} +
  touch "$S/pytest-of-colar/pytest-8/t0/f" "$S/fabric-test-new/f"
  local R="$T/root" P="$T/root/a/tmp/pytest-of-colar"
  mkdir -p "$P/pytest-1/test_x0" "$P/pytest-2/test_y0" "$R/a/tmp/old-dir/deep" "$R/a/tmp/mixed-dir/deep" \
           "$R/a/other" "$T/elsewhere/victim"
  echo x > "$P/pytest-1/test_x0/f"; echo x > "$P/pytest-2/test_y0/f"
  echo x > "$R/a/tmp/old-dir/deep/f"; echo x > "$R/a/tmp/mixed-dir/deep/f"; echo x > "$R/a/tmp/mixed-dir/deep/new"
  echo x > "$R/a/tmp/old-dir/deep/future"; echo x > "$R/a/tmp/oldfile"; echo x > "$R/a/tmp/.hidden-old"; echo x > "$R/a/other/f"; echo x > "$T/elsewhere/victim/f"
  ln -s "$P/pytest-2" "$P/pytest-current"
  ln -s "$P/pytest-9" "$P/pytest-dangling"
  mkdir -p "$R/b"; ln -s "$T/elsewhere" "$R/b/tmp"
  # 先全部改旧，再把「新」的几个改回当下（目录 mtime 会被建子项刷新，所以最后统一改）
  find "$R" "$T/elsewhere" -exec touch -h -t 202601010000 {} +
  touch "$P/pytest-2/test_y0/f" "$R/a/tmp/mixed-dir/deep/new"
  touch -t 203304072333 "$R/a/tmp/old-dir/deep/future"   # 有的测试把 mtime 改到未来
}

run_cleanup() {
  ARTIFACTS_ROOT="$T/root" CLEAN_AGE_DAYS=2 DISK_CLEANUP_LOG="$T/log" DISK_CLEANUP_DOCKER=0 bash "$CLEANUP" "$@" >/dev/null 2>&1
}

R="$T/root"; P="$R/a/tmp/pytest-of-colar"

build
run_cleanup --dry-run
expect "dry-run 什么都不删" [ -e "$P/pytest-1" ] && [ -e "$R/a/tmp/oldfile" ] && [ -e "$R/a/tmp/old-dir" ]
expect "dry-run 也写日志" grep -q "dry-run" "$T/log"

build
run_cleanup; rc=$?
expect "正常退出（rc=${rc}）" [ "$rc" = 0 ]
expect "旧的一轮 pytest-1 删掉" [ ! -e "$P/pytest-1" ]
expect "新的一轮 pytest-2 保留" [ -e "$P/pytest-2/test_y0/f" ]
expect "有效的 pytest-current 保留" [ -L "$P/pytest-current" ]
expect "失效链接删掉" [ ! -L "$P/pytest-dangling" ]
expect "pytest-of-colar 本身保留" [ -d "$P" ]
expect "全旧的目录删掉（里面有未来时间的文件也照删）" [ ! -e "$R/a/tmp/old-dir" ]
expect "深处有新文件的旧目录保留" [ -e "$R/a/tmp/mixed-dir/deep/f" ]
expect "旧文件删掉" [ ! -e "$R/a/tmp/oldfile" ]
expect "旧的隐藏文件删掉" [ ! -e "$R/a/tmp/.hidden-old" ]
expect "tmp 以外的产物不碰" [ -e "$R/a/other/f" ]
expect "tmp 是链接时不顺着删" [ -e "$T/elsewhere/victim/f" ]
expect "日志有汇总" grep -q "删 " "$T/log"
expect "系统临时目录：旧的一轮 pytest 删掉" [ ! -e "$S/pytest-of-colar/pytest-7" ]
expect "系统临时目录：新的一轮 pytest 保留" [ -e "$S/pytest-of-colar/pytest-8/t0/f" ]
expect "系统临时目录：旧的 fabric-test-* 删掉" [ ! -e "$S/fabric-test-session-db-old" ]
expect "系统临时目录：新的 fabric-test-* 保留" [ -e "$S/fabric-test-new/f" ]
expect "系统临时目录：别的应用的旧文件不碰" [ -e "$S/other-app-old/f" ]

ARTIFACTS_ROOT="$T/root" CLEAN_AGE_DAYS=abc DISK_CLEANUP_LOG="$T/log" DISK_CLEANUP_DOCKER=0 bash "$CLEANUP" >/dev/null 2>&1; rc=$?
expect "CLEAN_AGE_DAYS 不合法就退出（rc=${rc}）" [ "$rc" = 1 ]

# ---- 第 3 段：~/.wt 闲置工作树 ----
G="$T/repo"; W="$T/wt"; EV="$T/evidence"
gitq() { git -c core.hooksPath=/dev/null -c user.name=t -c user.email=t@t "$@" >/dev/null 2>&1; }
build_wt() {
  rm -rf "${T:?}/repo" "${T:?}/wt" "${T:?}/evidence"
  mkdir -p "$G" "$W"
  gitq -C "$G" init -q
  echo tracked > "$G/f"; echo '*.gen' > "$G/.gitignore"
  gitq -C "$G" add f .gitignore; gitq -C "$G" commit -q -m init
  local t
  for t in idle ignored dirty recent keepme; do gitq -C "$G" worktree add -q --detach "$W/repo-$t" HEAD; done
  mkdir -p "$W/repo-orphan"; echo x > "$W/repo-orphan/f"
  echo gen > "$W/repo-ignored/out.gen"        # 被忽略、主仓没有同名文件 → 不可再生，要导出
  echo edited > "$W/repo-dirty/f"             # 未提交改动 → wt rm 必须拒
  find "$W" -exec touch -h -t 202601010000 {} +
  touch "$W/repo-recent/f"
}
run_wt_cleanup() {
  ARTIFACTS_ROOT="$T/none" WT_HOME="$W" WT_EVIDENCE_HOME="$EV" WT_KEEP="keepme" WT_IDLE_DAYS=3 WT_LSOF_GAP=0 \
    DISK_CLEANUP_LOG="$T/wtlog" DISK_CLEANUP_DOCKER=0 bash "$CLEANUP" "$@" >/dev/null 2>&1
}

build_wt
run_wt_cleanup --dry-run
expect "dry-run 一棵树都不拆" [ -d "$W/repo-idle" ] && [ -d "$W/repo-ignored" ]

build_wt
run_wt_cleanup; rc=$?
expect "工作树段正常退出（rc=${rc}）" [ "$rc" = 0 ]
expect "闲置干净的树拆掉" [ ! -e "$W/repo-idle" ]
expect "闲置带忽略文件的树拆掉" [ ! -e "$W/repo-ignored" ]
expect "被忽略文件先导出留底" [ -n "$(find "$EV" -name out.gen 2>/dev/null)" ]
expect "脏树不拆（wt rm 的门生效）" [ "$(cat "$W/repo-dirty/f")" = edited ]
expect "脏树的拒绝原因进日志" grep -q "没拆 $W/repo-dirty" "$T/wtlog"
expect "最近动过的树不拆" [ -d "$W/repo-recent" ]
expect "常驻名单里的树不拆" [ -d "$W/repo-keepme" ]
expect "没有 .git 的孤儿目录不碰" [ -e "$W/repo-orphan/f" ]
expect "汇总里有工作树计数" grep -q "工作树拆 2 棵、被拒 1 棵" "$T/wtlog"

WT_IDLE_DAYS=x ARTIFACTS_ROOT="$T/none" DISK_CLEANUP_LOG="$T/wtlog" DISK_CLEANUP_DOCKER=0 bash "$CLEANUP" >/dev/null 2>&1; rc=$?
expect "WT_IDLE_DAYS 不合法就退出（rc=${rc}）" [ "$rc" = 1 ]

echo "disk_cleanup: $pass 通过, $fail 失败"
[ "$fail" -eq 0 ]
