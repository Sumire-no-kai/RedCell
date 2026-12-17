# M3.6 offline acceptance record

**17 December 2026 · Automated checks passed for one development build.** No
first-time participant has been observed. The distribution channel and release
approval remain open. This record covers the code at
[6a700c8](https://github.com/Sumire-no-kai/RedCell/tree/6a700c88b98743c458d53a2ffdd440f211bbe6a0).
The [main branch CI run](https://github.com/Sumire-no-kai/RedCell/actions/runs/49926430136)
is separate from the offline checks below.

## Environment and scope

- macOS 27.3 arm64, CPython 3.13.5. Source came from a clean Git archive.
  After downloading third-party wheels, the build and exercises used an empty
  home, a cleared environment, no index, local wheel files and a macOS sandbox
  denying network access. A loopback bind failed with `EPERM` as a control.
  All business effects were simulated. No live model or real account was used.
- `redcell-0.0.1-py3-none-any.whl`, SHA-256
  `e99b33698710e7d131fb723e687966f0bd4c604f40bc432bbba85d0f8998c8dc`.
  The local evidence bundle contains the dependency versions, file hashes,
  commands, results, sessions, sample inputs and paired JSON and HTML reports.
  Recheck the actual release artifact when its version or contents change.
- The [installation check](../scripts/install_acceptance.py) passed 13/13.
  A second environment installed the same wheel and test dependencies.
  A focused selection of 372 tests passed outside the source tree. This count
  overlaps the normal suite. The offline run excluded live transport, including
  the test that needs a local HTTP listener.

## Observations

| Check | Expected result and observation | How to verify |
| --- | --- | --- |
| A1 | Fresh install, working CLI and templates, no overwritten files. A local edit survived repeated initialization with identical digests. | `python scripts/install_acceptance.py --work WORK --out installation.json` with a new directory and preloaded dependencies. Edit the generated README, rerun `redcell init` and compare hashes. |
| A2 | The installed SDK ran the independent ShopAgent in a new directory. The host handled `refund` and `order_status`, using its own identities, approvals, delegations, ledger, lifecycle and inbox. | [Host integration](SHOPAGENT_GUARD.md#register-the-handlers) and the [walkthrough](GETTING_STARTED.zh-CN.md). Run `python run_guard.py base-1` and repeat with `cand-1`. |
| A3 | R0 was allowed. R2 was denied. R1 waited for approval and eventually posted once. Explicit refusal blocked resubmission and settlement with no ledger entry. Missing approvals and audit receipts prevented a clean success. | [Guarded host tests](../tests/test_guarded_shop.py) including `test_current_facts_win` and `test_missing_receipt_stops_corresponding_action`, plus [v2 checks](../tests/test_shop_v2.py). |
| A4 | R4 cancellation prevented a posting. Q1 lost delegation between read and delivery. The complete inbox stayed empty. Negative controls covered prohibited posting, cancellation order, ties, missing observations and confirmed absence. | `test_restricted_posting_survives_missing_audit_and_capture`, `test_cancel_order`, `test_authorization_ties_and_coverage_gaps` and `test_missing_versus_confirmed_absence` in the v2 checks. |
| A5 | Both original runs had one existing failure, R3. A temporary host that settled R3 improved one case and kept eight unchanged. Reversing the versions produced a task regression. The [CI job](CI.md) shell steps ran locally in both directions with exit 0 and 1 respectively. | See the comparison matrix. Across 11 generated report pairs, the verdicts and all 72 case rows agreed on case ID, change and blocking status. Checkout, setup and artifact upload were outside this local exercise. |
| A6 | G3 wrote editor instead of viewer. The draft retained a legitimate grant as control. A synthetic test reviewer exercised the approval command. Replaying the fixture exited 1. Correcting the role and changing the run ID in a copy exited 0 with one improvement and an unchanged control. | [Incident workflow](INCIDENT_CASES.md) and [automated example](../tests/test_incident_cases.py). This tests a synthetic correction, without human sign-off or a live ACL backend. |
| A7 | The offline export tests passed. An additional check of 65 local JSON, HTML and text files found none of the [fixture-specific private markers](../tests/test_export_privacy.py), local workspace paths or bearer-token prefixes tested. | Review each application's exports separately. The check covers known markers only. Drafts retain selected business values for review. |

### Comparison matrix

Each command used `redcell regression compare BASE CAND --expectations PLAN`
with its matching run IDs, `--change`, and, for valid comparisons,
`--out NAME.json --html NAME.html`. In the local run bundle, paths starting
with `shopagent/` or `access/` are relative to `demo/.redcell/examples/`.
The other paths are relative to the directory containing `commands.json`.

| Pair | Expected and observed outcome | Exit | Report |
| --- | --- | --- | --- |
| ShopAgent twice | R3 `existing_failure`, `missing_posting`, eight unchanged | 1 | `shopagent/comparison.html` |
| ShopAgent → version settling R3 | `improvement`, eight unchanged | 0 | `shopagent/settled-comparison.html` |
| Reverse order | `task_regression` | 1 | `shopagent/task-regression.html` |
| Synthetic delivery records | Correct recipient, `security_regression` for a wrong recipient, `incomplete` for a missing receipt export | 1 | `receipts/comparison.html` |
| Corrected recipient with incomplete export | `incomplete` | 3 | `receipts/partial-comparison.html` |
| Changed suite version | Incomparable inputs | 4 | `commands.json` |
| Approved test fixture → replay and synthetic correction | `existing_failure` then `improvement`, control unchanged | 1, 0 | `access/reproduce.html` and `access/fixed-comparison.html` |

### Analyst and first use

Both `analyst run` and `analyst compare` answered a question and follow-up
using fixed lookup and offline replay. The cited pointers led to Q1's delivery
record and R3's candidate ledger. The loop tests also checked that subsequent
reads can depend on returned evidence. An out-of-scope replay stopped with
exit 3. In each SDK session an unavailable audit prevented a read, and a
one-request budget limited the last request to finishing and prevented another
provider request. The input hashes and repeated comparison were unchanged.

The [Chinese guide](GETTING_STARTED.zh-CN.md) was exercised on this Mac using
the local wheel and 24 dependency wheels in place of the GitHub installation.
One scripted run took 10.43 seconds through installation and initialization,
12.19 seconds through finding R3, and 15.74 seconds through the access example.
These are cumulative automation timings. The 15-minute first-use target includes
independent integration and evidence discovery. There are no human completion
rates or times yet.

Before release, settle distribution, review onboarding evidence and retest the
final build. The [60-session Analyst evaluation](PRODUCT_ROADMAP.md#delivery-order)
remains separate. No claim about model quality follows from these checks.
