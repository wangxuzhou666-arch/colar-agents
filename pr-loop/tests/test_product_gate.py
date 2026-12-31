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
