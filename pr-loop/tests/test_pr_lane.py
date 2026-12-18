"""pr_lane.py：每条判据正反两面，含结构性漏口、高风险阈值、--dirty 与退出码。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import pr_lane
from conftest import KIT, PlumbingRepo, write_config

BASE_FILES = {
    "src/app.py": "x = 1\n",
    "docs/guide.md": "guide\n",
    "api/tests/test_a.py": "def test_a(): pass\n",
    "README.md": "readme\n",
}


@pytest.fixture
def repo(tmp_path: Path) -> PlumbingRepo:
    return PlumbingRepo(tmp_path / "repo")


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    return write_config(tmp_path / "pr-loop.json")


@pytest.fixture
def run_lane(capsys: pytest.CaptureFixture, config_path: Path):
    def run(repo: PlumbingRepo, *argv: str) -> tuple[int, dict | None]:
        code = pr_lane.main(["--repo", str(repo.path), "--config", str(config_path), *argv])
        out = capsys.readouterr().out
        return code, (json.loads(out) if out else None)
    return run


@pytest.fixture
def lane_of(repo: PlumbingRepo, run_lane):
    """base 提交 base_files，head 再提交 files，返回 pr_lane 的 JSON。"""
    def compute(files: dict, modes: dict | None = None, base_files: dict | None = None,
                base_modes: dict | None = None) -> dict:
        base = repo.commit(base_files if base_files is not None else BASE_FILES, base_modes)
        head = repo.commit(files, modes)
        code, reading = run_lane(repo, "--base", base, "--head", head)
        assert code == 0
        return reading
    return compute


def file_entry(reading: dict, path: str) -> dict:
    return next(entry for entry in reading["files"] if entry["path"] == path)


# ---- 白名单的两类 ----

@pytest.mark.parametrize("path", [
    "api/tests/test_new.py",
    "api/tests/deep/er/test_new.py",
    "web/e2e/login.spec.ts",
    "docs/new.md",
    "docs/sub/notes.txt",
    "README.md",
    "pkg/README.rst",
    "pkg/README",
    "docs/about-claude.md",
    "api/tests/test_agents.py",
])
def test_whitelisted_file_is_fast(lane_of, path: str) -> None:
    reading = lane_of({path: "one line\n"})
    assert reading["lane"] == "fast"
    assert file_entry(reading, path)["fast"] is True


@pytest.mark.parametrize("path, category", [
    ("api/tests/conftest.py", "test_infra"),
    ("api/tests/__init__.py", "test_infra"),
    ("api/tests/helpers.py", "test_infra"),
    ("api/tests/pytest.ini", "test_infra"),
    ("api/tests/data/sample.json", "test_infra"),
    ("web/fixtures/test_x.py", "test_infra"),
    ("src/test_misc.py", "code"),
    ("tests/test_x.py", "code"),
    ("docs/build.py", "code"),
    ("docs/run.SH", "code"),
    ("notes.md", "other"),
    ("pkg/guide.md", "other"),
    ("readme.md", "other"),
    ("Makefile", "other"),
    (".claude/settings.json", "ai_rules"),
    ("docs/.claude/rules.md", "ai_rules"),
    ("api/tests/.Claude/test_x.py", "ai_rules"),
    ("CLAUDE.md", "ai_rules"),
    ("docs/claude.local.md", "ai_rules"),
    ("docs/Claude-notes.md", "ai_rules"),
    ("AGENTS.md", "ai_rules"),
    ("docs/agents.override.md", "ai_rules"),
    ("web/e2e/AGENTS.md", "ai_rules"),
    ("api/tests/CLAUDE.md", "ai_rules"),
])
def test_file_off_whitelist_is_standard(lane_of, path: str, category: str) -> None:
    reading = lane_of({path: "one line\n"})
    assert reading["lane"] == "standard"
    assert file_entry(reading, path)["category"] == category
    assert file_entry(reading, path)["fast"] is False


def test_one_unlisted_file_makes_the_whole_change_standard(lane_of) -> None:
    assert lane_of({"docs/a.md": "a\n", "api/tests/test_b.py": "b\n"})["lane"] == "fast"
    assert lane_of({"docs/c.md": "c\n", "src/app.py": "x = 2\n"})["lane"] == "standard"


def test_empty_change_is_standard(repo: PlumbingRepo, run_lane) -> None:
    base = repo.commit(BASE_FILES)
    code, reading = run_lane(repo, "--base", base, "--head", base)
    assert code == 0
    assert reading["files"] == [] and reading["lane"] == "standard"


def test_rename_needs_both_paths_on_the_whitelist(lane_of) -> None:
    body = "the same body\n" * 5
    moved_in = lane_of({"src/notes.txt": None, "docs/notes.txt": body}, base_files={"src/notes.txt": body})
    assert moved_in["lane"] == "standard"
    assert file_entry(moved_in, "docs/notes.txt")["old_category"] == "other"


def test_rename_inside_docs_stays_fast(lane_of) -> None:
    body = "the same body\n" * 5
    reading = lane_of({"docs/a.md": None, "docs/b.md": body}, base_files={"docs/a.md": body})
    assert reading["lane"] == "fast"
    assert file_entry(reading, "docs/b.md")["status"] == "R"


# ---- 结构性漏口：只差大小写 ----

def test_new_path_differing_only_in_case_is_standard(lane_of) -> None:
    reading = lane_of({"docs/guide.md": "x\n"}, base_files={"docs/Guide.md": "g\n"})
    assert reading["lane"] == "standard"
    assert any("只差大小写" in reason for reason in file_entry(reading, "docs/guide.md")["reasons"])


def test_new_path_with_distinct_name_is_fast(lane_of) -> None:
    assert lane_of({"docs/guide2.md": "x\n"}, base_files={"docs/Guide.md": "g\n"})["lane"] == "fast"


def test_case_only_rename_is_standard(lane_of) -> None:
    body = "the same body\n" * 5
    reading = lane_of({"docs/guide.md": None, "docs/Guide.md": body}, base_files={"docs/guide.md": body})
    assert reading["lane"] == "standard"


def test_deleted_path_clashing_with_head_is_standard(lane_of) -> None:
    reading = lane_of({"docs/notes.md": None}, base_files={"docs/Notes.md": "a\n", "docs/notes.md": "b\n"})
    assert reading["lane"] == "standard"


def test_deleted_path_without_clash_is_fast(lane_of) -> None:
    assert lane_of({"docs/other.md": None}, base_files={"docs/Notes.md": "a\n", "docs/other.md": "b\n"})["lane"] == "fast"


def test_rename_whose_old_path_clashes_with_head_is_standard(lane_of) -> None:
    body = "renamed body that git can pair\n" * 5
    reading = lane_of({"docs/Old.md": None, "docs/new.md": body},
                      base_files={"docs/Old.md": body, "docs/old.md": "unrelated\n"})
    assert file_entry(reading, "docs/new.md")["old_path"] == "docs/Old.md"
    assert reading["lane"] == "standard"


# ---- 结构性漏口：新测试与已有测试同名 ----

@pytest.mark.parametrize("existing", ["api/tests/a/test_x.py", "tools/test_x.py"])
def test_new_test_sharing_a_name_is_standard(lane_of, existing: str) -> None:
    reading = lane_of({"api/tests/b/test_x.py": "def test(): pass\n"}, base_files={existing: "e\n"})
    assert reading["lane"] == "standard"
    assert any("同名" in reason for reason in file_entry(reading, "api/tests/b/test_x.py")["reasons"])


def test_renamed_test_landing_on_a_taken_name_is_standard(lane_of) -> None:
    body = "def test_y():\n    assert True\n" * 3
    reading = lane_of({"api/tests/a/test_y.py": None, "api/tests/b/test_x.py": body},
                      base_files={"api/tests/a/test_y.py": body, "api/tests/a/test_x.py": "other\n"})
    assert reading["lane"] == "standard"


def test_two_new_tests_with_one_name_are_standard(lane_of) -> None:
    reading = lane_of({"api/tests/a/test_dup.py": "a\n", "api/tests/b/test_dup.py": "b\n"})
    assert reading["lane"] == "standard"


def test_editing_an_existing_same_named_test_is_fast(lane_of) -> None:
    reading = lane_of({"api/tests/a/test_x.py": "changed\n"},
                      base_files={"api/tests/a/test_x.py": "a\n", "api/tests/b/test_x.py": "b\n"})
    assert reading["lane"] == "fast"


# ---- 结构性漏口：不是普通文件 ----

@pytest.mark.parametrize("path, mode, content", [
    ("docs/run.md", "100755", "doc\n"),
    ("api/tests/test_exec.py", "100755", "def test(): pass\n"),
    ("docs/link.md", "120000", "guide.md"),
])
def test_added_irregular_file_is_standard(lane_of, path: str, mode: str, content: str) -> None:
    reading = lane_of({path: content}, modes={path: mode})
    assert reading["lane"] == "standard"
    assert any(mode in reason for reason in file_entry(reading, path)["reasons"])


def test_added_submodule_is_standard(repo: PlumbingRepo, run_lane) -> None:
    base = repo.commit(BASE_FILES)
    head = repo.commit({"docs/vendored": base}, modes={"docs/vendored": "160000"})
    code, reading = run_lane(repo, "--base", base, "--head", head)
    assert code == 0 and reading["lane"] == "standard"


def test_mode_only_change_is_standard(lane_of) -> None:
    reading = lane_of({"docs/guide.md": "guide\n"}, modes={"docs/guide.md": "100755"})
    assert file_entry(reading, "docs/guide.md")["lines"] == 0
    assert reading["lane"] == "standard"


def test_deleting_an_executable_doc_is_standard(lane_of) -> None:
    reading = lane_of({"docs/run.md": None}, base_files={"docs/run.md": "x\n"}, base_modes={"docs/run.md": "100755"})
    assert reading["lane"] == "standard"


def test_deleting_a_plain_doc_is_fast(lane_of) -> None:
    assert lane_of({"docs/run.md": None}, base_files={"docs/run.md": "x\n"})["lane"] == "fast"


# ---- 高风险阈值（配置里是 20 行） ----

def lines(count: int) -> str:
    return "".join(f"value_{i} = {i}\n" for i in range(count))


@pytest.mark.parametrize("files, base_files, expected", [
    ({"src/big.py": lines(21)}, BASE_FILES, "high"),
    ({"src/big.py": lines(20)}, BASE_FILES, "standard"),
    ({"docs/big.py": lines(21)}, BASE_FILES, "high"),
    ({"src/big.py": None}, {"src/big.py": lines(21)}, "high"),
    ({"src/a.py": lines(11), "lib/b.py": lines(10)}, BASE_FILES, "high"),
    ({"api/tests/test_big.py": lines(100)}, BASE_FILES, "fast"),
    ({"data/big.json": lines(100)}, BASE_FILES, "standard"),
])
def test_high_risk_threshold_counts_code_lines_only(lane_of, files: dict, base_files: dict, expected: str) -> None:
    assert lane_of(files, base_files=base_files)["lane"] == expected


# ---- 范围、上调与退出码 ----

def test_default_base_is_merge_base_with_origin_main(repo: PlumbingRepo, run_lane) -> None:
    base = repo.commit(BASE_FILES)
    repo.git("update-ref", "refs/remotes/origin/main", base)
    repo.commit({"docs/new.md": "x\n"})
    code, reading = run_lane(repo)
    assert code == 0
    assert reading["base"] == base and reading["lane"] == "fast"


# ---- 分档器取主干那份 ----

FORCE_FAST = ('        elif self.files and all(verdict.fast for verdict in self.files):\n            return "fast"\n'
              '        else:\n            return "standard"',
              '        else:\n            return "fast"')


def kit_sources(edit: tuple[str, str] | None = None) -> dict[str, str]:
    """起步包的分档器（文件名 → 源码）；edit = (原文, 改成) 改 pr_lane.py。"""
    sources = {name: (KIT / name).read_text() for name in pr_lane.CLASSIFIER_FILES}
    if edit is not None:
        assert sources["pr_lane.py"].count(edit[0]) == 1
        sources["pr_lane.py"] = sources["pr_lane.py"].replace(*edit)
    return sources


def on_main_with_classifier(repo: PlumbingRepo) -> str:
    base = repo.commit({**BASE_FILES, **{f"{pr_lane.KIT_DIR}/{name}": source for name, source in kit_sources().items()}})
    repo.git("update-ref", "refs/remotes/origin/main", base)
    return base


def test_pr_editing_the_classifier_is_judged_by_the_copy_on_main(repo: PlumbingRepo, config_path: Path,
                                                                 tmp_path: Path) -> None:
    on_main_with_classifier(repo)
    edited = kit_sources(FORCE_FAST)
    repo.commit({f"{pr_lane.KIT_DIR}/pr_lane.py": edited["pr_lane.py"]})
    branch_kit = tmp_path / "branch-kit"          # PR 分支检出里那份：放宽过快档条件
    branch_kit.mkdir()
    for name, source in edited.items():
        (branch_kit / name).write_text(source)
    completed = subprocess.run([sys.executable, str(branch_kit / "pr_lane.py"), "--repo", str(repo.path),
                                "--config", str(config_path)], capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["lane"] == "standard"
    assert "按主干那份判" in completed.stderr


def test_same_classifier_as_main_runs_in_place(repo: PlumbingRepo, config_path: Path,
                                               capsys: pytest.CaptureFixture) -> None:
    on_main_with_classifier(repo)
    repo.commit({"docs/new.md": "x\n"})
    code = pr_lane.main(["--repo", str(repo.path), "--config", str(config_path)])
    captured = capsys.readouterr()
    assert code == 0 and json.loads(captured.out)["lane"] == "fast"
    assert "按主干那份判" not in captured.err


def test_missing_origin_main_exits_2(repo: PlumbingRepo, run_lane) -> None:
    repo.commit(BASE_FILES)
    assert run_lane(repo) == (2, None)


def test_unknown_ref_exits_2_with_empty_stdout(repo: PlumbingRepo, run_lane) -> None:
    base = repo.commit(BASE_FILES)
    assert run_lane(repo, "--base", base, "--head", "no-such-ref") == (2, None)


def test_invalid_config_exits_2(repo: PlumbingRepo, run_lane, config_path: Path) -> None:
    base = repo.commit(BASE_FILES)
    write_config(config_path, test_root=["typo"])
    assert run_lane(repo, "--base", base, "--head", base) == (2, None)


def test_raise_moves_up_and_records_the_reason(repo: PlumbingRepo, run_lane) -> None:
    base = repo.commit(BASE_FILES)
    head = repo.commit({"docs/new.md": "x\n"})
    code, reading = run_lane(repo, "--base", base, "--head", head, "--raise", "high", "--reason", "touches auth")
    assert code == 0
    assert (reading["lane"], reading["computed_lane"], reading["raised_from"]) == ("high", "fast", "fast")


def test_raise_below_computed_lane_exits_1(repo: PlumbingRepo, run_lane) -> None:
    base = repo.commit(BASE_FILES)
    head = repo.commit({"src/big.py": lines(21)})
    assert run_lane(repo, "--base", base, "--head", head, "--raise", "standard", "--reason", "x") == (1, None)


@pytest.mark.parametrize("argv", [
    ["--raise", "high"],
    ["--raise", "high", "--reason", "  "],
    ["--reason", "why"],
    ["--raise", "fast", "--reason", "x"],
    ["--dirty", "--head", "HEAD"],
])
def test_usage_errors_exit_2(repo: PlumbingRepo, run_lane, argv: list[str]) -> None:
    repo.commit(BASE_FILES)
    with pytest.raises(SystemExit) as raised:
        run_lane(repo, *argv)
    assert raised.value.code == 2


# ---- --dirty：到工作区为止 ----

@pytest.fixture
def checked_out(repo: PlumbingRepo) -> PlumbingRepo:
    base = repo.commit(BASE_FILES)
    repo.git("reset", "--quiet", "--hard", base)
    repo.git("update-ref", "refs/remotes/origin/main", base)
    return repo


def dirty_lane(run_lane, repo: PlumbingRepo) -> dict:
    code, reading = run_lane(repo, "--dirty")
    assert code == 0
    return reading


def test_dirty_counts_untracked_docs(checked_out: PlumbingRepo, run_lane) -> None:
    (checked_out.path / "docs/new.md").write_text("x\n")
    assert dirty_lane(run_lane, checked_out)["lane"] == "fast"
    assert run_lane(checked_out)[1]["lane"] == "standard"   # 不带 --dirty：已提交的范围是空的


def test_dirty_untracked_ai_rule_is_standard(checked_out: PlumbingRepo, run_lane) -> None:
    (checked_out.path / ".claude").mkdir()
    (checked_out.path / ".claude/settings.json").write_text("{}\n")
    assert dirty_lane(run_lane, checked_out)["lane"] == "standard"


def test_dirty_staged_then_reverted_still_counts(checked_out: PlumbingRepo, run_lane) -> None:
    app = checked_out.path / "src/app.py"
    app.write_text("x = 2\n")
    checked_out.git("add", "src/app.py")
    app.write_text("x = 1\n")
    reading = dirty_lane(run_lane, checked_out)
    assert reading["lane"] == "standard"
    assert file_entry(reading, "src/app.py")["category"] == "code"


def test_dirty_untracked_executable_is_standard(checked_out: PlumbingRepo, run_lane) -> None:
    script = checked_out.path / "docs/run.md"
    script.write_text("x\n")
    script.chmod(0o755)
    assert dirty_lane(run_lane, checked_out)["lane"] == "standard"


def test_dirty_untracked_file_symlink_is_standard(checked_out: PlumbingRepo, run_lane) -> None:
    os.symlink("guide.md", checked_out.path / "docs/alias.md")
    assert dirty_lane(run_lane, checked_out)["lane"] == "standard"


def test_dirty_skips_untracked_directory_symlinks(checked_out: PlumbingRepo, run_lane) -> None:
    (checked_out.path / "docs/new.md").write_text("x\n")
    os.symlink("docs", checked_out.path / "linked_dir")
    reading = dirty_lane(run_lane, checked_out)
    assert [entry["path"] for entry in reading["files"]] == ["docs/new.md"]
    assert reading["lane"] == "fast"


def test_dirty_never_reads_untracked_env_files(checked_out: PlumbingRepo, run_lane) -> None:
    env_file = checked_out.path / ".env"
    env_file.write_text("PLACEHOLDER=1\n")
    env_file.chmod(0o000)   # 读了就会 PermissionError
    try:
        reading = dirty_lane(run_lane, checked_out)
    finally:
        env_file.chmod(0o600)
    assert file_entry(reading, ".env")["lines"] == 0
    assert reading["lane"] == "standard"


def test_dirty_counts_untracked_code_lines(checked_out: PlumbingRepo, run_lane) -> None:
    (checked_out.path / "src/new.py").write_text(lines(20) + "tail = 1")   # 末行没有换行也算一行
    assert dirty_lane(run_lane, checked_out)["lane"] == "high"
