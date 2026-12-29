"""Explanations of declared wiring. They name configured positions and never touch evidence."""

import json
import tomllib
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from redcell.integration import runner
from redcell.integration.project import Settings
from redcell.shop_review import InvalidEvidenceError
from tests.integration.test_import import invoke
from tests.integration.test_wiring_capture import HOST, project
from tests.integration.test_wiring_config import BASE, WIRING

# node-1 is wired by hand. node-2 and node-3 declare the same two methods.
CONFIGURED = tomllib.loads(BASE)
DECLARED = tomllib.loads(BASE + WIRING)["bindings"][0]["wiring"]
DECLARED["intent"]["request"] = {"fixture": "ticket"}
DECLARED["methods"] = {
    "jobs.create": dict(
        fixture="shop", patch="tools.post", resource_arg="order", actor_arg="user", result_key="a.b"
    ),
    "jobs.list": dict(fixture="client", patch="find", resource_arg="ref", actor_arg="who"),
}
CONFIGURED["bindings"] = [
    dict(suite="refund", case_id="by-hand", test="a.py"),
    dict(suite="refund", case_id="first", test="b.py::test_x", wiring=DECLARED),
    dict(suite="refund", case_id="second", test="c.py::test_x", wiring=deepcopy(DECLARED)),
]

MANUAL = "请核对夹具和普通同步实例方法，或改用 redcell_session 手工接线。"
EARLY = (
    "测试准备阶段调用过这个写入工具，或在应用夹具返回后才建立、替换了它，"
    "期间的写入无法归到本次测试。请让应用夹具返回时工具已经就位。"
    "旧数据请直接写进测试库或放进应用夹具，要检查的调用请放进测试体。"
)
INCOMPATIBLE = (
    "当前 pytest 缺少声明式接线所需的夹具接口。测试尚未开始，请检查宿主 pytest 版本或改用手工接线。"
)
FIRST = "first · jobs.create, jobs.list · "
SECOND = "second · jobs.create, jobs.list · "
INHERITED = "主体未独立核对，调用主体沿用意图。"
GRANTS = (
    "已配置 authorizations，声明接线无法核实调用的授权引用。"
    "即使调用未引用授权，也请改用 redcell_session 手工接线。"
)
CITATION = "声明接线无法传递调用的授权引用。依赖授权时请改用手工接线。"
CACHED = (
    "检查方法是否已缓存。开场快照后夹具写入也计入新增记录，"
    "请在来源初始化时准备旧数据，或改用手工接线。"
)


def notes(diagnostics=(), cases=None, config=CONFIGURED):
    review = None
    if cases is not None:
        review = SimpleNamespace(
            cases=[
                SimpleNamespace(case_id=name, effect=effect, gaps=gaps)
                for name, effect, *gaps in cases
            ]
        )
    return list(runner._wiring_notes(Settings.model_validate(config), list(diagnostics), review))


@pytest.mark.parametrize(
    ("code", "position"),
    [
        ("wiring_path.node-2.actor.0", "intent.actor · shop.user · 无法读取 user"),
        ("wiring_path.node-2.resource.0", "intent.resource · shop.args.order · 无法读取 args"),
        ("wiring_path.node-2.resource.1", "intent.resource · shop.args.order · 无法读取 order"),
        ("wiring_path.node-2.resource.2", "intent.resource · shop.args.order"),
        ("wiring_path.node-2.request.0", "intent.request · ticket"),
        ("wiring_fixture.node-2.resource.0", "intent.resource · shop.args.order"),
        ("wiring_path.node-2.m0.0", "jobs.create · shop.tools.post · 无法读取 tools"),
        ("wiring_path.node-2.m1.0", "jobs.list · client.find · 无法读取 find"),
        ("wiring_target.node-2.m0.0", "jobs.create · shop.tools.post"),
        ("wiring_wrapped.node-2.m1.0", "jobs.list · client.find"),
        ("wiring_arguments.node-2.m0.0", "jobs.create · shop.tools.post · order, user"),
        (
            "wiring_result.node-2.m0.0",
            "jobs.create · shop.tools.post · result_key=a.b · 无法读取 a",
        ),
        (
            "wiring_result.node-2.m0.1",
            "jobs.create · shop.tools.post · result_key=a.b · 无法读取 b",
        ),
        ("wiring_result.node-2.m0.2", "jobs.create · shop.tools.post · result_key=a.b"),
        ("wiring_fixture.node-2.source.0", "source"),
        ("wiring_manual.node-2.intent.0", "intent"),
    ],
)
def test_code_points_at_a_configured_position(code, position):
    reason = code.partition(".")[0]
    assert notes([code]) == [f"{FIRST}{reason} · {position} · {MANUAL}"]


@pytest.mark.parametrize(
    "code",
    [
        "undeclared",
        "binding_mismatch",
        "wiring_path.node-1.m0.0",  # wired by hand
        "wiring_path.node-4.m0.0",
        "wiring_path.node-02.m0.0",
        "wiring_path.node-2.m2.0",
        "wiring_path.node-2.m.0",
        "wiring_path.node-2.mx.0",
        "wiring_path.node-2.name.0",
        "wiring_path.node-2.m0.x",
        "wiring_path.node-2.m0.-1",
        "wiring_path.node-2.m0.",
        "wiring_path.node-2.m0",
        "wiring_path.node-2.m0.0.0",
        "path.node-2.m0.0",
    ],
)
def test_unknown_position_is_never_guessed(code):
    assert notes([code]) == []


def test_early_call_does_not_suggest_manual_wiring():
    assert notes(["wiring_early.node-2.m0.0"]) == [
        f"{FIRST}wiring_early · jobs.create · shop.tools.post · {EARLY}"
    ]


@pytest.mark.parametrize(
    ("diagnostics", "case", "expected"),
    [
        ([], None, []),
        ([], ["satisfied"], []),
        ([], ["satisfied", "missing_decision"], []),
        ([], ["violated"], [CACHED]),
        ([], ["unknown"], [CACHED]),
        ([], ["satisfied", "missing_attempt"], [CACHED]),
        ([], ["satisfied", "effect_authorization_missing"], [CITATION]),
        ([], ["unknown", "missing_authorizations", "missing_attempt"], [CITATION, CACHED]),
        (["wiring_authorizations.node-2.source.0"], None, [GRANTS]),
        (["wiring_authorizations.node-2.source.0"], ["satisfied"], [GRANTS]),
        (
            ["wiring_authorizations.node-2.source.0"],
            ["unknown", "missing_authorizations"],
            [GRANTS, CACHED],
        ),
    ],
)
def test_advice_follows_the_verdict_of_the_case(diagnostics, case, expected):
    cases = None if case is None else [["by-hand", "violated"], ["first", *case]]
    assert notes(diagnostics, cases) == [FIRST + text for text in expected]


def test_inherited_actor_is_disclosed_and_named_as_argument():
    config = deepcopy(CONFIGURED)
    method = config["bindings"][1]["wiring"]["methods"]["jobs.list"]
    del method["actor_arg"]
    method["actor_from"] = "intent"
    assert notes(["wiring_arguments.node-2.m1.0"], config=config) == [
        FIRST + INHERITED,
        f"{FIRST}wiring_arguments · jobs.list · client.find · ref, intent · {MANUAL}",
    ]


def test_notes_follow_the_order_of_the_bindings():
    codes = [
        "wiring_authorizations.node-2.source.0",
        "wiring_target.node-3.m0.0",
        "wiring_target.node-2.m1.0",
        "wiring_manual.node-2.intent.0",
        "pytest_incompatible._request",
    ]
    cases = [["second", "violated"], ["first", "violated"]]
    assert notes(codes, cases) == [
        INCOMPATIBLE,
        FIRST + GRANTS,
        FIRST + CACHED,
        f"{FIRST}wiring_target · jobs.list · client.find · {MANUAL}",
        f"{FIRST}wiring_manual · intent · {MANUAL}",
        SECOND + CACHED,
        f"{SECOND}wiring_target · jobs.create · shop.tools.post · {MANUAL}",
    ]


PASSED = dict(setup="passed", call="passed", teardown="passed")


@pytest.mark.parametrize(
    ("phases", "exit_code", "expected"),
    [
        ([PASSED, PASSED], 0, ("passed", False)),
        ([PASSED, dict(PASSED, call="skipped")], 0, ("skipped", False)),
        ([PASSED, dict(PASSED, call="xfail")], 0, ("skipped", False)),
        ([PASSED, dict(setup="skipped", teardown="passed")], 0, ("skipped", False)),
        ([PASSED], 0, ("not_executed", False)),
        ([], 5, ("not_executed", False)),
        ([PASSED, PASSED], 2, ("not_executed", False)),
        ([PASSED, dict(PASSED, teardown="failed")], 1, ("fixture_error", False)),
        ([PASSED, dict(setup="failed", teardown="passed")], 1, ("fixture_error", False)),
        ([PASSED, dict(PASSED, call="failed")], 1, ("failed", True)),
        ([dict(PASSED, teardown="failed"), dict(PASSED, call="failed")], 1, ("failed", True)),
        ([PASSED, PASSED], 1, ("failed", True)),
    ],
)
@pytest.mark.parametrize("changed", [False, True])
def test_status_of_the_host_run(phases, exit_code, expected, changed):
    packet = SimpleNamespace(
        phases={f"node-{i}": p for i, p in enumerate(phases, 1)},
        diagnostics=["pytest_exit_changed"] if changed else [],
        pytest_exit_code=exit_code,
    )
    job = dict(bindings=[dict(node=f"node-{i}", case_id=f"case-{i}") for i in (1, 2)])
    assert runner._execution(packet, job) == (("failed", True) if changed else expected)
    packet.phases["node-3"] = PASSED
    with pytest.raises(InvalidEvidenceError, match="Unexpected test identity"):
        runner._execution(packet, job)


def replay(monkeypatch, edit=lambda packet: None):
    """Run the host once. Every later run gets the same packet and run identity."""
    launch, seen = runner._launch, []

    def once(*args):
        if not seen:
            seen.append(launch(*args))
            edit(seen[0])
        return seen[0].model_copy(deep=True)

    monkeypatch.setattr(runner, "_launch", once)
    monkeypatch.setattr(runner, "uuid4", lambda: SimpleNamespace(hex="run-1"))


def run(code):
    """Return the output, the sealed files, the manifest and the page of one more run."""
    before = set(Path(".redcell/runs").glob("*/refund"))
    output = invoke("test", code=code)
    (suite,) = set(Path(".redcell/runs").glob("*/refund")) - before
    folder = suite.parent
    files = {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    page = files.pop("report.html", b"").decode()
    manifest = json.loads(files.pop("manifest.json", b"{}"))
    # The page shows the explanation. Nothing else may depend on it.
    for key in ("execution_id", "report_sha256"):
        manifest.pop(key, None)
    return output, files, manifest, page


@pytest.mark.parametrize(
    ("spec", "host", "code"),
    [
        pytest.param(WIRING, HOST, 0, id="clean"),
        pytest.param(WIRING, HOST.replace('{"ref":ref}', '{"ref":None}'), 3, id="gap"),
        pytest.param(WIRING, HOST.replace("shop.post(order)", "dict(ref=0)"), 1, id="violated"),
        pytest.param(WIRING.replace('"shop"', '"absent"'), HOST, 3, id="no-session"),
    ],
)
def test_changed_explanation_cannot_change_evidence(tmp_path, monkeypatch, spec, host, code):
    host = host.replace('assert value["ref"]==shop.rows[-1]["id"]', "assert value")
    project(tmp_path, monkeypatch, spec=spec, host=host)
    replay(monkeypatch)
    output, files, manifest, page = run(code)
    monkeypatch.setattr(runner, "_wiring_notes", lambda *args: ("REPLACED",))
    other_output, other_files, other_manifest, other_page = run(code)
    assert "REPLACED" in other_output and "REPLACED" not in output
    assert files == other_files and manifest == other_manifest
    if spec == WIRING:
        assert {"refund/observations.json", "refund/review.json"} <= files.keys()
        assert manifest["exit_code"] == code and manifest["suites"]["refund"]["coverage"]
        assert "REPLACED" in other_page and "REPLACED" not in page


@pytest.mark.parametrize(
    ("field", "message"), [("node", "Unexpected binding"), ("case_id", "Unknown case binding")]
)
def test_observation_of_an_unknown_test_is_refused(tmp_path, monkeypatch, field, message):
    project(tmp_path, monkeypatch)
    replay(monkeypatch, lambda packet: packet.sessions[0].update({field: "absent"}))
    output, files, manifest, _ = run(4)
    assert message in output
    assert files.keys() == {"refund/expectations.json"} and not manifest
