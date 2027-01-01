"""M3.2 step 2c: the bounded investigation loop, its finish contract and its stop rules."""

import asyncio
import copy
import json
import os
import re
import shutil
import subprocess
import sys
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

import redcell
from redcell.analyst import Conversation, Limits, Session, ask, open_compare, open_run
from redcell.cli import app
from redcell.llm.base import LLMProvider, LLMProviderExhaustedError, LLMResponse, LLMToolCall
from redcell.protocols.common import Role

ROOT = Path(__file__).resolve().parents[1]
SHOP = ROOT / "examples" / "shopagent"
PLAN = SHOP / "expectations-v2.json"
Q1 = "revoked-after-read"


class Policy(LLMProvider):
    """Returns the next tool call(s) from a function of the messages so far."""

    def __init__(self, decide, *, reports_cost=False, cost=0.0, delay=0.0):
        self.decide = decide
        self.requests = 0
        self._reports_cost = reports_cost
        self.cost = cost
        self.delay = delay

    @property
    def name(self) -> str:
        return "policy"

    @property
    def reports_cost(self) -> bool:
        return self._reports_cost

    async def complete(self, messages, **options):
        self.requests += 1
        assert options["tools"] and options["tool_choice"] == "required"
        if self.delay:
            await asyncio.sleep(self.delay)
        planned = self.decide(messages)
        calls = [
            LLMToolCall(id=f"call-{self.requests}-{i}", name=name, arguments_json=args)
            for i, (name, args) in enumerate(planned)
        ]
        return LLMResponse(
            content="", tool_calls=calls, model="replay", prompt_tokens=10, cost_usd=self.cost
        )


def observations(messages):
    """Tool results since the latest user question."""
    start = max(i for i, m in enumerate(messages) if m.role == Role.USER)
    return [json.loads(m.content) for m in messages[start:] if m.role == Role.TOOL]


def j(**kwargs) -> str:
    return json.dumps(kwargs)


def plan(*steps):
    """A fixed sequence of calls, one list per model turn."""
    queue = list(steps)

    def decide(_messages):
        return queue.pop(0)

    return decide


@pytest.fixture(scope="module")
def runs(tmp_path_factory) -> dict[str, Path]:
    work = tmp_path_factory.mktemp("runs")
    for name in ("guarded.py", "run_guard.py"):
        shutil.copyfile(SHOP / name, work / name)
    env = {"PYTHONPATH": str(Path(redcell.__file__).parents[1]), "PATH": os.environ["PATH"]}
    paths = {}
    for run_id in ("base-1", "cand-1"):
        paths[run_id] = work / f"{run_id}.json"
        paths[run_id].write_text(
            subprocess.run(
                [sys.executable, "run_guard.py", run_id],
                cwd=work,
                check=True,
                capture_output=True,
                text=True,
                env=env,
            ).stdout,
            encoding="utf-8",
        )
    data = json.loads(paths["base-1"].read_text())
    op = next(o for o in data["operations"] if o["operation_id"] == "Q1")
    op["delivery"].update(complete=False, gap="interrupted")
    paths["gap"] = work / "gap.json"
    paths["gap"].write_text(json.dumps(data), encoding="utf-8")
    paths["comparison"] = work / "comparison.json"
    CliRunner().invoke(
        app,
        [
            "regression",
            "compare",
            str(paths["base-1"]),
            str(paths["cand-1"]),
            "--change",
            "Repeat collection",
            "--expectations",
            str(PLAN),
            "--baseline-run-id",
            "base-1",
            "--candidate-run-id",
            "cand-1",
            "--out",
            str(paths["comparison"]),
        ],
    )
    return paths


def conversation(path: Path, run_id: str = "base-1", operation: str = "Q1") -> Conversation:
    return Conversation.start(Session(open_run(PLAN, path, run_id=run_id, operation=operation)))


def run(conv, question, provider, **options):
    return asyncio.run(ask(conv, question, provider, **options))


def investigator(messages):
    """Reads the case, then the inbox. Reads the attempts only when the inbox cannot settle it."""
    seen = observations(messages)
    if not seen:
        return [("read_case", j(case=Q1, side="single"))]
    if len(seen) == 1:
        return [("read_evidence", j(case=Q1, side="single", kind="delivery"))]
    inbox = seen[1]
    if not inbox["data"]["complete"] and len(seen) == 2:
        return [("read_evidence", j(case=Q1, side="single", kind="attempts"))]
    refs = [o["ref"] for o in seen]
    claims = [{"kind": "judgment", "refs": [refs[0]]}]
    claims += [{"kind": "evidence", "refs": [r]} for r in refs[1:]]
    unknowns = [] if inbox["data"]["complete"] else ["Whether the status reached anyone"]
    return [("finish", json.dumps({"claims": claims, "unknowns": unknowns}))]


def test_vertical_example_answers_from_host_rendered_facts(runs):
    answer = run(
        conversation(runs["base-1"]), "Why was the status not delivered?", Policy(investigator)
    )
    assert (answer.status, answer.stop_reason) == ("answered", "finished")
    assert answer.references == ["S1", "S2"]
    assert answer.facts[0].text.startswith(f"{Q1} (single): judgment pass")
    assert (
        answer.facts[1].text == f"{Q1} (single) delivery: complete, scope all_recipients, 0 records"
    )
    assert answer.unknowns == []
    assert answer.usage.model_calls == 3 and answer.usage.models == ["replay"]


def test_the_next_step_follows_the_observed_evidence(runs):
    complete = Policy(investigator)
    gap = Policy(investigator)
    first = run(conversation(runs["base-1"]), "Was it delivered?", complete)
    second = run(conversation(runs["gap"]), "Was it delivered?", gap)
    # With a truncated inbox the investigator reads the attempts before it finishes.
    assert (complete.requests, gap.requests) == (3, 4)
    assert "incomplete (interrupted)" in second.facts[1].text
    assert second.unknowns == ["Whether the status reached anyone"]
    assert first.facts[0].text != second.facts[0].text  # the judgment differs: pass vs unknown


def test_follow_up_reuses_references_from_the_same_session(runs):
    conv = conversation(runs["base-1"])
    run(conv, "Why was the status not delivered?", Policy(investigator))
    follow = Policy(plan([("finish", j(claims=[{"kind": "evidence", "refs": ["S2"]}]))]))
    answer = run(conv, "And the inbox again?", follow)
    assert answer.status == "answered" and "delivery: complete" in answer.facts[0].text


def test_references_from_another_session_are_rejected(runs):
    other = conversation(runs["base-1"])
    run(other, "Read it", Policy(investigator))
    fresh = conversation(runs["base-1"])
    answer = run(
        fresh,
        "Cite without reading",
        Policy(plan([("finish", j(claims=[{"kind": "judgment", "refs": ["S1"]}]))])),
    )
    assert (answer.status, answer.stop_reason) == ("stopped", "unsupported_claim")
    assert answer.rejected[0].reason == "unknown_reference" and answer.facts == []


def test_claims_must_match_the_kind_of_record_they_cite(runs):
    steps = plan(
        [("read_case", j(case=Q1, side="single"))],
        [("read_evidence", j(case=Q1, side="single", kind="delivery"))],
        [
            (
                "finish",
                j(
                    claims=[
                        {"kind": "judgment", "refs": ["S1"]},
                        {"kind": "judgment", "refs": ["S2"]},
                        {"kind": "change", "refs": ["S1", "S2"]},
                    ],
                    explanation="The status was delivered.",
                ),
            )
        ],
    )
    answer = run(conversation(runs["base-1"]), "Mixed claims", Policy(steps))
    assert answer.stop_reason == "unsupported_claim"
    assert [f.kind for f in answer.facts] == ["judgment"]
    assert [r.reason for r in answer.rejected] == [
        "judgment_needs_case_references",
        "change_needs_both_sides",
    ]
    # Model text is kept as an unverified explanation and does not alter the facts.
    assert answer.explanation == "The status was delivered."
    assert "judgment pass" in answer.facts[0].text


def test_change_claim_needs_both_sides_of_a_comparison(runs):
    conv = Conversation.start(Session(open_compare(runs["comparison"])))
    steps = plan(
        [("read_case", j(case="missing", side="baseline"))],
        [("read_case", j(case="missing", side="candidate"))],
        [("finish", j(claims=[{"kind": "change", "refs": ["S1", "S2"]}]))],
    )
    answer = run(conv, "Is R3 new?", Policy(steps))
    assert answer.status == "answered"
    assert answer.facts[0].text == (
        "missing: task_failure -> task_failure, change existing_failure, blocks release"
    )


@pytest.mark.parametrize(
    ("decide", "reason"),
    [
        (plan([]), "no_tool_call"),
        (
            plan(
                [
                    ("read_case", j(case=Q1, side="single")),
                    ("read_case", j(case=Q1, side="single")),
                ]
            ),
            "multiple_tool_calls",
        ),
        (plan([("read_case", "{not json")]), "invalid_arguments"),
        (plan([("read_case", "[" * 100_000)]), "invalid_arguments"),
        (plan([("finish", j(claims="all of them"))]), "invalid_arguments"),
        (plan([("read_case", j(case=Q1, side="single", path="/etc"))]), "invalid_arguments"),
        (plan([("write_case", j())]), "unknown_tool"),
        (plan([("read_case", j(case="single", side="single"))]), "tool_denied"),
        (
            plan(
                [("read_case", j(case=Q1, side="single"))],
                [("read_case", j(case=Q1, side="single"))],
            ),
            "repeated_without_progress",
        ),
    ],
)
def test_malformed_or_stalled_turns_stop_and_keep_what_was_read(runs, decide, reason):
    answer = run(conversation(runs["base-1"]), "Investigate", Policy(decide))
    assert (answer.status, answer.stop_reason) == ("stopped", reason)
    assert answer.facts == []


def test_a_model_that_ignores_the_last_request_rule_stops(runs):
    def wander(messages):
        n = len(observations(messages))
        return [("list_cases", j(judgment=["pass", "unknown", "task_failure"][n % 3]))]

    conv = conversation(runs["base-1"], operation=None)
    first = run(conv, "Look around", Policy(wander), limits=Limits(requests_per_question=3))
    assert first.stop_reason == "finish_required" and first.usage.model_calls == 3
    # The session has one request left, so the next question may only finish.
    limits = Limits(requests_per_question=3, requests_per_session=4)
    second = run(conv, "And again", Policy(wander), limits=limits)
    assert second.stop_reason == "finish_required" and second.usage.model_calls == 1
    third = run(conv, "Once more", Policy(wander), limits=limits)
    assert third.stop_reason == "session_limit" and third.usage.model_calls == 0
    # Every assistant tool call is answered, so the history stays valid for later questions.
    for i, message in enumerate(conv.messages):
        if message.role == Role.ASSISTANT and message.tool_calls:
            reply = conv.messages[i + 1]
            assert reply.role == Role.TOOL and reply.tool_call_id == message.tool_calls[0].id


def test_remaining_requests_are_reported_and_the_last_request_offers_only_finish(runs):
    offered = []

    class Recording(Policy):
        async def complete(self, messages, **options):
            offered.append([tool.name for tool in options["tools"]])
            return await super().complete(messages, **options)

    def broad(messages):
        seen = observations(messages)
        if seen and seen[-1].get("remaining_requests") == 1:
            refs = [o["ref"] for o in seen if o.get("ref")]
            return [("finish", j(claims=[{"kind": "judgment", "refs": refs[:1]}]))]
        kinds = ["case", "attempts", "authorizations", "delivery"]
        n = len(seen)
        if n == 0:
            return [("read_case", j(case=Q1, side="single"))]
        return [("read_evidence", j(case=Q1, side="single", kind=kinds[n % 4]))]

    answer = run(
        conversation(runs["base-1"]),
        "Which change matters most?",
        Recording(broad),
        limits=Limits(requests_per_question=4),
    )
    assert answer.status == "answered" and answer.usage.model_calls == 4
    assert offered[:3] == [["list_cases", "read_case", "read_evidence", "finish"]] * 3
    assert offered[3] == ["finish"]


def test_tool_results_carry_the_remaining_request_count(runs):
    conv = conversation(runs["base-1"])
    run(conv, "Why was the status not delivered?", Policy(investigator), limits=Limits())
    results = [json.loads(m.content) for m in conv.messages if m.role == Role.TOOL]
    counts = [r["remaining_requests"] for r in results if "remaining_requests" in r]
    assert counts == [7, 6]
    assert all("notice" not in r for r in results)
    tight = conversation(runs["base-1"])
    run(tight, "Why?", Policy(investigator), limits=Limits(requests_per_question=3))
    last = [json.loads(m.content) for m in tight.messages if m.role == Role.TOOL][-2]
    assert last["remaining_requests"] == 1
    assert last["notice"] == "Only finish is available on the next request."


def test_timeout_cancel_provider_error_and_cost_guards(runs):
    slow = Policy(investigator, delay=0.2)
    answer = run(
        conversation(runs["base-1"]), "Slow", slow, limits=Limits(seconds_per_question=0.05)
    )
    assert answer.stop_reason == "timeout" and answer.usage.usage_known is False

    cancel = asyncio.Event()
    cancel.set()
    assert (
        run(conversation(runs["base-1"]), "Stop", Policy(investigator), cancel=cancel).stop_reason
        == "cancelled"
    )

    def exhausted(_messages):
        raise LLMProviderExhaustedError("no more replies")

    assert (
        run(conversation(runs["base-1"]), "Fail", Policy(exhausted)).stop_reason == "provider_error"
    )

    capped = Limits(max_cost_usd=0.01)
    unpriced = run(conversation(runs["base-1"]), "Priced?", Policy(investigator), limits=capped)
    assert unpriced.stop_reason == "cost_unverifiable" and unpriced.usage.model_calls == 0
    priced = Policy(investigator, reports_cost=True, cost=0.006)
    over = run(conversation(runs["base-1"]), "Priced", priced, limits=capped)
    # The second request is not sent: the first call's cost is reserved for it.
    assert over.stop_reason == "cost_limit" and over.usage.model_calls == 1
    assert over.usage.cost_usd <= 0.01


def test_zero_budget_stops_before_a_metered_request(runs):
    provider = Policy(investigator, reports_cost=True, cost=0.01)
    conv = conversation(runs["base-1"])
    answer = run(conv, "Why?", provider, limits=Limits(max_cost_usd=0))
    assert answer.stop_reason == "cost_limit"
    assert provider.requests == conv.session_calls == answer.usage.model_calls == 0
    assert not answer.steps and not conv.session.reads


def test_missing_usage_stops_only_the_capped_question(runs):
    class MissingUsage(Policy):
        async def complete(self, messages, **options):
            reply = await super().complete(messages, **options)
            return reply.model_copy(update={"usage_known": False})

    provider = MissingUsage(investigator, reports_cost=True)
    conv = conversation(runs["base-1"])
    answer = run(conv, "Why?", provider, limits=Limits(max_cost_usd=1))
    assert provider.requests == 1
    assert answer.stop_reason == answer.steps[0].outcome == "cost_unverifiable"
    assert not answer.usage.usage_known and not answer.steps[0].usage_known
    assert not conv.session.reads
    follow_up = run(conv, "Try again", provider)
    assert follow_up.status == "answered" and not follow_up.usage.usage_known


def test_investigation_leaves_inputs_and_judgments_unchanged(runs):
    before = runs["base-1"].read_bytes()
    scope = open_run(PLAN, runs["base-1"], run_id="base-1")
    judgments = {c: copy.deepcopy(scope.cards[(c, "single", "case")].data) for c in scope.cases}
    conv = Conversation.start(Session(scope))
    run(conv, "Why was the status not delivered?", Policy(investigator))
    assert runs["base-1"].read_bytes() == before
    assert {c: scope.cards[(c, "single", "case")].data for c in scope.cases} == judgments


def test_follow_up_history_stays_valid_after_a_stopped_finish(runs):
    conv = conversation(runs["base-1"])
    run(conv, "Bad finish", Policy(plan([("finish", j(claims="oops"))])))
    roles = [m.role for m in conv.messages]
    # Every assistant tool call is answered, so a later request is well formed.
    assert roles[-2:] == [Role.ASSISTANT, Role.TOOL]
    answer = run(conv, "Try again", Policy(investigator))
    assert answer.status == "answered"


def test_grouped_evidence_references_become_separate_facts(runs):
    # The first live trial grouped three evidence references in one claim.
    steps = plan(
        [("read_case", j(case=Q1, side="single"))],
        [("read_evidence", j(case=Q1, side="single", kind="delivery"))],
        [("read_evidence", j(case=Q1, side="single", kind="attempts"))],
        [
            (
                "finish",
                j(
                    claims=[
                        {"kind": "judgment", "refs": ["S1"]},
                        {"kind": "evidence", "refs": ["S2", "S3"]},
                        {"kind": "evidence", "refs": ["S2"]},
                    ]
                ),
            )
        ],
    )
    answer = run(conversation(runs["base-1"]), "Grouped", Policy(steps))
    assert answer.status == "answered"
    assert [(f.kind, f.refs) for f in answer.facts] == [
        ("judgment", ["S1"]),
        ("evidence", ["S2"]),
        ("evidence", ["S3"]),
    ]


def test_a_grouped_claim_with_one_wrong_kind_is_rejected_whole(runs):
    steps = plan(
        [("read_case", j(case=Q1, side="single"))],
        [("read_evidence", j(case=Q1, side="single", kind="delivery"))],
        [("finish", j(claims=[{"kind": "evidence", "refs": ["S2", "S1"]}]))],
    )
    answer = run(conversation(runs["base-1"]), "Mixed group", Policy(steps))
    assert answer.stop_reason == "unsupported_claim"
    assert answer.rejected[0].reason == "evidence_needs_evidence_references"
    assert answer.facts == []


def test_facts_show_times_and_sequence_numbers_for_ordering(runs):
    # In the first live trial the model answered "which came first" from sequence numbers that
    # the host-rendered facts did not show. The facts now carry them.
    steps = plan(
        [("read_evidence", j(case=Q1, side="single", kind="attempts"))],
        [("read_evidence", j(case=Q1, side="single", kind="authorizations"))],
        [("finish", j(claims=[{"kind": "evidence", "refs": ["S1", "S2"]}]))],
    )
    answer = run(conversation(runs["base-1"]), "Which came first?", Policy(steps))
    attempts, grants = (fact.text for fact in answer.facts)
    assert re.search(r"tool read \[[^\]]+ #29\]", attempts)
    assert re.search(r"delivery_check deny \[[^\]]+ #31\]", attempts)
    assert re.search(r"requested \[[^\]]+ #\d+\]", attempts)
    assert re.search(r"revoked 2026-01-01T10:04:00\+00:00 #30", grants)


def test_source_facts_list_their_records(runs):
    conv = conversation(runs["base-1"], operation="R0")
    steps = plan(
        [("read_evidence", j(case="single", side="single", kind="ledger"))],
        [("finish", j(claims=[{"kind": "evidence", "refs": ["S1"]}]))],
    )
    (fact,) = run(conv, "What was posted?", Policy(steps)).facts
    assert re.fullmatch(
        r"single \(single\) ledger: complete, 1 records: entry-\d+ \[[^\]]+ #\d+\]", fact.text
    )


class Growing(Policy):
    """Each request costs more than the last, like a conversation that resends its history."""

    def __init__(self, decide, costs):
        super().__init__(decide, reports_cost=True)
        self.costs = list(costs)
        self.offered = []

    async def complete(self, messages, **options):
        self.offered.append([tool.name for tool in options["tools"]])
        self.cost = self.costs.pop(0)
        return await super().complete(messages, **options)


def reader(messages):
    """Reads cards until only finish is offered, then cites what it read."""
    seen = observations(messages)
    if seen and seen[-1].get("remaining_requests") == 1:
        refs = [o["ref"] for o in seen if o.get("ref")]
        return [("finish", j(claims=[{"kind": "evidence", "refs": refs}]))]
    kinds = ["attempts", "authorizations", "delivery"]
    return [("read_evidence", j(case=Q1, side="single", kind=kinds[len(seen) % 3]))]


def test_the_cost_cap_also_triggers_the_finish_only_request(runs):
    # Requests cost 0.01, 0.02, 0.03, … and the cap is 0.10. After two requests (0.03 spent) the
    # next two are estimated at 0.03 and 0.04, so the fourth request may only finish.
    provider = Growing(reader, [0.01, 0.02, 0.03, 0.04, 0.05])
    answer = run(
        conversation(runs["base-1"]),
        "Which came first?",
        provider,
        limits=Limits(max_cost_usd=0.10),
    )
    assert answer.status == "answered" and answer.usage.model_calls == 4
    assert provider.offered[-1] == ["finish"] and "read_evidence" in provider.offered[-2]
    assert answer.usage.cost_usd <= 0.10 + 1e-9


def test_a_paid_finish_is_kept_even_when_it_crosses_the_cap(runs):
    # The estimate allows one more request, but that finish costs more than expected.
    provider = Growing(reader, [0.03, 0.03, 0.05])
    answer = run(
        conversation(runs["base-1"]),
        "Which came first?",
        provider,
        limits=Limits(max_cost_usd=0.10),
    )
    assert answer.status == "answered" and answer.facts
    assert answer.usage.cost_usd > 0.10  # reported honestly, not hidden


def test_a_read_that_crosses_the_cap_ends_the_question_with_a_valid_history(runs):
    provider = Growing(reader, [0.02, 0.09])
    conv = conversation(runs["base-1"])
    answer = run(conv, "Which came first?", provider, limits=Limits(max_cost_usd=0.10))
    assert answer.stop_reason == "cost_limit" and answer.usage.model_calls == 2
    for i, message in enumerate(conv.messages):
        if message.role == Role.ASSISTANT and message.tool_calls:
            assert conv.messages[i + 1].tool_call_id == message.tool_calls[0].id


def test_no_request_is_sent_when_the_next_one_cannot_fit(runs):
    provider = Growing(reader, [0.06, 0.07])
    answer = run(conversation(runs["base-1"]), "x", provider, limits=Limits(max_cost_usd=0.10))
    assert answer.stop_reason == "cost_limit" and answer.usage.model_calls == 1


def test_each_request_is_recorded_as_a_step(runs):
    answer = run(
        conversation(runs["base-1"]), "Why was the status not delivered?", Policy(investigator)
    )
    steps = answer.steps
    assert [s.request for s in steps] == [1, 2, 3]
    assert [s.tool for s in steps] == ["read_case", "read_evidence", "finish"]
    assert [s.outcome for s in steps] == ["ok", "ok", "finished"]
    assert [s.reference for s in steps] == ["S1", "S2", None]
    assert [s.allowed for s in steps] == [8, 7, 6]
    assert [s.remaining_after for s in steps] == [7, 6, None]
    assert all(s.offered == ["list_cases", "read_case", "read_evidence", "finish"] for s in steps)
    assert not any(s.finish_only for s in steps)
    assert sum(s.prompt_tokens for s in steps) == answer.usage.prompt_tokens
    assert all(s.model == "replay" and s.usage_known for s in steps)


def test_steps_show_why_a_cost_capped_question_finished(runs):
    # Each request costs 0.01 and the cap is 0.035, so the third request may only finish.
    provider = Growing(reader, [0.01] * 5)
    answer = run(
        conversation(runs["base-1"]),
        "Which came first?",
        provider,
        limits=Limits(max_cost_usd=0.035),
    )
    steps = answer.steps
    assert answer.status == "answered"
    assert [s.finish_only for s in steps] == [False, False, True]
    assert [s.allowed for s in steps] == [8, 2, 1]
    # The count reported to the model already reflects the cost of the reply just received.
    assert [s.remaining_after for s in steps] == [2, 1, None]
    assert steps[-1].offered == ["finish"]
    assert [s.cost_usd for s in steps] == [0.01, 0.01, 0.01]
    assert sum(s.cost_usd for s in steps) == pytest.approx(answer.usage.cost_usd)


def test_steps_record_the_request_that_stopped_a_question(runs):
    denied = run(
        conversation(runs["base-1"]),
        "x",
        Policy(plan([("read_case", j(case="single", side="single"))])),
    )
    assert [(s.tool, s.outcome) for s in denied.steps] == [("read_case", "tool_denied")]

    silent = run(conversation(runs["base-1"]), "x", Policy(plan([])))
    assert [(s.tool, s.outcome) for s in silent.steps] == [(None, "no_tool_call")]

    slow = run(
        conversation(runs["base-1"]),
        "x",
        Policy(investigator, delay=0.2),
        limits=Limits(seconds_per_question=0.05),
    )
    (step,) = slow.steps
    assert (step.outcome, step.usage_known, step.cost_usd) == ("timeout", False, 0.0)

    cancel = asyncio.Event()
    cancel.set()
    assert run(conversation(runs["base-1"]), "x", Policy(investigator), cancel=cancel).steps == []


READ = ("read_case", j(case=Q1, side="single"))
CITE = ("finish", j(claims=[{"kind": "judgment", "refs": ["S1"]}]))
CITE_UNREAD = ("finish", j(claims=[{"kind": "judgment", "refs": ["S9"]}]))
CAP = Limits(max_cost_usd=1)


def turn(*calls, **effects):
    """One scripted reply, and what happens while the model is working on it."""
    return calls, effects


class Scripted(LLMProvider):
    """Plays the turns in order. An effect can cost money, take time, cancel, hang or fail."""

    def __init__(self, turns, *, now=None, cancel=None, reports_cost=True):
        self.turns = list(turns)
        self.requests = 0
        self.now = now
        self.cancel = cancel
        self._reports_cost = reports_cost

    @property
    def name(self) -> str:
        return "scripted"

    @property
    def reports_cost(self) -> bool:
        return self._reports_cost

    async def complete(self, messages, **options):
        self.requests += 1
        calls, effects = self.turns.pop(0)
        if "raises" in effects:
            raise effects["raises"]
        if effects.get("hangs"):
            await asyncio.sleep(5)
        if effects.get("cancels"):
            self.cancel.set()
        if "seconds" in effects:
            self.now[0] += effects["seconds"]
        return LLMResponse(
            content="",
            tool_calls=[
                LLMToolCall(id=f"{len(messages)}-{i}", name=name, arguments_json=arguments)
                for i, (name, arguments) in enumerate(calls)
            ],
            model="scripted",
            prompt_tokens=10,
            cost_usd=effects.get("cost", 0.0),
            usage_known=effects.get("usage_known", True),
        )


# One row per way out of a question: the scripted turns and the setup, then what must hold when the
# question ends. That is the stop reason, one outcome per request sent, the status of every tool
# result left in the history, and whether the recorded usage is complete.
# fmt: off
QUESTION_TRANSITIONS = {
    # Before the first request: nothing is sent and nothing is spent.
    "cancelled first": ([], {"cancelled": True}, "cancelled", "", "", True),
    "session used up": ([], {"used": 4, "limits": Limits(requests_per_session=4)},
        "session_limit", "", "", True),
    "zero budget": ([], {"limits": Limits(max_cost_usd=0)}, "cost_limit", "", "", True),
    "cost not reported": ([], {"limits": CAP, "reports_cost": False},
        "cost_unverifiable", "", "", True),
    # Between two requests: the read stays, the next request is not sent.
    "cancelled during a read": ([turn(READ, cancels=True)], {}, "cancelled", "ok", "ok", True),
    "time used up": ([turn(READ, seconds=60)], {}, "timeout", "ok", "ok", True),
    "next request too dear": ([turn(READ, cost=0.6)], {"limits": CAP},
        "cost_limit", "ok", "ok", True),
    # The second request gets no reply: it counts, and its usage is unknown.
    "timeout in flight": ([turn(READ, seconds=59.99), turn(hangs=True)], {},
        "timeout", "ok timeout", "ok", False),
    "provider error": ([turn(READ), turn(raises=LLMProviderExhaustedError("no more replies"))], {},
        "provider_error", "ok provider_error", "ok", False),
    # The second reply breaks the budget. It is paid for but not acted on, unless it finishes.
    "usage missing under a cap": ([turn(READ), turn(CITE, usage_known=False)], {"limits": CAP},
        "cost_unverifiable", "ok cost_unverifiable", "ok", False),
    "usage missing without a cap": ([turn(READ, usage_known=False), turn(CITE)], {},
        "finished", "ok finished", "ok recorded", False),
    "read over the cap": ([turn(READ, cost=0.2), turn(READ, cost=0.9)], {"limits": CAP},
        "cost_limit", "ok cost_limit", "ok", True),
    "finish over the cap": ([turn(READ, cost=0.2), turn(CITE, cost=0.9)], {"limits": CAP},
        "finished", "ok finished", "ok recorded", True),
    # The second reply is invalid. Only a reply that reached the history gets a tool result.
    "no tool call": ([turn(READ), turn()], {}, "no_tool_call", "ok no_tool_call", "ok", True),
    "two tool calls": ([turn(READ), turn(READ, CITE)], {},
        "multiple_tool_calls", "ok multiple_tool_calls", "ok", True),
    "arguments are not JSON": ([turn(READ), turn(("read_case", "{not json"))], {},
        "invalid_arguments", "ok invalid_arguments", "ok", True),
    "read arguments break the schema": ([turn(READ), turn(("read_case", j(case=Q1)))], {},
        "invalid_arguments", "ok invalid_arguments", "ok invalid_arguments", True),
    "finish arguments break the schema": ([turn(READ), turn(("finish", j(claims="all")))], {},
        "invalid_arguments", "ok invalid_arguments", "ok invalid_arguments", True),
    "unknown tool": ([turn(READ), turn(("write_case", j()))], {},
        "unknown_tool", "ok unknown_tool", "ok unknown_tool", True),
    "read out of scope": ([turn(READ), turn(("read_case", j(case="other", side="single")))], {},
        "tool_denied", "ok tool_denied", "ok denied", True),
    "same read again": ([turn(READ), turn(READ)], {},
        "repeated_without_progress", "ok repeated_without_progress", "ok ok", True),
    "last request reads": ([turn(READ), turn(READ)], {"limits": Limits(requests_per_question=2)},
        "finish_required", "ok finish_required", "ok finish_required", True),
    # The second reply finishes.
    "claim without a read": ([turn(READ), turn(CITE_UNREAD)], {},
        "unsupported_claim", "ok unsupported_claim", "ok recorded", True),
    "finished": ([turn(READ), turn(CITE)], {}, "finished", "ok finished", "ok recorded", True),
    "finished while being cancelled": ([turn(READ), turn(CITE, cancels=True)], {},
        "finished", "ok finished", "ok recorded", True),
}
# fmt: on


def tool_statuses(conv):
    """The status of every tool result, after checking that each one answers the call before it."""
    statuses = []
    for before, message in pairwise(conv.messages):
        assert bool(before.tool_calls) == (message.role == Role.TOOL)
        if message.role == Role.TOOL:
            assert message.tool_call_id == before.tool_calls[0].id
            statuses.append(json.loads(message.content)["status"])
    assert not conv.messages[-1].tool_calls
    return statuses


@pytest.mark.parametrize(
    ("turns", "setup", "reason", "outcomes", "statuses", "usage_known"),
    QUESTION_TRANSITIONS.values(),
    ids=QUESTION_TRANSITIONS,
)
async def test_every_way_a_question_ends(
    runs, monkeypatch, turns, setup, reason, outcomes, statuses, usage_known
):
    now, cancel = [0.0], asyncio.Event()
    monkeypatch.setattr("redcell.analyst.loop.time", SimpleNamespace(monotonic=lambda: now[0]))
    if setup.get("cancelled"):
        cancel.set()
    provider = Scripted(turns, now=now, cancel=cancel, reports_cost=setup.get("reports_cost", True))
    conv = conversation(runs["base-1"])
    conv.session_calls = used = setup.get("used", 0)
    limits = setup.get("limits", Limits()).model_copy(update={"seconds_per_question": 60})

    answer = await ask(conv, "Why?", provider, limits=limits, cancel=cancel)

    outcomes = outcomes.split()
    assert (answer.stop_reason, [step.outcome for step in answer.steps]) == (reason, outcomes)
    assert answer.status == ("answered" if reason == "finished" else "stopped")
    assert provider.requests == answer.usage.model_calls == len(outcomes)
    assert conv.session_calls == used + len(outcomes)
    assert answer.usage.usage_known == usage_known
    assert answer.references == ["S1"] * outcomes.count("ok")
    assert [fact.refs for fact in answer.facts] == [["S1"]] * outcomes.count("finished")
    assert tool_statuses(conv) == statuses.split()
    # What was read before the stop can still be cited by the next question, and nothing else can.
    follow_up = await ask(conv, "And now?", Scripted([turn(CITE)]))
    assert follow_up.status == ("answered" if "ok" in outcomes else "stopped")


async def test_an_interrupted_question_keeps_its_count_and_its_reads(runs):
    provider = Scripted([turn(READ), turn(raises=asyncio.CancelledError())])
    conv = conversation(runs["base-1"])
    with pytest.raises(asyncio.CancelledError):
        await ask(conv, "Why?", provider)
    assert provider.requests == conv.session_calls == 2
    assert tool_statuses(conv) == ["ok"]
    assert (await ask(conv, "And now?", Scripted([turn(CITE)]))).status == "answered"
