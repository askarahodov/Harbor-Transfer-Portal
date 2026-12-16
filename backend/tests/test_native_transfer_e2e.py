"""Real image + real Helm chart transfer through the Portal API (Native acceptance).

This is the end-to-end proof that the Native Edition portable runtime can move
real registry content offline through the documented API:

    /api/exports/preview -> /api/exports (async) -> /api/exports/{id}/bundle
    -> download -> /api/imports/upload -> /api/imports/{id}/destination-plan
    -> /api/imports/{id}/execute -> /api/imports/{id}/receipt

One bundle carries a **container image** (Docker v2, pre-OCI Nexus) and a
**Helm chart** (classic Helm HTTP). The SOURCE and TARGET are separate Portal
instances with independent databases and keys, backed by a disposable local
Nexus. The driver asserts the operation completes and the receipt reports both
artifacts VERIFIED with matching SOURCE/TARGET digests.

It is opt-in: the CI job `native-transfer-e2e` in native-qualification.yml
starts the disposable Nexus and runs this module with the bundle's own embedded
CPython. It never touches a production registry.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import shutil
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from test_nexus_helm_http import chart_bytes
from test_nexus_legacy_e2e import make_settings, seeded_schema2_image
from test_nexus_target_e2e import TARGET_REGISTRY_URL, _app, _auth, _terminal

from app.config import PortalContour, Settings
from app.services.nexus_helm_http import NexusHelmHttpService
from app.services.nexus_service import NexusService

pytestmark = pytest.mark.skipif(
    os.environ.get("HTP_NEXUS_LEGACY_E2E") != "1",
    reason="Requires disposable Nexus (Docker v2 + classic Helm) from native-qualification",
)


def _source_settings(tmp_path: Path) -> Settings:
    data = tmp_path / "data"
    return Settings(
        _env_file=None,
        portal_contour=PortalContour.SOURCE,
        database_url=f"sqlite:///{tmp_path / 'native-transfer.db'}",
        jwt_secret="native-transfer-e2e-secret-1234567890",
        harbor_url="https://unreachable-harbor.invalid",
        operation_workspace_root=data / "tmp" / "operations",
        operation_disk_reserve_bytes=0,
        # Native Edition runs regctl; the Portal must not silently fall back to
        # Skopeo in this acceptance.
        registry_tool="regctl",
        regctl_binary=os.environ.get("HTP_REGCTL_BINARY", "regctl"),
        regctl_temp_root=data / "tmp" / "regctl",
        skopeo_payload_root=data,
        skopeo_temp_root=data / "tmp" / "skopeo",
        helm_binary=os.environ.get("HTP_HELM_BINARY", "helm"),
        helm_workspace_root=data / "packages",
        helm_temp_root=data / "tmp" / "helm",
        bundle_payload_root=data,
        bundle_temp_root=data / "tmp" / "bundles",
        bundle_outgoing_root=data / "outgoing",
        bundle_extract_root=data / "incoming" / "verified",
    )


def _helm_service(password: str) -> NexusHelmHttpService:
    service = NexusHelmHttpService.__new__(NexusHelmHttpService)
    service.base_url = os.environ["HTP_NEXUS_HELM_HTTPS_URL"]
    service.username = "admin"
    service.password = password
    service.verify = os.environ["HTP_NEXUS_TLS_CA_FILE"]
    import httpx

    service.timeout = httpx.Timeout(25)
    return service


def test_native_bundle_moves_image_and_helm_chart(tmp_path: Path) -> None:
    password = Path(os.environ["HTP_NEXUS_E2E_PASSWORD_FILE"]).read_text().strip()

    # The Native Edition transport is regctl; Skopeo is only used to *seed* the
    # disposable Nexus fixture and must not be involved in the transfer itself.
    assert shutil.which(os.environ.get("HTP_REGCTL_BINARY", "regctl")), "regctl is required"

    # --- Seed SOURCE with a real image and a real chart -------------------
    source = _source_settings(tmp_path / "source")
    image_digest = seeded_schema2_image(
        NexusService(MagicMock(), make_settings(tmp_path / "seed", password)),
        source.skopeo_payload_root / "seed",
        password,
    )
    chart = tmp_path / "htp-native-3.0.0.tgz"
    chart.write_bytes(chart_bytes("htp-native", "3.0.0"))
    chart_digest = "sha256:" + hashlib.sha256(chart.read_bytes()).hexdigest()
    assert asyncio.run(
        _helm_service(password).upload_chart("htp-helm-source", "htp-native", "3.0.0", chart)
    ) == chart_digest.removeprefix("sha256:")

    source_app, source_profile = _app(
        source, password, search_url=os.environ["HTP_NEXUS_HELM_HTTPS_URL"]
    )
    selection = {
        "harbor_profile_id": source_profile,
        "artifacts": [
            {
                "kind": "container-image", "project": None,
                "repository": "htp-e2e/source", "reference": "1.0.0",
                "digest": image_digest,
            },
            {
                "kind": "helm-chart", "project": "htp-helm-source",
                "repository": "htp-native", "reference": "3.0.0",
                "digest": chart_digest,
            },
        ],
    }
    expected = {"container-image": image_digest, "helm-chart": chart_digest}

    # --- Export from SOURCE and download the physical bundle --------------
    with TestClient(source_app) as client:
        headers = _auth(client)
        preview = client.post("/api/exports/preview", json=selection, headers=headers)
        assert preview.status_code == 200, preview.text
        observed = {row["kind"]: row["source_digest"] for row in preview.json()["artifacts"]}
        assert observed == expected

        started = client.post("/api/exports", json=selection, headers=headers)
        assert started.status_code == 202, started.text
        export_id = started.json()["operation_id"]
        assert _terminal(client, headers, export_id)["status"] == "COMPLETED"

        bundle = client.get(f"/api/exports/{export_id}/bundle", headers=headers)
        assert bundle.status_code == 200, bundle.text
        metadata = bundle.json()
        ticket = client.post(f"/api/exports/{export_id}/download-ticket", headers=headers)
        assert ticket.status_code == 200, ticket.text
        download = client.get(ticket.json()["download_url"])
        assert download.status_code == 200, download.text
        archive = download.content
        assert hashlib.sha256(archive).hexdigest() == metadata["sha256"]

    filename = metadata["archive_name"]
    sidecar = (source.bundle_outgoing_root / f"{filename}.sha256").read_bytes()

    # --- Import into an independent TARGET --------------------------------
    target_seed = _source_settings(tmp_path / "target")
    target = target_seed.model_copy(update={
        "portal_contour": PortalContour.TARGET,
        "import_staging_root": tmp_path / "target" / "data" / "incoming" / "staged",
        "import_discovery_root": tmp_path / "target" / "data" / "incoming" / "discovery",
        "import_receipt_root": tmp_path / "target" / "data" / "receipts",
    })
    target_app, target_profile = _app(
        target, password, url=TARGET_REGISTRY_URL,
        search_url=os.environ["HTP_NEXUS_HELM_HTTPS_URL"],
    )
    handoff = {
        "x-htp-bundle-filename": filename,
        "x-htp-sidecar-base64": base64.b64encode(sidecar).decode("ascii"),
    }
    with TestClient(target_app) as client:
        headers = _auth(client)
        uploaded = client.post(
            f"/api/imports/upload?profile_id={target_profile}",
            content=archive, headers={**headers, **handoff},
        )
        assert uploaded.status_code == 202, uploaded.text
        operation_id = uploaded.json()["operation_id"]
        assert _terminal(client, headers, operation_id, ready=True)["status"] == "READY"

        verified = client.get(f"/api/imports/{operation_id}/preview", headers=headers)
        assert verified.status_code == 200, verified.text
        assert verified.json()["checksum_verified"] is True
        assert len(verified.json()["artifacts"]) == 2

        mapping = {
            "harbor_profile_id": target_profile,
            "container_image_project": "htp-e2e-native",
            "helm_chart_project": "htp-helm-target",
        }
        plan = client.put(
            f"/api/imports/{operation_id}/destination-plan",
            headers=headers, json=mapping,
        )
        assert plan.status_code == 200, plan.text
        planned = plan.json()
        assert planned["valid"] is True, planned
        assert {row["artifact_type"] for row in planned["artifacts"]} == set(expected)

        run = client.post(
            f"/api/imports/{operation_id}/execute", headers=headers,
            json={"destination_plan_id": planned["plan_id"], "overwrite_conflicts": False},
        )
        assert run.status_code == 202, run.text
        assert _terminal(client, headers, operation_id)["status"] == "COMPLETED"

        receipt = client.get(f"/api/imports/{operation_id}/receipt", headers=headers)
        assert receipt.status_code == 200, receipt.text
        report = receipt.json()
        rows = {item["artifact_type"]: item for item in report["artifacts"]}
        assert set(rows) == set(expected)
        for kind, digest in expected.items():
            assert rows[kind]["expected_digest"] == digest
            assert rows[kind]["target_digest"] == digest
            assert rows[kind]["status"] == "VERIFIED"
        assert (target.import_receipt_root / f"import-{operation_id}.json").is_file()
