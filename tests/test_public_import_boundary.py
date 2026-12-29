"""The public Guard and evidence-review modules must load without the research runtime."""

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

import redcell

SOURCE_ROOT = Path(redcell.__file__).resolve().parents[1]
# The bundled simulator, model clients and their HTTP, storage and template dependencies.
FORBIDDEN = (
    "redcell.arena",
    "redcell.llm",
    "httpx",
    "sqlalchemy",
    "jinja2",
    "structlog",
)


def _loaded_after_import(module: str) -> list[str]:
    # A fresh interpreter, because this test process has already imported most of the package.
    script = (
        f"import importlib, json, sys; importlib.import_module({module!r}); "
        "print(json.dumps(sorted(sys.modules)))"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True, cwd=SOURCE_ROOT
    )
    return json.loads(completed.stdout)


@pytest.mark.parametrize(
    "module",
    [
        "redcell.guard",
        "redcell.shop_review",
        "redcell.integration.align",
        "redcell.integration.artifacts",
        "redcell.integration.history",
        "redcell.integration.runner",
    ],
)
def test_public_module_does_not_load_research_runtime(module: str) -> None:
    loaded = _loaded_after_import(module)
    assert module in loaded
    unexpected = [
        name for name in loaded if any(name == f or name.startswith(f + ".") for f in FORBIDDEN)
    ]
    assert unexpected == []


def test_cli_startup_does_not_load_modules_only_experiment_commands_use() -> None:
    loaded = _loaded_after_import("redcell.cli")
    experiment_only = {
        "redcell.attacker_control",
        "redcell.controller_controls",
        "redcell.feedback_run",
        "redcell.gate_analysis",
        "redcell.gate_billing_evidence",
        "redcell.gate_plan",
        "redcell.gate_preflight",
        "redcell.gate_report",
        "redcell.gate_runner",
        "redcell.gate_validation",
        "redcell.golden",
        "redcell.live_conversation",
        "redcell.orchestrator",
        "redcell.storage",
        "redcell.utility_confirmation",
        "redcell.validator",
        "sqlalchemy",
    }
    assert "redcell.cli" in loaded
    assert experiment_only.isdisjoint(loaded)


def test_refund_module_keeps_existing_evidence_imports() -> None:
    from redcell.regression import refund_evidence, refunds

    for name in refund_evidence.__dict__:
        if name[0].isupper() and name in refunds.__all__:
            assert getattr(refunds, name) is getattr(refund_evidence, name)
    assert {"RefundRun", "RefundCaseResult", "CaseJudgment", "run_refund_suite"} <= set(
        refunds.__all__
    )


def test_host_package_imports_only_pytest_and_stdlib():
    package = SOURCE_ROOT / "redcell/_capture/redcell_capture"
    assert (package / "export.py").is_file()
    allowed = sys.stdlib_module_names | {"pytest"}
    for source in package.rglob("*.py"):
        for node in ast.walk(ast.parse(source.read_text())):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.partition(".")[0] in allowed
            elif isinstance(node, ast.ImportFrom) and not node.level:
                assert node.module.partition(".")[0] in allowed


def test_plugin_loads_without_application_or_redcell_dependencies(tmp_path):
    capture = SOURCE_ROOT / "redcell/_capture"
    script = """
import sys
import pytest
sys.path.insert(0,sys.argv[1])
import redcell_capture.pytest_plugin
assert not any(m in sys.modules for m in ("redcell","pydantic","sqlalchemy"))
"""
    subprocess.run([sys.executable, "-I", "-c", script, str(capture)], check=True, cwd=tmp_path)
