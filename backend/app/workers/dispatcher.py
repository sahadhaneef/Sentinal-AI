"""Durable DB-backed workflow dispatcher.

Coordinates background execution of workflow stages with persistent WorkflowJob
records, atomic task claiming, worker leases, cancellation, bounded retries,
and process-restart recovery. Never relies exclusively on in-memory state.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.errors import ConflictError
from ..core.logging import get_logger
from ..db.models import IncidentRun, WorkflowJob
from ..db.session import get_session_factory
from ..services.manager import TERMINAL_STATES, ManagerAgent

logger = get_logger(__name__)

DEFAULT_LEASE_SECONDS = 120


class WorkflowDispatcher:
    """Dispatches, claims, leases, and recovers durable workflow executions."""

    def __init__(self, worker_id: str | None = None) -> None:
        self.worker_id = worker_id or f"worker_{uuid.uuid4().hex[:8]}"
        self._active_tasks: dict[str, asyncio.Task] = {}

    async def enqueue_job(
        self,
        session: AsyncSession,
        incident_id: str,
        actor_id: str = "dispatcher",
        job_type: str = "automated_pipeline",
        max_attempts: int = 3,
    ) -> WorkflowJob:
        """Persist a new queued WorkflowJob. Prevents duplicate active jobs per incident."""
        job = WorkflowJob(
            incident_id=incident_id,
            job_type=job_type,
            status="queued",
            actor_id=actor_id,
            max_attempts=max_attempts,
        )
        session.add(job)
        try:
            await session.commit()
            await session.refresh(job)
            return job
        except IntegrityError as exc:
            await session.rollback()
            raise ConflictError(f"An active workflow job already exists for incident '{incident_id}'.") from exc

    async def claim_job(
        self,
        session: AsyncSession,
        job_id: str | None = None,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
    ) -> WorkflowJob | None:
        """Atomically claim a queued or expired-lease job with a worker lease."""
        now = datetime.now(UTC)
        lease_until = now + timedelta(seconds=lease_seconds)

        query = select(WorkflowJob).where(
            or_(
                WorkflowJob.status == "queued",
                (WorkflowJob.status.in_(["claimed", "running"])) & (WorkflowJob.lease_expires_at < now),
            ),
            WorkflowJob.cancel_requested.is_(False),
            WorkflowJob.attempt < WorkflowJob.max_attempts,
        )
        if job_id:
            query = query.where(WorkflowJob.id == job_id)
        else:
            query = query.order_by(WorkflowJob.created_at.asc())

        candidate = await session.scalar(query)
        if not candidate:
            return None

        res = await session.execute(
            update(WorkflowJob)
            .where(
                WorkflowJob.id == candidate.id,
                or_(
                    WorkflowJob.status == "queued",
                    (WorkflowJob.status.in_(["claimed", "running"])) & (WorkflowJob.lease_expires_at < now),
                ),
                WorkflowJob.lease_generation == candidate.lease_generation,
                WorkflowJob.cancel_requested.is_(False),
            )
            .values(
                status="claimed",
                worker_id=self.worker_id,
                lease_expires_at=lease_until,
                lease_generation=candidate.lease_generation + 1,
                attempt=candidate.attempt + 1,
                started_at=candidate.started_at or now,
                updated_at=now,
            )
        )
        await session.commit()
        if res.rowcount != 1:
            return None

        return await session.scalar(select(WorkflowJob).where(WorkflowJob.id == candidate.id))

    async def renew_lease(
        self,
        session: AsyncSession,
        job_id: str,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        *,
        lease_generation: int,
    ) -> bool:
        """Renew worker lease if this worker still owns the unexpired generation and it wasn't cancelled."""
        if lease_generation is None:
            return False
        now = datetime.now(UTC)
        lease_until = now + timedelta(seconds=lease_seconds)
        conditions = [
            WorkflowJob.id == job_id,
            WorkflowJob.worker_id == self.worker_id,
            WorkflowJob.cancel_requested.is_(False),
            WorkflowJob.status.in_(["claimed", "running"]),
            WorkflowJob.lease_expires_at.is_not(None),
            WorkflowJob.lease_expires_at > now,
        ]
        conditions.append(WorkflowJob.lease_generation == lease_generation)
        res = await session.execute(
            update(WorkflowJob)
            .where(*conditions)
            .values(status="running", lease_expires_at=lease_until, updated_at=now)
        )
        await session.commit()
        return res.rowcount == 1

    async def cancel_job(self, session: AsyncSession, incident_id: str, reason: str = "Cancelled by user.") -> bool:
        """Persist cancellation request and cancel any local asyncio handle."""
        now = datetime.now(UTC)
        res = await session.execute(
            update(WorkflowJob)
            .where(
                WorkflowJob.incident_id == incident_id,
                WorkflowJob.status.in_(["queued", "claimed", "running"]),
            )
            .values(
                cancel_requested=True,
                status="cancelled",
                last_error=reason,
                finished_at=now,
                updated_at=now,
            )
        )
        await session.commit()
        task = self._active_tasks.get(incident_id)
        if task and not task.done():
            task.cancel()
        return res.rowcount > 0

    async def execute_job(self, session: AsyncSession, job: WorkflowJob) -> dict[str, Any]:
        """Execute a claimed WorkflowJob through automated stages with lease & cancellation checks."""
        manager = ManagerAgent(session)
        incident_id = job.incident_id
        job_id = job.id
        worker_id = self.worker_id
        lease_generation = job.lease_generation

        try:
            # Ensure run exists
            inc = await manager._get_incident(incident_id)
            run: IncidentRun | None = None
            if inc.active_run_id:
                run = await session.scalar(select(IncidentRun).where(IncidentRun.id == inc.active_run_id))
            if not run or run.state in TERMINAL_STATES:
                run = await manager.start_run(incident_id, actor_id=job.actor_id)

            job.run_id = run.id
            await session.commit()

            # Stage 1: Diagnosis (if still in detected/diagnosing)
            if not await self.renew_lease(session, job.id, lease_generation=job.lease_generation):
                return {"status": "cancelled", "incident_id": incident_id}

            if run.state in ("detected", "diagnosing"):
                diag_res = await manager.run_diagnosis_stage(
                    incident_id,
                    lease_owner=self.worker_id,
                    job_id=job.id,
                    lease_generation=job.lease_generation,
                )
                await session.refresh(run)
                if (
                    diag_res.get("status")
                    in ("awaiting_diagnosis_review", "manual_review", "error", "timed_out", "cancelled")
                    or run.state == "awaiting_diagnosis_review"
                ):
                    await self._finish_job(
                        session,
                        job_id,
                        "completed",
                        worker_id=worker_id,
                        lease_generation=lease_generation,
                    )
                    return diag_res

            # Stage 2 & 3: Repair -> Testing loop (only after human diagnosis approval)
            while True:
                if not await self.renew_lease(session, job.id, lease_generation=job.lease_generation):
                    return {"status": "cancelled", "incident_id": incident_id}

                await session.refresh(run)
                if run.state in ("diagnosis_approved", "generating_patch", "revision_requested"):
                    repair_res = await manager.run_repair_stage(
                        incident_id,
                        lease_owner=self.worker_id,
                        job_id=job.id,
                        lease_generation=job.lease_generation,
                    )
                    if repair_res.get("status") in ("unresolved", "manual_review", "error", "timed_out"):
                        await self._finish_job(
                            session,
                            job_id,
                            "completed",
                            worker_id=worker_id,
                            lease_generation=lease_generation,
                        )
                        return repair_res

                if not await self.renew_lease(session, job.id, lease_generation=job.lease_generation):
                    return {"status": "cancelled", "incident_id": incident_id}

                await session.refresh(run)
                if run.state == "validating":
                    test_res = await manager.run_testing_stage(
                        incident_id,
                        lease_owner=self.worker_id,
                        job_id=job.id,
                        lease_generation=job.lease_generation,
                    )
                    await session.refresh(run)
                    if run.state == "revision_requested":
                        continue
                    await self._finish_job(
                        session,
                        job_id,
                        "completed",
                        worker_id=worker_id,
                        lease_generation=lease_generation,
                    )
                    return test_res

                await self._finish_job(
                    session,
                    job_id,
                    "completed",
                    worker_id=worker_id,
                    lease_generation=lease_generation,
                )
                return {"status": run.state, "incident_id": incident_id}

        except asyncio.CancelledError:
            await self._finish_job(
                session,
                job_id,
                "cancelled",
                error="Job execution cancelled.",
                worker_id=worker_id,
                lease_generation=lease_generation,
            )
            return {"status": "cancelled", "incident_id": incident_id}
        except Exception as exc:
            logger.exception("WorkflowJob execution error", extra={"job_id": job.id, "incident_id": incident_id})
            await self._handle_job_failure(
                session,
                job,
                str(exc),
                job_id=job_id,
                worker_id=worker_id,
                lease_generation=lease_generation,
            )
            return {"status": "failed", "incident_id": incident_id, "error": str(exc)}

    async def _finish_job(
        self,
        session: AsyncSession,
        job_id: str,
        status: str,
        error: str | None = None,
        *,
        worker_id: str,
        lease_generation: int,
    ) -> bool:
        """Finish only the active, unexpired lease generation owned by this worker."""
        now = datetime.now(UTC)
        values: dict[str, Any] = {"status": status, "last_error": error, "finished_at": now, "updated_at": now}
        if status == "cancelled":
            values["cancel_requested"] = True
        res = await session.execute(
            update(WorkflowJob)
            .where(
                WorkflowJob.id == job_id,
                WorkflowJob.worker_id == worker_id,
                WorkflowJob.lease_generation == lease_generation,
                WorkflowJob.status.in_(["claimed", "running"]),
                WorkflowJob.cancel_requested.is_(False),
                WorkflowJob.lease_expires_at.is_not(None),
                WorkflowJob.lease_expires_at > now,
            )
            .values(**values)
        )
        await session.commit()
        return res.rowcount == 1

    async def _handle_job_failure(
        self,
        session: AsyncSession,
        job: WorkflowJob,
        error: str,
        *,
        job_id: str,
        worker_id: str,
        lease_generation: int,
    ) -> bool:
        """Retry or fail only while the original worker lease remains current and active."""
        now = datetime.now(UTC)
        values: dict[str, Any]
        if job.attempt < job.max_attempts:
            values = {
                "status": "queued",
                "worker_id": None,
                "lease_expires_at": None,
                "last_error": error,
                "updated_at": now,
            }
        else:
            values = {
                "status": "failed",
                "last_error": error,
                "finished_at": now,
                "updated_at": now,
            }
        res = await session.execute(
            update(WorkflowJob)
            .where(
                WorkflowJob.id == job_id,
                WorkflowJob.worker_id == worker_id,
                WorkflowJob.lease_generation == lease_generation,
                WorkflowJob.status.in_(["claimed", "running"]),
                WorkflowJob.cancel_requested.is_(False),
                WorkflowJob.lease_expires_at.is_not(None),
                WorkflowJob.lease_expires_at > now,
            )
            .values(**values)
        )
        await session.commit()
        return res.rowcount == 1

    async def recover_stale_jobs(self, session: AsyncSession) -> list[dict[str, Any]]:
        """Claim and execute any queued or expired-lease jobs after a server restart."""
        results: list[dict[str, Any]] = []
        while True:
            job = await self.claim_job(session)
            if not job:
                break
            res = await self.execute_job(session, job)
            results.append({"job_id": job.id, "incident_id": job.incident_id, "result": res})
        return results

    def dispatch_automated_run(self, incident_id: str, actor_id: str = "dispatcher") -> asyncio.Task:
        """Enqueue and launch a durable background workflow job."""
        task = asyncio.create_task(
            self._enqueue_and_run(incident_id, actor_id),
            name=f"pipeline_{incident_id}",
        )
        self._active_tasks[incident_id] = task
        task.add_done_callback(lambda _: self._active_tasks.pop(incident_id, None))
        return task

    async def _enqueue_and_run(self, incident_id: str, actor_id: str) -> dict[str, Any]:
        factory = get_session_factory()
        async with factory() as session:
            job = await self.enqueue_job(session, incident_id, actor_id=actor_id)
            claimed = await self.claim_job(session, job_id=job.id)
            if not claimed:
                return {"status": "conflict", "incident_id": incident_id}
            return await self.execute_job(session, claimed)


_dispatcher: WorkflowDispatcher | None = None


def get_dispatcher() -> WorkflowDispatcher:
    global _dispatcher
    if _dispatcher is None:
        _dispatcher = WorkflowDispatcher()
    return _dispatcher
