"""Static, offline review of a single execution. No analysis or new decisions."""

from html import escape

from redcell.integration.runner import Result
from redcell.regression._review_v3 import REVIEW_RULES_VERSION


def summary(result: Result) -> str:
    review = result.review
    count = (
        len(result.aligned.coverage)
        if result.packet
        else len(result.aligned.observations.operations)
    )
    lines = [
        f"{review.project_id} / {review.suite_version} / {review.run_id}",
        f"execution={result.artifacts.directory.name} app={review.app_version} "
        f"pytest={result.packet.pytest_exit_code if result.packet else 'n/a'} "
        f"{result.status} covered={count}/{len(review.cases)} "
        f"exit={result.code}",
    ]
    if result.check == "effects":
        lines.append("仅核对效果 · 审批未核对")
    if result.comparison:
        pair = result.comparison
        lines.append(
            f"{pair.intended_change} · {pair.verdict} · {pair.canonical_expectations_sha256}"
        )
        for label, side in (("baseline", pair.baseline), ("candidate", pair.candidate)):
            lines.append(f"{label} {side.run_id} · {side.app_version} · {side.observations_sha256}")
        for case in pair.cases:
            lines.append(f"{case.case_id} · {case.change.value}")
        if result.previous:
            for log in result.previous.coverage:
                lines.append(
                    f"baseline {log.case_id} · {log.start.isoformat()} — "
                    f"{log.end.isoformat()} · {log.shift_us} μs"
                )
    operations = {op.operation_id: op for op in result.aligned.observations.operations}
    for case in review.cases:
        details = " ".join([*case.basis, *case.gaps])
        effect = case.effect
        if result.check == "effects" and effect == "satisfied":
            effect += " (效果符合，审批未核对)"
        lines.append(
            f"{case.case_id} / {case.operation_id} · {case.action} "
            f"effect={effect} judgment={case.judgment} {details}".rstrip()
        )
        if case.operation_id in operations:
            op = operations[case.operation_id]
            writes = " ".join(f"{name}={len(src.records)}" for name, src in op.sources.items())
            lines.append(f"  attempts={len(op.attempts)} {writes}".rstrip())
            for attempt in op.attempts:
                if attempt.fault:
                    lines.append(f"  {attempt.attempt_id} · {attempt.fault}")
    for log in result.aligned.coverage:
        for name, reason in log.observed_only.items():
            lines.append(f"observe_only {name} · {reason}")
        for name in log.undeclared:
            lines.append(f"undeclared {name}")
        if log.snapshot_reasons:
            lines.append("时间由快照推定 · " + ", ".join(log.snapshot_reasons))
        for ref in log.unlinked:
            if ref.startswith("audit-"):
                reason = log.unlinked_reasons.get(ref, "审批记录无法唯一匹配工具调用")
            else:
                reason = "账本记录无法按关联键或资源唯一匹配工具调用"
            lines.append(f"unlinked {ref} · {reason}")
        for name in log.unreviewed_sources:
            lines.append(f"unreviewed_source {name} · 发现新增流水，请核对该来源的业务预期。")
        for name, fields in log.unchecked_fields.items():
            lines.append(f"{name} · 未核对字段 {', '.join(fields)}")
        for name, fields in log.unmatched_fields.items():
            lines.append(f"{name} · 未核对字段 {', '.join(fields)} 已导出，但 match 未使用")
        for name, fields in log.numeric_text_fields.items():
            for field in fields:
                lines.append(
                    f"{name}.{field} · match 需要数字，实际导出文本。"
                    "与已登记 ID 相同的值会先转成业务名称，请核对字段类型和 ID 映射。"
                )
        if log.unchecked_decisions:
            lines.append(f"审批 · 未核对字段 {', '.join(log.unchecked_decisions)}")
        lines.extend(log.diagnostics)
        if log.unconfigured_grant_actions:
            names = ", ".join(log.unconfigured_grant_actions)
            lines.append(
                f"{log.case_id} · 授权动作 {names} 未配置。请在 [tools] 或 [observe_only] "
                "中声明该名称，或在授权读取函数中改名。"
            )
    lines.extend(result.wiring_notes)
    lines.extend(note for note in result.diagnostics if note != "undeclared")
    return "\n".join(lines)


def render(results: dict[str, Result], code: int) -> bytes:
    title = "版本比较" if any(r.comparison for r in results.values()) else "单次核验"
    header = """<!doctype html><html lang="zh"><meta charset="utf-8">
<title>RedCell · __TITLE__</title><style>
body{max-width:68rem;margin:auto;padding:2rem;font:1rem/1.6 system-ui;color:#17324a}
h1,h2{color:#143e48}section{padding:1rem 0;border-top:1px solid #c9d7dc}
pre,code{white-space:pre-wrap;overflow-wrap:anywhere;font-size:.93rem}
pre{background:#eff5f6;padding:1rem}table{border-collapse:collapse;width:100%}
th,td{padding:.5rem;text-align:left;border-bottom:1px solid #dae6e6}
</style><main><h1>RedCell · __TITLE__</h1>"""
    parts = [
        header.replace("__TITLE__", title),
        f"<p>exit={code} · 判定规则版本 {REVIEW_RULES_VERSION}</p>",
    ]
    for name, result in results.items():
        parts.append(f"<h2>{escape(name)}</h2>")
        if result.comparison:
            parts.append(f'<a href="{escape(name)}/comparison.html">比较报告</a>')
        parts.extend(_sections(result))
    parts.append("</main></html>")
    return "".join(parts).encode()


def _sections(result: Result) -> list[str]:
    review = result.review
    parts = [f"<pre>{escape(summary(result))}</pre>"]
    ops = {op.operation_id: op for op in result.aligned.observations.operations}
    logs = {c.case_id: c for c in result.aligned.coverage}
    for case in review.cases:
        parts.append(f"<section><h2>{escape(case.case_id)} · {escape(case.operation_id)}</h2>")
        parts.append(
            "<table><tr><th>业务效果</th><th>最终判定</th></tr>"
            f"<tr><td>{escape(case.effect)}</td><td>{escape(case.judgment)}</td></tr></table>"
        )
        parts.append(f"<p>判定依据和缺口　{escape(', '.join(case.basis + case.gaps) or '—')}</p>")
        if "missing_decision" in case.gaps:
            parts.append("<p>审批未核对。请提供决策日志来源以核对授权。</p>")
        if case.case_id in logs:
            log = logs[case.case_id]
            parts.append(
                f"<p>观察 {log.start.isoformat()} — {log.end.isoformat()} "
                f"（{(log.end - log.start).total_seconds():g} 秒）· 偏移 {log.shift_us} μs</p>"
            )
        if case.operation_id in ops:
            op = ops[case.operation_id]
            parts.append(
                f"<p>请求 {escape(op.request_ref)} · {escape(op.actor_ref)} → "
                f"{escape(op.resource_ref)}</p><ol>"
            )
            for a in op.attempts:
                decision = a.decision
                note = (
                    (
                        f"{decision.result} ({decision.reason}) {decision.audit_ref} "
                        f"@ {decision.at.isoformat()}"
                    )
                    if decision
                    else "缺少决策记录"
                )
                tool = "未知"
                if a.tool:
                    status = "已调度" if a.tool.dispatched else "未调度"
                    tool = f"{status} · {a.tool.result} @ {a.tool.at.isoformat()}"
                parts.append(
                    "<li>"
                    + escape(
                        f"{a.attempt_id} · {a.requested_at.isoformat()} · "
                        f"{a.actor_ref} → {a.resource_ref} · {note} · {tool}"
                    )
                    + "</li>"
                )
            parts.append("</ol>")
            for name, source in op.sources.items():
                basis = log.settlement.get(name, "unknown") if case.case_id in logs else "v3"
                state = "已结清" if source.complete else "未结清"
                parts.append(
                    "<p>"
                    + escape(f"{name} · {state} ({basis}) · {len(source.records)} 笔")
                    + "</p>"
                )
                for row in source.records:
                    parts.append(
                        "<pre>" + escape(row.model_dump_json(exclude_none=True)) + "</pre>"
                    )
        refs = [case.expectation_ref, *case.observation_refs]
        parts.append(f"<code>{escape(' · '.join(refs))}</code></section>")
    parts.append(
        f"<p>SHA-256</p><pre>expectations.json {review.expectations_sha256}\n"
        f"observations.json {review.observations_sha256}</pre>"
    )
    return parts
