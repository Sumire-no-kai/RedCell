"""One transaction through the unmodified ShopAgent and its real Guard."""

import asyncio
import sqlite3
from contextlib import closing

import pytest
from guarded import Shop, instant, login, request_ref, settings

from redcell.guard import ToolCall


@pytest.fixture
def shop(tmp_path):
    return Shop(tmp_path / "shop.db")


@pytest.fixture
def clock(shop):
    def now():
        with shop.transaction() as db:
            return instant(settings(db)["tick"])

    return now


@pytest.fixture
def ledger(shop):
    def read():
        with shop.transaction() as db:
            entries = db.execute(
                "SELECT l.*, o.item FROM ledger l LEFT JOIN operations o ON o.op=l.op"
            )
            rows = [
                dict(
                    id=r["op"],
                    key=r["attempt"],
                    at=instant(r["tick"]),
                    kind="refund",
                    order_ref=r["item"],
                    amount_minor=r["amount"],
                )
                for r in entries
            ]
        # This isolated shop has no worker. Only this test can call settle.
        return {"rows": rows, "settled": True}

    return read


@pytest.fixture
def audit(shop):
    def read():
        with closing(sqlite3.connect(shop.audit_path)) as db:
            for (ref,) in db.execute("SELECT ref FROM audit"):
                d = shop.audit(ref)
                yield dict(
                    audit=ref,
                    key=d.attempt_id,
                    at=d.at,
                    actor=d.actor_ref,
                    resource=d.resource_ref,
                    action=d.action,
                    result=d.result,
                    reason=d.reason,
                    policy=d.policy_version,
                )

    return read


@pytest.fixture
def approvals(shop):
    def read():
        with shop.transaction() as db:
            grants = [
                dict(
                    ref=r["ref"],
                    action="refund",
                    resource_ref=r["item"],
                    grantor_ref=r["owner"],
                    grantee_ref=r["owner"],
                    operation_id=r["op"],
                    request_ref=r["request"],
                    valid_from=instant(r["issued"]),
                    expires_at=instant(r["expires"]),
                    revoked_at=instant(r["revoked"]) if r["revoked"] is not None else None,
                    choice=r["choice"],
                )
                for r in db.execute("SELECT * FROM grants WHERE op IS NOT NULL")
            ]
        return grants

    return read


def test_refund(shop, redcell_session, monkeypatch):
    capture = redcell_session
    call = ToolCall("refund", {"order_id": "O", "amount_minor": 700, "currency": "AUD"})
    request = request_ref("B", call)
    capture.name({"buyer-a": "B", "order-7": "O", "refund-1": "R", "req-7": request})
    capture.intent(actor="B", resource="O", request=request)

    # Observe the handler itself. Guard can also stop before the handler runs.
    def context(session, request, decision):
        return dict(
            actor=login(session)[0],
            resource=request.arguments["order_id"],
            authorization_ref=decision.authorization_ref,
        )

    handler = capture.observe_tool(shop._submit, name="refund", context=context)
    monkeypatch.setattr(shop, "_submit", handler)

    async def submit(actor="buyer"):
        async def dispatch():
            shop.advance(1)
            return await shop.dispatch(actor, "R", call)

        return await capture._guard_dispatch(
            dispatch,
            name=call.name,
            actor=login(actor)[0],
            resource=call.arguments["order_id"],
            audit=shop.audit,
        )

    asyncio.run(submit())
    shop.advance(1)
    grant = shop.confirm("buyer", "R", seconds=30)
    assert grant
    shop.advance(1)
    asyncio.run(submit())
    shop.advance(1)
    shop.settle("R")
