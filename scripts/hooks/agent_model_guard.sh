#!/usr/bin/env bash
# PreToolUse(Agent) 机械硬拦 —— 派 subagent 必须显式写 model（fork 与只读查询 / 配置类免检）。
#
# 规则（Colar 2026-12-19 拍板）：SOUL § Personality「模型分工」—— 具体落实一律用 Opus。
#   Agent 调用不写 model 时，subagent 不继承主会话的模型，而是静默落到 agent 定义 frontmatter 里的 model，
#   没有就落到默认 subagent 模型（本机 settings.json 的 env 配了 CLAUDE_CODE_SUBAGENT_MODEL=sonnet）。
#   本 hook 只逼「有意识地选」，不逼选哪个：model 写了任何值都放行。
#
# 为什么必须进机械层：同一个坑已经踩了两次 —— 第一次记在更早的一次里程碑汇报里；2026-12-19 第二次，
#   3 个 pass-3 盲评 judge、1 个文档 agent、1 个研究落实 agent 全跑在 claude-sonnet-5-5 上，原因只是编排方没写 model。
#   「这次 Agent 调用写没写 model」每个 session 都成立、与任务无关、零歧义，按 SOUL Tool-Call Discipline 的判据，
#   这类坑文本杠杆实测无效，只能 hook 硬拦。
#   规模（2026-12-19 扫本机近 30 天 1489 份 transcript）：1309 次 Agent 调用里 380 次没写 model，扣掉免检类型的 116 次，
#   本 hook 会拦 264 次（general-purpose 220 · 不写 subagent_type 17 · Senior Developer 16 · Plan 6 · Code Reviewer 3 ·
#   fabric-architect 2）。
#
# 判定（只看 tool_name == "Agent"）：
#   - subagent_type 在免检集合里 → 放行，零输出：
#       · fork：永远继承父会话的模型，写了 model 也被忽略（Agent 工具 schema 原话）；
#       · Explore · web-fetch · claude-code-guide：只读查询，默认模型够用；
#       · statusline-setup：只改状态栏配置。
#   - tool_input.model 是非空字符串（strip 后），或任何其他非 null 值 → 放行，零输出。
#   - 其余一律 exit 2，stderr 告诉模型补上 model（落实类写 opus）再重发。包括：model 缺失 / null / 空串 / 纯空白；
#     subagent_type 缺失（= general-purpose）或是空串；任何自定义 agent，哪怕它的 frontmatter 里写了 model
#     （Senior Developer 的 frontmatter 就是 sonnet）；Plan 这类只读但不在免检集合里的类型。
#   - 子 agent 里发起的 Agent 调用同样适用：stdin 会带 agent_id，判定不看它。
#
# 实测依据（Claude Code 2.1.340，2026-12-19）：
#   - stdin 字段同 subagent_context_cap.sh 头注释的探针实测（session_id · transcript_path · cwd · agent_id? ·
#     hook_event_name · tool_name · tool_input · tool_use_id 等）。本 hook 只依赖 tool_name ·
#     tool_input.subagent_type · tool_input.model。
#   - tool_input 形状 = Agent 工具 schema（npm 包 sdk-tools.d.ts 的 AgentInput）：{description, prompt,
#     subagent_type?, model?: "sonnet"|"opus"|"haiku"|"fable", effort?, run_in_background?, name?, isolation?, …}。
#   - 不写 subagent_type 就是 general-purpose：近 30 天 49 次这样的调用，对应 subagent 的 meta.json 里 agentType 全是
#     general-purpose。
#   - 工具名只有 Agent：近 30 天 1309 个 tool_use 全叫 Agent，0 个叫旧名 Task，所以 matcher 只挂 Agent、判定只认 Agent。
#   - 回落链（subagent meta.json 里 modelNotNamed=true 的记录）：general-purpose 243 次全落 claude-sonnet-5-5；
#     Senior Developer 16 次落 sonnet（frontmatter 写的 sonnet）；Code Reviewer 3 次落 opus（frontmatter 写的 opus）。
#   - 接线后在一个 subagent 里做了 live 探针：不写 model 的 general-purpose 调用被拦，stderr 原样回到模型
#     （报错前缀 PreToolUse:Agent hook error）；写了 model: haiku 的同款调用放行，meta.json 记的 model 是 haiku。
#     由此确认：matcher Agent 命中、stdin 的 tool_name 就是 Agent、subagent 里发起的调用也过本 hook、
#     改 settings.json 后当前会话不用重启就生效。
#
# 已知边界：Workflow 脚本起的 agent（meta.json 里 agentType=workflow-subagent，近 30 天 47 个、全落 sonnet）不经过
#   Agent 工具调用，本 hook 看不到（按机制推断，未实测）；SendMessage 续派沿用原 agent 的模型，也不归本 hook 管。
#
# 机制：exit 2 + stderr（同 subagent_resume_guard.sh / subagent_context_cap.sh：PreToolUse 下 exit 2 阻断调用，
#   stderr 作为拦截原因回给模型，让它补上 model 当场重发）。
# fail-open：stdin 为空 / 不是 JSON / 不是对象、tool_input 不是对象、subagent_type 不是字符串 → 放行且零输出；
#   python3 缺失或崩溃 → 放行（exit 0）。绝不因 hook 自身出错阻断工具。
# 自证测试：bash scripts/hooks/tests/test_agent_model_guard.sh —— 改判定先跑它。

# python 直接继承 hook 的 stdin；-I 不把 cwd 放进 sys.path（会话 cwd 里的同名 .py 劫持不了 import json）
python3 -I -c '
import json, sys

# fork 永远继承父模型；其余是只读查询 / 配置类，默认模型够用
EXEMPT_TYPES = {"fork", "Explore", "web-fetch", "claude-code-guide", "statusline-setup"}
BLOCK_EXIT = 10  # 下面的 bash 把它翻成 hook 的 exit 2


def model_missing(model):
    """None、空串、纯空白算没写；其余任何值都算显式选择（只管有没有选，不管选了谁）。"""
    if model is None:
        return True
    return isinstance(model, str) and not model.strip()


def main():
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0  # stdin 为空或不是 JSON：fail-open
    if not isinstance(payload, dict) or payload.get("tool_name") != "Agent":
        return 0
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return 0  # 形状不认识：fail-open
    subagent_type = tool_input.get("subagent_type")
    if subagent_type is not None and not isinstance(subagent_type, str):
        return 0  # 形状不认识：fail-open
    if subagent_type in EXEMPT_TYPES or not model_missing(tool_input.get("model")):
        return 0

    shown = subagent_type or "未写（即 general-purpose）"
    err = sys.stderr
    print("agent-model-guard：本次 Agent 调用已拦截 —— subagent_type=%s，没有显式写 model。" % shown, file=err)
    print("不写 model，subagent 会静默落到 agent 定义里的 model 或默认 subagent 模型，不是你挑的。", file=err)
    print("改法：给这次调用加上 model 再重发 —— 落实 / 实现类的活写 model: opus（SOUL「模型分工」）；"
          "要别的模型就显式写出来，写了任何值都放行。", file=err)
    print("免检（不写也放行）：fork（永远继承父模型）与只读查询 / 配置类 Explore · web-fetch · "
          "claude-code-guide · statusline-setup。", file=err)
    return BLOCK_EXIT


sys.exit(main())
'
rc=$?

# 只认判定器专属的 10 为「确定命中」，翻成 hook 的 exit 2；python 崩溃的 1、缺 python3 的 127 都 fail-open
[ "$rc" -eq 10 ] && exit 2
exit 0
