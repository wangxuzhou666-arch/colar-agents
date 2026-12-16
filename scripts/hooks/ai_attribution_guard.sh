#!/usr/bin/env bash
# PreToolUse(Bash) 机械硬拦 —— 外部开源仓的提交消息 / PR 文本里不许写 AI 工具署名。
#
# 规则（Colar 2026-10-31 定，见 colar-memory/project_github_influence_harness.md「主线 / 辅线」；2026-11-04 批准做成 hook）：
#   对外贡献只在 PR 正文写一句「Prepared with AI assistance.」，不点名 AI 工具；提交不带 Claude 共同作者行。
#   例外（Colar 2026-11-05 定）：仓库的 AI 政策明确要求写出工具名时（pandas、scipy、sphinx、storybook 等），PR 正文
#   用纯文本照写。纯文本工具名本来就不在下面的拦截范围里（2026-11-05 实测放行），署名行、页脚和链接照样拦。
# 为什么进机械层（2026-11-04 实证）：规则原先只是文本，而 harness 默认的署名提示每个 session 都要求提交末尾加
#   Co-Authored-By: Claude …、PR 正文末尾加「🤖 Generated with [Claude Code](…)」。同一个 session 里 software-agent-sdk
#   有 4 个本地提交和 1 个已推送提交带上了该行、PR #6451 正文带上了页脚，事后手工清掉。文本规则敌不过每次都注入的
#   默认提示 → 按 SOUL Tool-Call Discipline「机械 → hook」。准入同 bash_pitfall_guard 规则 8 / 9 的例外：推到公开仓
#   就收不回，踩一次就够。
#
# 判定（两条同时成立才拦）：
#   1. 命令把 AI 工具署名写进提交消息或 PR 文本：
#      - git commit：-m / --message 的文本、-F / --file 的文件内容（- = stdin：heredoc / here-string / 管道上游）、
#        --trailer 的值里，有 Co-Authored-By 行点名 Claude 或 Anthropic（不分大小写；noreply@anthropic.com 算，
#        Claudette 这类紧贴字母的人名不算），或有「Generated with [Claude Code]」页脚；
#        --amend 不给新消息时沿用 HEAD 的消息、-C / -c <提交> 沿用该提交的消息：被沿用的消息里有上述行也拦
#        （同一条命令里前面已有改动 HEAD 的 git 命令时，钩子读到的是旧 HEAD，跳过这一项）。
#      - gh pr create / gh pr edit：--body / -b 的文本、--body-file / -F 的文件内容（- = stdin）、--title / -t 里，
#        有「Generated with [Claude Code]」、claude.com/claude-code 链接（含旧版 claude.ai/code），或上述 Co-Authored-By 行。
#        裸链接只在 PR 文本里拦：提交消息里引用 Claude Code 文档可能是正当内容。
#   2. 目标仓是外部仓：仓库（payload 的 cwd，同一条命令里 cd 过就跟着走；git -C <路径> 优先）有任何一个 GitHub remote
#      的 owner 不是 wangxuzhou666-arch（不分大小写）。gh：--repo / -R OWNER/REPO 优先，其次 gh pr edit 的 PR 链接、
#      GH_REPO=OWNER/REPO 前缀，最后才看 cwd 仓的 remote。
#      remote 全归 wangxuzhou666-arch / 没有 remote / 只有非 GitHub remote（huggingface 等）/ 不在 git 仓 → 放行。
#      注意字面规则的推论：「origin 是自己、另一个 remote 是别人」的仓（例如保留了 fork 来源 upstream 的仓）也算外部。
# 只是「提到」不算写入：grep / git log --grep 的参数、sed / grep 的删除表达式、管道上游是 git log / sed / grep 这类
#   变换命令时，内容按未知处理不拦——清理已有署名的命令（git log -1 --format=%B | sed '/Co-Authored-By/d' |
#   git commit --amend -F -）必须能跑。被同一条命令里前面的非只读命令（sed -i 等）碰过的文件，不信磁盘上的旧内容。
#
# 拦截文案：点名命中的那一行和来源、外部仓的依据（remote 名 → owner/repo；不打印 URL，防 token 进模型上下文），
#   要求删掉该行、需要披露时 PR 正文写「Prepared with AI assistance.」。
#   不设 ALLOW_* 放行前缀：本 hook 只拦署名行、页脚和链接，这三样没有合法例外（要披露就用上面那句，仓库要求时
#   再加纯文本工具名），放行口只会被默认署名提示诱导着用。
#
# 已知边界（宁漏勿误、不追）：
#   - 不经 Claude Bash 工具的提交（Colar 手敲、Codex、IDE）；git push 不扫已有提交（兜底只能靠推送前人工看）；
#   - cherry-pick / rebase / merge --squash 带过来的旧消息；不带 -m 走编辑器 / commit.template / MERGE_MSG；
#   - gh pr create --fill / --fill-first / --fill-verbose 拿提交消息当正文（新提交已被本 hook 拦住，所以是传递性兜底）；
#   - gh api / gh pr comment / gh pr review / gh issue 等其他写 GitHub 文本的入口；git 别名、长选项缩写（--mess）、
#     git --git-dir / --work-tree（按 cwd 判仓）；
#   - 命令替换和管道只认 cat / echo / printf 这几种原样输出的命令，变量只认本条命令里的赋值；
#   - 解析不了（引号 / 括号不平衡）、cd 到推断不了的目录、查不到 remote → 放行。
#
# fail-open：判定器缺失 / 崩溃 / 输出空 → 放行（exit 0），绝不因 hook 自身出错阻断工具。
# 性能：payload 里既没有 commit、也没有 gh…pr 字样直接 exit 0，不起 python；只有命中署名或要沿用旧消息时才跑 git 查询。
# 判定器：同目录 ai_attribution_check.py（import 同目录 shell_segments.py / git_safety_check.py）。
# 自证测试：bash scripts/hooks/tests/test_ai_attribution_guard.sh

input=$(cat 2>/dev/null || true)
[ -z "$input" ] && exit 0

case "$input" in
  *commit*|*gh*pr*) ;;
  *) exit 0 ;;
esac

checker="$(dirname "${BASH_SOURCE[0]}")/ai_attribution_check.py"
[ -f "$checker" ] || exit 0

out=$(printf '%s' "$input" | python3 "$checker" 2>/dev/null || true)
[ -n "$out" ] && printf '%s' "$out"
exit 0
