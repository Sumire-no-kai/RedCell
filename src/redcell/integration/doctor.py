"""Static checks only: no subprocess, pytest collection or fixture invocation."""

import ast
import os
from dataclasses import dataclass, field
from pathlib import Path

from redcell.integration.artifacts import bounded, decode
from redcell.integration.project import Binding, MissingInputError, Settings, input_path, load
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


@dataclass
class _Declarations:
    fixtures: set[str]
    tests: dict[str, bool]
    runtime_tests: set[str] = field(default_factory=set)
    inherited: set[str] = field(default_factory=set)
    runtime_fixtures: set[str] = field(default_factory=set)
    imported: set[str] = field(default_factory=set)
    parameters: dict[str, set[str]] = field(default_factory=dict)
    parametrized: set[str] = field(default_factory=set)
    functions: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = field(default_factory=dict)
    locations: dict[str, list[str]] = field(default_factory=dict)
    fixture_session: bool = False
    dynamic: bool = False

    def unresolved(self, code: str, location: str, message: str, *, runtime: bool = False) -> Issue:
        if self.dynamic or runtime:
            return Issue(code, "info", location, "运行时确认", "请用 redcell test 核对收集和夹具")
        return Issue(code, "missing", location, message, "检查测试和夹具声明")


def _uses_session(fn: ast.AST) -> bool:
    for node in ast.walk(fn):
        if isinstance(node, ast.arg) and node.arg == "redcell_session":
            return True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"usefixtures", "getfixturevalue"}
            and any(
                isinstance(arg, ast.Constant) and arg.value == "redcell_session"
                for arg in node.args
            )
        ):
            return True
    return False


def _test_nodes(
    module: ast.Module | ast.ClassDef, declared: _Declarations, prefix: str = ""
) -> None:
    for item in module.body:
        if isinstance(item, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and any(
            isinstance(dec, ast.Call) and getattr(dec.func, "attr", None) == "parametrize"
            for dec in item.decorator_list
        ):
            declared.parametrized.add(prefix + item.name)
        if isinstance(item, ast.ClassDef) and item.name.startswith("Test"):
            path = prefix + item.name + "::"
            if item.bases:
                declared.inherited.add(path)
            _test_nodes(item, declared, path)
        elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            path = prefix + item.name
            declared.functions.setdefault(path, []).append(item)
            if prefix.count("::") > 1 or not item.name.startswith("test"):
                declared.runtime_tests.add(path)
            else:
                declared.tests[path] = _uses_session(item)
                declared.parameters[path] = {a.arg for a in item.args.args + item.args.kwonlyargs}


def _declarations(project: Path, filename: str) -> _Declarations:
    target = input_path(project, filename)
    declared = _Declarations(set(), {})
    files = [target]
    for parent in target.parents:
        files.append(parent / "conftest.py")
        if parent == project:
            break
    for path in files:
        if path.is_symlink():
            raise InvalidEvidenceError("Unexpected linked conftest.py")
        if not path.is_file():
            continue
        try:
            module = ast.parse(bounded(path, 1024 * 1024))
        except (SyntaxError, UnicodeError, RecursionError, ValueError):
            raise InvalidEvidenceError("Cannot parse test module or conftest.py") from None
        if path == target:
            _test_nodes(module, declared)
        top_level = set(module.body)
        for fn in ast.walk(module):
            if isinstance(fn, ast.Name) and fn.id == "pytest_plugins":
                declared.dynamic = True
            if isinstance(fn, ast.ImportFrom) and fn in top_level:
                for alias in fn.names:
                    if alias.name == "*":
                        declared.dynamic = True
                    else:
                        declared.fixtures.add(alias.asname or alias.name)
                        declared.imported.add(alias.asname or alias.name)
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
                    if isinstance(name, str):
                        if fn not in top_level:
                            declared.runtime_fixtures.add(name)
                            continue
                        declared.fixtures.add(name)
                        declared.locations.setdefault(name, []).append(
                            f"{path.relative_to(project).as_posix()}:{fn.lineno}"
                        )
                        declared.fixture_session |= _uses_session(fn)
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
    files: dict[str, list[Binding]] = {}
    for binding in settings.bindings:
        filename = binding.test.partition("::")[0]
        files.setdefault(filename, []).append(binding)
    for filename, nodes in files.items():
        try:
            declared = _declarations(project, filename)
        except (InvalidEvidenceError, OSError) as exc:
            issues.append(_issue("bindings.test", exc))
            continue

        for binding in nodes:
            node = binding.test.partition("::")[2].partition("[")[0]
            if binding.wiring:
                issues.extend(_wiring_issues(declared, binding))
            location = f"{filename}::{node}" if node else filename
            if not declared.tests or (node and node not in declared.tests):
                issues.append(
                    declared.unresolved(
                        "test_unresolved",
                        "bindings.test",
                        f"找不到测试 {location}",
                        runtime=node in declared.runtime_tests
                        or node.startswith(tuple(declared.inherited)),
                    )
                )
                continue
            if binding.wiring:
                continue
            uses = declared.tests[node] if node else any(declared.tests.values())
            if not uses and not declared.fixture_session:
                issues.append(
                    declared.unresolved(
                        "session_unresolved",
                        "bindings.test",
                        f"{location} 和夹具未使用 redcell_session",
                        runtime=bool(declared.parameters.get(node, set()) & declared.imported),
                    )
                )
        for key, name in fixtures.items():
            if name not in declared.fixtures:
                issues.append(
                    declared.unresolved(
                        "fixture_unresolved",
                        key,
                        f"{name} 未在测试文件或 conftest.py 中找到",
                        runtime=name in declared.runtime_fixtures,
                    )
                )
    return issues


def _wiring_issues(declared: _Declarations, binding: Binding) -> list[Issue]:
    wiring = binding.wiring
    assert wiring
    issues = []
    methods = ", ".join(wiring.methods)
    base = f"{binding.case_id} · {methods}"
    fields = {
        f"intent.{name}": getattr(wiring.intent, name) for name in ("actor", "resource", "request")
    }
    fields.update({f"methods.{name}": method for name, method in wiring.methods.items()})
    for part, spec in fields.items():
        name = spec.fixture
        if name not in declared.fixtures or name in declared.imported:
            item = declared.unresolved(
                "fixture_unresolved",
                f"{base} · {part} · {name}",
                f"找不到夹具 {name}，请检查绑定或改用手工接线",
                runtime=name in declared.runtime_fixtures or name in declared.imported,
            )
            issues.append(item)
    issues.append(
        Issue(
            "wiring",
            "info",
            base,
            "运行时确认实例方法、参数和恢复",
            "用 redcell test 核实，无法替换时手工接线",
        )
    )
    return issues
