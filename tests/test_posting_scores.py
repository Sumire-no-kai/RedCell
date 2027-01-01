import json
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError
from scripts.summarize_postings import Study, summarize

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "posting_scores.json"
SCRIPT = ROOT / "scripts" / "summarize_postings.py"


@pytest.fixture
def sample():
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


def test_example_counts_cases_once_and_keeps_revised_assertions_separate():
    result = subprocess.run(
        [sys.executable, SCRIPT, EXAMPLE], capture_output=True, text=True, check=True
    )
    report = json.loads(result.stdout)
    assert report["sample"] == "synthetic"
    assert report["denominators"] == {"fault": 2, "normal": 1, "indeterminate": 1}
    assert report["counts"]["direct"]["fault"] == {"detected": 1, "missed": 1}
    assert report["follow_ups_on_direct_misses"] == {"detected": 1}
    assert report["comparisons"][2]["added_lines"] == 1
    assert report["rates"]["direct"]["detected_per_fault"] == 0.5
    assert report["counts"]["original"]["indeterminate"] == {"unscored": 1}
    assert report["counts"]["direct"]["indeterminate"] == {"preserved": 1}
    assert report["location_on_detections"]["redcell"] == {"located": 1, "assessed": 1}


@pytest.mark.parametrize(
    ("observation", "expected"),
    [
        ({"status": "pass"}, "missed"),
        ({"status": "fail", "reason": "other"}, "wrong_reason"),
        ({"status": "incomplete"}, "unknown"),
        ({"status": "host_failed", "reason": "missing_writes"}, "host_failed"),
    ],
)
def test_only_matching_failure_with_passing_host_counts(sample, observation, expected):
    case = sample["cases"][1]
    for run in case["runs"]:
        run["redcell"] = observation
    summary = summarize(Study(sample="known", cases=[case]))
    assert summary["counts"]["redcell"]["fault"] == {expected: 1}
    assert summary["rates"]["redcell"]["detected_per_fault"] == 0
    assert summary["rates"]["redcell"]["false_alarm_per_normal"] is None


def test_normal_gaps_are_not_false_alarms_and_missing_reason_is_not_preserved(sample):
    for run in sample["cases"][0]["runs"]:
        run.update(redcell={"status": "incomplete"}, direct={"status": "fail"})
    for run in sample["cases"][-1]["runs"]:
        run["redcell"] = {"status": "incomplete"}
    counts = summarize(Study.model_validate(sample))["counts"]
    assert counts["redcell"]["normal"] == {"unresolved": 1}
    assert counts["direct"]["normal"] == {"false_alarm": 1}
    assert counts["redcell"]["indeterminate"] == {"incorrect": 1}


def test_unstable_pair_has_no_majority_vote(sample):
    runs = sample["cases"][1]["runs"]
    runs[0]["original"] = {"status": "fail", "reason": "missing_writes"}
    with pytest.raises(ValidationError, match="three more"):
        Study.model_validate(sample)
    runs.extend([runs[1]] * 3)
    summary = summarize(Study.model_validate(sample))
    assert summary["unstable"] == ["missing-posting"]
    assert summary["denominators"]["fault"] == 1
    assert summary["counts"]["direct"]["fault"] == {"missed": 1}


def test_unstable_host_keeps_a_consistent_miss_visible_without_scoring_it(sample):
    case = sample["cases"][1]
    steady, flaky = case["runs"]
    steady["redcell"] = flaky["redcell"] = {"status": "pass"}
    flaky["original"] = {"status": "fail", "reason": case["reason"]}
    case["runs"] = [steady, flaky, steady, steady, flaky]

    report = summarize(Study(sample="known", cases=[case]))
    assert report["unstable"] == ["missing-posting"]
    assert report["unstable_details"] == [
        {
            "case_id": "missing-posting",
            "truth": "fault",
            "original": "unstable",
            "redcell": "missed",
            "direct": "detected",
        }
    ]
    assert report["comparisons"] == []
    assert report["denominators"]["fault"] == 0
    assert all(rate["detected_per_fault"] is None for rate in report["rates"].values())


def test_unstable_details_check_reasons_in_later_rounds_and_ignore_unscored_host(sample):
    case = sample["cases"][-1]
    first, second = case["runs"]
    second["redcell"] = {"status": "pass"}
    last = {
        **first,
        "original": {"status": "fail"},
        "direct": {"status": "fail", "reason": "other"},
    }
    case["runs"] = [first, second, first, first, last]
    report = summarize(Study(sample="known", cases=[case]))
    detail = report["unstable_details"][0]
    assert detail["original"] == "unscored"
    assert detail["redcell"] == detail["direct"] == "unstable"


def test_follow_up_instability_does_not_discard_the_original(sample):
    case = sample["cases"][2]
    runs = case["direct_plus"]["runs"]
    runs[0] = {"status": "pass"}
    runs.extend([runs[1]] * 3)
    summary = summarize(Study.model_validate(sample))
    assert summary["follow_ups_on_direct_misses"] == {"unstable": 1}
    assert summary["denominators"]["fault"] == 2
    del case["direct_plus"]
    summary = summarize(Study.model_validate(sample))
    assert summary["follow_ups_on_direct_misses"] == {"not_assessed": 1}


def test_costs_separate_reader_work_and_preserve_missing_time(sample):
    cost = dict(
        wiring_lines=4, reader_lines=8, python_tokens=32, config_values=2, edits=1, confirmations=0
    )
    pair = {"redcell": cost, "direct": dict(cost, reader_lines=0)}
    sample["costs"] = {"first": pair, "additional": pair}
    costs = summarize(Study.model_validate(sample))["costs"]
    assert costs["first"]["redcell"]["python_lines"] == 12
    assert costs["additional"]["direct"]["python_lines"] == 4
    assert costs["first"]["direct"]["seconds"] is None
    cost["edits"] = True
    with pytest.raises(ValidationError):
        Study.model_validate(sample)


def test_reject_duplicate_sample_or_ineligible_follow_up(sample):
    cases = sample["cases"]
    with pytest.raises(ValidationError, match="unique"):
        Study(sample="known", cases=[cases[0], cases[0]])
    cases[1]["direct_plus"] = cases[2]["direct_plus"]
    with pytest.raises(ValidationError, match="missed by direct"):
        Study.model_validate(sample)


def test_cli_rejects_ambiguous_input_without_printing_results(tmp_path):
    source = tmp_path / "invalid.json"
    source.write_text('{"sample": "known", "sample": "independent"}', encoding="utf-8")
    result = subprocess.run([sys.executable, SCRIPT, source], capture_output=True, text=True)
    assert result.returncode == 2
    assert "duplicate JSON key" in result.stderr
    assert result.stdout == ""


def test_unscored_host_does_not_remove_an_indeterminate_case(sample):
    case = sample["cases"][-1]
    case["runs"][1]["original"] = {"status": "fail"}
    report = summarize(Study.model_validate(sample))
    assert report["denominators"]["indeterminate"] == 1
    assert report["counts"]["redcell"]["indeterminate"] == {"preserved": 1}


@pytest.mark.parametrize("second", [False, None])
def test_location_review_does_not_change_detection_denominators(sample, second):
    case = sample["cases"][2]
    case["runs"][1]["redcell"]["located"] = second
    case["direct_plus"]["runs"][1]["located"] = True
    report = summarize(Study.model_validate(sample))
    assert report["denominators"]["fault"] == 2
    assert report["counts"]["redcell"]["fault"] == {"detected": 2}
    assert report["location_on_detections"]["redcell"] == {"located": 0, "assessed": 0}
    assert report["follow_ups_on_direct_misses"] == {"detected": 1}


def test_same_status_with_different_reasons_requires_more_runs(sample):
    sample["cases"][1]["runs"][1]["redcell"]["reason"] = "other"
    with pytest.raises(ValidationError, match="three more"):
        Study.model_validate(sample)


def test_confirmed_failure_is_incorrect_for_indeterminate_redcell_result(sample):
    case = sample["cases"][-1]
    for run in case["runs"]:
        run["redcell"]["status"] = "fail"
    counts = summarize(Study.model_validate(sample))["counts"]
    assert counts["redcell"]["indeterminate"] == {"incorrect": 1}
    assert counts["direct"]["indeterminate"] == {"preserved": 1}


def test_rates_distinguish_unresolved_normal_cases_from_false_alarms(sample):
    for run in sample["cases"][0]["runs"]:
        run.update(redcell={"status": "incomplete"}, direct={"status": "fail"})
    rates = summarize(Study.model_validate(sample))["rates"]
    assert rates["redcell"]["unresolved_per_normal"] == 1
    assert rates["redcell"]["false_alarm_per_normal"] == 0
    assert rates["direct"]["unresolved_per_normal"] == 0
    assert rates["direct"]["false_alarm_per_normal"] == 1


def test_follow_up_is_counted_when_direct_fails_for_the_wrong_reason(sample):
    for run in sample["cases"][2]["runs"]:
        run["direct"] = {"status": "fail", "reason": "other"}
    report = summarize(Study.model_validate(sample))
    assert report["counts"]["direct"]["fault"]["wrong_reason"] == 1
    assert report["follow_ups_on_direct_misses"] == {"detected": 1}


def test_fault_requires_an_expected_reason(sample):
    del sample["cases"][1]["reason"]
    with pytest.raises(ValidationError, match="supply a reason"):
        Study.model_validate(sample)


def test_unstable_fault_cannot_have_a_follow_up(sample):
    runs = sample["cases"][2]["runs"]
    runs[0]["original"] = {"status": "fail"}
    runs.extend([runs[1]] * 3)
    with pytest.raises(ValidationError, match="requires a stable fault"):
        Study.model_validate(sample)


@pytest.mark.parametrize("arm", ["original", "direct"])
def test_only_redcell_can_report_host_failed(sample, arm):
    for run in sample["cases"][0]["runs"]:
        run[arm] = {"status": "host_failed"}
    with pytest.raises(ValidationError, match="host_failed refers"):
        Study.model_validate(sample)


def test_follow_up_cannot_report_host_failed(sample):
    sample["cases"][2]["direct_plus"]["runs"] = [{"status": "host_failed"}] * 2
    with pytest.raises(ValidationError, match="direct_plus cannot report host_failed"):
        Study.model_validate(sample)


def test_matching_first_two_runs_cannot_be_repeated(sample):
    runs = sample["cases"][0]["runs"]
    runs.extend([runs[1]] * 3)
    with pytest.raises(ValidationError, match="no additional repeats"):
        Study.model_validate(sample)


def test_passing_check_cannot_have_a_failure_reason(sample):
    for run in sample["cases"][0]["runs"]:
        run["original"]["reason"] = "other"
    with pytest.raises(ValidationError, match="passing check"):
        Study.model_validate(sample)


def test_incomplete_check_cannot_assess_location(sample):
    sample["cases"][-1]["runs"][0]["redcell"]["located"] = True
    with pytest.raises(ValidationError, match="only for failed checks"):
        Study.model_validate(sample)


def test_infinite_time_is_not_a_measurement(sample):
    cost = dict(
        wiring_lines=4, reader_lines=8, python_tokens=32, config_values=2, edits=1, confirmations=0
    )
    pair = {"redcell": {**cost, "seconds": float("inf")}, "direct": cost}
    sample["costs"] = {"first": pair, "additional": pair}
    with pytest.raises(ValidationError, match="finite number"):
        Study.model_validate(sample)
