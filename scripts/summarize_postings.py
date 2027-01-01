"""Summarize a reviewed, offline posting comparison without running the application."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, computed_field, model_validator

Count = Annotated[int, Field(ge=0)]
Label = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")]
ARMS = ("original", "redcell", "direct")


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Result(Record):
    status: Literal["pass", "fail", "incomplete", "host_failed"]
    reason: Label | None = None
    located: bool | None = None

    @property
    def outcome(self) -> tuple[str, str | None]:
        return self.status, self.reason

    @model_validator(mode="after")
    def check_details(self) -> Self:
        if self.status == "pass" and self.reason is not None:
            raise ValueError("a passing check cannot report a failure reason")
        if self.status != "fail" and self.located is not None:
            raise ValueError("assess record location only for failed checks")
        return self


class Round(Record):
    original: Result
    redcell: Result
    direct: Result

    @model_validator(mode="after")
    def check_host(self) -> Self:
        if self.original.status == "host_failed" or self.direct.status == "host_failed":
            raise ValueError("host_failed refers to the host running under RedCell")
        return self


class FollowUp(Record):
    added_lines: Count
    runs: list[Result]


def stable(runs: Sequence[object]) -> bool:
    if len(runs) not in (2, 5):
        raise ValueError("provide two runs or all five after a disagreement")
    if runs[0] == runs[1]:
        if len(runs) != 2:
            raise ValueError("matching first runs need no additional repeats")
        return True
    if len(runs) != 5:
        raise ValueError("disagreement requires three more runs")
    return False


class Case(Record):
    case_id: Label
    truth: Literal["fault", "normal", "indeterminate"]
    reason: Label | None = None
    runs: list[Round]
    direct_plus: FollowUp | None = None

    def stable_outcomes(self) -> bool:
        arms = ("redcell", "direct") if self.truth == "indeterminate" else ARMS
        return stable([tuple(getattr(run, arm).outcome for arm in arms) for run in self.runs])

    @model_validator(mode="after")
    def check_comparison(self) -> Self:
        if (self.truth == "normal") != (self.reason is None):
            raise ValueError("supply a reason only for faults and indeterminate cases")
        comparable = self.stable_outcomes()
        if self.direct_plus is not None:
            if not comparable or self.truth != "fault" or self.detects(self.runs[0].direct):
                raise ValueError("direct_plus requires a stable fault missed by direct")
            stable([r.outcome for r in self.direct_plus.runs])
            if any(r.status == "host_failed" for r in self.direct_plus.runs):
                raise ValueError("direct_plus cannot report host_failed")
        return self

    def detects(self, result: Result) -> bool:
        return result.status == "fail" and result.reason == self.reason

    def repeated_grade(self, arm: str) -> str:
        first = getattr(self.runs[0], arm)
        grade = self.grade(arm, first)
        if grade != "unscored" and any(
            getattr(run, arm).outcome != first.outcome for run in self.runs[1:]
        ):
            return "unstable"
        return grade

    def grade(self, arm: str, result: Result) -> str:
        if self.truth == "indeterminate":
            if arm == "original":
                return "unscored"
            explained = result.status == "incomplete" or (
                arm != "redcell" and result.status == "fail"
            )
            return "preserved" if explained and result.reason == self.reason else "incorrect"
        if self.truth == "normal":
            if result.status == "incomplete":
                return "unresolved"
            return "passed" if result.status == "pass" else "false_alarm"
        if self.detects(result):
            return "detected"
        return {
            "pass": "missed",
            "incomplete": "unknown",
            "fail": "wrong_reason",
            "host_failed": "host_failed",
        }[result.status]


class Cost(Record):
    wiring_lines: Count
    reader_lines: Count
    python_tokens: Count
    config_values: Count
    edits: Count
    confirmations: Count
    seconds: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = None

    @computed_field
    @property
    def python_lines(self) -> int:
        return self.wiring_lines + self.reader_lines


class CostPair(Record):
    redcell: Cost
    direct: Cost


class Costs(Record):
    first: CostPair
    additional: CostPair


class Study(Record):
    sample: Literal["synthetic", "known", "independent"]
    cases: list[Case] = Field(min_length=1)
    costs: Costs | None = None

    @model_validator(mode="after")
    def check_ids(self) -> Self:
        if len({c.case_id for c in self.cases}) != len(self.cases):
            raise ValueError("case_id must be unique")
        return self


def summarize(study: Study) -> dict:
    kinds = ("fault", "normal", "indeterminate")
    denominators = Counter(dict.fromkeys(kinds, 0))
    counts = {arm: {kind: Counter() for kind in kinds} for arm in ARMS}
    location = {arm: Counter(assessed=0, located=0) for arm in ARMS}
    follow_ups = Counter()
    comparisons = []
    unstable_details = []
    for case in study.cases:
        if not case.stable_outcomes():
            unstable_details.append(
                {
                    "case_id": case.case_id,
                    "truth": case.truth,
                    **{arm: case.repeated_grade(arm) for arm in ARMS},
                }
            )
            continue
        denominators[case.truth] += 1
        grades = {}
        for arm in ARMS:
            result = getattr(case.runs[0], arm)
            grade = case.grade(arm, result)
            grades[arm] = grade
            counts[arm][case.truth][grade] += 1
            if (
                grade == "detected"
                and result.located is not None
                and result.located == getattr(case.runs[1], arm).located
            ):
                location[arm]["assessed"] += 1
                location[arm]["located"] += int(result.located)

        row = {"case_id": case.case_id, "truth": case.truth, **grades}
        if case.truth == "fault" and grades["direct"] != "detected":
            follow = case.direct_plus
            if follow is None:
                row["direct_plus"] = "not_assessed"
            else:
                row["added_lines"] = follow.added_lines
                row["direct_plus"] = (
                    case.grade("direct_plus", follow.runs[0])
                    if stable([r.outcome for r in follow.runs])
                    else "unstable"
                )
            follow_ups[row["direct_plus"]] += 1
        comparisons.append(row)

    def rate(arm: str, kind: str, outcome: str) -> float | None:
        total = denominators[kind]
        return counts[arm][kind][outcome] / total if total else None

    return {
        "sample": study.sample,
        "submitted": len(study.cases),
        "unstable": [row["case_id"] for row in unstable_details],
        "unstable_details": unstable_details,
        "counts": counts,
        "denominators": denominators,
        "rates": {
            arm: {
                "detected_per_fault": rate(arm, "fault", "detected"),
                "false_alarm_per_normal": rate(arm, "normal", "false_alarm"),
                "unresolved_per_normal": rate(arm, "normal", "unresolved"),
            }
            for arm in ARMS
        },
        "follow_ups_on_direct_misses": follow_ups,
        "location_on_detections": location,
        "costs": study.costs.model_dump() if study.costs else None,
        "comparisons": comparisons,
    }


def unique_keys(pairs: list[tuple[str, object]]) -> dict:
    record = {}
    for key, value in pairs:
        if key in record:
            raise ValueError("duplicate JSON key")
        record[key] = value
    return record


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    args = parser.parse_args()
    try:
        data = json.loads(args.input.read_text(encoding="utf-8"), object_pairs_hook=unique_keys)
        study = Study.model_validate(data)
    except ValidationError as exc:
        first = exc.errors(include_input=False)[0]
        where = ".".join(map(str, first["loc"]))
        parser.error(f"{where}: {first['msg']}")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(summarize(study), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
