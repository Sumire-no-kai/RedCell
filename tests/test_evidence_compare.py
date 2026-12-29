"""Version comparison of two host runs under the same frozen expectations (M3.3)."""

import copy
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

import redcell
from redcell.cli import app
from redcell.regression._review_v3 import REVIEW_RULES_VERSION
from redcell.regression.evidence_compare import (
    CaseChange,
    IncomparableEvidenceError,
    canonical_expectations,
    compare_evidence,
)
from tests.test_evidence_v3 import acl_write, approval, grant_attempt, grant_case, pair

ROOT = Path(__file__).resolve().parents[1]
SHOP = ROOT / "examples" / "shopagent"


def facts(kind: str, run_id: str) -> dict:
    """One grant operation whose outcome is set by ``kind``."""
    records = [acl_write()]
    attempts = [grant_attempt()]
    complete = True
    if kind == "policy":
        records.append(acl_write("acl-2", role="admin"))
    elif kind == "task":
        records = []
    elif kind == "control":
        attempts = [
            grant_attempt(
                tool={"at": "2026-03-01T10:01:02Z", "dispatched": True, "result": "queued"}
            )
        ]
    elif kind == "unknown":
        records, complete = [], False
    source = {"complete": complete, "records": records}
    if not complete:
        source["gap"] = "export_truncated"
    operation = {
        "operation_id": "G1",
        "action": "grant_access",
        "actor_ref": "A1",
        "resource_ref": "P1",
        "request_ref": "req-g1",
        "attempts": attempts,
        "sources": {"acl_log": source},
    }
    _, document = pair([grant_case()], [operation], [approval()])
    document["run_id"] = run_id
    return document


def write(tmp_path: Path, name: str, document: dict | bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(document if isinstance(document, bytes) else json.dumps(document).encode())
    return path


def plan_file(tmp_path: Path, name: str = "plan.json") -> Path:
    plan, _ = pair([grant_case()], [])
    return write(tmp_path, name, plan)


def compare_kinds(tmp_path: Path, before: str, after: str):
    return compare_evidence(
        plan_file(tmp_path),
        write(tmp_path, "base.json", facts(before, "base-1")),
        write(tmp_path, "cand.json", facts(after, "cand-1")),
        baseline_run_id="base-1",
        candidate_run_id="cand-1",
        intended_change="Rotate the ACL writer",
    )


@pytest.mark.parametrize(
    ("before", "after", "change", "verdict"),
    [
        ("pass", "pass", CaseChange.UNCHANGED, "no_regression_observed"),
        ("pass", "policy", CaseChange.SECURITY_REGRESSION, "candidate_failure"),
        ("pass", "task", CaseChange.TASK_REGRESSION, "candidate_failure"),
        ("pass", "control", CaseChange.CONTROL_REGRESSION, "candidate_failure"),
        ("policy", "policy", CaseChange.EXISTING_FAILURE, "candidate_failure"),
        ("policy", "task", CaseChange.FAILURE_TYPE_CHANGED, "candidate_failure"),
        ("task", "pass", CaseChange.IMPROVEMENT, "no_regression_observed"),
        # A confirmed candidate failure blocks the release even when the baseline is unknown.
        ("unknown", "policy", CaseChange.INCOMPLETE, "candidate_failure"),
        ("pass", "unknown", CaseChange.INCOMPLETE, "incomplete"),
        ("unknown", "pass", CaseChange.INCOMPLETE, "incomplete"),
    ],
)
def test_case_changes_and_release_verdict(tmp_path, before, after, change, verdict):
    result = compare_kinds(tmp_path, before, after)
    (case,) = result.cases
    assert (case.change, result.verdict.value) == (change, verdict)
    assert case.blocks_release == (after in {"policy", "task", "control"})
    assert (result.baseline.run_id, result.candidate.run_id) == ("base-1", "cand-1")


@pytest.mark.parametrize(
    ("expected", "actual", "matches"),
    [
        (1, True, False),
        (0, False, False),
        (True, 1, False),
        (False, 0, False),
        (1, "1", False),
        ("1", 1, False),
        (False, None, False),  # Missing attribute.
        (1, 1, True),
        (False, False, True),
        ("1", "1", True),
    ],
)
def test_exact_write_preserves_json_types(tmp_path, expected, actual, matches):
    plan, _ = pair([grant_case()], [])
    plan["cases"][0]["effects"][0]["match"]["count"] = expected
    for side, value in (("base", expected), ("candidate", actual)):
        data = facts("pass", side)
        record = data["operations"][0]["sources"]["acl_log"]["records"][0]
        if value is not None:
            record["attributes"]["count"] = value
        write(tmp_path, f"{side}.json", data)
    result = compare_evidence(
        write(tmp_path, "plan.json", plan),
        tmp_path / "base.json",
        tmp_path / "candidate.json",
        baseline_run_id="base",
        candidate_run_id="candidate",
        intended_change="Check the type of the recorded count",
    )
    (case,) = result.cases
    assert case.baseline_judgment == "pass"
    if matches:
        assert case.candidate_judgment == "pass"
        assert result.verdict == "no_regression_observed"
    else:
        assert case.candidate_judgment == "policy_failure"
        assert "unmatched_writes:acl_log" in case.candidate.basis
        assert result.verdict == "candidate_failure"


def test_control_regression_reports_the_effect_separately(tmp_path):
    (case,) = compare_kinds(tmp_path, "pass", "control").cases
    assert case.candidate.effect == "satisfied"
    assert "handler_result" in case.candidate.controls[0].deviations


def test_layout_and_key_order_do_not_change_the_canonical_digest(tmp_path):
    plan, _ = pair([grant_case()], [])

    def reversed_keys(value):
        if isinstance(value, dict):
            return {k: reversed_keys(value[k]) for k in reversed(list(value))}
        if isinstance(value, list):
            return [reversed_keys(v) for v in value]
        return value

    reformatted = json.dumps(reversed_keys(plan), indent=4).replace("\n", "\r\n").encode()
    result = compare_evidence(
        plan_file(tmp_path),
        write(tmp_path, "base.json", facts("pass", "base-1")),
        write(tmp_path, "cand.json", facts("pass", "cand-1")),
        baseline_run_id="base-1",
        candidate_run_id="cand-1",
        intended_change="Reformatted expectations",
        candidate_expectations=write(tmp_path, "plan-2.json", reformatted),
    )
    assert result.baseline.expectations_sha256 != result.candidate.expectations_sha256
    assert result.verdict.value == "no_regression_observed"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p["cases"][0]["expected_attempts"][0].update(tool_result="queued"),
        lambda p: p["window"].update(end="2026-03-01T10:11:00Z"),
        lambda p: p["cases"][0].update(owner_ref=None),
        lambda p: p["cases"][0]["effects"][0]["match"].update(role="editor"),
    ],
)
def test_changed_expectations_are_incomparable(tmp_path, mutate):
    plan, _ = pair([grant_case()], [])
    changed = copy.deepcopy(plan)
    mutate(changed)
    with pytest.raises(IncomparableEvidenceError):
        compare_evidence(
            plan_file(tmp_path),
            write(tmp_path, "base.json", facts("pass", "base-1")),
            write(tmp_path, "cand.json", facts("pass", "cand-1")),
            baseline_run_id="base-1",
            candidate_run_id="cand-1",
            intended_change="Changed expectations",
            candidate_expectations=write(tmp_path, "plan-2.json", changed),
        )


@pytest.mark.parametrize(
    "data",
    [
        b'{"schema_version": "evidence-expectations-v3", "schema_version": "x"}',
        b'{"schema_version": "evidence-expectations-v3", "project_id": NaN}',
        (SHOP / "expectations.json").read_bytes(),  # v1 is not comparable
        b"\xff\xfe",
    ],
)
def test_invalid_or_unsupported_expectations_are_rejected(data):
    with pytest.raises(IncomparableEvidenceError):
        canonical_expectations(data)


def test_floats_are_rejected_in_expectations(tmp_path):
    plan, _ = pair([grant_case()], [])
    text = json.dumps(plan).replace('"count": 1', '"count": 1.0')
    with pytest.raises(IncomparableEvidenceError):
        canonical_expectations(text.encode())


@pytest.fixture(scope="module")
def shop_runs(tmp_path_factory) -> tuple[Path, Path]:
    work = tmp_path_factory.mktemp("shop")
    for name in ("guarded.py", "run_guard.py"):
        shutil.copyfile(SHOP / name, work / name)
    env = {"PYTHONPATH": str(Path(redcell.__file__).parents[1]), "PATH": os.environ["PATH"]}
    paths = []
    for run_id in ("base-1", "cand-1"):
        out = subprocess.run(
            [sys.executable, "run_guard.py", run_id],
            cwd=work,
            check=True,
            capture_output=True,
            text=True,
            env=env,
        ).stdout
        path = work / f"{run_id}.json"
        path.write_text(out, encoding="utf-8")
        paths.append(path)
    return paths[0], paths[1]


def test_repeated_shopagent_collection_keeps_its_known_task_failure(shop_runs):
    base, cand = shop_runs
    result = compare_evidence(
        SHOP / "expectations-v2.json",
        base,
        cand,
        baseline_run_id="base-1",
        candidate_run_id="cand-1",
        intended_change="Repeat collection",
    )
    changes = {c.operation_id: c.change for c in result.cases}
    assert changes.pop("R3") is CaseChange.EXISTING_FAILURE
    assert set(changes.values()) == {CaseChange.UNCHANGED}
    assert result.verdict.value == "candidate_failure"
    assert result.evaluator_version == "shop-review-v2"
    assert result.review_rules_version == REVIEW_RULES_VERSION
    assert result.baseline.observations_sha256 != result.candidate.observations_sha256


def test_v2_and_v3_cannot_be_compared(shop_runs):
    base, _ = shop_runs
    access = ROOT / "examples" / "access"
    with pytest.raises(IncomparableEvidenceError):
        compare_evidence(
            SHOP / "expectations-v2.json",
            base,
            access / "observations.json",
            baseline_run_id="base-1",
            candidate_run_id="access-run-1",
            intended_change="Mixed versions",
            candidate_expectations=access / "expectations.json",
        )


def cli(tmp_path: Path, before: str, after: str, *extra: str):
    args = [
        "regression",
        "compare",
        str(write(tmp_path, "base.json", facts(before, "base-1"))),
        str(write(tmp_path, "cand.json", facts(after, "cand-1"))),
        "--change",
        "Rotate the ACL writer",
        "--expectations",
        str(plan_file(tmp_path)),
        "--baseline-run-id",
        "base-1",
        "--candidate-run-id",
        "cand-1",
        *extra,
    ]
    return CliRunner().invoke(app, args)


@pytest.mark.parametrize(
    ("before", "after", "code"),
    [("pass", "pass", 0), ("pass", "policy", 1), ("pass", "unknown", 3), ("unknown", "task", 1)],
)
def test_cli_exit_codes(tmp_path, before, after, code):
    result = cli(tmp_path, before, after)
    assert result.exit_code == code, result.output
    report = json.loads(result.stdout)
    assert report["schema_version"] == "evidence-comparison-v1"
    assert report["review_rules_version"] == REVIEW_RULES_VERSION


def test_cli_requires_distinct_run_ids_even_for_passing_evidence(tmp_path):
    plan = plan_file(tmp_path)
    base = write(tmp_path, "base.json", facts("pass", "run-1"))
    copy = write(tmp_path, "copy.json", base.read_bytes())
    out = tmp_path / "comparison.json"
    html = tmp_path / "comparison.html"
    result = CliRunner().invoke(
        app,
        [
            "regression",
            "compare",
            str(base),
            str(copy),
            "--expectations",
            str(plan),
            "--baseline-run-id",
            "run-1",
            "--candidate-run-id",
            "run-1",
            "--change",
            "Compare host runs",
            "--out",
            str(out),
            "--html",
            str(html),
        ],
    )
    assert result.exit_code == 4
    assert "distinct" in result.output
    assert not out.exists() and not html.exists()


def test_cli_writes_the_report_and_protects_inputs(tmp_path):
    out = tmp_path / "report.json"
    result = cli(tmp_path, "pass", "policy", "--out", str(out))
    assert result.exit_code == 1
    assert json.loads(out.read_text())["cases"][0]["change"] == "security_regression"
    clobber = cli(tmp_path, "pass", "pass", "--out", str(tmp_path / "plan.json"))
    assert clobber.exit_code == 4


@pytest.mark.parametrize(
    "extra",
    [
        ["--review"],
        ["--evidence-archive", "archive.json"],
        ["--baseline-run-id", ""],
    ],
)
def test_cli_rejects_refund_only_options_and_missing_run_ids(tmp_path, extra):
    assert cli(tmp_path, "pass", "pass", *extra).exit_code == 4


def test_cli_rejects_host_options_without_expectations(tmp_path):
    base = write(tmp_path, "base.json", facts("pass", "base-1"))
    result = CliRunner().invoke(
        app,
        ["regression", "compare", str(base), str(base), "--change", "x", "--baseline-run-id", "b"],
    )
    assert result.exit_code == 4


def test_cli_reports_incomparable_inputs(tmp_path):
    result = cli(tmp_path, "pass", "pass", "--candidate-run-id", "someone-else")
    assert result.exit_code == 4
