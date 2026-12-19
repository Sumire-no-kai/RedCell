"""Per-execution storage. Publish only after rechecking the bytes used by the reviewer."""

import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal, TypeVar
from uuid import uuid4

from pydantic import BaseModel, Field, StrictInt, TypeAdapter, ValidationError

from redcell._base import RedCellModel
from redcell.integration.align import ALIGNMENT_VERSION, Coverage
from redcell.regression import _evidence_v3 as v3
from redcell.regression._shop_records import Identifier, InvalidEvidenceError, _unique_object
from redcell.shop_review import GenericReview

MAX_BYTES = 16 * 1024 * 1024
Digest = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]
Document = TypeVar("Document", bound=BaseModel)


class _RunIdentity(BaseModel):
    run_id: Identifier
    observations_sha256: Digest


class _History(BaseModel):
    """Read only stable identity fields here. Explicit verification requires every digest."""

    project_id: Identifier
    suites: dict[Identifier, _RunIdentity]


class Suite(RedCellModel):
    run_id: Identifier
    app_version: Identifier
    check: Literal["full", "effects"]
    expectations_sha256: Digest
    observations_sha256: Digest
    sources_sha256: Digest
    review_sha256: Digest
    coverage: list[Coverage]
    exit_code: Literal[0, 1, 3, 4] | None = None
    pytest_exit_code: StrictInt | None = None
    execution_status: Identifier | None = None
    diagnostics: list[Identifier] = Field(default_factory=list)
    phases: dict[Identifier, dict[Identifier, Identifier]] = Field(default_factory=dict)


class Manifest(RedCellModel):
    schema_version: Literal[1] = 1
    status: Literal["complete"] = "complete"
    alignment_version: StrictInt = ALIGNMENT_VERSION
    execution_id: Identifier
    project_id: Identifier
    suites: dict[Identifier, Suite] = Field(min_length=1)
    report_sha256: Digest
    exit_code: Literal[0, 1, 3, 4]
    pytest_exit_code: StrictInt
    execution_status: Identifier
    diagnostics: list[Identifier]
    phases: dict[Identifier, dict[Identifier, Identifier]]


def decode(data: bytes, schema: type[Document]) -> Document:
    try:
        return schema.model_validate(
            json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
        )
    except (ValueError, RecursionError):
        raise InvalidEvidenceError(f"Invalid {schema.__name__} document") from None


def _name(name: str) -> str:
    try:
        TypeAdapter(Identifier).validate_python(name, strict=True)
    except ValidationError:
        raise InvalidEvidenceError("Invalid artifact name") from None
    if name.lower() in {"manifest.json", "report.html"}:
        raise InvalidEvidenceError("Reserved artifact name")
    return name


def _check_dir(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        raise InvalidEvidenceError("Invalid artifact directory")


def bounded(path: Path, limit: int = MAX_BYTES) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise InvalidEvidenceError("Expected a regular file")
    with path.open("rb") as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise InvalidEvidenceError("Artifact size limit exceeded")
    return data


def _publish(path: Path, data: bytes) -> None:
    # Hard-linking a complete, same-directory temporary file gives atomic no-clobber
    # publication even when another writer creates the destination between checks.
    _check_dir(path.parent)
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as tmp:
        temporary = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.link(temporary, path)
        finally:
            tmp.close()
            temporary.unlink(missing_ok=True)


@contextmanager
def _publish_lock(root: Path) -> Iterator[None]:
    """Serialize only the identity check and publication, never the test process."""
    lock = root / ".publish.lock"
    if lock.is_symlink():
        raise InvalidEvidenceError("Invalid lock path")
    with lock.open("a+b") as f:
        if os.name == "nt":
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _verify_files(directory: Path, manifest: Manifest) -> None:
    _check_dir(directory)
    if directory.name != manifest.execution_id:
        raise InvalidEvidenceError("Execution identity mismatch")
    remaining = MAX_BYTES
    for suite, info in manifest.suites.items():
        folder = directory / _name(suite)
        _check_dir(folder)
        for file, digest in (
            ("expectations", info.expectations_sha256),
            ("observations", info.observations_sha256),
            ("review", info.review_sha256),
            ("sources", info.sources_sha256),
        ):
            data = bounded(folder / f"{file}.json", remaining)
            remaining -= len(data)
            if sha256(data).hexdigest() != digest:
                raise InvalidEvidenceError(f"{file} digest mismatch")
    if sha256(bounded(directory / "report.html", remaining)).hexdigest() != manifest.report_sha256:
        raise InvalidEvidenceError("Report digest mismatch")


def verify(path: Path) -> Manifest:
    if path.name != "manifest.json":
        raise InvalidEvidenceError("Expected a manifest")
    manifest = decode(bounded(path), Manifest)
    _verify_files(path.parent, manifest)
    return manifest


def _source_map(facts: v3.Observations) -> bytes:
    """Link projected aliases to frozen evidence, never to the host's private values."""
    index = {}
    for n, op in enumerate(facts.operations):
        entries = {}
        for i, attempt in enumerate(op.attempts):
            pointer = f"/operations/{n}/attempts/{i}"
            entries[attempt.attempt_id] = pointer
            if attempt.decision:
                entries[attempt.decision.audit_ref] = pointer + "/decision"
        for name, source in op.sources.items():
            for i, row in enumerate(source.records):
                entries[f"{name}/{row.record_id}"] = f"/operations/{n}/sources/{name}/records/{i}"
        index[op.operation_id] = entries
    return json.dumps(index, sort_keys=True).encode()


class RunArtifacts:
    def __init__(
        self,
        project: Path,
        project_id: str,
        *,
        execution_id: str | None = None,
        max_bytes: int = MAX_BYTES,
    ) -> None:
        self.project_id = _name(project_id)
        self.remaining = min(max_bytes, MAX_BYTES)
        if self.remaining <= 0:
            raise InvalidEvidenceError("Invalid size limit")
        root = project
        for part in (".redcell", "runs"):
            root = root / part
            root.mkdir(mode=0o700, exist_ok=True)
            _check_dir(root)
        self.directory = root / _name(uuid4().hex if execution_id is None else execution_id)
        self.directory.mkdir(mode=0o700)
        self._plans: dict[str, str] = {}
        self._observations: dict[str, tuple[str, str, str, str]] = {}
        self._suites: dict[str, Suite] = {}

    def _write(self, path: Path, data: bytes) -> str:
        _check_dir(self.directory)
        if len(data) > self.remaining:
            raise InvalidEvidenceError("Artifact size limit exceeded")
        _publish(path, data)
        self.remaining -= len(data)
        return sha256(data).hexdigest()

    def freeze(self, suite: str, source: Path) -> Path:
        if (self.directory / "manifest.json").exists():
            raise FileExistsError("Execution already complete")
        folder = self.directory / _name(suite)
        _check_dir(self.directory)
        folder.mkdir(mode=0o700)
        data = bounded(source, self.remaining)
        if decode(data, v3.Expectations).project_id != self.project_id:
            raise InvalidEvidenceError("Unexpected project")
        path = folder / "expectations.json"
        self._plans[suite] = self._write(path, data)
        return path

    def seal(self, suite: str, source: Path | bytes, *, run_id: str) -> Path:
        if suite not in self._plans:
            raise InvalidEvidenceError("Freeze expectations first")
        data = bounded(source, self.remaining) if isinstance(source, Path) else source
        if len(data) > self.remaining:
            raise InvalidEvidenceError("Artifact size limit exceeded")
        facts = decode(data, v3.Observations)
        if facts.project_id != self.project_id or facts.run_id != run_id:
            raise InvalidEvidenceError("Observation identity mismatch")
        path = self.directory / suite / "observations.json"
        observations = self._write(path, data)
        sources = self._write(path.with_name("sources.json"), _source_map(facts))
        self._observations[suite] = (run_id, facts.app_version, observations, sources)
        return path

    def save_review(
        self,
        suite: str,
        review: GenericReview,
        *,
        coverage: list[Coverage] | None = None,
        check: Literal["full", "effects"] = "full",
        exit_code: int | None = None,
        pytest_exit_code: int | None = None,
        execution_status: str | None = None,
        diagnostics: list[str] | None = None,
        phases: dict | None = None,
    ) -> None:
        if suite not in self._observations:
            raise InvalidEvidenceError("Seal observations first")
        run, version, digest, sources = self._observations[suite]
        if (
            (review.run_id, review.app_version, review.observations_sha256)
            != (run, version, digest)
            or review.expectations_sha256 != self._plans[suite]
            or review.project_id != self.project_id
        ):
            raise InvalidEvidenceError("Review identity or digest mismatch")
        review_hash = self._write(
            self.directory / suite / "review.json", review.model_dump_json().encode()
        )
        self._suites[suite] = Suite(
            run_id=run,
            app_version=version,
            check=check,
            expectations_sha256=self._plans[suite],
            observations_sha256=digest,
            sources_sha256=sources,
            review_sha256=review_hash,
            coverage=coverage or [],
            exit_code=exit_code,
            pytest_exit_code=pytest_exit_code,
            execution_status=execution_status,
            diagnostics=diagnostics or [],
            phases=phases or {},
        )

    def finish(
        self,
        html: bytes,
        *,
        exit_code: int = 0,
        pytest_exit_code: int = 0,
        execution_status: str = "passed",
        phases: dict | None = None,
        diagnostics: tuple[str, ...] = (),
    ) -> Path:
        if not self._suites or self._plans.keys() != self._suites.keys():
            raise InvalidEvidenceError("Missing sealed inputs or review")
        report = self._write(self.directory / "report.html", html)
        manifest = Manifest(
            execution_id=self.directory.name,
            project_id=self.project_id,
            suites=self._suites,
            report_sha256=report,
            exit_code=exit_code,
            pytest_exit_code=pytest_exit_code,
            execution_status=execution_status,
            phases=phases or {},
            diagnostics=list(diagnostics),
        )
        path = self.directory / "manifest.json"
        root = self.directory.parent
        with _publish_lock(root):
            _verify_files(self.directory, manifest)
            for other in root.glob("*/manifest.json"):
                _check_dir(other.parent)
                prior = decode(bounded(other), _History)
                if prior.project_id == self.project_id:
                    for name, info in self._suites.items():
                        old = prior.suites.get(name)
                        if (
                            old
                            and old.run_id == info.run_id
                            and old.observations_sha256 != info.observations_sha256
                        ):
                            raise InvalidEvidenceError("Conflicting run identity")
            self._write(path, manifest.model_dump_json(indent=2).encode())
        return path
