"""Migration 0014 adds per-artifact state without losing historic rows (#637)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from alembic.config import Config

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PRE_REVISION = "0013_legacy_signing_trust"
PER_ARTIFACT_REVISION = "0014_per_artifact_state"


def _alembic(database: Path) -> Config:
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{database}")
    return config


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def test_upgrade_adds_per_artifact_columns_and_keeps_rows(tmp_path: Path) -> None:
    database = tmp_path / "migration.db"
    config = _alembic(database)
    command.upgrade(config, PRE_REVISION)

    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO operations (type, status, actor_username, progress_current, "
            "progress_total, total_artifacts, successful_artifacts, failed_artifacts, "
            "skipped_artifacts, conflict_artifacts, created_at, updated_at) "
            "VALUES ('EXPORT', 'COMPLETED', 'admin', 1, 1, 1, 1, 0, 0, 0, "
            "'2026-09-01 00:00:00', '2026-09-01 00:00:00')"
        )
        connection.execute(
            "INSERT INTO artifact_results (operation_id, artifact_type, repository, "
            "status, started_at, finished_at) "
            "VALUES (1, 'container-image', 'team/app', 'VERIFIED', "
            "'2026-09-01 00:00:00', '2026-09-01 00:05:00')"
        )
        connection.commit()

    command.upgrade(config, PER_ARTIFACT_REVISION)

    with sqlite3.connect(database) as connection:
        columns = _columns(connection, "artifact_results")
        assert {
            "artifact_id",
            "attempts",
            "payload_path",
            "payload_size",
            "payload_checksum",
            "payload_ready_at",
        }.issubset(columns)
        row = connection.execute(
            "SELECT status, attempts FROM artifact_results"
        ).fetchone()
        assert row == ("VERIFIED", 1)
        # No historic artifact or operation is dropped.
        assert connection.execute("SELECT COUNT(*) FROM artifact_results").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM operations").fetchone()[0] == 1


def test_downgrade_removes_columns(tmp_path: Path) -> None:
    database = tmp_path / "migration.db"
    config = _alembic(database)
    command.upgrade(config, PER_ARTIFACT_REVISION)
    command.downgrade(config, PRE_REVISION)
    with sqlite3.connect(database) as connection:
        columns = _columns(connection, "artifact_results")
        assert "attempts" not in columns
        assert "payload_checksum" not in columns
