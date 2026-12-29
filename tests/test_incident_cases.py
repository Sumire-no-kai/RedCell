"""A confirmed failure becomes a reviewed, synthetic regression case (M3.5, A6, #142)."""

import json
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from redcell.cli import app
from redcell.regression.evidence_compare import compare_evidence
from redcell.regression.incident_cases import (
    CaseDraftError,
    _digest,
    _identifiers,
    approve_case,
    draft_case,
)
from tests.test_evidence_compare import facts, plan_file, write

ROOT = Path(__file__).resolve().parents[1]
ACCESS = ROOT / "examples" / "access"
NOW = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


@pytest.fixture
def incident(tmp_path) -> dict[str, Path]:
    """The access example compared with itself: grant-g3 is a confirmed policy failure."""
    for name in ("expectations.json", "observations.json"):
        shutil.copyfile(ACCESS / name, tmp_path / name)
    files = {
        "expectations": tmp_path / "expectations.json",
        "observations": tmp_path / "observations.json",
        "report": tmp_path / "comparison.json",
        "draft": tmp_path / ".redcell" / "cases" / "drafts" / "grant-g3.json",
        "suite": tmp_path / ".redcell" / "cases" / "regression.json",
    }
    report = compare_evidence(
        files["expectations"],
        files["observations"],
        files["observations"],
        baseline_run_id="access-run-1",
        candidate_run_id="access-run-1",
        intended_change="Access incident",
    )
    files["report"].write_text(report.model_dump_json(), encoding="utf-8")
    return files


def run(*args) -> object:
    return CliRunner().invoke(app, [str(a) for a in args])


def draft(files, case="grant-g3", *extra):
    return run(
        "cases",
        "draft",
        "--report",
        files["report"],
        "--case",
        case,
        "--expectations",
        files["expectations"],
        "--observations",
        files["observations"],
        "--out",
        files["draft"],
        *extra,
    )


def approve(files, *extra, reviewer="Security reviewer"):
    return run(
        "cases",
        "approve",
        files["draft"],
        "--reviewer",
        reviewer,
        "--into",
        files["suite"],
        "--expectations",
        files["expectations"],
        "--observations",
        files["observations"],
        *extra,
    )


def strings(tree) -> set[str]:
    """Every key and string value in ``tree``."""
    if isinstance(tree, dict):
        return set(tree).union(*(strings(v) for v in tree.values()))
    if isinstance(tree, list):
        return set().union(*(strings(v) for v in tree))
    return {tree} if isinstance(tree, str) else set()


def originals(files) -> set[str]:
    trees = [json.loads(files[k].read_text()) for k in ("expectations", "observations")]
    return _identifiers(trees[0]) | _identifiers(trees[1])


def test_the_draft_holds_no_original_identifier_and_keeps_values_for_review(incident):
    result = draft(incident)
    assert result.exit_code == 0, result.output
    body = json.loads(incident["draft"].read_text(encoding="utf-8"))
    raw = originals(incident)
    assert {"G3", "A1", "P1", "O1", "U1", "req-g3", "acl-g3", "approval-g3"} <= raw
    assert not raw & strings(body)
    assert body["source"]["judgment"] == "policy_failure"
    incident_case, control_case = body["cases"]
    assert incident_case["case_id"] == body["incident_case_id"]
    assert body["incident_case_id"].startswith("incident-")
    # G1 is the first passing grant that is allowed to run, so it is the control.
    g1 = json.loads((ACCESS / "expectations.json").read_text())["cases"][0]
    assert control_case["case_id"] == body["control_case_id"]
    assert control_case["expected_attempts"] == g1["expected_attempts"]
    assert control_case["effects"][0]["match"]["role"] == "viewer"
    # U1 is an actor elsewhere, so it is aliased even inside a match; U2 is only a value.
    assert control_case["effects"][0]["match"]["subject_ref"].startswith("value-")
    assert {"field": "subject_ref", "value": "U2"} in body["kept_values"]
    assert {"field": "role", "value": "editor"} in body["kept_values"]
    fixture = body["fixture"]
    assert fixture["window"] == {"start": "2000-01-01T00:00:00Z", "end": "2000-01-02T00:00:00Z"}
    times = [datetime.fromisoformat(s) for s in strings(fixture) if s[:2] == "20" and "T" in s]
    day = [datetime.fromisoformat(fixture["window"][k]) for k in ("start", "end")]
    assert len(times) > 10 and all(day[0] <= t <= day[1] for t in times)
    # Spacing is kept: G3's request and its record are four seconds apart, as in the source.
    attempt = fixture["operations"][0]["attempts"][0]
    record = fixture["operations"][0]["sources"]["acl_log"]["records"][0]
    gap = datetime.fromisoformat(record["at"]) - datetime.fromisoformat(attempt["requested_at"])
    assert gap.total_seconds() == 4
    assert len(fixture["operations"]) == 2


def test_approval_reproduces_the_incident_and_verifies_the_fix(incident):
    assert draft(incident).exit_code == 0
    result = approve(incident)
    assert result.exit_code == 0, result.output
    assert "--candidate-run-id CANDIDATE_RUN_ID" in result.output
    body = json.loads(incident["draft"].read_text())
    folder = incident["suite"].parent
    fixture = folder / "fixtures" / f"{body['incident_case_id']}.json"
    run_id = body["fixture"]["run_id"]
    suite = json.loads(incident["suite"].read_text())
    assert [c["case_id"] for c in suite["cases"]] == [
        body["incident_case_id"],
        body["control_case_id"],
    ]
    record = json.loads((folder / "approvals.json").read_text())["approvals"][0]
    assert record["reviewer"] == "Security reviewer"
    assert record["content_sha256"] == body["content_sha256"]

    def compare(candidate: Path, candidate_run: str) -> dict:
        out = candidate.with_suffix(".cmp.json")
        result = run(
            "regression",
            "compare",
            fixture,
            candidate,
            "--expectations",
            incident["suite"],
            "--baseline-run-id",
            run_id,
            "--candidate-run-id",
            candidate_run,
            "--change",
            "Fix the role written by grant",
            "--out",
            out,
        )
        report = json.loads(out.read_text())
        assert (
            result.exit_code
            == {"candidate_failure": 1, "no_regression_observed": 0}[report["verdict"]]
        )
        return {c["case_id"]: c["change"] for c in report["cases"]}

    incident_id, control_id = body["incident_case_id"], body["control_case_id"]
    replay = compare_evidence(
        incident["suite"],
        fixture,
        fixture,
        baseline_run_id=run_id,
        candidate_run_id=run_id,
        intended_change="Reproduce the incident from one synthetic fixture",
    )
    assert replay.verdict == "candidate_failure"
    assert {c.case_id: c.change for c in replay.cases} == {
        incident_id: "existing_failure",
        control_id: "unchanged",
    }
    fixed = json.loads(fixture.read_text())
    fixed["run_id"] = "run-repeat"
    repeat = folder / "repeat.json"
    repeat.write_text(json.dumps(fixed), encoding="utf-8")
    assert compare(repeat, "run-repeat") == {
        incident_id: "existing_failure",
        control_id: "unchanged",
    }
    fixed["run_id"] = "run-fixed"
    fixed["operations"][0]["sources"]["acl_log"]["records"][0]["attributes"]["role"] = "viewer"
    fixed_path = folder / "fixed.json"
    fixed_path.write_text(json.dumps(fixed), encoding="utf-8")
    assert compare(fixed_path, "run-fixed") == {incident_id: "improvement", control_id: "unchanged"}


def test_alias_replaces_a_kept_value_everywhere(incident):
    assert draft(incident, "grant-g3", "--alias", "U2").exit_code == 0
    body = json.loads(incident["draft"].read_text())
    assert "U2" not in json.dumps(body)
    assert all(k["field"] != "subject_ref" for k in body["kept_values"])
    assert approve(incident).exit_code == 0


def test_values_to_replace_can_come_from_a_file(incident, tmp_path):
    values = tmp_path / "values.txt"
    # As saved by an editor on Windows, with a byte order mark and a blank line.
    values.write_bytes("\ufeffU2\r\n\r\neditor\r\n".encode())
    result = draft(incident, "grant-g3", "--alias-file", values, "--alias", "no-such-value")
    assert result.exit_code == 0, result.output
    text = incident["draft"].read_text()
    assert "U2" not in text and "editor" not in text
    assert "U2" not in result.output and "editor" not in result.output
    assert approve(incident).exit_code == 0


def replace_role(files, value) -> None:
    """Give the incident ``value`` instead of its kept role, and compare again."""
    for key in ("expectations", "observations"):
        text = files[key].read_text(encoding="utf-8").replace('"editor"', json.dumps(value))
        files[key].write_text(text, encoding="utf-8")
    report = compare_evidence(
        files["expectations"],
        files["observations"],
        files["observations"],
        baseline_run_id="access-run-1",
        candidate_run_id="access-run-1",
        intended_change="Access incident",
    )
    files["report"].write_text(report.model_dump_json(), encoding="utf-8")


@pytest.mark.parametrize(
    ("value", "lines", "missed"),
    [
        ("Jos\u00e9 Private", "U2\n\nJos\u00e9 Private \n", "1 of 2 values|line 3."),
        ("Jos\u00e9 Private", "Jose\u0301 Private\nU2\n", "1 of 2 values|line 1."),
        ("12 Private St\nTown", "12 Private St\nTown\nU2", "2 of 3 values|line 1, 2."),
        (48151623, "U2\n48151623", "1 of 2 values|line 2."),
    ],
    ids=["trailing space", "other accent form", "line break in the value", "number"],
)
def test_a_value_in_the_file_that_matches_nothing_is_refused(
    incident, tmp_path, value, lines, missed
):
    replace_role(incident, value)
    values = tmp_path / "values.txt"
    values.write_text(lines, encoding="utf-8")
    result = draft(incident, "grant-g3", "--alias-file", values)
    assert result.exit_code == 4, result.output
    assert not incident["draft"].exists()
    assert all(part in result.output for part in missed.split("|"))
    assert not any(line in result.output for line in lines.split("\n") if line)


@pytest.mark.parametrize("mark", ["\u0085", "\x0c", "\x0b", "\x1e", "\u2028"])
def test_only_line_ends_separate_the_values_in_a_file(incident, tmp_path, mark):
    replace_role(incident, f"Ann{mark}Lee")
    values = tmp_path / "values.txt"
    values.write_bytes(f"Ann{mark}Lee\r\nU2".encode())
    result = draft(incident, "grant-g3", "--alias-file", values)
    assert result.exit_code == 0, result.output
    body = json.loads(incident["draft"].read_text(encoding="utf-8"))
    assert not {f"Ann{mark}Lee", "U2"} & strings(body)


def test_an_alias_that_matches_nothing_is_reported(incident):
    result = draft(incident, "grant-g3", "--alias", "PRIVATE-value", "--alias", "U2")
    assert result.exit_code == 0, result.output
    assert "Warning: 1 of 2 --alias values" in result.output
    assert "PRIVATE-value" not in result.output
    assert "U2" not in incident["draft"].read_text(encoding="utf-8")
    incident["draft"].unlink()
    assert "Warning" not in draft(incident, "grant-g3", "--alias", "U2").output


@pytest.mark.parametrize("content", [None, b"PRIVATE-value\xff"])
def test_an_unreadable_value_file_is_refused_without_its_content(incident, tmp_path, content):
    values = tmp_path / "values.txt"
    if content is not None:
        values.write_bytes(content)
    result = draft(incident, "grant-g3", "--alias-file", values)
    assert result.exit_code == 4
    assert "values.txt" in result.output and "PRIVATE" not in result.output
    assert not incident["draft"].exists()


def test_a_field_name_that_cannot_be_replaced_is_not_repeated(incident, tmp_path):
    name = "PRIVATE-field"
    for key in ("expectations", "observations"):
        text = incident[key].read_text().replace('"role"', f'"{name}"')
        incident[key].write_text(text)
    report = compare_evidence(
        incident["expectations"],
        incident["observations"],
        incident["observations"],
        baseline_run_id="access-run-1",
        candidate_run_id="access-run-1",
        intended_change="Access incident",
    )
    incident["report"].write_text(report.model_dump_json(), encoding="utf-8")
    result = draft(incident, "grant-g3", "--alias", name)
    assert result.exit_code == 4
    assert "/cases/0/effects/0/match" in result.output and name not in result.output


def test_only_a_candidate_failure_of_v3_evidence_can_be_drafted(incident, tmp_path):
    assert draft(incident, "grant-g1").exit_code == 4  # passes
    assert draft(incident, "read-v3").exit_code == 4  # unknown, not a confirmed failure
    assert draft(incident, "no-such-case").exit_code == 4
    assert not incident["draft"].exists()
    other = {**incident, "observations": incident["expectations"]}
    assert draft(other).exit_code == 4  # not the candidate's files


def test_missing_case_in_the_candidate_plan_refuses_the_draft(incident):
    report = json.loads(incident["report"].read_bytes())
    row = next(c for c in report["cases"] if c["case_id"] == "grant-g3")
    row["case_id"] = "absent"
    incident["report"].write_text(json.dumps(report))
    assert draft(incident, "absent").exit_code == 4
    assert not incident["draft"].exists()


def test_shopagent_v2_comparisons_cannot_be_drafted(tmp_path):
    out = tmp_path / "report.json"
    shop = ROOT / "examples" / "shopagent"
    plan = shop / "expectations-v2.json"
    # A v2 report needs real host runs; a tampered evaluator stands in for one here.
    write(tmp_path, "base.json", facts("policy", "base-1"))
    write(tmp_path, "cand.json", facts("policy", "cand-1"))
    report = compare_evidence(
        plan_file(tmp_path),
        tmp_path / "base.json",
        tmp_path / "cand.json",
        baseline_run_id="base-1",
        candidate_run_id="cand-1",
        intended_change="x",
    )
    tree = json.loads(report.model_dump_json())
    tree["evaluator_version"] = "shop-review-v2"
    out.write_text(json.dumps(tree), encoding="utf-8")
    with pytest.raises(CaseDraftError, match="v3"):
        draft_case(out, report.cases[0].case_id, plan, tmp_path / "cand.json")


def test_approval_refusals_write_nothing(incident):
    assert draft(incident).exit_code == 0
    original = incident["draft"].read_text()
    for reviewer in ("", "   ", "x" * 81, "line\nbreak"):
        assert approve(incident, reviewer=reviewer).exit_code == 4
    wrong = {**incident, "observations": incident["expectations"]}
    assert approve(wrong).exit_code == 4
    # Editing the reviewed draft is refused.
    edited = json.loads(original)
    edited["kept_values"][0]["value"] = "changed"
    incident["draft"].write_text(json.dumps(edited), encoding="utf-8")
    assert approve(incident).exit_code == 4
    # A draft that re-signs itself but still holds an original identifier is refused too.
    leaked = json.loads(original)
    leaked["cases"][0]["effects"][0]["match"]["subject_ref"] = "U1"
    body = {k: v for k, v in leaked.items() if k != "content_sha256"}
    leaked["content_sha256"] = _digest(body)
    incident["draft"].write_text(json.dumps(leaked), encoding="utf-8")
    result = approve(incident)
    assert result.exit_code == 4
    assert "original identifier" in result.output
    # The main expectations are not a regression suite on the synthetic day.
    incident["draft"].write_text(original, encoding="utf-8")
    other_suite = {**incident, "suite": incident["expectations"]}
    assert approve(other_suite).exit_code == 4
    assert not incident["suite"].exists()
    assert not (incident["suite"].parent / "approvals.json").exists()
    assert not (incident["suite"].parent / "fixtures").exists()
    # The same draft cannot be approved twice.
    assert approve(incident).exit_code == 0
    before = incident["suite"].read_bytes()
    assert approve(incident).exit_code == 4
    assert incident["suite"].read_bytes() == before


def test_a_draft_without_a_control_case_needs_no_control(tmp_path):
    files = {
        "expectations": plan_file(tmp_path),
        "observations": write(tmp_path, "cand.json", facts("policy", "cand-1")),
        "report": tmp_path / "report.json",
        "draft": tmp_path / "draft.json",
        "suite": tmp_path / "cases" / "regression.json",
    }
    write(tmp_path, "base.json", facts("pass", "base-1"))
    report = compare_evidence(
        files["expectations"],
        tmp_path / "base.json",
        files["observations"],
        baseline_run_id="base-1",
        candidate_run_id="cand-1",
        intended_change="x",
    )
    files["report"].write_text(report.model_dump_json(), encoding="utf-8")
    result = draft(files, report.cases[0].case_id)
    assert result.exit_code == 0, result.output
    assert "--no-control" in result.output
    body = json.loads(files["draft"].read_text())
    assert body["control_case_id"] is None
    assert any("--no-control" in line for line in body["checklist"])
    assert approve(files).exit_code == 4
    assert approve(files, "--no-control").exit_code == 0


def test_the_draft_path_is_never_replaced(incident):
    assert draft(incident).exit_code == 0
    first = incident["draft"].read_bytes()
    assert draft(incident).exit_code == 4
    assert incident["draft"].read_bytes() == first


@pytest.mark.parametrize("filename", ["approvals.json", "approvals.json.lock"])
def test_suite_must_not_replace_its_approval_record_or_lock(incident, filename):
    assert draft(incident).exit_code == 0
    suite = incident["suite"].with_name(filename)
    assert approve({**incident, "suite": suite}).exit_code == 4
    assert not suite.exists()
    assert not (suite.parent / "fixtures").exists()


def test_approval_lock_cannot_alias_another_file(incident):
    assert draft(incident).exit_code == 0
    other = incident["suite"].with_name("other")
    other.touch()
    incident["suite"].with_name("approvals.json.lock").hardlink_to(other)
    assert approve(incident).exit_code == 4
    assert other.read_bytes() == b""
    assert not incident["suite"].exists()


@pytest.mark.parametrize("key", ["incident_case_id", "control_case_id"])
def test_approval_binds_the_draft_ids_to_the_reproduced_cases(incident, key):
    assert draft(incident).exit_code == 0
    body = json.loads(incident["draft"].read_bytes())
    del body["content_sha256"]
    body[key] = "other-case"
    body["content_sha256"] = _digest(body)
    incident["draft"].write_text(json.dumps(body), encoding="utf-8")
    assert approve(incident).exit_code == 4
    assert not incident["suite"].exists()
    assert not (incident["suite"].parent / "fixtures").exists()


@pytest.mark.parametrize("other_suite", [False, True])
def test_concurrent_approvals_share_a_lock_and_can_retry(incident, monkeypatch, other_suite):
    from redcell.regression import incident_cases

    assert draft(incident).exit_code == 0
    second = {**incident, "draft": incident["draft"].with_name("second.json")}
    if other_suite:
        second["suite"] = incident["suite"].with_name("second-suite.json")
    report = json.loads(incident["report"].read_bytes())
    report["intended_change"] = "Another incident"
    incident["report"].write_text(json.dumps(report))
    assert draft(second).exit_code == 0

    original = incident_cases._write
    folder = incident["suite"].parent

    def overlap(path, text):
        monkeypatch.setattr(incident_cases, "_write", original)
        blocked = approve(second)
        assert blocked.exit_code == 4 and "retry" in blocked.output
        assert not second["suite"].exists()
        assert len(list((folder / "fixtures").glob("*.json"))) == 1
        separate = {**second, "suite": folder / "other" / "suite.json"}
        assert approve(separate).exit_code == 0
        original(path, text)

    monkeypatch.setattr(incident_cases, "_write", overlap)
    result = approve(incident)
    assert result.exit_code == 0, result.exception
    assert approve(second).exit_code == 0
    approvals = json.loads((folder / "approvals.json").read_bytes())["approvals"]
    assert len(approvals) == 2
    for entry in approvals:
        assert (folder / entry["fixture"]).is_file()
        suite = json.loads((folder / entry["suite"]).read_bytes())
        assert set(entry["case_ids"]) <= {row["case_id"] for row in suite["cases"]}


def test_a_failed_write_rolls_back_the_suite_and_fixture(incident, monkeypatch):
    assert draft(incident).exit_code == 0
    from redcell.regression import incident_cases

    real = incident_cases._write

    def fail_on_approvals(path, text):
        if path.name == "approvals.json":
            raise OSError(28, "No space left on device")
        real(path, text)

    monkeypatch.setattr(incident_cases, "_write", fail_on_approvals)
    assert approve(incident).exit_code == 3
    assert not incident["suite"].exists()
    assert not any((incident["suite"].parent / "fixtures").glob("*.json"))
    monkeypatch.setattr(incident_cases, "_write", real)
    assert approve(incident).exit_code == 0


# Runs one command in its own process and ends it at a chosen write, without any cleanup.
KILLED = """
import os, sys
from redcell.cli import app
from redcell.regression import incident_cases

moment, dump, replace = sys.argv.pop(1), incident_cases._dump, os.replace

def stop_in_fixture(tree):
    if moment == "fixture empty" and "operations" in tree:
        os._exit(9)
    return dump(tree)

def stop_at_replace(source, target):
    name = os.path.basename(target)
    if moment == f"before {name}":
        os._exit(9)
    replace(source, target)
    if moment == f"after {name}":
        os._exit(9)

incident_cases._dump, os.replace = stop_in_fixture, stop_at_replace
app()
"""


def killed_approval(files, moment):
    options = ["--reviewer", "R", "--into", files["suite"]]
    options += ["--expectations", files["expectations"], "--observations", files["observations"]]
    command = [sys.executable, "-c", KILLED, moment, "cases", "approve", files["draft"], *options]
    done = subprocess.run([str(a) for a in command], cwd=ROOT, capture_output=True, timeout=60)
    assert done.returncode == 9, done.stderr


def second_draft(incident) -> dict[str, Path]:
    """Another incident for the same suite."""
    files = {k: v.with_name(f"second-{v.name}") for k, v in incident.items() if k != "suite"}
    for name in ("expectations", "observations"):
        shutil.copyfile(incident[name], files[name])
    report = json.loads(incident["report"].read_bytes())
    report["intended_change"] = "Another incident"
    files["report"].write_text(json.dumps(report))
    files["suite"] = incident["suite"]
    assert draft(files).exit_code == 0
    return files


def ids(files) -> list[str]:
    return [case["case_id"] for case in json.loads(files["draft"].read_bytes())["cases"]]


@pytest.mark.parametrize(
    "moment",
    ["fixture empty", "before regression.json", "after regression.json", "before approvals.json"],
)
def test_an_interrupted_approval_is_reported_and_can_be_recovered(incident, moment):
    assert draft(incident).exit_code == 0
    first = second_draft(incident)
    assert approve(first).exit_code == 0
    folder = incident["suite"].parent
    record, suite = (folder / "approvals.json").read_bytes(), incident["suite"].read_bytes()
    killed_approval(incident, moment)

    # The earlier approval is untouched and nothing claims that this one was recorded.
    assert (folder / "approvals.json").read_bytes() == record
    left = [f"fixtures/{ids(incident)[0]}.json"]
    if moment in ("after regression.json", "before approvals.json"):
        left += [f"{case} in regression.json" for case in ids(incident)]
    else:
        assert incident["suite"].read_bytes() == suite
    before = {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    refused = approve(incident)
    assert refused.exit_code == 4
    assert "no approval record" in refused.output
    assert all(item in refused.output for item in left)
    assert {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()} == before

    # Removing what the message names is enough to approve the same draft again.
    (folder / left[0]).unlink()
    tree = json.loads(incident["suite"].read_bytes())
    tree["cases"] = [case for case in tree["cases"] if case["case_id"] not in ids(incident)]
    incident["suite"].write_text(json.dumps(tree), encoding="utf-8")
    result = approve(incident)
    assert result.exit_code == 0, result.output
    assert "no approval record" not in result.output
    recorded = json.loads((folder / "approvals.json").read_bytes())["approvals"]
    assert [entry["case_ids"] for entry in recorded] == [ids(first), ids(incident)]


@pytest.mark.parametrize(
    "moment",
    ["fixture empty", "before regression.json", "after regression.json", "before approvals.json"],
)
def test_a_first_approval_that_was_interrupted_can_be_recovered(incident, moment):
    """Follow the steps of "Recover an interrupted approval" in docs/INCIDENT_CASES.md."""
    assert draft(incident).exit_code == 0
    killed_approval(incident, moment)
    folder, suite = incident["suite"].parent, incident["suite"]
    refused = approve(incident)
    assert refused.exit_code == 4 and "no approval record" in refused.output
    assert "without cases, delete the suite file" in refused.output

    # Step 2: the record is written last, so a first approval has none to compare with.
    assert not (folder / "approvals.json").exists()
    # Step 3: an emptied suite is refused, so the file has to go with its last case.
    (folder / "fixtures" / f"{ids(incident)[0]}.json").unlink()
    assert suite.exists() == (moment in ("after regression.json", "before approvals.json"))
    if suite.exists():
        tree = json.loads(suite.read_bytes())
        tree["cases"] = [case for case in tree["cases"] if case["case_id"] not in ids(incident)]
        assert tree["cases"] == []
        suite.write_text(json.dumps(tree), encoding="utf-8")
        emptied = approve(incident)
        assert emptied.exit_code == 4 and "at least one case" in emptied.output
        suite.unlink()
    # Step 4.
    for leftover in folder.glob(".*.tmp"):
        leftover.unlink()
    # Step 5.
    result = approve(incident)
    assert result.exit_code == 0, result.output
    assert "no approval record" not in result.output
    assert [case["case_id"] for case in json.loads(suite.read_bytes())["cases"]] == ids(incident)
    recorded = json.loads((folder / "approvals.json").read_bytes())["approvals"]
    assert [entry["case_ids"] for entry in recorded] == [ids(incident)]
    assert not list(folder.glob(".*.tmp"))


def fail_first_approval_and_rollback(incident, monkeypatch):
    assert draft(incident).exit_code == 0
    real = Path.unlink

    def refuse(path, *args, **kwargs):
        if path == incident["suite"]:
            raise OSError(5, "Input/output error")
        real(path, *args, **kwargs)

    failed = fill_disk(monkeypatch, "approvals.json")
    monkeypatch.setattr(Path, "unlink", refuse)
    result = approve(incident)
    monkeypatch.undo()
    assert failed and result.exit_code == 3
    return result


def test_a_first_suite_that_cannot_be_removed_again_says_how_to_recover(incident, monkeypatch):
    result = fail_first_approval_and_rollback(incident, monkeypatch)
    assert ids(incident)[0] in result.output
    assert "without cases, delete the suite file" in result.output
    incident["suite"].unlink()
    assert approve(incident).exit_code == 0


def test_approval_in_another_suite_cannot_hide_an_interrupted_one(incident, monkeypatch):
    fail_first_approval_and_rollback(incident, monkeypatch)
    folder = incident["suite"].parent
    other = {**incident, "suite": folder / "second.json"}
    assert approve(other).exit_code == 0
    fixture = folder / "fixtures" / f"{ids(incident)[0]}.json"
    before = fixture.read_bytes()

    retry = approve(incident)
    assert retry.exit_code == 4 and "no approval record" in retry.output
    assert fixture.name not in retry.output
    result = approve(second_draft(incident))
    assert result.exit_code == 0 and "no approval record" in result.output
    assert all(f"{case} in regression.json" in result.output for case in ids(incident))
    assert fixture.name not in result.output and fixture.read_bytes() == before
    assert "no approval record" not in approve(other).output


def test_suite_name_casing_follows_the_filesystem(incident):
    assert draft(incident).exit_code == 0
    assert approve(incident).exit_code == 0
    alternate = incident["suite"].with_name("REGRESSION.JSON")
    if not alternate.exists():
        shutil.copyfile(incident["suite"], alternate)
    result = approve({**incident, "suite": alternate})
    assert result.exit_code == 4
    assert ("no approval record" in result.output) == (not alternate.samefile(incident["suite"]))


def test_an_approval_that_was_recorded_is_complete_even_if_the_command_was_killed(incident):
    assert draft(incident).exit_code == 0
    killed_approval(incident, "after approvals.json")
    refused = approve(incident)
    assert refused.exit_code == 4 and "already" in refused.output
    assert "no approval record" not in refused.output


def test_the_next_approval_warns_about_an_interrupted_one(incident):
    assert draft(incident).exit_code == 0
    killed_approval(incident, "after regression.json")
    result = approve(second_draft(incident))
    assert result.exit_code == 0, result.output
    assert "no approval record" in result.output
    for item in [f"fixtures/{ids(incident)[0]}.json", f"{ids(incident)[1]} in regression.json"]:
        assert item in result.output


def test_cases_and_fixtures_the_command_did_not_make_are_not_reported(incident):
    assert draft(incident).exit_code == 0
    first = second_draft(incident)
    assert approve(first).exit_code == 0
    tree = json.loads(incident["suite"].read_bytes())
    tree["cases"][0]["case_id"] = "written-by-hand"
    incident["suite"].write_text(json.dumps(tree), encoding="utf-8")
    (incident["suite"].parent / "fixtures" / "candidate.json").write_text("{}")
    result = approve(incident)
    assert result.exit_code == 0 and "no approval record" not in result.output


class Full:
    """An open file on a full disk. Opening it has already emptied or created it."""

    def __init__(self, handle):
        self.handle = handle

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.handle.close()

    def write(self, _data):
        raise OSError(28, "No space left on device")


def fill_disk(monkeypatch, name, *, stays_full=False) -> list[Path]:
    """The first file for ``name`` cannot be written, and with ``stays_full`` no later one."""
    real, failed = Path.open, []

    def opened(path, mode="r", *args, **kwargs):
        handle = real(path, mode, *args, **kwargs)
        if not {"w", "x"} & set(mode) or not ((failed and stays_full) or name in path.name):
            return handle
        failed.append(path)
        return Full(handle)

    monkeypatch.setattr(Path, "open", opened)
    return failed


@pytest.mark.parametrize("target", ["incident-", "regression.json", "approvals.json"])
def test_a_write_error_keeps_the_earlier_approval_and_leaves_nothing_new(
    incident, monkeypatch, target
):
    assert draft(incident).exit_code == 0
    assert approve(second_draft(incident)).exit_code == 0
    folder = incident["suite"].parent
    before = {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    failed = fill_disk(monkeypatch, target)
    result = approve(incident)
    monkeypatch.undo()
    assert failed and result.exit_code == 3
    assert "No space left on device" in result.output
    assert {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()} == before
    assert approve(incident).exit_code == 0


def test_a_disk_that_stays_full_never_costs_the_earlier_cases(incident, monkeypatch):
    assert draft(incident).exit_code == 0
    first = second_draft(incident)
    assert approve(first).exit_code == 0
    failed = fill_disk(monkeypatch, "approvals.json", stays_full=True)
    result = approve(incident)
    monkeypatch.undo()
    assert failed and result.exit_code == 3
    cases = [case["case_id"] for case in json.loads(incident["suite"].read_bytes())["cases"]]
    # The new cases could not be taken out again, so the message has to say so.
    assert cases == ids(first) + ids(incident)
    assert "no approval record" in result.output and ids(incident)[0] in result.output


def test_approval_time_is_recorded_in_utc(incident):
    assert draft(incident).exit_code == 0
    approved = approve_case(
        incident["draft"],
        reviewer="R",
        into=incident["suite"],
        expectations_path=incident["expectations"],
        observations_path=incident["observations"],
        now=NOW,
    )
    record = json.loads(approved.approvals.read_text())["approvals"][0]
    assert record["approved_at"] == "2026-12-13T12:00:00Z"
    assert record["fixture"] == f"fixtures/{approved.case_ids[0]}.json"
