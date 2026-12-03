"""Reviewer regressions: partial Bundle v2 import with a valid archive sidecar.

Scenario: the archive is structurally valid and its SHA-256 sidecar matches the
archive bytes, but the payload of one artifact was corrupted *before* the
sidecar was produced. The sidecar proves nothing about per-artifact integrity,
so only the damaged artifact must be reported invalid while the readable ones
are extracted and stay importable. Integrity checks must never be weakened:
a sidecar that does not match the archive still rejects the whole package.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import tarfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.config import PortalContour, Settings
from app.domain.bundle import BundleSource
from app.domain.bundle_v2 import PAYLOAD_CHECKSUM_MISMATCH_CODE
from app.services.bundle_package_service import (
    BundlePackageError,
    BundlePackageService,
    ContainerImagePackageInput,
    HelmChartPackageInput,
)

DIGEST = "sha256:" + "a" * 64
DELIVERY_ID = "DELIVERY-20260911-PARTIAL"


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        portal_contour=PortalContour.SOURCE,
        bundle_payload_root=tmp_path / "data",
        bundle_temp_root=tmp_path / "data" / "tmp" / "bundles",
        bundle_outgoing_root=tmp_path / "data" / "outgoing",
        bundle_extract_root=tmp_path / "data" / "verified",
        bundle_max_archive_bytes=20 * 1024 * 1024,
        bundle_max_extracted_bytes=20 * 1024 * 1024,
        bundle_max_member_count=1000,
        bundle_max_path_bytes=512,
        bundle_max_metadata_bytes=1024 * 1024,
        bundle_max_compression_ratio=1000,
    )


def _inputs(tmp_path: Path) -> list[ContainerImagePackageInput | HelmChartPackageInput]:
    data = tmp_path / "data"
    image = data / "export" / "image"
    (image / "blobs" / "sha256").mkdir(parents=True, exist_ok=True)
    (image / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}', encoding="utf-8")
    (image / "index.json").write_text('{"schemaVersion":2}', encoding="utf-8")
    (image / "blobs" / "sha256" / "abc").write_bytes(b"blob-content")
    chart = data / "packages" / "sample-1.2.3.tgz"
    chart.parent.mkdir(parents=True, exist_ok=True)
    chart.write_bytes(b"synthetic-chart-package")
    return [
        ContainerImagePackageInput(
            repository="project/app",
            reference="1.0.0",
            source_digest=DIGEST,
            source_path=image,
            payload_path="images/project-app",
        ),
        HelmChartPackageInput(
            repository="project/charts",
            name="sample",
            version="1.2.3",
            source_digest=DIGEST,
            source_path=chart,
            payload_path="charts/sample-1.2.3.tgz",
        ),
    ]


def _build(tmp_path: Path):  # type: ignore[no-untyped-def]
    service = BundlePackageService(_settings(tmp_path))
    result = service.build_bundle_unsigned_v2(
        source=BundleSource(
            contour="SOURCE",
            harbor="harbor.source.local",
            portal_version="0.1.0",
        ),
        created_by="operator",
        artifacts=_inputs(tmp_path),
        delivery_id=DELIVERY_ID,
        created_at=datetime(2026, 9, 11, 9, 0, tzinfo=UTC),
        comment="partial import review",
    )
    return service, result


def _corrupt_chart_then_publish_sidecar(tmp_path: Path, archive: Path) -> Path:
    """Rewrite the chart payload and publish a *fresh* sidecar for the result.

    The damaged archive becomes the authoritative package: its sidecar matches
    its own bytes, exactly like a bundle corrupted before handoff.
    """
    damaged = tmp_path / "damaged.htp.tar.gz"
    entries: list[tuple[tarfile.TarInfo, bytes | None]] = []
    with tarfile.open(archive, "r:gz") as source:
        for member in source.getmembers():
            stream = source.extractfile(member) if member.isfile() else None
            payload = stream.read() if stream is not None else None
            if payload is not None and member.name.endswith(".tgz"):
                payload = b"tampered-chart-package"
                member.size = len(payload)
            entries.append((member, payload))
    with damaged.open("wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", filename="", mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w") as output:
                for member, payload in entries:
                    output.addfile(member, io.BytesIO(payload) if payload is not None else None)
    digest = hashlib.sha256(damaged.read_bytes()).hexdigest()
    sidecar = damaged.with_suffix(damaged.suffix + ".sha256")
    sidecar.write_text(f"{digest}  {damaged.name}\n", encoding="utf-8")
    return sidecar


def test_original_sha_sidecar_does_not_mask_payload_corruption(tmp_path: Path) -> None:
    service, built = _build(tmp_path)
    sidecar = _corrupt_chart_then_publish_sidecar(tmp_path, built.archive_path)
    damaged = tmp_path / "damaged.htp.tar.gz"

    verified = service.verify_bundle(damaged, sidecar_path=sidecar)

    assert verified.is_bundle_v2
    by_index = {item.index: item for item in verified.artifact_integrity}
    assert by_index[0].valid is True
    assert by_index[0].checksum_verified is True
    assert by_index[1].valid is False
    assert by_index[1].checksum_verified is False
    assert by_index[1].error_code == PAYLOAD_CHECKSUM_MISMATCH_CODE
    # The declared manifest checksum is untouched: no recomputation happens.
    manifest = verified.manifest_v2
    assert manifest is not None
    assert manifest.artifacts[1].payload_sha256 == hashlib.sha256(
        b"synthetic-chart-package"
    ).hexdigest()


def test_matching_sidecar_still_rejects_a_different_archive(tmp_path: Path) -> None:
    service, built = _build(tmp_path)
    _corrupt_chart_then_publish_sidecar(tmp_path, built.archive_path)

    # Sidecar of the pristine archive must not validate the damaged bytes.
    with pytest.raises(BundlePackageError) as exc:
        service.verify_bundle(
            tmp_path / "damaged.htp.tar.gz", sidecar_path=built.sidecar_path
        )
    assert exc.value.code == "bundle_sidecar_checksum_mismatch"


def test_damaged_artifact_is_not_extracted_valid_ones_are(tmp_path: Path) -> None:
    service, built = _build(tmp_path)
    sidecar = _corrupt_chart_then_publish_sidecar(tmp_path, built.archive_path)
    damaged = tmp_path / "damaged.htp.tar.gz"
    destination = service.extract_root / "partial"

    verified = service.verify_bundle(damaged, sidecar_path=sidecar, extract_to=destination)

    assert verified.extracted_root == destination.resolve()
    assert (destination / "images" / "project-app" / "index.json").is_file()
    assert (destination / "images" / "project-app" / "blobs" / "sha256" / "abc").is_file()
    # The corrupted payload is deliberately not extracted for import.
    assert not (destination / "charts" / "sample-1.2.3.tgz").exists()
    assert (destination / "manifest.json").is_file()


def test_unreadable_payload_member_invalidates_only_that_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tar member that fails to stream is contained to its own artifact.

    Previously an unreadable payload member raised a package-wide
    ``bundle_archive_invalid``, which blocked the valid image artifact too.
    """
    service, built = _build(tmp_path)
    original_extractfile = tarfile.TarFile.extractfile

    def flaky_extractfile(self: tarfile.TarFile, member):  # type: ignore[no-untyped-def]
        if member.name.endswith(".tgz"):
            raise tarfile.ReadError("stream truncated")
        return original_extractfile(self, member)

    monkeypatch.setattr(tarfile.TarFile, "extractfile", flaky_extractfile)

    verified = service.verify_bundle(built.archive_path)

    by_index = {item.index: item for item in verified.artifact_integrity}
    assert by_index[0].valid is True
    assert by_index[1].valid is False
    assert by_index[1].error_code == PAYLOAD_CHECKSUM_MISMATCH_CODE
    assert "charts/sample-1.2.3.tgz" in (by_index[1].error_message or "")
