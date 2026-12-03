from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Enum,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin
from app.domain.bundle import ArtifactStatus, OperationStatus, OperationType


class UserRole(StrEnum):
    ADMIN = "admin"
    OPERATOR = "operator"
    VIEWER = "viewer"


class User(TimestampMixin, Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(512), nullable=False)
    role: Mapped[UserRole] = mapped_column(Enum(UserRole, native_enum=False), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    token_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_login_at: Mapped[datetime | None] = mapped_column(nullable=True)


class LoginThrottle(TimestampMixin, Base):
    __tablename__ = "login_throttles"
    __table_args__ = (
        UniqueConstraint("scope", "subject_hash", name="uq_login_throttles_scope_subject_hash"),
        CheckConstraint("failure_count >= 0", name="failure_count_nonnegative"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    subject_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    failure_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    window_started_at: Mapped[datetime] = mapped_column(nullable=False)
    locked_until: Mapped[datetime | None] = mapped_column(index=True, nullable=True)


class Operation(TimestampMixin, Base):
    __tablename__ = "operations"
    __table_args__ = (
        CheckConstraint("progress_current >= 0", name="progress_current_nonnegative"),
        CheckConstraint("progress_total >= 0", name="progress_total_nonnegative"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    delivery_id: Mapped[str | None] = mapped_column(String(96), unique=True, nullable=True)
    type: Mapped[OperationType] = mapped_column(
        Enum(OperationType, native_enum=False),
        nullable=False,
    )
    status: Mapped[OperationStatus] = mapped_column(
        Enum(OperationStatus, native_enum=False),
        nullable=False,
    )
    runtime_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    runtime_mode_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    harbor_profile_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    harbor_profile_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    harbor_profile_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    actor_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    actor_username: Mapped[str] = mapped_column(String(128), nullable=False)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(nullable=True)
    progress_current: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    progress_total: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_artifacts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    successful_artifacts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed_artifacts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    skipped_artifacts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    conflict_artifacts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    worker_token: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    worker_started_at: Mapped[datetime | None] = mapped_column(nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(nullable=True)
    cancel_requested_at: Mapped[datetime | None] = mapped_column(nullable=True)
    bundle_filename: Mapped[str | None] = mapped_column(String(192), nullable=True)
    bundle_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    bundle_size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # LEGACY (audit only): signed physical handoff metadata from Bundle v1.
    # Kept read-only so historic operations remain readable; Bundle v2 never
    # writes these columns (ADR-010, #636).
    handoff_filename: Mapped[str | None] = mapped_column(String(192), nullable=True)
    handoff_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    handoff_size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    import_storage_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    import_intake_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    source_delivery_id: Mapped[str | None] = mapped_column(String(96), nullable=True, index=True)
    # LEGACY (audit only): Ed25519 signer fingerprint recorded by signed
    # Bundle v1. Renamed from bundle_signing_key_fingerprint in migration 0013;
    # the live 2.0 workflow is unsigned and never writes it.
    legacy_bundle_signing_key_fingerprint: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    legacy_signing_metadata: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    legacy_handoff_metadata: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    import_preview_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    import_policy_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    import_receipt_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    artifacts: Mapped[list["ArtifactResult"]] = relationship(
        back_populates="operation",
        cascade="save-update, merge, refresh-expire, delete, delete-orphan",
    )


class ArtifactResult(Base):
    __tablename__ = "artifact_results"

    id: Mapped[int] = mapped_column(primary_key=True)
    operation_id: Mapped[int] = mapped_column(
        ForeignKey("operations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    artifact_type: Mapped[str] = mapped_column(String(32), nullable=False)
    repository: Mapped[str] = mapped_column(String(512), nullable=False)
    name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    reference: Mapped[str | None] = mapped_column(String(256), nullable=True)
    version: Mapped[str | None] = mapped_column(String(256), nullable=True)
    source_digest: Mapped[str | None] = mapped_column(String(128), nullable=True)
    target_digest: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source_project: Mapped[str | None] = mapped_column(String(256), nullable=True)
    source_repository: Mapped[str | None] = mapped_column(String(512), nullable=True)
    source_reference: Mapped[str | None] = mapped_column(String(256), nullable=True)
    source_version: Mapped[str | None] = mapped_column(String(256), nullable=True)
    target_project: Mapped[str | None] = mapped_column(String(256), nullable=True)
    target_repository: Mapped[str | None] = mapped_column(String(512), nullable=True)
    target_reference: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    target_version: Mapped[str | None] = mapped_column(String(256), nullable=True)
    destination_plan_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    destination_plan_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    overwrite_approved: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    status: Mapped[ArtifactStatus] = mapped_column(
        Enum(ArtifactStatus, native_enum=False),
        nullable=False,
    )
    error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(nullable=True)
    # Per-artifact state (ADR-010 §6, #637). Copied from the Bundle v2 manifest
    # artifact id so it is stable across retries of the same artifact.
    artifact_id: Mapped[str | None] = mapped_column(
        String(128), index=True, nullable=True
    )
    # Number of processing attempts. Incremented when an attempt starts so a
    # crash mid-attempt is visible as an extra attempt, not a lost one.
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # Operation-scoped staging payload (relative path under the operation
    # workspace) plus its atomic-publication evidence. The checksum/size are
    # only written after the payload passed validation and was renamed into
    # place, so an incomplete temp file never looks ready.
    payload_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    payload_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    payload_checksum: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payload_ready_at: Mapped[datetime | None] = mapped_column(nullable=True)

    operation: Mapped[Operation] = relationship(back_populates="artifacts")


class SettingMetadata(TimestampMixin, Base):
    __tablename__ = "setting_metadata"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)


class AuditEvent(TimestampMixin, Base):
    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    actor_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    actor_username: Mapped[str] = mapped_column(String(128), nullable=False)
    event_type: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    result: Mapped[str] = mapped_column(String(32), nullable=False)
    metadata_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
