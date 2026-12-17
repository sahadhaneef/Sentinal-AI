"""Authentication and session management router."""

from __future__ import annotations

import hmac

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from ...core.config import get_settings
from ...core.security import (
    _CSRF_COOKIE,
    _SESSION_COOKIE,
    ROLE_PERMISSIONS,
    create_csrf_token,
    create_session_token,
    get_current_actor_identity,
)
from ...schemas.common import ApiResponse, Meta

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=50)
    password: str = Field(min_length=1, max_length=256)


class ActorOut(BaseModel):
    actor_id: str
    authenticated: bool
    role: str
    permissions: list[str] = Field(default_factory=list)


@router.post("/login", response_model=ApiResponse[ActorOut])
async def login(body: LoginRequest, request: Request, response: Response):
    """Authenticate and issue signed session and CSRF cookies."""
    settings = get_settings()
    request_id = getattr(request.state, "request_id", "")

    actor_id = body.username.strip()
    accounts = (
        (settings.reviewer_username, settings.reviewer_password, "reviewer"),
        (settings.operator_username, settings.operator_password, "operator"),
        (settings.admin_username, settings.admin_password, "admin"),
    )
    account = next(
        (
            (username, role)
            for username, password, role in accounts
            if username
            and password
            and hmac.compare_digest(username.encode("utf-8"), actor_id.encode("utf-8"))
            and hmac.compare_digest(password.encode("utf-8"), body.password.encode("utf-8"))
        ),
        None,
    )
    if account is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid username or password.")
    actor_id, role = account
    session_token = create_session_token(actor_id, role=role)
    csrf_token = create_csrf_token()

    response.set_cookie(
        _SESSION_COOKIE,
        session_token,
        max_age=settings.session_max_age_seconds,
        httponly=True,
        samesite="lax",
    )
    response.set_cookie(
        _CSRF_COOKIE,
        csrf_token,
        max_age=settings.session_max_age_seconds,
        httponly=False,
        samesite="lax",
    )

    return ApiResponse(
        data=ActorOut(
            actor_id=actor_id,
            authenticated=True,
            role=role,
            permissions=sorted(ROLE_PERMISSIONS[role]),
        ),
        meta=Meta(request_id=request_id),
    )


@router.post("/logout", response_model=ApiResponse[dict])
async def logout(request: Request, response: Response):
    """Clear session and CSRF cookies."""
    request_id = getattr(request.state, "request_id", "")
    response.delete_cookie(_SESSION_COOKIE)
    response.delete_cookie(_CSRF_COOKIE)
    return ApiResponse(data={"message": "Logged out successfully."}, meta=Meta(request_id=request_id))


@router.get("/me", response_model=ApiResponse[ActorOut])
async def get_me(request: Request):
    """Get current reviewer identity."""
    request_id = getattr(request.state, "request_id", "")
    identity = get_current_actor_identity(request)
    if not identity:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated.")
    return ApiResponse(
        data=ActorOut(
            actor_id=identity.actor_id,
            authenticated=True,
            role=identity.role,
            permissions=sorted(identity.permissions),
        ),
        meta=Meta(request_id=request_id),
    )
