"""Database-backed canonical revision registration and scoped Diagnosis readers.

Manager owns the operational AsyncSession and content-addressed blob store.
Worker-facing synchronous Protocols are served either through pre-fetched
detached DTOs/bytes (`DetachedDiagnosisReaders`, safe for async workers without
holding sessions or blocking the event loop) or through a dedicated sync
sessionmaker (`SyncDatabaseDiagnosisReaders`).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from hashlib import sha256
from typing import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, sessionmaker

from ..core.errors import ConflictError, ForbiddenError, NotFoundError, ValidationError
from ..db.models import (
    Application,
    Artifact,
    DiagnosisInvocation,
    Incident,
    RegisteredRevision,
    Repository,
    ScopedArtifactBinding,
    SourceManifestEntry,
)
from ..services.blob_store import ContentAddressedBlobStore
from .contracts import (
    MANIFEST_SCHEMA_VERSION,
    MAX_INCIDENT_ARTIFACT_BYTES,
    MAX_MANIFEST_BYTES,
    MAX_MANIFEST_FILES,
    MAX_SNAPSHOT_BYTES,
    MAX_SOURCE_FILE_BYTES,
    ArtifactMetadataRequest,
    AuthoritativeArtifactMetadataDTO,
    InvocationAdmissionDTO,
    ManifestReadRequest,
    ManifestReadResponse,
    RegisteredRevisionDTO,
    RegisteredRevisionRequest,
    ScopedArtifactReadRequest,
    ScopedArtifactReadResponse,
    ScopedSourceFileReadRequest,
    ScopedSourceFileReadResponse,
    parse_source_manifest,
    validate_manifest_path,
    verify_content_bytes,
    verify_registered_revision,
)

_MOVING_REVISIONS = {"head", "main", "master", "develop", "latest"}
_ACTIVE_INVOCATION_STATUSES = {"admitted", "running"}


def _ensure_aware_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _assert_immutable_revision_str(value: str) -> str:
    if not value or value != value.strip() or value.casefold() in _MOVING_REVISIONS:
        raise ValidationError("repository_revision must be an immutable registered revision.")
    return value


def _build_registered_revision_dto(
    reg: RegisteredRevision, request: RegisteredRevisionRequest
) -> RegisteredRevisionDTO:
    dto = RegisteredRevisionDTO(
        application_id=reg.application_id,
        repository_id=reg.repository_id,
        revision_id=reg.id,
        repository_revision=reg.repository_revision,
        snapshot_id=reg.snapshot_id,
        manifest_artifact_id=reg.manifest_artifact_id,
        manifest_sha256=reg.manifest_sha256,
    )
    verify_registered_revision(request, dto)
    return dto


def _validate_manifest_artifact_and_read(
    reg: RegisteredRevision,
    artifact: Artifact | None,
    blob_store: ContentAddressedBlobStore,
) -> ManifestReadResponse:
    if artifact is None or not artifact.is_immutable or not artifact.blob_key:
        raise ValueError("Registered manifest artifact is missing immutable blob custody.")
    if artifact.sha256 != reg.manifest_sha256 or artifact.size_bytes != reg.manifest_size_bytes:
        raise ValueError("Registered manifest metadata mismatch.")
    content_bytes = blob_store.read_bytes(
        artifact.blob_key,
        expected_sha256=reg.manifest_sha256,
        expected_size_bytes=reg.manifest_size_bytes,
        max_bytes=MAX_MANIFEST_BYTES,
    )
    manifest = parse_source_manifest(content_bytes)
    if (
        manifest.application_id != reg.application_id
        or manifest.repository_id != reg.repository_id
        or manifest.revision_id != reg.id
        or manifest.repository_revision != reg.repository_revision
        or manifest.snapshot_id != reg.snapshot_id
    ):
        raise ValueError("Manifest body coordinates do not match registered revision.")
    return ManifestReadResponse(
        application_id=reg.application_id,
        repository_id=reg.repository_id,
        revision_id=reg.id,
        repository_revision=reg.repository_revision,
        snapshot_id=reg.snapshot_id,
        artifact_id=reg.manifest_artifact_id,
        declared_sha256=reg.manifest_sha256,
        declared_size_bytes=reg.manifest_size_bytes,
        content_bytes=content_bytes,
    )


def _validate_invocation_active_for_scope(
    inv: DiagnosisInvocation | None,
    *,
    execution_id: str,
    run_id: str,
    incident_id: str,
    application_id: str,
    repository_id: str,
    revision_id: str,
    snapshot_id: str,
) -> DiagnosisInvocation:
    if inv is None:
        raise ValueError("No active Diagnosis invocation matches requested scope.")
    if (
        inv.execution_id != execution_id
        or inv.run_id != run_id
        or inv.incident_id != incident_id
        or inv.application_id != application_id
        or inv.repository_id != repository_id
        or inv.revision_id != revision_id
        or inv.snapshot_id != snapshot_id
    ):
        raise ValueError("Invocation scope mismatch.")
    if not inv.is_current or inv.cancel_requested or inv.status not in _ACTIVE_INVOCATION_STATUSES:
        raise ValueError("Diagnosis invocation is cancelled or no longer active.")
    if (
        inv.repository_trust_generation is None
        or inv.revision_validation_id is None
        or inv.revision_validation_epoch is None
    ):
        raise ValueError("Diagnosis invocation has no complete Manager trust context.")
    if datetime.now(UTC) >= _ensure_aware_utc(inv.deadline_at):
        raise ValueError("Diagnosis invocation deadline has expired.")
    return inv


def _validate_current_trust_pair(
    inv: DiagnosisInvocation, reg: RegisteredRevision | None, repo: Repository | None
) -> None:
    if (
        reg is None
        or repo is None
        or repo.trust_status != "active"
        or repo.trust_generation is None
        or reg.status != "active"
        or reg.active_validation_id is None
        or reg.validation_epoch is None
        or reg.validation_trust_generation != repo.trust_generation
        or inv.repository_id != repo.id
        or inv.repository_trust_generation != repo.trust_generation
        or inv.revision_id != reg.id
        or inv.snapshot_id != reg.snapshot_id
        or inv.revision_validation_id != reg.active_validation_id
        or inv.revision_validation_epoch != reg.validation_epoch
    ):
        raise ValueError("Repository trust or revision/snapshot validation changed during Diagnosis.")


def _validate_source_file_entry_and_read(
    request: ScopedSourceFileReadRequest,
    entry: SourceManifestEntry | None,
    artifact: Artifact | None,
    blob_store: ContentAddressedBlobStore,
) -> ScopedSourceFileReadResponse:
    if entry is None:
        raise ValueError("Requested source file is not registered in the verified manifest.")
    if (
        entry.application_id != request.application_id
        or entry.repository_id != request.repository_id
        or entry.revision_id != request.revision_id
        or entry.snapshot_id != request.snapshot_id
        or entry.path != request.path
        or entry.artifact_id != request.artifact_id
    ):
        raise ValueError("Source manifest entry scope mismatch.")
    if entry.sha256 != request.expected_sha256 or entry.size_bytes != request.expected_size_bytes:
        raise ValueError("Source manifest entry metadata does not match request.")
    if artifact is None or not artifact.is_immutable or not artifact.blob_key:
        raise ValueError("Source artifact lacks immutable blob custody.")
    if artifact.sha256 != entry.sha256 or artifact.size_bytes != entry.size_bytes:
        raise ValueError("Source artifact metadata mismatch.")
    content_bytes = blob_store.read_bytes(
        artifact.blob_key,
        expected_sha256=entry.sha256,
        expected_size_bytes=entry.size_bytes,
        max_bytes=request.max_bytes,
    )
    return ScopedSourceFileReadResponse(
        application_id=request.application_id,
        incident_id=request.incident_id,
        run_id=request.run_id,
        execution_id=request.execution_id,
        repository_id=request.repository_id,
        revision_id=request.revision_id,
        snapshot_id=request.snapshot_id,
        path=entry.path,
        artifact_id=entry.artifact_id,
        declared_sha256=entry.sha256,
        declared_size_bytes=entry.size_bytes,
        content_bytes=content_bytes,
    )


def _validate_artifact_binding_metadata(
    request: ArtifactMetadataRequest,
    binding: ScopedArtifactBinding | None,
    artifact: Artifact | None,
) -> tuple[AuthoritativeArtifactMetadataDTO, str]:
    if binding is None or binding.revoked:
        raise ValueError("Authoritative scoped artifact binding not found or revoked.")
    if (
        binding.application_id != request.application_id
        or binding.incident_id != request.incident_id
        or binding.repository_id != request.repository_id
        or binding.revision_id != request.revision_id
        or binding.snapshot_id != request.snapshot_id
        or binding.artifact_id != request.artifact_id
    ):
        raise ValueError("Artifact binding scope mismatch.")
    if binding.run_id is not None and binding.run_id != request.run_id:
        raise ValueError("Artifact binding run_id mismatch.")
    if binding.execution_id is not None and binding.execution_id != request.execution_id:
        raise ValueError("Artifact binding execution_id mismatch.")
    if artifact is None or not artifact.is_immutable or not artifact.blob_key:
        raise ValueError("Incident artifact lacks immutable blob custody.")
    if (
        artifact.sha256 != binding.sha256
        or artifact.size_bytes != binding.size_bytes
        or artifact.content_type != binding.content_type
    ):
        raise ValueError("Incident artifact metadata conflicts with authoritative binding.")
    if binding.size_bytes > request.max_bytes:
        raise ValueError("Authoritative artifact size exceeds max_bytes limit.")
    dto = AuthoritativeArtifactMetadataDTO(
        application_id=request.application_id,
        incident_id=request.incident_id,
        run_id=request.run_id,
        execution_id=request.execution_id,
        repository_id=request.repository_id,
        revision_id=request.revision_id,
        snapshot_id=request.snapshot_id,
        artifact_id=request.artifact_id,
        sha256=binding.sha256,
        size_bytes=binding.size_bytes,
        content_type=binding.content_type,
    )
    return dto, artifact.blob_key


class DetachedDiagnosisReaders:
    """Frozen, session-free implementation of all 5 Manager reader Protocols.

    Constructed asynchronously by `ManagerDiagnosisStore.build_detached_readers`
    before dispatching a Diagnosis worker so no live DB session or ORM instance
    ever crosses into worker execution.
    """

    def __init__(
        self,
        *,
        admission: InvocationAdmissionDTO,
        registration: RegisteredRevisionDTO,
        manifest_response: ManifestReadResponse,
        source_files: dict[tuple[str, str], ScopedSourceFileReadResponse],
        artifact_metadata: dict[str, AuthoritativeArtifactMetadataDTO],
        artifact_bytes: dict[str, bytes],
    ) -> None:
        self._admission = admission
        self._registration = registration
        self._manifest_response = manifest_response
        self._source_files = dict(source_files)
        self._artifact_metadata = dict(artifact_metadata)
        self._artifact_bytes = dict(artifact_bytes)

    def resolve_registered_revision(self, request: RegisteredRevisionRequest) -> RegisteredRevisionDTO:
        req = RegisteredRevisionRequest.model_validate(request.model_dump())
        verify_registered_revision(req, self._registration)
        return self._registration

    def read_registered_manifest(self, request: ManifestReadRequest) -> ManifestReadResponse:
        req = ManifestReadRequest.model_validate(request.model_dump())
        expected = {
            "application_id": self._registration.application_id,
            "repository_id": self._registration.repository_id,
            "revision_id": self._registration.revision_id,
            "repository_revision": self._registration.repository_revision,
            "snapshot_id": self._registration.snapshot_id,
        }
        if req.model_dump() != expected:
            raise ValueError("Manifest request scope does not match registered revision.")
        return self._manifest_response

    def read_scoped_source_file(self, request: ScopedSourceFileReadRequest) -> ScopedSourceFileReadResponse:
        req = ScopedSourceFileReadRequest.model_validate(request.model_dump())
        expected_scope = self._admission.model_dump(
            include={
                "application_id",
                "incident_id",
                "run_id",
                "execution_id",
                "repository_id",
                "revision_id",
                "snapshot_id",
            }
        )
        if req.model_dump(include=set(expected_scope)) != expected_scope:
            raise ValueError("Source-file request scope does not match admission.")
        resp = self._source_files.get((req.path, req.artifact_id))
        if resp is None:
            raise ValueError("Source file is absent from detached verified snapshot.")
        if (
            resp.declared_sha256 != req.expected_sha256
            or resp.declared_size_bytes != req.expected_size_bytes
            or resp.declared_size_bytes > req.max_bytes
        ):
            raise ValueError("Source-file metadata mismatch or exceeds max_bytes.")
        verify_content_bytes(
            resp.content_bytes,
            expected_sha256=req.expected_sha256,
            expected_size=req.expected_size_bytes,
        )
        return resp

    def get_authoritative_artifact_metadata(self, request: ArtifactMetadataRequest) -> AuthoritativeArtifactMetadataDTO:
        req = ArtifactMetadataRequest.model_validate(request.model_dump())
        expected_scope = self._admission.model_dump(
            include={
                "application_id",
                "incident_id",
                "run_id",
                "execution_id",
                "repository_id",
                "revision_id",
                "snapshot_id",
            }
        )
        if req.model_dump(include=set(expected_scope)) != expected_scope:
            raise ValueError("Artifact metadata request scope does not match admission.")
        meta = self._artifact_metadata.get(req.artifact_id)
        if meta is None:
            raise ValueError("Scoped artifact metadata not found.")
        if meta.size_bytes > req.max_bytes:
            raise ValueError("Authoritative artifact size exceeds max_bytes.")
        return meta

    def read_scoped_incident_artifact(self, request: ScopedArtifactReadRequest) -> ScopedArtifactReadResponse:
        req = ScopedArtifactReadRequest.model_validate(request.model_dump())
        meta = self.get_authoritative_artifact_metadata(ArtifactMetadataRequest.model_validate(req.model_dump()))
        raw = self._artifact_bytes.get(req.artifact_id)
        if raw is None:
            raise ValueError("Scoped artifact bytes missing.")
        if len(raw) > req.max_bytes:
            raise ValueError("Artifact bytes exceed max_bytes.")
        verify_content_bytes(raw, expected_sha256=meta.sha256, expected_size=meta.size_bytes)
        return ScopedArtifactReadResponse(**meta.model_dump(), content_bytes=raw)


class SyncDatabaseDiagnosisReaders:
    """Synchronous DB-backed reader implementing all 5 Manager reader Protocols.

    Each call opens and closes its own short-lived synchronous SQLAlchemy Session
    (never sharing an AsyncSession or calling from the async event loop).
    """

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        blob_store: ContentAddressedBlobStore | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._blob_store = blob_store or ContentAddressedBlobStore()

    def resolve_registered_revision(self, request: RegisteredRevisionRequest) -> RegisteredRevisionDTO:
        req = RegisteredRevisionRequest.model_validate(request.model_dump())
        with self._session_factory() as session:
            repo = session.scalar(
                select(Repository).where(
                    Repository.id == req.repository_id,
                    Repository.application_id == req.application_id,
                    Repository.status == "active",
                    Repository.trust_status == "active",
                )
            )
            if repo is None or repo.trust_generation is None:
                raise ValueError("Active repository registration not found.")
            reg = session.scalar(
                select(RegisteredRevision).where(
                    RegisteredRevision.id == req.revision_id,
                    RegisteredRevision.application_id == req.application_id,
                    RegisteredRevision.repository_id == req.repository_id,
                    RegisteredRevision.status == "active",
                    RegisteredRevision.active_validation_id.is_not(None),
                    RegisteredRevision.validation_trust_generation == repo.trust_generation,
                )
            )
            if reg is None:
                raise ValueError("Active immutable revision registration not found.")
            _assert_immutable_revision_str(reg.repository_revision)
            return _build_registered_revision_dto(reg, req)

    def read_registered_manifest(self, request: ManifestReadRequest) -> ManifestReadResponse:
        req = ManifestReadRequest.model_validate(request.model_dump())
        with self._session_factory() as session:
            reg = session.scalar(
                select(RegisteredRevision)
                .join(Repository, Repository.id == RegisteredRevision.repository_id)
                .where(
                    RegisteredRevision.id == req.revision_id,
                    RegisteredRevision.application_id == req.application_id,
                    RegisteredRevision.repository_id == req.repository_id,
                    RegisteredRevision.repository_revision == req.repository_revision,
                    RegisteredRevision.snapshot_id == req.snapshot_id,
                    RegisteredRevision.status == "active",
                    RegisteredRevision.active_validation_id.is_not(None),
                    Repository.trust_status == "active",
                    Repository.trust_generation.is_not(None),
                    RegisteredRevision.validation_trust_generation == Repository.trust_generation,
                )
            )
            if reg is None:
                raise ValueError("Registered revision scope not found or inactive.")
            artifact = session.scalar(select(Artifact).where(Artifact.id == reg.manifest_artifact_id))
            return _validate_manifest_artifact_and_read(reg, artifact, self._blob_store)

    def read_scoped_source_file(self, request: ScopedSourceFileReadRequest) -> ScopedSourceFileReadResponse:
        req = ScopedSourceFileReadRequest.model_validate(request.model_dump())
        with self._session_factory() as session:
            inv = session.scalar(
                select(DiagnosisInvocation).where(DiagnosisInvocation.execution_id == req.execution_id)
            )
            _validate_invocation_active_for_scope(
                inv,
                execution_id=req.execution_id,
                run_id=req.run_id,
                incident_id=req.incident_id,
                application_id=req.application_id,
                repository_id=req.repository_id,
                revision_id=req.revision_id,
                snapshot_id=req.snapshot_id,
            )
            reg = session.scalar(
                select(RegisteredRevision).where(
                    RegisteredRevision.id == req.revision_id,
                    RegisteredRevision.application_id == req.application_id,
                    RegisteredRevision.repository_id == req.repository_id,
                    RegisteredRevision.snapshot_id == req.snapshot_id,
                    RegisteredRevision.status == "active",
                )
            )
            repo = session.get(Repository, req.repository_id)
            _validate_current_trust_pair(inv, reg, repo)
            if reg is None:
                raise ValueError("Registered revision is missing or revoked.")
            entry = session.scalar(
                select(SourceManifestEntry).where(
                    SourceManifestEntry.snapshot_id == req.snapshot_id,
                    SourceManifestEntry.path == req.path,
                    SourceManifestEntry.artifact_id == req.artifact_id,
                )
            )
            artifact = (
                session.scalar(select(Artifact).where(Artifact.id == entry.artifact_id)) if entry is not None else None
            )
            return _validate_source_file_entry_and_read(req, entry, artifact, self._blob_store)

    def get_authoritative_artifact_metadata(self, request: ArtifactMetadataRequest) -> AuthoritativeArtifactMetadataDTO:
        req = ArtifactMetadataRequest.model_validate(request.model_dump())
        with self._session_factory() as session:
            inv = session.scalar(
                select(DiagnosisInvocation).where(DiagnosisInvocation.execution_id == req.execution_id)
            )
            _validate_invocation_active_for_scope(
                inv,
                execution_id=req.execution_id,
                run_id=req.run_id,
                incident_id=req.incident_id,
                application_id=req.application_id,
                repository_id=req.repository_id,
                revision_id=req.revision_id,
                snapshot_id=req.snapshot_id,
            )
            reg = session.scalar(
                select(RegisteredRevision).where(
                    RegisteredRevision.id == req.revision_id,
                    RegisteredRevision.snapshot_id == req.snapshot_id,
                )
            )
            repo = session.get(Repository, req.repository_id)
            _validate_current_trust_pair(inv, reg, repo)
            binding = session.scalar(
                select(ScopedArtifactBinding).where(
                    ScopedArtifactBinding.artifact_id == req.artifact_id,
                    ScopedArtifactBinding.incident_id == req.incident_id,
                    ScopedArtifactBinding.revision_id == req.revision_id,
                    ScopedArtifactBinding.snapshot_id == req.snapshot_id,
                )
            )
            artifact = session.scalar(select(Artifact).where(Artifact.id == req.artifact_id))
            dto, _ = _validate_artifact_binding_metadata(req, binding, artifact)
            return dto

    def read_scoped_incident_artifact(self, request: ScopedArtifactReadRequest) -> ScopedArtifactReadResponse:
        req = ScopedArtifactReadRequest.model_validate(request.model_dump())
        with self._session_factory() as session:
            inv = session.scalar(
                select(DiagnosisInvocation).where(DiagnosisInvocation.execution_id == req.execution_id)
            )
            _validate_invocation_active_for_scope(
                inv,
                execution_id=req.execution_id,
                run_id=req.run_id,
                incident_id=req.incident_id,
                application_id=req.application_id,
                repository_id=req.repository_id,
                revision_id=req.revision_id,
                snapshot_id=req.snapshot_id,
            )
            reg = session.scalar(
                select(RegisteredRevision).where(
                    RegisteredRevision.id == req.revision_id,
                    RegisteredRevision.snapshot_id == req.snapshot_id,
                )
            )
            repo = session.get(Repository, req.repository_id)
            _validate_current_trust_pair(inv, reg, repo)
            binding = session.scalar(
                select(ScopedArtifactBinding).where(
                    ScopedArtifactBinding.artifact_id == req.artifact_id,
                    ScopedArtifactBinding.incident_id == req.incident_id,
                    ScopedArtifactBinding.revision_id == req.revision_id,
                    ScopedArtifactBinding.snapshot_id == req.snapshot_id,
                )
            )
            artifact = session.scalar(select(Artifact).where(Artifact.id == req.artifact_id))
            meta, blob_key = _validate_artifact_binding_metadata(
                ArtifactMetadataRequest.model_validate(req.model_dump()),
                binding,
                artifact,
            )
            raw = self._blob_store.read_bytes(
                blob_key,
                expected_sha256=meta.sha256,
                expected_size_bytes=meta.size_bytes,
                max_bytes=req.max_bytes,
            )
            return ScopedArtifactReadResponse(**meta.model_dump(), content_bytes=raw)


class ManagerDiagnosisStore:
    """Async Manager-owned registration and DB-backed reader repository."""

    def __init__(
        self,
        session: AsyncSession,
        blob_store: ContentAddressedBlobStore | None = None,
        *,
        _manager_capability: object | None = None,
    ) -> None:
        self.session = session
        self.blob_store = blob_store or ContentAddressedBlobStore()
        self._manager_capability = _manager_capability

    def _require_manager_authority(self) -> None:
        from ..services.trust import _has_manager_trust_capability

        if not _has_manager_trust_capability(self._manager_capability):
            raise ForbiddenError("Repository trust lifecycle mutations are restricted to Manager-controlled paths.")

    async def register_repository(
        self,
        *,
        application_id: str,
        slug: str,
        repository_id: str | None = None,
        actor_id: str = "manager",
    ) -> Repository:
        from ..services.trust import RepositoryTrustService

        self._require_manager_authority()

        return await RepositoryTrustService(
            self.session,
            self.blob_store,
            _manager_capability=self._manager_capability,
        ).register_repository(
            application_id=application_id,
            slug=slug,
            repository_id=repository_id,
            actor_id=actor_id,
        )

    async def register_immutable_revision(
        self,
        *,
        application_id: str,
        repository_id: str,
        repository_revision: str,
        files: dict[str, bytes] | Iterable[tuple[str, bytes]],
        revision_id: str | None = None,
        snapshot_id: str | None = None,
    ) -> RegisteredRevisionDTO:
        """Persist an immutable revision, source blobs, and strict sentinel.source-manifest.v1."""
        self._require_manager_authority()
        app = await self.session.scalar(select(Application).where(Application.id == application_id))
        if app is None:
            raise NotFoundError("Application")
        repo = await self.session.scalar(
            select(Repository).where(
                Repository.id == repository_id,
                Repository.application_id == application_id,
                Repository.status == "active",
                Repository.trust_status == "active",
            )
        )
        if repo is None or repo.trust_generation is None:
            raise NotFoundError("Repository")
        from sqlalchemy import update

        repo_guard = await self.session.execute(
            update(Repository)
            .where(
                Repository.id == repository_id,
                Repository.trust_status == "active",
                Repository.trust_generation == repo.trust_generation,
            )
            .values(updated_at=Repository.updated_at)
        )
        if repo_guard.rowcount != 1:
            await self.session.rollback()
            raise ConflictError("Repository trust changed during revision registration.")

        rev_str = _assert_immutable_revision_str(repository_revision)
        rev_id = revision_id or f"rev_{uuid.uuid4().hex[:12]}"
        snap_id = snapshot_id or f"snap_{uuid.uuid4().hex[:12]}"

        existing_id = await self.session.scalar(select(RegisteredRevision).where(RegisteredRevision.id == rev_id))
        if existing_id is not None:
            raise ConflictError(f"Revision '{rev_id}' is already registered.")

        items = list(files.items()) if isinstance(files, dict) else list(files)
        if not items or len(items) > MAX_MANIFEST_FILES:
            raise ValidationError("Snapshot must contain between 1 and 10,000 files.")

        seen_folded: set[str] = set()
        total_bytes = 0
        manifest_files: list[dict[str, object]] = []
        entry_rows: list[SourceManifestEntry] = []

        for raw_path, raw_bytes in items:
            try:
                safe_path = validate_manifest_path(raw_path)
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
            folded = safe_path.casefold()
            if folded in seen_folded:
                raise ValidationError(f"Duplicate manifest path: {safe_path}")
            seen_folded.add(folded)

            if not isinstance(raw_bytes, (bytes, bytearray)):
                raise ValidationError("Source file contents must be bytes.")
            content = bytes(raw_bytes)
            if len(content) > MAX_SOURCE_FILE_BYTES:
                raise ValidationError(f"Source file '{safe_path}' exceeds 4 MiB limit.")
            total_bytes += len(content)
            if total_bytes > MAX_SNAPSHOT_BYTES:
                raise ValidationError("Snapshot exceeds 64 MiB total limit.")

            blob_key, digest, size_bytes = self.blob_store.put_bytes(content)
            artifact_id = f"src_{uuid.uuid4().hex[:12]}"
            art = Artifact(
                id=artifact_id,
                kind="source_file",
                storage_key=blob_key,
                blob_key=blob_key,
                sha256=digest,
                content_type="text/plain",
                redacted=False,
                size_bytes=size_bytes,
                content="",
                is_immutable=True,
            )
            self.session.add(art)
            manifest_files.append(
                {
                    "path": safe_path,
                    "artifact_id": artifact_id,
                    "sha256": digest,
                    "size_bytes": size_bytes,
                }
            )
            entry_rows.append(
                SourceManifestEntry(
                    snapshot_id=snap_id,
                    application_id=application_id,
                    repository_id=repository_id,
                    revision_id=rev_id,
                    path=safe_path,
                    path_folded=folded,
                    artifact_id=artifact_id,
                    sha256=digest,
                    size_bytes=size_bytes,
                )
            )

        manifest_payload = {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "application_id": application_id,
            "repository_id": repository_id,
            "revision_id": rev_id,
            "repository_revision": rev_str,
            "snapshot_id": snap_id,
            "files": manifest_files,
        }
        manifest_bytes = json.dumps(manifest_payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        try:
            parse_source_manifest(manifest_bytes)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        manifest_blob_key, manifest_digest, manifest_size = self.blob_store.put_bytes(manifest_bytes)
        manifest_artifact_id = f"man_{uuid.uuid4().hex[:12]}"
        manifest_artifact = Artifact(
            id=manifest_artifact_id,
            kind="source_manifest",
            storage_key=manifest_blob_key,
            blob_key=manifest_blob_key,
            sha256=manifest_digest,
            content_type="application/json",
            redacted=False,
            size_bytes=manifest_size,
            content="",
            is_immutable=True,
        )
        self.session.add(manifest_artifact)
        await self.session.flush()

        validation_id = f"val_{uuid.uuid4().hex[:16]}"
        reg = RegisteredRevision(
            id=rev_id,
            application_id=application_id,
            repository_id=repository_id,
            repository_revision=rev_str,
            snapshot_id=snap_id,
            manifest_artifact_id=manifest_artifact_id,
            manifest_sha256=manifest_digest,
            manifest_size_bytes=manifest_size,
            status="active",
            validation_epoch=1,
            active_validation_id=validation_id,
            validation_trust_generation=repo.trust_generation,
        )
        self.session.add(reg)
        await self.session.flush()

        for entry in entry_rows:
            self.session.add(entry)
        from ..db.models import RevisionValidationEvent

        self.session.add(
            RevisionValidationEvent(
                id=f"rve_{uuid.uuid4().hex[:12]}",
                revision_id=rev_id,
                snapshot_id=snap_id,
                validation_epoch=1,
                validation_id=validation_id,
                repository_trust_generation=repo.trust_generation,
                event_type="validated",
                actor_id="manager",
                reason="Revision and snapshot registered with integrity-checked manifest.",
                manifest_sha256=manifest_digest,
            )
        )
        await self.session.commit()

        return RegisteredRevisionDTO(
            application_id=application_id,
            repository_id=repository_id,
            revision_id=rev_id,
            repository_revision=rev_str,
            snapshot_id=snap_id,
            manifest_artifact_id=manifest_artifact_id,
            manifest_sha256=manifest_digest,
        )

    async def register_scoped_incident_artifact(
        self,
        *,
        application_id: str,
        incident_id: str,
        repository_id: str,
        revision_id: str,
        snapshot_id: str,
        content_bytes: bytes,
        content_type: str = "text/plain",
        kind: str = "incident_log",
        artifact_id: str | None = None,
        run_id: str | None = None,
        execution_id: str | None = None,
        redacted: bool = True,
    ) -> Artifact:
        if len(content_bytes) > MAX_INCIDENT_ARTIFACT_BYTES:
            raise ValidationError("Incident artifact exceeds 16 MiB limit.")
        inc = await self.session.scalar(
            select(Incident).where(Incident.id == incident_id, Incident.application_id == application_id)
        )
        if inc is None:
            raise NotFoundError("Incident")
        reg = await self.session.scalar(
            select(RegisteredRevision).where(
                RegisteredRevision.id == revision_id,
                RegisteredRevision.application_id == application_id,
                RegisteredRevision.repository_id == repository_id,
                RegisteredRevision.snapshot_id == snapshot_id,
                RegisteredRevision.status == "active",
            )
        )
        if reg is None:
            raise NotFoundError("RegisteredRevision")

        blob_key, digest, size_bytes = self.blob_store.put_bytes(content_bytes)
        art_id = artifact_id or f"art_{uuid.uuid4().hex[:12]}"
        artifact = Artifact(
            id=art_id,
            kind=kind,
            storage_key=blob_key,
            blob_key=blob_key,
            sha256=digest,
            content_type=content_type,
            redacted=redacted,
            size_bytes=size_bytes,
            content="",
            is_immutable=True,
        )
        self.session.add(artifact)
        await self.session.flush()

        binding = ScopedArtifactBinding(
            artifact_id=art_id,
            application_id=application_id,
            incident_id=incident_id,
            run_id=run_id,
            execution_id=execution_id,
            repository_id=repository_id,
            revision_id=revision_id,
            snapshot_id=snapshot_id,
            sha256=digest,
            size_bytes=size_bytes,
            content_type=content_type,
            revoked=False,
        )
        self.session.add(binding)
        await self.session.commit()
        await self.session.refresh(artifact)
        return artifact

    async def resolve_registered_revision(self, request: RegisteredRevisionRequest) -> RegisteredRevisionDTO:
        req = RegisteredRevisionRequest.model_validate(request.model_dump())
        repo = await self.session.scalar(
            select(Repository).where(
                Repository.id == req.repository_id,
                Repository.application_id == req.application_id,
                Repository.status == "active",
                Repository.trust_status == "active",
            )
        )
        if repo is None or repo.trust_generation is None:
            raise ValueError("Active repository registration not found.")
        reg = await self.session.scalar(
            select(RegisteredRevision).where(
                RegisteredRevision.id == req.revision_id,
                RegisteredRevision.application_id == req.application_id,
                RegisteredRevision.repository_id == req.repository_id,
                RegisteredRevision.status == "active",
                RegisteredRevision.active_validation_id.is_not(None),
                RegisteredRevision.validation_trust_generation == repo.trust_generation,
            )
        )
        if reg is None:
            raise ValueError("Active immutable revision registration not found.")
        _assert_immutable_revision_str(reg.repository_revision)
        return _build_registered_revision_dto(reg, req)

    async def read_registered_manifest(self, request: ManifestReadRequest) -> ManifestReadResponse:
        req = ManifestReadRequest.model_validate(request.model_dump())
        reg = await self.session.scalar(
            select(RegisteredRevision)
            .join(Repository, Repository.id == RegisteredRevision.repository_id)
            .where(
                RegisteredRevision.id == req.revision_id,
                RegisteredRevision.application_id == req.application_id,
                RegisteredRevision.repository_id == req.repository_id,
                RegisteredRevision.repository_revision == req.repository_revision,
                RegisteredRevision.snapshot_id == req.snapshot_id,
                RegisteredRevision.status == "active",
                RegisteredRevision.active_validation_id.is_not(None),
                Repository.trust_status == "active",
                Repository.trust_generation.is_not(None),
                RegisteredRevision.validation_trust_generation == Repository.trust_generation,
            )
        )
        if reg is None:
            raise ValueError("Registered revision scope not found or inactive.")
        artifact = await self.session.scalar(select(Artifact).where(Artifact.id == reg.manifest_artifact_id))
        return _validate_manifest_artifact_and_read(reg, artifact, self.blob_store)

    async def read_manifest_for_validation(self, request: ManifestReadRequest) -> ManifestReadResponse:
        """Integrity-check historical manifest bytes before issuing a new validation identity."""
        req = ManifestReadRequest.model_validate(request.model_dump())
        reg = await self.session.get(RegisteredRevision, req.revision_id)
        if (
            reg is None
            or reg.application_id != req.application_id
            or reg.repository_id != req.repository_id
            or reg.repository_revision != req.repository_revision
            or reg.snapshot_id != req.snapshot_id
        ):
            raise ValueError("Registered revision scope not found.")
        artifact = await self.session.get(Artifact, reg.manifest_artifact_id)
        return _validate_manifest_artifact_and_read(reg, artifact, self.blob_store)

    async def read_scoped_source_file(self, request: ScopedSourceFileReadRequest) -> ScopedSourceFileReadResponse:
        req = ScopedSourceFileReadRequest.model_validate(request.model_dump())
        inv = await self.session.scalar(
            select(DiagnosisInvocation).where(DiagnosisInvocation.execution_id == req.execution_id)
        )
        _validate_invocation_active_for_scope(
            inv,
            execution_id=req.execution_id,
            run_id=req.run_id,
            incident_id=req.incident_id,
            application_id=req.application_id,
            repository_id=req.repository_id,
            revision_id=req.revision_id,
            snapshot_id=req.snapshot_id,
        )
        reg = await self.session.scalar(
            select(RegisteredRevision).where(
                RegisteredRevision.id == req.revision_id,
                RegisteredRevision.application_id == req.application_id,
                RegisteredRevision.repository_id == req.repository_id,
                RegisteredRevision.snapshot_id == req.snapshot_id,
                RegisteredRevision.status == "active",
            )
        )
        repo = await self.session.get(Repository, req.repository_id)
        _validate_current_trust_pair(inv, reg, repo)
        if reg is None:
            raise ValueError("Registered revision is missing or revoked.")
        entry = await self.session.scalar(
            select(SourceManifestEntry).where(
                SourceManifestEntry.snapshot_id == req.snapshot_id,
                SourceManifestEntry.path == req.path,
                SourceManifestEntry.artifact_id == req.artifact_id,
            )
        )
        artifact = (
            await self.session.scalar(select(Artifact).where(Artifact.id == entry.artifact_id))
            if entry is not None
            else None
        )
        return _validate_source_file_entry_and_read(req, entry, artifact, self.blob_store)

    async def get_authoritative_artifact_metadata(
        self, request: ArtifactMetadataRequest
    ) -> AuthoritativeArtifactMetadataDTO:
        req = ArtifactMetadataRequest.model_validate(request.model_dump())
        inv = await self.session.scalar(
            select(DiagnosisInvocation).where(DiagnosisInvocation.execution_id == req.execution_id)
        )
        _validate_invocation_active_for_scope(
            inv,
            execution_id=req.execution_id,
            run_id=req.run_id,
            incident_id=req.incident_id,
            application_id=req.application_id,
            repository_id=req.repository_id,
            revision_id=req.revision_id,
            snapshot_id=req.snapshot_id,
        )
        binding = await self.session.scalar(
            select(ScopedArtifactBinding).where(
                ScopedArtifactBinding.artifact_id == req.artifact_id,
                ScopedArtifactBinding.incident_id == req.incident_id,
                ScopedArtifactBinding.revision_id == req.revision_id,
                ScopedArtifactBinding.snapshot_id == req.snapshot_id,
            )
        )
        reg = await self.session.scalar(
            select(RegisteredRevision).where(
                RegisteredRevision.id == req.revision_id,
                RegisteredRevision.snapshot_id == req.snapshot_id,
            )
        )
        repo = await self.session.get(Repository, req.repository_id)
        _validate_current_trust_pair(inv, reg, repo)
        artifact = await self.session.scalar(select(Artifact).where(Artifact.id == req.artifact_id))
        dto, _ = _validate_artifact_binding_metadata(req, binding, artifact)
        return dto

    async def read_scoped_incident_artifact(self, request: ScopedArtifactReadRequest) -> ScopedArtifactReadResponse:
        req = ScopedArtifactReadRequest.model_validate(request.model_dump())
        inv = await self.session.scalar(
            select(DiagnosisInvocation).where(DiagnosisInvocation.execution_id == req.execution_id)
        )
        _validate_invocation_active_for_scope(
            inv,
            execution_id=req.execution_id,
            run_id=req.run_id,
            incident_id=req.incident_id,
            application_id=req.application_id,
            repository_id=req.repository_id,
            revision_id=req.revision_id,
            snapshot_id=req.snapshot_id,
        )
        binding = await self.session.scalar(
            select(ScopedArtifactBinding).where(
                ScopedArtifactBinding.artifact_id == req.artifact_id,
                ScopedArtifactBinding.incident_id == req.incident_id,
                ScopedArtifactBinding.revision_id == req.revision_id,
                ScopedArtifactBinding.snapshot_id == req.snapshot_id,
            )
        )
        reg = await self.session.scalar(
            select(RegisteredRevision).where(
                RegisteredRevision.id == req.revision_id,
                RegisteredRevision.snapshot_id == req.snapshot_id,
            )
        )
        repo = await self.session.get(Repository, req.repository_id)
        _validate_current_trust_pair(inv, reg, repo)
        artifact = await self.session.scalar(select(Artifact).where(Artifact.id == req.artifact_id))
        meta, blob_key = _validate_artifact_binding_metadata(
            ArtifactMetadataRequest.model_validate(req.model_dump()),
            binding,
            artifact,
        )
        raw = self.blob_store.read_bytes(
            blob_key,
            expected_sha256=meta.sha256,
            expected_size_bytes=meta.size_bytes,
            max_bytes=req.max_bytes,
        )
        return ScopedArtifactReadResponse(**meta.model_dump(), content_bytes=raw)

    async def build_detached_readers(self, admission: InvocationAdmissionDTO) -> DetachedDiagnosisReaders:
        """Load and verify all scoped snapshot and incident artifacts into detached DTOs."""
        registration = await self.resolve_registered_revision(
            RegisteredRevisionRequest(
                application_id=admission.application_id,
                repository_id=admission.repository_id,
                revision_id=admission.revision_id,
            )
        )
        manifest_request = ManifestReadRequest(
            application_id=admission.application_id,
            repository_id=admission.repository_id,
            revision_id=admission.revision_id,
            repository_revision=admission.repository_revision,
            snapshot_id=admission.snapshot_id,
        )
        if (
            registration.repository_revision != admission.repository_revision
            or registration.snapshot_id != admission.snapshot_id
        ):
            raise ValueError("Registered revision does not match admitted snapshot coordinates.")
        manifest_response = await self.read_registered_manifest(manifest_request)
        manifest = parse_source_manifest(manifest_response.content_bytes)

        source_files: dict[tuple[str, str], ScopedSourceFileReadResponse] = {}
        for entry in manifest.files:
            file_req = ScopedSourceFileReadRequest(
                application_id=admission.application_id,
                incident_id=admission.incident_id,
                run_id=admission.run_id,
                execution_id=admission.execution_id,
                repository_id=admission.repository_id,
                revision_id=admission.revision_id,
                snapshot_id=admission.snapshot_id,
                path=entry.path,
                artifact_id=entry.artifact_id,
                expected_sha256=entry.sha256,
                expected_size_bytes=entry.size_bytes,
                max_bytes=max(1, entry.size_bytes),
            )
            source_files[(entry.path, entry.artifact_id)] = await self.read_scoped_source_file(file_req)

        bindings = (
            await self.session.scalars(
                select(ScopedArtifactBinding).where(
                    ScopedArtifactBinding.application_id == admission.application_id,
                    ScopedArtifactBinding.incident_id == admission.incident_id,
                    ScopedArtifactBinding.repository_id == admission.repository_id,
                    ScopedArtifactBinding.revision_id == admission.revision_id,
                    ScopedArtifactBinding.snapshot_id == admission.snapshot_id,
                    ScopedArtifactBinding.revoked.is_(False),
                )
            )
        ).all()
        artifact_metadata: dict[str, AuthoritativeArtifactMetadataDTO] = {}
        artifact_bytes: dict[str, bytes] = {}
        for binding in bindings:
            if binding.run_id is not None and binding.run_id != admission.run_id:
                continue
            if binding.execution_id is not None and binding.execution_id != admission.execution_id:
                continue
            art_req = ScopedArtifactReadRequest(
                application_id=admission.application_id,
                incident_id=admission.incident_id,
                run_id=admission.run_id,
                execution_id=admission.execution_id,
                repository_id=admission.repository_id,
                revision_id=admission.revision_id,
                snapshot_id=admission.snapshot_id,
                artifact_id=binding.artifact_id,
                max_bytes=MAX_INCIDENT_ARTIFACT_BYTES,
            )
            art_resp = await self.read_scoped_incident_artifact(art_req)
            artifact_metadata[binding.artifact_id] = AuthoritativeArtifactMetadataDTO(
                **art_resp.model_dump(exclude={"content_bytes"})
            )
            artifact_bytes[binding.artifact_id] = art_resp.content_bytes

        return DetachedDiagnosisReaders(
            admission=admission,
            registration=registration,
            manifest_response=manifest_response,
            source_files=source_files,
            artifact_metadata=artifact_metadata,
            artifact_bytes=artifact_bytes,
        )


def compute_diagnosis_result_sha256(
    *,
    incident_id: str,
    run_id: str,
    repository_revision: str,
    status: str,
    hypothesis: str,
    confidence_label: str,
    uncertainty: str,
    suggested_direction: str,
    evidence: list[dict[str, object]],
) -> str:
    """Compute canonical SHA-256 digest bound during human diagnosis review."""
    canonical = json.dumps(
        {
            "incident_id": incident_id,
            "run_id": run_id,
            "repository_revision": repository_revision,
            "status": status,
            "hypothesis": hypothesis,
            "confidence_label": confidence_label,
            "uncertainty": uncertainty,
            "suggested_direction": suggested_direction,
            "evidence": evidence,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return sha256(canonical).hexdigest()
