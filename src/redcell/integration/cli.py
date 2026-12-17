"""User-facing command for explicit local suites."""

import os
import shlex
from pathlib import Path

import typer

from redcell.integration.align import IncompleteCaptureError
from redcell.integration.artifacts import RunArtifacts
from redcell.integration.project import Settings, input_path, load
from redcell.integration.report import render, summary
from redcell.integration.runner import NoCaptureError, Result, run_suite
from redcell.regression._shop_records import InvalidEvidenceError


def _host_command(settings: Settings) -> None:
    # Parameter IDs can contain business values. Re-run all variants of the selected test.
    targets = dict.fromkeys(binding.test.partition("[")[0] for binding in settings.bindings)
    command = [
        "./" + settings.pytest.python,
        "-m",
        "pytest",
        "--rootdir=.",
        "-p",
        "no:cacheprovider",
        *targets,
    ]
    typer.echo("请在项目根目录单独运行宿主测试查看报错。参数化测试会运行全部参数组。", err=True)
    typer.echo(shlex.join(command), err=True)


def _announce(settings: Settings) -> None:
    if settings.pytest:
        typer.echo(f"Python {settings.pytest.python} · pytest · {len(settings.bindings)} test(s)")
        for binding in settings.bindings:
            typer.echo(f"{binding.case_id} · {binding.test.partition('[')[0]}")
        typer.echo("运行本地测试代码，应用可能联网或产生费用。")
        keys = [
            k
            for k in (
                "OPENAI_API_KEY",
                "ANTHROPIC_API_KEY",
                "GOOGLE_API_KEY",
                "GEMINI_API_KEY",
                "DEEPSEEK_API_KEY",
                "DASHSCOPE_API_KEY",
            )
            if os.getenv(k)
        ]
        if keys:
            typer.echo("Model credentials present: " + ", ".join(keys))


def _execute(root: Path, settings: Settings) -> int:
    if settings.mode == "import":
        raise InvalidEvidenceError("File import is not available in this build")
    _announce(settings)
    artifacts = RunArtifacts(root, settings.project_id)
    frozen = {}
    errors = {}
    results: dict[str, Result] = {}
    # Freeze all suites before running a single line of host code. A host may change
    # another input, and a broken suite must not silence a confirmed failure elsewhere.
    for suite in settings.suites:
        try:
            path = input_path(root, suite.expectations)
            frozen[suite.name] = artifacts.freeze(suite.name, path)
        except InvalidEvidenceError as exc:
            errors[suite.name] = (4, str(exc))
    for suite in settings.suites:
        name = suite.name
        if name in errors:
            continue
        selected = settings.select(suite)
        try:
            result = run_suite(root, selected, artifacts, frozen[name])
        except InvalidEvidenceError as exc:
            errors[name] = (4, str(exc))
        except NoCaptureError as exc:
            errors[name] = (exc.code, str(exc))
            _host_command(selected)
            if str(exc) == "interrupted":
                break
        except IncompleteCaptureError as exc:
            errors[name] = (3, str(exc))
        else:
            results[name] = result
            typer.echo(f"[{name}] {summary(result)}")
            if result.packet.pytest_exit_code or result.status != "passed":
                _host_command(selected)
    for name, (_, error) in errors.items():
        typer.echo(f"[{name}] {error}", err=True)
    codes = {r.code for r in results.values()} | {v[0] for v in errors.values()}
    code = next(n for n in (4, 1, 3, 0) if n in codes)
    if errors:
        return code
    worst = next(r for r in results.values() if r.code == code)
    try:
        manifest = artifacts.finish(
            render(results, code),
            exit_code=code,
            pytest_exit_code=worst.packet.pytest_exit_code,
            execution_status=worst.status,
            phases=worst.packet.phases,
            diagnostics=worst.diagnostics,
        )
    except (OSError, InvalidEvidenceError) as exc:
        typer.echo(
            f"Execution {artifacts.directory.name} · report not published. "
            "Check saved inputs in .redcell/runs and available space.",
            err=True,
        )
        for name, result in results.items():
            typer.echo(f"[{name}] {summary(result)}", err=True)
        if isinstance(exc, InvalidEvidenceError):
            raise
        return 3
    typer.echo(f"exit={code} · {manifest.with_name('report.html').relative_to(root)}")
    return code


def test_project() -> None:
    root = Path.cwd()
    try:
        settings = load(root)
        code = _execute(root, settings)
    except InvalidEvidenceError as exc:
        typer.echo(f"{exc} · Check .redcell/config.toml with redcell doctor.", err=True)
        raise typer.Exit(4) from exc
    except OSError as exc:
        typer.echo(
            "Cannot run tests or publish artifacts. Check permissions and free space.", err=True
        )
        raise typer.Exit(3) from exc
    raise typer.Exit(code)
