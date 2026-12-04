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
    ContainerImagePackageInput,
    HelmChartPackageInput,
    PackageArtifactInput,
)
from app.services.export_orchestrator import ExportOrchestrator
from app.services.export_selection import (
    ExportSelectionResolutionError,
    ResolvedExportArtifact,
)
from app.services.operation_manager import (
    OperationContext,
    OperationManager,
    OperationManagerError,
    OperationTaskFailure,
)

logger = logging.getLogger(__name__)

# Retry is allowed only for operations that already ran once and stopped.
_RETRYABLE_STATUSES = {OperationStatus.FAILED, OperationStatus.COMPLETED}

# Error codes that a manual retry can plausibly fix (transient transport /
# backend infrastructure). Permanent failures (401/403/404, digest mismatch,
# TLS trust, conflicts, unsupported artifact) are NOT retryable: repeating
# them cannot succeed and would hide the need for a new explicit selection.
_RETRYABLE_ERROR_CODES = frozenset(
    {
        "harbor_unavailable",
        "harbor_rate_limited",
        "harbor_invalid_response",
        "harbor_error",
        "nexus_unavailable",
        "nexus_timeout",
        "nexus_error",
        "helm_index_unavailable",
        "helm_command_failed",
        "helm_timeout",
        "helm_unavailable",
        "registry_inspection_failed",
        "skopeo_command_failed",
        "skopeo_timeout",
        "skopeo_unavailable",
        "regctl_command_failed",
        "regctl_timeout",
        "regctl_registry_connect_timeout",
        "regctl_registry_connection_failed",
        "export_artifact_internal_error",
        "export_partial_failure",
        "operation_interrupted_restart",
        "operation_interrupted_shutdown",
    }
)

# Never offer a retry for these: they signal a selection/decision problem.
_PERMANENT_ERROR_CODES = frozenset(
    {
        "export_source_changed",
        "export_artifact_kind_changed",
        "export_source_not_found",
        "export_artifact_unsupported",
        "harbor_auth_failed",
        "harbor_forbidden",
        "harbor_tls_failed",
        "harbor_profile_not_found",
        "harbor_profile_disabled",
        "harbor_profile_changed",
        "nexus_forbidden",
        "nexus_auth_failed",
        "nexus_tls_failed",
        "regctl_auth_failed",
        "regctl_tls_failed",
        "regctl_digest_mismatch",
        "helm_forbidden",
        "export_aborted",
        "export_all_artifacts_failed",
    }
)


def is_retryable_artifact(artifact: ArtifactResult) -> bool:
    """True when a manual per-artifact retry may plausibly succeed."""
    if artifact.status is not ArtifactStatus.FAILED:
        return False
    code = artifact.error_code
    if code in _PERMANENT_ERROR_CODES:
        return False
    if code is not None and code in _RETRYABLE_ERROR_CODES:
        return True
    # Unknown codes default to NOT retryable so an unclassified/permanent
    # failure cannot be replayed silently.
    return False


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
    delivery_id: str


@dataclass(frozen=True, slots=True)
class _RowSnapshot:
    source_digest: str | None
    status: ArtifactStatus
    payload_path: str | None
    payload_checksum: str | None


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

    The retry runs in the *same* export operation and delivery: successful
    payloads are reused from operation-scoped staging after their recorded
    checksum is re-verified, and only the selected artifact is re-materialized.
    Only the bundle/package metadata is re-published (ADR-010 §6, #637/#638).

    Invariants (ADR-010 §6):

    * the SOURCE digest is re-checked before retry; drift raises a typed error
      and requires a new explicit selection instead of silently updating it;
    * successful payloads are never re-fetched or overwritten;
    * the previous ready bundle is only replaced after the new one publishes;
    * repeating a retry on the same operation is safe: the operation row is
      claimed atomically and no duplicate artifacts are created.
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

    def prepare(self, operation_id: int, artifact_id: int) -> ExportRetryResult:
        """Validate a retry request without mutating state (used by typed errors)."""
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
            if not is_retryable_artifact(artifact):
                raise ExportRetryError(
                    "export_artifact_not_retryable",
                    "Ошибку этого артефакта нельзя исправить повторным retry; "
                    "требуется новое явное действие",
                )
            return ExportRetryResult(
                operation_id=operation_id,
                retried_artifact_id=artifact_id,
                delivery_id=operation.delivery_id or "",
            )

    async def retry(
        self, operation_id: int, artifact_id: int, *, actor_username: str
    ) -> ExportRetryResult:
        prepared = self.prepare(operation_id, artifact_id)
        self._assert_no_retry_running(operation_id, artifact_id)

        # Source drift must be detected before the operation is re-opened.
        await asyncio.to_thread(self._assert_source_unchanged, operation_id, artifact_id)
        # Successful siblings must have intact persisted staging; otherwise the
        # new bundle would silently drop them.
        await asyncio.to_thread(self._assert_staging_usable, operation_id, artifact_id)

        async def worker(context: OperationContext) -> None:
            await self._run_retry(
                context,
                operation_id=operation_id,
                artifact_id=artifact_id,
                actor_username=actor_username,
            )

        try:
            # submit() claims the terminal operation atomically (the same
            # CAS guard as a fresh export) and reopens it in place, so two
            # concurrent retries of the same operation cannot both win.
            self.operation_manager.submit(
                operation_id, worker, retry_from=tuple(_RETRYABLE_STATUSES)
            )
        except OperationManagerError as exc:
            if exc.code == "operation_terminal":
                raise ExportRetryError(
                    "export_retry_in_progress",
                    "По этой export-операции уже выполняется retry",
                ) from exc
            if exc.code == "operation_worker_already_running":
                raise ExportRetryError(
                    "export_retry_in_progress", exc.message
                ) from exc
            raise ExportRetryError(exc.code, exc.message) from exc
        return prepared

    def _assert_no_retry_running(self, operation_id: int, artifact_id: int) -> None:
        with self.session_factory() as session:
            operation = session.get(Operation, operation_id)
            if operation is None:
                raise ExportRetryError(
                    "export_operation_not_found", "Export-операция не найдена"
                )
            if operation.worker_token:
                raise ExportRetryError(
                    "export_retry_in_progress",
                    "По этой export-операции уже выполняется retry",
                )
            artifact = session.get(ArtifactResult, artifact_id)
            if artifact is not None and artifact.status is ArtifactStatus.RUNNING:
                raise ExportRetryError(
                    "export_retry_in_progress",
                    "Артефакт уже повторно обрабатывается",
                )

    def _assert_source_unchanged(self, operation_id: int, artifact_id: int) -> None:
        """Re-read the SOURCE artifact and require the same pinned digest.

        Any drift (digest change, kind change, missing artifact) aborts the
        retry with a typed error *before* the operation is re-opened. The
        pinned digest is never updated silently: the operator must start a new
        export with an explicit new selection.
        """
        with self.session_factory() as session:
            operation = session.get(Operation, operation_id)
            if operation is None:
                raise ExportRetryError(
                    "export_operation_not_found", "Export-операция не найдена"
                )
            artifact = session.get(ArtifactResult, artifact_id)
            if artifact is None or artifact.operation_id != operation_id:
                raise ExportRetryError(
                    "export_artifact_not_found", "Артефакт export-операции не найден"
                )
            profile_id = operation.harbor_profile_id
            profile = self.orchestrator._profile_snapshot(profile_id)
            selection = self.orchestrator.resolve_artifact_selection(
                operation_id, artifact, profile
            )

        try:
            resolved = self.orchestrator.preview(
                (selection,), harbor_profile_id=profile_id
            )
        except ExportSelectionResolutionError as exc:  # pragma: no cover - preview wraps
            raise ExportRetryError(exc.code, exc.message) from exc
        except Exception as exc:  # noqa: BLE001 - orchestrator error carries code/message
            code = getattr(exc, "code", None)
            if code is None:
                raise
            raise ExportRetryError(code, getattr(exc, "message", str(exc))) from exc
        actual = resolved[0]
        if actual.digest != selection.digest:
            raise ExportRetryError(
                "export_source_changed",
                "SOURCE artifact digest изменился; digest не обновляется молча — "
                "требуется новый явный export с новым подтверждением",
            )
        if actual.kind is not selection.kind:
            raise ExportRetryError(
                "export_artifact_kind_changed",
                "Тип SOURCE artifact изменился; требуется новое явное действие",
            )

    def _assert_staging_usable(self, operation_id: int, artifact_id: int) -> None:
        """Verify every successful sibling payload is still reusable.

        Retry must not replace a complete bundle with one that silently omits a
        previously successful artifact. If a sibling's persisted staging is gone
        or its checksum drifted, retry is refused and a new export is required.
        """
        with self.session_factory() as session:
            operation = session.get(Operation, operation_id)
            if operation is None:
                raise ExportRetryError(
                    "export_operation_not_found", "Export-операция не найдена"
                )
            rows = sorted(operation.artifacts, key=lambda item: item.id)
            snapshots = [
                (
                    row.id,
                    row.status,
                    row.payload_path,
                    row.payload_checksum,
                )
                for row in rows
                if row.id != artifact_id
            ]
        for row_id, status, payload_path, checksum in snapshots:
            if status not in {ArtifactStatus.READY, ArtifactStatus.VERIFIED}:
                continue
            payload = self.orchestrator.resolve_payload_path(operation_id, payload_path)
            if payload is None or checksum is None:
                raise self._staging_error(row_id)
            if not payload.exists() or payload.is_symlink():
                raise self._staging_error(row_id)
            actual, _size = ExportOrchestrator._payload_evidence(payload)
            if actual != checksum:
                raise self._staging_error(row_id)

    @staticmethod
    def _staging_error(artifact_id: int) -> ExportRetryError:
        logger.warning(
            "retry staging unavailable for sibling artifact",
            extra={"artifact_id": artifact_id},
        )
        return ExportRetryError(
            "export_retry_staging_unavailable",
            "Staging ранее успешного артефакта недоступен; требуется новый export",
        )

    async def _run_retry(
        self,
        context: OperationContext,
        *,
        operation_id: int,
        artifact_id: int,
        actor_username: str,
    ) -> None:
        self.orchestrator._require_source_contour()
        context.transition(OperationStatus.RUNNING)
        workspace = context.workspace()
        helm_root = self.orchestrator._prepare_helm_root(operation_id)
        delivery_id = ""
        completed = False
        try:
            with self.session_factory() as session:
                operation = session.get(Operation, operation_id)
                if operation is None:
                    raise OperationTaskFailure(
                        "export_retry_state_invalid", "Retry state операции потерян"
                    )
                rows = sorted(operation.artifacts, key=lambda item: item.id)
                snapshots = {
                    row.id: _RowSnapshot(
                        source_digest=row.source_digest,
                        status=row.status,
                        payload_path=row.payload_path,
                        payload_checksum=row.payload_checksum,
                    )
                    for row in rows
                }
                harbor_profile_id = operation.harbor_profile_id
                delivery_id = operation.delivery_id or ""

            target_row = next((row for row in rows if row.id == artifact_id), None)
            if target_row is None:
                raise OperationTaskFailure(
                    "export_artifact_not_found", "Артефакт не принадлежит операции"
                )
            if not is_retryable_artifact(target_row):
                # Terminal artefact stayed failed; cannot be retried.
                raise OperationTaskFailure(
                    "export_artifact_not_retryable",
                    "Ошибку этого артефакта нельзя исправить повторным retry",
                )

            # Re-materialize only the selected artifact into its workspace.
            staged: dict[int, PackageArtifactInput] = {}
            for row in rows:
                context.raise_if_cancelled()
                snapshot = snapshots[row.id]
                if row.id == artifact_id:
                    staged[row.id] = await self._retry_single(
                        context, row, workspace, helm_root, harbor_profile_id
                    )
                    continue
                if snapshot.status in {ArtifactStatus.READY, ArtifactStatus.VERIFIED}:
                    payload = await self._reuse_payload(context, row, snapshot, workspace)
                    if payload is None:
                        # Verified by the pre-flight check; a concurrent removal
                        # mid-retry must not silently shrink the bundle.
                        raise OperationTaskFailure(
                            "export_retry_staging_unavailable",
                            "Staging ранее успешного артефакта недоступен; "
                            "требуется новый export",
                        )
                    staged[row.id] = self._package_input(row, payload)

            if artifact_id not in staged:
                raise OperationTaskFailure(
                    "export_retry_artifact_failed",
                    "Повторная обработка артефакта не удалась",
                )

            ordered = [row for row in rows if row.id in staged]
            package_inputs = [staged[row.id] for row in ordered]

            context.transition(OperationStatus.PACKAGING)
            source_profile = self.orchestrator._assert_operation_profile(
                operation_id, harbor_profile_id or ""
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
            # Publish the replacement bundle under the same delivery lineage
            # only after the ready bundle of the previous attempt has been
            # removed; if the new build fails the operation keeps signalling
            # that no ready bundle exists rather than pointing at a stale one.
            previous_archive, previous_sidecar = self.orchestrator._delivery_paths(
                delivery_id
            )
            if previous_archive.exists() or previous_sidecar.exists():
                self.orchestrator._cleanup_published_delivery(delivery_id)
            build = await self.orchestrator._build_bundle_cancellation_safe(
                source=source,
                created_by=actor_username,
                artifacts=tuple(package_inputs),
                delivery_id=delivery_id,
                comment=f"Per-artifact retry of export #{operation_id}",
                media_types=tuple(None for _ in package_inputs),
            )

            context.transition(OperationStatus.VERIFYING)
            if build.manifest.delivery_id != delivery_id:
                raise OperationTaskFailure(
                    "export_delivery_mismatch", "Неожиданный delivery_id retry bundle"
                )
            # Publish new bundle metadata only after the new archive and its
            # readiness sidecar were built atomically; the previous ready bundle
            # is not deleted before this point.
            self.orchestrator._persist_bundle_metadata(operation_id, delivery_id, build)
            for row in ordered:
                stored_path = self.orchestrator._workspace_relative(
                    context, staged[row.id].source_path
                )
                checksum, size = await asyncio.to_thread(
                    ExportOrchestrator._payload_evidence,
                    context.workspace() / stored_path,
                )
                self.operation_manager.apply_retry_artifact(
                    context,
                    row.id,
                    status=ArtifactStatus.VERIFIED,
                    payload_path=stored_path,
                    payload_checksum=checksum,
                    payload_size=size,
                    target_digest=snapshots[row.id].source_digest,
                )
            if len(ordered) != len(rows):
                raise OperationTaskFailure(
                    "export_partial_failure",
                    "Retry завершён с ошибками отдельных артефактов",
                )
            context.set_progress(current=len(ordered), total=len(rows))
            context.transition(OperationStatus.COMPLETED)
            completed = True
        finally:
            try:
                self.orchestrator._cleanup_helm_root(helm_root)
            except Exception:
                logger.exception("retry Helm cleanup failed")
            if not completed:
                logger.info(
                    "export artifact retry did not complete",
                    extra={"operation_id": operation_id, "artifact_id": artifact_id},
                )

    async def _retry_single(
        self,
        context: OperationContext,
        row: ArtifactResult,
        workspace: Path,
        helm_root: Path,
        harbor_profile_id: str | None,
    ) -> PackageArtifactInput:
        item = self._resolved_from_row(row)
        self._begin_attempt(context, row.id)
        try:
            return await self.orchestrator._materialize_and_publish(
                context,
                item,
                artifact_id=row.id,
                operation_workspace=workspace,
                helm_root=helm_root,
                harbor_profile_id=harbor_profile_id,
            )
        except Exception as exc:  # noqa: BLE001 - typed failure reported below
            code = getattr(exc, "code", "export_artifact_internal_error")
            message = getattr(exc, "message", "Ошибка повторной обработки артефакта")
            self._record_failure(row.id, code, message)
            raise OperationTaskFailure(code, message) from exc

    @staticmethod
    def _begin_attempt(context: OperationContext, artifact_id: int) -> None:
        """Re-open the failed artifact for exactly one retry attempt.

        PENDING -> RUNNING starts the counted attempt atomically (``attempts``
        is incremented and the previous error cleared) so the retry can stage
        and publish a new payload on the stable artifact row without creating a
        duplicate artifact. Only the selected artifact is touched.
        """
        try:
            context.reset_artifact_for_retry(artifact_id)
            context.set_artifact_status(artifact_id, ArtifactStatus.RUNNING)
        except OperationManagerError as exc:
            raise OperationTaskFailure(exc.code, exc.message) from exc

    def _record_failure(self, artifact_id: int, code: str, message: str) -> None:
        with self.session_factory() as session:
            artifact = session.get(ArtifactResult, artifact_id)
            if artifact is None:
                return
            artifact.status = ArtifactStatus.FAILED
            artifact.error_code = code
            artifact.error_message = message
            session.commit()

    async def _reuse_payload(
        self,
        context: OperationContext,
        row: ArtifactResult,
        snapshot: _RowSnapshot,
        workspace: Path,
    ) -> Path | None:
        """Copy a verified, checksum-matched sibling payload into the workspace.

        The successful payload is never re-fetched: it is reused from the
        operation-scoped staging only when its recorded checksum still matches.
        A checksum mismatch is treated as unavailable staging (the caller
        refuses silently dropping it).
        """
        source_payload = self.orchestrator.resolve_payload_path(
            row.operation_id, snapshot.payload_path
        )
        if source_payload is None or snapshot.payload_checksum is None:
            return None
        if not await asyncio.to_thread(self._payload_exists, source_payload):
            return None
        checksum, _size = await asyncio.to_thread(
            ExportOrchestrator._payload_evidence, source_payload
        )
        if checksum != snapshot.payload_checksum:
            logger.warning(
                "staged export payload checksum mismatch; retry staging unavailable",
                extra={"operation_id": row.operation_id, "artifact_id": row.id},
            )
            return None
        return self._copy_payload_into_workspace(context, source_payload, row.id)

    @staticmethod
    def _payload_exists(path: Path) -> bool:
        return path.is_dir() or path.is_file()

    def _copy_payload_into_workspace(
        self, context: OperationContext, source: Path, artifact_id: int
    ) -> Path:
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
        return workspace / rel

    @staticmethod
    def _package_input(row: ArtifactResult, payload: Path) -> PackageArtifactInput:
        if row.artifact_type == "helm-chart":
            return HelmChartPackageInput(
                repository=row.repository,
                name=row.name or "",
                version=row.version or row.reference or "",
                source_digest=row.source_digest,
                source_path=payload,
                payload_path=f"charts/{row.id}.tgz",
            )
        return ContainerImagePackageInput(
            repository=row.repository,
            reference=row.reference or "",
            source_digest=row.source_digest or "",
            source_path=payload,
            payload_path=f"images/{row.id}",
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
