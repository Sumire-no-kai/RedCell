"""User-facing command for a single explicitly configured local pytest suite."""

import os
import shlex
from pathlib import Path

import typer

from redcell.integration.align import IncompleteCaptureError
from redcell.integration.report import render, summary
from redcell.integration.runner import NoCaptureError, run
from redcell.integration.settings import Settings, load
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


def test_project() -> None:
    """Run the configured local pytest suite and review independent business effects."""
    root = Path.cwd()
    if not (root / ".redcell/config.toml").is_file():
        typer.echo("Provide .redcell/config.toml and bind a local pytest test first.", err=True)
        raise typer.Exit(4)
    try:
        settings = load(root)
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
        result = run(root, settings)
        if result.packet.pytest_exit_code or result.status != "passed":
            _host_command(settings)
        try:
            manifest = result.publish(render(result))
        except (OSError, InvalidEvidenceError) as exc:
            typer.echo(
                f"Execution {result.artifacts.directory.name} · report not published. "
                "Check the saved inputs and available space.",
                err=True,
            )
            for case in result.review.cases:
                typer.echo(
                    f"{case.case_id} effect={case.effect} judgment={case.judgment}", err=True
                )
            if isinstance(exc, InvalidEvidenceError):
                raise
            raise typer.Exit(3) from exc
        typer.echo(summary(result))
    except InvalidEvidenceError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    except NoCaptureError as exc:
        typer.echo(str(exc), err=True)
        _host_command(settings)
        raise typer.Exit(exc.code) from exc
    except IncompleteCaptureError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(3) from exc
    except OSError as exc:
        typer.echo(
            "Cannot run tests or publish artifacts. Check permissions and free space.", err=True
        )
        raise typer.Exit(3) from exc
    typer.echo(str(manifest.with_name("report.html").relative_to(root)))
    raise typer.Exit(result.code)
