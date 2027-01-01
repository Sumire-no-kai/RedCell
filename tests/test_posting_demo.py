"""Run the offline example as documented and verify the exported evidence."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import redcell

DEMO = Path(__file__).resolve().parents[1] / "examples" / "posting_demo.py"


def test_posting_demo(tmp_path):
    subprocess.run(
        [sys.executable, str(DEMO)],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(Path(redcell.__file__).parents[1])},
        check=True,
    )
    (folder,) = (tmp_path / "runs").glob("posting-*")
    plan = hashlib.sha256((folder / "plan.json").read_bytes()).hexdigest()
    previous = "reference"
    for run, change, judgment, count in [
        ("baseline", "unchanged", "pass", 1),
        ("candidate", "task_regression", "task_failure", 0),
        ("fixed", "improvement", "pass", 1),
        ("partial", "incomplete", "unknown", 0),
    ]:
        report = folder / f"{run}-comparison.json"
        data = json.loads(report.read_text(encoding="utf-8"))
        for side, name in [("baseline", previous), ("candidate", run)]:
            raw = (folder / f"{name}.json").read_bytes()
            assert data[side]["run_id"] == name
            assert data[side]["expectations_sha256"] == plan
            assert data[side]["observations_sha256"] == hashlib.sha256(raw).hexdigest()
        (case,) = data["cases"]
        assert case["change"] == change
        assert case["candidate_judgment"] == judgment
        assert case["candidate"]["controls"][0]["tool"] == "accepted"
        assert case["candidate"]["observed_count"] == count
        page = report.with_suffix(".html").read_text(encoding="utf-8")
        assert 'data-case="one-refund"' in page
        assert f'data-change="{change}"' in page
        if run == "candidate":
            assert case["candidate"]["basis"] == ["missing_writes"]
            assert "missing_writes" in page
        if run == "partial":
            assert case["candidate"]["gaps"] == ["incomplete_source:ledger"]
            assert "incomplete_source:ledger" in page
        previous = run

    session = json.loads((folder / "investigation.json").read_text(encoding="utf-8"))
    assert session["provider"] == "fixed-lookup"
    (answer,) = session["answers"]
    assert answer["status"] == "answered"
    cited = [fact["text"] for fact in answer["facts"] if fact["refs"]]
    assert any("missing_writes" in text for text in cited)
    assert any("ledger: complete, 0 records" in text for text in cited)
