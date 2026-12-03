from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar
from typing import Any, cast

from app.domain.imports import ImportIntakeMode
from app.schemas.imports import (
    ImportDestinationArtifactPlanResponse,
    ImportPreviewResponse,
    destination_plan_id,
)
from app.services.bundle_package_service import (
    BundlePackageService,
    BundleVerificationResult,
)
from app.services.import_orchestrator import ImportIntakeResult, ImportOrchestrator
from app.services.operation_manager import OperationContext, OperationTaskFailure

_preview_capture: ContextVar[list[BundleVerificationResult] | None] = ContextVar(
    "import_preview_capture", default=None
)


class _CapturingBundlePackageService:
    """Delegates package work while exposing the verified result to the projection layer."""

    def __init__(
        self,
        delegate: BundlePackageService,
        on_verified: Callable[[BundleVerificationResult], None],
    ) -> None:
        self._delegate = delegate
        self._on_verified = on_verified

    def verify_bundle(self, *args: Any, **kwargs: Any) -> BundleVerificationResult:
        result = self._delegate.verify_bundle(*args, **kwargs)
        self._on_verified(result)
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self._delegate, name)


class ImportPreviewProjectionOrchestrator(ImportOrchestrator):
    """Adds verifier-derived UI fields without replacing the authoritative preview worker."""

    @staticmethod
    def _plan_id(
        bundle_sha256: str,
        artifacts: list[ImportDestinationArtifactPlanResponse],
    ) -> str:
        # Kept on the orchestrator contract for callers/tests that build destination
        # plans directly; the schema uses the same primitive when normalizing plan_id.
        return destination_plan_id(bundle_sha256, artifacts)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        base_factory = self.package_factory

        def capturing_factory() -> BundlePackageService:
            service = _CapturingBundlePackageService(
                base_factory(),
                self._capture_verified_preview,
            )
            return cast(BundlePackageService, service)

        self.package_factory = capturing_factory

    async def discover_ready(
        self,
        *,
        actor_user_id: int,
        actor_username: str,
        harbor_profile_id: str | None = None,
    ) -> tuple[ImportIntakeResult, ...]:
        # Browser upload and physical incoming are intentionally separate intake paths.
        # The base orchestrator historically reused import_max_upload_bytes for both;
        # discovery must instead accept archives up to the protocol archive limit.
        runtime_settings = self.settings
        self.settings = runtime_settings.model_copy(
            update={"import_max_upload_bytes": runtime_settings.bundle_max_archive_bytes}
        )
        try:
            return await super().discover_ready(
                actor_user_id=actor_user_id,
                actor_username=actor_username,
                harbor_profile_id=harbor_profile_id,
            )
        finally:
            self.settings = runtime_settings

    async def _preview_worker(self, context: OperationContext, operation_id: int) -> None:
        token = _preview_capture.set([])
        try:
            await super()._preview_worker(context, operation_id)
        finally:
            _preview_capture.reset(token)

    def _capture_verified_preview(self, result: BundleVerificationResult) -> None:
        capture = _preview_capture.get()
        if capture is not None:
            capture.append(result)

    def _persist_preview(self, operation_id: int, preview: ImportPreviewResponse) -> None:
        capture = _preview_capture.get()
        if not capture:
            raise OperationTaskFailure(
                "import_preview_projection_missing",
                "Verifier result отсутствует при сохранении import preview",
            )

        verified = capture.pop()
        operation = self._get_import_operation(operation_id)
        intake_mode = None
        if operation.import_intake_mode is not None:
            intake_mode = ImportIntakeMode(operation.import_intake_mode)

        enriched = preview.model_copy(
            update={
                "bundle_filename": operation.bundle_filename,
                "intake_mode": intake_mode,
                "source_harbor": verified.manifest.source.harbor,
                "source_registry_type": verified.manifest.source.registry_type,
                "source_registry": verified.manifest.source.registry,
                "source_portal_version": verified.manifest.source.portal_version,
                "source_created_at": verified.manifest.created_at,
                "source_created_by": verified.manifest.created_by,
                "source_comment": verified.manifest.comment,
                "checksum_verified": True,
                # Bundle v2 is unsigned: never claim signature verification.
                "legacy_signed_bundle": False,
                "signature_verified": False,
                "schema_verified": True,
                "overwrite_allowed": self.settings.import_allow_overwrite,
            }
        )
        super()._persist_preview(operation_id, enriched)
