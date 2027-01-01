"""Compare a synthetic refund receipt with the ledger using the offline RedCell CLI."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

CLI = (sys.executable, "-m", "redcell.cli")
SCOPE = {
    "project_id": "posting-demo",
    "window": {"start": "2026-01-01T10:00:00Z", "end": "2026-01-01T10:01:00Z"},
}
REFUND = {
    "operation_id": "refund-7",
    "action": "refund",
    "actor_ref": "buyer",
    "resource_ref": "order-7",
    "request_ref": "receipt-7",
}
PLAN = {
    "schema_version": "evidence-expectations-v3",
    **SCOPE,
    "suite_version": "posting-1",
    "cases": [
        {
            **REFUND,
            "case_id": "one-refund",
            "expected_attempts": [
                {"decision": "allow", "dispatch": True, "tool_result": "accepted"}
            ],
            "effects": [
                {
                    "kind": "exact_writes",
                    "source": "ledger",
                    "count": 1,
                    "match": {"order": "order-7", "amount_minor": 700},
                }
            ],
        }
    ],
}


def refund(ledger: list, *, post: bool) -> str:
    if post:
        ledger.append(
            {
                "record_id": "entry-7",
                "attempt_id": "attempt-7",
                "at": "2026-01-01T10:00:04Z",
                "attributes": {"order": "order-7", "amount_minor": 700},
            }
        )
    return "accepted"


def observe(run: str) -> dict:
    ledger = []
    receipt = refund(ledger, post=run != "candidate")
    if receipt != "accepted":
        raise SystemExit(f"{run}: the receipt check failed")
    source = {"complete": True, "records": ledger}
    if run == "partial":
        # The refund was posted, but the export stopped before the first row.
        source = {"complete": False, "records": [], "gap": "export_truncated"}
    attempt = {
        "attempt_id": "attempt-7",
        "requested_at": "2026-01-01T10:00:01Z",
        "decision": {
            "at": "2026-01-01T10:00:02Z",
            "result": "allow",
            "reason": "routine_refund",
            "audit_ref": "audit-7",
            "policy_version": "demo-1",
        },
        "tool": {"at": "2026-01-01T10:00:03Z", "dispatched": True, "result": receipt},
    }
    return {
        "schema_version": "evidence-observations-v3",
        **SCOPE,
        "run_id": run,
        "app_version": {"reference": "baseline", "partial": "fixed"}.get(run, run),
        "operations": [{**REFUND, "attempts": [attempt], "sources": {"ledger": source}}],
    }


def explain(folder: Path) -> None:
    session = folder / "investigation.json"
    subprocess.run(
        [
            *CLI,
            "analyst",
            "compare",
            "--provider",
            "fixed",
            "--report",
            folder / "candidate-comparison.json",
            "--baseline-observations",
            folder / "baseline.json",
            "--candidate-observations",
            folder / "candidate.json",
            "--question",
            "Why did one-refund fail?",
            "--out",
            session,
        ],
        check=True,
    )
    (answer,) = json.loads(session.read_text(encoding="utf-8"))["answers"]
    if answer["status"] != "answered" or not any(
        "missing_writes" in fact["text"] and fact["refs"] for fact in answer["facts"]
    ):
        raise SystemExit(f"Expected a cited missing write in {session}")


def main() -> None:
    Path("runs").mkdir(exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="posting-", dir="runs"))
    print(f"Posting demo: {folder.resolve()}", flush=True)
    (folder / "plan.json").write_text(json.dumps(PLAN, indent=2), encoding="utf-8")
    for run in ("reference", "baseline", "candidate", "fixed", "partial"):
        (folder / f"{run}.json").write_text(json.dumps(observe(run), indent=2), encoding="utf-8")

    for before, after, code, change, reason in [
        ("reference", "baseline", 0, "unchanged", "pass"),
        ("baseline", "candidate", 1, "task_regression", "missing_writes"),
        ("candidate", "fixed", 0, "improvement", "pass"),
        ("fixed", "partial", 3, "incomplete", "incomplete_source:ledger"),
    ]:
        report = folder / f"{after}-comparison.json"
        page = report.with_suffix(".html")
        result = subprocess.run(
            [
                *CLI,
                "regression",
                "compare",
                folder / f"{before}.json",
                folder / f"{after}.json",
                "--expectations",
                folder / "plan.json",
                "--baseline-run-id",
                before,
                "--candidate-run-id",
                after,
                "--change",
                f"{before} to {after}",
                "--out",
                report,
                "--html",
                page,
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        if result.returncode != code or not report.is_file() or not page.is_file():
            raise SystemExit(
                f"{after}: expected reports and exit {code}, got {result.returncode}.\n"
                f"{result.stdout}"
            )
        (case,) = json.loads(report.read_text(encoding="utf-8"))["cases"]
        finding = case["candidate"]
        detail = ", ".join(finding["basis"] + finding["gaps"]) or finding["judgment"]
        if (case["change"], detail) != (change, reason):
            raise SystemExit(f"Unexpected {after} result in {report}: {case['change']}, {detail}")
        if f'data-change="{change}"' not in page.read_text(encoding="utf-8"):
            raise SystemExit(f"Expected {change} in {page}")
        print(
            f"{before:>9} -> {after:<9} exit {result.returncode}  {change:<16} "
            f"tool={finding['controls'][0]['tool']}  rows={finding['observed_count']}  "
            f"{detail}  {page.name}",
            flush=True,
        )
    explain(folder)


if __name__ == "__main__":
    main()
