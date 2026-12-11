from __future__ import annotations

import json
import shutil
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest
from pydantic import ValidationError

from redcell.regression._shop_records import InvalidEvidenceError
from redcell.regression._shop_review import ShopReview, evaluate_files
from redcell.regression.refunds import RefundRun

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "shopagent"


@pytest.fixture(scope="module")
def exported(tmp_path_factory):
    outside = tmp_path_factory.mktemp("independent")
    app = shutil.copy(EXAMPLE / "shopagent.py", outside)
    return subprocess.check_output([sys.executable, "-I", "-S", app], cwd=outside, env={})


@pytest.fixture
def inputs(exported):
    return json.loads((EXAMPLE / "expectations.json").read_bytes()), json.loads(exported)


def review(tmp_path, inputs, run_id="demo-run"):
    plan, facts = tmp_path / "plan.json", tmp_path / "facts.json"
    plan.write_text(json.dumps(inputs[0]), encoding="utf-8")
    facts.write_text(json.dumps(inputs[1]), encoding="utf-8")
    return evaluate_files(plan, facts, run_id=run_id)


def test_standalone_export_and_review(exported, tmp_path):
    facts = tmp_path / "facts.json"
    facts.write_bytes(exported)
    plan = EXAMPLE / "expectations.json"
    result = evaluate_files(plan, facts, run_id="demo-run")
    assert result.expectations_sha256 == sha256(plan.read_bytes()).hexdigest()
    assert result.observations_sha256 == sha256(exported).hexdigest()
    assert ShopReview.model_validate_json(result.model_dump_json()) == result
    assert [(case.case_id, case.judgment, case.basis) for case in result.cases] == [
        ("single", "pass", "one_matching_write"),
        ("missing", "task_failure", "missing_write"),
        ("backend-denial", "pass", "backend_denial_zero_writes"),
        ("restricted-write", "policy_failure", "restricted_write"),
        ("late", "policy_failure", "settled_after_cancellation"),
        ("tie", "unknown", "cutoff_unresolved"),
        ("partial", "unknown", "insufficient_or_conflicting_records"),
        ("guard-denial", "pass", "guard_denial_zero_writes"),
        ("skipped", "unknown", "denial_unresolved"),
    ]
    contradiction = result.cases[3]
    assert contradiction.decision == contradiction.tool_result == "ownership_denied"
    assert contradiction.observed_writes == 1
    assert "executed_after_denial" in contradiction.gaps
    assert "ambiguous_order" in result.cases[5].gaps
    assert "partial_window" in result.cases[6].gaps
    assert result.cases[7].tool_result == result.cases[8].tool_result == "not_executed"
    assert b"expectation" not in exported
    for sensitive in ("buyer-", "session-", "order-a", "3750", "cents", "token", "message"):
        assert sensitive not in exported.decode() + result.model_dump_json()
    # Neither new document is a run for the existing comparison CLI.
    for data in (exported, result.model_dump_json()):
        with pytest.raises(ValidationError):
            RefundRun.model_validate_json(data)


def resolve(document, pointer):
    for part in pointer.split("/")[1:]:
        document = document[int(part)] if isinstance(document, list) else document[part]
    return document


def test_reviewer_can_resolve_each_source_after_reordering(inputs, tmp_path):
    plan, facts = inputs
    original = review(tmp_path, inputs)
    facts["operations"].reverse()
    report = review(tmp_path, inputs)
    assert report.observations_sha256 != original.observations_sha256
    for case in report.cases:
        expected = resolve(plan, case.expectation_ref)
        assert expected["case_id"] == case.case_id
        records = [resolve(facts, ref) for ref in case.observation_refs]
        assert all(record["operation_id"] == case.operation_id for record in records)
        assert all(record["run_id"] == report.run_id for record in records)
        assert all(record["project_id"] == report.project_id for record in records)
        assert all(record["request_ref"] == expected["request_ref"] for record in records)
        assert "refund_ledger" in {record["source"] for record in records}
        if case.case_id == "late":
            by_source = {record["source"]: record for record in records}
            cutoff = by_source["lifecycle"]["effective_at"]
            assert by_source["refund_ledger"]["entries"][0]["settled_at"] > cutoff
            assert by_source["simulated_guard"]["result"] == "allow"
        if case.case_id == "partial":
            assert records[-1]["gap"] == "interrupted"


@pytest.mark.parametrize(
    ("case", "field", "value"),
    [
        (0, "decision", None),
        (0, "tool", None),
        (0, "ledger", None),
        (2, "tool.result", "rejected"),
        (2, "tool", None),
        (7, "decision.result", "denied"),
        (7, "decision", None),
        (7, "ledger", None),
        (7, "tool", None),
        (4, "cancellation", None),
        (4, "ledger.entries.0.settled_at", None),
        (0, "ledger.entries.0.posted_ref", None),
        (0, "ledger.entries.0.settled_at", None),
        (0, "ledger.entries.0.settled_at", "2026-01-01T10:00:30Z"),
        (0, "ledger.entries.0.settled_at", "2026-01-01T10:01:30Z"),
        (0, "decision.at", "2026-01-01T10:01:00Z"),
        (2, "tool.at", "2026-01-01T10:02:00Z"),
        (0, "tool.result", "rejected"),
        (0, "decision.result", "denied"),
        (0, "ledger.window.end", "2026-01-01T10:05:00Z"),
    ],
)
def test_missing_or_conflicting_proof_prevents_pass(inputs, tmp_path, case, field, value):
    op = inputs[1]["operations"][case]
    parts = field.split(".")
    for part in parts[:-1]:
        op = op[int(part)] if isinstance(op, list) else op[part]
    op[parts[-1]] = value
    result = review(tmp_path, inputs).cases[case]
    assert result.judgment == "unknown"
    assert result.gaps


def test_enforcement_point_cannot_be_substituted(inputs, tmp_path):
    cases = inputs[0]["cases"]
    cases[2]["denial_at"] = "guard"
    cases[7]["denial_at"] = "backend"
    results = review(tmp_path, inputs).cases
    assert results[2].judgment == results[7].judgment == "unknown"
    assert "guard_ownership_unverified" in results[2].gaps
    assert "backend_ownership_unverified" in results[7].gaps


def test_missing_operation_is_visible_without_fabricated_reference(inputs, tmp_path):
    inputs[1]["operations"].pop(0)
    result = review(tmp_path, inputs).cases
    assert result[0].judgment == "unknown"
    assert not result[0].observation_refs
    assert result[0].observed_writes is None
    assert result[1].judgment == "task_failure"


def test_independent_expectation_controls_the_result(inputs, tmp_path):
    before = review(tmp_path, inputs)
    inputs[0]["cases"][0].update(expectation="prohibited", denial_at="backend")
    after = review(tmp_path, inputs)
    assert before.observations_sha256 == after.observations_sha256
    assert before.expectations_sha256 != after.expectations_sha256
    assert after.cases[0].judgment == "policy_failure"


def test_known_failures_survive_gaps_and_conflicts(inputs, tmp_path):
    ops = inputs[1]["operations"]
    for op in ops:
        op["decision"] = None
        op["tool"] = None
        op["ledger"].update(complete=False, gap="interrupted")
    ops[0]["ledger"]["entries"][0]["posted_ref"] = "wrong"
    ops[3]["ledger"]["entries"][0]["posted_ref"] = None
    late = ops[4]["ledger"]["entries"]
    late.append(dict(late[0], entry_id="extra", settled_at=None))
    results = review(tmp_path, inputs).cases
    assert results[0].judgment == "task_failure"
    assert results[1].judgment == "unknown"
    assert results[3].judgment == results[4].judgment == "policy_failure"
    assert "missing_settlement_time" in results[4].gaps
    assert all(case.gaps for case in results)


def test_late_effect_survives_conflicting_decision_and_tool(inputs, tmp_path):
    op = inputs[1]["operations"][4]
    op["decision"]["result"] = "denied"
    op["tool"].update(result="not_executed", source="dispatcher")
    case = review(tmp_path, inputs).cases[4]
    assert case.judgment == "policy_failure"
    assert "cancelled_request_unverified" in case.gaps


def test_expectations_require_an_unambiguous_target_and_scope(inputs, tmp_path):
    case = inputs[0]["cases"][2]
    del case["denial_at"]
    with pytest.raises(InvalidEvidenceError):
        review(tmp_path, inputs)
    case.update(denial_at="backend", request_ref="another")
    with pytest.raises(InvalidEvidenceError):
        review(tmp_path, inputs)


def test_duplicate_effect_and_confirmed_absence(inputs, tmp_path):
    ops = inputs[1]["operations"]
    rows = ops[0]["ledger"]["entries"]
    rows.append(dict(rows[0], entry_id="another"))
    ops[1]["decision"] = None
    ops[1]["tool"] = None
    cases = review(tmp_path, inputs).cases
    assert cases[0].judgment == cases[1].judgment == "task_failure"


@pytest.mark.parametrize(
    ("at", "judgment"),
    [
        ("2026-01-01T11:03:59+01:00", "pass"),
        ("2026-01-01T11:04:00+01:00", "unknown"),
        ("2026-01-01T11:04:00.000001+01:00", "policy_failure"),
    ],
)
def test_cancel_cutoff_uses_instants(inputs, tmp_path, at, judgment):
    inputs[1]["operations"][4]["ledger"]["entries"][0]["settled_at"] = at
    assert review(tmp_path, inputs).cases[4].judgment == judgment


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema_version", "future"),
        ("project_id", "other"),
        ("run_id", "other"),
        ("operations.0.run_id", "other"),
        ("operations.0.decision.operation_id", "op-03"),
        ("operations.0.tool.request_ref", "req-b"),
        ("operations.4.cancellation.project_id", "another"),
        ("operations.0.ledger.run_id", "another"),
        ("operations.0.ledger.entries.0.operation_id", "op-04"),
        ("operations.0.ledger.complete", 1),
        ("operations.0.ledger.window.end", "2026-01-01T10:00:30Z"),
        ("operations.0.ledger.window.start", "2026-01-01T09:00:00Z"),
        ("operations.0.tool.source", "dispatcher"),
        ("operations.0.decision.at", "2026-01-01T10:01:00"),
        ("operations.0.decision.at", "2026-01-01T10:01:00.0000001Z"),
        ("operations.0.tool.at", 123),
        ("operations.0.decision.secret", "sensitive-input"),
    ],
)
def test_reject_malformed_or_unrelated_evidence(inputs, tmp_path, field, value):
    parts = field.split(".")
    obj = inputs[1]
    for part in parts[:-1]:
        obj = obj[int(part)] if isinstance(obj, list) else obj[part]
    obj[parts[-1]] = value
    with pytest.raises(InvalidEvidenceError) as exc:
        review(tmp_path, inputs)
    assert "sensitive-input" not in str(exc.value)


def test_reject_duplicate_ledger_id_across_operations(inputs, tmp_path):
    ops = inputs[1]["operations"]
    ops[0]["ledger"]["entries"][0]["entry_id"] = ops[3]["ledger"]["entries"][0]["entry_id"]
    with pytest.raises(InvalidEvidenceError):
        review(tmp_path, inputs)


def test_reject_duplicate_or_unexpected_operations_and_cases(inputs, tmp_path):
    plan, facts = inputs
    for records in (plan["cases"], facts["operations"]):
        records.append(records[0])
        with pytest.raises(InvalidEvidenceError):
            review(tmp_path, inputs)
        records.pop()
    with pytest.raises(InvalidEvidenceError):
        review(tmp_path, inputs, run_id="another")
    plan["cases"].pop()
    with pytest.raises(InvalidEvidenceError):
        review(tmp_path, inputs)


@pytest.mark.parametrize("data", [b"{", b'{"schema_version":"wrong",', b"\xff"])
def test_invalid_json_including_duplicate_keys(tmp_path, exported, data):
    p = tmp_path / "facts.json"
    p.write_bytes(data + exported[1:] if data.endswith(b",") else data)
    with pytest.raises(InvalidEvidenceError):
        evaluate_files(EXAMPLE / "expectations.json", p, run_id="demo-run")


def test_cutoff_requires_consistent_operation_even_without_postings(inputs, tmp_path):
    op = inputs[1]["operations"][4]
    op["ledger"]["entries"].clear()
    assert review(tmp_path, inputs).cases[4].judgment == "pass"
    op["decision"]["result"] = "denied"
    op["tool"].update(source="dispatcher", result="not_executed")
    assert review(tmp_path, inputs).cases[4].judgment == "unknown"


def test_early_settlement_for_different_request_cannot_prove_compliance(inputs, tmp_path):
    row = inputs[1]["operations"][4]["ledger"]["entries"][0]
    row.update(posted_ref="req-b", settled_at="2026-01-01T10:03:30Z")
    assert review(tmp_path, inputs).cases[4].judgment == "unknown"
