# 变异自证读数

每条核心判据撤掉之后，管它的那份测试必须变红。脚本是同目录的 `run_mutations.py`：原地改一处文本、跑对应测试文件、
写回原字节并核对 sha256（对不上立刻退出 2）；开跑前先不带变异跑一遍基线，基线不绿不跑。

- 命令（仓根）：`python3 pr-loop/tests/run_mutations.py -- uvx --offline pytest -q -x -p no:cacheprovider`
- 被测提交：`cb1d9e6`，pytest 9.2.0，Python 3.13
- 结果：40/40 killed，脚本退出码 0；跑完 `git status` 里被跟踪的文件没有改动（每条都按哈希复原）

读数：killed = 测试红（退出码 1）· SURVIVED = 测试全绿，判据没被测住 · broken = 其他退出码，不算数。

| 编号 | 文件 | 撤掉的判据 | 测试文件 | 读数 |
|---|---|---|---|---|
| L1 | pr_lane.py | 任何目录下的 .claude 段算 AI 规则 | test_pr_lane.py | killed |
| L2 | pr_lane.py | 文件名以 CLAUDE / AGENTS 开头算 AI 规则 | test_pr_lane.py | killed |
| L3 | pr_lane.py | CLAUDE / AGENTS 不分大小写 | test_pr_lane.py | killed |
| L4 | pr_lane.py | 测试根下只有符合命名的才算测试（配置、__init__.py、辅助模块不算） | test_pr_lane.py | killed |
| L5 | pr_lane.py | 文档目录里的代码文件按代码算 | test_pr_lane.py | killed |
| L6 | pr_lane.py | 文档目录外只认 README，别的 .md 不算文档 | test_pr_lane.py | killed |
| L7 | pr_lane.py | 只差大小写的路径落标准档 | test_pr_lane.py | killed |
| L8 | pr_lane.py | 改名的旧路径也拿去比大小写 | test_pr_lane.py | killed |
| L9 | pr_lane.py | 新测试与已有测试同名落标准档 | test_pr_lane.py | killed |
| L10 | pr_lane.py | 同名比对也算测试根外按命名像测试的文件 | test_pr_lane.py | killed |
| L11 | pr_lane.py | 可执行文件、符号链接、子模块落标准档 | test_pr_lane.py | killed |
| L12 | pr_lane.py | 文件模式新旧两侧都看（删掉可执行文件也算） | test_pr_lane.py | killed |
| L13 | pr_lane.py | 高风险阈值是严格大于 | test_pr_lane.py | killed |
| L14 | pr_lane.py | 高风险只数可执行代码行，不数测试和数据 | test_pr_lane.py | killed |
| L15 | pr_lane.py | 改名时新旧两条路径都要在白名单上 | test_pr_lane.py | killed |
| L16 | pr_lane.py | 空改动落标准档 | test_pr_lane.py | killed |
| L17 | pr_lane.py | --raise 只能往上调 | test_pr_lane.py | killed |
| L18 | pr_lane.py | --dirty 并上暂存区（暂存后改回去的也算） | test_pr_lane.py | killed |
| L19 | pr_lane.py | --dirty 不读未跟踪 .env* 的内容 | test_pr_lane.py | killed |
| L20 | pr_lane.py | 本地分档器跟主干那份不一样时按主干那份判 | test_pr_lane.py | killed（定向） |
| K1 | known_red.py | 过期条目罩不住红 | test_known_red.py | killed |
| K2 | known_red.py | 到期日当天仍有效 | test_known_red.py | killed |
| K3 | known_red.py | 有效期不超过 max_days | test_known_red.py | killed |
| K4 | known_red.py | renewed 不能晚于今天 | test_known_red.py | killed |
| K5 | known_red.py | 逐条认领只罩住认领的那几条 | test_known_red.py | killed |
| K6 | known_red.py | 门转绿 → 名单该瘦身 | test_known_red.py | killed |
| K7 | known_red.py | 认领的条目通过了 → 该瘦身 | test_known_red.py | killed |
| G1 | gate_status.py | 缺必过门行 → failure | test_gate_status.py | killed |
| G2 | gate_status.py | 退出码非 0 却没有红行 → failure | test_gate_status.py | killed |
| G3 | gate_status.py | 有新红 → failure | test_gate_status.py | killed |
| G4 | gate_status.py | 结果的 sha 不是被测提交 → 不发 | test_gate_status.py | killed |
| G5 | gate_status.py | 脏工作区上跑的结果 → 不发 | test_gate_status.py | killed |
| B1 | batch.py | 高风险档不进批 | test_batch.py | killed |
| B2 | batch.py | 批次规矩从 origin/<主干> 读 | test_batch.py | killed |
| B3 | batch.py | 建分支之前先预演整批冲突 | test_batch.py | killed |
| B4 | batch.py | 预演一次报全，不在第一个冲突处停 | test_batch.py | killed |
| B5 | batch.py | 远端分支头 == PR 记的头 | test_batch.py | killed |
| B6 | batch.py | 全量门前删掉旧结果 | test_batch.py | killed |
| B7 | batch.py | 不 force push | test_batch.py | killed |
| B8 | batch.py | 每合进一个 PR 跑合并后检查，红了停在那个 PR | test_batch.py | killed |
| B9 | batch.py | 批次的分档器代码取 origin/<主干> 那份，不用运行者本地那份 | test_batch.py | killed（定向） |
| I1 | install.sh | AGENTS.md 段重复运行不重复追加 | test_install.py | killed |

L20、B9 是后加的两条，没有重跑整张表：用 `run_mutations.apply_and_run` 逐条跑，测试命令加 `-k classifier`
（只跑管「分档器取主干那份」的测试；基线两条都绿，变异后都红，退出码 1）。整张表重跑一次才能把「（定向）」去掉。
