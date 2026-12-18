"""Offline regression tests for the trusted snapshot handoff."""

import asyncio
import json
from dataclasses import replace
from hashlib import sha256
from typing import cast

import pytest
from pydantic import ValidationError

from backend.app.agents.repair import (
    DiagnosisInfo,
    RepairError,
    RepairErrorCode,
    RepairProposal,
    RepairRequest,
    SnapshotError,
    SnapshotFile,
    SourceContext,
    SourceFile,
    TrustedSnapshot,
)
from backend.app.agents.repair.mock_provider import MockProvider
from backend.app.agents.repair.provider import RepairPrompt
from backend.app.agents.repair.service import RepairAgentService

PATH = "src/example.py"
SOURCE = b"caf\xc3\xa9\r\n"
DIFF = f"--- a/{PATH}\n+++ b/{PATH}\n@@ -1 +1 @@\n-caf\u00e9\r\n+th\u00e9\r\n"
FILE = SnapshotFile(PATH, SOURCE, "regular", True)


def source_file(path: str, content: bytes) -> SourceFile:
    return SourceFile(
        file_path=path,
        content=content.decode(),
        content_hash="sha256:" + sha256(content).hexdigest(),
    )


@pytest.fixture
def handoff() -> tuple[RepairRequest, TrustedSnapshot]:
    request = RepairRequest(
        application_id="app",
        incident_id="incident",
        run_id="run",
        diagnosis=DiagnosisInfo(
            incident_id="incident",
            run_id="run",
            status="completed",
            hypothesis="Wrong label",
            confidence_label="high",
            uncertainty="",
            suggested_direction="Change the label",
            evidence=(),
        ),
        source_context=SourceContext(
            base_revision="revision",
            files=(source_file(PATH, SOURCE),),
            allowed_files=(PATH,),
        ),
    )
    return request, TrustedSnapshot(
        "app", "incident", "run", "revision", (FILE,), (PATH,)
    )


class Resolver:
    def __init__(self, snapshot: TrustedSnapshot | None) -> None:
        self.snapshot = snapshot

    async def resolve(
        self, application_id: str, incident_id: str, run_id: str
    ) -> TrustedSnapshot:
        assert (application_id, incident_id, run_id) == ("app", "incident", "run")
        return cast(TrustedSnapshot, self.snapshot)


class NoProviderCall:
    async def complete(self, prompt: RepairPrompt) -> str:
        pytest.fail("An invalid snapshot must be rejected before provider access")


def assert_snapshot_rejected(result: object) -> None:
    assert isinstance(result, RepairError)
    assert result.code == RepairErrorCode.INVALID_INPUT
    assert result.message == "The trusted source snapshot could not be verified."


def test_verified_identity_is_frozen(
    handoff: tuple[RepairRequest, TrustedSnapshot],
) -> None:
    request, snapshot = handoff
    provider = MockProvider(json.dumps({"diff": DIFF, "rationale": "Update label."}))
    agent = RepairAgentService(provider, snapshot_resolver=Resolver(snapshot))
    result = asyncio.run(agent.propose(request))
    assert isinstance(result, RepairProposal)
    assert result.verification_status == "verified"
    assert result.base_revision == "revision"
    assert result.diff == DIFF
    assert result.changed_files == (PATH,)
    assert result.patch_hash == "sha256:" + sha256(DIFF.encode()).hexdigest()
    for field in ("base_revision", "patch_hash", "diff", "changed_files"):
        with pytest.raises(ValidationError, match="frozen"):
            setattr(result, field, "changed")


def test_missing_snapshot_or_resolver(
    handoff: tuple[RepairRequest, TrustedSnapshot],
) -> None:
    request, _ = handoff
    for resolver in (None, Resolver(None)):
        agent = RepairAgentService(NoProviderCall(), snapshot_resolver=resolver)
        assert_snapshot_rejected(asyncio.run(agent.propose(request)))


@pytest.mark.parametrize("error_type", [SnapshotError, OSError, TimeoutError])
def test_unavailable_snapshot_is_sanitized(
    handoff: tuple[RepairRequest, TrustedSnapshot],
    error_type: type[Exception],
) -> None:
    class Unavailable:
        async def resolve(self, *identity: str) -> TrustedSnapshot:
            raise error_type("private workspace location")

    request, _ = handoff
    agent = RepairAgentService(NoProviderCall(), snapshot_resolver=Unavailable())
    assert_snapshot_rejected(asyncio.run(agent.propose(request)))


@pytest.mark.parametrize(
    "change",
    [
        {"base_revision": "stale"},
        {"application_id": "different"},
        {"incident_id": "different"},
        {"run_id": "different"},
        {"allowed_files": ()},
        {"allowed_files": ("missing.py", PATH)},
        {"files": ()},
        {"files": (None,)},
        {"files": [FILE]},
        {"files": (replace(FILE, kind="symlink"),)},
        {"files": (replace(FILE, kind="junction"),)},
        {"files": (replace(FILE, kind="reparse"),)},
        {"files": (replace(FILE, kind="unknown"),)},
        {"files": (replace(FILE, ancestors_safe=False),)},
        {"files": (replace(FILE, content=SOURCE.replace(b"\r\n", b"\n")),)},
        {"files": (FILE, replace(FILE, path="SRC/different.py"))},
        {"files": (FILE, replace(FILE, path="src"))},
    ],
)
def test_inconsistent_or_unsafe_snapshot(
    handoff: tuple[RepairRequest, TrustedSnapshot],
    change: dict[str, object],
) -> None:
    request, snapshot = handoff
    agent = RepairAgentService(
        NoProviderCall(), snapshot_resolver=Resolver(replace(snapshot, **change))
    )
    assert_snapshot_rejected(asyncio.run(agent.propose(request)))


@pytest.mark.parametrize(
    "file",
    [
        source_file(PATH, b"forged\n"),
        source_file(PATH, SOURCE).model_copy(
            update={"content_hash": "sha256:" + "0" * 64}
        ),
    ],
)
def test_request_hash_cannot_establish_trust(
    handoff: tuple[RepairRequest, TrustedSnapshot],
    file: SourceFile,
) -> None:
    request, snapshot = handoff
    context = SourceContext(
        base_revision="revision", files=(file,), allowed_files=(PATH,)
    )
    request = request.model_copy(update={"source_context": context})
    agent = RepairAgentService(NoProviderCall(), snapshot_resolver=Resolver(snapshot))
    assert_snapshot_rejected(asyncio.run(agent.propose(request)))


def test_trusted_allowlist_does_not_expand_request_scope(
    handoff: tuple[RepairRequest, TrustedSnapshot],
) -> None:
    request, snapshot = handoff
    other_path = "src/other.py"
    context = SourceContext(
        base_revision="revision",
        files=(*request.source_context.files, source_file(other_path, SOURCE)),
        allowed_files=(PATH,),
    )
    request = request.model_copy(update={"source_context": context})
    snapshot = replace(
        snapshot,
        files=(*snapshot.files, replace(FILE, path=other_path)),
        allowed_files=(PATH, other_path),
    )
    response = json.dumps({"diff": DIFF.replace(PATH, other_path), "rationale": "Edit"})
    agent = RepairAgentService(
        MockProvider(response), snapshot_resolver=Resolver(snapshot)
    )
    result = asyncio.run(agent.propose(request))
    assert isinstance(result, RepairError)
    assert result.code == RepairErrorCode.INVALID_PROPOSAL
    assert other_path not in result.message
