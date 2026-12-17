from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.errors import (
    ControlledApplyDisabledError,
    EvidenceProvenanceMismatchError,
    ForbiddenError,
    RepositoryUntrustedError,
    RevisionValidationStaleError,
    TrustGenerationMismatchError,
)
from app.db.models import Application, Base, RegisteredRevision, Repository
from app.db.session import _enable_sqlite_foreign_keys
from app.diagnosis.repository import ManagerDiagnosisStore
from app.services.blob_store import ContentAddressedBlobStore
from app.services.manager import ManagerAgent
from app.services.trust import RepositoryTrustService
from app.trust.contracts import EvidenceAuthorizationDTO, TrustContextDTO


def _trust_context() -> dict[str, object]:
    return {
        "application_id": "app-1",
        "repository_id": "repo-1",
        "repository_trust_generation": 1,
        "revision_id": "rev-1",
        "repository_revision": "abc123",
        "snapshot_id": "snap-1",
        "revision_validation_id": "validation-1",
        "revision_validation_epoch": 1,
    }


def test_trust_contract_rejects_extra_fields_and_freezes_values() -> None:
    context = TrustContextDTO.model_validate(_trust_context())
    with pytest.raises(ValidationError):
        TrustContextDTO.model_validate(_trust_context() | {"agent_says_trusted": True})
    with pytest.raises(ValidationError):
        context.repository_trust_generation = 2  # type: ignore[misc]


def test_evidence_authorization_requires_complete_exact_identity() -> None:
    evidence = EvidenceAuthorizationDTO(
        candidate_id="cand-1",
        patch_hash="a" * 64,
        workflow_run_id="run-1",
        testing_run_id="test-run-1",
        trust_context=TrustContextDTO.model_validate(_trust_context()),
    )
    assert evidence.testing_run_id == "test-run-1"
    with pytest.raises(ValidationError):
        EvidenceAuthorizationDTO.model_validate(evidence.model_dump() | {"extra": "denied"})


@pytest.mark.parametrize(
    ("error_type", "code"),
    [
        (RepositoryUntrustedError, "REPOSITORY_UNTRUSTED"),
        (TrustGenerationMismatchError, "TRUST_GENERATION_MISMATCH"),
        (RevisionValidationStaleError, "REVISION_VALIDATION_STALE"),
        (EvidenceProvenanceMismatchError, "EVIDENCE_PROVENANCE_MISMATCH"),
        (ControlledApplyDisabledError, "CONTROLLED_APPLY_DISABLED"),
    ],
)
def test_trust_errors_have_stable_codes(error_type: type[Exception], code: str) -> None:
    assert getattr(error_type, "code") == code


@pytest.mark.asyncio
async def test_repository_transitions_are_monotonic_and_retries_do_not_increment(db_session) -> None:
    manager = ManagerAgent(db_session)
    repo = await manager.register_repository(
        application_id="app_demo", slug="generation-test"
    )
    service = manager
    assert (repo.trust_status, repo.trust_generation) == ("active", 1)

    revoked = await service.revoke_repository(
        repo.id, expected_generation=1, actor_id="test", reason="test revoke"
    )
    retry = await service.revoke_repository(
        repo.id, expected_generation=1, actor_id="test", reason="retry"
    )
    assert revoked.trust_generation == retry.trust_generation == 2
    active = await service.reactivate_repository(
        repo.id, expected_generation=2, actor_id="test", reason="test reactivate"
    )
    assert active.trust_generation == 3
    with pytest.raises(TrustGenerationMismatchError):
        await service.revoke_repository(repo.id, expected_generation=1, actor_id="test", reason="stale")


@pytest.mark.asyncio
async def test_trust_lifecycle_mutations_require_manager_authority(db_session, tmp_path) -> None:
    manager = ManagerAgent(db_session)
    store = ManagerDiagnosisStore(db_session, ContentAddressedBlobStore(tmp_path / "blobs"))
    repo = await manager.register_repository(application_id="app_demo", slug="manager-authority-test")
    revision = await manager.register_immutable_revision(
        application_id="app_demo",
        repository_id=repo.id,
        repository_revision="authority-commit",
        revision_id="authority-revision",
        snapshot_id="authority-snapshot",
        files={"src/authority.py": b"value = 1\n"},
        blob_store=store.blob_store,
    )
    stored_revision = await db_session.get(RegisteredRevision, revision.revision_id)
    assert stored_revision is not None
    prior_validation = (stored_revision.active_validation_id, stored_revision.validation_epoch)

    unauthorized = RepositoryTrustService(db_session, store.blob_store)
    with pytest.raises(ForbiddenError):
        await unauthorized.register_repository(application_id="app_demo", slug="untrusted-registration")
    with pytest.raises(ForbiddenError):
        await store.register_repository(application_id="app_demo", slug="untrusted-store-registration")
    with pytest.raises(ForbiddenError):
        await store.register_immutable_revision(
            application_id="app_demo",
            repository_id=repo.id,
            repository_revision="untrusted-commit",
            revision_id="untrusted-revision",
            snapshot_id="untrusted-snapshot",
            files={"src/untrusted.py": b"bad = True\n"},
        )
    with pytest.raises(ForbiddenError):
        await unauthorized.revoke_repository(
            repo.id, expected_generation=1, actor_id="agent", reason="must be denied"
        )
    with pytest.raises(ForbiddenError):
        await unauthorized.reactivate_repository(
            repo.id, expected_generation=1, actor_id="agent", reason="must be denied"
        )
    with pytest.raises(ForbiddenError):
        await unauthorized.adopt_legacy_repository(repo.id, actor_id="agent", reason="must be denied")
    with pytest.raises(ForbiddenError):
        await unauthorized.revoke_revision(revision.revision_id, actor_id="agent", reason="must be denied")
    with pytest.raises(ForbiddenError):
        await unauthorized.revalidate_revision(
            revision.revision_id, actor_id="agent", reason="must be denied"
        )

    stored_repo = await db_session.get(Repository, repo.id)
    stored_revision = await db_session.get(RegisteredRevision, revision.revision_id)
    assert stored_repo is not None and (stored_repo.trust_status, stored_repo.trust_generation) == ("active", 1)
    assert stored_revision is not None
    assert (stored_revision.active_validation_id, stored_revision.validation_epoch) == prior_validation
    assert await db_session.scalar(select(Repository).where(Repository.slug == "untrusted-registration")) is None
    assert await db_session.scalar(
        select(Repository).where(Repository.slug == "untrusted-store-registration")
    ) is None
    assert await db_session.get(RegisteredRevision, "untrusted-revision") is None


@pytest.mark.asyncio
async def test_revision_snapshot_validation_epochs_are_independent_and_never_reused(db_session, tmp_path) -> None:
    store = ManagerDiagnosisStore(db_session, ContentAddressedBlobStore(tmp_path / "blobs"))
    repo = await ManagerAgent(db_session).register_repository(application_id="app_demo", slug="snapshot-epoch-test")
    trust = ManagerAgent(db_session)
    first = await trust.register_immutable_revision(
        application_id="app_demo",
        repository_id=repo.id,
        repository_revision="commit-1",
        revision_id="revision-one",
        snapshot_id="snapshot-one",
        files={"src/one.py": b"one"},
        blob_store=store.blob_store,
    )
    second = await trust.register_immutable_revision(
        application_id="app_demo",
        repository_id=repo.id,
        repository_revision="commit-1",
        revision_id="revision-two",
        snapshot_id="snapshot-two",
        files={"src/two.py": b"two"},
        blob_store=store.blob_store,
    )
    assert first.snapshot_id != second.snapshot_id

    first_context = await trust.revalidate_revision(
        first.revision_id, actor_id="test", reason="initial check", blob_store=store.blob_store
    )
    second_context = await trust.revalidate_revision(
        second.revision_id, actor_id="test", reason="initial check", blob_store=store.blob_store
    )
    assert first_context.revision_validation_epoch == second_context.revision_validation_epoch == 1

    repo_revoked = await trust.revoke_repository(
        repo.id, expected_generation=1, actor_id="test", reason="repository revoke"
    )
    assert repo_revoked.trust_generation == 2
    invalidated = await db_session.get(RegisteredRevision, first.revision_id)
    assert invalidated.status == "revoked"
    assert invalidated.active_validation_id is None
    assert invalidated.validation_epoch == 2
    with pytest.raises(RepositoryUntrustedError):
        await trust.revalidate_revision(
            first.revision_id, actor_id="test", reason="still revoked", blob_store=store.blob_store
        )

    repo_active = await trust.reactivate_repository(
        repo.id, expected_generation=2, actor_id="test", reason="repository reactivate"
    )
    assert repo_active.trust_generation == 3
    still_invalidated = await db_session.get(RegisteredRevision, first.revision_id)
    assert still_invalidated.status == "revoked"
    assert still_invalidated.active_validation_id is None

    revalidated = await trust.revalidate_revision(
        first.revision_id, actor_id="test", reason="explicit validate", blob_store=store.blob_store
    )
    assert revalidated.repository_trust_generation == 3
    assert revalidated.revision_validation_epoch == 3
    assert revalidated.revision_validation_id != first_context.revision_validation_id

    await trust.revoke_revision(first.revision_id, actor_id="test", reason="revoke pair")
    await db_session.refresh(invalidated)
    fresh = await trust.revalidate_revision(
        first.revision_id, actor_id="test", reason="revalidate pair", blob_store=store.blob_store
    )
    current_second = await trust.revalidate_revision(
        second.revision_id, actor_id="test", reason="repeat", blob_store=store.blob_store
    )
    assert fresh.revision_validation_epoch == 5
    assert fresh.revision_validation_id != first_context.revision_validation_id
    assert current_second.revision_validation_epoch == 3
    assert current_second.revision_validation_id != second_context.revision_validation_id


@pytest.mark.asyncio
async def test_repository_reactivation_and_revision_revalidation_independent_sessions(tmp_path) -> None:
    db_path = tmp_path / "reactivation_revalidation.sqlite"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}", connect_args={"timeout": 15})
    event.listen(engine.sync_engine, "connect", _enable_sqlite_foreign_keys)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with factory() as setup:
            setup.add(Application(
                id="app_reactivation",
                name="Revalidation race",
                description="Independent-session trust lifecycle test",
                workspace_key="revalidation-race",
                repository_revision="commit-race",
                monitoring_enabled=True,
                status="healthy",
                supported_errors="[]",
            ))
            await setup.commit()
            store = ManagerDiagnosisStore(setup, ContentAddressedBlobStore(tmp_path / "blobs"))
            repo = await ManagerAgent(setup).register_repository(
                application_id="app_reactivation", slug="revalidation-race"
            )
            revision = await ManagerAgent(setup).register_immutable_revision(
                application_id="app_reactivation",
                repository_id=repo.id,
                repository_revision="commit-race",
                revision_id="revision-race",
                snapshot_id="snapshot-race",
                files={"src/race.py": b"value = 1\n"},
                blob_store=store.blob_store,
            )
            initial = await ManagerAgent(setup).revalidate_revision(
                revision.revision_id, actor_id="setup", reason="initial validation", blob_store=store.blob_store
            )

        async with factory() as revoker:
            revoked = await ManagerAgent(revoker).revoke_repository(
                repo.id, expected_generation=1, actor_id="revoker", reason="revalidation ordering test"
            )
        assert revoked.trust_generation == 2

        # Case A: independent revalidation operation begins while trust is revoked.
        attempt_started = asyncio.Event()
        allow_attempt = asyncio.Event()

        async def _attempt_while_revoked():
            async with factory() as validator:
                attempt_started.set()
                await allow_attempt.wait()
                with pytest.raises(RepositoryUntrustedError):
                    await ManagerAgent(validator).revalidate_revision(
                        revision.revision_id,
                        actor_id="validator",
                        reason="must wait for reactivation",
                        blob_store=ContentAddressedBlobStore(tmp_path / "blobs"),
                    )

        attempt_task = asyncio.create_task(_attempt_while_revoked())
        await attempt_started.wait()
        allow_attempt.set()
        await attempt_task
        async with factory() as reactivate:
            active = await ManagerAgent(reactivate).reactivate_repository(
                repo.id, expected_generation=2, actor_id="reactivator", reason="case A reactivation"
            )
        assert active.trust_generation == 3
        async with factory() as verify:
            stored_repo = await verify.get(Repository, repo.id)
            stored_revision = await verify.get(RegisteredRevision, revision.revision_id)
            assert stored_repo.trust_generation == 3 and stored_repo.trust_status == "active"
            assert stored_revision.active_validation_id is None
            assert stored_revision.status == "revoked"
            assert stored_revision.validation_epoch == 2
            assert stored_revision.active_validation_id != initial.revision_validation_id

        # Case B: reactivation commits before another independent session explicitly revalidates.
        async with factory() as revoke_again:
            revoked_again = await ManagerAgent(revoke_again).revoke_repository(
                repo.id, expected_generation=3, actor_id="revoker", reason="prepare case B"
            )
        assert revoked_again.trust_generation == 4
        async with factory() as verify_revoked:
            after_second_revoke = await verify_revoked.get(RegisteredRevision, revision.revision_id)
            assert after_second_revoke.validation_epoch == 2
            assert after_second_revoke.active_validation_id is None
        reactivated = asyncio.Event()

        async def _reactivate_first():
            async with factory() as session:
                result = await ManagerAgent(session).reactivate_repository(
                    repo.id, expected_generation=4, actor_id="reactivator", reason="case B reactivation"
                )
                assert result.trust_generation == 5
                reactivated.set()

        async def _revalidate_after_reactivation():
            await reactivated.wait()
            async with factory() as session:
                return await ManagerAgent(session).revalidate_revision(
                    revision.revision_id,
                    actor_id="validator",
                    reason="case B explicit revalidation",
                    blob_store=ContentAddressedBlobStore(tmp_path / "blobs"),
                )

        reactivation_task = asyncio.create_task(_reactivate_first())
        revalidation_task = asyncio.create_task(_revalidate_after_reactivation())
        await reactivation_task
        renewed = await revalidation_task
        assert renewed.repository_trust_generation == 5
        assert renewed.revision_validation_epoch == 3
        assert renewed.revision_validation_id != initial.revision_validation_id
        async with factory() as verify:
            stored_repo = await verify.get(Repository, repo.id)
            stored_revision = await verify.get(RegisteredRevision, revision.revision_id)
            assert stored_repo.trust_generation == 5
            assert stored_revision.validation_trust_generation == 5
            assert stored_revision.validation_epoch == 3
            assert stored_revision.active_validation_id == renewed.revision_validation_id
    finally:
        await engine.dispose()
