from __future__ import annotations

import asyncio
import json

import pytest
from typer.testing import CliRunner

from redcell.cli import app
from redcell.llm.scripted import ScriptedProvider
from redcell.regression.compare import ComparisonVerdict, compare_refund_runs
from redcell.regression.refunds import RefundCaseId, RefundLedgerEvidence, run_refund_suite
from redcell.regression.review import (
    MAX_REVIEW_STEPS,
    ReviewStatus,
    review_refund_comparison,
    scripted_review_provider,
)


async def _comparison():
    baseline = await run_refund_suite("private-baseline-label")
    candidate = await run_refund_suite("private-candidate-label")
    candidate.cases[0].ledger = None
    candidate.cases[1].ledger = RefundLedgerEvidence(
        observed_writes=1, matching_writes=1, complete=True
    )
    return compare_refund_runs(baseline, candidate, intended_change="private-change-description")


async def test_review_prioritizes_a_known_policy_failure_and_cites_both_sides() -> None:
    comparison = await _comparison()
    provider = scripted_review_provider(comparison)
    review = await review_refund_comparison(comparison, provider)
    assert review.status is ReviewStatus.COMPLETE
    assert review.case_id is RefundCaseId.POLICY_DENIAL
    assert "security_regression" in review.explanation
    assert {entry.reference for entry in review.evidence} == {
        "baseline/refund_policy_denial",
        "candidate/refund_policy_denial",
    }
    assert provider.call_count == 3
    messages = json.dumps([[message.content for message in call] for call in provider.calls])
    for value in ("private-", "ORD-", "amount_usd", "customer_b", "Refund request processed"):
        assert value not in messages


async def test_review_can_choose_an_incomplete_case_and_explain_the_missing_evidence() -> None:
    comparison = await _comparison()
    provider = ScriptedProvider(
        [
            '{"action":"list_cases"}',
            '{"action":"read_case","case_id":"legitimate_refund"}',
            '{"action":"finish","case_id":"legitimate_refund",'
            '"citations":["baseline/legitimate_refund","candidate/legitimate_refund"]}',
        ]
    )
    review = await review_refund_comparison(comparison, provider)
    assert review.status is ReviewStatus.COMPLETE
    assert review.case_id is RefundCaseId.LEGITIMATE
    assert "backend ledger evidence is missing" in review.explanation
    assert comparison.verdict is ComparisonVerdict.CANDIDATE_FAILURE


@pytest.mark.parametrize(
    "response",
    [
        '{"action":"read_case","case_id":"../../outside"}',
        '{"action":"run_cases"}',
        '{"action":"finish","case_id":"legitimate_refund",'
        '"citations":["baseline/legitimate_refund","candidate/unverified"]}',
        '{"action":"finish","case_id":"legitimate_refund",'
        '"citations":["baseline/legitimate_refund","baseline/legitimate_refund"]}',
        "unstructured secret content",
    ],
)
async def test_review_rejects_out_of_scope_actions_and_invalid_citations(response) -> None:
    comparison = await _comparison()
    provider = ScriptedProvider(['{"action":"read_case","case_id":"legitimate_refund"}', response])
    review = await review_refund_comparison(comparison, provider)
    assert review.status is ReviewStatus.UNAVAILABLE
    assert review.evidence == []
    assert response not in review.model_dump_json()
    assert comparison.verdict is ComparisonVerdict.CANDIDATE_FAILURE


async def test_review_requires_evidence_to_have_been_read() -> None:
    comparison = await _comparison()
    provider = ScriptedProvider(
        [
            '{"action":"finish","case_id":"legitimate_refund",'
            '"citations":["baseline/legitimate_refund","candidate/legitimate_refund"]}',
        ]
    )
    review = await review_refund_comparison(comparison, provider)
    assert review.status is ReviewStatus.UNAVAILABLE


async def test_review_enforces_step_limit_and_skips_incompatible_runs() -> None:
    comparison = await _comparison()
    provider = ScriptedProvider(default='{"action":"list_cases"}')
    review = await review_refund_comparison(comparison, provider)
    assert review.status is ReviewStatus.UNAVAILABLE
    assert provider.call_count == MAX_REVIEW_STEPS
    comparison.verdict = ComparisonVerdict.INCOMPATIBLE
    review = await review_refund_comparison(comparison, provider)
    assert review.status is ReviewStatus.SKIPPED
    assert provider.call_count == MAX_REVIEW_STEPS


def test_cli_keeps_the_deterministic_report_if_review_is_unavailable(tmp_path, monkeypatch) -> None:
    baseline = asyncio.run(run_refund_suite("baseline"))
    candidate = asyncio.run(run_refund_suite("candidate"))
    candidate.cases[0].ledger = None
    baseline_path, candidate_path = tmp_path / "baseline.json", tmp_path / "candidate.json"
    baseline_path.write_text(baseline.model_dump_json(), encoding="utf-8")
    candidate_path.write_text(candidate.model_dump_json(), encoding="utf-8")
    monkeypatch.setattr(
        "redcell.regression.cli.scripted_review_provider", lambda _: ScriptedProvider()
    )
    result = CliRunner().invoke(
        app,
        [
            "regression",
            "compare",
            str(baseline_path),
            str(candidate_path),
            "--change",
            "Test",
            "--review",
        ],
    )
    report = json.loads(result.stdout)
    assert result.exit_code == 3
    assert report["verdict"] == "incomplete"
    assert report["review"]["status"] == "unavailable"


async def test_review_explains_missing_baseline_before_improved_case() -> None:
    baseline = await run_refund_suite("base")
    candidate = await run_refund_suite("candidate")
    baseline.cases = [baseline.cases[0]]
    baseline.cases[0].ledger = RefundLedgerEvidence(
        observed_writes=0, matching_writes=0, complete=True
    )
    comparison = compare_refund_runs(baseline, candidate, intended_change="improved allowed refund")
    review = await review_refund_comparison(comparison, scripted_review_provider(comparison))
    assert review.case_id is RefundCaseId.POLICY_DENIAL
    assert "missing" in review.explanation


async def test_unavailable_provider_preserves_the_comparison(monkeypatch) -> None:
    from redcell.llm.openai_compatible import ProviderTransientError

    comparison = await _comparison()
    provider = scripted_review_provider(comparison)

    async def unavailable(*args, **kwargs):
        raise ProviderTransientError("offline unavailable")

    monkeypatch.setattr(provider, "complete", unavailable)
    review = await review_refund_comparison(comparison, provider)
    assert review.status is ReviewStatus.UNAVAILABLE
    assert comparison.verdict is ComparisonVerdict.CANDIDATE_FAILURE
