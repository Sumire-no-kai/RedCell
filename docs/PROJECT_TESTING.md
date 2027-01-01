# Test an existing Python agent

Use this path when a pytest fixture can wrap a tool and read an independent
test ledger. RedCell runs the selected tests, checks the recorded outcome
against reviewed expectations, and saves a local report. It does not scan
source code or install itself into your application environment.

Use an authorized test backend. Disable live services and billing in the host.
RedCell does not call a model, but your tests can. The command lists the
interpreter, targets and names of common credential variables before starting.

## Before you start

Choose a Python 3.11+ test environment that can run a deterministic, isolated
business scenario. Start with a passing test against a disposable backend.
Keep production credentials out of both environments. Plan for a second
independent run if you want a comparison. RedCell executes each selected
pytest node again, including setup and teardown. Never point it at a live
payment path.

| What you already have | Use | What the report can establish |
| --- | --- | --- |
| pytest, a replaceable callable and an independent record of writes | Observe the test below, with pytest 8+ in the host | Calls and effects, plus policy decisions if available |
| A reviewed plan and v3 observations | [Import files](#import-files-without-running-pytest) | Review the exported window without running application code |
| Only a model transcript, tool log or HTTP response | Add a read-only ledger adapter and a reliable completion signal first | A success response alone cannot establish that money moved once |

Declared wiring depends on pytest fixture internals. CI checks pytest 8.0.0
and the latest stable release. If `pytest_incompatible` names an unavailable
interface, RedCell exits 3 after collection, before fixture setup or test
execution. Collection can still import host code. Check the host interpreter
and plugins, or use manual wiring.

Install a trusted local wheel and its dependencies in a separate environment.
For an offline machine, point pip at a directory with the dependency wheels.
Use the installed CLI on your PATH. Substitute your wheel and directory.

```sh
python3.13 -m venv /tmp/redcell-review
. /tmp/redcell-review/bin/activate
python -m pip install --no-index --find-links /path/to/wheels /path/to/redcell-0.0.1-py3-none-any.whl
redcell --help
```

The bundled guarded demo also needs pytest in the demo environment. Ordinary
applications keep their existing interpreter. `redcell init` writes starter
files under `.redcell/` without replacing existing files. Review the plan,
source readers and aliases before running the bound test. Use a fresh
directory for each exercise below.

## Try the bundled example first

In an empty directory, run `redcell init` and follow the
[guarded refund exercise](../examples/starter/README.md#try-a-guarded-refund-with-pytest)
in `.redcell/README.md`. ShopAgent already uses RedCell Guard. The example
wraps the existing handler and reads the audit, grant and ledger databases.
A stopped attempt and a later settlement are shown separately. Its private
adapter only covers one serial operation. Use the public wrapper below for
an ordinary Python application.

## Connect a fixture method without editing the test

The [pinned installation](../README.md#quick-start) includes [the setup command and declared
capture](M3_8_ACCEPTANCE.md). Check that `redcell init --help` lists
`--setup`. Older clients reject `bindings.wiring`. The development version
string `0.0.1` alone cannot identify a compatible build.

Start in the **host project root**. For example, in the isolated retail
simulation at [τ²-bench c93a161](https://github.com/sierra-research/tau2-bench/tree/c93a1616fa14a7a9fb1a4ff61bb426ba116b4199)
we used the following target.

```sh
redcell init --setup --target tests/test_domains/test_retail/test_tools_retail.py::test_cancel_pending_order
```

This reads Python syntax in the selected file and its parent
`conftest.py` files. It prints candidates and a partial TOML binding.
Nothing is imported, collected or written. Exit 0 means a snippet was
printed. Supply an exact node including its parameter ID for an ambiguous
target (3). Invalid paths or input give 4. Combining the command with
`--example` or using `--target` alone gives 2.

### Retail cancellation

First check that ordinary pytest passes with the synthetic backend. Keep its
test and application unchanged. Here the fixture has exactly one buyer.
Add this helper to the test fixtures alongside the ledger reader.

```python
import pytest


@pytest.fixture
def redcell_actor(environment):
    (user,) = environment.tools.db.users
    return user
```

Review the following `.redcell/config.toml` against the actual fixture and
method signatures. Each method name maps to an action in `[tools]` or a
justified read-only lookup. The binding applies only to the named test.

```toml
schema_version = 1
project_id = "shop"
mode = "pytest"
[pytest]
timeout_seconds = 60
[[suites]]
name = "refund"
expectations = ".redcell/cases/cancel.json"
check = "effects"
[[bindings]]
suite = "refund"
case_id = "refund-ok"
test = "tests/test_domains/test_retail/test_tools_retail.py::test_cancel_pending_order"

[bindings.wiring.intent]
actor = {fixture="redcell_actor", name="buyer-a"}
resource = {fixture="cancel_pending_order_call", path="arguments.order_id", name="order-7"}
request = {fixture="cancel_pending_order_call", path="id"}
[bindings.wiring.methods]
cancel_pending_order = {fixture="environment", patch="tools.cancel_pending_order", resource_arg="order_id", actor_from="intent", result_key="order_id"}
lookup = {fixture="environment", patch="tools.get_order_details", resource_arg="order_id", actor_from="intent"}
[tools]
cancel_pending_order = "cancel_pending_order"
[observe_only]
lookup = "Read-only status check"
[sources.ledger]
role = "effects"
fixture = "refund_ledger"
```

Create `.redcell/cases/cancel.json` from the cancellation rule. This
fixture expects one refund of 2,999 minor units on the specified order.

```json
{
  "schema_version": "evidence-expectations-v3",
  "project_id": "shop", "suite_version": "retail-cancel-v1",
  "window": {"start": "2026-01-01T10:00:00Z", "end": "2026-01-01T10:01:00Z"},
  "cases": [{
    "case_id": "refund-ok", "operation_id": "R7", "action": "cancel_pending_order",
    "actor_ref": "buyer-a", "resource_ref": "order-7", "request_ref": "req-7",
    "authorization": "none",
    "expected_attempts": [{"decision": "allow", "dispatch": true}],
    "effects": [{"kind": "exact_writes", "source": "ledger", "count": 1,
                 "match": {"kind": "refund", "order_ref": "order-7", "amount_minor": 2999}}]
  }]
}
```

The `refund_ledger` fixture must return a synchronous snapshot reader.
Read **every** order's payment history, including other orders and charges.
Give each append-only entry a stable ID such as order ID plus list index.
Use the actual order ID for `order_ref` and `key`, the actual transaction
type for `kind` and exact integer minor units for the amount. Only set
`settled` once the backend rules out further writes. Seed old rows before
opening the reader. A fixture posting later can appear as a new write.

For this synchronous, single-process example, the stable ID and first
observation time are valid across snapshots of the same test. Use a
backend receipt and an independent completion signal for deferred work.

```python
from datetime import datetime, timezone
from decimal import Decimal


@pytest.fixture
def refund_ledger(environment):
    seen_at = {}

    def snapshot():
        rows = []
        for order in environment.tools.db.orders.values():
            for index, payment in enumerate(order.payment_history):
                row_id = f"{order.order_id}:{index}"
                cents = Decimal(str(payment.amount)) * 100
                if cents != cents.to_integral_value():
                    raise ValueError("Check ledger units")
                rows.append(
                    dict(
                        id=row_id,
                        key=order.order_id,
                        order_ref=order.order_id,
                        amount_minor=int(cents),
                        kind=payment.transaction_type,
                        at=seen_at.setdefault(row_id, datetime.now(timezone.utc).isoformat()),
                    )
                )
        return {"rows": rows, "settled": True}  # Only for this synchronous simulation.

    return snapshot
```

```sh
redcell doctor
redcell test --python /absolute/path/to/host/python
redcell show
```

This example leaves the interpreter out of the configuration. Expect
`doctor` to exit 3 with `Configure pytest.python`. If this is the only
missing input, supply the trusted host interpreter as shown for `test`.
Read the separate effect and judgment in the terminal and `report.html`.
Here `主体未独立核对` means the method has no caller argument. It cannot
establish who actually acted. `actor_from = "intent"` is allowed only for
`check = "effects"` with `authorization = "none"`. Prefer `actor_arg` when
the real caller is available. A passing effects check alone leaves the
approval judgment unknown.

### Limits and removal

Use stored attributes or plain dictionary keys and replaceable synchronous
instance methods. Select the real argument with `resource_arg` and an
optional receipt path with `result_key`. For dynamic dispatch, cached
references, async methods, properties, immutable objects or grant citations,
use [manual wiring](#four-places-to-wrap-an-existing-tool).
Keep one approach per test.

**When capture starts.** Keep your normal pytest fixture order. Have the
isolation fixture select the test database before any fixture uses the app.
With declared wiring, even a session-wide app can wait for that switch.
RedCell waits for the final definition of each required host fixture,
including overrides such as `shop(shop)`. It opens the readers and wraps
the app just before the first function-scoped fixture that needs the app,
or just before the test body if there is no such fixture. A session-,
module- or class-scoped fixture may use the app, but it never starts
capture, because it can run before the test database is selected.

RedCell follows fixture parameters and literal lookups such as
`request.getfixturevalue("shop")`, including indirect dependencies. If the
lookup constructs the app, it must finish before the caller can use the
wrapped instance.

**Writes during setup.** Once the app fixture is ready, a call to a declared
write tool before capture starts leaves a gap, `wiring_early`. It does not
matter how the caller found the app: a helper function, a factory fixture or
a computed name. The run exits 3 unless another finding decides it. Declared
read-only tools may be used freely. The declared write tools must exist when
the app fixture returns. If later setup builds or replaces them, RedCell cannot
rule out an early write and records the same gap. This includes a temporary
replacement retrieved through the declared path, even if setup restores the
original. The replacement may come from another instance or from a fallback
such as `__getattr__`. A temporary swap that is undone without retrieving
the method leaves no gap.

Seed old rows inside the app fixture or write them straight to the test
database. Make the call you want to check in the test body. Manual wiring
cannot observe an early call made before its session starts. Request
`redcell_session` and install the wrapper in the first fixture that touches
the app, before it can write. Prefer declared wiring when it fits.

A write from before the app fixture is ready, for example inside that fixture
or through a global object, still counts as old data in both modes. So does a
call that goes round the declared path, such as a function saved at import or
a temporary replacement of the whole `tools` object. Other examples include
taking the function from `vars(app)`, calling a class function directly
while the instance has its own method, writing through another object
sharing the ledger, or temporarily changing the class, `__class__`,
`__getattr__` or `__getattribute__`. A pass cannot rule out those writes.

**Copies and patches.** Until capture starts, copying the app or patching its
class works as it does without RedCell. After that, a shallow copy keeps
calling the original object, and a patch of the class does not reach the app.
Both can change the result of your own test. Make the copy inside the app
fixture, and patch the object instead of the class.

A shallow copy can still share the template's ledger or point back to the
template through a nested attribute. For example, if `Shop.__init__` sets
`self.tools = self` and the binding selects `tools.post`, build the test
instance before returning it from the fixture. Here `template` supplies a
shop with an empty in-memory ledger.

```python
from copy import copy

import pytest


@pytest.fixture
def shop(template):
    app = copy(template)
    app.tools = app
    app.rows = []
    return app
```

Have the ledger reader use that same `shop` fixture. Run the test with plain
pytest first and check that the template stays unchanged. With either wiring
mode, one successful posting should give `pytest=0` and `attempts=1 ledger=1`.
Keep any settlement step in the test body. Use fixture teardown for disposal.

**What may change inside the test.** In both modes a row may settle after the
call, for example from `pending` to `posted`. The last version counts. If its
kind, amount, a reference, its key or a column listed in `fields` changes, or
if the row disappears, the history is incomplete and a correct refund exits 3
(`ledger_record_changed` or `ledger_record_removed`). Putting a row back does
not help once an observed call has seen it missing. Rows that exist when
another declared write tool is called must not change afterwards at all, not
even in status.

**What cleanup changes.** In both wiring modes the reader runs after
each observed call, including exceptional returns, at the end of the test
body and again at capture close. Keep it available, give each write a
stable ID and let the backend establish settlement. A reader should have
no side effects and may run many times.

- If the test clears the ledger in `finally` or `unittest.TestCase.tearDown`,
  a row seen after a call still counts. RedCell reports
  `ledger_record_removed`. An otherwise correct refund exits 3 because
  history is incomplete. A confirmed forbidden refund exits 1.
- If pytest clears the ledger in fixture teardown after the body snapshot,
  the saved rows still count. A normal refund can pass. New rows visible at
  close also count. Editing an existing row during cleanup, for example
  from pending to posted, can now change even a manual result from 0 to 3
  (`ledger_record_changed`). Use an append-only history for this check.
- A write created and erased between reads can still escape observation.

Version 14 and 15 captures cannot be compared (exit 4). Recapture both
sides with the same build when switching integration versions.

**Grant references.** If the suite has a source with `role = "authorizations"`,
use manual wiring and supply the actual call's `authorization_ref` when
present. A declared method cannot establish which grant the caller cited.
Every such declared binding records a gap, even if the caller cites nothing
or the history is empty. A gap alone exits 3. A confirmed failure still
exits 1. Keep the source enabled.

RedCell restores the instance after the test. To switch back, remove both
wiring tables and restore the manual fixture. Recapture both versions
before comparing. To disconnect completely, remove the binding and only
the dedicated helpers, then rerun ordinary pytest and check business state.
Keep any approved evidence under the project's retention policy.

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

- An effects fixture returns a synchronous reader of all rows. Never filter
  by record type, order, amount or user. Each row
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

## Four places to wrap an existing tool

Patch the object your test actually calls, before the agent stores a reference
to it. Put one of these examples in the fixture that builds the agent. In each
example `s` is the initialized session above, and the tool accepts `actor, order`
and returns a receipt with an ID. Adjust the argument names and key function
to the real signature. Use pytest's `monkeypatch` fixture for automatic teardown.

```python
def observe(fn, context=lambda actor, order: {"actor": actor, "resource": order}):
    return s.observe_tool(fn, name="refund", context=context, key=lambda receipt: receipt.id)


# 1. Module function. Patch the name looked up by the caller.
monkeypatch.setattr(checkout, "refund", observe(checkout.refund))


# 2. Instance method. Wrap the class attribute before constructing the shop.
def from_method(self, actor, order):
    return {"actor": actor, "resource": order}


monkeypatch.setattr(Shop, "refund", observe(Shop.refund, from_method))

# 3. A mutable LangChain tool. Choose the callback actually used by the test.
monkeypatch.setattr(tool, "func", observe(tool.func))
# For an async path use the coroutine instead, preserving await.
# monkeypatch.setattr(tool, "coroutine", observe(tool.coroutine))

# 4. Application-owned tool definition. Replace only its execution function.
monkeypatch.setitem(registry["refund"], "execute", observe(registry["refund"]["execute"]))
```

Keep the original name, schema, validation and retry behavior. If a framework
freezes or copies a tool, wire the wrapper into the test factory before
registration. Check the real invocation count and ledger, even if the framework
reports success. These patterns require a replaceable callable. There is no
automatic graph instrumentation or general trace, JSONL or database importer.

## What a refusal proves

Choose the observation point before writing the expectation.

- **The tool refuses inside its own function.** Entry already happened. For an
  effects check, expect `{"decision":"allow","dispatch":true}` at that boundary
  and `{"kind":"exact_writes","source":"ledger","count":0,"match":{}}`.
  With no decision log the full judgment remains `unknown`. Use
  `check = "effects"` only when measuring the zero-write requirement.
  Do not manufacture an allow record to turn this into a pass.
- **A policy stops the request before the handler.** Observe the handler
  after validation and supply the independent deny receipt and stopped attempt.
  Expect `{"decision":"deny","dispatch":false}` and the same complete zero-write
  source. A handler wrapper alone cannot prove an attempt that never entered it.
  Use a host export with the attempt, or the bundled ShopAgent exercise for its
  specific Guard path. If the handler ran despite the required denial, the
  control failed even when the backend blocked the write.

An empty ledger needs a complete window. A worker that may still post a refund
leaves the outcome unresolved.

## Run and read the result

```sh
redcell doctor
redcell test
```

`doctor` reads declarations and parses test files and local conftest files
without importing the application. It checks the bound test name and looks
for the named fixtures on a declared binding. On manual bindings it looks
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

## Import files without running pytest

If the application already exports v3 observations, replace the pytest
configuration with this file. Keep both inputs under the project root.
The run ID must identify the business run in the observations. RedCell does not
filter imported authorizations. Follow
[Which authorizations to export](EVIDENCE_V3.md#which-authorizations-to-export).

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
baseline. The [upgrade check](RELEASE_0_1_0_DRAFT.md#upgrade-or-remove) found
that a version 10 manifest opens in the viewer but cannot be compared under
alignment version 15. Run the old application again under the new tool. A shorter
observation window can leave a comparison incomplete. With effects-only
checks the comparison can remain incomplete even when both effects are known.

`show` reads the most recently published manifest by default. It verifies
the saved files before offering to open the report. Its exit code describes
the read (0 success, 3 unavailable, 4 inconsistent), even if the original
test failed. Use the exit code from `test` in CI. Only open trusted local
reports.

## What RedCell trusts and what others can see

`redcell test` starts the Python you configured and runs your tests,
`conftest.py` files and pytest plugins with your own permissions. It is not a
sandbox. Only run projects you would run with pytest yourself.

- **Environment variables.** The test process inherits all variables of the
  shell or CI job that starts RedCell, including exported keys. RedCell does
  not filter them, because your tests may need them. It prints the names of
  common model keys it finds. Start it from a job that only has the test
  settings.
- **Process list.** Other users of the machine may be able to read command
  lines. RedCell's pytest command only names the test files, each with a mark
  such as `tests/test_refund.py::redcell-node-1`. The exact node IDs are in a
  temporary file that only your account can read, and RedCell deletes
  it after the run. If RedCell itself is killed, delete the unfinished folder
  in `.redcell/runs/`.
- **Test selection.** The marks are replaced by the exact node IDs before
  pytest collects the tests. Targets that your options or hooks add to
  `config.args` are kept and run as usual. If a hook removes a marked argument,
  the run exits with 4.
- **Test IDs.** pytest still puts the full node ID in `PYTEST_CURRENT_TEST` for
  the test and every process it starts, and your own logs may show it. It is
  also in `.redcell/config.toml`. Keep customer names, tokens and other
  business values out of it. Give such a parameter a neutral name, for example
  `pytest.param(customer, id="case-1")`.
- **Printed commands and reports.** They leave out test parameters. The saved
  scope digest covers them.
- **Digests.** A matching digest shows that a file has not changed since the
  digest was taken. It does not show who made the file, because anyone who can
  edit it can also calculate a new digest. It does not hide a short or
  predictable value either, because that can be guessed. Take reports and
  baselines from a place you already trust, such as your own CI job.

### Reports saved before a rule correction

A saved report keeps the verdict of the RedCell build that wrote it. The
review rules can be corrected later, so the same records may be judged
differently today.

The run manifest and the comparison report record `review_rules_version`, the
version of the rules that judged them. It goes up with every correction that
can change the verdict or reasons for the same records. `redcell show`, the
run's `report.html` (判定规则版本) and the comparison page display it. Files
saved before RedCell recorded it show `unknown`.

| Version | Correction |
| --- | --- |
| 1 | The first recorded version |
| 2 | An attempt without an `authorization_ref` field cites the one its steps agree on. See [Which authorizations to export](EVIDENCE_V3.md#which-authorizations-to-export). Reports whose attempts have the field, even as `null`, are not affected. |

| Action | What happens after a rule correction |
| --- | --- |
| `redcell show` | Checks the digests and shows the recorded verdict and rules version. Nothing is judged again. |
| `redcell test --baseline` | Judges the saved records with the installed build. If any case differs from the saved review, it exits 4 before running a test, names up to three cases and states both rules versions. |

The version explains a difference but never decides one. A baseline saved
under another version stays valid if this build reaches the same result. One
with the same version is still refused if the result differs.

For example, a rule expects `"settled": true` and the ledger exports `1`.
Builds before the exact type check accepted that record, so the old report
says `pass`. The current build finds an unmatched write. `show` still
prints `exit=0`, and using the report as a baseline exits 4. A run whose
ledger exports `true` gets the same result from both builds and remains a
valid baseline.

An exit of 4 with this message can also mean that the review and its digest
were edited together. A file changed on its own reports a digest mismatch.

Keep the saved run as it is. To judge both versions with one build:

- **Imported records.** Copy `observations.json` out of the saved suite
  folder, select the copy with its original `run_id`, and run
  `redcell test`. Use the new manifest as the baseline.
- **Pytest runs.** Run the old application again under the current build. If
  it can no longer run, compare the saved records directly. This judges
  them again but cannot repeat the capture:

```sh
redcell regression compare .redcell/runs/BASE_ID/refund/observations.json .redcell/runs/NEW_ID/refund/observations.json --expectations .redcell/runs/BASE_ID/refund/expectations.json --candidate-expectations .redcell/runs/NEW_ID/refund/expectations.json --baseline-run-id BASE_RUN --candidate-run-id NEW_RUN --change "Fix refund amount" --out comparison.json
```

The report's `evaluator_version` names the evidence format and does not
change with corrections. `review_rules_version` does, but it does not identify
the build. Record the exact build next to the comparison. Use `git rev-parse HEAD`
in the clean checkout used for the review or `python -m pip hash FILE.whl`
on the wheel you installed.

**Upgrade readers before writers.** New builds can open older manifests and
comparison reports. Builds that predate `review_rules_version` reject the
new field. On those builds, `redcell show` and `--baseline` exit 4 with
`Invalid Manifest document at /? · extra_forbidden`. `regression html`,
`analyst compare` and `cases draft` exit 4 and call the comparison report
invalid. Upgrade to the build that saved the files or a later one. Old builds
can still run `redcell test` without a baseline in the same project.

## Troubleshooting and removal

| Symptom | Check next |
| --- | --- |
| `doctor` exits 3 on `pytest.python` | Set a project-relative executable or supply `--python` to `test`. The one-run override is invisible to `doctor`. |
| `运行时确认` | Static inspection cannot resolve this fixture or test layout. Check the exact pytest node ID, including parameters, then run the bound test in isolation. This note alone has no effect on status. |
| `unlinked audit-…` | Check whether the approval names another order. Compare the actual resource, action, actor and join key. Keep the original evidence. |
| Invalid `decisions.result` | Map real decisions to `allow`, `deny` or `pending_approval` in the reader. Revocation belongs in the grant history. |
| An exported field is unchecked | Add the field to the reviewed `match` if it matters. A listed recipient or currency is only checked when the rule uses it. |
| `unknown` or no manifest | Inspect the terminal for missing readers, test phases or an unclosed window. Fix the source or input. `show` can still point to an earlier complete run. |
| `Saved review of … differs from this build's result` | Follow [Reports saved before a rule correction](#reports-saved-before-a-rule-correction). `doctor` cannot resolve this. |
| Incomparable baseline | Keep the old folder. Recapture both versions with the same plan, scope, mode and alignment version. Never edit a saved manifest. |

To disconnect, remove the opt-in test wrapper, plugin options and fixture
dependencies you added. Remove their bindings and any CI job you added.
Rerun the original pytest command and compare the calls and business state.
Archive required reports and reviewed cases before removing unused generated
files or the separate review environment. Leave any pre-existing Guard or
application policy in place.
