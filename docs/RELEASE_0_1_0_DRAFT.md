# 0.1.0 release notes and distribution decision · draft

**Unreleased.** The package inspected on 23 December 2026 is still 0.0.1
at [3e7a717](https://github.com/Sumire-no-kai/RedCell/tree/3e7a717).
Repeat the checks with the actual release candidate after review. Never
publish the development artifact under a different filename.

## Who should try it

Python teams with isolated tests for agents that change business state can
check the ledger after a tool returns. A successful reply alone cannot
establish settlement. Start with the [local example](GETTING_STARTED.zh-CN.md)
or [connect an existing pytest project](PROJECT_TESTING.md). Use a separate
environment with Python 3.11 or newer and install pytest 8 or newer for the host.

- On this snapshot, initialize a project, check configuration, capture a
  manually wired test, review expected effects and keep the local evidence.
  Compare two host runs using [regression compare](RELEASE_REGRESSION.md).
  Review the blocking case, both sets of evidence and incomplete checks
  before deciding whether to release. Offline Analyst can explain cited records.
- This build includes [#156](https://github.com/Sumire-no-kai/RedCell/pull/156)
  with project file import, explicit baselines and the saved-run viewer.
  Since this snapshot, master has gained historical approvals, the pytest
  ShopAgent exercise, per-test grant isolation and [offline acceptance](M3_7_ACCEPTANCE.md).
  Verify the [cleanup fix](https://github.com/Sumire-no-kai/RedCell/pull/166)
  before release. A fixture can clear a forbidden write before observation
  ends. M3.8 declared wiring and setup remain development features.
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

To roll back, switch to the previous environment and restore the matching
adapters and configuration. To leave, remove the test-only wrappers and
fixtures you introduced, check ordinary pytest, and uninstall the distribution
in its dedicated environment. Archive or delete local evidence under the
project's retention policy. Keep any application-owned Guard integration
and its dependencies until the application owner replaces them.

## Wheel review

| Check | Observation |
| --- | --- |
| File | `redcell-0.0.1-py3-none-any.whl`, SHA-256 `60a96598bc66452079fb4d5d3873f1a41e9aba7364df4a8a7150fc46409b3d82` |
| Metadata | Name redcell, Python ≥3.11, console entry `redcell.cli:main`, seven runtime dependencies. pytest is a development extra. No private document, database or environment file found among 150 paths checked. |
| License | Apache-2.0 classifier and byte-identical LICENSE in dist-info. Recheck bundled notices and dependency licenses before redistributing any offline dependency bundle. |
| Command surface | Checked the installed command tree and option names against 39 shell examples and 32 inline CLI references in the README, top-level docs and example guides. Unknown option control rejected. This does not validate every argument value or execute historical, online or credential-dependent examples. |
| Execution | Fresh local install on CPython 3.13.5, 13/13 checks. Initialization twice, matching templates, nine operations with eight passing and R3 missing settlement, comparison exit 1 and cited offline answer. Rerun platform CI and the final acceptance matrix before release. |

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
