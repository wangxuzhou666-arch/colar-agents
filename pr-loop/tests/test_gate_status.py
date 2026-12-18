"""gate_status.py：三种 failure、真绿、已知红照发 success、结果不属于这个提交时不发；gh 用桩。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import gate_status
from conftest import FakeGh, run_git, write_config

SHA = "a" * 40
OTHER_SHA = "b" * 40
GREEN_ROWS = [{"name": "tests", "ok": True}, {"name": "lint", "ok": True}]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    run_git(path, "init", "--quiet")
    run_git(path, "remote", "add", "origin", "https://github.com/acme/demo.git")
    write_config(path / "pr-loop.json", known_red={"path": "known-red.json"})
    return path


def write_results(repo: Path, rows: list[dict], exit_code: object = 0, sha: str = SHA, dirty: object = False) -> None:
    results = repo / ".pr-loop/results.json"
    results.parent.mkdir(exist_ok=True)
    results.write_text(json.dumps({"sha": sha, "dirty": dirty, "exit_code": exit_code, "gates": rows}))


def post(repo: Path, capsys: pytest.CaptureFixture, *extra: str) -> tuple[int, dict]:
    code = gate_status.main(["--sha", SHA, "--repo", str(repo), "--today", "2026-12-17", *extra])
    return code, json.loads(capsys.readouterr().out)


def posted_states(fake_gh: FakeGh) -> list[str]:
    calls = fake_gh.calls_of("api", "--method", "POST", f"repos/acme/demo/statuses/{SHA}")
    return [arg.split("=", 1)[1] for call in calls for arg in call if arg.startswith("state=")]


def test_true_green_posts_success(repo: Path, fake_gh: FakeGh, capsys: pytest.CaptureFixture) -> None:
    write_results(repo, GREEN_ROWS)
    code, report = post(repo, capsys)
    assert code == 0 and report["posted"] is True
    assert posted_states(fake_gh) == ["success"]


def test_known_reds_alone_still_post_success(repo: Path, fake_gh: FakeGh, capsys: pytest.CaptureFixture) -> None:
    (repo / "known-red.json").write_text(json.dumps({"version": 1, "entries": [
        {"gate": "lint", "reason": "legacy, owner: web", "renewed": "2026-12-01", "until": "2026-12-31"}]}))
    write_results(repo, [{"name": "tests", "ok": True}, {"name": "lint", "ok": False}], exit_code=1)
    code, report = post(repo, capsys)
    assert code == 0 and posted_states(fake_gh) == ["success"]
    assert "已知红 1" in report["description"]


@pytest.mark.parametrize("rows, exit_code, reason", [
    ([{"name": "tests", "ok": True}], 0, "缺必过门行 lint"),
    (GREEN_ROWS, 1, "一条红都没有"),
    ([{"name": "tests", "ok": False}, {"name": "lint", "ok": True}], 1, "新红 1：tests"),
    (GREEN_ROWS, None, "exit_code 缺失"),
    ([{"name": "tests", "ok": "yes"}], 0, "判不了红"),
])
def test_unprovable_green_posts_failure(repo: Path, fake_gh: FakeGh, capsys: pytest.CaptureFixture,
                                        rows: list[dict], exit_code: object, reason: str) -> None:
    write_results(repo, rows, exit_code=exit_code)
    code, report = post(repo, capsys)
    assert code == 0 and posted_states(fake_gh) == ["failure"]
    assert any(reason in item for item in report["reasons"])


def test_new_red_wins_even_with_exit_code_zero(repo: Path, fake_gh: FakeGh, capsys: pytest.CaptureFixture) -> None:
    write_results(repo, [{"name": "tests", "ok": False}, {"name": "lint", "ok": True}], exit_code=0)
    assert post(repo, capsys)[0] == 0 and posted_states(fake_gh) == ["failure"]


def test_unreadable_known_red_list_posts_failure(repo: Path, fake_gh: FakeGh, capsys: pytest.CaptureFixture) -> None:
    (repo / "known-red.json").write_text("{")
    write_results(repo, GREEN_ROWS)
    assert post(repo, capsys)[0] == 0 and posted_states(fake_gh) == ["failure"]


@pytest.mark.parametrize("setup", ["missing", "other_sha", "dirty", "not_object"])
def test_results_not_from_this_run_post_nothing(repo: Path, fake_gh: FakeGh, capsys: pytest.CaptureFixture,
                                                setup: str) -> None:
    if setup == "other_sha":
        write_results(repo, GREEN_ROWS, sha=OTHER_SHA)
    elif setup == "dirty":
        write_results(repo, GREEN_ROWS, dirty=True)
    elif setup == "not_object":
        write_results(repo, GREEN_ROWS)
        (repo / ".pr-loop/results.json").write_text("[]")
    else:
        assert not (repo / ".pr-loop/results.json").exists()
    code, report = post(repo, capsys)
    assert code == 3 and report["state"] is None and report["posted"] is False
    assert fake_gh.calls() == []


def test_dry_run_prints_without_calling_gh(repo: Path, fake_gh: FakeGh, capsys: pytest.CaptureFixture) -> None:
    write_results(repo, GREEN_ROWS)
    code, report = post(repo, capsys, "--dry-run")
    assert code == 0 and report["state"] == "success" and report["dry_run"] is True
    assert fake_gh.calls() == []


def test_gh_failure_exits_1(repo: Path, fake_gh: FakeGh, capsys: pytest.CaptureFixture) -> None:
    fake_gh.update(api_fail=True)
    write_results(repo, GREEN_ROWS)
    code, report = post(repo, capsys)
    assert code == 1 and report["posted"] is False and "推到远端" in report["error"]


def test_non_github_origin_exits_1_without_calling_gh(repo: Path, fake_gh: FakeGh,
                                                      capsys: pytest.CaptureFixture) -> None:
    run_git(repo, "remote", "set-url", "origin", "https://gitlab.example/acme/demo.git")
    write_results(repo, GREEN_ROWS)
    assert post(repo, capsys)[0] == 1 and fake_gh.calls() == []


@pytest.mark.parametrize("url, slug", [
    ("https://github.com/acme/demo.git", "acme/demo"),
    ("https://x-access-token:abc@github.com/acme/demo", "acme/demo"),
    ("git@github.com:acme/demo.git", "acme/demo"),
    ("ssh://git@github.com/acme/demo.git", "acme/demo"),
    ("https://github.com.evil/acme/demo.git", None),
    (None, None),
])
def test_repo_slug(url: str | None, slug: str | None) -> None:
    assert gate_status.repo_slug(url) == slug


def test_short_sha_is_a_usage_error(repo: Path) -> None:
    with pytest.raises(SystemExit) as raised:
        gate_status.main(["--sha", "abc123", "--repo", str(repo)])
    assert raised.value.code == 2


def test_outside_a_repo_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    assert gate_status.main(["--sha", SHA, "--repo", str(tmp_path)]) == 2
