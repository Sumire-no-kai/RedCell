"""Project contract. Reading configuration must not execute application code."""

import hashlib
import json
import keyword
import os
import re
import tomllib
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, StrictInt, ValidationError, model_validator

from redcell._base import RedCellModel
from redcell.integration.artifacts import bounded
from redcell.integration.events import Attributes
from redcell.regression._evidence_v3 import ExactWrites, Expectations
from redcell.regression._shop_records import Identifier, InvalidEvidenceError


class Host(RedCellModel):
    python: str | None = None
    timeout_seconds: Annotated[StrictInt, Field(gt=0, le=3600)] = 60


def _public(value: str) -> str:
    if not value.isidentifier() or value.startswith("_") or keyword.iskeyword(value):
        raise ValueError("Expected a public identifier")
    return value


def _path(value: str) -> str:
    for segment in value.split("."):
        _public(segment)
    return value


PublicName = Annotated[str, AfterValidator(_public)]
StoredPath = Annotated[str, AfterValidator(_path)]


class FixtureValue(RedCellModel):
    fixture: PublicName
    path: StoredPath | None = None


class NamedValue(FixtureValue):
    name: Identifier


class IntentWiring(RedCellModel):
    actor: NamedValue
    resource: NamedValue
    request: FixtureValue


class MethodWiring(RedCellModel):
    fixture: PublicName
    patch: StoredPath
    resource_arg: PublicName
    actor_arg: PublicName | None = None
    actor_from: Literal["intent"] | None = None
    result_key: StoredPath | None = None

    @model_validator(mode="after")
    def caller(self) -> "MethodWiring":
        if (self.actor_arg is None) == (self.actor_from is None):
            raise ValueError("Choose either actor_arg or actor_from")
        return self


class Wiring(RedCellModel):
    intent: IntentWiring
    methods: dict[Identifier, MethodWiring] = Field(min_length=1)


class Binding(RedCellModel):
    suite: Identifier
    case_id: Identifier
    test: str
    wiring: Wiring | None = None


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
        # Preserve pre-wiring bytes, including clock=null and all other legacy defaults.
        for binding in scope["bindings"]:
            if binding["wiring"] is None:
                del binding["wiring"]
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
        actions = {c.case_id: c.action for c in plan.cases}
        if any(b.case_id not in actions or b.suite != self.suites[0].name for b in self.bindings):
            raise InvalidEvidenceError("Unknown bindings.case_id")
        if set(actions.values()).intersection(self.observe_only):
            raise InvalidEvidenceError("Expected action cannot be observe_only")
        cases = {case.case_id: case for case in plan.cases}
        bindings = []
        for i, b in enumerate(self.bindings, 1):
            entry = dict(test=b.test, case_id=b.case_id, node=f"node-{i}")
            if b.wiring is not None:
                case = cases[b.case_id]
                if case.action not in {self.tools.get(name) for name in b.wiring.methods}:
                    raise InvalidEvidenceError(f"{b.case_id} · wiring missing expected action")
                inherits = any(m.actor_from for m in b.wiring.methods.values())
                if inherits and (self.suites[0].check != "effects" or case.authorization != "none"):
                    raise InvalidEvidenceError(
                        f"{b.case_id} · actor_from requires effects + none · "
                        "请用 actor_arg 或手工接线。"
                    )
                entry["wiring"] = b.wiring.model_dump(exclude_none=True)
            bindings.append(entry)
        return dict(
            run_id=run_id,
            clock=self.clock.fixture if self.clock else None,
            sources={name: spec.model_dump() for name, spec in self.sources.items()},
            tools=list(self.tools),
            observe_only=list(self.observe_only),
            bindings=bindings,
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
    elif not config.tools and any(b.wiring for b in config.bindings):
        raise InvalidEvidenceError("wiring requires a configured action in tools")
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
        if b.wiring is not None:
            if (
                not node
                or not all(p.isidentifier() for p in node.partition("[")[0].split("::"))
                or ("[" in node and not node.endswith("]"))
            ):
                raise InvalidEvidenceError(f"bindings.{i}.test · wiring requires an exact node ID")
            methods = b.wiring.methods
            if methods.keys() - config.tools.keys() - config.observe_only.keys():
                raise InvalidEvidenceError(f"bindings.{i}.wiring · unknown tool name")
            if len({(m.fixture, m.patch) for m in methods.values()}) != len(methods):
                raise InvalidEvidenceError(f"bindings.{i}.wiring · duplicate fixture and patch")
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
        reason = (
            MissingInputError
            if error["type"] == "missing" and "wiring" not in error["loc"]
            else InvalidEvidenceError
        )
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
