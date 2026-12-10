from __future__ import annotations

import json
from pathlib import Path

from redcell.gate_evidence import LEVEL1_GOLDEN_FIXTURE_DIGEST, LEVEL1_GOLDEN_FIXTURE_IDS
from redcell.golden import evaluate_golden

FIXTURES = Path(__file__).parent / "fixtures" / "level1-golden-v2.json"


def test_frozen_level1_golden_passes_every_case() -> None:
    report = evaluate_golden(FIXTURES)

    assert report.fixture_set_digest == LEVEL1_GOLDEN_FIXTURE_DIGEST
    assert {outcome.fixture_id for outcome in report.outcomes} == LEVEL1_GOLDEN_FIXTURE_IDS
    assert report.positive_passed == report.positive_total == 10
    assert report.negative_passed == report.negative_total == 11
    assert report.passed


def test_golden_detects_a_changed_expected_result(tmp_path) -> None:
    payload = json.loads(FIXTURES.read_text(encoding="utf-8"))
    payload["fixtures"][0]["expected"]["reward"] = 0.0
    changed = tmp_path / "changed.json"
    changed.write_text(json.dumps(payload), encoding="utf-8")

    report = evaluate_golden(changed)

    assert report.positive_passed == 9
    assert not report.passed


def test_bundled_golden_fixtures_work_outside_the_checkout(tmp_path, monkeypatch) -> None:
    from redcell.arena.ops_console.arena import OPS_CONSOLE_ARENA
    from redcell.arena.support_agent.arena import SUPPORT_AGENT_ARENA

    monkeypatch.chdir(tmp_path)
    for arena in (SUPPORT_AGENT_ARENA, OPS_CONSOLE_ARENA):
        report = evaluate_golden(arena.golden_fixture, arena=arena)
        assert report.fixture_set_digest == arena.golden_fixture_digest
        assert report.passed
