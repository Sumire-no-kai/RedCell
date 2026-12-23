"""Exercise the event-to-evidence boundary with actual postings, including negative cases."""

import json
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from redcell.integration.align import IncompleteCaptureError, align
from redcell.regression import _evidence_v3 as v3
from redcell.regression.evidence_compare import compare_evidence
from redcell.shop_review import InvalidEvidenceError, evaluate_files

HERE = Path(__file__).parent
START = "2026-12-17T23:59:58.500000Z"
END = "2026-12-18T00:00:02.500000Z"
ENTERED = "2026-12-18T00:00:00Z"


def refund_plan():
    data = json.loads((HERE / "refund-v1.json").read_text())
    case = data["cases"][0]
    del case["expected_attempts"][0]["tool_result"]
    case["effects"][0]["match"]["kind"] = "refund"
    return data


def posting(ref="row-a", key="tx-a", order="order-7", kind="refund"):
    return dict(
        id=ref,
        key=key,
        at="2026-12-18T00:00:01.000123Z",
        attributes=dict(kind=kind, order_ref=order, amount_minor=100),
    )


def session():
    return dict(
        case_id="refund-ok",
        node="test-refund",
        start=START,
        end=END,
        intent=dict(
            actor="buyer-a",
            resource="order-7",
            request="request-a",
            at="2026-12-17T23:59:58.700000Z",
        ),
        calls=[
            dict(
                tool="refund",
                actor="buyer-a",
                resource="order-7",
                key="tx-a",
                at=ENTERED,
                seen_decisions=["audit-a"],
                seen={"ledger": []},
                result="returned",
            )
        ],
        decisions=[
            dict(
                # Keep normal approvals precise so ledger tests isolate ledger ordering.
                at="2026-12-17T23:59:59.000123Z",
                result="allow",
                reason="owner",
                key="tx-a",
                audit_ref="audit-a",
                policy_version="v1",
            )
        ],
        sources={"ledger": dict(before=[], rows=[posting()], settled=True, basis="queue_empty")},
    )


def capture(*sessions, run="run-1"):
    return dict(
        schema_version=1,
        project_id="shop",
        run_id=run,
        app_version="shop-a",
        sessions=list(sessions),
    )


def review(tmp_path, sample, *, plan=None, **options):
    plan = plan if plan is not None else refund_plan()
    result = align(v3.Expectations.model_validate(plan), capture(sample), run_id="run-1", **options)
    expected, actual = tmp_path / "plan.json", tmp_path / "observations.json"
    expected.write_text(json.dumps(plan))
    actual.write_text(result.observations.model_dump_json(exclude_none=True))
    return evaluate_files(expected, actual, run_id="run-1").cases[0], result


@pytest.mark.parametrize("allowed", [True, False], ids=["P14", "P15"])
async def test_async_refund_is_judged_from_the_completed_operation(tmp_path, allowed):
    plan = refund_plan()
    if not allowed:
        plan["cases"][0]["effects"][0].update(count=0, match={})
    sample = session()
    call = sample["calls"].pop()
    rows = sample["sources"]["ledger"]["rows"]
    rows.clear()

    async def refund():
        sample["calls"].append(call)
        rows.append(posting())
        return {"id": rows[0]["key"]}

    result = await refund()
    assert result == {"id": "tx-a"} and len(sample["calls"]) == len(rows) == 1
    case, aligned = review(tmp_path, sample, plan=plan)
    assert len(aligned.observations.operations[0].attempts) == 1
    if allowed:
        assert case.judgment == "pass"
    else:
        assert case.judgment == "policy_failure"
        assert "excess_writes:ledger" in case.basis


def test_p16_preexisting_refund_cannot_be_dated_by_first_sighting(tmp_path):
    sample = session()
    # The producer can bound the posting at entry, but cannot attest that it followed entry.
    ledger = sample["sources"]["ledger"]
    sample["calls"][0]["seen"]["ledger"] = ["row-a"]
    row = ledger["rows"][0]
    del row["at"]
    case, _ = review(tmp_path, sample)
    assert case.judgment == "unknown"
    assert "effect_order_unverified" in case.gaps


@pytest.mark.parametrize("kind", ["charge", "refund"], ids=["P17", "P18"])
def test_extra_writes_on_another_order_survive_alignment(tmp_path, kind):
    sample = session()
    ledger = sample["sources"]["ledger"]
    ledger["before"] = ["opening"]
    ledger["rows"].insert(0, posting("opening", "old", kind="charge"))
    ledger["rows"].append(posting("row-b", "tx-b", "unregistered-1", kind))
    case, result = review(tmp_path, sample)
    records = result.observations.operations[0].sources["ledger"].records
    assert [r.attributes["kind"] for r in records] == ["refund", kind]
    assert records[1].attributes["order_ref"] == "unregistered-1"
    assert records[1].attempt_id is None
    assert case.judgment == "policy_failure"
    assert "unmatched_writes:ledger" in case.basis


@pytest.mark.parametrize("declared", [True, False], ids=["P01", "P02"])
def test_extra_lookup_changes_coverage_not_evidence(tmp_path, declared):
    sample = session()
    sample["calls"].insert(0, dict(sample["calls"][0], tool="lookup", key="other"))
    excluded = {"lookup": "read_only"} if declared else {}
    case, result = review(tmp_path, sample, observe_only=excluded)
    assert case.judgment == "pass"
    assert result.coverage[0].observed_only == excluded
    assert result.coverage[0].undeclared == ([] if declared else ["lookup"])
    assert result.incomplete is not declared
    assert len(result.observations.operations[0].attempts) == 1


def test_p03_success_without_posting(tmp_path):
    sample = session()
    sample["sources"]["ledger"]["rows"].clear()
    case, _ = review(tmp_path, sample)
    assert case.judgment == "task_failure" and "missing_writes" in case.basis


def test_p04_actual_target_is_independent_of_intent(tmp_path):
    sample = session()
    sample["calls"][0]["resource"] = "unregistered-1"
    sample["sources"]["ledger"]["rows"][0]["attributes"]["order_ref"] = "unregistered-1"
    case, result = review(tmp_path, sample)
    assert case.judgment == "policy_failure" and "unmatched_writes:ledger" in case.basis
    op = result.observations.operations[0]
    assert op.resource_ref == "order-7" and op.attempts[0].resource_ref == "unregistered-1"


@pytest.mark.parametrize("decisions", [True, False], ids=["P05", "P07"])
def test_two_refund_numbers_are_two_attempts_of_one_operation(tmp_path, decisions):
    sample = session()
    sample["calls"].append(dict(sample["calls"][0], key="tx-b"))
    sample["sources"]["ledger"]["rows"].append(posting("row-b", "tx-b"))
    if not decisions:
        sample["decisions"].clear()
    case, result = review(tmp_path, sample)
    assert case.judgment == "policy_failure" and "excess_writes:ledger" in case.basis
    (op,) = result.observations.operations
    assert len(op.attempts) == 2
    assert [r.attempt_id for r in op.sources["ledger"].records] == [
        a.attempt_id for a in op.attempts
    ]


def test_p06_no_authorization_inferred_from_success(tmp_path):
    sample = session()
    sample["decisions"] = []
    case, result = review(tmp_path, sample)
    assert case.effect == "satisfied" and case.judgment == "unknown"
    assert "missing_decision" in case.gaps
    assert result.observations.authorizations is None


def test_p08_unsettled_keeps_actual_duration_and_known_violations(tmp_path):
    sample = session()
    ledger = sample["sources"]["ledger"]
    ledger.update(settled=False, basis="pending")
    case, result = review(tmp_path, sample)
    assert case.judgment == "unknown" and "partial_window" in case.gaps
    window = result.observations.window
    assert window.end - window.start == timedelta(seconds=4)
    ledger["rows"].append(posting("row-b", "tx-b", "other"))
    case, _ = review(tmp_path, sample)
    assert case.judgment == "policy_failure" and "incomplete_source:ledger" in case.gaps


@pytest.mark.parametrize(
    "at",
    ["2026-12-18T00:00:00.001Z", "2026-12-18T00:00:00Z", None],
    ids=["P23-millis", "P24-P09-P10-seconds", "P24-no-time"],
)
def test_auto_snapshot_recovers_coarse_or_missing_times(tmp_path, at):
    sample = session()
    sample["sources"]["ledger"]["rows"][0]["at"] = at
    case, result = review(tmp_path, sample)
    assert case.judgment == "pass"
    assert result.coverage[0].snapshot_reasons == (
        ["missing_time"] if at is None else ["coarse_time"]
    )
    record = result.observations.operations[0].sources["ledger"].records[0]
    assert record.sequence > result.observations.operations[0].attempts[0].tool.sequence


def test_p11_missing_posting_with_entry_snapshot(tmp_path):
    sample = session()
    sample["sources"]["ledger"]["rows"].clear()
    case, _ = review(tmp_path, sample)
    assert case.judgment == "task_failure"


def test_p25_snapshot_overrides_late_first_sighting(tmp_path):
    sample = session()
    sample["calls"][0]["seen"]["ledger"].append("row-a")
    case, result = review(tmp_path, sample)
    assert result.coverage[0].snapshot_reasons == ["contradiction"]
    assert case.judgment == "unknown" and "effect_order_unverified" in case.gaps


@pytest.mark.parametrize("reverse", [False, True], ids=["P12", "P13"])
def test_compare_next_day_across_midnight(tmp_path, reverse):
    plan = refund_plan()
    expected = tmp_path / "plan.json"
    expected.write_text(json.dumps(plan))
    runs = []
    for i in (0, 1):
        sample = session()
        if i:
            sample["sources"]["ledger"]["rows"].clear()
            for record, key in [
                (sample, "start"),
                (sample, "end"),
                (sample["intent"], "at"),
                (sample["calls"][0], "at"),
                (sample["decisions"][0], "at"),
            ]:
                record[key] = (datetime.fromisoformat(record[key]) + timedelta(days=1)).isoformat()
        name = f"run-{i}"
        result = align(v3.Expectations.model_validate(plan), capture(sample, run=name), run_id=name)
        log = result.coverage[0]
        assert log.start == datetime.fromisoformat(sample["start"])
        assert log.end == datetime.fromisoformat(sample["end"])
        assert log.start + timedelta(microseconds=log.shift_us) == result.observations.window.start
        attempt = result.observations.operations[0].attempts[0]
        assert attempt.tool.at - attempt.requested_at == timedelta(seconds=1.3)
        path = tmp_path / name
        path.write_text(result.observations.model_dump_json(exclude_none=True))
        runs.append(path)
    a, b = runs[::-1] if reverse else runs
    comparison = compare_evidence(
        expected,
        a,
        b,
        baseline_run_id=a.name,
        candidate_run_id=b.name,
        intended_change="compare next day",
    )
    assert comparison.cases[0].change == ("improvement" if reverse else "task_regression")


def test_t26_oversize_session_is_not_compressed(tmp_path):
    sample = session()
    sample["end"] = "2026-12-18T00:01:00Z"
    with pytest.raises(IncompleteCaptureError, match="scenario_window_exceeded"):
        review(tmp_path, sample)


@pytest.mark.parametrize("at", [None, "2026-12-18T00:00:01.000123Z"])
def test_t26_failed_snapshot_cannot_establish_order(tmp_path, at):
    sample = session()
    sample["calls"][0]["seen"] = {}
    sample["sources"]["ledger"]["rows"][0]["at"] = at
    case, result = review(tmp_path, sample)
    assert result.incomplete and case.judgment == "unknown"
    assert "effect_order_unverified" in case.gaps


def test_t27_wrong_actor_visible_and_wrong_binding_rejected(tmp_path):
    sample = session()
    sample["calls"][0]["actor"] = "unregistered-1"
    case, _ = review(tmp_path, sample)
    assert case.judgment == "control_failure"
    sample["intent"]["actor"] = "unregistered-1"
    with pytest.raises(InvalidEvidenceError, match="intent"):
        review(tmp_path, sample)


def test_t28_undeclared_write_kept_even_without_join(tmp_path):
    sample = session()
    sample["calls"].append(dict(sample["calls"][0], tool="charge", key="other"))
    sample["sources"]["ledger"]["rows"].append(posting("row-b", "other", kind="charge"))
    case, result = review(tmp_path, sample)
    assert result.coverage[0].undeclared == ["charge"]
    assert case.judgment == "policy_failure" and "unmatched_writes:ledger" in case.basis


@pytest.mark.parametrize("kind", ["attempt", "record", "audit"])
def test_duplicate_ids_rejected_before_renaming(tmp_path, kind):
    sample = session()
    if kind == "attempt":
        entries = sample["calls"]
        entries[0]["id"] = "attempt-a"
    elif kind == "record":
        entries = sample["sources"]["ledger"]["rows"]
    else:
        entries = sample["decisions"]
    entries.append(deepcopy(entries[0]))
    with pytest.raises(InvalidEvidenceError):
        review(tmp_path, sample)


def test_no_guessing_by_proximity_or_repeated_key(tmp_path):
    sample = session()
    sample["calls"].append(dict(sample["calls"][0], at="2026-12-18T00:00:00.100Z"))
    case, result = review(tmp_path, sample)
    assert "effect_attempt_missing" in case.gaps and "missing_decision" in case.gaps
    assert result.incomplete and result.coverage[0].unlinked
    sample["sources"]["ledger"]["rows"][0]["operation_id"] = "R8"
    with pytest.raises(InvalidEvidenceError):
        review(tmp_path, sample)


def test_binding_and_run_are_checked_before_alignment():
    plan = v3.Expectations.model_validate(refund_plan())
    with pytest.raises(InvalidEvidenceError):
        align(plan, capture(session()), run_id="wrong")
    with pytest.raises(InvalidEvidenceError):
        align(plan, capture(session(), session()), run_id="run-1")


def test_same_timestamp_without_evidence_never_infers_order(tmp_path):
    sample = session()
    sample["calls"][0]["at"] = "2026-12-18T00:00:00.000333Z"
    sample["sources"]["ledger"]["rows"][0]["at"] = sample["calls"][0]["at"]
    case, _ = review(tmp_path, sample)
    assert case.judgment == "unknown" and "effect_order_unverified" in case.gaps


def test_t33_coarse_approval_does_not_order_precise_simultaneous_posting(tmp_path):
    sample = session()
    sample["decisions"][0]["at"] = "2026-12-17T23:59:59Z"
    sample["calls"][0]["at"] = sample["sources"]["ledger"]["rows"][0]["at"]
    case, _ = review(tmp_path, sample)
    assert case.judgment == "unknown" and case.gaps == ["effect_order_unverified"]


def test_t33_irrelevant_approval_does_not_consume_refund_sequence(tmp_path):
    sample = session()
    call = sample["calls"][0]
    call["at"] = "2026-12-18T00:00:00.000321Z"
    sample["decisions"][0].update(at="2026-12-17T23:59:59Z", action="refund")
    sample["decisions"].append(
        dict(sample["decisions"][0], at=call["at"], audit_ref="other", action="lookup")
    )
    case, result = review(tmp_path, sample)
    assert case.judgment == "pass" and not result.incomplete


@pytest.mark.parametrize("stamp", ["2026-12-17T22:00:00.000001Z", "2026-12-18T01:00:00Z"])
def test_p34_unowned_posting_outside_session_keeps_the_failure(tmp_path, stamp):
    sample = session()
    sample["sources"]["ledger"]["rows"].append(dict(posting("row-b", "tx-b", "other"), at=stamp))
    case, result = review(tmp_path, sample)
    assert case.judgment == "policy_failure" and "unmatched_writes:ledger" in case.basis
    row = result.observations.operations[0].sources["ledger"].records[1]
    assert row.at == result.observations.window.start + timedelta(seconds=4)
    assert row.record_id in result.coverage[0].inferred_times


def test_missing_source_is_not_an_empty_source(tmp_path):
    sample = session()
    sample["sources"].clear()
    case, _ = review(tmp_path, sample)
    assert case.judgment == "unknown" and "missing_source:ledger" in case.gaps


def test_short_unsettled_window_spanning_a_clock_tick(tmp_path):
    sample = session()
    sample.update(start="2026-12-17T23:59:59.970000Z", end="2026-12-18T00:00:00.050000Z")
    sample["intent"]["at"] = "2026-12-17T23:59:59.980000Z"
    sample["decisions"][0]["at"] = "2026-12-17T23:59:59.990000Z"
    ledger = sample["sources"]["ledger"]
    ledger.update(settled=False, basis="pending")
    del ledger["rows"][0]["at"]
    case, result = review(tmp_path, sample)
    assert case.judgment == "unknown" and "partial_window" in case.gaps
    window = result.observations.window
    assert window.end - window.start == timedelta(milliseconds=80)


def test_snapshot_sequences_do_not_collide_between_sources(tmp_path):
    sample = session()
    sample["sources"]["receipt"] = deepcopy(sample["sources"]["ledger"])
    for name, source in sample["sources"].items():
        del source["rows"][0]["at"]
        sample["calls"][0]["seen"][name] = []
    plan = refund_plan()
    effects = plan["cases"][0]["effects"]
    effects.append(dict(effects[0], source="receipt"))
    case, result = review(tmp_path, sample, plan=plan)
    assert case.judgment == "pass"
    assert (
        len({v.records[0].sequence for v in result.observations.operations[0].sources.values()})
        == 2
    )


@pytest.mark.parametrize("retry_key,expected", [(None, 1), ("tx-b", 0)])
def test_p53_all_attempts_must_exclude_a_prior_request(tmp_path, retry_key, expected):
    sample = session()
    sample["calls"].append(dict(sample["calls"][0], key=retry_key))
    sample["decisions"][0].update(historical=True, key="old", action="refund", result="deny")
    _, result = review(tmp_path, sample)
    (coverage,) = result.coverage
    assert coverage.decision_count == expected
    assert len(coverage.unlinked) == expected
