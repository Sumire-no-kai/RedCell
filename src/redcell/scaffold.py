"""`redcell init`: copy the starter templates into a project without touching existing files.

The templates come from the repository's ``examples/`` folder. A built wheel carries them as
package data under ``redcell/_templates``. A source checkout reads ``examples/`` directly, so
there is one copy of every template.

Before writing anything, every target is checked. A directory that is a file, or a symlink
anywhere under ``.redcell``, aborts the run with nothing written. An existing file is never
replaced: it is reported as kept, and as differing when its bytes are not the template's.
"""

from dataclasses import dataclass
from enum import StrEnum
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path, PurePosixPath

ROOT = ".redcell"
PACKAGED = "_templates"


class Example(StrEnum):
    SHOPAGENT = "shopagent"
    ACCESS = "access"
    ALL = "all"
    NONE = "none"


# Template path (relative to the template root) -> target path (relative to .redcell).
STARTER = {
    "starter/README.md": "README.md",
    "starter/config.toml": "config.toml",
    "starter/expectations.json": "cases/expectations.json",
}
EXAMPLES = {
    Example.SHOPAGENT: {
        f"shopagent/{name}": f"examples/shopagent/{name}"
        for name in (
            "guarded.py",
            "run_guard.py",
            "expectations-v2.json",
            "refund_pytest.py",
            "refund-v3.json",
            "refund.toml",
        )
    },
    Example.ACCESS: {
        f"access/{name}": f"examples/access/{name}"
        for name in ("expectations.json", "observations.json")
    },
}


class ScaffoldError(Exception):
    """The project cannot be scaffolded safely. Nothing was written."""


class TemplatesUnavailableError(ScaffoldError):
    """Neither packaged templates nor a source checkout's examples were found."""


class Status(StrEnum):
    CREATED = "created"
    KEPT = "kept"
    DIFFERS = "kept (differs from the bundled template)"


@dataclass(frozen=True)
class Result:
    path: PurePosixPath
    status: Status


def template_root() -> Traversable:
    packaged = resources.files("redcell") / PACKAGED
    if packaged.is_dir():
        return packaged
    # A source checkout keeps the templates in the repository's examples/ folder.
    source = Path(__file__).resolve().parents[2] / "examples"
    if (source / "starter").is_dir():
        return source
    raise TemplatesUnavailableError("The starter templates are not installed")


def plan(example: Example) -> dict[str, str]:
    files = dict(STARTER)
    for kind in (Example.SHOPAGENT, Example.ACCESS):
        if example in (kind, Example.ALL):
            files.update(EXAMPLES[kind])
    return files


def _read(root: Traversable, relative: str) -> bytes:
    node = root
    for part in relative.split("/"):
        node = node / part
    if not node.is_file():
        raise TemplatesUnavailableError(f"Missing template {relative}")
    return node.read_bytes()


def _conflicts(project: Path, targets: list[str]) -> list[str]:
    """Paths that would make writing unsafe. Checked before anything is written."""
    if project.exists() and not project.is_dir():
        return [str(project)]
    base = project / ROOT
    directories = {base}
    for target in targets:
        directories.update(p for p in (base / target).parents if p == base or base in p.parents)
    problems = [d for d in sorted(directories) if d.is_symlink() or (d.exists() and not d.is_dir())]
    for target in targets:
        path = base / target
        if path.is_symlink() or (path.exists() and not path.is_file()):
            problems.append(path)
    return [str(p) for p in problems]


def scaffold(project: Path, example: Example = Example.SHOPAGENT) -> list[Result]:
    """Create the starter layout under ``project/.redcell`` and report each file's status."""
    root = template_root()
    files = plan(example)
    contents = {target: _read(root, source) for source, target in files.items()}
    problems = _conflicts(project, list(contents))
    if problems:
        raise ScaffoldError("Refusing to write: " + ", ".join(problems))
    results = []
    for target, data in contents.items():
        path = project / ROOT / target
        if path.exists():
            same = path.read_bytes() == data
            results.append(
                Result(PurePosixPath(ROOT, target), Status.KEPT if same else Status.DIFFERS)
            )
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        # Exclusive creation: a file that appeared since the check is never overwritten.
        with path.open("xb") as handle:
            handle.write(data)
        results.append(Result(PurePosixPath(ROOT, target), Status.CREATED))
    return results
