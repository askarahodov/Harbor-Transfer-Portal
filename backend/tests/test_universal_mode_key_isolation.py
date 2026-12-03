from __future__ import annotations

import json
from pathlib import Path

from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import inspect

from alembic import command
from app.auth.security import hash_password
from app.config import PortalContour, Settings
from app.db.models import Operation, UserRole
from app.db.repositories import UserRepository
from app.domain.bundle import OperationStatus, OperationType
from app.main import create_app
from app.schemas.imports import ImportPreviewResponse

JWT_SECRET = "universal-mode-key-isolation-test-" + "x" * 32


def _app(tmp_path: Path):
    root = tmp_path / "universal"
    root.mkdir(parents=True, exist_ok=True)
    database_url = f"sqlite:///{root / 'portal.db'}"
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(config, "head")
    settings = Settings(
        _env_file=None,
        database_url=database_url,
        jwt_secret=JWT_SECRET,
        portal_contour=PortalContour.SOURCE,
        bundle_payload_root=root / "data",
        bundle_temp_root=root / "data" / "tmp" / "bundles",
        bundle_outgoing_root=root / "data" / "outgoing",
        bundle_extract_root=root / "data" / "verified",
        operation_workspace_root=root / "data" / "tmp" / "operations",
        import_discovery_root=root / "data" / "incoming",
        import_staging_root=root / "data" / "staged",
        import_receipt_root=root / "data" / "receipts",
    )
    app = create_app(settings)
    with app.state.session_factory() as session:
        repo = UserRepository(session)
        repo.create(
            username="admin",
            password_hash=hash_password("admin-test-passphrase"),
            role=UserRole.ADMIN,
        )
        session.commit()
    return app


def _login(client: TestClient) -> dict[str, str]:
    response = client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "admin-test-passphrase"},
    )
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_legacy_signing_columns_are_preserved_as_audit_metadata(tmp_path: Path) -> None:
    app = _app(tmp_path)

    with app.state.session_factory() as session:
        columns = {
            column["name"] for column in inspect(session.get_bind()).get_columns("operations")
        }
    # Live signing columns are gone from the model, but the historic values are
    # kept as explicit legacy/audit metadata columns (migration 0013).
    assert "bundle_signing_key_fingerprint" not in columns
    assert "legacy_bundle_signing_key_fingerprint" in columns
    assert "legacy_signing_metadata" in columns
    assert "legacy_handoff_metadata" in columns
    assert {"handoff_filename", "handoff_sha256", "handoff_size_bytes"} <= columns


def test_legacy_signed_import_preview_stays_readable_and_is_flagged(tmp_path: Path) -> None:
    app = _app(tmp_path)

    with app.state.session_factory() as client_session:
        operation = Operation(
            type=OperationType.IMPORT,
            status=OperationStatus.FAILED,
            actor_username="admin",
            source_delivery_id="DELIVERY-20260915-LEGACY1",
            bundle_sha256="a" * 64,
            bundle_size_bytes=10,
            legacy_bundle_signing_key_fingerprint="sha256:" + "c" * 64,
            legacy_signing_metadata=True,
            import_preview_json=json.dumps(
                {
                    "operation_id": 1,
                    "status": "READY",
                    "source_delivery_id": "DELIVERY-20260915-LEGACY1",
                    "bundle_sha256": "a" * 64,
                    "bundle_size_bytes": 10,
                    "signing_key_fingerprint": "sha256:" + "c" * 64,
                    "verified_at": "2026-09-15T08:00:00+00:00",
                    "checksum_verified": True,
                    "signature_verified": True,
                    "schema_verified": True,
                    "artifacts": [],
                }
            ),
        )
        client_session.add(operation)
        client_session.commit()
        operation_id = operation.id

    with app.state.session_factory() as session:
        preview = ImportPreviewResponse.model_validate_json(
            session.get(Operation, operation_id).import_preview_json
        )
    # A 1.x preview with a signer fingerprint must still parse after the signing
    # model was removed; the value survives only as legacy history.
    assert preview.signature_verified is True
    assert not hasattr(preview, "signing_key_fingerprint")


def test_operation_without_legacy_metadata_has_false_markers(tmp_path: Path) -> None:
    app = _app(tmp_path)

    with app.state.session_factory() as session:
        operation = Operation(
            type=OperationType.EXPORT,
            status=OperationStatus.COMPLETED,
            actor_username="admin",
        )
        session.add(operation)
        session.commit()
        session.refresh(operation)
        assert operation.legacy_signing_metadata is False
        assert operation.legacy_handoff_metadata is False
        assert operation.legacy_bundle_signing_key_fingerprint is None
