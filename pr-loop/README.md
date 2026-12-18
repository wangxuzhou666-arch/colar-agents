# PR loop 起步包

把 PR loop 的分档、已知红、全量门标记、批次合并装进任何一个 git 仓。只用 Python 3.9+ 标准库、bash、git（批次要 2.38 以上）和 `gh`。

## 装什么

| 文件（装到目标仓 `scripts/pr-loop/`） | 做什么 |
|---|---|
| `pr_lane.py` | 从一段改动算出快档 / 标准档 / 高风险档，只能往上调 |
| `known_red.py` | 已知红名单的格式和判定：只拦新红，条目到期就重新拦 |
| `gate_status.py` | 把本机全量门的结论发成提交状态 `local-full-gate` |
| `batch.py` | 把几个标准档 PR 合进批次分支，跑全量门、发标记；永不合并 PR、不 force push |
| `pr_loop_config.py`、`pr-loop.schema.json` | 读、校验仓根的 `pr-loop.json`（字段说明在 schema 里） |
| `REVIEW-BRIEF.md` | AI 复审共用的简报：只有阻断级才返工 |

另外会在仓根生成 `pr-loop.json`（已有就不动），在 `AGENTS.md` 里写入 `<!-- pr-loop:begin -->` 到 `<!-- pr-loop:end -->` 之间的流程段。每个脚本的判据、输入输出、退出码都写在它自己的头注里。

## 怎么装

```bash
bash <起步包所在克隆>/pr-loop/install.sh <目标仓路径>
```

可以重复跑：脚本每次覆盖成最新版，`AGENTS.md` 的段原地刷新、不重复追加。安装不暂存、不提交，看过 `git status` 自己提交。`AGENTS.md` 里的标记不成对时退出 2，什么都不写。

装完、填完 `pr-loop.json` 之后：

- 校验配置：`python3 scripts/pr-loop/pr_lane.py --dirty`。配置不合法时退出 2，报错里点名是哪个字段；没有单独的校验命令。
- 装包这个改动自己是高风险档（起步包脚本约 1600 行可执行代码，超过缺省的 1500），照高风险档走：不进批，单独跑一次全量门、发标记（见下文「单独发标记」）。
- 主干有保护（规则集要求必须走 PR、必过 `local-full-gate`）时，直接推主干会被拒，装包也得开 PR：推分支、开 PR，在 PR 头的干净检出上跑全量门、发标记，核对可合并（都见下文「单独发标记」），再由仓主合。起步包进主干之前，批次用不了（`batch.py` 要主干上的配置和分档器，退出 2）。

## 单独发标记

高风险档、装包 PR 这类不进批的改动：在被测提交的干净检出上跑 `full_gate.command`，再

```bash
python3 scripts/pr-loop/gate_status.py --sha "$(git rev-parse HEAD)"   # 先加 --dry-run 看要发什么
```

提交要先推上去，标记只能挂在远端有的提交上。核对：`gh api repos/<owner>/<repo>/commits/<sha>/statuses`。

能不能合看 `gh pr view <N> --json isDraft,mergeStateStatus`，两个都要看：`isDraft` 是 `false`、`mergeStateStatus` 是 `CLEAN`。草稿 PR 过了必过检查也报 `CLEAN`，可草稿合不了，要先 `gh pr ready <N>`。刚推送完的几秒里两项都是 `UNKNOWN`，等一下再查。仓主合并用 `gh pr merge <N> --merge --match-head-commit <sha>`：PR 头不是核对过的那个提交就不合。

## 第一天要填 `pr-loop.json`

模板里的 `web/e2e`、`tests`、`lint`、`bash scripts/full_gate.sh` 都是占位，换成自己仓的。

| 字段 | 填什么 |
|---|---|
| `test_roots` | 测试根 → 测试文件命名，例如 `{"api/tests": ["test_*.py"], "web/tests": ["*.test.js"]}`。只有根下、名字符合的才算测试 |
| `docs_dirs` | 文档目录，例如 `["docs"]` |
| `full_gate.command` / `full_gate.results` | 全量门命令（在仓根 `bash -c` 跑），和它写出的结果 JSON 路径。门要自己记被测 sha 和是否脏树，按下面的格式写结果 |
| `required_gates` | 必过门名单，不能为空，名字和结果里每行的 `name` 逐字一致。结果里缺哪一行就发 failure |
| `batch_post_merge_command` | **默认是空的（模板里是 `null`），不填就等于没开语义冲突拦截**：两个 PR 文本不冲突、合到一起才红时，批次会一路合完、推送、开草稿 PR，到最后全量门才红，也说不出是合哪个 PR 时红的。填板块门或提交前快查（见下文批次一节） |
| `area_gate_command` | 板块门命令。没有脚本会跑它：它是每个 PR 进批前人和 AI 自己跑的那条（`AGENTS.md` 里引用），通常和 `batch_post_merge_command` 填同一条。没有就写 `null` |

主干不叫 `main` 时改 `main_branch`。其余字段（`high_risk_code_lines`、`code_suffixes`、`known_red`、`batch_pre_commands`）有缺省值，拼错的字段名直接报错。

全量门的结果 JSON（完整契约在 `gate_status.py` 头注）：

```json
{"sha": "<git rev-parse HEAD，门开跑时记>", "dirty": false, "exit_code": 1,
 "gates": [{"name": "api-tests", "ok": false, "failed": ["api/tests/test_a.py::test_b"]},
           {"name": "web-tests", "ok": true}]}
```

- `dirty`：门开跑时 `git status --porcelain --untracked-files=no` 非空就是 `true`，这样的结果不发标记。
- `failed` 可选；给了才能逐条对照已知红名单，id 的写法由你的门定，名单里照抄。
- 批次里跑时环境有 `PR_LOOP_SHA`、`PR_LOOP_RESULTS`（结果写到这个绝对路径）；自己手动跑时没有，门要能回落到配置里的路径。
- 结果文件在仓内时把它的目录（缺省 `.pr-loop/`）加进 `.gitignore`，不然 `pr_lane.py --dirty` 把它算成改动，文档小改也落标准档。

## 三档怎么合

先定档：`python3 scripts/pr-loop/pr_lane.py`（开发中途加 `--dirty`）。脚本退出码非 0 或输出读不懂，一律按标准档走。本地的分档器跟 origin 主干上的不一样（PR 改了 `pr_lane.py`）时，脚本自动改用主干那份判，PR 给不了自己降档。

| 档位 | 什么算 | 怎么合 |
|---|---|---|
| 快档 | 只碰测试根里的测试、文档目录、README，且没有结构性漏口（AI 规则文件、只差大小写的路径、与已有测试同名、可执行文件、符号链接） | 只跑相关测试、不审稿，过了板块门就请仓主合；不进批、不跑全量门。例外：主干规则集把 `local-full-gate` 设成必过检查时，PR 头上没有这个标记就合不了，快档也得拿一个：搭下一个批次（批次收快档），或单独跑一次全量门发标记 |
| 标准档 | 其余一切，包括认不出的 | 审到没有阻断级、过板块门，然后进批次；批次全量门无新红、仓主点头才合 |
| 高风险档 | 可执行代码增删行超过 `high_risk_code_lines` | 标准档的全部，再加依赖方检查；不进批，自己单独跑一次全量门并发标记 |

## 批次怎么跑

```bash
python3 scripts/pr-loop/batch.py 12 15 18
```

脚本依次：核对每个 PR 的头、分档（高风险档拒收；配置和分档器代码都取 `origin/<主干>` 上那份，PR 改配置、改分档器都管不到判它自己的这一批）→ 用 `git merge-tree` 把整批预演一遍，冲突一次列全，有冲突就不建分支 → 从主干切 `batch/<日期>-<序号>`，在独立工作树里逐个合 → 每合进一个 PR 跑一次 `batch_post_merge_command` → 推送、开草稿 PR → 跑 `batch_pre_commands` 和全量门 → 发 `local-full-gate`、打印摘要。合不合由仓主看摘要决定。

**为什么每合一个就跑一次检查**：预演只看得到文本冲突。两个 PR 文本上不冲突、合到一起才红（例如 A 带进来的文档检查把 B 的措辞判红），只有合完跑一遍才抓得到；红了脚本停在那个 PR，不合后面的。

退出码：0 无新红 · 1 全量门证不了绿 · 2 预检没过 · 3 合并冲突 · 4 推送、开 PR 或前置命令失败 · 5 合并后检查红了。

## 出了红怎么办

| 情况 | 怎么办 |
|---|---|
| 预演报冲突（退出码 3，没建分支） | 冲突的 PR 在自己的分支上吸收主干解掉，或移出这一批，再重跑 |
| 真合并冲突、合并后检查红、前置命令失败 | 按脚本打印的提示处理批次工作树，然后带同一串 PR 号加 `--resume <批次工作树>` 接着跑 |
| 全量门有新红 | 找出是哪个 PR 带来的，修在那个 PR 自己的分支上，再重跑批次 |
| 红修不完、又不该挡住所有合并 | 登记进已知红名单（格式见下）：每条写 `reason`（为什么红、谁认领）、`renewed`、`until`，有效期不超过 `known_red.max_days`。过期就重新拦，转绿了就删 |
| `gate_status.py` 退出 3、没发标记 | 结果文件缺失、记的 sha 不是这个提交或跑在脏树上：在干净树上对这个提交重跑全量门 |
| `gate_status.py` 退出 1 | 标记没发出去（没登录、断网、提交还没推送），门的结论不变；修好再发 |

已知红名单放在 `known_red.path`（缺省仓根 `pr-loop-known-red.json`），跟代码一起提交；每道门最多一条：

```json
{"version": 1, "entries": [
  {"gate": "api-tests", "reason": "负价格还不支持，后端组在修", "renewed": "2026-12-17", "until": "2027-01-10",
   "items": [{"id": "api/tests/test_a.py::test_b", "owner": "后端组"}]}]}
```

`gate` 是结果里的门名。`items` 可选：给了只罩住这几条，`id` 与结果 `failed` 里的写法逐字一致；不给就罩住整道门。
`renewed` 不能晚于今天，续期同时改 `renewed` 和 `until`。逐条判定写在 `known_red.py` 头注。

起步包自己的测试要 pytest（脚本本身只用标准库）：`python3 -m pytest pr-loop/tests`；变异自证的读数在 `tests/MUTATION.md`。
