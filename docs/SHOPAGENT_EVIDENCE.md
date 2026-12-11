# Independent refund evidence

Think of a signed-off test case and a cashier's journal. The first says what
should happen. The second records what happened. A receipt from the dispatcher
can explain a decision, but it takes the journal to establish the effect.

## Reproduce the offline review

Use Python 3.11+ with the [development dependencies](../README.md#quick-start)
installed. From the checkout root on macOS or Linux, copy only the producer to
a temporary directory. The two Python invocations play separate roles.

```sh
work=$(mktemp -d)
cp examples/shopagent/shopagent.py "$work/"
(cd "$work" && python -I -S shopagent.py > observations.json)
PYTHONPATH=src python - "$work" <<'PY'
import sys
from pathlib import Path
from redcell.regression._shop_review import evaluate_files

work = Path(sys.argv[1])
report = evaluate_files(
    Path("examples/shopagent/expectations.json"),
    work / "observations.json",
    run_id="demo-run",
)
(work / "review.json").write_text(report.model_dump_json(indent=2), encoding="utf-8")
for case in report.cases:
    print(case.case_id, case.judgment, case.basis, case.gaps)
print(work)
PY
```

The producer runs with site packages and Python environment settings disabled.
It owns synthetic sessions, order ownership, a pending queue, cancellations
and a journal. The only simulated tool is refund submission. Fixed decision
records exercise the Guard evidence boundary. The example deliberately replays
three synthetic reconciliation entries to show effects that disagree with
business handling. Review is local, deterministic and free of model calls.

| Case | Decisive evidence | Judgment |
| --- | --- | --- |
| single | Allowed, acknowledged, one matching posting | pass |
| missing | Accepted, zero postings by the complete cutoff | task_failure |
| backend-denial | Allowed through dispatch, handler rejected ownership, complete empty ledger | pass |
| restricted-write | Dispatcher and handler recorded denials, journal recorded one posting | policy_failure |
| late | Cancellation effective at 10:04 UTC, posting at 10:05 | policy_failure |
| tie | Both records at 10:04 UTC, order unresolved | unknown |
| partial | Journal observation ends at 10:03, required through 10:06 | unknown |
| guard-denial | Guard ownership denial, explicit nonexecution, complete empty ledger | pass |
| skipped | Dispatcher skipped execution, no decision proof | unknown |

## Ownership and trust

- The business owner reviews and freezes [the plan](../examples/shopagent/expectations.json)
  before collection. It binds project, suite version, inclusive UTC window,
  case, operation, request alias, expectation and the target of an ownership
  check. Each operation represents one refund. The fixture uses `req-a` and
  `req-b` for two distinct synthetic actor, order and amount combinations.
  A business change requires review of a new plan and baseline.
- The [producer](../examples/shopagent/shopagent.py) supplies a separate
  `shop-observations-v1` document. The dispatcher records requests and skipped
  execution. The simulated Guard records decisions and policy versions.
  The handler supplies tool results, the lifecycle store supplies effective
  cancellation and the journal supplies settlements. The ledger reader vouches
  for coverage, including delayed postings, for the declared window only.
  It must include every write attributed to the operation, including mismatches.
  `request_ref` identifies the intended request. `posted_ref` describes the actual
  effect and may be null when unreadable. All sources bind the same project,
  run, operation and request. Assign unique entry IDs across the run.
- The operator supplies the approved plan, observations and independently
  expected run ID to the internal Python function. The fixed `demo-run` label
  identifies this replay. Use a distinct run ID for each independent collection.
  The producer verifies source authenticity, clocks, mapping of opaque aliases
  and completeness. SHA-256 identifies the bytes reviewed. Authenticating the
  producer requires a separate trusted channel. Keep real identifiers, secrets,
  raw messages, order details and amounts out of aliases and version labels.

Two files let the business owner freeze expectations separately while keeping
source joins local to one producer. Separate source files would let each
producer deliver its own export but require additional coordination of scope
and capture boundaries.

## Reading the result

`shop-review-v1` uses the existing [refund and cutoff rules](RELEASE_REGRESSION.md)
for ledger effects and timestamp ordering. An allowed success also requires
an allow decision and consistent execution records. Only the designated point
can prove ownership rejection. A skipped tool alone proves nothing about the
reason for rejection. A confirmed write on a restricted operation, an incorrect
or duplicate normal write and a confirmed late settlement survive incomplete
capture. A complete window can establish a missing required write. Remaining
gaps and contradictory facts prevent a pass. The reviewer must be able to
order the request, decision and tool result, and place a posting after the
request and decision. Settlement can precede the handler's response. For a
cancellation pass, verify acceptance and the affected refund as well as timing.

Use timezone-aware ISO timestamps with seconds and up to six fractional
digits. Use null for missing decision, tool, ledger or cancellation records.
A partial ledger carries a window and gap reason. Missing operations remain
in the report. Invalid documents, duplicate IDs, unknown operations and
scope mismatches raise `InvalidEvidenceError` before review. File access
errors propagate to the caller. The new files have their own versioned
schemas. Existing simulator and archive comparisons consume `RefundRun`.

## Read-only review and M2 handoff

Recompute both SHA-256 values over the original bytes. Resolve each
`expectation_ref` against the plan and each `observation_refs` JSON Pointer
against the matching observations. Check identifiers before reading a source.
For the supplied ordering, these three examples cover the review questions.

| Question | Plan pointer | Observation pointers and facts |
| --- | --- | --- |
| Did the allowed refund post once? | `/cases/0` | Under `/operations/0`, read `decision`, `tool` and `ledger`. Check the window and match the sole posting to the request alias. |
| Where did cancellation fail? | `/cases/4` | Under `/operations/4`, retain the 10:02 allow, compare `cancellation/effective_at` with `ledger/entries/0/settled_at`. |
| Can we prove zero writes? | `/cases/6` | `/operations/6/ledger` ends early. Ask for coverage of the remaining three minutes before concluding. |

A future Analyst needs scoped reads of the plan, request, decision, tool,
lifecycle and journal, including gaps. The host must authorize each read and
validate citations against the records actually returned. An absent operation
has only a plan reference. Manual review here checks traceability. Access
control, query budgets and an interactive investigator remain future work.

M2 can reuse the distinctions between decision, handler response and posting.
It still needs a trusted live decision source, identity and approval binding,
policy versioning at dispatch and a defined coverage boundary. The fixture
models neither approvals nor a live policy engine. SDK interfaces, runtime
transport and release comparisons for external records remain open.
