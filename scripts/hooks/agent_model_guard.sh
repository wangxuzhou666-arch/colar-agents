#!/usr/bin/env bash
# PreToolUse(Agent|Workflow) 机械硬拦 —— 派 subagent 必须显式写 model：Agent 写在调用参数里，Workflow 写在脚本每个 agent() 的
#   options 里（fork 与只读查询 / 配置类免检）。
#
# 规则（Colar 2026-12-19 拍板，2026-12-21 扩到 Workflow）：SOUL § Personality「模型分工」—— 具体落实一律用 Opus。
#   不写 model 时，subagent 不继承主会话的模型，而是静默落到 agent 定义 frontmatter 里的 model，
#   没有就落到默认 subagent 模型（本机 settings.json 的 env 配了 CLAUDE_CODE_SUBAGENT_MODEL=sonnet）。
#   本 hook 只逼「有意识地选」，不逼选哪个：model 写了任何值都放行。
#
# 为什么必须进机械层：同一个坑反复踩 —— 第一次记在更早的一次里程碑汇报里；2026-12-19 第二次，
#   3 个 pass-3 盲评 judge、1 个文档 agent、1 个研究落实 agent 全跑在 claude-sonnet-5-5 上，原因只是编排方没写 model。
#   只拦 Agent 时又从 Workflow 漏过去：一个 session 里 156 个 workflow agent 跑在 Sonnet 上。官方的 workflow 编写说明还写着
#   「model 默认别写，会继承主会话模型」，跟本机实际相反，照着写就踩。
#   「写没写 model」每个 session 都成立、与任务无关、零歧义，按 SOUL Tool-Call Discipline 的判据，
#   这类坑文本杠杆实测无效，只能 hook 硬拦。
#   规模 · Agent（2026-12-19 扫本机近 30 天 1489 份 transcript）：1309 次 Agent 调用里 380 次没写 model，扣掉免检类型的
#   116 次，本 hook 会拦 264 次（general-purpose 220 · 不写 subagent_type 17 · Senior Developer 16 · Plan 6 ·
#   Code Reviewer 3 · fabric-architect 2）。
#   规模 · Workflow（2026-12-21 扫本机存下的 17 份脚本）：会拦 10 份、41 处 agent()，每一处的 options 里都没有 model。
#
# 判定 · Agent（tool_name == "Agent"）：
#   - subagent_type 在免检集合里 → 放行，零输出：
#       · fork：永远继承父会话的模型，写了 model 也被忽略（Agent 工具 schema 原话）；
#       · Explore · web-fetch · claude-code-guide：只读查询，默认模型够用；
#       · statusline-setup：只改状态栏配置。
#   - tool_input.model 是非空字符串（strip 后），或任何其他非 null 值 → 放行，零输出。
#   - 其余一律 exit 2，stderr 告诉模型补上 model（落实类写 opus）再重发。包括：model 缺失 / null / 空串 / 纯空白；
#     subagent_type 缺失（= general-purpose）或是空串；任何自定义 agent，哪怕它的 frontmatter 里写了 model
#     （Senior Developer 的 frontmatter 就是 sonnet）；Plan 这类只读但不在免检集合里的类型。
#
# 判定 · Workflow（tool_name == "Workflow"）：启动前静态读脚本，有看不出写了 model 的 agent() 就 exit 2，逐处点名（出处 · 行号 · 代码）。
#   - 查哪份脚本：给了 scriptPath 就只看它（相对路径按 cwd 算）；否则 script 和 name 都查。name 先找 cwd 往上到仓库根的每个
#     .claude/workflows/，再找 ~/.claude/workflows/（有 CLAUDE_CONFIG_DIR 就用它的），每个目录先认文件名、再认 meta.name。
#     脚本里写死的 workflow('名字') / workflow({ scriptPath: '…' }) 也查，只往下一层（子 workflow 里不能再起 workflow）。
#   - 算写了：第二个参数（options）顶层有 model，什么值都行。直接写、简写 { model }，或经同一份脚本里的常量、展开、三元、
#     || && ??、数组下标、Object.assign、函数返回值带进来都算，但每一支都得有 model，或者是免检的 agentType。
#     || 和 ?? 左边的空值会被跳过，不算一支。const opts = {…} 之后补的 opts.model = … 也算，条件是自成一句、和声明同一层、
#     在调用之前。
#   - 算没写：没有 options；model 是 undefined / null / 空白；options 从外面来，看不出有没有（函数参数、循环变量、args）；
#     函数有一条路走到末尾没 return；下标算不出来，而表里有一项没写或看不到；
#     agent 被当成值用（起别名、map(agent)）。文案让作者就在那次调用里写上 model。
#   - 免检的 agentType 和 Agent 共用一份名单（agent_model_check.py 的 EXEMPT_TYPES），必须是脚本里写死的字符串。
#   - 不算数的：meta.phases[].model（只是标签）；字符串、模板文字、注释、正则里的 agent( 和 model:（${…} 里是代码，照算）；
#     myagent( · obj.agent( · 脚本自己声明的 agent。
#
# 两个工具都不看发起方：子 agent 里发起的调用 stdin 会带 agent_id，同样适用。
#
# 实测依据 · Agent（Claude Code 2.1.340，2026-12-19）：
#   - stdin 字段同 subagent_context_cap.sh 头注释的探针实测（session_id · transcript_path · cwd · agent_id? ·
#     hook_event_name · tool_name · tool_input · tool_use_id 等）。Agent 这半边只依赖 tool_name ·
#     tool_input.subagent_type · tool_input.model；Workflow 那半边另外要 cwd。
#   - tool_input 形状 = Agent 工具 schema（npm 包 sdk-tools.d.ts 的 AgentInput）：{description, prompt,
#     subagent_type?, model?: "sonnet"|"opus"|"haiku"|"fable", effort?, run_in_background?, name?, isolation?, …}。
#   - 不写 subagent_type 就是 general-purpose：近 30 天 49 次这样的调用，对应 subagent 的 meta.json 里 agentType 全是
#     general-purpose。
#   - 工具名只有 Agent：近 30 天 1309 个 tool_use 全叫 Agent，0 个叫旧名 Task，所以 matcher 和判定都不管 Task。
#   - 回落链（subagent meta.json 里 modelNotNamed=true 的记录）：general-purpose 243 次全落 claude-sonnet-5-5；
#     Senior Developer 16 次落 sonnet（frontmatter 写的 sonnet）；Code Reviewer 3 次落 opus（frontmatter 写的 opus）。
#   - 接线后在一个 subagent 里做了 live 探针：不写 model 的 general-purpose 调用被拦，stderr 原样回到模型
#     （报错前缀 PreToolUse:Agent hook error）；写了 model: haiku 的同款调用放行，meta.json 记的 model 是 haiku。
#     由此确认：matcher Agent 命中、stdin 的 tool_name 就是 Agent、subagent 里发起的调用也过本 hook、
#     改 settings.json 后当前会话不用重启就生效。
#
# 实测依据 · Workflow（Claude Code 2.1.354，2026-12-21）：
#   - tool_input 形状（本机 transcript 里的 24 次调用）：{script} 13 · {script, args} 4 · {name, args} 4 ·
#     {scriptPath, resumeFromRunId} 3。
#   - name 的查找顺序照官方文档（code.claude.com/docs/en/workflows）。script 和 name 同时给时谁生效，文档没写，所以两份都查。
#   - 切词拿 1184 份真实 .js 和 acorn 对过，正则、字符串、标识符的位置零差异（/ 是正则还是除号最容易判错）。
#   - 73KB 脚本约 70ms/次，含 python 启动；同一个变量有条件地重新赋值 42 次，约 40ms。
#   - 求值拿随机生成的 1.2 万份脚本和 node 真跑的结果对过：没有别名改写时零漏拦（2026-12-22）。
#   - 语句切分（函数能不能走到末尾）在 1500 份真实 .js 的 3.4 万个函数体上零崩溃、零错位（2026-12-22）。
#   - 2026-12-22 接线（matcher 改成 Agent|Workflow）后做了 live 探针：不写 model 的 agent() 被拦，点名到行，
#     stderr 原样回到模型；补上 model 后同款脚本放行并跑完。由此确认 stdin 的 tool_name 就是 Workflow。
#
# 已知边界：
#   - 只管写没写，不管运行时的值：model: args.x 这次没传就是 undefined，照样放行。
#   - 看不到所以放行：插件（plugin:名字）和内置的 workflow，没有文件可读；workflow(变量) 起的子 workflow；globalThis.agent(；
#     括号或引号不配对的脚本（本来就起不来）。用户自己敲 /名字 起的 workflow 过不过 PreToolUse，没验证。
#   - 会误拦：不跟条件分支，let opts 或 opts.model 在 if / else 两支里各赋一次值也算看不出。opts.model ??= …
#     和 ||= 也不认，要写成 opts.model = opts.model ?? …。在那次调用里写上 model 就过。
#   - 会漏：同一个对象有两个名字（const b = a），通过其中一个把 model 改空，另一个名字看不出来；
#     事后把 model 去掉的写法（delete o.model、T.a.model = undefined、Object.assign(o, { model: undefined })）。
#   - 续跑（scriptPath + resumeFromRunId）照样查：给旧脚本补 model 等于改了那次调用，从它起缓存作废、重新跑。
#   - SendMessage 续派沿用原 agent 的模型，不归本 hook 管。
#
# 机制：exit 2 + stderr（同 subagent_resume_guard.sh / subagent_context_cap.sh：PreToolUse 下 exit 2 阻断调用，
#   stderr 作为拦截原因回给模型，让它补上 model 当场重发）。两个工具的规则、免检名单和文案都在 agent_model_check.py，
#   JavaScript 的静态分析在 workflow_script.py（只用标准库，不依赖 node）。
# fail-open：stdin 为空 / 不是 JSON / 形状不认识，脚本读不到、名字找不到、切不成词，python3 缺失，判定器崩溃 →
#   一律 exit 0 且零输出。绝不因 hook 自身出错阻断工具。
# 自证测试：bash scripts/hooks/tests/test_agent_model_guard.sh —— 改判定先跑它。

dir=${BASH_SOURCE[0]%/*}  # 不用 dirname：它是外部命令，PATH 坏掉时会往 stderr 打字
[ "$dir" = "${BASH_SOURCE[0]}" ] && dir=.
judge="$dir/agent_model_check.py"

# python 直接继承 hook 的 stdin；-I：不认 PYTHON* 环境变量，会话 cwd 里的同名 .py 也劫持不了 import json。
# 判定器自己的报错丢掉：放行必须零输出
message=$(python3 -I "$judge" 2>/dev/null)
rc=$?

# 只认判定器专属的 10 为「确定命中」，翻成 hook 的 exit 2；python 崩溃的 1、文件缺失的 2、缺 python3 的 127 都 fail-open
[ "$rc" -eq 10 ] || exit 0
printf '%s\n' "$message" >&2
exit 2
