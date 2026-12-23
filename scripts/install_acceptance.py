"""Install acceptance for RedCell v0.1 (M3.4, acceptance criteria A1 and A2).

Builds a wheel from this checkout, installs it into a fresh virtual environment outside the
repository, and runs the documented first-time flow with the installed package only:
``redcell init`` twice, the scaffolded ShopAgent host twice, a single-run review, a comparison and
an offline Analyst question. No model is called.

Building and installing download hatchling and RedCell's dependencies from the package index, so
the script needs network access to it. It does not belong to the default test suite.

    python scripts/install_acceptance.py --out runs/install-acceptance.json
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import venv
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ANSI = re.compile(r"\x1b\[[0-9;]*m")
TEMPLATES = {
    "starter/README.md",
    "starter/config.toml",
    "starter/expectations.json",
    "shopagent/guarded.py",
    "shopagent/run_guard.py",
    "shopagent/expectations-v2.json",
    "shopagent/refund_pytest.py",
    "shopagent/refund-v3.json",
    "shopagent/refund.toml",
    "access/expectations.json",
    "access/observations.json",
}


# Reviews one run with the installed public API and prints each operation's judgment.
REVIEW = """
import json
from pathlib import Path
from redcell.shop_review import evaluate_files
report = evaluate_files(Path("expectations-v2.json"), Path("base-1.json"), run_id="base-1")
print(json.dumps({case.operation_id: case.judgment for case in report.cases}))
"""


class Acceptance:
    def __init__(self, work: Path) -> None:
        self.work = work
        self.checks: list[dict] = []
        self.env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"PYTHONPATH", "VIRTUAL_ENV", "PYTHONHOME"} and not k.startswith("REDCELL_")
        }

    def check(self, name: str, ok: bool, detail: object = None) -> bool:
        self.checks.append({"check": name, "ok": bool(ok), "detail": detail})
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f": {detail}" if detail is not None else ""))
        return ok

    def run(self, args: list[str], cwd: Path, **options) -> subprocess.CompletedProcess:
        return subprocess.run(
            args, cwd=cwd, env=self.env, capture_output=True, text=True, check=False, **options
        )


def digests(folder: Path) -> dict[str, str]:
    return {
        p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--work", type=Path, help="Working folder (default: a new temporary one)")
    parser.add_argument("--out", type=Path, help="Write the results as JSON")
    parser.add_argument("--keep", action="store_true", help="Keep the working folder")
    options = parser.parse_args()
    work = options.work or Path(tempfile.mkdtemp(prefix="redcell-acceptance-"))
    work.mkdir(parents=True, exist_ok=True)
    a = Acceptance(work)
    try:
        # 1. Build the wheel from this checkout.
        dist = work / "dist"
        built = a.run(
            [
                sys.executable,
                "-m",
                "pip",
                "wheel",
                "--no-deps",
                "--wheel-dir",
                str(dist),
                str(REPO),
            ],
            cwd=work,
        )
        wheels = sorted(dist.glob("redcell-*.whl"))
        if not a.check(
            "build wheel", built.returncode == 0 and len(wheels) == 1, [w.name for w in wheels]
        ):
            print(built.stderr[-2000:])
            return 1
        wheel = wheels[0]

        # 2. Fresh virtual environment outside the repository, installed from the wheel only.
        env_dir = work / "venv"
        venv.EnvBuilder(with_pip=True, clear=True).create(env_dir)
        bindir = env_dir / ("Scripts" if os.name == "nt" else "bin")
        python = bindir / ("python.exe" if os.name == "nt" else "python")
        a.env["PATH"] = str(bindir) + os.pathsep + a.env.get("PATH", "")
        installed = a.run([str(python), "-m", "pip", "install", "--quiet", str(wheel)], cwd=work)
        if not a.check("install wheel into a fresh environment", installed.returncode == 0):
            print(installed.stderr[-2000:])
            return 1
        located = a.run(
            [
                str(python),
                "-c",
                "import redcell, pathlib; print(pathlib.Path(redcell.__file__).resolve())",
            ],
            cwd=work,
        )
        location = Path(located.stdout.strip())
        a.check(
            "package is imported from the environment, not the checkout",
            env_dir.resolve() in location.parents and REPO not in location.parents,
            str(location),
        )
        packaged = location.parent / "_templates"
        same = all(
            (packaged / t).is_file()
            and (packaged / t).read_bytes() == (REPO / "examples" / t).read_bytes()
            for t in TEMPLATES
        )
        a.check("templates are packaged and match examples/", same, sorted(TEMPLATES))
        redcell = shutil.which("redcell", path=str(bindir))
        if not a.check("redcell command is installed", redcell is not None, redcell):
            return 1

        # 3. redcell init twice in an empty project.
        project = work / "project"
        project.mkdir(exist_ok=True)
        first = a.run([redcell, "init"], cwd=project)
        a.check(
            "init creates the starter files",
            first.returncode == 0 and (project / ".redcell/config.toml").is_file(),
            first.stdout.count("created"),
        )
        before = digests(project / ".redcell")
        second = a.run([redcell, "init"], cwd=project)
        a.check(
            "a second init keeps every file unchanged",
            second.returncode == 0
            and "created" not in second.stdout
            and digests(project / ".redcell") == before,
            second.stdout.count("kept"),
        )

        # 4. The scaffolded host, run twice with the installed package only.
        host = project / ".redcell" / "examples" / "shopagent"
        for run_id in ("base-1", "cand-1"):
            produced = a.run([str(python), "run_guard.py", run_id], cwd=host)
            (host / f"{run_id}.json").write_text(produced.stdout, encoding="utf-8")
            a.check(f"host run {run_id}", produced.returncode == 0 and not produced.stderr)
        review = a.run(
            [
                str(python),
                "-c",
                REVIEW,
            ],
            cwd=host,
        )
        judgments = json.loads(review.stdout or "{}")
        counts = Counter(judgments.values())
        a.check(
            "single run: nine operations, eight passes, R3 task failure",
            len(judgments) == 9 and counts["pass"] == 8 and judgments.get("R3") == "task_failure",
            dict(counts),
        )

        # 5. Compare the two runs, then ask an offline question.
        compare = a.run(
            [
                redcell,
                "regression",
                "compare",
                "base-1.json",
                "cand-1.json",
                "--expectations",
                "expectations-v2.json",
                "--baseline-run-id",
                "base-1",
                "--candidate-run-id",
                "cand-1",
                "--change",
                "Install acceptance",
                "--out",
                "comparison.json",
            ],
            cwd=host,
        )
        report = (
            json.loads((host / "comparison.json").read_text())
            if compare.returncode in (0, 1, 3)
            else {}
        )
        changes = {c["operation_id"]: c["change"] for c in report.get("cases", [])}
        a.check(
            "compare exits 1 with R3 as the only existing failure",
            compare.returncode == 1
            and changes.get("R3") == "existing_failure"
            and set(changes.values()) == {"unchanged", "existing_failure"},
            report.get("verdict"),
        )
        asked = a.run(
            [
                redcell,
                "analyst",
                "compare",
                "--report",
                "comparison.json",
                "--baseline-observations",
                "base-1.json",
                "--candidate-observations",
                "cand-1.json",
                "--question",
                "Which change should I look at first?",
            ],
            cwd=host,
        )
        a.check(
            "offline Analyst answers from cited records",
            asked.returncode == 0 and "change existing_failure, blocks release" in asked.stdout,
        )
        # Typer forces colored output when GITHUB_ACTIONS is set, so drop styles before parsing.
        help_text = ANSI.sub("", a.run([redcell, "--help"], cwd=work).stdout)
        a.check(
            "root help lists init, doctor, test, show, regression, analyst and cases",
            all(
                f"│ {name}" in help_text
                for name in ("init", "doctor", "test", "show", "regression", "analyst", "cases")
            )
            and "│ run " not in help_text,
        )
    finally:
        passed = all(c["ok"] for c in a.checks)
        result = {
            "passed": passed,
            "python": sys.version.split()[0],
            "platform": sys.platform,
            "checks": a.checks,
        }
        if options.out:
            options.out.parent.mkdir(parents=True, exist_ok=True)
            options.out.write_text(json.dumps(result, indent=2), encoding="utf-8")
        if not options.keep and options.work is None:
            shutil.rmtree(work, ignore_errors=True)
        verdict = "ACCEPTED" if passed else "FAILED"
        print(f"\n{verdict}: {sum(c['ok'] for c in a.checks)}/{len(a.checks)} checks")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
