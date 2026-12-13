"""The GitHub Actions job in docs/CI.md runs as written (M3.5, A5).

The job's shell steps are taken from the document and executed in order against two folders that
`redcell init` scaffolds, standing in for the base and pull request checkouts. The install step
is replaced by a `redcell` shim that runs the code under test.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

import redcell
from redcell.cli import app

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "CI.md"
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
TITLE = '"Refunds" $(touch pwned) `touch pwned` ' + "x" * 300


def job() -> str:
    (block,) = re.findall(r"```yaml\n(.*?)```", DOC.read_text(encoding="utf-8"), flags=re.S)
    return block


def steps(text: str) -> list[dict]:
    """Split the job into steps. Only the keys this document uses are read."""
    found = []
    for chunk in re.split(r"\n      - ", text.split("    steps:\n", 1)[1])[1:]:
        step: dict = {"env": {}}
        lines = chunk.splitlines()
        for i, line in enumerate(lines):
            key = line.strip().split(":", 1)[0]
            value = line.split(":", 1)[1].strip() if ":" in line else ""
            if key == "name" and i == 0:
                step["name"] = value
            elif key == "working-directory":
                step["cwd"] = value
            elif key == "run" and value == "|":
                body = [x[10:] for x in lines[i + 1 :] if x.startswith(" " * 10)]
                step["run"] = "\n".join(body)
            elif key == "run":
                step["run"] = value
            elif line.startswith("          ") and lines[i - 1].strip() == "env:":
                step["env"][key] = value
        found.append(step)
    return found


def job_env(text: str) -> dict[str, str]:
    block = text.split("    env:\n", 1)[1].split("    steps:", 1)[0]
    return dict(
        (k.strip(), v.strip())
        for k, v in (
            line.split(":", 1) for line in block.splitlines() if not line.strip().startswith("#")
        )
    )


def test_actions_are_pinned_like_the_project_workflow():
    pins = set(re.findall(r"uses: (\S+@\S+) # (\S+)", job()))
    assert len(pins) == 3
    ours = WORKFLOW.read_text(encoding="utf-8")
    for action, tag in pins:
        assert re.fullmatch(r"[\w-]+/[\w-]+@[0-9a-f]{40}", action)
        assert f"{action} # {tag}" in ours


@pytest.mark.skipif(shutil.which("bash") is None, reason="the job's steps are bash scripts")
def test_the_documented_job_runs_as_written(tmp_path):
    text = job()
    for side in ("baseline", "candidate"):
        result = CliRunner().invoke(app, ["init", str(tmp_path / side)])
        assert result.exit_code == 0, result.output
    # setup-python provides `python`, and the install step provides `redcell`.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, command in (("python", ""), ("redcell", " -m redcell.cli")):
        shim = bin_dir / name
        shim.write_text(f'#!/bin/sh\nexec "{sys.executable}"{command} "$@"\n', encoding="utf-8")
        shim.chmod(0o755)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "PYTHONPATH": str(Path(redcell.__file__).parents[1]),
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_RUN_ID": "4242",
        "LANG": "C.UTF-8",
        **job_env(text),
    }
    ran = []
    for step in steps(text):
        if "run" not in step or step["name"] == "Install RedCell":
            continue
        step_env = {
            k: TITLE if v == "${{ github.event.pull_request.title }}" else v
            for k, v in step["env"].items()
        }
        assert "${{" not in "".join(step_env.values()), step["name"]
        result = subprocess.run(
            ["bash", "-e", "-c", step["run"]],
            cwd=tmp_path / step.get("cwd", ""),
            env={**env, **step_env},
            capture_output=True,
            text=True,
        )
        ran.append((step["name"], result.returncode))
        if step["name"] != "Compare":
            assert result.returncode == 0, result.stderr
    # The example keeps one intentional failure, so the job fails with exit 1 by design.
    assert ran == [
        ("Run the base revision", 0),
        ("Run the pull request", 0),
        ("Compare", 1),
    ]
    report = json.loads((tmp_path / "comparison.json").read_text(encoding="utf-8"))
    assert report["verdict"] == "candidate_failure"
    assert report["baseline"]["run_id"] == "base-4242"
    # The title arrives as text: nothing in it ran, and it is cut to what --change accepts.
    assert report["intended_change"] == TITLE[:240]
    assert not any(tmp_path.rglob("pwned"))
    page = (tmp_path / "comparison.html").read_text(encoding="utf-8")
    assert 'data-verdict="candidate_failure"' in page
    assert 'data-case="missing" data-change="existing_failure"' in page
