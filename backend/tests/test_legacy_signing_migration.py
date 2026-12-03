"""Migration 0013 keeps historic signing/trust evidence readable (#636)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from alembic.config import Config

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PRE_REVISION = "0012_first_run_admin"
LEGACY_REVISION = "0013_legacy_signing_trust"
FINGERPRINT = "sha256:" + "c" * 64


def _alembic(database: Path) -> Config:
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{database}")
    return config


def _insert_operation(
    connection: sqlite3.Connection,
    *,
    operation_type: str,
    status: str,
    fingerprint: str | None = None,
    handoff: bool = False,
) -> int:
    values: dict[str, object] = {
        "type": operation_type,
        "status": status,
        "actor_user_id": 1,
        "actor_username": "admin",
        "progress_current": 0,
        "progress_total": 0,
        "total_artifacts": 0,
        "successful_artifacts": 0,
        "failed_artifacts": 0,
        "skipped_artifacts": 0,
        "conflict_artifacts": 0,
        "created_at": "2026-09-01 00:00:00",
        "updated_at": "2026-09-01 00:00:00",
    }
    if fingerprint is not None:
        values["bundle_signing_key_fingerprint"] = fingerprint
    if handoff:
        values["handoff_filename"] = "D1.htp-handoff.json"
        values["handoff_sha256"] = "a" * 64
        values["handoff_size_bytes"] = 4242
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    cursor = connection.execute(
        f"INSERT INTO operations ({columns}) VALUES ({placeholders})",
        tuple(values.values()),
    )
    return int(cursor.lastrowid or 0)


def test_upgrade_preserves_history_and_marks_legacy_metadata(tmp_path: Path) -> None:
    database = tmp_path / "migration.db"
    config = _alembic(database)
    command.upgrade(config, PRE_REVISION)

    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO users "
            "(username, password_hash, role, is_active, must_change_password, "
            "created_at, updated_at) "
            "VALUES ('admin', 'x', 'admin', 1, 0, '2026-09-01', '2026-09-01')"
        )
        legacy_id = _insert_operation(
            connection,
            operation_type="EXPORT",
            status="COMPLETED",
            fingerprint=FINGERPRINT,
            handoff=True,
        )
        fresh_id = _insert_operation(
            connection,
            operation_type="IMPORT",
            status="FAILED",
        )
        connection.commit()

    command.upgrade(config, "head")

    with sqlite3.connect(database) as connection:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(operations)")
        }
        # The live column was renamed, values preserved; only legacy columns remain.
        assert "bundle_signing_key_fingerprint" not in columns
        assert "legacy_bundle_signing_key_fingerprint" in columns
        assert {
            "legacy_signing_metadata",
            "legacy_handoff_metadata",
            "handoff_filename",
            "handoff_sha256",
            "handoff_size_bytes",
        } <= columns

        rows = {
            row[0]: row[1:]
            for row in connection.execute(
                "SELECT id, legacy_bundle_signing_key_fingerprint, "
                "legacy_signing_metadata, legacy_handoff_metadata, "
                "handoff_filename, handoff_sha256, handoff_size_bytes "
                "FROM operations"
            )
        }
        assert rows[legacy_id] == (
            FINGERPRINT,
            1,
            1,
            "D1.htp-handoff.json",
            "a" * 64,
            4242,
        )
        assert rows[fresh_id] == (None, 0, 0, None, None, None)

        # Users and other history rows survive the upgrade untouched.
        assert connection.execute("SELECT COUNT(*) FROM users").fetchone() == (1,)
        assert connection.execute("SELECT COUNT(*) FROM operations").fetchone() == (2,)


def test_downgrade_restores_live_column_without_data_loss(tmp_path: Path) -> None:
    database = tmp_path / "migration.db"
    config = _alembic(database)
    command.upgrade(config, PRE_REVISION)

    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO users "
            "(username, password_hash, role, is_active, must_change_password, "
            "created_at, updated_at) "
            "VALUES ('admin', 'x', 'admin', 1, 0, '2026-09-01', '2026-09-01')"
        )
        legacy_id = _insert_operation(
            connection,
            operation_type="EXPORT",
            status="COMPLETED",
            fingerprint=FINGERPRINT,
        )
        connection.commit()

    command.upgrade(config, LEGACY_REVISION)
    command.downgrade(config, PRE_REVISION)

    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT bundle_signing_key_fingerprint FROM operations WHERE id = ?",
            (legacy_id,),
        ).fetchone()
    assert row == (FINGERPRINT,)
