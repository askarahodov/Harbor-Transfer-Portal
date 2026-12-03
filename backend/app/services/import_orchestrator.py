from __future__ import annotations

import asyncio
import contextvars
import errno
import functools
import hashlib
import json
import logging
import os
import secrets
import shutil
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import PortalContour, Settings
from app.db.models import Operation
from app.domain.bundle import (
    ArtifactStatus,
    ContainerImageArtifact,
    HelmChartArtifact,
    OperationStatus,
    OperationType,
)
from app.domain.imports import ImportIntakeMode, ImportPreviewState
from app.schemas.imports import (
    ImportArtifactIntegrityResponse,
    ImportPreviewResponse,
    ImportReceiptResponse,
)
from app.services.bundle_package_service import (
    LEGACY_BUNDLE_UNSUPPORTED_CODE,
    ArtifactIntegrity,
    BundlePackageError,
    BundlePackageService,
    BundleVerificationResult,
)
from app.services.harbor_profile_runtime import harbor_profile_boundary
from app.services.harbor_profiles import HarborProfile, HarborProfileService
from app.services.harbor_settings import HarborSettingsError
from app.services.helm_oci_service import (
    HelmChartReference,
    HelmOciService,
    HelmServiceError,
    HelmTargetState,
)
from app.services.import_artifact_classifier import ImportArtifactClassifier
from app.services.import_bundle_storage import (
    ImportBundleStorageError,
    resolve_persisted_bundle_paths,
)
from app.services.import_persistence import ImportOperationPersistence
from app.services.key_management import KeyManagementError, KeyManagementService
from app.services.nexus_helm_http import NexusHelmAdapter
from app.services.nexus_service import NexusServiceError
from app.services.operation_manager import (
    OperationContext,
    OperationManager,
    OperationManagerError,
    OperationTaskFailure,
)
from app.services.registry_client import (
    RegistryClient,
    RegistryClientFactory,
    create_registry_client,
)
from app.services.skopeo_service import (
    ImageReference,
    SkopeoService,
    SkopeoServiceError,
    TargetState,
)

_NO_HARDLINK_ERRNOS = {
    errno.EPERM,
    errno.EOPNOTSUPP,
    errno.ENOTSUP,
    errno.EMLINK,
    errno.ENOSYS,
}

logger = logging.getLogger(__name__)


def _consume_future_outcome(future: asyncio.Future[Any]) -> None:
    if not future.cancelled():
        future.exception()


@dataclass(slots=True)
class ImportOrchestrationError(Exception):
    code: str
    message: str

    def __str__(self) -> str:
        return self.message


@dataclass(frozen=True, slots=True)
class ImportIntakeResult:
    operation_id: int
    status: OperationStatus
    intake_mode: ImportIntakeMode


PackageFactory = Callable[[], BundlePackageService]


class ImportOrchestrator:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        operation_manager: OperationManager,
        *,
        package_factory: Callable[[], BundlePackageService] | None = None,
        skopeo_factory: Callable[[Session], SkopeoService] | None = None,
        helm_factory: Callable[[Session], HelmOciService] | None = None,
        registry_client_factory: RegistryClientFactory | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.settings = settings
        self.operation_manager = operation_manager
        self.package_factory = package_factory or (lambda: BundlePackageService(settings))
        self._registry_client_factory = registry_client_factory
        self.skopeo_factory = skopeo_factory
        self.helm_factory = helm_factory or (lambda session: HelmOciService(session, settings))
        if registry_client_factory is None and skopeo_factory is not None:
            self.artifact_classifier = ImportArtifactClassifier(
                session_factory, skopeo_factory, self.helm_factory
            )
        else:
            self.artifact_classifier = ImportArtifactClassifier(
                session_factory,
                settings,
                helm_factory=helm_factory,
                registry_client_factory=registry_client_factory,
            )
        self.discovery_root = settings.import_discovery_root.resolve()
        self.staging_root = settings.import_staging_root.resolve()
        self.receipt_root = settings.import_receipt_root.resolve()
        self.persistence = ImportOperationPersistence(
            session_factory=session_factory,
            receipt_root=self.receipt_root,
        )
        self.extract_root = settings.bundle_extract_root.resolve()

    async def accept_upload(
        self,
        stream: AsyncIterator[bytes],
        *,
        content_length: int | None,
        actor_user_id: int,
        actor_username: str,
        bundle_filename: str | None = None,
        sidecar_payload: bytes | None = None,
        handoff_payload: bytes | None = None,
        harbor_profile_id: str | None = None,
    ) -> ImportIntakeResult:
        self._require_target()
        if content_length is not None:
            if content_length < 1:
                raise ImportOrchestrationError("import_upload_empty", "Upload не содержит bundle")
            if content_length > self.settings.import_max_upload_bytes:
                raise ImportOrchestrationError(
                    "import_upload_too_large",
                    "Размер upload превышает допустимый лимит",
                )
        self._require_disk(content_length or 0)

        storage_key = secrets.token_hex(24)
        try:
            storage_dir = self._prepare_storage_dir(storage_key)
        except OSError as exc:
            if exc.errno in {errno.ENOSPC, errno.EDQUOT}:
                raise ImportOrchestrationError(
                    "operation_insufficient_disk",
                    "Недостаточно свободного места для import intake",
                ) from exc
            raise
        browser_handoff = sidecar_payload is not None or handoff_payload is not None
        if browser_handoff and (sidecar_payload is None or handoff_payload is None):
            shutil.rmtree(storage_dir, ignore_errors=True)
            raise ImportOrchestrationError(
                "handoff_browser_files_incomplete",
                "Browser intake требует bundle, .sha256 и signed handoff вместе",
            )
        filename = bundle_filename or "bundle.htp.tar.gz"
        if Path(filename).name != filename or not filename.endswith(".htp.tar.gz"):
            shutil.rmtree(storage_dir, ignore_errors=True)
            raise ImportOrchestrationError(
                "import_bundle_filename_invalid",
                "Имя browser bundle некорректно",
            )
        temporary = storage_dir / f"{filename}.part"
        archive = storage_dir / filename
        digest = hashlib.sha256()
        total = 0
        try:
            with temporary.open("xb") as handle:
                os.chmod(temporary, 0o600)
                async for chunk in stream:
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > self.settings.import_max_upload_bytes:
                        raise ImportOrchestrationError(
                            "import_upload_too_large",
                            "Размер upload превышает допустимый лимит",
                        )
                    # No await between checking free space and writing/flushing
                    # the chunk: concurrent uploads on this event loop cannot
                    # consume the same observed free space during this section.
                    self._require_disk(len(chunk))
                    handle.write(chunk)
                    handle.flush()
                    digest.update(chunk)
                handle.flush()
                os.fsync(handle.fileno())
            if total == 0:
                raise ImportOrchestrationError("import_upload_empty", "Upload не содержит bundle")
            os.replace(temporary, archive)

            if browser_handoff:
                # Bundle v2 is unsigned: only the readiness .sha256 sidecar is a
                # legitimate companion. A legacy signed handoff is rejected with
                # the typed legacy error rather than trusted.
                sidecar = storage_dir / f"{filename}.sha256"
                if handoff_payload:
                    raise ImportOrchestrationError(
                        LEGACY_BUNDLE_UNSUPPORTED_CODE,
                        "Signed physical handoff из Bundle v1 не поддерживается "
                        "Portal 2.0; повторите экспорт из SOURCE с Bundle v2",
                    )
                self._write_browser_metadata(sidecar, sidecar_payload or b"")

            self._fsync_directory(storage_dir)
            operation_id = self._create_intake_operation(
                actor_user_id=actor_user_id,
                actor_username=actor_username,
                status=OperationStatus.UPLOADED,
                mode=ImportIntakeMode.UPLOAD,
                storage_key=storage_key,
                filename=archive.name,
                sha256=digest.hexdigest(),
                size_bytes=total,
                harbor_profile_id=harbor_profile_id,
            )
        except OSError as exc:
            shutil.rmtree(storage_dir, ignore_errors=True)
            if exc.errno in {errno.ENOSPC, errno.EDQUOT}:
                raise ImportOrchestrationError(
                    "operation_insufficient_disk",
                    "Недостаточно свободного места для import intake",
                ) from exc
            raise
        except (Exception, asyncio.CancelledError):
            shutil.rmtree(storage_dir, ignore_errors=True)
            raise

        self._submit_preview(operation_id)
        return ImportIntakeResult(operation_id, OperationStatus.UPLOADED, ImportIntakeMode.UPLOAD)

    async def discover_ready(
        self,
        *,
        actor_user_id: int,
        actor_username: str,
        harbor_profile_id: str | None = None,
    ) -> tuple[ImportIntakeResult, ...]:
        self._require_target()
        self.discovery_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        ready: list[ImportIntakeResult] = []
        for archive in sorted(self.discovery_root.glob("*.htp.tar.gz")):
            sidecar = archive.with_name(archive.name + ".sha256")
            delivery_id = archive.name.removesuffix(".htp.tar.gz")
            handoff = archive.with_name(f"{delivery_id}.htp-handoff.json")
            if (
                archive.is_symlink()
                or not archive.is_file()
                or sidecar.is_symlink()
                or not sidecar.is_file()
            ):
                continue
            if handoff.exists() or handoff.is_symlink():
                # Unsigned Bundle v2 must not be accompanied by a signed
                # handoff; fail closed with the typed legacy error.
                raise ImportOrchestrationError(
                    LEGACY_BUNDLE_UNSUPPORTED_CODE,
                    "Signed physical handoff из Bundle v1 не поддерживается "
                    "Portal 2.0; повторите экспорт из SOURCE с Bundle v2",
                )
            size = archive.stat().st_size
            if size < 1 or size > self.settings.import_max_upload_bytes:
                continue
            self._require_disk(size)

            storage_key = secrets.token_hex(24)
            storage_dir = self._prepare_storage_dir(storage_key)
            claimed_archive = storage_dir / archive.name
            claimed_sidecar = storage_dir / sidecar.name
            claimed: list[tuple[Path, Path]] = []
            try:
                for source, destination in (
                    (archive, claimed_archive),
                    (sidecar, claimed_sidecar),
                ):
                    os.replace(source, destination)
                    claimed.append((destination, source))
                self._fsync_directory(storage_dir)
                sha256 = await asyncio.to_thread(self._sha256_file, claimed_archive)
                operation_id = self._create_intake_operation(
                    actor_user_id=actor_user_id,
                    actor_username=actor_username,
                    status=OperationStatus.DISCOVERED,
                    mode=ImportIntakeMode.INCOMING,
                    storage_key=storage_key,
                    filename=claimed_archive.name,
                    sha256=sha256,
                    size_bytes=size,
                    harbor_profile_id=harbor_profile_id,
                )
            except BaseException as exc:
                self._restore_claimed_delivery(exc, claimed, storage_dir)
                raise
            self._submit_preview(operation_id)
            ready.append(
                ImportIntakeResult(
                    operation_id,
                    OperationStatus.DISCOVERED,
                    ImportIntakeMode.INCOMING,
                )
            )
        return tuple(ready)

    def preview(self, operation_id: int) -> ImportPreviewResponse:
        self._require_target()
        operation = self._get_import_operation(operation_id)
        if operation.import_preview_json is None:
            raise ImportOrchestrationError(
                "import_preview_not_ready",
                "Verified preview ещё не готов",
            )
        return ImportPreviewResponse.model_validate_json(operation.import_preview_json)

    def receipt(self, operation_id: int) -> ImportReceiptResponse:
        self._require_target()
        operation = self._get_import_operation(operation_id)
        if operation.import_receipt_json is None:
            raise ImportOrchestrationError(
                "import_receipt_not_ready",
                "Receipt ещё не сформирован",
            )
        receipt = ImportReceiptResponse.model_validate_json(operation.import_receipt_json)
        if receipt.result == "COMPLETED" and operation.status is not OperationStatus.COMPLETED:
            raise ImportOrchestrationError(
                "import_receipt_not_ready",
                "Успешный receipt доступен после завершения import operation",
            )
        return receipt

    async def start_import(
        self,
        operation_id: int,
        *,
        actor_username: str,
        overwrite_conflicts: bool,
        skip_conflicts: bool = False,
    ) -> None:
        self._require_target()
        with self.session_factory() as session:
            operation = session.get(Operation, operation_id)
            if operation is None or operation.type is not OperationType.IMPORT:
                raise ImportOrchestrationError(
                    "import_operation_not_found",
                    "Import-операция не найдена",
                )
            if operation.status is not OperationStatus.READY:
                raise ImportOrchestrationError(
                    "import_not_ready",
                    "Import можно запускать только после verified preview",
                )
            if operation.import_preview_json is None or operation.bundle_sha256 is None:
                raise ImportOrchestrationError(
                    "import_preview_not_ready",
                    "Verified preview отсутствует",
                )
            self._assert_operation_profile(operation)
            preview = ImportPreviewResponse.model_validate_json(operation.import_preview_json)
            if preview.signing_key_fingerprint:
                # Only legacy signed previews carry a signer; Bundle v2 is
                # unsigned and never re-checks trust on import start.
                self._require_preview_signer_trusted(preview)

            unresolved = [
                item
                for item in preview.artifacts
                if item.classification in {ImportPreviewState.UNKNOWN, ImportPreviewState.ERROR}
            ]
            if unresolved:
                raise ImportOrchestrationError(
                    "import_preview_unresolved",
                    "Preview содержит UNKNOWN/ERROR; mutation Harbor запрещена",
                )
            conflicts = [
                item
                for item in preview.artifacts
                if item.classification is ImportPreviewState.CONFLICT
            ]
            if overwrite_conflicts and skip_conflicts:
                raise ImportOrchestrationError(
                    "import_conflict_policy_invalid",
                    "Нельзя одновременно пропускать и перезаписывать CONFLICT",
                )
            if conflicts and not overwrite_conflicts and not skip_conflicts:
                raise ImportOrchestrationError(
                    "import_conflict_blocked",
                    "Preview содержит CONFLICT; выберите skip или разрешённый overwrite",
                )
            if overwrite_conflicts and not self.settings.import_allow_overwrite:
                raise ImportOrchestrationError(
                    "import_overwrite_disabled",
                    "Overwrite запрещён server-side policy",
                )
            operation.import_policy_json = json.dumps(
                {
                    "bundle_sha256": operation.bundle_sha256,
                    "overwrite_conflicts": overwrite_conflicts,
                    "skip_conflicts": skip_conflicts,
                    "requested_by": actor_username,
                    "requested_at": datetime.now(UTC).isoformat(),
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            session.commit()
        try:
            self.operation_manager.submit(
                operation_id,
                lambda context: self._import_worker(context, operation_id),
            )
        except OperationManagerError as exc:
            raise ImportOrchestrationError(exc.code, exc.message) from exc

    def _require_preview_signer_trusted(
        self,
        preview: ImportPreviewResponse,
    ) -> None:
        try:
            trusted = {
                item.fingerprint
                for item in KeyManagementService(self.settings).list_trusted_keys()
                if item.enabled
            }
        except KeyManagementError as exc:
            raise ImportOrchestrationError(exc.code, exc.message) from exc
        if preview.signing_key_fingerprint not in trusted:
            raise ImportOrchestrationError(
                "import_signing_key_untrusted",
                "SOURCE signing identity из verified preview больше не trusted/enabled",
            )

    def _submit_preview(self, operation_id: int) -> None:
        try:
            self.operation_manager.submit(
                operation_id,
                lambda context: self._preview_worker(context, operation_id),
            )
        except OperationManagerError as exc:
            raise ImportOrchestrationError(exc.code, exc.message) from exc

    async def _preview_worker(self, context: OperationContext, operation_id: int) -> None:
        context.transition(OperationStatus.VERIFYING)
        archive, sidecar = self._bundle_paths(operation_id)
        package_service = self.package_factory()
        try:
            verified, integrity = await asyncio.to_thread(
                self._verify_bundle_with_integrity,
                package_service,
                archive,
                sidecar,
            )
        except BundlePackageError as exc:
            self._set_operation_error(operation_id, exc.code, exc.message)
            context.transition(OperationStatus.REJECTED)
            self._cleanup_storage(operation_id)
            return

        operation = self._get_import_operation(operation_id)
        profile = self._assert_operation_profile(operation)
        if operation.bundle_sha256 is None or verified.archive_sha256 != operation.bundle_sha256:
            self._cleanup_storage(operation_id)
            raise OperationTaskFailure(
                "import_bundle_changed",
                "Bundle изменился между intake и verification",
            )

        # Bundle v2 is unsigned: checksum proves integrity relative to the
        # manifest only, never source authenticity. No signer is recorded.
        classified = await self.artifact_classifier.classify(
            verified.manifest.artifacts,
            harbor_profile_id=profile.id,
            target_registry_type=profile.registry_type,
        )
        invalid_indices = {
            item.index: item for item in integrity if not item.valid
        }
        for index, item in invalid_indices.items():
            if index < len(classified):
                classified[index] = classified[index].model_copy(
                    update={
                        "classification": ImportPreviewState.ERROR,
                        "error_code": item.error_code,
                        "message": item.error_message,
                    }
                )
        for index, item in enumerate(classified):
            integrity_entry = (
                integrity[index]
                if index < len(integrity) and verified.is_bundle_v2
                else None
            )
            classified[index] = item.model_copy(
                update={
                    "artifact_id": (
                        integrity_entry.artifact_id if integrity_entry else None
                    ),
                    "checksum_verified": bool(
                        integrity_entry and integrity_entry.checksum_verified
                    ),
                }
            )

        preview = ImportPreviewResponse(
            operation_id=operation_id,
            status=OperationStatus.READY,
            source_delivery_id=verified.manifest.delivery_id,
            bundle_sha256=verified.archive_sha256,
            bundle_size_bytes=verified.archive_size,
            signing_key_fingerprint="",
            bundle_format=verified.schema_version,
            artifact_integrity=[
                ImportArtifactIntegrityResponse(
                    index=item.index,
                    artifact_id=item.artifact_id,
                    payload_path=item.payload_path,
                    valid=item.valid,
                    checksum_verified=item.checksum_verified,
                    size_bytes=item.size_bytes,
                    error_code=item.error_code,
                    error_message=item.error_message,
                )
                for item in integrity
            ],
            manifest_verified=verified.is_bundle_v2,
            verified_at=datetime.now(UTC),
            artifacts=classified,
        )
        self._persist_preview(operation_id, preview)
        context.transition(OperationStatus.READY)

    @staticmethod
    def _verify_bundle_with_integrity(
        package_service: BundlePackageService,
        archive: Path,
        sidecar: Path | None,
    ) -> tuple[BundleVerificationResult, tuple[ArtifactIntegrity, ...]]:
        result = package_service.verify_bundle(archive, sidecar_path=sidecar)
        return result, tuple(result.artifact_integrity)

    def _persist_preview(self, operation_id: int, preview: ImportPreviewResponse) -> None:
        """Extension hook for preview enrichment; persistence lives in the collaborator."""
        self.persistence.persist_preview(operation_id, preview)

    def _write_receipt(
        self,
        operation_id: int,
        preview: ImportPreviewResponse,
        overwrite: bool,
        requested_at: datetime,
        failures: int,
    ) -> None:
        """Extension hook for destination-plan lineage; storage lives in the collaborator."""
        self.persistence.write_receipt(
            operation_id,
            preview,
            overwrite,
            requested_at,
            failures,
        )

    async def _import_worker(self, context: OperationContext, operation_id: int) -> None:
        context.transition(OperationStatus.IMPORTING)
        (
            operation,
            preview,
            overwrite,
            skip_conflicts,
            requested_at,
        ) = self.persistence.load_execution_state(operation_id)
        profile = self._assert_operation_profile(operation)
        # Per-artifact integrity decided at preview time: an artifact whose
        # payload was corrupt is never imported, but the remaining valid
        # artifacts continue. Bundle-level damage is rejected by verify.
        invalid_artifacts = {
            item.index: item
            for item in preview.artifact_integrity
            if not item.valid
        }
        archive, sidecar = self._bundle_paths(operation_id)
        observed_sha = await asyncio.to_thread(self._sha256_file, archive)
        if observed_sha != operation.bundle_sha256 or observed_sha != preview.bundle_sha256:
            raise OperationTaskFailure(
                "import_bundle_changed",
                "Bundle изменился после preview; import отменён до mutation Harbor",
            )

        extraction = self.extract_root / f"import-{operation_id}"
        self._remove_path(extraction)
        extraction_owned = False
        try:
            try:
                loop = asyncio.get_running_loop()
                verify_future = loop.run_in_executor(
                    None,
                    contextvars.copy_context().run,
                    functools.partial(
                        self.package_factory().verify_bundle,
                        archive,
                        sidecar_path=sidecar,
                        extract_to=extraction,
                    ),
                )
                try:
                    verified = await asyncio.shield(verify_future)
                except asyncio.CancelledError:
                    # Keep draining the executor thread: it may still be writing into
                    # extraction, and the shutdown timeout must stay the upper bound.
                    await self._wait_for_abandoned_verification(verify_future)
                    extraction_owned = verify_future.done()
                    raise
            except BundlePackageError as exc:
                raise OperationTaskFailure(exc.code, exc.message) from exc
            if (
                verified.archive_sha256 != preview.bundle_sha256
                or verified.manifest.delivery_id != preview.source_delivery_id
            ):
                raise OperationTaskFailure(
                    "import_bundle_changed",
                    "Bundle identity не совпадает с verified preview",
                )
            if verified.extracted_root is None:
                raise OperationTaskFailure(
                    "import_extract_failed",
                    "Verified bundle не был извлечён",
                )
            extraction_owned = True

            artifacts = operation.artifacts
            if len(artifacts) != len(verified.manifest.artifacts):
                raise OperationTaskFailure(
                    "import_preview_artifacts_changed",
                    "Состав operation artifacts не совпадает с manifest",
                )

            failures = 0
            context.set_progress(current=0, total=len(artifacts))
            with self.session_factory() as session:
                if self._registry_client_factory is not None:
                    skopeo = self._registry_client_factory(session, profile.id)
                elif self.skopeo_factory is not None:
                    skopeo = self.skopeo_factory(session)
                else:
                    skopeo = create_registry_client(
                        profile.registry_type,
                        session,
                        self.settings,
                        profile_id=profile.id,
                    )
                helm = (
                    NexusHelmAdapter(session, self.settings, profile.id)
                    if profile.registry_type == "nexus"
                    else self.helm_factory(session)
                )
                if isinstance(skopeo, SkopeoService):
                    skopeo.harbor_profile_id = profile.id
                if isinstance(helm, HelmOciService):
                    helm.harbor_profile_id = profile.id
                pairs = zip(artifacts, verified.manifest.artifacts, strict=True)
                for index, (row, descriptor) in enumerate(pairs):
                    context.raise_if_cancelled()
                    invalid = invalid_artifacts.get(index)
                    if invalid is not None:
                        context.set_artifact_status(
                            row.id,
                            ArtifactStatus.FAILED,
                            error_code=invalid.error_code or "bundle_payload_invalid",
                            error_message=invalid.error_message
                            or (
                                "Payload артефакта повреждён и не совпадает с "
                                "manifest SHA-256"
                            ),
                        )
                        failures += 1
                        context.set_progress(current=index + 1, total=len(artifacts))
                        continue
                    try:
                        outcome = await self._preflight_target(descriptor, skopeo, helm)
                    except (
                        SkopeoServiceError,
                        NexusServiceError,
                        HelmServiceError,
                        ValueError,
                    ) as exc:
                        context.set_artifact_status(
                            row.id,
                            ArtifactStatus.FAILED,
                            error_code=getattr(exc, "code", "import_target_inspection_failed"),
                            error_message=str(exc),
                        )
                        failures += 1
                        context.set_progress(current=index + 1, total=len(artifacts))
                        continue

                    if outcome[0] is ImportPreviewState.SAME:
                        context.set_artifact_status(
                            row.id,
                            ArtifactStatus.SKIPPED,
                            target_digest=outcome[1],
                        )
                        context.set_progress(current=index + 1, total=len(artifacts))
                        continue
                    if outcome[0] is ImportPreviewState.CONFLICT and not overwrite:
                        if skip_conflicts:
                            context.set_artifact_status(
                                row.id,
                                ArtifactStatus.SKIPPED,
                                target_digest=outcome[1],
                                error_code="import_conflict_skipped",
                                error_message=(
                                    "TARGET reference уже содержит другой digest; "
                                    "артефакт явно пропущен без overwrite"
                                ),
                            )
                        else:
                            context.set_artifact_status(
                                row.id,
                                ArtifactStatus.CONFLICT,
                                target_digest=outcome[1],
                            )
                            failures += 1
                        context.set_progress(current=index + 1, total=len(artifacts))
                        continue
                    if outcome[0] in {ImportPreviewState.UNKNOWN, ImportPreviewState.ERROR}:
                        context.set_artifact_status(
                            row.id,
                            ArtifactStatus.FAILED,
                            error_code="import_target_state_unresolved",
                            error_message="TARGET state нельзя безопасно разрешить перед mutation",
                        )
                        failures += 1
                        context.set_progress(current=index + 1, total=len(artifacts))
                        continue

                    context.set_artifact_status(row.id, ArtifactStatus.RUNNING)
                    payload = verified.extracted_root.joinpath(
                        *PurePosixPath(descriptor.payload_path).parts
                    )
                    try:
                        if isinstance(descriptor, ContainerImageArtifact):
                            imported = await skopeo.import_image(
                                payload,
                                ImageReference(descriptor.repository, descriptor.reference),
                                expected_digest=descriptor.source_digest,
                            )
                            target_digest = imported.target_digest
                        else:
                            pushed = await helm.push_chart(
                                payload,
                                HelmChartReference(
                                    descriptor.repository,
                                    descriptor.name,
                                    descriptor.version,
                                ),
                                source_digest=descriptor.source_digest,
                                allow_existing=(
                                    overwrite and outcome[0] is ImportPreviewState.CONFLICT
                                ),
                            )
                            if pushed.package.sha256 != descriptor.payload_sha256:
                                raise HelmServiceError(
                                    "helm_payload_digest_mismatch",
                                    "Helm package SHA-256 не совпадает с signed bundle payload",
                                )
                            target_digest = pushed.target_digest
                        context.set_artifact_status(
                            row.id,
                            ArtifactStatus.VERIFIED,
                            target_digest=target_digest,
                        )
                    except (
                        SkopeoServiceError,
                        NexusServiceError,
                        HelmServiceError,
                        ValueError,
                    ) as exc:
                        context.set_artifact_status(
                            row.id,
                            ArtifactStatus.FAILED,
                            error_code=getattr(exc, "code", "import_artifact_failed"),
                            error_message=str(exc),
                        )
                        failures += 1
                    context.set_progress(current=index + 1, total=len(artifacts))

            context.transition(OperationStatus.VERIFYING_TARGET)
            self._write_receipt(operation_id, preview, overwrite, requested_at, failures)
            if failures:
                raise OperationTaskFailure(
                    "import_partial_failure",
                    "Import завершён с ошибками отдельных артефактов; rollback не выполнялся",
                )
            context.transition(OperationStatus.COMPLETED)
            self._cleanup_storage_if_unreferenced(operation_id)
        finally:
            if extraction_owned:
                self._remove_path(extraction)
            else:
                logger.warning(
                    "import verification still writing; extraction retained",
                    extra={"operation_id": operation_id, "path": str(extraction)},
                )

    async def _preflight_target(
        self,
        descriptor: ContainerImageArtifact | HelmChartArtifact,
        skopeo: SkopeoService | RegistryClient,
        helm: HelmOciService | NexusHelmAdapter,
    ) -> tuple[ImportPreviewState, str | None]:
        if isinstance(descriptor, ContainerImageArtifact):
            inspected = await skopeo.inspect_target(
                ImageReference(descriptor.repository, descriptor.reference),
                expected_digest=descriptor.source_digest,
            )
            classification = {
                TargetState.ABSENT: ImportPreviewState.NEW,
                TargetState.SAME_DIGEST: ImportPreviewState.SAME,
                TargetState.CONFLICTING_DIGEST: ImportPreviewState.CONFLICT,
                TargetState.PRESENT: ImportPreviewState.UNKNOWN,
            }[inspected.state]
            return classification, inspected.digest
        inspected = await helm.inspect_target(
            HelmChartReference(descriptor.repository, descriptor.name, descriptor.version),
            expected_digest=descriptor.source_digest,
        )
        classification = {
            HelmTargetState.ABSENT: ImportPreviewState.NEW,
            HelmTargetState.SAME_DIGEST: ImportPreviewState.SAME,
            HelmTargetState.CONFLICTING_DIGEST: ImportPreviewState.CONFLICT,
            HelmTargetState.PRESENT: ImportPreviewState.UNKNOWN,
        }[inspected.state]
        return classification, inspected.digest

    def _create_intake_operation(
        self,
        *,
        actor_user_id: int,
        actor_username: str,
        status: OperationStatus,
        mode: ImportIntakeMode,
        storage_key: str,
        filename: str,
        sha256: str,
        size_bytes: int,
        harbor_profile_id: str | None,
    ) -> int:
        with harbor_profile_boundary():
            try:
                with self.session_factory() as profile_session:
                    profile = HarborProfileService(
                        profile_session,
                        self.settings,
                    ).operation_snapshot(harbor_profile_id)
            except HarborSettingsError as exc:
                raise ImportOrchestrationError(exc.code, exc.message) from exc
            operation_id = self.operation_manager.create_operation(
                operation_type=OperationType.IMPORT,
                actor_user_id=actor_user_id,
                actor_username=actor_username,
                initial_status=status,
                harbor_profile_id=profile.id,
                harbor_profile_name=profile.name,
                harbor_profile_url=profile.url,
            )
        with self.session_factory() as session:
            operation = session.get(Operation, operation_id)
            if operation is None:
                raise ImportOrchestrationError(
                    "import_operation_create_failed",
                    "Не удалось создать import operation",
                )
            operation.import_storage_key = storage_key
            operation.import_intake_mode = mode.value
            operation.bundle_filename = filename
            operation.bundle_sha256 = sha256
            operation.bundle_size_bytes = size_bytes
            session.commit()
        return operation_id

    def _bundle_paths(self, operation_id: int) -> tuple[Path, Path | None]:
        operation = self._get_import_operation(operation_id)
        try:
            return resolve_persisted_bundle_paths(
                self.staging_root,
                operation.import_storage_key,
                operation.bundle_filename,
                operation.import_intake_mode,
            )
        except ImportBundleStorageError as exc:
            raise OperationTaskFailure(exc.code, exc.message) from exc

    def _assert_operation_profile(self, operation: Operation) -> HarborProfile:
        try:
            with self.session_factory() as session:
                persisted = session.get(Operation, operation.id)
                if persisted is None or persisted.type is not OperationType.IMPORT:
                    raise ImportOrchestrationError(
                        "import_operation_not_found",
                        "Import-операция не найдена",
                    )
                return HarborProfileService(
                    session,
                    self.settings,
                ).assert_operation_binding(persisted)
        except HarborSettingsError as exc:
            raise ImportOrchestrationError(exc.code, exc.message) from exc

    def _get_import_operation(self, operation_id: int) -> Operation:
        with self.session_factory() as session:
            operation = session.get(Operation, operation_id)
            if operation is None or operation.type is not OperationType.IMPORT:
                raise ImportOrchestrationError(
                    "import_operation_not_found",
                    "Import-операция не найдена",
                )
            _ = operation.artifacts
            session.expunge(operation)
            for artifact in operation.artifacts:
                session.expunge(artifact)
            return operation

    def _set_operation_error(self, operation_id: int, code: str, message: str) -> None:
        with self.session_factory() as session:
            operation = session.get(Operation, operation_id)
            if operation is not None:
                operation.error_code = code
                operation.error_message = message
                session.commit()

    def _cleanup_storage(self, operation_id: int) -> None:
        try:
            operation = self._get_import_operation(operation_id)
        except ImportOrchestrationError:
            return
        key = operation.import_storage_key
        if key and len(key) == 48 and all(ch in "0123456789abcdef" for ch in key):
            shutil.rmtree(self.staging_root / key, ignore_errors=True)

    def _cleanup_storage_if_unreferenced(self, operation_id: int) -> None:
        try:
            operation = self._get_import_operation(operation_id)
        except ImportOrchestrationError:
            return
        key = operation.import_storage_key
        if not key or len(key) != 48 or any(ch not in "0123456789abcdef" for ch in key):
            return
        terminal = (
            OperationStatus.COMPLETED,
            OperationStatus.FAILED,
            OperationStatus.REJECTED,
            OperationStatus.CANCELLED,
        )
        with self.session_factory() as session:
            other_active = session.scalar(
                select(Operation.id)
                .where(
                    Operation.type == OperationType.IMPORT,
                    Operation.import_storage_key == key,
                    Operation.id != operation_id,
                    Operation.status.not_in(terminal),
                )
                .limit(1)
            )
        if other_active is None:
            shutil.rmtree(self.staging_root / key, ignore_errors=True)

    def _write_browser_metadata(self, path: Path, payload: bytes) -> None:
        if not payload or len(payload) > self.settings.bundle_max_metadata_bytes:
            raise ImportOrchestrationError(
                "handoff_size_invalid",
                "Browser handoff metadata пусты или превышают допустимый limit",
            )
        try:
            with path.open("xb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(path, 0o600)
        except OSError as exc:
            raise ImportOrchestrationError(
                "handoff_file_invalid",
                "Не удалось сохранить browser handoff metadata",
            ) from exc

    async def _wait_for_abandoned_verification(
        self,
        verify_future: asyncio.Future[Any],
    ) -> None:
        """Drain a cancelled verification without exceeding the shutdown budget.

        Executor threads cannot be interrupted, so the worker keeps waiting for the
        real filesystem work to finish. Once the shutdown budget is exhausted the
        wait is abandoned; the extraction directory is then left for manual cleanup
        instead of being deleted under a thread that may still write into it.
        """
        budget = max(float(self.settings.operation_shutdown_timeout_seconds), 0.0)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + budget
        while not verify_future.done():
            remaining = deadline - loop.time()
            if remaining <= 0:
                verify_future.add_done_callback(_consume_future_outcome)
                logger.error("import verification did not finish within shutdown budget")
                return
            try:
                await asyncio.wait_for(asyncio.shield(verify_future), timeout=remaining)
            except TimeoutError:
                continue
            except asyncio.CancelledError:
                continue
            except Exception:
                return

    def _prepare_storage_dir(self, storage_key: str) -> Path:
        self.staging_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.staging_root, 0o700)
        storage_dir = self.staging_root / storage_key
        storage_dir.mkdir(mode=0o700)
        return storage_dir

    def _restore_claimed_delivery(
        self,
        error: BaseException,
        claimed: list[tuple[Path, Path]],
        storage_dir: Path,
    ) -> None:
        if not claimed:
            self._prune_claimed_dir(storage_dir, [])
            return
        busy = [source for _, source in claimed if self._is_occupied(source)]
        if busy:
            error.add_note(
                "Delivery retained in staging because incoming names are occupied: "
                f"{', '.join(str(path) for path in busy)}; staged: "
                f"{', '.join(str(destination) for destination, _ in claimed)}"
            )
            self._prune_claimed_dir(storage_dir, [destination for destination, _ in claimed])
            return

        failed: set[Path] = set()
        for destination, source in reversed(claimed):
            try:
                self._restore_file(destination, source)
            except OSError as restore_error:
                failed.add(destination)
                error.add_note(
                    f"Could not restore {source}; retained {destination}: {restore_error}"
                )
        if failed:
            error.add_note(
                "Delivery retained in staging after partial restore: "
                f"{', '.join(str(path) for path in sorted(failed))}"
            )
        self._prune_claimed_dir(storage_dir, sorted(failed))

    @staticmethod
    def _is_occupied(path: Path) -> bool:
        try:
            path.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            return True
        return True

    def _restore_file(self, destination: Path, source: Path) -> None:
        if self._is_occupied(source):
            raise FileExistsError(errno.EEXIST, "restore target already exists", str(source))
        try:
            os.link(destination, source, follow_symlinks=False)
        except OSError as exc:
            if exc.errno in _NO_HARDLINK_ERRNOS:
                # A preceding lstat is not an atomic no-clobber guarantee:
                # os.rename() may overwrite an incoming file created by another
                # writer in the gap. On filesystems that prohibit hardlinks,
                # leave the original in staging for controlled recovery.
                raise OSError(
                    errno.EOPNOTSUPP,
                    "atomic no-clobber restore is unavailable; delivery retained in staging",
                    str(source),
                ) from exc
            raise
        else:
            destination.unlink()

    @staticmethod
    def _prune_claimed_dir(storage_dir: Path, retained: list[Path]) -> None:
        if retained:
            return
        try:
            storage_dir.rmdir()
        except OSError:
            pass

    def _require_target(self) -> None:
        if self.settings.portal_contour is not PortalContour.TARGET:
            raise ImportOrchestrationError(
                "import_wrong_contour",
                "Import доступен только в контуре TARGET",
            )

    def _require_disk(self, expected_bytes: int) -> None:
        try:
            self.staging_root.parent.mkdir(parents=True, exist_ok=True)
            probe = self.staging_root if self.staging_root.exists() else self.staging_root.parent
            free = shutil.disk_usage(probe).free
        except OSError as exc:
            if exc.errno in {errno.ENOSPC, errno.EDQUOT}:
                raise ImportOrchestrationError(
                    "operation_insufficient_disk",
                    "Недостаточно свободного места для import intake",
                ) from exc
            raise
        required = self.settings.operation_disk_reserve_bytes + max(expected_bytes, 0)
        if free < required:
            raise ImportOrchestrationError(
                "operation_insufficient_disk",
                "Недостаточно свободного места для import intake",
            )

    @staticmethod
    def _remove_path(path: Path) -> None:
        if path.is_symlink():
            path.unlink(missing_ok=True)
        elif path.exists():
            shutil.rmtree(path)

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
