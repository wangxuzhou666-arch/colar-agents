#!/usr/bin/env bash
# UserPromptSubmit：内存水位提醒。本机内存吃紧时往上下文里注入一行，叫会话这一轮别在本机直接起吃内存的任务；不吃紧就一个字都不输出。
#
# 为什么（2026-11-11 实证，Colar 当天拍板「起大任务前把关」）：一个会话在本机起了占 10G 的模型推理（16G 的机器），
#   同时还开着 8 个会话 + 浏览器 + VSCode，swap 用到 7G / 8G，load 冲到 36（8 核），整机卡住。那个会话自己看只是
#   「跑一条命令」，没有任何东西告诉它机器已经没余量。全机重任务槽（scripts/heavy_slot.py）有内存闸，但只有走它的任务才过闸，
#   而「这条命令吃不吃内存」没法从命令文本机械判定（python scripts/run_edit.py 看不出要 10G）——所以这里不拦命令，
#   只把读数和去处告诉会话，由它判断。
# 判据与 heavy_slot.py 的内存闸一致：kern.memorystatus_vm_pressure_level 不是 1（正常），或 kern.memorystatus_level
#   （空闲百分比）< MEM_WARN_FREE_PCT（默认 20，同 HEAVY_MIN_FREE_PCT）。压力等级 4（危急）时换成 ⛔ 措辞。
#   不拿 swap 已用量当判据（换出去的页压力过去后很久不回收，拿它判会一直响），只在提醒里带上读数。
# 局限：只在用户发话那一刻看一次。一轮很长、中途才吃紧的，要等下一轮才提醒；那段时间靠塔台的内存告警通知兜底。
# 自证测试：bash scripts/hooks/tests/test_memory_watermark.sh（MEMORY_WATERMARK_FAKE 注入「压力等级 空闲百分比 swap已用GB」）。
# 脚本自身异常一律静默退出 0，不阻断用户输入。

warn_free_pct="${MEM_WARN_FREE_PCT:-20}"
if [ -n "${MEMORY_WATERMARK_FAKE:-}" ]; then
  read -r pressure free_pct swap_gb <<< "$MEMORY_WATERMARK_FAKE"
else
  pressure=$(sysctl -n kern.memorystatus_vm_pressure_level 2>/dev/null)
  free_pct=$(sysctl -n kern.memorystatus_level 2>/dev/null)
  swap_gb=$(sysctl -n vm.swapusage 2>/dev/null | awk '{ for (i = 1; i < NF; i++) if ($i == "used") { v = $(i + 2); u = substr(v, length(v)); sub(/[KMG]$/, "", v); if (u == "G") v *= 1024; if (u == "K") v /= 1024; printf "%.1f", v / 1024 } }')
fi
case "$pressure" in ''|*[!0-9]*) exit 0 ;; esac
case "$free_pct" in ''|*[!0-9]*) exit 0 ;; esac
[ "$pressure" = 1 ] && [ "$free_pct" -ge "$warn_free_pct" ] && exit 0

reading="压力等级 ${pressure}（1 正常 / 2 警告 / 4 危急），空闲 ${free_pct}%${swap_gb:+，swap 已用 ${swap_gb}G}"
heavy_slot="python3 \$HOME/Desktop/colar-agents/scripts/heavy_slot.py"
advice="非跑不可：普通脚本走放行口 ${heavy_slot} admit --label <名> -- <命令>（不占槽，内存缓下来就放行）；多 worker 测试走重任务槽 ${heavy_slot} run --label <名> -- <命令>（排队，全机同时只跑一套）。这两个命令会自动把测试和检查分到工作机；别的命令只要只用到仓里的代码，在 -- 前面加 --anywhere 也能去。谁在占内存：塔台 http://127.0.0.1:4317 的占用排行"
if [ "$pressure" = 4 ]; then
  echo "[memory-watermark::hook-only] ⛔ 本机内存告急（${reading}）：这一轮不要在本机起任何吃内存的任务（模型推理 / 训练、多 worker 测试、Docker、无头浏览器），先告诉 Colar。${advice}"
else
  echo "[memory-watermark::hook-only] ⚠ 本机内存吃紧（${reading}）：这一轮别在本机直接起吃内存的任务（模型推理 / 训练、多 worker 测试、Docker、无头浏览器）。${advice}"
fi
exit 0
