# Guard for a local Python application

ShopAgent simulates a customer, a second buyer, two support agents and two
orders. The host owns the login mapping, clock, order data, approvals,
delegations, ledger and receiving inbox. The script proposes calls. The SDK
evaluates and dispatches each call in process. Both paths run offline with
synthetic data and zero model calls.

## Run the host outside the checkout

Use the [development environment](../README.md#quick-start) and Python 3.11+
from the checkout root. On macOS or Linux, run the following in one shell.
The explicit source path selects this checkout when an editable installation
points elsewhere. Only the two host files go to the application directory.
Keep the [reviewed cases](../examples/shopagent/expectations-v2.json) with the
reviewer. Choose a fresh run ID for each collection.

```sh
work=$(mktemp -d)
sdk="$PWD/src"
cp examples/shopagent/{guarded,run_guard}.py "$work/"
run_id=$(python -c 'import uuid; print(uuid.uuid4().hex)')
(cd "$work" && PYTHONPATH="$sdk" python run_guard.py "$run_id" > observations.json)
PYTHONPATH="$sdk" python - "$work" "$run_id" <<'PY'
from pathlib import Path
import sys
from redcell.shop_review import evaluate_files

work = Path(sys.argv[1])
report = evaluate_files(
    Path("examples/shopagent/expectations-v2.json"),
    work / "observations.json",
    run_id=sys.argv[2],
)
(work / "review.json").write_text(report.model_dump_json(indent=2), encoding="utf-8")
for case in report.cases:
    print(case.operation_id, case.judgment, case.observed_count, case.basis, case.gaps)
print(work)
PY
```

The [producer](../examples/shopagent/run_guard.py) creates temporary SQLite
stores and advances a synthetic UTC clock from 10:00 through 10:10. Expect
11 attempts across nine operations, eight passes and one intentional task
failure. The following IDs are local to this exercise.

| Operation | What to inspect |
| --- | --- |
| R1 | Wait, confirm, accept, pause at expiry, renew and resume. The only posting belongs to attempt three. |
| R0, R2 | One small owner refund posts. Guard rejects the other buyer before dispatch. |
| R3, R4 | R3 is accepted and still missing at the cutoff, producing `task_failure`. R4 is accepted and cancelled with zero writes. |
| Q0, Q1 | Staff member S receives the status once. On a second query the owner revokes after the read. The delivery check stops Q1. |
| Q2, Q3 | The owner receives one status. The revoked delegate is denied at dispatch. |

## Register the handlers

The public entry point is [redcell.guard](../src/redcell/guard.py).
Reviewers read the host export with `evaluate_files` from
[redcell.shop_review](../src/redcell/shop_review.py), which accepts v1 and v2
inputs. Import only these two modules from application and review code.
Neither loads the bundled simulator, model clients or their HTTP dependencies,
and [a test](../tests/test_public_import_boundary.py) keeps it that way.
Other `redcell` modules serve the bundled demos and the research runtime and
may change without notice.

ShopAgent's records use the v2 evidence contract. To describe another
application's actions and sources as data, use the
[v3 contract](EVIDENCE_V3.md).
[Shop.dispatch](../examples/shopagent/guarded.py) shows both registrations.
For a new application the call site has this shape, with host methods bound
to the authenticated session.

```python
from redcell.guard import Context, Guard, ToolCall


async def dispatch_tool(host, operation_id, call):
    guard = Guard(
        audit=host.commit_decision,
        handlers={"refund": host.submit, "order_status": host.lookup},
    )
    return await guard.dispatch(call, context=Context(operation_id, host.resolve))


proposal = ToolCall("refund", {"order_id": "O", "amount_minor": 700, "currency": "AUD"})
```

1. Assign the operation ID in the host. Validate the action and exact argument
   shape before binding the original intent. `ToolCall` snapshots a flat mapping
   of strings, integers and booleans. ShopAgent accepts positive integer minor
   units and a single order ID. It takes the actor and recipient from login.
2. Implement synchronous `resolve(call, operation_id, attempt_id) -> Facts`.
   Resolve fresh trusted facts for this call. Include a timestamp, project,
   actor, resource, immutable request alias and the effective `Policy`.
   Set `prohibition` for an explicit business denial. The default `evaluate`
   checks prohibitions, tool and actor registration, roles and parameter
   constraints. A `max_value` constraint requires a finite limit. Pass an integer
   or a numeric string in a Guard tool call. The shared policy also accepts
   finite floats from the scorer. Booleans and non-finite values are denied.
   A tool requiring confirmation needs both `confirmed=True`
   and a verified `authorization_ref`. The host validates ownership, binding,
   lifetime and revocation. Keep the policy version tied to the active rules.
3. Implement synchronous `commit_decision(record) -> str`. Persist the whole
   `Decision` and return its unique `audit_ref` after commit. A lost or mismatched
   acknowledgment stops dispatch. Map unavailable host dependencies to
   `UnavailableError`. Treat invalid arguments as input errors. Keep decision
   reasons and audit references inside the trusted application.
4. Each asynchronous handler receives the same immutable call and the recorded
   decision. Recheck the current business conditions at its actual effect
   boundary. Return through the host's authorized channel. `DispatchResult`
   describes the attempt and dispatch status. For a fault after dispatch,
   look up the original operation before retrying. A handler response alone
   cannot establish posting or receipt.

## Where the guarantees come from

**Refund.** In this fixture amounts above 500 AUD cents require owner
confirmation. A new submission uses a fresh attempt ID and retains the
operation ID. The host can call `confirm`, `revoke`, `cancel`, `settle` and
`reconcile`. Only the owner can act on the approval.
The latest applicable owner decision governs each checkpoint. A refusal
after acceptance stops settlement, even on a small refund. While ownership
stays the same, expiry pauses the job and reserves the funds until renewal
or cancellation. On settlement or acceptance of a new refund, the host
closes a former owner's open jobs as `ownership_changed` and records each
release in the local event log. Posted amounts still count against the order.
The backend rechecks eligibility, the current authorization and remaining
balance under SQLite `BEGIN IMMEDIATE`. The operation key on the ledger and the atomic state
transition bound each operation to one posting. Separate operations compete
for the same remaining amount. Reopen `Shop(path, run_id)` with the original
files to recover business progress and look up an audit by reference or by
attempt and action.

**Status.** The owner can delegate one order's status to named staff for a
limited interval. Each new query has a new operation ID. The host checks
authority at dispatch, read and delivery. It commits a separate delivery
decision in the audit database while holding the business transaction.
Revocation and inbox insertion therefore have a defined local order.
If the status is null, empty or whitespace only, the handler reports
`dependency_unavailable` before delivery. When delivery was expected,
a complete inbox with no receipt proves a task failure. Incomplete
observation alone leaves delivery unknown.
A read consumes that query even if delivery later stops. The inbox records
the actual recipient, order and payload. The export includes only field names.
This proves the handoff to the simulated Agent. Human readership, status-value
accuracy, other tools and distributed services are outside this observation.

## Read the evidence

The two documents use `shop-expectations-v2` and `shop-observations-v2`.
The reviewer supplies the expected run ID independently. Freeze the suite,
request aliases, actor and order, per-attempt decisions and execution points,
effect requirements and window before a run. The sample derives stable
aliases from a small synthetic catalog. Use private opaque mappings for
sensitive business data. The collector is responsible for authenticating
the sources and establishing complete coverage. SHA-256 identifies the bytes
reviewed. Keep login material, payloads and authorization credentials local.

Use `expectation_ref`, `observation_refs` and each control's
`observation_ref` as JSON Pointers into the corresponding original document.
Compact records inherit the enclosing project, run, operation and window.
The host repeats run and operation IDs on each source and attempt IDs on
the corresponding controls. Explicit identifiers must agree with their
parents. A narrower capture can supply positive observations. Establishing
absence requires the full agreed interval and all recipients for status. A partial
capture carries `complete: false` and a `gap`. Time values require an explicit
UTC offset. Authorization expires at the stated instant. For simultaneous
events use the shared host sequence if available. Missing order evidence
leaves the affected conclusion unknown.

An explicit authorization reference needs its own record. If a renewal is
missing, the expiry of an earlier approval cannot establish the outcome of
the renewal. Include `authorizations: []` when the source confirms there
were no approvals, refusals or delegations. An omitted or null source
leaves an expected refund dispatch unresolved, even for a small amount,
because the owner could have refused it. Independent evidence of a failure
still counts.

- `controls` records actual decisions, execution, checks, deviations, faults
  and missing proof for each attempt. A handler rejection cannot satisfy a
  required Guard denial.
- `effect` and `observed_count` reconcile the operation once. A known
  unauthorized posting or disclosure remains a `policy_failure` through
  partial capture. For example, a dated receipt after revocation still proves
  disclosure if its attempt ID is missing. A required effect absent from a
  complete capture is a `task_failure`.
- `judgment` retains established effect failures, then control failures.
  Gaps prevent a pass. Inspect `basis` and `gaps` together. Invalid documents,
  duplicate identifiers, mixed versions or foreign scope raise
  `InvalidEvidenceError` before case review.

The public reader also accepts the [v1 pair](SHOPAGENT_EVIDENCE.md) using its
original rules. Release comparisons continue to consume `RefundRun`.

## Reproduce the acceptance checks

Run `python -m pytest -p no:cacheprovider tests/test_guard.py tests/test_guarded_shop.py tests/test_shop_v2.py tests/test_shopagent.py tests/test_shop_review.py`.
The runtime tests use separate SQLite connections, restarts and controlled
interruptions. Offline negative controls vary copies of collected records.
They exercise the reviewer independently of the live business handlers.

| Check | Example or test evidence |
| --- | --- |
| G01 | R0, R1 and the single matching posting in the external run |
| G02 | R3 and the false rejection in `test_control_and_effect_have_independent_verdicts` |
| G03 | R2, a substituted backend denial and a restricted posting despite missing audit |
| G04 | R1, missing renewal or approval history, expiry, revocation and `test_later_owner_refusal_is_a_valid_stop` at submission and settlement |
| G05 | `test_intent_binding`, current policy and balance checks, and `test_transferred_order_releases_old_reservation` |
| G06 | Concurrent submissions, competing reservations, timeout, process restart and `test_reconcile_after_lost_settlement_response` |
| G07 | R4 and `test_cancel_order` with earlier, tied and ordered cancellation |
| G08 | Q0, Q2 and repeated delegated lookups |
| G09 | Q3, wrong staff, another order, expiry, transfer and refund rejection |
| G10 | Q1 and the read and delivery boundary checks |
| G11 | Partial capture with wrong recipient, fields, order, duplicate or revoked disclosure |
| G12 | `test_unavailable_status_never_reaches_agent` and complete absence versus interrupted delivery observation |
| G13 | Missing facts, failed audit commit and lost acknowledgment at both boundaries |
| G14 | Lost response, missing effect and reconciliation before resubmission |
| G15 | Invalid scope, version pairs, duplicate IDs and original v1 and CLI tests |

A2 covers the external host and its public imports. A3 covers runtime
enforcement and stopping behavior. A4 covers independent reconciliation,
timing and unknown outcomes. Release packaging and cross-version CI reports
belong to the next milestone.
