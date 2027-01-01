# 0.1.0 release notes and distribution decision · draft

**Unreleased.** The package inspected on 26 December 2026 is still 0.0.1
at [2a5980a](https://github.com/Sumire-no-kai/RedCell/tree/2a5980a09d9a6848b47f2de594266fdd714438af).
Repeat the checks with the actual release candidate after review. Never
publish the development artifact under a different filename.

## Who should try it

Python teams with isolated tests for agents that change business state can
check the ledger after a tool returns. A successful reply alone cannot
establish settlement. Start with the [local example](GETTING_STARTED.zh-CN.md)
or [connect an existing pytest project](PROJECT_TESTING.md). Use a separate
environment with Python 3.11 or newer and install pytest 8 or newer for the host.

- On this snapshot, initialize a project, check configuration, capture a
  manually wired test or declare a fixture method, then review expected
  effects and keep the local evidence.
  Compare two host runs using [regression compare](RELEASE_REGRESSION.md).
  Review the blocking case, both sets of evidence and incomplete checks
  before deciding whether to release. Offline Analyst can explain cited records.
- This build includes [project import, historical approvals, isolated grants
  and ShopAgent](M3_7_ACCEPTANCE.md). The [setup guide and declared
  wiring](M3_8_ACCEPTANCE.md) are on master through #169. The wizard prints
  suggestions. Review the method, user, resource and evidence sources.
- [Cleanup capture](https://github.com/Sumire-no-kai/RedCell/pull/166)
  retains writes already observed before cleanup. A changed row can leave
  evidence incomplete. Prefer append-only records. Calls outside the selected
  path and writes before capture can still escape observation.
- No production probing, automatic verification from transcripts, general
  framework interception or proof of all tool coverage. The host runs its
  own fixtures and tests. Disable external side effects. A missing decision
  cannot establish approval. An effects-only pass has limited scope.
  First-use time and formal model comparisons remain unverified.

## Upgrade or remove

Keep the old environment, exact artifact and checksum. Back up reviewed
plans, configuration, adapters and local reports. Install the candidate in
a new environment and run the original tests first. Try initialization in
an empty directory. Existing starter files are preserved. Compare the
templates before copying changes. Run doctor and a controlled test again.
Review incompatible versions or changed rules before collecting a new
baseline. Never relabel an old observation to force a comparison.

### Compatibility observed on 26 December

Both wheels report 0.0.1. Keep the digest alongside each artifact. The older
wheel was `60a96598bc66452079fb4d5d3873f1a41e9aba7364df4a8a7150fc46409b3d82`.
We ran its own manual refund configuration against a disposable host.

| Step | Observed result |
| --- | --- |
| Old package and original baseline | Comparison passed (0), alignment version 10. |
| New package, unchanged configuration | Doctor and viewing the old report passed (0). Direct comparison against that manifest **did not pass** (4). Version 15 requires recapture. |
| New package on both revisions | Rerunning the original host and selecting the new baseline gave 0 for the unchanged case. A duplicate posting gave 1. |
| Restore the old wheel | The original baseline compared again (0). Its bytes, plan, configuration and adapter matched their pre-upgrade hashes. |
| Remove test integration and uninstall | Ordinary pytest passed before and after uninstall. The CLI and Python import were gone. |

A direct comparison across these alignment versions remains **unmet**.
Version 10 cannot attest to the later capture rules. Use the new package to
run the old application first, retain its new manifest, then test the candidate
against that manifest. If the old revision cannot run, retain the original
report as historical evidence and mark the pair incomparable.

To roll back, switch to the previous environment and restore the matching
adapters and configuration. To leave, remove the test-only wrappers and
fixtures you introduced, check ordinary pytest, and uninstall the distribution
in its dedicated environment. Archive or delete local evidence under the
project's retention policy. Keep any application-owned Guard integration
and its dependencies until the application owner replaces them.

### Repeat the comparison check

The [offline upgrade rehearsal](CI.md#rehearse-a-baseline-upgrade) runs
from a source checkout. The 29 December run used separate installations of
the older wheel above and the development build from `f18e0c3`. The new
reader opened the old report and rejected its baseline with exit 4. After
recapture, the unchanged application passed, a duplicate posting failed
with `excess_writes:ledger`, and the restored application passed. The older
environment still accepted its original baseline. Repeat this exercise and
the uninstall check with the release candidate.

## Wheel review · 26 December

| Check | Observation |
| --- | --- |
| File | `redcell-0.0.1-py3-none-any.whl`, SHA-256 `fced22992d1074037e78df0aca5a16704ebf1e5dd514ef782fc05ee4bc2a01f6` |
| Metadata | Name redcell, Python ≥3.11, console entry `redcell.cli:main`, seven runtime dependencies. pytest is a development extra. No private document, database or environment file found among 155 archive entries checked. |
| License | Apache-2.0 classifier and byte-identical LICENSE in dist-info. Recheck bundled notices and dependency licenses before redistributing any offline dependency bundle. |
| Command surface | Checked the installed command tree and option names against 47 shell examples and 45 inline CLI references in the README, top-level docs and example guides. Unknown option control rejected. This does not validate every argument value or execute historical, online or credential-dependent examples. |
| Execution | CPython 3.13.5 on macOS. Both the explicit and default working directories passed 24/24 installation checks. The network-denied installed selection passed 1,168 tests under pytest 9.2.0, including 767 integration tests. One test requiring a loopback listener was outside the selection. Rerun platform CI and the final acceptance matrix before release. |

The [retail check](M3_8_ACCEPTANCE.md) used pytest 9.1.1 in the host. All
19 original tests passed. Manual and declared capture agreed on exit 0 for
the first case and exit 3 for the pair. Two attempts and one write did not
prove attempt order. These results establish neither incremental detection
over strong direct assertions nor first-time setup time.

## Development check · 29 December

The development wheel came from a local checkout with uncommitted changes
on top of `f18e0c3`.
On macOS arm64 with CPython 3.13.5 it passed 24 installation checks,
947 integration tests under pytest 8.0.0 and 602 product checks under
pytest 9.2.0 with network access denied. A separate export test used a
loopback-only model stub and passed. Both Analyst entry points ran offline.
The [three-minute exercise](POSTING_DEMO.md) and [report](posting-study/REPORT.md)
use files from the checkout. Keep this evidence separate from the
[base commit CI](https://github.com/Sumire-no-kai/RedCell/actions/runs/52443625531)
and repeat the matrix on the eventual release candidate. Record the
candidate's commit and wheel digest after building from a clean checkout.

Two measurement questions remain open.

- [Refund test setup](https://github.com/Sumire-no-kai/RedCell/issues/118#issuecomment-7650944064)
  averaged 6.3 ms per helper call at `e545bec`. At `f18e0c3`, `evidence_pair`
  returns the two inputs without computing their comparison. No template
  cache was added or speedup attributed to this change.
- [Historical manifest checks](https://github.com/Sumire-no-kai/RedCell/issues/183)
  at `2a5980a` took a median 1.05 ms of CPU at ten synthetic entries and
  112.16 ms at 1,000. This measured the scan alone. Lock wait, decoding and
  total publication time under concurrent writes still need separate
  measurements before considering an index.

## Distribution choice

| Decision | GitHub release | New distribution name on PyPI |
| --- | --- | --- |
| Installation | Attach the approved wheel, SHA-256 and notes to the approved tag. Users install the matching artifact in a clean environment. | Users install a pinned version by the new distribution name. Keep the import and command stable if compatible. |
| Maintenance | Preserve a stable URL, release manifest and instructions for offline installs. Users must manage artifact updates. | Requires a separately approved name, updated metadata, install and uninstall examples, publishing credentials and a clean migration test. |
| Risks and rollback | Verify the checksum before installation. Reinstall a known previous artifact. GitHub access and dependency availability still matter. | Avoid name confusion and multiple distributions owning the same import. Keep the old environment available and pin the previous known-good version. |

Recommend a GitHub artifact for an initial preview once reviewed. Defer a
new registry identity until the author chooses a distribution name and
approves a separate packaging change. No name lookup, tag or upload was
performed.
