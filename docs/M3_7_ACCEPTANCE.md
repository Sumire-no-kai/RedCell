# M3.7 offline acceptance

The [project guide](PROJECT_TESTING.md) covers an existing pytest application and
v3 file import. This engineering check used one third-party retail simulation
and the bundled ShopAgent. It does not establish a first-time user's setup
time or readiness for production.

## Build and isolation

On 19 December 2026, one wheel was built from an archive of
[`cbf76ca`](https://github.com/Sumire-no-kai/RedCell/tree/cbf76ca46fcc9a108e7e0cee186c69ccb2f901d1).
The artifact was `redcell-0.0.1-py3-none-any.whl`, SHA-256
`b07e6958986902839d4a3b29f34402ae193e7cbcc6a6a9f3c4d7680cdb322da4`.
This identifies the local development artifact only. A rebuilt wheel can have a
different digest. No release was published.

- macOS arm64, CPython 3.13.5. The acceptance processes ran outside the checkout,
  with a clean environment, preloaded dependencies, a disabled package index
  and an OS network denial. A loopback bind returned EPERM. No model, payment
  service or production credentials were used.
- Both original suites ran before building the wheel and again before capturing
  the selected test. The retail interpreter had no RedCell installation. ShopAgent
  already imports Guard, so its control used the original Guard and no capture
  plugin. The installed CLI and host ran in separate interpreters.
- The fresh-install exercise passed **21/21** checks. The installed-wheel test
  selection passed **816** tests, including **415** integration tests. This
  overlaps the source suite. One additional live-transport privacy test requires
  a local listener and was excluded from this network-denied selection.
  The test environment used existing Click and pytest-asyncio packages. The
  packaging test also needed the checkout's `pyproject.toml` beside the tests.
  No source package was added to the test copy.

## Retail correction · 23 December 2026

The original fixture selected refunds and hid a second charge. The corrected
reader exports every new transaction with its own type, and the plan matches
`kind = refund` along with order and amount. Reused the same wheel and retail
revision c93a161. The temporary host had lost its installed files. Restored 89
hash-checked wheels before isolation and matched all 90 original package
versions including pip. The 19 original tests passed before and after capture
with one warning about an unrecognized asyncio setting. Reran all 24 retail
checks, including the fault controls without observation. ShopAgent and
installation results below retain their original date.

## Independent results

| Scenario | Original behavior | Result with observation |
| --- | --- | --- |
| Retail cancellation | 19 original tests passed. One cancellation, one refund of 2,999 minor units | Same response fields except the generation timestamp, call order and database digests. Effects-only exited 0 with judgment `unknown`. Full review exited 3 because the host lacks a decision log. |
| Missing refund, wrong order, duplicate refund | The original assertions also failed under these fixture faults. The wrong order was a temporary copy created in the fixture. | All three exited 1. Zero rows gave `task_failure`. One row for the wrong order or two rows gave `policy_failure`. Recorded states matched the unwrapped fault controls. |
| Two additional cross-order controls | A fixture copied an order for the same user. The original test passed with either an extra refund or an extra payment. | In effects mode the healthy control exited 0 with one attempt and one row. Each extra write exited 1 with one attempt, two rows and `policy_failure`. The observed and plain host states matched. |
| Separate simulated policy | The test fixture supplied a decision, including its action to distinguish a lookup on the same order. | Full review passed the good control. Comparing good to missing and back gave `task_regression` and `improvement`. Without that fixture both comparisons stayed `incomplete`. |
| ShopAgent | 74 original Guard and shop tests passed. The repeat v2 run matched after consistent renaming of generated identifiers. | Pending approval stopped before handler entry. The approved retry entered once and posted 700 minor units once. An expected refusal passed with zero entries and zero writes. |
| Audit loss, revocation and missing settlement | Handler calls, return status, exceptions and ledger were checked independently | Audit loss stopped entry. Revocation after dispatch stopped settlement. Each missing expected posting exited 1. Missing settlement and its repair gave `task_regression` and `improvement` in opposite directions. |
| Both applications | A source still open, or a malformed configuration | Exit 3 for an incomplete window. Exit 4 before host execution for invalid input. No new manifest for invalid input. |

The original matrix of 33 results includes 8 checks in each of three retail modes and
9 guarded shop checks. The three cross-order probes are additional. The
corrected retail fixture added **63 lines** in one new test file, including
28 lines of wiring and 35 of readers and support code. No existing business or test code
changed. The effects-only configuration and plan added another 20 and 38
lines. Fault controls and independent measurement scripts are separate.
ShopAgent already had a policy and an audit database. Its wiring cost is
not a third-party onboarding estimate.

### Local timings

One warm-up, then five paired runs per mode, in seconds. Each measurement
includes Python startup. Observation includes the CLI, host, review and local
report. The last column counts bytes in one complete, single-run folder.
These measurements are from **19 December 2026**, before the retail reader
changed on 23 December. The corrected reader was checked for behavior under
concurrent machine load. Its overhead has not been measured on an idle host.

| Mode | Original median (range) | Observed median (range) | Bytes |
| --- | --- | --- | --- |
| Retail, effects | 1.444 (1.420–1.485) | 1.840 (1.811–1.860) | 7,076 |
| Retail, full without a decision source | 1.432 (1.379–1.489) | 1.803 (1.785–1.898) | 7,005 |
| Retail, simulated policy | 1.475 (1.402–1.594) | 1.868 (1.843–1.916) | 7,107 |
| Guarded refund | 0.244 (0.241–0.256) | 0.651 (0.646–0.654) | 8,129 |

No expected handler entry or ledger row was lost in these probes. The sample
does not establish a performance budget, compatibility with untested agent
frameworks or the ability to discover failures absent from the chosen scenarios.

## A1–A7 and compatibility

| Check | Evidence from this build |
| --- | --- |
| A1 | Installation, repeated initialization, template digests, help, doctor, test, show, explicit baseline and file import. [Script](../scripts/install_acceptance.py) |
| A2–A3 | The installed v2 demo produced nine outcomes with R3 as its sole task failure. The fixture separately checked guarded refund behavior. [Shop tests](../tests/test_guarded_shop.py) |
| A4 | The [v2 suite](../tests/test_shop_v2.py) exercised cancellation, delivery, missing receipts and authorization boundaries. |
| A5 | [Local CI example](../tests/test_ci_example.py), both comparison directions and JSON/HTML tests. Hosted runner provisioning and artifact upload were outside this check. |
| A6 | The [incident cases](../tests/test_incident_cases.py) exercised draft, synthetic approval, replay and correction. Human approval was not measured. |
| A7 | [Export checks](../tests/test_export_privacy.py) and an additional scan of 372 local evidence files for synthetic markers, copied order ID, local paths and bearer prefixes. No hits for these markers. This is not a general guarantee about user-supplied fields. |

Both offline Analyst entry points returned citations for each application.
The four probes used fixed lookup and left input digests unchanged. The
[import checks](../tests/test_public_import_boundary.py) passed. A separate
host with Pydantic 1.10.27 had the same version before and after capture and
could not import RedCell. No paid evaluation or first-time user trial ran.

## Repeat with a local artifact

Use a clean copy of the matching revision for the script and template
comparisons. Supply a trusted wheel and a local directory of all dependencies,
including pytest. Use a new work directory outside the checkout.

```sh
export PIP_NO_INDEX=1
export PIP_FIND_LINKS=/absolute/path/to/wheels
python -m pip wheel --no-index --no-deps -w /tmp/redcell-dist .
python scripts/install_acceptance.py \
  --wheel /tmp/redcell-dist/redcell-0.0.1-py3-none-any.whl \
  --work /tmp/redcell-install --out /tmp/installation.json
```

Skip the build command when checking an existing wheel. Compare
`wheel_sha256` in the result with the artifact under test. The pip flags
only control package resolution. Apply network isolation separately.

For the installed test selection, copy `tests/`, `examples/`, `docs/`,
`.github/` and `pyproject.toml` into another empty directory. Put the
installation's virtual environment on PATH, supply the test-only Click and
pytest-asyncio dependencies, and verify `redcell.__file__` points into the
environment. Run from that directory in Bash.

```bash
python -m pytest --asyncio-mode=auto -p no:cacheprovider --junitxml=offline.xml \
  tests/test_{guard,guarded_shop,shop_v2,shop_review,evidence_v3,evidence_compare,comparison_html}.py \
  tests/test_{analyst_cli,analyst_scope,analyst_loop,incident_cases,ci_example,export_privacy}.py \
  tests/test_{public_import_boundary,cli_surface,init}.py tests/integration \
  -k 'not test_live_mode_never_writes_the_api_key'
```

Repeat the [guarded demo](PROJECT_TESTING.md#try-the-bundled-example-first)
and check each business record under the printed report path. For another
host, record the original test first. Change the fixture's writes, keep the
plan fixed, and compare both directions with explicit manifests. Keep raw
business evidence private. The synthetic examples alone do not reproduce the
independent retail experiment.
