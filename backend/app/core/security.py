"""Security utilities: session management, CSRF, actor identity, and role permissions."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import HTTPException, Request, status

from .config import get_settings
from .errors import ForbiddenError

if TYPE_CHECKING:
    pass


_PROTOTYPE_ACTOR = "demo_reviewer"
_PROTOTYPE_ROLE = "reviewer"
_SESSION_COOKIE = "sentinel_session"
_CSRF_COOKIE = "csrf_token"
_CSRF_HEADER = "X-CSRF-Token"

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "reviewer": frozenset({"diagnosis:review", "patch:approve", "incident:read", "workflow:run"}),
    "admin": frozenset({"diagnosis:review", "patch:approve", "patch:apply", "workflow:run", "incident:read"}),
    "operator": frozenset({"patch:apply", "workflow:run", "incident:read"}),
    "viewer": frozenset({"incident:read"}),
}


@dataclass(frozen=True)
class ActorIdentity:
    actor_id: str
    role: str
    permissions: frozenset[str]

    def has_permission(self, permission: str) -> bool:
        return permission in self.permissions


def _sign(value: str) -> str:
    key = get_settings().secret_key.encode()
    sig = hmac.new(key, value.encode(), hashlib.sha256).hexdigest()
    return f"{value}.{sig}"


def _verify_signature(signed: str) -> str | None:
    parts = signed.rsplit(".", 1)
    if len(parts) != 2:
        return None
    value, sig = parts
    expected = _sign(value).rsplit(".", 1)[1]
    if not hmac.compare_digest(sig, expected):
        return None
    return value


def create_session_token(actor_id: str = _PROTOTYPE_ACTOR, role: str = _PROTOTYPE_ROLE) -> str:
    if role not in ROLE_PERMISSIONS:
        raise ValueError(f"Unsupported role '{role}'.")
    ts = int(time.time())
    raw = f"{actor_id}:{role}:{ts}"
    return _sign(raw)


def decode_session_identity(token: str, max_age: int = 86400) -> ActorIdentity | None:
    raw = _verify_signature(token)
    if not raw:
        return None
    parts = raw.split(":")
    if len(parts) == 3:
        actor_id, role, ts_str = parts
    elif len(parts) == 2:
        actor_id, ts_str = parts
        role = _PROTOTYPE_ROLE
    else:
        return None
    if role not in ROLE_PERMISSIONS:
        return None
    try:
        issued_at = int(ts_str)
    except ValueError:
        return None
    if int(time.time()) - issued_at > max_age:
        return None
    return ActorIdentity(actor_id=actor_id, role=role, permissions=ROLE_PERMISSIONS[role])


def decode_session_token(token: str, max_age: int = 86400) -> str | None:
    identity = decode_session_identity(token, max_age=max_age)
    return identity.actor_id if identity else None


def create_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def get_current_actor_identity(request: Request) -> ActorIdentity | None:
    """Extract authenticated actor identity and permissions from signed session cookie."""
    settings = get_settings()
    raw_session = request.cookies.get(_SESSION_COOKIE, "")
    if raw_session:
        identity = decode_session_identity(raw_session, settings.session_max_age_seconds)
        if identity:
            return identity
    if settings.is_development:
        return ActorIdentity(
            actor_id=_PROTOTYPE_ACTOR,
            role=_PROTOTYPE_ROLE,
            permissions=ROLE_PERMISSIONS[_PROTOTYPE_ROLE],
        )
    return None


def get_current_actor(request: Request) -> str | None:
    """Extract actor from signed session cookie.

    In development mode, falls back to demo_reviewer if not authenticated.
    Outside development mode, returns None if unauthenticated.
    """
    identity = get_current_actor_identity(request)
    return identity.actor_id if identity else None


def require_actor_identity(request: Request) -> ActorIdentity:
    """Dependency: returns ActorIdentity or raises 401."""
    identity = get_current_actor_identity(request)
    if not identity:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")
    return identity


def require_actor(request: Request) -> str:
    """Dependency: returns actor or raises 401."""
    return require_actor_identity(request).actor_id


def require_permission(request: Request, permission: str) -> ActorIdentity:
    """Verify authenticated actor holds the required Manager-side permission."""
    identity = require_actor_identity(request)
    if not identity.has_permission(permission):
        raise ForbiddenError(f"Permission '{permission}' is required for this operation.")
    return identity


def verify_csrf(request: Request) -> None:
    """Verify CSRF token for mutations. Raises 403 on failure."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    if request.url.path.endswith("/auth/login") or request.url.path.endswith("/auth/logout"):
        return
    csrf_header = request.headers.get(_CSRF_HEADER, "")
    csrf_cookie = request.cookies.get(_CSRF_COOKIE, "")
    if not csrf_header and not csrf_cookie and get_settings().is_development:
        return
    if not csrf_cookie:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Missing CSRF cookie.")
    if not csrf_header or not hmac.compare_digest(csrf_header, csrf_cookie):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="CSRF token mismatch or missing header.")


async def check_idempotency(db, key: str | None, endpoint: str | None = None, actor_id: str | None = None):
    """Check if an idempotency key was previously processed for this endpoint and actor."""
    if not key:
        return None
    from sqlalchemy import select

    from ..db.models import IdempotencyRecord
    from .errors import ConflictError

    rec = await db.scalar(select(IdempotencyRecord).where(IdempotencyRecord.key == key))
    if rec:
        if endpoint and rec.endpoint != endpoint:
            raise ConflictError("Idempotency-Key cannot be reused across different endpoints.")
        if actor_id and rec.actor_id != actor_id:
            raise ConflictError("Idempotency-Key cannot be reused by a different actor.")
    return rec


async def record_idempotency(db, key: str | None, endpoint: str, actor_id: str, status_code: int, response_json: str):
    """Record processed idempotency key safely under concurrency."""
    if not key:
        return
    from sqlalchemy.exc import IntegrityError

    from ..db.models import IdempotencyRecord

    rec = IdempotencyRecord(
        key=key,
        endpoint=endpoint,
        actor_id=actor_id,
        response_status=status_code,
        response_json=response_json,
    )
    db.add(rec)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
