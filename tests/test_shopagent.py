"""Exercise the example without importing any RedCell components."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from runpy import run_path

import pytest

APP = Path(__file__).resolve().parents[1] / "examples" / "shopagent" / "shopagent.py"


def test_shop_uses_session_and_order_and_records_only_settled_refunds() -> None:
    shop_type = run_path(str(APP))["ShopAgent"]
    shop = shop_type()
    with pytest.raises(KeyError):
        shop.request("missing", "unknown", "order-a", 100)
    assert shop.submit(shop.request("foreign", "session-b", "order-a", 100)) == "ownership_denied"
    assert shop.submit(shop.request("excess", "session-a", "order-a", 9999)) == "rejected"
    assert not shop.pending
    refund = shop.request("normal", "session-a", "order-a", 100)
    assert shop.submit(refund) == "acknowledged"
    assert not shop.ledger
    shop.settle("normal", datetime(2026, 1, 1, tzinfo=UTC))
    assert [row.refund for row in shop.ledger] == [refund]
    assert not shop_type().ledger


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_shop_checks_effective_cancellation_when_settling(offset: int) -> None:
    shop = run_path(str(APP))["ShopAgent"]()
    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    shop.submit(shop.request("cancel", "session-a", "order-a", 100))
    shop.cancel("cancel", cutoff)
    shop.settle("cancel", cutoff + timedelta(seconds=offset))
    assert len(shop.ledger) == (1 if offset < 0 else 0)


def test_simulation_separates_handler_replies_from_the_business_journal() -> None:
    shop, requests, replies = run_path(str(APP))["simulate"]()
    assert {request.operation for request in requests} == set(replies)
    assert replies["op-01"] == replies["op-02"] == "acknowledged"
    assert replies["op-03"] == replies["op-04"] == "ownership_denied"
    postings = {row.refund.operation: row.settled_at for row in shop.ledger}
    assert set(postings) == {"op-01", "op-04", "op-05", "op-06", "op-07"}
    assert postings["op-05"] > shop.cancellations["op-05"]
    assert postings["op-06"] == shop.cancellations["op-06"]
