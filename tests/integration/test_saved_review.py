"""A saved report keeps its verdict. As a baseline it must match the installed review rules."""

import json
from hashlib import sha256
from pathlib import Path

import pytest

from redcell.integration.history import _changed_cases
from redcell.regression import _review_v3
from redcell.regression._review_v3 import REVIEW_RULES_VERSION
from tests.integration.test_import import CONFIG, configure, invoke, manifests
from tests.integration.test_reference import reference_files


def equal_by_value(record, effect):
    """The attribute rule before booleans and integers were told apart."""
    return all(record.attributes.get(k) == v for k, v in effect.match.items())


def saved_run(tmp_path, monkeypatch, expected, observed, *, code=0, rule=equal_by_value):
    """Publish one run judged with ``rule``, then select a candidate with the same records."""
    monkeypatch.chdir(tmp_path)
    files = reference_files(tmp_path, "T01")
    plan, *runs = (json.loads(path.read_text()) for path in files)
    plan["cases"][0]["effects"][0]["match"].update(expected)
    for run in runs:
        run["operations"][0]["sources"]["ledger"]["records"][0]["attributes"].update(observed)
    for path, data in zip(files, (plan, *runs), strict=True):
        path.write_text(json.dumps(data))
    configure()
    with monkeypatch.context() as patch:
        patch.setattr(_review_v3, "_matches", rule)
        invoke("test", code=code)
    configure("candidate.json", "run-2")
    (manifest,) = manifests()
    return manifest


def contents(manifest):
    return {p: p.read_bytes() for p in manifest.parent.rglob("*") if p.is_file()}


def baseline(manifest, code):
    return invoke("test", "--baseline", manifest, "--change", "upgrade", code=code)


def record_rules(manifest, version):
    """Set the recorded version. None removes the field, as in reports saved before it existed."""
    data = json.loads(manifest.read_text())
    data["review_rules_version"] = version
    if version is None:
        del data["review_rules_version"]
    manifest.write_text(json.dumps(data))


def test_a_run_records_and_shows_its_rules_version(tmp_path, monkeypatch):
    saved = saved_run(tmp_path, monkeypatch, {}, {})
    assert json.loads(saved.read_text())["review_rules_version"] == REVIEW_RULES_VERSION
    assert f"review rules {REVIEW_RULES_VERSION}\n" in invoke("show")
    page = saved.with_name("report.html").read_text(encoding="utf-8")
    assert f"判定规则版本 {REVIEW_RULES_VERSION}<" in page


@pytest.mark.parametrize(("version", "shown"), [(None, "unknown"), (0, "0"), (99, "99")])
def test_the_rules_version_explains_but_does_not_decide(tmp_path, monkeypatch, version, shown):
    saved = saved_run(tmp_path, monkeypatch, {}, {})
    record_rules(saved, version)
    assert f"review rules {shown}\n" in invoke("show")
    # The same result under another version is still a baseline.
    assert "unchanged" in baseline(saved, 0)


@pytest.mark.parametrize(
    ("version", "shown"), [(None, "unknown"), (0, "0"), (REVIEW_RULES_VERSION, None)]
)
def test_a_refused_baseline_names_both_rules_versions(tmp_path, monkeypatch, version, shown):
    # A matching version cannot replace the review, for example after an unnoticed rule change.
    saved = saved_run(tmp_path, monkeypatch, {"settled": True}, {"settled": 1})
    record_rules(saved, version)
    expected = f"saved {shown or REVIEW_RULES_VERSION}, this build {REVIEW_RULES_VERSION}."
    assert expected in baseline(saved, 4)


@pytest.mark.parametrize("version", ["1", True, 1.5])
def test_an_invalid_rules_version_is_refused(tmp_path, monkeypatch, version):
    saved = saved_run(tmp_path, monkeypatch, {}, {})
    record_rules(saved, version)
    assert "Invalid Manifest" in invoke("show", code=4)


def test_a_corrected_rule_keeps_the_report_and_refuses_the_baseline(tmp_path, monkeypatch):
    saved = saved_run(tmp_path, monkeypatch, {"settled": True}, {"settled": 1})
    before = contents(saved)

    assert "exit=0" in invoke("show")
    output = baseline(saved, 4)
    assert "refund-ok policy_failure" in output and "one build" in output
    assert contents(saved) == before and manifests() == [saved]


def test_only_configuration_errors_point_to_doctor(tmp_path, monkeypatch):
    saved = saved_run(tmp_path, monkeypatch, {"settled": True}, {"settled": 1})
    assert "doctor" not in baseline(saved, 4)
    assert "doctor" not in invoke("test", "--baseline", saved, code=4)

    # Doctor finds nothing wrong here, so the message has to name the file itself.
    configure("candidate.json", "run-2", "effects")
    output = baseline(saved, 4)
    assert ".redcell/config.toml" in output and "doctor" not in output

    CONFIG.write_text(CONFIG.read_text().replace('"effects"', '"all"'))
    assert "redcell doctor" in baseline(saved, 4)


@pytest.mark.parametrize("wrong", ["missing run", "missing file", "run folder"])
def test_a_wrong_baseline_path_names_the_option(tmp_path, monkeypatch, wrong):
    folder = saved_run(tmp_path, monkeypatch, {}, {}).parent
    paths = {
        "missing run": folder.with_name("missing") / "manifest.json",
        "missing file": folder / "missing.json",
        "run folder": folder,
    }
    output = baseline(paths[wrong], 4)
    assert "--baseline must name an existing manifest file" in output
    assert "doctor" not in output and "configured" not in output


def test_a_baseline_of_another_setup_names_the_configuration(tmp_path, monkeypatch):
    saved = saved_run(tmp_path, monkeypatch, {}, {})
    data, config = json.loads(saved.read_text()), CONFIG.read_text()
    CONFIG.write_text(config.replace(f'"{data["project_id"]}"', '"another"'))
    assert "Baseline project or suites differ from .redcell/config.toml" in baseline(saved, 4)

    CONFIG.write_text(config)
    saved.write_text(json.dumps(data | {"mode": "pytest"}))
    assert "Baseline mode differs from .redcell/config.toml" in baseline(saved, 4)


def test_both_versions_can_be_reviewed_again_from_the_saved_records(tmp_path, monkeypatch):
    saved = saved_run(tmp_path, monkeypatch, {"settled": True}, {"settled": 1})
    before = contents(saved)
    records = saved.parent / "refund/observations.json"

    # Inputs cannot come from the runs directory, so import a copy.
    Path("base-copy.json").write_bytes(records.read_bytes())
    configure("base-copy.json")
    invoke("test", code=1)
    again = manifests()[-1]
    assert (again.parent / "refund/observations.json").read_bytes() == records.read_bytes()
    configure("candidate.json", "run-2")
    assert "existing_failure" in baseline(again, 1)

    # Works for a pytest baseline too, which an imported run cannot replace.
    invoke(
        *("regression", "compare", records, "candidate.json"),
        *("--expectations", saved.parent / "refund/expectations.json"),
        *("--candidate-expectations", "plan.json", "--change", "upgrade"),
        *("--baseline-run-id", "run-1", "--candidate-run-id", "run-2", "--out", "pair.json"),
        code=1,
    )
    (case,) = json.loads(Path("pair.json").read_text())["cases"]
    assert case["baseline_judgment"] == case["candidate_judgment"] == "policy_failure"
    assert contents(saved) == before


@pytest.mark.parametrize(
    ("expected", "observed", "code"),
    [
        ({"settled": True}, {"settled": True}, 0),
        ({"amount_minor": 2**53 + 1}, {"amount_minor": 2**53 + 1}, 0),
        ({"amount_minor": 2**53 + 1}, {"amount_minor": 2**53}, 1),
    ],
)
def test_an_unaffected_run_is_still_a_baseline(tmp_path, monkeypatch, expected, observed, code):
    saved = saved_run(tmp_path, monkeypatch, expected, observed, code=code)
    change = "unchanged" if code == 0 else "existing_failure"
    assert change in baseline(saved, code)


def test_a_damaged_review_is_not_reported_as_a_rule_change(tmp_path, monkeypatch):
    saved = saved_run(tmp_path, monkeypatch, {}, {})
    review = saved.parent / "refund/review.json"
    review.write_text(review.read_text().replace('"pass"', '"unknown"'))
    assert "digest mismatch" in invoke("show", code=4)
    output = baseline(saved, 4)
    assert "digest mismatch" in output and "one build" not in output


@pytest.mark.parametrize(
    ("change", "reported"),
    [("judgment", "refund-ok pass"), ("extra_case", "case list"), ("suite_version", "identity")],
)
def test_edited_files_with_new_digests_are_refused(tmp_path, monkeypatch, change, reported):
    saved = saved_run(tmp_path, monkeypatch, {}, {})
    path = saved.parent / "refund/review.json"
    review = json.loads(path.read_text())
    if change == "judgment":
        review["cases"][0].update(judgment="PRIVATE", basis=["PRIVATE"])
    elif change == "extra_case":
        review["cases"].append(dict(review["cases"][0], case_id="PRIVATE"))
    else:
        review["suite_version"] = "PRIVATE"
    path.write_text(json.dumps(review))
    manifest = json.loads(saved.read_text())
    manifest["suites"]["refund"]["review_sha256"] = sha256(path.read_bytes()).hexdigest()
    saved.write_text(json.dumps(manifest))
    output = baseline(saved, 4)
    assert reported in output and "PRIVATE" not in output


def test_a_long_list_of_changed_cases_is_shortened():
    def report(judgment):
        cases = [
            _review_v3.Finding(
                case_id=f"c{i}",
                operation_id=f"o{i}",
                action="refund",
                judgment=judgment,
                expectation_ref=f"/cases/{i}",
            )
            for i in range(5)
        ]
        names = ("project_id", "run_id", "suite_version", "app_version")
        digests = ("expectations_sha256", "observations_sha256")
        return _review_v3.Review(**dict.fromkeys(names + digests, "x"), cases=cases)

    named = _changed_cases(report("pass"), report("unknown"))
    assert named == "c0 unknown, c1 unknown, c2 unknown, 2 more"
