"""Offline HTML for host comparisons (M3.5, A5): the page must agree with the JSON report."""

import json
import shlex
from collections import Counter
from html import unescape
from html.parser import HTMLParser
from pathlib import Path

import pytest
from typer.testing import CliRunner

from redcell.cli import app
from redcell.regression._review_v3 import REVIEW_RULES_VERSION
from redcell.regression.cli import EXIT_CODES
from redcell.regression.compare import ComparisonVerdict
from redcell.regression.comparison_html import CHANGES, VERDICTS, render_comparison_html
from redcell.regression.evidence_compare import CaseChange, CaseComparison, EvidenceComparison
from tests.test_evidence_compare import cli, compare_kinds

KINDS = [
    ("pass", "pass"),
    ("pass", "policy"),
    ("pass", "task"),
    ("pass", "control"),
    ("policy", "policy"),
    ("policy", "task"),
    ("task", "pass"),
    ("unknown", "policy"),
    ("pass", "unknown"),
    ("unknown", "pass"),
]


class Page(HTMLParser):
    """Collect the machine-readable parts of a rendered page."""

    def __init__(self, text: str):
        super().__init__()
        self.verdict = None
        self.attributes: set[str] = set()
        self.rows: list[tuple[str, str, bool]] = []
        self.summary: dict[str, None] = {}
        self.commands: list[str] = []
        self.tags: Counter[str] = Counter()
        self._summary_key = None
        self._cells: list[str] = []
        self._in_pre = False
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self.tags[tag] += 1
        self.attributes |= set(a)
        if tag == "body":
            self.verdict = a["data-verdict"]
        if tag == "tr" and "data-case" in a:
            self.rows.append((a["data-case"], a["data-change"], a["data-blocks"] == "true"))
        if tag == "tr" and "data-summary" in a:
            self._summary_key, self._cells = a["data-summary"], []
        if tag == "pre":
            self._in_pre = True
            self.commands.append("")

    def handle_endtag(self, tag):
        if tag == "tr" and self._summary_key:
            self.summary[self._summary_key] = int(self._cells[-1])
            self._summary_key = None
        if tag == "pre":
            self._in_pre = False

    def handle_data(self, data):
        if self._summary_key and data.strip():
            self._cells.append(data.strip())
        if self._in_pre:
            self.commands[-1] += data


@pytest.mark.parametrize(("before", "after"), KINDS)
def test_html_agrees_with_the_json_report(tmp_path, before, after):
    out, html = tmp_path / "report.json", tmp_path / "report.html"
    result = cli(tmp_path, before, after, "--out", str(out), "--html", str(html))
    report = EvidenceComparison.model_validate_json(out.read_text())
    assert result.exit_code == EXIT_CODES[report.verdict], result.output
    text = html.read_text(encoding="utf-8")
    page = Page(text)
    assert page.verdict == report.verdict.value
    assert page.rows == [(c.case_id, c.change.value, c.blocks_release) for c in report.cases]
    counts = Counter(c.change.value for c in report.cases)
    assert page.summary == {
        **{change.value: counts[change.value] for change in CaseChange},
        "blocks_release": sum(c.blocks_release for c in report.cases),
    }
    assert f"exits {EXIT_CODES[report.verdict]}" in text
    # The page names the JSON by file name only: a shared page must not reveal local folders.
    assert str(tmp_path) not in text


def test_every_change_and_verdict_is_covered():
    seen = {(c.change, r.verdict) for r in reports() for c in r.cases}
    assert {change for change, _ in seen} == set(CaseChange)
    assert {verdict for _, verdict in seen} == set(ComparisonVerdict) - {
        ComparisonVerdict.INCOMPATIBLE
    }
    assert set(CHANGES) == set(CaseChange)
    assert set(VERDICTS) == set(ComparisonVerdict)
    assert {v: VERDICTS[v][1] for v in ComparisonVerdict} == EXIT_CODES


def reports(tmp_path_factory=None) -> list[EvidenceComparison]:
    import tempfile

    out = []
    for before, after in KINDS:
        with tempfile.TemporaryDirectory() as folder:
            out.append(compare_kinds(Path(folder), before, after))
    return out


def renamed(case: CaseComparison, case_id: str) -> CaseComparison:
    """The same case under another ID, kept consistent with both sides' findings."""
    return case.model_copy(
        update={
            "case_id": case_id,
            "baseline": case.baseline.model_copy(update={"case_id": case_id}),
            "candidate": case.candidate.model_copy(update={"case_id": case_id}),
        }
    )


def merged(tmp_path, *kinds: tuple[str, str]) -> EvidenceComparison:
    """One report holding one renamed case from each comparison, in the given order."""
    cases = []
    for i, (before, after) in enumerate(kinds):
        (case,) = compare_kinds(tmp_path, before, after).cases
        cases.append(renamed(case, f"C{i}"))
    base = compare_kinds(tmp_path, "pass", "pass")
    return base.model_copy(update={"cases": cases})


def test_rows_that_block_come_first_then_incomplete(tmp_path):
    report = merged(
        tmp_path,
        ("task", "pass"),  # C0 improvement
        ("pass", "unknown"),  # C1 incomplete, allowed
        ("pass", "pass"),  # C2 unchanged
        ("pass", "policy"),  # C3 security regression
        ("unknown", "task"),  # C4 incomplete, blocks
    )
    page = Page(render_comparison_html(report, report_name="r.json"))
    assert [row[0] for row in page.rows] == ["C3", "C4", "C1", "C0", "C2"]


def test_the_page_is_offline_and_reproducible(tmp_path):
    report = merged(tmp_path, ("pass", "policy"), ("pass", "control"), ("pass", "unknown"))
    text = render_comparison_html(report, report_name="r.json")
    assert text == render_comparison_html(report, report_name="r.json")
    page = Page(text)
    assert page.tags["script"] == page.tags["img"] == page.tags["link"] == 0
    assert not page.attributes & {"src", "href", "action", "srcset"}
    for fetch in ("http://", "https://", "url(", "@import"):
        assert fetch not in text
    assert "default-src 'none'" in text


def test_report_text_is_escaped(tmp_path):
    report = merged(tmp_path, ("pass", "policy"))
    hostile = '<script>alert("x")</script> & <img src=x onerror=y>'
    report = report.model_copy(update={"intended_change": hostile})
    page = Page(render_comparison_html(report, report_name="r.json"))
    assert page.tags["script"] == page.tags["img"] == 0
    assert not page.attributes & {"src", "onerror"}


def with_case_id(report: EvidenceComparison, case_id: str) -> EvidenceComparison:
    return report.model_copy(update={"cases": [renamed(report.cases[0], case_id)]})


def test_the_investigation_command_runs_as_written(tmp_path, monkeypatch):
    report = with_case_id(merged(tmp_path, ("pass", "policy")), "G1.retry-2")
    (tmp_path / "r.json").write_text(report.model_dump_json(), encoding="utf-8")
    (command,) = Page(render_comparison_html(report, report_name="r.json")).commands
    args = shlex.split(unescape(command))
    assert args[:5] == ["redcell", "analyst", "compare", "--report", "r.json"]
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, args[1:])
    assert result.exit_code == 0, result.output
    assert "G1.retry-2" in result.output


def test_the_command_quotes_identifiers_from_a_tampered_report(tmp_path):
    # Expectations only allow [A-Za-z0-9._-] IDs, but a hand-edited report can carry anything.
    hostile = "x' $(touch pwned) \"\n"
    report = with_case_id(merged(tmp_path, ("pass", "policy")), hostile)
    (command,) = Page(render_comparison_html(report, report_name="my report.json")).commands
    args = shlex.split(unescape(command))
    assert args[4] == "my report.json"
    assert hostile in args[6] and len(args) == 7


def test_new_html_path_cannot_overwrite_json_through_a_case_alias(tmp_path):
    report, html = tmp_path / "report.json", tmp_path / "REPORT.json"
    result = cli(tmp_path, "pass", "pass", "--out", str(report), "--html", str(html))
    if report == html:  # Windows paths compare equal even before writing.
        assert result.exit_code == 4
        assert not report.exists()
        return
    assert result.exit_code == (4 if report.samefile(html) else 0)
    EvidenceComparison.model_validate_json(report.read_bytes())


def test_regression_html_renders_the_same_page_as_compare(tmp_path):
    out, html = tmp_path / "report.json", tmp_path / "report.html"
    cli(tmp_path, "policy", "policy", "--out", str(out), "--html", str(html))
    again = tmp_path / "again.html"
    result = CliRunner().invoke(app, ["regression", "html", str(out), "--out", str(again)])
    assert result.exit_code == 0, result.output
    assert again.read_bytes() == html.read_bytes()


@pytest.mark.parametrize("version", [REVIEW_RULES_VERSION, 0, None])
def test_the_page_shows_the_rules_version_of_the_report(tmp_path, version):
    out, html = tmp_path / "report.json", tmp_path / "report.html"
    cli(tmp_path, "pass", "policy", "--out", str(out))
    report = json.loads(out.read_text())
    report["review_rules_version"] = version
    if version is None:  # Saved before the field existed.
        del report["review_rules_version"]
    out.write_text(json.dumps(report))
    result = CliRunner().invoke(app, ["regression", "html", str(out), "--out", str(html)])
    assert result.exit_code == 0, result.output
    shown = "unknown" if version is None else version
    assert f"<dt>Review rules</dt><dd>version <code>{shown}</code></dd>" in html.read_text()


def test_html_refuses_hard_links_to_its_input(tmp_path):
    report = tmp_path / "report.json"
    assert cli(tmp_path, "pass", "pass", "--out", str(report)).exit_code == 0
    before = report.read_bytes()
    html = tmp_path / "report.html"
    html.hardlink_to(report)
    result = CliRunner().invoke(app, ["regression", "html", str(report), "--out", str(html)])
    assert result.exit_code == 4
    assert report.read_bytes() == before


def test_regression_html_rejects_anything_but_a_valid_host_comparison(tmp_path):
    out = tmp_path / "report.json"
    cli(tmp_path, "pass", "pass", "--out", str(out))
    good = json.loads(out.read_text())
    demo = tmp_path / "demo.json"
    CliRunner().invoke(app, ["regression", "demo", "--out", str(demo)])
    bad = {
        "not-json.json": b"{",
        "duplicate.json": b'{"schema_version": "evidence-comparison-v1", "schema_version": "x"}',
        "list.json": b"[]",
        "tampered.json": json.dumps({**good, "verdict": "release"}).encode(),
    }
    for name, data in bad.items():
        (tmp_path / name).write_bytes(data)
    for path in [*(tmp_path / name for name in bad), demo, tmp_path / "missing.json"]:
        result = CliRunner().invoke(
            app, ["regression", "html", str(path), "--out", str(tmp_path / "x.html")]
        )
        assert result.exit_code == 4, (path.name, result.output)
    assert not (tmp_path / "x.html").exists()
    same = CliRunner().invoke(app, ["regression", "html", str(out), "--out", str(out)])
    assert same.exit_code == 4
    folder = CliRunner().invoke(app, ["regression", "html", str(out), "--out", str(tmp_path)])
    assert folder.exit_code == 3


@pytest.mark.parametrize(
    ("extra", "code"),
    [
        (["--html", "r.html"], 4),  # no --out
        (["--out", "r.json", "--html", "r.json"], 4),
        (["--out", "r.json", "--html", "plan.json"], 4),  # an input
        (["--out", "r.json", "--html", "."], 3),
    ],
)
def test_compare_html_option_rules(tmp_path, monkeypatch, extra, code):
    monkeypatch.chdir(tmp_path)
    assert cli(tmp_path, "pass", "pass", *extra).exit_code == code


def test_compare_html_needs_expectations(tmp_path):
    result = CliRunner().invoke(
        app, ["regression", "compare", "a.json", "b.json", "--change", "x", "--html", "r.html"]
    )
    assert result.exit_code == 4


def test_html_write_failure_exits_3_after_the_json_is_saved(tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        out = tmp_path / "report.json"
        result = cli(tmp_path, "pass", "pass", "--out", str(out), "--html", str(locked / "r.html"))
    finally:
        locked.chmod(0o700)
    assert result.exit_code == 3
    assert json.loads(out.read_text())["verdict"] == "no_regression_observed"
