#!/usr/bin/env bash
# SessionStart hook（matcher: compact）：压缩一完成，输出两条提示 —— 声明压缩前的 context 读数作废；重申回复一律中文。
#
# 自动压缩排在 UserPromptSubmit hook 之后：explore_read_nudge.sh 先按压缩前的 usage 报了
# 「已过 400K」，Claude Code 随即压缩，这条提示原样进了压缩后的 context，主 loop 照着它劝 /handoff。
# 2026-11-04 实证：16:56:36 报 410K，16:56:38 自动压缩，压缩后第一次调用实际 87K。
# 那个 hook 运行时压缩还没发生，无从自我纠正，只能靠压缩后这一句作废。
# 手动 /compact 后下一条 prompt 的读数，由 explore_read_nudge.sh 在压缩边界处截断，不归这里管。
echo "[context-ceiling::hook-only] 刚完成压缩：压缩前的 context 读数作废，包括随触发压缩的那条 prompt 一起出现的 context-ceiling 提示，不要再据此建议 /handoff。之后的提示才反映压缩后的水位。"
# 压缩摘要整段英文，压缩后回复易漂成英文（漂移的 6 个 session 里 4 个发生在 compact 之后），在此重申 SOUL 的语言铁律。
echo "[lang::hook-only] 刚完成压缩：回复一律中文，含状态汇报和进度同步，只有产物本身（代码、commit message、英文文档）可以是英文。"
