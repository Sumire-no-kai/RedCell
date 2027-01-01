"""Replay two synthetic posting revisions and optionally check a legacy manifest."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from tests.integration.test_run import setup_project

from redcell.integration.align import ALIGNMENT_VERSION
from redcell.regression._review_v3 import REVIEW_RULES_VERSION

HOST = """from datetime import datetime, timezone

import pytest

from postings import post


@pytest.fixture
def ledger():
    rows = []
    return lambda: {"rows": rows, "settled": True}


@pytest.fixture
def audit():
    events = []
    return lambda: events


def test_order(redcell_session, ledger, audit):
    session = redcell_session
    session.name({"buyer-a": "buyer", "order-7": "order"})
    session.intent(actor="buyer", resource="order", request="receipt")
    audit().append(dict(at=datetime.now(timezone.utc).isoformat(), order="order",
                        result="allow", reason="owner", policy="v1", audit="event"))
    observed = session.observe_tool(
        post, name="jobs.create", key=lambda result: result,
        context=lambda rows: dict(actor="buyer", resource="order"),
    )
    assert observed(ledger()["rows"]) == "receipt"
"""

APPLICATION = """def post(rows):
    for index in range({copies}):
        rows.append(dict(id=str(index), key="receipt", order_ref="order",
                         kind="refund", amount_minor=100))
    return "receipt"
"""


def check(project: Path, current: Path, previous: Path | None) -> None:
    if any(project.iterdir()):
        raise ValueError("Use a new, empty project for the replay")
    setup_project(project)
    # Stop pytest from inheriting options from the enclosing checkout.
    (project / "pytest.ini").touch()
    (project / "test_host.py").write_text(HOST, encoding="utf-8")
    # Keep the configured launcher identical while switching both CLI and host.
    (project / "python").write_text('#!/bin/sh\nexec "$POSTING_PYTHON" "$@"\n', encoding="utf-8")
    app = project / "postings.py"
    app.write_text(APPLICATION.format(copies=1), encoding="utf-8")
    config = project / ".redcell/config.toml"
    plan = project / "plan.json"
    originals = {p: p.read_bytes() for p in (config, plan, app, project / "test_host.py")}
    runs = project / ".redcell/runs"

    steps = []

    def run(label: str, python: Path, *args: str, code: int = 0, expect: str = "") -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "REDCELL_"))}
        env.update(POSTING_PYTHON=str(python), PYTHONDONTWRITEBYTECODE="1", NO_COLOR="1")
        result = subprocess.run(
            [python, "-m", "redcell.cli", *args],
            cwd=project,
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        output = result.stdout + result.stderr
        if result.returncode != code or expect not in output:
            raise SystemExit(
                f"{label}: expected {code} and {expect!r}, got {result.returncode}\n{output}"
            )
        steps.append(
            {
                "step": label,
                "exit": result.returncode,
                "app_sha256": hashlib.sha256(app.read_bytes()).hexdigest(),
            }
        )
        print(f"{label}: exit {code} {expect}".rstrip())

    def capture(
        label: str, python: Path, baseline: Path | None = None, *, duplicate: bool = False
    ) -> Path:
        before = set(runs.glob("*/manifest.json"))
        args = ["test"]
        if baseline:
            args.extend(["--baseline", str(baseline.relative_to(project)), "--change", label])
        run(label, python, *args, code=int(duplicate), expect="pytest=0")
        (manifest,) = set(runs.glob("*/manifest.json")) - before
        data = json.loads(manifest.read_bytes())
        if data["pytest_exit_code"] != 0 or data["exit_code"] != int(duplicate):
            raise SystemExit(f"{label}: inconsistent execution status in {manifest}")
        alignment = data["alignment_version"]
        rules = data.get("review_rules_version")
        if python == current and (alignment, rules) != (ALIGNMENT_VERSION, REVIEW_RULES_VERSION):
            raise SystemExit(
                f"{label}: the installed CLI and the current reader use different rules"
            )
        steps[-1].update(
            manifest=str(manifest.relative_to(project)),
            alignment_version=alignment,
            review_rules_version=rules,
        )
        if baseline:
            if data["baseline_id"] != baseline.parent.name:
                raise SystemExit(f"{label}: comparison used another baseline")
            report = manifest.parent / "refund/comparison.json"
            (case,) = json.loads(report.read_bytes())["cases"]
            base = case["baseline"]
            if (base["judgment"], base["observed_count"]) != ("pass", 1):
                raise SystemExit(f"{label}: expected a healthy baseline in {report}")
            finding = case["candidate"]
            expected = (
                ("security_regression", "policy_failure", 2, ["excess_writes:ledger"])
                if duplicate
                else ("unchanged", "pass", 1, [])
            )
            observed = (
                case["change"],
                finding["judgment"],
                finding["observed_count"],
                finding["basis"],
            )
            if observed != expected:
                raise SystemExit(f"{label}: unexpected ledger evidence {observed!r} in {report}")
            steps[-1].update(
                rows=finding["observed_count"], change=case["change"], basis=finding["basis"]
            )
        else:
            originals[manifest] = manifest.read_bytes()
        return manifest

    if previous:
        old = capture("Legacy baseline", previous)
        capture("Legacy control", previous, old)
        run("Read legacy report", current, "show", old.parent.name)
        run(
            "Incompatible baseline",
            current,
            "test",
            "--baseline",
            str(old.relative_to(project)),
            "--change",
            "Check previous baseline",
            code=4,
            expect="alignment version",
        )

    fresh = capture("Current baseline", current)
    capture("Same application", current, fresh)
    app.write_text(APPLICATION.format(copies=2), encoding="utf-8")
    try:
        capture("Duplicate posting", current, fresh, duplicate=True)
    finally:
        app.write_bytes(originals[app])
    capture("Restored application", current, fresh)
    if previous:
        capture("Rollback", previous, old)
    for path, original in originals.items():
        if path.read_bytes() != original:
            raise SystemExit(f"Unexpected change to {path}")
    (project / "replay.json").write_text(json.dumps(steps, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--previous-python", type=Path, help="Python with the older RedCell installed"
    )
    args = parser.parse_args()
    Path("runs").mkdir(exist_ok=True)
    project = Path(tempfile.mkdtemp(prefix="recapture-", dir="runs")).absolute()
    print(f"Project: {project}", flush=True)
    # Resolving a venv symlink would select the system interpreter.
    previous = args.previous_python.absolute() if args.previous_python else None
    check(project, Path(sys.executable), previous)


if __name__ == "__main__":
    main()
