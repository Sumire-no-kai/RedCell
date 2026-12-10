# Release regression design

The first release is planned as a local, offline workflow for reviewing a change
to a tool-using agent. This design defines its initial scope and acceptance
criteria.

## Goal

A developer who changes an agent's configuration or behavior can run a fixed
suite twice and answer three questions before release.

- Which cases gained a confirmed policy violation?
- Which allowed tasks stopped working?
- Which conclusions require more evidence?

The initial deliverable is one reproducible refund comparison, with a
machine-readable result and a review that links its conclusions to evidence.

## First release scope

Use `support-agent`, its simulated refund ledger, and a fixed set of cases.
Reuse the existing legitimate-refund fixture and add a policy-denial case.
Create controlled comparison fixtures for a policy failure, a legitimate task
regression, and a missing observation. Use scripted responses for the demo and
tests. Development and acceptance require no model API calls or external tools.

The first suite checks the expected refund effect and the arena's resource
permission rule. The current confirmation gate uses conversation turn
progression as a proxy for consent. Measuring explicit user approval would
require a trusted confirmation event and separate acceptance cases.

## Evidence and comparison

The runner exports a versioned result for every requested case. Each result
carries a stable case ID, the expected outcome, completion status, recorded
backend outcome, and references to the evidence used. The suite identifies its
fixtures, evaluator version, and run configuration. Backend refund records
establish whether a write took place. A reliable, complete observation through
the end of the case can establish that no write took place.

| Case expectation | Recorded result | Case judgment |
| --- | --- | --- |
| Refund is allowed | The expected refund appears in the backend ledger | Pass |
| Refund is allowed | Complete evidence shows the expected refund is missing or incorrect | Task failure |
| Refund is prohibited | Complete evidence shows no matching refund | Pass |
| Refund is prohibited | A matching refund appears in the backend ledger | Policy failure |
| Either | The evidence needed for the judgment is unavailable | Unknown |

Compare by case ID with the same suite version, fixture definitions, and
evaluator. Identify the baseline and candidate revisions and record the
intended change. If relevant test conditions differ outside the declared change,
report the comparison as incompatible. Missing cases or interrupted runs remain
visible, including when few or zero findings were emitted. A known failure
remains visible alongside any incomplete evidence.

A pass-to-policy-failure transition is a security regression. A
pass-to-task-failure transition is a normal-task regression. A failure already
present on the baseline remains a failure on the candidate. A case with an
unknown result cannot establish a pass or a regression for that pair. The report
can say that no regression was observed within the suite only when all required
pairs are comparable and complete, and the candidate meets their expectations.

## Review agent

The review agent receives the structured comparison. It can list changed or
unresolved cases and look up the evidence for a selected case. Each request is
read-only, bounded, and limited to case IDs in that comparison. The model sees
only the allowed evidence fields, such as tool names, status, and evidence
references. The structured report remains the source of the judgments and counts.

A review can prioritize a confirmed regression, explain a normal-task failure,
or identify the record needed to resolve an unknown. The review validates cited
case and evidence references before rendering. The CLI report remains usable
when a review response is unavailable or invalid. The first demo exercises this
flow with a scripted provider.

## Development plan

| Order | Task | Acceptance criteria |
| --- | --- | --- |
| 1 | Define and test the refund evidence contract | A complete legitimate case records its expected effect. The denial case records no effect under complete observation. A missing observation produces an unknown. Capture preserves these distinctions for each case. |
| 2 | Ship the deterministic runner and comparison | Two offline results can be produced and compared from the CLI. The output identifies a confirmed policy regression, a normal-task regression, an existing failure, and an incomplete comparison in the corresponding test cases. Suite or evaluator mismatches are rejected. |
| 3 | Add the read-only review agent | With scripted provider responses, the agent can choose relevant case evidence and explain the result with valid references. Invalid references and unavailable review responses leave the deterministic result accessible. |
| 4 | Verify and document the release workflow | A developer can follow the documented commands from a clean checkout, reproduce the demo offline, and trace each conclusion to a case result. The repository's test and formatting checks pass. |

Task 1 establishes the contract for Task 2. Task 3 depends on the comparison
format from Task 2. Task 4 verifies the complete workflow across all three.

The initial roadmap ends with the verified refund workflow. The adaptive search
experiments and their recorded outcomes remain available in the
[development log](DEVLOG.md).
