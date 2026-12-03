"""Offline checks for the Repair Agent request and result contracts."""

from copy import deepcopy

import pytest
from pydantic import TypeAdapter, ValidationError

from backend.app.agents.repair import (
    RepairError,
    RepairErrorCode,
    RepairProposal,
    RepairRequest,
    RepairResult,
)

DIGEST = "sha256:" + "a" * 64


@pytest.fixture
def request_payload() -> dict:
    return {
        "application_id": "app_demo",
        "incident_id": "inc_001",
        "run_id": "run_001",
        "diagnosis": {
            "incident_id": "inc_001",
            "run_id": "run_001",
            "status": "completed",
            "hypothesis": "The function returns the wrong default",
            "confidence_label": "medium",
            "uncertainty": "Requires isolated testing",
            "suggested_direction": "Correct the default",
            "evidence": [
                {
                    "file_path": "src/example.py",
                    "symbol": "default_value",
                    "start_line": 2,
                    "end_line": 2,
                    "repository_revision": "abc123",
                    "artifact_id": "art_code_001",
                    "excerpt": "    return None",
                }
            ],
        },
        "source_context": {
            "base_revision": "abc123",
            "files": [
                {
                    "file_path": "src/example.py",
                    "content": "def default_value():\n    return None\n",
                    "content_hash": DIGEST,
                }
            ],
            "allowed_files": ["src/example.py"],
        },
    }


def test_initial_request_round_trips(request_payload: dict) -> None:
    request = RepairRequest.model_validate(request_payload)

    assert request.revision_attempt == 0
    assert request.testing_feedback is None
    assert request.source_context.allowed_files == ("src/example.py",)
    assert RepairRequest.model_validate_json(request.model_dump_json()) == request


def test_rejects_mismatched_handoff_identity(request_payload: dict) -> None:
    other_run = deepcopy(request_payload)
    other_run["diagnosis"]["run_id"] = "another_run"
    with pytest.raises(ValidationError, match="repair incident and run"):
        RepairRequest.model_validate(other_run)

    request_payload["diagnosis"]["evidence"][0]["repository_revision"] = "other"
    with pytest.raises(ValidationError, match="source base revision"):
        RepairRequest.model_validate(request_payload)


def test_rejects_unknown_allowed_file(request_payload: dict) -> None:
    request_payload["source_context"]["allowed_files"] = ["src/other.py"]
    with pytest.raises(ValidationError, match="present in the source snapshot"):
        RepairRequest.model_validate(request_payload)


def test_revision_feedback_is_bound_to_same_base(request_payload: dict) -> None:
    request_payload["testing_feedback"] = {
        "candidate_id": "patch_001",
        "patch_hash": DIGEST,
        "base_revision": "abc123",
        "status": "failed",
        "checks": [
            {
                "name": "example",
                "status": "failed",
                "exit_code": 1,
                "evidence": "Unexpected default",
            }
        ],
    }
    with pytest.raises(ValidationError, match="requires a revision attempt"):
        RepairRequest.model_validate(request_payload)

    request_payload["revision_attempt"] = 1
    request = RepairRequest.model_validate(request_payload)
    assert request.testing_feedback is not None
    assert request.testing_feedback.candidate_id == "patch_001"

    request_payload["testing_feedback"]["base_revision"] = "other"
    with pytest.raises(ValidationError, match="feedback must match"):
        RepairRequest.model_validate(request_payload)


def test_result_contract_distinguishes_proposal_and_error() -> None:
    adapter = TypeAdapter(RepairResult)
    proposal = RepairProposal(
        base_revision="abc123",
        patch_hash=DIGEST,
        changed_files=("src/example.py",),
        diff=(
            "--- a/src/example.py\n+++ b/src/example.py\n"
            "@@ -2 +2 @@\n-    return None\n+    return 0\n"
        ),
        rationale="Return the expected default",
    )
    error = RepairError(code=RepairErrorCode.MANUAL_REVIEW, message="Needs review")
    assert proposal.verification_status == "unverified"
    assert adapter.validate_json(proposal.model_dump_json()) == proposal
    assert adapter.validate_json(error.model_dump_json()) == error

    with pytest.raises(ValidationError, match="patch_hash"):
        adapter.validate_python({**proposal.model_dump(), "patch_hash": "invalid"})
    with pytest.raises(ValidationError, match="frozen"):
        proposal.rationale = "Different rationale"
