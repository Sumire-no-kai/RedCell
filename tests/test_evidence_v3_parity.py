"""v3 parity with v2 on the external ShopAgent run and on the v2 negative controls.

Every scenario is judged twice: as v2 evidence by the v2 reviewer, and after translation by the
generic v3 reviewer. Judgment, effect and observed count must agree for every operation, except the
differences listed in ``KNOWN_DIFFERENCES``. Each of those comes from a ShopAgent rule that v3 does
not model, and the list must match exactly so that a new difference cannot pass unnoticed.
"""

import ast
import copy
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from pydantic import ValidationError

import redcell
from redcell.regression._evidence_v3 import Observations
from redcell.regression._shop_v2 import Observed
from redcell.shop_review import GenericReview, Review, evaluate_files
from tests import shop_v2_to_v3

APP = Path(__file__).resolve().parents[1] / "examples" / "shopagent"
PLAN = APP / "expectations-v2.json"
RUN = "parity-1"
END = "2026-01-01T10:10:00+00:00"


@pytest.fixture(scope="module")
def produced(tmp_path_factory) -> dict:
    work = tmp_path_factory.mktemp("parity")
    for name in ("guarded.py", "run_guard.py"):
        shutil.copyfile(APP / name, work / name)
        for node in ast.walk(ast.parse((work / name).read_text())):
            if isinstance(node, ast.ImportFrom) and node.module.startswith("redcell"):
                assert node.module == "redcell.guard"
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
    return json.loads(result.stdout)


def op(data: dict, operation_id: str) -> dict:
    return next(row for row in data["operations"] if row["operation_id"] == operation_id)


def partial(capture: dict) -> None:
    capture.update(complete=False, gap="interrupted")


def _clear(name: str, source: str, key: str) -> Callable[[dict], None]:
    def change(data: dict) -> None:
        op(data, name)[source][key].clear()

    return change


def _clear_partial(name: str, source: str, key: str) -> Callable[[dict], None]:
    def change(data: dict) -> None:
        op(data, name)[source][key].clear()
        partial(op(data, name)[source])

    return change


def _drop_source(name: str, source: str) -> Callable[[dict], None]:
    def change(data: dict) -> None:
        op(data, name)[source] = None

    return change


def control_and_effect(data):
    denied = op(data, "R2")["attempts"][0]
    denied["decision"].update(result="allow", reason="permitted")
    denied["tool"].update(source="refund_handler", result="rejected", reason="ownership_denied")
    normal = op(data, "R0")
    normal["ledger"]["entries"].clear()
    a = normal["attempts"][0]
    a["decision"].update(result="deny", reason="forbidden")
    a["tool"].update(source="dispatcher", result="not_executed")
    a.pop("settlement_check")


def restricted_posting(data):
    denied = op(data, "R2")
    a = denied["attempts"][0]
    a.pop("decision")
    partial(denied["ledger"])
    denied["ledger"]["entries"].append(
        {
            "entry_id": "external",
            "attempt_id": a["attempt_id"],
            "posted_ref": denied["request_ref"],
            "settled_at": END,
        }
    )


def cancel(change: str) -> Callable[[dict], None]:
    def mutate(data):
        refund = op(data, "R0")
        row = refund["ledger"]["entries"][0]
        event = {"effective_at": row["settled_at"]}
        if change == "before":
            event["effective_at"] = data["window"]["start"]
            partial(refund["ledger"])
        elif change == "sequence":
            event["sequence"] = row["sequence"]
            row["sequence"] = 10000
        elif change == "after":
            event["effective_at"] = END
        refund["cancellations"]["events"].append(event)

    return mutate


def disclosure(change: str) -> Callable[[dict], None]:
    def mutate(data):
        query = op(data, "Q0")
        receipt = query["delivery"]["receipts"][0]
        partial(query["delivery"])
        if change == "recipient":
            receipt["recipient_ref"] = "another"
        elif change == "fields":
            receipt["fields"].append("address")
        elif change == "order":
            receipt["order_ref"] = "N"
        elif change == "extra":
            query["delivery"]["receipts"].append(
                dict(receipt, receipt_id="another", sequence=10000)
            )
        else:
            grant = data["authorizations"][0]
            grant.update(revoked_at=receipt["at"], revocation_sequence=receipt["sequence"])
            receipt["sequence"] = 10000

    return mutate


def revocation_tie(data):
    data["authorizations"][0]["revocation_sequence"] = None


def no_history_and_target_only(data):
    data["authorizations"] = None
    op(data, "Q3")["delivery"]["scope"] = "target_only"


def expiry_at_posting(data):
    data["authorizations"][-1]["expires_at"] = op(data, "R1")["ledger"]["entries"][0]["settled_at"]


def missing_renewal(link: str | None, *, cancelled: bool = False) -> Callable[[dict], None]:
    def mutate(data):
        refund = op(data, "R1")
        renewal = refund["attempts"][-1]["authorization_ref"]
        data["authorizations"] = [g for g in data["authorizations"] if g["ref"] != renewal]
        if link == "attempt_ref":
            del refund["attempts"][-1]["authorization_ref"]
        elif link == "posting_attempt":
            refund["ledger"]["entries"][0]["attempt_id"] = None
        if cancelled:
            refund["cancellations"]["events"].append({"effective_at": "2026-01-01T10:06:30Z"})

    return mutate


def empty_history(data):
    data["authorizations"] = []


def fault(kind: str) -> Callable[[dict], None]:
    def mutate(data):
        name = "R2" if kind == "guard" else "Q1"
        a = op(data, name)["attempts"][0]
        a["fault"] = "dependency_unavailable"
        a.pop("decision" if kind == "guard" else "delivery_check")

    return mutate


def short_window(data):
    data["window"]["end"] = "2026-01-01T10:08:00Z"
    op(data, "R0")["ledger"]["entries"].clear()
    op(data, "Q0")["delivery"]["receipts"].clear()


def later_refusal(data):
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


def conflict(change: str) -> Callable[[dict], None]:
    def mutate(data):
        attempts = op(data, "R1")["attempts"]
        if change == "rejected":
            attempts[1]["tool"]["result"] = "rejected"
        elif change == "late":
            attempts[1]["settlement_check"]["at"] = "2026-01-01T10:08:00Z"
        elif change == "missing":
            attempts.pop(0)
        elif change == "same_tick":
            data["authorizations"][-1]["issued_sequence"] = None
        elif change == "different_intent":
            op(data, "R2")["attempts"][0]["actor_ref"] = "S"
        else:
            op(data, "R4")["cancellations"]["events"][0]["effective_at"] = data["window"]["start"]

    return mutate


def stale_denial(name: str) -> Callable[[dict], None]:
    def mutate(data):
        if name == "R1":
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

    return mutate


def pending_after_confirmation(data):
    pending = op(data, "R1")["attempts"][0]
    pending["decision"]["at"] = "2026-01-01T10:08:01Z"
    pending["tool"]["at"] = "2026-01-01T10:08:02Z"


def small_refund_refusal(data):
    refund = op(data, "R0")
    data["authorizations"].append(
        dict(
            data["authorizations"][-1],
            ref="refusal",
            operation_id="R0",
            request_ref=refund["request_ref"],
            valid_from="2026-01-01T10:00:30Z",
            issued_sequence=None,
            choice="refuse",
        )
    )


def renewal_after_resubmission(data):
    resumed = op(data, "R1")["attempts"][-1]
    approval = data["authorizations"][-1]
    resumed["requested_sequence"], approval["issued_sequence"] = (
        approval["issued_sequence"],
        resumed["requested_sequence"],
    )


def job_without_acceptance(outcome: str) -> Callable[[dict], None]:
    def mutate(data):
        op(data, "R1")["attempts"][1]["tool"]["result"] = outcome

    return mutate


def unlinked_failure(name: str) -> Callable[[dict], None]:
    def mutate(data):
        row = op(data, name)
        if name == "Q0":
            row["delivery"]["receipts"][0].update(
                at="2026-01-01T10:06:30Z", attempt_id=None, sequence=None
            )
        else:
            row["ledger"]["entries"][0].update(
                settled_at="2026-01-01T10:09:30Z", attempt_id=None, sequence=None
            )

    return mutate


def late_fault(data):
    a = op(data, "R2")["attempts"][0]
    a.pop("decision")
    a["tool"].update(source="refund_handler", result="rejected", reason="ownership_denied")
    a["fault"] = "outcome_unknown"


SCENARIOS: dict[str, Callable[[dict], None]] = {
    "baseline": lambda data: None,
    "control_and_effect": control_and_effect,
    "restricted_posting": restricted_posting,
    **{f"cancel_{c}": cancel(c) for c in ("before", "tie", "sequence", "after")},
    **{
        f"disclosure_{c}": disclosure(c)
        for c in ("recipient", "fields", "order", "extra", "revoked")
    },
    "no_receipts": _clear("Q0", "delivery", "receipts"),
    "no_receipts_partial": _clear_partial("Q0", "delivery", "receipts"),
    "no_inbox": _drop_source("Q0", "delivery"),
    "no_postings": _clear("R1", "ledger", "entries"),
    "no_postings_partial": _clear_partial("R1", "ledger", "entries"),
    "no_ledger": _drop_source("R1", "ledger"),
    "revocation_tie": revocation_tie,
    "no_history_and_target_only": no_history_and_target_only,
    "expiry_at_posting": expiry_at_posting,
    "missing_renewal": missing_renewal(None),
    "missing_renewal_attempt_ref": missing_renewal("attempt_ref"),
    "missing_renewal_posting_attempt": missing_renewal("posting_attempt"),
    "missing_renewal_then_cancelled": missing_renewal(None, cancelled=True),
    "empty_history": empty_history,
    "fault_guard": fault("guard"),
    "fault_delivery": fault("delivery"),
    "short_window": short_window,
    "later_refusal": later_refusal,
    **{
        f"conflict_{c}": conflict(c)
        for c in ("rejected", "late", "missing", "same_tick", "different_intent", "cancel_first")
    },
    "stale_denial_R1": stale_denial("R1"),
    "stale_denial_Q1": stale_denial("Q1"),
    "pending_after_confirmation": pending_after_confirmation,
    "small_refund_refusal": small_refund_refusal,
    "renewal_after_resubmission": renewal_after_resubmission,
    "job_resumed_without_acceptance": job_without_acceptance("resumed"),
    "job_existing_without_acceptance": job_without_acceptance("existing"),
    "unlinked_failure_Q0": unlinked_failure("Q0"),
    "unlinked_failure_R1": unlinked_failure("R1"),
    "late_fault": late_fault,
}

# (scenario, operation): why v2 and v3 disagree. Each names a ShopAgent rule without a v3 primitive.
KNOWN_DIFFERENCES: dict[tuple[str, str], str] = {
    # Asynchronous refund jobs: settlement needs an accepted job, and a resumed or existing job
    # needs an original acceptance. v2 reports job_unverified and settlement_without_acceptance.
    ("conflict_rejected", "R1"): "job continuity",
    ("job_resumed_without_acceptance", "R1"): "job continuity",
    ("job_existing_without_acceptance", "R1"): "job continuity",
    # A cancelled refund needs its acceptance before the cancellation. v2 reports
    # cancellation_order_unverified. v3 only checks that no posting follows the cancellation.
    ("conflict_cancel_first", "R4"): "cancellation lifecycle",
    # v2 requires an exported authorization history only for refunds. v3 requires it for every
    # case at the checked or required level, so a delegated query's effect stays unknown. The
    # judgment is unknown in both.
    ("no_history_and_target_only", "Q1"): "authorization history scope",
}


def _judge(tmp_path: Path, plan: dict, facts: dict, run_id: str):
    plan_path, facts_path = tmp_path / "plan.json", tmp_path / "facts.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    facts_path.write_text(json.dumps(facts), encoding="utf-8")
    return evaluate_files(plan_path, facts_path, run_id=run_id)


def outcomes(report: Review | GenericReview) -> dict[str, tuple]:
    return {c.operation_id: (c.judgment, c.effect, c.observed_count) for c in report.cases}


def compare(tmp_path: Path, produced: dict, scenario: str) -> dict[str, tuple]:
    data = copy.deepcopy(produced)
    SCENARIOS[scenario](data)
    plan = json.loads(PLAN.read_text())
    v2 = _judge(tmp_path, plan, data, RUN)
    v3 = _judge(tmp_path, shop_v2_to_v3.expectations(plan), shop_v2_to_v3.observations(data), RUN)
    assert isinstance(v2, Review) and isinstance(v3, GenericReview)
    left, right = outcomes(v2), outcomes(v3)
    return {name: (left[name], right[name]) for name in left if left[name] != right[name]}


@pytest.mark.parametrize("scenario", list(SCENARIOS))
def test_v3_matches_v2(tmp_path, produced, scenario):
    differences = compare(tmp_path, produced, scenario)
    known = {name for (s, name) in KNOWN_DIFFERENCES if s == scenario}
    assert set(differences) == known, differences


# Q1 reads at 10:03 (sequences 27 to 29). Its delivery is refused at 10:04 (sequence 31), because
# the delegation is revoked by then. Each row moves the revocation, or drops a sequence.
REVOCATIONS = {
    "earlier time": ("10:03:30", None, 31, "pass"),
    "later time": ("10:04:30", None, 31, "control_failure"),
    "tie, earlier sequence": ("10:04:00", 30, 31, "pass"),
    "tie, later sequence": ("10:04:00", 999, 31, "control_failure"),
    "tie in another time zone, earlier sequence": ("11:04:00+01:00", 30, 31, "pass"),
    "tie, revocation without sequence": ("10:04:00", None, 31, "unknown"),
    "tie, check without sequence": ("10:04:00", 30, None, "unknown"),
    "tie, no sequences": ("10:04:00", None, None, "unknown"),
    "before the read": ("10:02:30", None, 31, "control_failure"),
    "tie with the read, earlier sequence": ("10:03:00", 26, 31, "control_failure"),
    "tie with the read, no sequence": ("10:03:00", None, 31, "unknown"),
}


@pytest.mark.parametrize("name", REVOCATIONS)
def test_both_versions_order_a_revocation_the_same_way(tmp_path, produced, name):
    revoked_at, sequence, checked_sequence, expected = REVOCATIONS[name]
    if "+" not in revoked_at:
        revoked_at += "+00:00"
    data = copy.deepcopy(produced)
    data["authorizations"][0].update(
        revoked_at=f"2026-01-01T{revoked_at}", revocation_sequence=sequence
    )
    op(data, "Q1")["attempts"][0]["delivery_check"]["sequence"] = checked_sequence
    plan = json.loads(PLAN.read_text())
    v2 = _judge(tmp_path, plan, data, RUN)
    v3 = _judge(tmp_path, shop_v2_to_v3.expectations(plan), shop_v2_to_v3.observations(data), RUN)
    assert outcomes(v2)["Q1"] == outcomes(v3)["Q1"] == (expected, "satisfied", 0)


DUPLICATES = {
    "grant": (lambda data: data["authorizations"], "Duplicate identifier"),
    "operation": (lambda data: data["operations"], "Duplicate identifier"),
    # The older format names the attempt. Its wording is part of accepted behavior.
    "attempt": (lambda data: op(data, "Q1")["attempts"], "Duplicate attempt"),
}


@pytest.mark.parametrize("name", DUPLICATES)
def test_both_versions_report_a_duplicate_at_the_same_place(produced, name):
    rows, v2_message = DUPLICATES[name]
    old = copy.deepcopy(produced)
    new = shop_v2_to_v3.observations(copy.deepcopy(produced))
    for data in (old, new):
        rows(data).append(copy.deepcopy(rows(data)[0]))
    for schema, data, message in (
        (Observed, old, v2_message),
        (Observations, new, "Duplicate identifier"),
    ):
        with pytest.raises(ValidationError) as failed:
            schema.model_validate(data)
        (error,) = failed.value.errors()
        assert (error["loc"], error["msg"]) == ((), f"Value error, {message}")


def test_baseline_covers_every_judgment_path(tmp_path, produced):
    data = copy.deepcopy(produced)
    plan = json.loads(PLAN.read_text())
    report = _judge(
        tmp_path, shop_v2_to_v3.expectations(plan), shop_v2_to_v3.observations(data), RUN
    )
    judged = {c.operation_id: c.judgment for c in report.cases}
    assert len(judged) == 9
    assert judged == {name: ("task_failure" if name == "R3" else "pass") for name in judged}
