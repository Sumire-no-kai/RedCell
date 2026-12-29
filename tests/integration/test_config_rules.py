"""Every rule of the project contract, its exact message, and which rule is reported first."""

import tomllib
from copy import deepcopy
from itertools import combinations

import pytest

from redcell.integration.project import MissingInputError, Settings, _validate
from redcell.shop_review import InvalidEvidenceError
from tests.integration.test_wiring_config import BASE, WIRING

DECLARED = tomllib.loads(BASE + WIRING)["bindings"][0]["wiring"]
LOOKUP = dict(fixture="shop", patch="tools.find", resource_arg="order", actor_arg="user")
DUPLICATE = dict(LOOKUP, patch="tools.post")

NAMES = "Duplicate or reserved suites.name"
IMPORT = "Remove pytest settings and bindings in import mode"
TOOLS = "wiring requires a configured action in tools"
MISSING = "Configure pytest.python, tools and bindings"
FIELDS = "sources.ledger.fields · choose unique extra effects fields"
PATH = "Expected a project-relative path"
RUNS = "Input path overlaps .redcell/runs"
CONFLICT = "Duplicate or conflicting input path"
OBSERVATIONS = "suites.0 · observations and run_id require import mode and each other"
CASE = "bindings.0 · unknown suite or duplicate case"
TEST = "bindings.0.test · Invalid pytest node"
EXACT = "bindings.0.test · wiring requires an exact node ID"
UNKNOWN = "bindings.0.wiring · unknown tool name"
TWICE = "bindings.0.wiring · duplicate fixture and patch"
OVERLAPPING = "bindings.1.test · overlapping test binding"
REASON = "Conflicting tools or invalid observe_only reason"


def rejection(root, *edits):
    config = tomllib.loads(BASE)
    for edit in edits:
        edit(config)
    try:
        _validate(root, Settings.model_validate(config))
    except InvalidEvidenceError as error:
        return type(error), str(error)
    return None


def put(*path, value):
    def edit(config):
        node = config
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value

    return edit


def bind(*names):
    """Bind each test to a case of its own."""
    return put(
        "bindings",
        value=[dict(suite="refund", case_id=f"case-{i}", test=n) for i, n in enumerate(names)],
    )


def wired(test="test_host.py::test_order", **methods):
    def edit(config):
        binding = config["bindings"][0]
        binding["test"] = test
        binding.setdefault("wiring", deepcopy(DECLARED))["methods"].update(methods)

    return edit


def suite(name):
    return lambda config: config["suites"].append(dict(name=name, expectations="other.json"))


def imported(**extra):
    def edit(config):
        run = dict(name="refund", expectations="plan.json", observations="run.json", run_id="r")
        config.clear()
        config.update(schema_version=1, project_id="shop", mode="import", suites=[run], **extra)

    return edit


@pytest.mark.parametrize(
    "edit",
    [
        pytest.param(bind("test_a.py::test_x"), id="manual"),
        pytest.param(wired(), id="declared"),
        pytest.param(wired(**{"jobs.list": LOOKUP}), id="declared-lookup"),
        pytest.param(wired("test_a.py::TestX::test_y[1-a b]"), id="declared-parameter"),
        pytest.param(bind("a.py::test_x", "a.py::test_xy", "b.py"), id="similar-names"),
        pytest.param(bind("a.py::test_x[1]", "a.py::test_x[10]"), id="parameters"),
        pytest.param(bind("a.py::TestX::test_y", "a.py::TestXY::test_y"), id="classes"),
        pytest.param(suite("other"), id="suites"),
        pytest.param(put("sources", "ledger", "fields", value=["currency", "lot"]), id="fields"),
        pytest.param(put("observe_only", "jobs.list", value="x" * 240), id="longest-reason"),
        pytest.param(imported(), id="import"),
    ],
)
def test_valid_contract(tmp_path, edit):
    assert rejection(tmp_path, edit) is None


@pytest.mark.parametrize(
    ("message", "edits"),
    [
        (NAMES, [suite(n) for n in ("refund", "REFUND", "report.html", "Manifest.json")]),
        (
            IMPORT,
            [
                imported(bindings=[]),
                imported(pytest={}),
                imported(tools={}),
                imported(observe_only={}),
                imported(clock=None),
                imported(sources={}),
            ],
        ),
        (
            FIELDS,
            [
                *[
                    put("sources", "ledger", "fields", value=["currency", name])
                    for name in [
                        "currency",
                        "id",
                        "key",
                        "resource",
                        "order",
                        "at",
                        "kind",
                        "amount_minor",
                    ]
                ],
                put("sources", "ledger", value=dict(role="decisions", fixture="x", fields=[])),
            ],
        ),
        (PATH, [put("pytest", "python", value="../python"), bind("../test_a.py")]),
        (
            RUNS,
            [
                put("pytest", "python", value=".redcell/runs/python"),
                put("suites", 0, "expectations", value=".redcell/runs/plan.json"),
                bind(".redcell/runs/test_a.py"),
            ],
        ),
        (
            CONFLICT,
            [
                put("suites", 0, "expectations", value=".redcell/config.toml"),
                put("suites", 0, "expectations", value="python"),
                put("suites", 0, "expectations", value="test_host.py"),
            ],
        ),
        (
            OBSERVATIONS,
            [
                put("suites", 0, "observations", value="run.json"),
                put("suites", 0, "run_id", value="r"),
                lambda c: (imported()(c), c["suites"][0].pop("observations")),
                lambda c: (imported()(c), c["suites"][0].pop("run_id")),
            ],
        ),
        (CASE, [put("bindings", 0, "suite", value="absent")]),
        (
            CASE.replace("0", "1"),
            [lambda c: c["bindings"].append(dict(c["bindings"][0], test="b.py"))],
        ),
        (TEST, [bind("a.txt::test_x"), bind("a.py::"), bind("a.py::test_x\n")]),
        (
            EXACT,
            [
                wired("a.py"),
                wired("a.py::test-x"),
                wired("a.py::TestX::::test_x"),
                wired("a.py::[1]"),
                wired("a.py::test_x[1"),
                wired("a.py::test_x[1]y"),
            ],
        ),
        (UNKNOWN, [wired(unknown=LOOKUP)]),
        (TWICE, [wired(**{"jobs.list": DUPLICATE})]),
        (
            OVERLAPPING,
            [
                bind("a.py", "a.py"),
                bind("a.py", "a.py::test_x"),
                bind("a.py::test_x", "a.py"),
                bind("a.py::test_x", "a.py::test_x"),
                bind("a.py::test_x", "a.py::test_x[1]"),
                bind("a.py::test_x[1]", "a.py::test_x"),
                bind("a.py::TestX", "a.py::TestX::test_y"),
                bind("a.py::TestX::test_y", "a.py::TestX"),
            ],
        ),
        (
            REASON,
            [
                put("observe_only", "jobs.create", value="read only"),
                *[put("observe_only", "jobs.list", value=v) for v in (" ", "x" * 241, "a\nb")],
            ],
        ),
    ],
)
def test_rejection_names_the_rule(tmp_path, message, edits):
    assert [rejection(tmp_path, edit) for edit in edits] == [
        (InvalidEvidenceError, message) for _ in edits
    ]


@pytest.mark.parametrize("key", ["pytest", "tools", "bindings"])
def test_missing_section_can_still_be_supplied(tmp_path, key):
    assert rejection(tmp_path, lambda c: c.pop(key)) == (MissingInputError, MISSING)


# In the order in which they are reported. Any two of them can apply to one file.
ORDERED = {
    NAMES: suite("Refund"),
    TOOLS: lambda c: (wired()(c), c["tools"].clear()),
    MISSING: lambda c: c.pop("pytest"),
    FIELDS: put("sources", "ledger", "fields", value=["id"]),
    PATH: put("pytest", "python", value="../python"),
    OBSERVATIONS: put("suites", 0, "run_id", value="r"),
    CONFLICT: put("suites", 0, "expectations", value=".redcell/config.toml"),
    CASE: put("bindings", 0, "suite", value="absent"),
    TEST: put("bindings", 0, "test", value="test_host.txt"),
    EXACT: wired("test_host.py"),
    UNKNOWN: wired(unknown=LOOKUP),
    TWICE: wired(**{"jobs.list": DUPLICATE}),
    RUNS: put("bindings", 0, "test", value=".redcell/runs/test_host.py::test_order"),
    OVERLAPPING: lambda c: c["bindings"].append(
        dict(c["bindings"][0], suite="refund", case_id="next", wiring=None)
    ),
    REASON: put("observe_only", "jobs.create", value="read only"),
}


def test_first_rule_is_reported_when_two_apply(tmp_path):
    for (first, edit), (second, other) in combinations(ORDERED.items(), 2):
        # The later rule goes in first, because the earlier one may replace what it edited.
        _, message = rejection(tmp_path, other, edit)
        assert message == first, (first, second)


def test_bindings_are_checked_one_after_the_other(tmp_path):
    unknown_suite = dict(suite="absent", case_id="next", test="b.py")
    _, message = rejection(
        tmp_path, wired(unknown=LOOKUP), lambda c: c["bindings"].append(unknown_suite)
    )
    assert message == UNKNOWN


def test_linked_run_folder_is_refused_before_any_binding(tmp_path):
    (tmp_path / ".redcell").mkdir()
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / ".redcell/runs").symlink_to("../elsewhere")
    message = "Invalid .redcell/runs link"
    assert rejection(tmp_path, ORDERED[CASE])[1] == message
    assert rejection(tmp_path, ORDERED[CONFLICT])[1] == CONFLICT
