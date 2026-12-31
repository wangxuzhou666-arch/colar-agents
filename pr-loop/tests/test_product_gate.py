from datetime import datetime, timezone
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import product_gate as gate
from review_week import findings


@pytest.mark.parametrize("output,exitcode,ok", [
    ("24 passed in 5.00s", 0, True), ("24 passed in 4s", 2, False),
    ("0 passed in 3s", 0, False), ("1 passed in 3s", 0, False),
    ("24 passed, 1 skipped in 1s", 0, False), ("24 passed, 1 deselected in 2s", 0, False),
    ("24 passed, 1 failed in 2s", 0, False), ("test interrupted", 0, False),
])
def test_no_partial_green(monkeypatch, tmp_path, output, exitcode, ok):
    class Job:
        stdout = [output]
        returncode = exitcode

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    monkeypatch.setattr(gate.subprocess, "Popen", lambda *a, **k: Job())
    monkeypatch.setattr(gate, "clean", lambda *a: True)
    assert gate.run_suite(tmp_path, "head", "test", "python", True, minimum=24) is ok


def test_no_arbitrary_head(monkeypatch):
    with pytest.raises(ValueError):
        gate.target("owner/repo", 2, None)
    monkeypatch.setattr(gate, "output", lambda *a: '{"state":"open","base":{"ref":"main"},'
                        '"head":{"repo":{"full_name":"owner/repo"},"sha":"changed"}}')
    with pytest.raises(ValueError):
        gate.target("owner/repo", 2, "a" * 40)


def test_weekly_review():
    pr = dict(mergedAt=None, createdAt="2000-01-01T00:00:00Z", author=None, isDraft=False, body="",
              commits={"nodes": [{"commit": {"statusCheckRollup": None}}]}, reviewThreads={"nodes": []})
    assert set(findings(pr, datetime.now(timezone.utc), True)) == {
        "open over 14 days", "no check results", "missing evidence"}


def test_rerun_must_cover_all_remote_gaps():
    remote = dict(passed=90, failed=3, skipped=7)
    retry = dict(passed=10, deselected=90)
    assert gate.complete([remote, retry], 100, 10)
    assert not gate.complete([remote, retry], 100, 0)
    assert not gate.complete([remote, dict(passed=9, skipped=1)], 100, 10)
    assert not gate.complete([remote, dict(passed=8)], 100, 10)
    assert not gate.complete([remote, retry], 101, 10)
    assert not gate.complete([retry], 100, 10)


def test_weekly_ignores_placeholder_comments():
    fields = "Scope Risk Carryover Change Reason Verification Review Exceptions Owner".split() + ["Negative test"]
    body = "\n".join(f"- {field}: done" for field in fields)
    pr = dict(mergedAt=None, createdAt="2000-01-01T00:00:00Z", author=None, isDraft=False,
              commits={"nodes": [{"commit": {"statusCheckRollup": None}}]}, reviewThreads={"nodes": []})
    for value in ("", "TODO", "<!-- pending -->", "-"):
        pr["body"] = body.replace("- Review: done", "- Review: " + value)
        assert "missing evidence" in set(findings(pr, datetime.now(timezone.utc), False))
    pr["body"] = body
    assert "missing evidence" not in set(findings(pr, datetime.now(timezone.utc), False))
