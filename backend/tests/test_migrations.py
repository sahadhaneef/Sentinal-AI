from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from app.db.models import Base

BACKEND_DIR = Path(__file__).resolve().parents[1]


def _migration_env(database: Path) -> dict[str, str]:
    environment = os.environ.copy()
    environment["DATABASE_URL"] = f"sqlite+aiosqlite:///{database.as_posix()}"
    return environment


def _upgrade(database: Path, revision: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", revision],
        cwd=BACKEND_DIR,
        env=_migration_env(database),
        capture_output=True,
        check=False,
        text=True,
    )


def test_fresh_migration_creates_complete_manager_schema(tmp_path: Path) -> None:
    database = tmp_path / "fresh.sqlite"
    result = _upgrade(database, "head")
    assert result.returncode == 0, result.stdout + result.stderr

    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        names = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name != 'alembic_version'"
            )
        }
        assert names == set(Base.metadata.tables)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("b8d71f60c2a4",)


def test_upgrade_from_initial_revision_preserves_existing_rows(tmp_path: Path) -> None:
    database = tmp_path / "existing.sqlite"
    initial = _upgrade(database, "2dbc2c39ef2d")
    assert initial.returncode == 0, initial.stdout + initial.stderr

    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            INSERT INTO applications (
                id, name, description, workspace_key, repository_revision,
                monitoring_enabled, status, supported_errors, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            """,
            ("app_preserved", "Existing", "preserve", "workspace", "abc123", 1, "healthy", "[]"),
        )
        connection.commit()

    upgraded = _upgrade(database, "head")
    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr

    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT name FROM applications WHERE id = ?",
            ("app_preserved",),
        ).fetchone() == ("Existing",)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("b8d71f60c2a4",)


def test_upgrade_from_phase5_head_preserves_rows_and_adds_phase6_tables(tmp_path: Path) -> None:
    database = tmp_path / "phase5.sqlite"
    phase5 = _upgrade(database, "e3849a79e6b2")
    assert phase5.returncode == 0, phase5.stdout + phase5.stderr

    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            INSERT INTO applications (
                id, name, description, workspace_key, repository_revision,
                monitoring_enabled, status, supported_errors, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            """,
            ("app_p5", "Phase5", "preserve", "workspace", "abc123", 1, "healthy", "[]"),
        )
        connection.commit()

    upgraded = _upgrade(database, "head")
    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr

    with sqlite3.connect(database) as connection:
        names = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name != 'alembic_version'"
            )
        }
        assert names == set(Base.metadata.tables)
        assert connection.execute(
            "SELECT name FROM applications WHERE id = ?",
            ("app_p5",),
        ).fetchone() == ("Phase5",)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("b8d71f60c2a4",)


def test_direct_phase6_upgrade_adds_safe_lease_and_legacy_candidate_bindings(tmp_path: Path) -> None:
    database = tmp_path / "phase6.sqlite"
    base = _upgrade(database, "69f64c252b64")
    assert base.returncode == 0, base.stdout + base.stderr
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            """INSERT INTO applications (
                id, name, description, workspace_key, repository_revision,
                monitoring_enabled, status, supported_errors, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            ("app_migration", "Migration", "existing", "workspace", "abc123", 1, "healthy", "[]"),
        )
        connection.execute(
            """INSERT INTO repositories (
                id, application_id, slug, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            ("repo_legacy", "app_migration", "legacy", "active"),
        )
        connection.execute(
            """INSERT INTO incidents (
                id, application_id, source_event_id, fingerprint, severity, error_type,
                message, source_log, status, current_stage, repository_revision,
                detected_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (
                "inc_migration",
                "app_migration",
                "evt_1",
                "fp_1",
                "medium",
                "ValueError",
                "error",
                "log",
                "diagnosing",
                "diagnosing",
                "abc123",
            ),
        )
        connection.execute(
            """INSERT INTO workflow_jobs (
                id, incident_id, run_id, job_type, status, actor_id, worker_id,
                attempt, max_attempts, cancel_requested, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            ("job_migration", "inc_migration", None, "automated_pipeline", "queued", "dispatcher", None, 0, 3, 0),
        )
        connection.execute(
            """INSERT INTO patch_candidates (
                id, incident_id, run_id, version, base_revision, patch_hash,
                diff_content, changed_files_json, rationale, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (
                "cand_migration",
                "inc_migration",
                "run_legacy",
                1,
                "abc123",
                "hash_1",
                "diff",
                "[]",
                "legacy",
                "proposed",
            ),
        )
        connection.commit()
    upgraded = _upgrade(database, "head")
    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr

    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        job_columns = {row[1]: row for row in connection.execute("PRAGMA table_info(workflow_jobs)")}
        candidate_columns = {row[1] for row in connection.execute("PRAGMA table_info(patch_candidates)")}
        repository_columns = {row[1] for row in connection.execute("PRAGMA table_info(repositories)")}
        validation_columns = {row[1] for row in connection.execute("PRAGMA table_info(validation_results)")}
        assert job_columns["lease_generation"][3] == 1
        assert job_columns["lease_generation"][4] == "'0'"
        assert {"revision_id", "snapshot_id"} <= candidate_columns
        assert {"trust_status", "trust_generation"} <= repository_columns
        assert {"testing_run_id", "repository_trust_generation", "revision_validation_id"} <= validation_columns
        assert connection.execute(
            "SELECT trust_status, trust_generation FROM repositories WHERE id = 'repo_legacy'"
        ).fetchone() == ("untrusted", None)
        assert connection.execute(
            "SELECT lease_generation FROM workflow_jobs WHERE id = 'job_migration'"
        ).fetchone() == (0,)
        assert connection.execute(
            "SELECT revision_id, snapshot_id FROM patch_candidates WHERE id = 'cand_migration'"
        ).fetchone() == (None, None)
        assert connection.execute("SELECT status FROM patch_candidates WHERE id = 'cand_migration'").fetchone() == (
            "proposed",
        )
        assert connection.execute(
            "SELECT repository_trust_generation, revision_validation_id FROM patch_candidates "
            "WHERE id = 'cand_migration'"
        ).fetchone() == (None, None)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("PRAGMA foreign_keys").fetchone() == (1,)
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("b8d71f60c2a4",)
