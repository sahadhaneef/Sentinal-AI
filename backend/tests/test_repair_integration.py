"""Offline integration through the common API, Manager, and revision store."""

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.registry import AgentInput, AgentOutput, AgentProtocol, AgentRegistry, AgentType
from app.agents.repair.integrity import digest
from app.agents.repair.manager_adapter import RegisteredRepairAgent, configure_repair_from_settings
from app.agents.repair.mock_provider import MockProvider
from app.core.config import get_settings
from app.core.errors import (
    CandidateStaleError,
    ConflictError,
    ControlledApplyDisabledError,
    DiagnosisApprovalRequiredError,
)
from app.core.errors import TestsNotPassedError as ValidationEvidenceError
from app.db.models import (
    Application,
    ApprovalDecision,
    Artifact,
    Base,
    Diagnosis,
    DiagnosisInvocation,
    DiagnosisProvenance,
    Incident,
    IncidentEvent,
    IncidentRun,
    PatchCandidate,
    RegisteredRevision,
    Repository,
    ValidationResult,
)
from app.diagnosis.repository import compute_diagnosis_result_sha256
from app.services.apply import compute_patch_hash
from app.services.manager import ManagerAgent

PATH = "src/example.py"
SOURCE = b"-- old\r\n"
REVISION = "a" * 40
DIFF = f"--- a/{PATH}\n+++ b/{PATH}\n@@ -1 +1 @@\n--- old\r\n+++ new\r\n"
RESPONSE = json.dumps({"diff": DIFF, "rationale": "Update the label."})


class ObservingProvider(MockProvider):
    def __init__(self, session):
        super().__init__(RESPONSE)
        self.session = session
        self.prompts = []

    async def complete(self, prompt):
        assert not self.session.in_transaction()
        self.prompts.append(json.loads(prompt.user))
        return await super().complete(prompt)


class RunnerDouble(AgentProtocol):
    agent_type = AgentType.TESTING

    def __init__(self, *, simulated=False):
        self.simulated = simulated

    async def execute(self, inp: AgentInput) -> AgentOutput:
        return AgentOutput(
            success=True,
            data={
                "candidate_id": inp.extra["candidate_id"],
                "patch_hash": inp.extra["patch_hash"],
                "base_revision": inp.extra["base_revision"],
                **{
                    key: inp.extra[key]
                    for key in ("testing_invocation_id", "workflow_run_id", "testing_run_id", "trust_context")
                },
                "incident_id": inp.incident_id,
                "testing_attempt_number": 1,
                "is_final_attempt": True,
                "attempts": [],
                "environment_id": "offline-synthetic-test",
                "duration_ms": 1,
                **({"stub": True} if self.simulated else {}),
                "status": "passed" if self.simulated else "failed",
                "checks": [
                    {
                        "name": "check",
                        "status": "passed" if self.simulated else "failed",
                        "exit_code": 0 if self.simulated else 1,
                        "evidence": "private test output",
                        "duration_ms": 1,
                    }
                ],
            },
        )


@pytest.fixture
async def db_engine(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'repair.db').as_posix()}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine)() as session:
            session.add(
                Application(id="app_demo", name="Repair demo", workspace_key="demo", repository_revision=REVISION)
            )
            await session.commit()
        yield engine
    finally:
        await engine.dispose()


async def _seed_reviewed_diagnosis(db_session, manager, incident, run, repository, registered):
    run.state = incident.status = incident.current_stage = "awaiting_diagnosis_review"
    evidence = [
        {
            "file_path": PATH,
            "symbol": "",
            "start_line": 1,
            "end_line": 1,
            "repository_revision": REVISION,
            "artifact_id": "registered-evidence",
            "excerpt": SOURCE.decode(),
        }
    ]
    content = dict(
        incident_id=incident.id,
        run_id=run.id,
        repository_revision=REVISION,
        status="completed",
        hypothesis="Wrong label",
        confidence_label="high",
        uncertainty="",
        suggested_direction="Update label",
    )
    diagnosis = Diagnosis(
        **content,
        application_id="app_demo",
        repository_id=repository.id,
        revision_id=registered.revision_id,
        snapshot_id=registered.snapshot_id,
        result_sha256=compute_diagnosis_result_sha256(**content, evidence=evidence),
        evidence_json=json.dumps(evidence),
    )
    db_session.add(diagnosis)
    await db_session.flush()
    registration_row = await db_session.get(RegisteredRevision, registered.revision_id)
    binding = dict(
        repository_trust_generation=repository.trust_generation,
        revision_validation_id=registration_row.active_validation_id,
        revision_validation_epoch=registration_row.validation_epoch,
        execution_id=f"repair-fixture-diagnosis-{run.id}",
        run_id=run.id,
        incident_id=incident.id,
        application_id=incident.application_id,
        repository_id=registered.repository_id,
        revision_id=registered.revision_id,
        repository_revision=REVISION,
        snapshot_id=registered.snapshot_id,
    )
    invocation = DiagnosisInvocation(
        **binding,
        attempt_number=1,
        idempotency_key=f"repair-fixture-diagnosis-{run.id}",
        worker_kind="offline-fixture",
        status="accepted",
        deadline_at=datetime.now(UTC) + timedelta(minutes=1),
        accepted_diagnosis_id=diagnosis.id,
    )
    db_session.add(invocation)
    await db_session.flush()
    diagnosis.invocation_id = invocation.invocation_id
    db_session.add(
        DiagnosisProvenance(
            **binding,
            diagnosis_id=diagnosis.id,
            invocation_id=invocation.invocation_id,
            manifest_artifact_id=registered.manifest_artifact_id,
            manifest_sha256=registered.manifest_sha256,
            result_sha256=diagnosis.result_sha256,
        )
    )
    await db_session.commit()
    await manager.review_diagnosis(
        incident_id=incident.id,
        diagnosis_id=diagnosis.id,
        run_id=run.id,
        repository_revision=REVISION,
        diagnosis_sha256=diagnosis.result_sha256,
        decision="approve",
        actor_id="reviewer",
        actor_role="reviewer",
    )
    return diagnosis


@pytest.fixture
async def repair_case(client, db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(get_settings(), "artifact_store_path", str(tmp_path / "blobs"))
    manager = ManagerAgent(db_session)
    registry = AgentRegistry()
    monkeypatch.setattr("app.services.manager.get_registry", lambda: registry)
    manager.registry = registry

    repository = await manager.register_repository(application_id="app_demo", slug="repair-test")
    registered = await manager.register_immutable_revision(
        application_id="app_demo",
        repository_id=repository.id,
        repository_revision=REVISION,
        files={PATH: SOURCE},
    )
    incident, _ = await manager.create_or_deduplicate_incident(
        "app_demo",
        "event",
        "repair-fingerprint",
        "medium",
        "DemoError",
        "Wrong label",
        "",
        REVISION,
        repository.id,
        registered.revision_id,
        registered.snapshot_id,
    )
    run = await manager.start_run(incident.id, "reviewer")
    diagnosis = await _seed_reviewed_diagnosis(db_session, manager, incident, run, repository, registered)
    provider = ObservingProvider(db_session)

    async def policy(registration, incident_id, run_id):
        assert registration == registered
        assert (incident_id, run_id) == (incident.id, run.id)
        return (PATH,)

    registry.register(RegisteredRepairAgent(provider, policy))
    return manager, registry, incident, diagnosis, provider


async def test_api_persists_exact_candidate_and_blocks_stub_testing(repair_case, client, db_session):
    _, _, incident, _, provider = repair_case
    response = await client.post(f"/api/v1/incidents/{incident.id}/workflow/repair")
    assert response.status_code == 200, response.text
    result = response.json()["data"]
    assert result["status"] == "validating"
    candidate = await db_session.get(PatchCandidate, result["candidate_id"])
    artifact = await db_session.get(Artifact, candidate.diff_artifact_id)
    assert re.fullmatch(r"cand_[0-9a-f]{16}", candidate.id)
    assert re.fullmatch(r"test_[0-9a-f]{16}", candidate.testing_run_id)
    assert candidate.diff_content == artifact.content == DIFF
    assert candidate.patch_hash == artifact.sha256 == digest(DIFF.encode())
    assert artifact.is_immutable
    assert json.loads(candidate.changed_files_json) == [PATH]
    assert len(provider.prompts) == 1

    patch = await client.get(f"/api/v1/patches/{candidate.id}")
    assert patch.json()["data"]["diff"] == DIFF
    response = await client.post(f"/api/v1/incidents/{incident.id}/workflow/test")
    assert response.json()["data"]["status"] == "manual_review"
    assert await db_session.scalar(select(ValidationResult)) is None


@pytest.mark.parametrize("allowed", [(), ("outside.py",)])
async def test_policy_denial_fails_closed(repair_case, db_session, allowed):
    manager, registry, incident, _, provider = repair_case

    async def deny(*identity):
        return allowed

    registry.register(RegisteredRepairAgent(provider, deny))
    result = await manager.run_repair_stage(incident.id)
    assert result["status"] == "manual_review"
    assert not provider.prompts
    assert await db_session.scalar(select(PatchCandidate)) is None


async def test_builtin_repair_stub_cannot_advance_trusted_diagnosis(repair_case, db_session):
    from app.agents.registry import RepairAgentStub

    manager, registry, incident, _, _ = repair_case
    registry.register(RepairAgentStub())
    outcome = await manager.run_repair_stage(incident.id)
    assert outcome["status"] == "manual_review"
    assert await db_session.scalar(select(PatchCandidate)) is None


@pytest.mark.parametrize(
    "field",
    [
        "application_id",
        "repository_id",
        "repository_trust_generation",
        "revision_id",
        "repository_revision",
        "snapshot_id",
        "revision_validation_id",
        "revision_validation_epoch",
    ],
)
async def test_adapter_rejects_each_changed_trust_field_before_provider(repair_case, db_session, field):
    manager, registry, incident, _, provider = repair_case
    original = registry.get(AgentType.REPAIR)

    class TamperingAdapter(RegisteredRepairAgent):
        async def execute(self, inp):
            context = inp.extra["trust_context"]
            context[field] = 999 if isinstance(context[field], int) else "incorrect"
            return await super().execute(inp)

    registry.register(TamperingAdapter(provider, original.snapshot_policy))
    result = await manager.run_repair_stage(incident.id)
    assert result["status"] == "manual_review"
    assert "trust scope" in result["error"]
    assert not provider.prompts
    assert await db_session.scalar(select(PatchCandidate)) is None


async def test_unverified_proposal_is_rejected_by_adapter(repair_case, db_session, monkeypatch):
    from app.agents.repair.models import RepairProposal
    from app.agents.repair.service import RepairAgentService

    manager, _, incident, _, provider = repair_case

    async def unverified(self, request):
        return RepairProposal(
            verification_status="unverified",
            base_revision=REVISION,
            patch_hash=digest(DIFF.encode()),
            changed_files=(PATH,),
            diff=DIFF,
            rationale="Unverified synthetic result.",
        )

    monkeypatch.setattr(RepairAgentService, "propose", unverified)
    result = await manager.run_repair_stage(incident.id)
    assert result["status"] == "manual_review"
    assert "verification required" in result["error"]
    assert not provider.prompts
    assert await db_session.scalar(select(PatchCandidate)) is None


async def test_manager_revalidates_patch_even_with_a_valid_dto(repair_case, db_session):
    manager, registry, incident, _, provider = repair_case
    original = registry.get(AgentType.REPAIR)

    class InvalidPatchAdapter(RegisteredRepairAgent):
        async def execute(self, inp):
            result = await super().execute(inp)
            assert result.success
            invalid = DIFF.replace("-- old", "-- incorrect")
            result.data["diff"] = invalid
            result.data["patch_hash"] = digest(invalid.encode())
            return result

    registry.register(InvalidPatchAdapter(provider, original.snapshot_policy))
    result = await manager.run_repair_stage(incident.id)
    assert result["status"] == "manual_review"
    assert "independent trusted-source verification" in result["error"]
    assert await db_session.scalar(select(PatchCandidate)) is None


async def test_inconsistent_source_metadata_is_rejected(repair_case, db_session):
    manager, _, incident, _, provider = repair_case
    source = await db_session.scalar(select(Artifact).where(Artifact.kind == "source_file"))
    source.sha256 = "0" * 64
    await db_session.commit()
    outcome = await manager.run_repair_stage(incident.id)
    assert outcome["status"] == "manual_review"
    assert not provider.prompts
    assert await db_session.scalar(select(PatchCandidate)) is None


async def _set_apply_state(session, incident, candidate):
    run = await session.get(IncidentRun, incident.active_run_id)
    incident.status = incident.current_stage = run.state = candidate.status = "approved"
    await session.commit()


async def test_verified_candidate_cannot_reach_legacy_apply(repair_case, db_session, monkeypatch):
    manager, _, incident, _, _ = repair_case
    result = await manager.run_repair_stage(incident.id)
    candidate = await db_session.get(PatchCandidate, result["candidate_id"])
    await _set_apply_state(db_session, incident, candidate)
    with pytest.raises(ControlledApplyDisabledError):
        await manager.apply_approved_patch(incident.id, candidate.id, candidate.patch_hash, REVISION)
    monkeypatch.setattr(get_settings(), "controlled_apply_enabled", True)
    with pytest.raises(ConflictError, match="Controlled Apply"):
        await manager.apply_approved_patch(incident.id, candidate.id, candidate.patch_hash, REVISION)


@pytest.mark.parametrize("boundary", ["testing", "apply"])
@pytest.mark.parametrize(
    "damage",
    [
        "missing_artifact",
        "mutable_artifact",
        "mismatched_hash",
        "replaced_identity",
        "missing_record",
        "cleared_markers",
    ],
)
async def test_repair_candidate_provenance_fails_closed(repair_case, db_session, boundary, damage, monkeypatch):
    manager, registry, incident, _, _ = repair_case
    result = await manager.run_repair_stage(incident.id)
    candidate = await db_session.get(PatchCandidate, result["candidate_id"])
    artifact = await db_session.get(Artifact, candidate.diff_artifact_id)
    if damage == "missing_artifact":
        await db_session.delete(artifact)
    elif damage == "mutable_artifact":
        artifact.is_immutable = False
    elif damage == "mismatched_hash":
        candidate.patch_hash = "sha256:" + "0" * 64
    elif damage == "replaced_identity":
        candidate.diff_content = artifact.content = DIFF.replace("new", "different")
        candidate.patch_hash = artifact.sha256 = digest(candidate.diff_content.encode("utf-8"))
        artifact.size_bytes = len(candidate.diff_content.encode("utf-8"))
    else:
        if damage == "cleared_markers":
            artifact.is_immutable = False
            candidate.patch_hash = artifact.sha256 = compute_patch_hash(candidate.diff_content)
        event = await db_session.scalar(select(IncidentEvent).where(IncidentEvent.event_type == "validating"))
        payload = json.loads(event.payload_json)
        del payload["repair_provenance"]
        event.payload_json = json.dumps(payload)
    await db_session.commit()

    if boundary == "testing":

        class ForbiddenRunner(RunnerDouble):
            async def execute(self, inp):
                pytest.fail("A candidate with invalid provenance reached Testing")

        registry.register(ForbiddenRunner())
        outcome = await manager.run_testing_stage(incident.id)
        assert outcome["status"] == "manual_review"
        assert "provenance" in outcome["error"]
        assert await db_session.scalar(select(ValidationResult)) is None
    else:
        await _set_apply_state(db_session, incident, candidate)
        monkeypatch.setattr(get_settings(), "controlled_apply_enabled", True)
        with pytest.raises(ConflictError, match="provenance"):
            await manager.apply_approved_patch(incident.id, candidate.id, candidate.patch_hash, REVISION)


async def test_diagnosis_from_another_run_cannot_authorize_repair(repair_case, db_session):
    manager, _, incident, diagnosis, provider = repair_case
    diagnosis.run_id = "another-run"
    await db_session.commit()
    with pytest.raises(DiagnosisApprovalRequiredError):
        await manager.run_repair_stage(incident.id)
    assert not provider.prompts


async def test_retry_feedback_is_bound_to_prior_candidate(repair_case, db_session):
    manager, registry, incident, _, provider = repair_case
    registry.register(RunnerDouble())
    initial = await manager.run_repair_stage(incident.id)
    outcome = await manager.run_testing_stage(incident.id)
    assert outcome["status"] == "failed"
    assert incident.status == "revision_requested"
    revised = await manager.run_repair_stage(incident.id)
    assert revised["status"] == "validating"
    candidates = (await db_session.scalars(select(PatchCandidate).order_by(PatchCandidate.version))).all()
    assert [candidate.id for candidate in candidates] == [initial["candidate_id"], revised["candidate_id"]]
    assert [candidate.version for candidate in candidates] == [1, 2]
    assert candidates[0].testing_run_id != candidates[1].testing_run_id
    assert candidates[0].patch_hash == candidates[1].patch_hash
    feedback = provider.prompts[-1]["testing_feedback"]
    assert feedback["status"] == "failed"
    assert "private test output" not in json.dumps(feedback)


async def test_simulated_output_cannot_advance_candidate(repair_case, db_session):
    manager, registry, incident, _, _ = repair_case
    registry.register(RunnerDouble(simulated=True))
    result = await manager.run_repair_stage(incident.id)
    outcome = await manager.run_testing_stage(incident.id)
    candidate = await db_session.get(PatchCandidate, result["candidate_id"])
    assert outcome["status"] != "awaiting_approval"
    assert candidate.status == "failed"


async def test_result_rejected_when_registered_revision_changes_during_inference(repair_case, db_session):
    manager, registry, incident, _, provider = repair_case
    agent = registry.get(AgentType.REPAIR)

    class RevokingProvider(ObservingProvider):
        async def complete(self, prompt):
            result = await super().complete(prompt)
            revision = await db_session.get(RegisteredRevision, incident.revision_id)
            revision.status = "inactive"
            await db_session.commit()
            return result

    registry.register(RegisteredRepairAgent(RevokingProvider(provider.session), agent.snapshot_policy))
    outcome = await manager.run_repair_stage(incident.id)
    assert outcome["status"] == "manual_review"
    assert "trust context changed" in outcome["error"]
    assert await db_session.scalar(select(PatchCandidate)) is None


async def test_result_rejected_after_run_cancellation(repair_case, db_session):
    manager, registry, incident, _, _ = repair_case
    agent = registry.get(AgentType.REPAIR)

    class CancellingProvider(ObservingProvider):
        async def complete(self, prompt):
            result = await super().complete(prompt)
            run = await db_session.get(IncidentRun, incident.active_run_id)
            run.state, run.finished_at = "cancelled", datetime.now(UTC)
            await db_session.commit()
            return result

    registry.register(RegisteredRepairAgent(CancellingProvider(db_session), agent.snapshot_policy))
    with pytest.raises(ConflictError, match="cancelled"):
        await manager.run_repair_stage(incident.id)
    assert await db_session.scalar(select(PatchCandidate)) is None


class PassingRunner(RunnerDouble):
    async def execute(self, inp):
        output = await super().execute(inp)
        output.data["status"] = "passed"
        output.data["checks"][0].update(status="passed", exit_code=0)
        return output


async def test_revalidation_requires_new_verified_repair_workflow_and_testing_identity(repair_case, db_session):
    from app.diagnosis.contracts import RegisteredRevisionRequest
    from app.diagnosis.repository import ManagerDiagnosisStore

    manager, registry, incident, _, provider = repair_case
    incident_id, repository_id, revision_id = incident.id, incident.repository_id, incident.revision_id
    registry.register(PassingRunner())
    old_id = (await manager.run_repair_stage(incident_id))["candidate_id"]
    assert (await manager.run_testing_stage(incident_id))["all_passed"]
    old_candidate = await db_session.get(PatchCandidate, old_id)
    old_identity = (
        old_candidate.run_id,
        old_candidate.testing_run_id,
        old_candidate.patch_hash,
        old_candidate.repository_trust_generation,
        old_candidate.revision_validation_id,
        old_candidate.revision_validation_epoch,
    )
    old_validation = await db_session.scalar(select(ValidationResult).where(ValidationResult.candidate_id == old_id))
    old_validation_id = old_validation.id
    revoked = await manager.revoke_repository(
        repository_id, expected_generation=old_identity[3], actor_id="test", reason="retest lifecycle"
    )
    active = await manager.reactivate_repository(
        repository_id, expected_generation=revoked.trust_generation, actor_id="test", reason="retest lifecycle"
    )
    trust = await manager.revalidate_revision(revision_id, actor_id="test", reason="retest lifecycle")
    assert trust.repository_trust_generation == active.trust_generation == old_identity[3] + 2
    assert trust.revision_validation_id != old_identity[4]
    assert trust.revision_validation_epoch > old_identity[5]

    with pytest.raises(CandidateStaleError):
        await manager.approve_candidate(incident_id, old_id, old_identity[2], REVISION, "approve", "reviewer", None)
    await manager.cancel_run(incident_id, actor_id="reviewer")
    new_run = await manager.start_run(incident_id, "reviewer")
    current = await db_session.get(Incident, incident_id, populate_existing=True)
    repository = await db_session.get(Repository, repository_id, populate_existing=True)
    registered = await ManagerDiagnosisStore(db_session).resolve_registered_revision(
        RegisteredRevisionRequest(
            application_id=current.application_id,
            repository_id=repository_id,
            revision_id=revision_id,
        )
    )
    await _seed_reviewed_diagnosis(db_session, manager, current, new_run, repository, registered)

    async def new_policy(registration, requested_incident, requested_run):
        assert registration == registered
        assert (requested_incident, requested_run) == (incident_id, new_run.id)
        return (PATH,)

    registry.register(RegisteredRepairAgent(provider, new_policy))
    new_id = (await manager.run_repair_stage(incident_id))["candidate_id"]
    assert new_id != old_id
    assert (await manager.run_testing_stage(incident_id))["all_passed"]
    new_candidate = await db_session.get(PatchCandidate, new_id)
    assert new_candidate.run_id != old_identity[0]
    assert new_candidate.testing_run_id != old_identity[1]
    assert new_candidate.patch_hash == old_identity[2]
    assert new_candidate.repository_trust_generation == trust.repository_trust_generation
    assert new_candidate.revision_validation_id == trust.revision_validation_id
    assert new_candidate.revision_validation_epoch == trust.revision_validation_epoch
    historical = await db_session.get(ValidationResult, old_validation_id, populate_existing=True)
    assert historical.status == "passed"
    assert historical.testing_run_id == old_identity[1]
    assert historical.repository_trust_generation == old_identity[3]
    assert historical.revision_validation_id == old_identity[4]
    assert historical.revision_validation_epoch == old_identity[5]
    assert (
        await manager.approve_candidate(
            incident_id, new_id, new_candidate.patch_hash, REVISION, "approve", "reviewer", None
        )
    )["decision"] == "approve"


async def test_internal_testing_attempts_preserve_reserved_identity(repair_case, db_session):
    manager, registry, incident, _, _ = repair_case

    class RetryRunner(PassingRunner):
        async def execute(self, inp):
            output = await super().execute(inp)
            output.data["testing_attempt_number"] = 2
            output.data["attempts"] = [
                {
                    "attempt_number": 1,
                    "status": "failed",
                    "duration_ms": 1,
                    "checks": [
                        {
                            "name": "check",
                            "status": "failed",
                            "exit_code": 1,
                            "duration_ms": 1,
                            "evidence": "offline first attempt",
                        }
                    ],
                }
            ]
            return output

    registry.register(RetryRunner())
    candidate_id = (await manager.run_repair_stage(incident.id))["candidate_id"]
    assert (await manager.run_testing_stage(incident.id))["all_passed"] is True
    candidate = await db_session.get(PatchCandidate, candidate_id)
    evidence = (await db_session.scalars(select(ValidationResult))).one()
    assert evidence.candidate_id == candidate_id
    assert evidence.testing_run_id == candidate.testing_run_id
    assert evidence.testing_attempt_number == 2 and evidence.is_final_attempt
    assert evidence.patch_hash == candidate.patch_hash
    assert [attempt["attempt_number"] for attempt in json.loads(evidence.attempts_json)] == [1]
    assert (
        await manager.approve_candidate(
            incident.id, candidate_id, candidate.patch_hash, REVISION, "approve", "reviewer", None
        )
    )["decision"] == "approve"


@pytest.mark.parametrize("scope", ["repository", "revision"])
async def test_verified_testing_rechecks_source_revocation_in_independent_session(
    repair_case, db_session, db_engine, scope
):
    manager, registry, incident, _, _ = repair_case
    incident_id, run_id = incident.id, incident.active_run_id
    repository_id, revision_id = incident.repository_id, incident.revision_id
    candidate_id = (await manager.run_repair_stage(incident_id))["candidate_id"]
    factory = async_sessionmaker(db_engine, expire_on_commit=False, autoflush=False)

    class RevokingRunner(PassingRunner):
        async def execute(self, inp):
            assert not db_session.in_transaction()
            output = await super().execute(inp)
            async with factory() as writer:
                if scope == "repository":
                    row = await writer.get(Repository, repository_id)
                    row.status = "archived"
                else:
                    row = await writer.get(RegisteredRevision, revision_id)
                    row.status = "revoked"
                await writer.commit()
            return output

    registry.register(RevokingRunner())
    outcome = await manager.run_testing_stage(incident_id)
    assert outcome["status"] == "manual_review"
    assert outcome["all_passed"] is False
    async with factory() as reader:
        candidate = await reader.get(PatchCandidate, candidate_id)
        assert candidate.status == "stale"
        assert (await reader.get(IncidentRun, run_id)).state == "manual_review"
        assert (await reader.get(Incident, incident_id)).status == "manual_review"
        # Manager's finalized contract retains revoked results as audit evidence only.
        assert (
            await reader.scalar(select(ValidationResult).where(ValidationResult.candidate_id == candidate_id)) is None
        )
        assert await reader.scalar(
            select(IncidentEvent.id).where(
                IncidentEvent.run_id == run_id, IncidentEvent.event_type == "testing_rejected_revoked"
            )
        )
        with pytest.raises(ConflictError):
            await ManagerAgent(reader).approve_candidate(
                incident_id, candidate_id, candidate.patch_hash, REVISION, "approve", "reviewer", None
            )
    async with factory() as reader:
        assert await reader.scalar(select(ApprovalDecision)) is None


@pytest.mark.parametrize(
    "change",
    [
        "hash",
        "diff",
        "revision",
        "version",
        "files",
        "artifact",
        "artifact_link",
        "audit",
        "newer",
        "cancelled",
        "new_run",
    ],
)
async def test_testing_rejects_persisted_changes_during_dispatch(repair_case, db_session, db_engine, change):
    manager, registry, incident, _, _ = repair_case
    incident_id, run_id = incident.id, incident.active_run_id
    candidate_id = (await manager.run_repair_stage(incident_id))["candidate_id"]
    factory = async_sessionmaker(db_engine, expire_on_commit=False, autoflush=False)

    class MutatingRunner(PassingRunner):
        async def execute(self, inp):
            assert not db_session.in_transaction()
            async with factory() as writer:
                candidate = await writer.get(PatchCandidate, candidate_id)
                current = await writer.get(Incident, incident_id)
                run = await writer.get(IncidentRun, run_id)
                edits = {
                    "hash": ("patch_hash", "sha256:" + "0" * 64),
                    "diff": ("diff_content", "tampered"),
                    "revision": ("base_revision", "different"),
                    "version": ("version", candidate.version + 1),
                    "files": ("changed_files_json", '["different.py"]'),
                    "artifact_link": ("diff_artifact_id", None),
                }
                if change in edits:
                    setattr(candidate, *edits[change])
                elif change == "artifact":
                    artifact = await writer.get(Artifact, candidate.diff_artifact_id)
                    artifact.is_immutable = False
                elif change == "audit":
                    event = await writer.scalar(select(IncidentEvent).where(IncidentEvent.event_type == "validating"))
                    event.payload_json = "{}"
                elif change == "newer":
                    writer.add(
                        PatchCandidate(
                            incident_id=incident_id,
                            run_id=run_id,
                            version=candidate.version + 1,
                            base_revision=REVISION,
                            patch_hash=candidate.patch_hash,
                        )
                    )
                else:
                    run.finished_at = datetime.now(UTC)
                    run.state = current.status = current.current_stage = "cancelled"
                    if change == "new_run":
                        await writer.flush()
                        new_run = IncidentRun(incident_id=incident_id, state="detected")
                        writer.add(new_run)
                        await writer.flush()
                        current.active_run_id = new_run.id
                        current.status = current.current_stage = "detected"
                await writer.commit()
            return await super().execute(inp)

    registry.register(MutatingRunner())
    with pytest.raises(ConflictError):
        await manager.run_testing_stage(incident_id)

    async with factory() as reader:
        assert await reader.scalar(select(ValidationResult)) is None
        current = await reader.get(Incident, incident_id)
        assert current.status == {"cancelled": "cancelled", "new_run": "detected"}.get(change, "validating")
        if change == "new_run":
            assert current.active_run_id != run_id


async def test_competing_testing_completions_accept_only_one(repair_case, db_engine):
    manager, registry, incident, _, _ = repair_case
    incident_id = incident.id
    candidate_id = (await manager.run_repair_stage(incident_id))["candidate_id"]
    factory = async_sessionmaker(db_engine, expire_on_commit=False, autoflush=False)
    both_dispatched = asyncio.Event()
    dispatched = 0

    class RacingRunner(PassingRunner):
        async def execute(self, inp):
            nonlocal dispatched
            dispatched += 1
            if dispatched == 2:
                both_dispatched.set()
            await asyncio.wait_for(both_dispatched.wait(), timeout=5)
            return await super().execute(inp)

    async def test_candidate():
        async with factory() as session:
            return await ManagerAgent(session).run_testing_stage(incident_id)

    registry.register(RacingRunner())
    outcomes = await asyncio.gather(test_candidate(), test_candidate(), return_exceptions=True)
    assert sum(isinstance(result, ConflictError) for result in outcomes) == 1
    assert sum(isinstance(result, dict) and result["status"] == "passed" for result in outcomes) == 1
    async with factory() as reader:
        results = (await reader.scalars(select(ValidationResult))).all()
        assert len(results) == 1
        assert results[0].candidate_id == candidate_id
        current = await reader.get(Incident, incident_id)
        assert current.status == "awaiting_approval"


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "missing",
        "different_candidate",
        "latest_bad_hash",
        "latest_failed",
        "stale_time",
        "malformed_checks",
        "ambiguous",
        "old_run",
        "superseded",
        "unvalidated",
    ],
)
async def test_approval_requires_latest_matching_passing_evidence(repair_case, db_session, db_engine, case):
    manager, registry, incident, _, _ = repair_case
    incident_id, run_id = incident.id, incident.active_run_id
    registry.register(PassingRunner())
    candidate_id = (await manager.run_repair_stage(incident_id))["candidate_id"]
    assert (await manager.run_testing_stage(incident_id))["status"] == "passed"

    candidate = await db_session.get(PatchCandidate, candidate_id)
    validation_id = (await db_session.scalar(select(ValidationResult))).id
    patch_hash = candidate.patch_hash
    factory = async_sessionmaker(db_engine, expire_on_commit=False, autoflush=False)
    await db_session.commit()

    async with factory() as writer:
        app = await writer.get(Application, "app_demo")
        app.repository_revision = REVISION
        candidate = await writer.get(PatchCandidate, candidate_id)
        validation = await writer.get(ValidationResult, validation_id)
        if case == "missing":
            await writer.delete(validation)
        elif case in {"different_candidate", "superseded"}:
            other = PatchCandidate(
                incident_id=incident_id,
                run_id=run_id,
                version=candidate.version + (1 if case == "superseded" else -1),
                base_revision=REVISION,
                patch_hash=patch_hash,
            )
            writer.add(other)
            if case == "different_candidate":
                await writer.flush()
                validation.candidate_id = other.id
        elif case in {"latest_bad_hash", "latest_failed", "ambiguous"}:
            writer.add(
                ValidationResult(
                    candidate_id=candidate_id,
                    patch_hash="sha256:" + "0" * 64 if case != "latest_failed" else patch_hash,
                    status="failed" if case == "latest_failed" else "passed",
                    checks_json=validation.checks_json,
                    created_at=validation.created_at + timedelta(seconds=0 if case == "ambiguous" else 1),
                )
            )
        elif case == "stale_time":
            validation.created_at = candidate.created_at - timedelta(seconds=1)
        elif case == "malformed_checks":
            validation.checks_json = '{"status":"passed","exit_code":0}'
        elif case == "old_run":
            candidate.run_id = "previous-run"
        elif case == "unvalidated":
            candidate.status = "proposed"
        await writer.commit()

    async def approve():
        return await manager.approve_candidate(
            incident_id, candidate_id, patch_hash, REVISION, "approve", "reviewer", None
        )

    if case == "valid":
        assert (await approve())["decision"] == "approve"
    else:
        error = CandidateStaleError if case in {"old_run", "superseded", "unvalidated"} else ValidationEvidenceError
        with pytest.raises(error):
            await approve()

    async with factory() as reader:
        record = await reader.scalar(select(ApprovalDecision))
        current = await reader.get(Incident, incident_id)
        if case == "valid":
            assert record.candidate_id == candidate_id and record.patch_hash == patch_hash
            assert current.status == "approved"
        else:
            assert record is None
            assert current.status == "awaiting_approval"


async def test_repair_cannot_downgrade_to_artifactless_legacy_approval(repair_case, db_session, db_engine):
    manager, registry, incident, _, _ = repair_case
    incident_id, run_id = incident.id, incident.active_run_id
    registry.register(PassingRunner())
    candidate_id = (await manager.run_repair_stage(incident_id))["candidate_id"]
    assert (await manager.run_testing_stage(incident_id))["status"] == "passed"
    await db_session.commit()

    factory = async_sessionmaker(db_engine, expire_on_commit=False, autoflush=False)
    async with factory() as writer:
        current = await writer.get(Incident, incident_id)
        candidate = await writer.get(PatchCandidate, candidate_id)
        artifact = await writer.get(Artifact, candidate.diff_artifact_id)
        validation = await writer.scalar(select(ValidationResult).where(ValidationResult.candidate_id == candidate_id))
        event = await writer.scalar(
            select(IncidentEvent).where(IncidentEvent.run_id == run_id, IncidentEvent.event_type == "validating")
        )
        app = await writer.get(Application, current.application_id)
        app.repository_revision = REVISION
        current.repository_id = current.revision_id = current.snapshot_id = None
        candidate.revision_id = candidate.snapshot_id = None
        legacy_hash = compute_patch_hash(candidate.diff_content)
        candidate.patch_hash = validation.patch_hash = legacy_hash
        candidate.diff_artifact_id = None
        artifact.is_immutable = False
        artifact.storage_key = f"diff_{incident_id}_v{candidate.version}"
        artifact.sha256 = legacy_hash
        payload = json.loads(event.payload_json)
        del payload["repair_provenance"]
        payload["patch_hash"] = legacy_hash
        event.payload_json = json.dumps(payload)
        await writer.commit()

    with pytest.raises((ConflictError, CandidateStaleError)):
        await manager.approve_candidate(incident_id, candidate_id, legacy_hash, REVISION, "approve", "reviewer", None)

    async with factory() as reader:
        assert await reader.scalar(select(ApprovalDecision)) is None
        assert (await reader.get(Incident, incident_id)).status == "awaiting_approval"


async def test_competing_approvals_accept_only_one(repair_case, db_session, db_engine):
    manager, registry, incident, _, _ = repair_case
    incident_id = incident.id
    registry.register(PassingRunner())
    candidate_id = (await manager.run_repair_stage(incident_id))["candidate_id"]
    assert (await manager.run_testing_stage(incident_id))["status"] == "passed"
    candidate = await db_session.get(PatchCandidate, candidate_id)
    patch_hash = candidate.patch_hash
    app = await db_session.get(Application, "app_demo")
    app.repository_revision = REVISION
    await db_session.commit()
    factory = async_sessionmaker(db_engine, expire_on_commit=False, autoflush=False)

    async def approve(actor):
        async with factory() as session:
            return await ManagerAgent(session).approve_candidate(
                incident_id, candidate_id, patch_hash, REVISION, "approve", actor, None
            )

    outcomes = await asyncio.gather(approve("reviewer-1"), approve("reviewer-2"), return_exceptions=True)
    assert sum(isinstance(result, ConflictError) for result in outcomes) == 1
    assert sum(isinstance(result, dict) and result["decision"] == "approve" for result in outcomes) == 1
    async with factory() as reader:
        assert len((await reader.scalars(select(ApprovalDecision))).all()) == 1


def test_configured_registration_is_opt_in(monkeypatch):
    registry = AgentRegistry()

    async def policy(*identity):
        return ()

    monkeypatch.setattr("app.agents.repair.manager_adapter.get_registry", lambda: registry)
    monkeypatch.setattr(
        "app.agents.repair.manager_adapter.import_module",
        lambda name: type("Module", (), {"policy": staticmethod(policy)}),
    )
    monkeypatch.setattr(get_settings(), "repair_snapshot_policy_entrypoint", None)
    configure_repair_from_settings()
    assert registry.get(AgentType.REPAIR).is_stub
    monkeypatch.setattr(get_settings(), "repair_snapshot_policy_entrypoint", "fixture:policy")
    configure_repair_from_settings()
    assert isinstance(registry.get(AgentType.REPAIR), RegisteredRepairAgent)
