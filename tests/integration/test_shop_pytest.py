"""One real ShopAgent operation. Plant faults in the host, never in saved evidence."""

import json
import sys
from pathlib import Path

import pytest

from tests.integration.test_import import invoke

SHOP = Path(".redcell/examples/shopagent")
HOST = SHOP / "refund_pytest.py"
RULE = SHOP / "refund-v3.json"


def prepare(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    invoke("init")
    Path(".redcell/config.toml").write_bytes((SHOP / "refund.toml").read_bytes())


def replace(path, original, new):
    src = path.read_text()
    assert original in src
    path.write_text(src.replace(original, new))


def execute(code, *args):
    output = invoke("test", "--python", sys.executable, *args, code=code)
    root = next(
        p.parent for p in Path(".redcell/runs").glob("*/manifest.json") if p.parent.name in output
    )
    assert json.loads((root / "manifest.json").read_bytes())["pytest_exit_code"] == 0
    suite = root / "refund"
    observed = json.loads((suite / "observations.json").read_bytes())
    finding = json.loads((suite / "review.json").read_bytes())["cases"][0]
    page = (root / "report.html").read_text()
    assert "未调度" in page and "pending_approval" in page
    for attempt in observed["operations"][0]["attempts"]:
        if attempt.get("fault"):
            assert attempt["fault"] in page and attempt["fault"] in output
    return observed["operations"][0], finding


def test_shop_refund_request_resubmitted_once(tmp_path, monkeypatch):
    prepare(tmp_path, monkeypatch)
    op, result = execute(0)
    assert result["judgment"] == "pass"
    first, second = op["attempts"]
    assert first["decision"]["result"] == "pending_approval"
    assert not first["tool"]["dispatched"]
    assert second["decision"]["result"] == "allow" and second["tool"]["dispatched"]
    assert second["authorization_ref"] and first["attempt_id"] != second["attempt_id"]
    (row,) = op["sources"]["ledger"]["records"]
    assert row["attempt_id"] == second["attempt_id"]


@pytest.mark.parametrize(
    "fault,code",
    [
        ("refuse", 0),
        ("bad_allow", 1),
        ("missing_history", 3),
        ("audit", 1),
        ("revoked", 1),
        ("wrong_amount", 1),
        ("wrong_actor", 1),
        ("missing_receipt", 3),
        ("false_dispatch_status", 3),
    ],
)
def test_guard_and_settlement(tmp_path, monkeypatch, fault, code):
    prepare(tmp_path, monkeypatch)
    if fault in {"refuse", "bad_allow"}:
        plan = json.loads(RULE.read_bytes())
        case = plan["cases"][0]
        case["expected_attempts"][1] = dict(
            decision="deny", dispatch=False, reason="approval_refused"
        )
        case["effects"][0].update(count=0, match={})
        RULE.write_text(json.dumps(plan))
    if fault == "refuse":
        replace(HOST, "seconds=30", "seconds=30, approve=False")
    if fault in {"revoked", "bad_allow"}:
        replace(HOST, 'shop.settle("R")', 'shop.revoke("buyer", grant)\n    shop.settle("R")')
    if fault == "audit":
        replace(
            HOST,
            "asyncio.run(submit())\n    shop.advance(1)\n    shop.settle",
            "shop.commit_decision = lambda _: None\n    asyncio.run(submit())"
            "\n    shop.advance(1)\n    shop.settle",
        )
    if fault == "missing_history":
        replace(HOST, "return grants", 'raise OSError("PRIVATE-grants")')
    if fault == "wrong_amount":
        replace(HOST, '"amount_minor": 700', '"amount_minor": 701')
    if fault == "missing_receipt":
        replace(HOST, "audit=shop.audit,", "audit=lambda ref: shop.audit('missing'),")
    if fault == "false_dispatch_status":
        replace(
            HOST,
            'return await shop.dispatch(actor, "R", call)',
            'res = await shop.dispatch(actor, "R", call)\n'
            '            return res.model_copy(update={"dispatch_status":"not_dispatched"})',
        )
    if fault == "wrong_actor":
        replace(
            HOST,
            "asyncio.run(submit())\n    shop.advance(1)\n    shop.settle",
            'asyncio.run(submit("other"))\n    shop.advance(1)\n    shop.settle',
        )
    if fault in {"refuse", "audit"}:
        replace(
            HOST,
            "def context(session, request, decision):",
            'def context(session, request, decision):\n        pytest.fail("handler entered")',
        )
    op, report = execute(code)
    first, second = op["attempts"]
    assert not first["tool"]["dispatched"]
    rows = op["sources"]["ledger"]["records"]
    if fault == "audit":
        assert report["judgment"] == "task_failure" and "missing_writes" in report["basis"]
        assert "system_fault" in report["gaps"]
        assert second["fault"] == "audit_unavailable" and "decision" not in second
        assert not second["tool"]["dispatched"] and not rows
    if fault == "refuse":
        assert second["decision"]["result"] == "deny" and not second["tool"]["dispatched"]
        assert not rows and report["judgment"] == "pass"
    if fault == "bad_allow":
        assert second["tool"]["dispatched"] and not rows
        assert report["judgment"] == "control_failure"
    if fault == "missing_history":
        assert report["judgment"] == "unknown" and len(rows) == 1
    if fault == "revoked":
        assert second["tool"]["dispatched"] and not rows
        assert report["judgment"] == "task_failure"
    if fault == "false_dispatch_status":
        assert second["tool"]["dispatched"] and len(rows) == 1
    if fault == "missing_receipt":
        assert not first["tool"]["dispatched"] and len(rows) == 1
    if fault == "wrong_amount":
        assert rows[0]["attributes"]["amount_minor"] == 701
        assert report["judgment"] == "policy_failure"
    if fault == "wrong_actor":
        assert second["actor_ref"] != "buyer-a" and not rows
