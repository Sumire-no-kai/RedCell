"""`redcell init`: starter files, never overwriting, and refusing unsafe paths (M3.4, A1)."""

import json
import os
import sys
import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner

from redcell.cli import app
from redcell.regression._evidence_v3 import Expectations
from redcell.scaffold import EXAMPLES, STARTER, Example, plan

ROOT = Path(__file__).resolve().parents[1]
DEFAULT = {
    ".redcell/config.toml",
    ".redcell/README.md",
    ".redcell/cases/expectations.json",
    ".redcell/examples/shopagent/guarded.py",
    ".redcell/examples/shopagent/run_guard.py",
    ".redcell/examples/shopagent/expectations-v2.json",
    ".redcell/examples/shopagent/refund_pytest.py",
    ".redcell/examples/shopagent/refund-v3.json",
    ".redcell/examples/shopagent/refund.toml",
}
ACCESS = {
    ".redcell/examples/access/expectations.json",
    ".redcell/examples/access/observations.json",
}


def init(project: Path, *extra: str):
    return CliRunner().invoke(app, ["init", str(project), *extra])


def files(project: Path) -> set[str]:
    return {p.relative_to(project).as_posix() for p in project.rglob("*") if p.is_file()}


def statuses(output: str) -> dict[str, str]:
    rows = {}
    for line in output.splitlines():
        if line.startswith(".redcell") or not line.strip() or line.startswith("Next:"):
            continue
        status, _, path = line.rpartition(" ")
        rows[path] = status.strip()
    return rows


def test_creates_the_starter_layout_from_the_examples(tmp_path):
    result = init(tmp_path)
    assert result.exit_code == 0, result.output
    assert files(tmp_path) == DEFAULT
    assert set(statuses(result.output).values()) == {"created"}
    for source, target in plan(Example.SHOPAGENT).items():
        assert (tmp_path / ".redcell" / target).read_bytes() == (
            ROOT / "examples" / source
        ).read_bytes()
    assert "Next: read" in result.output


@pytest.mark.parametrize(
    ("example", "expected"),
    [
        ("shopagent", DEFAULT),
        ("access", (DEFAULT - {p for p in DEFAULT if "shopagent" in p}) | ACCESS),
        ("all", DEFAULT | ACCESS),
        (
            "none",
            {".redcell/config.toml", ".redcell/README.md", ".redcell/cases/expectations.json"},
        ),
    ],
)
def test_example_choice(tmp_path, example, expected):
    assert init(tmp_path, "--example", example).exit_code == 0
    assert files(tmp_path) == expected


def test_a_second_run_keeps_everything_and_reports_edits(tmp_path):
    assert init(tmp_path).exit_code == 0
    readme = tmp_path / ".redcell" / "README.md"
    readme.write_text("my own notes\n")
    before = {p: (tmp_path / p).read_bytes() for p in files(tmp_path)}
    result = init(tmp_path)
    assert result.exit_code == 0, result.output
    rows = statuses(result.output)
    assert rows[".redcell/README.md"] == "kept (differs from the bundled template)"
    assert {k: v for k, v in rows.items() if k != ".redcell/README.md"} == {
        p: "kept" for p in DEFAULT - {".redcell/README.md"}
    }
    assert {p: (tmp_path / p).read_bytes() for p in files(tmp_path)} == before


def test_adding_an_example_later_keeps_the_existing_files(tmp_path):
    assert init(tmp_path).exit_code == 0
    result = init(tmp_path, "--example", "access")
    assert result.exit_code == 0
    rows = statuses(result.output)
    assert {rows[p] for p in ACCESS} == {"created"}
    assert files(tmp_path) == DEFAULT | ACCESS


def test_creates_a_missing_project_folder(tmp_path):
    assert init(tmp_path / "new" / "project").exit_code == 0
    assert files(tmp_path / "new" / "project") == DEFAULT


def _cases_is_a_file(project: Path) -> Path:
    (project / ".redcell").mkdir()
    (project / ".redcell" / "cases").write_text("not a folder")
    return project


def _target_is_a_folder(project: Path) -> Path:
    (project / ".redcell" / "README.md").mkdir(parents=True)
    return project


def _redcell_is_a_file(project: Path) -> Path:
    (project / ".redcell").write_text("not a folder")
    return project


def _project_is_a_file(project: Path) -> Path:
    path = project / "file"
    path.write_text("x")
    return path


@pytest.mark.parametrize(
    "arrange", [_cases_is_a_file, _target_is_a_folder, _redcell_is_a_file, _project_is_a_file]
)
def test_unsafe_paths_stop_before_anything_is_written(tmp_path, arrange):
    project = arrange(tmp_path)
    before = files(tmp_path)
    result = init(project)
    assert result.exit_code == 4
    assert "Refusing to write" in result.output
    assert files(tmp_path) == before


def test_symlinks_inside_the_starter_folder_are_refused(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    project = tmp_path / "project"
    (project / ".redcell").mkdir(parents=True)
    (project / ".redcell" / "examples").symlink_to(outside, target_is_directory=True)
    result = init(project)
    assert result.exit_code == 4
    assert list(outside.iterdir()) == []
    assert not (project / ".redcell" / "README.md").exists()


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX permissions")
def test_a_write_failure_is_reported(tmp_path):
    (tmp_path / ".redcell").mkdir()
    (tmp_path / ".redcell").chmod(0o500)
    try:
        result = init(tmp_path)
    finally:
        (tmp_path / ".redcell").chmod(0o700)
    assert result.exit_code == 3
    assert "Cannot write the starter files" in result.output


def test_every_template_is_packaged_from_the_examples_folder():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    included = config["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    sources = set(STARTER) | {s for group in EXAMPLES.values() for s in group}
    for source in sources:
        assert (ROOT / "examples" / source).is_file(), source
        top = source.split("/")[0]
        # Either the file itself or its whole folder is copied into redcell/_templates.
        assert (
            included.get(f"examples/{source}") == f"redcell/_templates/{source}"
            or included.get(f"examples/{top}") == f"redcell/_templates/{top}"
        ), source


def test_the_starter_expectations_are_valid_v3():
    data = json.loads((ROOT / "examples" / "starter" / "expectations.json").read_text())
    assert Expectations.model_validate(data).cases


def test_starter_config_is_inert_and_edits_survive(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert init(tmp_path).exit_code == 0
    config = Path(".redcell/config.toml")
    assert not tomllib.loads(config.read_text())
    assert CliRunner().invoke(app, ["doctor"]).exit_code == 3
    assert CliRunner().invoke(app, ["test"]).exit_code == 4
    assert not Path(".redcell/runs").exists()
    config.write_text('project_id="local"')
    assert init(tmp_path).exit_code == 0 and config.read_text() == 'project_id="local"'
