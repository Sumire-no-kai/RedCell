# Compare reviewed posting checks

From a checkout with RedCell installed, run

```sh
python scripts/summarize_postings.py examples/posting_scores.json
```

The script reads one local JSON worksheet and prints a JSON summary. Invalid
input exits 2. The [worksheet](../examples/posting_scores.json) is synthetic,
separate from the [live execution of the offline example](POSTING_DEMO.md).
It shows two faults, one normal posting and one incomplete export. The direct
assertion catches one of the two faults. Adding an amount check afterwards
catches the second. The original direct score remains 1/2. These numbers
illustrate the scoring convention and provide no estimate of real coverage.

## Prepare one worksheet per project and comparison mode

1. Record independent expectations before examining outputs. Give each distinct
   case a unique `case_id`. A repeat, a different order number or an alternate
   integration mode does not create another independent fault. Keep the build,
   input hashes and review notes with the source records.
2. Set `sample` to `synthetic`, `known` or `independent`. This records the
   reviewer's declaration. The script cannot verify independence. Use
   `truth` of `normal` for a healthy or repaired posting, `fault` for a
   confirmed error, or `indeterminate` if the records cannot resolve it.
   Include a predeclared `reason` for the last two, such as `missing_writes`
   or `incomplete_source:ledger`. Use short, non-sensitive labels.
3. For each clean run, supply `original` (the host's own check), `redcell`
   and `direct` (the stand-alone business assertion). A reviewer maps each
   result to the statuses below. A tool crash, configuration error, incompatible
   input or missing run cannot be scored. Record such exclusions separately.
4. Supply two rounds in order. After a disagreement, supply all five rounds.
   Compare status and reason for the scored checks. Ignore the original
   check on indeterminate cases and assess location separately. A disagreement
   in scored outcomes stays in `unstable`, outside all paired denominators.
   A stable case contributes once. The summary never takes a majority vote.

| Reviewed status | Interpretation |
| --- | --- |
| `pass` | The check passed. Omit the reason. |
| `fail` | A business check failed. Include the observed reason if known. For RedCell this requires host success and a confirmed failure. |
| `incomplete` | The check could not decide. Record the missing evidence when known. |
| `host_failed` | The host test failed under RedCell. This cannot earn RedCell a detection. |

## Read the result

- `unstable` lists excluded case IDs. For each one, `unstable_details` shows
  which checks changed status or reason across five rounds (`unstable`) and
  the grade of each consistent check. The original check remains `unscored`
  for indeterminate cases. Report stable differences separately in the opening
  paragraph, including each fault the direct assertion consistently detected
  and RedCell consistently missed. These cases stay outside the paired rates.
- Only a matching failure reason earns a detection. A pass on a fault,
  an unknown outcome, a different reason and a host failure are separate
  categories. All four stay in the fault denominator. For a detected fault
  set `located` only if the reviewer checked whether the output identifies
  the record, actual value and expected value. Only matching assessments from both rounds
  enter the location count.
- A normal case with incomplete evidence counts as unresolved, separately
  from a false alarm. An indeterminate case requires the correct explanation
  of what is missing. RedCell must return incomplete. A direct check may also
  fail with that explanation. The original test is unscored on this group.
  Empty denominators yield null rates.
- For a stable fault missed by the direct assertion, record any later minimal
  correction under `direct_plus`, with `added_lines` and its own repeated
  `runs`. The summary shows this separately. Without a follow-up the result
  is `not_assessed`. Inspect both directions of disagreement in `comparisons`
  before drawing conclusions. The script assigns no winner.
- Optional `costs` has `first` and `additional` entries, each containing
  `redcell` and `direct`. For each, enter nonnegative integer `wiring_lines`,
  `reader_lines`, `python_tokens`, `config_values`, `edits` and `confirmations`.
  Count helpers once, then only incremental changes. Count formatted code
  without comments or blanks, configuration leaves, save-and-run iterations
  and human decisions separately. Supply `seconds` only if observed. The
  summary adds the two line counts and preserves the other units separately.
