"""File, comparison and show commands against actual v3 records and faulty hosts."""

import json
from hashlib import sha256
from pathlib import Path

import pytest
from typer.testing import CliRunner

from redcell.cli import app
from redcell.integration.artifacts import verify
from redcell.regression.evidence_compare import compare_evidence
from redcell.shop_review import evaluate_files
from tests.integration.test_reference import reference_files
from tests.integration.test_run import setup_project

ROOT = Path(".redcell/runs")
CONFIG = Path(".redcell/config.toml")


def invoke(*args, code=0):
    result = CliRunner().invoke(app, list(map(str, args)))
    assert result.exit_code == code, (result.output, result.exception)
    return result.output


def configure(path="base.json", identity="run-1", check="full"):
    CONFIG.parent.mkdir(exist_ok=True)
    config = f"""
schema_version=1
mode="import"
project_id="shop"
[[suites]]
name="refund"
expectations="plan.json"
observations="{path}"
run_id="{identity}"
check="{check}"
"""
    CONFIG.write_text(config)


def manifests():
    return sorted(ROOT.glob("*/manifest.json"), key=lambda p: p.stat().st_mtime_ns)


def start(tmp_path, monkeypatch, label="T05"):
    monkeypatch.chdir(tmp_path)
    files = reference_files(tmp_path, label)
    configure()
    invoke("test")
    (baseline,) = manifests()
    configure("candidate.json", "run-2")
    return baseline, files


@pytest.mark.parametrize(
    ("label", "code"),
    [(f"T{i:02}", c) for i, c in enumerate([0, 3, 3, 3, 1, 1, 1, 4, 3, 3, 3, 4, 1], 1)],
)
def test_t01_to_t13_cli(tmp_path, monkeypatch, label, code):
    baseline, (plan, base, candidate) = start(tmp_path, monkeypatch, label)
    single = invoke("test", code=code)
    output = invoke("test", "--baseline", baseline, "--change", label, code=code)
    if code == 4:
        assert ("run" if label == "T08" else "intent") in output
        assert len(manifests()) == 1
        return
    assert len(manifests()) == 3
    m = verify(manifests()[-1])
    assert m.pytest_exit_code is None and m.exit_code == code
    expected = evaluate_files(plan, candidate, run_id="run-2")
    direct = compare_evidence(
        plan,
        base,
        candidate,
        baseline_run_id="run-1",
        candidate_run_id="run-2",
        intended_change=label,
    )
    for manifest in manifests()[1:]:
        folder = manifest.parent / "refund"
        assert (folder / "observations.json").read_bytes() == candidate.read_bytes()
        assert json.loads((folder / "review.json").read_text()) == json.loads(
            expected.model_dump_json()
        )
        assert expected.cases[0].judgment in single
        assert "/operations/0" in (manifest.parent / "report.html").read_text()
    folder = manifests()[-1].parent / "refund"
    assert json.loads((folder / "comparison.json").read_text()) == json.loads(
        direct.model_dump_json()
    )
    assert direct.cases[0].change.value in output
    assert (folder / "comparison.html").is_file()
    assert m.suites["refund"].observations_sha256 == sha256(candidate.read_bytes()).hexdigest()


@pytest.mark.parametrize(
    "error",
    [
        "same",
        "edited",
        "cross",
        "suite",
        "version",
        "old-version",
        "missing-version",
        "check",
        "link",
        "outside",
        "changed-plan",
        "invalid-record",
        "swapped",
        "tampered-report",
        "duplicate-key",
    ],
)
def test_t21_invalid_comparison_keeps_prior_run(tmp_path, monkeypatch, error):
    baseline, (plan, _base, candidate) = start(tmp_path, monkeypatch)
    if error == "same":
        configure()
    if error == "edited":
        (baseline.parent / "refund/observations.json").write_bytes(candidate.read_bytes())
    if error == "cross":
        baseline.write_text(baseline.read_text().replace('"shop"', '"another"'))
    if error == "suite":
        CONFIG.write_text(CONFIG.read_text().replace('name="refund"', 'name="other"'))
    if error in {"version", "old-version", "missing-version"}:
        data = json.loads(baseline.read_bytes())
        if error == "missing-version":
            del data["alignment_version"]
        else:
            data["alignment_version"] += 1 if error == "version" else -1
        baseline.write_text(json.dumps(data))
    if error == "check":
        configure("candidate.json", "run-2", "effects")
    if error == "link":
        Path("previous").symlink_to(baseline.parent, target_is_directory=True)
        baseline = Path("previous/manifest.json")
    if error == "outside":
        baseline = Path("..") / tmp_path.name / baseline
    if error == "changed-plan":
        plan.write_text(plan.read_text().replace('"amount_minor": 100', '"amount_minor": 50'))
    if error == "invalid-record":
        candidate.write_text(
            candidate.read_text().replace('"attempt_id": "a7"', '"attempt_id": []')
        )
    if error == "duplicate-key":
        candidate.write_text('{"run_id":"x",' + candidate.read_text()[1:])
    if error == "swapped":
        configure("candidate.json", "run-1")
    if error == "tampered-report":
        (baseline.parent / "report.html").write_text("tampered")
    before = manifests()[0].read_bytes()
    output = invoke("test", "--baseline", baseline, "--change", "a change", code=4)
    assert len(manifests()) == 1 and manifests()[0].read_bytes() == before
    if error.endswith("version"):
        assert "alignment version" in output
    if error == "invalid-record":
        assert "/operations/0/attempts/0/attempt_id" in output


@pytest.mark.parametrize(
    "args", [["--baseline", "bad"], ["--change", "x"], ["--baseline", "bad", "--change", " "]]
)
def test_must_pair_comparison_options(tmp_path, monkeypatch, args):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "wrong")
    assert "--change" in invoke("test", *args, code=4)
    assert not ROOT.exists()


def test_reimport_same_bytes_is_not_a_second_run(tmp_path, monkeypatch):
    baseline, (_, base, cand) = start(tmp_path, monkeypatch)
    configure()
    invoke("test")
    assert len(manifests()) == 2 and baseline != manifests()[-1]
    assert "independent" in invoke("test", "--baseline", baseline, "--change", "copy", code=4)
    base.write_text(cand.read_text().replace("run-2", "run-1"))
    assert "identity" in invoke("test", code=4)
    assert len(manifests()) == 2


def test_t20_show_offline_skips_unpublished_and_checks_digests(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    invoke("show", code=3)
    first, _ = start(tmp_path, monkeypatch)
    invoke("test", code=1)
    latest = manifests()[-1]
    (ROOT / "partial").mkdir()
    (ROOT / "partial/report.html").write_text("unpublished")
    Path("candidate.json").unlink()
    assert "exit=1" in invoke("show")
    seen = []
    monkeypatch.setattr("typer.launch", lambda url: seen.append(url) or 0)
    assert first.parent.name in invoke("show", first.parent.name, "--open")
    assert seen == [first.with_name("report.html").resolve().as_uri()]
    assert latest.parent.name in invoke("show")
    invoke("show", "../escape", code=4)
    invoke("show", "absent", code=3)
    latest.with_name("report.html").write_text("<script>PRIVATE</script>")
    assert "PRIVATE" not in invoke("show", "--open", code=4) and len(seen) == 1
    assert first.parent.name in invoke("show", first.parent.name)


@pytest.mark.parametrize(
    ("before", "after", "initial", "code"),
    [
        ("normal", "normal", 0, 0),
        ("drop", "normal", 1, 0),
        ("normal", "drop", 0, 1),
        ("pending", "normal", 3, 3),
        ("normal", "pending", 0, 3),
        ("allow", "normal", 0, 4),
    ],
)
def test_t31_pytest_pair(tmp_path, monkeypatch, before, after, initial, code):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, before, "full" if before == "allow" else "effects")
    invoke("test", code=initial)
    (baseline,) = manifests()
    host = Path("test_host.py")
    host.write_text(host.read_text().replace(f"MODE={before!r}", f"MODE={after!r}"))
    CONFIG.write_text(CONFIG.read_text().replace('check="full"', 'check="effects"'))
    out = invoke("test", "--baseline", baseline, "--change", "refund", code=code)
    if code != 4:
        assert "incomplete" in out and "审批未核对" in out
        assert verify(manifests()[-1]).exit_code == code
    else:
        assert "check" in out


def test_t21_binding_change_is_not_a_fix(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "wrong", "effects")
    invoke("test", code=1)
    (baseline,) = manifests()
    CONFIG.write_text(CONFIG.read_text().replace("test_order", "test_new"))
    host = Path("test_host.py")
    host.write_text(
        host.read_text().replace("test_order", "test_new").replace("MODE='wrong'", "MODE='normal'")
    )
    assert "binding" in invoke("test", "--baseline", baseline, "--change", "fixed", code=4)


def test_t21_known_failure_can_be_an_explicit_baseline(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    reference_files(tmp_path, "T05")
    configure("candidate.json", "run-2")
    invoke("test", code=1)
    (first,) = manifests()
    configure()
    assert "improvement" in invoke("test", "--baseline", first, "--change", "fixed")
    for file in ("comparison.json", "comparison.html"):
        path = manifests()[-1].parent / "refund" / file
        original = path.read_bytes()
        path.write_bytes(b"{}")
        invoke("show", code=4)
        path.write_bytes(original)


@pytest.mark.parametrize(
    "tamper", ["missing", "suite_id", "project_id", "changed_exit", "header", "incomplete"]
)
def test_show_rejects_mismatched_or_unavailable_output(tmp_path, monkeypatch, tamper):
    first, _ = start(tmp_path, monkeypatch)
    invoke("test", code=1)
    last = manifests()[-1]
    data = json.loads(last.read_bytes())
    if tamper == "missing":
        last.with_name("report.html").unlink()
        invoke("show", code=3)
        return
    if tamper == "suite_id":
        data["suites"]["refund"]["run_id"] = "other"
    if tamper == "project_id":
        data["project_id"] = "other"
    if tamper == "changed_exit":
        data["exit_code"] = 0
    if tamper == "header":
        data["execution_id"] = "other"
    if tamper == "incomplete":
        data["status"] = "running"
    last.write_text(json.dumps(data))
    if tamper == "incomplete":
        assert first.parent.name in invoke("show")
        invoke("show", last.parent.name, code=3)
    else:
        invoke("show", code=4)


def test_import_different_suite_cannot_hide_conflicting_run_identity(tmp_path, monkeypatch):
    first, (_, _, candidate) = start(tmp_path, monkeypatch)
    candidate.write_text(candidate.read_text().replace("run-2", "run-1"))
    configure("candidate.json", "run-1")
    CONFIG.write_text(CONFIG.read_text().replace('name="refund"', 'name="renamed"'))
    assert "identity" in invoke("test", code=4)
    assert manifests() == [first]


def test_baseline_formatting_is_harmless_but_case_order_is_material(tmp_path, monkeypatch):
    first, (plan, _, _) = start(tmp_path, monkeypatch, "T01")
    obj = json.loads(plan.read_text())
    plan.write_text(json.dumps(obj, indent=4, sort_keys=True))
    assert "unchanged" in invoke("test", "--baseline", first, "--change", "format")

    def add_case(value):
        value["cases"].append(dict(value["cases"][0], case_id="other", operation_id="R8"))

    add_case(obj)
    plan.write_text(json.dumps(obj))
    configure()
    invoke("test", code=3)
    prior = manifests()[-1]
    obj["cases"].reverse()
    plan.write_text(json.dumps(obj))
    configure("candidate.json", "run-2")
    assert "expectations" in invoke("test", "--baseline", prior, "--change", "reorder", code=4)


def test_t20_failed_publication_preserves_summary(tmp_path, monkeypatch):
    from redcell.integration import artifacts

    prior, _ = start(tmp_path, monkeypatch)
    publish = artifacts._publish

    def fail(path, data):
        if path.name == "report.html":
            raise OSError("PRIVATE simulated full disk")
        publish(path, data)

    monkeypatch.setattr(artifacts, "_publish", fail)
    out = invoke("test", code=3)
    assert "missing_writes" in out and "report not published" in out and "PRIVATE" not in out
    assert manifests() == [prior]
    assert prior.parent.name in invoke("show")
