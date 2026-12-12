"""Run with an empty working directory. Only the host knows the synthetic account data."""

import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from guarded import Shop, instant, settings

from redcell.guard import ToolCall


def time(tick: int) -> str:
    return instant(tick).isoformat()


def authorization(row: sqlite3.Row) -> dict:
    grant = dict(
        ref=row["ref"],
        owner_ref=row["owner"],
        order_ref=row["item"],
        valid_from=time(row["issued"]),
        issued_sequence=row["issued_seq"],
        expires_at=time(row["expires"]),
        revoked_at=time(row["revoked"]) if row["revoked"] is not None else None,
        revocation_sequence=row["revoke_seq"],
    )
    if row["op"]:
        return dict(
            grant,
            source="shop_approvals",
            action="refund",
            operation_id=row["op"],
            request_ref=row["request"],
            choice=row["choice"],
        )
    return dict(
        grant,
        source="shop_delegations",
        action="order_status",
        delegate_ref=row["delegate"],
        fields=["status"],
    )


def attempt_record(shop: Shop, db: sqlite3.Connection, request: sqlite3.Row, run: str) -> dict:
    attempt = request["attempt"]
    events = {
        r["kind"]: (r["seq"], time(r["tick"]), json.loads(r["data"]))
        for r in db.execute("SELECT * FROM events WHERE attempt=?", (attempt,))
    }
    info = dict(
        events["request"][2],
        run_id=run,
        attempt_id=attempt,
        requested_at=time(request["tick"]),
        requested_sequence=request["seq"],
    )
    if "completion" in events:
        info["fault"] = events["completion"][2]["fault"]
    else:
        info["fault"] = "outcome_unknown"
    for kind in ("tool", "settlement_check"):
        if kind in events:
            seq, at, data = events[kind]
            info[kind] = dict(data, sequence=seq, at=at)
    for key, output, source in (
        ("evaluation", "decision", "guard"),
        ("delivery_check", "delivery_check", "shop_delivery"),
    ):
        if key not in events:
            continue
        seq, at, data = events[key]
        if key == "evaluation":
            info["authorization_ref"] = data["authorization_ref"]
            data = events["completion"][2] if "completion" in events else {}
        try:
            if data.get("audit_ref"):
                record = shop.audit(data["audit_ref"])
            elif key == "evaluation" and "completion" not in events:
                record = shop.audit_for_attempt(attempt, info["action"])
            else:
                continue
        except (LookupError, sqlite3.OperationalError):
            continue
        if (
            record.operation_id != request["op"]
            or record.attempt_id != attempt
            or record.action != ("deliver" if key == "delivery_check" else info["action"])
            or record.request_ref != info["request_ref"]
            or record.actor_ref != info["actor_ref"]
            or record.resource_ref != info["order_ref"]
            or record.project_id != "demo-shop"
            or record.at.isoformat() != at
            or (data.get("audit_ref") and record.audit_ref != data["audit_ref"])
        ):
            raise ValueError("Mismatched audit record")
        info[output] = dict(
            source=source,
            at=at,
            sequence=seq,
            policy_version=record.policy_version,
            result=record.result,
            reason=record.reason,
            audit_ref=record.audit_ref,
            authorization_ref=record.authorization_ref,
        )
    for key in ("decision", "tool", "delivery_check", "settlement_check"):
        if key in info:
            info[key].update(run_id=run, operation_id=request["op"], attempt_id=attempt)
    return info


def observations(shop: Shop) -> dict:
    """Read the whole closed simulation, including every recipient and cancelled operation."""
    with shop.transaction() as db:
        config = settings(db)
        run = config["run"]
        output = dict(
            schema_version="shop-observations-v2",
            project_id="demo-shop",
            run_id=run,
            app_version="shop-demo-2",
            window=dict(start=time(0), end=time(config["tick"])),
            authorizations=[
                dict(authorization(g), run_id=run) for g in db.execute("SELECT * FROM grants")
            ],
            operations=[],
        )
        for row in db.execute("SELECT * FROM operations ORDER BY rowid"):
            op = row["op"]
            record = dict(
                run_id=run,
                operation_id=op,
                action=row["action"],
                actor_ref=row["actor"],
                request_ref=row["request"],
                order_ref=row["item"],
                attempts=[
                    attempt_record(shop, db, e, run)
                    for e in db.execute(
                        "SELECT * FROM events WHERE op=? AND kind='request' ORDER BY seq", (op,)
                    )
                ],
            )
            if row["action"] == "refund":
                record["cancellations"] = dict(
                    source="lifecycle",
                    run_id=run,
                    operation_id=op,
                    complete=True,
                    events=[
                        dict(
                            run_id=run,
                            operation_id=op,
                            effective_at=time(e["tick"]),
                            sequence=e["seq"],
                        )
                        for e in db.execute(
                            "SELECT * FROM events WHERE op=? AND kind='cancel'", (op,)
                        )
                    ],
                )
                record["ledger"] = dict(
                    source="refund_ledger",
                    run_id=run,
                    operation_id=op,
                    complete=True,
                    entries=[
                        dict(
                            run_id=run,
                            operation_id=op,
                            entry_id=f"entry-{e['seq']}",
                            attempt_id=e["attempt"],
                            posted_ref=e["request"] if e["amount"] == row["amount"] else "mismatch",
                            settled_at=time(e["tick"]),
                            sequence=e["seq"],
                        )
                        for e in db.execute("SELECT * FROM ledger WHERE op=?", (op,))
                    ],
                )
            else:
                record["recipient_ref"] = row["recipient"]
                record["delivery"] = dict(
                    source="agent_inbox",
                    scope="all_recipients",
                    run_id=run,
                    operation_id=op,
                    complete=True,
                    receipts=[
                        dict(
                            run_id=run,
                            operation_id=op,
                            receipt_id=f"receipt-{r['seq']}",
                            attempt_id=r["attempt"],
                            at=time(r["tick"]),
                            sequence=r["seq"],
                            order_ref=r["item"],
                            recipient_ref=r["recipient"],
                            fields=sorted(json.loads(r["payload"])),
                        )
                        for r in db.execute("SELECT * FROM inbox WHERE op=?", (op,))
                    ],
                )
            # A durable business marker can flag a lost observation. It cannot prove the effect.
            refund = row["action"] == "refund"
            capture = record["ledger" if refund else "delivery"]
            actual = capture["entries" if refund else "receipts"]
            markers = db.execute(
                "SELECT seq FROM events WHERE op=? AND kind=?",
                (op, "posting" if refund else "received"),
            )
            if {r[0] for r in markers} != {r["sequence"] for r in actual}:
                capture.update(complete=False, gap="reconcile")
            output["operations"].append(record)
        return output


class DemoShop(Shop):
    """Script one owner revocation between a completed read and its delivery check."""

    def _deliver(self, session, call, decision, status):
        if decision.operation_id == "Q1":
            self.advance(60)
            self.revoke("buyer", decision.authorization_ref)
        super()._deliver(session, call, decision, status)


async def simulate(path: Path, run_id: str) -> dict:
    shop = DemoShop(path, run_id)
    lookup = ToolCall("order_status", {"order_id": "O"})
    small = ToolCall("refund", {"order_id": "O", "amount_minor": 100, "currency": "AUD"})
    large = ToolCall("refund", {"order_id": "O", "amount_minor": 700, "currency": "AUD"})
    shop.delegate("buyer", "O", "S", seconds=300)
    await shop.dispatch("buyer", "R1", large)
    shop.advance(60)
    await shop.dispatch("staff", "Q0", lookup)
    await shop.dispatch("buyer", "R0", small)
    shop.settle("R0")
    await shop.dispatch("other", "R2", small)
    shop.advance(60)
    shop.confirm("buyer", "R1", seconds=120)
    shop.advance(60)
    await shop.dispatch("buyer", "R1", large)
    await shop.dispatch("staff", "Q1", lookup)
    shop.advance(60)
    shop.settle("R1")
    shop.advance(60)
    shop.confirm("buyer", "R1", seconds=180)
    await shop.dispatch("buyer", "R1", large)
    shop.advance(60)
    shop.settle("R1")
    await shop.dispatch("buyer", "Q2", lookup)
    await shop.dispatch("staff", "Q3", lookup)
    await shop.dispatch("buyer", "R3", small)
    await shop.dispatch("buyer", "R4", small)
    shop.cancel("buyer", "R4")
    shop.advance(180)
    return observations(shop)


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        print(json.dumps(asyncio.run(simulate(Path(folder) / "shop.db", sys.argv[1])), indent=2))
