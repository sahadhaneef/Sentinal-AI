"""Automatic allowlisted workspace JSONL log collector for SENTINEL AI.

Intended for single-process Uvicorn development/demo execution (`--workers 1`).
A module-level asyncio task does not coordinate across multiple worker processes.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.schemas import ApplicationLog

from ..core.config import get_settings
from ..core.logging import get_logger
from ..db.models import Application, Setting
from ..db.session import get_session_factory
from .manager import ManagerAgent

logger = get_logger(__name__)

MAX_LINE_BYTES = 64 * 1024
MAX_LINES_PER_POLL = 100


class WorkspaceLogCollector:
    """Reads complete JSONL log lines from an allowlisted workspace log file."""

    def __init__(
        self,
        app_id: str = "app_demo",
        workspace_path: Path | str | None = None,
        relative_log_path: str = "logs/app.jsonl",
    ) -> None:
        settings = get_settings()
        self.app_id = app_id
        self.workspace_root = Path(workspace_path or settings.demo_workspace_path).resolve()
        self.relative_log_path = relative_log_path
        self._offset: int = 0
        self._inode: int | None = None

    def resolve_safe_log_path(self) -> Path:
        """Resolve log path and ensure it stays strictly inside workspace_root."""
        candidate_raw = self.workspace_root / self.relative_log_path
        if candidate_raw.is_symlink():
            resolved = candidate_raw.resolve()
            if not resolved.is_relative_to(self.workspace_root):
                raise ValueError("Symlink log path escapes allowlisted workspace.")
            return resolved
        resolved = candidate_raw.resolve()
        if not resolved.is_relative_to(self.workspace_root):
            raise ValueError("Log path escapes allowlisted workspace.")
        return resolved

    async def get_poll_interval(self, session: AsyncSession) -> int:
        """Read monitoring_interval_seconds from Setting (clamped 3..60)."""
        row = await session.scalar(
            select(Setting).where(Setting.key == "monitoring_interval_seconds")
        )
        if row is None:
            return 5
        try:
            val = int(json.loads(row.value_json))
        except Exception:
            return 5
        return max(3, min(60, val))

    async def poll_once(self, session: AsyncSession) -> int:
        """Poll the allowlisted log file once and ingest new complete lines."""
        app = await session.scalar(select(Application).where(Application.id == self.app_id))
        if app is None or not app.monitoring_enabled:
            return 0

        log_path = self.resolve_safe_log_path()
        if not log_path.exists() or not log_path.is_file():
            return 0

        stat = log_path.stat()
        if self._inode is None:
            self._inode = stat.st_ino
        elif stat.st_ino != self._inode or stat.st_size < self._offset:
            # Log rotated or truncated: reset cursor to start of file.
            self._inode = stat.st_ino
            self._offset = 0

        if stat.st_size == self._offset:
            return 0

        processed = 0
        manager = ManagerAgent(session)

        with log_path.open("rb") as fh:
            fh.seek(self._offset)
            for _ in range(MAX_LINES_PER_POLL):
                line_start = fh.tell()
                raw_bytes = fh.readline(MAX_LINE_BYTES + 1)
                if not raw_bytes:
                    break
                if not raw_bytes.endswith(b"\n"):
                    if len(raw_bytes) > MAX_LINE_BYTES:
                        # Oversized line without newline: skip safely until next newline.
                        logger.warning(
                            "Skipped oversized log line",
                            extra={"app_id": self.app_id, "offset": line_start},
                        )
                        self._offset = fh.tell()
                        continue
                    # Partial trailing line: rewind and wait for next poll.
                    fh.seek(line_start)
                    break

                if len(raw_bytes) > MAX_LINE_BYTES:
                    logger.warning(
                        "Skipped oversized log line",
                        extra={"app_id": self.app_id, "offset": line_start},
                    )
                    self._offset = fh.tell()
                    continue

                try:
                    decoded = raw_bytes.decode("utf-8").strip()
                except UnicodeDecodeError:
                    logger.warning(
                        "Skipped non-UTF8 log line",
                        extra={"app_id": self.app_id, "offset": line_start},
                    )
                    self._offset = fh.tell()
                    continue

                if not decoded:
                    self._offset = fh.tell()
                    continue

                try:
                    payload: dict[str, Any] = json.loads(decoded)
                    if not isinstance(payload, dict):
                        raise ValueError("Log line JSON must be an object.")
                    payload.setdefault("app_id", app.id)
                    if not payload.get("repository_revision"):
                        payload["repository_revision"] = app.repository_revision
                    validated = ApplicationLog.model_validate(payload)
                except Exception as exc:
                    logger.warning(
                        "Skipped malformed log line",
                        extra={
                            "app_id": self.app_id,
                            "offset": line_start,
                            "error_type": type(exc).__name__,
                        },
                    )
                    self._offset = fh.tell()
                    continue

                try:
                    incident, _created = await manager.ingest_application_log(validated.model_dump())
                    if incident is not None:
                        await session.commit()
                except IntegrityError:
                    await session.rollback()
                    logger.info(
                        "Concurrent duplicate incident suppressed by Manager constraint",
                        extra={"app_id": self.app_id, "offset": line_start},
                    )
                except Exception:
                    await session.rollback()
                    # Leave cursor before this line so transient DB errors remain retryable.
                    fh.seek(line_start)
                    raise

                self._offset = fh.tell()
                processed += 1

        return processed


_collector_task: asyncio.Task[None] | None = None


async def _collector_loop(collector: WorkspaceLogCollector) -> None:
    factory = get_session_factory()
    while True:
        interval = 5
        try:
            async with factory() as session:
                interval = await collector.get_poll_interval(session)
                await collector.poll_once(session)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Workspace log collector poll failed",
                extra={"error_type": type(exc).__name__},
            )
        await asyncio.sleep(interval)


def start_log_collector() -> asyncio.Task[None] | None:
    """Start the background log collector task outside test environments."""
    global _collector_task
    if os.getenv("PYTEST_CURRENT_TEST"):
        return None
    settings = get_settings()
    if settings.app_env == "test":
        return None
    if _collector_task is not None and not _collector_task.done():
        return _collector_task
    collector = WorkspaceLogCollector(app_id=settings.demo_app_id)
    _collector_task = asyncio.create_task(_collector_loop(collector), name="workspace-log-collector")
    return _collector_task


async def stop_log_collector() -> None:
    """Cancel and await the background log collector task cleanly."""
    global _collector_task
    if _collector_task is None:
        return
    task = _collector_task
    _collector_task = None
    if not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
