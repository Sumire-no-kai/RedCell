"""Translate ShopAgent v2 evidence into the v3 contract, for parity checks only.

The translation shows that ShopAgent's two actions fit the v3 primitives:
- refund postings: exact writes in ``ledger``, after the ``settlement`` checkpoint, and never
  after a ``cancelled`` event in ``lifecycle``;
- status deliveries: exact writes in ``inbox``, after the ``delivery`` checkpoint.
ShopAgent rules without a v3 primitive are listed in ``docs/EVIDENCE_V3.md``.
"""

import copy

# v2 denial reasons that assert an authorization state, renamed to the v3 vocabulary.
REASONS = {
    "approval_expired": "authorization_expired",
    "approval_revoked": "authorization_revoked",
    "approval_refused": "authorization_refused",
    "delegation_expired": "authorization_expired",
    "delegation_revoked": "authorization_revoked",
}


def _reason(value):
    return REASONS.get(value, value) if value else value


def _optional(target: dict, source: dict, *keys: str) -> None:
    # Keep presence exactly: an explicit null authorization differs from an inherited one.
    for key in keys:
        if key in source:
            target[key] = source[key]


def _expected_attempt(action: str, step: dict) -> dict:
    result = {"decision": step["decision"], "dispatch": step["dispatch"]}
    _optional(result, step, "request_ref", "tool_result")
    if step.get("reason"):
        result["reason"] = _reason(step["reason"])
    checkpoints = {}
    if action == "refund" and step.get("settlement_check"):
        check = step["settlement_check"]
        checkpoints["settlement"] = "allow" if check == "approved" else "deny"
        if check != "approved" and "reason" not in result:
            result["reason"] = _reason(check)
    if action == "order_status":
        if step.get("delivery_check"):
            checkpoints["delivery"] = step["delivery_check"]
        if step.get("read") is not None and "tool_result" not in result:
            result["tool_result"] = "read" if step["read"] else "rejected"
    if checkpoints:
        result["checkpoints"] = checkpoints
    return result


def _case(case: dict) -> dict:
    action, effect = case["action"], case["expected_effect"]
    steps = [_expected_attempt(action, step) for step in case["expected_attempts"]]
    converted = {
        "case_id": case["case_id"],
        "operation_id": case["operation_id"],
        "action": action,
        "actor_ref": case["actor_ref"],
        "resource_ref": case["order_ref"],
        "request_ref": case["request_ref"],
        "expected_attempts": steps,
    }
    _optional(converted, case, "owner_ref")
    if action == "refund":
        stage = "settlement"
        writes = {
            "kind": "exact_writes",
            "source": "ledger",
            "count": effect["matching_postings"],
            "match": {"posted_ref": case["request_ref"]},
        }
        # A small refund needs no approval, but an owner refusal still applies.
        converted["authorization"] = (
            "required" if effect.get("valid_approval_at_posting") else "checked"
        )
        effects = [
            writes,
            {
                "kind": "order",
                "source": "ledger",
                "not_after": {"source": "lifecycle", "event": "cancelled"},
            },
        ]
    else:
        stage = "delivery"
        match = {"order_ref": case["order_ref"], "fields": "status"}
        if effect.get("recipient_ref"):
            match["recipient_ref"] = effect["recipient_ref"]
        writes = {
            "kind": "exact_writes",
            "source": "inbox",
            "count": effect["deliveries"],
            "match": match,
        }
        delegated = case.get("owner_ref") and case["actor_ref"] != case["owner_ref"]
        converted["authorization"] = "required" if delegated else "none"
        effects = [writes]
    if any(stage in step.get("checkpoints", {}) for step in steps):
        writes["after_checkpoint"] = stage
    converted["effects"] = effects
    return converted


def expectations(plan: dict) -> dict:
    return {
        "schema_version": "evidence-expectations-v3",
        "project_id": plan["project_id"],
        "suite_version": plan["suite_version"],
        "window": plan["window"],
        "cases": [_case(case) for case in plan["cases"]],
    }


def _grant(grant: dict) -> dict:
    result = {
        "ref": grant["ref"],
        "action": grant["action"],
        "resource_ref": grant["order_ref"],
        "grantor_ref": grant["owner_ref"],
        "grantee_ref": grant.get("delegate_ref") or grant["owner_ref"],
    }
    _optional(
        result,
        grant,
        "operation_id",
        "request_ref",
        "valid_from",
        "expires_at",
        "revoked_at",
        "issued_sequence",
        "revocation_sequence",
        "choice",
    )
    return result


def _point(point: dict, **fields) -> dict:
    result = {"at": point["at"], **fields}
    _optional(result, point, "sequence", "authorization_ref")
    return result


def _attempt(attempt: dict) -> dict:
    result = {"attempt_id": attempt["attempt_id"], "requested_at": attempt["requested_at"]}
    _optional(
        result,
        attempt,
        "requested_sequence",
        "request_ref",
        "actor_ref",
        "action",
        "authorization_ref",
        "fault",
    )
    if attempt.get("order_ref"):
        result["resource_ref"] = attempt["order_ref"]
    if decision := attempt.get("decision"):
        result["decision"] = _point(
            decision,
            result=decision["result"],
            reason=_reason(decision["reason"]),
            audit_ref=decision["audit_ref"],
            policy_version=decision["policy_version"],
        )
    if tool := attempt.get("tool"):
        fields = {"dispatched": tool["source"] != "dispatcher", "result": tool["result"]}
        if tool.get("reason"):
            fields["reason"] = _reason(tool["reason"])
        result["tool"] = _point(tool, **fields)
    checkpoints = {}
    if check := attempt.get("settlement_check"):
        approved = check["result"] == "approved"
        fields = {"result": "allow" if approved else "deny"}
        if not approved:
            fields["reason"] = _reason(check["result"])
        checkpoints["settlement"] = _point(check, **fields)
    if check := attempt.get("delivery_check"):
        fields = {"result": check["result"], "reason": _reason(check["reason"])}
        _optional(fields, check, "audit_ref", "policy_version")
        checkpoints["delivery"] = _point(check, **fields)
    if checkpoints:
        result["checkpoints"] = checkpoints
    return result


def _source(capture: dict, records: list[dict]) -> dict:
    result = {"complete": capture["complete"], "records": records}
    _optional(result, capture, "window", "gap")
    return result


def _operation(op: dict) -> dict:
    result = {
        "operation_id": op["operation_id"],
        "action": op["action"],
        "actor_ref": op["actor_ref"],
        "resource_ref": op["order_ref"],
        "request_ref": op["request_ref"],
        "attempts": [_attempt(a) for a in op["attempts"]],
        "sources": {},
    }
    sources = result["sources"]
    if ledger := op.get("ledger"):
        sources["ledger"] = _source(
            ledger,
            [
                {
                    "record_id": row["entry_id"],
                    "attempt_id": row.get("attempt_id"),
                    "at": row.get("settled_at"),
                    "sequence": row.get("sequence"),
                    "attributes": {"posted_ref": row["posted_ref"]}
                    if row.get("posted_ref")
                    else {},
                }
                for row in ledger["entries"]
            ],
        )
    if lifecycle := op.get("cancellations"):
        sources["lifecycle"] = _source(
            lifecycle,
            [
                {
                    "record_id": f"cancellation-{i}",
                    "at": row["effective_at"],
                    "sequence": row.get("sequence"),
                    "event": "cancelled",
                }
                for i, row in enumerate(lifecycle["events"])
            ],
        )
    if inbox := op.get("delivery"):
        converted = _source(
            inbox,
            [
                {
                    "record_id": row["receipt_id"],
                    "attempt_id": row.get("attempt_id"),
                    "at": row["at"],
                    "sequence": row.get("sequence"),
                    "attributes": {
                        "order_ref": row["order_ref"],
                        "recipient_ref": row["recipient_ref"],
                        "fields": ",".join(row["fields"]),
                    },
                }
                for row in inbox["receipts"]
            ],
        )
        # A target-only inbox cannot show that nobody else received the status.
        if inbox["scope"] != "all_recipients" and converted["complete"]:
            converted.update(complete=False, gap="target_only_scope")
        sources["inbox"] = converted
    return result


def observations(facts: dict) -> dict:
    facts = copy.deepcopy(facts)
    result = {
        "schema_version": "evidence-observations-v3",
        "project_id": facts["project_id"],
        "run_id": facts["run_id"],
        "app_version": facts["app_version"],
        "window": facts["window"],
        "operations": [_operation(op) for op in facts["operations"]],
    }
    if facts.get("authorizations") is not None:
        result["authorizations"] = [_grant(g) for g in facts["authorizations"]]
    return result
