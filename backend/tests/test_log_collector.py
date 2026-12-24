"""Tests for the automatic workspace JSONL log collector."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.db.models import Application, Incident
from backend.app.services.log_collector import WorkspaceLogCollector
from backend.app.services.manager import ManagerAgent


def _make_line(event_id: str, level: str = "ERROR", message: str = "Database connection failed") -> str:
    return json.dumps(
        {
            "source_event_id": event_id,
            "timestamp": datetime.now(UTC).isoformat(),
            "level": level,
            "message": message,
        }
    )


@pytest.mark.asyncio
async def test_collector_ingests_and_redacts_secrets(tmp_path: Path, db_session: AsyncSession):
    app = Application(id="app_col_1", name="Collector App", workspace_key="demo", monitoring_enabled=True)
    db_session.add(app)
    await db_session.flush()

    log_file = tmp_path / "logs" / "app.jsonl"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(
        _make_line("evt_c1", message="Database connection failed password=supersecret") + "\n",
        encoding="utf-8",
    )

    collector = WorkspaceLogCollector(app_id="app_col_1", workspace_path=tmp_path)
    count = await collector.poll_once(db_session)
    assert count == 1

    incidents = (await db_session.scalars(select(Incident).where(Incident.application_id == "app_col_1"))).all()
    assert len(incidents) == 1
    assert "supersecret" not in incidents[0].message
    assert "supersecret" not in incidents[0].source_log


@pytest.mark.asyncio
async def test_collector_skips_when_monitoring_disabled(tmp_path: Path, db_session: AsyncSession):
    app = Application(id="app_col_off", name="Disabled App", workspace_key="demo", monitoring_enabled=False)
    db_session.add(app)
    await db_session.flush()

    log_file = tmp_path / "logs" / "app.jsonl"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(_make_line("evt_off") + "\n", encoding="utf-8")

    collector = WorkspaceLogCollector(app_id="app_col_off", workspace_path=tmp_path)
    assert await collector.poll_once(db_session) == 0


@pytest.mark.asyncio
async def test_collector_rejects_path_traversal(tmp_path: Path, db_session: AsyncSession):
    app = Application(id="app_col_unsafe", name="Unsafe App", workspace_key="demo", monitoring_enabled=True)
    db_session.add(app)
    await db_session.flush()

    collector = WorkspaceLogCollector(
        app_id="app_col_unsafe",
        workspace_path=tmp_path,
        relative_log_path="../../outside.jsonl",
    )
    with pytest.raises(ValueError, match="escapes allowlisted workspace"):
        await collector.poll_once(db_session)


@pytest.mark.asyncio
async def test_collector_handles_partial_and_malformed_lines(tmp_path: Path, db_session: AsyncSession):
    app = Application(id="app_col_part", name="Partial App", workspace_key="demo", monitoring_enabled=True)
    db_session.add(app)
    await db_session.flush()

    log_file = tmp_path / "logs" / "app.jsonl"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    partial_line = _make_line("evt_part")
    # Write malformed JSON line + incomplete trailing line (no newline)
    log_file.write_text("{bad json\n" + partial_line, encoding="utf-8")

    collector = WorkspaceLogCollector(app_id="app_col_part", workspace_path=tmp_path)
    assert await collector.poll_once(db_session) == 0

    # Complete the trailing line with newline
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write("\n")

    assert await collector.poll_once(db_session) == 1


@pytest.mark.asyncio
async def test_collector_handles_truncation_rotation_and_duplicate_suppression(tmp_path: Path, db_session: AsyncSession):
    app = Application(id="app_col_rot", name="Rotation App", workspace_key="demo", monitoring_enabled=True)
    db_session.add(app)
    await db_session.flush()

    log_file = tmp_path / "logs" / "app.jsonl"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    line1 = _make_line("evt_rot_1", message="Database connection failed A") + "\n"
    line2 = _make_line("evt_rot_2", message="Database connection failed B") + "\n"
    log_file.write_text(line1 + line2, encoding="utf-8")

    collector = WorkspaceLogCollector(app_id="app_col_rot", workspace_path=tmp_path)
    assert await collector.poll_once(db_session) == 2

    # Truncate/rotate file with shorter content
    line3 = _make_line("evt_rot_3", message="Database connection failed C") + "\n"
    log_file.write_text(line3, encoding="utf-8")
    assert await collector.poll_once(db_session) == 1

    # Fresh collector after restart re-reads same lines, Manager deduplicates cleanly
    restarted = WorkspaceLogCollector(app_id="app_col_rot", workspace_path=tmp_path)
    await restarted.poll_once(db_session)
    incidents = (await db_session.scalars(select(Incident).where(Incident.application_id == "app_col_rot"))).all()
    assert len(incidents) == 3


@pytest.mark.asyncio
async def test_collector_retries_after_transient_failure(tmp_path: Path, db_session: AsyncSession, monkeypatch):
    app = Application(id="app_col_retry", name="Retry App", workspace_key="demo", monitoring_enabled=True)
    db_session.add(app)
    await db_session.commit()

    log_file = tmp_path / "logs" / "app.jsonl"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(_make_line("evt_retry_c") + "\n", encoding="utf-8")

    orig = ManagerAgent.ingest_application_log
    calls = {"n": 0}

    async def flaky_ingest(self, raw_log):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("Transient DB error")
        return await orig(self, raw_log)

    monkeypatch.setattr(ManagerAgent, "ingest_application_log", flaky_ingest)

    collector = WorkspaceLogCollector(app_id="app_col_retry", workspace_path=tmp_path)
    with pytest.raises(RuntimeError, match="Transient DB error"):
        await collector.poll_once(db_session)

    # Cursor did not advance on failure, so retry succeeds
    assert await collector.poll_once(db_session) == 1
    incidents = (await db_session.scalars(select(Incident).where(Incident.application_id == "app_col_retry"))).all()
    assert len(incidents) == 1
