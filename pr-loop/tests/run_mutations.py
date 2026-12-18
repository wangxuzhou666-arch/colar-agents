#!/usr/bin/env python3
"""变异自证：把起步包每条核心判据撤掉，跑管它的那份测试，测试必须变红。纯标准库，Python 3.9+。

做法：每条变异原地替换一处文本（原文必须在文件里恰好出现一次）→ 跑对应的测试文件 → 写回原字节，并核对
  sha256 与变异前一致；不一致立刻退出 2，不再往下跑。开跑前先不带变异跑一遍全部测试文件，基线不绿不跑。
读数：killed（测试红，退出码 1）· SURVIVED（测试全绿：判据没被测住）· broken（其他退出码，例如收集出错，不算数）。
输出：stdout 一张 markdown 表（编号、文件、撤掉的判据、测试文件、读数），可以直接贴进 MUTATION.md。
退出码：0 全部 killed · 1 有 SURVIVED 或 broken · 2 用法错、变异原文对不上、基线不绿、复原后哈希不符。

用法（在仓根跑；测试命令照原样跟在 -- 后面，脚本只往后追加测试文件路径）：
  python3 pr-loop/tests/run_mutations.py -- uvx --offline pytest -q -x -p no:cacheprovider
"""
from __future__ import annotations

import argparse
import hashlib
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent


@dataclass(frozen=True)
class Mutation:
    key: str
    file: str
    old: str
    new: str
    tests: str
    what: str


MUTATIONS = (
    Mutation("L1", "pr_lane.py", 'if any(part.casefold() == ".claude" for part in parts):', "if False:",
             "test_pr_lane.py", "任何目录下的 .claude 段算 AI 规则"),
    Mutation("L2", "pr_lane.py", "elif name.casefold().startswith(AI_RULE_PREFIXES):", "elif False:",
             "test_pr_lane.py", "文件名以 CLAUDE / AGENTS 开头算 AI 规则"),
    Mutation("L3", "pr_lane.py", "elif name.casefold().startswith(AI_RULE_PREFIXES):",
             "elif name.startswith(AI_RULE_PREFIXES):", "test_pr_lane.py", "CLAUDE / AGENTS 不分大小写"),
    Mutation("L4", "pr_lane.py",
             "elif root is not None and any(fnmatchcase(name, pattern) for pattern in config.test_roots[root]):",
             "elif root is not None:", "test_pr_lane.py",
             "测试根下只有符合命名的才算测试（配置、__init__.py、辅助模块不算）"),
    Mutation("L5", "pr_lane.py", "elif suffix in config.code_suffixes:",
             "elif suffix in config.code_suffixes and not in_docs:", "test_pr_lane.py", "文档目录里的代码文件按代码算"),
    Mutation("L6", "pr_lane.py", "elif name in README_NAMES:", 'elif name.endswith(".md"):', "test_pr_lane.py",
             "文档目录外只认 README，别的 .md 不算文档"),
    Mutation("L7", "pr_lane.py",
             "clashing = sorted(path for path in {change.old_path, change.new_path} if path in case)",
             "clashing = []", "test_pr_lane.py", "只差大小写的路径落标准档"),
    Mutation("L8", "pr_lane.py",
             "touched = {path for change in changes for path in (change.old_path, change.new_path)}",
             "touched = {change.new_path for change in changes}", "test_pr_lane.py", "改名的旧路径也拿去比大小写"),
    Mutation("L9", "pr_lane.py", "\n            and not clashing and change.new_path not in names)",
             "\n            and not clashing)", "test_pr_lane.py", "新测试与已有测试同名落标准档"),
    Mutation("L10", "pr_lane.py", "head_tests = sorted(path for path in at_head if looks_like_test(path, config))",
             'head_tests = sorted(path for path in at_head if classify(path, config)[0] == "tests")',
             "test_pr_lane.py", "同名比对也算测试根外按命名像测试的文件"),
    Mutation("L11", "pr_lane.py",
             "irregular = sorted(mode for mode in set(change.modes) if mode not in PLAIN_MODES)", "irregular = []",
             "test_pr_lane.py", "可执行文件、符号链接、子模块落标准档"),
    Mutation("L12", "pr_lane.py", "Change(old, new, status, (old_mode, new_mode), lines[(old, new)])",
             "Change(old, new, status, (new_mode,), lines[(old, new)])", "test_pr_lane.py",
             "文件模式新旧两侧都看（删掉可执行文件也算）"),
    Mutation("L13", "pr_lane.py", "if self.code_lines > self.threshold:", "if self.code_lines >= self.threshold:",
             "test_pr_lane.py", "高风险阈值是严格大于"),
    Mutation("L14", "pr_lane.py", 'if verdict.category == "code")', ")", "test_pr_lane.py",
             "高风险只数可执行代码行，不数测试和数据"),
    Mutation("L15", "pr_lane.py", "fast = (category in FAST_CATEGORIES and old_category in FAST_CATEGORIES",
             "fast = (category in FAST_CATEGORIES", "test_pr_lane.py", "改名时新旧两条路径都要在白名单上"),
    Mutation("L16", "pr_lane.py", "elif self.files and all(verdict.fast for verdict in self.files):",
             "elif all(verdict.fast for verdict in self.files):", "test_pr_lane.py", "空改动落标准档"),
    Mutation("L17", "pr_lane.py", "elif LANES.index(raise_to) > LANES.index(computed):", "elif True:",
             "test_pr_lane.py", "--raise 只能往上调"),
    Mutation("L18", "pr_lane.py",
             'tracked = union_changes(diff_changes(top, (base_sha,)) + diff_changes(top, ("--cached", base_sha)))',
             "tracked = diff_changes(top, (base_sha,))", "test_pr_lane.py", "--dirty 并上暂存区（暂存后改回去的也算）"),
    Mutation("L19", "pr_lane.py", ' or PurePosixPath(clean_name).name.startswith(".env")', "",
             "test_pr_lane.py", "--dirty 不读未跟踪 .env* 的内容"),
    Mutation("L20", "pr_lane.py", "if sources is not None and not is_running_copy(sources):", "if False:",
             "test_pr_lane.py", "本地分档器跟主干那份不一样时按主干那份判"),
    Mutation("K1", "known_red.py", "if today <= entry.until}", "}", "test_known_red.py", "过期条目罩不住红"),
    Mutation("K2", "known_red.py", "if today <= entry.until}", "if today < entry.until}", "test_known_red.py",
             "到期日当天仍有效"),
    Mutation("K3", "known_red.py", "if (until - renewed).days > max_days:", "if False:", "test_known_red.py",
             "有效期不超过 max_days"),
    Mutation("K4", "known_red.py", "if renewed > today:", "if False:", "test_known_red.py", "renewed 不能晚于今天"),
    Mutation("K5", "known_red.py", "return item in entry.items", "return True", "test_known_red.py",
             "逐条认领只罩住认领的那几条"),
    Mutation("K6", "known_red.py", "    elif row.ok:\n        return [entry.gate]", "    elif row.ok:\n        return []",
             "test_known_red.py", "门转绿 → 名单该瘦身"),
    Mutation("K7", "known_red.py",
             'return [f"{entry.gate}::{item}" for item in sorted(entry.items) if item not in row.failed]',
             "return []", "test_known_red.py", "认领的条目通过了 → 该瘦身"),
    Mutation("G1", "gate_status.py", "missing = [gate for gate in config.required_gates if gate not in present]",
             "missing = []", "test_gate_status.py", "缺必过门行 → failure"),
    Mutation("G2", "gate_status.py", "if exit_code != 0 and all(row.ok for row in rows):", "if False:",
             "test_gate_status.py", "退出码非 0 却没有红行 → failure"),
    Mutation("G3", "gate_status.py", "if verdict.new_reds:", "if False:", "test_gate_status.py", "有新红 → failure"),
    Mutation("G4", "gate_status.py", 'if raw.get("sha") != sha:', "if False:", "test_gate_status.py",
             "结果的 sha 不是被测提交 → 不发"),
    Mutation("G5", "gate_status.py", 'if raw.get("dirty") is not False:', "if False:", "test_gate_status.py",
             "脏工作区上跑的结果 → 不发"),
    Mutation("B1", "batch.py", 'if lane == "high":', "if False:", "test_batch.py", "高风险档不进批"),
    Mutation("B2", "batch.py", "config = base_config(top, local.main_branch)", "config = local", "test_batch.py",
             "批次规矩从 origin/<主干> 读"),
    Mutation("B3", "batch.py",
             '        preview_conflicts(top, git_out(top, 2, "rev-parse", f"refs/remotes/origin/{config.main_branch}")'
             ".strip(), prs)\n", "", "test_batch.py", "建分支之前先预演整批冲突"),
    Mutation("B4", "batch.py", "（{against}）：{'、'.join(conflicts)}\")", "（{against}）：{'、'.join(conflicts)}\"); break",
             "test_batch.py", "预演一次报全，不在第一个冲突处停"),
    Mutation("B5", "batch.py", "if remote != sha:", "if False:", "test_batch.py", "远端分支头 == PR 记的头"),
    Mutation("B6", "batch.py", "    results.unlink(missing_ok=True)", "    pass", "test_batch.py",
             "全量门前删掉旧结果"),
    Mutation("B7", "batch.py", '"push", "--quiet", "origin"', '"push", "--quiet", "--force", "origin"',
             "test_batch.py", "不 force push"),
    Mutation("B8", "batch.py", "            check_after_merge(batch, pr, batch.config.batch_post_merge_command)\n",
             "            pass\n", "test_batch.py", "每合进一个 PR 跑合并后检查，红了停在那个 PR"),
    Mutation("B9", "batch.py", "sources = pr_lane.main_classifier(top, config.main_branch)",
             "sources = {name: (Path(pr_lane.__file__).parent / name).read_bytes() for name in pr_lane.CLASSIFIER_FILES}",
             "test_batch.py", "批次的分档器代码取 origin/<主干> 那份，不用运行者本地那份"),
    Mutation("I1", "install.sh", "if counts == (0, 0):", "if True:", "test_install.py",
             "AGENTS.md 段重复运行不重复追加"),
)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_tests(command: list[str], test_file: str) -> int:
    return subprocess.run([*command, str(TESTS / test_file)], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode


def apply_and_run(mutation: Mutation, command: list[str]) -> int:
    path = KIT / mutation.file
    original = path.read_bytes()
    before = hashlib.sha256(original).hexdigest()
    text = original.decode("utf-8")
    if text.count(mutation.old) != 1:
        raise SystemExit(f"run_mutations：{mutation.key} 的原文在 {mutation.file} 里出现 {text.count(mutation.old)} 次，要恰好 1 次")
    try:
        path.write_text(text.replace(mutation.old, mutation.new), encoding="utf-8")
        return run_tests(command, mutation.tests)
    finally:
        path.write_bytes(original)
        if digest(path) != before:
            raise SystemExit(f"run_mutations：{mutation.file} 复原后 sha256 对不上，停下人工检查")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="变异自证：撤掉每条核心判据，对应测试必须变红。")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- 之后的测试命令前缀")
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("要在 -- 后面给测试命令，例如 -- uvx --offline pytest -q -x")
    for test_file in sorted({mutation.tests for mutation in MUTATIONS}):
        if run_tests(command, test_file) != 0:
            print(f"run_mutations：基线 {test_file} 不绿，变异读数没有意义", file=sys.stderr)
            return 2
    print("| 编号 | 文件 | 撤掉的判据 | 测试文件 | 读数 |\n|---|---|---|---|---|")
    outcomes = []
    for mutation in MUTATIONS:
        code = apply_and_run(mutation, command)
        outcome = "killed" if code == 1 else ("SURVIVED" if code == 0 else f"broken（退出码 {code}）")
        outcomes.append(outcome)
        print(f"| {mutation.key} | {mutation.file} | {mutation.what} | {mutation.tests} | {outcome} |", flush=True)
    killed = outcomes.count("killed")
    print(f"\n{killed}/{len(outcomes)} killed")
    return 0 if killed == len(outcomes) else 1


if __name__ == "__main__":
    sys.exit(main())
