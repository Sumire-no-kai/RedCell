"""Static checks only: no subprocess, pytest collection or fixture invocation."""

import ast
import os
from dataclasses import dataclass
from pathlib import Path

from redcell.integration.artifacts import bounded, decode
from redcell.integration.project import MissingInputError, Settings, input_path, load
from redcell.regression._evidence_v3 import Expectations, Observations, Order
from redcell.regression._shop_records import InvalidEvidenceError


@dataclass(frozen=True)
class Issue:
    code: str
    severity: str
    location: str
    message: str
    next_step: str

    def __str__(self) -> str:
        return (
            f"{self.code} [{self.severity}] {self.location} · {self.message}"
            f" · next_step={self.next_step}"
        )


def _fixtures(project: Path, filename: str) -> set[str]:
    target = input_path(project, filename)
    declared = set()
    files = [target]
    for parent in target.parents:
        files.append(parent / "conftest.py")
        if parent == project:
            break
    for path in files:
        if not path.is_file():
            continue
        try:
            module = ast.parse(bounded(path, 1024 * 1024))
        except (SyntaxError, UnicodeError, RecursionError, ValueError):
            raise InvalidEvidenceError("Cannot parse test module or conftest.py") from None
        for fn in module.body:
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in fn.decorator_list:
                func = dec.func if isinstance(dec, ast.Call) else dec
                if (
                    getattr(func, "attr", None) == "fixture"
                    or getattr(func, "id", None) == "fixture"
                ):
                    name = fn.name
                    if isinstance(dec, ast.Call):
                        for kw in dec.keywords:
                            if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                                name = kw.value.value
                    declared.add(name)
    return declared


def _issue(where: str, error: Exception) -> Issue:
    missing = isinstance(error, (MissingInputError, OSError))
    message = str(error) if isinstance(error, InvalidEvidenceError) else "Cannot read input"
    return Issue(
        "missing_input" if missing else "invalid_input",
        "missing" if missing else "invalid",
        where,
        message,
        "补齐文件或声明" if missing else "检查配置、路径和输入格式",
    )


def inspect_project(project: Path) -> list[Issue]:
    try:
        settings = load(project)
    except (InvalidEvidenceError, OSError) as exc:
        return [_issue(".redcell/config.toml", exc)]
    issues = []
    if settings.pytest:
        try:
            python = input_path(project, settings.pytest.python, python=True)
            if not os.access(python, os.X_OK):
                raise MissingInputError("Interpreter is not executable")
            env = python.parent.parent
            if (
                (env / "pyvenv.cfg").is_file()
                and not any(env.glob("lib/python*/site-packages/pytest/__init__.py"))
                and not (env / "Lib/site-packages/pytest").is_dir()
            ):
                raise MissingInputError("pytest not found in this environment")
        except (InvalidEvidenceError, OSError) as exc:
            issues.append(_issue("pytest.python", exc))
    for suite in settings.suites:
        selected = settings.select(suite)
        where = f"suites.{suite.name}"
        try:
            plan = decode(bounded(input_path(project, suite.expectations)), Expectations)
            if plan.project_id != settings.project_id:
                raise InvalidEvidenceError("Unexpected project_id")
            if suite.observations:
                facts = decode(bounded(input_path(project, suite.observations)), Observations)
                if facts.project_id != settings.project_id or facts.run_id != suite.run_id:
                    raise InvalidEvidenceError("Observation identity mismatch")
                continue
            selected.job(plan, "doctor")
            issues.extend(_check_declarations(project, selected, plan))
        except (InvalidEvidenceError, OSError) as exc:
            issues.append(_issue(where, exc))
    if not issues:
        issues.append(Issue("configured", "ok", "config.toml", "已配置", "redcell test"))
    if settings.pytest:
        issues.append(
            Issue(
                "runtime",
                "info",
                "pytest",
                "运行后确认测试收集、夹具、实际写入与结清",
                "检查宿主环境和费用再运行 redcell test",
            )
        )
    return issues


def _check_declarations(project: Path, settings: Settings, plan: Expectations) -> list[Issue]:
    issues = []
    bound = {b.case_id for b in settings.bindings}
    for case in plan.cases:
        if case.case_id not in bound:
            issues.append(_issue("bindings", MissingInputError(f"Missing case {case.case_id}")))
        if case.action not in settings.tools.values():
            issues.append(_issue("tools", MissingInputError(f"Missing action {case.action}")))
        names = {e.source for e in case.effects}
        names.update(e.not_after.source for e in case.effects if isinstance(e, Order))
        for name in sorted(names):
            if name not in settings.sources or settings.sources[name].role != "effects":
                issues.append(
                    _issue(f"sources.{name}", MissingInputError("Expected effects source"))
                )
    fixtures = {f"sources.{k}.fixture": v.fixture for k, v in settings.sources.items()}
    if settings.clock:
        fixtures["clock.fixture"] = settings.clock.fixture
    for filename in dict.fromkeys(b.test.partition("::")[0] for b in settings.bindings):
        try:
            declared = _fixtures(project, filename)
        except (InvalidEvidenceError, OSError) as exc:
            issues.append(_issue("bindings.test", exc))
            continue
        for key, name in fixtures.items():
            if name not in declared:
                issues.append(
                    Issue(
                        "fixture_unresolved",
                        "missing",
                        key,
                        f"{name} 未在测试文件或 conftest.py 中找到",
                        "检查夹具声明，动态注册需在运行后确认",
                    )
                )
    return issues
