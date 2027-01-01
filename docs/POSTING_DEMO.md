# An accepted refund with no ledger entry

## Three-minute walkthrough

Start at the root of the checkout containing this example, using Python
3.11 or newer in a fresh environment. Install the [pinned development
build](../README.md#quick-start) once or use a verified local wheel and
its dependencies. The quick-start pin supplies the CLI. The example and
report data come from this checkout. Once installed, the steps below work
offline.

```sh
redcell init shop
python examples/posting_demo.py
python docs/posting-study/reproduce.py --check
```

`init` creates a separate ShopAgent starter under `shop/.redcell/`. The
posting example writes its own reports under `runs/`. The last command
checks the displayed tables and chart in the [engineering report](posting-study/REPORT.md)
against the accompanying CSV files.

At 1:59, run the same ShopAgent twice from the checkout root. The comparison
exits 1 as expected. The offline Analyst shows `missing_posting` for R3 in
both runs and classifies it as an `existing_failure`.

```sh
(
  set -e
  cd shop/.redcell/examples/shopagent
  python run_guard.py base-1 > base.json
  python run_guard.py cand-1 > cand.json
  redcell regression compare base.json cand.json --expectations expectations-v2.json \
    --baseline-run-id base-1 --candidate-run-id cand-1 --change "ShopAgent control" \
    --out comparison.json --html comparison.html || test "$?" -eq 1
  redcell analyst compare --report comparison.json --baseline-observations base.json \
    --candidate-observations cand.json --question "Is R3 a new failure?"
)
```

| Time | Follow the evidence |
| --- | --- |
| 0:00 | Read the single-write rule in `plan.json`. |
| 0:28 | Check the four comparison exits printed in the terminal. |
| 0:56 | Open the candidate HTML report, expand the case and compare it with `investigation.json`. |
| 1:32 | Verify the repaired ledger and contrast both exports with zero rows. |
| 1:59 | Distinguish a comparison exit from the wrapper's own exit and the ShopAgent R3 failure. |
| 2:17 | Compare the [known retail cases](RETAIL_RECHECK.md) with a direct assertion and review the cost table. |

In `posting_demo.py`, every call returns `accepted`. A test that checks only
this receipt passes in every run. The [v3 plan](EVIDENCE_V3.md) also requires
exactly one ledger entry for order 7 worth 700 minor units. All records are
synthetic. The example runs locally with an in-memory ledger, no credentials
and no model.

## Read the four comparisons

`posting_demo.py` prints a fresh directory under `runs/`. Each comparison
uses the previous observation as its baseline. The first two observations
are independent runs of the same working implementation.

| Compared runs | CLI exit | Change | What the ledger shows |
| --- | ---: | --- | --- |
| reference → baseline | 0 | `unchanged` | Both calls posted one entry. |
| baseline → candidate | 1 | `task_regression` | The candidate skipped the write. The complete ledger is empty. |
| candidate → fixed | 0 | `improvement` | The fix restored the missing entry. |
| fixed → partial | 3 | `incomplete` | The fixed app posted, but the simulated export was truncated. |

Open `candidate-comparison.html` and expand `one-refund`. Check the
candidate's `missing_writes` finding against the empty, complete ledger in
`candidate.json`. Then open `partial-comparison.html`. Both exports show
zero rows, but the missing coverage in `partial.json` leaves the outcome
unknown (`incomplete_source:ledger`).

The script's [Analyst](ANALYST.md) question uses fixed offline lookup to locate
the missing posting. Its cited observations are saved in `investigation.json`.
The directory also contains `plan.json`, five observations and four pairs of
JSON and HTML reports. Each invocation keeps earlier directories intact.

The script exits 0 when all expected outcomes and the explanation match.
For release decisions, use the [comparison command](RELEASE_REGRESSION.md#compare-two-host-runs)
itself. This example illustrates a new regression. The original ShopAgent R3
example still illustrates a failure present in both versions.

## If the results differ

- If Python cannot find the example, check that the checkout contains
  `examples/posting_demo.py`. Installing the wheel alone supplies no checkout.
- If a module is missing, run `python -m pip show redcell` in the activated
  environment. Confirm the source and interpreter. Several builds share
  version 0.0.1 and the PyPI name belongs to another project.
- If a check fails, keep the printed directory. Compare the plan, coverage
  flag and case reason there before running again. When comparing historical
  manifests, [recollect incompatible baselines](CI.md#rehearse-a-baseline-upgrade).
