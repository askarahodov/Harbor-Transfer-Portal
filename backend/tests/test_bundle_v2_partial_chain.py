"""Reviewer regression: partial import chain for Bundle v2.

preview -> (destination plan) -> execute -> receipt must let the valid artifacts
of a bundle proceed while the corrupt one is reported invalid, both at preview
time and in the immutable receipt. The archive is structurally valid and the
original sidecar matches its bytes; only one payload was corrupted before the
sidecar was produced, so no integrity check may be weakened.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import tarfile
from datetime import UTC, datetime
from pathlib import Path

from app.config import PortalContour, Settings
from app.db.base import Base
from app.db.session import create_db_engine, create_session_factory
from app.domain.bundle import ArtifactStatus, BundleSource, OperationStatus
from app.domain.imports import ImportPreviewState
from app.services.bundle_package_service import (
    BundlePackageService,
    ContainerImagePackageInput,
    HelmChartPackageInput,
)
from app.services.helm_oci_service import (
    HelmPackageMetadata,
    HelmPushResult,
    HelmTargetInspection,
    HelmTargetState,
)
from app.services.import_orchestrator import ImportOrchestrationError, ImportOrchestrator
from app.services.operation_manager import OperationManager
from app.services.skopeo_service import (
    ImportResult,
    TargetInspection,
    TargetState,
)

IMAGE_DIGEST = "sha256:" + "a" * 64
CHART_DIGEST = "sha256:" + "b" * 64
DELIVERY_ID = "DELIVERY-20260911-PARTIAL"


class _FakeSkopeo:
    def __init__(self) -> None:
        self.import_calls = 0

    async def inspect_target(self, _image, *, expected_digest=None):  # type: ignore[no-untyped-def]
        return TargetInspection(TargetState.ABSENT, None)

    async def import_image(self, _payload, _target, *, expected_digest):  # type: ignore[no-untyped-def]
        self.import_calls += 1
        return ImportResult(
            expected_digest=expected_digest,
            target_digest=expected_digest,
            verified=True,
        )


class _FakeHelm:
    def __init__(self) -> None:
        self.push_calls = 0

    async def inspect_target(self, _chart, *, expected_digest=None):  # type: ignore[no-untyped-def]
        return HelmTargetInspection(HelmTargetState.ABSENT, None)

    async def push_chart(
        self,
        package: Path,
        target,
        *,
        source_digest=None,
        allow_existing=False,
    ):  # type: ignore[no-untyped-def]
        self.push_calls += 1
        return HelmPushResult(
            package=HelmPackageMetadata(
                path=package,
                name=target.name,
                version=target.version,
                sha256=hashlib.sha256(package.read_bytes()).hexdigest(),
            ),
            target_digest=source_digest or CHART_DIGEST,
            source_digest=source_digest,
            digest_matches_source=None,
        )


def _build_bundle(tmp_path: Path):  # type: ignore[no-untyped-def]
    data = tmp_path / "source" / "data"
    image = data / "export" / "image"
    (image / "blobs" / "sha256").mkdir(parents=True, exist_ok=True)
    (image / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}', encoding="utf-8")
    (image / "index.json").write_text('{"schemaVersion":2}', encoding="utf-8")
    (image / "blobs" / "sha256" / "abc").write_bytes(b"image-content")
    chart = data / "packages" / "sample-1.2.3.tgz"
    chart.parent.mkdir(parents=True, exist_ok=True)
    chart.write_bytes(b"synthetic-chart-package")
    settings = Settings(
        _env_file=None,
        portal_contour=PortalContour.SOURCE,
        bundle_payload_root=data,
        bundle_temp_root=data / "tmp" / "bundles",
        bundle_outgoing_root=data / "outgoing",
        bundle_extract_root=data / "verified",
        bundle_max_archive_bytes=20 * 1024 * 1024,
        bundle_max_extracted_bytes=20 * 1024 * 1024,
        bundle_max_member_count=1000,
        bundle_max_compression_ratio=1000,
    )
    return BundlePackageService(settings).build_unsigned_bundle(
        source=BundleSource(
            contour="SOURCE",
            harbor="harbor.source.local",
            portal_version="0.1.0",
        ),
        created_by="source-operator",
        delivery_id=DELIVERY_ID,
        created_at=datetime(2026, 9, 11, 9, 0, tzinfo=UTC),
        artifacts=(
            ContainerImagePackageInput(
                repository="project/app",
                reference="1.0.0",
                source_digest=IMAGE_DIGEST,
                source_path=image,
                payload_path="images/project-app",
            ),
            HelmChartPackageInput(
                repository="project/charts",
                name="sample",
                version="1.2.3",
                source_digest=CHART_DIGEST,
                source_path=chart,
                payload_path="charts/sample-1.2.3.tgz",
            ),
        ),
    )


def _damaged_package(tmp_path: Path, archive: Path) -> tuple[bytes, bytes]:
    damaged = tmp_path / "damaged.htp.tar.gz"
    entries: list[tuple[tarfile.TarInfo, bytes | None]] = []
    with tarfile.open(archive, "r:gz") as source:
        for member in source.getmembers():
            stream = source.extractfile(member) if member.isfile() else None
            payload = stream.read() if stream is not None else None
            if payload is not None and member.name.endswith(".tgz"):
                payload = b"tampered-chart-package"
                member.size = len(payload)
            entries.append((member, payload))
    with damaged.open("wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", filename="", mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w") as output:
                for member, payload in entries:
                    output.addfile(member, io.BytesIO(payload) if payload is not None else None)
    payload = damaged.read_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    sidecar = f"{digest}  {damaged.name}\n".encode()
    return payload, sidecar


def _target_environment(tmp_path: Path):  # type: ignore[no-untyped-def]
    data = tmp_path / "target" / "data"
    settings = Settings(
        _env_file=None,
        portal_contour=PortalContour.TARGET,
        harbor_url="https://harbor.target.local",
        database_url=f"sqlite:///{tmp_path / 'target.db'}",
        operation_workspace_root=data / "tmp" / "operations",
        operation_disk_reserve_bytes=0,
        skopeo_payload_root=data,
        helm_workspace_root=data / "packages",
        helm_temp_root=data / "tmp" / "helm",
        bundle_payload_root=data,
        bundle_temp_root=data / "tmp" / "bundles",
        bundle_outgoing_root=data / "outgoing",
        bundle_extract_root=data / "incoming" / "verified",
        import_discovery_root=data / "incoming",
        import_staging_root=data / "incoming" / "staged",
        import_receipt_root=data / "receipts" / "imports",
        import_max_upload_bytes=20 * 1024 * 1024,
        bundle_max_archive_bytes=20 * 1024 * 1024,
        bundle_max_extracted_bytes=20 * 1024 * 1024,
        bundle_max_member_count=1000,
        bundle_max_compression_ratio=1000,
    )
    engine = create_db_engine(settings.database_url)
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)
    manager = OperationManager(session_factory, settings)
    skopeo = _FakeSkopeo()
    helm = _FakeHelm()
    orchestrator = ImportOrchestrator(
        session_factory,
        settings,
        manager,
        skopeo_factory=lambda _session: skopeo,  # type: ignore[arg-type]
        helm_factory=lambda _session: helm,  # type: ignore[arg-type]
    )
    return settings, manager, skopeo, helm, orchestrator


async def _stream(payload: bytes):
    for offset in range(0, len(payload), 4096):
        yield payload[offset : offset + 4096]
        await asyncio.sleep(0)


def test_partial_import_marks_only_damaged_artifact_and_reports_receipt(
    tmp_path: Path,
) -> None:
    bundle = _build_bundle(tmp_path)
    payload, sidecar = _damaged_package(tmp_path, bundle.archive_path)
    settings, manager, skopeo, helm, orchestrator = _target_environment(tmp_path)

    async def scenario() -> int:
        await manager.startup()
        started = await orchestrator.accept_upload(
            _stream(payload),
            content_length=len(payload),
            actor_user_id=None,  # type: ignore[arg-type]
            actor_username="target-operator",
            sidecar_payload=sidecar,
        )
        await manager.wait(started.operation_id)
        return started.operation_id

    operation_id = asyncio.run(scenario())

    async def execute() -> None:
        try:
            await orchestrator.start_import(
                operation_id,
                actor_username="target-operator",
                overwrite_conflicts=False,
            )
        except ImportOrchestrationError as exc:
            raise AssertionError(
                f"partial bundle import was blocked before execution: {exc.code}"
            ) from exc
        await manager.wait(operation_id)
        await manager.shutdown()

    # Preview: the image stays importable, only the chart is invalid.
    preview = orchestrator.preview(operation_id)
    assert [item.valid for item in preview.artifact_integrity] == [True, False]
    assert preview.artifact_integrity[1].error_code == "bundle_payload_checksum_mismatch"
    # Before the fix the corrupt artifact was classified ERROR and the chain
    # stopped at start_import with `import_preview_unresolved`, blocking the
    # valid image. It is now reported as its own integrity failure state.
    assert [item.classification for item in preview.artifacts] == [
        ImportPreviewState.NEW,
        ImportPreviewState.INVALID,
    ]
    assert preview.manifest_verified is True
    assert skopeo.import_calls == 0
    assert helm.push_calls == 0

    asyncio.run(execute())

    operation = manager.get_operation(operation_id)
    assert operation is not None
    # The bundle is not silently "COMPLETED": the corrupt artifact is surfaced.
    assert operation.status is not OperationStatus.COMPLETED
    assert [item.status for item in operation.artifacts] == [
        ArtifactStatus.VERIFIED,
        ArtifactStatus.FAILED,
    ]
    assert operation.artifacts[1].error_code == "bundle_payload_checksum_mismatch"
    # Valid artifact was imported; corrupt one never reached the registry.
    assert skopeo.import_calls == 1
    assert helm.push_calls == 0

    receipt = orchestrator.receipt(operation_id)
    assert receipt.result == "FAILED"
    assert [item.status for item in receipt.artifacts] == [
        ArtifactStatus.VERIFIED,
        ArtifactStatus.FAILED,
    ]
    assert receipt.artifacts[0].target_digest == IMAGE_DIGEST
    assert receipt.artifacts[1].error_code == "bundle_payload_checksum_mismatch"
    assert receipt.artifacts[1].error_message
    receipt_file = settings.import_receipt_root / f"import-{operation_id}.json"
    assert receipt_file.is_file()
