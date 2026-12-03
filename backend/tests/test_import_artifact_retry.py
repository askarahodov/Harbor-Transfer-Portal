from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.auth.security import hash_password
from app.config import PortalContour, Settings
from app.db.base import Base
from app.db.models import ArtifactResult, Operation, UserRole
from app.db.repositories import UserRepository
from app.db.session import create_db_engine, create_session_factory
from app.domain.bundle import (
    ArtifactStatus,
    BundleManifest,
    BundleSource,
    ContainerImageArtifact,
    HelmChartArtifact,
    OperationStatus,
    OperationType,
)
from app.domain.imports import ImportPreviewState
from app.schemas.imports import (
    ImportArtifactPreviewResponse,
    ImportDestinationPlanRequest,
    ImportPreviewResponse,
)
from app.services.artifact_mapping_snapshot import persist_artifact_mapping_snapshot
from app.services.bundle_package_service import BundleVerificationResult
from app.services.destination_mapping_policy import DestinationMappingPolicyService
from app.services.harbor_destination_validator import DestinationCapability
from app.services.helm_oci_service import (
    HelmPackageMetadata,
    HelmPushResult,
    HelmServiceError,
    HelmTargetInspection,
    HelmTargetState,
)
from app.services.import_orchestrator import ImportOrchestrationError
from app.services.import_retry import (
    ImportRetryService,
    retry_artifact_lineage,
    retry_of_operation_id,
)
from app.services.operation_manager import OperationManager
from app.services.policy_aware_destination_plan import PolicyAwareImportDestinationPlanOrchestrator
from app.services.skopeo_service import (
    ImportResult,
    SkopeoServiceError,
    TargetInspection,
    TargetState,
)

IMAGE_DIGEST = "sha256:" + "a" * 64
CHART_DIGEST = "sha256:" + "b" * 64
OTHER_CHART_DIGEST = "sha256:" + "c" * 64
BUNDLE_BYTES = b"per-artifact-retry-bundle"
BUNDLE_SHA = hashlib.sha256(BUNDLE_BYTES).hexdigest()
STORAGE_KEY = "d" * 48
DELIVERY_ID = "DELIVERY-20261203-RETRY01"


class FakeDestinationValidator:
    registry_host = "harbor.target.local"

    async def validate(self, _project: str, _repository: str) -> DestinationCapability:
        return DestinationCapability(True, True)


class ScriptedSkopeo:
    """Image client that records every registry call."""

    def __init__(self) -> None:
        self.inspections: list[str] = []
        self.mutations: list[str] = []
        self.state = TargetState.ABSENT
        self.import_error: SkopeoServiceError | None = None

    async def inspect_target(self, image, *, expected_digest=None):  # type: ignore[no-untyped-def]
        self.inspections.append(image.reference)
        if self.state is TargetState.SAME_DIGEST:
            return TargetInspection(TargetState.SAME_DIGEST, expected_digest)
        if self.state is TargetState.CONFLICTING_DIGEST:
            return TargetInspection(TargetState.CONFLICTING_DIGEST, "sha256:" + "e" * 64)
        return TargetInspection(self.state, None)

    async def import_image(self, _payload, target, *, expected_digest):  # type: ignore[no-untyped-def]
        self.mutations.append(target.reference)
        if self.import_error is not None:
            raise self.import_error
        return ImportResult(
            expected_digest=expected_digest,
            target_digest=expected_digest,
            verified=True,
        )


class ScriptedHelm:
    """Helm client that records every registry call per chart reference."""

    def __init__(self) -> None:
        self.inspections: list[str] = []
        self.mutations: list[str] = []
        self.states: dict[str, HelmTargetState] = {}
        self.push_error: dict[str, HelmServiceError] = {}
        self.chart_bytes = b"chart-package-bytes"
        self.chart_sha = hashlib.sha256(self.chart_bytes).hexdigest()

    def _key(self, target) -> str:  # type: ignore[no-untyped-def]
        return f"{target.repository}/{target.name}:{target.version}"

    async def inspect_target(self, chart, *, expected_digest=None):  # type: ignore[no-untyped-def]
        key = self._key(chart)
        self.inspections.append(key)
        state = self.states.get(key, HelmTargetState.ABSENT)
        if state is HelmTargetState.SAME_DIGEST:
            return HelmTargetInspection(state, expected_digest)
        if state is HelmTargetState.CONFLICTING_DIGEST:
            return HelmTargetInspection(state, "sha256:" + "f" * 64)
        return HelmTargetInspection(state, None)

    async def push_chart(self, package, target, *, source_digest=None, allow_existing=False):  # type: ignore[no-untyped-def]
        del allow_existing
        key = self._key(target)
        self.mutations.append(key)
        if key in self.push_error:
            raise self.push_error[key]
        package_sha = hashlib.sha256(package.read_bytes()).hexdigest()
        return HelmPushResult(
            package=HelmPackageMetadata(
                path=package,
                name=target.name,
                version=target.version,
                sha256=package_sha,
            ),
            target_digest=source_digest or CHART_DIGEST,
            source_digest=source_digest,
            digest_matches_source=True,
        )


class FakePackageService:
    def __init__(self) -> None:
        self.chart_bytes = b"chart-package-bytes"
        self.chart_sha = hashlib.sha256(self.chart_bytes).hexdigest()
        self.manifest = BundleManifest(
            schema_version="1.0",
            delivery_id=DELIVERY_ID,
            created_at=datetime(2026, 12, 3, 9, 0, tzinfo=UTC),
            created_by="source-operator",
            source=BundleSource(
                contour="SOURCE",
                harbor="harbor.source.local",
                portal_version="1.0.0",
            ),
            artifacts=[
                ContainerImageArtifact(
                    repository="source-team/app/api",
                    reference="1.4.2",
                    source_digest=IMAGE_DIGEST,
                    payload_path="images/api",
                    payload_sha256=hashlib.sha256(b"image-layout").hexdigest(),
                    payload_size=len(b"image-layout"),
                ),
                HelmChartArtifact(
                    repository="source-charts/platform",
                    name="mis",
                    version="4.88.6",
                    source_digest=CHART_DIGEST,
                    payload_path="charts/mis-4.88.6.tgz",
                    payload_sha256=self.chart_sha,
                    payload_size=len(self.chart_bytes),
                ),
                HelmChartArtifact(
                    repository="source-charts/platform",
                    name="mis",
                    version="4.88.7",
                    source_digest=OTHER_CHART_DIGEST,
                    payload_path="charts/mis-4.88.7.tgz",
                    payload_sha256=self.chart_sha,
                    payload_size=len(self.chart_bytes),
                ),
            ],
        )

    def verify_bundle(self, *_args, extract_root=None, **_kwargs):  # type: ignore[no-untyped-def]
        root = Path(extract_root) if extract_root is not None else Path.cwd() / ".retry-extract"
        image_root = root / "images" / "api"
        image_root.mkdir(parents=True, exist_ok=True)
        (image_root / "layout.bin").write_bytes(b"image-layout")
        for version in ("4.88.6", "4.88.7"):
            chart = root / "charts" / f"mis-{version}.tgz"
            chart.parent.mkdir(parents=True, exist_ok=True)
            chart.write_bytes(self.chart_bytes)
        return BundleVerificationResult(
            manifest=self.manifest,
            archive_sha256=BUNDLE_SHA,
            archive_size=len(BUNDLE_BYTES),
            extracted_root=root,
        )


def _settings(tmp_path: Path, database_url: str) -> Settings:
    data = tmp_path / "data"
    return Settings(
        _env_file=None,
        database_url=database_url,
        jwt_secret="per-artifact-retry-secret-" + "x" * 32,
        portal_contour=PortalContour.TARGET,
        harbor_url="https://harbor.target.local",
        operation_workspace_root=data / "tmp" / "operations",
        bundle_payload_root=data,
        bundle_temp_root=data / "tmp" / "bundles",
        bundle_outgoing_root=data / "outgoing",
        bundle_extract_root=data / "incoming" / "verified",
        import_discovery_root=data / "incoming",
        import_staging_root=data / "incoming" / "staged",
        import_receipt_root=data / "receipts" / "imports",
        operation_disk_reserve_bytes=0,
    )


def _preview(operation_id: int) -> ImportPreviewResponse:
    return ImportPreviewResponse(
        operation_id=operation_id,
        status=OperationStatus.READY,
        source_delivery_id=DELIVERY_ID,
        bundle_sha256=BUNDLE_SHA,
        bundle_size_bytes=len(BUNDLE_BYTES),
        verified_at=datetime(2026, 12, 3, 10, 0, tzinfo=UTC),
        overwrite_allowed=True,
        artifacts=[
            ImportArtifactPreviewResponse(
                index=0,
                artifact_type="container-image",
                repository="source-team/app/api",
                reference="1.4.2",
                expected_digest=IMAGE_DIGEST,
                payload_size=len(b"image-layout"),
                classification=ImportPreviewState.NEW,
                artifact_id="artifact-image-api",
            ),
            ImportArtifactPreviewResponse(
                index=1,
                artifact_type="helm-chart",
                repository="source-charts/platform",
                name="mis",
                version="4.88.6",
                expected_digest=CHART_DIGEST,
                payload_size=len(b"chart-package-bytes"),
                classification=ImportPreviewState.NEW,
                artifact_id="artifact-chart-4886",
            ),
            ImportArtifactPreviewResponse(
                index=2,
                artifact_type="helm-chart",
                repository="source-charts/platform",
                name="mis",
                version="4.88.7",
                expected_digest=OTHER_CHART_DIGEST,
                payload_size=len(b"chart-package-bytes"),
                classification=ImportPreviewState.NEW,
                artifact_id="artifact-chart-4887",
            ),
        ],
    )


class _Env:
    def __init__(self, tmp_path: Path) -> None:
        database_url = f"sqlite:///{tmp_path / 'per-artifact-retry.db'}"
        self.settings = _settings(tmp_path, database_url)
        engine = create_db_engine(database_url)
        Base.metadata.create_all(engine)
        self.sessions = create_session_factory(engine)
        self.manager = OperationManager(self.sessions, self.settings)
        self.skopeo = ScriptedSkopeo()
        self.helm = ScriptedHelm()
        self.package = FakePackageService()
        self.orchestrator = self._orchestrator()
        self.actor_user_id = self._seed()
        self.operation_id, self.plan = self._seed_operation()

    def _orchestrator(self) -> PolicyAwareImportDestinationPlanOrchestrator:
        return PolicyAwareImportDestinationPlanOrchestrator(
            self.sessions,
            self.settings,
            self.manager,
            package_factory=lambda: self.package,
            skopeo_factory=lambda _session: self.skopeo,  # type: ignore[arg-type]
            helm_factory=lambda _session: self.helm,  # type: ignore[arg-type]
            destination_validator_factory=lambda _session: FakeDestinationValidator(),
        )

    def _seed(self) -> int:
        with self.sessions() as session:
            actor = UserRepository(session).create(
                username="operator",
                password_hash=hash_password("operator-password-123"),
                role=UserRole.OPERATOR,
            )
            DestinationMappingPolicyService(session).update(
                {"container_image_project": "docker-old", "helm_chart_project": "helm-old"}
            )
            session.commit()
            return actor.id

    def _seed_operation(self):  # type: ignore[no-untyped-def]
        with self.sessions() as session:
            operation = Operation(
                type=OperationType.IMPORT,
                status=OperationStatus.READY,
                actor_user_id=self.actor_user_id,
                actor_username="operator",
                bundle_filename="bundle.htp.tar.gz",
                bundle_sha256=BUNDLE_SHA,
                bundle_size_bytes=len(BUNDLE_BYTES),
                import_storage_key=STORAGE_KEY,
                import_intake_mode="upload",
                source_delivery_id=DELIVERY_ID,
                total_artifacts=3,
                progress_total=3,
            )
            session.add(operation)
            session.flush()
            operation.import_preview_json = _preview(operation.id).model_dump_json()
            session.add_all(
                [
                    ArtifactResult(
                        operation_id=operation.id,
                        artifact_type="container-image",
                        repository="source-team/app/api",
                        reference="1.4.2",
                        source_digest=IMAGE_DIGEST,
                        size_bytes=len(b"image-layout"),
                        artifact_id="artifact-image-api",
                        status=ArtifactStatus.PENDING,
                    ),
                    ArtifactResult(
                        operation_id=operation.id,
                        artifact_type="helm-chart",
                        repository="source-charts/platform",
                        name="mis",
                        version="4.88.6",
                        source_digest=CHART_DIGEST,
                        size_bytes=len(b"chart-package-bytes"),
                        artifact_id="artifact-chart-4886",
                        status=ArtifactStatus.PENDING,
                    ),
                    ArtifactResult(
                        operation_id=operation.id,
                        artifact_type="helm-chart",
                        repository="source-charts/platform",
                        name="mis",
                        version="4.88.7",
                        source_digest=OTHER_CHART_DIGEST,
                        size_bytes=len(b"chart-package-bytes"),
                        artifact_id="artifact-chart-4887",
                        status=ArtifactStatus.PENDING,
                    ),
                ]
            )
            session.commit()
            operation_id = operation.id

        staging = self.settings.import_staging_root / STORAGE_KEY
        staging.mkdir(parents=True)
        (staging / "bundle.htp.tar.gz").write_bytes(BUNDLE_BYTES)

        plan = asyncio.run(
            self.orchestrator.build_destination_plan(
                operation_id, ImportDestinationPlanRequest()
            )
        )
        with self.sessions() as session:
            operation = session.get(Operation, operation_id)
            assert operation is not None
            persist_artifact_mapping_snapshot(
                session, operation, plan, overwrite_approved=False
            )
            rows = sorted(operation.artifacts, key=lambda item: item.id)
            rows[0].status = ArtifactStatus.VERIFIED
            rows[0].target_digest = IMAGE_DIGEST
            rows[1].status = ArtifactStatus.VERIFIED
            rows[1].target_digest = CHART_DIGEST
            rows[2].status = ArtifactStatus.FAILED
            rows[2].error_code = "temporary_helm_failure"
            operation.successful_artifacts = 2
            operation.failed_artifacts = 1
            operation.progress_current = 3
            operation.status = OperationStatus.FAILED
            operation.error_code = "import_partial_failure"
            operation.error_message = "rollback не выполнялся"
            session.commit()
            # Change the current mapping to prove the retry reuses the frozen one.
            DestinationMappingPolicyService(session).update(
                {"container_image_project": "docker-new", "helm_chart_project": "helm-new"}
            )
            session.commit()
            artifact_ids = [row.id for row in rows]
        return operation_id, (plan, artifact_ids)

    def rows(self, operation_id: int) -> list[ArtifactResult]:
        with self.sessions() as session:
            operation = session.get(Operation, operation_id)
            assert operation is not None
            return sorted(operation.artifacts, key=lambda item: item.id)

    def artifact_row(self, operation_id: int, index: int) -> int:
        return self.rows(operation_id)[index].id


def _run_import(
    orchestrator: PolicyAwareImportDestinationPlanOrchestrator,
    operation_id: int,
    plan_id: str,
) -> None:
    async def scenario() -> None:
        await orchestrator.operation_manager.startup()
        await orchestrator.start_import(
            operation_id,
            actor_username="operator",
            overwrite_conflicts=False,
            destination_plan_id=plan_id,
        )
        await orchestrator.operation_manager.wait(operation_id)
        await orchestrator.operation_manager.shutdown()

    asyncio.run(scenario())


def test_retry_only_selected_artifact_touches_only_that_destination(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    plan, artifact_ids = env.plan
    failed_artifact_id = artifact_ids[2]

    prepared = asyncio.run(
        ImportRetryService(env.orchestrator).prepare_retry(
            env.operation_id,
            actor_user_id=env.actor_user_id,
            actor_username="operator",
            destination_plan_id=plan.plan_id,
            artifact_id=failed_artifact_id,
        )
    )

    # No registry mutation during preparation; only the retry plan covers the
    # single selected artifact.
    assert env.skopeo.mutations == []
    assert env.helm.mutations == []
    assert prepared.retry_of_operation_id == env.operation_id
    assert prepared.artifact_id == failed_artifact_id
    assert prepared.destination_plan.plan_id == plan.plan_id
    assert [item.index for item in prepared.destination_plan.artifacts] == [0]
    retry_rows = env.rows(prepared.operation_id)
    assert len(retry_rows) == 1
    assert retry_rows[0].version == "4.88.7"

    with env.sessions() as session:
        retry_op = session.get(Operation, prepared.operation_id)
        assert retry_op is not None
        assert retry_of_operation_id(retry_op) == env.operation_id
        assert retry_artifact_lineage(retry_op)[0] == failed_artifact_id

    env.skopeo.inspections.clear()
    env.helm.inspections.clear()
    _run_import(env.orchestrator, prepared.operation_id, prepared.destination_plan.plan_id)

    # Only the selected chart's TARGET reference is inspected and pushed.
    assert env.helm.inspections == ["helm-old/platform/mis:4.88.7"]
    assert env.helm.mutations == ["helm-old/platform/mis:4.88.7"]
    assert env.skopeo.inspections == []
    assert env.skopeo.mutations == []

    with env.sessions() as session:
        retry_op = session.get(Operation, prepared.operation_id)
        assert retry_op is not None
        assert retry_op.status is OperationStatus.COMPLETED
        rows = sorted(retry_op.artifacts, key=lambda item: item.id)
        assert [row.status for row in rows] == [ArtifactStatus.VERIFIED]
        # The retry row is bound to the frozen source plan it reuses.
        assert rows[0].destination_plan_id == plan.plan_id
        # Successful siblings of the original operation are untouched.
        original = session.get(Operation, env.operation_id)
        assert original is not None
        assert original.status is OperationStatus.FAILED
        assert [row.status for row in sorted(original.artifacts, key=lambda item: item.id)] == [
            ArtifactStatus.VERIFIED,
            ArtifactStatus.VERIFIED,
            ArtifactStatus.FAILED,
        ]


def test_retry_selected_artifact_same_digest_is_skipped_without_push(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    plan, artifact_ids = env.plan
    env.helm.states["helm-old/platform/mis:4.88.7"] = HelmTargetState.SAME_DIGEST

    prepared = asyncio.run(
        ImportRetryService(env.orchestrator).prepare_retry(
            env.operation_id,
            actor_user_id=env.actor_user_id,
            actor_username="operator",
            destination_plan_id=plan.plan_id,
            artifact_id=artifact_ids[2],
        )
    )
    assert prepared.destination_plan.artifacts[0].classification is ImportPreviewState.SAME

    _run_import(env.orchestrator, prepared.operation_id, prepared.destination_plan.plan_id)

    assert env.helm.mutations == []
    rows = env.rows(prepared.operation_id)
    assert rows[0].status is ArtifactStatus.SKIPPED
    assert rows[0].target_digest == OTHER_CHART_DIGEST


def test_retry_selected_artifact_conflict_stops_without_overwrite(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    plan, artifact_ids = env.plan
    env.helm.states["helm-old/platform/mis:4.88.7"] = HelmTargetState.CONFLICTING_DIGEST

    prepared = asyncio.run(
        ImportRetryService(env.orchestrator).prepare_retry(
            env.operation_id,
            actor_user_id=env.actor_user_id,
            actor_username="operator",
            destination_plan_id=plan.plan_id,
            artifact_id=artifact_ids[2],
        )
    )
    assert prepared.destination_plan.artifacts[0].classification is ImportPreviewState.CONFLICT

    with pytest.raises(ImportOrchestrationError) as conflict:
        asyncio.run(
            env.orchestrator.start_import(
                prepared.operation_id,
                actor_username="operator",
                overwrite_conflicts=False,
                destination_plan_id=prepared.destination_plan.plan_id,
            )
        )
    assert conflict.value.code == "import_conflict_blocked"
    assert env.helm.mutations == []


def test_retry_selected_artifact_harbor_unavailable_stays_retryable(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    plan, artifact_ids = env.plan
    env.helm.push_error["helm-old/platform/mis:4.88.7"] = HelmServiceError(
        "helm_registry_unavailable", "Harbor временно недоступен"
    )

    prepared = asyncio.run(
        ImportRetryService(env.orchestrator).prepare_retry(
            env.operation_id,
            actor_user_id=env.actor_user_id,
            actor_username="operator",
            destination_plan_id=plan.plan_id,
            artifact_id=artifact_ids[2],
        )
    )
    _run_import(env.orchestrator, prepared.operation_id, prepared.destination_plan.plan_id)

    with env.sessions() as session:
        retry_op = session.get(Operation, prepared.operation_id)
        assert retry_op is not None
        assert retry_op.status is OperationStatus.FAILED
        assert retry_op.error_code == "import_partial_failure"
        rows = sorted(retry_op.artifacts, key=lambda item: item.id)
        assert rows[0].status is ArtifactStatus.FAILED
        assert rows[0].error_code == "helm_registry_unavailable"
        original = session.get(Operation, env.operation_id)
        assert original is not None
        # Successful artifacts of the original operation are not downgraded.
        assert sorted(original.artifacts, key=lambda item: item.id)[0].status is (
            ArtifactStatus.VERIFIED
        )

    # A second retry from the failed retry operation is still allowed.
    second = asyncio.run(
        ImportRetryService(env.orchestrator).prepare_retry(
            prepared.operation_id,
            actor_user_id=env.actor_user_id,
            actor_username="operator",
            destination_plan_id=prepared.destination_plan.plan_id,
        )
    )
    assert second.retry_of_operation_id == prepared.operation_id


def test_retry_with_missing_payload_reports_supplemental_package(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    plan, artifact_ids = env.plan
    staging = env.settings.import_staging_root / STORAGE_KEY
    for child in staging.iterdir():
        child.unlink()
    staging.rmdir()

    with env.sessions() as session:
        before = session.query(Operation).count()

    with pytest.raises(ImportOrchestrationError) as missing:
        asyncio.run(
            ImportRetryService(env.orchestrator).prepare_retry(
                env.operation_id,
                actor_user_id=env.actor_user_id,
                actor_username="operator",
                destination_plan_id=plan.plan_id,
                artifact_id=artifact_ids[2],
            )
        )
    assert missing.value.code == "import_retry_payload_missing"
    with env.sessions() as session:
        assert session.query(Operation).count() == before


def test_retry_unknown_or_verified_artifact_is_rejected(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    plan, artifact_ids = env.plan
    with pytest.raises(ImportOrchestrationError) as verified:
        asyncio.run(
            ImportRetryService(env.orchestrator).prepare_retry(
                env.operation_id,
                actor_user_id=env.actor_user_id,
                actor_username="operator",
                destination_plan_id=plan.plan_id,
                artifact_id=artifact_ids[0],
            )
        )
    assert verified.value.code == "import_retry_not_allowed"

    with pytest.raises(ImportOrchestrationError) as foreign:
        asyncio.run(
            ImportRetryService(env.orchestrator).prepare_retry(
                env.operation_id,
                actor_user_id=env.actor_user_id,
                actor_username="operator",
                destination_plan_id=plan.plan_id,
                artifact_id=999_999,
            )
        )
    assert foreign.value.code == "import_retry_artifact_not_found"


def test_retry_restart_from_persisted_staging_retries_selected_only(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    plan, artifact_ids = env.plan
    prepared = asyncio.run(
        ImportRetryService(env.orchestrator).prepare_retry(
            env.operation_id,
            actor_user_id=env.actor_user_id,
            actor_username="operator",
            destination_plan_id=plan.plan_id,
            artifact_id=artifact_ids[2],
        )
    )

    restarted = env._orchestrator()
    _run_import(restarted, prepared.operation_id, prepared.destination_plan.plan_id)

    assert env.helm.mutations == ["helm-old/platform/mis:4.88.7"]
    receipt = restarted.receipt(prepared.operation_id)
    assert receipt.retry_of_operation_id == env.operation_id
    assert receipt.retry_of_artifact_id == artifact_ids[2]
    assert len(receipt.artifacts) == 1
    artifact = receipt.artifacts[0]
    assert artifact.version == "4.88.7"
    assert artifact.status is ArtifactStatus.VERIFIED
    assert artifact.retry_of_artifact_id == artifact_ids[2]
    assert artifact.artifact_id == "artifact-chart-4887"
    assert artifact.attempts >= 1


def test_invalid_artifact_is_passthrough_and_non_blocking_in_plan(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    with env.sessions() as session:
        operation = session.get(Operation, env.operation_id)
        assert operation is not None
        preview = ImportPreviewResponse.model_validate_json(operation.import_preview_json or "{}")
        corrupt = preview.artifacts[2].model_copy(
            update={
                "classification": ImportPreviewState.INVALID,
                "error_code": "bundle_payload_checksum_mismatch",
                "message": "payload corrupted",
            }
        )
        operation.import_preview_json = preview.model_copy(
            update={"artifacts": [preview.artifacts[0], preview.artifacts[1], corrupt]}
        ).model_dump_json()
        operation.import_policy_json = None
        operation.status = OperationStatus.READY
        session.commit()
        # Reset snapshot rows so the plan can be rebuilt cleanly.
        for row in operation.artifacts:
            row.destination_plan_id = None
            row.destination_plan_hash = None
        session.commit()

    env.skopeo.inspections.clear()
    env.helm.inspections.clear()
    plan = asyncio.run(
        env.orchestrator.build_destination_plan(env.operation_id, ImportDestinationPlanRequest())
    )

    corrupt_plan = next(item for item in plan.artifacts if item.index == 2)
    assert corrupt_plan.classification is ImportPreviewState.INVALID
    assert corrupt_plan.error_code == "bundle_payload_checksum_mismatch"
    # The corrupt artifact is not inspected, and it does not block the plan.
    assert "helm-old/platform/mis:4.88.7" not in env.helm.inspections
    assert "1.4.2" in env.skopeo.inspections
    assert plan.valid is True
