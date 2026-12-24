"""Applications endpoints."""
from __future__ import annotations

import json

from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.schemas import ApplicationLog

from ...core.errors import ConflictError, NotFoundError
from ...core.security import require_actor, verify_csrf
from ...db.models import Application
from ...db.session import get_db
from ...schemas.common import ApiResponse, ApplicationOut, IncidentOut, Meta
from ...services.manager import ManagerAgent

router = APIRouter(tags=["applications"])


def _to_app_out(app: Application) -> ApplicationOut:
    return ApplicationOut(
        id=app.id,
        name=app.name,
        description=app.description,
        workspace_key=app.workspace_key,
        repository_revision=app.repository_revision,
        monitoring_enabled=app.monitoring_enabled,
        status=app.status,
        supported_errors=json.loads(app.supported_errors),
    )


@router.get("/applications", response_model=ApiResponse[list[ApplicationOut]])
async def list_applications(request: Request, db: AsyncSession = Depends(get_db)):
    request_id = getattr(request.state, "request_id", "")
    apps = (await db.scalars(select(Application))).all()
    return ApiResponse(data=[_to_app_out(a) for a in apps], meta=Meta(request_id=request_id))


@router.get("/applications/{app_id}", response_model=ApiResponse[ApplicationOut])
async def get_application(app_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    request_id = getattr(request.state, "request_id", "")
    app = await db.scalar(select(Application).where(Application.id == app_id))
    if not app:
        raise NotFoundError("Application")
    return ApiResponse(data=_to_app_out(app), meta=Meta(request_id=request_id))


@router.post("/applications/{app_id}/monitoring/start", response_model=ApiResponse[ApplicationOut])
async def start_monitoring(
    app_id: str, request: Request, db: AsyncSession = Depends(get_db)
):
    verify_csrf(request)
    require_actor(request)
    request_id = getattr(request.state, "request_id", "")
    app = await db.scalar(select(Application).where(Application.id == app_id))
    if not app:
        raise NotFoundError("Application")
    app.monitoring_enabled = True
    app.status = "degraded"
    await db.commit()
    await db.refresh(app)
    return ApiResponse(data=_to_app_out(app), meta=Meta(request_id=request_id))


@router.post("/applications/{app_id}/monitoring/stop", response_model=ApiResponse[ApplicationOut])
async def stop_monitoring(
    app_id: str, request: Request, db: AsyncSession = Depends(get_db)
):
    verify_csrf(request)
    require_actor(request)
    request_id = getattr(request.state, "request_id", "")
    app = await db.scalar(select(Application).where(Application.id == app_id))
    if not app:
        raise NotFoundError("Application")
    app.monitoring_enabled = False
    app.status = "healthy"
    await db.commit()
    await db.refresh(app)
    return ApiResponse(data=_to_app_out(app), meta=Meta(request_id=request_id))


@router.post("/applications/{app_id}/logs", response_model=ApiResponse[dict[str, Any]])
async def ingest_application_log_endpoint(
    app_id: str,
    request: Request,
    payload: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_db),
):
    """Ingest a structured ApplicationLog for a monitored application."""
    verify_csrf(request)
    require_actor(request)
    request_id = getattr(request.state, "request_id", "")

    app = await db.scalar(select(Application).where(Application.id == app_id))
    if not app:
        raise NotFoundError("Application")
    if not app.monitoring_enabled:
        raise ConflictError("Monitoring is disabled for this application.")

    raw_log = dict(payload)
    raw_log.setdefault("app_id", app.id)
    if raw_log.get("app_id") != app.id:
        raise ConflictError("Payload app_id does not match target application.")
    if not raw_log.get("repository_revision"):
        raw_log["repository_revision"] = app.repository_revision

    validated = ApplicationLog.model_validate(raw_log)
    manager = ManagerAgent(db)
    incident, created = await manager.ingest_application_log(validated.model_dump())
    if incident is not None:
        await db.commit()
        await db.refresh(incident)

    return ApiResponse(
        data={
            "created": created,
            "ignored": incident is None,
            "incident": (
                IncidentOut.model_validate(incident).model_dump(mode="json")
                if incident is not None
                else None
            ),
        },
        meta=Meta(request_id=request_id),
    )
