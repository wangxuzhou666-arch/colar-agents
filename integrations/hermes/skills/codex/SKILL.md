---
name: codex
description: "让 Claude Code 通过 Bash 调用 Codex（ChatGPT.app 内置的 codex CLI）：只读问答 / 第二意见、审 diff、按 thread_id 续聊；Colar 明确授权才委派改代码。封装脚本 run_codex.py 收成 ask / review / resume / write 四个模式，默认只读沙箱（系统层 seatbelt 硬拦，已实测），prompt 走 heredoc。治七类实证坑：官方 codex mcp-server 已于 2026-09-05 被上游删除，挂 MCP 走不通 · PATH 上没有 codex，二进制藏在 ChatGPT.app 包里且路径随 App 更新变 · exec resume / exec review 不认 -s 和 -C · review 的 --uncommitted/--base/--commit 与自定义要求互斥 · --json 事件流会漏报命令，核实执行过程只能看 rollout · review 模式用量报 0 · review --uncommitted 两行 diff 也跑超 5 分钟。Use when: 要 Codex 给第二意见、交叉审查 Claude 的方案或代码、让 Codex 审 diff、把一块独立任务委派给 Codex，或说「问问 codex / 让 codex 看看 / codex review / 交给 codex 做」。"
version: 1.0.0
source: session-derived (2026-11-03)
---

# codex：让 Claude Code 调用 Codex

## When to Use

**触发**

- 「问问 codex / 让 codex 看看 / 让 codex 也审一下 / codex review / 交给 codex 做」
- Claude 自己的方案或代码需要一个**不被自己结论锚定**的第二意见：架构取舍、疑难 bug 的根因假设、动手前的方案审查
- 审 diff：未提交改动、相对某分支、某个 commit
- 把一块边界清楚、可独立验证的实现任务委派出去（仅在 Colar 明确授权时，见下节）

**不触发**

- 琐碎问题：每次调用光底座就约 35k 输入 token（Codex 系统提示 + `~/.codex/AGENTS.md` + 工具定义，大部分命中缓存），小问题自己答
- 常规审查：Claude 自己的 `/code-review` 就够。Codex 是另一双眼睛，不是默认流水线
- 离不开 Claude 对话上下文的问题：Codex 看不到这边的对话，除非全写进 prompt

## 授权规则（Colar 2026-11-03 拍板：都要，默认只读）

| 模式 | 沙箱 | 何时用 |
|---|---|---|
| `ask` | read-only | 问答 / 第二意见 / 读代码给判断（默认） |
| `review` | read-only | 审 diff |
| `resume` | read-only（加 `--write` 才可写） | 按 thread_id 续聊 |
| `write` | workspace-write | **仅当 Colar 明确说「让 codex 改 / 交给 codex 做」**；Claude 不得自行升级到可写 |

- 只读是系统层硬拦：seatbelt 下 `touch` 报 `Operation not permitted`，不靠模型自觉（2026-11-03 实测，对照组 workspace-write 写成功）
- `write` 只能在 git 仓里跑：脚本故意不加 `--skip-git-repo-check`，非 git 目录 Codex 直接拒跑（`Not inside a trusted directory`），这样改坏了能回滚
- exec 模式 `approval_policy=never`：不会弹审批，越权操作直接失败

## Procedure

### Step 1 — 写 prompt（Codex 看不到 Claude 的对话）

prompt 必须自带：

- **目标**：要它回答 / 判断 / 实现什么
- **材料**：相关文件的绝对路径（它会自己读）、关键约束、已排除的方向
- **输出格式**：结论先行、条数上限、要不要标严重度
- **要第二意见时，只给代码和问题，不给 Claude 自己的结论**：给了结论它倾向于确认，第二意见就没用了

### Step 2 — 调用

脚本 `~/.claude/skills/codex/run_codex.py`。`-C` 必填且必须是绝对路径（Bash 的 cwd 不可靠）；prompt 一律用 heredoc 从 stdin 传：

```bash
# 只读问答 / 第二意见
python3 -B ~/.claude/skills/codex/run_codex.py ask -C /abs/path/to/repo <<'EOF'
<prompt>
EOF

# 审 diff：target 三选一，此时不能再附加要求
python3 -B ~/.claude/skills/codex/run_codex.py review --uncommitted -C /abs/repo
python3 -B ~/.claude/skills/codex/run_codex.py review --base main -C /abs/repo
python3 -B ~/.claude/skills/codex/run_codex.py review --commit <sha> -C /abs/repo

# 定向审查：不给 target，用 stdin 写清审哪些文件、看什么
python3 -B ~/.claude/skills/codex/run_codex.py review -C /abs/repo <<'EOF'
Review src/foo.py for race conditions only. Under 5 findings.
EOF

# 续聊：用上一次输出里的 thread_id，别用 --last
python3 -B ~/.claude/skills/codex/run_codex.py resume <thread_id> -C /abs/repo <<'EOF'
<follow-up>
EOF

# 可写委派：仅 Colar 明确授权
python3 -B ~/.claude/skills/codex/run_codex.py write -C /abs/repo <<'EOF'
<task>
EOF
```

可选 `-m <model>` 覆盖 `~/.codex/config.toml` 的默认模型。

**耗时**：`review`、`write`、读大仓的 `ask` 一律 Bash `run_in_background: true`（前台上限 10 分钟），等完成通知再读输出；短问答可以前台跑。跑的过程中可以 tail 输出开头打印的「过程日志」看进度。

### Step 3 — 读结果

```
[codex] 模式 … · 沙箱 … · 目录 …
[codex] 过程日志 <events.jsonl>
[codex] thread_id <id>  续聊：resume <id> -C <dir>
[codex] 完整记录（核实它实际跑了什么以此为准）<rollout.jsonl>
[codex] tokens：…                      ← review 模式不打印（用量报 0）
[codex] 退出码 N，stderr 末尾：…        ← 仅失败时
===== Codex 回复 =====
<最终回复>
```

- 记下 thread_id，续聊要用
- 要核实 Codex 说它跑了什么、结果如何 → 读 rollout 里的 `custom_tool_call` / `custom_tool_call_output`，**不看 events.jsonl**（会漏报，见 Pitfalls）
- **write 模式跑完必须** `git -C <dir> status --short` + `git diff` 核对实际改动，再决定保留还是 `git restore`

### Step 4 — 处理意见

- Codex 的结论是另一位 reviewer 的输入，不是裁决：逐条核实（读代码 / 跑测试），对的采纳，错的说明为什么不采纳
- 与 Claude 判断冲突、又没法用证据判定的 → 把分歧摆给 Colar，不替他选
- review 输出带 `[P1]` / `[P2]` 严重度，转述时保留

## Pitfalls

| 坑 | 表现 | 解 |
|---|---|---|
| 官方 MCP server 已删 | `codex mcp-server --help` 打印的是顶层帮助（`mcp-server` 被当成 prompt）；上游 2026-09-05 PR #42993 连 crate 一起删了，npm / brew 最新 0.166.0 同样没有 | 不挂 MCP，走本 skill |
| `codex mcp` 方向相反 | 它管的是 Codex 去连别的 MCP，不是把 Codex 暴露成 MCP | 别在它下面找 serve 子命令 |
| PATH 上没有 codex | `command not found`；二进制在 `/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex`，随 App 更新可能变 | 脚本按 PATH → `~/.codex/config.toml` 里的 `CODEX_CLI_PATH` 顺序找，不写死 |
| `exec resume` / `exec review` 不认 `-s`、`-C` | unexpected argument | 沙箱用 `-c sandbox_mode="..."` 覆盖、目录靠子进程 cwd（脚本已处理）；生效的沙箱可在 rollout 的 `turn_context.sandbox_policy` 核实 |
| review 的 target 与自定义要求互斥 | `the argument '--uncommitted' cannot be used with '[PROMPT]'`（`--base` / `--commit` 同理） | 二选一；想「审未提交改动 + 只看某类问题」就不给 target，在 stdin 里写清审哪些文件、看什么 |
| `--json` 事件流漏报命令 | Codex 在一个脚本式 `exec` 里连跑多条命令时，JSONL 只上报一条。实测失败的 `touch` 没出现在 JSONL 里，一度误判 Codex 编造了退出码，查 rollout 才发现它说的是真的 | 核实执行过程只看 rollout（`~/.codex/sessions/YYYY/MM/DD/rollout-*-<thread_id>.jsonl`）；脚本故意不统计命令数，免得报出假的「失败 0 条」 |
| codex 追加读 stdin | stderr 出现 `Reading additional input from stdin...` | 脚本总是显式喂 stdin（空串也喂），不让 codex 继承调用方的 stdin |
| review 用量报 0 | `turn.completed.usage` 全是 0 | 不代表没花额度；脚本此时不打印 tokens 行 |
| review --uncommitted 很慢 | 两行 diff 也跑了 5 分钟以上（实测超过 300 秒被转到后台） | 一律后台跑 |
| 会话落在共用目录 | thread 落在 `~/.codex/sessions`，和 ChatGPT.app 里的 Codex 共用 | 不加 `--ephemeral` 是为了能续聊；续聊一律用 thread_id——`--last` 取的是最新会话，可能抓到 App 里在同目录开的别的会话 |
| Codex 带着 Colar 的人设 | 回复以「Colar，…」开头、用中文 | `~/.codex/AGENTS.md` 全局生效，属正常；要英文或结构化输出就在 prompt 里写明 |

## Verification

```bash
# 冒烟：约 35k 输入 token，大部分命中缓存。期望回复 PONG，并打印 thread_id 和 rollout 路径
python3 -B ~/.claude/skills/codex/run_codex.py ask -C <session scratchpad 绝对路径> <<'EOF'
Reply with exactly the word PONG and nothing else. Do not run any commands.
EOF

# 只读硬拦：不调模型、不花额度。期望 Operation not permitted
CX=$(cd ~/.claude/skills/codex && python3 -B -c 'import run_codex; print(run_codex.find_codex_bin())')
"$CX" sandbox -c 'sandbox_mode="read-only"' -- touch <scratchpad 绝对路径>/probe.txt
```

## Why This Skill Exists

2026-11-03 Colar 问「能不能打通这里调用 codex mcp」。核实后发现：本机的 codex 只有 ChatGPT.app 内置的 0.166.0-alpha（不在 PATH），而官方 `codex mcp-server` 已于 2026-09-05 被上游删除。三条路——Bash 直调 / 自写薄 MCP 包 `codex exec` / 钉旧版用官方 MCP——Colar 拍板 Bash 直调：后两条最终也是在调 `codex exec`，MCP 只是外面多包一层。用途拍板「都要，默认只读」。

同一 session 的实测纠正了一个误判：JSONL 里看不到失败的 `touch`，一度以为 Codex 编造了退出码，查 rollout 才发现是事件流漏报。「核实只看 rollout」这条就是这么来的。

## Related

- `/code-review`：Claude 自己的审查。Codex 是额外的一双眼睛，不替代它
- `wt-discipline`：`write` 模式要和主工作树隔离时，先 `wt new` 建 worktree，再把 `-C` 指过去（Claude 和 Codex 别同时改同一棵树）
