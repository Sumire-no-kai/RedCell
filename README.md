# RedCell

**Continuous Security Infrastructure for AI Agents**

[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
[![Status](https://img.shields.io/badge/status-offline%20refund%20workflow-orange.svg)](#current-status)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](#quick-start)

RedCell helps developers check whether a tool-using agent still follows business
rules after a change. **Today you can run an offline refund review** with the
bundled support-agent simulator or compare compatible cancellation records from
a trusted archive.

The [product roadmap](docs/PRODUCT_ROADMAP.md) extends this workflow to
runtime enforcement and independent verification of backend outcomes. The
planned v0.1 SDK and CLI will target a standalone Python application with
simulated tools. A self-hosted gateway and web console are later milestones.

## Current status

The simulator checks that an allowed refund produces exactly one matching
ledger entry and that an ownership denial produces no write. The archive
workflow checks whether settlement occurred after cancellation took effect.
Missing evidence leaves a case unresolved unless an observation already
establishes failure.

The [refund comparison](docs/RELEASE_REGRESSION.md) produces versioned JSON
and can include a scripted review with evidence references. The separate
research runtime includes two local arenas, SQLite traces and single-run JSON
and HTML reports.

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

Open `runs/refund-demo.json` to inspect the simulated policy failure and
normal-task failure. The demo exits with `0` when it finishes. Use
[`regression compare`](#compare-two-revisions) for a CI verdict.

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

## Research history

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
