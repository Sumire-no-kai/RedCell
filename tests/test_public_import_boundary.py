"""The public Guard and evidence-review modules must load without the research runtime."""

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


@pytest.mark.parametrize("module", ["redcell.guard", "redcell.shop_review"])
def test_public_module_does_not_load_research_runtime(module: str) -> None:
    loaded = _loaded_after_import(module)
    assert module in loaded
    unexpected = [
        name for name in loaded if any(name == f or name.startswith(f + ".") for f in FORBIDDEN)
    ]
    assert unexpected == []


def test_refund_module_keeps_existing_evidence_imports() -> None:
    from redcell.regression import refund_evidence, refunds

    for name in refund_evidence.__dict__:
        if name[0].isupper() and name in refunds.__all__:
            assert getattr(refunds, name) is getattr(refund_evidence, name)
    assert {"RefundRun", "RefundCaseResult", "CaseJudgment", "run_refund_suite"} <= set(
        refunds.__all__
    )
