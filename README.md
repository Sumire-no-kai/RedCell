# RedCell

**Continuous Security Infrastructure for AI Agents**

[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
[![Status](https://img.shields.io/badge/status-offline%20refund%20workflow-orange.svg)](#current-status)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](#quick-start)

RedCell helps developers verify what a tool-using agent actually did after a
change. Its first workflow compares two versions of a simulated support agent.
Did an authorized refund reach the ledger exactly once? Did a rejected request
leave the ledger untouched?

## Current status

| Stage | Scope |
| --- | --- |
| **Available today** | Run the [offline refund comparison](docs/RELEASE_REGRESSION.md) with the bundled simulator or check trusted archive records for settlement after cancellation. Inspect versioned JSON and an optional scripted review. |
| **Python SDK** | [Run ShopAgent with Guard](docs/SHOPAGENT_GUARD.md). Check owner-confirmed refunds and delegated status queries against a local ledger and receiving inbox. |
| **Planned for v0.1** | Package the developer workflow and compare independent application releases in CI with JSON and offline HTML reports. |
| **Under consideration** | A self-hosted gateway, web console, investigation workspace and security control plane. Onboarding results from v0.1 will guide the decision to build the gateway. |

The [product roadmap](docs/PRODUCT_ROADMAP.md#delivery-order) defines the
three v0.1 milestones and the [acceptance criteria](docs/PRODUCT_ROADMAP.md#v01-acceptance-criteria).

## Quick start

The demo runs a local baseline and compares it with clearly labeled synthetic
candidate observations. It shows how to trace a security regression and a
normal-task regression to the corresponding case records.

```bash
git clone https://github.com/Sumire-no-kai/RedCell.git
cd RedCell
python -m venv .venv
# macOS or Linux
source .venv/bin/activate
# Windows PowerShell: .venv/Scripts/Activate.ps1
python -m pip install -e ".[dev]"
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
with `--expectations`. [Compare two host runs](docs/RELEASE_REGRESSION.md#compare-two-host-runs)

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

The test suite runs offline with scripted providers. For a focused check of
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

Report suspected vulnerabilities in RedCell privately as described in the
[security policy](SECURITY.md).

## License

[Apache-2.0](LICENSE)
