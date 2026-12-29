"""Rebuild the report's three measured tables from published aggregate records."""

import argparse
import csv
from pathlib import Path

HERE = Path(__file__).resolve().parent


def read(name):
    with (HERE / name).open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def table(header, rows):
    def line(values):
        return "| " + " | ".join(map(str, values)) + " |"

    return "\n".join([line(header), line(["---"] * len(header)), *map(line, rows)])


def cancellation():
    rows = read("retail.csv")
    header = ["Condition", "Host pytest", "Manual", "Declared", "Direct", "New rows", "Effect"]
    body = []
    for row in rows:
        exits = [row[f"{arm}_exit"] for arm in ("original", "manual", "declared", "direct")]
        body.append([row["condition"], *exits, row["new_rows"], f"`{row['effect_evidence']}`"])
    changed = [r for r in rows if r["condition"] != "Normal"]
    host_failed = sum(r["original_exit"] == "1" for r in changed)
    extra = sum(
        r["original_exit"] == "0"
        and r["manual_exit"] == r["declared_exit"] == r["direct_exit"] == "1"
        for r in changed
    )
    return (
        table(header, body)
        + f"\n\nOf {len(changed)} altered conditions, {host_failed} failed the original test. "
        + f"In {extra} conditions, the host passed while all three broader checks exited 1."
    )


def integration():
    header = [
        "Method",
        "First case Python lines",
        "Reader lines included",
        "First case tokens",
        "First case values",
        "Second case changed Python lines",
        "Additional values",
    ]
    body = []
    bars = ["                     Wiring or assertion (█) and ledger reader (░)"]
    for row in read("integration.csv"):
        wiring = int(row["first_wiring_or_assertion_lines"])
        reader = int(row["first_reader_lines"])
        lines = wiring + reader
        if lines != int(row["first_total_lines"]):
            raise ValueError(f"Inconsistent first-case line count for {row['method']}")
        bars.append(f"{row['method']:16} {lines:2}  {'█' * wiring}{'░' * reader}")
        body.append(
            [
                row["method"],
                lines,
                row["first_reader_lines"],
                row["first_python_tokens"],
                row["first_config_and_plan_values"],
                row["added_or_changed_lines"],
                int(row["added_config_values"]) + int(row["added_plan_values"]),
            ]
        )
    return (
        table(header, body)
        + "\n\n**Figure 1. Python lines in the first retail integration.** "
        + "Each character represents one line. The table counts configuration separately."
        + "\n\n```text\n"
        + "\n".join(bars)
        + "\n```"
    )


def timing():
    header = [
        "Entry",
        "Command",
        "Median wall time, ms",
        "Median reduction",
        "p95 wall time, ms",
        "Median peak RSS, MiB",
    ]
    body = []
    for row in read("cli.csv"):
        before = int(row["median_before_ms"])
        after = int(row["median_after_ms"])
        body.append(
            [
                row["entry"],
                f"`{row['command']}`",
                f"{before} → {after}",
                f"{(before - after) / before:.1%}",
                f"{row['p95_before_ms']} → {row['p95_after_ms']}",
                f"{row['median_peak_rss_before_mib']} → {row['median_peak_rss_after_mib']}",
            ]
        )
    return table(header, body)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="compare tables with REPORT.md")
    args = parser.parse_args()
    report = (HERE / "REPORT.md").read_text(encoding="utf-8") if args.check else ""
    for build in (cancellation, integration, timing):
        result = build()
        if args.check:
            if f"\n\n{result}\n\n" not in report:
                raise SystemExit(f"Report table differs from CSV data: {build.__name__}")
            print(f"Matched {build.__name__}")
        else:
            print(result, end="\n\n")


if __name__ == "__main__":
    main()
