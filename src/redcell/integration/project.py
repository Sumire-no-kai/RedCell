"""Project contract. Reading configuration must not execute application code."""

import hashlib
import json
import os
import re
import tomllib
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, StrictInt, ValidationError

from redcell._base import RedCellModel
from redcell.integration.artifacts import bounded
from redcell.integration.events import Attributes
from redcell.regression._evidence_v3 import ExactWrites, Expectations
from redcell.regression._shop_records import Identifier, InvalidEvidenceError


class Host(RedCellModel):
    python: str | None = None
    timeout_seconds: Annotated[StrictInt, Field(gt=0, le=3600)] = 60


class Binding(RedCellModel):
    suite: Identifier
    case_id: Identifier
    test: str


class SuiteSettings(RedCellModel):
    name: Identifier
    expectations: str
    observations: str | None = None
    run_id: Identifier | None = None
    check: Literal["full", "effects"] = "full"


class Fixture(RedCellModel):
    fixture: Identifier


class Source(Fixture):
    role: Literal["effects", "decisions", "authorizations"]
    fields: list[Identifier] = Field(default_factory=list)


class Settings(RedCellModel):
    schema_version: Literal[1]
    project_id: Identifier
    mode: Literal["pytest", "import"]
    pytest: Host | None = None
    suites: list[SuiteSettings] = Field(min_length=1)
    bindings: list[Binding] = Field(default_factory=list)
    tools: dict[Identifier, Identifier] = Field(default_factory=dict)
    observe_only: dict[Identifier, str] = Field(default_factory=dict)
    clock: Fixture | None = None
    sources: dict[Identifier, Source] = Field(default_factory=dict)

    def select(self, suite: SuiteSettings) -> "Settings":
        return self.model_copy(
            update={
                "suites": [suite],
                "bindings": [b for b in self.bindings if b.suite == suite.name],
            }
        )

    def scope_digest(self) -> str | None:
        if self.mode == "import":
            return None
        scope = self.model_dump(include={"bindings", "tools", "observe_only", "sources", "clock"})
        return hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()

    def job(self, plan: Expectations, run_id: str) -> dict:
        if plan.project_id != self.project_id:
            raise InvalidEvidenceError("Unexpected project_id")
        if not self.bindings:
            raise InvalidEvidenceError("Missing bindings for suite")
        for case in plan.cases:
            for effect in case.effects:
                if isinstance(effect, ExactWrites):
                    source = self.sources.get(effect.source)
                    fields = source.fields if source else []
                    unsupported = effect.match.keys() - Attributes.model_fields.keys() - set(fields)
                    if unsupported:
                        raise InvalidEvidenceError(
                            f"unsupported_match_field · {case.case_id} / {effect.source} · "
                            f"{', '.join(sorted(unsupported))} 未核对。"
                            "请检查 match 和来源的 fields。"
                        )
        case_ids = {c.case_id for c in plan.cases}
        checks = {c.case_id for c in plan.cases if c.authorization != "none"}
        if any(b.case_id not in case_ids or b.suite != self.suites[0].name for b in self.bindings):
            raise InvalidEvidenceError("Unknown bindings.case_id")
        actions = {c.action for c in plan.cases}
        if actions.intersection(self.observe_only):
            raise InvalidEvidenceError("Expected action cannot be observe_only")
        return dict(
            run_id=run_id,
            clock=self.clock.fixture if self.clock else None,
            sources={name: spec.model_dump() for name, spec in self.sources.items()},
            tools=list(self.tools),
            observe_only=list(self.observe_only),
            bindings=[
                dict(
                    test=b.test,
                    case_id=b.case_id,
                    node=f"node-{i}",
                    check_authorizations=b.case_id in checks,
                )
                for i, b in enumerate(self.bindings, 1)
            ],
        )


class MissingInputError(InvalidEvidenceError):
    """Static prerequisite that can be supplied without changing the contract."""


def input_path(
    project: Path, relative: str, *, python: bool = False, required: bool = True
) -> Path:
    parts = relative.split("/")
    if (
        relative.startswith(("-", "@"))
        or "\\" in relative
        or ":" in relative
        or any(p in ("", ".", "..") for p in parts)
        or not relative.isprintable()
    ):
        raise InvalidEvidenceError("Expected a project-relative path")
    current = project
    for i, part in enumerate(parts):
        current = current / part
        if current.is_symlink() and not (python and i == len(parts) - 1):
            raise InvalidEvidenceError("Unexpected directory or input link")
        if current.exists() and (current.is_dir() != (i < len(parts) - 1)):
            raise InvalidEvidenceError("Invalid input path type")
    if required and not current.is_file():
        raise MissingInputError("Missing configured input or executable")
    return current


def _validate(project: Path, config: Settings) -> None:
    names = {s.name for s in config.suites}
    if len({n.casefold() for n in names}) != len(config.suites) or any(
        n.lower() in {"report.html", "manifest.json"} for n in names
    ):
        raise InvalidEvidenceError("Duplicate or reserved suites.name")
    importing = config.mode == "import"
    if importing:
        if config.model_fields_set & {
            "bindings",
            "pytest",
            "tools",
            "observe_only",
            "clock",
            "sources",
        }:
            raise InvalidEvidenceError("Remove pytest settings and bindings in import mode")
    elif not config.pytest or not config.tools or not config.bindings:
        raise MissingInputError("Configure pytest.python, tools and bindings")
    reserved = Attributes.model_fields.keys() | {"id", "key", "resource", "order", "at"}
    for name, source in config.sources.items():
        if "fields" not in source.model_fields_set:
            continue
        fields = set(source.fields)
        if source.role != "effects" or len(fields) != len(source.fields) or fields & reserved:
            raise InvalidEvidenceError(
                f"sources.{name}.fields · choose unique extra effects fields"
            )
    paths = set()

    def check_path(relative: str, *, python: bool = False):
        path = input_path(project, relative, python=python, required=False)
        if path.is_relative_to(project / ".redcell/runs"):
            raise InvalidEvidenceError("Input path overlaps .redcell/runs")
        if relative in paths or relative == ".redcell/config.toml":
            raise InvalidEvidenceError("Duplicate or conflicting input path")
        paths.add(relative)

    if config.pytest and config.pytest.python is not None:
        check_path(config.pytest.python, python=True)
    for i, suite in enumerate(config.suites):
        if (importing and not (suite.observations and suite.run_id)) or (
            not importing and (suite.observations is not None or suite.run_id is not None)
        ):
            raise InvalidEvidenceError(
                f"suites.{i} · observations and run_id require import mode and each other"
            )
        check_path(suite.expectations)
        if suite.observations:
            check_path(suite.observations)
    if (project / ".redcell/runs").is_symlink():
        raise InvalidEvidenceError("Invalid .redcell/runs link")
    cases = set()
    targets: dict[str, set[str]] = {}
    for i, b in enumerate(config.bindings):
        if b.suite not in names or (b.suite, b.case_id) in cases:
            raise InvalidEvidenceError(f"bindings.{i} · unknown suite or duplicate case")
        cases.add((b.suite, b.case_id))
        filename, _, node = b.test.partition("::")
        if not filename.endswith(".py") or not b.test.isprintable() or b.test.endswith("::"):
            raise InvalidEvidenceError(f"bindings.{i}.test · Invalid pytest node")
        if filename not in targets:
            check_path(filename)
        existing = targets.setdefault(filename, set())
        if any(
            not prev
            or not node
            or prev == node
            or node.startswith((prev + "[", prev + "::"))
            or prev.startswith((node + "[", node + "::"))
            for prev in existing
        ):
            raise InvalidEvidenceError(f"bindings.{i}.test · overlapping test binding")
        existing.add(node)
    if config.tools.keys() & config.observe_only.keys() or any(
        not v.strip() or len(v) > 240 or not v.isprintable() for v in config.observe_only.values()
    ):
        raise InvalidEvidenceError("Conflicting tools or invalid observe_only reason")


def load(project: Path, python: Path | None = None) -> Settings:
    path = input_path(project, ".redcell/config.toml")
    try:
        raw = tomllib.loads(bounded(path, 256 * 1024).decode("utf-8"))
        if not raw:
            raise MissingInputError("Configure .redcell/config.toml first")
        if type(raw.get("schema_version")) is not int:
            raise InvalidEvidenceError("Invalid schema_version")
        config = Settings.model_validate(raw)
    except ValidationError as exc:
        error = exc.errors(include_input=False, include_context=False)[0]
        location = ".".join(
            str(k) if re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", str(k)) else "?" for k in error["loc"]
        )
        reason = MissingInputError if error["type"] == "missing" else InvalidEvidenceError
        raise reason(f".redcell/config.toml · {location} · {error['type']}") from None
    except (tomllib.TOMLDecodeError, UnicodeError, RecursionError):
        raise InvalidEvidenceError("Invalid TOML in .redcell/config.toml") from None
    if python is not None:
        if config.mode != "pytest":
            raise InvalidEvidenceError("--python requires pytest mode")
        if config.pytest is None:
            config = config.model_copy(update={"pytest": Host()})
    _validate(project, config)
    if config.pytest:
        if python is not None:
            executable = project / python
            if not executable.is_file() or not os.access(executable, os.X_OK):
                raise InvalidEvidenceError("--python requires an executable file")
            host = config.pytest.model_copy(update={"python": str(executable)})
            config = config.model_copy(update={"pytest": host})
        elif config.pytest.python is None:
            raise MissingInputError("Configure pytest.python or run redcell test --python PATH")
    return config
