#!/usr/bin/env bash
# PreToolUse(*) 机械硬停 —— 每个在跑的 subagent，上下文到 400K 就只许收尾、不许继续干活。
#
# 规则（Colar 2026-10-26 拍板：「之后所有的 subagent 都是强制 400k 上下文停止 + SOUL 完全不管用，做成 hook」）：
#   400K 是大模型 smart zone 的界限（过线推理质量下降），2026-10-11 起已是 SOUL / memory 文本规则
#   （feedback_subagent_resume_context_cap.md），但文本杠杆实测无效：2026-10-26 同一 session 连续 6 个
#   subagent 结束时停在 520K–731K。subagent_resume_guard 只管「续派」，管不到一次派出去就一路跑超线的 agent。
#   按 SOUL Tool-Call Discipline「机械 → hook」判据，只能 hook 硬拦。
#
# 判定（只对 subagent；主 loop 不归本 hook 管，它有 explore_read_nudge）：
#   - 上下文 < 软线                 → 放行，零输出
#   - 软线 ≤ 上下文 < 硬线          → 放行，经 additionalContext 给 subagent 注入「现在收尾」警告（每次调用都注入）
#   - 上下文 ≥ 硬线                 → exit 2 拦截（stderr = HARD STOP 文案），除了收尾白名单：
#       · 交付报告的工具：SubagentHandback / StructuredOutput（拦了它交接报告就送不回调用方）
#       · Bash 且整条命令只由这些简单命令组成：git status · git diff --stat · git add <paths> ·
#         git commit … · git stash [push …]；可带 git -C <repo> / --no-pager，可前置 cd <repo>，
#         只能用 && / ; / 换行 连接。管道、||、&、重定向（单独 2>&1 除外）、$(…)、`…`、变量展开、
#         VAR=… 前缀、git -c、交互式 -p/-i/-e、其他任何命令 → 都拦（宁误拦勿漏放）。
#         唯一认的命令替换：Claude Code 标准提交写法 -m "$(cat <<'EOF' … EOF )"（定界符带引号 = 正文纯字面量）。
#       白名单放行时照样注入 HARD STOP 文案，提醒它这是收尾不是继续。
#   - 阈值：SUBAGENT_CTX_SOFT / SUBAGENT_CTX_HARD（默认 350000 / 400000；非法值回落默认并记日志）。
#     环境变量从 Claude Code 进程继承（shell 或 settings.json 的 env 块）。
#
# 实测依据（2026-10-26，本仓 subagent 里临时挂 PreToolUse/PostToolUse 探针抓了一条真实 payload，抓完即摘）：
#   - stdin 字段：session_id · transcript_path · cwd · scratchpad_dir · prompt_id · permission_mode ·
#     agent_id · agent_type · effort · hook_event_name · tool_name · tool_input · tool_use_id。
#     本 hook 只依赖：agent_id（仅 subagent 内触发时存在 —— 判「是不是 subagent」就靠它）·
#     session_id · transcript_path（subagent 里也是【主会话】的 <项目目录>/<session_id>.jsonl）·
#     tool_name · tool_input.command。
#     主 loop 没有 agent_id 的旁证：subagent_resume_guard 的 debug.jsonl 里 205 次判定，192 次 caller=main。
#   - subagent transcript：<项目目录>/<session_id>/subagents/agent-<agent_id>.jsonl（workflow 起的在
#     subagents/workflows/<wf_id>/ 下）—— 定位与上下文口径逐字沿用 subagent_resume_guard：
#     最后一条非 <synthetic> assistant 记录的 input_tokens + cache_read_input_tokens + cache_creation_input_tokens，
#     只读文件尾 256KB（找不到再放大到 4MB）。
#   - 时序：PreToolUse 触发时，本次 tool_use 所在的 assistant 记录【还没】写进 transcript（PostToolUse 时才有）。
#     所以读到的是上一条已落盘记录：同一条消息前面有 text/thinking block 时 usage 相同；否则是上一轮，
#     滞后最多一个 tool_result 的体积。软线留 50K 余量就是为这个。
#   - 回注机制：PreToolUse 的 stdout JSON {"hookSpecificOutput":{"hookEventName":"PreToolUse",
#     "additionalContext":…}} 会以「PreToolUse:<Tool> hook additional context: …」送进 subagent 上下文（探针实测）；
#     exit 2 的 stderr 作为拦截原因送给模型（同仓其他 guard 实测）。不设 permissionDecision，不绕过正常权限流程。
#
# fail-open：找不到 transcript / agent_id 形状不对 / stdin 解析失败 / python 异常 → 一律放行，并记一行日志。
#   日志：~/.claude/state/subagent-context-cap/debug.jsonl（warn / block / wind-down / skip+原因；普通放行不记），
#   超 512KB 轮转成 .1。SUBAGENT_CTX_CAP_STATE_DIR 可改落点（测试用）。
# 性能：payload 里没有 "agent_id" 字样直接 exit 0（主 loop 不起 python）；subagent 路径实测见测试 T 组，目标 < 100ms。
# 判定器：同目录 subagent_context_cap.py。自证测试：bash scripts/hooks/tests/test_subagent_context_cap.sh

payload=$(cat)
case $payload in
  *'"agent_id"'*) ;;
  *) exit 0 ;;
esac

dir=${BASH_SOURCE[0]%/*}
[ "$dir" = "${BASH_SOURCE[0]}" ] && dir=.
judge="$dir/subagent_context_cap.py"
[ -f "$judge" ] || exit 0

python3 -I "$judge" <<<"$payload"
rc=$?

# 判定器用专属的 10 表示「确定命中」，这里翻成 hook 的 exit 2 —— python 自己的 2（打不开文件 / 参数错）
# 与崩溃的 1 都不会被误当成拦截，一律 fail-open
[ "$rc" -eq 10 ] && exit 2
exit 0
