"""Manager-owned repository and revision trust lifecycle."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    RepositoryUntrustedError,
    RevisionValidationStaleError,
    TrustGenerationMismatchError,
)
from ..db.models import (
    Application,
    Artifact,
    RegisteredRevision,
    Repository,
    RepositoryTrustEvent,
    RevisionValidationEvent,
)
from ..trust.contracts import RepositoryTrustStateDTO, TrustContextDTO
from .blob_store import ContentAddressedBlobStore


def _now() -> datetime:
    return datetime.now(UTC)


_MANAGER_TRUST_CAPABILITY = object()


def _manager_trust_capability() -> object:
    """Return the internal capability used only by Manager-controlled facades."""
    return _MANAGER_TRUST_CAPABILITY


def _has_manager_trust_capability(capability: object | None) -> bool:
    return capability is _MANAGER_TRUST_CAPABILITY


class RepositoryTrustService:
    """Single Manager authority for repository generations and revision validation."""

    def __init__(
        self,
        session: AsyncSession,
        blob_store: ContentAddressedBlobStore | None = None,
        *,
        _manager_capability: object | None = None,
    ) -> None:
        self.session = session
        self.blob_store = blob_store or ContentAddressedBlobStore()
        self._manager_authorized = _manager_capability is _MANAGER_TRUST_CAPABILITY

    def _require_manager_authority(self) -> None:
        if not self._manager_authorized:
            raise ForbiddenError("Repository trust lifecycle mutations are restricted to Manager-controlled paths.")

    async def register_repository(
        self, *, application_id: str, slug: str, repository_id: str | None = None, actor_id: str = "manager"
    ) -> Repository:
        self._require_manager_authority()
        app = await self.session.get(Application, application_id)
        if app is None:
            raise NotFoundError("Application")
        clean_slug = slug.strip()
        if not clean_slug:
            raise ConflictError("Repository slug must be non-empty.")
        existing = await self.session.scalar(
            select(Repository).where(
                Repository.application_id == application_id,
                Repository.slug == clean_slug,
            )
        )
        if existing is not None:
            if repository_id and existing.id != repository_id:
                raise ConflictError("Repository slug is already registered under a different ID.")
            if existing.trust_status != "active" or existing.trust_generation is None:
                raise RepositoryUntrustedError("Existing repository requires explicit trust adoption or reactivation.")
            return existing

        repo = Repository(
            id=repository_id or f"repo_{uuid.uuid4().hex[:10]}",
            application_id=application_id,
            slug=clean_slug,
            status="active",
            trust_status="active",
            trust_generation=1,
        )
        self.session.add(repo)
        self.session.add(
            RepositoryTrustEvent(
                id=f"rte_{uuid.uuid4().hex[:12]}",
                repository_id=repo.id,
                prior_status="untrusted",
                new_status="active",
                prior_generation=None,
                new_generation=1,
                event_type="registered",
                actor_id=actor_id,
                reason="Repository registered.",
                occurred_at=_now(),
            )
        )
        await self.session.commit()
        await self.session.refresh(repo)
        return repo

    async def adopt_legacy_repository(self, repository_id: str, *, actor_id: str, reason: str) -> RepositoryTrustStateDTO:
        """Explicitly enroll a legacy untrusted repository at generation 1."""
        self._require_manager_authority()
        repo = await self.session.scalar(
            select(Repository).where(Repository.id == repository_id).execution_options(populate_existing=True)
        )
        if repo is None:
            raise NotFoundError("Repository")
        if repo.trust_generation is not None or repo.trust_status != "untrusted":
            raise ConflictError("Only a repository with unknown legacy trust can be adopted.")
        now = _now()
        result = await self.session.execute(
            update(Repository)
            .where(
                Repository.id == repository_id,
                Repository.trust_status == "untrusted",
                Repository.trust_generation.is_(None),
            )
            .values(trust_status="active", trust_generation=1, updated_at=now)
        )
        if result.rowcount != 1:
            await self.session.rollback()
            raise TrustGenerationMismatchError("Repository trust changed during legacy adoption.")
        self.session.add(
            RepositoryTrustEvent(
                id=f"rte_{uuid.uuid4().hex[:12]}",
                repository_id=repository_id,
                prior_status="untrusted",
                new_status="active",
                prior_generation=None,
                new_generation=1,
                event_type="legacy_adopted",
                actor_id=actor_id,
                reason=reason,
                occurred_at=now,
            )
        )
        await self.session.commit()
        return RepositoryTrustStateDTO(
            repository_id=repository_id, trust_status="active", trust_generation=1, changed_at=now
        )

    async def revoke_repository(
        self, repository_id: str, *, expected_generation: int, actor_id: str, reason: str
    ) -> RepositoryTrustStateDTO:
        self._require_manager_authority()
        return await self._transition_repository(
            repository_id,
            target="revoked",
            expected_generation=expected_generation,
            actor_id=actor_id,
            reason=reason,
        )

    async def reactivate_repository(
        self, repository_id: str, *, expected_generation: int, actor_id: str, reason: str
    ) -> RepositoryTrustStateDTO:
        self._require_manager_authority()
        return await self._transition_repository(
            repository_id,
            target="active",
            expected_generation=expected_generation,
            actor_id=actor_id,
            reason=reason,
        )

    async def _transition_repository(
        self,
        repository_id: str,
        *,
        target: str,
        expected_generation: int,
        actor_id: str,
        reason: str,
    ) -> RepositoryTrustStateDTO:
        repo = await self.session.get(Repository, repository_id)
        if repo is None:
            raise NotFoundError("Repository")
        if repo.trust_generation is None:
            raise RepositoryUntrustedError("Repository has no established trust generation.")
        now = _now()
        if repo.trust_status == target:
            if repo.trust_generation == expected_generation + 1:
                return RepositoryTrustStateDTO(
                    repository_id=repository_id,
                    trust_status=target,  # type: ignore[arg-type]
                    trust_generation=repo.trust_generation,
                    changed_at=repo.updated_at,
                )
            if repo.trust_generation == expected_generation:
                return RepositoryTrustStateDTO(
                    repository_id=repository_id,
                    trust_status=target,  # type: ignore[arg-type]
                    trust_generation=repo.trust_generation,
                    changed_at=repo.updated_at,
                )
        if repo.trust_generation != expected_generation:
            raise TrustGenerationMismatchError("Repository generation does not match the expected generation.")
        if repo.trust_status == target:
            return RepositoryTrustStateDTO(
                repository_id=repository_id,
                trust_status=target,  # type: ignore[arg-type]
                trust_generation=repo.trust_generation,
                changed_at=repo.updated_at,
            )
        if repo.trust_status not in {"active", "revoked"}:
            raise RepositoryUntrustedError("Repository trust state is not eligible for transition.")

        old_generation = repo.trust_generation
        new_generation = old_generation + 1
        result = await self.session.execute(
            update(Repository)
            .where(
                Repository.id == repository_id,
                Repository.trust_generation == old_generation,
                Repository.trust_status == repo.trust_status,
            )
            .values(trust_generation=new_generation, trust_status=target, updated_at=now)
        )
        if result.rowcount != 1:
            await self.session.rollback()
            raise TrustGenerationMismatchError("Repository trust changed concurrently.")
        if target == "revoked":
            # Invalidate every pair in the same transaction as the repository generation change.
            # The epoch is advanced even for previously untrusted legacy rows so identities cannot be reused.
            revisions = list(
                (
                    await self.session.scalars(
                        select(RegisteredRevision).where(
                            RegisteredRevision.repository_id == repository_id,
                            RegisteredRevision.status == "active",
                        )
                    )
                ).all()
            )
            for revision in revisions:
                old_epoch = revision.validation_epoch
                next_epoch = (old_epoch or 0) + 1
                invalidated = await self.session.execute(
                    update(RegisteredRevision)
                    .where(
                        RegisteredRevision.id == revision.id,
                        RegisteredRevision.status == "active",
                        RegisteredRevision.validation_epoch == old_epoch
                        if old_epoch is not None
                        else RegisteredRevision.validation_epoch.is_(None),
                    )
                    .values(
                        status="revoked",
                        validation_epoch=next_epoch,
                        active_validation_id=None,
                        validation_trust_generation=None,
                    )
                )
                if invalidated.rowcount != 1:
                    await self.session.rollback()
                    raise RevisionValidationStaleError("Revision changed during repository revocation.")
                self.session.add(
                    RevisionValidationEvent(
                        id=f"rve_{uuid.uuid4().hex[:12]}",
                        revision_id=revision.id,
                        snapshot_id=revision.snapshot_id,
                        validation_epoch=next_epoch,
                        validation_id=None,
                        repository_trust_generation=old_generation,
                        event_type="repository_revoked",
                        actor_id=actor_id,
                        reason=reason,
                        manifest_sha256=revision.manifest_sha256,
                        occurred_at=now,
                    )
                )
        self.session.add(
            RepositoryTrustEvent(
                id=f"rte_{uuid.uuid4().hex[:12]}",
                repository_id=repository_id,
                prior_status=repo.trust_status,
                new_status=target,
                prior_generation=old_generation,
                new_generation=new_generation,
                event_type=target,
                actor_id=actor_id,
                reason=reason,
                occurred_at=now,
            )
        )
        await self.session.commit()
        return RepositoryTrustStateDTO(
            repository_id=repository_id,
            trust_status=target,  # type: ignore[arg-type]
            trust_generation=new_generation,
            changed_at=now,
        )

    async def revoke_revision(
        self, revision_id: str, *, actor_id: str, reason: str
    ) -> TrustContextDTO | None:
        self._require_manager_authority()
        reg = await self.session.scalar(
            select(RegisteredRevision)
            .where(RegisteredRevision.id == revision_id)
            .execution_options(populate_existing=True)
        )
        if reg is None:
            raise NotFoundError("RegisteredRevision")
        repo = await self.session.get(Repository, reg.repository_id)
        if repo is None:
            raise RepositoryUntrustedError("Registered revision has no repository trust record.")
        if reg.status == "revoked" and reg.active_validation_id is None:
            return None
        current_epoch = reg.validation_epoch
        next_epoch = (current_epoch or 0) + 1
        now = _now()
        conditions = [RegisteredRevision.id == revision_id, RegisteredRevision.status == reg.status]
        if current_epoch is None:
            conditions.append(RegisteredRevision.validation_epoch.is_(None))
        else:
            conditions.append(RegisteredRevision.validation_epoch == current_epoch)
        changed = await self.session.execute(
            update(RegisteredRevision)
            .where(*conditions)
            .values(
                status="revoked",
                validation_epoch=next_epoch,
                active_validation_id=None,
                validation_trust_generation=None,
            )
        )
        if changed.rowcount != 1:
            await self.session.rollback()
            raise RevisionValidationStaleError("Revision validation changed concurrently.")
        self.session.add(
            RevisionValidationEvent(
                id=f"rve_{uuid.uuid4().hex[:12]}",
                revision_id=reg.id,
                snapshot_id=reg.snapshot_id,
                validation_epoch=next_epoch,
                validation_id=None,
                repository_trust_generation=repo.trust_generation,
                event_type="revoked",
                actor_id=actor_id,
                reason=reason,
                manifest_sha256=reg.manifest_sha256,
                occurred_at=now,
            )
        )
        await self.session.commit()
        return None

    async def revalidate_revision(
        self, revision_id: str, *, actor_id: str, reason: str
    ) -> TrustContextDTO:
        self._require_manager_authority()
        reg = await self.session.scalar(
            select(RegisteredRevision)
            .where(RegisteredRevision.id == revision_id)
            .execution_options(populate_existing=True)
        )
        if reg is None:
            raise NotFoundError("RegisteredRevision")
        repo = await self.session.scalar(
            select(Repository)
            .where(Repository.id == reg.repository_id)
            .execution_options(populate_existing=True)
        )
        if repo is None or repo.trust_status != "active" or repo.trust_generation is None:
            raise RepositoryUntrustedError("Revision cannot be validated while its repository is not trusted.")
        from ..diagnosis.contracts import ManifestReadRequest
        from ..diagnosis.repository import ManagerDiagnosisStore

        # Re-read and integrity-check the exact registered manifest before issuing a new identity.
        await ManagerDiagnosisStore(self.session, self.blob_store).read_manifest_for_validation(
            ManifestReadRequest(
                application_id=reg.application_id,
                repository_id=reg.repository_id,
                revision_id=reg.id,
                repository_revision=reg.repository_revision,
                snapshot_id=reg.snapshot_id,
            )
        )
        manifest_artifact = await self.session.get(Artifact, reg.manifest_artifact_id)
        if manifest_artifact is None or manifest_artifact.sha256 != reg.manifest_sha256:
            raise RevisionValidationStaleError("Registered manifest integrity metadata does not match.")

        if (
            reg.active_validation_id is not None
            and reg.validation_trust_generation == repo.trust_generation
            and reg.status == "active"
        ):
            return self._trust_context(reg, repo)

        current_epoch = reg.validation_epoch
        epoch = (current_epoch or 0) + 1
        validation_id = f"val_{uuid.uuid4().hex[:16]}"
        now = _now()
        repo_cas = await self.session.execute(
            update(Repository)
            .where(
                Repository.id == repo.id,
                Repository.trust_status == "active",
                Repository.trust_generation == repo.trust_generation,
            )
            .values(updated_at=Repository.updated_at)
        )
        if repo_cas.rowcount != 1:
            await self.session.rollback()
            raise TrustGenerationMismatchError("Repository trust changed during revision revalidation.")
        reg_conditions = [RegisteredRevision.id == reg.id]
        if current_epoch is None:
            reg_conditions.append(RegisteredRevision.validation_epoch.is_(None))
        else:
            reg_conditions.append(RegisteredRevision.validation_epoch == current_epoch)
        revision_cas = await self.session.execute(
            update(RegisteredRevision)
            .where(*reg_conditions)
            .values(
                validation_epoch=epoch,
                active_validation_id=validation_id,
                validation_trust_generation=repo.trust_generation,
                status="active",
            )
        )
        if revision_cas.rowcount != 1:
            await self.session.rollback()
            raise RevisionValidationStaleError("Revision validation changed during revalidation.")
        self.session.add(
            RevisionValidationEvent(
                id=f"rve_{uuid.uuid4().hex[:12]}",
                revision_id=reg.id,
                snapshot_id=reg.snapshot_id,
                validation_epoch=epoch,
                validation_id=validation_id,
                repository_trust_generation=repo.trust_generation,
                event_type="validated",
                actor_id=actor_id,
                reason=reason,
                manifest_sha256=reg.manifest_sha256,
                occurred_at=now,
            )
        )
        await self.session.commit()
        reg.validation_epoch = epoch
        reg.active_validation_id = validation_id
        reg.validation_trust_generation = repo.trust_generation
        reg.status = "active"
        return self._trust_context(reg, repo)

    @staticmethod
    def _trust_context(reg: RegisteredRevision, repo: Repository) -> TrustContextDTO:
        if (
            repo.trust_status != "active"
            or repo.trust_generation is None
            or reg.active_validation_id is None
            or reg.validation_epoch is None
            or reg.validation_trust_generation != repo.trust_generation
            or reg.status != "active"
        ):
            raise RevisionValidationStaleError("Revision validation does not match the active repository trust state.")
        return TrustContextDTO(
            application_id=reg.application_id,
            repository_id=reg.repository_id,
            repository_trust_generation=repo.trust_generation,
            revision_id=reg.id,
            repository_revision=reg.repository_revision,
            snapshot_id=reg.snapshot_id,
            revision_validation_id=reg.active_validation_id,
            revision_validation_epoch=reg.validation_epoch,
        )
