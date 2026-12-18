"""install.sh：装进一个临时仓，重复运行不重复追加，已有配置不覆盖，标记不成对时什么都不写。"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from conftest import KIT, run_git

BEGIN, END = "<!-- pr-loop:begin -->", "<!-- pr-loop:end -->"
INSTALLED = ("pr_loop_config.py", "pr_lane.py", "known_red.py", "gate_status.py", "batch.py",
             "pr-loop.schema.json", "REVIEW-BRIEF.md")


@pytest.fixture
def target(tmp_path: Path) -> Path:
    path = tmp_path / "target"
    path.mkdir()
    run_git(path, "init", "--quiet")
    return path


def install(path: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(KIT / "install.sh"), str(path)], capture_output=True, text=True)


def test_installs_scripts_config_and_agents_block(target: Path) -> None:
    completed = install(target)
    assert completed.returncode == 0, completed.stderr
    assert all((target / "scripts/pr-loop" / name).is_file() for name in INSTALLED)
    assert (target / "pr-loop.json").read_text() == (KIT / "pr-loop.example.json").read_text()
    agents = (target / "AGENTS.md").read_text()
    assert agents.count(BEGIN) == 1 and agents.count(END) == 1
    assert run_git(target, "status", "--porcelain", "--untracked-files=no") == ""   # 不暂存、不提交


def test_rerun_does_not_append_twice(target: Path) -> None:
    (target / "AGENTS.md").write_text("# Team rules\n\nKeep this line.\n")
    assert install(target).returncode == 0
    first = (target / "AGENTS.md").read_text()
    assert install(target).returncode == 0
    second = (target / "AGENTS.md").read_text()
    assert second == first
    assert second.count(BEGIN) == 1 and second.startswith("# Team rules\n\nKeep this line.\n")


def test_rerun_refreshes_a_stale_block_in_place(target: Path) -> None:
    (target / "AGENTS.md").write_text(f"before\n{BEGIN}\nold text\n{END}\nafter\n")
    assert install(target).returncode == 0
    agents = (target / "AGENTS.md").read_text()
    assert "old text" not in agents and agents.startswith("before\n") and agents.endswith(f"{END}\nafter\n")


def test_existing_config_is_kept(target: Path) -> None:
    (target / "pr-loop.json").write_text('{"mine": true}\n')
    assert install(target).returncode == 0
    assert (target / "pr-loop.json").read_text() == '{"mine": true}\n'


@pytest.mark.parametrize("agents", [f"{BEGIN}\nno end\n", f"{END}\n{BEGIN}\n", f"{BEGIN}\n{END}\n{BEGIN}\n{END}\n"])
def test_unpaired_markers_write_nothing(target: Path, agents: str) -> None:
    (target / "AGENTS.md").write_text(agents)
    completed = install(target)
    assert completed.returncode == 2 and "不成对" in completed.stderr
    assert (target / "AGENTS.md").read_text() == agents
    assert not (target / "scripts").exists() and not (target / "pr-loop.json").exists()


def test_non_repo_target_exits_2(tmp_path: Path) -> None:
    assert install(tmp_path / "missing").returncode == 2


def test_usage_error_exits_2() -> None:
    assert subprocess.run(["bash", str(KIT / "install.sh")], capture_output=True).returncode == 2
