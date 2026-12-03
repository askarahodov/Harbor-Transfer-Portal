"""Opt-in real Nexus 3.69 OSS SOURCE -> unsigned Bundle v2 delivery -> TARGET API E2E.

Both Portal instances are isolated (separate DB/storage/runtime), with no Portal-to-Portal
calls. One disposable Docker hosted connector is used as two distinct test namespaces;
this does not prove corporate network isolation or TARGET RBAC.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from test_nexus_legacy_e2e import REGISTRY_URL, make_settings, seeded_schema2_image

from app.auth.security import hash_password
from app.config import PortalContour, Settings
from app.db.base import Base
from app.db.models import UserRole
from app.db.repositories import UserRepository
from app.main import create_app
from app.services.harbor_profiles import HarborProfileService
from app.services.nexus_service import ImageReference, NexusService, TargetState


def source_settings(tmp_path: Path):
    # Opt-in E2E fixture. Bundle v2 is unsigned: no signing key or trust dirs.
    data = tmp_path / "data"
    return Settings(
        _env_file=None,
        portal_contour=PortalContour.SOURCE,
        database_url=f"sqlite:///{tmp_path / 'nexus-target.db'}",
        jwt_secret="nexus-target-e2e-jwt-secret-1234567890",
        harbor_url="https://unreachable-harbor.invalid",
        operation_workspace_root=data / "tmp" / "operations",
        operation_disk_reserve_bytes=0,
        skopeo_payload_root=data,
        skopeo_temp_root=data / "tmp" / "skopeo",
        helm_workspace_root=data / "packages",
        helm_temp_root=data / "tmp" / "helm",
        bundle_payload_root=data,
        bundle_temp_root=data / "tmp" / "bundles",
        bundle_outgoing_root=data / "outgoing",
        bundle_extract_root=data / "incoming" / "verified",
    )

TARGET_REGISTRY_URL = "http://127.0.0.1:8083"

pytestmark = pytest.mark.skipif(
    os.environ.get("HTP_NEXUS_LEGACY_E2E") != "1",
    reason="Requires disposable Nexus 3.69 OSS and Skopeo",
)


def _app(
    settings: Settings, password: str, *, url: str = REGISTRY_URL,
    search_url: str | None = None,
):
    app = create_app(settings)
    Base.metadata.create_all(app.state.db_engine)
    with app.state.session_factory() as session:
        UserRepository(session).create(
            username="operator",
            password_hash=hash_password("operator-password-123"),
            role=UserRole.OPERATOR,
        )
        profiles = HarborProfileService(session, settings)
        profile = profiles.create(
            name="Nexus Docker v2",
            url=url,
            username="admin",
            verify_tls=False,
            enabled=True,
            registry_type="nexus",
            nexus_search_url=search_url,
        )
        profiles.rotate_credential(profile.id, password)
        session.commit()
        profile_id = profile.id
    return app, profile_id


def _auth(client: TestClient) -> dict[str, str]:
    response = client.post(
        "/api/auth/login",
        json={"username": "operator", "password": "operator-password-123"},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _terminal(
    client: TestClient, headers: dict[str, str], operation_id: int, *, ready: bool = False
) -> dict:
    deadline = time.monotonic() + 120
    while True:
        response = client.get(f"/api/operations/{operation_id}", headers=headers)
        assert response.status_code == 200, response.text
        body = response.json()
        terminal = ({"READY"} if ready else {"COMPLETED"}) | {
            "REJECTED",
            "FAILED",
            "CANCELLED",
        }
        if body["status"] in terminal:
            return body
        assert time.monotonic() < deadline, body
        time.sleep(0.25)


def _seed_conflicting_target(layout: Path, password: str) -> None:
    """Publish a distinct test image to the same tag to exercise no-overwrite policy."""
    index_path = layout / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    manifest_item = index["manifests"][0]
    manifest_path = layout / "blobs" / "sha256" / manifest_item["digest"][7:]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    config_path = layout / "blobs" / "sha256" / manifest["config"]["digest"][7:]
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["created"] = "2026-11-03T00:00:00Z"

    def write_blob(document: dict) -> tuple[str, int]:
        raw = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        (layout / "blobs" / "sha256" / digest).write_bytes(raw)
        return "sha256:" + digest, len(raw)

    config_digest, config_size = write_blob(config)
    manifest["config"]["digest"] = config_digest
    manifest["config"]["size"] = config_size
    manifest_digest, manifest_size = write_blob(manifest)
    manifest_item["digest"] = manifest_digest
    manifest_item["size"] = manifest_size
    index_path.write_text(
        json.dumps(index, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )
    authfile = layout.parent / "conflict-auth.json"
    authfile.write_text(
        json.dumps({"auths": {
            "127.0.0.1:8083": {
                "auth": base64.b64encode(f"admin:{password}".encode()).decode("ascii")
            }
        }}),
        encoding="utf-8",
    )
    authfile.chmod(0o600)
    subprocess.run(
        [
            "skopeo", "copy", "--format", "v2s2",
            "--dest-authfile", str(authfile), "--dest-tls-verify=false",
            f"oci:{layout}",
            "docker://127.0.0.1:8083/htp-e2e-target/source:1.0.0",
        ],
        capture_output=True,
        check=True,
        timeout=120,
    )


def test_nexus_signed_source_to_target_api_import_and_idempotent_replay(tmp_path: Path) -> None:
    password = Path(os.environ["HTP_NEXUS_E2E_PASSWORD_FILE"]).read_text(
        encoding="utf-8"
    ).strip()
    source = source_settings(tmp_path / "source")
    seed = NexusService(MagicMock(), make_settings(tmp_path / "seed", password))
    digest = seeded_schema2_image(seed, source.skopeo_payload_root / "seed", password)
    source_app, source_profile = _app(source, password)

    selection = {
        "artifacts": [{
            "kind": "container-image",
            "project": None,
            "repository": "htp-e2e/source",
            "reference": "1.0.0",
            "digest": digest,
        }],
        "harbor_profile_id": source_profile,
    }
    with TestClient(source_app) as source_client:
        headers = _auth(source_client)
        preview = source_client.post("/api/exports/preview", json=selection, headers=headers)
        assert preview.status_code == 200, preview.text
        result = source_client.post("/api/exports", json=selection, headers=headers)
        assert result.status_code == 202, result.text
        operation_id = result.json()["operation_id"]
        exported = _terminal(source_client, headers, operation_id)
        assert exported["status"] == "COMPLETED", exported
        info = source_client.get(f"/api/exports/{operation_id}/bundle", headers=headers)
        assert info.status_code == 200, info.text
        metadata = info.json()
        ticket = source_client.post(
            f"/api/exports/{operation_id}/download-ticket", headers=headers,
        )
        assert ticket.status_code == 200, ticket.text
        bundle = source_client.get(ticket.json()["download_url"])
        assert bundle.status_code == 200, bundle.text
        archive = bundle.content
        assert hashlib.sha256(archive).hexdigest() == metadata["sha256"]

    filename = metadata["archive_name"]
    sidecar = (source.bundle_outgoing_root / f"{filename}.sha256").read_bytes()
    target_seed = source_settings(tmp_path / "target")
    target = target_seed.model_copy(update={
        "portal_contour": PortalContour.TARGET,
        "import_staging_root": tmp_path / "target" / "data" / "incoming" / "staged",
        "import_discovery_root": tmp_path / "target" / "data" / "incoming" / "discovery",
        "import_receipt_root": tmp_path / "target" / "data" / "receipts",
    })
    target_app, target_profile = _app(target, password, url=TARGET_REGISTRY_URL)
    target_registry = NexusService(
        MagicMock(), make_settings(tmp_path / "target-probe", password, url=TARGET_REGISTRY_URL)
    )
    browser_headers = {
        "x-htp-bundle-filename": filename,
        "x-htp-sidecar-base64": base64.b64encode(sidecar).decode("ascii"),
    }
    with TestClient(target_app) as target_client:
        headers = _auth(target_client)
        # Corrupt media must be rejected before persisting an import operation
        # or allowing any TARGET registry mutation. Bundle v2 is unsigned, so
        # the readiness .sha256 sidecar is the only companion metadata.
        rejected_payloads = (
            (archive[:-1] + bytes([archive[-1] ^ 1]), browser_headers),
            (archive, {
                **browser_headers,
                "x-htp-sidecar-base64": base64.b64encode(
                    b"0" * 64 + sidecar[64:]
                ).decode("ascii"),
            }),
        )
        for corrupted_archive, corrupted_headers in rejected_payloads:
            rejected = target_client.post(
                f"/api/imports/upload?profile_id={target_profile}",
                content=corrupted_archive,
                headers={**headers, **corrupted_headers},
            )
            # Corrupt archive/sidecar is rejected by the v2 verifier; the
            # operation is created but never reaches READY.
            assert rejected.status_code in {202, 400, 409, 422}, rejected.text
        before_import = target_client.get("/api/operations?type=IMPORT", headers=headers)
        assert before_import.status_code == 200, before_import.text
        assert before_import.json()["total"] == 0
        assert not list(target.import_staging_root.rglob("*.htp.tar.gz"))
        upload = target_client.post(
            f"/api/imports/upload?profile_id={target_profile}",
            content=archive,
            headers={**headers, **browser_headers},
        )
        assert upload.status_code == 202, upload.text
        operation_id = upload.json()["operation_id"]
        inspected = _terminal(target_client, headers, operation_id, ready=True)
        assert inspected["status"] == "READY", inspected
        verified = target_client.get(
            f"/api/imports/{operation_id}/preview", headers=headers,
        )
        assert verified.status_code == 200, verified.text
        body = verified.json()
        assert body["signature_verified"] is False
        assert body["checksum_verified"] is True
        assert body["artifacts"][0]["expected_digest"] == digest

        # Maps the original htp-e2e/source to a fresh, dedicated target namespace.
        plan = target_client.put(
            f"/api/imports/{operation_id}/destination-plan",
            headers=headers,
            json={
                "harbor_profile_id": target_profile,
                "container_image_project": "htp-e2e-target",
            },
        )
        assert plan.status_code == 200, plan.text
        planned = plan.json()
        assert planned["valid"] is True, planned
        assert planned["artifacts"][0]["target_repository"] == "htp-e2e-target/source"
        assert planned["artifacts"][0]["classification"] == "NEW"
        assert planned["artifacts"][0]["write_allowed"] is True
        assert planned["artifacts"][0]["write_permission_verified"] is False
        execute = target_client.post(
            f"/api/imports/{operation_id}/execute",
            headers=headers,
            json={
                "destination_plan_id": planned["plan_id"],
                "overwrite_conflicts": False,
                "skip_conflicts": False,
            },
        )
        assert execute.status_code == 202, execute.text
        imported = _terminal(target_client, headers, operation_id)
        assert imported["status"] == "COMPLETED", imported
        receipt = target_client.get(
            f"/api/imports/{operation_id}/receipt", headers=headers,
        )
        assert receipt.status_code == 200, receipt.text
        report = receipt.json()
        assert report["result"] == "COMPLETED"
        assert report["artifacts"][0]["target_repository"] == "htp-e2e-target/source"
        assert report["artifacts"][0]["expected_digest"] == digest
        assert report["artifacts"][0]["target_digest"] == digest
        assert report["artifacts"][0]["status"] == "VERIFIED"
        assert (target.import_receipt_root / f"import-{operation_id}.json").is_file()

        # A replay must be idempotent and avoid mutating a matching TARGET image.
        again = target_client.post(
            f"/api/imports/upload?profile_id={target_profile}",
            content=archive, headers={**headers, **browser_headers},
        )
        assert again.status_code == 202, again.text
        again_id = again.json()["operation_id"]
        assert _terminal(target_client, headers, again_id, ready=True)["status"] == "READY"
        replay = target_client.put(
            f"/api/imports/{again_id}/destination-plan",
            headers=headers,
            json={
                "harbor_profile_id": target_profile,
                "container_image_project": "htp-e2e-target",
            },
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["artifacts"][0]["classification"] == "SAME"
        repeat = target_client.post(
            f"/api/imports/{again_id}/execute",
            headers=headers,
            json={"destination_plan_id": replay.json()["plan_id"]},
        )
        assert repeat.status_code == 202, repeat.text
        assert _terminal(target_client, headers, again_id)["status"] == "COMPLETED"
        receipt2 = target_client.get(f"/api/imports/{again_id}/receipt", headers=headers)
        assert receipt2.status_code == 200
        assert receipt2.json()["artifacts"][0]["status"] == "SKIPPED"
        assert receipt2.json()["artifacts"][0]["target_digest"] == digest

        # A tag with different content must not be overwritten implicitly.
        conflict_layout = target.skopeo_payload_root / "conflict-layout"
        shutil.copytree(source.skopeo_payload_root / "seed", conflict_layout)
        _seed_conflicting_target(conflict_layout, password)
        competing = asyncio.run(
            target_registry.inspect_image(ImageReference("htp-e2e-target/source", "1.0.0"))
        ).digest
        assert competing != digest
        third = target_client.post(
            f"/api/imports/upload?profile_id={target_profile}",
            content=archive, headers={**headers, **browser_headers},
        )
        assert third.status_code == 202, third.text
        conflict_id = third.json()["operation_id"]
        assert _terminal(target_client, headers, conflict_id, ready=True)["status"] == "READY"
        conflicting_plan = target_client.put(
            f"/api/imports/{conflict_id}/destination-plan",
            headers=headers,
            json={
                "harbor_profile_id": target_profile,
                "container_image_project": "htp-e2e-target",
            },
        )
        assert conflicting_plan.status_code == 200, conflicting_plan.text
        assert conflicting_plan.json()["artifacts"][0]["classification"] == "CONFLICT"
        plan_id = conflicting_plan.json()["plan_id"]
        denied = target_client.post(
            f"/api/imports/{conflict_id}/execute",
            headers=headers,
            json={"destination_plan_id": plan_id},
        )
        assert denied.status_code == 409, denied.text
        assert denied.json()["error"]["code"] == "import_conflict_blocked"
        assert asyncio.run(
            target_registry.inspect_image(ImageReference("htp-e2e-target/source", "1.0.0"))
        ).digest == competing
        skip = target_client.post(
            f"/api/imports/{conflict_id}/execute",
            headers=headers,
            json={"destination_plan_id": plan_id, "skip_conflicts": True},
        )
        assert skip.status_code == 202, skip.text
        assert _terminal(target_client, headers, conflict_id)["status"] == "COMPLETED"
        skipped = target_client.get(
            f"/api/imports/{conflict_id}/receipt", headers=headers
        )
        assert skipped.status_code == 200, skipped.text
        assert skipped.json()["artifacts"][0]["status"] == "SKIPPED"
        assert skipped.json()["artifacts"][0]["error_code"] == "import_conflict_skipped"
        assert skipped.json()["artifacts"][0]["target_digest"] == competing

    checked = asyncio.run(
        target_registry.inspect_target(
            ImageReference("htp-e2e-target/source", "1.0.0"),
            expected_digest=digest,
        )
    )
    assert checked.state == TargetState.CONFLICTING_DIGEST
    assert checked.digest != digest
