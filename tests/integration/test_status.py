"""T31: use the unchanged comparator to generate both sides of the effects-only table."""

import json

import pytest

from redcell.integration.status import effects_comparison_code
from redcell.regression.evidence_compare import compare_evidence
from redcell.shop_review import InvalidEvidenceError
from tests.integration.test_reference import HERE


@pytest.mark.parametrize(
    "before,after,code",
    [
        ("ok", "ok", 0),
        ("missing", "ok", 0),
        ("ok", "missing", 1),
        ("missing", "missing", 1),
        ("partial", "ok", 3),
        ("partial", "missing", 1),
        ("ok", "partial", 3),
    ],
)
def test_effects_only_pair(tmp_path, before, after, code):
    paths = []
    for name, state in (("base", before), ("candidate", after)):
        data = json.loads((HERE / "run-1.json").read_bytes())
        data["run_id"] = name
        op = data["operations"][0]
        del op["attempts"][0]["decision"]
        if state == "missing":
            op["sources"]["ledger"]["records"] = []
        if state == "partial":
            op["sources"]["ledger"].update(complete=False, gap="pending")
        path = tmp_path / name
        path.write_text(json.dumps(data))
        paths.append(path)
    comparison = compare_evidence(
        HERE / "refund-v1.json",
        *paths,
        baseline_run_id="base",
        candidate_run_id="candidate",
        intended_change="check postings",
    )
    pair = comparison.cases[0]
    frozen = comparison.model_dump_json()
    assert (
        effects_comparison_code(
            [pair.baseline], [pair.candidate], baseline_check="effects", candidate_check="effects"
        )
        == code
    )
    assert comparison.model_dump_json() == frozen
    with pytest.raises(InvalidEvidenceError):
        effects_comparison_code(
            [pair.baseline], [pair.candidate], baseline_check="full", candidate_check="effects"
        )
