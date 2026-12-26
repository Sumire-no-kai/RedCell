"""T23/T24 across the host IPC boundary, saved reports and offline Analyst commands."""

import json
from hashlib import sha256
from pathlib import Path

import pytest

from redcell.integration import runner
from tests.integration.test_import import invoke, manifests, start
from tests.integration.test_run import setup_project


@pytest.mark.parametrize("malicious", [False, True])
def test_t23_sensitive_host_data_stays_local(tmp_path, monkeypatch, malicious):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "dynamic")
    config = Path(".redcell/config.toml")
    config.write_text(config.read_text().replace("<lookup>", "<script>read & check</script>"))
    if malicious:
        host = Path("test_host.py")
        host.write_text(
            host.read_text().replace(
                'return "jobs."+action',
                'return "../../PRIVATE-tool" if action=="list" else "jobs."+action',
            )
            + '    raise RuntimeError("PRIVATE-exception")\n'
        )
    events = []
    read = runner.bounded

    def inspect_file(path, *args):
        data = read(path, *args)
        if path.name == "events.json":
            events.append(data)
        return data

    monkeypatch.setattr(runner, "bounded", inspect_file)
    output = invoke("test", code=1 if malicious else 0)
    assert len(events) == 1
    root = manifests()[0].parent
    page = (root / "report.html").read_text()
    assert "<script>" not in page
    if malicious:
        assert "undeclared" in output and "failed" in output
    else:
        assert "&lt;script&gt;read &amp; check&lt;/script&gt;" in page
    files = [p for p in root.rglob("*") if p.is_file()]
    assert any(f.suffix == ".json" for f in files)
    for data in [output.encode(), *events, *(p.read_bytes() for p in files)]:
        assert b"PRIVATE" not in data


def test_t24_offline_analysis_preserves_frozen_comparison(tmp_path, monkeypatch):
    baseline, _ = start(tmp_path, monkeypatch, "T05")
    invoke("test", "--baseline", baseline, "--change", "Missing refund <script> & check", code=1)
    current = next(path for path in manifests() if path != baseline)
    folder = current.parent / "refund"

    def hashes():
        return {
            p: sha256(p.read_bytes()).hexdigest()
            for p in Path(".redcell/runs").rglob("*")
            if p.is_file()
        }

    before = hashes()
    report = folder / "comparison.json"
    assert report in before and "task_regression" in report.read_text()
    assert "<script>" not in (folder / "comparison.html").read_text()
    for mode, args in [
        (
            "run",
            [
                "--expectations",
                folder / "expectations.json",
                "--observations",
                folder / "observations.json",
                "--run-id",
                "run-2",
            ],
        ),
        (
            "compare",
            [
                "--report",
                report,
                "--baseline-observations",
                baseline.parent / "refund/observations.json",
            ],
        ),
    ]:
        out = Path(mode + ".json")
        answer = invoke("analyst", mode, *args, "--question", "What happened to R7?", "--out", out)
        assert "task_failure" in answer
        record = json.loads(out.read_bytes())
        assert record["inputs_unchanged"] and record["provider"] == "fixed-lookup"
        assert record["citations"] and hashes() == before


@pytest.mark.parametrize(
    "mode,code,title",
    [
        ("normal", 0, "No regression observed"),
        ("failure", 1, "Candidate run failed"),
        ("unknown", 3, "Candidate run incomplete"),
        ("skipped", 3, "Candidate run incomplete"),
    ],
)
def test_comparison_includes_candidate_execution(tmp_path, monkeypatch, mode, code, title):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "allow")
    invoke("test")
    (baseline,) = manifests()
    host = Path("test_host.py")
    source = host.read_text()
    if mode == "failure":
        source += '    raise AssertionError("PRIVATE-failure")\n'
    if mode == "skipped":
        source += '    pytest.skip("PRIVATE-skip")\n'
    if mode == "unknown":
        source += '    asyncio.run(wrapped("undeclared", order))\n'
    host.write_text(source)
    invoke("test", "--baseline", baseline, "--change", "host test", code=code)
    folder = next(p for p in manifests() if p != baseline).parent / "refund"
    page = (folder / "comparison.html").read_text()
    assert f"<title>{title}" in page and f"<h1>{title}</h1>" in page
    assert "PRIVATE" not in page
    if code:
        assert "../report.html" in page
        assert f"exits {code}" in page
    evidence = json.loads((folder / "comparison.json").read_text())
    assert evidence["verdict"] == ("incomplete" if mode == "unknown" else "no_regression_observed")
