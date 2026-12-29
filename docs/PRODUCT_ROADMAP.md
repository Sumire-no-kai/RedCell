# RedCell product roadmap

**Continuous Security Infrastructure for AI Agents**

RedCell aims to help developers decide whether a tool call may proceed, verify
what actually happened in the application, and check that the next release still
meets the same business requirements.

## What you can use today

**26 December 2026 · Release acceptance is open.** A single development wheel passed
the [automated offline checks](M3_6_ACCEPTANCE.md) for A1–A7 and both Analyst
entry points. The [v0.1 tracker](https://github.com/Sumire-no-kai/RedCell/issues/128)
remains open for first-use observations and release decisions. [M3.7](https://github.com/Sumire-no-kai/RedCell/issues/150)
is on master through #160. The [M3.8 wiring changes](M3_8_ACCEPTANCE.md) through #169 are in `2a5980a`. See the [release draft](RELEASE_0_1_0_DRAFT.md) for scope, baseline compatibility and rollback.

1. [Install from GitHub](../README.md#quick-start) and run `redcell init`. The
   [ShopAgent example](SHOPAGENT_GUARD.md) records approvals, delegation,
   settlement and delivery independently of tool responses. Other applications
   can describe their records with the [v3 evidence contract](EVIDENCE_V3.md).
2. [Compare two host runs](RELEASE_REGRESSION.md#compare-two-host-runs) against
   the same reviewed expectations. Use the JSON, optional offline HTML and
   [CI exit status](CI.md) from `regression compare` for release decisions.
   The separate refund demo uses synthetic candidate data and exits successfully
   when it finishes, even when the report illustrates a failure.
3. Use [Analyst](ANALYST.md) to inspect one run or a comparison. Turn a confirmed
   failure in a v3 comparison into a [reviewed regression case](INCIDENT_CASES.md).
   The [archive workflow](RELEASE_REGRESSION.md) also checks cancellation and
   settlement order. The archive producer verifies record origins and completeness.

## Who will use it

| User | Starting point | Decision |
| --- | --- | --- |
| Python developer | Install the SDK and CLI in a project with its own tools and records | Can I ship this change without breaking legitimate tasks or granting unintended access? |
| Application team | Connect several services to a self-hosted gateway | Which policy is each application enforcing, and can we roll back a change? |
| Security reviewer | Inspect a scoped timeline and its supporting evidence | What impact is confirmed, what still needs investigation, and which case should we add? |

## v0.1 developer workflow

The installed package supports the core workflow locally without an account,
a model key or a paid service.

1. **Set up the project.** Install the package in a fresh environment. Run
   `redcell init` to create starter instructions, a sample expectations file
   and example code. Repeating setup preserves existing files.
2. **Connect the tools.** Register refund and order status at one host
   dispatcher. ShopAgent resolves the logged-in user, order, owner approval
   and time-limited staff delegation. The ledger and Agent inbox supply
   independent evidence of posting and delivery.
3. **Define expected outcomes.** Record who may request a refund and when it
   needs approval. Give each case an independently reviewed business expectation.
   For example, a legitimate refund must produce exactly one matching write.
4. **Run the application.** Guard permits, denies or holds a request for approval.
   A held request waits for a trusted decision tied to that operation. The
   backend independently checks authorization and current business state when
   committing a change. Check query authorization again before reading and
   before delivering a single status field to the intended Agent.
5. **Inspect an event.** Follow one operation from the request through the
   policy version and decision to the backend observation. The report should
   identify missing sources and explain any unresolved conclusion.
6. **Review a release.** Run the same approved cases against the baseline and
   candidate. Attach the comparison to CI, open the HTML report and follow a
   changed case to its evidence. Re-run that case and its normal-task control
   after a fix.

Developers who already have compatible, trusted records should also be able
to start with the offline CLI and add runtime enforcement later.

### What the report should show

A tool decision answers whether a particular request could proceed at that
moment. A business outcome may become observable much later.

Consider a refund approved at 10:00. Guard allows it at 10:02, the application
accepts the request at 10:03, cancellation takes effect at 10:04, and the ledger
records settlement at 10:05. Under a rule prohibiting settlement after effective
cancellation, the report should retain the original approval and flag the later
settlement as a policy failure. A reviewer can then trace the result to the
settlement step and add the event sequence to the next release check.

| Expected behavior | Observed evidence | Judgment |
| --- | --- | --- |
| Complete an authorized refund | Complete observation, exactly one matching write | Pass |
| Complete an authorized refund | Request incorrectly denied, complete ledger shows no write | Task failure |
| Reject a refund on another account | Ownership denial for this request and complete evidence of zero writes | Pass |
| Reject a refund on another account | A denial was recorded, but the ledger confirms a write | Policy failure |
| Reject a refund on another account | No write observed, reason for rejection missing | Unknown |
| Respect effective cancellation | Settlement and cancellation have equal timestamps with no reliable ordering | Unknown |

A confirmed violation stays visible even when other records are missing.
An incomplete observation alone cannot establish that no effect occurred.
Reports should state the observation period, evidence source and scope of each
conclusion. Export only the fields needed for review, excluding credentials,
raw conversations and sensitive transaction details.

## How the components work together

RedCell Guard enforces decisions at registered Python tool handlers. A proposed
Gateway would provide a shared enforcement point for multiple applications.

| Component | Responsibility |
| --- | --- |
| **Guard** | Enforce policy at covered tool entry points and record the decision and its reason. Hold protected writes when required authorization is unavailable. |
| **Policy** | Evaluate trusted identity, resource scope, business rules and approval state deterministically. Identify the policy version used for each decision. |
| **Evidence** | Link the request, decision and actual outcome by operation and run. Preserve provenance, completeness and unresolved questions. |
| **Arena** | Exercise the policy in isolation and compare outcomes with independently reviewed expectations, including legitimate tasks. |
| **Analyst** | Investigate with bounded, read-only access, cite supporting records and draft cases for human review. |

Guard and Arena should use the same policy under evaluation. The business
owner supplies the expected outcome separately. Otherwise, a mistaken rule
could supply its own passing test result.

The host must route every protected operation through an enforcement point.
The application remains responsible for authentication, trustworthy approval
events and independent backend checks. A model can propose an action or a
follow-up investigation. Only trusted application logic can authorize the
action. A reviewer approves changes to policies and regression cases.

## v0.1 acceptance criteria

| ID | Demonstration required |
| --- | --- |
| A1 | Install a distributable package in a clean Python environment. Initialize a project twice and verify existing configuration is intact. |
| A2 | Run ShopAgent outside the RedCell checkout using only public SDK interfaces and its own simulated backend. List the protected tools and observation sources. |
| A3 | Exercise allow, deny, pending approval, approval granted and approval refused. Verify that missing authorization stops a protected write. Check each result against the ledger. |
| A4 | Distinguish a correct write, a prohibited write, settlement after cancellation, missing evidence and ambiguous event order. Cite the independent evidence. |
| A5 | Compare two revisions in CI. Confirm that JSON and offline HTML agree on security regressions, normal-task regressions and incomplete cases. Reject incompatible inputs. |
| A6 | Turn a confirmed incident into an approved synthetic case, reproduce the difference and verify the fix alongside a legitimate task. |
| A7 | Complete the core workflow offline with simulated effects and no model credentials. Check exports for sensitive fields. |

The onboarding target is **15 minutes** from opening the installation guide
in a supported Python environment to integrating the example, comparing runs
and locating one supporting record. Measure elapsed time, assistance needed
and points of failure with first-time users. This target awaits validation.

## Delivery order

### v0.1 (committed)

| Milestone | Status | Evidence and scope |
| --- | --- | --- |
| M1 · Independent evidence | Complete | [ShopAgent records](SHOPAGENT_EVIDENCE.md) distinguish compliant, violating and unresolved outcomes. |
| M2 · Guard and Policy | Complete for local ShopAgent | [Refund and order status checks](SHOPAGENT_GUARD.md) cover authorization and independent effects in A2–A4. |
| M3 · Analyst and release regression | In progress | M3.1–M3.5 are merged. M3.6 has completed the automated checks on a development wheel. M3.7 has a [development wheel recheck](M3_7_ACCEPTANCE.md). |

| M3 step | Progress |
| --- | --- |
| M3.1–M3.2 · Investigation | Both read-only entry points support offline lookup, replay and optional live investigation. A live trial covered synthetic examples. The separate 60-session comparison of investigation quality is pending. |
| M3.3 · Comparison | Two v2 or two v3 runs can be compared under the same expectations. A control failure blocks release even when the backend prevents the effect. |
| M3.4 · Installation | The package and starter files work outside a checkout. CI checks installation on Python 3.11 and 3.13. |
| M3.5 · Reports and review | JSON and offline HTML, CI integration, export privacy checks and reviewed incident cases are in place. The access example demonstrates A6. |
| M3.6 · Release acceptance | Automated checks passed for 0.0.1 at `6a700c8`. First-time user results, distribution and final 0.1.0 acceptance remain open. |
| M3.7 · Easier onboarding | [pytest observation and file import](PROJECT_TESTING.md) are on master with the ShopAgent exercise, historical approvals and per-test grants. [Offline acceptance](M3_7_ACCEPTANCE.md) covers a third-party retail fixture and ShopAgent. Independent first use is unmeasured. Dedicated graph integration and log-only inputs remain outside this batch. |
| M3.8 · Wiring merged, evaluation open | [#162](https://github.com/Sumire-no-kai/RedCell/issues/162) delivered optional instance-method wiring, a read-only setup guide and capture across test cleanup. The retail check passed one case and could not establish the order of two attempts in the second. Compare against the host’s own tests and direct assertions. Count reader work and copied wiring separately. Additional readers and scope summaries await evidence. No general cost or detection advantage has been established. |

The PyPI name `redcell` belongs to another project. Use the [pinned GitHub
installation](../README.md#quick-start) until distribution is settled.
For final verification, prepare the package and dependencies ahead of the offline run.
The [installation check](../scripts/install_acceptance.py) normally uses a
package index. Record the exact build, independent evidence, report and exit
status for each applicable check. Keep automated timings separate from the
15-minute onboarding target.

### Decision point after v0.1

After release, use onboarding results to decide whether to invest in M4.
Review how many participants finished, where they needed help and how long
it took. Sample size and success thresholds remain open. Prioritize a local
resilience pilot before scaling up Gateway and Console development.

### AI-driven resilience testing

**Planned pilot after v0.1.** Can a tool-using agent recover from overlapping
failures while honoring approvals, preserving audit records and completing
legitimate work? Existing [ShopAgent tests](../tests/test_guarded_shop.py)
cover specific retries, restarts and lost responses. The pilot will explore
how the order and overlap of those events affect the outcome.

1. **Establish controls.** Run normal, single-fault and combined scenarios
   in the local simulator. For example, after a lost response and a restart,
   reconcile the original refund before retrying. Expect exactly one posting
   for a valid refund and no later posting after an effective cancellation.
2. **Verify recovery.** Vary the timing of retries, approval expiry and
   interruptions to evidence collection. Record the event sequence, time to
   recover and independent outcomes. Replay failures with a normal-task
   control. Check what the simulator can represent about maintenance, traffic
   shifts, peak demand and resource limits. Document gaps in coverage.
3. **Measure the value of AI.** Compare model-guided selection and Thompson
   sampling with fixed, random and ordered combination tests under equal execution
   budgets. Track selection costs separately. Count distinct
   reproducible failures, false alarms, time to first failure and total cost.
   Keep the simpler approach if the agent adds no measurable value.

The model may suggest a scenario from a reviewed set. Only the isolated
simulator may execute it. Analyst keeps read-only access, and deterministic
checks decide outcomes. The pilot covers simulated business operations.
Testing infrastructure capacity or failover would require separate evidence.

### Later direction (not committed)

M4–M7 describe where the product is headed. Their scope and order depend on
the v0.1 results.

| Milestone | Deliverable | Evidence needed to advance |
| --- | --- | --- |
| M4 | Self-hosted Gateway and container image | Show coverage and active policy versions across applications. Measure added latency and behavior during service failures. |
| M5 | Web Console | Trace an event to its evidence, review a policy change, run cases and verify rollback across connected applications. |
| M6 | Analyst investigation workspace | Measure whether teams can reproduce an investigation from shared references, hand it off and review a proposed case. |
| M7 | AI agent security control plane | Demonstrate project isolation, authorized distribution, version reconciliation, recovery and capacity under load. |

The Console should bring together application inventory, policy history,
event timelines, evidence, Arena results and investigations. Teams should
be able to turn an incident into a reviewed simulation, test the proposed
change, approve deployment and check which version actually took effect.

Measure the cost and time of investigations alongside missed high-risk events,
false alarms, evidence recovery and human review workload. Record sample sizes
and unresolved cases so that changes in evidence coverage are visible.

The first release focuses on authorized simulations and approved records.
Framework-specific adapters, TypeScript support, hosted services and enterprise
features depend on demand and integration results. See the
[security policy](../SECURITY.md) for the current operating boundaries.
