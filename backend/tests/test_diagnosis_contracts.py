from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from app.diagnosis.contracts import (
    ArtifactMetadataRequest,
    AuthoritativeArtifactMetadataDTO,
    EvidenceCitationDTO,
    InvocationAdmissionDTO,
    ManifestReadRequest,
    ManifestReadResponse,
    RegisteredRevisionDTO,
    RegisteredRevisionRequest,
    ScopedArtifactReadResponse,
    ScopedSourceFileReadRequest,
    ScopedSourceFileReadResponse,
    SourceManifest,
    parse_source_manifest,
    validate_manifest_path,
    verify_artifact_response,
    verify_evidence_citation,
    verify_manifest_request_scope,
    verify_manifest_response,
    verify_registered_revision,
    verify_scoped_artifact_request_scope,
    verify_scoped_source_file_request_scope,
    verify_source_file_response,
)


def _manifest(*, file_path: str = "src/example.py", artifact_id: str = "source-1") -> bytes:
    source = b"first\nsecond\nthird\n"
    payload = {
        "schema_version": "sentinel.source-manifest.v1",
        "application_id": "app-1",
        "repository_id": "repo-1",
        "revision_id": "rev-1",
        "repository_revision": "a" * 40,
        "snapshot_id": "snapshot-1",
        "files": [
            {
                "path": file_path,
                "artifact_id": artifact_id,
                "sha256": hashlib.sha256(source).hexdigest(),
                "size_bytes": len(source),
            }
        ],
    }
    return json.dumps(payload, separators=(",", ":")).encode()


def _admission() -> InvocationAdmissionDTO:
    return InvocationAdmissionDTO(
        execution_id="execution-1",
        run_id="run-1",
        incident_id="incident-1",
        application_id="app-1",
        repository_id="repo-1",
        revision_id="rev-1",
        repository_revision="a" * 40,
        snapshot_id="snapshot-1",
        repository_trust_generation=1,
        revision_validation_id="validation-1",
        revision_validation_epoch=1,
        attempt_number=1,
        invocation_id="invocation-1",
        idempotency_key="key-1",
        deadline_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
    )


def test_manifest_accepts_strict_valid_json() -> None:
    parsed = parse_source_manifest(_manifest())
    assert parsed.schema_version == "sentinel.source-manifest.v1"
    assert parsed.files[0].path == "src/example.py"


def test_manifest_rejects_missing_schema_version() -> None:
    payload = json.loads(_manifest())
    del payload["schema_version"]
    with pytest.raises(ValidationError, match="schema_version"):
        SourceManifest.model_validate(payload)


def test_invocation_admission_is_strict_immutable_and_requires_aware_deadline() -> None:
    admission = InvocationAdmissionDTO(
        execution_id="execution-1",
        run_id="run-1",
        incident_id="incident-1",
        application_id="app-1",
        repository_id="repo-1",
        revision_id="rev-1",
        repository_revision="a" * 40,
        snapshot_id="snapshot-1",
        repository_trust_generation=1,
        revision_validation_id="validation-1",
        revision_validation_epoch=1,
        attempt_number=1,
        invocation_id="invocation-1",
        idempotency_key="key-1",
        deadline_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
    )
    assert admission.attempt_number == 1
    with pytest.raises(ValidationError):
        InvocationAdmissionDTO.model_validate(admission.model_dump() | {"attempt_number": "1"})
    with pytest.raises(ValidationError):
        InvocationAdmissionDTO.model_validate(admission.model_dump() | {"repository_revision": "HEAD"})


def test_reader_requests_match_all_admission_scope_coordinates() -> None:
    admission = _admission()
    manifest_request = ManifestReadRequest(
        application_id="app-1",
        repository_id="repo-1",
        revision_id="rev-1",
        repository_revision="a" * 40,
        snapshot_id="snapshot-1",
    )
    verify_manifest_request_scope(admission, manifest_request)
    with pytest.raises(ValueError, match="invocation admission"):
        verify_manifest_request_scope(admission, manifest_request.model_copy(update={"repository_id": "foreign"}))

    artifact_fields = {
        "application_id": "app-1",
        "incident_id": "incident-1",
        "run_id": "run-1",
        "execution_id": "execution-1",
        "repository_id": "repo-1",
        "revision_id": "rev-1",
        "snapshot_id": "snapshot-1",
        "artifact_id": "artifact-1",
        "max_bytes": 100,
    }
    verify_scoped_artifact_request_scope(admission, ArtifactMetadataRequest(**artifact_fields))
    with pytest.raises(ValueError, match="invocation admission"):
        verify_scoped_artifact_request_scope(
            admission, ArtifactMetadataRequest(**(artifact_fields | {"run_id": "foreign"}))
        )

    source_request = ScopedSourceFileReadRequest(
        **{key: value for key, value in artifact_fields.items() if key not in {"artifact_id", "max_bytes"}},
        path="src/example.py",
        artifact_id="source-1",
        expected_sha256="0" * 64,
        expected_size_bytes=1,
        max_bytes=1,
    )
    verify_scoped_source_file_request_scope(admission, source_request)
    with pytest.raises(ValueError, match="invocation admission"):
        verify_scoped_source_file_request_scope(
            admission, source_request.model_copy(update={"execution_id": "foreign"})
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"schema_version": None},
        {"schema_version": "v1"},
        {"unknown": True},
        {"repository_revision": "main"},
        {"files": []},
        {"files": [{"path": "../secret", "artifact_id": "a", "sha256": "0" * 64, "size_bytes": 1}]},
        {"files": [{"path": "C:/secret", "artifact_id": "a", "sha256": "0" * 64, "size_bytes": 1}]},
        {"files": [{"path": "src/CON.txt", "artifact_id": "a", "sha256": "0" * 64, "size_bytes": 1}]},
        {"files": [{"path": "src/COM¹.py", "artifact_id": "a", "sha256": "0" * 64, "size_bytes": 1}]},
        {"files": [{"path": "src/com².txt", "artifact_id": "a", "sha256": "0" * 64, "size_bytes": 1}]},
        {"files": [{"path": "COM³/init.py", "artifact_id": "a", "sha256": "0" * 64, "size_bytes": 1}]},
        {"files": [{"path": "src/LPT¹", "artifact_id": "a", "sha256": "0" * 64, "size_bytes": 1}]},
        {"files": [{"path": "src/lpt².log", "artifact_id": "a", "sha256": "0" * 64, "size_bytes": 1}]},
        {"files": [{"path": "LPT³/out", "artifact_id": "a", "sha256": "0" * 64, "size_bytes": 1}]},
        {"files": [{"path": "src/a\x7f.py", "artifact_id": "a", "sha256": "0" * 64, "size_bytes": 1}]},
        {"files": [{"path": "src/a", "artifact_id": "a", "sha256": "A" * 64, "size_bytes": 1}]},
        {"files": [{"path": "src/a", "artifact_id": "a", "sha256": "0" * 64, "size_bytes": 4_194_305}]},
        {"files": [{"path": "src/a", "artifact_id": "a", "sha256": "0" * 64, "size_bytes": True}]},
    ],
)
def test_manifest_rejects_invalid_fields(changes: dict[str, object]) -> None:
    payload = json.loads(_manifest())
    payload.update(changes)
    with pytest.raises(ValidationError):
        SourceManifest.model_validate(payload)


def test_manifest_rejects_path_and_artifact_collisions() -> None:
    payload = json.loads(_manifest())
    entry = payload["files"][0].copy()
    payload["files"] = [entry, {**entry, "path": "SRC/EXAMPLE.PY", "artifact_id": "source-2"}]
    with pytest.raises(ValidationError, match="duplicate manifest path"):
        SourceManifest.model_validate(payload)

    payload["files"] = [entry, {**entry, "path": "src/other.py"}]
    with pytest.raises(ValidationError, match="duplicate manifest artifact_id"):
        SourceManifest.model_validate(payload)


def test_manifest_rejects_file_count_and_total_snapshot_limit() -> None:
    payload = json.loads(_manifest())
    entry = {
        "path": "src/file",
        "artifact_id": "source",
        "sha256": "0" * 64,
        "size_bytes": 0,
    }
    payload["files"] = [
        {**entry, "path": f"src/file-{index}", "artifact_id": f"source-{index}"} for index in range(10_001)
    ]
    with pytest.raises(ValidationError, match="at most 10000"):
        SourceManifest.model_validate(payload)

    payload["files"] = [
        {
            **entry,
            "path": f"src/file-{index}",
            "artifact_id": f"source-{index}",
            "size_bytes": 4_194_304,
        }
        for index in range(17)
    ]
    with pytest.raises(ValidationError, match="maximum total snapshot size"):
        SourceManifest.model_validate(payload)


def test_manifest_rejects_duplicate_json_keys_and_size_limit() -> None:
    with pytest.raises(ValueError, match="duplicate JSON object key"):
        parse_source_manifest(b'{"schema_version":"a","schema_version":"b"}')
    with pytest.raises(ValueError, match="encoded size"):
        parse_source_manifest(b" " * (1_048_576 + 1))


def test_revision_and_manifest_response_are_bound_to_registered_scope() -> None:
    content = _manifest()
    digest = hashlib.sha256(content).hexdigest()
    request = RegisteredRevisionRequest(application_id="app-1", repository_id="repo-1", revision_id="rev-1")
    registration = RegisteredRevisionDTO(
        application_id="app-1",
        repository_id="repo-1",
        revision_id="rev-1",
        repository_revision="a" * 40,
        snapshot_id="snapshot-1",
        manifest_artifact_id="manifest-1",
        manifest_sha256=digest,
    )
    verify_registered_revision(request, registration)
    manifest_request = ManifestReadRequest(
        application_id="app-1",
        repository_id="repo-1",
        revision_id="rev-1",
        repository_revision="a" * 40,
        snapshot_id="snapshot-1",
    )
    response = ManifestReadResponse(
        application_id="app-1",
        repository_id="repo-1",
        revision_id="rev-1",
        repository_revision="a" * 40,
        snapshot_id="snapshot-1",
        artifact_id="manifest-1",
        declared_sha256=digest,
        declared_size_bytes=len(content),
        content_bytes=content,
    )
    admission = _admission()
    assert verify_manifest_response(admission, manifest_request, registration, response).snapshot_id == "snapshot-1"
    with pytest.raises(ValueError, match="invocation admission"):
        verify_manifest_response(
            admission,
            manifest_request.model_copy(update={"snapshot_id": "foreign"}),
            registration,
            response,
        )
    with pytest.raises(ValueError, match="SHA-256"):
        verify_manifest_response(
            admission,
            manifest_request,
            registration,
            response.model_copy(update={"content_bytes": b"x" * len(content)}),
        )


def test_source_file_and_citation_are_bound_to_manifest_and_exact_lines() -> None:
    manifest = parse_source_manifest(_manifest())
    content = b"first\nsecond\nthird\n"
    request = ScopedSourceFileReadRequest(
        application_id="app-1",
        incident_id="incident-1",
        run_id="run-1",
        execution_id="execution-1",
        repository_id="repo-1",
        revision_id="rev-1",
        snapshot_id="snapshot-1",
        path="src/example.py",
        artifact_id="source-1",
        expected_sha256=hashlib.sha256(content).hexdigest(),
        expected_size_bytes=len(content),
        max_bytes=1024,
    )
    response = ScopedSourceFileReadResponse(
        application_id="app-1",
        incident_id="incident-1",
        run_id="run-1",
        execution_id="execution-1",
        repository_id="repo-1",
        revision_id="rev-1",
        snapshot_id="snapshot-1",
        path="src/example.py",
        artifact_id="source-1",
        declared_sha256=hashlib.sha256(content).hexdigest(),
        declared_size_bytes=len(content),
        content_bytes=content,
    )
    citation = EvidenceCitationDTO(
        repository_revision=manifest.repository_revision,
        file_path="src/example.py",
        artifact_id="source-1",
        start_line=2,
        end_line=3,
        excerpt="second\nthird",
    )
    admission = _admission()
    verify_evidence_citation(
        citation,
        admission=admission,
        manifest=manifest,
        source_request=request,
        source_response=response,
    )
    with pytest.raises(ValueError, match="excerpt"):
        verify_evidence_citation(
            citation.model_copy(update={"excerpt": "fabricated"}),
            admission=admission,
            manifest=manifest,
            source_request=request,
            source_response=response,
        )
    with pytest.raises(ValueError, match="scope"):
        verify_source_file_response(
            admission,
            request,
            response.model_copy(update={"execution_id": "foreign-execution"}),
        )


def test_scoped_artifact_read_requires_independent_matching_metadata() -> None:
    content = b"redacted incident log"
    digest = hashlib.sha256(content).hexdigest()
    scope = {
        "application_id": "app-1",
        "incident_id": "incident-1",
        "run_id": "run-1",
        "execution_id": "execution-1",
        "repository_id": "repo-1",
        "revision_id": "rev-1",
        "snapshot_id": "snapshot-1",
        "artifact_id": "log-1",
    }
    request = ArtifactMetadataRequest(**scope, max_bytes=1024)
    metadata = AuthoritativeArtifactMetadataDTO(
        **scope,
        sha256=digest,
        size_bytes=len(content),
        content_type="text/plain",
    )
    response = ScopedArtifactReadResponse(
        **metadata.model_dump(),
        content_bytes=content,
    )
    admission = _admission()
    verify_artifact_response(admission, request, metadata, response)
    with pytest.raises(ValueError, match="scope"):
        verify_artifact_response(
            admission,
            request,
            metadata.model_copy(update={"run_id": "foreign-run"}),
            response,
        )
    with pytest.raises(ValueError, match="SHA-256"):
        verify_artifact_response(
            admission,
            request,
            metadata,
            response.model_copy(update={"content_bytes": b"x" * len(content)}),
        )


@pytest.mark.parametrize("path", ["COM¹.txt", "LPT²", "src/\u0085file.py", "src/\u009f.py"])
def test_manifest_path_rejects_reserved_and_c1_control_names(path: str):
    with pytest.raises(ValueError):
        validate_manifest_path(path)
