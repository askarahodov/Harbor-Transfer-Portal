from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy.orm import Session, sessionmaker

from app.config import PortalContour, Settings
from app.db.models import ArtifactResult, Operation
from app.db.repositories import AuditEventRepository
from app.domain.artifacts import ArtifactKind
from app.domain.bundle import ArtifactStatus, BundleSource, OperationStatus, OperationType
from app.schemas.exports import ExportArtifactSelection
from app.services.bundle_package_service import (
    BundleBuildResult,
    BundlePackageError,
    BundlePackageService,
    ContainerImagePackageInput,
    PackageArtifactInput,
)
from app.services.export_artifact_materializer import ExportArtifactMaterializer
from app.services.export_selection import (
    ExportSelectionResolutionError,
    ResolvedExportArtifact,
    resolve_export_selection,
)
from app.services.harbor_client import HarborClient
from app.services.harbor_profile_runtime import harbor_profile_boundary
from app.services.harbor_profiles import HarborProfile, HarborProfileService
from app.services.harbor_settings import HarborSettingsError
from app.services.helm_oci_service import HelmOciService, HelmServiceError
from app.services.nexus_helm_http import NexusHelmAdapter, NexusHelmHttpError
from app.services.nexus_service import NexusServiceError
from app.services.operation_manager import (
    OperationArtifactSpec,
    OperationContext,
    OperationManager,
    OperationManagerError,
    OperationTaskFailure,
)
from app.services.registry_client import RegistryClient, create_registry_client
from app.services.skopeo_service import ImageReference, SkopeoService, SkopeoServiceError

logger = logging.getLogger(__name__)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ExportOrchestrationError(Exception):
    code: str
    message: str

    def __str__(self) -> str:
        return self.message


@dataclass(frozen=True, slots=True)
class ExportStartResult:
    operation_id: int
    delivery_id: str


@dataclass(frozen=True, slots=True)
class ExportBundleMetadata:
    operation_id: int
    delivery_id: str
    archive_path: Path
    archive_size: int
    sha256: str


RegistryClientFactory = Callable[[Session, str | None], "RegistryClient"]
PackageFactory = Callable[[], BundlePackageService]


class ExportOrchestrator:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        operation_manager: OperationManager,
        *,
        harbor_client_factory: Callable[[], HarborClient] | None = None,
        skopeo_factory: Callable[[Session], SkopeoService] | None = None,
        helm_factory: Callable[[Session], HelmOciService] | None = None,
        registry_client_factory: RegistryClientFactory | None = None,
        package_factory: PackageFactory | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.settings = settings
        self.operation_manager = operation_manager
        self.harbor_client_factory = harbor_client_factory
        self._registry_client_factory = registry_client_factory
        self.package_factory = package_factory
        self.artifact_materializer = ExportArtifactMaterializer(
            session_factory,
            settings,
            skopeo_factory=skopeo_factory,
            helm_factory=helm_factory,
            registry_client_factory=registry_client_factory,
        )

    def preview(
        self,
        selections: Sequence[ExportArtifactSelection],
        *,
        harbor_profile_id: str | None = None,
    ) -> tuple[ResolvedExportArtifact, ...]:
        self._require_source_contour()
        profile = self._profile_snapshot(harbor_profile_id)
        if profile.registry_type == "nexus":
            return self._preview_nexus(selections, profile)
        if any(selection.project is None for selection in selections):
            raise ExportOrchestrationError(
                "export_selection_invalid", "Harbor требует явный project для каждого артефакта",
            )

        client = self._build_harbor_client(profile.id)
        try:
            return tuple(resolve_export_selection(client, selection) for selection in selections)
        except ExportSelectionResolutionError as exc:
            raise ExportOrchestrationError(exc.code, exc.message) from exc
        finally:
            client.close()

    def _preview_nexus(
        self,
        selections: Sequence[ExportArtifactSelection],
        profile: HarborProfile,
    ) -> tuple[ResolvedExportArtifact, ...]:
        """Inspect exact Nexus references without invoking Harbor REST endpoints."""
        if profile.nexus_format == "helm" and any(
            selection.kind is not ArtifactKind.HELM_CHART for selection in selections
        ):
            raise ExportOrchestrationError(
                "export_artifact_unsupported",
                "Helm HTTP профиль разрешает только Helm charts, не Docker images",
            )

        async def inspect() -> tuple[ResolvedExportArtifact, ...]:
            with self.session_factory() as session:
                # Classic Helm HTTP is independent from the Docker v2
                # connector; do not construct Docker credentials/client for
                # a Helm-only SOURCE export.
                client: RegistryClient | None = None
                results: list[ResolvedExportArtifact] = []
                for selection in selections:
                    if selection.kind is ArtifactKind.HELM_CHART:
                        helm = NexusHelmAdapter(session, self.settings, profile.id)
                        if selection.project is None:
                            raise ExportOrchestrationError(
                                "export_selection_invalid", "Helm HTTP требует имя repository",
                            )
                        catalog = await helm.client.list_charts(selection.project)
                        if not catalog.available:
                            raise ExportOrchestrationError(
                                catalog.code or "helm_index_unavailable",
                                catalog.message or "Helm index.yaml недоступен",
                            )
                        match = next(
                            (
                                v for v in catalog.items
                                if v.name == selection.repository
                                and v.version == selection.reference
                            ),
                            None,
                        )
                        if match is None:
                            raise ExportOrchestrationError(
                                "export_source_not_found", "Helm chart/version не найден",
                            )
                        if "sha256:" + match.digest != selection.digest:
                            raise ExportOrchestrationError(
                                "export_source_changed", "SOURCE Helm digest изменился",
                            )
                        results.append(ResolvedExportArtifact(
                            kind=ArtifactKind.HELM_CHART,
                            project=selection.project,
                            repository=selection.repository,
                            reference=selection.reference,
                            digest=selection.digest,
                            size_bytes=None,
                        ))
                        continue
                    if selection.kind is not ArtifactKind.CONTAINER_IMAGE:
                        raise ExportOrchestrationError(
                            "export_artifact_unsupported", "Неподдерживаемый SOURCE artifact",
                        )
                    # Nexus Docker selection is the exact Registry v2 image
                    # path, not a Harbor project + repository pair. A REST
                    # Search row's repository identifies the physical group
                    # member and must NEVER be prefixed to the Docker image.
                    # Reject ambiguous legacy shape instead of guessing: a
                    # namespace is part of selection.repository itself.
                    if selection.project is not None:
                        raise ExportOrchestrationError(
                            "export_selection_invalid",
                            "Для Nexus Docker укажите полный путь image в repository "
                            "и project=null (имя Nexus member — не Docker namespace)",
                        )
                    image = ImageReference(
                        repository=selection.repository,
                        reference=selection.reference,
                    )
                    if client is None:
                        client = (
                            self._registry_client_factory(session, profile.id)
                            if self._registry_client_factory is not None
                            else create_registry_client(
                                "nexus", session, self.settings, profile_id=profile.id
                            )
                        )
                    inspected = await client.inspect_image(image)
                    if inspected.digest != selection.digest:
                        raise ExportOrchestrationError(
                            "export_source_changed",
                            "SOURCE artifact digest изменился после выбора",
                        )
                    results.append(
                        ResolvedExportArtifact(
                            kind=ArtifactKind.CONTAINER_IMAGE,
                            project=None,
                            repository=image.repository,
                            reference=selection.reference,
                            digest=inspected.digest,
                            size_bytes=None,
                            media_type=inspected.media_type,
                        )
                    )
                return tuple(results)

        try:
            return asyncio.run(inspect())
        except NexusHelmHttpError as exc:
            raise ExportOrchestrationError(exc.code, exc.message) from exc
        except HelmServiceError as exc:
            raise ExportOrchestrationError(exc.code, exc.message) from exc
        except NexusServiceError as exc:
            # NexusService emits sanitized, stable codes; preserve missing-tag diagnostics.
            raise ExportOrchestrationError(exc.code, exc.message) from exc
        except SkopeoServiceError as exc:
            raise ExportOrchestrationError(
                "registry_inspection_failed",
                "Не удалось проверить SOURCE Docker image в Nexus",
            ) from exc

    async def start_export(
        self,
        selections: Sequence[ExportArtifactSelection],
        *,
        actor_user_id: int,
        actor_username: str,
        comment: str | None,
        harbor_profile_id: str | None = None,
    ) -> ExportStartResult:
        self._require_source_contour()
        harbor_profile_id = harbor_profile_id.strip() if harbor_profile_id is not None else None
        selection_snapshot = tuple(selections)
        resolved, operation_id, delivery_id, artifact_ids = await asyncio.to_thread(
            self._prepare_export_operation,
            selection_snapshot,
            actor_user_id,
            actor_username,
            comment,
            harbor_profile_id,
        )
        persisted = self.operation_manager.get_operation(operation_id)
        if persisted is None or persisted.harbor_profile_id is None:
            raise ExportOrchestrationError(
                "harbor_profile_binding_invalid",
                "Export operation не содержит Harbor profile binding",
            )
        bound_profile_id = persisted.harbor_profile_id

        async def worker(context: OperationContext) -> None:
            try:
                await self._run_export(
                    context,
                    resolved=resolved,
                    artifact_ids=artifact_ids,
                    delivery_id=delivery_id,
                    actor_username=actor_username,
                    comment=comment,
                    harbor_profile_id=bound_profile_id,
                )
            except (
                ExportOrchestrationError,
                HarborSettingsError,
                NexusServiceError,
                NexusHelmHttpError,
                OperationTaskFailure,
            ) as exc:
                # Only a bundle-level failure reaches here (per-artifact
                # failures are contained inside _run_export and never abort the
                # operation). Published payloads stay in staging for retry.
                self._abort_unfinished_artifacts(context, artifact_ids)
                if exc.code != "export_partial_failure":
                    # A partial failure keeps the published bundle + metadata so
                    # the surviving payloads remain downloadable/retryable.
                    self._clear_bundle_metadata(context.operation_id)
                    self._cleanup_published_delivery(delivery_id)
                raise OperationTaskFailure(exc.code, exc.message) from exc
            except Exception:
                # Unexpected exception text may contain a secret: OperationManager
                # writes sanitized public failure information and logs traceback.
                self._abort_unfinished_artifacts(context, artifact_ids)
                self._clear_bundle_metadata(context.operation_id)
                self._cleanup_published_delivery(delivery_id)
                raise

        try:
            self.operation_manager.submit(operation_id, worker)
        except OperationManagerError as exc:
            raise ExportOrchestrationError(exc.code, exc.message) from exc
        return ExportStartResult(operation_id=operation_id, delivery_id=delivery_id)

    def _prepare_export_operation(
        self,
        selections: tuple[ExportArtifactSelection, ...],
        actor_user_id: int,
        actor_username: str,
        comment: str | None,
        harbor_profile_id: str | None,
    ) -> tuple[tuple[ResolvedExportArtifact, ...], int, str, tuple[int, ...]]:
        # Hold one profile boundary from SOURCE resolution through persisted operation
        # creation. Activation can proceed before this section or after the operation
        # becomes a blocker, never between preview and mutation ownership.
        with harbor_profile_boundary():
            profile = self._profile_snapshot(harbor_profile_id)
            resolved = self.preview(selections, harbor_profile_id=profile.id)
            estimated_bytes = sum(item.size_bytes or 0 for item in resolved)
            try:
                self.operation_manager.require_disk(estimated_bytes)
            except OperationTaskFailure as exc:
                raise ExportOrchestrationError(exc.code, exc.message) from exc

            delivery_id = self._package_service().allocate_delivery_id()
            operation_id = self.operation_manager.create_operation(
                operation_type=OperationType.EXPORT,
                actor_user_id=actor_user_id,
                actor_username=actor_username,
                comment=comment,
                delivery_id=delivery_id,
                harbor_profile_id=profile.id,
                harbor_profile_name=profile.name,
                harbor_profile_url=profile.url,
                artifacts=tuple(self._operation_spec(item) for item in resolved),
            )
            operation = self.operation_manager.get_operation(operation_id)
            if operation is None:
                raise ExportOrchestrationError(
                    "export_operation_create_failed",
                    "Не удалось загрузить созданную export-операцию",
                )
            ordered = sorted(operation.artifacts, key=lambda item: item.id)
            artifact_ids = tuple(artifact.id for artifact in ordered)
            if len(artifact_ids) != len(selections):
                raise ExportOrchestrationError(
                    "export_operation_create_failed",
                    "Количество persisted artifacts не совпадает с export selection",
                )
            return resolved, operation_id, delivery_id, artifact_ids

    def bundle_metadata(self, operation_id: int) -> ExportBundleMetadata:
        operation = self.operation_manager.get_operation(operation_id)
        if operation is None or operation.type is not OperationType.EXPORT:
            raise ExportOrchestrationError(
                "export_operation_not_found",
                "Export-операция не найдена",
            )
        if operation.status is not OperationStatus.COMPLETED or not operation.delivery_id:
            raise ExportOrchestrationError(
                "export_not_ready",
                "Export bundle ещё не готов к выдаче",
            )
        if (
            operation.bundle_filename is None
            or operation.bundle_sha256 is None
            or operation.bundle_size_bytes is None
        ):
            raise ExportOrchestrationError(
                "export_bundle_metadata_invalid",
                "У завершённой export-операции отсутствует bundle metadata",
            )

        expected_name = f"{operation.delivery_id}.htp.tar.gz"
        if operation.bundle_filename != expected_name:
            raise ExportOrchestrationError(
                "export_bundle_metadata_invalid",
                "Имя export bundle не соответствует delivery_id",
            )
        archive, sidecar = self._delivery_paths(operation.delivery_id)
        if (
            not archive.is_file()
            or archive.is_symlink()
            or not sidecar.is_file()
            or sidecar.is_symlink()
        ):
            if self._bundle_retention_expired(operation):
                raise ExportOrchestrationError(
                    "export_bundle_expired",
                    "Срок хранения export bundle истёк; история операции сохранена",
                )
            raise ExportOrchestrationError(
                "export_bundle_missing",
                "Готовый export bundle или его checksum sidecar отсутствует",
            )

        try:
            digest = self._sidecar_digest(sidecar, archive.name)
        except OperationTaskFailure as exc:
            raise ExportOrchestrationError(exc.code, exc.message) from exc
        archive_size = archive.stat().st_size
        if digest != operation.bundle_sha256 or archive_size != operation.bundle_size_bytes:
            raise ExportOrchestrationError(
                "export_bundle_metadata_invalid",
                "Файловая metadata export bundle не совпадает с persisted operation metadata",
            )
        return ExportBundleMetadata(
            operation_id=operation_id,
            delivery_id=operation.delivery_id,
            archive_path=archive,
            archive_size=archive_size,
            sha256=digest,
        )

    def _bundle_retention_expired(self, operation: Operation) -> bool:
        timestamp = operation.finished_at or operation.updated_at
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            timestamp = timestamp.replace(tzinfo=UTC)
        else:
            timestamp = timestamp.astimezone(UTC)
        cutoff = datetime.now(UTC) - timedelta(
            seconds=self.settings.export_bundle_retention_seconds
        )
        return timestamp <= cutoff

    async def _run_export(
        self,
        context: OperationContext,
        *,
        resolved: tuple[ResolvedExportArtifact, ...],
        artifact_ids: tuple[int, ...],
        delivery_id: str,
        actor_username: str,
        comment: str | None,
        harbor_profile_id: str,
    ) -> None:
        self._assert_operation_profile(context.operation_id, harbor_profile_id)
        context.transition(OperationStatus.VALIDATING)
        try:
            context.require_disk(sum(item.size_bytes or 0 for item in resolved))
        except OperationTaskFailure as exc:
            self._fail_artifacts(context, artifact_ids, exc.code, exc.message)
            raise

        context.transition(OperationStatus.RUNNING)
        workspace = context.workspace()
        helm_root = self._prepare_helm_root(context.operation_id)
        # Per-artifact partial success (ADR-010 §6, #637): a failing artifact is
        # isolated and the remaining artifacts still run. Successfully published
        # payloads stay in operation-scoped staging for per-artifact retry.
        artifact_ids_by_index: dict[int, int] = {
            index: artifact_id for index, artifact_id in enumerate(artifact_ids)
        }
        package_inputs: list[PackageArtifactInput] = []
        published_indices: list[int] = []
        completed = False
        try:
            for index, (artifact_id, item) in enumerate(zip(artifact_ids, resolved, strict=True)):
                context.raise_if_cancelled()
                context.set_artifact_status(artifact_id, ArtifactStatus.RUNNING)
                try:
                    package_input = await self._materialize_and_publish(
                        context,
                        item,
                        artifact_id=artifact_id,
                        operation_workspace=workspace,
                        helm_root=helm_root,
                        harbor_profile_id=harbor_profile_id,
                    )
                except (
                    SkopeoServiceError,
                    HelmServiceError,
                    NexusServiceError,
                    NexusHelmHttpError,
                    HarborSettingsError,
                    ExportOrchestrationError,
                    OperationTaskFailure,
                ) as exc:
                    context.set_artifact_status(
                        artifact_id,
                        ArtifactStatus.FAILED,
                        error_code=exc.code,
                        error_message=exc.message,
                    )
                    context.set_progress(current=index + 1, total=len(artifact_ids))
                    continue
                except Exception:
                    # Preserve the failed artifact's identity even for an unknown
                    # materializer exception. The traceback is restricted to server
                    # logs; never expose its message (which may contain secrets).
                    logger.exception(
                        "unexpected export artifact materialization failure artifact_id=%s",
                        artifact_id,
                        extra={"operation_id": context.operation_id, "artifact_id": artifact_id},
                    )
                    context.set_artifact_status(
                        artifact_id,
                        ArtifactStatus.FAILED,
                        error_code="export_artifact_internal_error",
                        error_message="Внутренняя ошибка обработки артефакта при экспорте",
                    )
                    context.set_progress(current=index + 1, total=len(artifact_ids))
                    continue
                package_inputs.append(package_input)
                published_indices.append(index)
                context.set_progress(current=index + 1, total=len(artifact_ids))

            if not package_inputs:
                self._fail_unpublished_artifacts(
                    context,
                    [
                        artifact_id
                        for index, artifact_id in enumerate(artifact_ids)
                        if index not in published_indices
                    ],
                )
                raise OperationTaskFailure(
                    "export_all_artifacts_failed",
                    "Ни один артефакт не был подготовлен; bundle не создан",
                )

            context.transition(OperationStatus.PACKAGING)
            source_profile = self._assert_operation_profile(context.operation_id, harbor_profile_id)
            source = BundleSource(
                contour="SOURCE",
                harbor=source_profile.url if source_profile.registry_type == "harbor" else None,
                registry_type=("nexus" if source_profile.registry_type == "nexus" else None),
                registry=(source_profile.url if source_profile.registry_type == "nexus" else None),
                portal_version=self.settings.app_version,
            )
            media_types = tuple(
                getattr(resolved[index], "media_type", None) for index in published_indices
            )
            try:
                build = await self._build_bundle_cancellation_safe(
                    source=source,
                    created_by=actor_username,
                    artifacts=tuple(package_inputs),
                    delivery_id=delivery_id,
                    comment=comment,
                    media_types=media_types,
                )
            except BundlePackageError as exc:
                self._cleanup_published_delivery(delivery_id)
                self._clear_bundle_metadata(context.operation_id)
                raise OperationTaskFailure(exc.code, exc.message) from exc

            try:
                context.raise_if_cancelled()
                context.transition(OperationStatus.VERIFYING)
                if build.manifest.delivery_id != delivery_id:
                    raise OperationTaskFailure(
                        "export_delivery_mismatch",
                        "Опубликованный bundle имеет неожиданный delivery_id",
                    )
                # Publish the bundle for the surviving payloads first. On a
                # bundle-level failure the metadata and files are rolled back.
                self._persist_bundle_metadata(context.operation_id, delivery_id, build)
                for index in published_indices:
                    context.set_artifact_status(
                        artifact_ids_by_index[index], ArtifactStatus.VERIFIED
                    )
                context.set_progress(current=len(artifact_ids), total=len(artifact_ids))
                failed = self._unpublished_count(context, artifact_ids, published_indices)
                if not failed:
                    context.transition(OperationStatus.COMPLETED)
                    completed = True
            except BaseException:
                self._clear_bundle_metadata(context.operation_id)
                self._cleanup_published_delivery(delivery_id)
                raise

            if self._unpublished_count(context, artifact_ids, published_indices):
                # The surviving bundle is already published and kept for
                # per-artifact retry; end as an explicit partial failure.
                raise OperationTaskFailure(
                    "export_partial_failure",
                    "Export завершён с ошибками отдельных артефактов; "
                    "bundle содержит только успешные payload",
                )
        finally:
            if completed:
                # The delivery is already terminal COMPLETED and published.
                # Best-effort temporary cleanup must never roll it back.
                try:
                    self._cleanup_helm_root(helm_root)
                except Exception:
                    logger.exception(
                        "export post-completion Helm workspace cleanup failed",
                        extra={"operation_id": context.operation_id},
                    )
                try:
                    context.cleanup_workspace()
                except Exception:
                    logger.exception(
                        "export post-completion operation workspace cleanup failed",
                        extra={"operation_id": context.operation_id},
                    )
            else:
                self._cleanup_helm_root(helm_root)

    @staticmethod
    def _fail_unpublished_artifacts(
        context: OperationContext, artifact_ids: Sequence[int]
    ) -> None:
        operation = context.manager.get_operation(context.operation_id)
        if operation is None:
            return
        by_id = {artifact.id: artifact for artifact in operation.artifacts}
        for artifact_id in artifact_ids:
            artifact = by_id.get(artifact_id)
            if artifact is None or artifact.status is not ArtifactStatus.PENDING:
                continue
            context.set_artifact_status(
                artifact_id,
                ArtifactStatus.FAILED,
                error_code="export_aborted",
                error_message="Export прерван до обработки артефакта",
            )

    @staticmethod
    def _unpublished_count(
        context: OperationContext,
        artifact_ids: Sequence[int],
        published_indices: Sequence[int],
    ) -> int:
        published = {artifact_ids[index] for index in published_indices}
        return sum(1 for artifact_id in artifact_ids if artifact_id not in published)

    async def _build_bundle_cancellation_safe(
        self,
        *,
        source: BundleSource,
        created_by: str,
        artifacts: tuple[PackageArtifactInput, ...],
        delivery_id: str,
        comment: str | None,
        media_types: tuple[str | None, ...] | None = None,
    ) -> BundleBuildResult:
        package_service = self._package_service()
        task = asyncio.create_task(
            asyncio.to_thread(
                package_service.build_bundle_unsigned_v2,
                source=source,
                created_by=created_by,
                artifacts=artifacts,
                delivery_id=delivery_id,
                comment=comment,
                media_types=media_types,
            )
        )
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                await task
            except Exception:
                pass
            self._cleanup_published_delivery(delivery_id)
            raise

    def _persist_bundle_metadata(
        self,
        operation_id: int,
        delivery_id: str,
        build: BundleBuildResult,
    ) -> None:
        expected_archive, expected_sidecar = self._delivery_paths(delivery_id)
        if (
            build.archive_path.resolve() != expected_archive
            or build.sidecar_path.resolve() != expected_sidecar
        ):
            raise OperationTaskFailure(
                "export_bundle_path_invalid",
                "BundlePackageService вернул путь вне ожидаемого delivery location",
            )
        sidecar_digest = self._sidecar_digest(expected_sidecar, expected_archive.name)
        if build.archive_sha256 != sidecar_digest:
            raise OperationTaskFailure(
                "export_bundle_metadata_invalid",
                "SHA-256 опубликованного bundle не совпадает с readiness sidecar",
            )
        if expected_archive.stat().st_size != build.archive_size:
            raise OperationTaskFailure(
                "export_bundle_metadata_invalid",
                "Размер опубликованного bundle изменился до фиксации metadata",
            )
        # Bundle v2 is unsigned: no handoff, signature or trust fingerprint.
        # A legacy signed handoff must never be published next to a v2 bundle.
        handoff = self.settings.bundle_outgoing_root.resolve() / (
            f"{delivery_id}.htp-handoff.json"
        )
        if handoff.exists() or handoff.is_symlink():
            raise OperationTaskFailure(
                "export_handoff_metadata_invalid",
                "Unsigned Bundle v2 не должен публиковать signed handoff",
            )
        with self.session_factory() as session:
            operation = session.get(Operation, operation_id)
            if operation is None:
                raise OperationTaskFailure(
                    "export_operation_not_found",
                    "Export-операция исчезла до фиксации bundle metadata",
                )
            operation.bundle_filename = expected_archive.name
            operation.bundle_sha256 = build.archive_sha256
            operation.bundle_size_bytes = build.archive_size
            # Legacy signing/handoff metadata columns are preserved as audit
            # history for older operations; new unsigned v2 exports leave them empty.
            AuditEventRepository(session).create_identity(
                actor_user_id=operation.actor_user_id,
                actor_username=operation.actor_username,
                event_type="export.bundle.published",
                result="published",
                metadata={
                    "operation_id": operation.id,
                    "delivery_id": delivery_id,
                    "bundle_format": "v2-unsigned",
                    "bundle_filename": expected_archive.name,
                    "bundle_sha256": build.archive_sha256,
                },
            )
            session.commit()

    def _clear_bundle_metadata(self, operation_id: int) -> None:
        with self.session_factory() as session:
            operation = session.get(Operation, operation_id)
            if operation is None:
                return
            operation.bundle_filename = None
            operation.bundle_sha256 = None
            operation.bundle_size_bytes = None
            session.commit()

    def _cleanup_published_delivery(self, delivery_id: str) -> None:
        archive, sidecar = self._delivery_paths(delivery_id)
        handoff = self.settings.bundle_outgoing_root.resolve() / (f"{delivery_id}.htp-handoff.json")
        handoff.unlink(missing_ok=True)
        sidecar.unlink(missing_ok=True)
        archive.unlink(missing_ok=True)

    def _delivery_paths(self, delivery_id: str) -> tuple[Path, Path]:
        root = self.settings.bundle_outgoing_root.resolve()
        archive = (root / f"{delivery_id}.htp.tar.gz").resolve()
        sidecar = (root / f"{delivery_id}.htp.tar.gz.sha256").resolve()
        try:
            archive.relative_to(root)
            sidecar.relative_to(root)
        except ValueError as exc:
            raise OperationTaskFailure(
                "export_bundle_path_invalid",
                "Путь export bundle вышел за разрешённый outgoing root",
            ) from exc
        return archive, sidecar

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _sidecar_digest(sidecar: Path, archive_name: str) -> str:
        try:
            text = sidecar.read_text(encoding="utf-8")
        except OSError as exc:
            raise OperationTaskFailure(
                "export_bundle_metadata_invalid",
                "Не удалось прочитать readiness sidecar export bundle",
            ) from exc
        suffix = f"  {archive_name}\n"
        if len(text) != 64 + len(suffix) or not text.endswith(suffix):
            raise OperationTaskFailure(
                "export_bundle_metadata_invalid",
                "Readiness sidecar export bundle имеет неверный формат",
            )
        digest = text[:64]
        if any(character not in "0123456789abcdef" for character in digest):
            raise OperationTaskFailure(
                "export_bundle_metadata_invalid",
                "Readiness sidecar содержит неверный SHA-256",
            )
        return digest

    async def _export_artifact(
        self,
        item: ResolvedExportArtifact,
        *,
        artifact_id: int,
        operation_workspace: Path,
        helm_root: Path,
        harbor_profile_id: str | None = None,
    ) -> PackageArtifactInput:
        """Compatibility hook; artifact materialization lives in the collaborator."""
        selected_profile_id = self._profile_snapshot(harbor_profile_id).id
        return await self.artifact_materializer.materialize(
            item,
            artifact_id=artifact_id,
            operation_workspace=operation_workspace,
            helm_root=helm_root,
            harbor_profile_id=selected_profile_id,
        )

    async def _materialize_and_publish(
        self,
        context: OperationContext,
        item: ResolvedExportArtifact,
        *,
        artifact_id: int,
        operation_workspace: Path,
        helm_root: Path,
        harbor_profile_id: str | None = None,
    ) -> PackageArtifactInput:
        """Materialize into a temp location, validate, then atomically publish.

        The raw materializer output is written under ``<rel>.part``; only after
        the payload passes the source-digest check is it checksummed and renamed
        into its final operation-scoped path. A crash before the rename leaves
        only a ``.part`` file, which is never treated as READY.
        """
        package_input = await self._export_artifact(
            item,
            artifact_id=artifact_id,
            operation_workspace=operation_workspace,
            helm_root=helm_root,
            harbor_profile_id=harbor_profile_id,
        )
        final_path = self._publish_payload(context, artifact_id, package_input)
        checksum, size = await asyncio.to_thread(self._payload_evidence, final_path)
        context.set_artifact_status(
            artifact_id,
            ArtifactStatus.READY,
            payload_path=self._workspace_relative(context, final_path),
            payload_checksum=checksum,
            payload_size=size,
        )
        return package_input

    def _publish_payload(
        self,
        context: OperationContext,
        artifact_id: int,
        package_input: PackageArtifactInput,
    ) -> Path:
        """Return the published payload path and its workspace-relative id.

        The materializer writes directly into a payload directory that a stale
        attempt already cleared; the publish step therefore: (1) verifies the
        payload exists and is the expected kind, (2) computes/records its
        checksum, and (3) exposes it as READY. A partially-written ``.part``
        file is never part of the payload directory, so it can never be
        mistaken for a ready artifact.
        """
        resolved = package_input.source_path.resolve()
        # Payload must live under the configured payload root, which also covers
        # the operation workspace and the Helm export workspace. This keeps the
        # later bundle stage (same root) from rejecting a staged payload.
        try:
            resolved.relative_to(self.settings.bundle_payload_root.resolve())
        except ValueError as exc:
            raise OperationTaskFailure(
                "export_payload_outside_root",
                "Materialized payload находится вне payload root",
            ) from exc
        if isinstance(package_input, ContainerImagePackageInput):
            if not resolved.is_dir() or resolved.is_symlink():
                raise OperationTaskFailure(
                    "export_image_payload_invalid",
                    "Container image payload должен быть каталогом OCI layout",
                )
        else:
            if not resolved.is_file() or resolved.is_symlink():
                raise OperationTaskFailure(
                    "export_chart_payload_invalid",
                    "Helm payload должен быть обычным .tgz файлом",
                )
        return resolved

    def _workspace_relative(self, context: OperationContext, path: Path) -> str:
        """Return a path relative to the operation workspace, copying if needed.

        Payloads materialized inside the operation workspace are returned as-is.
        Payloads written elsewhere under the payload root (the Helm export
        workspace) are copied into ``<workspace>/payload/`` so every artifact
        row points at a stable, self-contained operation-scoped payload. The
        copy is atomic (temp ``.part`` -> rename) and never half-published.
        """
        workspace = context.workspace().resolve()
        resolved = path.resolve()
        try:
            return resolved.relative_to(workspace).as_posix()
        except ValueError:
            pass
        target_dir = workspace / "payload"
        target_dir.mkdir(parents=True, exist_ok=True)
        if resolved.is_dir():
            destination = target_dir / f"artifact-{resolved.name}"
            temporary = destination.with_name(destination.name + ".part")
            if temporary.exists():
                shutil.rmtree(temporary)
            shutil.copytree(resolved, temporary, symlinks=False)
            os.replace(temporary, destination)
        else:
            destination = target_dir / resolved.name
            temporary = destination.with_name(destination.name + ".part")
            shutil.copyfile(resolved, temporary)
            os.replace(temporary, destination)
        return destination.relative_to(workspace).as_posix()

    def resolve_payload_path(self, operation_id: int, payload_path: str | None) -> Path | None:
        """Resolve a stored payload path back to an absolute path, or ``None``.

        A row may reference its own operation workspace or a sibling operation's
        workspace (retry reuses only after re-copying, so normally own). Paths
        escaping both the operation workspace and the payload root are rejected.
        """
        if not payload_path:
            return None
        workspace_root = self.settings.operation_workspace_root.resolve()
        candidates = (
            workspace_root / f"operation-{operation_id}" / payload_path,
            workspace_root / payload_path,
            self.settings.bundle_payload_root.resolve() / payload_path,
        )
        for candidate in candidates:
            try:
                candidate.resolve().relative_to(
                    self.settings.bundle_payload_root.resolve()
                )
            except ValueError:
                continue
            return candidate
        return None

    @staticmethod
    def _payload_evidence(path: Path) -> tuple[str, int]:
        digest = hashlib.sha256()
        size = 0
        if path.is_dir() and not path.is_symlink():
            for child in sorted(path.rglob("*")):
                if child.is_symlink() or not child.is_file():
                    continue
                relative = child.relative_to(path).as_posix()
                file_digest = hashlib.sha256()
                with child.open("rb") as handle:
                    while chunk := handle.read(1024 * 1024):
                        file_digest.update(chunk)
                        size += len(chunk)
                digest.update(f"{file_digest.hexdigest()}  {relative}\n".encode())
        else:
            with path.open("rb") as handle:
                while chunk := handle.read(1024 * 1024):
                    digest.update(chunk)
                    size += len(chunk)
        return digest.hexdigest(), size

    def _profile_snapshot(self, profile_id: str | None) -> HarborProfile:
        try:
            with self.session_factory() as session:
                return HarborProfileService(session, self.settings).operation_snapshot(profile_id)
        except HarborSettingsError as exc:
            raise ExportOrchestrationError(exc.code, exc.message) from exc

    def _assert_operation_profile(self, operation_id: int, profile_id: str) -> HarborProfile:
        try:
            with self.session_factory() as session:
                operation = session.get(Operation, operation_id)
                if operation is None or operation.harbor_profile_id != profile_id:
                    raise ExportOrchestrationError(
                        "harbor_profile_binding_invalid",
                        "Export operation не содержит ожидаемый Harbor profile binding",
                    )
                service = HarborProfileService(session, self.settings)
                return service.assert_operation_binding(operation)
        except HarborSettingsError as exc:
            raise ExportOrchestrationError(exc.code, exc.message) from exc

    def _build_harbor_client(self, profile_id: str | None) -> HarborClient:
        if self.harbor_client_factory is not None:
            return self.harbor_client_factory()
        try:
            with self.session_factory() as session:
                service = HarborProfileService(session, self.settings)
                selected = service.operation_snapshot(profile_id)
                if selected.registry_type == "nexus":
                    raise ExportOrchestrationError(
                        "nexus_requires_registry_workflow",
                        "Для Nexus export требуется отдельный registry workflow, не Harbor API",
                    )
                return service.build_client(selected.id)
        except HarborSettingsError as exc:
            raise ExportOrchestrationError(exc.code, exc.message) from exc

    def _effective_harbor_url(self, profile_id: str) -> str:
        profile = self._profile_snapshot(profile_id)
        return profile.url

    def _package_service(self) -> BundlePackageService:
        if self.package_factory is not None:
            return self.package_factory()
        return BundlePackageService(self.settings)

    def _require_source_contour(self) -> None:
        if self.settings.portal_contour is not PortalContour.SOURCE:
            raise ExportOrchestrationError(
                "export_wrong_contour",
                "Export доступен только в контуре SOURCE",
            )

    @staticmethod
    def _operation_spec(item: ResolvedExportArtifact) -> OperationArtifactSpec:
        name: str | None = None
        reference: str | None = item.reference
        version: str | None = None
        if item.kind is ArtifactKind.HELM_CHART:
            name = item.repository.rsplit("/", 1)[-1]
            version = item.reference
            reference = None
        return OperationArtifactSpec(
            artifact_type=item.kind.value,
            repository=item.full_repository,
            name=name,
            reference=reference,
            version=version,
            source_digest=item.digest,
            size_bytes=item.size_bytes,
        )

    def resolve_artifact_selection(
        self,
        operation_id: int,
        artifact: ArtifactResult,
        profile: HarborProfile,
    ) -> ExportArtifactSelection:
        """Rebuild the exact source selection pinned on a persisted artifact row.

        Used by per-artifact retry to re-verify the SOURCE artifact (#638) without
        trusting a client-supplied selection. Harbor stores the project inside
        ``repository`` (``project/repository``); Nexus root-level images have no
        project while Nexus Helm reuses the repository name as the Helm
        repository.
        """
        reference = artifact.version or artifact.reference
        if artifact.source_digest is None or not reference:
            raise ExportOrchestrationError(
                "export_artifact_retry_invalid",
                "Persisted artifact row не содержит source selection",
            )
        kind = (
            ArtifactKind.HELM_CHART
            if artifact.artifact_type == ArtifactKind.HELM_CHART.value
            else ArtifactKind.CONTAINER_IMAGE
        )
        project: str | None = None
        repository = artifact.repository
        if profile.registry_type == "harbor":
            head, _, tail = repository.partition("/")
            if not tail:
                raise ExportOrchestrationError(
                    "export_artifact_retry_invalid",
                    "Harbor artifact repository не содержит project",
                )
            project, repository = head, tail
        elif kind is ArtifactKind.HELM_CHART:
            project, repository = repository, artifact.name or repository
        return ExportArtifactSelection(
            kind=kind,
            project=project,
            repository=repository,
            reference=reference,
            digest=artifact.source_digest,
        )

    def _prepare_helm_root(self, operation_id: int) -> Path:
        """Compatibility hook; workspace ownership lives in the materializer."""
        return self.artifact_materializer.prepare_helm_root(operation_id)

    def _cleanup_helm_root(self, path: Path) -> None:
        """Compatibility hook; workspace ownership lives in the materializer."""
        self.artifact_materializer.cleanup_helm_root(path)

    def _abort_unfinished_artifacts(
        self, context: OperationContext, artifact_ids: Sequence[int]
    ) -> None:
        """Mark remaining artifacts, preserving the primary typed failure."""
        operation = self.operation_manager.get_operation(context.operation_id)
        if operation is None:
            return
        by_id = {artifact.id: artifact for artifact in operation.artifacts}
        for artifact_id in artifact_ids:
            artifact = by_id.get(artifact_id)
            if artifact is None or artifact.status not in (
                ArtifactStatus.PENDING,
                ArtifactStatus.RUNNING,
            ):
                continue
            context.set_artifact_status(
                artifact_id,
                ArtifactStatus.FAILED,
                error_code="export_aborted",
                error_message="Export bundle прерван; артефакт не опубликован",
            )

    @staticmethod
    def _fail_artifacts(
        context: OperationContext,
        artifact_ids: Sequence[int],
        code: str,
        message: str,
    ) -> None:
        for artifact_id in artifact_ids:
            context.set_artifact_status(
                artifact_id,
                ArtifactStatus.FAILED,
                error_code=code,
                error_message=message,
            )
