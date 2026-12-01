"""D4C.1 verified reads for the pinned Manager contract, without runtime registration."""

from pydantic import BaseModel

from . import manager_contract_v1 as wire
from .trusted_contract import InvocationContext

_MANIFEST_SCOPE = {
    "application_id",
    "repository_id",
    "revision_id",
    "repository_revision",
    "snapshot_id",
}
_READ_SCOPE = (_MANIFEST_SCOPE - {"repository_revision"}) | {
    "incident_id",
    "run_id",
    "execution_id",
}


def manager_admission(admission: BaseModel) -> InvocationContext:
    """Convert a detached Manager admission without relaxing worker identifier constraints."""
    wire_value = wire.InvocationAdmissionDTO.model_validate(admission.model_dump())
    return InvocationContext.model_validate(wire_value.model_dump())


def _validated_wire_admission(context: InvocationContext) -> wire.InvocationAdmissionDTO:
    """Revalidate the complete Diagnosis admission before widening its schema."""
    validated = InvocationContext.model_validate(context.model_dump(warnings=False), strict=True)
    return wire.InvocationAdmissionDTO.model_validate(validated.model_dump())


class VerifiedSnapshot:
    """Keep only the entries established by the authoritative scoped manifest read."""

    def __init__(
        self,
        context: InvocationContext,
        revisions: wire.RegisteredRevisionReader,
        manifests: wire.ScopedManifestReader,
    ) -> None:
        self._admission = _validated_wire_admission(context)
        lookup = wire.RegisteredRevisionRequest(
            **self._admission.model_dump(include=set(wire.RegisteredRevisionRequest.model_fields))
        )
        request = wire.ManifestReadRequest(**self._admission.model_dump(include=_MANIFEST_SCOPE))
        registration = wire.RegisteredRevisionDTO.model_validate(
            revisions.resolve_registered_revision(lookup).model_dump()
        )
        wire.verify_registered_revision(lookup, registration)
        if registration.model_dump(include=_MANIFEST_SCOPE) != request.model_dump():
            raise ValueError("registered revision does not match invocation scope")
        response = wire.ManifestReadResponse.model_validate(
            manifests.read_registered_manifest(request).model_dump()
        )
        manifest = wire.verify_manifest_response(self._admission, request, registration, response)
        self._manifest = manifest
        self._files = {entry.path: entry for entry in manifest.files}

    def _read(
        self, path: str, reader: wire.ScopedSourceFileReader
    ) -> tuple[wire.ScopedSourceFileReadRequest, wire.ScopedSourceFileReadResponse, str]:
        entry = self._files.get(wire.validate_manifest_path(path))
        if entry is None:
            raise ValueError("source path is absent from the verified manifest")
        request = wire.ScopedSourceFileReadRequest(
            **self._admission.model_dump(include=_READ_SCOPE),
            path=entry.path,
            artifact_id=entry.artifact_id,
            expected_sha256=entry.sha256,
            expected_size_bytes=entry.size_bytes,
            max_bytes=max(1, entry.size_bytes),
        )
        response = wire.ScopedSourceFileReadResponse.model_validate(
            reader.read_scoped_source_file(request).model_dump()
        )
        wire.verify_source_file_response(self._admission, request, response)
        return request, response, response.content_bytes.decode("utf-8", errors="strict")

    def read_source(self, path: str, reader: wire.ScopedSourceFileReader) -> str:
        """Return text only after verifying manifest membership, scope and exact bytes."""
        return self._read(path, reader)[2]

    def verify_citation(
        self,
        citation: wire.EvidenceCitationDTO,
        reader: wire.ScopedSourceFileReader,
        *,
        snapshot_id: str,
    ) -> None:
        """Bind evidence to its explicit snapshot and the exact verified source lines."""
        citation = wire.EvidenceCitationDTO.model_validate(citation.model_dump())
        if snapshot_id != self._admission.snapshot_id:
            raise ValueError("citation snapshot does not match invocation")
        request, response, _ = self._read(citation.file_path, reader)
        wire.verify_evidence_citation(
            citation,
            admission=self._admission,
            manifest=self._manifest,
            source_request=request,
            source_response=response,
        )


def read_verified_incident_artifact(
    context: InvocationContext,
    request: wire.ScopedArtifactReadRequest,
    metadata_reader: wire.AuthoritativeArtifactMetadataReader,
    content_reader: wire.ScopedIncidentArtifactReader,
) -> bytes:
    """Verify incident artifact bytes against separate authoritative metadata."""
    admission = _validated_wire_admission(context)
    request = wire.ScopedArtifactReadRequest.model_validate(request.model_dump())
    wire.verify_scoped_artifact_request_scope(admission, request)
    metadata = wire.AuthoritativeArtifactMetadataDTO.model_validate(
        metadata_reader.get_authoritative_artifact_metadata(
            wire.ArtifactMetadataRequest.model_validate(request.model_dump())
        ).model_dump()
    )
    scope = _READ_SCOPE | {"artifact_id"}
    if metadata.model_dump(include=scope) != request.model_dump(include=scope):
        raise ValueError("authoritative artifact scope does not match admitted request")
    if metadata.size_bytes > request.max_bytes:
        raise ValueError("authoritative artifact size exceeds admitted read limit")
    response = wire.ScopedArtifactReadResponse.model_validate(
        content_reader.read_scoped_incident_artifact(request).model_dump()
    )
    wire.verify_artifact_response(
        admission,
        wire.ArtifactMetadataRequest.model_validate(request.model_dump()),
        metadata,
        response,
    )
    return response.content_bytes
