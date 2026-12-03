from __future__ import annotations

import asyncio
import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.orm import Session, sessionmaker

from app.config import PortalContour, Settings
from app.db.models import ArtifactResult, Operation
from app.domain.artifacts import ArtifactKind
from app.domain.bundle import (
    ArtifactStatus,
    BundleSource,
    OperationStatus,
    OperationType,
)
from app.services.bundle_package_service import (
    BundlePackageError,
    ContainerImagePackageInput,
    HelmChartPackageInput,
    PackageArtifactInput,
)
from app.services.export_orchestrator import ExportOrchestrator
from app.services.export_selection import ResolvedExportArtifact
from app.services.operation_manager import (
    OperationArtifactSpec,
    OperationContext,
    OperationManager,
    OperationManagerError,
    OperationTaskFailure,
)

logger = logging.getLogger(__name__)

# Retry is allowed only for operations that already ran once.
_RETRYABLE_STATUSES = {OperationStatus.FAILED, OperationStatus.COMPLETED}


@dataclass(slots=True)
class ExportRetryError(Exception):
    code: str
    message: str

    def __str__(self) -> str:
        return self.message


@dataclass(frozen=True, slots=True)
class ExportRetryResult:
    operation_id: int
    retried_artifact_id: int


def resolve_staged_payload(
    settings: Settings, orchestrator: ExportOrchestrator, artifact: ArtifactResult
) -> Path | None:
    """Absolute path of a published payload recorded on an artifact row.

    The stored path is relative to the payload root; resolution is delegated to
    the orchestrator, which rejects paths escaping the payload root (defence in
    depth against tampered rows).
    """
    return orchestrator.resolve_payload_path(artifact.operation_id, artifact.payload_path)


class ExportArtifactRetryService:
    """Retry a single failed export artifact without rebuilding the others.

    Successful payloads of the source operation are reused from operation-scoped
    staging after their recorded checksum is re-verified. Only the selected
    artifact is re-materialized, and only the bundle/package metadata is
    re-published (ADR-010 §6, #637).
    """

    def __init__(
        self,
        orchestrator: ExportOrchestrator,
        operation_manager: OperationManager,
        settings: Settings,
    ) -> None:
        self.orchestrator = orchestrator
        self.operation_manager = operation_manager
        self.settings = settings
        self.session_factory: sessionmaker[Session] = orchestrator.session_factory

    def prepare(self, operation_id: int, artifact_id: int) -> None:
        if self.settings.portal_contour is not PortalContour.SOURCE:
            raise ExportRetryError("export_wrong_contour", "Retry доступен только в SOURCE")
        with self.session_factory() as session:
            operation = session.get(Operation, operation_id)
            if operation is None or operation.type is not OperationType.EXPORT:
                raise ExportRetryError(
                    "export_operation_not_found", "Export-операция не найдена"
                )
            if operation.status not in _RETRYABLE_STATUSES:
                raise ExportRetryError(
                    "export_retry_not_allowed",
                    "Retry разрешён только для завершённой или failed export-операции",
                )
            artifact = session.get(ArtifactResult, artifact_id)
            if artifact is None or artifact.operation_id != operation_id:
                raise ExportRetryError(
                    "export_artifact_not_found", "Артефакт export-операции не найден"
                )
            if artifact.status is not ArtifactStatus.FAILED:
                raise ExportRetryError(
                    "export_artifact_retry_invalid",
                    "Retry разрешён только для failed артефакта",
                )
            if artifact.error_code in {"export_aborted", "export_all_artifacts_failed"}:
                raise ExportRetryError(
                    "export_artifact_retry_invalid",
                    "Артефакт не обрабатывался; повторите export-операцию целиком",
                )

    async def retry(
        self, operation_id: int, artifact_id: int, *, actor_username: str
    ) -> ExportRetryResult:
        self.prepare(operation_id, artifact_id)
        retry_operation_id = await asyncio.to_thread(
            self._create_retry_operation, operation_id, actor_username
        )

        async def worker(context: OperationContext) -> None:
            await self._run_retry(
                context,
                source_operation_id=operation_id,
                retry_operation_id=retry_operation_id,
                artifact_id=artifact_id,
                actor_username=actor_username,
            )

        try:
            self.operation_manager.submit(retry_operation_id, worker)
        except OperationManagerError as exc:
            raise ExportRetryError(exc.code, exc.message) from exc
        return ExportRetryResult(retry_operation_id, artifact_id)

    def _create_retry_operation(self, source_operation_id: int, actor_username: str) -> int:
        with self.session_factory() as session:
            source = session.get(Operation, source_operation_id)
            if source is None or source.actor_username is None:
                raise ExportRetryError(
                    "export_operation_not_found", "Export-операция не найдена"
                )
            rows = sorted(source.artifacts, key=lambda item: item.id)
            specs = tuple(
                OperationArtifactSpec(
                    artifact_type=row.artifact_type,
                    repository=row.repository,
                    name=row.name,
                    reference=row.reference,
                    version=row.version,
                    source_digest=row.source_digest,
                    size_bytes=row.size_bytes,
                )
                for row in rows
            )
            delivery_id = self.orchestrator._package_service().allocate_delivery_id()
            return self.operation_manager.create_operation(
                operation_type=OperationType.EXPORT,
                actor_user_id=source.actor_user_id,
                actor_username=actor_username,
                comment=f"Per-artifact retry of export #{source_operation_id}",
                delivery_id=delivery_id,
                harbor_profile_id=source.harbor_profile_id,
                harbor_profile_name=source.harbor_profile_name,
                harbor_profile_url=source.harbor_profile_url,
                artifacts=specs,
            )

    async def _run_retry(
        self,
        context: OperationContext,
        *,
        source_operation_id: int,
        retry_operation_id: int,
        artifact_id: int,
        actor_username: str,
    ) -> None:
        self.orchestrator._require_source_contour()
        context.transition(OperationStatus.VALIDATING)
        context.transition(OperationStatus.RUNNING)
        workspace = context.workspace()
        helm_root = self.orchestrator._prepare_helm_root(retry_operation_id)
        completed = False
        try:
            with self.session_factory() as session:
                source = session.get(Operation, source_operation_id)
                retry = session.get(Operation, retry_operation_id)
                if source is None or retry is None:
                    raise OperationTaskFailure(
                        "export_retry_state_invalid", "Retry state операции потерян"
                    )
                source_rows = {row.id: row for row in source.artifacts}
                retry_rows = sorted(retry.artifacts, key=lambda item: item.id)
                source_order = sorted(source.artifacts, key=lambda item: item.id)
                harbor_profile_id = retry.harbor_profile_id
                delivery_id = retry.delivery_id or ""
            if artifact_id not in source_rows:
                raise OperationTaskFailure(
                    "export_artifact_not_found", "Артефакт не принадлежит операции"
                )

            package_inputs: list[PackageArtifactInput] = []
            published: set[int] = set()
            for index, (source_row, retry_row) in enumerate(
                zip(source_order, retry_rows, strict=True)
            ):
                context.raise_if_cancelled()
                if source_row.id == artifact_id and await self._retry_single(
                    context,
                    source_row,
                    retry_row,
                    workspace,
                    helm_root,
                    harbor_profile_id,
                ):
                    published.add(index)
                    package_inputs.append(self._input_from_staging(context, retry_row.id))
                    continue
                if source_row.id == artifact_id:
                    raise OperationTaskFailure(
                        "export_retry_artifact_failed",
                        "Повторная обработка артефакта не удалась",
                    )
                if await self._reuse_payload(context, source_row, retry_row):
                    package_inputs.append(self._input_from_staging(context, retry_row.id))
                    published.add(index)
                    continue
                # A previously failed sibling stays failed; nothing to rebuild.
            self._assert_no_pending_retry_rows(context, retry_rows, published)

            if not package_inputs:
                raise OperationTaskFailure(
                    "export_all_artifacts_failed", "Нет payload для публикации"
                )
            media_types = tuple(None for _ in published)
            context.transition(OperationStatus.PACKAGING)
            source_profile = self.orchestrator._assert_operation_profile(
                retry_operation_id, harbor_profile_id or ""
            )
            source = BundleSource(
                contour="SOURCE",
                harbor=source_profile.url if source_profile.registry_type == "harbor" else None,
                registry_type=(
                    "nexus" if source_profile.registry_type == "nexus" else None
                ),
                registry=(
                    source_profile.url if source_profile.registry_type == "nexus" else None
                ),
                portal_version=self.settings.app_version,
            )
            try:
                build = await self.orchestrator._build_bundle_cancellation_safe(
                    source=source,
                    created_by=actor_username,
                    artifacts=tuple(package_inputs),
                    delivery_id=delivery_id,
                    comment=f"Per-artifact retry of export #{source_operation_id}",
                    media_types=media_types,
                )
            except BundlePackageError as exc:
                self.orchestrator._cleanup_published_delivery(delivery_id)
                raise OperationTaskFailure(exc.code, exc.message) from exc

            context.transition(OperationStatus.VERIFYING)
            if build.manifest.delivery_id != delivery_id:
                raise OperationTaskFailure(
                    "export_delivery_mismatch", "Неожиданный delivery_id retry bundle"
                )
            self.orchestrator._persist_bundle_metadata(retry_operation_id, delivery_id, build)
            retry_rows_by_index = {
                index: retry_rows[index] for index in range(len(retry_rows))
            }
            for index in sorted(published):
                context.set_artifact_status(
                    retry_rows_by_index[index].id, ArtifactStatus.VERIFIED
                )
            context.set_progress(current=len(retry_rows), total=len(retry_rows))
            if len(published) != len(retry_rows):
                raise OperationTaskFailure(
                    "export_partial_failure",
                    "Retry завершён с ошибками отдельных артефактов",
                )
            context.transition(OperationStatus.COMPLETED)
            completed = True
        finally:
            if not completed:
                self.orchestrator._cleanup_helm_root(helm_root)
            else:
                try:
                    self.orchestrator._cleanup_helm_root(helm_root)
                except Exception:
                    logger.exception("retry post-completion Helm cleanup failed")

    async def _retry_single(
        self,
        context: OperationContext,
        source_row: ArtifactResult,
        retry_row: ArtifactResult,
        workspace: Path,
        helm_root: Path,
        harbor_profile_id: str | None,
    ) -> bool:
        item = self._resolved_from_row(source_row)
        context.set_artifact_status(retry_row.id, ArtifactStatus.RUNNING)
        try:
            await self.orchestrator._materialize_and_publish(
                context,
                item,
                artifact_id=retry_row.id,
                operation_workspace=workspace,
                helm_root=helm_root,
                harbor_profile_id=harbor_profile_id,
            )
        except Exception as exc:  # noqa: BLE001 - typed failure reported below
            code = getattr(exc, "code", "export_artifact_internal_error")
            message = getattr(exc, "message", "Ошибка повторной обработки артефакта")
            context.set_artifact_status(
                retry_row.id,
                ArtifactStatus.FAILED,
                error_code=code,
                error_message=message,
            )
            return False
        return True

    async def _reuse_payload(
        self,
        context: OperationContext,
        source_row: ArtifactResult,
        retry_row: ArtifactResult,
    ) -> bool:
        if source_row.status not in {ArtifactStatus.READY, ArtifactStatus.VERIFIED}:
            return False
        source_payload = resolve_staged_payload(self.settings, self.orchestrator, source_row)
        if source_payload is None or source_row.payload_checksum is None:
            return False
        if not await asyncio.to_thread(self._payload_exists, source_payload):
            return False
        checksum, size = await asyncio.to_thread(
            ExportOrchestrator._payload_evidence, source_payload
        )
        if checksum != source_row.payload_checksum:
            logger.warning(
                "staged export payload checksum mismatch; retry will refetch",
                extra={
                    "operation_id": source_row.operation_id,
                    "artifact_id": source_row.id,
                },
            )
            return False
        # Copy the verified source payload into the retry operation workspace so
        # the retry bundle references a payload under its own operation and the
        # source evidence stays intact for its own history.
        payload_path = self._copy_payload_into_workspace(
            context, source_payload, retry_row.id
        )
        context.set_artifact_status(retry_row.id, ArtifactStatus.RUNNING)
        context.set_artifact_status(
            retry_row.id,
            ArtifactStatus.READY,
            payload_path=payload_path,
            payload_checksum=checksum,
            payload_size=size,
        )
        return True

    @staticmethod
    def _payload_exists(path: Path) -> bool:
        return path.is_dir() or path.is_file()

    def _copy_payload_into_workspace(
        self, context: OperationContext, source: Path, artifact_id: int
    ) -> str:
        workspace = context.workspace()
        if source.is_dir():
            rel = f"payload/artifact-{artifact_id}"
            destination = workspace / rel
            temporary = destination.with_name(destination.name + ".part")
            if temporary.exists():
                shutil.rmtree(temporary)
            shutil.copytree(source, temporary, symlinks=False)
            os.replace(temporary, destination)
        else:
            rel = f"payload/artifact-{artifact_id}.tgz"
            destination = workspace / rel
            temporary = destination.with_name(destination.name + ".part")
            shutil.copyfile(source, temporary)
            os.replace(temporary, destination)
        return rel

    def _input_from_staging(
        self, context: OperationContext, retry_artifact_id: int
    ) -> PackageArtifactInput:
        with self.session_factory() as session:
            retry_row = session.get(ArtifactResult, retry_artifact_id)
            if retry_row is None or retry_row.payload_path is None:
                raise OperationTaskFailure(
                    "export_retry_state_invalid", "Payload retry-артефакта не опубликован"
                )
            payload_path = retry_row.payload_path
            artifact_type = retry_row.artifact_type
            repository = retry_row.repository
            name = retry_row.name
            version = retry_row.version
            reference = retry_row.reference
            source_digest = retry_row.source_digest
        payload = context.workspace() / payload_path
        if artifact_type == "helm-chart":
            return HelmChartPackageInput(
                repository=repository,
                name=name or "",
                version=version or reference or "",
                source_digest=source_digest,
                source_path=payload,
                payload_path=f"charts/{retry_artifact_id}.tgz",
            )
        return ContainerImagePackageInput(
            repository=repository,
            reference=reference or "",
            source_digest=source_digest or "",
            source_path=payload,
            payload_path=f"images/{retry_artifact_id}",
        )

    @staticmethod
    def _assert_no_pending_retry_rows(
        context: OperationContext, retry_rows: list[ArtifactResult], published: set[int]
    ) -> None:
        for index, row in enumerate(retry_rows):
            if index in published:
                continue
            if row.status is ArtifactStatus.PENDING:
                context.set_artifact_status(
                    row.id,
                    ArtifactStatus.FAILED,
                    error_code="export_retry_unavailable",
                    error_message="Исходный payload недоступен для повторного использования",
                )

    @staticmethod
    def _resolved_from_row(row: ArtifactResult) -> ResolvedExportArtifact:
        if row.artifact_type == "helm-chart":
            return ResolvedExportArtifact(
                kind=ArtifactKind.HELM_CHART,
                project=None,
                repository=row.repository,
                reference=row.version or row.reference or "",
                digest=row.source_digest or "",
                size_bytes=row.size_bytes,
            )
        return ResolvedExportArtifact(
            kind=ArtifactKind.CONTAINER_IMAGE,
            project=None,
            repository=row.repository,
            reference=row.reference or "",
            digest=row.source_digest or "",
            size_bytes=row.size_bytes,
        )
