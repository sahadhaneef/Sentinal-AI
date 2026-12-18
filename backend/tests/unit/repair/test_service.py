"""Offline diagnosis-to-proposal tests for the Repair Agent service."""

import asyncio
import json
from hashlib import sha256
from typing import cast

import pytest

from backend.app.agents.repair import (
    DiagnosisInfo,
    RepairAgent,
    RepairError,
    RepairErrorCode,
    RepairProposal,
    RepairRequest,
    SnapshotFile,
    SourceContext,
    SourceFile,
    TrustedSnapshot,
)
from backend.app.agents.repair.mock_provider import MockProvider
from backend.app.agents.repair.provider import ProviderErrorCode, RepairPrompt
from backend.app.agents.repair.service import RepairAgentService

DIFF = "--- a/example.py\n+++ b/example.py\n@@ -1 +1 @@\n-return None\n+return 0\n"
RATIONALE = "Return the expected default."


@pytest.fixture
def repair_request() -> RepairRequest:
    return RepairRequest(
        application_id="app_demo",
        incident_id="inc_001",
        run_id="run_001",
        diagnosis=DiagnosisInfo(
            incident_id="inc_001",
            run_id="run_001",
            status="completed",
            hypothesis="Wrong default",
            confidence_label="medium",
            uncertainty="",
            suggested_direction="Correct the default",
            evidence=(),
        ),
        source_context=SourceContext(
            base_revision="abc123",
            files=(
                SourceFile(
                    file_path="example.py",
                    content="return None\n",
                    content_hash="sha256:" + sha256(b"return None\n").hexdigest(),
                ),
            ),
            allowed_files=("example.py",),
        ),
    )


class OfflineResolver:
    def __init__(self, *files: tuple[str, bytes]) -> None:
        self.files = files

    async def resolve(self, application_id: str, incident_id: str, run_id: str) -> TrustedSnapshot:
        assert (application_id, incident_id, run_id) == (
            "app_demo",
            "inc_001",
            "run_001",
        )
        return TrustedSnapshot(
            "app_demo",
            "inc_001",
            "run_001",
            "abc123",
            tuple(SnapshotFile(path, data, "regular", True) for path, data in self.files),
            tuple(path for path, _ in self.files),
        )


@pytest.fixture
def resolver() -> OfflineResolver:
    return OfflineResolver(("example.py", b"return None\n"))


def test_mock_workflow_returns_verified_proposal(
    repair_request: RepairRequest,
    resolver: OfflineResolver,
) -> None:
    class RecordingMock(MockProvider):
        async def complete(self, prompt: RepairPrompt) -> str:
            assert "Wrong default" in prompt.user
            assert "return None" in prompt.user
            assert "exactly two string fields, diff and rationale, and no other fields" in prompt.system
            assert "must end with an LF (\\n in JSON)" in prompt.system
            return await super().complete(prompt)

    agent: RepairAgent = RepairAgentService(
        RecordingMock(json.dumps({"diff": DIFF, "rationale": RATIONALE})),
        snapshot_resolver=resolver,
    )

    proposal = asyncio.run(agent.propose(repair_request))

    assert isinstance(proposal, RepairProposal)
    assert proposal.verification_status == "verified"
    assert proposal.base_revision == "abc123"
    assert proposal.changed_files == ("example.py",)
    assert proposal.diff == DIFF
    assert proposal.rationale == RATIONALE
    assert proposal.patch_hash == "sha256:" + sha256(DIFF.encode("utf-8")).hexdigest()
    assert asyncio.run(agent.propose(repair_request)) == proposal


def test_extracts_multiple_files_without_treating_hunk_text_as_headers(
    repair_request: RepairRequest,
) -> None:
    diff = (
        "--- a/example.py\n+++ b/example.py\n"
        "@@ -1 +1 @@\n--- a/inside.py\n+++ b/inside.py\n"
        "--- another.py\n+++ another.py\n"
        "@@ -1 +1 @@\n-old\n+new\n"
    )
    files = (("example.py", b"-- a/inside.py\n"), ("another.py", b"old\n"))
    context = SourceContext(
        base_revision="abc123",
        files=tuple(
            SourceFile(
                file_path=path,
                content=data.decode(),
                content_hash="sha256:" + sha256(data).hexdigest(),
            )
            for path, data in files
        ),
        allowed_files=tuple(path for path, _ in files),
    )
    repair_request = repair_request.model_copy(update={"source_context": context})
    agent = RepairAgentService(
        MockProvider(json.dumps({"diff": diff, "rationale": RATIONALE})),
        snapshot_resolver=OfflineResolver(*files),
    )

    proposal = asyncio.run(agent.propose(repair_request))

    assert isinstance(proposal, RepairProposal)
    assert proposal.changed_files == ("example.py", "another.py")


@pytest.mark.parametrize(
    "response",
    [
        "invalid JSON",
        "[]",
        json.dumps({"diff": DIFF, "rationale": RATIONALE, "verification_status": "verified"}),
        json.dumps({"diff": DIFF, "rationale": RATIONALE, "patch_hash": "forged"}),
        json.dumps({"diff": DIFF, "rationale": RATIONALE, "base_revision": "forged"}),
        json.dumps({"diff": DIFF}),
        json.dumps({"diff": DIFF, "rationale": 123}),
        json.dumps({"diff": DIFF, "rationale": RATIONALE, "changed_files": []}),
        json.dumps({"diff": "", "rationale": RATIONALE}),
        json.dumps({"diff": DIFF, "rationale": "   "}),
        json.dumps({"diff": DIFF, "rationale": "a" * 2_001}),
        json.dumps({"diff": "no patch headers", "rationale": RATIONALE}),
        json.dumps({"diff": "--- a/example.py\n+++ b/example.py\n", "rationale": RATIONALE}),
        '{"diff":"","diff":' + json.dumps(DIFF) + ',"rationale":"duplicate"}',
    ],
)
def test_rejects_invalid_providers_responses(
    repair_request: RepairRequest,
    response: str,
    resolver: OfflineResolver,
) -> None:
    agent = RepairAgentService(MockProvider(response), snapshot_resolver=resolver)
    result = asyncio.run(agent.propose(repair_request))

    assert isinstance(result, RepairError)
    assert result.code == RepairErrorCode.INVALID_PROPOSAL


@pytest.mark.parametrize(
    "data",
    ["", None, " " * 512_001, {"diff": DIFF}],
    ids=["empty", "missing", "oversized", "non-text"],
)
def test_invalid_provider_payload(repair_request: RepairRequest, resolver: OfflineResolver, data: object) -> None:
    agent = RepairAgentService(MockProvider(cast(str, data)), snapshot_resolver=resolver)
    result = asyncio.run(agent.propose(repair_request))
    assert isinstance(result, RepairError)
    assert result.code == RepairErrorCode.INVALID_PROPOSAL


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        ("private-non-json", "invalid_json"),
        ('{"private-key":1,"private-key":2}', "duplicate_json_field"),
        ('{"diff":"private"}', "missing_response_field"),
        (json.dumps({"diff": DIFF, "rationale": RATIONALE, "private-key": "secret"}), "unexpected_response_field"),
        (json.dumps({"diff": "", "rationale": "private"}), "invalid_diff_field"),
        (json.dumps({"diff": DIFF, "rationale": 1}), "invalid_rationale_field"),
        (json.dumps({"diff": DIFF[:-1], "rationale": RATIONALE}), "missing_final_lf"),
        (
            json.dumps({"diff": DIFF.replace("return None", "private source"), "rationale": RATIONALE}),
            "hunk_source_mismatch",
        ),
        (json.dumps({"diff": DIFF.replace("example.py", "private.py"), "rationale": RATIONALE}), "unauthorized_file"),
        (
            json.dumps({"diff": DIFF.replace("@@ -1 +1 @@", "@@ -1 +2 @@"), "rationale": RATIONALE}),
            "hunk_range_mismatch",
        ),
    ],
)
def test_invalid_proposal_diagnostic_is_fixed_and_sanitized(
    repair_request: RepairRequest, resolver: OfflineResolver, response: str, reason: str
) -> None:
    agent = RepairAgentService(MockProvider(response), snapshot_resolver=resolver)
    result = asyncio.run(agent.propose(repair_request))
    assert isinstance(result, RepairError)
    assert result.code == RepairErrorCode.INVALID_PROPOSAL
    assert result.message == f"The provider did not return a usable repair proposal ({reason})."


@pytest.mark.parametrize("payload", [{}, None, {"run_id": "private wrong run"}])
def test_invalid_runtime_request(repair_request: RepairRequest, payload: dict[str, str] | None) -> None:
    request = repair_request.model_copy(update=payload) if payload else cast(RepairRequest, payload)
    result = asyncio.run(RepairAgentService(MockProvider()).propose(request))
    assert isinstance(result, RepairError)
    assert result.code == RepairErrorCode.INVALID_INPUT
    assert result.message == "The repair request could not be validated."


@pytest.mark.parametrize("dependency", ["provider", "resolver"])
@pytest.mark.parametrize("cancel", [False, True])
def test_dependency_exceptions_respect_error_boundary(
    repair_request: RepairRequest,
    resolver: OfflineResolver,
    dependency: str,
    cancel: bool,
) -> None:
    def fail() -> None:
        if cancel:
            raise asyncio.CancelledError
        raise RuntimeError("private source and credentials")

    class BrokenProvider:
        async def complete(self, prompt: RepairPrompt) -> str:
            fail()
            pytest.fail("Expected dependency failure")

    class BrokenResolver:
        async def resolve(self, *identity: str) -> TrustedSnapshot:
            fail()
            pytest.fail("Expected dependency failure")

    agent = RepairAgentService(
        BrokenProvider() if dependency == "provider" else MockProvider(),
        snapshot_resolver=BrokenResolver() if dependency == "resolver" else resolver,
    )
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(agent.propose(repair_request))
        return
    result = asyncio.run(agent.propose(repair_request))
    assert isinstance(result, RepairError)
    assert result.code == RepairErrorCode.INTERNAL_ERROR
    assert result.message == "The repair attempt failed unexpectedly."


def test_manual_review_skips_the_provider(repair_request: RepairRequest) -> None:
    class UnexpectedProvider:
        async def complete(self, prompt: RepairPrompt) -> str:
            pytest.fail("Manual review must skip the provider")

    request = repair_request.model_copy(
        update={
            "diagnosis": repair_request.diagnosis.model_copy(update={"status": "manual_review"}),
        }
    )
    result = asyncio.run(RepairAgentService(UnexpectedProvider()).propose(request))

    assert isinstance(result, RepairError)
    assert result.code == RepairErrorCode.MANUAL_REVIEW


@pytest.mark.parametrize("code", list(ProviderErrorCode))
def test_provider_failure_returns_a_typed_error(
    repair_request: RepairRequest,
    code: ProviderErrorCode,
    resolver: OfflineResolver,
) -> None:
    agent = RepairAgentService(MockProvider(error_code=code), snapshot_resolver=resolver)

    result = asyncio.run(agent.propose(repair_request))

    assert isinstance(result, RepairError)
    assert result.code == RepairErrorCode.PROVIDER_ERROR
    assert code.value in result.message
    assert "Mock provider failure" not in result.message
