"""Read Repair context from the Manager's immutable revision and blob store."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..agents.repair.integrity import SnapshotError, SnapshotFile, TrustedSnapshot, distinct_paths
from ..agents.repair.models import SourceContext, SourceFile
from ..db.models import Artifact, Incident, SourceManifestEntry
from ..diagnosis.contracts import (
    MAX_SOURCE_FILE_BYTES,
    ManifestReadRequest,
    RegisteredRevisionDTO,
    RegisteredRevisionRequest,
    parse_source_manifest,
)
from ..diagnosis.repository import ManagerDiagnosisStore

# The trusted deployment callback returns only paths it both authorizes for edit
# and attests as regular with safe ancestry at capture of this exact registration.
SnapshotPolicy = Callable[[RegisteredRevisionDTO, str, str], Awaitable[tuple[str, ...]]]


@dataclass(frozen=True)
class RepairSnapshotScope:
    application_id: str
    incident_id: str
    run_id: str
    repository_id: str
    revision_id: str
    repository_revision: str
    snapshot_id: str

    @classmethod
    def from_incident(cls, incident: Incident, run_id: str) -> "RepairSnapshotScope":
        if not incident.repository_id or not incident.revision_id or not incident.snapshot_id:
            raise SnapshotError("Missing registered snapshot")
        return cls(
            incident.application_id,
            incident.id,
            run_id,
            incident.repository_id,
            incident.revision_id,
            incident.repository_revision,
            incident.snapshot_id,
        )


async def read_repair_snapshot(
    session: AsyncSession, scope: RepairSnapshotScope, policy: SnapshotPolicy
) -> tuple[SourceContext, TrustedSnapshot]:
    store = ManagerDiagnosisStore(session)
    registration = await store.resolve_registered_revision(
        RegisteredRevisionRequest(
            application_id=scope.application_id,
            repository_id=scope.repository_id,
            revision_id=scope.revision_id,
        )
    )
    if (registration.repository_revision, registration.snapshot_id) != (
        scope.repository_revision,
        scope.snapshot_id,
    ):
        raise SnapshotError("Registered snapshot changed")
    response = await store.read_registered_manifest(
        ManifestReadRequest(**registration.model_dump(exclude={"manifest_artifact_id", "manifest_sha256"}))
    )
    manifest = parse_source_manifest(response.content_bytes)
    allowed = await policy(registration, scope.incident_id, scope.run_id)
    if not isinstance(allowed, tuple) or not allowed or not distinct_paths(allowed):
        raise SnapshotError("Repair path authorization or provenance unavailable")
    entries = {entry.path: entry for entry in manifest.files}
    if not set(allowed) <= entries.keys():
        raise SnapshotError("Repair paths are outside the registered manifest")

    rows = (
        await session.execute(
            select(SourceManifestEntry, Artifact)
            .join(Artifact, Artifact.id == SourceManifestEntry.artifact_id)
            .where(
                SourceManifestEntry.application_id == scope.application_id,
                SourceManifestEntry.repository_id == scope.repository_id,
                SourceManifestEntry.revision_id == scope.revision_id,
                SourceManifestEntry.snapshot_id == scope.snapshot_id,
            )
        )
    ).all()
    metadata = {row.path: (row, artifact) for row, artifact in rows}
    sources = []
    files = []
    for path in allowed:
        entry = entries[path]
        if path not in metadata:
            raise SnapshotError("Missing registered source")
        row, artifact = metadata[path]
        expected = (entry.artifact_id, entry.sha256, entry.size_bytes)
        if (
            (row.artifact_id, row.sha256, row.size_bytes) != expected
            or (artifact.id, artifact.sha256, artifact.size_bytes) != expected
            or not artifact.is_immutable
            or artifact.kind != "source_file"
            or not artifact.blob_key
        ):
            raise SnapshotError("Inconsistent registered source")
        data = store.blob_store.read_bytes(
            artifact.blob_key,
            expected_sha256=entry.sha256,
            expected_size_bytes=entry.size_bytes,
            max_bytes=MAX_SOURCE_FILE_BYTES,
        )
        # This attestation comes from the deployment policy for this registration.
        files.append(SnapshotFile(path, data, "regular", True))
        sources.append(SourceFile(file_path=path, content=data.decode("utf-8"), content_hash=f"sha256:{entry.sha256}"))

    return (
        SourceContext(base_revision=scope.repository_revision, files=tuple(sources), allowed_files=allowed),
        TrustedSnapshot(
            scope.application_id, scope.incident_id, scope.run_id, scope.repository_revision, tuple(files), allowed
        ),
    )
