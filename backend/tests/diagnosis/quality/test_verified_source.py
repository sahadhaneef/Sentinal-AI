"""Exercise the Diagnosis-side reader composition using detached test doubles."""

import json
from hashlib import sha256
from unittest.mock import Mock

import pytest

from app.agents.diagnosis.quality import manager_contract_v1 as wire
from app.agents.diagnosis.quality.trusted_contract import InvocationContext
from app.agents.diagnosis.quality.verified_source import (
    VerifiedSnapshot,
    manager_admission,
    read_verified_incident_artifact,
)
from tests.diagnosis.quality.test_manager_contract_v1 import _admission, _manifest


@pytest.mark.parametrize("copy", [False, True])
@pytest.mark.parametrize("fault", [None, "scope", "registry", "hash", "bytes"])
def test_manifest_authority(fault: str | None, copy: bool) -> None:
    admission = _admission()
    content = _manifest()
    scope = admission.model_dump(include=set(wire.ManifestScope.model_fields))
    digest = sha256(content).hexdigest()
    record = wire.RegisteredRevisionDTO(
        **scope, manifest_artifact_id="manifest", manifest_sha256=digest
    )
    revisions, manifests = Mock(), Mock()
    revisions.resolve_registered_revision.return_value = record.model_copy(
        update={"snapshot_id": "foreign"} if fault == "registry" else {}
    )
    manifests.read_registered_manifest.return_value = wire.ManifestReadResponse(
        **(scope | ({"repository_id": "foreign"} if fault == "scope" else {})),
        artifact_id="manifest",
        declared_sha256="0" * 64 if fault == "hash" else digest,
        declared_size_bytes=len(content),
        content_bytes=b"x" * len(content) if fault == "bytes" else content,
    )
    context = manager_admission(admission)
    if copy:
        context = context.model_copy()
    assert context.model_dump() == admission.model_dump()
    if fault is None:
        VerifiedSnapshot(context, revisions, manifests)
    else:
        with pytest.raises(ValueError):
            VerifiedSnapshot(context, revisions, manifests)
    if fault == "registry":
        manifests.read_registered_manifest.assert_not_called()


@pytest.fixture
def snapshot() -> VerifiedSnapshot:
    admission = _admission()
    content = _manifest()
    scope = admission.model_dump(include=set(wire.ManifestScope.model_fields))
    digest = sha256(content).hexdigest()
    revisions, manifests = Mock(), Mock()
    revisions.resolve_registered_revision.return_value = wire.RegisteredRevisionDTO(
        **scope, manifest_artifact_id="manifest", manifest_sha256=digest
    )
    manifests.read_registered_manifest.return_value = wire.ManifestReadResponse(
        **scope,
        artifact_id="manifest",
        declared_sha256=digest,
        declared_size_bytes=len(content),
        content_bytes=content,
    )
    return VerifiedSnapshot(manager_admission(admission), revisions, manifests)


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "application_id",
        "repository_id",
        "revision_id",
        "snapshot_id",
        "execution_id",
        "run_id",
        "incident_id",
        "artifact_id",
        "path",
        "digest",
        "size",
        "bytes",
        "missing",
    ],
)
def test_source_read(snapshot: VerifiedSnapshot, fault: str | None) -> None:
    reader = Mock()

    def reply(request: wire.ScopedSourceFileReadRequest) -> wire.ScopedSourceFileReadResponse:
        values = request.model_dump(exclude={"expected_sha256", "expected_size_bytes", "max_bytes"})
        if fault in values:
            values[fault] = "foreign"
        return wire.ScopedSourceFileReadResponse(
            **values,
            declared_sha256="0" * 64 if fault == "digest" else request.expected_sha256,
            declared_size_bytes=0 if fault == "size" else request.expected_size_bytes,
            content_bytes=b"x" if fault == "bytes" else b"first\nsecond\nthird\n",
        )

    reader.read_scoped_source_file.side_effect = reply
    path = "missing.py" if fault == "missing" else "src/example.py"
    if fault is None:
        assert snapshot.read_source(path, reader) == "first\nsecond\nthird\n"
    else:
        with pytest.raises(ValueError):
            snapshot.read_source(path, reader)
    if fault == "missing":
        reader.read_scoped_source_file.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"excerpt": "fabricated"},
        {"start_line": 4},
        {"end_line": 4},
        {"artifact_id": "foreign"},
        {"repository_revision": "foreign"},
        {"file_path": "unlisted.py"},
        {"snapshot": "foreign"},
    ],
)
def test_citation_binding(snapshot: VerifiedSnapshot, change: dict[str, str | int]) -> None:
    reader = Mock()
    admission = _admission()
    content = b"first\nsecond\nthird\n"
    scope = admission.model_dump(
        exclude={
            "repository_revision",
            "attempt_number",
            "invocation_id",
            "idempotency_key",
            "deadline_at",
        }
    )
    reader.read_scoped_source_file.return_value = wire.ScopedSourceFileReadResponse(
        **scope,
        path="src/example.py",
        artifact_id="source-1",
        declared_sha256=sha256(content).hexdigest(),
        declared_size_bytes=len(content),
        content_bytes=content,
    )
    citation = wire.EvidenceCitationDTO(
        repository_revision=admission.repository_revision,
        file_path="src/example.py",
        artifact_id="source-1",
        start_line=2,
        end_line=3,
        excerpt="second\nthird",
    ).model_copy(update={key: value for key, value in change.items() if key != "snapshot"})
    snapshot_id = str(change.get("snapshot", admission.snapshot_id))
    if change:
        with pytest.raises(ValueError):
            snapshot.verify_citation(citation, reader, snapshot_id=snapshot_id)
    else:
        snapshot.verify_citation(citation, reader, snapshot_id=snapshot_id)


@pytest.mark.parametrize("fault", [None, "repository_id", "snapshot_id", "execution_id", "hash"])
def test_incident_metadata_authority(fault: str | None) -> None:
    admission = _admission()
    scope = admission.model_dump(
        exclude={
            "repository_revision",
            "attempt_number",
            "invocation_id",
            "idempotency_key",
            "deadline_at",
        }
    ) | {"artifact_id": "log"}
    request = wire.ScopedArtifactReadRequest(**scope, max_bytes=3)
    metadata_reader, content_reader = Mock(), Mock()
    metadata = wire.AuthoritativeArtifactMetadataDTO(
        **(scope | ({fault: "foreign"} if fault in scope else {})),
        sha256=sha256(b"log").hexdigest(),
        size_bytes=3,
        content_type="text/plain",
    )
    metadata_reader.get_authoritative_artifact_metadata.return_value = metadata
    content_reader.read_scoped_incident_artifact.return_value = wire.ScopedArtifactReadResponse(
        **metadata.model_dump(),
        content_bytes=b"bad" if fault == "hash" else b"log",
    )
    if fault is None:
        assert (
            read_verified_incident_artifact(
                manager_admission(admission), request, metadata_reader, content_reader
            )
            == b"log"
        )
    else:
        with pytest.raises(ValueError):
            read_verified_incident_artifact(
                manager_admission(admission), request, metadata_reader, content_reader
            )
    if fault in scope:
        content_reader.read_scoped_incident_artifact.assert_not_called()


@pytest.mark.parametrize("value", [b"\xff", b'{"a": NaN}'])
def test_manifest_rejects_invalid_encoding_and_constants(value: bytes) -> None:
    with pytest.raises(ValueError):
        wire.parse_source_manifest(value)


@pytest.mark.parametrize("path", ["src/e\u0301.py", "src/a\t.py", "src/NUL.py", "src/../a"])
def test_manifest_path_portability(path: str) -> None:
    with pytest.raises(ValueError):
        wire.validate_manifest_path(path)


@pytest.mark.parametrize("content", [b"first\r\nsecond\r\n", b"\xff"])
def test_source_decoding_after_hash_verification(content: bytes) -> None:
    admission = _admission()
    manifest = json.loads(_manifest())
    digest = sha256(content).hexdigest()
    manifest["files"][0].update(sha256=digest, size_bytes=len(content))
    raw = json.dumps(manifest).encode()
    scope = admission.model_dump(include=set(wire.ManifestScope.model_fields))
    manifest_digest = sha256(raw).hexdigest()
    revisions, manifests, reader = Mock(), Mock(), Mock()
    revisions.resolve_registered_revision.return_value = wire.RegisteredRevisionDTO(
        **scope, manifest_artifact_id="manifest", manifest_sha256=manifest_digest
    )
    manifests.read_registered_manifest.return_value = wire.ManifestReadResponse(
        **scope,
        artifact_id="manifest",
        declared_sha256=manifest_digest,
        declared_size_bytes=len(raw),
        content_bytes=raw,
    )

    def reply(request: wire.ScopedSourceFileReadRequest) -> wire.ScopedSourceFileReadResponse:
        return wire.ScopedSourceFileReadResponse(
            **request.model_dump(exclude={"expected_sha256", "expected_size_bytes", "max_bytes"}),
            declared_sha256=digest,
            declared_size_bytes=len(content),
            content_bytes=content,
        )

    reader.read_scoped_source_file.side_effect = reply
    verified = VerifiedSnapshot(manager_admission(admission), revisions, manifests)
    if content == b"\xff":
        with pytest.raises(UnicodeDecodeError):
            verified.read_source("src/example.py", reader)
    else:
        verified.verify_citation(
            wire.EvidenceCitationDTO(
                repository_revision=admission.repository_revision,
                file_path="src/example.py",
                artifact_id="source-1",
                start_line=1,
                end_line=2,
                excerpt="first\nsecond",
            ),
            reader,
            snapshot_id=admission.snapshot_id,
        )


@pytest.mark.parametrize(
    "field,value",
    [
        ("application_id", "../foreign"),
        ("repository_id", "repo/name"),
        ("revision_id", "rev:name"),
        ("execution_id", "exec name"),
        ("attempt_number", 0),
        ("invocation_id", ".."),
        ("deadline_at", 1_799_999_999),
        ("idempotency_key", ""),
    ],
)
@pytest.mark.parametrize("construction", ["copy", "construct"])
def test_invalid_admission_reaches_no_reader(field: str, value: object, construction: str) -> None:
    context = manager_admission(_admission())
    if construction == "copy":
        invalid = context.model_copy(update={field: value})
    else:
        invalid = type(context).model_construct(**(context.model_dump() | {field: value}))
    _assert_no_reader_for_invalid_admission(invalid)


def _assert_no_reader_for_invalid_admission(context: InvocationContext) -> None:
    revisions, manifests, metadata, content = Mock(), Mock(), Mock(), Mock()
    request = wire.ScopedArtifactReadRequest(
        **_admission().model_dump(
            include=set(wire.ScopedArtifactReadRequest.model_fields) - {"artifact_id", "max_bytes"}
        ),
        artifact_id="log",
        max_bytes=3,
    )
    with pytest.raises(ValueError):
        VerifiedSnapshot(context, revisions, manifests)
    with pytest.raises(ValueError):
        read_verified_incident_artifact(context, request, metadata, content)
    assert all(not reader.mock_calls for reader in (revisions, manifests, metadata, content))


def test_missing_required_admission_field_reaches_no_reader() -> None:
    context = manager_admission(_admission())
    invalid = type(context).model_construct(**context.model_dump(exclude={"deadline_at"}))
    _assert_no_reader_for_invalid_admission(invalid)
