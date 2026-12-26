"""Check an installed RedCell wheel outside the repository.

With --wheel reuse one local artifact and install it and pytest from local dependencies only.
Set PIP_FIND_LINKS to a directory of preloaded wheels. Without --wheel the script builds from
the current checkout and can access the package index. Use a new working directory.
No model is called.

    python scripts/install_acceptance.py --out installation.json
    python scripts/install_acceptance.py --wheel PATH --work WORK --out installation.json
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


def check_declared(a: Acceptance, redcell: str, python: Path, work: Path) -> None:
    """Exercise a plain host with a successful reply even on a duplicate posting."""
    project = work / "declared"
    config = project / ".redcell"
    config.mkdir(parents=True)
    host = project / "test_orders.py"
    host.write_text(
        """import pytest

class Shop:
    def __init__(self):
        self.user, self.order, self.request = "buyer", "order", "request"
        self.rows = []

    def post(self, user, order):
        self.rows.append(dict(id="first", kind="refund", order_ref=order, key="receipt"))
        return {"ref": "receipt"}

@pytest.fixture
def shop():
    return Shop()

@pytest.fixture
def ledger(shop):
    return lambda: dict(rows=shop.rows, settled=True)

def test_order(shop):
    assert shop.post(shop.user, shop.order)["ref"] == "receipt"
""",
        encoding="utf-8",
    )
    target = "test_orders.py::test_order"
    before = digests(project)
    setup = a.run([redcell, "init", "--setup", "--target", target], cwd=project)
    a.check(
        "setup prints candidates without changing the project",
        setup.returncode == 0 and "shop.post" in setup.stdout and digests(project) == before,
    )
    (config / "config.toml").write_text(
        f'''schema_version = 1
project_id = "shop"
mode = "pytest"
[pytest]
[[suites]]
name = "refund"
expectations = "plan.json"
check = "effects"
[[bindings]]
suite = "refund"
case_id = "refund-ok"
test = "{target}"
[bindings.wiring.intent]
actor = {{fixture="shop", path="user", name="buyer-a"}}
resource = {{fixture="shop", path="order", name="order-7"}}
request = {{fixture="shop", path="request"}}
[bindings.wiring.methods]
refund = {{fixture="shop", patch="post", actor_arg="user", resource_arg="order", result_key="ref"}}
[tools]
refund = "refund"
[sources.ledger]
role = "effects"
fixture = "ledger"
''',
        encoding="utf-8",
    )
    (project / "plan.json").write_text(
        """{
  "schema_version":"evidence-expectations-v3","project_id":"shop","suite_version":"orders",
  "window":{"start":"2026-01-01T10:00:00Z","end":"2026-01-01T10:01:00Z"},
  "cases":[{"case_id":"refund-ok","operation_id":"R7","action":"refund",
    "actor_ref":"buyer-a","resource_ref":"order-7","request_ref":"req-7","authorization":"none",
    "expected_attempts":[{"decision":"allow","dispatch":true}],
    "effects":[{"kind":"exact_writes","source":"ledger","count":1,
                "match":{"kind":"refund","order_ref":"order-7"}}]}]}
""",
        encoding="utf-8",
    )
    for duplicate in (False, True):
        if duplicate:
            host.write_text(
                host.read_text(encoding="utf-8").replace(
                    "        return {",
                    '        self.rows.append(dict(self.rows[0], id="second"))\n        return {',
                ),
                encoding="utf-8",
            )
        result = a.run([redcell, "test", "--python", str(python)], cwd=project)
        a.check(
            "declared duplicate" if duplicate else "declared healthy",
            result.returncode == int(duplicate)
            and "pytest=0" in result.stdout
            and ("excess_writes" if duplicate else "effect=satisfied") in result.stdout,
            result.returncode,
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--work", type=Path, help="Working folder (default: a new temporary one)")
    parser.add_argument("--out", type=Path, help="Write the results as JSON")
    parser.add_argument("--keep", action="store_true", help="Keep the working folder")
    parser.add_argument("--wheel", type=Path, help="Reuse a local wheel with pip --no-index")
    options = parser.parse_args()
    if options.work and options.work.exists() and any(options.work.iterdir()):
        parser.error("--work must be new or empty")
    # On macOS the default temporary directory can include a symlink.
    work = (options.work or Path(tempfile.mkdtemp(prefix="redcell-acceptance-"))).resolve()
    work.mkdir(parents=True, exist_ok=True)
    digest = None
    a = Acceptance(work)
    try:
        if options.wheel:
            wheel = options.wheel.resolve(strict=True)
            if not wheel.is_file() or wheel.suffix != ".whl":
                parser.error("--wheel requires a local wheel file")
            a.env.update(PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1")
            a.check("reuse local wheel", True, wheel.name)
        else:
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

        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        # 2. Fresh virtual environment outside the repository, installed from the wheel only.
        env_dir = work / "venv"
        venv.EnvBuilder(with_pip=True).create(env_dir)
        bindir = env_dir / ("Scripts" if os.name == "nt" else "bin")
        python = bindir / ("python.exe" if os.name == "nt" else "python")
        a.env["PATH"] = str(bindir) + os.pathsep + a.env.get("PATH", "")
        args = [str(python), "-m", "pip", "install", "--quiet"]
        if options.wheel:
            args.append("--no-index")
        installed = a.run([*args, str(wheel)], cwd=work)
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
        # 6. Keep the v2 evidence intact. The pytest demo uses a fresh configuration.
        added = a.run([*args, "pytest>=8"], cwd=work)
        if not a.check("install pytest separately in the demo environment", added.returncode == 0):
            print(added.stderr[-1000:])
            return 1
        check_declared(a, redcell, python, work)
        demo = work / "demo"
        demo.mkdir()
        a.run([redcell, "init"], cwd=demo).check_returncode()
        state = demo / ".redcell"
        config = state / "config.toml"
        shutil.copyfile(state / "examples/shopagent/refund.toml", config)
        doctor = a.run([redcell, "doctor"], cwd=demo)
        a.check(
            "doctor reports the missing default interpreter before --python",
            doctor.returncode == 3
            and "pytest.python" in doctor.stdout
            and not (state / "runs").exists(),
        )
        test = [redcell, "test", "--python", str(python)]
        first_run = a.run(test, cwd=demo)
        runs = state / "runs"
        manifests = list(runs.glob("*/manifest.json"))
        if not a.check(
            "pytest refund demo publishes one run",
            first_run.returncode == 0 and len(manifests) == 1,
        ):
            print(first_run.stdout[-1000:])
            return 1
        baseline = manifests[0]
        suite = baseline.parent / "refund"
        op = json.loads((suite / "observations.json").read_bytes())["operations"][0]
        a.check(
            "pending, allowed, one posting",
            [c["decision"]["result"] for c in op["attempts"]] == ["pending_approval", "allow"]
            and [c["tool"]["dispatched"] for c in op["attempts"]] == [False, True]
            and [r["attributes"]["amount_minor"] for r in op["sources"]["ledger"]["records"]]
            == [700],
        )
        original = digests(baseline.parent)
        saved = digests(runs)
        show = a.run([redcell, "show", baseline.parent.name], cwd=demo)
        a.check(
            "show reads without rerunning the host", show.returncode == 0 and digests(runs) == saved
        )
        pair = a.run([*test, "--baseline", str(baseline), "--change", "Repeat refund"], cwd=demo)
        comparisons = list(runs.glob("*/refund/comparison.json"))
        a.check(
            "explicit baseline compares two independent captures",
            pair.returncode == 0
            and len(comparisons) == 1
            and json.loads(comparisons[0].read_bytes())["cases"][0]["change"] == "unchanged"
            and digests(baseline.parent) == original,
        )
        access = work / "access"
        access.mkdir()
        a.run([redcell, "init", "--example", "access"], cwd=access).check_returncode()
        (access / ".redcell/config.toml").write_text(
            """schema_version = 1
mode = "import"
project_id = "access-demo"
[[suites]]
name = "access"
expectations = ".redcell/examples/access/expectations.json"
observations = ".redcell/examples/access/observations.json"
run_id = "access-run-1"
""",
            encoding="utf-8",
        )
        a.check(
            "doctor validates the v3 inputs", a.run([redcell, "doctor"], cwd=access).returncode == 0
        )
        imported = a.run([redcell, "test"], cwd=access)
        a.check(
            "import exposes both planted failures",
            imported.returncode == 1
            and "policy_failure" in imported.stdout
            and "task_failure" in imported.stdout,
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
        passed = sys.exc_info()[0] is None and bool(a.checks) and all(c["ok"] for c in a.checks)
        result = {
            "passed": passed,
            "wheel_sha256": digest,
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
