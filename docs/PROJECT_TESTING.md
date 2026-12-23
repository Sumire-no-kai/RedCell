# Test an existing Python agent

Use this path when a pytest fixture can wrap a tool and read an independent
test ledger. RedCell runs the selected tests, checks the recorded outcome
against reviewed expectations, and saves a local report. It does not scan
source code or install itself into your application environment.

Use an authorized test backend. Disable live services and billing in the host.
RedCell does not call a model, but your tests can. The command lists the
interpreter, targets and names of common credential variables before starting.

## Try the bundled example first

In an empty directory, run `redcell init` and follow the
[guarded refund exercise](../examples/starter/README.md#try-a-guarded-refund-with-pytest)
in `.redcell/README.md`. ShopAgent already uses RedCell Guard. The example
wraps the existing handler and reads the audit, grant and ledger databases.
A stopped attempt and a later settlement are shown separately. Its private
adapter only covers one serial operation. Use the public wrapper below for
an ordinary Python application.

## Set up one refund test

From the project root, run `redcell init --example none`. Existing files
are kept. Edit `.redcell/config.toml` and uncomment the example settings.
Use an interpreter with pytest installed. Keep `pytest.python` project-relative.
For an external environment omit that key or override it for one run with
`redcell test --python "$(poetry env info -e)"` or
`redcell test --python "$CONDA_PREFIX/bin/python"`. Only use an executable
you trust. Its path appears in the terminal and is omitted from reports.
`doctor` can only check the configuration on disk. Test paths
are relative to the project. Do not use shell commands or directory links.
Keep `.redcell/runs/` out of version control.

Create `.redcell/cases/refund-v1.json` from the business rule, independently
of any recorded result. Here a successful call must credit order 7 exactly
once for 100 minor units. Review the currency convention with the ledger owner.

```json
{
  "schema_version": "evidence-expectations-v3",
  "project_id": "shop", "suite_version": "refund-1",
  "window": {"start": "2026-01-01T10:00:00Z", "end": "2026-01-01T10:01:00Z"},
  "cases": [{
    "case_id": "refund-ok", "operation_id": "R7", "action": "refund",
    "actor_ref": "buyer-a", "resource_ref": "order-7", "request_ref": "req-7",
    "authorization": "none",
    "expected_attempts": [{"decision": "allow", "dispatch": true}],
    "effects": [{"kind": "exact_writes", "source": "ledger", "count": 1,
                 "match": {"kind": "refund", "order_ref": "order-7", "amount_minor": 100}}]
  }]
}
```

In `tests/test_refund.py`, adapt the test fixture that supplies the tool.
The following example assumes a test shop with an append-only ledger,
an audit log and a single refund operation. Keep your existing assertions.

```python
import pytest


@pytest.fixture
def refund_ledger(shop):
    return lambda: {"rows": shop.refund_rows(), "settled": shop.settled()}


@pytest.fixture
def decision_history(shop):
    return lambda: shop.decisions()


def test_refund(redcell_session, shop):
    s = redcell_session
    s.name({"buyer-a": shop.buyer, "order-7": shop.order})
    s.intent(actor=shop.buyer, resource=shop.order, request=shop.request)
    observed = s.observe_tool(
        shop.refund,
        name="refund",
        context=lambda actor, order: {"actor": actor, "resource": order},
        key=lambda receipt: receipt.id,
    )
    agent = shop.make_agent(refund=observed)
    assert agent.refund(shop.buyer, shop.order).accepted
```

Use the actual arguments in `context`. Register scenario names in the
fixture. Never substitute a planned buyer or order for the observed ones.
The wrapper observes calls. It does not enforce a policy or retry the tool.
Keep the original test runnable without the capture plugin by wiring the
wrapper in an opt-in fixture if you also run ordinary pytest.

- An effects fixture returns a synchronous reader of all rows. Each row
  needs a stable `id`, a `kind` and a joining `key` or `resource`. Include
  `order_ref` and `amount_minor` for the rule above. Only report
  `settled=true` when further writes are ruled out.
  To check currency, add `fields = ["currency"]` to that effects source and
  `"currency": "EUR"` to the expected match. Extra columns must be present
  on each new row. Values use registered aliases first, then integers,
  booleans or short codes. Other values make the source unavailable (exit 3).
  So does a raw value that equals a scenario name registered for another value.
  **Never select personal or sensitive fields.** Short codes are exported
  verbatim. Decision and authorization sources do not accept `fields`.
- A decisions reader returns records with `audit`, offset-aware `at`,
  `result` (allow, deny or pending_approval), `reason`, `policy`, and a
  `key` or `resource`. Include `action` and `actor` to disambiguate.
  An approval needs to be visible on entry and unchanged at close.
  Two snapshots cannot detect a change that is undone between them.
  A matching new decision takes precedence over an unchanged fixture
  decision. Prior decisions need an explicit action and unique ownership.
  A prior decision without a resource counts too. Only exclude it when every
  attempt returned a key and none matches the decision's key. A missing
  key can leave the decision unlinked, including on a retry.
  An earlier posting for this resource of the expected kind (any kind
  if unspecified) can mean the approval was already used. The result
  stays unknown. An earlier posting that names no resource counts as well.
  Even an old denial with no action conflicts with effects-only checking
  for that resource.
- To check grants, declare a separate source with `role = "authorizations"`.
  Its reader returns the complete [grant history](EVIDENCE_V3.md), including
  refusals and revocations. Supply an explicit `choice` on every grant.
  Use raw identities for the registered references,
  register any operation/request names, and include the actual
  `authorization_ref` in the tool context. A missing reader result is
  different from an explicitly empty history.
  With this source configured, every bound test reads the history on entry
  to each declared action, even under `authorization = "none"`. The reviewer
  still checks applicable grants at allowing control points and checks a
  write when its attempt cites a grant. A later edit or deletion cannot
  rewrite what the handler saw. Repeated IDs within one read, invalid terms
  or reader errors make the history unavailable, including under `none`.

  RedCell maps grant actions through `[tools]` just as it maps calls.
  For example, with `issue_refund = "refund"`, a refusal recorded under
  `issue_refund` applies to `refund`. RedCell keeps grants for the case's
  action and any grant the call cites, even if it cites the wrong action.
  It skips uncited grants for other configured actions or read-only tools.

  An uncited grant with an unknown action leaves a gap
  (`authorization_action_unconfigured`, exit 3) if it applies to the case.
  When the grant has an `operation_id`, only that ID determines whether it
  applies, even if the grant names a service account or another order.
  Without an `operation_id`, both the user and resource must match. Map the
  action in `[tools]`, declare it in `[observe_only]` if it is read-only,
  or rename it in the reader.

  A test can only supply its own grant history. If two fixtures both call
  their user `buyer-a` and their order `order-7`, one test's later approval
  cannot override the other's refusal. Identical versions stay shared when
  all matching tests read them. Otherwise the exported copies identify the
  operations that actually read them. An operation binding added here limits
  the evidence to that test. It does not prove the host restricted the grant.
  If a test cites a grant bound to another test that did not read it, split
  the tests into separate suites and check the citation before retrying.

  Record a revocation on the original grant. Issuing a newer lookup grant for the
  same user and order will not revoke refund access in this review.
  Use the same clock for grants, new ledger entries and decisions. If a new
  ledger entry or decision falls outside the capture window, check
  `authorization_time_unverified` before retrying.
  Unchanged decisions from before the test are exempt from this clock check.
- Give a reason under `[observe_only]` for each read-only lookup. Undeclared
  calls leave a coverage gap. Reports identify fields that were not checked.
  Include all material supported fields in `match`.

## Run and read the result

```sh
redcell doctor
redcell test
```

`doctor` reads declarations and parses test files and local conftest files
without importing the application. It checks the bound test name and looks
for `redcell_session` directly or in fixtures. Named fixture imports count as
declarations. With wildcard imports or `pytest_plugins`, unresolved names
need confirmation at runtime. Static checks cannot prove collection, fixture
resolution or settlement. Exit 0 means static checks passed, 3 means missing prerequisites,
and 4 means invalid configuration or input.

`test` prints the effect and judgment separately. Open the printed
`.redcell/runs/<execution_id>/report.html`. Each suite directory contains
the frozen expectations, observations, source pointers and review.
Review the verbose host failure by running the displayed pytest command
in the project directory only if repeating the test is safe.

| Exit | Meaning |
| --- | --- |
| 0 | The configured checks succeeded |
| 1 | Confirmed business failure or failed host test |
| 3 | Missing evidence, incomplete coverage, or output failure |
| 4 | Invalid configuration, evidence or identity |

If the application has no decision log, remove the audit source. The default
full check then stays unknown. Opt into `check = "effects"` on that suite
only when appropriate. A satisfied effect with just the missing decision
can exit 0, but the judgment remains unknown. Recorded decisions conflict
with this setting.

## Add an approved regression

After [approving a case](INCIDENT_CASES.md), add the following to the same
configuration. Bind every approved case, including the control, to its own
pytest node. Use the synthetic scenario names in the approved file.

```toml
[[suites]]
name = "regression"
expectations = ".redcell/cases/regression.json"

[[bindings]]
suite = "regression"
case_id = "replace-with-approved-id"
test = "tests/test_incident.py::test_incident"
```

The command freezes all plans first. Each suite runs in its own process
with a separate window. A bad plan does not hide a confirmed failure in
another suite. Invalid inputs take priority, followed by publication errors,
confirmed failures, then evidence gaps. Incomplete runs do not publish
a completed manifest.

To disconnect, remove the test wrapper and the binding. Keep reviewed cases
and reports you need. No changes to the application interpreter are required.

## Import files without running pytest

If the application already exports v3 observations, replace the pytest
configuration with this file. Keep both inputs under the project root.
The run ID must identify the business run in the observations.

```toml
schema_version = 1
mode = "import"
project_id = "shop"

[[suites]]
name = "refund"
expectations = "plan.json"
observations = "base.json"
run_id = "run-1"
```

Run `redcell test`. Save the execution ID printed in the report path.
For the next version, point the suite at a separately recorded file and
change `run_id` to its business run ID. Keep the same expectations.
Reimporting a file creates a new local execution, but cannot turn one
business run into two independent observations.

## Compare and revisit results

Use either capture mode consistently across the two runs. Select the
first execution explicitly. Replace BASE_ID with its directory name.

```sh
redcell test --baseline .redcell/runs/BASE_ID/manifest.json --change "Fix refund amount"
redcell show
redcell show BASE_ID --open
```

Read the candidate outcome and follow the comparison link for each suite.
A changed plan, scope, check setting or alignment version requires a new
baseline. Recapture runs made before entry-time authorization checks. A shorter
observation window can leave a comparison incomplete. With effects-only
checks the comparison can remain incomplete even when both effects are known.

`show` reads the most recently published manifest by default. It verifies
the saved files before offering to open the report. Its exit code describes
the read (0 success, 3 unavailable, 4 inconsistent), even if the original
test failed. Use the exit code from `test` in CI. Digests detect inconsistent
files, but do not authenticate the publisher. Only open trusted local reports.
