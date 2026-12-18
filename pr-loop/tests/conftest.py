"""起步包测试的公共夹具：隔离的 git 环境、按底层命令直接写提交的小仓、测试用配置。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))

IDENTITY = "pr-loop-test"


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """每个测试一个干净的 git 环境：不读本机的全局 / 系统配置，不继承调用方（例如提交钩子）的 GIT_* 变量。"""
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    home = tmp_path_factory.mktemp("home")
    (home / ".gitconfig").write_text("[init]\n\tdefaultBranch = main\n[advice]\n\tdetachedHead = false\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / ".gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", IDENTITY)
        monkeypatch.setenv(f"GIT_{role}_EMAIL", IDENTITY)
    return home


def run_git(cwd: Path, *args: str, stdin: str | None = None) -> str:
    completed = subprocess.run(["git", "-C", str(cwd), *args], input=stdin, capture_output=True, text=True)
    assert completed.returncode == 0, f"git {' '.join(args)}: {completed.stderr}"
    return completed.stdout.strip()


class PlumbingRepo:
    """用底层命令直接写提交，不经工作区：只差大小写的两条路径在不分大小写的磁盘上也能并存，文件模式随意给。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir(parents=True)
        run_git(path, "init", "--quiet")
        run_git(path, "config", "core.ignorecase", "false")

    def git(self, *args: str, stdin: str | None = None) -> str:
        return run_git(self.path, *args, stdin=stdin)

    def commit(self, files: dict[str, str | None], modes: dict[str, str] | None = None, message: str = "change") -> str:
        """files：路径 → 内容（None = 删除）。modes：路径 → 文件模式（缺省 100644；160000 时内容是被指的提交）。"""
        for path, content in files.items():
            mode = (modes or {}).get(path, "100644")
            if content is None:
                self.git("update-index", "--force-remove", "--", path)
            elif mode == "160000":
                self.git("update-index", "--add", "--cacheinfo", f"160000,{content},{path}")
            else:
                blob = self.git("hash-object", "-w", "--stdin", stdin=content)
                self.git("update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}")
        tree = self.git("write-tree")
        parents = ["-p", self.git("rev-parse", "HEAD")] if self.has_head() else []
        commit = self.git("commit-tree", tree, *parents, "-m", message)
        self.git("update-ref", "HEAD", commit)
        return commit

    def has_head(self) -> bool:
        return subprocess.run(["git", "-C", str(self.path), "rev-parse", "--verify", "--quiet", "HEAD"],
                              capture_output=True).returncode == 0


FAKE_GH = '''#!{python}
"""假的 gh：按状态文件应答，每次调用的参数记一行 JSON。没见过的调用退 97，让测试当场红。"""
import json, os, sys
state_path = os.environ["FAKE_GH_STATE"]
with open(state_path) as stream:
    state = json.load(stream)
args = sys.argv[1:]
with open(os.environ["FAKE_GH_LOG"], "a") as stream:
    stream.write(json.dumps(args) + "\\n")
if args[:2] == ["auth", "status"]:
    sys.exit(state.get("auth_rc", 0))
elif args[:2] == ["pr", "view"]:
    pr = state.get("prs", {{}}).get(args[2])
    if pr is None:
        print("no pull requests found", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(pr))
elif args[:2] == ["pr", "list"]:
    print(json.dumps(state.get("open_prs", [])))
elif args[:2] == ["pr", "create"]:
    if "--draft" in args and state.get("draft_unsupported"):
        print("pull request create failed: Draft pull requests are not supported in this repository", file=sys.stderr)
        sys.exit(1)
    url = "https://github.com/acme/demo/pull/99"
    state.setdefault("open_prs", []).append({{"url": url}})
    with open(state_path, "w") as stream:
        json.dump(state, stream)
    print(url)
elif args[:1] == ["api"]:
    if state.get("api_fail"):
        print("gh: No commit found for SHA (HTTP 422)", file=sys.stderr)
        sys.exit(1)
    print("{{}}")
else:
    print("unexpected gh call: " + " ".join(args), file=sys.stderr)
    sys.exit(97)
'''


class FakeGh:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        bin_dir = root / "fake-bin"
        bin_dir.mkdir()
        script = bin_dir / "gh"
        script.write_text(FAKE_GH.format(python=sys.executable))
        script.chmod(0o755)
        self.state_path = root / "gh-state.json"
        self.log_path = root / "gh-calls.jsonl"
        self.update(prs={})
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("FAKE_GH_STATE", str(self.state_path))
        monkeypatch.setenv("FAKE_GH_LOG", str(self.log_path))

    def update(self, **changes: object) -> None:
        state = json.loads(self.state_path.read_text()) if self.state_path.exists() else {}
        self.state_path.write_text(json.dumps({**state, **changes}))

    def calls(self) -> list[list[str]]:
        if not self.log_path.exists():
            return []
        else:
            return [json.loads(line) for line in self.log_path.read_text().splitlines()]

    def calls_of(self, *prefix: str) -> list[list[str]]:
        return [call for call in self.calls() if call[:len(prefix)] == list(prefix)]


@pytest.fixture
def fake_gh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeGh:
    return FakeGh(tmp_path, monkeypatch)


def write_config(path: Path, **overrides: object) -> Path:
    config = {
        "version": 1,
        "main_branch": "main",
        "test_roots": {"api/tests": ["test_*.py"], "web/e2e": ["*.spec.ts"], "web/fixtures": []},
        "docs_dirs": ["docs"],
        "high_risk_code_lines": 20,
        "full_gate": {"command": "true", "results": ".pr-loop/results.json"},
        "required_gates": ["tests", "lint"],
        **overrides,
    }
    path.write_text(json.dumps(config, ensure_ascii=False, indent=1))
    return path
