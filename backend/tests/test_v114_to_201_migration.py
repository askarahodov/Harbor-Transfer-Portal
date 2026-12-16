"""Data migration qualification: v1.1.4 (0012) -> v2.0.1 (head).

v1.1.4 is the last release before the Native & Simple Edition (2.0.0/2.0.1).
Its schema stops at ``0012_first_run_admin``; 2.0.0 adds ``0013_legacy_signing_trust``
and ``0014_per_artifact_state``. This test builds a realistic v1.1.4 database
(users, login throttles, Harbor profiles, settings, completed/failed operations
with legacy signing metadata, artifact results, audit events), migrates it to
``head`` and asserts that history, users and settings survive unchanged.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from alembic.config import Config

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[1]
V114_REVISION = "0012_first_run_admin"
FINGERPRINT = "sha256:" + "d" * 64
PROFILES = [
    {
        "id": "0123456789abcdef0123456789abcdef",
        "name": "Nexus TARGET",
        "url": "https://nexus.target.local",
        "username": "admin",
        "verify_tls": True,
        "enabled": True,
        "registry_type": "nexus",
        "nexus_search_url": "https://nexus.target.local",
    },
]


def _alembic(database: Path) -> Config:
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{database}")
    return config


def _snapshot(connection: sqlite3.Connection) -> dict[str, list[tuple]]:
    return {
        "users": connection.execute(
            "SELECT id, username, password_hash, role, is_active, must_change_password, "
            "token_version, last_login_at FROM users ORDER BY id"
        ).fetchall(),
        "operations": connection.execute(
            "SELECT id, type, status, actor_username, comment, bundle_filename, "
            "bundle_sha256, bundle_size_bytes, harbor_profile_id, harbor_profile_name, "
            "import_receipt_json, created_at, updated_at FROM operations ORDER BY id"
        ).fetchall(),
        "artifacts": connection.execute(
            "SELECT id, operation_id, artifact_type, repository, reference, source_digest, "
            "target_digest, status, size_bytes, started_at, finished_at "
            "FROM artifact_results ORDER BY id"
        ).fetchall(),
        "settings": connection.execute(
            "SELECT key, value, description FROM setting_metadata ORDER BY key"
        ).fetchall(),
        "audit": connection.execute(
            "SELECT id, actor_user_id, actor_username, event_type, result, metadata_json "
            "FROM audit_events ORDER BY id"
        ).fetchall(),
        "throttles": connection.execute(
            "SELECT id, scope, subject_hash, failure_count, locked_until "
            "FROM login_throttles ORDER BY id"
        ).fetchall(),
    }


def _seed_v114(connection: sqlite3.Connection) -> None:
    connection.execute(
        "INSERT INTO users (id, username, password_hash, role, is_active, "
        "must_change_password, token_version, last_login_at, created_at, updated_at) "
        "VALUES (1, 'admin', '$argon2id$v114-admin', 'admin', 1, 0, 3, "
        "'2026-11-20 10:00:00', '2026-09-01 00:00:00', '2026-11-20 10:00:00')"
    )
    connection.execute(
        "INSERT INTO users (id, username, password_hash, role, is_active, "
        "must_change_password, token_version, last_login_at, created_at, updated_at) "
        "VALUES (2, 'operator', '$argon2id$v114-operator', 'operator', 1, 0, 1, NULL, "
        "'2026-09-02 00:00:00', '2026-09-02 00:00:00')"
    )
    connection.execute(
        "INSERT INTO login_throttles (id, scope, subject_hash, failure_count, "
        "window_started_at, locked_until, created_at, updated_at) "
        "VALUES (1, 'login', '" + "b" * 64 + "', 2, '2026-11-20 10:00:00', NULL, "
        "'2026-11-20 10:00:00', '2026-11-20 10:00:00')"
    )
    connection.execute(
        "INSERT INTO setting_metadata (key, value, description, created_at, updated_at) "
        "VALUES ('harbor.profiles.v1', ?, 'profiles', '2026-09-01', '2026-09-01')",
        (json.dumps(PROFILES),),
    )
    connection.execute(
        "INSERT INTO setting_metadata (key, value, description, created_at, updated_at) "
        "VALUES ('harbor.active_profile_id', 'default', 'active profile', "
        "'2026-09-01', '2026-09-01')"
    )
    connection.execute(
        "INSERT INTO setting_metadata (key, value, description, created_at, updated_at) "
        "VALUES ('transfer.max_parallel', '4', 'operator setting', '2026-09-01', '2026-09-01')"
    )
    connection.execute(
        "INSERT INTO operations (id, type, status, actor_user_id, actor_username, comment, "
        "progress_current, progress_total, total_artifacts, successful_artifacts, "
        "failed_artifacts, skipped_artifacts, conflict_artifacts, bundle_filename, "
        "bundle_sha256, bundle_size_bytes, handoff_filename, handoff_sha256, "
        "handoff_size_bytes, harbor_profile_id, harbor_profile_name, "
        "harbor_profile_url, bundle_signing_key_fingerprint, import_receipt_json, "
        "created_at, updated_at) VALUES (1, 'EXPORT', 'COMPLETED', 1, 'admin', "
        "'v1.1.4 export', 2, 2, 2, 2, 0, 0, 0, 'D1.htp-bundle', '" + "a" * 64 + "', 12345, "
        "'D1.htp-handoff.json', '" + "c" * 64 + "', 678, 'default', 'Harbor SOURCE', "
        "'https://harbor.source.local', ?, '{\"receipt\":\"v1.1.4\"}', "
        "'2026-11-20 10:00:00', '2026-11-20 10:05:00')",
        (FINGERPRINT,),
    )
    connection.execute(
        "INSERT INTO operations (id, type, status, actor_user_id, actor_username, comment, "
        "progress_current, progress_total, total_artifacts, successful_artifacts, "
        "failed_artifacts, skipped_artifacts, conflict_artifacts, created_at, updated_at) "
        "VALUES (2, 'IMPORT', 'FAILED', 2, 'operator', 'v1.1.4 failed import', 0, 1, 1, "
        "0, 1, 0, 0, '2026-11-21 09:00:00', '2026-11-21 09:02:00')"
    )
    connection.execute(
        "INSERT INTO artifact_results (id, operation_id, artifact_type, repository, "
        "name, reference, source_digest, target_digest, status, size_bytes, "
        "started_at, finished_at) VALUES (1, 1, 'container-image', 'team/app', 'app', "
        "'1.0.0', 'sha256:" + "1" * 64 + "', 'sha256:" + "1" * 64 + "', 'VERIFIED', "
        "2048, '2026-11-20 10:00:10', '2026-11-20 10:01:00')"
    )
    connection.execute(
        "INSERT INTO artifact_results (id, operation_id, artifact_type, repository, "
        "name, reference, source_digest, status, started_at) "
        "VALUES (2, 2, 'helm-chart', 'team/charts', 'app', '1.0.0', "
        "'sha256:" + "2" * 64 + "', 'FAILED', '2026-11-21 09:00:10')"
    )
    connection.execute(
        "INSERT INTO audit_events (id, actor_user_id, actor_username, event_type, "
        "result, metadata_json, created_at, updated_at) VALUES (1, 1, 'admin', "
        "'harbor.settings.updated', 'success', '{\"changed\":[\"profiles\"]}', "
        "'2026-09-01 00:00:00', '2026-09-01 00:00:00')"
    )
    connection.commit()


def test_v114_database_upgrades_to_head_without_data_loss(tmp_path: Path) -> None:
    database = tmp_path / "v114.db"
    config = _alembic(database)
    command.upgrade(config, V114_REVISION)
    with sqlite3.connect(database) as connection:
        _seed_v114(connection)
        before = _snapshot(connection)

    command.upgrade(config, "head")

    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        version = connection.execute("SELECT version_num FROM alembic_version").fetchone()
        assert version == ("0014_per_artifact_state",)
        after = _snapshot(connection)
        assert after == before

        # 0013 keeps the legacy fingerprint and marks legacy operations only.
        legacy = connection.execute(
            "SELECT legacy_bundle_signing_key_fingerprint, legacy_signing_metadata, "
            "legacy_handoff_metadata FROM operations WHERE id = 1"
        ).fetchone()
        assert legacy == (FINGERPRINT, 1, 1)
        fresh = connection.execute(
            "SELECT legacy_bundle_signing_key_fingerprint, legacy_signing_metadata, "
            "legacy_handoff_metadata FROM operations WHERE id = 2"
        ).fetchone()
        assert fresh == (None, 0, 0)

        # 0014 backfills attempts for artifacts that already started.
        attempts = dict(
            connection.execute("SELECT id, attempts FROM artifact_results").fetchall()
        )
        assert attempts == {1: 1, 2: 1}

        # Profiles/settings are still valid JSON and keep their values.
        profiles = json.loads(
            connection.execute(
                "SELECT value FROM setting_metadata WHERE key = 'harbor.profiles.v1'"
            ).fetchone()[0]
        )
        assert [row["id"] for row in profiles] == ["0123456789abcdef0123456789abcdef"]
        assert profiles[0]["registry_type"] == "nexus"


def test_v114_profiles_readable_by_current_service(tmp_path: Path) -> None:
    """The migrated settings row still loads through the 2.0.1 profile service."""
    database = tmp_path / "v114-profiles.db"
    config = _alembic(database)
    command.upgrade(config, V114_REVISION)
    with sqlite3.connect(database) as connection:
        _seed_v114(connection)
    command.upgrade(config, "head")

    from app.config import Settings
    from app.db.session import create_db_engine, create_session_factory
    from app.services.harbor_profiles import HarborProfileService

    engine = create_db_engine(f"sqlite:///{database}")
    sessions = create_session_factory(engine)
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{database}",
        harbor_url="https://harbor.source.local",
    )
    with sessions() as session:
        service = HarborProfileService(session, settings)
        assert service.active_profile_id() == "default"
        profiles = {profile.id: profile for profile in service.list_profiles()}
        assert set(profiles) == {"default", "0123456789abcdef0123456789abcdef"}
        assert profiles["default"].name  # default profile is resolved from settings
        assert profiles["0123456789abcdef0123456789abcdef"].registry_type == "nexus"
