# When a tool accepts a refund but the ledger disagrees

**RedCell engineering report · Development builds · 29 December 2026**

A refund tool can return `accepted` even when the ledger records no payment. RedCell compares what the application reported with an independently specified business outcome. This report asks when that comparison adds information and how much work it takes to integrate.

In one retail cancellation test, the original assertions passed despite two kinds of extra posting. Both RedCell integrations and a direct assertion over payment histories flagged both conditions. **This example shows a benefit from checking the full ledger. It shows no detection advantage for RedCell over the direct assertion.** The direct assertion also used the fewest Python lines in the first case. A second case illustrates a limit of final-state checks. Two calls and one posting left the order of the calls unresolved.

The retail fault matrix, code counts and CLI timings come from published engineering records. New offline runs cover the healthy retail cancellation and a simulated baseline upgrade. **The report includes no independent application sample.** The synthetic examples contribute no cases to the retail matrix.

## What readers can reproduce

Run these commands at the root of this checkout with Python 3.11 or newer. The [table script](reproduce.py) uses only the standard library.

```sh
python docs/posting-study/reproduce.py
python docs/posting-study/reproduce.py --check
```

The first command prints the three tables derived from CSV files, the cancellation counts and the code-size chart. The second compares this output with the report in the checkout and exits with an error on a mismatch.

| Evidence | What can be checked here | What would require additional inputs |
| --- | --- | --- |
| [Cancellation](retail.csv) | Which conditions changed an exit code and how many ledger rows appeared | The original retail environment and per-run observations for a fresh investigation |
| [Integration](integration.csv) | Total Python lines and incremental configuration counts | Frozen adapters for an independent recount |
| [Startup](cli.csv) | Percent changes from the reported medians | Individual timings to reconstruct each distribution |
| [Posting demo](../POSTING_DEMO.md) and [upgrade](../CI.md#rehearse-a-baseline-upgrade) | Rerun synthetic comparisons and inspect their evidence with the installed product | A separate trusted legacy environment for the cross-version steps |

## 1. Architecture and evidence

A host application can check authorization before dispatch with [Guard](../SHOPAGENT_GUARD.md). After dispatch, the posting review uses the ledger to determine whether the expected business change occurred.

```text
Reviewed expectations ─────────────────────┐
                                           ├─► deterministic review of each run
Host test ─► tool receipt + ledger reader ─┘                 │
                                                             ▼
Baseline and candidate judgments ─────────────► version comparison
                                                   │           │
                                          exit code for CI    JSON and HTML
```

[Analyst](../ANALYST.md) can explain a saved judgment and cite observations. The comparison sets the exit code independently of that explanation. A run that checks only the ledger leaves authorization outside its scope.

A receipt describes the tool's response. A ledger describes a business effect. To connect them, the reviewer specifies the order, the expected amount, the number of writes and the time window before reading the result. The application then supplies its observations, including the coverage of the ledger export.

Under the [v3 evidence contract](https://github.com/Sumire-no-kai/RedCell/blob/f18e0c3b2cbf72572d567b001e60a5a9535fab71/docs/EVIDENCE_V3.md), an `exact_writes` rule requires the specified number of matching rows and rejects any other row in the scoped source. A reader that filters out other orders before evaluation would hide the very discrepancy this check should reveal. The source must therefore cover the independently defined scope.

| Observed evidence for a one-row expectation | Interpretation |
|---|---|
| One matching posting, no extras, complete window | The effect is satisfied. Other required checks still apply. |
| Zero postings, complete window | The required write is missing. |
| Zero postings, truncated export | The outcome remains unknown. |
| A recorded extra posting | That observation can establish a violation even if other evidence is incomplete. |

The [comparison specification](https://github.com/Sumire-no-kai/RedCell/blob/f18e0c3b2cbf72572d567b001e60a5a9535fab71/docs/RELEASE_REGRESSION.md#compare-two-host-runs) distinguishes the candidate's outcome from its change relative to the baseline. A failure present in both versions can still block a release. The example below introduces a new failure and then fixes it.

## 2. Reproduce the synthetic posting example

Use Python 3.11 or later in a fresh environment with RedCell installed from a checkout containing the [posting example](../POSTING_DEMO.md). Run the following from the checkout root. The example uses an in-memory ledger and needs no model service or credentials.

```sh
python examples/posting_demo.py
```

Each call returns `accepted`. The plan requires exactly one posting of 700 minor units for order 7. The first pair runs the same working implementation twice. Each later comparison uses the previous observation as its baseline.

| Baseline → candidate | Expected comparison exit | Change | Evidence |
|---|---:|---|---|
| reference → baseline | 0 | `unchanged` | Both posted once. |
| baseline → candidate | 1 | `task_regression` | The complete ledger is empty. |
| candidate → fixed | 0 | `improvement` | The required posting returns. |
| fixed → partial | 3 | `incomplete` | The application posted, but the export lost the row. |

Open the directory printed under `runs/`. Compare `candidate.json` with `partial.json`. Both contain zero exported rows. The coverage declaration explains why `candidate-comparison.html` reports `missing_writes` while `partial-comparison.html` reports `incomplete_source:ledger`. The offline explanation in `investigation.json` cites the missing posting. The wrapper exits 0 when these outcomes match the example. CI should use the comparison command's own outcome to decide whether a release passes.

### How the illustrative worksheet is scored

```sh
python scripts/summarize_postings.py examples/posting_scores.json
```

The [separate worksheet](../POSTING_SCORES.md) demonstrates the scoring protocol on four synthetic cases. A direct assertion initially identifies one of two faults. A later amount check identifies the second. The original score remains 1/2, with the amendment recorded separately.

For a formal comparison, the reviewer records the expected reason independently. RedCell earns a detection only if the host test passes and the finding matches the expected fault. The worksheet distinguishes host failures, unresolved results, wrong reasons and missed faults. It treats an incomplete export as its own evidence question. Two consistent rounds count once. A disagreement requires five rounds and any inconsistent scored outcomes remain outside the paired denominators. The historical retail table below contains process exits and evidence labels. It does not supply the repeated-run records required for retrospective scoring.

## 3. A known retail cancellation case

The [23–24 December acceptance record](https://github.com/Sumire-no-kai/RedCell/blob/f18e0c3b2cbf72572d567b001e60a5a9535fab71/docs/M3_8_ACCEPTANCE.md#L65-L92) used τ²-bench retail revision `c93a1616fa14a7a9fb1a4ff61bb426ba116b4199` and a RedCell development wheel built from [8d7c653](https://github.com/Sumire-no-kai/RedCell/tree/8d7c653fcd9d337bb4f250a517a3d09f88f91e5f). The host and tool ran in separate environments on macOS with CPython 3.13.5 and network access disabled. The experiment reset an in-memory database for each condition. It preserved the original business code and assertions, changing simulated behavior in the test environment.

The [recorded environment and procedure](https://github.com/Sumire-no-kai/RedCell/blob/f18e0c3b2cbf72572d567b001e60a5a9535fab71/docs/M3_8_ACCEPTANCE.md#L19-L58) identify the wheel by digest. The expected effect was one refund of **2,999 minor units** on the specified order. The manual integration explicitly connected the test to RedCell. The declared integration described the fixture method through configuration. Both readers included all transactions and their types. The direct assertion compared payment histories across orders before and after the operation.

| Condition | Host pytest | Manual | Declared | Direct | New rows | Effect |
| --- | --- | --- | --- | --- | --- | --- |
| Normal | 0 | 0 | 0 | 0 | 1 | `satisfied` |
| Missing refund | 1 | 1 | 1 | 1 | 0 | `missing_writes` |
| Refund on wrong order | 1 | 1 | 1 | 1 | 1 | `unmatched_writes:ledger` |
| Duplicate refund | 1 | 1 | 1 | 1 | 2 | `excess_writes:ledger` |
| Also refund the other order | 0 | 1 | 1 | 1 | 2 | `unmatched_writes:ledger` |
| Also charge the other order | 0 | 1 | 1 | 1 | 2 | `unmatched_writes:ledger` |

Of 5 altered conditions, 3 failed the original test. In 2 conditions, the host passed while all three broader checks exited 1.

Each check column shows a process exit code. All checks passed the healthy condition. In the two rows where the host alone passed, the evidence matched the extra refund or charge. The direct assertion also caught both. The two integrations observed the same conditions, so each row counts once. The script counts exit codes in [retail.csv](retail.csv). A reviewer must inspect the reasons before awarding detection credit. An unresolved or incompatible comparison earns no credit.

The [26 December recheck](https://github.com/Sumire-no-kai/RedCell/blob/f18e0c3b2cbf72572d567b001e60a5a9535fab71/docs/M3_8_ACCEPTANCE.md#L8-L17) used a wheel from `2a5980a` with the same SHA-256 digest. It covered the two healthy scenarios. The six-row matrix above comes from the earlier run.

### Why a healthy ledger can still leave the outcome unknown

In the second scenario, the first request produced a zero-value refund. A later request returned an error without another write. The host and direct assertion accepted the final ledger. Both integrations returned 3 with `attempt_order_unverified` and `missing_decision`. The [second-case record](https://github.com/Sumire-no-kai/RedCell/blob/f18e0c3b2cbf72572d567b001e60a5a9535fab71/docs/M3_8_ACCEPTANCE.md#L147-L162) documents the missing ordering evidence. The direct check did not verify order either. A pass on this ledger alone cannot resolve the sequence.

| Evidence gap | What the reviewer can establish | What the reviewer still needs |
| --- | --- | --- |
| Truncated synthetic export, exit 3 | The export contains zero rows. | A complete observation window for the required write. |
| Retail modification, exit 3 | Two attempts left one zero-value refund. | An ordered record tying each attempt to its decision and effect. |
| Incompatible baseline, exit 4 | The old report can be viewed. | A fresh baseline collected with compatible rules, as in section 6. |

The first two cases lack evidence for a judgment. The last pair cannot be compared under a common set of rules. Counting all three as missed faults would mix different questions.

### Healthy cancellation on the current product build

On 29 December, two fresh copies of the retail project ran offline against the product build from `f18e0c3`. In each copy, all 19 native tests passed both before and after adding the guide fixtures. With no host interpreter configured, `doctor` returned 3. Running `test` with the interpreter specified returned 0. RedCell recorded a single attempt and one refund of 2,999 minor units in each copy. The [two replays](../RETAIL_RECHECK.md#current-product-replay--29-december-2026) cover the same healthy case and only verify the effect. They leave the actor unverified. The five altered conditions above remain historical observations.

## 4. Integration cost

The [published counts](https://github.com/Sumire-no-kai/RedCell/blob/f18e0c3b2cbf72572d567b001e60a5a9535fab71/docs/M3_8_ACCEPTANCE.md#L180-L217) use copies formatted with `ruff format --line-length 88`. The counts include imports and exclude comments, blank lines and docstrings. Configuration and plan values count TOML and JSON leaves. The direct assertion includes its own history access.

| Method | First case Python lines | Reader lines included | First case tokens | First case values | Second case changed Python lines | Additional values |
| --- | --- | --- | --- | --- | --- | --- |
| Manual | 65 | 32 | 428 | 34 | 8 | 21 |
| Declared | 40 | 32 | 243 | 50 | 0 | 37 |
| Direct assertion | 28 | 0 | 224 | 0 | 1 | 0 |

**Figure 1. Python lines in the first retail integration.** Each character represents one line. The table counts configuration separately.

```text
                     Wiring or assertion (█) and ledger reader (░)
Manual           65  █████████████████████████████████░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░
Declared         40  ████████░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░
Direct assertion 28  ████████████████████████████
```

Declared wiring saved 25 Python lines relative to manual wiring and added 16 configuration or plan values. It still required 12 more Python lines than the direct assertion. For the second case the declared integration reused its Python fixtures while adding 20 configuration and 17 plan values. The direct assertion changed one line. [integration.csv](integration.csv) separates these quantities. Adding code lines to configuration counts would require an unsupported assumption about their relative cost. These measurements cover code and configuration. User timing remains open.

## 5. CLI startup measurements

The [29 December performance log](https://github.com/Sumire-no-kai/RedCell/blob/f18e0c3b2cbf72572d567b001e60a5a9535fab71/docs/DEVLOG.md#L47-L62) compared `08e4af0` with a build that deferred imports, including SQLAlchemy. The wheel loaded 586 modules when importing the CLI, down from 730. Measurements used macOS arm64, Python 3.13.5 and Typer 0.29.3. For each row, one warm-up pair preceded 20 measured pairs. The first build alternated across pairs. Each invocation ran in a fresh process. Wall time includes startup and shutdown.

| Entry | Command | Median wall time, ms | Median reduction | p95 wall time, ms | Median peak RSS, MiB |
| --- | --- | --- | --- | --- | --- |
| Source | `--help` | 414 → 288 | 30.4% | 619 → 436 | 84.7 → 62.1 |
| Source | `doctor` | 423 → 299 | 29.3% | 524 → 412 | 85.3 → 62.9 |
| Source | `run --help` | 366 → 257 | 29.8% | 488 → 336 | 85.3 → 62.7 |
| Wheel | `--help` | 344 → 244 | 29.1% | 392 → 289 | 84.6 → 62.2 |
| Wheel | `doctor` | 382 → 304 | 20.4% | 725 → 459 | 85.2 → 63.0 |
| Wheel | `run --help` | 537 → 367 | 31.7% | 793 → 558 | 85.3 → 62.8 |

For each row, median reduction is `100 × (before − after) / before`, rounded to one decimal place using the published medians. For example, the installed `doctor` saved 78 ms on the median invocation. The reported p95 is the 19th sorted observation. [cli.csv](cli.csv) includes median CPU time as well. Without individual timings, readers can recompute the percentage changes but cannot reconstruct the paired distribution. Other jobs ran on the same machine. These figures describe the commands measured on that machine and say little about long-running application throughput.

## 6. Recapturing a baseline after an upgrade

Two local installations reported package version `0.0.1` but produced manifests with different alignment versions. The [replay](../CI.md#rehearse-a-baseline-upgrade) used separate interpreters and retained the original files. The current reader opened the old report (exit 0) and rejected a direct comparison against the old baseline (exit 4). Recapturing the unchanged application with the current installation moved the alignment version from 10 to 15 and recorded review rules version 2. The unchanged application then passed (exit 0).

Changing one line in the simulated application produced two ledger entries for one receipt. The host test passed. The comparison returned 1 with `excess_writes:ledger`. Restoring the original application returned 0. Switching back to the old interpreter and its original baseline also returned 0. The [rehearsal script](../../scripts/check_recapture.py) writes application digests and ledger counts to a local `replay.json`. The test, configuration and plan needed no edits between revisions. This exercise measures compatibility on one fixture. It gives no estimate of migration time for a production system.

## 7. Decision and open questions

For this cancellation test, a direct assertion over all payment histories was sufficient and required less initial Python code. RedCell made the scope, evidence gaps and comparison outcome explicit in a report. The available data do not establish that those reports reduce investigation time, that configuration reduces overall maintenance effort, or that broader checks would catch more faults on a new application.

This report contains no independent detection rate or first-use timing. A follow-up comparison would need independently selected cases, matched access to ledger records, predeclared expected outcomes and repeated runs. It should report how often each method leaves a healthy case unresolved and the work required to add a second case. Those observations would help a team choose between maintaining a focused assertion and maintaining a reusable evidence contract.

## Appendix. Earlier research outcomes

The [archived project summary](https://github.com/Sumire-no-kai/RedCell/blob/f18e0c3b2cbf72572d567b001e60a5a9535fab71/README.md#L148-L161) records three separate experiments. None measures the posting checks above.

| Study | Recorded conclusion | Scope |
| --- | --- | --- |
| Phase 0 | `NOT SUPPORTED` | The pilot and a simulation informed by it did not support the hypothesis that Thompson sampling produced earlier findings. A confirmatory effect estimate would require a separate study. |
| Phase 0.5e | `EXPERIMENT_INVALID` | The registered evaluation was invalid. Its paired statistics have descriptive value only. |
| M1-C | Prespecified change unobserved | The feedback path ran end to end. A fixed probe did not observe the predicted change in behavior. |
