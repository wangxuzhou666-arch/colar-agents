#!/usr/bin/env bash
# memory_watermark.sh 的判别力自证：正常 → 零输出；压力警告或空闲低于提醒线 → ⚠；压力危急 → ⛔；读数坏 → 静默。
# 跑法：bash scripts/hooks/tests/test_memory_watermark.sh
# 变异验证：HOOK=<把 -ge 改成 -gt 的副本> → 「空闲正好等于提醒线不提醒」转红；去掉危急分支 →「压力危急」转红；
#   把 && 改成 || →「压力正常但空闲不足」转红；把 admit 和 run 对调 →「普通脚本指向」「多 worker 测试指向」「去处说明一致」转红。
set -u
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
HOOK=${HOOK:-$HERE/../memory_watermark.sh}
pass=0
fail=0
expect() {
  local label="$1"; shift
  if "$@"; then pass=$((pass + 1)); else fail=$((fail + 1)); echo "FAIL: $label"; fi
}
run() { MEMORY_WATERMARK_FAKE="$1" MEM_WARN_FREE_PCT=20 bash "$HOOK" < /dev/null; }

expect "正常时零输出" [ -z "$(run '1 65 2.9')" ]
expect "空闲正好等于提醒线不提醒" [ -z "$(run '1 20 0.0')" ]
out=$(run '1 19 3.0')
expect "压力正常但空闲不足也提醒（${out}）" grep -q "⚠ 本机内存吃紧（压力等级 1.*空闲 19%" <<< "$out"
out=$(run '2 40 6.7')
expect "压力警告提醒，带 swap 读数（${out}）" grep -q "⚠ 本机内存吃紧（压力等级 2.*swap 已用 6.7G" <<< "$out"
expect "普通脚本指向放行口 admit（${out}）" grep -qE "普通脚本走[^；]*heavy_slot\.py admit --label" <<< "$out"
expect "多 worker 测试指向重任务槽 run（${out}）" grep -qE "多 worker 测试走[^；]*heavy_slot\.py run --label" <<< "$out"
expect "路径留给会话的 shell 展开，不在 hook 里展开（${out}）" grep -qF 'python3 $HOME/Desktop' <<< "$out"
out=$(run '4 8 7.5')
expect "压力危急强提醒（${out}）" grep -q "⛔ 本机内存告急" <<< "$out"
expect "压力危急时去处说明一致（${out}）" grep -qE "普通脚本走[^；]*admit.*多 worker 测试走[^；]*run" <<< "$out"
out=$(run '2 40')
expect "没有 swap 读数时照常提醒、不留空括号（${out}）" grep -q "空闲 40%）" <<< "$out"
expect "压力读数坏时静默" [ -z "$(run 'abc 40 1.0')" ]
expect "空闲读数坏时静默" [ -z "$(run '2 xx 1.0')" ]
MEMORY_WATERMARK_FAKE='4 5 7.9' bash "$HOOK" < /dev/null >/dev/null; rc=$?
expect "任何情况都 exit 0（rc=${rc}）" [ "$rc" = 0 ]
# 真实读数路径：不注入时不能报错，输出要么为空要么是一行提醒
real=$(bash "$HOOK" < /dev/null 2>&1); rc=$?
expect "真实读数 exit 0（rc=${rc}）" [ "$rc" = 0 ]
expect "真实读数输出为空或一行提醒（${real}）" [ -z "$real" -o "$(grep -c 'memory-watermark::hook-only' <<< "$real")" = 1 ]

echo "memory_watermark: $pass 通过, $fail 失败"
[ "$fail" -eq 0 ]
