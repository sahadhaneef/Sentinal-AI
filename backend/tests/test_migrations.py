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
        names = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name != 'alembic_version'"
            )
        }
        assert names == set(Base.metadata.tables)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("e3849a79e6b2",)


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
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("e3849a79e6b2",)
