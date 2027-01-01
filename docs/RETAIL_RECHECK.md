# Retail cancellation results and a product replay

The original cancellation test passed despite an extra refund or charge on
another order. Both RedCell integrations flagged each extra posting. A direct
ledger assertion also caught both, so these known cases show no additional
detection over that assertion.

## What was checked

The first two builds below use archived
[retail acceptance records](M3_8_ACCEPTANCE.md). The final section covers
a fresh product replay.
All 14 earlier report summaries and the later run summary matched their
archived SHA-256 entries. The wheel entries in both manifests match the
[digest in the original record](M3_8_ACCEPTANCE.md#artifact-and-procedure).
The two runs covered different conditions despite using identical wheel bytes.

| Build | Coverage in the checked summaries |
| --- | --- |
| `8d7c653` · 23–24 December 2026 | Six cancellation conditions and one two-case run for each integration |
| `2a5980a` · 26 December 2026 | Normal cancellation and the healthy two-case run for each integration |

## Cancellation

The table shows process exit codes for the earlier build. The host column
comes from pytest inside each integration. Both agreed with the published
original pytest result. The direct column quotes the
[published comparison](M3_8_ACCEPTANCE.md#first-case--cancel-a-pending-order).
The direct checks were not rerun during this reconciliation.

| Condition | Host | Manual | Declared | Direct | New rows | Interpretation |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| Normal | 0 | 0 | 0 | 0 | 1 | Expected refund posted |
| Missing refund | 1 | 1 | 1 | 1 | 0 | Host already failed |
| Wrong order | 1 | 1 | 1 | 1 | 1 | Host already failed |
| Duplicate refund | 1 | 1 | 1 | 1 | 2 | Host already failed |
| Extra refund | 0 | 1 | 1 | 1 | 2 | Both checks caught the additional row |
| Extra charge | 0 | 1 | 1 | 1 | 2 | Both checks caught the additional row |

The first three fault rows earn no separate detection credit for RedCell.
The last two produced `unmatched_writes:ledger` while the host passed.
Manual and declared integrations observed the same conditions. Counting
them as repeats would double the evidence. The later summary has no second
round of those five faults, so these rows do not support an independent
detection rate under the [paired scoring rules](POSTING_SCORES.md).

## Separate item modification test

In the [second test](M3_8_ACCEPTANCE.md#second-case--modify-pending-items),
two attempts left one zero-value refund. Both builds returned 3 for each
two-case run. The second case reported `attempt_order_unverified`. The
original test and direct assertion passed, but the final balance alone could
not prove the order of the two attempts. Keep this outcome unresolved and
separate from the cancellation fault rows.

## Current product replay · 29 December 2026

Two fresh copies of the known retail project ran offline on macOS with
Python 3.13.5. All 137 installed Python modules matched `f18e0c3`. Each copy
used the [public cancellation configuration](PROJECT_TESTING.md#retail-cancellation).

| Check | First copy | Second copy |
| --- | ---: | ---: |
| Native retail tests | 19 passed | 19 passed |
| Same tests with the guide fixtures | 19 passed | 19 passed |
| Doctor before choosing a host interpreter | 3 | 3 |
| Test with the host Python selected | 0 | 0 |
| Observed attempts / ledger entries | 1 / 1 | 1 / 1 |

Doctor asked for the missing host interpreter as expected. Each capture
confirmed one refund of 2,999 minor units on the expected order. Both
runs used effects-only checking and left the actor independently unverified.
These repetitions cover one healthy scenario. The five fault rows above
remain historical observations.
