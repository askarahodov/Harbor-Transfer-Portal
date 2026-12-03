from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import pytest

from app.config import PortalContour, Settings
from app.db.base import Base
from app.db.models import ArtifactResult, Operation
from app.db.session import create_db_engine, create_session_factory
from app.domain.artifacts import ArtifactKind
from app.domain.bundle import ArtifactStatus, OperationStatus
from app.schemas.exports import ExportArtifactSelection
from app.services.bundle_package_service import BundlePackageService
from app.services.export_orchestrator import ExportOrchestrator
from app.services.harbor_client import HarborArtifact
from app.services.helm_oci_service import HelmPackageMetadata, HelmPullResult, HelmServiceError
from app.services.operation_manager import (
    OperationContext,
    OperationManager,
    successful_artifact_counts,
)
from app.services.skopeo_service import ExportResult

IMAGE_DIGEST = "sha256:" + "a" * 64
CHART_DIGEST = "sha256:" + "b" * 64


class FakeHarborClient:
    def __init__(self) -> None:
        self.artifacts = {
            ("team", "app", "1.0.0"): HarborArtifact(
                digest=IMAGE_DIGEST, type="IMAGE", size=101
            ),
            ("team", "charts/sample", "1.2.3"): HarborArtifact(
                digest=CHART_DIGEST, type="CHART", size=202
            ),
        }

    def get_artifact(self, project: str, repository: str, reference: str) -> HarborArtifact:
        return self.artifacts[(project, repository, reference)]

    def close(self) -> None:
        pass


class FakeSkopeo:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls = 0

    async def export_image(self, _image, destination: Path) -> ExportResult:  # type: ignore[no-untyped-def]
        self.calls += 1
        if self.fail:
            raise RuntimeError("skopeo exploded")
        blobs = destination / "blobs" / "sha256"
        blobs.mkdir(parents=True)
        (destination / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')
        (destination / "index.json").write_text('{"schemaVersion":2}')
        (blobs / "blob").write_bytes(b"image-payload")
        return ExportResult(
            source_digest=IMAGE_DIGEST,
            payload_digest=IMAGE_DIGEST,
            payload_path=destination,
        )


class FakeHelm:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail

    async def pull_chart(self, chart, destination: Path) -> HelmPullResult:  # type: ignore[no-untyped-def]
        if self.fail:
            raise HelmServiceError("helm_command_failed", "Helm export failed safely")
        destination.mkdir(parents=True)
        package = destination / f"{chart.name}-{chart.version}.tgz"
        package.write_bytes(b"chart-package")
        return HelmPullResult(
            source_digest=CHART_DIGEST,
            package=HelmPackageMetadata(
                path=package,
                name=chart.name,
                version=chart.version,
                sha256=hashlib.sha256(package.read_bytes()).hexdigest(),
            ),
        )


def _settings(tmp_path: Path, database_url: str) -> Settings:
    data = tmp_path / "data"
    return Settings(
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


def _environment(tmp_path: Path, *, skopeo_fail: bool = False, helm_fail: bool = False):  # type: ignore[no-untyped-def]
    database_url = f"sqlite:///{tmp_path / 'per-artifact.db'}"
    engine = create_db_engine(database_url)
    Base.metadata.create_all(engine)
    settings = _settings(tmp_path, database_url)
    session_factory = create_session_factory(engine)
    manager = OperationManager(session_factory, settings)
    package_service = BundlePackageService(settings)
    orchestrator = ExportOrchestrator(
        session_factory,
        settings,
        manager,
        harbor_client_factory=lambda: FakeHarborClient(),
        skopeo_factory=lambda _s: FakeSkopeo(fail=skopeo_fail),
        helm_factory=lambda _s: FakeHelm(fail=helm_fail),
        package_factory=lambda: package_service,
    )
    return settings, manager, orchestrator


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


def _run(manager: OperationManager, coro) -> int:  # type: ignore[no-untyped-def]
    async def scenario() -> int:
        await manager.startup()
        operation_id = await coro
        await manager.wait(operation_id)
        await manager.shutdown()
        return operation_id

    return asyncio.run(scenario())


def test_partial_success_keeps_ready_payload_for_failed_sibling(tmp_path: Path) -> None:
    settings, manager, orchestrator = _environment(tmp_path, helm_fail=True)

    operation_id = _run(
        manager,
        _start(orchestrator),
    )
    operation = manager.get_operation(operation_id)
    assert operation is not None
    assert operation.status is OperationStatus.FAILED
    assert operation.error_code == "export_partial_failure"
    by_repo = {artifact.repository: artifact for artifact in operation.artifacts}
    image = by_repo["team/app"]
    chart = by_repo["team/charts/sample"]
    assert image.status is ArtifactStatus.VERIFIED
    assert chart.status is ArtifactStatus.FAILED
    assert chart.error_code == "helm_command_failed"
    # The successful payload stays in operation-scoped staging for retry.
    payload = (
        settings.operation_workspace_root / f"operation-{operation_id}" / (
            image.payload_path or ""
        )
    )
    assert payload.is_dir()
    assert image.payload_checksum is not None
    counts = _counts(manager, operation_id)
    assert counts["verified"] == 1
    assert counts["failed"] == 1


async def _start(orchestrator: ExportOrchestrator) -> int:
    started = await orchestrator.start_export(
        _selections(),
        actor_user_id=None,  # type: ignore[arg-type]
        actor_username="operator",
        comment=None,
    )
    return started.operation_id


def _counts(manager: OperationManager, operation_id: int) -> dict[str, int]:
    with manager.session_factory() as session:
        return successful_artifact_counts(session, operation_id)


def test_attempts_increment_and_error_is_cleared_on_retry_transition(tmp_path: Path) -> None:
    settings, manager, orchestrator = _environment(tmp_path, helm_fail=True)
    operation_id = _run(manager, _start(orchestrator))

    with manager.session_factory() as session:
        artifact = session.query(ArtifactResult).filter_by(operation_id=operation_id).first()
        assert artifact is not None
        assert artifact.attempts == 1
        artifact_id = artifact.id

    # A retry worker claim resets a terminal artifact to PENDING and clears the
    # last error without touching other artifacts.
    token = "t" * 48
    with manager.session_factory() as session:
        operation = session.get(Operation, operation_id)
        assert operation is not None
        operation.worker_token = token
        session.commit()
    context = OperationContext(manager, operation_id, token)
    context.reset_artifact_for_retry(artifact_id)
    context.set_artifact_status(artifact_id, ArtifactStatus.RUNNING)
    with manager.session_factory() as session:
        artifact = session.get(ArtifactResult, artifact_id)
        assert artifact is not None
        assert artifact.attempts == 2
        assert artifact.error_code is None
        assert artifact.error_message is None
        assert artifact.status is ArtifactStatus.RUNNING


def test_ready_requires_payload_evidence(tmp_path: Path) -> None:
    _settings_obj, manager, orchestrator = _environment(tmp_path)
    operation_id = _run(manager, _start(orchestrator))
    token = "u" * 48
    with manager.session_factory() as session:
        operation = session.get(Operation, operation_id)
        assert operation is not None
        operation.worker_token = token
        session.commit()
        artifact_id = operation.artifacts[0].id
    context = OperationContext(manager, operation_id, token)
    context.reset_artifact_for_retry(artifact_id)
    context.set_artifact_status(artifact_id, ArtifactStatus.RUNNING)
    with pytest.raises(Exception) as exc_info:
        context.set_artifact_status(artifact_id, ArtifactStatus.READY)
    assert "payload" in str(exc_info.value).lower() or (
        getattr(exc_info.value, "code", "") == "operation_artifact_payload_missing"
    )


def test_restart_recovery_preserves_ready_payload_and_drops_partials(tmp_path: Path) -> None:
    settings, manager, orchestrator = _environment(tmp_path, helm_fail=True)
    operation_id = _run(manager, _start(orchestrator))
    workspace = settings.operation_workspace_root / f"operation-{operation_id}"
    assert workspace.exists()

    # Simulate a crash mid-attempt: operation left RUNNING with a worker token,
    # one artifact READY, one RUNNING, and a leftover .part temp file.
    with manager.session_factory() as session:
        operation = session.get(Operation, operation_id)
        assert operation is not None
        operation.status = OperationStatus.RUNNING
        operation.worker_token = "w" * 48
        rows = sorted(operation.artifacts, key=lambda item: item.id)
        rows[0].status = ArtifactStatus.READY
        rows[1].status = ArtifactStatus.RUNNING
        session.commit()
        ready_id = rows[0].id
        ready_payload = rows[0].payload_path
    (workspace / "leftover.part").write_bytes(b"half-written")

    recovered = OperationManager(
        manager.session_factory, settings
    ).reconcile_interrupted_operations()
    assert recovered == 1

    with manager.session_factory() as session:
        operation = session.get(Operation, operation_id)
        assert operation is not None
        assert operation.status is OperationStatus.FAILED
        assert operation.error_code == "operation_interrupted_restart"
        ready = session.get(ArtifactResult, ready_id)
        assert ready is not None
        # READY evidence survives restart so a per-artifact retry can reuse it.
        assert ready.status is ArtifactStatus.READY
        assert ready.payload_path == ready_payload
    assert (
        settings.operation_workspace_root / f"operation-{operation_id}" / (ready_payload or "")
    ).exists()
    # The never-renamed temp file is removed and never treated as ready.
    assert not (workspace / "leftover.part").exists()


def test_disk_full_during_staging_does_not_publish_ready(tmp_path: Path) -> None:
    import errno

    settings, manager, orchestrator = _environment(tmp_path)

    class DiskFullSkopeo(FakeSkopeo):
        async def export_image(self, _image, destination: Path) -> ExportResult:  # type: ignore[no-untyped-def]
            # Simulate a full disk while the materializer writes the payload: the
            # directory is left half-written but never checksummed/published.
            destination.mkdir(parents=True, exist_ok=True)
            (destination / "partial").write_bytes(b"x")
            raise OSError(errno.ENOSPC, "no space left on device")

    orchestrator.artifact_materializer._registry_client_factory = None
    orchestrator.artifact_materializer._skopeo_factory = lambda _s: DiskFullSkopeo()

    operation_id = _run(manager, _start(orchestrator))
    operation = manager.get_operation(operation_id)
    assert operation is not None
    assert operation.status is OperationStatus.FAILED
    # The disk-full artifact never becomes READY; the healthy chart still does.
    by_repo = {artifact.repository: artifact for artifact in operation.artifacts}
    assert by_repo["team/app"].status is ArtifactStatus.FAILED
    assert by_repo["team/app"].payload_path is None
    assert by_repo["team/charts/sample"].status is ArtifactStatus.VERIFIED
    assert operation.bundle_filename is not None


def test_cancel_after_first_artifact_preserves_ready_payload(tmp_path: Path) -> None:
    settings, manager, orchestrator = _environment(tmp_path, helm_fail=True)

    async def scenario() -> tuple[int, list[ArtifactStatus]]:
        await manager.startup()
        started = await orchestrator.start_export(
            _selections(),
            actor_user_id=None,  # type: ignore[arg-type]
            actor_username="operator",
            comment=None,
        )
        await manager.wait(started.operation_id)
        operation = manager.get_operation(started.operation_id)
        assert operation is not None
        await manager.cancel(started.operation_id)
        await manager.shutdown()
        cancelled = manager.get_operation(started.operation_id)
        assert cancelled is not None
        return started.operation_id, [a.status for a in cancelled.artifacts]

    operation_id, statuses = asyncio.run(scenario())
    # Cancel of an already-terminal operation is a no-op; the published payload
    # remains on disk.
    workspace = settings.operation_workspace_root / f"operation-{operation_id}"
    assert workspace.exists()
    assert ArtifactStatus.VERIFIED in statuses


def test_concurrent_artifact_updates_keep_counts_consistent(tmp_path: Path) -> None:
    _settings_obj, manager, orchestrator = _environment(tmp_path)
    operation_id = _run(manager, _start(orchestrator))
    token = "c" * 48
    with manager.session_factory() as session:
        operation = session.get(Operation, operation_id)
        assert operation is not None
        operation.worker_token = token
        session.commit()
        artifact_ids = [a.id for a in operation.artifacts]

    from concurrent.futures import ThreadPoolExecutor

    def update(artifact_id: int) -> None:
        ctx = OperationContext(manager, operation_id, token)
        ctx.reset_artifact_for_retry(artifact_id)
        ctx.set_artifact_status(artifact_id, ArtifactStatus.RUNNING)
        ctx.set_artifact_status(artifact_id, ArtifactStatus.FAILED, error_code="x")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(update, artifact_ids))

    with manager.session_factory() as session:
        operation = session.get(Operation, operation_id)
        assert operation is not None
        rows = sorted(operation.artifacts, key=lambda item: item.id)
        assert all(row.status is ArtifactStatus.FAILED for row in rows)
        # Each retried artifact recorded exactly two attempts (original + retry).
        assert [row.attempts for row in rows] == [2, 2]
        assert operation.failed_artifacts == 2
        assert operation.successful_artifacts == 0


def test_retry_refetches_only_failed_artifact_and_republishes(tmp_path: Path) -> None:
    from app.services.export_artifact_retry import ExportArtifactRetryService

    settings, manager, orchestrator = _environment(tmp_path, helm_fail=True)
    # First run: image published, chart fails.
    operation_id = _run(manager, _start(orchestrator))
    original = manager.get_operation(operation_id)
    assert original is not None
    by_repo = {artifact.repository: artifact for artifact in original.artifacts}
    image = by_repo["team/app"]
    chart = by_repo["team/charts/sample"]
    assert image.status is ArtifactStatus.VERIFIED
    assert chart.status is ArtifactStatus.FAILED
    image_calls_before = orchestrator.artifact_materializer._skopeo_factory  # noqa: F841

    # The registry now succeeds; retry only the failed chart.
    orchestrator.artifact_materializer._helm_factory = lambda _s: FakeHelm()
    skopeo = FakeSkopeo()
    orchestrator.artifact_materializer._skopeo_factory = lambda _s: skopeo

    retry_service = ExportArtifactRetryService(orchestrator, manager, settings)

    async def scenario() -> tuple[int, int]:
        await manager.startup()
        result = await retry_service.retry(
            operation_id, chart.id, actor_username="operator"
        )
        await manager.wait(result.operation_id)
        await manager.shutdown()
        return result.operation_id, result.retried_artifact_id

    retry_operation_id, retried_id = asyncio.run(scenario())
    assert retried_id == chart.id
    retry = manager.get_operation(retry_operation_id)
    assert retry is not None
    assert retry.status is OperationStatus.COMPLETED
    # Retry runs in the same operation and delivery (ADR-010 §6, #638): no new
    # operation or delivery lineage is created.
    assert retry.id == operation_id
    assert retry.delivery_id == original.delivery_id
    assert retried_id == chart.id
    # No duplicate artifact rows were created by the retry.
    assert len(retry.artifacts) == len(original.artifacts)
    # The successful image payload was reused, not re-fetched from the registry.
    assert skopeo.calls == 0
    assert all(artifact.status is ArtifactStatus.VERIFIED for artifact in retry.artifacts)
    assert retry.bundle_filename is not None


# --- #638 per-artifact retry: classification, drift, idempotency, staging ----


def _retry_once(
    service, operation_id: int, artifact_id: int
) -> asyncio.Future[object]:
    async def scenario():  # type: ignore[no-untyped-def]
        return await service.retry(operation_id, artifact_id, actor_username="operator")

    return asyncio.run(scenario())


def test_retry_only_selected_timeout_artifact_when_others_succeed(tmp_path: Path) -> None:
    """9/10 succeeded + 1 timeout: retry re-fetches only the timed-out artifact."""
    from app.services.export_artifact_retry import ExportArtifactRetryService

    settings, manager, orchestrator = _environment(tmp_path)
    call_order: list[str] = []

    class CountingSkopeo(FakeSkopeo):
        async def export_image(self, image, destination: Path):  # type: ignore[no-untyped-def]
            call_order.append(image.repository)
            return await super().export_image(image, destination)

    class SelectiveHelm(FakeHelm):
        def __init__(self) -> None:
            super().__init__()

        async def pull_chart(self, chart, destination: Path):  # type: ignore[no-untyped-def]
            if chart.name == "sample" and not any(
                c.endswith("/sample") for c in call_order
            ):
                # Simulate the first attempt timing out for this chart only.
                raise HelmServiceError("helm_timeout", "Helm export timed out")
            return await super().pull_chart(chart, destination)

    first_skopeo = CountingSkopeo()
    orchestrator.artifact_materializer._skopeo_factory = lambda _s: first_skopeo
    orchestrator.artifact_materializer._helm_factory = lambda _s: SelectiveHelm()

    operation_id = _run(manager, _start(orchestrator))
    original = manager.get_operation(operation_id)
    assert original is not None
    by_repo = {artifact.repository: artifact for artifact in original.artifacts}
    assert by_repo["team/app"].status is ArtifactStatus.VERIFIED
    timed_out = by_repo["team/charts/sample"]
    assert timed_out.status is ArtifactStatus.FAILED
    assert timed_out.error_code == "helm_timeout"
    assert first_skopeo.calls == 1

    # Retry phase: the helm recovers; the registry must not be touched again
    # for the already-successful image.
    skopeo_after_first = CountingSkopeo()
    orchestrator.artifact_materializer._skopeo_factory = lambda _s: skopeo_after_first
    orchestrator.artifact_materializer._helm_factory = lambda _s: FakeHelm()

    service = ExportArtifactRetryService(orchestrator, manager, settings)

    async def scenario() -> None:
        await manager.startup()
        result = await service.retry(operation_id, timed_out.id, actor_username="operator")
        await manager.wait(result.operation_id)
        await manager.shutdown()

    asyncio.run(scenario())
    retried = manager.get_operation(operation_id)
    assert retried is not None
    assert retried.status is OperationStatus.COMPLETED
    # The successful image was NOT re-fetched during retry.
    assert skopeo_after_first.calls == 0
    final = {artifact.repository: artifact for artifact in retried.artifacts}
    assert final["team/charts/sample"].status is ArtifactStatus.VERIFIED
    assert final["team/charts/sample"].attempts == 3
    assert final["team/app"].status is ArtifactStatus.VERIFIED
    # No duplicate artifacts.
    assert len(retried.artifacts) == 2


def test_retry_rejected_when_source_digest_drifted(tmp_path: Path) -> None:
    import pytest

    from app.services.export_artifact_retry import (
        ExportArtifactRetryService,
        ExportRetryError,
    )

    settings, manager, orchestrator = _environment(tmp_path, helm_fail=True)
    operation_id = _run(manager, _start(orchestrator))
    original = manager.get_operation(operation_id)
    assert original is not None
    chart = next(a for a in original.artifacts if a.repository == "team/charts/sample")
    assert chart.status is ArtifactStatus.FAILED

    class DriftedHarbor(FakeHarborClient):
        def get_artifact(self, project: str, repository: str, reference: str) -> HarborArtifact:  # type: ignore[override]
            artifact = super().get_artifact(project, repository, reference)
            if repository == "charts/sample":
                return HarborArtifact(
                    digest="sha256:" + "c" * 64, type="CHART", size=artifact.size
                )
            return artifact

    orchestrator.harbor_client_factory = lambda: DriftedHarbor()
    service = ExportArtifactRetryService(orchestrator, manager, settings)

    with pytest.raises(ExportRetryError) as excinfo:
        _retry_once(service, operation_id, chart.id)
    assert excinfo.value.code == "export_source_changed"
    # The pinned digest is never updated silently and the operation is untouched.
    with manager.session_factory() as session:
        row = session.get(ArtifactResult, chart.id)
        assert row is not None
        assert row.source_digest == CHART_DIGEST
        operation = session.get(Operation, operation_id)
        assert operation is not None
        assert operation.status is OperationStatus.FAILED


def test_permanent_error_is_not_retryable(tmp_path: Path) -> None:
    import pytest

    from app.services.export_artifact_retry import (
        ExportArtifactRetryService,
        ExportRetryError,
    )

    settings, manager, orchestrator = _environment(tmp_path)

    class ForbiddenHelm(FakeHelm):
        async def pull_chart(self, chart, destination: Path):  # type: ignore[no-untyped-def]
            raise HelmServiceError("helm_forbidden", "Forbidden")

    orchestrator.artifact_materializer._helm_factory = lambda _s: ForbiddenHelm()
    operation_id = _run(manager, _start(orchestrator))
    original = manager.get_operation(operation_id)
    assert original is not None
    chart = next(a for a in original.artifacts if a.repository == "team/charts/sample")
    assert chart.status is ArtifactStatus.FAILED
    assert chart.error_code == "helm_forbidden"

    service = ExportArtifactRetryService(orchestrator, manager, settings)
    with pytest.raises(ExportRetryError) as excinfo:
        _retry_once(service, operation_id, chart.id)
    assert excinfo.value.code == "export_artifact_not_retryable"


def test_retry_is_idempotent_and_does_not_duplicate_artifacts(tmp_path: Path) -> None:
    import pytest

    from app.services.export_artifact_retry import (
        ExportArtifactRetryService,
        ExportRetryError,
    )

    settings, manager, orchestrator = _environment(tmp_path, helm_fail=True)
    operation_id = _run(manager, _start(orchestrator))
    original = manager.get_operation(operation_id)
    assert original is not None
    chart = next(a for a in original.artifacts if a.repository == "team/charts/sample")
    orchestrator.artifact_materializer._helm_factory = lambda _s: FakeHelm()
    skopeo = FakeSkopeo()
    orchestrator.artifact_materializer._skopeo_factory = lambda _s: skopeo
    service = ExportArtifactRetryService(orchestrator, manager, settings)

    async def scenario() -> None:
        await manager.startup()
        first = await service.retry(operation_id, chart.id, actor_username="operator")
        await manager.wait(first.operation_id)
        # A second retry of the now-successful artifact is refused.
        with pytest.raises(ExportRetryError) as excinfo:
            await service.retry(operation_id, chart.id, actor_username="operator")
        assert excinfo.value.code == "export_artifact_retry_invalid"
        await manager.shutdown()

    asyncio.run(scenario())
    retried = manager.get_operation(operation_id)
    assert retried is not None
    assert retried.status is OperationStatus.COMPLETED
    assert len(retried.artifacts) == len(original.artifacts)
    assert skopeo.calls == 0


def test_retry_refused_when_sibling_staging_is_missing(tmp_path: Path) -> None:
    import pytest

    from app.services.export_artifact_retry import (
        ExportArtifactRetryService,
        ExportRetryError,
    )

    settings, manager, orchestrator = _environment(tmp_path, helm_fail=True)
    operation_id = _run(manager, _start(orchestrator))
    original = manager.get_operation(operation_id)
    assert original is not None
    image = next(a for a in original.artifacts if a.repository == "team/app")
    chart = next(a for a in original.artifacts if a.repository == "team/charts/sample")
    payload = (
        settings.operation_workspace_root
        / f"operation-{operation_id}"
        / (image.payload_path or "")
    )
    import shutil

    shutil.rmtree(payload)
    orchestrator.artifact_materializer._helm_factory = lambda _s: FakeHelm()
    service = ExportArtifactRetryService(orchestrator, manager, settings)

    with pytest.raises(ExportRetryError) as excinfo:
        _retry_once(service, operation_id, chart.id)
    assert excinfo.value.code == "export_retry_staging_unavailable"


def test_retry_reuses_persisted_staging_after_restart(tmp_path: Path) -> None:
    from app.services.export_artifact_retry import ExportArtifactRetryService

    settings, manager, orchestrator = _environment(tmp_path, helm_fail=True)
    operation_id = _run(manager, _start(orchestrator))

    # Simulate a backend restart: a fresh manager reconciles the same DB/staging.
    from app.db.session import create_db_engine, create_session_factory

    engine = create_db_engine(settings.database_url)
    restarted = OperationManager(create_session_factory(engine), settings)
    orchestrator.operation_manager = restarted
    orchestrator.artifact_materializer._helm_factory = lambda _s: FakeHelm()
    skopeo = FakeSkopeo()
    orchestrator.artifact_materializer._skopeo_factory = lambda _s: skopeo
    service = ExportArtifactRetryService(orchestrator, restarted, settings)

    with restarted.session_factory() as session:
        chart = (
            session.query(ArtifactResult)
            .filter_by(operation_id=operation_id)
            .filter(ArtifactResult.repository == "team/charts/sample")
            .one()
        )
        chart_id = chart.id

    async def scenario() -> None:
        await restarted.startup()
        result = await service.retry(operation_id, chart_id, actor_username="operator")
        await restarted.wait(result.operation_id)
        await restarted.shutdown()

    asyncio.run(scenario())
    retried = restarted.get_operation(operation_id)
    assert retried is not None
    assert retried.status is OperationStatus.COMPLETED
    assert skopeo.calls == 0
