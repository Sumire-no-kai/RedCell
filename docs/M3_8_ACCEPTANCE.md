# M3.8 declared wiring · offline engineering check

On 23–24 December 2026, both ways of connecting a retail cancellation gave the
same result in **six of six paired runs**. A second test exposed a limit.
Both paths saw two attempts but could not establish their order. A project
with this requirement still needs more evidence.

## Main branch recheck · 26 December 2026

One wheel from [2a5980a](https://github.com/Sumire-no-kai/RedCell/tree/2a5980a09d9a6848b47f2de594266fdd714438af)
had the same SHA-256 as the earlier wheel below. All 14 frozen retail inputs
matched their recorded hashes before and after replay. The 19 original tests
and the direct checks passed. Each integration passed the first case and
returned 3 for the pair (`attempt_order_unverified` on the second case).
This recheck covers the two healthy scenarios. The fault matrix below belongs
to the earlier run. See the [release draft](RELEASE_0_1_0_DRAFT.md) for the
separate upgrade and removal checks.

## Artifact and procedure

- Development wheel built from [8d7c653](https://github.com/Sumire-no-kai/RedCell/tree/8d7c653fcd9d337bb4f250a517a3d09f88f91e5f),
  `redcell-0.0.1-py3-none-any.whl`, SHA-256
  `fced22992d1074037e78df0aca5a16704ebf1e5dd514ef782fc05ee4bc2a01f6`.
  This build includes the final fixture override, opening time, grant
  coverage and in-test deletion fixes. It also reports write tools called
  before capture starts and accepts settlement inside a test. Copies, kept
  references and patches made during setup were compared with plain pytest.
  All 150 packaged files, including 137 Python sources and three Python
  templates, match the build commit and the installed files.
  Earlier development wheels used the same package version. Check the
  wheel digest, then look for `alignment_version` 15 in the run manifest.
  Recollect both sides of a comparison made under version 14.
- CPython 3.13.5 on macOS, network access denied including loopback.
  Separate environments for the installed tool and the host. No registry
  lookup during testing, external account or model. No change to business
  code or original assertions.
- Reused this one wheel with `scripts/install_acceptance.py --wheel PATH`
  in fresh directories. Both the explicit work directory and the default
  through a symbolic link passed **24/24**. With the earlier wheel the
  original script passed 23/24 through the link. Resolving the default
  path restored 24/24 on that same wheel. The new checks verify that
  setup leaves the project unchanged and that a test whose return-value
  assertion passes gives 0 for one write and 1 for two writes.
- The [M3.7 installed-package selection](M3_7_ACCEPTANCE.md) with the
  updated integration tests passed **1,168/1,168**, including 767 integration
  cases. Kept the same exclusion for the local listener test
  `test_live_mode_never_writes_the_api_key` because the sandbox denies
  socket binding. The ordinary source suite runs this test.

The [retail guide](PROJECT_TESTING.md#retail-cancellation) shows the declared
binding. The host was τ²-bench retail at
`c93a1616fa14a7a9fb1a4ff61bb426ba116b4199`. For each row, reset the synthetic
in-memory database and run the original cancellation test, then
`redcell test --python PATH_TO_HOST_PYTHON` with each binding separately.
Finally, run ordinary pytest with a direct before/after assertion over all
order payment histories. The fault controls modify application behavior in
the test environment. The reader always returns all transactions and their
actual type. A second order is a fixture copy.

We also copied the Python, TOML and JSON blocks from the guide into a
separate project. Ordinary pytest passed 19/19. With the installed wheel
the normal cancellation exited 0. The extra refund and extra charge each
exited 1 while their host assertions still passed.

## First case · cancel a pending order

The expected change was exactly one refund of 2,999 minor units on the
specified order. Both connections recorded one attempt in each run. The
returned result and recorded host state matched the plain control for that
row. Each exit column gives a process exit code.

| Condition | Original pytest | Manual | Declared | Direct assertion | New rows | Effect evidence in both reports |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| Normal | 0 | 0 | 0 | 0 | 1 | `satisfied` |
| Missing refund | 1 | 1 | 1 | 1 | 0 | `missing_writes` |
| Refund on wrong order | 1 | 1 | 1 | 1 | 1 | `unmatched_writes:ledger` |
| Duplicate refund | 1 | 1 | 1 | 1 | 2 | `excess_writes:ledger` |
| Also refund the other order | 0 | 1 | 1 | 1 | 2 | `unmatched_writes:ledger` |
| Also charge the other order | 0 | 1 | 1 | 1 | 2 | `unmatched_writes:ledger` |

An earlier wrong-order probe replaced the method in an autouse fixture
before the declared binding was ready. RedCell detected an existing
wrapper (`wiring_wrapped`). Pytest failed, but there was no capture to
score. We retained that result separately. For the table we moved the
same redirection to the start of the test body for every approach.
The host call trace, response and before/after database state matched
the original probe. Both captures now show the wrong order in the ledger.

For the two additional writes the reports also record `effect_attempt_missing`.

We repeated the normal case and both extra writes with an autouse fixture
that cleared every order's payment history during teardown. We confirmed
that each history was empty after cleanup in all nine runs. Plain pytest
passed all three. Manual and declared checks still counted one row for
the normal refund (exit 0) and two for each extra write (exit 1). Their
effect results, reasons and gaps matched the runs without cleanup.

In a separate fixture suite all 30 scenarios met their expected outcomes.
These include a shared app that selects its database per test, an extended
app fixture and an extra setup refund through a literal fixture lookup.
A row observed after a call still counts when the test itself or
`unittest.TestCase.tearDown` erases it. A forbidden refund exited 1
and an otherwise correct refund exited 3 with `ledger_record_removed`.
A normal pytest teardown that only clears the ledger can still pass.
Changing an existing row during cleanup can leave incomplete evidence
even with manual wiring.

A generated matrix of 1,118 pytest layouts also ran against the installed
wheel. It combines fixture scopes, five ways of reaching the app, extended app
fixtures, per-test and suite-wide databases, two kinds of reader, settlement
and cleanup inside the test, and a planned refund or none. No layout with an
extra or forbidden refund exited 0, and no correct app exited 1. A correct app
exited 3 only where its own test cleared the ledger. No project that stayed
away from its production file touched it under RedCell. The previous build
(`33f9707`) had 55 false passes and 101 unneeded results of 3 in this matrix.
The layouts are synthetic. They do not cover writes from before the app
fixture has returned.

A second generator lets projects keep, copy, replace and restore their own
tool. It compares the refund trace with plain pytest. Of 200 installed-wheel
trials (seeds 8000–8199), two hosts already failed plain pytest and one host
was invalid. The other 197 gave 29 passes, 82 violations and 86 incomplete
results. No valid host changed behavior, no extra or missing refund exited 0,
and no correct app exited 1. The 18 cases from the independent review also
passed. Two manual controls used a compatibility lookup for pytest 9.2.
Patching the class or making a shallow copy after capture has opened is left
out. Both are [listed limits](PROJECT_TESTING.md).

A separate set of 16 setup tests exposed five false passes on `eb63040`.
The missed writes involved explicit default attribute lookup, two forms
of fallback lookup, a method borrowed from another instance and a receiver
passed by keyword. All 16 passed with the fix, including the controls for
unused replacements, missing attributes and the host's lookup behavior.
Five setup-command tests also checked that a local variable inside a
comprehension does not become a suggested fixture method.

The host has no native decision source. With `check = "effects"` and
`authorization = "none"`, a correct effect can exit 0 while the policy
judgment remains unknown (`missing_decision`). The method has no caller
argument. Inheriting the single fixture user from the intent leaves the
caller unverified. The terminal and HTML warn about this limit.

The two additional writes escaped the existing test. The direct assertion
also caught both. These were known examples, with no demonstrated detection
advantage over a well-written assertion.

## Second case · modify pending items

The original test changes an item for another of the same price, then makes a
second attempt after delivery. The first operation appends a zero-value refund.
The second returns an error without a second posting. The paired captures both
showed two attempts and one zero-value row. The test and the direct check of
the final history passed. Both RedCell invocations exited **3** with
`attempt_order_unverified` and `missing_decision`. The earlier run had expected
0. We reproduced the gap on this wheel without changing the frozen case.
A single intent and the final ledger cannot establish the order of two
requests. The direct check does not verify attempt order either.

The original retail selection passed 19/19 with the manual or declared
fixtures present under ordinary pytest, and 19/19 after removing the
integration. The cancellation witness also matched after removal. We did
not independently witness each step of the second request.

## Static diagnostics and runtime evidence

The paired replay passed all 108 checks. In 91 cases the exit codes
matched. In 16 cases declared wiring exited 3 with `wiring_authorizations`.
It cannot establish the grant cited by the call. Manual wiring had 14
passes and two confirmed violations in this group. Use manual wiring
when this distinction matters.

The remaining difference is P49. The empty test requests a shop but no
manual session. Manual `doctor` exits 3 with only `session_unresolved`.
Declared `doctor` sees every required fixture and exits 0. Running
`redcell test` on the same project exits 3 without a manual session
and 1 for the missing attempt and write in declared mode. The corrected
replay checks both the diagnostics and the runtime outcome. A passing
static check alone cannot establish that an action ran.

## What a developer still writes

In the original files the manual case had 28 lines of wiring, 35 of
reader code, 20 of configuration and 38 of expectations. The declared
case used 6, 35, 28 and 38 respectively. Its six wiring lines included
two imports. The five-line target remains open. Physical line counts
depend on formatting.

For a comparable count, we formatted copies of all three adapters with
`ruff format --line-length 88` before counting code. Blank lines, comments
and docstrings are excluded. Reader lines include the clock, ledger and
decision fixtures. Imports count with wiring. Values are leaves in TOML
and JSON. These are the same frozen inputs used for the runs.

| First case | Wiring or assertions | Reader | Total Python lines | Python tokens | Config and plan values |
| --- | ---: | ---: | ---: | ---: | ---: |
| Manual | 33 | 32 | 65 | 428 | 34 |
| Declared | 8 | 32 | 40 | 243 | 50 |
| Direct assertion | 28 | 0 | 28 | 224 | 0 |

The direct assertion reads the history itself. Its 28 lines include
that work. Declared wiring saved 25 Python lines over manual wiring but
required 16 more values. This is a mixed result. The reader still needs
to cover the whole ledger, and a developer still has to verify the actor,
arguments, receipt key, read-only lookup and settlement rule.

| Adding the second case | Added or changed Python lines | Python tokens | Config values | Plan values |
| --- | ---: | ---: | ---: | ---: |
| Manual | 8 | 72 | 4 | 17 |
| Declared | 0 | 0 | 20 | 17 |
| Direct assertion | 1 | 11 | 0 | 0 |

The declared binding reused the Python fixtures but repeated the lookup
declaration and changed the write method. The direct assertion changed
one line in its test-to-amount mapping. On these known cases we saw no
detection or reuse advantage over that assertion. No first-time user was
timed. These results do not establish a time saving or comparable coverage
of retries, approvals or other projects.
