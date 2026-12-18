"""batch.py：临时本地仓 + 本地 bare 远端（insteadOf 把 github.com 地址指过去，不碰 GitHub），gh 用桩。"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import batch
from conftest import KIT, FakeGh, run_git, write_config

REMOTE_URL = "https://github.com/acme/demo.git"
DAY = "2026-12-17"
BRANCH = f"batch/{DAY}-1"
GATE_SH = """\
if [ -e skip-results ]; then exit 0; fi
printf '{"sha": "%s", "dirty": false, "exit_code": 0, "gates": [{"name": "tests", "ok": true}, {"name": "lint", "ok": true}]}' \\
  "$PR_LOOP_SHA" > "$PR_LOOP_RESULTS"
"""
# 模拟「文本不冲突、合到一起才红」：术语表禁了 forbidden，另一个 PR 的页面里正好用了它
CHECK_SH = """\
if [ -f docs/terms.md ] && grep -q forbidden docs/page.md 2>/dev/null; then echo "terms violated" >&2; exit 1; fi
echo "$PR_LOOP_PR" >> ../checks.log
"""


class World:
    """work 是本地克隆（在 main 上），bare 是它的 origin；PR 分支推到 bare 上，PR 元数据写进假 gh 的状态。"""

    def __init__(self, root: Path, gh: FakeGh, *, classifier_on_main: bool = True, **config: object) -> None:
        self.root, self.gh, self.prs = root, gh, {}
        self.bare = root / "remote.git"
        run_git(root, "init", "--quiet", "--bare", str(self.bare))
        run_git(root, "config", "--global", f"url.{self.bare}.insteadOf", REMOTE_URL)
        self.work = root / "work"
        self.work.mkdir()
        run_git(self.work, "init", "--quiet")
        run_git(self.work, "remote", "add", "origin", REMOTE_URL)
        write_config(self.work / "pr-loop.json", full_gate={"command": "bash gate.sh", "results": ".pr-loop/r.json"},
                     **config)
        classifier = ({f"scripts/pr-loop/{name}": (KIT / name).read_text() for name in batch.pr_lane.CLASSIFIER_FILES}
                      if classifier_on_main else {})
        self.commit({"gate.sh": GATE_SH, "check.sh": CHECK_SH, ".gitignore": ".pr-loop/\n", "shared.txt": "base\n",
                     "other.txt": "base\n", **classifier})
        run_git(self.work, "push", "--quiet", "origin", "main")
        self.worktree = root / "batch-wt"

    def commit(self, files: dict[str, str]) -> str:
        for path, content in files.items():
            (self.work / path).parent.mkdir(parents=True, exist_ok=True)
            (self.work / path).write_text(content)
        run_git(self.work, "add", "--all")
        run_git(self.work, "commit", "--quiet", "-m", "change")
        return run_git(self.work, "rev-parse", "HEAD")

    def pr(self, number: int, files: dict[str, str], start: str = "main") -> str:
        branch = f"feat-{number}"
        run_git(self.work, "checkout", "--quiet", "-b", branch, start)
        sha = self.commit(files)
        run_git(self.work, "push", "--quiet", "origin", branch)
        run_git(self.work, "checkout", "--quiet", "main")
        self.prs[str(number)] = {"number": number, "state": "OPEN", "baseRefName": "main", "headRefName": branch,
                                 "headRefOid": sha, "isCrossRepository": False, "title": f"PR {number}"}
        self.gh.update(prs=self.prs)
        return sha

    def advance_main(self, files: dict[str, str]) -> None:
        self.commit(files)
        run_git(self.work, "push", "--quiet", "origin", "main")

    def run(self, *numbers: int, resume: bool = False) -> int:
        where = ["--resume", str(self.worktree)] if resume else ["--worktree", str(self.worktree)]
        return batch.main([*map(str, numbers), "--repo", str(self.work), "--date", DAY, *where])

    def remote_head(self, branch: str) -> str:
        return run_git(self.bare, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")

    def remote_batches(self) -> str:
        return run_git(self.bare, "for-each-ref", "refs/heads/batch/")

    def posted_states(self) -> list[str]:
        calls = self.gh.calls_of("api", "--method", "POST")
        return [arg.split("=", 1)[1] for call in calls for arg in call if arg.startswith("state=")]


@pytest.fixture
def world(tmp_path: Path, fake_gh: FakeGh) -> World:
    return World(tmp_path, fake_gh)


def is_ancestor(repo: Path, older: str, newer: str) -> bool:
    return batch.git(repo, "merge-base", "--is-ancestor", older, newer).returncode == 0


def test_happy_path_merges_pushes_opens_draft_and_posts(world: World, capsys: pytest.CaptureFixture) -> None:
    first = world.pr(1, {"src/a.py": "a = 1\n"})
    second = world.pr(2, {"src/b.py": "b = 1\n"})
    assert world.run(1, 2) == 0, capsys.readouterr().err
    head = world.remote_head(BRANCH)
    assert is_ancestor(world.bare, first, head) and is_ancestor(world.bare, second, head)
    assert run_git(world.worktree, "rev-parse", "HEAD") == head
    creates = world.gh.calls_of("pr", "create")
    assert len(creates) == 1 and "--draft" in creates[0]
    assert "chore(batch): merge batch/2026-12-17-1 (#1 #2)" in creates[0]
    assert world.posted_states() == ["success"]
    assert not any(call[:2] == ["pr", "merge"] for call in world.gh.calls())
    assert run_git(world.work, "rev-parse", "--abbrev-ref", "HEAD") == "main"   # 当前工作树不动
    assert "==== 批次摘要 ====" in capsys.readouterr().out


def test_summary_says_to_undraft_and_merge_the_checked_head(world: World, capsys: pytest.CaptureFixture) -> None:
    # 草稿 PR 过了必过检查也报 CLEAN，却没有合并按钮：摘要要给出转正和钉住头的合并命令
    world.pr(1, {"src/a.py": "a = 1\n"})
    assert world.run(1) == 0
    head, url = world.remote_head(BRANCH), "https://github.com/acme/demo/pull/99"
    out = capsys.readouterr().out
    assert f"gh pr ready {url}" in out
    assert f"gh pr merge {url} --merge --match-head-commit {head}" in out


def test_draft_unsupported_falls_back_to_wip_title(world: World) -> None:
    world.gh.update(draft_unsupported=True)
    world.pr(1, {"src/a.py": "a = 1\n"})
    assert world.run(1) == 0
    creates = world.gh.calls_of("pr", "create")
    assert len(creates) == 2 and "--draft" not in creates[1]
    assert any(arg.startswith("[WIP] chore(batch)") for arg in creates[1])


def test_fast_lane_pr_is_batched_so_it_can_get_a_mark(world: World, capsys: pytest.CaptureFixture) -> None:
    # 主干把 local-full-gate 设成必过检查时，快档 PR 头上没有标记就合不了；README 让它搭批次拿标记，批次不能拒收快档
    world.pr(1, {"docs/guide.md": "guide\n"})
    assert world.run(1) == 0, capsys.readouterr().err
    assert world.posted_states() == ["success"]
    assert "· 快档（可执行代码行 0/" in capsys.readouterr().out


def test_preview_lists_every_conflict_once_and_creates_nothing(world: World, capsys: pytest.CaptureFixture) -> None:
    world.pr(1, {"shared.txt": "one\n"})
    world.pr(2, {"shared.txt": "two\n"})
    world.pr(3, {"other.txt": "three\n"})
    world.pr(4, {"src/clean.py": "c = 1\n"})
    world.advance_main({"other.txt": "main moved\n"})
    assert world.run(1, 2, 3, 4) == 3
    err = capsys.readouterr().err
    assert "2 个 PR 会冲突" in err
    assert "#2 feat-2" in err and "只跟批里排在它前面的 PR 冲突" in err and "shared.txt" in err
    assert "#3 feat-3" in err and "跟起点冲突" in err and "other.txt" in err
    assert "#1 feat-1" not in err and "#4 feat-4" not in err
    assert world.remote_batches() == "" and run_git(world.work, "for-each-ref", "refs/heads/batch/") == ""
    assert not world.worktree.exists()
    assert world.gh.calls_of("pr", "create") == []


def test_high_risk_pr_is_refused_before_anything_is_created(world: World, capsys: pytest.CaptureFixture) -> None:
    world.pr(1, {"src/big.py": "".join(f"v{i} = {i}\n" for i in range(30))})
    assert world.run(1) == 2
    assert "高风险档" in capsys.readouterr().err
    assert world.remote_batches() == "" and not world.worktree.exists()


def test_rules_come_from_origin_main_not_from_the_pr(world: World, capsys: pytest.CaptureFixture) -> None:
    loosened = json.loads((world.work / "pr-loop.json").read_text())
    loosened["high_risk_code_lines"] = 10000
    world.pr(1, {"pr-loop.json": json.dumps(loosened), "src/big.py": "".join(f"v{i} = {i}\n" for i in range(30))})
    run_git(world.work, "checkout", "--quiet", "feat-1")   # 在 PR 分支上起批：本地配置是放宽过的那份
    assert world.run(1) == 2
    assert "高风险档" in capsys.readouterr().err


def runner_kit(root: Path, edit: tuple[str, str] | None = None) -> Path:
    """运行者本地的一份起步包（批次从它起跑）；edit = (原文, 改成) 改它的 pr_lane.py，模拟停在改过分档器的 PR 分支上。"""
    kit = root / "runner-kit"
    kit.mkdir()
    for source in KIT.glob("*.py"):
        shutil.copy(source, kit / source.name)
    if edit is not None:
        lane = kit / "pr_lane.py"
        text = lane.read_text()
        assert text.count(edit[0]) == 1
        lane.write_text(text.replace(*edit))
    return kit


def run_script(world: World, kit: Path, *numbers: int) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(kit / "batch.py"), *map(str, numbers), "--repo", str(world.work),
                           "--date", DAY, "--worktree", str(world.worktree)], capture_output=True, text=True)


NO_HIGH_LANE = ('        if self.code_lines > self.threshold:\n            return "high"\n        elif self.files',
                "        if self.files")


def test_classifier_comes_from_origin_main_not_from_the_runner(world: World) -> None:
    world.pr(1, {"src/big.py": "".join(f"v{i} = {i}\n" for i in range(30))})
    completed = run_script(world, runner_kit(world.root, NO_HIGH_LANE), 1)
    assert completed.returncode == 2, completed.stdout + completed.stderr
    assert "高风险档" in completed.stderr
    assert world.remote_batches() == "" and world.gh.calls_of("pr", "create") == []


def test_no_classifier_on_origin_main_stops_before_anything(tmp_path: Path, fake_gh: FakeGh,
                                                            capsys: pytest.CaptureFixture) -> None:
    world = World(tmp_path, fake_gh, classifier_on_main=False)
    world.pr(1, {"src/a.py": "a = 1\n"})
    assert world.run(1) == 2
    assert "分档器" in capsys.readouterr().err
    assert world.remote_batches() == "" and not world.worktree.exists()


def test_head_mismatch_stops_in_preflight(world: World, capsys: pytest.CaptureFixture) -> None:
    world.pr(1, {"src/a.py": "a = 1\n"})
    world.prs["1"]["headRefOid"] = "f" * 40
    world.gh.update(prs=world.prs)
    assert world.run(1) == 2
    assert "头对不上" in capsys.readouterr().err
    assert world.remote_batches() == ""


def test_pre_command_failure_stops_before_gate_then_resume_finishes(tmp_path: Path, fake_gh: FakeGh,
                                                                    capsys: pytest.CaptureFixture) -> None:
    world = World(tmp_path, fake_gh, batch_pre_commands=["test -f pre-ok"])
    world.pr(1, {"src/a.py": "a = 1\n"})
    assert world.run(1) == 4
    assert world.posted_states() == [] and not (world.worktree / ".pr-loop/r.json").exists()
    (world.worktree / "pre-ok").write_text("")
    assert world.run(1, resume=True) == 0, capsys.readouterr().err
    assert "已在批次里，跳过" in capsys.readouterr().out
    assert len(world.gh.calls_of("pr", "create")) == 1   # 续跑复用同一个草稿 PR
    assert world.posted_states() == ["success"]


def test_stale_results_are_deleted_before_the_gate(world: World) -> None:
    world.pr(1, {"src/a.py": "a = 1\n"})
    assert world.run(1) == 0
    (world.worktree / "skip-results").write_text("")   # 这次门不写结果
    assert world.run(1, resume=True) == 1
    assert world.posted_states() == ["success"]         # 第二次什么都没发，不是拿上一次的结果再发一遍


def test_never_force_pushes_over_a_moved_remote_branch(world: World, capsys: pytest.CaptureFixture) -> None:
    world.pr(1, {"src/a.py": "a = 1\n"})
    assert world.run(1) == 0
    run_git(world.work, "checkout", "--quiet", "-b", "rogue", "main")
    rogue = world.commit({"rogue.txt": "x\n"})
    run_git(world.work, "push", "--quiet", "--force", "origin", f"rogue:refs/heads/{BRANCH}")
    assert world.run(1, resume=True) == 4
    assert "不 force" in capsys.readouterr().err
    assert world.remote_head(BRANCH) == rogue


def test_real_merge_conflict_stops_mid_merge_for_a_human(world: World) -> None:
    first = world.pr(1, {"shared.txt": "one\n"})
    second = world.pr(2, {"shared.txt": "two\n"})
    run_git(world.work, "fetch", "--quiet", "origin")
    run_git(world.work, "worktree", "add", "--quiet", "-b", BRANCH, str(world.worktree), "origin/main")
    config = batch.pr_loop_config.load(world.work / "pr-loop.json")
    prs = (batch.PullRequest(1, "feat-1", first, "PR 1", "standard", ""),
           batch.PullRequest(2, "feat-2", second, "PR 2", "standard", ""))
    with pytest.raises(batch.Stop) as raised:
        batch.merge_prs(batch.Batch(world.worktree, BRANCH, "acme/demo", config, prs), [1, 2])
    assert raised.value.code == 3 and "shared.txt" in str(raised.value) and "--resume" in str(raised.value)
    assert batch.git(world.worktree, "rev-parse", "--verify", "--quiet", "MERGE_HEAD").returncode == 0


@pytest.mark.parametrize("argv", [["1", "1"], ["1", "--resume", "x", "--worktree", "y"], ["1", "--date", "17-12-2026"]])
def test_usage_errors_exit_2(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        batch.main(argv)
    assert raised.value.code == 2


@pytest.fixture
def checked_world(tmp_path: Path, fake_gh: FakeGh) -> World:
    return World(tmp_path, fake_gh, batch_post_merge_command="bash check.sh")


def test_post_merge_check_runs_after_every_merge(checked_world: World) -> None:
    checked_world.pr(1, {"src/a.py": "a = 1\n"})
    checked_world.pr(2, {"src/b.py": "b = 1\n"})
    assert checked_world.run(1, 2) == 0
    assert (checked_world.root / "checks.log").read_text().split() == ["1", "2"]


def test_post_merge_check_red_stops_at_that_pr(checked_world: World, capsys: pytest.CaptureFixture) -> None:
    checked_world.pr(1, {"docs/terms.md": "banned: forbidden\n"})
    second = checked_world.pr(2, {"docs/page.md": "this page says forbidden\n"})
    third = checked_world.pr(3, {"src/c.py": "c = 1\n"})
    assert checked_world.run(1, 2, 3) == 5
    err = capsys.readouterr().err
    assert "合入 PR #2" in err and "合并后检查红了" in err
    head = run_git(checked_world.worktree, "rev-parse", "HEAD")
    assert is_ancestor(checked_world.worktree, second, head)
    assert not is_ancestor(checked_world.worktree, third, head)   # 后面的 PR 没合
    assert checked_world.remote_batches() == "" and checked_world.gh.calls_of("pr", "create") == []


def test_missing_post_merge_program_fails_before_any_merge(tmp_path: Path, fake_gh: FakeGh,
                                                           capsys: pytest.CaptureFixture) -> None:
    world = World(tmp_path, fake_gh, batch_post_merge_command="bash no-such-check.sh")
    first = world.pr(1, {"src/a.py": "a = 1\n"})
    assert world.run(1) == 2
    assert "合并后检查" in capsys.readouterr().err
    assert not is_ancestor(world.worktree, first, run_git(world.worktree, "rev-parse", "HEAD"))


def test_progress_lines_keep_their_order_when_stdout_is_a_file(tmp_path: Path, fake_gh: FakeGh) -> None:
    world = World(tmp_path, fake_gh, batch_post_merge_command="bash -c 'echo CHECKED-$PR_LOOP_PR'")
    world.pr(1, {"src/a.py": "a = 1\n"})
    log = tmp_path / "batch.log"
    with log.open("w") as stream:   # 跟 `batch.py … > log 2>&1` 一样：stdout 不是终端
        code = subprocess.run([sys.executable, str(runner_kit(tmp_path) / "batch.py"), "1", "--repo", str(world.work),
                               "--date", DAY, "--worktree", str(world.worktree)], stdout=stream, stderr=stream).returncode
    text = log.read_text()
    assert code == 0, text
    assert text.index("已合入 PR #1") < text.index("CHECKED-1") < text.index("批次摘要")
