# RedCell

**Security regression review for tool-using AI agents**

[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
[![Status](https://img.shields.io/badge/status-release%20workflow%20planned-orange.svg)](#roadmap)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](#quick-start)

RedCell's next release will help developers review the security impact of a
change to an agent's prompt, tools, or policies. Run the same fixed cases on a
baseline and a candidate, then inspect which behavior changed and what evidence
supports each result.

The first workflow covers a simulated customer-service refund. It checks that an
allowed refund produces the expected backend record and that a refund prohibited
by policy produces no write. When the observation is incomplete, the report
identifies the missing evidence. The planned review agent will use read-only
case evidence to explain the comparison. Deterministic checks will establish the
results.

## Current status

The repository includes two local arenas, a scripted provider, deterministic
scoring, SQLite traces, and JSON and HTML reports. Existing reports describe a
single run and distinguish proposed actions from realized or unknown impact.

The per-case regression runner, baseline/candidate comparison, and review agent
are planned. The [release regression design](docs/RELEASE_REGRESSION.md) describes
their scope and acceptance criteria.

## Quick start

Check the existing scorer against versioned fixtures. This command runs locally
and requires no API key.

```bash
git clone https://github.com/Sumire-no-kai/RedCell.git
cd RedCell
python -m venv .venv
# macOS or Linux
source .venv/bin/activate
# Windows PowerShell: .venv/Scripts/Activate.ps1
python -m pip install -e ".[dev]"
redcell golden --arena support-agent --out runs/golden.json
```

For the existing research runtime and its evidence model, see
[Concepts](docs/CONCEPTS.md) and the [development log](docs/DEVLOG.md).

## Roadmap

1. Record versioned refund case results with independently checkable effects.
2. Compare baseline and candidate results in a deterministic CLI report.
3. Add a bounded, read-only agent review with verifiable evidence references.
4. Verify the complete offline workflow from a clean checkout.

The [development plan](docs/RELEASE_REGRESSION.md#development-plan) defines the
dependencies, deliverables, and completion criteria for each step.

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
