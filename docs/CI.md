# Run RedCell in CI

This job compares each pull request with the revision it is based on. It runs
both revisions, reviews them against the same frozen expectations, and uploads
the comparison as JSON and as an offline HTML page. The job fails unless the
comparison exits `0`.

The job runs offline once RedCell is installed. It uses no secrets and calls
no model.

For an existing pytest project, [capture and compare two runs](PROJECT_TESTING.md#compare-and-revisit-results)
under one RedCell build. Keep the job tied to the command exit status. A host
test can fail even when its ledger matches the baseline. If the alignment
version changes, recapture both revisions. Upgrade any jobs reading saved
reports before adopting a writer that records the [review rules version](PROJECT_TESTING.md#reports-saved-before-a-rule-correction).
The example below compares two v3 files produced by the bundled shop.

## Before you start

- Commit the frozen expectations to your repository. The example below uses the
  ShopAgent expectations that `redcell init` creates. For your own application,
  point `EXPECTATIONS` at your
  [v3 expectations](EVIDENCE_V3.md), such as `.redcell/cases/expectations.json`.
- Have a command that runs your application's cases and writes
  `evidence-observations-v3` for a given run ID. The example uses the simulated
  shop: `python run_guard.py RUN_ID` prints its observations.

## GitHub Actions job

Save this as `.github/workflows/redcell.yml`. Replace the two "Run" steps with
your application's own command. As written it runs the simulated shop, which
contains one intentional failure, so the job fails with exit `1` until you do.

```yaml
name: RedCell regression

on:
  pull_request:

permissions:
  contents: read

jobs:
  compare:
    runs-on: ubuntu-latest
    timeout-minutes: 15
    env:
      # Run both application revisions with the same reviewed RedCell build.
      REDCELL: git+https://github.com/Sumire-no-kai/RedCell.git@f7fb2993f4e65f4bb3fd7f0b84fda16f3533520d
      EXPECTATIONS: .redcell/examples/shopagent/expectations-v2.json
    steps:
      - name: Check out the base revision
        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          ref: ${{ github.event.pull_request.base.sha }}
          path: baseline
          persist-credentials: false
      - name: Check out the pull request
        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          path: candidate
          persist-credentials: false
      - uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 # v7.1.0
        with:
          python-version: "3.13"
      - name: Install RedCell
        run: python -m pip install "$REDCELL"
      - name: Run the base revision
        working-directory: baseline/.redcell/examples/shopagent
        run: python run_guard.py "base-$GITHUB_RUN_ID" > "$RUNNER_TEMP/baseline.json"
      - name: Run the pull request
        working-directory: candidate/.redcell/examples/shopagent
        run: python run_guard.py "cand-$GITHUB_RUN_ID" > "$RUNNER_TEMP/candidate.json"
      - name: Compare
        env:
          CHANGE: ${{ github.event.pull_request.title }}
        run: |
          redcell regression compare "$RUNNER_TEMP/baseline.json" "$RUNNER_TEMP/candidate.json" \
            --expectations "baseline/$EXPECTATIONS" \
            --candidate-expectations "candidate/$EXPECTATIONS" \
            --baseline-run-id "base-$GITHUB_RUN_ID" --candidate-run-id "cand-$GITHUB_RUN_ID" \
            --change "${CHANGE:0:240}" \
            --out comparison.json --html comparison.html
      - name: Upload the reports
        if: ${{ !cancelled() }}
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: redcell-comparison
          path: |
            comparison.json
            comparison.html
          if-no-files-found: warn
```

## Exit codes

| Exit | Meaning | What to do |
| --- | --- | --- |
| `0` | Every case is known and none fails in the pull request | Nothing |
| `1` | A case fails in the pull request: a security, task or control regression, or a failure that already existed | Open `comparison.html` from the artifact. Cases that block the release come first |
| `3` | A result is unknown, for example because an export was incomplete, or a report could not be written | Check the gaps listed for incomplete cases |
| `4` | The inputs are invalid or cannot be compared | Read the job log. A pull request that changes the expectations is incomparable by design |

An existing failure blocks the release as well. The comparison reports what the
pull request would ship, not only what it changed.

## Notes

- **Expectations come from both sides.** Each side's copy of the expectations
  is passed in, and the comparison stops with exit `4` if they differ. Review a
  change to the expected outcomes on its own, then compare against the new
  baseline.
- **The pull request title goes through an environment variable.** Writing
  `${{ github.event.pull_request.title }}` into the script directly would let a
  title inject shell commands. The title is cut to the 240 characters that
  `--change` accepts.
- **Investigate locally.** Download the artifact and open `comparison.html`.
  Each case shows a `redcell analyst compare` command to run next to
  `comparison.json`. Analyst does not run in this job.
- **Reading the report.** [Compare two host runs](RELEASE_REGRESSION.md#compare-two-host-runs)
  explains each change type, and [Offline HTML report](RELEASE_REGRESSION.md#offline-html-report)
  describes the page.

## Rehearse a baseline upgrade

From a Linux or macOS checkout with the development dependencies installed,
run the following step in CI after installation.

```sh
python -m scripts.check_recapture
```

This exercises the installed CLI in a fresh directory under `runs/`. The
host checks the receipt. Both application revisions return the same receipt,
but the second writes twice. The script checks the manifest, host status,
baseline identity, ledger count, reason and change classification. The
[automated test](../tests/test_recapture.py) uses only the current build.
It captures a fresh baseline, then compares the unchanged application,
the duplicate posting and the restored application against it.

Run the following command manually to collect and compare with the older
build, read its report with the current build, check that an incompatible
baseline is rejected and verify rollback. Supply the interpreter inside
a separate virtual environment with pytest and a trusted older build that
writes alignment version 10.

```sh
python -m scripts.check_recapture --previous-python /path/to/old/.venv/bin/python
```

| Step | Expected CLI exit |
| --- | ---: |
| Collect and compare with the older tool | 0 |
| View the old report with the new reader | 0 |
| Compare directly across incompatible alignment versions | 4 |
| Recapture the original application with the current tool | 0 |
| Compare the unchanged application to that fresh baseline | 0 |
| Compare two postings to the same one-posting baseline | 1 |
| Restore the original application and compare again | 0 |
| Switch back to the older interpreter and original baseline | 0 |

The script prints the project directory. Open `replay.json` there to find
the application hash, manifest paths, alignment and review rules versions.
Each comparison directory contains `refund/comparison.html`. The configuration,
fixture and plan stay fixed. The check also verifies that the original
application and both collected baseline manifests retain their original bytes.

The rehearsal succeeds when each expected result is observed. For a release
job, propagate the actual candidate comparison exit code as in the job above.
