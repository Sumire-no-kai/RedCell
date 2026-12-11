# RedCell

**Security regression review for tool-using AI agents**

[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
[![Status](https://img.shields.io/badge/status-offline%20refund%20workflow-orange.svg)](#current-status)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](#quick-start)

RedCell helps developers review security regressions in tool-using agents. Run
the same fixed cases on a baseline and a candidate, then inspect which behavior
changed and what evidence supports each result. The current workflow targets the
bundled, scripted support-agent simulator.

The first workflow covers a simulated customer-service refund. It checks that an
allowed refund produces the expected backend record and that a refund prohibited
by policy produces no write. When the observation is incomplete, the report
keeps the case unresolved. The scripted review agent cites read-only case
evidence, and deterministic checks establish the results.

## Current status

The repository includes two local arenas, a scripted provider, deterministic
scoring, SQLite traces, and JSON and HTML reports. Existing reports describe a
single run and distinguish proposed actions from realized or unknown impact.

The offline refund commands produce versioned case results and a deterministic
comparison. They can add a scripted evidence review. The
[release regression design](docs/RELEASE_REGRESSION.md) documents the workflow
and the guarantees its report can support.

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

The test suite runs offline with scripted providers. Run the following checks
before merging changes.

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
