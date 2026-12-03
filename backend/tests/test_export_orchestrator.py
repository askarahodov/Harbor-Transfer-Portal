from __future__ import annotations

import asyncio
import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from app.config import PortalContour, Settings
from app.db.base import Base
from app.db.session import create_db_engine, create_session_factory
from app.domain.artifacts import ArtifactKind
from app.domain.bundle import ArtifactStatus, OperationStatus
from app.schemas.exports import ExportArtifactSelection
from app.services.bundle_package_service import BundlePackageError, BundlePackageService
from app.services.export_orchestrator import ExportOrchestrationError, ExportOrchestrator
from app.services.harbor_client import HarborArtifact
from app.services.harbor_profile_runtime import harbor_profile_boundary
from app.services.harbor_profiles import HarborProfileService
from app.services.harbor_settings import HarborSettingsError
from app.services.helm_oci_service import (
    HelmPackageMetadata,
    HelmPullResult,
    HelmServiceError,
)
from app.services.operation_manager import OperationContext, OperationManager, OperationTaskFailure
from app.services.skopeo_service import ExportResult

IMAGE_DIGEST = "sha256:" + "a" * 64
CHART_DIGEST = "sha256:" + "b" * 64
CHANGED_DIGEST = "sha256:" + "c" * 64


class FakeHarborClient:
    def __init__(self, artifacts: dict[tuple[str, str, str], HarborArtifact]) -> None:
        self.artifacts = artifacts
        self.calls: dict[tuple[str, str, str], int] = {}

    def get_artifact(self, project: str, repository: str, reference: str) -> HarborArtifact:
        key = (project, repository, reference)
        self.calls[key] = self.calls.get(key, 0) + 1
        return self.artifacts[key]

    def close(self) -> None:
        pass


class BlockingHarborClient(FakeHarborClient):
    def __init__(
        self,
        artifacts: dict[tuple[str, str, str], HarborArtifact],
        entered: Event,
        release: Event,
    ) -> None:
        super().__init__(artifacts)
        self.entered = entered
        self.release = release

    def get_artifact(self, project: str, repository: str, reference: str) -> HarborArtifact:
        self.entered.set()
        if not self.release.wait(timeout=2):
            raise RuntimeError("test did not release Harbor preview")
        return super().get_artifact(project, repository, reference)


class FakeSkopeoService:
    def __init__(self, digest: str = IMAGE_DIGEST) -> None:
        self.digest = digest

    async def export_image(self, _image, destination: Path) -> ExportResult:  # type: ignore[no-untyped-def]
        blobs = destination / "blobs" / "sha256"
        blobs.mkdir(parents=True)
        (destination / "oci-layout").write_text(
            '{"imageLayoutVersion":"1.0.0"}',
            encoding="utf-8",
        )
        (destination / "index.json").write_text('{"schemaVersion":2}', encoding="utf-8")
        (blobs / "blob").write_bytes(b"image-payload")
        return ExportResult(
            source_digest=self.digest,
            payload_digest=self.digest,
            payload_path=destination,
        )


class FakeHelmService:
    def __init__(self, digest: str = CHART_DIGEST, *, fail: bool = False) -> None:
        self.digest = digest
        self.fail = fail

    async def pull_chart(self, chart, destination: Path) -> HelmPullResult:  # type: ignore[no-untyped-def]
        if self.fail:
            raise HelmServiceError("helm_command_failed", "Helm export failed safely")
        destination.mkdir(parents=True)
        package = destination / f"{chart.name}-{chart.version}.tgz"
        package.write_bytes(b"chart-package")
        return HelmPullResult(
            source_digest=self.digest,
            package=HelmPackageMetadata(
                path=package,
                name=chart.name,
                version=chart.version,
                sha256=hashlib.sha256(package.read_bytes()).hexdigest(),
            ),
        )


class PublishThenFailPackageService:
    def __init__(self, delegate: BundlePackageService) -> None:
        self.delegate = delegate

    def allocate_delivery_id(self) -> str:
        return self.delegate.allocate_delivery_id()

    def build_bundle_unsigned_v2(self, **kwargs):  # type: ignore[no-untyped-def]
        self.delegate.build_bundle_unsigned_v2(**kwargs)
        raise BundlePackageError(
            "bundle_post_publish_failure",
            "Synthetic failure after publication",
        )


def _environment(tmp_path: Path):  # type: ignore[no-untyped-def]
    data = tmp_path / "data"
    database_url = f"sqlite:///{tmp_path / 'export.db'}"
    engine = create_db_engine(database_url)
    Base.metadata.create_all(engine)
    settings = Settings(
        _env_file=None,
        portal_contour=PortalContour.SOURCE,
        harbor_url="https://harbor.source.local",
        database_url=database_url,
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
    session_factory = create_session_factory(engine)
    manager = OperationManager(session_factory, settings)
    harbor = FakeHarborClient(
        {
            ("team", "app", "1.0.0"): HarborArtifact(
                digest=IMAGE_DIGEST,
                type="IMAGE",
                size=101,
            ),
            ("team", "charts/sample", "1.2.3"): HarborArtifact(
                digest=CHART_DIGEST,
                type="CHART",
                size=202,
            ),
        }
    )
    package_service = BundlePackageService(settings)
    orchestrator = ExportOrchestrator(
        session_factory,
        settings,
        manager,
        harbor_client_factory=lambda: harbor,
        skopeo_factory=lambda _session: FakeSkopeoService(),
        helm_factory=lambda _session: FakeHelmService(),
        package_factory=lambda: package_service,
    )
    return settings, manager, harbor, package_service, orchestrator


def _selections() -> tuple[ExportArtifactSelection, ExportArtifactSelection]:
    return (
        ExportArtifactSelection(
            kind=ArtifactKind.CONTAINER_IMAGE,
            project="team",
            repository="app",
            reference="1.0.0",
            digest=IMAGE_DIGEST,
        ),
        ExportArtifactSelection(
            kind=ArtifactKind.HELM_CHART,
            project="team",
            repository="charts/sample",
            reference="1.2.3",
            digest=CHART_DIGEST,
        ),
    )


def _outgoing_is_empty(settings: Settings) -> bool:
    root = settings.bundle_outgoing_root
    return not root.exists() or not any(root.iterdir())


def test_export_preview_and_operation_creation_share_profile_boundary(tmp_path: Path) -> None:
    settings, manager, harbor, package_service, _orchestrator = _environment(tmp_path)
    preview_entered = Event()
    release_preview = Event()
    boundary_acquired = Event()
    blocking_harbor = BlockingHarborClient(
        harbor.artifacts,
        preview_entered,
        release_preview,
    )
    orchestrator = ExportOrchestrator(
        manager.session_factory,
        settings,
        manager,
        harbor_client_factory=lambda: blocking_harbor,
        skopeo_factory=lambda _session: FakeSkopeoService(),
        helm_factory=lambda _session: FakeHelmService(),
        package_factory=lambda: package_service,
    )

    def acquire_profile_boundary() -> None:
        with harbor_profile_boundary():
            boundary_acquired.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        prepared = pool.submit(
            orchestrator._prepare_export_operation,
            (_selections()[0],),
            None,  # type: ignore[arg-type]
            "operator",
            None,
            None,
        )
        assert preview_entered.wait(timeout=1)
        competing_switch = pool.submit(acquire_profile_boundary)
        assert not boundary_acquired.wait(timeout=0.1)

        release_preview.set()
        resolved, operation_id, _delivery_id, artifact_ids = prepared.result(timeout=2)
        assert boundary_acquired.wait(timeout=1)
        competing_switch.result(timeout=2)

    assert len(resolved) == 1
    assert len(artifact_ids) == 1
    operation = manager.get_operation(operation_id)
    assert operation is not None
    assert operation.status is OperationStatus.CREATED


def test_export_persists_explicit_harbor_profile_snapshot(tmp_path: Path) -> None:
    _settings, manager, _harbor, _package_service, orchestrator = _environment(tmp_path)
    with manager.session_factory() as session:
        profile = HarborProfileService(session, orchestrator.settings).create(
            name="Harbor B",
            url="https://harbor-b.local",
            username="svc-b",
            verify_tls=True,
            enabled=True,
        )
        session.commit()
        profile_id = profile.id

    async def scenario() -> int:
        await manager.startup()
        started = await orchestrator.start_export(
            (_selections()[0],),
            actor_user_id=None,  # type: ignore[arg-type]
            actor_username="operator",
            comment=None,
            harbor_profile_id=profile_id,
        )
        await manager.wait(started.operation_id)
        await manager.shutdown()
        return started.operation_id

    operation = manager.get_operation(asyncio.run(scenario()))
    assert operation is not None
    assert operation.harbor_profile_id == profile_id
    assert operation.harbor_profile_name == "Harbor B"
    assert operation.harbor_profile_url == "https://harbor-b.local"


def test_mixed_export_creates_one_signed_verified_bundle(tmp_path: Path) -> None:
    settings, manager, harbor, package_service, orchestrator = _environment(tmp_path)

    async def scenario() -> int:
        await manager.startup()
        started = await orchestrator.start_export(
            _selections(),
            actor_user_id=None,  # type: ignore[arg-type]
            actor_username="operator",
            comment="release 1",
        )
        await manager.wait(started.operation_id)
        await manager.shutdown()
        return started.operation_id

    operation_id = asyncio.run(scenario())
    operation = manager.get_operation(operation_id)
    assert operation is not None
    assert operation.status is OperationStatus.COMPLETED
    assert operation.delivery_id is not None
    assert [artifact.status for artifact in operation.artifacts] == [
        ArtifactStatus.VERIFIED,
        ArtifactStatus.VERIFIED,
    ]
    assert operation.successful_artifacts == 2
    # Per-artifact state (#637): every artifact carries stable manifest id,
    # payload evidence and one recorded attempt.
    for artifact in operation.artifacts:
        assert artifact.status is ArtifactStatus.VERIFIED
        assert artifact.attempts == 1
        assert artifact.payload_path is not None
        assert artifact.payload_checksum is not None
        assert artifact.payload_size is not None
        assert artifact.payload_ready_at is not None
    assert harbor.calls == {
        ("team", "app", "1.0.0"): 1,
        ("team", "charts/sample", "1.2.3"): 1,
    }

    metadata = orchestrator.bundle_metadata(operation_id)
    assert metadata.archive_size == metadata.archive_path.stat().st_size
    # Bundle v2 is unsigned: no handoff/signature metadata is persisted and the
    # legacy signed-handoff endpoint was removed entirely.
    assert operation.handoff_filename is None
    assert operation.legacy_bundle_signing_key_fingerprint is None
    assert not hasattr(orchestrator, "handoff_metadata")
    assert metadata.archive_path.parent == settings.bundle_outgoing_root.resolve()
    sidecar = metadata.archive_path.with_name(metadata.archive_path.name + ".sha256")
    verified = package_service.verify_bundle(metadata.archive_path, sidecar_path=sidecar)
    assert verified.is_bundle_v2
    assert verified.manifest.delivery_id == operation.delivery_id
    assert not hasattr(verified, "signing_key_fingerprint")
    assert len(verified.manifest.artifacts) == 2


def test_source_digest_change_after_start_validation_fails_without_second_harbor_lookup(
    tmp_path: Path,
) -> None:
    settings, manager, harbor, package_service, _orchestrator = _environment(tmp_path)
    orchestrator = ExportOrchestrator(
        manager.session_factory,
        settings,
        manager,
        harbor_client_factory=lambda: harbor,
        skopeo_factory=lambda _session: FakeSkopeoService(digest=CHANGED_DIGEST),
        helm_factory=lambda _session: FakeHelmService(),
        package_factory=lambda: package_service,
    )

    async def scenario() -> int:
        await manager.startup()
        started = await orchestrator.start_export(
            (_selections()[0],),
            actor_user_id=None,  # type: ignore[arg-type]
            actor_username="operator",
            comment=None,
        )
        await manager.wait(started.operation_id)
        await manager.shutdown()
        return started.operation_id

    operation_id = asyncio.run(scenario())
    operation = manager.get_operation(operation_id)
    assert operation is not None
    # Single-artifact selection with no publishable payload still fails the
    # operation, but with the explicit all-failed reason (no partial bundle).
    assert operation.status is OperationStatus.FAILED
    assert operation.error_code == "export_all_artifacts_failed"
    assert operation.artifacts[0].status is ArtifactStatus.FAILED
    assert harbor.calls[("team", "app", "1.0.0")] == 1
    assert _outgoing_is_empty(settings)


def test_one_artifact_failure_is_contained_as_partial_success(tmp_path: Path) -> None:
    settings, manager, harbor, package_service, _orchestrator = _environment(tmp_path)
    orchestrator = ExportOrchestrator(
        manager.session_factory,
        settings,
        manager,
        harbor_client_factory=lambda: harbor,
        skopeo_factory=lambda _session: FakeSkopeoService(),
        helm_factory=lambda _session: FakeHelmService(fail=True),
        package_factory=lambda: package_service,
    )

    async def scenario() -> int:
        await manager.startup()
        started = await orchestrator.start_export(
            _selections(),
            actor_user_id=None,  # type: ignore[arg-type]
            actor_username="operator",
            comment=None,
        )
        await manager.wait(started.operation_id)
        await manager.shutdown()
        return started.operation_id

    operation_id = asyncio.run(scenario())
    operation = manager.get_operation(operation_id)
    assert operation is not None
    # #637: one failing artifact no longer aborts the whole operation. The
    # successful image is published, the operation ends as partial failure and
    # the bundle contains only successfully published payloads.
    assert operation.status is OperationStatus.FAILED
    assert operation.error_code == "export_partial_failure"
    statuses = {artifact.repository: artifact for artifact in operation.artifacts}
    assert statuses["team/app"].status is ArtifactStatus.VERIFIED
    assert statuses["team/charts/sample"].status is ArtifactStatus.FAILED
    assert statuses["team/charts/sample"].error_code == "helm_command_failed"
    # A bundle with the surviving payload is published for reuse/retry.
    assert operation.bundle_filename is not None
    assert not _outgoing_is_empty(settings)


def test_failure_after_publication_removes_archive_and_readiness_sidecar(tmp_path: Path) -> None:
    settings, manager, harbor, package_service, _orchestrator = _environment(tmp_path)
    orchestrator = ExportOrchestrator(
        manager.session_factory,
        settings,
        manager,
        harbor_client_factory=lambda: harbor,
        skopeo_factory=lambda _session: FakeSkopeoService(),
        helm_factory=lambda _session: FakeHelmService(),
        package_factory=lambda: PublishThenFailPackageService(package_service),
    )

    async def scenario() -> int:
        await manager.startup()
        started = await orchestrator.start_export(
            (_selections()[0],),
            actor_user_id=None,  # type: ignore[arg-type]
            actor_username="operator",
            comment=None,
        )
        await manager.wait(started.operation_id)
        await manager.shutdown()
        return started.operation_id

    operation_id = asyncio.run(scenario())
    operation = manager.get_operation(operation_id)
    assert operation is not None
    assert operation.status is OperationStatus.FAILED
    assert operation.error_code == "bundle_post_publish_failure"
    assert _outgoing_is_empty(settings)


def test_profile_resolution_failure_during_export_keeps_actionable_error(
    tmp_path: Path,
) -> None:
    """A registry-profile error must not become operation_worker_failed."""

    class BrokenProfileSkopeoService(FakeSkopeoService):
        async def export_image(
            self, _image, destination: Path  # type: ignore[no-untyped-def]
        ) -> ExportResult:
            raise HarborSettingsError(
                "harbor_profile_disabled", "Профиль Harbor недоступен для export"
            )

    settings, manager, harbor, package_service, _ = _environment(tmp_path)
    orchestrator = ExportOrchestrator(
        manager.session_factory,
        settings,
        manager,
        harbor_client_factory=lambda: harbor,
        skopeo_factory=lambda _session: BrokenProfileSkopeoService(),
        helm_factory=lambda _session: FakeHelmService(),
        package_factory=lambda: package_service,
    )

    async def scenario() -> int:
        await manager.startup()
        started = await orchestrator.start_export(
            _selections(),
            actor_user_id=None,  # type: ignore[arg-type]
            actor_username="operator",
            comment=None,
        )
        await manager.wait(started.operation_id)
        await manager.shutdown()
        return started.operation_id

    operation = manager.get_operation(asyncio.run(scenario()))
    assert operation is not None
    assert operation.status is OperationStatus.FAILED
    assert operation.error_code == "export_partial_failure"
    assert operation.artifacts[0].status is ArtifactStatus.FAILED
    assert operation.artifacts[0].error_code == "harbor_profile_disabled"
    assert operation.artifacts[0].error_message == "Профиль Harbor недоступен для export"
    assert operation.artifacts[1].status is ArtifactStatus.VERIFIED
    assert operation.bundle_filename is not None


def test_preflight_profile_failure_aborts_all_artifacts_without_partial_bundle(
    tmp_path: Path,
) -> None:
    settings, manager, _harbor, _package_service, orchestrator = _environment(tmp_path)

    def invalid_binding(_operation_id: int, _profile_id: str):  # type: ignore[no-untyped-def]
        raise ExportOrchestrationError(
            "harbor_profile_changed", "Выбранный профиль изменился после создания export"
        )

    orchestrator._assert_operation_profile = invalid_binding  # type: ignore[method-assign]

    async def scenario() -> int:
        await manager.startup()
        started = await orchestrator.start_export(
            _selections(),
            actor_user_id=None,  # type: ignore[arg-type]
            actor_username="operator",
            comment=None,
        )
        await manager.wait(started.operation_id)
        await manager.shutdown()
        return started.operation_id

    operation = manager.get_operation(asyncio.run(scenario()))
    assert operation is not None
    assert operation.status is OperationStatus.FAILED
    assert operation.error_code == "harbor_profile_changed"
    assert [artifact.error_code for artifact in operation.artifacts] == [
        "export_aborted",
        "export_aborted",
    ]
    assert all(artifact.status is ArtifactStatus.FAILED for artifact in operation.artifacts)
    assert _outgoing_is_empty(settings)


def test_packaging_failure_aborts_previously_materialized_artifacts(
    tmp_path: Path,
) -> None:
    settings, manager, _harbor, package_service, _ = _environment(tmp_path)
    orchestrator = ExportOrchestrator(
        manager.session_factory,
        settings,
        manager,
        harbor_client_factory=lambda: _harbor,
        skopeo_factory=lambda _session: FakeSkopeoService(),
        helm_factory=lambda _session: FakeHelmService(),
        package_factory=lambda: PublishThenFailPackageService(package_service),
    )

    async def scenario() -> int:
        await manager.startup()
        started = await orchestrator.start_export(
            _selections(),
            actor_user_id=None,  # type: ignore[arg-type]
            actor_username="operator",
            comment=None,
        )
        await manager.wait(started.operation_id)
        await manager.shutdown()
        return started.operation_id

    operation = manager.get_operation(asyncio.run(scenario()))
    assert operation is not None
    assert operation.status is OperationStatus.FAILED
    assert operation.error_code == "bundle_post_publish_failure"
    # #637: materialized payloads are preserved in operation-scoped staging for
    # per-artifact retry; rows stay READY, never falsely marked verified.
    assert all(
        artifact.status is ArtifactStatus.READY for artifact in operation.artifacts
    )
    assert operation.bundle_filename is None
    assert operation.handoff_filename is None
    assert _outgoing_is_empty(settings)


def test_unexpected_export_error_does_not_expose_secret_and_aborts_artifacts(
    tmp_path: Path,
) -> None:
    class CrashingSkopeo(FakeSkopeoService):
        async def export_image(
            self, _image, destination: Path  # type: ignore[no-untyped-def]
        ) -> ExportResult:
            raise RuntimeError("private-token=must-not-leak")

    settings, manager, harbor, package_service, _ = _environment(tmp_path)
    orchestrator = ExportOrchestrator(
        manager.session_factory,
        settings,
        manager,
        harbor_client_factory=lambda: harbor,
        skopeo_factory=lambda _session: CrashingSkopeo(),
        helm_factory=lambda _session: FakeHelmService(),
        package_factory=lambda: package_service,
    )

    async def scenario() -> int:
        await manager.startup()
        started = await orchestrator.start_export(
            _selections(),
            actor_user_id=None,  # type: ignore[arg-type]
            actor_username="operator",
            comment=None,
        )
        await manager.wait(started.operation_id)
        await manager.shutdown()
        return started.operation_id

    operation = manager.get_operation(asyncio.run(scenario()))
    assert operation is not None
    assert operation.status is OperationStatus.FAILED
    assert operation.error_code == "export_partial_failure"
    assert "private-token" not in (operation.error_message or "")
    assert operation.artifacts[0].status is ArtifactStatus.FAILED
    assert operation.artifacts[0].error_code == "export_artifact_internal_error"
    assert operation.artifacts[0].error_message == (
        "Внутренняя ошибка обработки артефакта при экспорте"
    )
    assert operation.artifacts[1].status is ArtifactStatus.VERIFIED
    assert "private-token" not in " ".join(
        artifact.error_message or "" for artifact in operation.artifacts
    )
    assert operation.bundle_filename is not None


def test_manager_disk_preflight_failure_aborts_pending_export_artifacts(
    tmp_path: Path,
) -> None:
    settings, manager, _harbor, _package_service, orchestrator = _environment(tmp_path)
    original_require_disk = manager.require_disk
    checks = 0

    def fail_worker_preflight(required_bytes: int = 0) -> None:
        nonlocal checks
        checks += 1
        if checks == 2:
            raise OperationTaskFailure(
                "operation_insufficient_disk",
                "Недостаточно свободного места для запуска операции",
            )
        original_require_disk(required_bytes)

    manager.require_disk = fail_worker_preflight  # type: ignore[method-assign]

    async def scenario() -> int:
        await manager.startup()
        started = await orchestrator.start_export(
            _selections(),
            actor_user_id=None,  # type: ignore[arg-type]
            actor_username="operator",
            comment=None,
        )
        await manager.wait(started.operation_id)
        await manager.shutdown()
        return started.operation_id

    operation = manager.get_operation(asyncio.run(scenario()))
    assert operation is not None
    assert checks == 2
    assert operation.status is OperationStatus.FAILED
    assert operation.error_code == "operation_insufficient_disk"
    assert all(artifact.status is ArtifactStatus.FAILED for artifact in operation.artifacts)
    assert [artifact.error_code for artifact in operation.artifacts] == [
        "export_aborted",
        "export_aborted",
    ]
    assert _outgoing_is_empty(settings)

@pytest.mark.parametrize("failing_cleanup", ["helm", "operation"])
def test_completed_export_keeps_signed_delivery_when_workspace_cleanup_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failing_cleanup: str,
) -> None:
    settings, manager, _harbor, _package_service, orchestrator = _environment(tmp_path)

    def fail_cleanup(*_args: object) -> None:
        raise OSError("simulated post-completion cleanup failure")

    if failing_cleanup == "helm":
        monkeypatch.setattr(orchestrator, "_cleanup_helm_root", fail_cleanup)
    else:
        monkeypatch.setattr(OperationContext, "cleanup_workspace", fail_cleanup)

    async def scenario() -> int:
        await manager.startup()
        started = await orchestrator.start_export(
            _selections(),
            actor_user_id=None,  # type: ignore[arg-type]
            actor_username="operator",
            comment=None,
        )
        await manager.wait(started.operation_id)
        await manager.shutdown()
        return started.operation_id

    operation = manager.get_operation(asyncio.run(scenario()))
    assert operation is not None
    assert operation.status is OperationStatus.COMPLETED
    assert all(artifact.status is ArtifactStatus.VERIFIED for artifact in operation.artifacts)
    assert operation.bundle_filename is not None
    assert operation.handoff_filename is None
    assert (settings.bundle_outgoing_root / operation.bundle_filename).is_file()
    assert (settings.bundle_outgoing_root / (operation.bundle_filename + ".sha256")).is_file()
