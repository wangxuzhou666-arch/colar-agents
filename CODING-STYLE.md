# Coding Style — 跨项目铁律层

> 读者：写代码的 agent（Senior Developer / Applied AI Engineer）、审代码的 agent（Code Reviewer）、以及 Colar 本人。
> 定位：**审核标准的单一真相源**。reviewer 不得自定阈值——标准在这里，不在模型脑子里（AI 自审自定标准，是本文件要治的洞）。
> 分层：本文件只放跨项目铁律；项目特化（技术栈坑、存量债、具体接线）放各 repo `docs/CODING-STYLE.md`，与本文件是**追加**关系，不是覆盖。
> 靶子：AI 生成代码的四类臃肿（2026-09-15 拍板）——宽 catch 吞错 / 兜底伪装 / 过度抽象 / 空洞注释。其余（命名、import）从简。

## 0. 强制力分档（先看这个）

| 档 | 谁执行 | 何时 | 管什么 |
|---|---|---|---|
| **机械** | ruff 精准档 + 嵌套深度脚本，pre-commit | 每次 commit，**只看 staged 改动行** | 能用规则码 / AST 判定的：BLE / TRY / SIM / RUF100 / 裸 noqa / 深度 ≥5 |
| **判断** | Code Reviewer（L1） | 每次 diff | 需要读上下文才能定的：宽 catch 属不属五类合法 / 抽象有没有第二个实现 / 注释是不是 why |
| **存量** | L2 体检 | 批次 / 里程碑 | 历史债清单（`--all` 报表），集中清，**不进 pre-commit**（天天红 → 被 --no-verify 绕过） |

判据：**每 session 都成立、与任务无关、零歧义 → 机械；否则 → 判断。** 往任一档加条目前先过这道判据。

条款 ID（2026-10-07，findings 台账 `schemas/style-finding.v1.schema.json` 的 `rule_id` 引用它）：**`P0E.n`** = P0·异常第 n 条，**`P0F.n`** = P0·兜底第 n 条，**`P1.n` / `P2.n` / `P3.n`** = 同名章第 n 条，**`R.n`** = Reviewer 准则第 n 条；ruff 码无对应条款时记 `ruff:<CODE>`。旧写法「P0.3」有歧义（P0 有两章），一律改用此处 ID。

## P0 · 异常：保护区最小化，宽 catch 必须有身份

**机制**：`try` 一宽，异常就丢失身份——网络超时（可重试）、KeyError（契约破了，是 bug）、写库失败（要告警）折叠成同一句 log。再接一个 `return None`，故障就伪装成"正常返回"，三天后才在数据里被发现。

规则：
1. **[P0E.1]** `try` 块只包**你预期会失败的那一行**；其余逻辑放 `else:` 或 try 之外（ruff TRY300 会提示 return 在 try 里）。
2. **[P0E.2]** `except` 的类型必须**对应一个具体处理动作**。catch 完对什么异常都做同一件事 = 你在抑制，不是处理。确实什么都不做时，`except: pass` 改 `contextlib.suppress(具体类型)`（ruff SIM105）——它逼你写出类型。 <!-- digest: `except` 的类型必须对应一个具体处理动作；`except: pass` 改 `contextlib.suppress(具体类型)` -->
3. **[P0E.3]** `except Exception` 只在五类场景合法，且**行尾必须注明属于哪类 + 理由**：
   - **旁路降级**：脱敏 / 统计 / 埋点等旁路失败不能拖垮主流程
   - **非关键增强**：缺了不影响结论的字段（usage 计数记 0）
   - **批处理单元隔离**：循环内一条坏不能带垮整批（必须 log 该条身份）
   - **顶层 handler**：HTTP 中间件 / worker 最外层，兜住一切以免进程死（必须 `logger.exception` 留 traceback）
   - **不吞**：重试包装（N 次后 `raise last` 或把归因拼进自定义异常再抛）/ 边界翻译（外部输入解析失败
     转成 `HTTPException(400)`，必须 `from e` 保留 cause）。**判据是异常身份没丢**——原对象抛出、
     或类型名与消息完整进了新异常。前四类讲的都是「怎样合法地吞」，对这种形态无话可说，
     硬塞进去会让注释说谎（2026-09-16 织锦 C2 实测：20 个裸 noqa 里 4 个是这形态）。
     ⚠️ 这一类不是"宽 catch 随便用"的后门：能收窄成具体类型仍应收窄，本类只覆盖
     「外部边界、异常谱系开放、收窄会把重试变成崩」的情形。

   lint 抑制注释算在「行尾注明」里：**裸 `# noqa: BLE001` 不接受**（机械拦），`# noqa: BLE001 — 批处理单元隔离，单条规则出错不影响其余` 这种才过。
<!-- house-rules-retired: P0E.4 -->
5. **[P0E.5]** `except` 里记日志用 `logger.exception`，不用 `logger.error`（后者丢 traceback；ruff TRY400）。
<!-- house-rules-retired: P0E.6 -->

## P0 · 兜底：故障不许伪装成成功

**机制**：`return None` / `or default` / 永远走不到的 `else` 把"出事了"改写成"看起来正常"。这是宽 catch 的另一半——一个负责丢信息，一个负责伪装。

规则：
1. **[P0F.1]** 默认 **fail fast**：程序员错误用 `assert`，坏输入在**边界**（HTTP handler / 配置解析 / 外部数据入口）用 `raise ValueError/TypeError`。内部 helper 假设输入合法，**不重复校验**。 <!-- digest: 默认 fail fast：程序员错误用 `assert`，坏输入在边界 `raise ValueError/TypeError`；内部 helper 不重复校验 -->
2. **[P0F.2]** 合法降级（上面四类）必须**显式**：有 log、有明确的降级值语义（`token_count = 0  # usage 缺失，探针结论不依赖它`），不是静默 `None`。
3. **[P0F.3]** **不 over-protect**：一个操作 99% 正确，就不要为那 1% 加防御分支。LLM 的本能是加，抵抗它。
4. **[P0F.4]** 判空只在值**真的可能为空**时写。类型标注说了 `str` 就不要 `if s is not None`。

## P1 · 复杂度：嵌套深度是真信号，行数是假信号

**机制**：读代码时工作记忆要维持"我在哪些条件成立的分支里"。深度 N = 最内层那行要同时满足 N 个条件。人类工作记忆 4±1 个 chunk（Cowan 2001）；深度 ≥5 就没人真读懂过，包括写它的人。
而 650 行、36 个**平坦** if 的建表函数，读第 20 个 if 时不需要记得前 19 个——它长，但不复杂。

规则：
1. **[P1.1]** **主判据：任一行嵌套深度 ≥ 5 → 违规**（机械拦，AST 算 if / for / while / try / with 的层数）。修法按顺序试：guard clause 早返回 → 提取内层为函数 → dispatch dict。
2. **[P1.2]** **辅判据（只提示）**：函数 >50 行 且 圈复杂度 >15（ruff C901）。数据密集型（DDL / 常量表 / 长字符串占一半以上）豁免。
3. **[P1.3]** 分支若赋值或返回，必须有 `else`（不完整分支是隐式 None 的来源）；guard clause 例外。

**元规则**：代理指标不能跨领域搬运。"函数 >50 行必拆"在 CUDA kernel 库里够用（长与深高度相关），在 web + 数据管道里会误伤建表函数、漏掉 45 行深度 13 的解析器。别人的 style 拿来前先用自己的仓验一遍。

## P2 · 抽象：一个实现的抽象是套壳

**机制**：抽象的价值 = 它统一了几个**已经存在**的实现。只有一个实现时，它统一的是想象——多出的间接层是纯成本。

规则：
1. **[P2.1]** 基类 / Protocol / Factory 出现时必须有 **≥2 个真实实现**；否则写具体类，等第二个来了再抽。
2. **[P2.2]** "以后可能扩展"不是理由；**第三次重复**才是抽的时机。例外：门 / hook 判定所依赖的解析或度量（如 shell 分词、上下文 token 计数）不许出现第二份——import 共享的那份，口径不同就给它加开关；变异自证改共享模块，不为它留副本。两份平行实现会悄悄分叉，某道门就静默失效。 <!-- digest: "以后可能扩展"不是理由；门判定依赖的解析/度量不许有第二份，import 共享那份 -->
3. **[P2.3]** 一次性需求不造 config 层 / 插件机制 / 注册表。
4. **[P2.4]** 泛名黑名单：`data / result / info / tmp / manager / handler / util` 不带限定词不许用（要 `token_ids` / `decode_result` / `order_handler`）。 <!-- digest: 泛名黑名单：`data/result/info/tmp/manager/handler/util` 不带限定词不许用（要 `decode_result`） -->
5. **[P2.5]** 对称对不混用：`start/stop` `begin/end` `open/close` `send/recv`（不出现 `start/finish`）。
   **bool 命名走判断档（reviewer），不再机械拦**（2026-10-06 由「bool 必须带 `is_ / has_ / should_ / can_` 前缀」降级）：一个 bool 的名字**读起来像非 bool 的名词 / 动词**（`timeout` / `write` / `real` / `conflict`——读者会当成数值 / 对象 / 动作）必须改（`should_timeout` / `is_write_mode` / `is_real` / `has_conflict`）；读来无歧义的过去分词 / 形容词 / 惯用旗标（`truncated` / `include_derived` / `*_ok` / `dry_run / verbose / debug / force / strict / quiet`）不需要前缀，**别为凑前缀报 finding**。
   **`use_` 仍机械拦**：`use_` 只给 React hooks，Python 里不出现（`: bool` 注解 / bool 字面量默认值或赋值里的 `use_x`，由 pre-commit 风格门 USE_PREFIX 拦）。
   降级依据（织锦 `--all` 实测，数字在 `scripts/check_style_diff.py` 文件头）：多数 bool 名本来就没前缀、命中里绝大多数是无歧义惯用词；检测是机械的，但「这个名字会不会被读错」是判断——不满足 §0 的零歧义判据。

## P3 · 注释：写 why，不写 what

**机制**：what 已经在代码里；再写一遍是噪音，且淹掉真正需要的 why（为什么不是另一种写法、哪个坑、哪个实测数）。

规则：
1. **[P3.1]** 禁：`# 初始化变量` / `"""Returns the result."""` / 复述函数名的 docstring。
2. **[P3.2]** 该写的：非显然的决策（"用 X 不用 Y，因为实测 Z"）、坑（"2026-08-27 实证：…"）、约束（"顺序不能反，外键依赖"）。
3. **[P3.3]** **注释语言按项目**——中文 OK（本条显式覆盖 sglang guide 的 "Remove Chinese comments"）。
4. **[P3.4]** 调试残留（`print` / `# TODO 临时` / 注掉的代码）不进 commit。

## R · Reviewer 行为准则

1. **[R.1]** **标准来自本文件，不来自你**。不得当场发明阈值；文件没写的，标"无既定标准，建议 X"而不是当违规报。
2. **[R.2]** **Never rubber-stamp**：找不到问题时必须说明"为什么这段代码是好的"（哪条规则它做对了），禁止只回 LGTM。
3. **[R.3]** **Teaching**：每条 finding 带 why（机制）+ 正确写法，不只报 what。
4. **[R.4]** **分级对齐**：finding 的严重度由所违反条款的族决定，与 fabric-loop Phase 4 三级一一对应；族 → 严重度映射见下表。

   | family | severity |
   |---|---|
   | P0E, P0F | blocker |
   | P1, P2 | should-fix |
   | P3 | nice |

<!-- house-rules-retired: R.5 -->
6. **[R.6]** **Context matters**：孤立看错的改动，放进系统不变量里可能是对的。先读周边再下判。
7. **[R.7]** **新门 / 新规则必须变异自证，否则它只是装饰**（2026-09-16 升进铁律）。
   **机制**：一道门"跑了、绿了"什么都不证明——永远返回绿的门也绿。唯一能证明它有判别力的，
   是**把它该抓的东西造出来，看它是否转红**。没做过这件事的门，你不知道它在工作还是在假装。
   规则：① 每条规则至少 1 正例（必红）+ 1 反例（必绿），反例优先覆盖该规则**明写的放行例外**
   ——那才是后来人"顺手收紧"时最容易改坏的部分；② **退回旧行为必须转绿**，这一步不能省，
   它才是"红是新加的那段在起作用"而非别处巧合的证据；③ 正例必须钉到**具体哪条规则**报的红，
   否则"被另一条规则顺手拦下"会冒充通过，报的也得是真实原因不是下游症状；④ 多规则的门要
   逐条变异（一次只关掉一条），确认**只有**那条的正例转红——串扰说明规则边界没划清；
   ⑤ 测试要**落盘进仓**，一次性手跑完即失，commit message 里声称跑过更不算数。
   **上位原理见 Colar memory `feedback_guard_never_fired.md`**：护栏的头号失效不是判据写错，
   是它从上线起一次都没响过，而"一直没响"与"一直没问题"外观逐字相同；那篇另记了四种
   已实证的失效形状（时序错位 / 绕过无痕 / 自己免检 / 红线装错地方）与"盘点护栏别按报红次数
   排序，要按有没有做过自证"。本条是它在代码审查环节的执行版。
   **实证**：`bash_pitfall_guard` 的 ac760c8 在 commit 正文里自称"19 条自证测试、mutation-verified"，
   仓里从未有过测试文件（2026-09-16 补上，40 用例 + 6 个 mutant 逐条验）。
   同日第二例更说明问题：给织锦部署链新建三道门、每道都写了正反用例、跑绿了才提交，
   **变异验证仍当场抓出两处假绿**——一处是断言窗口跨太远抓到了别处的同名命令，
   一处是门自己的报错文案里含有被断言的那个字眼，于是把真正的实现删掉后断言照样命中。
   两处都是"写的人确信自己验过了"的状态。**跑绿不是证据，改坏它看它红才是。**
   反向的正例：织锦风格门 2026-09-15 首跑就拦下了**它自己的作者**（4 条），
   那一刻才知道它是活的。
   审代码时同样适用：看到新增的门 / lint 规则 / 校验函数而没有对应的红绿用例，按本条报。

## 来源与差异

借自 [zhaochenyang20/sglang-diffusion-routing#32](https://github.com/zhaochenyang20/sglang-diffusion-routing/issues/32)：P0–P4 分级结构、反 over-catch / over-protect、AI 代码探测、never rubber-stamp、命名对称与泛名黑名单、complete branching。
**丢掉的**：整个 P1 性能章（CUDA / torch 专用，web 栈 0% 适用）、"Remove Chinese comments"（与 SOUL 冲突）、"函数 >50 行必拆"作为主判据（见 P1 元规则，被织锦数据推翻）。
