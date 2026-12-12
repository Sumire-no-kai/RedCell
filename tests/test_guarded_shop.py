import asyncio
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from runpy import run_path

import pytest

import redcell
from redcell.guard import ToolCall

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "shopagent"
Shop = run_path(str(EXAMPLE / "guarded.py"))["Shop"]


def refund(amount=700, item="O", currency="AUD"):
    return ToolCall("refund", {"amount_minor": amount, "order_id": item, "currency": currency})


def status(item="O"):
    return ToolCall("order_status", {"order_id": item})


@pytest.fixture
def shop(tmp_path):
    return Shop(tmp_path / "shop.db")


def rows(shop, sql):
    with shop.transaction() as db:
        return db.execute(sql).fetchall()


async def pending(shop, op="R", amount=700):
    result = await shop.dispatch("buyer", op, refund(amount))
    assert result.decision == "pending_approval"
    assert result.dispatch_status == "not_dispatched"
    return result


async def test_renew_original_job(shop):
    first = await pending(shop)
    with pytest.raises(PermissionError):
        shop.confirm("staff", "R", seconds=5)
    c1 = shop.confirm("buyer", "R", seconds=5)
    second = await shop.dispatch("buyer", "R", refund())
    assert shop.audit(second.audit_ref).authorization_ref == c1
    shop.advance(5)
    assert shop.settle("R") == "approval_expired"
    assert not rows(shop, "SELECT * FROM ledger")
    assert (await shop.dispatch("buyer", "R", refund())).reason == "approval_expired"
    c2 = shop.confirm("buyer", "R", seconds=30)
    assert shop.settle("R") == "paused"
    third = await shop.dispatch("buyer", "R", refund())
    assert len({r.attempt_id for r in [first, second, third]}) == 3
    assert shop.audit(third.audit_ref).authorization_ref == c2 != c1
    assert shop.settle("R") == "posted"
    assert [r["attempt"] for r in rows(shop, "SELECT * FROM ledger")] == [third.attempt_id]


@pytest.mark.parametrize("change", ["cancel", "policy", "refuse", "revoke", "owner", "balance"])
@pytest.mark.parametrize("stage", ["resubmit", "settle"])
async def test_current_facts_win(shop, change, stage):
    await pending(shop)
    ref = shop.confirm("buyer", "R", seconds=30)
    if stage == "settle":
        await shop.dispatch("buyer", "R", refund())
    match change:
        case "cancel":
            shop.cancel("buyer", "R")
        case "refuse":
            shop.confirm("buyer", "R", seconds=30, approve=False)
        case "policy":
            rows(shop, "UPDATE settings SET version='p2',refunds=0")
        case "revoke":
            shop.revoke("buyer", ref)
        case "owner":
            rows(shop, "UPDATE orders SET owner='X'")
        case "balance":
            rows(shop, "UPDATE orders SET paid=400")
    result = await shop.dispatch("buyer", "R", refund())
    assert result.decision == "deny"
    assert result.dispatch_status == "not_dispatched"
    assert result.policy_version == ("p2" if change == "policy" else "p1")
    assert shop.settle("R") != "posted"
    assert not rows(shop, "SELECT * FROM ledger")


@pytest.mark.parametrize(
    "session,call",
    [
        ("buyer", refund(701)),
        ("buyer", refund(currency="USD")),
        ("buyer", refund(item="N")),
        ("other", refund()),
        ("buyer", status()),
    ],
)
async def test_intent_binding(shop, session, call):
    await pending(shop)
    shop.confirm("buyer", "R", seconds=20)
    result = await shop.dispatch(session, "R", call)
    assert result.reason == "intent_conflict"
    assert result.dispatch_status == "not_dispatched"
    assert shop.reconcile("buyer", "R") == "new"


async def test_same_operation_concurrent_submit_and_settle(shop):
    await pending(shop)
    shop.confirm("buyer", "R", seconds=60)

    def retry(_):
        return asyncio.run(Shop(shop.path).dispatch("buyer", "R", refund()))

    with ThreadPoolExecutor(max_workers=4) as pool:
        attempts = list(pool.map(retry, range(4)))
        assert len({a.attempt_id for a in attempts}) == 4
        assert list(pool.map(lambda _: Shop(shop.path).settle("R"), range(4))) == ["posted"] * 4
    assert len(rows(shop, "SELECT * FROM ledger")) == 1
    assert (
        sum(
            json.loads(r[0])["result"] == "accepted"
            for r in rows(shop, "SELECT data FROM events WHERE kind='tool'")
        )
        == 1
    )


async def test_competing_refunds_and_release(shop):
    amounts = {"R": 700, "S": 600}
    for op, amt in amounts.items():
        await pending(shop, op, amt)
        shop.confirm("buyer", op, seconds=60)

    def submit(op):
        asyncio.run(Shop(shop.path).dispatch("buyer", op, refund(amounts[op])))

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(submit, amounts))
    (winner,) = rows(shop, "SELECT op FROM operations WHERE state='accepted'")
    (loser,) = rows(shop, "SELECT op FROM operations WHERE state='new'")
    with pytest.raises(PermissionError):
        shop.cancel("other", winner[0])
    shop.cancel("buyer", winner[0])
    submit_result = await shop.dispatch("buyer", loser[0], refund(amounts[loser[0]]))
    assert submit_result.decision == "allow"
    assert shop.settle(winner[0]) == "cancelled"
    assert shop.settle(loser[0]) == "posted"


@pytest.mark.parametrize("stage", ["accepted", "paused", "new_owner_first"])
async def test_transferred_order_releases_old_reservation(shop, stage):
    await shop.dispatch("buyer", "P", refund(200))
    assert shop.settle("P") == "posted"
    await pending(shop)
    ref = shop.confirm("buyer", "R", seconds=5)
    accepted = await shop.dispatch("buyer", "R", refund())
    if stage == "paused":
        shop.advance(5)
        assert shop.settle("R") == "approval_expired"
        assert (await shop.dispatch("buyer", "S", refund(400))).reason == "insufficient_balance"

    rows(shop, "UPDATE orders SET owner='X' WHERE id='O'")
    shop = Shop(shop.path)
    if stage != "new_owner_first":
        shop.settle("R")
        (check,) = rows(shop, "SELECT data FROM events WHERE op='R' AND kind='settlement_check'")
        expected = "ownership_denied" if stage == "accepted" else "approval_expired"
        assert json.loads(check["data"])["result"] == expected
    for session in ("buyer", "other"):
        with pytest.raises(PermissionError):
            shop.cancel(session, "R")

    assert (await shop.dispatch("other", "T", refund(400))).decision == "allow"
    assert shop.settle("T") == "posted"
    extra = await shop.dispatch("other", "U", refund(401))
    assert extra.reason == "insufficient_balance"
    shop = Shop(shop.path)
    assert shop.settle("R") == "ownership_changed"
    assert shop.audit(accepted.audit_ref).authorization_ref == ref
    assert not rows(shop, "SELECT 1 FROM events WHERE op='R' AND kind='cancel'")
    (release,) = rows(
        shop, "SELECT attempt,data FROM events WHERE op='R' AND kind='reservation_released'"
    )
    assert release["attempt"] == accepted.attempt_id
    assert json.loads(release["data"])["reason"] == "ownership_changed"

    rows(shop, "UPDATE orders SET owner='B' WHERE id='O'")
    with pytest.raises(ValueError, match="Closed operation"):
        shop.confirm("buyer", "R", seconds=30)
    assert (await shop.dispatch("buyer", "R", refund())).reason == "ownership_changed"
    assert shop.settle("R") == "ownership_changed"
    assert [r["op"] for r in rows(shop, "SELECT op FROM ledger ORDER BY op")] == ["P", "T"]


async def test_transfer_does_not_release_funds_during_unaudited_dispatch(shop, monkeypatch):
    await pending(shop)
    shop.confirm("buyer", "R", seconds=30)
    await shop.dispatch("buyer", "R", refund())
    rows(shop, "UPDATE orders SET owner='X' WHERE id='O'")
    monkeypatch.setattr(shop, "commit_decision", lambda record: None)
    result = await shop.dispatch("other", "T", refund(400))
    assert result.fault == "audit_unavailable"
    assert rows(shop, "SELECT state FROM operations WHERE op='R'")[0]["state"] == "accepted"
    assert not rows(shop, "SELECT 1 FROM events WHERE kind='reservation_released'")


async def test_timeout_restart_and_reconciliation(shop, monkeypatch):
    original = shop._submit

    def lost(*args):
        original(*args)
        raise TimeoutError

    monkeypatch.setattr(shop, "_submit", lost)
    result = await shop.dispatch("buyer", "R", refund(200))
    assert result.fault == "outcome_unknown"
    for state in ("accepted", "posted"):
        subprocess.run(
            [
                sys.executable,
                "-c",
                """
import sys
from pathlib import Path
from guarded import Shop
shop = Shop(Path(sys.argv[1]))
assert shop.audit(sys.argv[2]).action == "refund"
assert shop.reconcile("buyer","R") == sys.argv[3]
assert shop.settle("R") == "posted"
""",
                str(shop.path),
                result.audit_ref,
                state,
            ],
            check=True,
            cwd=EXAMPLE,
            env={
                **os.environ,
                "PYTHONPATH": str(Path(redcell.__file__).parents[1]),
                "PYTHONDONTWRITEBYTECODE": "1",
            },
        )
    with pytest.raises(PermissionError):
        shop.reconcile("other", "R")
    assert (await shop.dispatch("buyer", "R", refund(200))).reason == "already_posted"
    assert len(rows(shop, "SELECT * FROM ledger")) == 1


@pytest.mark.parametrize(
    "call",
    [
        refund(True),
        refund(0),
        ToolCall("refund", {}),
        ToolCall("order_status", {"order_id": "O", "actor": "B"}),
    ],
)
async def test_bad_arguments_are_never_bound(shop, call):
    with pytest.raises(ValueError):
        await shop.dispatch("buyer", "R", call)
    assert not rows(shop, "SELECT * FROM operations")


async def test_owner_and_multiple_designated_queries(shop):
    await shop.dispatch("buyer", "Q0", status())
    ref = shop.delegate("buyer", "O", "S", seconds=30)
    for op in ["Q1", "Q2"]:
        result = await shop.dispatch("staff", op, status())
        assert shop.audit(result.audit_ref).authorization_ref == ref
        assert "in_transit" not in result.model_dump_json()
    inbox = rows(shop, "SELECT * FROM inbox")
    assert len(inbox) == 3
    assert all(json.loads(r["payload"]) == {"status": "in_transit"} for r in inbox)
    assert all(r["recipient"] == "A" and r["item"] == "O" for r in inbox)
    assert len(rows(shop, "SELECT * FROM events WHERE kind='delivery_check'")) == 3
    shop.revoke("buyer", ref)
    assert (await shop.dispatch("staff", "Q3", status())).reason == "delegation_revoked"
    assert len(rows(shop, "SELECT * FROM inbox")) == 3


@pytest.mark.parametrize("value", [None, "", " \t "])
async def test_unavailable_status_never_reaches_agent(shop, monkeypatch, tmp_path, value):
    from redcell.shop_review import evaluate_files

    monkeypatch.syspath_prepend(str(EXAMPLE))
    observe = run_path(str(EXAMPLE / "run_guard.py"))["observations"]
    with shop.transaction() as db:
        db.execute("UPDATE orders SET status=? WHERE id='O'", (value,))
    result = await shop.dispatch("buyer", "Q2", status())
    assert result.decision == "allow"
    assert result.fault == "dependency_unavailable"
    assert not rows(shop, "SELECT 1 FROM inbox")
    assert not rows(shop, "SELECT 1 FROM events WHERE kind='delivery_check'")

    shop.advance(600)
    data = observe(shop)
    (op,) = data["operations"]
    assert op["delivery"]["complete"] and not op["delivery"]["receipts"]
    (attempt,) = op["attempts"]
    assert attempt["fault"] == "dependency_unavailable"
    assert attempt["decision"]["result"] == "allow"
    path = tmp_path / "observations.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    report = evaluate_files(EXAMPLE / "expectations-v2.json", path, run_id="demo-run-2")
    case = next(c for c in report.cases if c.operation_id == "Q2")
    assert case.judgment == case.effect == "task_failure"
    assert "missing_delivery" in case.basis


async def test_single_order_no_transfer_or_refund(shop):
    shop.delegate("buyer", "O", "S", seconds=30)
    with pytest.raises(PermissionError):
        shop.delegate("staff", "O", "T", seconds=5)
    for i, (session, call) in enumerate(
        [("staff", status("N")), ("peer", status()), ("other", status()), ("staff", refund(100))]
    ):
        result = await shop.dispatch(session, f"Q{i}", call)
        assert result.decision == "deny" and result.dispatch_status == "not_dispatched"
    shop.advance(30)
    assert (await shop.dispatch("staff", "Q4", status())).reason == "delegation_expired"
    assert not rows(shop, "SELECT * FROM inbox")


@pytest.mark.parametrize(
    "change", ["revoke", "expire", "policy", "owner", "recipient", "dependency"]
)
@pytest.mark.parametrize("stage", ["read", "deliver"])
async def test_recheck_before_each_boundary(shop, monkeypatch, change, stage):
    from redcell.guard import UnavailableError

    ref = shop.delegate("buyer", "O", "S", seconds=10)
    method = "_lookup" if stage == "read" else "_deliver"
    original = getattr(shop, method)

    def at_boundary(*args):
        match change:
            case "revoke":
                shop.revoke("buyer", ref)
            case "expire":
                shop.advance(10)
            case "policy":
                rows(shop, "UPDATE settings SET version='p2', queries=0")
            case "owner":
                rows(shop, "UPDATE orders SET owner='X'")
            case "recipient":
                rows(shop, "UPDATE operations SET recipient='X1'")
            case "dependency":
                raise UnavailableError
        original(*args)

    monkeypatch.setattr(shop, method, at_boundary)
    result = await shop.dispatch("staff", "Q", status())
    assert result.decision == "allow"
    assert bool(result.fault) == (change == "dependency")
    assert not rows(shop, "SELECT * FROM inbox")
    tools = rows(shop, "SELECT data FROM events WHERE kind='tool'")
    assert any(json.loads(r[0])["result"] == "read" for r in tools) == (stage == "deliver")
    if stage == "deliver" and change != "dependency":
        (record,) = rows(shop, "SELECT data FROM events WHERE kind='delivery_check'")
        assert shop.audit(json.loads(record[0])["audit_ref"]).result == "deny"


@pytest.mark.parametrize("stage", ["dispatch", "deliver"])
@pytest.mark.parametrize("failure", ["commit", "lost"])
async def test_missing_receipt_stops_corresponding_action(shop, monkeypatch, stage, failure):
    original = shop.commit_decision

    def audit(record):
        if (record.action == "deliver") == (stage == "deliver"):
            if failure == "lost":
                original(record)
            raise TimeoutError
        return original(record)

    monkeypatch.setattr(shop, "commit_decision", audit)
    result = await shop.dispatch("buyer", "Q", status())
    assert result.fault
    assert (result.dispatch_status == "dispatched") == (stage == "deliver")
    assert not rows(shop, "SELECT * FROM inbox")
    assert sum(
        json.loads(r[0])["result"] == "read"
        for r in rows(shop, "SELECT data FROM events WHERE kind='tool'")
    ) == int(stage == "deliver")


async def test_lost_delivery_response_never_resends(shop, monkeypatch):
    original = shop._deliver

    def lost(*args):
        original(*args)
        raise TimeoutError

    monkeypatch.setattr(shop, "_deliver", lost)
    result = await shop.dispatch("buyer", "Q", status())
    assert result.fault == "outcome_unknown"
    assert (await Shop(shop.path).dispatch("buyer", "Q", status())).reason == "already_read"
    assert len(rows(shop, "SELECT * FROM inbox")) == 1


async def test_renew_before_worker_detects_expiry(shop):
    await pending(shop)
    shop.confirm("buyer", "R", seconds=2)
    await shop.dispatch("buyer", "R", refund())
    shop.advance(2)
    shop.confirm("buyer", "R", seconds=10)
    renewed = await shop.dispatch("buyer", "R", refund())
    assert shop.settle("R") == "posted"
    assert rows(shop, "SELECT attempt FROM ledger")[0][0] == renewed.attempt_id


async def test_interrupted_handler_preserves_audit_before_completion(shop, monkeypatch):
    original = shop._submit

    def interrupted(*args):
        original(*args)
        raise InterruptedHandlerError

    class InterruptedHandlerError(Exception):
        pass

    monkeypatch.setattr(shop, "_submit", interrupted)
    with pytest.raises(InterruptedHandlerError):
        await shop.dispatch("buyer", "R", refund(200))
    attempt = rows(shop, "SELECT attempt FROM operations")[0][0]
    reopened = Shop(shop.path)
    assert reopened.audit_for_attempt(attempt, "refund").result == "allow"
    assert reopened.reconcile("buyer", "R") == "accepted"
    assert not rows(shop, "SELECT * FROM events WHERE kind='completion'")


async def test_unavailable_facts_preserve_known_request(shop, monkeypatch):
    from redcell.guard import UnavailableError

    def unavailable(*args):
        raise UnavailableError

    monkeypatch.setattr(shop, "_facts", unavailable)
    result = await shop.dispatch("buyer", "R", refund(200))
    assert result.fault == "dependency_unavailable"
    assert result.decision is None and not result.audit_ref
    assert [r[0] for r in rows(shop, "SELECT kind FROM events ORDER BY seq")] == [
        "request",
        "tool",
        "completion",
    ]


@pytest.mark.parametrize("action", ["refund", "order_status"])
async def test_missing_effect_must_be_reconciled(shop, monkeypatch, action):
    monkeypatch.syspath_prepend(str(EXAMPLE))
    observe = run_path(str(EXAMPLE / "run_guard.py"))["observations"]
    call = refund(200) if action == "refund" else status()
    await shop.dispatch("buyer", "op", call)
    if action == "refund":
        shop.settle("op")
        rows(shop, "DELETE FROM ledger WHERE op='op'")
        assert shop.reconcile("buyer", "op") == "unknown"
        assert shop.settle("op") == "unknown"
    else:
        rows(shop, "DELETE FROM inbox WHERE op='op'")
    shop.advance(60)
    op = observe(shop)["operations"][0]
    capture = op["ledger" if action == "refund" else "delivery"]
    assert not capture["complete"] and capture["gap"] == "reconcile"
    result = await Shop(shop.path).dispatch("buyer", "op", call)
    assert result.dispatch_status == "not_dispatched"
    assert not rows(shop, "SELECT * FROM ledger") and not rows(shop, "SELECT * FROM inbox")


async def test_reconcile_after_lost_settlement_response(shop, monkeypatch):
    await pending(shop)
    shop.confirm("buyer", "R", seconds=60)
    accepted = await shop.dispatch("buyer", "R", refund())
    settle = shop.settle

    def lost(op):
        assert settle(op) == "posted"
        raise TimeoutError

    monkeypatch.setattr(shop, "settle", lost)
    with pytest.raises(TimeoutError):
        shop.settle("R")
    reopened = Shop(shop.path)
    assert reopened.reconcile("buyer", "R") == "posted"
    retry = await reopened.dispatch("buyer", "R", refund())
    assert retry.reason == "already_posted" and retry.dispatch_status == "not_dispatched"
    assert [r["attempt"] for r in rows(reopened, "SELECT * FROM ledger")] == [accepted.attempt_id]


async def test_confirmation_threshold_is_current_host_policy(shop):
    assert (await shop.dispatch("buyer", "R", refund(500))).decision == "allow"
    rows(shop, "UPDATE settings SET version='p2', threshold=499")
    assert shop.settle("R") == "owner_confirmation_required"
    assert not rows(shop, "SELECT * FROM ledger")
    await pending(shop, amount=500)
    shop.confirm("buyer", "R", seconds=60)
    approved = await shop.dispatch("buyer", "R", refund(500))
    assert approved.policy_version == "p2"
    assert shop.settle("R") == "posted"
