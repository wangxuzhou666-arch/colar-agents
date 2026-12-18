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

## 第一天要填 `pr-loop.json`

| 字段 | 填什么 |
|---|---|
| `test_roots` | 测试根 → 测试文件命名，例如 `{"api/tests": ["test_*.py"]}`。只有根下、名字符合的才算测试 |
| `docs_dirs` | 文档目录，例如 `["docs"]` |
| `full_gate.command` / `full_gate.results` | 全量门命令，和它写出的结果 JSON 路径。结果格式见 `gate_status.py` 头注：要记被测 sha、是否脏树、整体退出码、每道门一行 |
| `required_gates` | 必过门名单，不能为空。结果里缺哪一行就发 failure |
| `batch_post_merge_command` | 建议填板块门或提交前快查（见下文批次一节）；没有就写 `null` |
| `area_gate_command` | 板块门命令，没有就写 `null` |

主干不叫 `main` 时改 `main_branch`。其余字段（`high_risk_code_lines`、`code_suffixes`、`known_red`、`batch_pre_commands`）有缺省值，拼错的字段名直接报错。

## 三档怎么合

先定档：`python3 scripts/pr-loop/pr_lane.py`（开发中途加 `--dirty`）。脚本退出码非 0 或输出读不懂，一律按标准档走。本地的分档器跟 origin 主干上的不一样（PR 改了 `pr_lane.py`）时，脚本自动改用主干那份判，PR 给不了自己降档。

| 档位 | 什么算 | 怎么合 |
|---|---|---|
| 快档 | 只碰测试根里的测试、文档目录、README，且没有结构性漏口（AI 规则文件、只差大小写的路径、与已有测试同名、可执行文件、符号链接） | 只跑相关测试、不审稿，过了板块门就请仓主合；不进批、不跑全量门 |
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
| 红修不完、又不该挡住所有合并 | 登记进已知红名单：每条写 `reason`（为什么红、谁认领）、`renewed`、`until`，有效期不超过 `known_red.max_days`。过期就重新拦，转绿了就删 |
| `gate_status.py` 退出 3、没发标记 | 结果文件缺失、记的 sha 不是这个提交或跑在脏树上：在干净树上对这个提交重跑全量门 |
| `gate_status.py` 退出 1 | 标记没发出去（没登录、断网、提交还没推送），门的结论不变；修好再发 |

起步包自己的测试：`pytest pr-loop/tests`；变异自证的读数在 `tests/MUTATION.md`。
