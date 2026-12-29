"""Static candidate discovery. Only the test identifier is ready to use."""

import ast
import json
from collections import deque
from collections.abc import Iterator
from pathlib import Path

from redcell.integration.doctor import _declarations
from redcell.integration.project import MissingInputError
from redcell.regression._shop_records import InvalidEvidenceError


def _candidate(call: ast.Call, parameters: set[str]) -> tuple[str, str] | None:
    obj = call.func
    parts = []
    while isinstance(obj, ast.Attribute) and not obj.attr.startswith("_"):
        parts.append(obj.attr)
        obj = obj.value
    if parts and isinstance(obj, ast.Name) and obj.id in parameters:
        return obj.id, ".".join(reversed(parts))
    return None


def _without_target(visible: set[str], target: ast.AST | None) -> set[str]:
    if target is None:
        return visible
    return visible - {
        n.id for n in ast.walk(target) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
    }


def _fixture_calls(fn: ast.AST, parameters: set[str]) -> Iterator[tuple[int, str, str]]:
    pending = deque([(fn, parameters)])

    def block(statements, names):
        for stmt in statements:
            pending.append((stmt, names))
            # Loop and context-manager bindings can outlive their blocks.
            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                names = _without_target(names, stmt.target)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    names = _without_target(names, item.optional_vars)

    while pending:
        node, visible = pending.popleft()
        if isinstance(node, ast.Call) and (item := _candidate(node, visible)):
            yield node.lineno, *item
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            if node is not fn:
                # Evaluate defaults in the enclosing scope, then bind parameters.
                pending.append((node.args, visible))
                visible = visible - {
                    a.arg for a in ast.iter_child_nodes(node.args) if isinstance(a, ast.arg)
                }
            if isinstance(node, ast.Lambda):
                pending.append((node.body, visible))
            else:
                block(node.body, visible)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            pending.append((node.iter, visible))
            block(node.body + node.orelse, _without_target(visible, node.target))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                pending.append((item.context_expr, visible))
                visible = _without_target(visible, item.optional_vars)
            block(node.body, visible)
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            first = node.generators[0]
            pending.append((first.iter, visible))
            for clause in node.generators:
                visible = _without_target(visible, clause.target)
            pending.extend((test, visible) for test in first.ifs)
            pending.extend(
                (child, visible) for child in ast.iter_child_nodes(node) if child is not first
            )
        else:
            pending.extend((child, visible) for child in ast.iter_child_nodes(node))


def setup_snippet(project: Path, target: str | None) -> tuple[int, str]:
    if target is None:
        return 3, "请指定测试，例 redcell init --setup --target tests/test_shop.py::test_refund"
    filename, sep, node = target.partition("::")
    name, opening, params = node.partition("[")
    if (
        not filename.endswith(".py")
        or not target.isprintable()
        or (sep and not all(p.isidentifier() for p in name.split("::")))
        or (opening and not params.endswith("]"))
    ):
        return 4, "请提供项目内的 .py 文件或完整 pytest 节点"
    try:
        declared = _declarations(project.absolute(), filename)
    except MissingInputError:
        return 3, "找不到测试文件"
    except (OSError, RuntimeError, InvalidEvidenceError):
        return 4, "请检查测试路径、文件大小、链接与 Python 语法"
    if not sep:
        if len(declared.tests) != 1 or declared.dynamic:
            return 3, "请指定唯一的测试节点，使用 文件.py::测试名"
        node = name = next(iter(declared.tests))
    candidates = declared.functions.get(name, [])
    if len(candidates) != 1 or name not in declared.tests:
        return 3, "无法静态确定唯一测试，请核实完整节点或手工接线"
    fn = candidates[0]
    if not opening and any(
        name == path or name.startswith(path + "::") for path in declared.parametrized
    ):
        return 3, "请指定参数化实例的完整节点编号"
    parameters = declared.parameters[name] - {"self", "cls", "request", "redcell_session"}
    lines = [f"# 候选测试 {filename}:{fn.lineno} · 运行时确认收集和实际方法"]
    for fixture in sorted(parameters | declared.locations.keys()):
        if fixture.startswith("_") or not fixture.isidentifier():
            continue
        for location in declared.locations.get(fixture, ["运行时确认"]):
            lines.append(f"# 夹具 {fixture} · {location}")
    calls = []
    for line, fixture, patch in _fixture_calls(fn, parameters):
        lines.append(f"# 候选调用 {fixture}.{patch} · {filename}:{line}")
        if (fixture, patch) not in calls:
            calls.append((fixture, patch))
    lines.extend(
        [
            "# 待确认 · 套件、用例、意图、实际调用参数、[tools] 动作及只读理由、全量账本和结清依据",
            "# 仅供审阅。未解析项保持注释，不能直接运行。动态分派或授权引用请手工接线。",
            "[[bindings]]",
            f"test = {json.dumps(filename + '::' + node, ensure_ascii=False)}",
            '# suite = "..."',
            '# case_id = "..."',
            "# [bindings.wiring.intent]",
            '# actor = {fixture="...", path="...", name="..."}',
            '# resource = {fixture="...", path="...", name="..."}',
            '# request = {fixture="...", path="..."}',
            "# [bindings.wiring.methods]",
        ]
    )
    for i, (fixture, patch) in enumerate(calls or [("...", "...")], 1):
        lines.append(
            f'# "tool_{i}" = {{fixture="{fixture}", patch="{patch}", '
            'resource_arg="...", actor_arg="..." }'
        )
    return 0, "\n".join(lines)
