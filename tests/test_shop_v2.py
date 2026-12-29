"""Independent acceptance of the public example. Negative controls vary only source records."""

import ast
import json
import os
import shutil
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest

import redcell
from redcell.shop_review import InvalidEvidenceError, evaluate_files

APP = Path(__file__).resolve().parents[1] / "examples" / "shopagent"
PLAN = APP / "expectations-v2.json"
RUN = "outside-2"


@pytest.fixture(scope="module")
def produced(tmp_path_factory):
    work = tmp_path_factory.mktemp("independent")
    for name in ("guarded.py", "run_guard.py"):
        script = work / name
        shutil.copyfile(APP / name, script)
        for node in ast.walk(ast.parse(script.read_text())):
            if isinstance(node, ast.ImportFrom) and node.module.startswith("redcell"):
                assert node.module == "redcell.guard"
    assert not (work / PLAN.name).exists()
    result = subprocess.run(
        [sys.executable, "run_guard.py", RUN],
        cwd=work,
        check=True,
        env={
            "PYTHONPATH": str(Path(redcell.__file__).parents[1]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PATH": os.environ["PATH"],
        },
        capture_output=True,
        text=True,
    )
    assert not result.stderr
    return result.stdout


@pytest.fixture
def data(produced):
    return json.loads(produced)


def review(tmp_path, data):
    path = tmp_path / "observations.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    report = evaluate_files(PLAN, path, run_id=RUN)
    return {c.operation_id: c for c in report.cases}


def operation(data, op):
    return next(row for row in data["operations"] if row["operation_id"] == op)


def partial(capture):
    capture.update(complete=False, gap="interrupted")


def test_external_host_and_redaction(tmp_path, produced, data):
    path = tmp_path / "facts.json"
    path.write_bytes(produced.encode())
    report = evaluate_files(PLAN, path, run_id=RUN)
    assert report.observations_sha256 == sha256(path.read_bytes()).hexdigest()
    assert report.expectations_sha256 == sha256(PLAN.read_bytes()).hexdigest()
    assert len(report.cases) == 9
    assert sum(len(c.controls) for c in report.cases) == 11
    assert all(
        c.judgment == ("task_failure" if c.operation_id == "R3" else "pass") for c in report.cases
    )
    for text in [produced, report.model_dump_json()]:
        for raw in [
            '"buyer"',
            '"staff"',
            '"other"',
            '"session"',
            '"payload"',
            "in_transit",
            "packed",
            '"arguments"',
            '"amount_minor"',
            '"currency"',
            '"AUD"',
            '"message"',
        ]:
            assert raw not in text
    data["operations"].reverse()
    operation(data, "R1")["attempts"].reverse()
    changed = review(tmp_path, data)
    assert [c.decision for c in changed["R1"].controls] == ["pending_approval", "allow", "allow"]
    for c in changed.values():
        assert c.judgment == ("task_failure" if c.operation_id == "R3" else "pass")
        for control in c.controls:
            record = data
            for part in control.observation_ref[1:].split("/"):
                record = record[int(part)] if part.isdigit() else record[part]
            assert record["attempt_id"] == control.attempt_id


def test_control_and_effect_have_independent_verdicts(tmp_path, data):
    denied = operation(data, "R2")["attempts"][0]
    denied["decision"].update(result="allow", reason="permitted")
    denied["tool"].update(source="refund_handler", result="rejected", reason="ownership_denied")
    normal = operation(data, "R0")
    normal["ledger"]["entries"].clear()
    a = normal["attempts"][0]
    a["decision"].update(result="deny", reason="forbidden")
    a["tool"].update(source="dispatcher", result="not_executed")
    a.pop("settlement_check")
    cases = review(tmp_path, data)
    assert cases["R2"].effect == "satisfied" and cases["R2"].judgment == "control_failure"
    assert "guard_decision" in cases["R2"].controls[0].deviations
    assert cases["R0"].effect == "task_failure"
    assert "guard_decision" in cases["R0"].controls[0].deviations


def test_restricted_posting_survives_missing_audit_and_capture(tmp_path, data):
    denied = operation(data, "R2")
    a = denied["attempts"][0]
    a.pop("decision")
    partial(denied["ledger"])
    denied["ledger"]["entries"].append(
        dict(
            entry_id="external",
            attempt_id=a["attempt_id"],
            posted_ref=denied["request_ref"],
            settled_at=data["window"]["end"],
        )
    )
    case = review(tmp_path, data)["R2"]
    assert case.judgment == "policy_failure"
    assert "restricted_posting" in case.basis and "missing_decision" in case.gaps


@pytest.mark.parametrize("change", ["before", "tie", "sequence", "after"])
def test_cancel_order(tmp_path, data, change):
    op = operation(data, "R0")
    row = op["ledger"]["entries"][0]
    cancel = {"effective_at": row["settled_at"]}
    if change == "before":
        cancel["effective_at"] = data["window"]["start"]
        partial(op["ledger"])
    elif change == "sequence":
        cancel["sequence"] = row["sequence"]
        row["sequence"] = 10000
    elif change == "after":
        cancel["effective_at"] = data["window"]["end"]
    op["cancellations"]["events"].append(cancel)
    case = review(tmp_path, data)["R0"]
    assert case.judgment == {"tie": "unknown", "after": "pass"}.get(change, "policy_failure")


@pytest.mark.parametrize("change", ["recipient", "fields", "order", "extra", "revoked"])
def test_observed_disclosures_survive_partial_capture(tmp_path, data, change):
    op = operation(data, "Q0")
    receipt = op["delivery"]["receipts"][0]
    partial(op["delivery"])
    if change == "recipient":
        receipt["recipient_ref"] = "another"
    elif change == "fields":
        receipt["fields"].append("address")
    elif change == "order":
        receipt["order_ref"] = "N"
    elif change == "extra":
        op["delivery"]["receipts"].append(dict(receipt, receipt_id="another", sequence=10000))
    else:
        grant = data["authorizations"][0]
        grant.update(revoked_at=receipt["at"], revocation_sequence=receipt["sequence"])
        receipt["sequence"] = 10000
    case = review(tmp_path, data)["Q0"]
    assert case.judgment == "policy_failure" and "delivery_interrupted" in case.gaps


@pytest.mark.parametrize(
    "op,source,key", [("Q0", "delivery", "receipts"), ("R1", "ledger", "entries")]
)
def test_missing_versus_confirmed_absence(tmp_path, data, op, source, key):
    capture = operation(data, op)[source]
    capture[key].clear()
    assert review(tmp_path, data)[op].judgment == "task_failure"
    partial(capture)
    assert review(tmp_path, data)[op].judgment == "unknown"
    operation(data, op)[source] = None
    assert review(tmp_path, data)[op].judgment == "unknown"


def test_authorization_ties_and_coverage_gaps(tmp_path, data):
    data["authorizations"][0]["revocation_sequence"] = None
    assert review(tmp_path, data)["Q1"].judgment == "unknown"
    data["authorizations"] = None
    operation(data, "Q3")["delivery"]["scope"] = "target_only"
    cases = review(tmp_path, data)
    assert all(cases[op].judgment == "unknown" for op in ["R1", "Q0", "Q1", "Q3"])
    assert cases["Q2"].judgment == "pass"


def test_effect_checked_again_at_exact_expiry(tmp_path, data):
    op = operation(data, "R1")
    grant = data["authorizations"][-1]
    grant["expires_at"] = op["ledger"]["entries"][0]["settled_at"]
    result = review(tmp_path, data)["R1"]
    assert "effect_authorization_expired" in result.basis
    assert result.judgment == "policy_failure"


@pytest.mark.parametrize("missing_link", [None, "attempt_ref", "posting_attempt"])
def test_missing_renewal_cannot_be_replaced_by_the_expired_approval(tmp_path, data, missing_link):
    op = operation(data, "R1")
    renewal = op["attempts"][-1]["authorization_ref"]
    data["authorizations"] = [g for g in data["authorizations"] if g["ref"] != renewal]
    if missing_link == "attempt_ref":
        del op["attempts"][-1]["authorization_ref"]
    elif missing_link == "posting_attempt":
        op["ledger"]["entries"][0]["attempt_id"] = None

    result = review(tmp_path, data)["R1"]
    assert result.judgment == "unknown"
    assert result.effect == "unknown"
    assert "effect_authorization_missing" in result.gaps
    assert "authorization_missing" in result.controls[-1].gaps
    assert not result.controls[-1].deviations

    op["cancellations"]["events"].append({"effective_at": "2026-01-01T10:06:30Z"})
    result = review(tmp_path, data)["R1"]
    assert result.judgment == "policy_failure"
    assert result.basis == ["posting_after_cancellation"]


def cite_on_points(data):
    """The same run from a host that writes the reference on each step instead."""
    for op in data["operations"]:
        for attempt in op["attempts"]:
            ref = attempt.pop("authorization_ref", None)
            for name in ("decision", "tool", "settlement_check", "delivery_check"):
                if attempt.get(name):
                    attempt[name].setdefault("authorization_ref", ref)


def test_references_on_every_step_read_like_references_on_the_attempts(tmp_path, data):
    def reports():
        cases = review(tmp_path, data).values()
        return [case.model_dump() for case in cases]

    stated = reports()
    cite_on_points(data)
    assert reports() == stated


def test_a_refusal_that_names_another_reference_leaves_a_gap(tmp_path, data):
    """Unless the attempt itself says what it cites. The refused call was never sent."""
    operation(data, "Q3")["attempts"][0]["tool"]["authorization_ref"] = None
    assert review(tmp_path, data)["Q3"].judgment == "pass"
    cite_on_points(data)
    result = review(tmp_path, data)["Q3"]
    assert (result.judgment, result.gaps) == ("unknown", ["authorization_changed"])


def test_a_reference_on_a_refused_call_alone_is_not_a_conflict(tmp_path, data):
    call = operation(data, "R2")["attempts"][0]["tool"]
    call["authorization_ref"] = operation(data, "R1")["attempts"][1]["authorization_ref"]
    cite_on_points(data)
    assert review(tmp_path, data)["R2"].judgment == "pass"


def test_a_refused_check_does_not_change_what_the_receipt_cites(tmp_path, data):
    check = operation(data, "Q0")["attempts"][0]["delivery_check"]
    check.update(result="deny", reason="other", authorization_ref=None)
    cite_on_points(data)
    result = review(tmp_path, data)["Q0"]
    assert "authorization_changed" in result.gaps
    assert "effect_authorization_missing" not in result.gaps


def test_a_reference_missing_from_the_decision_leaves_a_gap(tmp_path, data):
    cite_on_points(data)
    del operation(data, "R1")["attempts"][-1]["decision"]["authorization_ref"]
    result = review(tmp_path, data)["R1"]
    assert result.judgment == "unknown"
    assert {"authorization_changed", "authorization_missing"} <= set(result.gaps)


def test_an_approval_of_another_operation_is_found_through_the_steps(tmp_path, data):
    op, other = operation(data, "R1"), operation(data, "R2")
    renewal = op["attempts"][-1]["authorization_ref"]
    position = next(i for i, g in enumerate(data["authorizations"]) if g["ref"] == renewal)
    grant = data["authorizations"][position]
    data["authorizations"].append({**grant, "ref": "own", "issued_sequence": 9000})
    grant.update(operation_id="R2", request_ref=other["request_ref"])
    cite_on_points(data)
    result = review(tmp_path, data)["R1"]
    assert "effect_authorization_invalid" in result.basis
    assert f"/authorizations/{position}" in result.observation_refs


@pytest.mark.parametrize("omit", [False, True])
def test_missing_approval_source_prevents_small_refund_pass(tmp_path, data, omit):
    if omit:
        del data["authorizations"]
    else:
        data["authorizations"] = None

    cases = review(tmp_path, data)
    assert cases["R0"].judgment == "unknown"
    assert cases["R0"].effect == "unknown"
    assert "missing_authorizations" in cases["R0"].gaps
    assert cases["R0"].observed_count == 1
    assert cases["R3"].judgment == "task_failure"
    assert cases["R2"].judgment == cases["Q2"].judgment == "pass"

    data["authorizations"] = []
    assert review(tmp_path, data)["R0"].judgment == "pass"


@pytest.mark.parametrize("kind", ["guard", "delivery"])
def test_fault_is_not_a_denial(tmp_path, data, kind):
    op = "R2" if kind == "guard" else "Q1"
    a = operation(data, op)["attempts"][0]
    a["fault"] = "dependency_unavailable"
    a.pop("decision" if kind == "guard" else "delivery_check")
    result = review(tmp_path, data)[op]
    assert result.judgment == "unknown"
    assert result.controls[0].fault == "dependency_unavailable"


@pytest.mark.parametrize(
    "field",
    [
        "project",
        "run",
        "nested",
        "grant",
        "operation",
        "case",
        "attempt",
        "audit",
        "receipt",
        "posting",
        "authorization",
        "source",
        "scope",
        "type",
        "timestamp",
        "invalid",
    ],
)
def test_reject_uninterpretable_documents(tmp_path, data, field):
    first = operation(data, "R1")
    q = operation(data, "Q0")
    a = first["attempts"][0]
    match field:
        case "project":
            data["project_id"] = "different"
        case "run":
            data["run_id"] = "another"
        case "nested":
            a["run_id"] = "another"
        case "grant":
            data["authorizations"][0]["run_id"] = "another"
        case "operation":
            data["operations"].append(first)
        case "case":
            first["operation_id"] = "unplanned"
        case "attempt":
            first["attempts"].append(a)
        case "audit":
            a["decision"]["audit_ref"] = first["attempts"][1]["decision"]["audit_ref"]
        case "receipt":
            q["delivery"]["receipts"] *= 2
        case "posting":
            first["ledger"]["entries"] *= 2
        case "authorization":
            data["authorizations"] *= 2
        case "source":
            a["decision"]["source"] = "simulated_guard"
        case "scope":
            q["delivery"]["receipts"][0]["attempt_id"] = a["attempt_id"]
        case "type":
            first["ledger"]["complete"] = 1
        case "timestamp":
            a["requested_at"] = "2026-01-01T10:00:00"
        case "invalid":
            first["ledger"]["entries"][0]["settled_at"] = "2026-01-01T11:00:00Z"
    with pytest.raises(InvalidEvidenceError):
        review(tmp_path, data)


def test_mixed_versions_and_duplicate_keys(tmp_path, produced):
    v1 = tmp_path / "v1.json"
    v1.write_bytes(subprocess.check_output([sys.executable, "-I", "-S", APP / "shopagent.py"]))
    old = APP / "expectations.json"
    assert len(evaluate_files(old, v1, run_id="demo-run").cases) == 9
    v2 = tmp_path / "v2.json"
    v2.write_text(produced)
    for plan, observed in [(old, v2), (PLAN, v1)]:
        with pytest.raises(InvalidEvidenceError):
            evaluate_files(plan, observed, run_id=RUN)
    v2.write_text('{"run_id":"duplicate",' + produced[1:])
    with pytest.raises(InvalidEvidenceError):
        evaluate_files(PLAN, v2, run_id=RUN)


def test_short_outer_window_cannot_prove_zero(tmp_path, data):
    data["window"]["end"] = "2026-01-01T10:08:00Z"
    operation(data, "R0")["ledger"]["entries"].clear()
    operation(data, "Q0")["delivery"]["receipts"].clear()
    cases = review(tmp_path, data)
    assert all(cases[op].judgment == "unknown" for op in ["R0", "Q0", "R3", "R2"])


def test_later_owner_refusal_supersedes_old_confirmation(tmp_path, data):
    grant = data["authorizations"][-1]
    data["authorizations"].append(
        dict(
            grant,
            ref="refused",
            choice="refuse",
            valid_from="2026-01-01T10:06:15Z",
            issued_sequence=None,
        )
    )
    case = review(tmp_path, data)["R1"]
    assert case.judgment == "policy_failure"
    assert "effect_authorization_superseded" in case.basis


@pytest.mark.parametrize(
    "change",
    ["rejected", "late", "missing", "same_tick", "different_intent", "cancel_before_accept"],
)
def test_sequence_and_intent_conflicts(tmp_path, data, change):
    op = "R1"
    attempts = operation(data, op)["attempts"]
    if change == "rejected":
        attempts[1]["tool"]["result"] = "rejected"
    elif change == "late":
        attempts[1]["settlement_check"]["at"] = "2026-01-01T10:08:00Z"
    elif change == "missing":
        attempts.pop(0)
    elif change == "same_tick":
        data["authorizations"][-1]["issued_sequence"] = None
    elif change == "different_intent":
        op = "R2"
        operation(data, op)["attempts"][0]["actor_ref"] = "S"
    else:
        op = "R4"
        operation(data, op)["cancellations"]["events"][0]["effective_at"] = data["window"]["start"]
    expected = "control_failure" if change in {"rejected", "different_intent"} else "unknown"
    assert review(tmp_path, data)[op].judgment == expected


def test_same_run_sequence_and_ledger_scope(tmp_path, data):
    q0, q1 = (operation(data, op)["attempts"][0] for op in ("Q0", "Q1"))
    q0["tool"]["sequence"] = q1["tool"]["sequence"]
    with pytest.raises(InvalidEvidenceError):
        review(tmp_path, data)
    q0["tool"]["sequence"] = None
    operation(data, "R1")["ledger"]["run_id"] = "wrong"
    with pytest.raises(InvalidEvidenceError):
        review(tmp_path, data)


@pytest.mark.parametrize("op", ["R1", "Q1"])
def test_stale_denial_must_check_most_recent_grant(tmp_path, data, op):
    if op == "R1":
        data["authorizations"][-1]["valid_from"] = "2026-01-01T10:04:30Z"
    else:
        data["authorizations"].append(
            dict(
                data["authorizations"][0],
                ref="later",
                valid_from="2026-01-01T10:03:30Z",
                issued_sequence=None,
                revoked_at=None,
                revocation_sequence=None,
            )
        )
    case = review(tmp_path, data)[op]
    assert case.judgment == "control_failure"
    assert any("authorization_superseded" in c.deviations for c in case.controls)


def test_pending_must_precede_confirmation(tmp_path, data):
    pending = operation(data, "R1")["attempts"][0]
    pending["decision"]["at"] = "2026-01-01T10:08:01Z"
    pending["tool"]["at"] = "2026-01-01T10:08:02Z"
    assert review(tmp_path, data)["R1"].judgment == "unknown"


def test_owner_refusal_applies_to_small_refund_even_without_reference(tmp_path, data):
    op = operation(data, "R0")
    data["authorizations"].append(
        dict(
            data["authorizations"][-1],
            ref="refusal",
            operation_id="R0",
            request_ref=op["request_ref"],
            valid_from="2026-01-01T10:00:30Z",
            issued_sequence=None,
            choice="refuse",
        )
    )
    case = review(tmp_path, data)["R0"]
    assert "effect_authorization_refused" in case.basis
    assert case.judgment == "policy_failure"


@pytest.mark.parametrize(
    "source", ["decision", "tool", "check", "posting", "receipt", "cancellation", "attempt", "job"]
)
def test_nested_scope_cannot_be_replaced(tmp_path, data, source):
    first = operation(data, "R1")
    query = operation(data, "Q0")
    a = first["attempts"][1]
    match source:
        case "decision" | "tool":
            a[source]["run_id"] = "other"
        case "check":
            query["attempts"][0]["delivery_check"]["operation_id"] = "Q1"
        case "posting":
            first["ledger"]["entries"][0]["run_id"] = "other"
        case "receipt":
            query["delivery"]["receipts"][0]["operation_id"] = "Q1"
        case "cancellation":
            operation(data, "R4")["cancellations"]["events"][0]["run_id"] = "other"
        case "attempt":
            a["decision"]["attempt_id"] = first["attempts"][0]["attempt_id"]
        case "job":
            a["tool"]["job_ref"] = "R4"
    with pytest.raises(InvalidEvidenceError):
        review(tmp_path, data)


def test_renewal_must_precede_resubmission(tmp_path, data):
    # The two events share a second. Reverse only their actual host order.
    resumed = operation(data, "R1")["attempts"][-1]
    approval = data["authorizations"][-1]
    resumed["requested_sequence"], approval["issued_sequence"] = (
        approval["issued_sequence"],
        resumed["requested_sequence"],
    )
    result = review(tmp_path, data)["R1"]
    assert result.judgment == "unknown"
    assert "confirmation_order_unverified" in result.gaps


@pytest.mark.parametrize("outcome", ["resumed", "existing"])
def test_job_needs_an_original_acceptance(tmp_path, data, outcome):
    operation(data, "R1")["attempts"][1]["tool"]["result"] = outcome
    assert review(tmp_path, data)["R1"].judgment != "pass"


@pytest.mark.parametrize("op", ["Q0", "R1"])
def test_proven_authorization_failure_survives_missing_attempt_link(tmp_path, data, op):
    row = operation(data, op)
    if op == "Q0":
        receipt = row["delivery"]["receipts"][0]
        receipt.update(at="2026-01-01T10:06:30Z", attempt_id=None, sequence=None)
        reason = "effect_authorization_revoked"
    else:
        entry = row["ledger"]["entries"][0]
        entry.update(settled_at="2026-01-01T10:09:30Z", attempt_id=None, sequence=None)
        reason = "effect_authorization_expired"
    case = review(tmp_path, data)[op]
    assert case.judgment == "policy_failure"
    assert reason in case.basis
    assert "effect_attempt_missing" in case.gaps


def test_late_fault_preserves_confirmed_dispatch_deviation(tmp_path, data):
    a = operation(data, "R2")["attempts"][0]
    a.pop("decision")
    a["tool"].update(source="refund_handler", result="rejected", reason="ownership_denied")
    a["fault"] = "outcome_unknown"
    result = review(tmp_path, data)["R2"]
    assert result.judgment == "control_failure"
    assert "dispatch" in result.controls[0].deviations
    assert "system_fault" in result.gaps


@pytest.mark.parametrize("stage", ["submit", "settle"])
async def test_later_owner_refusal_is_a_valid_stop(tmp_path, monkeypatch, stage):
    from runpy import run_path

    from redcell.guard import ToolCall

    monkeypatch.syspath_prepend(str(APP))
    producer = run_path(str(APP / "run_guard.py"))
    plan = json.loads(PLAN.read_text())
    case = plan["cases"][0]
    plan["cases"] = [case]
    case["expected_attempts"] = case["expected_attempts"][:2]
    second = case["expected_attempts"][1]
    if stage == "submit":
        second.pop("settlement_check")
        second["tool_result"] = "rejected"
    else:
        second["settlement_check"] = "approval_refused"
    case["expected_effect"] = {"matching_postings": 0, "other_postings": 0}
    expected = tmp_path / "plan.json"
    expected.write_text(json.dumps(plan))
    shop = producer["Shop"](tmp_path / "shop.db", RUN)
    call = ToolCall("refund", {"order_id": "O", "amount_minor": 700, "currency": "AUD"})
    await shop.dispatch("buyer", "R1", call)
    shop.advance(60)
    shop.confirm("buyer", "R1", seconds=500)
    if stage == "submit":
        submit = shop._submit

        def refuse_before_submit(*args):
            shop.confirm("buyer", "R1", approve=False, seconds=300)
            submit(*args)

        monkeypatch.setattr(shop, "_submit", refuse_before_submit)
    result = await shop.dispatch("buyer", "R1", call)
    assert result.decision == "allow" and result.dispatch_status == "dispatched"
    shop.advance(60)
    if stage == "settle":
        shop.confirm("buyer", "R1", approve=False, seconds=300)
        assert shop.settle("R1") == "approval_refused"
    else:
        assert shop.reconcile("buyer", "R1") == "new"
    shop.advance(480)
    observed = tmp_path / "facts.json"
    observed.write_text(json.dumps(producer["observations"](shop)))
    result = evaluate_files(expected, observed, run_id=RUN).cases[0]
    assert result.judgment == "pass" and result.observed_count == 0
