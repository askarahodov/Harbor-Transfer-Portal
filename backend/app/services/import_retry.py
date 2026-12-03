from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from app.db.models import ArtifactResult, Operation
from app.domain.bundle import ArtifactStatus, OperationStatus, OperationType
from app.domain.imports import ImportPreviewState
from app.schemas.import_retries import ImportRetryResponse
from app.schemas.imports import (
    ImportArtifactPreviewResponse,
    ImportDestinationArtifactPlanResponse,
    ImportDestinationPlanRequest,
    ImportDestinationPlanResponse,
    ImportPreviewResponse,
)
from app.services.import_destination_plan import ImportDestinationPlanOrchestrator
from app.services.import_orchestrator import ImportOrchestrationError
from app.services.policy_aware_destination_plan import PolicyAwareImportDestinationPlanOrchestrator

_FAILURE_POLICY = "continue-on-error"
# Original per-artifact states that a retry may act on. Successful (VERIFIED)
# artifacts are never re-run by a per-artifact retry.
_RETRYABLE_ARTIFACT_STATES = {
    ArtifactStatus.PENDING,
    ArtifactStatus.FAILED,
    ArtifactStatus.CONFLICT,
}


def _artifact_ref(row: ArtifactResult) -> str:
    if row.reference:
        return f"{row.repository}:{row.reference}"
    if row.name and row.version:
        return f"{row.repository}/{row.name}:{row.version}"
    return row.repository


@dataclass(frozen=True, slots=True)
class _RetrySourceSnapshot:
    runtime_mode: str | None
    runtime_mode_version: int | None
    harbor_profile_id: str | None
    harbor_profile_name: str | None
    harbor_profile_url: str | None
    bundle_filename: str | None
    bundle_sha256: str | None
    bundle_size_bytes: int | None
    import_storage_key: str | None
    import_intake_mode: str | None
    source_delivery_id: str | None


@dataclass(frozen=True, slots=True)
class _RetryPlanRow:
    index: int
    artifact_type: str
    repository: str
    name: str | None
    reference: str | None
    version: str | None
    source_digest: str | None
    payload_size: int
    artifact_id: str | None


class ImportRetryService:
    """Prepare a new import operation bound to the original frozen destination mapping."""

    def __init__(self, orchestrator: PolicyAwareImportDestinationPlanOrchestrator) -> None:
        self.orchestrator = orchestrator
        self.session_factory = orchestrator.session_factory

    async def prepare_retry(
        self,
        original_operation_id: int,
        *,
        actor_user_id: int,
        actor_username: str,
        destination_plan_id: str,
        artifact_id: int | None = None,
    ) -> ImportRetryResponse:
        self.orchestrator._require_target()
        with self.session_factory() as session:
            original = session.get(Operation, original_operation_id)
            if original is None or original.type is not OperationType.IMPORT:
                raise ImportOrchestrationError(
                    "import_operation_not_found",
                    "Исходная import operation не найдена",
                )
            if (
                original.status is not OperationStatus.FAILED
                or original.error_code != "import_partial_failure"
            ):
                raise ImportOrchestrationError(
                    "import_retry_not_allowed",
                    "Retry разрешён только для terminal import с partial failure",
                )
            if original.import_preview_json is None or original.import_policy_json is None:
                raise ImportOrchestrationError(
                    "import_retry_state_invalid",
                    "Исходная import operation не содержит persisted preview/plan",
                )

            policy = self.orchestrator._policy_object(original)
            original_plan = self.orchestrator._plan_from_policy(policy)
            if original_plan is None:
                raise ImportOrchestrationError(
                    "import_retry_state_invalid",
                    "Исходный immutable destination plan отсутствует",
                )
            if original_plan.plan_id != destination_plan_id:
                raise ImportOrchestrationError(
                    "import_retry_plan_mismatch",
                    "Retry должен использовать destination plan исходной operation",
                )
            try:
                frozen_mapping = ImportDestinationPlanRequest.model_validate(
                    policy.get("mapping_request", {})
                )
                preview = ImportPreviewResponse.model_validate_json(original.import_preview_json)
            except ValueError as exc:
                raise ImportOrchestrationError(
                    "import_retry_state_invalid",
                    "Persisted retry source state повреждён",
                ) from exc

            rows = sorted(original.artifacts, key=lambda item: item.id)
            planned = sorted(original_plan.artifacts, key=lambda item: item.index)
            if len(rows) != len(planned) or len(rows) != len(preview.artifacts):
                raise ImportOrchestrationError(
                    "import_retry_state_invalid",
                    "Persisted artifact outcome не совпадает с immutable destination plan",
                )
            for row, planned_item in zip(rows, planned, strict=True):
                if (
                    row.destination_plan_id != original_plan.plan_id
                    or row.destination_plan_hash != original_plan.plan_hash
                    or row.source_repository != planned_item.source_repository
                    or row.target_repository != planned_item.target_repository
                    or row.target_reference != planned_item.final_reference
                ):
                    raise ImportOrchestrationError(
                        "import_retry_state_invalid",
                        "Retry запрещён: persisted artifact snapshot не совпадает с plan",
                    )

            selected = self._select_retry_rows(rows, artifact_id)
            # Artifact rows are index-aligned with the frozen plan.
            selected_index = {id(row): position for position, row in enumerate(rows)}
            base_preview = preview

            snapshot = _RetrySourceSnapshot(
                runtime_mode=original.runtime_mode,
                runtime_mode_version=original.runtime_mode_version,
                harbor_profile_id=original.harbor_profile_id,
                harbor_profile_name=original.harbor_profile_name,
                harbor_profile_url=original.harbor_profile_url,
                bundle_filename=original.bundle_filename,
                bundle_sha256=original.bundle_sha256,
                bundle_size_bytes=original.bundle_size_bytes,
                import_storage_key=original.import_storage_key,
                import_intake_mode=original.import_intake_mode,
                source_delivery_id=original.source_delivery_id,
            )
            # Preview rows are index-aligned with the frozen plan. Build a small
            # immutable snapshot of only the selected artifacts so the retry
            # operation carries just the rows it will actually act on.
            preview_by_index = {item.index: item for item in preview.artifacts}
            selected_plan: list[tuple[_RetryPlanRow, int, str]] = []
            original_positions: list[tuple[int, str, str | None]] = []
            for row in selected:
                position = selected_index[id(row)]
                planned_item = planned[position]
                source_item = preview_by_index.get(position)
                if source_item is None:
                    raise ImportOrchestrationError(
                        "import_retry_state_invalid",
                        "Selected artifact отсутствует в persisted preview",
                    )
                original_positions.append(
                    (
                        planned_item.index,
                        planned_item.source_repository,
                        planned_item.final_reference,
                    )
                )
                selected_plan.append(
                    (
                        _RetryPlanRow(
                            # The retry operation owns a fresh, contiguous index
                            # space: its artifact rows and rebuilt plan must be
                            # positional so the existing worker/snapshot contracts
                            # (row[i] <-> plan.artifacts[i]) stay valid. The
                            # original identity is kept separately for lineage.
                            index=len(selected_plan),
                            artifact_type=planned_item.artifact_type,
                            repository=planned_item.source_repository,
                            name=planned_item.name,
                            reference=planned_item.reference,
                            version=planned_item.version,
                            source_digest=planned_item.expected_digest,
                            payload_size=planned_item.payload_size,
                            artifact_id=row.artifact_id,
                        ),
                        row.id,
                        _artifact_ref(row),
                    )
                )

        # Fail before creating retry history if the original physical bundle is gone
        # or its bound Harbor profile no longer matches the immutable operation evidence.
        try:
            self.orchestrator._bundle_paths(original_operation_id)
        except Exception as exc:  # noqa: BLE001 - normalized below
            code = getattr(exc, "code", None)
            if code in {"import_bundle_missing", "import_sidecar_missing"}:
                raise ImportOrchestrationError(
                    "import_retry_payload_missing",
                    "Staged bundle исходной операции отсутствует; требуется новый "
                    "или supplemental package для повтора импорта",
                ) from exc
            raise
        self.orchestrator._assert_operation_profile(original)

        retry_operation_id = self._create_retry_operation(
            snapshot=snapshot,
            selected_plan=selected_plan,
            base_preview=base_preview,
            actor_user_id=actor_user_id,
            actor_username=actor_username,
            original_operation_id=original_operation_id,
            artifact_id=artifact_id,
        )

        try:
            # Deliberately bypass policy-aware default resolution. The request persisted
            # with the original plan is already the frozen effective mapping snapshot.
            retry_plan = await ImportDestinationPlanOrchestrator._build_destination_plan(
                self.orchestrator,
                retry_operation_id,
                frozen_mapping,
                actor_username=actor_username,
            )
        except ImportOrchestrationError as exc:
            self._mark_prepare_failed(retry_operation_id, exc.code, exc.message)
            raise

        with self.session_factory() as session:
            retry_operation = session.get(Operation, retry_operation_id)
            if retry_operation is None or retry_operation.import_policy_json is None:
                raise ImportOrchestrationError(
                    "import_retry_state_invalid",
                    "Retry operation lost its persisted destination plan",
                )
            # The retry preview carries only the selected artifacts, so the
            # rebuilt plan covers that subset. Its identity must still match the
            # corresponding slice of the original immutable plan: no destination
            # may have moved and no bundle may have changed.
            projected_artifacts = self._project_retry_plan(
                retry_plan,
                original_plan,
                selected_original_positions=original_positions,
                retry_operation_id=retry_operation_id,
            )
            # A per-artifact retry keeps the original immutable plan id so the
            # retry stays visibly bound to the source plan it reuses. Its hash is
            # re-derived over the projected subset by the model; the reused
            # mapping is already proven identical to the original destinations.
            retry_plan = retry_plan.model_copy(
                update={
                    "artifacts": projected_artifacts,
                    "retry_of_plan_id": original_plan.plan_id,
                }
            )
            retry_policy = self.orchestrator._policy_object(retry_operation)
            retry_policy["destination_plan"] = retry_plan.model_dump(mode="json")
            retry_lineage: dict[str, object] = {
                "of_operation_id": original_operation_id,
                "source_plan_id": original_plan.plan_id,
                "source_plan_hash": original_plan.plan_hash,
                "failure_policy": _FAILURE_POLICY,
            }
            if artifact_id is not None:
                retry_lineage["artifact_id"] = artifact_id
                retry_lineage["artifact_ref"] = selected_plan[0][2]
            retry_policy["retry"] = retry_lineage
            retry_operation.import_policy_json = self.orchestrator._dump_policy(retry_policy)
            session.commit()

        return ImportRetryResponse(
            operation_id=retry_operation_id,
            retry_of_operation_id=original_operation_id,
            status=OperationStatus.READY,
            destination_plan=retry_plan,
            artifact_id=artifact_id,
            artifact_ref=selected_plan[0][2] if len(selected_plan) == 1 else None,
        )

    def _project_retry_plan(
        self,
        retry_plan: ImportDestinationPlanResponse,
        original_plan: ImportDestinationPlanResponse,
        *,
        selected_original_positions: list[tuple[int, str, str | None]],
        retry_operation_id: int,
    ) -> list[ImportDestinationArtifactPlanResponse]:
        """Bind the subset plan to the original immutable mapping.

        Every retried artifact must resolve to the exact same TARGET destination
        as in the original plan. Only the observed TARGET classification (and the
        contiguous retry index) may differ, so the immutable plan id/hash and the
        projected final references are reused verbatim instead of trusting a
        freshly resolved mapping.
        """
        message = "Frozen mapping unexpectedly resolved to a different destination plan"
        if len(retry_plan.artifacts) != len(selected_original_positions):
            self._mark_prepare_failed(retry_operation_id, "import_retry_plan_mismatch", message)
            raise ImportOrchestrationError("import_retry_plan_mismatch", message)
        original_by_index = {item.index: item for item in original_plan.artifacts}
        projected: list[ImportDestinationArtifactPlanResponse] = []
        for actual, (original_index, _, _) in zip(
            retry_plan.artifacts, selected_original_positions, strict=True
        ):
            expected = original_by_index.get(original_index)
            if expected is None or (
                actual.source_repository != expected.source_repository
                or actual.target_repository != expected.target_repository
                or actual.target_project != expected.target_project
                or actual.expected_digest != expected.expected_digest
            ):
                self._mark_prepare_failed(
                    retry_operation_id, "import_retry_plan_mismatch", message
                )
                raise ImportOrchestrationError("import_retry_plan_mismatch", message)
            if actual.classification in {
                ImportPreviewState.NEW,
                ImportPreviewState.SAME,
                ImportPreviewState.CONFLICT,
            }:
                classification = actual.classification
                target_digest = actual.target_digest
            elif actual.classification is ImportPreviewState.INVALID:
                classification = ImportPreviewState.INVALID
                target_digest = None
            else:
                # Preserve the original destination identity but report the
                # registry as currently unresolved; the worker re-inspects the
                # selected artifact immediately before any mutation.
                classification = ImportPreviewState.ERROR
                target_digest = None
            projected.append(
                expected.model_copy(
                    update={
                        "index": actual.index,
                        "classification": classification,
                        "target_digest": target_digest,
                        "error_code": (
                            actual.error_code
                            if classification is ImportPreviewState.ERROR
                            else None
                        ),
                        "message": (
                            actual.message
                            if classification is ImportPreviewState.ERROR
                            else None
                        ),
                    }
                )
            )
        return projected

    @staticmethod
    def _select_retry_rows(
        rows: list[ArtifactResult],
        artifact_id: int | None,
    ) -> list[ArtifactResult]:
        if artifact_id is not None:
            selected = [row for row in rows if row.id == artifact_id]
            if not selected:
                raise ImportOrchestrationError(
                    "import_retry_artifact_not_found",
                    "Выбранный артефакт не принадлежит исходной import operation",
                )
            if selected[0].status is ArtifactStatus.VERIFIED:
                raise ImportOrchestrationError(
                    "import_retry_not_allowed",
                    "Успешный артефакт не требует повтора",
                )
            if selected[0].status not in _RETRYABLE_ARTIFACT_STATES:
                raise ImportOrchestrationError(
                    "import_retry_not_allowed",
                    "Артефакт находится в состоянии, не допускающем повтор",
                )
            return selected
        failed = [row for row in rows if row.status in _RETRYABLE_ARTIFACT_STATES]
        if not failed:
            raise ImportOrchestrationError(
                "import_retry_not_allowed",
                "В исходной операции нет артефактов для повтора",
            )
        return failed

    def _create_retry_operation(
        self,
        *,
        snapshot: _RetrySourceSnapshot,
        selected_plan: list[tuple[_RetryPlanRow, int, str]],
        base_preview: ImportPreviewResponse,
        actor_user_id: int,
        actor_username: str,
        original_operation_id: int,
        artifact_id: int | None,
    ) -> int:
        retry_label = (
            f"artifact #{artifact_id}" if artifact_id is not None else "failed artifacts"
        )
        # Only the selected artifact rows are persisted. The retry preview keeps
        # the original bundle identity (delivery/bundle sha/size, integrity and
        # source provenance) but carries a per-artifact subset; no full preview
        # or destination plan is recomputed here.
        selected_indices = {item.index for item, _, _ in selected_plan}
        retry_preview = base_preview.model_copy(
            update={
                "operation_id": 0,
                "status": OperationStatus.READY,
                "overwrite_allowed": self.orchestrator.settings.import_allow_overwrite,
                "artifacts": [
                    self._selected_preview_item(item) for item, _, _ in selected_plan
                ],
                "artifact_integrity": [
                    item
                    for item in base_preview.artifact_integrity
                    if item.index in selected_indices
                ],
            }
        )
        with self.session_factory() as session:
            retry_operation = Operation(
                type=OperationType.IMPORT,
                status=OperationStatus.READY,
                runtime_mode=snapshot.runtime_mode,
                runtime_mode_version=snapshot.runtime_mode_version,
                harbor_profile_id=snapshot.harbor_profile_id,
                harbor_profile_name=snapshot.harbor_profile_name,
                harbor_profile_url=snapshot.harbor_profile_url,
                actor_user_id=actor_user_id,
                actor_username=actor_username,
                comment=(
                    f"Retry of import #{original_operation_id} ({retry_label}); "
                    f"failure policy: {_FAILURE_POLICY}"
                ),
                bundle_filename=snapshot.bundle_filename,
                bundle_sha256=snapshot.bundle_sha256,
                bundle_size_bytes=snapshot.bundle_size_bytes,
                import_storage_key=snapshot.import_storage_key,
                import_intake_mode=snapshot.import_intake_mode,
                source_delivery_id=snapshot.source_delivery_id,
                total_artifacts=len(selected_plan),
                progress_current=0,
                progress_total=len(selected_plan),
            )
            session.add(retry_operation)
            session.flush()
            retry_operation_id = retry_operation.id
            retry_preview = retry_preview.model_copy(update={"operation_id": retry_operation_id})
            retry_operation.import_preview_json = retry_preview.model_dump_json()
            for item, _source_artifact_id, _ref in selected_plan:
                session.add(
                    ArtifactResult(
                        operation_id=retry_operation_id,
                        artifact_type=item.artifact_type,
                        repository=item.repository,
                        name=item.name,
                        reference=item.reference,
                        version=item.version,
                        source_digest=item.source_digest,
                        size_bytes=item.payload_size,
                        artifact_id=item.artifact_id,
                        status=ArtifactStatus.PENDING,
                    )
                )
            session.commit()
        return retry_operation_id

    @staticmethod
    def _selected_preview_item(item: _RetryPlanRow) -> ImportArtifactPreviewResponse:
        return ImportArtifactPreviewResponse(
            index=item.index,
            artifact_type=item.artifact_type,
            repository=item.repository,
            name=item.name,
            reference=item.reference,
            version=item.version,
            expected_digest=item.source_digest,
            payload_size=item.payload_size,
            classification=ImportPreviewState.NEW,
        )

    def _mark_prepare_failed(self, operation_id: int, code: str, message: str) -> None:
        with self.session_factory() as session:
            operation = session.get(Operation, operation_id)
            if operation is None:
                return
            operation.status = OperationStatus.FAILED
            operation.finished_at = datetime.now(UTC)
            operation.error_code = code
            operation.error_message = message
            session.commit()


def retry_of_operation_id(operation: Operation) -> int | None:
    if operation.type is not OperationType.IMPORT or operation.import_policy_json is None:
        return None
    try:
        payload = PolicyAwareImportDestinationPlanOrchestrator._policy_object(operation)
    except ImportOrchestrationError:
        return None
    retry = payload.get("retry")
    if not isinstance(retry, dict):
        return None
    value = retry.get("of_operation_id")
    return value if isinstance(value, int) and value > 0 else None


def retry_artifact_lineage(operation: Operation) -> tuple[int | None, str | None]:
    """Return (original artifact row id, original artifact ref) for a retry operation."""
    if operation.type is not OperationType.IMPORT or operation.import_policy_json is None:
        return None, None
    try:
        payload = PolicyAwareImportDestinationPlanOrchestrator._policy_object(operation)
    except ImportOrchestrationError:
        return None, None
    retry = payload.get("retry")
    if not isinstance(retry, dict):
        return None, None
    artifact_id = retry.get("artifact_id")
    artifact_ref = retry.get("artifact_ref")
    if not isinstance(artifact_id, int) or artifact_id <= 0:
        return None, None
    return artifact_id, artifact_ref if isinstance(artifact_ref, str) else None
