"""T20: the manifest is the commit point, including on a failed or interrupted run."""

import json
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path

import pytest

from redcell.integration import artifacts
from redcell.integration.artifacts import RunArtifacts, verify
from redcell.shop_review import InvalidEvidenceError, evaluate_files

HERE = Path(__file__).parent
PLAN = HERE / "refund-v1.json"
FACTS = HERE / "run-1.json"


def seal(run):
    plan = run.freeze("refund", PLAN)
    facts = run.seal("refund", FACTS, run_id="run-1")
    report = evaluate_files(plan, facts, run_id="run-1")
    run.save_review("refund", report)
    return facts


def finish(run):
    seal(run)
    return run.finish(b"<html>test</html>")


def test_immutable_inputs_and_manifest_last(tmp_path):
    original = tmp_path / "original.json"
    original.write_bytes(PLAN.read_bytes())
    run = RunArtifacts(tmp_path, "shop")
    plan = run.freeze("refund", original)
    original.write_bytes(b"changed")
    assert plan.read_bytes() == PLAN.read_bytes()
    assert not (run.directory / "manifest.json").exists()
    with pytest.raises(FileExistsError):
        run.freeze("refund", PLAN)
    with pytest.raises(InvalidEvidenceError):
        run.finish(b"not complete")
    assert not (run.directory / "manifest.json").exists()
    obs = run.seal("refund", FACTS, run_id="run-1")
    run.save_review("refund", evaluate_files(plan, obs, run_id="run-1"))
    path = run.finish(b"ok")
    m = verify(path)
    assert m.execution_id == run.directory.name and m.project_id == "shop"
    refs = json.loads((run.directory / "refund/sources.json").read_bytes())
    assert refs["R7"]["ledger/l7"] == "/operations/0/sources/ledger/records/0"
    assert refs["R7"]["d7"] == "/operations/0/attempts/0/decision"
    assert m.suites["refund"].run_id == "run-1"
    assert m.suites["refund"].expectations_sha256 == sha256(PLAN.read_bytes()).hexdigest()
    with pytest.raises(FileExistsError):
        RunArtifacts(tmp_path, "shop", execution_id=m.execution_id)
    with pytest.raises(FileExistsError):
        run.freeze("new", PLAN)
    assert verify(path) == m


def test_parallel_runs_and_reimport(tmp_path):
    def create(_):
        return finish(RunArtifacts(tmp_path, "shop"))

    with ThreadPoolExecutor(max_workers=4) as pool:
        manifests = list(pool.map(create, range(6)))
    assert len({verify(p).execution_id for p in manifests}) == 6
    assert all(verify(p).suites["refund"].run_id == "run-1" for p in manifests)


@pytest.mark.parametrize(
    "file",
    [
        "refund/expectations.json",
        "refund/observations.json",
        "refund/review.json",
        "refund/sources.json",
        "report.html",
    ],
)
def test_digest_change_fails_closed(tmp_path, file):
    run = RunArtifacts(tmp_path, "shop")
    path = finish(run)
    (run.directory / file).write_bytes(b"changed")
    with pytest.raises(InvalidEvidenceError, match="digest"):
        verify(path)


def test_changed_before_publication(tmp_path):
    run = RunArtifacts(tmp_path, "shop")
    facts = seal(run)
    facts.write_bytes(b"changed")
    with pytest.raises(InvalidEvidenceError, match="digest"):
        run.finish(b"ok")
    assert not (run.directory / "manifest.json").exists()


def test_interrupted_and_disk_failure_do_not_publish(tmp_path, monkeypatch):
    previous = finish(RunArtifacts(tmp_path, "shop"))
    run = RunArtifacts(tmp_path, "shop")
    seal(run)
    original = artifacts.os.link

    def publish(src, dst):
        if dst.name == "manifest.json":
            raise OSError("disk full")
        return original(src, dst)

    monkeypatch.setattr(artifacts.os, "link", publish)
    with pytest.raises(OSError, match="disk full"):
        run.finish(b"report")
    assert list(previous.parent.parent.glob("*/manifest.json")) == [previous]
    assert not list(run.directory.rglob("*.tmp"))
    assert (run.directory / "refund" / "observations.json").read_bytes() == FACTS.read_bytes()
    assert verify(previous).project_id == "shop"


def test_capacity_is_per_run_not_per_file(tmp_path):
    run = RunArtifacts(tmp_path, "shop", max_bytes=PLAN.stat().st_size + 5)
    run.freeze("refund", PLAN)
    with pytest.raises(InvalidEvidenceError, match="limit"):
        run.seal("refund", FACTS, run_id="run-1")
    assert not (run.directory / "refund" / "observations.json").exists()


@pytest.mark.parametrize(
    "name", ["../outside", "..", "/tmp/path", "bad\\path", "manifest.json", ""]
)
def test_path_boundaries(tmp_path, name):
    run = RunArtifacts(tmp_path, "shop")
    with pytest.raises(InvalidEvidenceError):
        run.freeze(name, PLAN)


def test_directory_and_input_links_rejected(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / ".redcell").symlink_to(outside, target_is_directory=True)
    with pytest.raises(InvalidEvidenceError):
        RunArtifacts(tmp_path, "shop")
    assert not list(outside.iterdir())
    link = tmp_path / "link"
    link.symlink_to(PLAN)
    run = RunArtifacts(outside, "shop")
    with pytest.raises(InvalidEvidenceError):
        run.freeze("refund", link)


def test_changed_run_identity_cannot_replace_previous_evidence(tmp_path):
    previous = finish(RunArtifacts(tmp_path, "shop"))
    run = RunArtifacts(tmp_path, "shop")
    plan = run.freeze("refund", PLAN)
    changed = json.loads(FACTS.read_bytes())
    changed["operations"][0]["sources"]["ledger"]["records"].clear()
    with pytest.raises(InvalidEvidenceError, match="identity"):
        obs = run.seal("refund", json.dumps(changed).encode(), run_id="run-1")
        run.save_review("refund", evaluate_files(plan, obs, run_id="run-1"))
        run.finish(b"changed")
    assert not (run.directory / "manifest.json").exists()
    assert verify(previous).project_id == "shop"


def test_prior_run_without_source_index_can_still_detect_identity_conflicts(tmp_path):
    manifest = finish(RunArtifacts(tmp_path, "shop"))
    prior = json.loads(manifest.read_bytes())
    del prior["suites"]["refund"]["sources_sha256"]
    manifest.write_text(json.dumps(prior))
    # A history lookup only needs identity. An explicit read still requires every digest.
    with pytest.raises(InvalidEvidenceError):
        verify(manifest)
    assert verify(finish(RunArtifacts(tmp_path, "shop"))).project_id == "shop"
    prior["suites"]["refund"]["observations_sha256"] = "0" * 64
    manifest.write_text(json.dumps(prior))
    with pytest.raises(InvalidEvidenceError, match="identity"):
        finish(RunArtifacts(tmp_path, "shop"))
