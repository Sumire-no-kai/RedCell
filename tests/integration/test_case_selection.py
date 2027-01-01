"""The exact bound tests run, and their parameters stay out of process metadata and exports."""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from redcell.integration import runner
from tests.integration.test_import import invoke, manifests
from tests.integration.test_run import setup_project

TRACE = """
import json, os, pathlib, sys
TRACE = pathlib.Path("trace.json")

@pytest.fixture
def traced(request):
    seen = json.loads(TRACE.read_text()) if TRACE.exists() else []
    seen.append(dict(node=request.node.nodeid, command=sys.orig_argv, own=os.environ["HOST_OWN"]))
    TRACE.write_text(json.dumps(seen))
    yield
    seen[-1]["cleaned"] = True
    TRACE.write_text(json.dumps(seen))
"""


@pytest.mark.parametrize("fail", [False, True])
def test_a_private_parameter_selects_its_case_and_stays_local(tmp_path, monkeypatch, fail):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOST_OWN", "PRIVATE-setting")
    setup_project(tmp_path, "allow")
    host = Path("test_host.py")
    marks = '@pytest.mark.parametrize("label", ["PRIVATE-one", "PRIVATE two"])\ndef test_order('
    text = host.read_text().replace("def test_order(", TRACE + "\n" + marks + "traced, label, ")
    host.write_text(text + ('    raise RuntimeError("PRIVATE-error")\n' if fail else ""))
    config = Path(".redcell/config.toml")
    node = "test_host.py::test_order"
    config.write_text(config.read_text().replace(f'"{node}"', f'"{node}[PRIVATE two]"'))

    output = invoke("test", code=1 if fail else 0)
    (seen,) = json.loads(Path("trace.json").read_text())
    assert seen["node"] == f"{node}[PRIVATE two]" and seen["cleaned"]
    # Host projects rely on their own settings, so those still reach their tests.
    assert seen["own"] == "PRIVATE-setting"
    assert "test_host.py::redcell-node-1" in seen["command"]
    files = [p for p in Path(".redcell/runs").rglob("*") if p.is_file()]
    assert manifests() and len(files) > 3
    for data in [json.dumps(seen["command"]).encode(), output.encode()]:
        assert b"PRIVATE" not in data
    assert not any(b"PRIVATE" in p.read_bytes() for p in files)


def test_an_unknown_parameter_is_refused_without_naming_it(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "allow")
    config = Path(".redcell/config.toml")
    config.write_text(config.read_text().replace("test_order", "test_order[PRIVATE-gone]"))
    output = invoke("test", code=4)
    assert "pytest target" in output and "PRIVATE" not in output


SUITE = """
import pytest

@pytest.mark.parametrize("n", ["1", "2", "a::b", "x y"])
def test_each(n):
    pass

class TestGroup:
    def test_inner(self):
        pass

    def test_other(self):
        pass
"""


def launch(project: Path, tests: list[str]) -> runner.Packet:
    settings = SimpleNamespace(
        pytest=SimpleNamespace(python=sys.executable, timeout_seconds=30),
        bindings=[SimpleNamespace(test=test) for test in tests],
    )
    bindings = [dict(test=t, case_id=f"c{i}", node=f"node-{i}") for i, t in enumerate(tests, 1)]
    job = dict(run_id="r1", clock=None, sources={}, tools=[], observe_only=[], bindings=bindings)
    return runner._launch(project, settings, job, project)


@pytest.mark.parametrize(
    "tests,diagnostics",
    [
        (["test_a.py::test_each[2]", "sub/test_b.py::TestGroup::test_inner"], []),
        (["test_a.py::test_each[a::b]", "test_a.py::test_each[x y]"], []),
        (["test_a.py::TestGroup::test_other", "test_a.py::test_each[1]"], []),
        (["test_one.py"], []),
        # Selecting a whole group is still reported instead of silently accepted.
        (["test_a.py::TestGroup"], ["binding_mismatch", "unbound_test"]),
    ],
)
def test_exactly_the_bound_tests_run(tmp_path, tests, diagnostics):
    (tmp_path / "sub").mkdir()
    for name in ("test_a.py", "sub/test_b.py"):
        (tmp_path / name).write_text(SUITE)
    (tmp_path / "test_one.py").write_text("def test_only():\n    pass\n")
    # An option from the test folder's own conftest is only known if that file loads first.
    (tmp_path / "sub/conftest.py").write_text(
        "def pytest_addoption(parser):\n    parser.addoption('--from-sub')\n"
    )
    if any(test.startswith("sub/") for test in tests):
        (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --from-sub=1\n")
    packet = launch(tmp_path, tests)
    assert packet.pytest_exit_code == 0
    assert set(packet.diagnostics) - {"binding_not_executed"} == set(diagnostics)
    if not diagnostics:
        assert sorted(packet.phases) == [f"node-{i}" for i in range(1, len(tests) + 1)]
        assert all(set(p.values()) == {"passed"} for p in packet.phases.values())


def test_a_test_path_from_the_hosts_own_options_is_still_reported(tmp_path, monkeypatch):
    (tmp_path / "test_a.py").write_text(SUITE)
    (tmp_path / "test_one.py").write_text("def test_only():\n    pass\n")
    monkeypatch.setitem(os.environ, "PYTEST_ADDOPTS", "test_one.py")
    packet = launch(tmp_path, ["test_a.py::test_each[1]", "test_a.py::test_each[2]"])
    assert set(packet.diagnostics) == {"binding_mismatch", "binding_not_executed", "unbound_test"}
    assert sorted(packet.phases) == ["node-1", "node-2"]


def test_a_failure_added_by_the_host_is_not_dropped(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    setup_project(tmp_path, "allow")
    Path("conftest.py").write_text(
        'def pytest_configure(config):\n    config.args.append("test_extra.py")\n'
    )
    Path("test_extra.py").write_text(
        "from pathlib import Path\n"
        'def test_extra():\n    Path("ran-extra").touch()\n    assert False\n'
    )

    output = invoke("test", code=1)
    assert "pytest=1" in output and Path("ran-extra").exists()


@pytest.mark.parametrize(
    "options,edit",
    [
        # Once the repeated file is dropped, its name alone no longer tells whose argument is left.
        ("test_a.py", "config.args[:] = dict.fromkeys(config.args)"),
        ("test_a.py", "pass"),
        ("", "config.args.reverse()"),
        ("", "config.args *= 2"),
        ("", 'config.args.insert(1, "test_a.py")'),
        ("", "config.args[:] = [str(config.rootpath / arg) for arg in config.args]"),
    ],
)
def test_host_arguments_select_what_plain_pytest_selects(tmp_path, monkeypatch, options, edit):
    """Versions of pytest differ on overlapping arguments, so pytest itself is the reference."""
    monkeypatch.setenv("PYTEST_ADDOPTS", options)
    (tmp_path / "conftest.py").write_text(
        f"def pytest_configure(config):\n    {edit}\n\n"
        "def pytest_runtest_call(item):\n"
        '    with open("ran", "a") as file:\n        file.write(item.nodeid + "\\n")\n'
    )
    (tmp_path / "test_a.py").write_text(
        "def test_bound():\n    pass\n\ndef test_failing():\n    assert False\n"
    )
    (tmp_path / "test_b.py").write_text("def test_only():\n    pass\n")
    tests, ran = ["test_a.py::test_bound", "test_b.py"], tmp_path / "ran"

    def executed() -> list[str]:
        nodes = ran.read_text().split() if ran.exists() else []
        ran.unlink(missing_ok=True)
        return nodes

    command = [sys.executable, "-m", "pytest", "--rootdir=.", "-p", "no:cacheprovider", *tests]
    expected = subprocess.run(command, cwd=tmp_path, capture_output=True).returncode, executed()
    if len(set(expected[1])) < len(expected[1]):
        expected = 4, []  # pytest 8 runs a repeated test twice. RedCell refuses it beforehand.
    try:
        code = launch(tmp_path, tests).pytest_exit_code
    except runner.NoCaptureError as exc:
        code = exc.code
    assert (code, executed()) == expected


@pytest.mark.parametrize("edit", ["config.args.clear()", 'config.args[0] = "test_a.py"'])
def test_a_bound_test_removed_by_the_host_is_refused_before_execution(tmp_path, edit):
    (tmp_path / "conftest.py").write_text(f"def pytest_configure(config):\n    {edit}\n")
    (tmp_path / "test_a.py").write_text(
        'from pathlib import Path\ndef test_only():\n    Path("ran-test").touch()\n'
    )

    with pytest.raises(runner.NoCaptureError) as exc:
        launch(tmp_path, ["test_a.py::test_only"])
    assert exc.value.code == 4
    assert not (tmp_path / "ran-test").exists()
