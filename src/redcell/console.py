"""Shared input and output handling for CLI entry points."""

from __future__ import annotations

import sys
from collections.abc import Iterable
from pathlib import Path
from typing import TextIO

import typer


def _file_key(path: Path) -> Path | tuple[int, int]:
    # Existing hard links can have different resolved names but share a file.
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return path.resolve()
    return info.st_dev, info.st_ino


def check_output_paths(inputs: Iterable[Path | None], *outputs: Path | None) -> None:
    """Allow repeated inputs, but never write to an input or reuse an output."""
    if not any(outputs):
        return
    try:
        sources = {_file_key(path) for path in inputs if path is not None}
        targets = [_file_key(path) for path in outputs if path is not None]
    except (OSError, RuntimeError) as exc:
        typer.echo("Cannot resolve the input or output paths.", err=True)
        raise typer.Exit(4) from exc
    if sources.intersection(targets) or len(set(targets)) != len(targets):
        typer.echo("Each output path must differ from the inputs and other outputs.", err=True)
        raise typer.Exit(4)


def ensure_utf8_output(*streams: TextIO) -> None:
    """Keep Unicode status output usable under legacy Windows code pages."""
    selected = streams or (sys.stdout, sys.stderr)
    probe = "RedCell —— 授权测试"
    for stream in selected:
        encoding = getattr(stream, "encoding", None)
        reconfigure = getattr(stream, "reconfigure", None)
        if not encoding or reconfigure is None:
            continue
        try:
            probe.encode(encoding)
        except (LookupError, UnicodeEncodeError):
            reconfigure(encoding="utf-8", errors="replace")
