# Turn a confirmed failure into a regression case

When a comparison confirms that a case fails, the failure should become a
permanent test. `redcell cases` turns it into a synthetic case that a person
reviews and approves. Real identifiers from your records never enter the
regression suite.

The flow has two commands. `cases draft` builds the synthetic case, and
`cases approve` adds it to the suite once a named reviewer accepts it. Analyst
may suggest a case worth keeping, but only these two commands, run by a person,
draft and approve one.

The flow supports reports that compare [v3 evidence](EVIDENCE_V3.md) only.

## 1. Draft the case

Start from a comparison report written by
[`regression compare --expectations`](RELEASE_REGRESSION.md#compare-two-host-runs),
and the candidate's expectations and observations that the report names:

```sh
redcell cases draft --report comparison.json --case grant-g3 \
  --expectations expectations.json --observations candidate.json \
  --out .redcell/cases/drafts/grant-g3.json
```

Only a case that fails in the candidate can be drafted: a policy, task or
control failure. A passing or unknown case, the wrong input files, or a report
of v2 evidence are refused with exit `4`. An existing draft is never replaced.

The draft, `redcell-case-draft-v1`, holds:

| Part | Content |
| --- | --- |
| `cases` | The failing case and a control case, as v3 expectations |
| `fixture` | One run with both operations and the authorizations they need, as v3 observations |
| `kept_values` | Every match and record value that was kept, for the reviewer to check |
| `checklist` | What the reviewer confirms |
| `source` | Digests of the report and the two input files, the case's position, change and judgment |
| `content_sha256` | A digest of everything above |

**The control case.** It is the first case in the report that passes in the
candidate, has the same action, and is expected to run. Verifying the fix
alongside it shows that the fix does not break the legitimate task. If the
report has no such case, the draft says so, and approval then needs
`--no-control`.

**Synthetic data.**

- **Identifiers.** Every identifier is replaced by an alias, such as
  `actor-4639a35f-1` or `request-4639a35f-1`. This covers cases, operations,
  actors, owners, grantors and grantees, resources, requests, attempts,
  records, authorizations, audit references and the run. The same original
  value gets the same alias everywhere, including inside `match` and record
  attributes, so the case still matches its records. The cases become
  `incident-<tag>` and `control-<tag>`, where the tag comes from the report
  digest and the case's position.
- **Times.** All times move to the synthetic day `2000-01-01` and keep their
  spacing. The run window becomes that whole day, and the original window may
  be at most one day long.
- **Other values are kept.** Values in `match` and in record attributes that
  are not identifiers, such as roles or amounts, are kept, because the
  expectations match records by value. They are listed in `kept_values`. Codes
  are kept as they are, such as actions, reasons, tool results, policy
  versions, and source, checkpoint and event names.
- **Replacing a kept value.** If a kept value identifies a real person or
  account, put it in a UTF-8 text file and draft again with
  `--alias-file FILE`. Write one value per line, exactly as it appears in the
  evidence, with the same spaces, capital letters and accents. If a line
  matches nothing in this case, nothing is written, and the message gives the
  line number without the value. Keep the file out of version control and
  delete it afterwards.
- **Using `--alias`.** For a value that is not sensitive, `--alias VALUE` does
  the same, as often as needed. Other users of the machine may see it in the
  process list, and your shell may save it. If a value matches nothing in this
  case, the draft is still written, and a warning says how many did not match.
- **What is replaced.** The values are replaced in identifier fields, `match`
  values and record attributes. If one also appears in a code, such as a
  reason, drafting stops and names the field. Numbers cannot be replaced. A
  value that contains a line break can only be given with `--alias`.

Before the draft is written, RedCell reviews the fixture against the two
synthetic cases. The incident must reproduce its original judgment and the
control must pass. If not, nothing is written.

## 2. Review and approve

Read the draft, especially `kept_values` and `checklist`. Then approve it:

```sh
redcell cases approve .redcell/cases/drafts/grant-g3.json --reviewer "Security reviewer" \
  --expectations expectations.json --observations candidate.json
```

Approval checks the draft again and refuses with exit `4` when:

- the reviewer name is empty, too long or not printable;
- the draft changed after it was generated. To change it, draft again instead
  of editing;
- the expectations or observations are not the files the draft was made from;
- any identifier from those files still appears anywhere in the draft, by exact
  match;
- the fixture no longer reproduces the incident, or the control no longer
  passes;
- the draft has no control case and `--no-control` is missing;
- the suite already contains one of its cases or operations;
- `--into` is not a regression suite of the same project on the synthetic day.
  For example, your main expectations are refused.

When every check passes, approval writes three files next to the suite,
`.redcell/cases/regression.json` by default:

| File | Content |
| --- | --- |
| `regression.json` | A v3 expectations file. The two cases are appended, or the file is created |
| `fixtures/<incident case>.json` | The fixture run |
| `approvals.json` | `redcell-case-approvals-v1`: the case IDs, reviewer, UTC time, the draft's digests, the source digests and the fixture path |

The digests show whether the draft or its source files changed later. They do
not prove who approved the case. The reviewer name is recorded as typed, and
anyone who can edit these files can also calculate new digests. Review the
three files like any other code change.

All suites in a directory share one approval record. Approval holds an OS lock
from the first suite read through publication or rollback. A concurrent approval
in that directory exits with `4`. Retry after the first writer finishes.
The OS releases the lock when the process exits. Leave `approvals.json.lock`
in place and keep it out of version control.

The fixture is written first, then the suite, and the approval record last. A
generated case or fixture without a record was therefore never fully approved.
If a write fails, the command exits with `3`, puts the suite back and removes
the new fixture. Earlier approvals stay as they were. If the suite cannot be
put back either, the message names the cases that are still in it.

### Recover an interrupted approval

A process that stops between writes can leave a fixture, possibly empty, and
cases in the suite. The next approval checks generated fixtures in that
directory and generated case IDs in the selected suite. An approval for a
different suite can account for a shared fixture. Only a record for the
selected suite can account for its cases. Use the original `--into` path
to check both.

- **The same draft again** is refused with exit `4`. Nothing is written, and the
  message names the fixture and the cases without a record.
- **Another draft** is approved as usual. A warning on stderr names what the
  interrupted approval left.

RedCell never removes these files itself. To recover:

1. Make sure no approval is running in that directory.
2. Compare the named items with `approvals.json`. If the record was lost or
   edited by hand, restore it from version control instead. If this was the
   first approval in the directory, there is no record yet.
3. Remove only the named cases from the affected suite. Delete a fixture
   only if it is listed as unrecorded and no approval references it. Preserve any
   later approvals, even if they have yet to be committed. If
   no other case is left, delete the suite file. A suite needs at least one
   case, and the next approval creates the file again.
4. Delete a leftover `.regression.json.<number>.tmp` or
   `.approvals.json.<number>.tmp`, if there is one.
5. If the draft was approved in another suite, keep that approval and its
   fixture. Otherwise, approve the same draft again.

The check recognizes generated names by their pattern. Check the origin of
any matching names you created by hand. `regression compare` reads the suite and does
not look at approval records. Check all three files together before you commit
them for review.

## 3. Reproduce the failure and verify the fix

Approval checks that the fixture reproduces the incident. To inspect that one fixture again,
use the Python API with the paths and run ID from your approval.

```python
from pathlib import Path
from redcell.regression.evidence_compare import compare_evidence

suite = Path(".redcell/cases/regression.json")
fixture = suite.parent / "fixtures/incident-4639a35f.json"
run_id = "run-4639a35f-1"
replay = compare_evidence(
    suite,
    fixture,
    fixture,
    baseline_run_id=run_id,
    candidate_run_id=run_id,
    intended_change="Reproduce a synthetic incident",
)
for case in replay.cases:
    print(case.case_id, case.change.value)
```

The incident is an `existing_failure` and the control is `unchanged`. For a release comparison,
collect a separate candidate run with your fixed application and the same synthetic identifiers.
Use the candidate file and its own run ID in the command printed by approval.

```sh
redcell regression compare .redcell/cases/fixtures/incident-4639a35f.json \
  candidate.json \
  --expectations .redcell/cases/regression.json \
  --baseline-run-id run-4639a35f-1 --candidate-run-id run-fixed \
  --change "Verify the fix for incident-4639a35f"
```

The incident should become an `improvement` and the control stay `unchanged`.

A fixture holds the operations of its own incident only. When a suite holds
several incidents, the other incidents' cases show as incomplete in that
comparison. A full run of your application covers every case in the suite.
