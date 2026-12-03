from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import pytest

from app.config import PortalContour, Settings
from app.db.base import Base
from app.db.session import create_db_engine, create_session_factory
from app.domain.artifacts import ArtifactKind
from app.domain.bundle import ArtifactStatus, OperationStatus
from app.schemas.exports import ExportArtifactSelection
from app.services.bundle_package_service import BundlePackageService
from app.services.export_orchestrator import ExportOrchestrator
from app.services.harbor_client import HarborArtifact
from app.services.helm_oci_service import HelmPackageMetadata, HelmPullResult
from app.services.nexus_helm_http import NexusHelmHttpError
from app.services.operation_manager import OperationManager, OperationTaskFailure
from app.services.skopeo_service import ImageReference, SkopeoServiceError

CHART_DIGEST = "sha256:" + "a" * 64
API_DIGEST = "sha256:" + "b" * 64
UI_DIGEST = "sha256:" + "c" * 64


class FakeHarborClient:
    def __init__(self) -> None:
        self.artifacts = {
            ("helm", "admin/admin", "1.0.0-build184"): HarborArtifact(
                digest=CHART_DIGEST,
                type="CHART",
                size=100,
            ),
            ("clever", "admin-api", "1.8.0-build549"): HarborArtifact(
                digest=API_DIGEST,
                type="IMAGE",
                size=200,
            ),
            ("clever", "admin-ui", "1.8.0-build317"): HarborArtifact(
                digest=UI_DIGEST,
                type="IMAGE",
                size=300,
            ),
        }

    def get_artifact(self, project: str, repository: str, reference: str) -> HarborArtifact:
        return self.artifacts[(project, repository, reference)]

    def close(self) -> None:
        pass


class FakeHelmService:
    def __init__(
        self, *, fail_with_nexus_http: bool = False, fail_unexpected: bool = False,
    ) -> None:
        self.calls: list[tuple[str, str, str]] = []
        self.fail_with_nexus_http = fail_with_nexus_http
        self.fail_unexpected = fail_unexpected

    async def pull_chart(self, chart, destination: Path) -> HelmPullResult:  # type: ignore[no-untyped-def]
        self.calls.append((chart.repository, chart.name, chart.version))
        if self.fail_unexpected:
            destination.mkdir(parents=True, exist_ok=True)
            (destination / "partial-chart.tgz").write_bytes(b"unpublished")
            raise RuntimeError("password=CHART-SECRET-NEVER-PUBLIC")
        if self.fail_with_nexus_http:
            raise NexusHelmHttpError(
                "helm_index_unavailable",
                "Synthetic Helm HTTP retrieval failure",
            )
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


class FailingSkopeoService:
    def __init__(
        self, *, fail_unexpected: bool = False, fail_with_operation_task: bool = False,
    ) -> None:
        self.calls: list[ImageReference] = []
        self.fail_unexpected = fail_unexpected
        self.fail_with_operation_task = fail_with_operation_task

    async def export_image(self, image: ImageReference, _destination: Path):  # type: ignore[no-untyped-def]
        self.calls.append(image)
        if self.fail_with_operation_task:
            raise OperationTaskFailure("export_prechecked_failure", "Сбой проверки экспорта")
        if self.fail_unexpected:
            _destination.mkdir(parents=True, exist_ok=True)
            (_destination / "partial-image").write_bytes(b"unpublished")
            raise RuntimeError("authorization=IMAGE-SECRET-NEVER-PUBLIC")
        raise SkopeoServiceError(
            "skopeo_command_failed",
            "Skopeo завершился с ошибкой: synthetic copy failure",
        )


def _selections() -> tuple[ExportArtifactSelection, ...]:
    return (
        ExportArtifactSelection(
            kind=ArtifactKind.HELM_CHART,
            project="helm",
            repository="admin/admin",
            reference="1.0.0-build184",
            digest=CHART_DIGEST,
        ),
        ExportArtifactSelection(
            kind=ArtifactKind.CONTAINER_IMAGE,
            project="clever",
            repository="admin-api",
            reference="1.8.0-build549",
            digest=API_DIGEST,
        ),
        ExportArtifactSelection(
            kind=ArtifactKind.CONTAINER_IMAGE,
            project="clever",
            repository="admin-ui",
            reference="1.8.0-build317",
            digest=UI_DIGEST,
        ),
    )


@pytest.mark.parametrize(
    "failure_mode",
    [
        "skopeo_typed", "helm_typed", "skopeo_unexpected", "helm_unexpected",
        "skopeo_operation_task",
    ],
)
def test_mixed_export_keeps_root_failure_on_actual_artifact(
    tmp_path: Path, failure_mode: str, caplog: pytest.LogCaptureFixture,
) -> None:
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
    harbor = FakeHarborClient()
    helm = FakeHelmService(
        fail_with_nexus_http=failure_mode == "helm_typed",
        fail_unexpected=failure_mode == "helm_unexpected",
    )
    skopeo = FailingSkopeoService(
        fail_unexpected=failure_mode == "skopeo_unexpected",
        fail_with_operation_task=failure_mode == "skopeo_operation_task",
    )
    package_service = BundlePackageService(settings)
    orchestrator = ExportOrchestrator(
        session_factory,
        settings,
        manager,
        harbor_client_factory=lambda: harbor,
        skopeo_factory=lambda _session: skopeo,  # type: ignore[arg-type]
        helm_factory=lambda _session: helm,  # type: ignore[arg-type]
        package_factory=lambda: package_service,
    )

    async def scenario() -> int:
        await manager.startup()
        started = await orchestrator.start_export(
            _selections(),
            actor_user_id=None,  # type: ignore[arg-type]
            actor_username="admin",
            comment=None,
        )
        await manager.wait(started.operation_id)
        await manager.shutdown()
        return started.operation_id

    operation = manager.get_operation(asyncio.run(scenario()))
    assert operation is not None
    assert operation.status is OperationStatus.FAILED
    unexpected = failure_mode.endswith("unexpected")
    helm_failure = failure_mode.startswith("helm")
    expected_code = (
        "export_artifact_internal_error" if unexpected else
        "export_prechecked_failure" if failure_mode == "skopeo_operation_task" else
        "helm_index_unavailable" if helm_failure else "skopeo_command_failed"
    )
    # #637: a failing artifact no longer aborts the whole operation. The root
    # failure stays attributed to its own artifact. When the Helm chart succeeds
    # the operation ends as a partial failure; when it also fails, nothing is
    # publishable and it ends as an explicit all-failed export.
    if helm_failure:
        assert operation.error_code == "export_all_artifacts_failed"
    else:
        assert operation.error_code == "export_partial_failure"
    if unexpected:
        # The operation-level message is the partial/all-failed summary; the
        # sanitized per-artifact message carries the root failure.
        assert "Секрет" not in (operation.error_message or "")
        log_records = [
            record for record in caplog.records
            if record.getMessage().startswith(
                "unexpected export artifact materialization failure artifact_id="
            )
        ]
        assert log_records
        assert log_records[0].operation_id == operation.id
        assert f"artifact_id={log_records[0].artifact_id}" in log_records[0].getMessage()
        assert log_records[0].artifact_id == (
            min(item.id for item in operation.artifacts)
            if helm_failure else
            sorted(item.id for item in operation.artifacts)[1]
        )

    artifacts = sorted(operation.artifacts, key=lambda item: item.id)
    assert [artifact.repository for artifact in artifacts] == [
        "helm/admin/admin",
        "clever/admin-api",
        "clever/admin-ui",
    ]
    expected_artifact_statuses = (
        [ArtifactStatus.FAILED, ArtifactStatus.FAILED, ArtifactStatus.FAILED]
        if helm_failure
        else [ArtifactStatus.VERIFIED, ArtifactStatus.FAILED, ArtifactStatus.FAILED]
    )
    assert [artifact.status for artifact in artifacts] == expected_artifact_statuses
    # Helm failures are attributed to the chart only; the failing skopeo fake
    # fails every image, so its code appears once per image.
    expected_count = 1 if helm_failure else 2
    assert [artifact.error_code for artifact in artifacts].count(expected_code) == expected_count
    if failure_mode == "helm_typed":
        assert "Synthetic Helm HTTP retrieval failure" in (artifacts[0].error_message or "")
    elif failure_mode == "skopeo_typed":
        assert "synthetic copy failure" in (artifacts[1].error_message or "")
    elif failure_mode == "skopeo_operation_task":
        assert artifacts[1].error_message == "Сбой проверки экспорта"
    if unexpected:
        public = "\\n".join(
            [operation.error_message or ""]
            + [item.error_message or "" for item in artifacts]
        )
        assert "CHART-SECRET-NEVER-PUBLIC" not in public
        assert "IMAGE-SECRET-NEVER-PUBLIC" not in public
        assert "operation_worker_failed" not in public
    assert helm.calls == [("helm/admin", "admin", "1.0.0-build184")]
    # Every artifact is attempted independently: a failing chart no longer
    # prevents images from being tried, and a failing image does not stop the
    # next one (#637). The chart is first, then the two images.
    assert [(call.repository, call.reference) for call in skopeo.calls] == [
        ("clever/admin-api", "1.8.0-build549"),
        ("clever/admin-ui", "1.8.0-build317"),
    ]
    # The surviving chart is published (partial); a total failure publishes none.
    assert operation.handoff_filename is None
    if helm_failure:
        assert operation.bundle_filename is None
        assert not any((data / "outgoing").glob("*"))
    else:
        assert operation.bundle_filename is not None
        assert any((data / "outgoing").glob("*.htp.tar.gz"))
