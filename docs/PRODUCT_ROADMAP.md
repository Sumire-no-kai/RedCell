# RedCell product roadmap

**Continuous Security Infrastructure for AI Agents**

RedCell aims to help developers decide whether a tool call may proceed, verify
what actually happened in the application, and check that the next release still
meets the same business requirements.

## What you can use today

The [quick start](../README.md#quick-start) runs an offline refund comparison.
The bundled simulator records ledger writes independently of tool responses.
A separate archive workflow checks the order of cancellation and settlement
events. It can look up missing records locally, with optional model guidance.
The archive producer is responsible for verifying the source and completeness
of the original records.

Use [the comparison commands](../README.md#compare-two-revisions) to review
two recorded runs. The release workflow produces JSON. The demo uses synthetic
candidate observations and exits successfully when it finishes, even when the
report illustrates a failure. Use the verdict from `regression compare` for
a release decision. The [refund specification](RELEASE_REGRESSION.md) defines
the supported evidence, judgments and exit codes.

The [ShopAgent integration](SHOPAGENT_GUARD.md) uses a Python dispatcher for
refunds and order status. Review approvals, delegation, settlement and delivery
from a frozen plan and a separate application export. The
[v1 example](SHOPAGENT_EVIDENCE.md) also runs independently. Package
distribution and setup remain open.

## Who will use it

| User | Starting point | Decision |
| --- | --- | --- |
| Python developer | Install the SDK and CLI in a project with its own tools and records | Can I ship this change without breaking legitimate tasks or granting unintended access? |
| Application team | Connect several services to a self-hosted gateway | Which policy is each application enforcing, and can we roll back a change? |
| Security reviewer | Inspect a scoped timeline and its supporting evidence | What impact is confirmed, what still needs investigation, and which case should we add? |

## v0.1 developer workflow

The first deliverable is a Python package, a CLI, an independent example called
ShopAgent, and JSON and offline HTML reports. The core workflow should run
locally without an account, a model key or a paid service.

1. **Set up the project.** Install the package in a fresh environment. Initialize
   local configuration, policies and reviewed test cases. Repeating setup must
   preserve existing project files.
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

RedCell Guard enforces decisions at registered Python tool handlers. A later
Gateway will provide a shared enforcement point for multiple applications.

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

| Milestone | Deliverable | Evidence needed to advance |
| --- | --- | --- |
| M1 | Independent evidence from ShopAgent | Explain one compliant, one violating and one unresolved outcome from application records. |
| M2 | Guard and Policy in the SDK | Demonstrate the covered execution path, approval behavior and independent effects in A2–A4. |
| M3 | Arena, CLI and release reports | Complete A1–A7 and record onboarding results before evaluating v0.1 for release. |

### Decision point after v0.1

Work on M4 starts only after v0.1 is released and first-time users have tried
it. Their onboarding results decide whether to continue: elapsed time against
the 15-minute target, how many completed the integration, and where they got
stuck. The number of participants and the threshold are still open.

### Later direction (not committed)

M4–M7 describe where the product is headed. Their scope and order depend on
the v0.1 results.

| Milestone | Deliverable | Evidence needed to advance |
| --- | --- | --- |
| M4 | Self-hosted Gateway and container image | Show coverage and active policy versions across applications. Measure added latency and behavior during service failures. |
| M5 | Web Console | Trace an event to its evidence, review a policy change, run cases and verify rollback across connected applications. |
| M6 | Analyst investigation workspace | Compare fixed lookup, single-pass review and multi-step investigation with equal evidence access and budgets. |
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
