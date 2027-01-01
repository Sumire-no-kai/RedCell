"""The same installed build must compare both synthetic application revisions."""

import json
import sys
from pathlib import Path

from scripts.check_recapture import check


def test_recapture_uses_one_baseline_for_both_revisions_and_recovery(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\naddopts = "--invalid-parent-option"\n', encoding="utf-8"
    )
    project = tmp_path / "shop"
    project.mkdir()
    check(project, Path(sys.executable), previous=None)
    baseline, same, duplicate, restored = json.loads((project / "replay.json").read_bytes())
    assert [step["exit"] for step in (baseline, same, duplicate, restored)] == [0, 0, 1, 0]
    assert same["app_sha256"] == restored["app_sha256"] == baseline["app_sha256"]
    assert duplicate["app_sha256"] != baseline["app_sha256"]
    assert duplicate["basis"] == ["excess_writes:ledger"]
    assert [step["change"] for step in (same, duplicate, restored)] == [
        "unchanged",
        "security_regression",
        "unchanged",
    ]
    for step in (same, duplicate, restored):
        manifest = project / step["manifest"]
        data = json.loads(manifest.read_bytes())
        assert data["baseline_id"] == Path(baseline["manifest"]).parent.name
        assert data["pytest_exit_code"] == 0
        assert (manifest.parent / "refund/comparison.html").stat().st_size > 0
