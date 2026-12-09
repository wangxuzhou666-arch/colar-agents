# Coding style changes

## Revision 1 — 2026-11-06 (batch 47596a84694fc2d679af824cbd8d673fe4a14f5523a8210ab6b84f42b9a1c175)

### rewrite P2.2

- Before:
  ```markdown
  2. **[P2.2]** "以后可能扩展"不是理由；**第三次重复**才是抽的时机。
  ```
- After:
  ```markdown
  2. **[P2.2]** "以后可能扩展"不是理由；**第三次重复**才是抽的时机。例外：门 / hook 判定所依赖的解析或度量（如 shell 分词、上下文 token 计数）不许出现第二份——import 共享的那份，口径不同就给它加开关；变异自证改共享模块，不为它留副本。两份平行实现会悄悄分叉，某道门就静默失效。 <!-- digest: "以后可能扩展"不是理由；门判定依赖的解析/度量不许有第二份，import 共享那份 -->
  ```
- Why: P2.2's third-repetition threshold explicitly tolerates a second copy, which is exactly what lets gate-critical parsing and measurement drift; a scoped exception fixes the class without banning ordinary two-copy code.
- Evidence: `colar-agents:l1:r2:r2-2` — `scripts/hooks/ai_attribution_check.py:1` — The file adds a 941-line custom shell lexer and evaluator, parallel to shell_segments.split_segments, which already tokenizes commands for the other guards.
  ```
  #!/usr/bin/env python3
  """ai_attribution_guard.sh 的判定器：外部仓的提交消息 / PR 文本里不许写 AI 工具署名。

  stdin 是 PreToolUse(Bash) 的整个 payload（要用 tool_input.command 和 cwd）；命中时 stdout 打印整段 hook
  ```
- Evidence: `colar-agents:l1:r2:r2-3` — `scripts/hooks/subagent_context_cap.py:62` — find_agent_transcript and last_context_tokens are copied verbatim from subagent_resume_guard.sh, and the two copies are kept in sync only by a parity test.
  ```
  # ---- 上下文测量：与 subagent_resume_guard.sh 内联的同名函数逐字同口径 ----
  # 那边保持内联是为了它的 GUARD=<改坏的副本> 变异验证能整体生效；改口径必须两边一起改，
  # tests/test_subagent_context_cap.sh 的 P 组会拿同一份 fixture 对拍两个 hook。

  def find_agent_transcript(transcript_path, session_id, agent_id):
  ```
- Decision: accept by Colar — "接受 (Recommended)"

## Revision 2 — 2026-11-07 (batch a4c3666800bb2d8a9fcf7e8ededfcc6692de5bc81aea12c24a091c6a6c63e993)

### rewrite P0E.2

- Before:
  ```markdown
  2. **[P0E.2]** `except` 的类型必须**对应一个具体处理动作**。catch 完对什么异常都做同一件事 = 你在抑制，不是处理。
  ```
- After:
  ```markdown
  2. **[P0E.2]** `except` 的类型必须**对应一个具体处理动作**。catch 完对什么异常都做同一件事 = 你在抑制，不是处理。确实什么都不做时，`except: pass` 改 `contextlib.suppress(具体类型)`（ruff SIM105）——它逼你写出类型。 <!-- digest: `except` 的类型必须对应一个具体处理动作；`except: pass` 改 `contextlib.suppress(具体类型)` -->
  ```
- Why: Digest budget: Revision 1 left the digest at 3968 of 4096 bytes, so the next accepted rule would not fit. P0E.6 (replace `except: pass` with `contextlib.suppress(<type>)`) is the do-nothing case of P0E.2 (every caught type gets its own handling action), so P0E.2 absorbs P0E.6's sentence and names that case in its digest line; P0E.6's own digest line and its ID go, and the ID is never reused. This merge frees 60 bytes (P0E.2's line grows 73 to 130, P0E.6's 117 go). r2-2 is cited only because every change must cite a finding: it stays open and gets no clause here.
- Evidence: `colar-agents:l1:r2:r2-2` — `scripts/hooks/ai_attribution_check.py:1` — The file adds a 941-line custom shell lexer and evaluator, parallel to shell_segments.split_segments, which already tokenizes commands for the other guards.
  ```
  #!/usr/bin/env python3
  """ai_attribution_guard.sh 的判定器：外部仓的提交消息 / PR 文本里不许写 AI 工具署名。

  stdin 是 PreToolUse(Bash) 的整个 payload（要用 tool_input.command 和 cwd）；命中时 stdout 打印整段 hook
  ```
- Decision: accept by Colar — "接受 (Recommended)"

### retire P0E.6

- Before:
  ```markdown
  6. **[P0E.6]** `except: pass` 改 `contextlib.suppress(具体类型)`（ruff SIM105）——它逼你写出类型。
  ```
- After: (retired)
- Why: Digest budget: Revision 1 left the digest at 3968 of 4096 bytes, so the next accepted rule would not fit. P0E.6 (replace `except: pass` with `contextlib.suppress(<type>)`) is the do-nothing case of P0E.2 (every caught type gets its own handling action), so P0E.2 absorbs P0E.6's sentence and names that case in its digest line; P0E.6's own digest line and its ID go, and the ID is never reused. This merge frees 60 bytes (P0E.2's line grows 73 to 130, P0E.6's 117 go). r2-2 is cited only because every change must cite a finding: it stays open and gets no clause here.
- Evidence: `colar-agents:l1:r2:r2-2` — `scripts/hooks/ai_attribution_check.py:1` — The file adds a 941-line custom shell lexer and evaluator, parallel to shell_segments.split_segments, which already tokenizes commands for the other guards.
  ```
  #!/usr/bin/env python3
  """ai_attribution_guard.sh 的判定器：外部仓的提交消息 / PR 文本里不许写 AI 工具署名。

  stdin 是 PreToolUse(Bash) 的整个 payload（要用 tool_input.command 和 cwd）；命中时 stdout 打印整段 hook
  ```
- Decision: accept by Colar — "接受 (Recommended)"

### rewrite P0E.3

- Before:
  ```markdown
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
  ```
- After:
  ```markdown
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
  ```
- Why: Digest budget, as in this batch's P0E.2 merge. P0E.4 (a bare `# noqa: BLE001` is not accepted) is already implied by P0E.3, whose line-end note must name the legal case and the reason: a suppression comment is that note. P0E.3 keeps its digest line and gains P0E.4's sentence; P0E.4's own digest line and its ID go, and the ID is never reused. This merge frees 64 bytes. r2-3 is cited only because every change must cite a finding: it stays open and gets no clause here.
- Evidence: `colar-agents:l1:r2:r2-3` — `scripts/hooks/subagent_context_cap.py:62` — find_agent_transcript and last_context_tokens are copied verbatim from subagent_resume_guard.sh, and the two copies are kept in sync only by a parity test.
  ```
  # ---- 上下文测量：与 subagent_resume_guard.sh 内联的同名函数逐字同口径 ----
  # 那边保持内联是为了它的 GUARD=<改坏的副本> 变异验证能整体生效；改口径必须两边一起改，
  # tests/test_subagent_context_cap.sh 的 P 组会拿同一份 fixture 对拍两个 hook。

  def find_agent_transcript(transcript_path, session_id, agent_id):
  ```
- Decision: accept by Colar — "接受 (Recommended)"

### retire P0E.4

- Before:
  ```markdown
  4. **[P0E.4]** **裸 `# noqa: BLE001` 不接受**（机械拦）。`# noqa: BLE001 — 批处理单元隔离，单条规则出错不影响其余` 这种才过。
  ```
- After: (retired)
- Why: Digest budget, as in this batch's P0E.2 merge. P0E.4 (a bare `# noqa: BLE001` is not accepted) is already implied by P0E.3, whose line-end note must name the legal case and the reason: a suppression comment is that note. P0E.3 keeps its digest line and gains P0E.4's sentence; P0E.4's own digest line and its ID go, and the ID is never reused. This merge frees 64 bytes. r2-3 is cited only because every change must cite a finding: it stays open and gets no clause here.
- Evidence: `colar-agents:l1:r2:r2-3` — `scripts/hooks/subagent_context_cap.py:62` — find_agent_transcript and last_context_tokens are copied verbatim from subagent_resume_guard.sh, and the two copies are kept in sync only by a parity test.
  ```
  # ---- 上下文测量：与 subagent_resume_guard.sh 内联的同名函数逐字同口径 ----
  # 那边保持内联是为了它的 GUARD=<改坏的副本> 变异验证能整体生效；改口径必须两边一起改，
  # tests/test_subagent_context_cap.sh 的 P 组会拿同一份 fixture 对拍两个 hook。

  def find_agent_transcript(transcript_path, session_id, agent_id):
  ```
- Decision: accept by Colar — "接受 (Recommended)"

### retire R.5

- Before:
  ```markdown
  5. **[R.5]** **AI 代码探测清单**（命中即按对应 P 条报）：整块逻辑一个 try / 对不会 None 的东西判空 / 一个实现的基类 / 复述代码的 docstring / "以防万一"的 default / 不合本仓惯例的通用样板。 <!-- digest: AI 代码探测，命中按对应 P 条报：整块一个 try / 不会 None 也判空 / 单实现基类 / 复述型 docstring / 以防万一 default / 非本仓惯例样板 -->
  ```
- After: (retired)
- Why: Digest budget, as in this batch's P0E.2 merge. Every tell R.5 lists already has its own clause in the digest: one try around a whole block (P0E.1), a null check on a value that cannot be null (P0F.4), a one-implementation base class (P2.1), a docstring that restates the code (P3.1), a just-in-case default (P0F.3); R.5's routing, report under the matching P clause, is what the Labeling section already requires. Lost: the generated-code framing and the 'boilerplate foreign to this repo' tell, which no P clause covers. Retiring it frees 179 bytes. r1-8 is cited only because every change must cite a finding: it stays open and gets no clause here.
- Evidence: `colar-agents:l1:r1:r1-8` — `scripts/hooks/ai_attribution_check.py:156` — A 941-line private shell lexer, an interpreter for $( )/heredoc/variable/redirect semantics, is added to guard a two-regex condition. It does not reuse shell_segments' tokenizer, and the header lists many unparsed paths that fail open anyway.
  ```
          self.cur = nxt


  class Lexer:
      """把一段 shell 源码解析成节点列表：Command，以及子 shell 的 "(" / ")" 标记（cd 不外泄要靠它）。"""

      def __init__(self, src):
  ```
- Decision: accept by Colar — "接受 (Recommended)"

## Revision 3 — 2026-12-09 (batch c6875cbbeb97da292fd62ff813f50748dabf194459761e2b4e7609ec995604a1)

### rewrite P3.2

- Before:
  ```markdown
  2. **[P3.2]** 该写的：非显然的决策（"用 X 不用 Y，因为实测 Z"）、坑（"2026-08-27 实证：…"）、约束（"顺序不能反，外键依赖"）。
  ```
- After:
  ```markdown
  2. **[P3.2]** 注释只写读代码看不出、改错会出事的东西：约束（"顺序不能反，外键依赖"）、坑（写触发条件和后果，不写哪天踩的）、非显然的取舍（"用 X 不用 Y：Y 并发写会丢行"）。不写来历和辩护：日期、谁拍板、决策 / 任务 / PR 编号、设计稿章节、"原来…现在改成…"，这些进 commit message 或 PR。判据：删掉这条注释，下一个改这段代码的人会不会改错？不会就删。 <!-- digest: 注释只写看不出的约束、坑和取舍；不写日期、谁拍板、决策/PR 编号、"原来…改成…"（进 commit/PR）；判据：删掉它，下个人会改错吗 -->
  ```
- Why: P3.2 decides what a comment should hold, and its dated-incident example invites this shape. Rewriting it keeps constraints, pitfalls and trade-offs, moves provenance to the commit or PR, and adds a deletion test, in one clause instead of a parallel rule. No existing clause forbids provenance in comments; P3.1 only bans restating the code.
- Evidence: `colar-agents:l1:r1:r1-10` — `scripts/hooks/ai_attribution_guard.sh:8` — The header comment of a script going into the public colar-agents repo cites a private memory file name and details of an external PR (#6451, counts of leaked local/pushed commits). That material has not been through the repo's pre-push privacy scan.
  ```
  #   对外贡献只在 PR 正文写一句「Prepared with AI assistance.」，不点名 AI 工具；提交不带 Claude 共同作者行。
  # 为什么进机械层（2026-11-04 实证）：规则原先只是文本，而 harness 默认的署名提示每个 session 都要求提交末尾加
  #   Co-Authored-By: Claude …、PR 正文末尾加「🤖 Generated with [Claude Code](…)」。同一个 session 里 software-agent-sdk
  #   有 4 个本地提交和 1 个已推送提交带上了该行、PR #6451 正文带上了页脚，事后手工清掉。文本规则敌不过每次都注入的
  #   默认提示 → 按 SOUL Tool-Call Discipline「机械 → hook」。准入同 bash_pitfall_guard 规则 8 / 9 的例外：推到公开仓
  #   就收不回，踩一次就够。
  #
  ```
- Decision: accept by Colar — "接受 (Recommended)"
