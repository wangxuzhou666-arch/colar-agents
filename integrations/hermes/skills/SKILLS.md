# SKILLS Index — Procedural Memory（层 3）

Attach-on-demand 的 procedural skill 索引。每个 skill 是"当 X 触发 → 照 Procedure 走"的可复用打法，按需 attach，正文不 freeze 进 context。

**这是权威工作索引** —— `/capture-skill` 写时扫的就是它（查重 gate 读这里）。`colar-memory/MEMORY.md` 的 `## Skill Pilot` 段是 attach-率监测笔记，defer 到本文件。

> 写时纪律：新 skill 必过 `/capture-skill` 的 4-类查重 gate（重复跳过 / 升级改旧 / 细化加 pointer / 正交新建）。落盘后 `/ship` 提交（skill 住 colar-agents project repo，version-controlled）。

## Workflow 标准格式（Colar 2026-08-10 拍板：此后所有 workflow 照这个格式做）

参照实现：[spike-to-production](./spike-to-production/)。**一个 skill 目录 = 两个文件**：

```
<slug>/
  SKILL.md      # 人读的流程：When to Use / Procedure / Pitfalls / Verification / Why / Related
  workflow.js   # 机器跑的编排：同一套流程的可执行版
```

两件套的分工与硬约束：

- **SKILL.md 是唯一真相源**，`workflow.js` 是它的可执行投影。流程改了要同步改两处，
  别让编排和文档漂移。
- **workflow.js 顶部必须写 args 契约**（注释块），因为调用方只读得到 `meta`，读不到脚本正文。
  必填项缺失要**在脚本开头就抛错**，不要跑到一半才发现。
- **人工 gate 决定 phase 怎么切**：凡是需要人肉判断的环节（画质、观感、方向取舍），
  workflow 停不下来等人 → 就在那里切 phase，gate 落在两个 phase 之间的缝里。
  gate 后的 phase **必须硬性拒绝**无 gate 产物的调用（如 `phase:"port"` 不传 `plan` 直接抛错），
  否则那道 gate 形同虚设。
- **gate 前只读，gate 后才写**。survey 类 phase 不改任何文件，这样人还没点头之前跑一百遍都安全。
- **并发/串行按写冲突分**：只读勘察并发（`parallel`），改同一文件的必须单写者串行，
  验证类再并发。
- **绝不自动执行不可逆动作**（部署、push、删数据）。workflow 的终点是产出一份
  go/no-go 清单 + 交给 Colar 的完整命令。
- 教训沉淀进 SKILL.md 的 `## Pitfalls` 表（表格三列：坑 / 表现 / 解），同时把对应检查
  写进 workflow 相应 agent 的 prompt —— **只写文档不写进 prompt 的教训，下次不会被执行**。

## Skills

- [nextjs-hmr-proactive-restart](./nextjs-hmr-proactive-restart/SKILL.md) — Next.js dev server 跑着时，>3 文件批改 / 改 middleware / 改 server component / 加依赖 / 加路由 / 改 NEXT_PUBLIC_ env 后主动 nuke .next 重启，不依赖 HMR。Source: feedback_nextjs_hmr_restart_proactive
- [ui-design-emoji-discipline](./ui-design-emoji-discipline/SKILL.md) — 做 UI / CTA / 文案 / 状态指示 / 按钮场景默认禁 emoji，含 self-grill 列表 + grep cleanup。Source: feedback_emoji_in_ui_design
- [eval-judge-variance-diagnosis](./eval-judge-variance-diagnosis/SKILL.md) — LLM-judge eval verdict 跨重跑抖动时先辨 variance 来源再修：读 reasoning，同输出→不同分=judge 变异(收紧 criteria)，不同输出→agent 变异(修 prompt)；probe 用 majority-of-3。Source: session-derived 2026-06-30
- [agent-prompt-edit-gate](./agent-prompt-edit-gate/SKILL.md) — 改 agent prompt body 强制跑 before/after eval 对比 pass rate，改 frontmatter 不触发；含四条铁律(退出码判 pass 别用管道 / 只跑 --agent / implementer 无工具沙盒 caveat / probe majority-of-3)。Source: migrated from CLAUDE.md 2026-08-04
- [3d-intake](./3d-intake/SKILL.md) — 织锦 3D 换料素材入库两分支：A 服装 Block(CLO-SET 散包 → UV/材质槽体检 → 按材质名映射槽位 → dispose 含 origMat 漏网) · B 面料 PBR(ambientCG 整包留四通道，NormalGL 非 DX，AO 强制 channel=0 → 白坯 gain 归一化 → 去饱和+multiply 染色)。治「布料像塑料/染色发灰/换件吃满显存」。Source: session-derived 2026-08-10
- [silent-page-debug](./silent-page-debug/SKILL.md) — 页面打开只剩静态壳、JS 零报错时的诊断阶梯：三件装备(报错上屏含元素级分支 + 启动脚印 + 标题信标) → 自建日志服务器看请求序列(最硬证据) → AppleScript 读信标(不耗用户截图) → 干净 profile 分流 → vendor 依赖闭包(three.core.js 类转发壳)。含 headless 假证据清单。Source: session-derived 2026-08-10
- [spike-to-production](./spike-to-production/SKILL.md) — spike/playground 调通的成果搬进产品并上线的全流程，带人工审核 gate（Colar 肉眼验 playground，不通过就地打回，通过才进移植 loop）；配套 workflow.js 两 phase 编排（survey 只读勘察→【人工 gate】→port 移植+并发验证+部署前置，绝不自动部署）。治「以为搬过了其实产品里一行没落地 / 假设跨版本像素等价 / 资产另起 lane / 拿 build 绿当亲验」。Source: session-derived 2026-08-10
- [style3d-resource-sync](./style3d-resource-sync/SKILL.md) — 官方导出不可用的 SaaS（Style3D Cloud 面料/样衣/订单库）→ 织锦平台的同步打法：Copy as cURL 取 Bearer（不必搬 cookie）→ 列表+详情双拉合并 → 外部编码翻译 → 图片过 imaging 守卫 → 灌 sqlite 带备份。治九坑：端点名不可推导(猜 4 变体全 404) · 详情 data.data 双层只剥一层静默落空 · 列表有图无价/详情有价无图 · 成分缩写与中文词表断链致派生 tag 零命中(只在覆盖率统计里看得见) · normalize_for_provider 的 max_side 下界 960 不能拧松 · CC0 判据方向反了会挡掉真图 · stock_meters 映射清零既有库存 · 降质到底该退尺寸档 · 凭证 7 天过期让"全自动定时"成伪需求。Source: session-derived 2026-08-21
- [wt-discipline](./wt-discipline/SKILL.md) — git worktree 纪律：一律走 `scripts/wt` 包装（new/run/ls/rm/gc/main），落点固定 ~/.wt/<repo>-<用途>；三条铁律=主会话不 cd 进 worktree（只用 wt run，子 shell 隔离 cwd；subagent / 仓外 cwd 传树的绝对路径）· 要留存的产物写 `wt main` 指的主仓 · rm 被拒先看别条件反射 --force。治六类实证坑：cwd 悬空满屏 ENOENT(6 次) · /tmp↔/private/tmp 别名让 remove 失配 · 防御式 rm -rf+prune 仪式(33 次)/worktree list(113 次) · 部署史随 worktree 永久丢失(2026-08-18 实证) · 落点四处开花 · .venv/node_modules 每次手搭。Source: session-derived 2026-08-18（全量扫 5297 session / 288 次调用）
- [worker-run](./worker-run/SKILL.md) — 把吃内存、要显卡的任务从 Mac 派到工作机（另一台带 N 卡的笔记本，跑 Linux）：平时照旧走 `heavy_slot.py run`，它自己两边排；要显卡 / 取回产物 / 指定在那边跑才用 `worker_run.py run`。只写脚本替不了的三个判断：该不该派（部署、密钥、登录过的浏览器、macOS 专有的不派）· 红了是真是假（Linux 环境差异先在 Mac 上单跑那几条）· 断了要不要重跑（75 = 确定没开始，可以重跑；125 先 attach）。Source: session-derived 2026-12-23
- [fabric-loop-pointer](./fabric-loop-pointer/SKILL.md) — 转发指针：裸 home lane 说「走 fabric loop / 织锦审核 / 生态体检」时把会话导去织锦 repo 内的项目作用域真 skill（L1/L2 分层审核 machinery），本体无独立逻辑。Source: 2026-07 建于 ~/.claude/skills 孤本，2026-09-01 迁入 master
- [fabric-architect-pointer](./fabric-architect-pointer/SKILL.md) — 转发指针：裸 home lane 问织锦架构类问题（怎么设计的/影响面多大/有哪些域表端点/归谁管）时装载织锦 repo 内 fabric-architect 只读咨询 agent 的配方经 general-purpose 委派（tools 白名单降级为 prompt 约束，结果须注明降级通道）。Source: session-derived 2026-09-01
- [pattern-cad-pointer](./pattern-cad-pointer/SKILL.md) — 转发指针：裸 home lane 做织锦**制版链相关任务**（改制版链代码 · 出交付件 · 问这条链到哪了/这个坑踩过吗）时装载织锦 repo 内 pattern-cad **全权执行**（制版域内）agent 的配方经 general-purpose 委派。与 fabric-architect-pointer 分工：全仓架构咨询走那个，制版链任何活走这个。降级比只读 agent 更要紧——委派 prompt 必须原样保留真身的版域边界段与停机规则段，否则 subagent 会改到域外共享文件、或自己猜默认值（本项目红线）。Source: session-derived 2026-09-11
- [search](./search/SKILL.md) — 结合当前需求去 GitHub/HF/arXiv 找能用的项目·模型·论文并做选型 triage（不是写综述，综述归内置 `/deep-research`）：打官方 API 拿硬元数据 → 先砍后评（archived / 停更>540d / NOASSERTION+要商用 / gated）→ HTML Artifact 候选卡点选留汰。治六坑：python.org 版 Python 无证书致 stdlib HTTPS 全挂而 curl 照通(最易误判成网络问题) · arXiv 必须 https 否则 000 · 判活跃度只信 pushed_at(updated_at 会被改描述刷新) · license NOASSERTION 须人工看原文 · `gh auth token` 吐得出 token≠有效，401 须匿名降级重试否则整轮静默归零 · HF search 连字符与空格命中集几乎不重叠 · 受限沙箱里 urllib 与 curl 会互为唯一通道（HTTP 层做双通道，但 HTTPError 须原样抛不退 curl，否则 401 降级失效）。实证：某热门领域 star 前二分别停更 850d/552d，网页调研必报成主流方案。Source: session-derived 2026-09-10
- [codex](./codex/SKILL.md) — 让 Claude Code 经 Bash 调 ChatGPT.app 内置的 codex CLI（官方 `codex mcp-server` 已于 2026-09-05 被上游删除）：`run_codex.py` 收成 ask / review / resume / write 四模式，默认只读（seatbelt 硬拦已实测），write 仅 Colar 明确授权且须在 git 仓内；第二意见只给代码不给结论。治：PATH 上没有 codex，须从 config.toml 的 CODEX_CLI_PATH 找 · resume/review 不认 -s/-C，改用 -c sandbox_mode · review 的 target 与自定义要求互斥 · `--json` 事件流漏报命令（核实只看 rollout，曾因此误判 Codex 编造退出码）· review 用量报 0 · review --uncommitted 两行 diff 也超 5 分钟。Source: session-derived 2026-11-03
- [excalidraw-diagram](./excalidraw-diagram/SKILL.md) — Colar 要看流程图 / 架构图 / 时序图这类方框加箭头的图时的默认出图法（替代已删的 archify）：AI 写 Mermaid → 本地 `@excalidraw/cli`（钉版本）`mermaid --style clean` 出可编辑 .excalidraw → `check` 查布局 → `render` 出 PNG → open。治四坑：图太窄太长（check 报 diagram_aspect）· 子图内节点与组外直连时子图 direction 静默失效（组间只用子图连子图）· 长标签断词 · 回环线与跨组线交叉自动布局无解，只能手拖。Source: session-derived 2026-12-16
