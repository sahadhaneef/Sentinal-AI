"""Tests for controlled patch application, hash verification, path traversal protection, and rollback."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import CandidateStaleError, ForbiddenError
from app.db.models import Incident, IncidentRun, PatchCandidate
from app.services.apply import PatchApplicationService, apply_unified_diff, compute_patch_hash


@pytest.fixture
def controlled_apply_test_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, legacy_repair_adapter):
    """Enable Apply only in this test via isolated settings and a temporary workspace."""
    from app.core.config import get_settings

    settings = get_settings().model_copy(deep=True)
    settings.controlled_apply_enabled = True
    settings.demo_app_id = "app_demo"
    settings.demo_workspace_path = str(tmp_path / "controlled_apply_workspace")
    monkeypatch.setattr("app.core.config.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.apply.get_settings", lambda: settings)
    return settings


async def _prepare_approved_current_candidate(session: AsyncSession, tmp_path: Path):
    from app.db.models import ApprovalDecision

    from .test_dispatcher_and_concurrency import _prepare_proposed_candidate

    incident, _, manager, candidate = await _prepare_proposed_candidate(session, tmp_path)
    testing = await manager.run_testing_stage(incident.id)
    assert testing["all_passed"] is True
    await manager.approve_candidate(
        incident.id,
        candidate.id,
        candidate.patch_hash,
        candidate.base_revision,
        "approve",
        "apply_test_reviewer",
        "trusted current evidence",
    )
    approval = await session.scalar(select(ApprovalDecision).where(ApprovalDecision.candidate_id == candidate.id))
    assert approval is not None
    return incident, manager, candidate, approval


def _write_apply_workspace(workspace: Path) -> None:
    source = workspace / "src" / "registration.py"
    source.parent.mkdir(parents=True)
    source.write_text(
        "def register_user(payload: dict) -> dict:\n"
        '    """Register a user. BUG: does not guard against missing profile."""\n'
        "    # BUG: This line will raise KeyError/AttributeError when profile is None\n"
        '    name = payload["profile"]["name"]\n'
        "    return create_user(name)\n\n"
        "def create_user(name: str) -> dict:\n"
        '    return {"status": "created", "name": name}\n',
        encoding="utf-8",
    )
    tests = workspace / "tests" / "test_registration.py"
    tests.parent.mkdir(parents=True)
    tests.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
        "from src.registration import register_user\n"
        "assert register_user({'profile': None})['name'] == 'Guest'\n",
        encoding="utf-8",
    )


async def _assert_apply_did_not_start(session: AsyncSession, candidate_id: str) -> None:
    from app.db.models import ApplicationAttempt

    assert (
        await session.scalar(select(ApplicationAttempt).where(ApplicationAttempt.candidate_id == candidate_id)) is None
    )


@pytest.mark.parametrize("trust_change", ["generation_advanced", "repository_revoked"])
async def test_stale_or_revoked_repository_trust_cannot_authorize_apply(
    db_session: AsyncSession,
    tmp_path: Path,
    controlled_apply_test_settings,
    trust_change: str,
):
    from app.core.errors import CandidateStaleError
    from app.db.models import PatchCandidate, Repository
    from app.services.blob_store import ContentAddressedBlobStore
    from app.services.manager import ManagerAgent

    incident, manager, candidate, _ = await _prepare_approved_current_candidate(db_session, tmp_path)
    repository = await db_session.get(Repository, candidate.repository_id)
    assert repository is not None and repository.trust_generation == candidate.repository_trust_generation
    trust = ManagerAgent(db_session)
    revoked = await trust.revoke_repository(
        repository.id,
        expected_generation=repository.trust_generation,
        actor_id="apply_test",
        reason=trust_change,
    )
    if trust_change == "generation_advanced":
        await trust.reactivate_repository(
            repository.id,
            expected_generation=revoked.trust_generation,
            actor_id="apply_test",
            reason=trust_change,
        )
        await trust.revalidate_revision(
            incident.revision_id,
            actor_id="apply_test",
            reason=trust_change,
            blob_store=ContentAddressedBlobStore(tmp_path / "blobs"),
        )

    with pytest.raises(CandidateStaleError):
        await manager.apply_approved_patch(incident.id, candidate.id, candidate.patch_hash, candidate.base_revision)

    await _assert_apply_did_not_start(db_session, candidate.id)
    historical_candidate = await db_session.get(PatchCandidate, candidate.id)
    assert historical_candidate is not None and historical_candidate.status == "stale"


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    [("revision_validation_id", "invalid_validation_id"), ("revision_validation_epoch", 999)],
)
async def test_invalid_candidate_revision_validation_provenance_cannot_authorize_apply(
    db_session: AsyncSession,
    tmp_path: Path,
    controlled_apply_test_settings,
    field: str,
    invalid_value: str | int,
):
    from app.core.errors import CandidateStaleError
    from app.db.models import PatchCandidate

    incident, manager, candidate, _ = await _prepare_approved_current_candidate(db_session, tmp_path)
    setattr(candidate, field, invalid_value)
    await db_session.commit()

    with pytest.raises(CandidateStaleError):
        await manager.apply_approved_patch(incident.id, candidate.id, candidate.patch_hash, candidate.base_revision)
    await _assert_apply_did_not_start(db_session, candidate.id)
    assert await db_session.get(PatchCandidate, candidate.id) is not None


@pytest.mark.parametrize("wrong_argument", ["candidate_id", "patch_hash"])
async def test_wrong_candidate_id_or_patch_hash_cannot_authorize_apply(
    db_session: AsyncSession,
    tmp_path: Path,
    controlled_apply_test_settings,
    wrong_argument: str,
):
    from app.core.errors import CandidateStaleError, NotFoundError

    incident, manager, candidate, _ = await _prepare_approved_current_candidate(db_session, tmp_path)
    candidate_id = "candidate_missing" if wrong_argument == "candidate_id" else candidate.id
    patch_hash = "sha256:" + "0" * 64 if wrong_argument == "patch_hash" else candidate.patch_hash

    with pytest.raises(NotFoundError if wrong_argument == "candidate_id" else CandidateStaleError):
        await manager.apply_approved_patch(incident.id, candidate_id, patch_hash, candidate.base_revision)
    await _assert_apply_did_not_start(db_session, candidate.id)


@pytest.mark.parametrize("field", ["workflow_run_id", "testing_run_id"])
async def test_testing_evidence_from_another_run_cannot_authorize_apply(
    db_session: AsyncSession,
    tmp_path: Path,
    controlled_apply_test_settings,
    field: str,
):
    from app.core.errors import TestsNotPassedError
    from app.db.models import ValidationResult

    incident, manager, candidate, _ = await _prepare_approved_current_candidate(db_session, tmp_path)
    evidence = await db_session.scalar(select(ValidationResult).where(ValidationResult.candidate_id == candidate.id))
    assert evidence is not None and evidence.status == "passed"
    setattr(evidence, field, "different_run_id")
    await db_session.commit()

    with pytest.raises(TestsNotPassedError):
        await manager.apply_approved_patch(incident.id, candidate.id, candidate.patch_hash, candidate.base_revision)
    await _assert_apply_did_not_start(db_session, candidate.id)


@pytest.mark.parametrize("legacy_record", ["candidate", "testing_result"])
async def test_legacy_apply_evidence_without_trust_provenance_is_rejected(
    db_session: AsyncSession,
    tmp_path: Path,
    controlled_apply_test_settings,
    legacy_record: str,
):
    from app.core.errors import CandidateStaleError, TestsNotPassedError
    from app.db.models import PatchCandidate, ValidationResult

    incident, manager, candidate, _ = await _prepare_approved_current_candidate(db_session, tmp_path)
    evidence = await db_session.scalar(select(ValidationResult).where(ValidationResult.candidate_id == candidate.id))
    assert evidence is not None
    if legacy_record == "candidate":
        for field in (
            "repository_id",
            "repository_trust_generation",
            "revision_id",
            "snapshot_id",
            "revision_validation_id",
            "revision_validation_epoch",
        ):
            setattr(candidate, field, None)
    else:
        for field in (
            "repository_id",
            "repository_trust_generation",
            "revision_id",
            "snapshot_id",
            "revision_validation_id",
            "revision_validation_epoch",
            "workflow_run_id",
            "testing_run_id",
        ):
            setattr(evidence, field, None)
    await db_session.commit()

    expected_error = CandidateStaleError if legacy_record == "candidate" else TestsNotPassedError
    with pytest.raises(expected_error):
        await manager.apply_approved_patch(incident.id, candidate.id, candidate.patch_hash, candidate.base_revision)
    await _assert_apply_did_not_start(db_session, candidate.id)
    assert await db_session.get(PatchCandidate, candidate.id) is not None
    historical_evidence = await db_session.get(ValidationResult, evidence.id)
    assert historical_evidence is not None and historical_evidence.status == "passed"


async def test_deleted_approval_cannot_authorize_apply(
    db_session: AsyncSession,
    tmp_path: Path,
    controlled_apply_test_settings,
):
    from app.core.errors import ApprovalRequiredError
    from app.db.models import ApprovalDecision

    incident, manager, candidate, approval = await _prepare_approved_current_candidate(db_session, tmp_path)
    await db_session.delete(approval)
    await db_session.commit()

    with pytest.raises(ApprovalRequiredError):
        await manager.apply_approved_patch(incident.id, candidate.id, candidate.patch_hash, candidate.base_revision)
    await _assert_apply_did_not_start(db_session, candidate.id)
    assert (
        await db_session.scalar(select(ApprovalDecision).where(ApprovalDecision.candidate_id == candidate.id)) is None
    )


async def test_approval_with_invalidated_trust_provenance_cannot_authorize_apply(
    db_session: AsyncSession,
    tmp_path: Path,
    controlled_apply_test_settings,
):
    from app.core.errors import ApprovalRequiredError

    incident, manager, candidate, approval = await _prepare_approved_current_candidate(db_session, tmp_path)
    approval.repository_trust_generation = candidate.repository_trust_generation + 1
    await db_session.commit()

    with pytest.raises(ApprovalRequiredError):
        await manager.apply_approved_patch(incident.id, candidate.id, candidate.patch_hash, candidate.base_revision)
    await _assert_apply_did_not_start(db_session, candidate.id)


async def test_current_provenance_and_approval_follow_real_apply_path(
    db_session: AsyncSession,
    tmp_path: Path,
    controlled_apply_test_settings,
):
    from app.db.models import ApplicationAttempt, PatchCandidate

    incident, manager, candidate, approval = await _prepare_approved_current_candidate(db_session, tmp_path)
    workspace = Path(controlled_apply_test_settings.demo_workspace_path)
    _write_apply_workspace(workspace)

    result = await manager.apply_approved_patch(
        incident.id, candidate.id, candidate.patch_hash, candidate.base_revision
    )

    assert result["status"] == "resolved"
    applied_candidate = await db_session.get(PatchCandidate, candidate.id)
    assert applied_candidate is not None and applied_candidate.status == "applied"
    attempt = await db_session.get(ApplicationAttempt, result["attempt_id"])
    assert attempt is not None and attempt.status == "resolved"
    assert attempt.candidate_id == candidate.id
    assert attempt.workflow_run_id == incident.active_run_id
    assert attempt.testing_run_id == candidate.testing_run_id
    assert attempt.repository_trust_generation == candidate.repository_trust_generation
    assert approval.repository_trust_generation == candidate.repository_trust_generation


def test_apply_unified_diff_unit():
    original = "def hello():\n    # comment\n    msg = 'bad'\n    return msg\n"
    diff = (
        "--- a/file.py\n"
        "+++ b/file.py\n"
        "@@ -1,4 +1,4 @@\n"
        " def hello():\n"
        "     # comment\n"
        "-    msg = 'bad'\n"
        "+    msg = 'good'\n"
        "     return msg\n"
    )
    patched = apply_unified_diff(original, diff)
    assert "msg = 'good'" in patched
    assert "msg = 'bad'" not in patched


def test_patch_hash_computation():
    diff = "--- a/test.py\n+++ b/test.py\n@@ -1 +1 @@\n-a\n+b\n"
    hash1 = compute_patch_hash(diff)
    # Windows CRLF should produce same hash after normalization
    hash2 = compute_patch_hash(diff.replace("\n", "\r\n"))
    assert hash1.startswith("sha256:")
    assert hash1 == hash2


async def test_strict_hash_mismatch_rejected(db_session: AsyncSession):
    service = PatchApplicationService(db_session)
    diff = "--- a/src/registration.py\n+++ b/src/registration.py\n@@ -1 +1 @@\n-a\n+b\n"
    wrong_hash = "sha256:0000000000000000000000000000000000000000000000000000000000000000"
    with pytest.raises(CandidateStaleError):
        service._verify_hash_strict(diff, wrong_hash)


async def test_path_traversal_blocked(db_session: AsyncSession):
    service = PatchApplicationService(db_session)
    traversal_paths = [
        "../outside.py",
        "../../etc/passwd",
        "/etc/shadow",
        "subdir/../../escape.py",
    ]
    for p in traversal_paths:
        with pytest.raises(ForbiddenError):
            service._assert_safe_path(p)


async def test_non_allowlisted_app_blocked(db_session: AsyncSession):
    service = PatchApplicationService(db_session)
    with pytest.raises(ForbiddenError):
        service._assert_allowed_app("unauthorized_production_app")


async def test_successful_patch_application_and_verification(db_session: AsyncSession, tmp_path: Path):
    """Real end-to-end patch application modifying target file and passing verification."""
    # Setup isolated test workspace
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    src_dir = workspace / "src"
    src_dir.mkdir()
    tests_dir = workspace / "tests"
    tests_dir.mkdir()

    # Original buggy file
    orig_code = (
        "def register_user(payload: dict) -> dict:\n"
        '    """Register a user. BUG: does not guard against missing profile."""\n'
        "    # BUG: This line will raise KeyError/AttributeError when profile is None\n"
        '    name = payload["profile"]["name"]\n'
        "    return create_user(name)\n"
        "\n"
        "def create_user(name: str) -> dict:\n"
        '    return {"status": "created", "name": name}\n'
        "\n"
        "def registration_handler(request_body: dict) -> dict:\n"
        "    try:\n"
        "        return register_user(request_body)\n"
        "    except (KeyError, TypeError, AttributeError) as e:\n"
        '        return {"error": f"Registration failed: {e}"}\n'
    )
    (src_dir / "registration.py").write_text(orig_code, encoding="utf-8")

    # Test file that verifies recovery
    test_code = (
        "import sys, os\n"
        "sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
        "from src.registration import registration_handler\n"
        "res = registration_handler({'profile': None})\n"
        "assert 'error' not in res, f'Failed with error: {res}'\n"
        "assert res.get('status') == 'created'\n"
        "print('PASS')\n"
    )
    (tests_dir / "test_registration.py").write_text(test_code, encoding="utf-8")

    # Patch that fixes the bug
    diff = (
        "--- a/src/registration.py\n"
        "+++ b/src/registration.py\n"
        "@@ -1,7 +1,8 @@\n"
        " def register_user(payload: dict) -> dict:\n"
        '     """Register a user. BUG: does not guard against missing profile."""\n'
        "     # BUG: This line will raise KeyError/AttributeError when profile is None\n"
        '-    name = payload["profile"]["name"]\n'
        '+    profile = payload.get("profile") or {}\n'
        '+    name = profile.get("name", "Guest")\n'
        "     return create_user(name)\n"
    )
    patch_hash = compute_patch_hash(diff)

    service = PatchApplicationService(db_session)
    service.settings.demo_workspace_path = str(workspace)

    incident = Incident(
        id="inc_test_apply",
        application_id="app_demo",
        source_event_id="evt_01",
        fingerprint="fp_apply_test",
        error_type="NullReferenceError",
        message="Test apply",
        repository_revision="abc123",
    )
    run = IncidentRun(id="run_test_apply", incident_id="inc_test_apply")
    candidate = PatchCandidate(
        id="patch_test_apply",
        incident_id="inc_test_apply",
        run_id="run_test_apply",
        version=1,
        base_revision="abc123",
        patch_hash=patch_hash,
        diff_content=diff,
        changed_files_json=json.dumps(["src/registration.py"]),
        status="approved",
    )

    db_session.add(incident)
    db_session.add(run)
    db_session.add(candidate)
    await db_session.commit()

    result = await service.apply(incident, run, candidate)

    assert result["status"] == "resolved"
    assert result["restore_status"] == "not_needed"
    # Check that file was actually modified
    modified_text = (src_dir / "registration.py").read_text(encoding="utf-8")
    assert 'profile = payload.get("profile") or {}' in modified_text
    assert 'name = payload["profile"]["name"]' not in modified_text


async def test_failed_verification_triggers_rollback(db_session: AsyncSession, tmp_path: Path):
    """If verification fails, snapshot must be restored completely."""
    workspace = tmp_path / "workspace_fail"
    workspace.mkdir()
    src_dir = workspace / "src"
    src_dir.mkdir()
    tests_dir = workspace / "tests"
    tests_dir.mkdir()

    orig_content = "# original content that should be restored\ndef untouched(): pass\n"
    (src_dir / "registration.py").write_text(orig_content, encoding="utf-8")

    # Test file that intentionally fails
    test_code = "import sys\nprint('Assertion failure simulation', file=sys.stderr)\nsys.exit(1)\n"
    (tests_dir / "test_registration.py").write_text(test_code, encoding="utf-8")

    diff = (
        "--- a/src/registration.py\n"
        "+++ b/src/registration.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-# original content that should be restored\n"
        "+# modified content that causes test failure\n"
        " def untouched(): pass\n"
    )
    patch_hash = compute_patch_hash(diff)

    service = PatchApplicationService(db_session)
    service.settings.demo_workspace_path = str(workspace)

    incident = Incident(
        id="inc_test_fail",
        application_id="app_demo",
        source_event_id="evt_02",
        fingerprint="fp_fail_test",
        error_type="NullReferenceError",
        message="Test fail",
        repository_revision="abc123",
    )
    run = IncidentRun(id="run_test_fail", incident_id="inc_test_fail")
    candidate = PatchCandidate(
        id="patch_test_fail",
        incident_id="inc_test_fail",
        run_id="run_test_fail",
        version=1,
        base_revision="abc123",
        patch_hash=patch_hash,
        diff_content=diff,
        changed_files_json=json.dumps(["src/registration.py"]),
        status="approved",
    )

    db_session.add(incident)
    db_session.add(run)
    db_session.add(candidate)
    await db_session.commit()

    result = await service.apply(incident, run, candidate)

    assert result["status"] == "unresolved"
    assert result["restore_status"] == "restored"
    # Ensure workspace file content was rolled back to original!
    restored_text = (src_dir / "registration.py").read_text(encoding="utf-8")
    assert restored_text == orig_content
