from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import tarfile
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import ValidationError

from app.config import PortalContour, Settings
from app.domain.bundle import (
    ArtifactDescriptor,
    BundleManifest,
    BundleSource,
    ContainerImageArtifact,
    HelmChartArtifact,
)
from app.domain.bundle_v2 import (
    BUNDLE_FORMAT_NAME,
    BundleV2Artifact,
    BundleV2Manifest,
    BundleV2Portal,
    ContainerImageV2Artifact,
    HelmChartV2Artifact,
)
from app.domain.protocol import (
    canonical_manifest_bytes,
    canonical_v2_manifest_bytes,
    validate_archive_members,
    validate_v2_archive_members,
)
from app.services.key_material import ed25519_public_key_fingerprint
from app.services.media_handoff import MediaHandoffError, MediaHandoffService

_CRITICAL_FILES = ("manifest.json", "manifest.sig", "checksums.sha256")
# Bundle v2 (unsigned, ADR-010) only has a single canonical manifest member.
_V2_CRITICAL_FILES = ("manifest.json",)
_V2_PAYLOAD_ROOT = "artifacts"
_V2_IMAGE_MEDIA_TYPE = "application/vnd.oci.image.layout.v1+tar"
_V2_HELM_MEDIA_TYPE = "application/vnd.cncf.helm.chart.content.v1.tar+gzip"
_ALLOWED_PAYLOAD_ROOTS = {"images", "charts"}
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_DELIVERY_ID_RE = re.compile(r"^DELIVERY-[0-9]{8}-[A-Z0-9]{6,32}$")
_SAFE_TOKEN_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"

# Typed rejection for signed Bundle v1 (ADR-010 §2). Legacy bundles are not
# silently downgraded and their signature is never shown as verified.
LEGACY_BUNDLE_UNSUPPORTED_CODE = "legacy_bundle_unsupported"
LEGACY_BUNDLE_UNSUPPORTED_MESSAGE = (
    "Bundle формата 1.x подписанный и не поддерживается Portal 2.0: "
    "доверие к подписи удалено. Повторите экспорт из SOURCE с Bundle v2 "
    "(unsigned, per-artifact SHA-256)."
)


@dataclass(slots=True)
class BundlePackageError(Exception):
    code: str
    message: str

    def __str__(self) -> str:
        return self.message


@dataclass(frozen=True, slots=True)
class ContainerImagePackageInput:
    repository: str
    reference: str
    source_digest: str
    source_path: Path
    payload_path: str


@dataclass(frozen=True, slots=True)
class HelmChartPackageInput:
    repository: str
    name: str
    version: str
    source_digest: str | None
    source_path: Path
    payload_path: str


PackageArtifactInput = ContainerImagePackageInput | HelmChartPackageInput


@dataclass(frozen=True, slots=True)
class BundleBuildResult:
    manifest: BundleManifest
    archive_path: Path
    sidecar_path: Path
    handoff_path: Path
    archive_sha256: str
    archive_size: int
    handoff_sha256: str
    handoff_size: int
    signing_key_fingerprint: str


@dataclass(frozen=True, slots=True)
class BundleVerificationResult:
    # `manifest` mirrors the signed v1 shape used by downstream classifier/import
    # code. For Bundle v2 it is projected from the unsigned v2 manifest; the
    # signing fingerprint stays empty because v2 carries no signature.
    manifest: BundleManifest
    archive_sha256: str
    archive_size: int
    signing_key_fingerprint: str
    extracted_root: Path | None = None
    schema_version: str = "1.0"
    manifest_v2: BundleV2Manifest | None = None
    # Per-artifact payload integrity outcome keyed by manifest order. Only
    # invalid payload entries are listed here; valid entries are importable.
    artifact_integrity: tuple[ArtifactIntegrity, ...] = ()
    # True only for the unsigned v2 path whose checksum proves integrity relative
    # to the manifest, not source authenticity.
    integrity_sha256_verified: bool = False

    @property
    def is_bundle_v2(self) -> bool:
        return self.manifest_v2 is not None


@dataclass(frozen=True, slots=True)
class ArtifactIntegrity:
    index: int
    artifact_id: str
    payload_path: str
    valid: bool
    checksum_verified: bool
    size_bytes: int
    error_code: str | None = None
    error_message: str | None = None


class _ArchiveInspectionV2(NamedTuple):
    members: tuple[tarfile.TarInfo, ...]
    file_members: dict[str, tarfile.TarInfo]


@dataclass(frozen=True, slots=True)
class _PayloadStats:
    sha256: str
    size: int


@dataclass(frozen=True, slots=True)
class _ArchiveInspection:
    members: tuple[tarfile.TarInfo, ...]
    file_members: dict[str, tarfile.TarInfo]


class BundlePackageService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.payload_root = settings.bundle_payload_root.resolve()
        self.temp_root = settings.bundle_temp_root.resolve()
        self.outgoing_root = settings.bundle_outgoing_root.resolve()
        self.extract_root = settings.bundle_extract_root.resolve()

    def allocate_delivery_id(self, now: datetime | None = None) -> str:
        current = now or datetime.now(UTC)
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("delivery timestamp must be timezone-aware")
        date = current.astimezone(UTC).strftime("%Y%m%d")
        random_part = "".join(
            secrets.choice(_SAFE_TOKEN_ALPHABET) for _ in range(12)
        )
        return f"DELIVERY-{date}-{random_part}"

    def build_bundle(
        self,
        *,
        source: BundleSource,
        created_by: str,
        artifacts: Sequence[PackageArtifactInput],
        delivery_id: str | None = None,
        created_at: datetime | None = None,
        comment: str | None = None,
    ) -> BundleBuildResult:
        if self.settings.portal_contour is not PortalContour.SOURCE:
            raise BundlePackageError(
                "bundle_build_wrong_contour",
                "Подписанный bundle можно создавать только в контуре SOURCE",
            )
        if not artifacts:
            raise BundlePackageError(
                "bundle_artifacts_empty",
                "Bundle должен содержать артефакты",
            )
        if source.contour != "SOURCE":
            raise BundlePackageError(
                "bundle_source_invalid",
                "Bundle source contour должен быть SOURCE",
            )

        now = (created_at or datetime.now(UTC)).astimezone(UTC)
        identifier = delivery_id or self.allocate_delivery_id(now)
        if _DELIVERY_ID_RE.fullmatch(identifier) is None:
            raise BundlePackageError(
                "bundle_delivery_id_invalid",
                "delivery_id имеет неверный формат",
            )

        self._ensure_private_directory(self.temp_root)
        self.outgoing_root.mkdir(parents=True, exist_ok=True)
        archive_name = f"{identifier}.htp.tar.gz"
        final_archive = self.outgoing_root / archive_name
        final_sidecar = self.outgoing_root / f"{archive_name}.sha256"
        final_handoff = self.outgoing_root / f"{identifier}.htp-handoff.json"
        if final_archive.exists() or final_sidecar.exists() or final_handoff.exists():
            raise BundlePackageError(
                "bundle_delivery_exists",
                "Bundle с таким delivery_id уже опубликован",
            )

        reservation = self._reserve_delivery(identifier)
        try:
            private_key = self._load_signing_private_key()
            public_key = private_key.public_key()
            fingerprint = ed25519_public_key_fingerprint(public_key)
            with tempfile.TemporaryDirectory(
                prefix="bundle-build-",
                dir=self.temp_root,
            ) as name:
                workspace = Path(name)
                os.chmod(workspace, 0o700)
                content_root = workspace / "content"
                content_root.mkdir(mode=0o700)
                staged_inputs = self._stage_payloads(content_root, artifacts)
                checksum_entries = self._checksum_payload_files(
                    content_root,
                    staged_inputs,
                )
                descriptors = self._build_descriptors(
                    staged_inputs,
                    checksum_entries,
                )
                manifest = self._build_manifest(
                    identifier=identifier,
                    created_at=now,
                    created_by=created_by,
                    source=source,
                    comment=comment,
                    descriptors=descriptors,
                )
                manifest_bytes = canonical_manifest_bytes(manifest)
                (content_root / "manifest.json").write_bytes(manifest_bytes)
                (content_root / "manifest.sig").write_bytes(
                    private_key.sign(manifest_bytes)
                )
                (content_root / "checksums.sha256").write_bytes(
                    self._serialize_checksums(checksum_entries)
                )

                temporary_archive = workspace / archive_name
                self._write_deterministic_archive(content_root, temporary_archive)
                archive_sha = self._sha256_file(temporary_archive)
                archive_size = temporary_archive.stat().st_size
                self._check_archive_size(archive_size)
                self._verify_bundle(
                    temporary_archive,
                    sidecar_path=None,
                    trusted_keys=(public_key,),
                    extract_to=None,
                )
                self._atomic_publish(
                    temporary_archive,
                    final_archive,
                    final_sidecar,
                    archive_sha,
                )
                try:
                    handoff = MediaHandoffService(self.settings).build(
                        manifest=manifest,
                        bundle_path=final_archive,
                        sidecar_path=final_sidecar,
                        private_key=private_key,
                    )
                    self._atomic_publish_metadata(final_handoff, handoff.payload)
                except MediaHandoffError as exc:
                    self._rollback_completed_publication(identifier)
                    raise BundlePackageError(exc.code, exc.message) from exc
                except Exception:
                    self._rollback_completed_publication(identifier)
                    raise
        except BundlePackageError:
            raise
        except OSError as exc:
            raise BundlePackageError(
                "bundle_io_error",
                "Ошибка файловой системы при создании bundle",
            ) from exc
        finally:
            reservation.unlink(missing_ok=True)

        return BundleBuildResult(
            manifest=manifest,
            archive_path=final_archive,
            sidecar_path=final_sidecar,
            handoff_path=final_handoff,
            archive_sha256=archive_sha,
            archive_size=archive_size,
            handoff_sha256=handoff.sha256,
            handoff_size=len(handoff.payload),
            signing_key_fingerprint=fingerprint,
        )

    def verify_bundle(
        self,
        archive_path: Path,
        *,
        sidecar_path: Path | None = None,
        extract_to: Path | None = None,
    ) -> BundleVerificationResult:
        # Auto-detect the bundle generation. Bundle v2 (unsigned) is the
        # supported 2.0 format; a signed Bundle v1 is rejected with a typed
        # error instead of falling back to legacy signature verification.
        try:
            self._reject_legacy_v1(archive_path)
        except BundlePackageError as exc:
            # Preserve archive-limit/bomb diagnostics that only the v2
            # inspection surfaces (e.g. member count, compression ratio).
            if exc.code != LEGACY_BUNDLE_UNSUPPORTED_CODE:
                raise
            try:
                self._probe_v2_archive(archive_path)
            except BundlePackageError as probe:
                if probe.code in {
                    "bundle_member_limit_exceeded",
                    "bundle_archive_size_exceeded",
                    "bundle_extracted_size_exceeded",
                    "bundle_compression_ratio_exceeded",
                }:
                    raise probe from exc
            raise
        return self._verify_bundle_v2(
            archive_path,
            sidecar_path=sidecar_path,
            extract_to=extract_to,
        )

    def _probe_v2_archive(self, archive_path: Path) -> None:
        archive = archive_path.resolve()
        archive_size = archive.stat().st_size
        self._check_archive_size(archive_size)
        with tarfile.open(archive, mode="r:gz") as bundle:
            self._inspect_archive_v2(bundle, archive_size)

    def verify_bundle_legacy_v1(
        self,
        archive_path: Path,
        *,
        sidecar_path: Path | None = None,
        extract_to: Path | None = None,
    ) -> BundleVerificationResult:
        """Signed Bundle v1 verifier kept ONLY for legacy tests/fixtures.

        The production 2.0 import path never calls this. Signing/trust code is
        removed separately in #636.
        """
        return self._verify_bundle(
            archive_path,
            sidecar_path=sidecar_path,
            trusted_keys=self._load_trusted_public_keys(),
            extract_to=extract_to,
        )

    def _reject_legacy_v1(self, archive_path: Path) -> None:
        archive = archive_path.resolve()
        if not archive.is_file() or archive.is_symlink():
            # Let the v2 path raise the canonical "not found" error.
            return
        try:
            with tarfile.open(archive, mode="r:gz") as bundle:
                names = {member.name for member in bundle}
                if "manifest.json" not in names:
                    return
                member = bundle.getmember("manifest.json")
                if not member.isfile() or member.size > self.settings.bundle_max_metadata_bytes:
                    return
                stream = bundle.extractfile(member)
                if stream is None:
                    return
                raw = stream.read(self.settings.bundle_max_metadata_bytes + 1)
        except (tarfile.TarError, OSError, KeyError):
            # Unreadable archives are reported by the v2 verifier.
            return
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(payload, dict):
            return
        version = payload.get("schema_version")
        legacy = (
            "manifest.sig" in names
            or "checksums.sha256" in names
            or (isinstance(version, str) and version.startswith("1."))
            or ("format" not in payload and isinstance(version, str))
        )
        if legacy:
            raise BundlePackageError(
                LEGACY_BUNDLE_UNSUPPORTED_CODE,
                LEGACY_BUNDLE_UNSUPPORTED_MESSAGE,
            )

    def _verify_bundle(
        self,
        archive_path: Path,
        *,
        sidecar_path: Path | None,
        trusted_keys: Sequence[Ed25519PublicKey],
        extract_to: Path | None,
    ) -> BundleVerificationResult:
        archive = archive_path.resolve()
        if not archive.is_file() or archive.is_symlink():
            raise BundlePackageError("bundle_not_found", "Bundle archive не найден")
        archive_size = archive.stat().st_size
        self._check_archive_size(archive_size)
        archive_sha = self._sha256_file(archive)
        if sidecar_path is not None:
            self._verify_sidecar(sidecar_path, archive, archive_sha)

        extracted: Path | None = None
        try:
            with tarfile.open(archive, mode="r:gz") as bundle:
                inspection = self._inspect_archive(bundle, archive_size)
                manifest_bytes = self._read_small_member(
                    bundle,
                    "manifest.json",
                    inspection,
                )
                signature = self._read_small_member(
                    bundle,
                    "manifest.sig",
                    inspection,
                )
                checksums_bytes = self._read_small_member(
                    bundle,
                    "checksums.sha256",
                    inspection,
                )
                manifest_payload = self._parse_canonical_manifest(manifest_bytes)
                self._require_supported_major(manifest_payload)
                self._validate_json_schema(manifest_payload)
                fingerprint = self._verify_signature(
                    manifest_bytes,
                    signature,
                    trusted_keys,
                )
                try:
                    manifest = BundleManifest.model_validate(manifest_payload)
                except ValidationError as exc:
                    raise BundlePackageError(
                        "bundle_manifest_invalid",
                        "Manifest не прошёл semantic validation",
                    ) from exc

                checksums = self._parse_checksums(checksums_bytes)
                self._validate_payload_layout(manifest, inspection, checksums)
                self._verify_payload_checksums(bundle, inspection, checksums)
                self._verify_descriptor_metadata(manifest, checksums, inspection)
                if extract_to is not None:
                    extracted = self._extract_verified_members(
                        bundle,
                        inspection,
                        extract_to,
                    )
        except BundlePackageError:
            raise
        except (tarfile.TarError, OSError) as exc:
            raise BundlePackageError(
                "bundle_archive_invalid",
                "Bundle archive повреждён или не читается",
            ) from exc

        return BundleVerificationResult(
            manifest=manifest,
            archive_sha256=archive_sha,
            archive_size=archive_size,
            signing_key_fingerprint=fingerprint,
            extracted_root=extracted,
        )

    # ------------------------------------------------------------------
    # Bundle v2 (unsigned, ADR-010): tar.gz + canonical manifest.json.
    # No signature, trust fingerprint, key metadata or signed handoff.
    # ------------------------------------------------------------------
    def build_bundle_legacy_v1(
        self,
        *,
        source: BundleSource,
        created_by: str,
        artifacts: Sequence[PackageArtifactInput],
        delivery_id: str | None = None,
        created_at: datetime | None = None,
        comment: str | None = None,
    ) -> BundleBuildResult:
        """Signed Bundle v1 builder kept ONLY for legacy tests/fixtures (#636)."""
        return self.build_bundle(
            source=source,
            created_by=created_by,
            artifacts=artifacts,
            delivery_id=delivery_id,
            created_at=created_at,
            comment=comment,
        )

    def build_bundle_v2(
        self,
        *,
        source: BundleSource,
        created_by: str,
        artifacts: Sequence[PackageArtifactInput],
        delivery_id: str | None = None,
        created_at: datetime | None = None,
        comment: str | None = None,
        portal_version: str | None = None,
        media_types: Sequence[str | None] | None = None,
    ) -> BundleBuildResult:
        if not artifacts:
            raise BundlePackageError(
                "bundle_artifacts_empty",
                "Bundle должен содержать артефакты",
            )
        if source.contour != "SOURCE":
            raise BundlePackageError(
                "bundle_source_invalid",
                "Bundle source contour должен быть SOURCE",
            )
        if media_types is not None and len(media_types) != len(artifacts):
            raise BundlePackageError(
                "bundle_media_type_invalid",
                "media_types должен совпадать по длине с artifacts",
            )

        now = (created_at or datetime.now(UTC)).astimezone(UTC)
        identifier = delivery_id or self.allocate_delivery_id(now)
        if _DELIVERY_ID_RE.fullmatch(identifier) is None:
            raise BundlePackageError(
                "bundle_delivery_id_invalid",
                "delivery_id имеет неверный формат",
            )

        self._ensure_private_directory(self.temp_root)
        self.outgoing_root.mkdir(parents=True, exist_ok=True)
        archive_name = f"{identifier}.htp.tar.gz"
        final_archive = self.outgoing_root / archive_name
        final_sidecar = self.outgoing_root / f"{archive_name}.sha256"
        if final_archive.exists() or final_sidecar.exists():
            raise BundlePackageError(
                "bundle_delivery_exists",
                "Bundle с таким delivery_id уже опубликован",
            )

        version = portal_version or source.portal_version or self.settings.app_version
        reservation = self._reserve_delivery(identifier)
        try:
            with tempfile.TemporaryDirectory(
                prefix="bundle-build-v2-",
                dir=self.temp_root,
            ) as name:
                workspace = Path(name)
                os.chmod(workspace, 0o700)
                content_root = workspace / "content"
                content_root.mkdir(mode=0o700)
                staged_inputs = self._stage_payloads_v2(content_root, artifacts)
                checksum_entries = self._checksum_payload_files(
                    content_root,
                    staged_inputs,
                )
                descriptors = self._build_descriptors_v2(
                    staged_inputs,
                    checksum_entries,
                    media_types=media_types,
                )
                manifest = self._build_manifest_v2(
                    identifier=identifier,
                    created_at=now,
                    created_by=created_by,
                    portal_version=version,
                    source=source,
                    comment=comment,
                    descriptors=descriptors,
                )
                manifest_bytes = canonical_v2_manifest_bytes(manifest)
                (content_root / "manifest.json").write_bytes(manifest_bytes)

                temporary_archive = workspace / archive_name
                self._write_deterministic_archive(content_root, temporary_archive)
                archive_sha = self._sha256_file(temporary_archive)
                archive_size = temporary_archive.stat().st_size
                self._check_archive_size(archive_size)
                self._verify_bundle_v2(
                    temporary_archive,
                    sidecar_path=None,
                    extract_to=None,
                )
                self._atomic_publish(
                    temporary_archive,
                    final_archive,
                    final_sidecar,
                    archive_sha,
                )
        except BundlePackageError:
            raise
        except OSError as exc:
            raise BundlePackageError(
                "bundle_io_error",
                "Ошибка файловой системы при создании bundle",
            ) from exc
        finally:
            reservation.unlink(missing_ok=True)

        return BundleBuildResult(
            manifest=BundleManifest(
                schema_version="1.1" if source.registry_type == "nexus" else "1.0",
                delivery_id=manifest.delivery_id,
                created_at=manifest.created_at,
                created_by=manifest.portal.created_by,
                source=manifest.source,
                comment=manifest.comment,
                artifacts=manifest.to_v1_artifacts(),
            ),
            archive_path=final_archive,
            sidecar_path=final_sidecar,
            handoff_path=final_archive,
            archive_sha256=archive_sha,
            archive_size=archive_size,
            handoff_sha256=archive_sha,
            handoff_size=archive_size,
            signing_key_fingerprint="",
        )

    def build_bundle_unsigned_v2(
        self,
        *,
        source: BundleSource,
        created_by: str,
        artifacts: Sequence[PackageArtifactInput],
        delivery_id: str | None = None,
        created_at: datetime | None = None,
        comment: str | None = None,
        media_types: Sequence[str | None] | None = None,
    ) -> BundleBuildResult:
        return self.build_bundle_v2(
            source=source,
            created_by=created_by,
            artifacts=artifacts,
            delivery_id=delivery_id,
            created_at=created_at,
            comment=comment,
            media_types=media_types,
        )

    def build_unsigned_bundle(
        self,
        *,
        source: BundleSource,
        created_by: str,
        artifacts: Sequence[PackageArtifactInput],
        delivery_id: str | None = None,
        created_at: datetime | None = None,
        comment: str | None = None,
        portal_version: str | None = None,
        media_types: Sequence[str | None] | None = None,
    ) -> BundleBuildResult:
        """Build an unsigned Bundle v2 (production export path, ADR-010)."""
        return self.build_bundle_v2(
            source=source,
            created_by=created_by,
            artifacts=artifacts,
            delivery_id=delivery_id,
            created_at=created_at,
            comment=comment,
            portal_version=portal_version,
            media_types=media_types,
        )

    def verify_bundle_v2(
        self,
        archive_path: Path,
        *,
        sidecar_path: Path | None = None,
        extract_to: Path | None = None,
    ) -> BundleVerificationResult:
        return self._verify_bundle_v2(
            archive_path,
            sidecar_path=sidecar_path,
            extract_to=extract_to,
        )

    def _verify_bundle_v2(
        self,
        archive_path: Path,
        *,
        sidecar_path: Path | None,
        extract_to: Path | None,
    ) -> BundleVerificationResult:
        archive = archive_path.resolve()
        if not archive.is_file() or archive.is_symlink():
            raise BundlePackageError("bundle_not_found", "Bundle archive не найден")
        archive_size = archive.stat().st_size
        self._check_archive_size(archive_size)
        archive_sha = self._sha256_file(archive)
        if sidecar_path is not None:
            self._verify_sidecar(sidecar_path, archive, archive_sha)

        extracted: Path | None = None
        integrity: tuple[ArtifactIntegrity, ...] = ()
        try:
            with tarfile.open(archive, mode="r:gz") as bundle:
                inspection = self._inspect_archive_v2(bundle, archive_size)
                manifest_bytes = self._read_small_member(
                    bundle,
                    "manifest.json",
                    inspection,
                )
                manifest_payload = self._parse_canonical_v2_manifest(manifest_bytes)
                self._require_v2_schema(manifest_payload)
                self._validate_json_schema_v2(manifest_payload)
                try:
                    manifest = BundleV2Manifest.model_validate(manifest_payload)
                except ValidationError as exc:
                    raise BundlePackageError(
                        "bundle_manifest_invalid",
                        "Manifest v2 не прошёл semantic validation",
                    ) from exc
                self._validate_payload_layout_v2(manifest, inspection)
                integrity = self._verify_payload_checksums_v2(
                    bundle,
                    inspection,
                    manifest,
                )
                if extract_to is not None:
                    valid_paths = {
                        item.payload_path for item in integrity if item.valid
                    }
                    extracted = self._extract_verified_members_v2(
                        bundle,
                        inspection,
                        extract_to,
                        valid_paths=valid_paths,
                    )
        except BundlePackageError:
            raise
        except (tarfile.TarError, OSError) as exc:
            raise BundlePackageError(
                "bundle_archive_invalid",
                "Bundle archive повреждён или не читается",
            ) from exc

        projected = BundleManifest(
            schema_version="1.1" if manifest.source.registry_type == "nexus" else "1.0",
            delivery_id=manifest.delivery_id,
            created_at=manifest.created_at,
            created_by=manifest.portal.created_by,
            source=manifest.source,
            comment=manifest.comment,
            artifacts=manifest.to_v1_artifacts(),
        )
        return BundleVerificationResult(
            manifest=projected,
            archive_sha256=archive_sha,
            archive_size=archive_size,
            signing_key_fingerprint="",
            extracted_root=extracted,
            schema_version=manifest.schema_version,
            manifest_v2=manifest,
            artifact_integrity=integrity,
            integrity_sha256_verified=True,
        )

    def _stage_payloads_v2(
        self,
        workspace: Path,
        artifacts: Sequence[PackageArtifactInput],
    ) -> tuple[PackageArtifactInput, ...]:
        roots: list[PurePosixPath] = []
        staged: list[PackageArtifactInput] = []
        for artifact in artifacts:
            payload_path = PurePosixPath(artifact.payload_path)
            normalized = payload_path.as_posix()
            self._validate_member_name(normalized)
            if normalized != artifact.payload_path or len(payload_path.parts) < 2:
                raise BundlePackageError(
                    "bundle_payload_path_invalid",
                    "Payload path должен быть нормализованным relative POSIX path",
                )
            if any(self._paths_overlap(payload_path, existing) for existing in roots):
                raise BundlePackageError(
                    "bundle_payload_overlap",
                    "Payload paths разных артефактов не должны пересекаться",
                )
            roots.append(payload_path)
            source = artifact.source_path.resolve()
            self._require_under_payload_root(source)
            destination = workspace.joinpath(*payload_path.parts)
            if isinstance(artifact, ContainerImagePackageInput):
                if not source.is_dir() or source.is_symlink():
                    raise BundlePackageError(
                        "bundle_image_payload_invalid",
                        "Container image payload должен быть каталогом OCI image-layout",
                    )
                self._copy_directory_snapshot(source, destination)
            else:
                if (
                    not source.is_file()
                    or source.is_symlink()
                    or source.suffix != ".tgz"
                ):
                    raise BundlePackageError(
                        "bundle_chart_payload_invalid",
                        "Helm payload должен быть обычным .tgz файлом",
                    )
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, destination)
                os.chmod(destination, 0o600)
            staged.append(artifact)
        return tuple(staged)

    @staticmethod
    def _v2_artifact_id(artifact: PackageArtifactInput, index: int) -> str:
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", artifact.payload_path).strip("-")
        if len(safe) > 96:
            safe = safe[:96]
        return f"artifact-{index + 1}-{safe}" if safe else f"artifact-{index + 1}"

    def _build_descriptors_v2(
        self,
        artifacts: Sequence[PackageArtifactInput],
        checksums: dict[str, tuple[str, int]],
        *,
        media_types: Sequence[str | None] | None,
    ) -> list[BundleV2Artifact]:
        descriptors: list[BundleV2Artifact] = []
        for index, artifact in enumerate(artifacts):
            stats = self._payload_stats(artifact.payload_path, checksums)
            declared = media_types[index] if media_types is not None else None
            identifier = self._v2_artifact_id(artifact, index)
            if isinstance(artifact, ContainerImagePackageInput):
                descriptors.append(
                    ContainerImageV2Artifact(
                        id=identifier,
                        type="container-image",
                        media_type=declared or _V2_IMAGE_MEDIA_TYPE,
                        repository=artifact.repository,
                        reference=artifact.reference,
                        source_reference=f"{artifact.repository}:{artifact.reference}",
                        source_digest=artifact.source_digest,
                        digest=artifact.source_digest,
                        size_bytes=stats.size,
                        payload_path=artifact.payload_path,
                        payload_sha256=stats.sha256,
                        payload_size=stats.size,
                    )
                )
            else:
                descriptors.append(
                    HelmChartV2Artifact(
                        id=identifier,
                        type="helm-chart",
                        media_type=declared or _V2_HELM_MEDIA_TYPE,
                        repository=artifact.repository,
                        name=artifact.name,
                        version=artifact.version,
                        source_reference=f"{artifact.repository}/{artifact.name}:{artifact.version}",
                        source_digest=artifact.source_digest,
                        digest=artifact.source_digest or stats.sha256,
                        size_bytes=stats.size,
                        payload_path=artifact.payload_path,
                        payload_sha256=stats.sha256,
                        payload_size=stats.size,
                    )
                )
        return descriptors

    @staticmethod
    def _build_manifest_v2(
        *,
        identifier: str,
        created_at: datetime,
        created_by: str,
        portal_version: str,
        source: BundleSource,
        comment: str | None,
        descriptors: list[BundleV2Artifact],
    ) -> BundleV2Manifest:
        try:
            return BundleV2Manifest(
                format=BUNDLE_FORMAT_NAME,
                schema_version="2.0",
                delivery_id=identifier,
                created_at=created_at,
                portal=BundleV2Portal(version=portal_version, created_by=created_by),
                source=source,
                comment=comment,
                artifacts=descriptors,
            )
        except ValidationError as exc:
            raise BundlePackageError(
                "bundle_manifest_invalid",
                "Не удалось сформировать корректный manifest v2",
            ) from exc

    def _inspect_archive_v2(
        self,
        archive: tarfile.TarFile,
        archive_size: int,
    ) -> _ArchiveInspectionV2:
        collected: list[tarfile.TarInfo] = []
        for member in archive:
            if len(collected) >= self.settings.bundle_max_member_count:
                raise BundlePackageError(
                    "bundle_member_limit_exceeded",
                    "Bundle содержит слишком много archive members",
                )
            collected.append(member)
        members = tuple(collected)
        try:
            validate_v2_archive_members(members)
        except ValueError as exc:
            raise BundlePackageError("bundle_archive_unsafe", str(exc)) from exc

        file_members: dict[str, tarfile.TarInfo] = {}
        total_size = 0
        for member in members:
            normalized = member.name.rstrip("/") if member.isdir() else member.name
            self._validate_member_name(normalized)
            if member.isfile():
                total_size += member.size
                if total_size > self.settings.bundle_max_extracted_bytes:
                    raise BundlePackageError(
                        "bundle_extracted_size_exceeded",
                        "Распакованный размер bundle превышает настроенный лимит",
                    )
                file_members[normalized] = member
        if archive_size > 0:
            ratio = total_size / archive_size
            if ratio > self.settings.bundle_max_compression_ratio:
                raise BundlePackageError(
                    "bundle_compression_ratio_exceeded",
                    "Bundle отклонён по лимиту коэффициента распаковки",
                )
        return _ArchiveInspectionV2(members=members, file_members=file_members)

    def _parse_canonical_v2_manifest(self, manifest_bytes: bytes) -> dict[str, Any]:
        try:
            payload = json.loads(manifest_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BundlePackageError(
                "bundle_manifest_invalid",
                "manifest.json содержит неверный JSON",
            ) from exc
        if not isinstance(payload, dict):
            raise BundlePackageError(
                "bundle_manifest_invalid",
                "manifest.json должен быть JSON object",
            )
        canonical = json.dumps(
            self._drop_nulls(payload),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        if manifest_bytes != canonical:
            raise BundlePackageError(
                "bundle_manifest_not_canonical",
                "manifest.json не соответствует canonical serialization v2",
            )
        version = payload.get("schema_version")
        if isinstance(version, str) and version.startswith("1."):
            raise BundlePackageError(
                "legacy_bundle_unsupported",
                LEGACY_BUNDLE_UNSUPPORTED_MESSAGE,
            )
        return payload

    @staticmethod
    def _require_v2_schema(payload: dict[str, Any]) -> None:
        version = payload.get("schema_version")
        fmt = payload.get("format")
        if fmt != BUNDLE_FORMAT_NAME or version != "2.0":
            raise BundlePackageError(
                "bundle_schema_unsupported",
                "Неподдерживаемая версия bundle schema (ожидается Bundle v2)",
            )

    def _validate_json_schema_v2(self, payload: dict[str, Any]) -> None:
        validator = Draft202012Validator(
            self._load_manifest_schema_v2(),
            format_checker=FormatChecker(),
        )
        errors = sorted(
            validator.iter_errors(payload),
            key=lambda error: list(error.absolute_path),
        )
        if errors:
            raise BundlePackageError(
                "bundle_schema_invalid",
                "manifest.json v2 не прошёл JSON Schema validation",
            )

    @staticmethod
    def _load_manifest_schema_v2() -> dict[str, Any]:
        schema_file = resources.files("app.domain").joinpath(
            "manifest-v2.schema.json"
        )
        try:
            payload = json.loads(schema_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BundlePackageError(
                "bundle_schema_runtime_invalid",
                "Runtime JSON Schema v2 недоступна или повреждена",
            ) from exc
        if not isinstance(payload, dict):
            raise BundlePackageError(
                "bundle_schema_runtime_invalid",
                "Runtime JSON Schema v2 некорректна",
            )
        return payload

    def _validate_payload_layout_v2(
        self,
        manifest: BundleV2Manifest,
        inspection: _ArchiveInspectionV2,
    ) -> None:
        payload_files = set(inspection.file_members) - set(_V2_CRITICAL_FILES)
        roots: list[PurePosixPath] = []
        covered: set[str] = set()
        for artifact in manifest.artifacts:
            root = PurePosixPath(artifact.payload_path)
            self._validate_member_name(artifact.payload_path)
            if artifact.payload_path != root.as_posix():
                raise BundlePackageError(
                    "bundle_payload_path_invalid",
                    "Payload path должен быть нормализованным relative POSIX path",
                )
            if any(self._paths_overlap(root, existing) for existing in roots):
                raise BundlePackageError(
                    "bundle_payload_overlap",
                    "Manifest содержит пересекающиеся payload paths",
                )
            roots.append(root)
            root_name = root.as_posix()
            if isinstance(artifact, ContainerImageV2Artifact):
                if root_name in inspection.file_members:
                    raise BundlePackageError(
                        "bundle_image_payload_invalid",
                        "Container image payload должен быть каталогом",
                    )
                matches = {
                    path
                    for path in payload_files
                    if path.startswith(root_name + "/")
                }
            else:
                if not root_name.endswith(".tgz"):
                    raise BundlePackageError(
                        "bundle_chart_payload_invalid",
                        "Helm payload должен быть .tgz файлом",
                    )
                matches = {root_name} if root_name in payload_files else set()
            if not matches:
                raise BundlePackageError(
                    "bundle_payload_missing",
                    f"Payload отсутствует: {root_name}",
                )
            covered.update(matches)
        if covered != payload_files:
            raise BundlePackageError(
                "bundle_payload_undeclared",
                "Archive содержит payload, не объявленный в manifest",
            )

    def _verify_payload_checksums_v2(
        self,
        archive: tarfile.TarFile,
        inspection: _ArchiveInspectionV2,
        manifest: BundleV2Manifest,
    ) -> tuple[ArtifactIntegrity, ...]:
        # Compute the checksum of the whole payload of every artifact. A corrupt
        # payload only invalidates its own artifact; other valid payloads remain
        # importable. Damage to the declared file set (missing/undeclared) is a
        # structural rejection handled by the layout check.
        results: list[ArtifactIntegrity] = []
        for index, artifact in enumerate(manifest.artifacts):
            root_name = artifact.payload_path
            if isinstance(artifact, ContainerImageV2Artifact):
                paths = sorted(
                    path
                    for path in inspection.file_members
                    if path.startswith(root_name + "/")
                )
            else:
                paths = [root_name]
            actual: dict[str, tuple[str, int]] = {}
            for path in paths:
                member = inspection.file_members[path]
                stream = archive.extractfile(member)
                if stream is None:
                    raise BundlePackageError(
                        "bundle_archive_invalid",
                        f"Не удалось прочитать {path}",
                    )
                digest = hashlib.sha256()
                while chunk := stream.read(1024 * 1024):
                    digest.update(chunk)
                actual[path] = (digest.hexdigest(), member.size)
            stats = self._payload_stats(root_name, actual)
            if (
                stats.sha256 == artifact.payload_sha256
                and stats.size == artifact.payload_size
            ):
                results.append(
                    ArtifactIntegrity(
                        index=index,
                        artifact_id=artifact.id,
                        payload_path=root_name,
                        valid=True,
                        checksum_verified=True,
                        size_bytes=stats.size,
                    )
                )
            else:
                results.append(
                    ArtifactIntegrity(
                        index=index,
                        artifact_id=artifact.id,
                        payload_path=root_name,
                        valid=False,
                        checksum_verified=False,
                        size_bytes=stats.size,
                        error_code="bundle_payload_checksum_mismatch",
                        error_message=(
                            "SHA-256 payload не совпадает с manifest: "
                            f"{root_name}"
                        ),
                    )
                )
        return tuple(results)

    def _extract_verified_members_v2(
        self,
        archive: tarfile.TarFile,
        inspection: _ArchiveInspectionV2,
        destination: Path,
        *,
        valid_paths: set[str],
    ) -> Path:
        target = destination.resolve()
        try:
            target.relative_to(self.extract_root)
        except ValueError as exc:
            raise BundlePackageError(
                "bundle_extract_path_outside_root",
                "Каталог распаковки должен находиться внутри configured extract root",
            ) from exc
        if target.exists():
            raise BundlePackageError(
                "bundle_extract_destination_exists",
                "Каталог распаковки должен отсутствовать",
            )
        self.extract_root.mkdir(parents=True, exist_ok=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = Path(
            tempfile.mkdtemp(prefix="bundle-extract-v2-", dir=target.parent)
        )
        os.chmod(temporary, 0o700)
        try:
            for member in inspection.members:
                name = member.name.rstrip("/") if member.isdir() else member.name
                if not member.isdir() and not self._v2_member_is_valid(name, valid_paths):
                    # Corrupt payload is intentionally not extracted; its
                    # artifact stays invalid while valid ones remain importable.
                    continue
                path = temporary.joinpath(*PurePosixPath(name).parts)
                if member.isdir():
                    path.mkdir(parents=True, exist_ok=True, mode=0o700)
                    continue
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                stream = archive.extractfile(member)
                if stream is None:
                    raise BundlePackageError(
                        "bundle_archive_invalid",
                        f"Не удалось извлечь {name}",
                    )
                with path.open("xb") as output:
                    shutil.copyfileobj(stream, output, length=1024 * 1024)
                os.chmod(path, 0o600)
            os.replace(temporary, target)
        except Exception:
            shutil.rmtree(temporary, ignore_errors=True)
            raise
        return target

    @staticmethod
    def _v2_member_is_valid(name: str, valid_paths: set[str]) -> bool:
        if name == "manifest.json":
            return True
        return any(
            name == root or name.startswith(root + "/") for root in valid_paths
        )

    @staticmethod
    def _build_manifest(
        *,
        identifier: str,
        created_at: datetime,
        created_by: str,
        source: BundleSource,
        comment: str | None,
        descriptors: list[ArtifactDescriptor],
    ) -> BundleManifest:
        try:
            return BundleManifest(
                schema_version="1.1" if source.registry_type == "nexus" else "1.0",
                delivery_id=identifier,
                created_at=created_at,
                created_by=created_by,
                source=source,
                comment=comment,
                artifacts=descriptors,
            )
        except ValidationError as exc:
            raise BundlePackageError(
                "bundle_manifest_invalid",
                "Не удалось сформировать корректный manifest",
            ) from exc

    def _stage_payloads(
        self,
        workspace: Path,
        artifacts: Sequence[PackageArtifactInput],
    ) -> tuple[PackageArtifactInput, ...]:
        roots: list[PurePosixPath] = []
        staged: list[PackageArtifactInput] = []
        for artifact in artifacts:
            payload_path = self._validate_payload_destination(artifact)
            if any(self._paths_overlap(payload_path, existing) for existing in roots):
                raise BundlePackageError(
                    "bundle_payload_overlap",
                    "Payload paths разных артефактов не должны пересекаться",
                )
            roots.append(payload_path)
            source = artifact.source_path.resolve()
            self._require_under_payload_root(source)
            destination = workspace.joinpath(*payload_path.parts)
            if isinstance(artifact, ContainerImagePackageInput):
                if not source.is_dir() or source.is_symlink():
                    raise BundlePackageError(
                        "bundle_image_payload_invalid",
                        "Container image payload должен быть каталогом OCI image-layout",
                    )
                self._copy_directory_snapshot(source, destination)
            else:
                if (
                    not source.is_file()
                    or source.is_symlink()
                    or source.suffix != ".tgz"
                ):
                    raise BundlePackageError(
                        "bundle_chart_payload_invalid",
                        "Helm payload должен быть обычным .tgz файлом",
                    )
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, destination)
                os.chmod(destination, 0o600)
            staged.append(artifact)
        return tuple(staged)

    def _copy_directory_snapshot(self, source: Path, destination: Path) -> None:
        destination.mkdir(parents=True, exist_ok=False, mode=0o700)
        count = 0
        total = 0
        for current, dir_names, file_names in os.walk(source, followlinks=False):
            current_path = Path(current)
            relative = current_path.relative_to(source)
            target_dir = destination / relative
            target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            for name in sorted(dir_names):
                if (current_path / name).is_symlink():
                    raise BundlePackageError(
                        "bundle_payload_unsafe_type",
                        "Symlink внутри payload запрещён",
                    )
            for name in sorted(file_names):
                child = current_path / name
                info = child.lstat()
                if not stat.S_ISREG(info.st_mode):
                    raise BundlePackageError(
                        "bundle_payload_unsafe_type",
                        "Payload содержит неподдерживаемый тип файла",
                    )
                count += 1
                total += info.st_size
                self._check_payload_limits(count, total)
                target = target_dir / name
                shutil.copyfile(child, target)
                os.chmod(target, 0o600)

    def _checksum_payload_files(
        self,
        workspace: Path,
        artifacts: Sequence[PackageArtifactInput],
    ) -> dict[str, tuple[str, int]]:
        entries: dict[str, tuple[str, int]] = {}
        for artifact in artifacts:
            root = PurePosixPath(artifact.payload_path)
            staged = workspace.joinpath(*root.parts)
            if staged.is_file():
                candidates = (staged,)
            else:
                candidates = tuple(
                    sorted(path for path in staged.rglob("*") if path.is_file())
                )
            if not candidates:
                raise BundlePackageError(
                    "bundle_payload_empty",
                    "Payload не содержит файлов",
                )
            for file_path in candidates:
                relative = file_path.relative_to(workspace).as_posix()
                self._validate_member_name(relative)
                entries[relative] = (
                    self._sha256_file(file_path),
                    file_path.stat().st_size,
                )
        return dict(sorted(entries.items()))

    def _build_descriptors(
        self,
        artifacts: Sequence[PackageArtifactInput],
        checksums: dict[str, tuple[str, int]],
    ) -> list[ArtifactDescriptor]:
        descriptors: list[ArtifactDescriptor] = []
        for artifact in artifacts:
            stats = self._payload_stats(artifact.payload_path, checksums)
            if isinstance(artifact, ContainerImagePackageInput):
                descriptor: ArtifactDescriptor = ContainerImageArtifact(
                    repository=artifact.repository,
                    reference=artifact.reference,
                    source_digest=artifact.source_digest,
                    payload_path=artifact.payload_path,
                    payload_sha256=stats.sha256,
                    payload_size=stats.size,
                )
            else:
                descriptor = HelmChartArtifact(
                    repository=artifact.repository,
                    name=artifact.name,
                    version=artifact.version,
                    source_digest=artifact.source_digest,
                    payload_path=artifact.payload_path,
                    payload_sha256=stats.sha256,
                    payload_size=stats.size,
                )
            descriptors.append(descriptor)
        return descriptors

    def _write_deterministic_archive(
        self,
        workspace: Path,
        archive_path: Path,
    ) -> None:
        entries = sorted(path for path in workspace.rglob("*") if not path.is_symlink())
        with archive_path.open("wb") as raw:
            with gzip.GzipFile(
                fileobj=raw,
                mode="wb",
                filename="",
                mtime=0,
            ) as compressed:
                with tarfile.open(
                    fileobj=compressed,
                    mode="w",
                    format=tarfile.PAX_FORMAT,
                ) as archive:
                    for path in entries:
                        relative = path.relative_to(workspace).as_posix()
                        self._validate_member_name(relative)
                        info = tarfile.TarInfo(
                            relative + ("/" if path.is_dir() else "")
                        )
                        info.uid = 0
                        info.gid = 0
                        info.uname = ""
                        info.gname = ""
                        info.mtime = 0
                        if path.is_dir():
                            info.type = tarfile.DIRTYPE
                            info.mode = 0o755
                            archive.addfile(info)
                        elif path.is_file():
                            info.size = path.stat().st_size
                            info.mode = 0o644
                            with path.open("rb") as stream:
                                archive.addfile(info, stream)
                        else:
                            raise BundlePackageError(
                                "bundle_payload_unsafe_type",
                                "Неподдерживаемый тип файла при упаковке",
                            )

    def _inspect_archive(
        self,
        archive: tarfile.TarFile,
        archive_size: int,
    ) -> _ArchiveInspection:
        collected: list[tarfile.TarInfo] = []
        for member in archive:
            if len(collected) >= self.settings.bundle_max_member_count:
                raise BundlePackageError(
                    "bundle_member_limit_exceeded",
                    "Bundle содержит слишком много archive members",
                )
            collected.append(member)
        members = tuple(collected)
        try:
            validate_archive_members(members)
        except ValueError as exc:
            raise BundlePackageError("bundle_archive_unsafe", str(exc)) from exc

        file_members: dict[str, tarfile.TarInfo] = {}
        total_size = 0
        for member in members:
            normalized = member.name.rstrip("/") if member.isdir() else member.name
            self._validate_member_name(normalized)
            self._validate_top_level(normalized)
            if member.isfile():
                total_size += member.size
                if total_size > self.settings.bundle_max_extracted_bytes:
                    raise BundlePackageError(
                        "bundle_extracted_size_exceeded",
                        "Распакованный размер bundle превышает настроенный лимит",
                    )
                file_members[normalized] = member
        if archive_size > 0:
            ratio = total_size / archive_size
            if ratio > self.settings.bundle_max_compression_ratio:
                raise BundlePackageError(
                    "bundle_compression_ratio_exceeded",
                    "Bundle отклонён по лимиту коэффициента распаковки",
                )
        return _ArchiveInspection(members=members, file_members=file_members)

    @staticmethod
    def _validate_top_level(name: str) -> None:
        if name in _CRITICAL_FILES:
            return
        first = PurePosixPath(name).parts[0]
        if first not in _ALLOWED_PAYLOAD_ROOTS:
            raise BundlePackageError(
                "bundle_archive_unsafe",
                f"Archive member вне разрешённого top-level: {name}",
            )

    def _read_small_member(
        self,
        archive: tarfile.TarFile,
        path: str,
        inspection: _ArchiveInspection | _ArchiveInspectionV2,
    ) -> bytes:
        member = inspection.file_members.get(path)
        if member is None:
            raise BundlePackageError(
                "bundle_required_file_invalid",
                f"{path} должен быть файлом",
            )
        if member.size > self.settings.bundle_max_metadata_bytes:
            raise BundlePackageError(
                "bundle_metadata_too_large",
                f"{path} превышает допустимый размер",
            )
        stream = archive.extractfile(member)
        if stream is None:
            raise BundlePackageError(
                "bundle_archive_invalid",
                f"Не удалось прочитать {path}",
            )
        payload = stream.read(self.settings.bundle_max_metadata_bytes + 1)
        if len(payload) > self.settings.bundle_max_metadata_bytes:
            raise BundlePackageError(
                "bundle_metadata_too_large",
                f"{path} превышает допустимый размер",
            )
        return payload

    def _parse_canonical_manifest(self, manifest_bytes: bytes) -> dict[str, Any]:
        try:
            payload = json.loads(manifest_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BundlePackageError(
                "bundle_manifest_invalid",
                "manifest.json содержит неверный JSON",
            ) from exc
        if not isinstance(payload, dict):
            raise BundlePackageError(
                "bundle_manifest_invalid",
                "manifest.json должен быть JSON object",
            )
        canonical = json.dumps(
            self._drop_nulls(payload),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        if manifest_bytes != canonical:
            raise BundlePackageError(
                "bundle_manifest_not_canonical",
                "manifest.json не соответствует canonical serialization v1",
            )
        return payload

    @staticmethod
    def _drop_nulls(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                key: BundlePackageService._drop_nulls(item)
                for key, item in value.items()
                if item is not None
            }
        if isinstance(value, list):
            return [BundlePackageService._drop_nulls(item) for item in value]
        return value

    @staticmethod
    def _require_supported_major(payload: dict[str, Any]) -> None:
        version = payload.get("schema_version")
        if not isinstance(version, str) or not version.startswith("1."):
            raise BundlePackageError(
                "bundle_schema_unsupported",
                "Неподдерживаемая major-версия bundle schema",
            )

    def _validate_json_schema(self, payload: dict[str, Any]) -> None:
        validator = Draft202012Validator(
            self._load_manifest_schema(),
            format_checker=FormatChecker(),
        )
        errors = sorted(
            validator.iter_errors(payload),
            key=lambda error: list(error.absolute_path),
        )
        if errors:
            raise BundlePackageError(
                "bundle_schema_invalid",
                "manifest.json не прошёл JSON Schema validation",
            )

    @staticmethod
    def _load_manifest_schema() -> dict[str, Any]:
        schema_file = resources.files("app.domain").joinpath(
            "manifest-v1.schema.json"
        )
        try:
            payload = json.loads(schema_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BundlePackageError(
                "bundle_schema_runtime_invalid",
                "Runtime JSON Schema недоступна или повреждена",
            ) from exc
        if not isinstance(payload, dict):
            raise BundlePackageError(
                "bundle_schema_runtime_invalid",
                "Runtime JSON Schema некорректна",
            )
        return payload

    def _verify_signature(
        self,
        manifest_bytes: bytes,
        signature: bytes,
        trusted_keys: Sequence[Ed25519PublicKey],
    ) -> str:
        if len(signature) != 64:
            raise BundlePackageError(
                "bundle_signature_invalid",
                "Ed25519 signature имеет неверный размер",
            )
        for key in trusted_keys:
            try:
                key.verify(signature, manifest_bytes)
            except InvalidSignature:
                continue
            return ed25519_public_key_fingerprint(key)
        raise BundlePackageError(
            "bundle_signature_untrusted",
            "Подпись bundle не подтверждается настроенными trusted SOURCE keys",
        )

    def _parse_checksums(self, payload: bytes) -> dict[str, str]:
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise BundlePackageError(
                "bundle_checksums_invalid",
                "checksums.sha256 должен быть UTF-8",
            ) from exc
        entries: dict[str, str] = {}
        for line in text.splitlines():
            if not line:
                raise BundlePackageError(
                    "bundle_checksums_invalid",
                    "Пустая checksum-строка запрещена",
                )
            if len(line) < 67 or line[64:66] != "  ":
                raise BundlePackageError(
                    "bundle_checksums_invalid",
                    "Неверный формат checksum-строки",
                )
            digest = line[:64]
            path = line[66:]
            if _SHA256_RE.fullmatch(digest) is None:
                raise BundlePackageError(
                    "bundle_checksums_invalid",
                    "Неверный SHA-256 в checksums",
                )
            self._validate_member_name(path)
            if path in _CRITICAL_FILES or path in entries:
                raise BundlePackageError(
                    "bundle_checksums_invalid",
                    "Duplicate/critical checksum path",
                )
            entries[path] = digest
        if not entries:
            raise BundlePackageError(
                "bundle_checksums_invalid",
                "checksums.sha256 не содержит payload",
            )
        return entries

    def _validate_payload_layout(
        self,
        manifest: BundleManifest,
        inspection: _ArchiveInspection,
        checksums: dict[str, str],
    ) -> None:
        archive_payload_files = set(inspection.file_members) - set(_CRITICAL_FILES)
        if archive_payload_files != set(checksums):
            raise BundlePackageError(
                "bundle_payload_layout_mismatch",
                "Checksum file set не совпадает с payload files в archive",
            )
        roots: list[PurePosixPath] = []
        covered: set[str] = set()
        for artifact in manifest.artifacts:
            root = PurePosixPath(artifact.payload_path)
            if any(self._paths_overlap(root, existing) for existing in roots):
                raise BundlePackageError(
                    "bundle_payload_overlap",
                    "Manifest содержит пересекающиеся payload paths",
                )
            roots.append(root)
            root_name = root.as_posix()
            matches = {
                path
                for path in checksums
                if path == root_name or path.startswith(root_name + "/")
            }
            if not matches:
                raise BundlePackageError(
                    "bundle_payload_missing",
                    f"Payload отсутствует: {root_name}",
                )
            covered.update(matches)
            if isinstance(artifact, ContainerImageArtifact):
                if root.parts[0] != "images" or root_name in inspection.file_members:
                    raise BundlePackageError(
                        "bundle_image_payload_invalid",
                        "Container image payload должен быть каталогом внутри images/",
                    )
            else:
                if root.parts[0] != "charts" or not root_name.endswith(".tgz"):
                    raise BundlePackageError(
                        "bundle_chart_payload_invalid",
                        "Helm payload должен быть .tgz файлом внутри charts/",
                    )
                if root_name not in inspection.file_members:
                    raise BundlePackageError(
                        "bundle_chart_payload_invalid",
                        "Helm payload descriptor должен указывать на файл",
                    )
        if covered != set(checksums):
            raise BundlePackageError(
                "bundle_payload_undeclared",
                "Archive содержит payload, не объявленный в manifest",
            )

    def _verify_payload_checksums(
        self,
        archive: tarfile.TarFile,
        inspection: _ArchiveInspection,
        checksums: dict[str, str],
    ) -> None:
        for path, expected in checksums.items():
            member = inspection.file_members[path]
            stream = archive.extractfile(member)
            if stream is None:
                raise BundlePackageError(
                    "bundle_archive_invalid",
                    f"Не удалось прочитать {path}",
                )
            digest = hashlib.sha256()
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
            if digest.hexdigest() != expected:
                raise BundlePackageError(
                    "bundle_payload_checksum_mismatch",
                    f"SHA-256 payload не совпадает: {path}",
                )

    def _verify_descriptor_metadata(
        self,
        manifest: BundleManifest,
        checksums: dict[str, str],
        inspection: _ArchiveInspection,
    ) -> None:
        combined = {
            path: (checksums[path], inspection.file_members[path].size)
            for path in checksums
        }
        for artifact in manifest.artifacts:
            stats = self._payload_stats(artifact.payload_path, combined)
            if (
                stats.sha256 != artifact.payload_sha256
                or stats.size != artifact.payload_size
            ):
                raise BundlePackageError(
                    "bundle_payload_metadata_mismatch",
                    f"Payload metadata не совпадает: {artifact.payload_path}",
                )

    @staticmethod
    def _payload_stats(
        payload_path: str,
        checksums: dict[str, tuple[str, int]],
    ) -> _PayloadStats:
        prefix = payload_path + "/"
        matches = [
            (path, digest, size)
            for path, (digest, size) in checksums.items()
            if path == payload_path or path.startswith(prefix)
        ]
        if not matches:
            raise BundlePackageError(
                "bundle_payload_missing",
                f"Payload отсутствует: {payload_path}",
            )
        matches.sort(key=lambda item: item[0])
        total_size = sum(item[2] for item in matches)
        if len(matches) == 1 and matches[0][0] == payload_path:
            return _PayloadStats(sha256=matches[0][1], size=total_size)
        canonical = "".join(
            f"{digest}  {path}\n" for path, digest, _size in matches
        ).encode()
        return _PayloadStats(
            sha256=hashlib.sha256(canonical).hexdigest(),
            size=total_size,
        )

    def _extract_verified_members(
        self,
        archive: tarfile.TarFile,
        inspection: _ArchiveInspection,
        destination: Path,
    ) -> Path:
        target = destination.resolve()
        try:
            target.relative_to(self.extract_root)
        except ValueError as exc:
            raise BundlePackageError(
                "bundle_extract_path_outside_root",
                "Каталог распаковки должен находиться внутри configured extract root",
            ) from exc
        if target.exists():
            raise BundlePackageError(
                "bundle_extract_destination_exists",
                "Каталог распаковки должен отсутствовать",
            )
        self.extract_root.mkdir(parents=True, exist_ok=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = Path(
            tempfile.mkdtemp(prefix="bundle-extract-", dir=target.parent)
        )
        os.chmod(temporary, 0o700)
        try:
            for member in inspection.members:
                name = member.name.rstrip("/") if member.isdir() else member.name
                path = temporary.joinpath(*PurePosixPath(name).parts)
                if member.isdir():
                    path.mkdir(parents=True, exist_ok=True, mode=0o700)
                    continue
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                stream = archive.extractfile(member)
                if stream is None:
                    raise BundlePackageError(
                        "bundle_archive_invalid",
                        f"Не удалось извлечь {name}",
                    )
                with path.open("xb") as output:
                    shutil.copyfileobj(stream, output, length=1024 * 1024)
                os.chmod(path, 0o600)
            os.replace(temporary, target)
        except Exception:
            shutil.rmtree(temporary, ignore_errors=True)
            raise
        return target

    def _reserve_delivery(self, identifier: str) -> Path:
        reservation = self.outgoing_root / f".{identifier}.reserve"
        try:
            descriptor = os.open(
                reservation,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
        except FileExistsError as exc:
            raise BundlePackageError(
                "bundle_delivery_exists",
                "Bundle с таким delivery_id уже создаётся",
            ) from exc
        os.close(descriptor)
        return reservation

    def _atomic_publish(
        self,
        temporary_archive: Path,
        final_archive: Path,
        final_sidecar: Path,
        archive_sha: str,
    ) -> None:
        self.outgoing_root.mkdir(parents=True, exist_ok=True)
        sidecar_tmp = self.outgoing_root / (
            f".{final_sidecar.name}.{secrets.token_hex(6)}.tmp"
        )
        published_archive = False
        try:
            os.replace(temporary_archive, final_archive)
            published_archive = True
            sidecar_tmp.write_text(
                f"{archive_sha}  {final_archive.name}\n",
                encoding="utf-8",
            )
            os.chmod(sidecar_tmp, 0o600)
            os.replace(sidecar_tmp, final_sidecar)
        except Exception:
            final_sidecar.unlink(missing_ok=True)
            if published_archive:
                final_archive.unlink(missing_ok=True)
            raise
        finally:
            sidecar_tmp.unlink(missing_ok=True)

    def _rollback_completed_publication(self, delivery_id: str) -> None:
        # Legacy package service owns all delivery paths after publishing.
        (self.outgoing_root / f"{delivery_id}.htp-handoff.json").unlink(missing_ok=True)
        (self.outgoing_root / f"{delivery_id}.htp.tar.gz.sha256").unlink(missing_ok=True)
        (self.outgoing_root / f"{delivery_id}.htp.tar.gz").unlink(missing_ok=True)

    def _atomic_publish_metadata(self, destination: Path, payload: bytes) -> None:
        temporary = self.outgoing_root / (
            f".{destination.name}.{secrets.token_hex(6)}.tmp"
        )
        try:
            with temporary.open("xb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, destination)
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        finally:
            temporary.unlink(missing_ok=True)

    def _verify_sidecar(
        self,
        sidecar_path: Path,
        archive: Path,
        actual_sha: str,
    ) -> None:
        sidecar = sidecar_path.resolve()
        if not sidecar.is_file() or sidecar.is_symlink():
            raise BundlePackageError(
                "bundle_sidecar_invalid",
                "Bundle sidecar не найден",
            )
        if sidecar.stat().st_size > self.settings.bundle_max_metadata_bytes:
            raise BundlePackageError(
                "bundle_sidecar_invalid",
                "Bundle sidecar слишком большой",
            )
        try:
            text = sidecar.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise BundlePackageError(
                "bundle_sidecar_invalid",
                "Bundle sidecar не читается",
            ) from exc
        expected = f"{actual_sha}  {archive.name}\n"
        if text != expected:
            raise BundlePackageError(
                "bundle_sidecar_checksum_mismatch",
                "Bundle sidecar не подтверждает SHA-256 archive",
            )

    def _load_signing_private_key(self) -> Ed25519PrivateKey:
        path = self.settings.bundle_signing_private_key_file.absolute()
        material = self._read_key_material(path, private_key=True)
        try:
            key = serialization.load_pem_private_key(material, password=None)
        except (ValueError, TypeError) as exc:
            raise BundlePackageError(
                "bundle_signing_key_invalid",
                "SOURCE signing private key не читается как PEM Ed25519 key",
            ) from exc
        if not isinstance(key, Ed25519PrivateKey):
            raise BundlePackageError(
                "bundle_signing_key_invalid",
                "SOURCE signing key должен быть Ed25519 private key",
            )
        return key

    def _load_trusted_public_keys(self) -> tuple[Ed25519PublicKey, ...]:
        directory = self.settings.bundle_trusted_public_keys_dir.absolute()
        if not directory.is_dir() or directory.is_symlink():
            raise BundlePackageError(
                "bundle_trust_not_configured",
                "Каталог trusted SOURCE public keys не настроен",
            )
        key_files = sorted(directory.glob("*.pem"))
        if not key_files or len(key_files) > self.settings.bundle_max_trusted_keys:
            raise BundlePackageError(
                "bundle_trust_not_configured",
                "Количество trusted SOURCE public keys недопустимо",
            )
        keys: list[Ed25519PublicKey] = []
        for path in key_files:
            material = self._read_key_material(path, private_key=False)
            try:
                key = serialization.load_pem_public_key(material)
            except (ValueError, TypeError) as exc:
                raise BundlePackageError(
                    "bundle_trusted_key_invalid",
                    f"Trusted public key некорректен: {path.name}",
                ) from exc
            if not isinstance(key, Ed25519PublicKey):
                raise BundlePackageError(
                    "bundle_trusted_key_invalid",
                    f"Trusted key должен быть Ed25519 public key: {path.name}",
                )
            keys.append(key)
        return tuple(keys)

    def _read_key_material(self, path: Path, *, private_key: bool) -> bytes:
        limit = self.settings.bundle_key_material_max_bytes
        if private_key:
            error_code = "bundle_signing_key_invalid"
            invalid_message = "Signing key должен быть обычным файлом"
            oversized_message = "SOURCE signing private key превышает допустимый размер"
            read_message = "SOURCE signing private key не читается как PEM Ed25519 key"
            missing_code = "bundle_signing_key_not_configured"
            missing_message = "SOURCE signing private key не настроен"
            permission_message = "Signing private key должен быть недоступен group/other"
        else:
            error_code = "bundle_trusted_key_invalid"
            invalid_message = f"Trusted key должен быть обычным файлом: {path.name}"
            oversized_message = (
                f"Trusted public key превышает допустимый размер: {path.name}"
            )
            read_message = f"Trusted public key некорректен: {path.name}"
            missing_code = error_code
            missing_message = f"Trusted public key недоступен: {path.name}"
            permission_message = ""

        try:
            before = path.lstat()
        except OSError as exc:
            raise BundlePackageError(missing_code, missing_message) from exc

        if not stat.S_ISREG(before.st_mode):
            raise BundlePackageError(error_code, invalid_message)
        if private_key and stat.S_IMODE(before.st_mode) & 0o077:
            raise BundlePackageError(
                "bundle_signing_key_permissions",
                permission_message,
            )
        if before.st_size > limit:
            raise BundlePackageError(error_code, oversized_message)

        flags = os.O_RDONLY
        flags |= getattr(os, "O_CLOEXEC", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        # Avoid blocking if a path is swapped for a FIFO between lstat/open.
        flags |= getattr(os, "O_NONBLOCK", 0)
        try:
            descriptor = os.open(path, flags)
        except OSError as exc:
            raise BundlePackageError(error_code, read_message) from exc

        material = b""
        try:
            opened = os.fstat(descriptor)
            after = path.lstat()
            same_file = (before.st_dev, before.st_ino) == (opened.st_dev, opened.st_ino)
            same_path = (opened.st_dev, opened.st_ino) == (after.st_dev, after.st_ino)
            if (
                not stat.S_ISREG(opened.st_mode)
                or not stat.S_ISREG(after.st_mode)
                or not same_file
                or not same_path
            ):
                raise BundlePackageError(error_code, invalid_message)
            if private_key and stat.S_IMODE(opened.st_mode) & 0o077:
                raise BundlePackageError(
                    "bundle_signing_key_permissions",
                    permission_message,
                )
            if opened.st_size > limit:
                raise BundlePackageError(error_code, oversized_message)

            with os.fdopen(descriptor, "rb") as stream:
                descriptor = -1
                material = stream.read(limit + 1)
        except BundlePackageError:
            raise
        except OSError as exc:
            raise BundlePackageError(error_code, read_message) from exc
        finally:
            if descriptor >= 0:
                os.close(descriptor)

        if len(material) > limit:
            raise BundlePackageError(error_code, oversized_message)
        return material

    def _validate_payload_destination(
        self,
        artifact: PackageArtifactInput,
    ) -> PurePosixPath:
        path = PurePosixPath(artifact.payload_path)
        normalized = path.as_posix()
        self._validate_member_name(normalized)
        if normalized != artifact.payload_path or len(path.parts) < 2:
            raise BundlePackageError(
                "bundle_payload_path_invalid",
                "Payload path должен быть нормализованным relative POSIX path",
            )
        if isinstance(artifact, ContainerImagePackageInput):
            if path.parts[0] != "images":
                raise BundlePackageError(
                    "bundle_payload_path_invalid",
                    "Container image payload должен находиться внутри images/",
                )
        elif path.parts[0] != "charts" or not path.name.endswith(".tgz"):
            raise BundlePackageError(
                "bundle_payload_path_invalid",
                "Helm payload должен быть .tgz внутри charts/",
            )
        return path

    def _validate_member_name(self, name: str) -> None:
        path = PurePosixPath(name)
        if (
            not name
            or path.is_absolute()
            or ".." in path.parts
            or "." in path.parts
            or "\\" in name
            or "\x00" in name
            or "\n" in name
            or "\r" in name
            or len(name.encode("utf-8")) > self.settings.bundle_max_path_bytes
        ):
            raise BundlePackageError(
                "bundle_archive_unsafe",
                f"Небезопасный bundle path: {name!r}",
            )

    def _require_under_payload_root(self, path: Path) -> None:
        try:
            path.relative_to(self.payload_root)
        except ValueError as exc:
            raise BundlePackageError(
                "bundle_payload_outside_root",
                "Payload source находится вне configured payload root",
            ) from exc

    def _check_archive_size(self, size: int) -> None:
        if size <= 0 or size > self.settings.bundle_max_archive_bytes:
            raise BundlePackageError(
                "bundle_archive_size_exceeded",
                "Размер bundle archive недопустим или превышает configured limit",
            )

    def _check_payload_limits(self, count: int, size: int) -> None:
        if count > self.settings.bundle_max_member_count:
            raise BundlePackageError(
                "bundle_member_limit_exceeded",
                "Payload содержит слишком много файлов",
            )
        if size > self.settings.bundle_max_extracted_bytes:
            raise BundlePackageError(
                "bundle_extracted_size_exceeded",
                "Payload превышает configured extracted-size limit",
            )

    @staticmethod
    def _serialize_checksums(entries: dict[str, tuple[str, int]]) -> bytes:
        return "".join(
            f"{digest}  {path}\n"
            for path, (digest, _size) in entries.items()
        ).encode()

    @staticmethod
    def _paths_overlap(left: PurePosixPath, right: PurePosixPath) -> bool:
        return left == right or left in right.parents or right in left.parents

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _ensure_private_directory(path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path, 0o700)
