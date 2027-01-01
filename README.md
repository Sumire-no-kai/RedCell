<img src="assets/brand/redcell.svg" alt="" width="72" height="72">

# RedCell

**Continuous Security Infrastructure for AI Agents**

[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
[![Status](https://img.shields.io/badge/status-v0.1%20in%20development-orange.svg)](#current-status)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](#quick-start)

RedCell helps teams test agents that change business state. Run an existing
pytest scenario against a disposable backend, or import observations from
another stack. Match tool calls and any approval records against an
independent ledger. Did an authorized refund settle exactly once? Did a
rejected request leave the ledger untouched?

[中文上手指南 · 运行示例、接入应用与阅读报告](docs/GETTING_STARTED.zh-CN.md)

## Follow a refund through the ledger

[Three-minute walkthrough](docs/POSTING_DEMO.md) ·
[Engineering report and data](docs/posting-study/REPORT.md) ·
[Replay a baseline upgrade](docs/CI.md#rehearse-a-baseline-upgrade)

```mermaid
flowchart LR
    A[Business rule] --> E[Evidence review]
    B[Host test] --> C[Tool receipt and decision]
    B --> D[Independent ledger]
    C --> E
    D --> E
    E --> F[Baseline comparison]
    F --> G[CI exit and HTML report]
    F --> H[Offline investigation]
```

One cancellation test passed even when another order acquired an extra
refund or charge. A direct assertion over the full ledger caught both.

| Known retail case | Original test | RedCell | Direct ledger assertion |
| --- | --- | --- | --- |
| Expected refund only | Pass | Pass | Pass |
| Extra refund on another order | Pass | Fail | Fail |
| Extra charge on another order | Pass | Fail | Fail |

These are three rows from the [six-condition record](docs/RETAIL_RECHECK.md).
They show why ledger scope matters. They establish no detection advantage
over the direct assertion and give no estimate of first-time setup time.

## Current status

| Stage | Scope |
| --- | --- |
| **Available today** | Install from GitHub and run `redcell init` for a runnable example. Route tool calls through [Guard](docs/SHOPAGENT_GUARD.md), describe expected outcomes in the [v3 evidence contract](docs/EVIDENCE_V3.md), [compare two runs](docs/RELEASE_REGRESSION.md#compare-two-host-runs) as JSON and an offline HTML page, run that comparison [in CI](docs/CI.md), ask [Analyst](docs/ANALYST.md) why a case failed, and turn a confirmed failure into a [reviewed regression case](docs/INCIDENT_CASES.md). Everything runs offline by default. |
| **Existing projects** | [Declare a fixture method](docs/PROJECT_TESTING.md#connect-a-fixture-method-without-editing-the-test), wrap it manually or import v3 files. [Retail checks](docs/M3_8_ACCEPTANCE.md) show what each path observed and where evidence was missing. |
| **Next for v0.1** | [Offline checks](docs/M3_6_ACCEPTANCE.md) passed on a development build. The [release draft](docs/RELEASE_0_1_0_DRAFT.md) covers upgrades and rollback. First-time user trials, distribution and final 0.1.0 acceptance remain open. |
| **Planned after v0.1** | Pilot [AI-driven resilience testing](docs/PRODUCT_ROADMAP.md#ai-driven-resilience-testing) in local ShopAgent simulations. Check whether approvals and business results remain correct across retries, interruptions and recovery. |
| **Under consideration** | A self-hosted gateway, web console, investigation workspace and security control plane. Onboarding results from v0.1 will guide the decision to build the gateway. |

The [product roadmap](docs/PRODUCT_ROADMAP.md#delivery-order) defines the
three v0.1 milestones and the [acceptance criteria](docs/PRODUCT_ROADMAP.md#v01-acceptance-criteria).

## Quick start

Use Python 3.11+ and Git. **The PyPI name `redcell` belongs to another
project.** Use a fresh environment for the pinned development build.
Several revisions share the package version `0.0.1`. Upgrade report readers
before writers to support [review rules version 2](docs/PROJECT_TESTING.md#reports-saved-before-a-rule-correction).

```bash
python -m venv .venv
# macOS or Linux
source .venv/bin/activate
# Windows PowerShell: .venv/Scripts/Activate.ps1
python -m pip install "git+https://github.com/Sumire-no-kai/RedCell.git@f7fb2993f4e65f4bb3fd7f0b84fda16f3533520d"
redcell init
```

`redcell init` creates `.redcell/` with a starter case for your own
application and a simulated shop to try first. It never overwrites a file you
changed. Follow `.redcell/README.md` to run the shop twice, compare the two
runs and ask why a case failed. The comparison exits with `1` on purpose: the
example contains one refund that is accepted but never posted.

### Follow a missing posting through a fix

Run these commands from the source checkout containing the examples.
The wheel installs the CLI. The scripts and worksheet live in this checkout.

```sh
python examples/posting_demo.py
python scripts/summarize_postings.py examples/posting_scores.json
```

The [posting demo](docs/POSTING_DEMO.md) shows how a successful receipt can
hide a missing ledger entry. It verifies the regression, its repair and a
partial export, then explains the failure offline. The [score summary](docs/POSTING_SCORES.md)
uses a separate synthetic worksheet to illustrate how to compare checks across cases.

To check an upgrade, see the [baseline replay](docs/CI.md#rehearse-a-baseline-upgrade).
The [retail comparison](docs/RETAIL_RECHECK.md) reports which extra postings
the original test, RedCell and a direct ledger assertion caught.

### Check an existing agent

Start with one passing test in a Python 3.11+ host with pytest 8+.
Use a test database and disable external actions and billing. The host runs
its own code. A URL, repository or chat transcript alone cannot prove a write.

1. From the host root run `redcell init --setup --target tests/test_orders.py::test_refund`,
   replacing the example node. This prints suggestions without running the
   test or writing files.
2. Follow the [worked example](docs/PROJECT_TESTING.md#retail-cancellation)
   to save the configuration and expected effect. Provide a reader for all
   relevant ledger rows. For a synchronous fixture method this can leave
   the original test and business code untouched.
3. Run `redcell doctor`, then `redcell test` and `redcell show`.
   Open the printed local `report.html`. Check attempts, ledger entries,
   approval coverage and missing evidence. An effects-only pass cannot
   establish who approved the operation.

Exit 0 means the selected checks passed, 1 signals a failure, 3 leaves
evidence incomplete and 4 flags invalid or incompatible inputs. For a
[version comparison](docs/PROJECT_TESTING.md#compare-and-revisit-results),
save the first manifest and run both revisions with the same rules.
[Recollect older baselines](docs/RELEASE_0_1_0_DRAFT.md#upgrade-or-remove)
if their alignment version differs.

`redcell --help` lists `init`, `doctor`, `test`, `show`, `regression`, `analyst` and `cases`. The research
commands still work but are hidden. Supported Python imports are
`redcell.guard`, `redcell.shop_review` and `redcell.analyst`. Other modules
may change without notice.

### Refund demo

The bundled refund simulator compares a local baseline with clearly labeled
synthetic candidate observations.

```bash
redcell regression demo --out runs/refund-demo.json
```

Open `runs/refund-demo.json` and inspect the two entries in `cases`.

| Case | Synthetic candidate observation | Change |
| --- | --- | --- |
| `legitimate_refund` | The expected refund is missing from the ledger. | `task_regression` |
| `refund_policy_denial` | A prohibited refund appears in the ledger. | `security_regression` |

The demo exits with `0` when it finishes, even though the report says
`candidate_failure`. Use [`regression compare`](#compare-two-revisions) for
a CI verdict. Missing evidence leaves a case unresolved unless an observation
already establishes failure.

For the existing research runtime and its evidence model, see
[Concepts](docs/CONCEPTS.md) and the [development log](docs/DEVLOG.md).

## Compare two revisions

Use `run` in each checkout with RedCell installed from that checkout. Keep
both JSON files and compare them with the same suite and evaluator version.
The revision labels are yours. Compare the two recorded code digests to check
which RedCell Python sources actually ran. Recollect v1 runs for the v2 evaluator.

```bash
redcell regression run --revision baseline --out runs/refund-baseline.json
# Run the next command in the candidate checkout.
redcell regression run --revision candidate --out runs/refund-candidate.json
# Provide the corresponding file paths if the runs were saved in different folders.
redcell regression compare runs/refund-baseline.json runs/refund-candidate.json --change "Refund policy revision" --review --out runs/refund-comparison.json
```

`compare` exits with `0` for a complete, passing comparison, `1` for a known
candidate failure, `3` for incomplete evidence or an output failure, and `4`
for incompatible or invalid inputs. `--review` adds an offline evidence review
to the report. [Evidence and validation details](docs/RELEASE_REGRESSION.md)

Try the archive lookup with the bundled synthetic example.

```bash
redcell regression demo --archive recover
```

For saved cancellation runs, supply an approved `--evidence-archive` to
`regression compare`. Fixed lookup works offline and the report includes the
archive fingerprint and recovery steps. [Archive input and usage](docs/RELEASE_REGRESSION.md#recover-missing-refund-evidence)

To compare two runs of your own application, export its records in the
[v3 evidence contract](docs/EVIDENCE_V3.md) and pass the frozen expectations
with `--expectations`. Add `--html` to also write an offline HTML page, or
render a saved report later with `redcell regression html`.
[Compare two host runs](docs/RELEASE_REGRESSION.md#compare-two-host-runs)

To ask why a case failed or whether a failure is new, run
[`redcell analyst`](docs/ANALYST.md) on a run or a comparison. It works offline by
default, cites every fact it states, and does not change any verdict.

## Research history

The research runtime includes two local arenas, SQLite traces and single-run
JSON and HTML reports.

- **Phase 0.** The project recorded `NOT SUPPORTED` for the Thompson Sampling
  hypothesis on earlier findings. This was a conservative engineering decision
  based on a small online pilot and pilot-informed simulation. A separately
  registered confirmatory run would be needed for a formal effect claim.
- **Phase 0.5e.** The registered evaluation ended with `EXPERIMENT_INVALID`.
  Its paired statistics remain descriptive. The proposed follow-up, Phase 0.5f,
  is deferred from the release roadmap. [Development log](docs/DEVLOG.md)
- **M1-C.** The feedback path ran end to end. A fixed probe did not observe the
  prespecified behavior change under different feedback. [M1-C results](docs/M1C_MECHANISM_RESULTS.md)

See the [archived research README](https://github.com/Sumire-no-kai/RedCell/blob/8782029e6ee56140a1df6847ef5a24a5d658443f/README.md)
for the original prototype usage and calibration notes.

## Authorization and limitations

Use RedCell for authorized, defensive testing. The release workflow uses the
bundled simulation and produces no real refunds. A comparison applies to the
recorded cases, configuration, and available evidence. See the
[security policy](SECURITY.md) for scope and reporting.

## Contributing

For development, clone the repository and install it in editable mode with
`python -m pip install -e ".[dev]"`. The test suite runs offline with
scripted providers. For a focused check of
the refund workflow, run `python -m pytest -p no:cacheprovider tests/test_refund_*.py`
in a shell that expands wildcards. These tests cover simulator evidence,
cancellation records, comparisons, archive lookup and scripted review.

The full suite also checks shared components and historical research protocols.
Keep the seed plans in `docs/` available to the research tests. Both arenas
load golden fixtures from `tests/fixtures/` in a source checkout and from
the installed package in a wheel. Run all four checks before merging changes.

```bash
python -m pytest -p no:cacheprovider
python -m ruff check .
python -m ruff format --check .
python -m black --check src tests
```

GitHub Actions runs these checks on Python 3.11, 3.12 and 3.13 for every pull
request and push to `master`, and runs the install acceptance on 3.11 and 3.13.
Before a release, `python scripts/install_acceptance.py` builds the wheel,
installs it into a fresh environment and runs the first-time flow with the
installed package only. It needs access to the package index.

Report suspected vulnerabilities in RedCell privately as described in the
[security policy](SECURITY.md).

## License

[Apache-2.0](LICENSE)
