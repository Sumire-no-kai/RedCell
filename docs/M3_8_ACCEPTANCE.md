# M3.8 declared wiring · offline engineering check

On 23 December 2026, both ways of connecting a retail cancellation gave the
same result in **six of six paired runs**. A second test exposed a limit.
Both paths saw two attempts but could not establish their order. A project
with this requirement still needs more evidence.

## Artifact and procedure

- Development wheel built from [6ee6d92](https://github.com/Sumire-no-kai/RedCell/tree/6ee6d921292b30d14f6f4a5f2dfbc7031b6458f2),
  `redcell-0.0.1-py3-none-any.whl`, SHA-256
  `44cd9667fd37467cce7c792cf39bab777b394ff91da6fb74d7fb6e5960cd0966`.
  The subsequent reconciliation changed tests and documentation only.
  Older development wheels with this version number may reject the tables.
  Check for `--setup` in `redcell init --help`.
- CPython 3.13.5 on macOS, network access denied including loopback.
  Separate environments for the installed tool and the host. No registry
  lookup during testing, external account or model. No change to business
  code or original assertions.
- Reused this one wheel with `scripts/install_acceptance.py --wheel PATH`
  in a fresh directory. **24/24** checks passed. The new checks verify that
  setup leaves the project unchanged and that a test whose return-value
  assertion passes gives 0 for one write and 1 for two writes.
- The [M3.7 installed-package selection](M3_7_ACCEPTANCE.md) with the
  updated integration tests passed **923/923**, including 522 integration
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

For the two additional writes the reports also record `effect_attempt_missing`.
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
`attempt_order_unverified` and `missing_decision`. The first run had expected
0. We checked the saved observations and reproduced the gap without changing
the frozen case. A single intent and the final ledger cannot establish the
order of two requests. The direct check does not verify attempt order either.

The original retail selection passed 19/19 with the manual or declared
fixtures present under ordinary pytest, and 19/19 after removing the
integration. The cancellation witness also matched after removal. We did
not independently witness each step of the second request.

## What a developer still writes

Counts below are physical lines for the first case. Parentheses give Python
lines excluding blank lines and comments. The reader includes clock and
helper code. Each shared import is counted once, under wiring.

| Approach | Wiring | Reader and helpers | Config | Plan | Total lines | Config and plan leaf values |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Manual | 28 (24) | 35 (24) | 20 | 38 | 121 | 34 |
| Declared | 6 (6) | 35 (24) | 28 | 38 | 107 | 50 |

The six lines include a four-line user fixture and two imports. Under this
accounting the five-line target is still open. The declaration needs more
settings. A developer must confirm the test ID, paths, user source, argument
names, receipt key, read-only lookup, complete ledger scope and settlement
rule. The standalone direct assertion used 25 lines (23 nonblank).

Adding the second test kept both readers unchanged.

- Manual wiring changed four lines and added one. Configuration grew by
  five lines and four leaf values.
- Declared wiring reused the Python fixture unchanged. Configuration grew
  by 13 lines (12 nonblank, six copied verbatim) and 20 leaf values. Of
  the two method declarations, the lookup was copied and the write method
  changed. The setup command prints candidates only.
- Both plans grew by 31 lines and 17 leaf values. The direct assertion
  changed one line in its test-to-amount mapping.

These are file differences in a known application. No first-time user was
timed. The results do not establish a time saving or comparable coverage
of retries, approvals or other projects.
