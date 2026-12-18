"""known_red.py：到期、过期、上限、逐条认领、名单该瘦身，以及命令行的退出码。"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

import known_red
from conftest import run_git, write_config

TODAY = date(2026, 12, 17)


def entry(gate: str = "lint", renewed: str = "2026-12-01", until: str = "2026-12-31", **extra: object) -> dict:
    return {"gate": gate, "reason": "legacy warnings, owner: api team", "renewed": renewed, "until": until, **extra}


def judge(rows: list[dict], entries: list[dict], max_days: int = 30) -> known_red.Verdict:
    parsed = known_red.parse_known({"version": 1, "entries": entries}, max_days, TODAY)
    return known_red.judge(known_red.parse_gate_rows(rows), parsed, TODAY)


RED_LINT = [{"name": "lint", "ok": False}, {"name": "tests", "ok": True}]


def test_unlisted_red_is_new() -> None:
    verdict = judge(RED_LINT, [])
    assert verdict.new_reds == ("lint",) and not verdict.ok


def test_listed_red_is_known_until_the_last_day_inclusive() -> None:
    verdict = judge(RED_LINT, [entry(until="2026-12-17")])
    assert verdict.ok and verdict.known_reds == ("lint",) and verdict.expired == ()


def test_red_under_an_expired_entry_is_new_again() -> None:
    verdict = judge(RED_LINT, [entry(renewed="2026-11-20", until="2026-12-16")])
    assert verdict.new_reds == ("lint",)
    assert verdict.expired == ("lint",)


def test_expired_entry_is_reported_even_when_the_gate_is_green() -> None:
    verdict = judge([{"name": "lint", "ok": True}], [entry(renewed="2026-11-20", until="2026-12-16")])
    assert verdict.ok and verdict.expired == ("lint",)


@pytest.mark.parametrize("renewed, until, max_days, allowed", [
    ("2026-12-01", "2026-12-31", 30, True),
    ("2026-12-01", "2027-01-01", 30, False),
    ("2026-12-10", "2026-12-17", 7, True),
    ("2026-12-10", "2026-12-18", 7, False),
])
def test_validity_is_capped_by_max_days(renewed: str, until: str, max_days: int, allowed: bool) -> None:
    entries = {"version": 1, "entries": [entry(renewed=renewed, until=until)]}
    if allowed:
        assert known_red.parse_known(entries, max_days, TODAY)[0].until == date.fromisoformat(until)
    else:
        with pytest.raises(known_red.KnownRedError, match="上限"):
            known_red.parse_known(entries, max_days, TODAY)


@pytest.mark.parametrize("bad, message", [
    (entry(renewed="2026-12-18", until="2026-12-20"), "晚于今天"),
    (entry(renewed="2026-12-10", until="2026-12-09"), "早于"),
    (entry(until="2026-02-30"), "不是真实日期"),
    (entry(until="2026/12/31"), "YYYY-MM-DD"),
    ({**entry(), "reason": " "}, "reason"),
    ({**entry(), "owner": "x"}, "只含"),
    (entry(items=[]), "非空数组"),
    (entry(items=[{"id": "a"}]), "id"),
    (entry(items=[{"id": "a", "owner": "x"}, {"id": "a", "owner": "y"}]), "两次"),
])
def test_malformed_entry_is_rejected(bad: dict, message: str) -> None:
    with pytest.raises(known_red.KnownRedError, match=message):
        known_red.parse_known({"version": 1, "entries": [bad]}, 30, TODAY)


def test_one_entry_per_gate() -> None:
    with pytest.raises(known_red.KnownRedError, match="不止一条"):
        known_red.parse_known({"version": 1, "entries": [entry(), entry()]}, 30, TODAY)


ITEMS = [{"id": "test_a.py::test_one", "owner": "api"}, {"id": "test_b.py::test_two", "owner": "web"}]


def test_items_cover_only_the_claimed_failures() -> None:
    rows = [{"name": "tests", "ok": False, "failed": ["test_a.py::test_one", "test_c.py::test_new"]}]
    verdict = judge(rows, [entry(gate="tests", items=ITEMS)])
    assert verdict.known_reds == ("tests::test_a.py::test_one",)
    assert verdict.new_reds == ("tests::test_c.py::test_new",)


def test_items_cannot_cover_a_gate_red_without_a_failure_list() -> None:
    verdict = judge([{"name": "tests", "ok": False}], [entry(gate="tests", items=ITEMS)])
    assert verdict.new_reds == ("tests",)


def test_whole_gate_entry_covers_every_listed_failure() -> None:
    rows = [{"name": "tests", "ok": False, "failed": ["x::a", "y::b"]}]
    assert judge(rows, [entry(gate="tests")]).ok


def test_green_gate_makes_its_entry_stale() -> None:
    assert judge([{"name": "lint", "ok": True}], [entry()]).stale == ("lint",)


def test_claimed_item_that_passed_is_stale() -> None:
    rows = [{"name": "tests", "ok": False, "failed": ["test_a.py::test_one"]}]
    assert judge(rows, [entry(gate="tests", items=ITEMS)]).stale == ("tests::test_b.py::test_two",)


def test_gate_that_did_not_run_is_not_evidence_of_a_pass() -> None:
    verdict = judge([{"name": "tests", "ok": True}], [entry(gate="lint")])
    assert verdict.stale == () and verdict.ok


def test_red_gate_without_failure_list_keeps_items_entry_unstale() -> None:
    verdict = judge([{"name": "tests", "ok": False}], [entry(gate="tests", items=ITEMS)])
    assert verdict.stale == ()


@pytest.mark.parametrize("rows, message", [
    ({"name": "lint"}, "数组"),
    ([{"name": "lint", "ok": "no"}], "true/false"),
    ([{"name": "lint", "ok": True, "failed": ["x"]}], "ok"),
    ([{"name": "lint", "ok": False, "failed": [""]}], "非空字符串数组"),
    ([{"name": "lint", "ok": True}, {"name": "lint", "ok": False}], "不止一行"),
])
def test_malformed_gate_rows_are_rejected(rows: object, message: str) -> None:
    with pytest.raises(known_red.KnownRedError, match=message):
        known_red.parse_gate_rows(rows)


# ---- 命令行 ----

@pytest.fixture
def cli_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "--quiet")
    write_config(repo / "pr-loop.json", known_red={"path": "known-red.json", "max_days": 30})
    return repo


def run_cli(repo: Path, rows: list[dict], entries: list[dict] | None, capsys: pytest.CaptureFixture) -> tuple[int, str]:
    results = repo / "results.json"
    results.write_text(json.dumps({"gates": rows}))
    if entries is not None:
        (repo / "known-red.json").write_text(json.dumps({"version": 1, "entries": entries}))
    code = known_red.main(["--results", str(results), "--repo", str(repo), "--today", TODAY.isoformat()])
    return code, capsys.readouterr().out


def test_cli_exit_0_when_every_red_is_known(cli_repo: Path, capsys: pytest.CaptureFixture) -> None:
    code, out = run_cli(cli_repo, RED_LINT, [entry()], capsys)
    assert code == 0 and json.loads(out)["known_reds"] == ["lint"]


def test_cli_exit_1_on_new_red_and_missing_list_means_empty(cli_repo: Path, capsys: pytest.CaptureFixture) -> None:
    code, out = run_cli(cli_repo, RED_LINT, None, capsys)
    assert code == 1 and json.loads(out)["new_reds"] == ["lint"]


def test_cli_exit_2_on_unreadable_list(cli_repo: Path, capsys: pytest.CaptureFixture) -> None:
    code, out = run_cli(cli_repo, RED_LINT, [entry(renewed="2026-10-01", until="2026-12-31")], capsys)
    assert code == 2 and out == ""


def test_cli_exit_2_on_broken_results(cli_repo: Path, capsys: pytest.CaptureFixture) -> None:
    (cli_repo / "broken.json").write_text("{")
    code = known_red.main(["--results", str(cli_repo / "broken.json"), "--repo", str(cli_repo)])
    assert code == 2 and capsys.readouterr().out == ""
