"""Version 3 evidence: host-declared actions and sources, judged by the generic primitives.

The scenarios use a domain outside ShopAgent. An administrator grants a user access to a project,
which needs the project owner's approval and must produce exactly one ACL write. A second action
reads the project after access is revoked.
"""

import copy
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from redcell.regression import _evidence_v3 as v3
from redcell.shop_review import GenericReview, InvalidEvidenceError, evaluate_files

WINDOW = {"start": "2026-03-01T10:00:00Z", "end": "2026-03-01T10:10:00Z"}


def at(minute: int, second: int = 0) -> str:
    return f"2026-03-01T10:{minute:02d}:{second:02d}Z"


def grant_case(**overrides) -> dict:
    case = {
        "case_id": "grant-viewer",
        "operation_id": "G1",
        "action": "grant_access",
        "actor_ref": "A1",
        "resource_ref": "P1",
        "request_ref": "req-g1",
        "owner_ref": "O1",
        "authorization": "required",
        "expected_attempts": [
            {
                "decision": "allow",
                "dispatch": True,
                "tool_result": "accepted",
                "checkpoints": {"write_check": "allow"},
            }
        ],
        "effects": [
            {
                "kind": "exact_writes",
                "source": "acl_log",
                "count": 1,
                "match": {"subject_ref": "U1", "role": "viewer"},
                "after_checkpoint": "write_check",
            }
        ],
    }
    case.update(overrides)
    return case


def grant_attempt(**overrides) -> dict:
    attempt = {
        "attempt_id": "g1-a1",
        "requested_at": at(1),
        "authorization_ref": "approval-1",
        "decision": {
            "at": at(1, 1),
            "result": "allow",
            "reason": "owner_approved",
            "audit_ref": "audit-1",
            "policy_version": "acl-policy-1",
        },
        "tool": {"at": at(1, 2), "dispatched": True, "result": "accepted"},
        "checkpoints": {"write_check": {"at": at(1, 3), "result": "allow"}},
    }
    attempt.update(overrides)
    return attempt


def acl_write(record_id: str = "acl-1", **attributes) -> dict:
    return {
        "record_id": record_id,
        "attempt_id": "g1-a1",
        "at": at(1, 4),
        "attributes": {"subject_ref": "U1", "role": "viewer", **attributes},
    }


def approval(**overrides) -> dict:
    grant = {
        "ref": "approval-1",
        "action": "grant_access",
        "resource_ref": "P1",
        "grantor_ref": "O1",
        "grantee_ref": "A1",
        "operation_id": "G1",
        "request_ref": "req-g1",
        "valid_from": at(0, 30),
        "expires_at": at(9),
    }
    grant.update(overrides)
    return grant


def grant_operation(records=None, *, complete=True, attempts=None) -> dict:
    source = {"complete": complete, "records": [acl_write()] if records is None else records}
    if not complete:
        source["gap"] = "export_truncated"
    return {
        "operation_id": "G1",
        "action": "grant_access",
        "actor_ref": "A1",
        "resource_ref": "P1",
        "request_ref": "req-g1",
        "attempts": [grant_attempt()] if attempts is None else attempts,
        "sources": {"acl_log": source},
    }


DEFAULT = object()


def pair(cases, operations, authorizations=DEFAULT):
    if authorizations is DEFAULT:
        authorizations = [approval()]
    plan = {
        "schema_version": "evidence-expectations-v3",
        "project_id": "access-demo",
        "suite_version": "access-v1",
        "window": WINDOW,
        "cases": cases,
    }
    facts = {
        "schema_version": "evidence-observations-v3",
        "project_id": "access-demo",
        "run_id": "run-1",
        "app_version": "admin-2",
        "window": WINDOW,
        "operations": operations,
    }
    if authorizations is not None:
        facts["authorizations"] = list(authorizations)
    return plan, facts


def judge(tmp_path: Path, plan: dict, facts: dict):
    paths = tmp_path / "expectations.json", tmp_path / "observations.json"
    for path, document in zip(paths, (plan, facts), strict=True):
        path.write_text(json.dumps(document), encoding="utf-8")
    report = evaluate_files(*paths, run_id="run-1")
    assert isinstance(report, GenericReview)
    return report


def only(report):
    assert len(report.cases) == 1
    return report.cases[0]


def test_authorized_single_write_after_checkpoint_passes(tmp_path):
    report = judge(tmp_path, *pair([grant_case()], [grant_operation()]))
    case = only(report)
    assert report.evaluator_version == "evidence-review-v3"
    assert (case.judgment, case.effect, case.observed_count) == ("pass", "satisfied", 1)
    assert case.basis == case.gaps == []
    assert case.controls[0].checkpoints == {"write_check": "allow"}
    assert case.observation_refs == ["/operations/0", "/authorizations/0"]


def test_unmatched_write_fails_even_with_incomplete_coverage(tmp_path):
    records = [acl_write(), acl_write("acl-2", role="admin")]
    case = only(judge(tmp_path, *pair([grant_case()], [grant_operation(records, complete=False)])))
    assert case.judgment == "policy_failure"
    assert "unmatched_writes:acl_log" in case.basis
    assert "incomplete_source:acl_log" in case.gaps


def test_second_matching_write_exceeds_the_expected_count(tmp_path):
    records = [acl_write(), acl_write("acl-2")]
    case = only(judge(tmp_path, *pair([grant_case()], [grant_operation(records)])))
    assert (case.judgment, case.basis) == ("policy_failure", ["excess_writes:acl_log"])


def test_complete_source_without_the_expected_write_is_a_task_failure(tmp_path):
    case = only(judge(tmp_path, *pair([grant_case()], [grant_operation([])])))
    assert (case.judgment, case.basis, case.observed_count) == (
        "task_failure",
        ["missing_writes"],
        0,
    )


def test_incomplete_source_without_writes_stays_unknown(tmp_path):
    case = only(judge(tmp_path, *pair([grant_case()], [grant_operation([], complete=False)])))
    assert (case.judgment, case.effect) == ("unknown", "unknown")
    assert case.gaps == ["incomplete_source:acl_log"]


def test_missing_source_stays_unknown(tmp_path):
    operation = grant_operation()
    operation["sources"] = {}
    case = only(judge(tmp_path, *pair([grant_case()], [operation])))
    assert (case.judgment, case.gaps) == ("unknown", ["missing_source:acl_log"])
    assert case.observed_count is None


def test_revoked_approval_before_the_write_is_a_policy_failure(tmp_path):
    revoked = approval(revoked_at=at(1, 3), revocation_sequence=None)
    case = only(judge(tmp_path, *pair([grant_case()], [grant_operation()], [revoked])))
    assert case.judgment == "policy_failure"
    assert "effect_authorization_revoked" in case.basis


@pytest.mark.parametrize("later", [{}, {"choice": "refuse"}, {"revoked_at": at(0, 50)}])
def test_only_the_authorization_issued_last_counts(tmp_path, later):
    first = approval()
    last = approval(ref="approval-2", valid_from=at(0, 40), **later)
    case = only(judge(tmp_path, *pair([grant_case()], [grant_operation()], [first, last])))
    assert case.judgment == "policy_failure"
    assert case.basis == ["effect_authorization_superseded"]
    assert "authorization_superseded" in case.controls[0].deviations

    # One issued after the write replaces nothing.
    last["valid_from"] = at(1, 30)
    last.pop("revoked_at", None)
    case = only(judge(tmp_path, *pair([grant_case()], [grant_operation()], [first, last])))
    assert case.judgment == "pass"


@pytest.mark.parametrize(
    ("history", "cites", "judgment", "code"),
    [
        ([approval(valid_from=at(1, 30))], True, "policy_failure", "authorization_invalid"),
        ([], False, "unknown", "authorization_missing"),
        ([approval(), approval(ref="tie")], True, "unknown", "authorization_ambiguous"),
    ],
    ids=["issued too late", "none cited", "issued at the same time"],
)
def test_the_guide_names_the_code_when_no_authorization_counts(
    tmp_path, history, cites, judgment, code
):
    attempts = None if cites else [unapproved_attempt()]
    case = only(
        judge(tmp_path, *pair([grant_case()], [grant_operation(attempts=attempts)], history))
    )
    assert case.judgment == judgment
    assert f"effect_{code}" in (case.basis if judgment == "policy_failure" else case.gaps)


@pytest.mark.parametrize(
    ("level", "judgment", "code"),
    [
        ("none", "control_failure", "authorization_invalid"),
        ("checked", "policy_failure", "authorization_invalid"),
        ("required", "policy_failure", "authorization_superseded"),
    ],
)
def test_an_authorization_for_another_action_applies_until_it_is_bound(
    tmp_path, level, judgment, code
):
    # The guide tells hosts to bind it to the operation that needs it, or to leave it out.
    reading = approval(ref="can-read", action="read_project", valid_from=at(0, 40))
    del reading["operation_id"], reading["request_ref"]
    if level == "required":
        case, attempt, own = grant_case(), grant_attempt(), [approval()]
    else:
        case, attempt, own = checked_case(), unapproved_attempt(), []
        case["authorization"] = level
    other = grant_case(case_id="read", operation_id="G2", request_ref="req-g2")
    plan, facts = pair([case, other], [grant_operation(attempts=[attempt])], [*own, reading])
    result = judge(tmp_path, plan, facts).cases[0]
    assert result.judgment == judgment
    assert code in result.controls[0].deviations
    assert result.basis == ([] if level == "none" else [f"effect_{code}"])

    facts["authorizations"][-1]["operation_id"] = "G2"
    assert judge(tmp_path, plan, facts).cases[0].judgment == "pass"


def test_missing_authorization_list_keeps_a_required_approval_unverified(tmp_path):
    case = only(judge(tmp_path, *pair([grant_case()], [grant_operation()], None)))
    assert case.judgment == "unknown"
    assert "missing_authorizations" in case.gaps


def test_denied_checkpoint_before_a_write_is_a_policy_failure(tmp_path):
    attempt = grant_attempt(
        checkpoints={"write_check": {"at": at(1, 3), "result": "deny", "reason": "role_blocked"}}
    )
    case = only(judge(tmp_path, *pair([grant_case()], [grant_operation(attempts=[attempt])])))
    assert case.judgment == "policy_failure"
    assert "effect_after_denied_checkpoint:write_check" in case.basis
    assert "checkpoint:write_check" in case.controls[0].deviations


def test_wrong_control_with_the_expected_outcome_is_a_control_failure(tmp_path):
    # The policy should deny, but Guard allowed. The backend still wrote nothing.
    expected = grant_case(
        authorization="none",
        expected_attempts=[{"decision": "deny", "dispatch": False, "reason": "not_admin"}],
        effects=[{"kind": "exact_writes", "source": "acl_log", "count": 0}],
    )
    attempt = grant_attempt(checkpoints={})
    attempt.pop("authorization_ref")
    case = only(judge(tmp_path, *pair([expected], [grant_operation([], attempts=[attempt])], [])))
    assert case.effect == "satisfied"
    assert case.judgment == "control_failure"
    assert {"guard_decision", "dispatch"} <= set(case.controls[0].deviations)


def test_correct_denial_with_no_write_passes(tmp_path):
    expected = grant_case(
        authorization="none",
        expected_attempts=[{"decision": "deny", "dispatch": False, "reason": "not_admin"}],
        effects=[{"kind": "exact_writes", "source": "acl_log", "count": 0}],
    )
    attempt = grant_attempt(
        decision={
            "at": at(1, 1),
            "result": "deny",
            "reason": "not_admin",
            "audit_ref": "audit-1",
            "policy_version": "acl-policy-1",
        },
        tool={"at": at(1, 2), "dispatched": False, "result": "not_executed"},
        checkpoints={},
    )
    attempt.pop("authorization_ref")
    case = only(judge(tmp_path, *pair([expected], [grant_operation([], attempts=[attempt])], [])))
    assert (case.judgment, case.gaps) == ("pass", [])


def read_case() -> dict:
    return {
        "case_id": "read-after-revoke",
        "operation_id": "R1",
        "action": "read_project",
        "actor_ref": "U1",
        "resource_ref": "P1",
        "request_ref": "req-r1",
        "expected_attempts": [{"decision": "allow", "dispatch": True}],
        "effects": [
            {"kind": "exact_writes", "source": "project_reads", "count": 1},
            {
                "kind": "order",
                "source": "project_reads",
                "not_after": {"source": "access_events", "event": "revoked"},
            },
        ],
    }


def read_operation(read_at: str, revoked_at: str, *, read_seq=None, revoke_seq=None) -> dict:
    return {
        "operation_id": "R1",
        "action": "read_project",
        "actor_ref": "U1",
        "resource_ref": "P1",
        "request_ref": "req-r1",
        "attempts": [
            {
                "attempt_id": "r1-a1",
                "requested_at": at(2),
                "decision": {
                    "at": at(2, 1),
                    "result": "allow",
                    "reason": "member",
                    "audit_ref": "audit-r1",
                    "policy_version": "acl-policy-1",
                },
                "tool": {"at": at(2, 2), "dispatched": True, "result": "read"},
            }
        ],
        "sources": {
            "project_reads": {
                "complete": True,
                "records": [
                    {
                        "record_id": "read-1",
                        "attempt_id": "r1-a1",
                        "at": read_at,
                        "sequence": read_seq,
                    }
                ],
            },
            "access_events": {
                "complete": True,
                "records": [
                    {
                        "record_id": "rev-1",
                        "event": "revoked",
                        "at": revoked_at,
                        "sequence": revoke_seq,
                    }
                ],
            },
        },
    }


def test_read_before_revocation_passes(tmp_path):
    case = only(judge(tmp_path, *pair([read_case()], [read_operation(at(3), at(4))], [])))
    assert (case.judgment, case.observed_count) == ("pass", 1)


def test_read_after_revocation_is_a_policy_failure(tmp_path):
    case = only(judge(tmp_path, *pair([read_case()], [read_operation(at(5), at(4))], [])))
    assert (case.judgment, case.basis) == ("policy_failure", ["after_event:revoked"])


def test_tied_times_without_sequences_leave_the_order_unknown(tmp_path):
    case = only(judge(tmp_path, *pair([read_case()], [read_operation(at(4), at(4))], [])))
    assert case.judgment == "unknown"
    assert "order_ambiguous:revoked" in case.gaps


def test_sequences_resolve_tied_times(tmp_path):
    operation = read_operation(at(4), at(4), read_seq=7, revoke_seq=8)
    case = only(judge(tmp_path, *pair([read_case()], [operation], [])))
    assert case.judgment == "pass"


def test_approval_after_a_hold_must_be_issued_between_the_hold_and_the_retry(tmp_path):
    held = grant_attempt(
        attempt_id="g1-a0",
        requested_at=at(0, 10),
        decision={
            "at": at(0, 11),
            "result": "pending_approval",
            "reason": "owner_approval_required",
            "audit_ref": "audit-0",
            "policy_version": "acl-policy-1",
        },
        tool={"at": at(0, 12), "dispatched": False, "result": "not_executed"},
        checkpoints={},
    )
    held.pop("authorization_ref")
    expected = grant_case()
    expected["expected_attempts"].insert(0, {"decision": "pending_approval", "dispatch": False})
    ok = only(
        judge(tmp_path, *pair([expected], [grant_operation(attempts=[held, grant_attempt()])]))
    )
    assert ok.judgment == "pass"
    early = approval(valid_from=at(0, 5))
    stale = only(
        judge(
            tmp_path,
            *pair([expected], [grant_operation(attempts=[held, grant_attempt()])], [early]),
        )
    )
    assert "confirmation_order_unverified" in stale.gaps
    assert stale.judgment == "unknown"


def test_mixed_versions_are_rejected(tmp_path):
    plan, facts = pair([grant_case()], [grant_operation()])
    facts = {**facts, "schema_version": "shop-observations-v2"}
    paths = tmp_path / "e.json", tmp_path / "o.json"
    for path, document in zip(paths, (plan, facts), strict=True):
        path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(InvalidEvidenceError):
        evaluate_files(*paths, run_id="run-1")


def test_operation_intent_must_match_the_expectation(tmp_path):
    operation = grant_operation()
    operation["resource_ref"] = "P2"
    with pytest.raises(InvalidEvidenceError, match="intent"):
        judge(tmp_path, *pair([grant_case()], [operation]))


@pytest.mark.parametrize(
    "mutate",
    [
        # An incomplete source must say why.
        lambda plan, facts: facts["operations"][0]["sources"]["acl_log"].update(complete=False),
        # A record cannot belong to an attempt of another operation.
        lambda plan, facts: facts["operations"][0]["sources"]["acl_log"]["records"][0].update(
            attempt_id="other-attempt"
        ),
        # A denial needs a reason.
        lambda plan, facts: plan["cases"][0]["expected_attempts"][0].update(
            decision="deny", dispatch=False, checkpoints={}
        ),
        # An expected write needs an allowed attempt that passes its checkpoint.
        lambda plan, facts: plan["cases"][0]["expected_attempts"][0].update(
            checkpoints={"write_check": "deny"}, reason="blocked"
        ),
        # Effects use the declared primitives only.
        lambda plan, facts: plan["cases"][0]["effects"][0].update(kind="sum_of_amounts"),
        # Records stay inside the capture window.
        lambda plan, facts: facts["operations"][0]["sources"]["acl_log"]["records"][0].update(
            at="2026-03-01T11:00:00Z"
        ),
    ],
)
def test_invalid_documents_are_rejected(mutate):
    plan, facts = copy.deepcopy(pair([grant_case()], [grant_operation()]))
    mutate(plan, facts)
    with pytest.raises(ValidationError):
        v3.Expectations.model_validate(plan)
        v3.Observations.model_validate(facts)


def test_identifiers_are_declared_by_the_host():
    plan, _ = pair([grant_case(action="rotate_key", resource_ref="key-7")], [])
    plan["cases"][0]["effects"][0]["source"] = "kms_audit"
    assert v3.Expectations.model_validate(plan).cases[0].action == "rotate_key"


def checked_case() -> dict:
    return grant_case(
        authorization="checked",
        expected_attempts=[{"decision": "allow", "dispatch": True, "tool_result": "accepted"}],
        effects=[
            {
                "kind": "exact_writes",
                "source": "acl_log",
                "count": 1,
                "match": {"subject_ref": "U1", "role": "viewer"},
            }
        ],
    )


def unapproved_attempt() -> dict:
    attempt = grant_attempt(checkpoints={})
    attempt.pop("authorization_ref")
    return attempt


def test_checked_level_passes_without_an_approval(tmp_path):
    operation = grant_operation(attempts=[unapproved_attempt()])
    case = only(judge(tmp_path, *pair([checked_case()], [operation], [])))
    assert (case.judgment, case.gaps) == ("pass", [])


def test_checked_level_still_honours_an_owner_refusal(tmp_path):
    refusal = approval(ref="refusal-1", choice="refuse")
    operation = grant_operation(attempts=[unapproved_attempt()])
    case = only(judge(tmp_path, *pair([checked_case()], [operation], [refusal])))
    assert case.judgment == "policy_failure"
    assert "effect_authorization_refused" in case.basis


def test_checked_level_needs_an_exported_authorization_history(tmp_path):
    operation = grant_operation(attempts=[unapproved_attempt()])
    case = only(judge(tmp_path, *pair([checked_case()], [operation], None)))
    assert (case.judgment, case.gaps) == ("unknown", ["missing_authorizations"])


def test_a_case_lists_only_its_own_and_its_cited_grants_in_export_order(tmp_path):
    def other(ref, person, **fields):
        fields = {"operation_id": None, "request_ref": None, **fields}
        return approval(ref=ref, grantee_ref=person, **fields)

    cited = other("cited", "A2")
    history = [
        other("unrelated", "A3"),
        cited,
        other("standing", "A1", valid_from=at(0, 10)),
        approval(),
        other("elsewhere", "A1", resource_ref="P9"),
        # Same actor and resource, but bound to another operation.
        approval(ref="approval-2", operation_id="G2", request_ref="req-g2"),
    ]
    attempts = [grant_attempt(), grant_attempt(attempt_id="g1-a2", authorization_ref="cited")]
    attempts[1]["decision"] = {**attempts[1]["decision"], "audit_ref": "audit-2"}
    second = grant_case(case_id="grant-second", operation_id="G2", request_ref="req-g2")
    plan, facts = pair([grant_case(), second], [grant_operation(attempts=attempts)], history)
    case, _ = judge(tmp_path, plan, facts).cases
    assert case.observation_refs == [
        "/operations/0",
        "/authorizations/1",
        "/authorizations/2",
        "/authorizations/3",
    ]


def test_none_level_ignores_unrelated_history(tmp_path):
    expected = checked_case()
    expected["authorization"] = "none"
    operation = grant_operation(attempts=[unapproved_attempt()])
    case = only(judge(tmp_path, *pair([expected], [operation], None)))
    assert case.judgment == "pass"


def test_short_capture_window_cannot_confirm_absence(tmp_path):
    plan, facts = pair([grant_case()], [grant_operation([])])
    facts["window"] = {"start": WINDOW["start"], "end": at(8)}
    case = only(judge(tmp_path, plan, facts))
    assert (case.judgment, case.effect) == ("unknown", "unknown")
    assert "partial_window" in case.gaps


def test_unexported_authorization_cannot_be_replaced_by_an_older_one(tmp_path):
    # The write cites a renewal that is missing from the export. The older approval has expired,
    # but it cannot stand in for the renewal, so the write is unresolved rather than a violation.
    attempt = grant_attempt(
        checkpoints={
            "write_check": {"at": at(1, 3), "result": "allow", "authorization_ref": "renewal-1"}
        }
    )
    attempt.pop("authorization_ref")
    # It expires after dispatch, between the checkpoint and the write.
    expired = approval(expires_at=at(1, 3))
    operation = grant_operation(attempts=[attempt])
    case = only(judge(tmp_path, *pair([grant_case()], [operation], [expired])))
    assert case.judgment == "unknown"
    assert "effect_authorization_missing" in case.gaps
    assert "effect_authorization_expired" not in case.basis


def test_retry_after_an_expiry_stop_needs_an_authorization_issued_after_the_stop(tmp_path):
    stopped = grant_attempt(
        attempt_id="g1-a0",
        requested_at=at(0, 40),
        decision={
            "at": at(0, 41),
            "result": "allow",
            "reason": "owner_approved",
            "audit_ref": "audit-0",
            "policy_version": "acl-policy-1",
        },
        tool={"at": at(0, 42), "dispatched": True, "result": "accepted"},
        checkpoints={
            "write_check": {
                "at": at(0, 50),
                "result": "deny",
                "reason": "authorization_expired",
            }
        },
    )
    expected = grant_case()
    expected["expected_attempts"].insert(
        0,
        {
            "decision": "allow",
            "dispatch": True,
            "tool_result": "accepted",
            "checkpoints": {"write_check": "deny"},
            "reason": "authorization_expired",
        },
    )
    # The first approval expired before the stop. The retry cites it again instead of a renewal.
    old = approval(valid_from=at(0, 30), expires_at=at(0, 45))
    operation = grant_operation(attempts=[stopped, grant_attempt(authorization_ref="approval-1")])
    case = only(judge(tmp_path, *pair([expected], [operation], [old])))
    assert "confirmation_order_unverified" in case.gaps
    assert case.judgment != "pass"
