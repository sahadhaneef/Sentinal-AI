"""FastAPI main application."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .core.config import get_settings
from .core.errors import SentinelError
from .core.logging import configure_logging, get_logger, new_request_id
from .core.security import _CSRF_COOKIE, _SESSION_COOKIE, create_csrf_token, create_session_token
from .db.base import init_db
from .schemas.common import ApiErrorBody, ApiErrorResponse, Meta

configure_logging()
logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("SENTINEL AI backend starting...")
    await init_db()
    logger.info("Database initialised.")

    from .agents.registry import configure_diagnosis_worker_from_settings

    configured = configure_diagnosis_worker_from_settings()
    if configured is not None:
        logger.info("Registered configured real Diagnosis worker", extra={"worker": configured.name})

    # Automatically recover and resume interrupted workflows & stale dispatcher jobs from DB
    from .db.session import get_session_factory
    from .services.manager import ManagerAgent
    from .workers.dispatcher import get_dispatcher

    factory = get_session_factory()
    async with factory() as session:
        dispatcher = get_dispatcher()
        recovered_jobs = await dispatcher.recover_stale_jobs(session)
        if recovered_jobs:
            logger.info("Recovered stale dispatcher jobs on startup", extra={"count": len(recovered_jobs)})
        manager = ManagerAgent(session)
        resumed = await manager.resume_interrupted_workflows()
        if resumed:
            logger.info("Resumed interrupted workflows on startup", extra={"count": len(resumed), "items": resumed})

    from .services.log_collector import start_log_collector, stop_log_collector

    start_log_collector()
    try:
        yield
    finally:
        await stop_log_collector()
        logger.info("SENTINEL AI backend shutting down.")


settings = get_settings()

app = FastAPI(
    title="SENTINEL AI Backend",
    version="1.0.0",
    description="Manager Agent, workflow orchestration, approval and persistence layer.",
    lifespan=lifespan,
)

# ?? CORS ??????????????????????????????????????????????????????????????????????
app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.cors_allow_origin],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-ID"],
)


# ?? Request ID middleware ?????????????????????????????????????????????????????
@app.middleware("http")
async def attach_request_id(request: Request, call_next):
    request_id = new_request_id()
    request.state.request_id = request_id
    response: Response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    return response


@app.middleware("http")
async def development_auto_reviewer_session(request: Request, call_next):
    """Issue an opt-in demo reviewer only when explicitly enabled in development."""
    response: Response = await call_next(request)
    runtime_settings = get_settings()
    if (
        runtime_settings.is_development
        and runtime_settings.development_auto_reviewer_session
        and not request.cookies.get(_SESSION_COOKIE)
    ):
        response.set_cookie(
            _SESSION_COOKIE,
            create_session_token("demo_reviewer", role="reviewer"),
            max_age=runtime_settings.session_max_age_seconds,
            httponly=True,
            samesite="lax",
        )
        response.set_cookie(
            _CSRF_COOKIE,
            create_csrf_token(),
            max_age=runtime_settings.session_max_age_seconds,
            httponly=False,
            samesite="lax",
        )
    return response


# ?? Global exception handler ??????????????????????????????????????????????????
@app.exception_handler(SentinelError)
async def sentinel_error_handler(request: Request, exc: SentinelError):
    request_id = getattr(request.state, "request_id", str(uuid.uuid4()))
    return JSONResponse(
        status_code=exc.status,
        content=ApiErrorResponse(
            error=ApiErrorBody(code=exc.code, message=exc.message, details=exc.details),
            meta=Meta(request_id=request_id),
        ).model_dump(mode="json"),
    )


@app.exception_handler(Exception)
async def generic_error_handler(request: Request, exc: Exception):
    request_id = getattr(request.state, "request_id", str(uuid.uuid4()))
    logger.exception("Unhandled error", exc_info=exc)
    return JSONResponse(
        status_code=500,
        content=ApiErrorResponse(
            error=ApiErrorBody(
                code="INTERNAL_ERROR",
                message="An unexpected error occurred.",
            ),
            meta=Meta(request_id=request_id),
        ).model_dump(mode="json"),
    )


# ?? Routers ???????????????????????????????????????????????????????????????????
from .api.v1 import router as api_v1_router  # noqa: E402

app.include_router(api_v1_router, prefix="/api/v1")
