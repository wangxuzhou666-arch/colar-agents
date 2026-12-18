# GitHub Conventions — 仓库分类、分支、合并、CI、Review

> 读者：在 Colar 的仓库里提交、开 PR、合并的 agent，以及 Colar 本人。
> 定位：跨仓库的 GitHub 操作规范（2026-12-16 定）。仓库设置（topic、合并方式、ruleset）已按本文件配好；本文件说明规则和理由，agent 照此配合。
> 本文件不列私有仓库名：每个仓归哪类看它的 topic，归哪档看 topic + 可见性 + 是否归档。

## 1. 分类：每个仓一个 `cat-*` topic

| topic | 含义 |
|---|---|
| `cat-startup` | 创业项目（自建）。复制别人做的创业项目另加 topic `startup-clone` |
| `cat-work` | 工作：求职作品、实习成果、笔试、开源贡献的 fork、个人主页 |
| `cat-infra` | 个人 AI 基建：agent 环境、memory、塔台 |
| `cat-life` | 生活工具 |
| `cat-learning` | 学习、实验 |

按类查看：`gh repo list wangxuzhou666-arch --topic cat-work`。新建仓必须当场写描述、打 `cat-*` topic（见 §8）。

## 2. 档位：规则按档配，不一刀切

| 档 | 判定 | main 规则（ruleset） | 合并方式 | CI |
|---|---|---|---|---|
| **A 产品** | `cat-startup` 且在用 | `main-protection`：禁强推、禁删除、必须走 PR，**无人可绕过** | 沿用仓库现有方式（有部署记录依赖的不改） | 有则必过；只有本机门禁的，补上 GitHub 必过检查前算已知缺口 |
| **B 公开作品** | 公开、在用、非 fork | `main-safety`（禁强推、禁删除，无人可绕过）+ `main-pr-ci`（必须走 PR、列出的检查必过；仓库管理员可绕过，只在急用时直推） | 只许 squash | 必须有在 `pull_request` 上跑的检查 |
| **C 私有自用** | 私有、在用、非 `cat-startup`；加上机器人直推 main 的仓、个人主页 README 仓 | `main-safety` | 只许 squash | 有就保留（如密钥扫描） |
| **D 存档** | 不再推进 | 归档成只读（`gh repo archive`，随时可解除） | — | — |

- fork 不加规则，跟随上游；上游 PR 还开着时不归档（归档后分支只读，PR 没法再推）。
- 必过检查只能选**每个 PR 都会跑**的 job：带 `paths` 过滤的工作流在 PR 不碰那些路径时不跑，必过检查会一直等。
- 配规则用 `scripts/github_repo_rules.py`（`safety` / `tierA` / `prci` 三种），不手点网页。

## 3. 分支与 main

- main 永远可用：能构建、测试是绿的、可以随时部署。
- 改动在短命分支上做，命名 `类型/主题`：`feat/`、`fix/`、`docs/`、`chore/`、`refactor/`、`test/`、`ci/`。一个分支只做一件事。
- 合并后 GitHub 自动删分支（各仓已开 `delete_branch_on_merge`）。
- 不留长期开发分支：一个分支积压超过两周没合，要么合、要么拆小、要么关掉。
- 默认分支一律叫 `main`。

## 4. Commit

- 英文 Conventional Commits：`type(scope): summary`，type 取 `feat` / `fix` / `docs` / `chore` / `refactor` / `test` / `ci` / `perf` / `build` / `revert`。
- squash 合并时 **PR 标题就是 main 上的提交标题**、PR 正文是提交正文，所以 PR 标题按同一格式写。
- 自己的仓按 harness 要求带 `Co-Authored-By` 行；外部开源仓不带 AI 署名（`scripts/hooks/ai_attribution_guard.sh` 硬拦）。

## 5. PR 与 Code Review

- 一人开发：GitHub 不允许批准自己的 PR，所以 ruleset 里批准数是 0，review 靠流程保证。
- **合并前跑 `/code-review`**，发现用 house-rules 记账（`/house-rules:review`），反复出现的问题沉淀成 `CODING-STYLE.md` 规则（`/house-rules:maintain`）。
- PR 正文写三件事：改了什么、为什么、怎么验证的。
- 一个改动从开工到上线的完整流程（六段、每个节点的规则、怎么自我改进）在 [`PR-LOOP.md`](PR-LOOP.md)；本节只是其中「审稿」和「合并」两处的要点。
- CI 红了不合。管理员绕过（B 档直推 main）只用于急修，提交信息里写明原因。

## 6. 依赖更新

- Dependabot **每月**跑一次，每个生态的 minor + patch 合成一个 PR。
- `.github/workflows/dependabot-automerge.yml` 给 minor / patch 开自动合并：必过检查绿了 GitHub 自动 squash 进 main，红了就留着等人看。
- major 更新、以及含 major 的分组，单独成 PR 由人审。
- 样板：Agent2B 的 `.github/dependabot.yml` 与 `.github/workflows/dependabot-automerge.yml`（action 一律钉完整 commit SHA，后面注释版本号）。

## 7. CD

- 只从 main 部署；汇报部署状态时写明 `@SHA`，档位按 SOUL 的五档（代码写完 / 已推送 / 测试通过 / 已合并 / 已部署）。
- 静态站（GitHub Pages、Vercel）由 push 到 main 自动部署；有服务器的产品按各仓自己的部署脚本走，部署记录留在仓里。

## 8. 新建仓清单

1. 先定公开还是私有：创业相关默认私有。
2. 写描述，打一个 `cat-*` topic。
3. 合并设置：只许 squash、PR 标题做提交标题、合并后删分支、允许自动合并：
   `gh api -X PATCH repos/<owner>/<repo> -F allow_squash_merge=true -F allow_merge_commit=false -F allow_rebase_merge=false -f squash_merge_commit_title=PR_TITLE -f squash_merge_commit_message=PR_BODY -F delete_branch_on_merge=true -F allow_auto_merge=true`
4. 按档位配 ruleset：`python3 scripts/github_repo_rules.py safety <owner/repo>`，B 档再加 `prci`。
5. B 档：先合进一个在 `pull_request` 上跑的 CI，再把它的 job 名设成必过检查。

## 9. 已知缺口

- A 档产品仓的门禁目前只在本机脚本里，GitHub 上没有必过检查。补法是本机全量门跑完发 commit status、ruleset 把它设成必过（`github_repo_rules.py tierA --local-checks`，见 `PR-LOOP.md` 第 5 节），先发标记、确认每个 PR 都带上之后再开必过；要不要另外在 GitHub Actions 上跑一个快速门，之后再定。
- 本仓（colar-agents）的 CI 只有带 `paths` 过滤的 agent 校验，不能设成必过检查；在补上每个 PR 都跑的检查之前，按 C 档执行。
