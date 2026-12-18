#!/usr/bin/env python3
"""PR 分档：从一段改动机械地算出它该走快档、标准档还是高风险档。纯标准库，Python 3.9+。

用途
  每轮审稿前、开 PR 前各跑一次，以最后一次为准。档位只决定这个改动走六段里的哪几段，不改任何一道门的判定。

判据
  高风险档  可执行代码（归「代码」类的文件，按 pr-loop.json 的 code_suffixes 认）的增删行 > high_risk_code_lines。
  快档      改动不为空，碰到的每个文件都在快档白名单上，且没有下面任何一条结构性漏口。
  标准档    其余。认不出的一律落这里：白名单漏判的方向只能是「多审」，不能是「少审」。

  快档白名单只有两类，且只认普通文件（文件模式 100644；新增 / 删除那一侧的 000000 也算）：
    测试  test_roots 点名的测试根下（任意深度）、文件名符合该根测试命名（fnmatch，区分大小写）的文件。
          测试根下其余一切——辅助模块、配置、夹具、__init__.py、conftest.py、README——归「测试基础设施」，不在白名单上。
          不按文件名猜：测试根以外叫 test_*.py 的文件不算测试。
    文档  docs_dirs 下的文件（后缀是代码的除外：文档目录里的 .py / .sh 是脚本），加上文档目录以外文件名恰为
          README / README.md / README.txt / README.rst 的文件。

  结构性漏口（任何一条命中，即使文件本身是文档或测试，也落标准档）：
    1. AI 规则：路径里任何一段是 .claude（不分大小写），或文件名不分大小写以 CLAUDE / AGENTS 开头（任何目录，
       CLAUDE.local.md、AGENTS.override.md 都算）。AI 照着它们干活，对 AI 来说就是代码。
    2. 只差大小写：改动里的路径（改名、删除的旧路径也算）与头上另一条路径只差大小写。不分大小写的磁盘上，
       两条路径检出到同一个文件，后写的盖掉先写的。
    3. 测试同名：新出现的测试文件（新增，或改名 / 复制的新路径）与头上另一个测试同名（测试根里的测试，或任何位置
       文件名符合某条测试命名的文件）。没有 __init__.py 的 pytest 目录按文件名导入，两个同名文件让全量收集中断。
    4. 不是普通文件：可执行（100755）、符号链接（120000）、子模块（160000），新旧任一侧都算；只改权限也算碰过。
    5. 认不出：不归文档、测试两类的文件（代码、测试基础设施、配置、数据、没见过的后缀）。
  改名时新旧两条路径都要在白名单上。改动为空（base 与 head 之间什么都没变）也算认不出，落标准档。

范围
  缺省：已提交的 base...head，base 缺省为 head 与 origin/<main_branch> 的合并基。开 PR 前用它，PR 的档位以它为准。
  --dirty：base 到工作区为止，已暂存、未暂存、未跟踪（未被 ignore）的都算；暂存区与工作区各取一份 diff 再合并，
    暂存后又在工作区改回去的文件，下一次 commit 照样会带上。未跟踪的、指向目录的符号链接不算（有的工具这样挂依赖
    目录；真提交进去，缺省范围会把它认成符号链接）。未跟踪的 .env* 不读内容，只记路径。

分档器取主干那份
  origin/<main_branch> 上装了起步包（scripts/pr-loop/ 下有 pr_lane.py 与 pr_loop_config.py）、而正在跑的这两份
  跟它逐字节不一样时，不用本地这份算：把主干那两份写进临时目录，原样带着参数重跑，转述它的输出和退出码，
  stderr 多一行说明。否则改了分档器的 PR 就由改过的分档器判它自己（把快档条件放宽，给自己判快档）。
  配置仍按 --config / 仓根的 pr-loop.json 读：改配置的 PR 碰到 pr-loop.json 本身就落标准档。
  主干上还没装（装起步包的那个 PR）就用本地这份。

只能往上调
  --raise standard|high 必须带 --reason，低于算出的档位直接拒绝（退出码 1）。
  调用方的规矩：本脚本退出码非 0、或输出读不懂，一律按标准档走——快档只给成功算出快档的改动；
  非 0 时也不能据此认定「不是高风险」，修好调用重跑。

输入：当前目录所在仓（或 --repo）、仓根的 pr-loop.json（或 --config）、git 引用。
输出：stdout 一个 JSON 对象：lane（最终档位）、computed_lane、raised_from / reason、code_lines、high_risk_code_lines、
  base / head / dirty、files（每个文件的路径、状态、行数、归类、是否在白名单上、理由）。stderr 一行中文摘要。
  只读：只跑 git rev-parse / merge-base / diff / ls-files / ls-tree / cat-file，--dirty 另读未跟踪文件数行数；
  不联网，除了重跑主干那份分档器用的临时目录（跑完即删）不写文件。
退出码：0 算出档位 · 1 --raise 低于算出的档位 · 2 用法错、配置不合法、git 读不了（ref 不存在、没有 origin/<main> 等）。
  非 0 时 stdout 为空。

用法
  python3 scripts/pr-loop/pr_lane.py                    # base = HEAD 与 origin/main 的合并基，head = HEAD
  python3 scripts/pr-loop/pr_lane.py --dirty            # 同一 base，到工作区为止
  python3 scripts/pr-loop/pr_lane.py --base <ref> --head <ref>
  python3 scripts/pr-loop/pr_lane.py --raise high --reason "动了鉴权"
"""
from __future__ import annotations

import argparse
import json
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import pr_loop_config  # noqa: E402  同目录模块，装进目标仓后也是兄弟文件

KIT_DIR = "scripts/pr-loop"                         # install.sh 装进目标仓的位置
CLASSIFIER_FILES = ("pr_lane.py", "pr_loop_config.py")

LANES = ("fast", "standard", "high")   # 由低到高；--raise 只能往右走
LANE_ZH = {"fast": "快档", "standard": "标准档", "high": "高风险档"}
FAST_CATEGORIES = ("docs", "tests")
README_NAMES = ("README", "README.md", "README.txt", "README.rst")
AI_RULE_PREFIXES = ("claude", "agents")
PLAIN_MODES = ("100644", "000000")      # 000000 是新增 / 删除那一侧的空模式
MODE_ZH = {"100755": "可执行文件", "120000": "符号链接", "160000": "子模块"}
APPEARED_STATUSES = ("A", "R", "C", "?")  # 头上有、base 上没有的路径；? 是未跟踪文件


class GitError(RuntimeError):
    """git 命令失败：ref 不存在、不在仓里、没有 origin/<main>……"""


class DowngradeRefused(ValueError):
    """--raise 低于算出的档位。"""


@dataclass(frozen=True)
class Change:
    old_path: str
    new_path: str
    status: str               # git 的状态字母（A/M/D/R/C/T）；未跟踪记 ?
    modes: tuple[str, ...]    # 这次改动里出现过的文件模式（新旧两侧；--dirty 合并两份 diff 时取并集）
    lines: int                # 增 + 删；二进制、符号链接记 0


@dataclass(frozen=True)
class FileVerdict:
    change: Change
    category: str             # 新路径的类别
    old_category: str         # 旧路径的类别（不是改名时与 category 相同）
    fast: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class LaneReading:
    base: str
    head: str
    dirty: bool
    files: tuple[FileVerdict, ...]
    code_lines: int
    threshold: int

    @property
    def lane(self) -> str:
        if self.code_lines > self.threshold:
            return "high"
        elif self.files and all(verdict.fast for verdict in self.files):
            return "fast"
        else:
            return "standard"


def test_root_of(path: str, config: pr_loop_config.Config) -> str | None:
    """路径所在的测试根；嵌套时取最长的那个。"""
    roots = [root for root in config.test_roots if path.startswith(root + "/")]
    return max(roots, key=len, default=None)


def classify(path: str, config: pr_loop_config.Config) -> tuple[str, str]:
    """一条路径 → (类别, 理由)。类别：ai_rules / tests / test_infra / code / docs / other；只有 docs、tests 在白名单上。"""
    parts = path.split("/")
    name = parts[-1]
    root = test_root_of(path, config)
    suffix = PurePosixPath(name).suffix.lower()
    in_docs = any(path.startswith(directory + "/") for directory in config.docs_dirs)
    if any(part.casefold() == ".claude" for part in parts):
        return "ai_rules", "路径里有一段是 .claude（不分大小写）：AI 规则，对 AI 来说就是代码"
    elif name.casefold().startswith(AI_RULE_PREFIXES):
        return "ai_rules", f"文件名 {name} 以 CLAUDE / AGENTS 开头（不分大小写）：AI 规则"
    elif root is not None and any(fnmatchcase(name, pattern) for pattern in config.test_roots[root]):
        return "tests", f"测试根 {root}/ 下、文件名符合测试命名（{'、'.join(config.test_roots[root])}）"
    elif root is not None:
        return "test_infra", f"在测试根 {root}/ 下但文件名不符合测试命名：辅助模块、配置、夹具都不算测试"
    elif suffix in config.code_suffixes:
        return "code", f"可执行代码（后缀 {suffix}）" + ("；在文档目录里也按代码算" if in_docs else "")
    elif in_docs:
        return "docs", "文档目录下的文件"
    elif name in README_NAMES:
        return "docs", "文档目录以外的 README"
    else:
        return "other", "认不出类别（配置、数据、构建文件、没见过的后缀……），按标准档"


def looks_like_test(path: str, config: pr_loop_config.Config) -> bool:
    """文件名符合任一测试根的命名：测试根以外这样的文件也可能被测试运行器按文件名收集。"""
    name = path.rsplit("/", 1)[-1]
    return any(fnmatchcase(name, pattern) for patterns in config.test_roots.values() for pattern in patterns)


def parse_raw(raw: str) -> list[tuple[str, str, str, str, str]]:
    """`git diff --raw -z`：`:旧模式 新模式 旧sha 新sha 状态\\0路径\\0`，改名 / 复制带两条路径（旧、新）。
    返回 (状态字母, 旧模式, 新模式, 旧路径, 新路径)。"""
    fields = raw.split("\0")   # 输出以 \0 结尾，最后一段恒为空串，循环靠它停下
    entries = []
    i = 0
    while fields[i]:
        old_mode, new_mode, _old_sha, _new_sha, status = fields[i].lstrip(":").split(" ")
        width = 2 if status[0] in "RC" else 1
        paths = fields[i + 1:i + 1 + width]
        entries.append((status[0], old_mode, new_mode, paths[0], paths[-1]))
        i += 1 + width
    return entries


def parse_numstat(raw: str) -> dict[tuple[str, str], int]:
    """`git diff --numstat -z`：普通文件 `增\\t删\\t路径\\0`；改名 `增\\t删\\t\\0旧路径\\0新路径\\0`；二进制的增删是 `-`。"""
    fields = raw.split("\0")
    lines: dict[tuple[str, str], int] = {}
    i = 0
    while fields[i]:
        added, deleted, path = fields[i].split("\t", 2)
        if path:
            key = (path, path)
            i += 1
        else:
            key = (fields[i + 1], fields[i + 2])
            i += 3
        lines[key] = 0 if added == "-" else int(added) + int(deleted)
    return lines


def git(top: Path, *args: str) -> str:
    completed = subprocess.run(["git", "-C", str(top), *args], capture_output=True, text=True,
                               encoding="utf-8", errors="surrogateescape")
    if completed.returncode != 0:
        raise GitError(f"git {' '.join(args)} 失败：{completed.stderr.strip() or f'退出码 {completed.returncode}'}")
    return completed.stdout


def toplevel(start: Path) -> Path:
    return Path(git(start, "rev-parse", "--show-toplevel").strip())


def resolve_commit(top: Path, ref: str) -> str:
    return git(top, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").strip()


def diff_changes(top: Path, diff_range: tuple[str, ...]) -> list[Change]:
    """--numstat 不带文件模式与状态，另取一份 --raw；两份用同样的改名探测，按 (旧路径, 新路径) 对上。"""
    options = ("-z", "--find-renames", "--no-ext-diff", "--no-textconv", *diff_range)
    lines = parse_numstat(git(top, "diff", "--numstat", *options))
    return [Change(old, new, status, (old_mode, new_mode), lines[(old, new)])
            for status, old_mode, new_mode, old, new in parse_raw(git(top, "diff", "--raw", *options))]


def union_changes(changes: list[Change]) -> list[Change]:
    """暂存区与工作区两份 diff 合并：同一对新旧路径只留一条，文件模式取并集，行数取大的那份。"""
    merged: dict[tuple[str, str], Change] = {}
    for change in changes:
        key = (change.old_path, change.new_path)
        kept = merged.get(key, change)
        merged[key] = Change(kept.old_path, kept.new_path, kept.status, tuple(sorted({*kept.modes, *change.modes})),
                             max(kept.lines, change.lines))
    return list(merged.values())


def added_lines(path: Path) -> int:
    """整文件新增的行数，口径同 git numstat：前 8000 字节里有 NUL 算二进制、记 0；末行没有换行也算一行。"""
    with path.open("rb") as stream:
        head = stream.read(8000)
        if b"\0" in head:
            return 0
        newlines, last = head.count(b"\n"), head[-1:]
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            newlines += chunk.count(b"\n")
            last = chunk[-1:]
    return newlines + int(last not in (b"", b"\n"))


def untracked_change(top: Path, name: str) -> Change:
    path = top / name
    if name.endswith("/"):
        mode = "160000"   # 未跟踪的嵌套仓：git add 会把它记成子模块
    elif path.is_symlink():
        mode = "120000"
    elif path.stat().st_mode & stat.S_IXUSR:
        mode = "100755"
    else:
        mode = "100644"
    clean_name = name.rstrip("/")
    skip_read = mode in ("160000", "120000") or PurePosixPath(clean_name).name.startswith(".env")
    return Change(clean_name, clean_name, "?", ("000000", mode), 0 if skip_read else added_lines(path))


def untracked_changes(top: Path) -> list[Change]:
    names = [name for name in git(top, "ls-files", "-z", "--others", "--exclude-standard").split("\0") if name]
    return [untracked_change(top, name) for name in names
            if not ((top / name).is_symlink() and (top / name).is_dir())]


def head_paths(top: Path, head_sha: str, dirty: bool, untracked: list[Change]) -> set[str]:
    """头上的全部文件路径。--dirty 的头是工作区：暂存区里的加上未跟踪的（同 diff 合并暂存区的理由）。"""
    if dirty:
        listed = git(top, "ls-files", "-z", "--cached").split("\0")
        return {name for name in listed if name} | {change.new_path for change in untracked}
    else:
        listed = git(top, "ls-tree", "-r", "-z", "--name-only", "--full-tree", head_sha).split("\0")
        return {name for name in listed if name}


def case_clashes(touched: set[str], at_head: set[str]) -> dict[str, tuple[str, ...]]:
    """改动里的路径 → 头上与它只差大小写的别的路径；删掉的旧路径不在头上，照样拿去比。"""
    by_folded: dict[str, list[str]] = {}
    for path in sorted(at_head):
        by_folded.setdefault(path.casefold(), []).append(path)
    others = {path: tuple(other for other in by_folded.get(path.casefold(), ()) if other != path)
              for path in sorted(touched)}
    return {path: found for path, found in others.items() if found}


def name_clashes(appeared: set[str], at_head: set[str], config: pr_loop_config.Config) -> dict[str, tuple[str, ...]]:
    """新出现的测试文件 → 头上与它同名的别的测试。"""
    head_tests = sorted(path for path in at_head if looks_like_test(path, config))
    new_tests = sorted(path for path in appeared if classify(path, config)[0] == "tests")
    others = {path: tuple(other for other in head_tests
                          if other != path and PurePosixPath(other).name == PurePosixPath(path).name)
              for path in new_tests}
    return {path: found for path, found in others.items() if found}


def judge_change(change: Change, config: pr_loop_config.Config, case: dict[str, tuple[str, ...]],
                 names: dict[str, tuple[str, ...]]) -> FileVerdict:
    category, reason = classify(change.new_path, config)
    old_category, old_reason = classify(change.old_path, config)
    reasons = [reason]
    if change.old_path != change.new_path:
        reasons.append(f"改名前 {change.old_path}：{old_reason}")
    irregular = sorted(mode for mode in set(change.modes) if mode not in PLAIN_MODES)
    reasons += [f"文件模式 {mode}（{MODE_ZH[mode]}），不是普通文件" for mode in irregular]
    clashing = sorted(path for path in {change.old_path, change.new_path} if path in case)
    reasons += [f"{path} 与 {'、'.join(case[path])} 只差大小写" for path in clashing]
    if change.new_path in names:
        reasons.append(f"新出现的测试文件与 {'、'.join(names[change.new_path])} 同名")
    fast = (category in FAST_CATEGORIES and old_category in FAST_CATEGORIES and not irregular
            and not clashing and change.new_path not in names)
    return FileVerdict(change, category, old_category, fast, tuple(reasons))


def read_changes(top: Path, config: pr_loop_config.Config, base: str | None, head: str, dirty: bool) -> LaneReading:
    head_sha = resolve_commit(top, head)
    if base is None:
        base_sha = git(top, "merge-base", f"refs/remotes/origin/{config.main_branch}", head_sha).strip()
    else:
        base_sha = resolve_commit(top, base)
    if dirty:
        # 对工作区一份（已提交、已暂存、未暂存都在里面），再并一份对暂存区的：暂存后在工作区改回去的也算
        tracked = union_changes(diff_changes(top, (base_sha,)) + diff_changes(top, ("--cached", base_sha)))
        untracked = untracked_changes(top)
    else:
        tracked = diff_changes(top, (f"{base_sha}...{head_sha}",))
        untracked = []
    changes = tracked + untracked
    at_head = head_paths(top, head_sha, dirty, untracked)
    touched = {path for change in changes for path in (change.old_path, change.new_path)}
    appeared = {change.new_path for change in changes if change.status in APPEARED_STATUSES}
    case = case_clashes(touched, at_head)
    names = name_clashes(appeared, at_head, config)
    files = tuple(judge_change(change, config, case, names) for change in changes)
    code_lines = sum(verdict.change.lines for verdict in files if verdict.category == "code")
    return LaneReading(base_sha, head_sha, dirty, files, code_lines, config.high_risk_code_lines)


def apply_raise(computed: str, raise_to: str | None, reason: str | None) -> tuple[str, str | None, str | None]:
    """返回 (最终档位, 上调前的档位, 理由)；没有上调时后两项为 None。"""
    if raise_to is None or raise_to == computed:
        return computed, None, None
    elif LANES.index(raise_to) > LANES.index(computed):
        return raise_to, computed, reason
    else:
        raise DowngradeRefused(f"算出的是{LANE_ZH[computed]}，--raise {raise_to} 是往下调；档位只能往上调")


def reading_json(reading: LaneReading, lane: str, raised_from: str | None, reason: str | None) -> dict:
    return {
        "lane": lane, "computed_lane": reading.lane, "raised_from": raised_from, "reason": reason,
        "code_lines": reading.code_lines, "high_risk_code_lines": reading.threshold,
        "base": reading.base, "head": reading.head, "dirty": reading.dirty,
        "files": [{
            "path": verdict.change.new_path, "old_path": verdict.change.old_path, "status": verdict.change.status,
            "lines": verdict.change.lines, "category": verdict.category, "old_category": verdict.old_category,
            "fast": verdict.fast, "reasons": list(verdict.reasons),
        } for verdict in reading.files],
    }


def summary_line(reading: LaneReading, lane: str) -> str:
    unlisted = sum(1 for verdict in reading.files if not verdict.fast)
    return (f"PR 分档：{LANE_ZH[lane]}（算出 {LANE_ZH[reading.lane]}）· 可执行代码行 {reading.code_lines}/{reading.threshold}"
            f" · 白名单外文件 {unlisted}/{len(reading.files)}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="从一段改动算出 PR 该走哪一档流程（只读）。")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="仓里的任意路径，缺省当前目录")
    parser.add_argument("--config", type=Path, help="缺省：仓根的 pr-loop.json")
    parser.add_argument("--base", help="缺省：head 与 origin/<main_branch> 的合并基")
    parser.add_argument("--head", help="缺省 HEAD；不能和 --dirty 一起给")
    parser.add_argument("--dirty", action="store_true", help="范围到工作区为止：已暂存、未暂存、未跟踪的都算")
    parser.add_argument("--raise", dest="raise_to", choices=LANES[1:], help="把档位往上调（不能往下调），必须带 --reason")
    parser.add_argument("--reason", help="--raise 的理由")
    return parser


def main_classifier(top: Path, main_branch: str) -> dict[str, bytes] | None:
    """origin/<主干> 上那份分档器的源码（文件名 → 字节）；主干上还没装起步包（或没有 origin/<主干>）时返回 None。"""
    blobs = {name: subprocess.run(["git", "-C", str(top), "cat-file", "blob",
                                   f"refs/remotes/origin/{main_branch}:{KIT_DIR}/{name}"], capture_output=True)
             for name in CLASSIFIER_FILES}
    if all(blob.returncode == 0 for blob in blobs.values()):
        return {name: blob.stdout for name, blob in blobs.items()}
    else:
        return None


def is_running_copy(sources: dict[str, bytes]) -> bool:
    return all((HERE / name).read_bytes() == source for name, source in sources.items())


def run_classifier(sources: dict[str, bytes], argv: list[str],
                   config_text: str | None = None) -> subprocess.CompletedProcess:
    """把这份分档器写进临时目录跑；给了 config_text 就一并写进去，用 --config 指过去。"""
    with tempfile.TemporaryDirectory(prefix="pr-lane-") as tmp:
        for name, source in sources.items():
            (Path(tmp) / name).write_bytes(source)
        if config_text is None:
            config_args = []
        else:
            config_path = Path(tmp) / pr_loop_config.CONFIG_NAME
            config_path.write_text(config_text, encoding="utf-8")
            config_args = ["--config", str(config_path)]
        return subprocess.run([sys.executable, str(Path(tmp) / "pr_lane.py"), *argv, *config_args],
                              capture_output=True, text=True)


def relay_main_copy(top: Path, sources: dict[str, bytes], argv: list[str]) -> int:
    print("pr_lane：本地这份分档器和 origin 主干上的不一样，按主干那份判（改了分档器的 PR 判不了它自己）",
          file=sys.stderr)
    completed = run_classifier(sources, [*argv, "--repo", str(top)])
    sys.stdout.write(completed.stdout)
    sys.stderr.write(completed.stderr)
    return completed.returncode


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.raise_to is not None and not (args.reason or "").strip():
        parser.error("--raise 必须带非空的 --reason，写明为什么上调")
    if args.reason is not None and args.raise_to is None:
        parser.error("--reason 只配 --raise 用")
    if args.dirty and args.head is not None:
        parser.error("--dirty 读到工作区为止，head 就是当前 HEAD，不能再给 --head")
    try:
        top = toplevel(args.repo)
        config = pr_loop_config.load(args.config or top / pr_loop_config.CONFIG_NAME)
    except (GitError, pr_loop_config.ConfigError) as exc:
        print(f"pr_lane：{exc}", file=sys.stderr)
        return 2
    sources = main_classifier(top, config.main_branch)
    if sources is not None and not is_running_copy(sources):
        return relay_main_copy(top, sources, sys.argv[1:] if argv is None else argv)
    else:
        return judge(args, top, config)


def judge(args: argparse.Namespace, top: Path, config: pr_loop_config.Config) -> int:
    try:
        reading = read_changes(top, config, args.base, args.head or "HEAD", args.dirty)
    except GitError as exc:
        print(f"pr_lane：{exc}", file=sys.stderr)
        return 2
    try:
        lane, raised_from, reason = apply_raise(reading.lane, args.raise_to, args.reason)
    except DowngradeRefused as exc:
        print(f"pr_lane：{exc}", file=sys.stderr)
        return 1
    print(json.dumps(reading_json(reading, lane, raised_from, reason), ensure_ascii=False, indent=1))
    print(summary_line(reading, lane), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
