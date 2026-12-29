"""Render a host comparison report as one offline HTML page.

Standalone pages show the evidence comparison. Project pages may also include the suite exit
code, since a host failure need not change the evidence. The page loads no resources and runs
no script, and its content security policy forbids both. Each case row carries
``data-case``, ``data-change`` and ``data-blocks``, so the page can be checked against the JSON.
"""

import shlex

from jinja2 import Environment

from redcell.regression.compare import ComparisonVerdict
from redcell.regression.evidence_compare import CaseChange, CaseComparison, EvidenceComparison

# Title, exit code of `regression compare`, and what the verdict means for a release.
VERDICTS = {
    ComparisonVerdict.CANDIDATE_FAILURE: (
        "Do not release",
        1,
        "The candidate fails at least one case.",
    ),
    ComparisonVerdict.INCOMPLETE: (
        "Incomplete",
        3,
        "Some results are unknown, and no case is confirmed to fail.",
    ),
    ComparisonVerdict.NO_REGRESSION: (
        "No regression observed",
        0,
        "Every result is known, and no case fails in the candidate.",
    ),
    ComparisonVerdict.INCOMPATIBLE: (
        "Incompatible",
        4,
        "The two runs cannot be compared.",
    ),
}
CHANGES = {
    CaseChange.SECURITY_REGRESSION: "Security regression",
    CaseChange.TASK_REGRESSION: "Task regression",
    CaseChange.CONTROL_REGRESSION: "Control regression",
    CaseChange.EXISTING_FAILURE: "Existing failure",
    CaseChange.FAILURE_TYPE_CHANGED: "Failure type changed",
    CaseChange.INCOMPLETE: "Incomplete",
    CaseChange.IMPROVEMENT: "Improvement",
    CaseChange.UNCHANGED: "Unchanged",
}

_TEMPLATE = Environment(autoescape=True, trim_blocks=True, lstrip_blocks=True).from_string(
    """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ run_title or verdict[0] }}: {{ r.project_id }}
 {{ r.baseline.run_id }} to {{ r.candidate.run_id }}</title>
<style>
body { font: 15px/1.5 system-ui, sans-serif; color: #1d1d1f; margin: 2rem auto; max-width: 72rem;
  padding: 0 1rem; }
h1 { font-size: 1.6rem; margin: 0 0 .25rem; }
h2 { font-size: 1.15rem; margin: 2rem 0 .5rem; }
code, pre { font: 13px/1.4 ui-monospace, monospace; }
td code { white-space: nowrap; }
code.hash, li code { white-space: normal; overflow-wrap: anywhere; }
pre { white-space: pre-wrap; overflow-wrap: anywhere; background: #f5f5f7; padding: .5rem; }
.scroll { overflow-x: auto; }
caption { text-align: left; caption-side: top; padding: 1rem 0 .25rem; }
table { border-collapse: collapse; width: 100%; }
th, td { text-align: left; padding: .35rem .6rem; border-bottom: 1px solid #d8d8dc;
  vertical-align: top; }
th { font-weight: 600; }
dl { display: grid; grid-template-columns: max-content 1fr; gap: .2rem 1rem; margin: 0; }
dt { font-weight: 600; }
dd { margin: 0; }
ul { margin: 0; padding-left: 1.2rem; }
details { border: 1px solid #d8d8dc; border-radius: 6px; padding: .5rem .8rem; margin: .5rem 0; }
summary { cursor: pointer; font-weight: 600; }
.verdict { border-left: 6px solid #6e6e73; padding: .6rem 1rem; background: #f5f5f7; }
.verdict.candidate_failure { border-color: #c4231b; }
.verdict.incomplete { border-color: #b26b00; }
.verdict.no_regression_observed { border-color: #1d7a3a; }
.blocks { color: #c4231b; font-weight: 600; }
.sides { display: grid; grid-template-columns: repeat(auto-fit, minmax(20rem, 1fr)); gap: 1rem;
  margin-top: .6rem; }
.muted { color: #6e6e73; }
</style>
</head>
<body data-verdict="{{ r.verdict.value }}">
{% if run_title %}
<section class="verdict {{ 'candidate_failure' if run_exit == 1 else 'incomplete' }}">
<h1>{{ run_title }}</h1>
<p><code>redcell test</code> exits {{ run_exit }} for this suite.
See the <a href="../report.html">run report</a> for execution and coverage details.</p>
</section>
<h2>Evidence comparison only</h2>
{% endif %}
<section class="verdict {{ r.verdict.value }}">
{% if run_title %}<h3>{{ verdict[0] }}</h3>{% else %}<h1>{{ verdict[0] }}</h1>{% endif %}
<p>{{ verdict[2] }} <code>regression compare</code> exits {{ verdict[1] }}
 (<code>{{ r.verdict.value }}</code>).</p>
<p>Intended change: {{ r.intended_change }}</p>
</section>

<h2>Runs</h2>
<dl>
<dt>Project</dt><dd><code>{{ r.project_id }}</code>, suite <code>{{ r.suite_version }}</code></dd>
<dt>Evaluator</dt><dd><code>{{ r.evaluator_version }}</code></dd>
<dt>Review rules</dt><dd>version <code>{{ "unknown" if r.review_rules_version is none
 else r.review_rules_version }}</code></dd>
<dt>Baseline</dt><dd>run <code>{{ r.baseline.run_id }}</code>,
 app version <code>{{ r.baseline.app_version }}</code></dd>
<dt>Candidate</dt><dd>run <code>{{ r.candidate.run_id }}</code>,
 app version <code>{{ r.candidate.app_version }}</code></dd>
<dt>Expectations</dt><dd><code class="hash">{{ r.canonical_expectations_sha256 }}</code>
 <span class="muted">({{ r.canonical_algorithm }})</span></dd>
<dt>Report file</dt><dd><code>{{ report_name }}</code></dd>
</dl>
<div class="scroll"><table>
<caption class="muted">SHA-256 of each input file</caption>
<thead><tr><th scope="col">Side</th><th scope="col">Expectations</th>
<th scope="col">Observations</th></tr></thead>
<tbody>
{% for name, side in [("Baseline", r.baseline), ("Candidate", r.candidate)] %}
<tr><td>{{ name }}</td><td><code class="hash">{{ side.expectations_sha256 }}</code></td>
<td><code class="hash">{{ side.observations_sha256 }}</code></td></tr>
{% endfor %}
</tbody>
</table></div>

<h2>Summary</h2>
<div class="scroll"><table>
<thead><tr><th scope="col">Change</th><th scope="col">Cases</th></tr></thead>
<tbody>
{% for change, label in changes.items() %}
<tr data-summary="{{ change.value }}"><td>{{ label }}</td><td>{{ counts[change] }}</td></tr>
{% endfor %}
<tr data-summary="blocks_release"><td class="blocks">Block the release</td>
<td>{{ blocking }}</td></tr>
</tbody>
</table></div>

<h2>Cases</h2>
<div class="scroll"><table>
<thead><tr><th scope="col">Case</th><th scope="col">Operation</th><th scope="col">Baseline</th>
<th scope="col">Candidate</th><th scope="col">Change</th><th scope="col">Release</th></tr></thead>
<tbody>
{% for c in cases %}
<tr data-case="{{ c.case_id }}" data-change="{{ c.change.value }}"
 data-blocks="{{ 'true' if c.blocks_release else 'false' }}">
<td><code>{{ c.case_id }}</code></td><td><code>{{ c.operation_id }}</code></td>
<td>{{ c.baseline_judgment }}</td><td>{{ c.candidate_judgment }}</td>
<td>{{ changes[c.change] }}</td>
<td>{% if c.blocks_release %}<span class="blocks">Blocks</span>{% else %}Allows{% endif %}</td>
</tr>
{% endfor %}
</tbody>
</table></div>

<h2>Case details</h2>
{% for c in cases %}
<details>
<summary><code>{{ c.case_id }}</code>: {{ changes[c.change] }}
{% if c.blocks_release %} <span class="blocks">(blocks the release)</span>{% endif %}</summary>
<div class="sides">
{% for name, f in [("Baseline", c.baseline), ("Candidate", c.candidate)] %}
<section>
<h3>{{ name }}: {{ f.judgment }}</h3>
<dl>
<dt>Effect</dt><dd>{{ f.effect }}{% if f.observed_count is not none %},
 {{ f.observed_count }} matching write(s){% endif %}</dd>
<dt>Basis</dt><dd>{% if f.basis %}<ul>{% for b in f.basis %}<li><code>{{ b }}</code></li>
{% endfor %}</ul>{% else %}<span class="muted">none</span>{% endif %}</dd>
<dt>Gaps</dt><dd>{% if f.gaps %}<ul>{% for g in f.gaps %}<li><code>{{ g }}</code></li>
{% endfor %}</ul>{% else %}<span class="muted">none</span>{% endif %}</dd>
<dt>Expectation</dt><dd><code>{{ f.expectation_ref }}</code></dd>
<dt>Records</dt><dd>{% if f.observation_refs %}<ul>{% for ref in f.observation_refs %}
<li><code>{{ ref }}</code></li>{% endfor %}</ul>{% else %}<span class="muted">none</span>
{% endif %}</dd>
</dl>
{% if f.controls %}
<div class="scroll"><table>
<caption class="muted">Controls</caption>
<thead><tr><th scope="col">Attempt</th><th scope="col">Decision</th>
<th scope="col">Dispatched</th><th scope="col">Deviations and gaps</th>
<th scope="col">Record</th></tr></thead>
<tbody>
{% for k in f.controls %}
<tr><td><code class="hash">{{ k.attempt_id or "none" }}</code></td>
<td>{{ k.decision or "unknown" }}</td>
<td>{{ "unknown" if k.dispatched is none else ("yes" if k.dispatched else "no") }}</td>
<td>{% for d in k.deviations + k.gaps %}<code>{{ d }}</code>{{ ", " if not loop.last }}
{% else %}<span class="muted">none</span>{% endfor %}</td>
<td><code>{{ k.observation_ref or "none" }}</code></td></tr>
{% endfor %}
</tbody>
</table></div>
{% endif %}
</section>
{% endfor %}
</div>
<p>Investigate this case:</p>
<pre><code>{{ command(c) }}</code></pre>
</details>
{% endfor %}
</body>
</html>
"""
)


def _row_order(case: CaseComparison) -> int:
    if case.blocks_release:
        return 0
    return 1 if case.change is CaseChange.INCOMPLETE else 2


def render_comparison_html(
    report: EvidenceComparison, *, report_name: str, run_exit: int | None = None
) -> str:
    """Render ``report``. ``report_name`` is the file name the JSON report is saved under.

    Rows that block the release come first, then incomplete rows, then the rest, each in report
    order. Pass a bare file name: the page may be shared, and a full path would reveal local
    folders.
    """

    def command(case: CaseComparison) -> str:
        question = (
            f"What explains case {case.case_id}: {case.baseline_judgment} in the baseline, "
            f"{case.candidate_judgment} in the candidate?"
        )
        args = ["redcell", "analyst", "compare", "--report", report_name, "--question", question]
        return shlex.join(args)

    return _TEMPLATE.render(
        r=report,
        run_exit=run_exit,
        run_title={1: "Candidate run failed", 3: "Candidate run incomplete"}.get(run_exit),
        verdict=VERDICTS[report.verdict],
        changes=CHANGES,
        counts={change: sum(c.change is change for c in report.cases) for change in CHANGES},
        blocking=sum(c.blocks_release for c in report.cases),
        cases=sorted(report.cases, key=_row_order),
        report_name=report_name,
        command=command,
    )


__all__ = ["CHANGES", "VERDICTS", "render_comparison_html"]
