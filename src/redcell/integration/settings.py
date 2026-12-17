"""Minimal, explicit single-suite input for the pytest path. No discovery or imports."""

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
    python: str
    timeout_seconds: Annotated[StrictInt, Field(gt=0, le=3600)] = 60


class Binding(RedCellModel):
    suite: Identifier
    case_id: Identifier
    test: str


class SuiteSettings(RedCellModel):
    name: Identifier
    expectations: str
    check: Literal["full", "effects"] = "full"


class Fixture(RedCellModel):
    fixture: Identifier


class Source(Fixture):
    role: Literal["effects", "decisions"]


class Settings(RedCellModel):
    schema_version: Literal[1]
    project_id: Identifier
    mode: Literal["pytest"]
    pytest: Host
    suites: list[SuiteSettings] = Field(min_length=1, max_length=1)
    bindings: list[Binding] = Field(min_length=1)
    tools: dict[Identifier, Identifier]
    observe_only: dict[Identifier, str] = Field(default_factory=dict)
    clock: Fixture | None = None
    sources: dict[Identifier, Source]

    def job(self, plan: Expectations, run_id: str) -> dict:
        for case in plan.cases:
            for effect in case.effects:
                if isinstance(effect, ExactWrites):
                    unsupported = effect.match.keys() - Attributes.model_fields.keys()
                    if unsupported:
                        raise InvalidEvidenceError(
                            f"unsupported_match_field · {case.case_id} / {effect.source} · "
                            f"{', '.join(sorted(unsupported))} 未核对。"
                            "请检查 match 字段，当前采集器无法核对这些字段。"
                        )
        case_ids = {c.case_id for c in plan.cases}
        if any(b.case_id not in case_ids or b.suite != self.suites[0].name for b in self.bindings):
            raise InvalidEvidenceError("Unknown case binding")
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
                dict(test=b.test, case_id=b.case_id, node=f"node-{i}")
                for i, b in enumerate(self.bindings, 1)
            ],
        )


def _path(project: Path, relative: str, *, python: bool = False) -> Path:
    parts = relative.split("/")
    if (
        not relative
        or relative.startswith(("-", "@"))
        or "\\" in relative
        or ":" in relative
        or any(p in ("", ".", "..") for p in parts)
        or any(ord(c) < 32 for c in relative)
    ):
        raise InvalidEvidenceError("Expected a project-relative path")
    current = project
    for i, part in enumerate(parts):
        current = current / part
        # Virtual environments commonly symlink the interpreter itself.
        if current.is_symlink() and not (python and i == len(parts) - 1):
            raise InvalidEvidenceError("Unexpected directory or input link")
    if not current.is_file():
        raise InvalidEvidenceError("Missing configured input or executable")
    return current


def load(project: Path) -> Settings:
    path = _path(project, ".redcell/config.toml")
    try:
        raw = tomllib.loads(bounded(path, 256 * 1024).decode("utf-8"))
        if type(raw.get("schema_version")) is not int:
            raise InvalidEvidenceError("Invalid schema_version")
        config = Settings.model_validate(raw)
    except (tomllib.TOMLDecodeError, UnicodeError, ValidationError, RecursionError):
        raise InvalidEvidenceError(
            "Invalid .redcell/config.toml for a single pytest suite"
        ) from None
    _path(project, config.pytest.python, python=True)
    _path(project, config.suites[0].expectations)
    if len({b.case_id for b in config.bindings}) != len(config.bindings) or (
        len({b.test for b in config.bindings}) != len(config.bindings)
    ):
        raise InvalidEvidenceError("Duplicate case or test binding")
    for binding in config.bindings:
        filename = binding.test.split("::", 1)[0]
        if not filename.endswith(".py") or any(ord(c) < 32 for c in binding.test):
            raise InvalidEvidenceError("Invalid pytest node")
        _path(project, filename)
    if config.tools.keys() & config.observe_only.keys() or any(
        not v.strip() or len(v) > 240 or not v.isprintable() for v in config.observe_only.values()
    ):
        raise InvalidEvidenceError("Conflicting tools or invalid observe_only reason")
    return config
