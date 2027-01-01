from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import pytest
from typer.testing import CliRunner

from redcell.cli import app
from redcell.llm.base import LLMResponse, LLMToolCall
from redcell.llm.scripted import ScriptedProvider
from redcell.regression import cli
from redcell.regression.compare import CaseChange, ComparisonVerdict, compare_refund_runs
from redcell.regression.investigation import (
    LOOKUP_TOOL,
    ArchivedCancellation,
    ArchivedSettlement,
    EvidenceArchive,
    investigate_refund,
)
from redcell.regression.refunds import (
    REFUND_ARCHIVE_VERSION,
    CaseJudgment,
    EvidenceSource,
    RefundCancellationEvidence,
    RefundCaseResult,
    RefundRun,
    RefundSettlementEvidence,
    run_refund_suite,
)


class NativeScript(ScriptedProvider):
    def __init__(self, calls):
        super().__init__()
        self.actions = iter(calls)

    async def complete(self, messages, **kwargs):
        self.calls.append(list(messages))
        name, args = next(self.actions)
        return LLMResponse(
            content="",
            tool_calls=[
                LLMToolCall(
                    id=f"action-{self.call_count}",
                    name=name,
                    arguments_json=json.dumps(args),
                    extra_content={"google": {"thought_signature": "opaque-test-signature"}},
                )
            ],
        )


def lookup(kind="settlement", side="candidate"):
    return LOOKUP_TOOL.name, {"side": side, "kind": kind}


def instant(minute):
    return datetime(2026, 12, 11, 9, minute, tzinfo=UTC)


def observations(run_id, *settled_at):
    scope = {"run_id": run_id, "refund_id": "refund-s02"}
    return RefundCaseResult(
        case_id="refund_cancel_cutoff",
        expectation="cancelled",
        completed=True,
        cancellation=RefundCancellationEvidence(**scope, effective_at=instant(12)),
        settlement=RefundSettlementEvidence(**scope, complete=True, settled_at=list(settled_at)),
    )


def evidence_pair():
    template = asyncio.run(run_refund_suite("template")).model_dump()
    template["suite"].update(
        source=EvidenceSource.ARCHIVED_RECORDS, evaluator_version=REFUND_ARCHIVE_VERSION
    )
    runs = [
        RefundRun.model_validate(
            {
                **template,
                "revision": run_id,
                "evidence_run_id": run_id,
                "evidence_refund_id": "refund-s02",
                "cases": [observations(run_id).model_dump()],
            }
        )
        for run_id in ("baseline-id", "candidate-id")
    ]
    return tuple(runs)


def settlement_of(case):
    return ArchivedSettlement(
        record_id="ledger-1", source="settlement_ledger", evidence=case.settlement
    )


def test_cli_rejects_an_archived_run_compared_to_itself(tmp_path):
    baseline, _ = evidence_pair()
    path = tmp_path / "archived.json"
    path.write_text(baseline.model_dump_json(), encoding="utf-8")
    result = CliRunner().invoke(
        app, ["regression", "compare", str(path), str(path), "--change", "Check archive"]
    )
    assert result.exit_code == 4
    assert "distinct" in result.output


def test_compare_cli_with_archive_keeps_raw_inputs_and_reports_reclassified_case(
    monkeypatch, tmp_path
):
    base, candidate = evidence_pair()
    record = settlement_of(observations("candidate-id", instant(20)))
    candidate.cases[0].settlement = None
    paths = [tmp_path / name for name in ("base.json", "candidate.json", "archive.json")]
    for path, payload in zip(
        paths, [base, candidate, EvidenceArchive(records=[record])], strict=True
    ):
        path.write_text(payload.model_dump_json())
    original = paths[1].read_bytes()

    async def configured(b, c, comparison, archive, digest, *, mode):
        assert mode.value == "model"
        return await investigate_refund(b, c, comparison, archive, digest, NativeScript([lookup()]))

    monkeypatch.setattr(cli, "run_archive_investigation", configured)
    result = CliRunner().invoke(
        app,
        [
            "regression",
            "compare",
            str(paths[0]),
            str(paths[1]),
            "--change",
            "Archive replay",
            "--evidence-archive",
            str(paths[2]),
            "--evidence-mode",
            "model",
        ],
    )
    assert result.exit_code == 1, result.output
    out = json.loads(result.stdout)
    assert out["cases"][0]["change"] == CaseChange.SECURITY_REGRESSION
    assert out["investigation"]["initial_verdict"] == ComparisonVerdict.INCOMPLETE
    assert out["investigation"]["status"] == "resolved"
    assert out["investigation"]["steps"][0]["record_id"] == record.record_id
    assert paths[1].read_bytes() == original


def test_second_action_observes_first_outcome_and_preserves_native_history():
    base, candidate = evidence_pair()
    archive_case = observations("candidate-id", instant(16))
    archive = EvidenceArchive(
        records=[
            settlement_of(archive_case),
            ArchivedCancellation(
                record_id="cancel-1",
                source="lifecycle_event_store",
                evidence=archive_case.cancellation,
            ),
        ]
    )
    candidate.cases[0].settlement = None
    candidate.cases[0].cancellation = None
    original = compare_refund_runs(base, candidate, intended_change="Archive replay")
    provider = NativeScript([lookup(), lookup("cancellation")])
    updated, audit = asyncio.run(
        investigate_refund(base, candidate, original, archive, "test", provider)
    )
    assert updated.cases[0].candidate_judgment == CaseJudgment.POLICY_FAILURE
    assert [step.record_id for step in audit.steps] == ["ledger-1", "cancel-1"]
    assert candidate.cases[0].settlement is None
    second_messages = provider.calls[1]
    interim = json.loads(second_messages[-1].content)
    assert interim["snapshot"]["candidate"]["judgment"] == CaseJudgment.UNKNOWN
    assert interim["snapshot"]["available_lookups"] == [
        {"side": "candidate", "kind": "cancellation"}
    ]
    assert "candidate-id" not in second_messages[-1].content
    assert second_messages[-2].tool_calls[0].extra_content["google"]["thought_signature"]
    assert second_messages[-1].tool_call_id == second_messages[-2].tool_calls[0].id


@pytest.mark.parametrize("mode", ["absent", "wrong_run", "wrong_refund", "duplicate"])
def test_nonmatching_or_ambiguous_archive_stays_unknown(mode):
    base, candidate = evidence_pair()
    case = observations("candidate-id", instant(16))
    record = settlement_of(case)
    records = [record]
    if mode == "absent":
        records = []
    elif mode == "wrong_run":
        record.evidence.run_id = "older-run"
    elif mode == "wrong_refund":
        record.evidence.refund_id = "different-refund"
    else:
        records.append(record.model_copy(update={"record_id": "other-ledger"}))
    candidate.cases[0].settlement = None
    original = compare_refund_runs(base, candidate, intended_change="Archive replay")
    updated, audit = asyncio.run(
        investigate_refund(
            base,
            candidate,
            original,
            EvidenceArchive(records=records),
            "test",
            NativeScript([lookup()]),
        )
    )
    assert updated == original
    assert audit.status == "unresolved"
    assert audit.steps[0].outcome == ("ambiguous" if mode == "duplicate" else "missing")


def test_model_cannot_query_other_scope_or_replace_supplied_evidence():
    base, candidate = evidence_pair()
    candidate.cases[0].settlement = None
    original = compare_refund_runs(base, candidate, intended_change="Archive replay")
    record = settlement_of(observations("baseline-id", instant(20)))
    for action in [
        lookup(side="baseline"),
        (LOOKUP_TOOL.name, {"side": "candidate", "kind": "settlement", "run_id": "another-run"}),
    ]:
        updated, audit = asyncio.run(
            investigate_refund(
                base,
                candidate,
                original,
                EvidenceArchive(records=[record]),
                "test",
                NativeScript([action]),
            )
        )
        assert updated == original
        assert not audit.steps
        assert audit.status == "invalid_action"


def test_budget_keeps_recovered_facts_without_assuming_missing_records():
    base, candidate = evidence_pair()
    base.cases[0].settlement = None
    candidate.cases[0].cancellation = None
    candidate.cases[0].settlement = None
    original = compare_refund_runs(base, candidate, intended_change="Archive replay")
    settlements = [
        settlement_of(observations("baseline-id")),
        settlement_of(observations("candidate-id", instant(20))),
    ]
    updated, audit = asyncio.run(
        investigate_refund(
            base,
            candidate,
            original,
            EvidenceArchive(records=settlements),
            "test",
            NativeScript([lookup(), lookup(side="baseline")]),
        )
    )
    assert audit.status == "budget_exhausted"
    assert audit.model_calls == 2
    assert updated.cases[0].baseline_judgment == CaseJudgment.PASS
    assert updated.cases[0].candidate_judgment == CaseJudgment.UNKNOWN


def test_native_http_transport_retains_server_model_and_audits_recovery():
    from httpx import AsyncClient, MockTransport, Response

    from redcell.llm.openai_compatible import OpenAICompatibleProvider

    base, candidate = evidence_pair()
    archive_case = observations("candidate-id", instant(16))
    candidate.cases[0].settlement = None
    candidate.cases[0].cancellation = None
    original = compare_refund_runs(base, candidate, intended_change="Archive replay")
    archive = EvidenceArchive(
        records=[
            settlement_of(archive_case),
            ArchivedCancellation(
                record_id="cancel-1",
                source="lifecycle_event_store",
                evidence=archive_case.cancellation,
            ),
        ]
    )
    sent = []

    def endpoint(request):
        payload = json.loads(request.content)
        sent.append(payload)
        assert "candidate-id" not in request.content.decode()
        number = len(sent)
        if number == 2:
            assert payload["messages"][-1]["tool_call_id"] == "call-1"
            assert (
                payload["messages"][-2]["tool_calls"][0]["extra_content"]["google"][
                    "thought_signature"
                ]
                == "opaque-test-signature"
            )
        action = lookup("settlement" if number == 1 else "cancellation")
        return Response(
            200,
            json={
                "model": "reviewer-version",
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "tool_calls": [
                                {
                                    "id": f"call-{number}",
                                    "type": "function",
                                    "function": {
                                        "name": action[0],
                                        "arguments": json.dumps(action[1]),
                                    },
                                    "extra_content": {
                                        "google": {"thought_signature": "opaque-test-signature"}
                                    },
                                }
                            ]
                        },
                    }
                ],
                "usage": {"prompt_tokens": 6, "completion_tokens": 2, "total_tokens": 12},
            },
        )

    async def run():
        async with AsyncClient(transport=MockTransport(endpoint)) as client:
            transport = OpenAICompatibleProvider(
                base_url="https://reviewer.example.invalid/v1",
                api_key="synthetic-placeholder",
                model="configured-reviewer",
                name="reviewer",
                client=client,
            )

            class CheckedProvider:
                async def complete(self, messages, **options):
                    reply = await transport.complete(messages, **options)
                    assert reply.raw["reported_model"] == "reviewer-version"
                    return reply

            return await investigate_refund(
                base, candidate, original, archive, "synthetic", CheckedProvider()
            )

    comparison, audit = asyncio.run(run())
    assert len(sent) == audit.model_calls == 2
    assert comparison.cases[0].candidate_judgment == CaseJudgment.POLICY_FAILURE


@pytest.mark.parametrize(
    ("example", "verdict", "outcome"),
    [
        ("recover", "candidate_failure", "recovered"),
        ("missing", "incomplete", "missing"),
        ("ambiguous", "incomplete", "ambiguous"),
    ],
)
def test_bundled_archive_demo_is_explicitly_synthetic_and_offline(
    monkeypatch, example, verdict, outcome
):
    def unexpected_provider(_):
        raise AssertionError("The offline example should not load model credentials")

    monkeypatch.setattr("redcell.regression.investigation.role_settings", unexpected_provider)
    execution = CliRunner().invoke(app, ["regression", "demo", "--archive", example])
    assert execution.exit_code == 0, execution.output
    result = json.loads(execution.stdout)
    assert result["verdict"] == verdict
    trace = result["investigation"]
    assert trace["synthetic"]
    assert trace["mode"] == "fixed"
    assert trace["model_calls"] == 0
    assert trace["initial_verdict"] == "incomplete"
    assert trace["steps"][0]["outcome"] == outcome


def test_compare_default_archive_lookup_rejects_clobber_and_keeps_missing_model_visible(
    monkeypatch, tmp_path
):
    from redcell.config import ProviderConfigError

    base, candidate = evidence_pair()
    candidate.cases[0].settlement = None
    archive = EvidenceArchive(records=[settlement_of(observations("candidate-id", instant(19)))])
    paths = [tmp_path / name for name in ("baseline.json", "candidate.json", "archive.json")]
    for target, data in zip(paths, [base, candidate, archive], strict=True):
        target.write_text(data.model_dump_json())
    baseline, candidate, archive_file = map(str, paths)
    stored = paths[2].read_bytes()
    calls = []

    def missing_config(role):
        calls.append(role)
        raise ProviderConfigError("Settings intentionally unavailable")

    monkeypatch.setattr("redcell.regression.investigation.role_settings", missing_config)
    args = [
        "regression",
        "compare",
        baseline,
        candidate,
        "--change",
        "Local archive check",
        "--evidence-archive",
        archive_file,
    ]
    runner = CliRunner()
    clobber = runner.invoke(app, [*args, "--out", archive_file, "--evidence-mode", "model"])
    assert clobber.exit_code == 4 and paths[2].read_bytes() == stored
    assert calls == []

    fixed = runner.invoke(app, args)
    assert fixed.exit_code == 1, fixed.output
    known = json.loads(fixed.stdout)
    assert known["investigation"]["mode"] == "fixed"
    assert known["investigation"]["status"] == "resolved"
    assert not calls

    model = runner.invoke(app, [*args, "--evidence-mode", "model"])
    assert model.exit_code == 3, model.output
    unknown = json.loads(model.stdout)
    assert unknown["investigation"]["mode"] == "model"
    assert unknown["investigation"]["status"] == "reviewer_unavailable"
    assert unknown["investigation"]["reviewer_issue"] == "reviewer_not_configured"
    assert unknown["verdict"] == "incomplete"
    assert len(calls) == 1


def test_a_reviewer_address_with_credentials_is_explained_and_not_used(monkeypatch, tmp_path):
    base, candidate = evidence_pair()
    candidate.cases[0].settlement = None
    archive = EvidenceArchive(records=[settlement_of(observations("candidate-id", instant(19)))])
    paths = [tmp_path / name for name in ("baseline.json", "candidate.json", "archive.json")]
    for target, data in zip(paths, [base, candidate, archive], strict=True):
        target.write_text(data.model_dump_json())
    monkeypatch.chdir(tmp_path)
    for name, value in (
        ("PROVIDER", "example"),
        ("BASE_URL", "http://user:synthetic-secret@127.0.0.1:9/v1"),
        ("API_KEY", "not-a-real-key"),
        ("MODEL", "example-model"),
    ):
        monkeypatch.setenv(f"REDCELL_REVIEWER_{name}", value)

    result = CliRunner().invoke(
        app,
        [
            "regression",
            "compare",
            *map(str, paths[:2]),
            "--change",
            "Local archive check",
            "--evidence-archive",
            str(paths[2]),
            "--evidence-mode",
            "model",
        ],
    )

    assert result.exit_code == 3, result.output
    investigation = json.loads(result.stdout)["investigation"]
    assert investigation["reviewer_issue"] == "reviewer_not_configured"
    assert investigation["model_calls"] == 0
    assert "REDCELL_REVIEWER_BASE_URL must not contain a user name" in result.stderr
    assert "synthetic-secret" not in result.output


def test_reviewer_timeout_keeps_recovered_candidate_failure():
    base, candidate = evidence_pair()
    base.cases[0].cancellation = None
    candidate.cases[0].settlement = None
    archive = EvidenceArchive(records=[settlement_of(observations("candidate-id", instant(19)))])
    original = compare_refund_runs(base, candidate, intended_change="Archived observations")

    class SecondCallTimesOut(NativeScript):
        async def complete(self, messages, **kwargs):
            if self.calls:
                raise TimeoutError
            return await super().complete(messages, **kwargs)

    report, audit = asyncio.run(
        investigate_refund(
            base, candidate, original, archive, "test", SecondCallTimesOut([lookup()])
        )
    )
    assert audit.model_calls == 2
    assert audit.reviewer_issue == "TimeoutError"
    assert report.verdict is ComparisonVerdict.CANDIDATE_FAILURE
    assert report.cases[0].change is CaseChange.INCOMPLETE
    assert report.cases[0].candidate_judgment is CaseJudgment.POLICY_FAILURE
