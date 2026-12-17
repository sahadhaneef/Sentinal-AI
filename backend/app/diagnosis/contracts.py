"""Strict wire contracts for Manager-owned Diagnosis inputs and readers."""

from __future__ import annotations

import json
import re
import unicodedata
from hashlib import sha256
from typing import Literal, Protocol

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

MANIFEST_SCHEMA_VERSION = "sentinel.source-manifest.v1"
MAX_MANIFEST_BYTES = 1_048_576
MAX_MANIFEST_FILES = 10_000
MAX_SOURCE_FILE_BYTES = 4_194_304
MAX_SNAPSHOT_BYTES = 67_108_864
MAX_INCIDENT_ARTIFACT_BYTES = 16_777_216

_ARTIFACT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_MOVING_REVISIONS = {"head", "main", "master", "develop", "latest"}
_WINDOWS_RESERVED_NAMES = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{number}" for number in range(1, 10)),
    *(f"lpt{number}" for number in range(1, 10)),
    *(f"{device}{digit}" for device in ("com", "lpt") for digit in "¹²³"),
}


class ContractModel(BaseModel):
    """Reject unknown fields and coercion; instances are immutable wire values."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class InvocationAdmissionDTO(ContractModel):
    """Detached trusted admission; never contains a session or ORM instance."""

    execution_id: str = Field(min_length=1, max_length=128)
    run_id: str = Field(min_length=1, max_length=128)
    incident_id: str = Field(min_length=1, max_length=128)
    application_id: str = Field(min_length=1, max_length=128)
    repository_id: str = Field(min_length=1, max_length=128)
    revision_id: str = Field(min_length=1, max_length=128)
    repository_revision: str = Field(min_length=1, max_length=128)
    snapshot_id: str = Field(min_length=1, max_length=128)
    repository_trust_generation: int = Field(ge=1)
    revision_validation_id: str = Field(min_length=1, max_length=128)
    revision_validation_epoch: int = Field(ge=1)
    attempt_number: int = Field(ge=1)
    invocation_id: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=1, max_length=256, repr=False)
    deadline_at: AwareDatetime

    @field_validator("repository_revision")
    @classmethod
    def immutable_repository_revision(cls, value: str) -> str:
        if value != value.strip() or value.casefold() in _MOVING_REVISIONS:
            raise ValueError("repository_revision must be an immutable registered revision")
        return value


class SourceManifestFile(ContractModel):
    path: str = Field(min_length=1, max_length=1024)
    artifact_id: str = Field(min_length=1, max_length=128)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=0, le=MAX_SOURCE_FILE_BYTES)

    @field_validator("path")
    @classmethod
    def canonical_relative_path(cls, value: str) -> str:
        return validate_manifest_path(value)

    @field_validator("artifact_id")
    @classmethod
    def valid_artifact_id(cls, value: str) -> str:
        if not _ARTIFACT_ID_PATTERN.fullmatch(value):
            raise ValueError("artifact_id must be a portable opaque identifier")
        return value


class SourceManifest(ContractModel):
    schema_version: Literal[MANIFEST_SCHEMA_VERSION]
    application_id: str = Field(min_length=1, max_length=128)
    repository_id: str = Field(min_length=1, max_length=128)
    revision_id: str = Field(min_length=1, max_length=128)
    repository_revision: str = Field(min_length=1, max_length=128)
    snapshot_id: str = Field(min_length=1, max_length=128)
    files: list[SourceManifestFile] = Field(min_length=1, max_length=MAX_MANIFEST_FILES)

    @field_validator("repository_revision")
    @classmethod
    def immutable_repository_revision(cls, value: str) -> str:
        if value != value.strip() or value.casefold() in _MOVING_REVISIONS:
            raise ValueError("repository_revision must be an immutable registered revision")
        return value

    @model_validator(mode="after")
    def unique_files_within_snapshot_limit(self) -> SourceManifest:
        paths: set[str] = set()
        artifact_ids: set[str] = set()
        total_size = 0
        for entry in self.files:
            canonical_path = entry.path.casefold()
            if canonical_path in paths:
                raise ValueError(f"duplicate manifest path: {entry.path}")
            if entry.artifact_id in artifact_ids:
                raise ValueError(f"duplicate manifest artifact_id: {entry.artifact_id}")
            paths.add(canonical_path)
            artifact_ids.add(entry.artifact_id)
            total_size += entry.size_bytes
            if total_size > MAX_SNAPSHOT_BYTES:
                raise ValueError("manifest exceeds the maximum total snapshot size")
        return self


class ManifestScope(ContractModel):
    application_id: str
    repository_id: str
    revision_id: str
    repository_revision: str
    snapshot_id: str

    @field_validator("repository_revision")
    @classmethod
    def immutable_repository_revision(cls, value: str) -> str:
        if value != value.strip() or value.casefold() in _MOVING_REVISIONS:
            raise ValueError("repository_revision must be an immutable registered revision")
        return value


class RegisteredRevisionRequest(ContractModel):
    application_id: str
    repository_id: str
    revision_id: str


class RegisteredRevisionDTO(ManifestScope):
    manifest_artifact_id: str
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ManifestReadRequest(ManifestScope):
    pass


class ManifestReadResponse(ContractModel):
    application_id: str
    repository_id: str
    revision_id: str
    repository_revision: str
    snapshot_id: str
    artifact_id: str
    declared_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    declared_size_bytes: int = Field(ge=0, le=MAX_MANIFEST_BYTES)
    content_bytes: bytes


class ScopedArtifactReadRequest(ContractModel):
    application_id: str
    incident_id: str
    run_id: str
    execution_id: str
    repository_id: str
    revision_id: str
    snapshot_id: str
    artifact_id: str
    max_bytes: int = Field(gt=0, le=MAX_INCIDENT_ARTIFACT_BYTES)


class ScopedSourceFileReadRequest(ScopedArtifactReadRequest):
    path: str
    expected_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_size_bytes: int = Field(ge=0, le=MAX_SOURCE_FILE_BYTES)
    max_bytes: int = Field(gt=0, le=MAX_SOURCE_FILE_BYTES)

    @field_validator("path")
    @classmethod
    def safe_path(cls, value: str) -> str:
        return validate_manifest_path(value)

    @model_validator(mode="after")
    def enforce_read_limit(self) -> ScopedSourceFileReadRequest:
        if self.expected_size_bytes > self.max_bytes:
            raise ValueError("expected source size exceeds the requested read limit")
        return self


class ArtifactMetadataRequest(ScopedArtifactReadRequest):
    pass


class AuthoritativeArtifactMetadataDTO(ContractModel):
    application_id: str
    incident_id: str
    run_id: str
    execution_id: str
    repository_id: str
    revision_id: str
    snapshot_id: str
    artifact_id: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=0, le=MAX_INCIDENT_ARTIFACT_BYTES)
    content_type: str = Field(min_length=1, max_length=255)


class ScopedArtifactReadResponse(AuthoritativeArtifactMetadataDTO):
    content_bytes: bytes


class ScopedSourceFileReadResponse(ContractModel):
    application_id: str
    incident_id: str
    run_id: str
    execution_id: str
    repository_id: str
    revision_id: str
    snapshot_id: str
    path: str
    artifact_id: str
    declared_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    declared_size_bytes: int = Field(ge=0, le=MAX_SOURCE_FILE_BYTES)
    content_bytes: bytes

    @field_validator("path")
    @classmethod
    def safe_path(cls, value: str) -> str:
        return validate_manifest_path(value)


class EvidenceCitationDTO(ContractModel):
    repository_revision: str
    file_path: str
    artifact_id: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    excerpt: str

    @field_validator("file_path")
    @classmethod
    def safe_path(cls, value: str) -> str:
        return validate_manifest_path(value)

    @model_validator(mode="after")
    def valid_line_order(self) -> EvidenceCitationDTO:
        if self.end_line < self.start_line:
            raise ValueError("citation end_line must not precede start_line")
        return self


class RegisteredRevisionReader(Protocol):
    def resolve_registered_revision(self, request: RegisteredRevisionRequest) -> RegisteredRevisionDTO:
        """Resolve only an immutable revision registered for this application/repository."""


class ScopedManifestReader(Protocol):
    def read_registered_manifest(self, request: ManifestReadRequest) -> ManifestReadResponse:
        """Read a manifest bound to registered immutable revision coordinates."""


class ScopedSourceFileReader(Protocol):
    def read_scoped_source_file(self, request: ScopedSourceFileReadRequest) -> ScopedSourceFileReadResponse:
        """Read only the exact manifest-listed path and artifact within the admission scope."""


class AuthoritativeArtifactMetadataReader(Protocol):
    def get_authoritative_artifact_metadata(self, request: ArtifactMetadataRequest) -> AuthoritativeArtifactMetadataDTO:
        """Return persisted artifact scope and digest independently of the content read."""


class ScopedIncidentArtifactReader(Protocol):
    def read_scoped_incident_artifact(self, request: ScopedArtifactReadRequest) -> ScopedArtifactReadResponse:
        """Read an incident-linked artifact without accepting caller-selected filesystem paths."""


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key: {key}")
        result[key] = value
    return result


def validate_manifest_path(value: str) -> str:
    if (
        not value
        or value != value.strip()
        or "\\" in value
        or "\x00" in value
        or any(ord(ch) < 32 or 0x7F <= ord(ch) <= 0x9F or 0xD800 <= ord(ch) <= 0xDFFF for ch in value)
        or unicodedata.normalize("NFC", value) != value
    ):
        raise ValueError("path must be canonical, NFC-normalized POSIX text")
    parts = value.split("/")
    if (
        value.startswith("/")
        or any(part in {"", ".", ".."} for part in parts)
        or any(":" in part or part.endswith((" ", ".")) for part in parts)
    ):
        raise ValueError("path must be a safe repository-relative path")
    if any(any(char in part for char in '<>:"|?*') for part in parts):
        raise ValueError("path contains a non-portable character")
    if any(part.split(".", 1)[0].casefold() in _WINDOWS_RESERVED_NAMES for part in parts):
        raise ValueError("path contains a reserved file name")
    return value


def parse_source_manifest(content: bytes) -> SourceManifest:
    """Parse strict UTF-8 JSON bytes and enforce manifest and snapshot limits."""
    if len(content) > MAX_MANIFEST_BYTES:
        raise ValueError("manifest exceeds the maximum encoded size")
    try:
        decoded = content.decode("utf-8", errors="strict")
        payload = json.loads(
            decoded,
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=lambda value: (_ for _ in ()).throw(ValueError(f"invalid JSON constant: {value}")),
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("manifest must be valid UTF-8 JSON") from exc
    return SourceManifest.model_validate(payload)


def verify_content_bytes(content: bytes, *, expected_sha256: str, expected_size: int) -> None:
    """Verify exact stored bytes against trusted metadata, without text decoding."""
    if len(content) != expected_size:
        raise ValueError("artifact content size does not match trusted metadata")
    if sha256(content).hexdigest() != expected_sha256:
        raise ValueError("artifact content SHA-256 does not match trusted metadata")


def verify_registered_revision(request: RegisteredRevisionRequest, result: RegisteredRevisionDTO) -> None:
    expected = request.model_dump()
    actual = result.model_dump(include=set(expected))
    if actual != expected:
        raise ValueError("registered revision scope does not match request")


def verify_manifest_request_scope(admission: InvocationAdmissionDTO, request: ManifestReadRequest) -> None:
    expected = admission.model_dump(
        include={
            "application_id",
            "repository_id",
            "revision_id",
            "repository_revision",
            "snapshot_id",
        }
    )
    if request.model_dump() != expected:
        raise ValueError("manifest request scope does not match invocation admission")


def verify_scoped_artifact_request_scope(admission: InvocationAdmissionDTO, request: ScopedArtifactReadRequest) -> None:
    expected = admission.model_dump(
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
    if request.model_dump(include=set(expected)) != expected:
        raise ValueError("artifact request scope does not match invocation admission")


def verify_scoped_source_file_request_scope(
    admission: InvocationAdmissionDTO, request: ScopedSourceFileReadRequest
) -> None:
    expected = admission.model_dump(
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
    if request.model_dump(include=set(expected)) != expected:
        raise ValueError("source-file request scope does not match invocation admission")


def verify_manifest_response(
    admission: InvocationAdmissionDTO,
    request: ManifestReadRequest,
    registration: RegisteredRevisionDTO,
    response: ManifestReadResponse,
) -> SourceManifest:
    verify_manifest_request_scope(admission, request)
    request_fields = set(ManifestReadRequest.model_fields)
    if request.model_dump() != registration.model_dump(include=request_fields):
        raise ValueError("manifest request does not match registered revision")
    if response.model_dump(include=request_fields) != request.model_dump():
        raise ValueError("manifest response scope does not match request")
    if (
        response.artifact_id != registration.manifest_artifact_id
        or response.declared_sha256 != registration.manifest_sha256
    ):
        raise ValueError("manifest response metadata does not match registration")
    verify_content_bytes(
        response.content_bytes,
        expected_sha256=registration.manifest_sha256,
        expected_size=response.declared_size_bytes,
    )
    manifest = parse_source_manifest(response.content_bytes)
    expected_scope = registration.model_dump(exclude={"manifest_artifact_id", "manifest_sha256"})
    if manifest.model_dump(include=set(expected_scope)) != expected_scope:
        raise ValueError("manifest contents do not match registered immutable coordinates")
    return manifest


def verify_source_file_response(
    admission: InvocationAdmissionDTO,
    request: ScopedSourceFileReadRequest,
    response: ScopedSourceFileReadResponse,
) -> None:
    verify_scoped_source_file_request_scope(admission, request)
    expected_scope = request.model_dump(
        include={
            "application_id",
            "incident_id",
            "run_id",
            "execution_id",
            "repository_id",
            "revision_id",
            "snapshot_id",
            "path",
            "artifact_id",
        }
    )
    actual_scope = response.model_dump(include=set(expected_scope))
    if actual_scope != expected_scope:
        raise ValueError("source-file response scope does not match request")
    if (
        response.declared_sha256 != request.expected_sha256
        or response.declared_size_bytes != request.expected_size_bytes
    ):
        raise ValueError("source-file response metadata does not match manifest entry")
    verify_content_bytes(
        response.content_bytes,
        expected_sha256=request.expected_sha256,
        expected_size=request.expected_size_bytes,
    )


def verify_artifact_response(
    admission: InvocationAdmissionDTO,
    request: ArtifactMetadataRequest,
    metadata: AuthoritativeArtifactMetadataDTO,
    response: ScopedArtifactReadResponse,
) -> None:
    verify_scoped_artifact_request_scope(admission, request)
    expected_scope = request.model_dump(
        include={
            "application_id",
            "incident_id",
            "run_id",
            "execution_id",
            "repository_id",
            "revision_id",
            "snapshot_id",
            "artifact_id",
        }
    )
    if metadata.model_dump(include=set(expected_scope)) != expected_scope:
        raise ValueError("authoritative artifact metadata scope does not match request")
    if response.model_dump(exclude={"content_bytes"}) != metadata.model_dump():
        raise ValueError("artifact response metadata does not match authoritative metadata")
    if len(response.content_bytes) > request.max_bytes:
        raise ValueError("artifact content exceeds the requested read limit")
    verify_content_bytes(
        response.content_bytes,
        expected_sha256=metadata.sha256,
        expected_size=metadata.size_bytes,
    )


def verify_evidence_citation(
    citation: EvidenceCitationDTO,
    *,
    admission: InvocationAdmissionDTO,
    manifest: SourceManifest,
    source_request: ScopedSourceFileReadRequest,
    source_response: ScopedSourceFileReadResponse,
) -> None:
    verify_source_file_response(admission, source_request, source_response)
    if manifest.model_dump(
        include={
            "application_id",
            "repository_id",
            "revision_id",
            "repository_revision",
            "snapshot_id",
        }
    ) != admission.model_dump(
        include={
            "application_id",
            "repository_id",
            "revision_id",
            "repository_revision",
            "snapshot_id",
        }
    ):
        raise ValueError("citation manifest scope does not match invocation admission")
    if (
        citation.repository_revision != manifest.repository_revision
        or source_request.revision_id != manifest.revision_id
        or source_request.snapshot_id != manifest.snapshot_id
    ):
        raise ValueError("citation revision or snapshot does not match manifest")
    entry = next((item for item in manifest.files if item.path == citation.file_path), None)
    if (
        entry is None
        or entry.artifact_id != citation.artifact_id
        or entry.sha256 != source_request.expected_sha256
        or entry.size_bytes != source_request.expected_size_bytes
        or source_request.path != citation.file_path
        or source_request.artifact_id != citation.artifact_id
    ):
        raise ValueError("citation is not bound to an exact manifest entry")
    try:
        source_text = source_response.content_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValueError("cited source artifact is not valid UTF-8") from exc
    lines = source_text.splitlines()
    if citation.end_line > len(lines):
        raise ValueError("citation line range exceeds source artifact")
    expected_excerpt = "\n".join(lines[citation.start_line - 1 : citation.end_line])
    if citation.excerpt != expected_excerpt:
        raise ValueError("citation excerpt does not match the cited source line range")
