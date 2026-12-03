from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.config import PortalContour, Settings
from app.domain.bundle import BundleSource
from app.services import bundle_package_service as package_module
from app.services.bundle_package_service import (
    LEGACY_BUNDLE_UNSUPPORTED_CODE,
    BundlePackageError,
    BundlePackageService,
    ContainerImagePackageInput,
    HelmChartPackageInput,
)

DIGEST = "sha256:" + "a" * 64
DELIVERY_ID = "DELIVERY-20260911-ABC123"


def _settings(
    tmp_path: Path,
    *,
    contour: PortalContour = PortalContour.SOURCE,
    **overrides: object,
) -> Settings:
    defaults: dict[str, object] = {
        "portal_contour": contour,
        "bundle_payload_root": tmp_path / "data",
        "bundle_temp_root": tmp_path / "data" / "tmp" / "bundles",
        "bundle_outgoing_root": tmp_path / "data" / "outgoing",
        "bundle_extract_root": tmp_path / "data" / "verified",
        "bundle_max_archive_bytes": 20 * 1024 * 1024,
        "bundle_max_extracted_bytes": 20 * 1024 * 1024,
        "bundle_max_member_count": 1000,
        "bundle_max_path_bytes": 512,
        "bundle_max_metadata_bytes": 1024 * 1024,
        "bundle_max_compression_ratio": 1000,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)  # type: ignore[arg-type]


def _inputs(tmp_path: Path) -> list[ContainerImagePackageInput | HelmChartPackageInput]:
    data = tmp_path / "data"
    image = data / "export" / "image"
    (image / "blobs" / "sha256").mkdir(parents=True, exist_ok=True)
    (image / "oci-layout").write_text(
        '{"imageLayoutVersion":"1.0.0"}', encoding="utf-8"
    )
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


def _build(
    tmp_path: Path,
    settings: Settings | None = None,
    *,
    media_types: tuple[str | None, ...] | None = None,
):  # type: ignore[no-untyped-def]
    effective = settings or _settings(tmp_path)
    service = BundlePackageService(effective)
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
        comment="offline release",
        media_types=media_types,
    )
    return service, result


def _archive_members(path: Path) -> dict[str, bytes]:
    members: dict[str, bytes] = {}
    with tarfile.open(path, "r:gz") as archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            stream = archive.extractfile(member)
            assert stream is not None
            members[member.name] = stream.read()
    return members


def test_unsigned_v2_contains_no_keys_or_signing_metadata(tmp_path: Path) -> None:
    service, result = _build(tmp_path)
    service.verify_bundle(result.archive_path)
    members = _archive_members(result.archive_path)

    # Bundle v2 is unsigned: no signature, checksum sidecar or key material.
    assert set(members) == {"manifest.json"} | {
        name for name in members if name.startswith(("images/", "charts/"))
    }
    assert not {"manifest.sig", "checksums.sha256"} & set(members)
    assert not any(
        name.lower().endswith((".pem", ".key", ".pub", ".crt", ".sig"))
        for name in members
    )

    manifest = json.loads(members["manifest.json"])
    forbidden = ("signature", "trust", "fingerprint", "public_key", "private_key")
    serialized = json.dumps(manifest).lower()
    for token in forbidden:
        assert token not in serialized
    for artifact in manifest["artifacts"]:
        keys = set(artifact)
        assert "payload_sha256" in keys and "payload_size" in keys
        for token in forbidden:
            assert not any(token in key for key in keys)

    # Build/verify results expose no signing attributes at all.
    assert not hasattr(result, "signing_key_fingerprint")
    assert not hasattr(result, "handoff_path")


def _canonical(payload: dict[str, object]) -> bytes:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()


def _rewrite_archive(
    source: Path,
    destination: Path,
    transform: Callable[[str, bytes], bytes | None],
    *,
    extra: list[tuple[tarfile.TarInfo, bytes | None]] | None = None,
) -> None:
    entries: list[tuple[tarfile.TarInfo, bytes | None]] = []
    with tarfile.open(source, "r:gz") as archive:
        for member in archive.getmembers():
            stream = archive.extractfile(member) if member.isfile() else None
            payload = stream.read() if stream is not None else None
            if payload is not None:
                payload = transform(member.name, payload)
                if payload is None:
                    continue
                member.size = len(payload)
            entries.append((member, payload))
    if extra:
        entries.extend(extra)
    with destination.open("wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", filename="", mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w") as archive:
                for member, payload in entries:
                    if member.isfile() and payload is not None:
                        member.size = len(payload)
                    archive.addfile(
                        member, io.BytesIO(payload) if payload is not None else None
                    )


def _manifest_of(archive_path: Path) -> dict[str, object]:
    with tarfile.open(archive_path, "r:gz") as archive:
        stream = archive.extractfile("manifest.json")
        assert stream is not None
        return json.loads(stream.read())


def test_unsigned_v2_round_trip_with_per_artifact_sha256(tmp_path: Path) -> None:
    service, built = _build(tmp_path)

    assert built.archive_path.is_file()
    assert built.sidecar_path.is_file()
    # No signed handoff is produced by the unsigned path.
    assert not (built.sidecar_path.parent / f"{DELIVERY_ID}.htp-handoff.json").exists()

    manifest = _manifest_of(built.archive_path)
    assert manifest["format"] == "htp-bundle"
    assert manifest["schema_version"] == "2.0"
    assert manifest["delivery_id"] == DELIVERY_ID
    assert manifest["portal"] == {"version": "0.1.0", "created_by": "operator"}
    assert "signature" not in json.dumps(manifest).lower()
    assert "fingerprint" not in json.dumps(manifest).lower()
    assert "key" not in json.dumps(manifest).lower()
    artifacts = manifest["artifacts"]
    assert isinstance(artifacts, list) and len(artifacts) == 2
    for artifact in artifacts:
        assert len(artifact["payload_sha256"]) == 64
        assert artifact["payload_path"].startswith(("images/", "charts/"))
        assert artifact["id"]
        assert artifact["digest"].startswith("sha256:")

    verified = service.verify_bundle(
        built.archive_path, sidecar_path=built.sidecar_path
    )
    assert verified.is_bundle_v2
    assert verified.integrity_sha256_verified is True
    assert not hasattr(verified, "signing_key_fingerprint")
    assert verified.schema_version == "2.0"
    assert all(item.valid and item.checksum_verified for item in verified.artifact_integrity)
    assert len(verified.manifest.artifacts) == 2


def test_media_type_is_recorded_when_provided(tmp_path: Path) -> None:
    service, built = _build(
        tmp_path,
        media_types=(
            "application/vnd.oci.image.manifest.v1+json",
            "application/vnd.cncf.helm.chart.content.v1.tar+gzip",
        ),
    )
    manifest = _manifest_of(built.archive_path)
    assert manifest["artifacts"][0]["media_type"] == (
        "application/vnd.oci.image.manifest.v1+json"
    )
    verified = service.verify_bundle(built.archive_path)
    assert verified.is_bundle_v2


def test_corrupt_payload_invalidates_only_that_artifact(tmp_path: Path) -> None:
    service, built = _build(tmp_path)
    tampered = tmp_path / "one-corrupt-payload.tar.gz"

    _rewrite_archive(
        built.archive_path,
        tampered,
        lambda name, payload: (
            b"tampered-chart" if name.endswith(".tgz") else payload
        ),
    )

    verified = service.verify_bundle(tampered)
    by_index = {item.index: item for item in verified.artifact_integrity}
    assert by_index[0].valid is True
    assert by_index[0].checksum_verified is True
    assert by_index[1].valid is False
    assert by_index[1].checksum_verified is False
    assert by_index[1].error_code == "bundle_payload_checksum_mismatch"


def test_invalid_payload_is_not_extracted_valid_ones_are(tmp_path: Path) -> None:
    service, built = _build(tmp_path)
    tampered = tmp_path / "extract-mixed.tar.gz"
    _rewrite_archive(
        built.archive_path,
        tampered,
        lambda name, payload: (
            b"tampered-chart" if name.endswith(".tgz") else payload
        ),
    )
    destination = service.extract_root / "mixed"
    verified = service.verify_bundle(tampered, extract_to=destination)

    assert verified.extracted_root == destination.resolve()
    assert (destination / "images" / "project-app" / "index.json").is_file()
    assert not (destination / "charts" / "sample-1.2.3.tgz").exists()


def test_corrupt_manifest_rejects_entire_bundle(tmp_path: Path) -> None:
    service, built = _build(tmp_path)

    def corrupt(name: str, payload: bytes) -> bytes:
        if name != "manifest.json":
            return payload
        return b"{not-json"

    tampered = tmp_path / "corrupt-manifest.tar.gz"
    _rewrite_archive(built.archive_path, tampered, corrupt)
    with pytest.raises(BundlePackageError) as exc:
        service.verify_bundle(tampered)
    assert exc.value.code == "bundle_manifest_invalid"


def test_non_canonical_manifest_is_rejected(tmp_path: Path) -> None:
    service, built = _build(tmp_path)

    def reserialise(name: str, payload: bytes) -> bytes:
        if name != "manifest.json":
            return payload
        # Pretty-printed (non-canonical) JSON must be rejected.
        return json.dumps(json.loads(payload), indent=2).encode()

    tampered = tmp_path / "non-canonical.tar.gz"
    _rewrite_archive(built.archive_path, tampered, reserialise)
    with pytest.raises(BundlePackageError) as exc:
        service.verify_bundle(tampered)
    assert exc.value.code == "bundle_manifest_not_canonical"


def test_manifest_tamper_that_breaks_payload_digest_is_structural(tmp_path: Path) -> None:
    service, built = _build(tmp_path)

    def drop_artifact(name: str, payload: bytes) -> bytes:
        if name != "manifest.json":
            return payload
        manifest = json.loads(payload)
        manifest["artifacts"] = manifest["artifacts"][:1]
        return _canonical(manifest)

    tampered = tmp_path / "dropped-artifact.tar.gz"
    _rewrite_archive(built.archive_path, tampered, drop_artifact)
    with pytest.raises(BundlePackageError) as exc:
        service.verify_bundle(tampered)
    # A declared artifact missing from the manifest now leaves archive payload
    # undeclared: whole bundle rejected, not a per-artifact soft failure.
    assert exc.value.code == "bundle_payload_undeclared"


def test_path_traversal_member_is_rejected(tmp_path: Path) -> None:
    service, built = _build(tmp_path)
    traversal = tarfile.TarInfo("../escape.txt")
    traversal.size = 5
    tampered = tmp_path / "traversal.tar.gz"
    _rewrite_archive(
        built.archive_path,
        tampered,
        lambda _name, payload: payload,
        extra=[(traversal, b"evil!")],
    )
    with pytest.raises(BundlePackageError) as exc:
        service.verify_bundle(tampered)
    assert exc.value.code == "bundle_archive_unsafe"


def test_symlink_member_is_rejected(tmp_path: Path) -> None:
    service, built = _build(tmp_path)
    link = tarfile.TarInfo("charts/evil-link")
    link.type = tarfile.SYMTYPE
    link.linkname = "/etc/passwd"
    tampered = tmp_path / "symlink.tar.gz"
    _rewrite_archive(
        built.archive_path,
        tampered,
        lambda _name, payload: payload,
        extra=[(link, None)],
    )
    with pytest.raises(BundlePackageError) as exc:
        service.verify_bundle(tampered)
    assert exc.value.code == "bundle_archive_unsafe"


def _inject_extra_members(
    source: Path,
    destination: Path,
    count: int,
    *,
    size: int = 0,
) -> None:
    extra: list[tuple[tarfile.TarInfo, bytes | None]] = []
    for index in range(count):
        member = tarfile.TarInfo(f"artifacts/padding/{index}.bin")
        extra.append((member, b"x" * size))
    _rewrite_archive(
        source, destination, lambda _name, payload: payload, extra=extra
    )


def test_member_count_bomb_is_rejected(tmp_path: Path) -> None:
    service, built = _build(tmp_path)
    service.settings = service.settings.model_copy(
        update={"bundle_max_member_count": 6}
    )
    bomb = tmp_path / "member-bomb.tar.gz"
    _inject_extra_members(built.archive_path, bomb, count=10)

    with pytest.raises(BundlePackageError) as exc:
        service.verify_bundle(bomb)
    assert exc.value.code == "bundle_member_limit_exceeded"


def test_extracted_size_limit_is_enforced(tmp_path: Path) -> None:
    service, built = _build(tmp_path)
    extracted_budget = 0
    with tarfile.open(built.archive_path, "r:gz") as archive:
        extracted_budget = sum(
            member.size for member in archive.getmembers() if member.isfile()
        )
    limited = BundlePackageService(
        service.settings.model_copy(
            update={"bundle_max_extracted_bytes": extracted_budget - 1}
        )
    )
    with pytest.raises(BundlePackageError) as exc:
        limited.verify_bundle(built.archive_path)
    assert exc.value.code == "bundle_extracted_size_exceeded"


def test_compression_ratio_bomb_is_rejected(tmp_path: Path) -> None:
    service, built = _build(tmp_path)
    limited = BundlePackageService(
        service.settings.model_copy(update={"bundle_max_compression_ratio": 1.0})
    )
    with pytest.raises(BundlePackageError) as exc:
        limited.verify_bundle(built.archive_path)
    assert exc.value.code == "bundle_compression_ratio_exceeded"


def _legacy_v1_archive(tmp_path: Path) -> Path:
    # Minimal signed Bundle v1 fixture: signing/trust was removed from the
    # product (#636), so the archive is hand-built to prove 2.0 still rejects
    # the legacy format with a typed error instead of trusting it.
    manifest = {
        "schema_version": "1.0",
        "delivery_id": DELIVERY_ID,
        "created_at": "2026-09-11T09:00:00Z",
        "created_by": "operator",
        "source": {"contour": "SOURCE", "harbor": "harbor.source.local"},
        "artifacts": [],
    }
    archive_path = tmp_path / "legacy-v1.htp.tar.gz"
    with archive_path.open("wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", filename="", mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w") as archive:
                for name, payload in (
                    ("manifest.json", _canonical(manifest)),
                    ("manifest.sig", b"\x00" * 64),
                    ("checksums.sha256", b""),
                ):
                    info = tarfile.TarInfo(name)
                    info.size = len(payload)
                    archive.addfile(info, io.BytesIO(payload))
    return archive_path


def test_legacy_signed_v1_bundle_is_rejected_typed(tmp_path: Path) -> None:
    service = BundlePackageService(_settings(tmp_path))
    legacy = _legacy_v1_archive(tmp_path)

    with pytest.raises(BundlePackageError) as exc:
        service.verify_bundle(legacy)
    assert exc.value.code == LEGACY_BUNDLE_UNSUPPORTED_CODE
    assert "1.x" in exc.value.message or "1." in exc.value.message


def test_legacy_signature_is_never_reported_as_verified(tmp_path: Path) -> None:
    service = BundlePackageService(_settings(tmp_path))
    legacy = _legacy_v1_archive(tmp_path)
    # Any attempt to import legacy v1 through the production verifier is a hard
    # error, so no signature_verified=True result can ever be produced.
    with pytest.raises(BundlePackageError) as exc:
        service.verify_bundle(legacy)
    assert exc.value.code == LEGACY_BUNDLE_UNSUPPORTED_CODE


def test_sidecar_is_still_verified_for_archive(tmp_path: Path) -> None:
    service, built = _build(tmp_path)
    built.sidecar_path.write_text(
        f"{'0' * 64}  {built.archive_path.name}\n", encoding="utf-8"
    )
    with pytest.raises(BundlePackageError) as exc:
        service.verify_bundle(built.archive_path, sidecar_path=built.sidecar_path)
    assert exc.value.code == "bundle_sidecar_checksum_mismatch"


def test_extract_path_outside_root_is_rejected(tmp_path: Path) -> None:
    service, built = _build(tmp_path)
    with pytest.raises(BundlePackageError) as exc:
        service.verify_bundle(
            built.archive_path, extract_to=tmp_path / "outside-extract"
        )
    assert exc.value.code == "bundle_extract_path_outside_root"


def test_runtime_manifest_schema_matches_normative_document(tmp_path: Path) -> None:
    service = BundlePackageService(_settings(tmp_path))
    runtime_schema = service._load_manifest_schema_v2()
    repository_root = Path(__file__).resolve().parents[2]
    normative = json.loads(
        (repository_root / "docs" / "schema" / "manifest-v2.schema.json").read_text(
            encoding="utf-8"
        )
    )
    assert runtime_schema == normative


def test_archive_sha256_matches_published_sidecar(tmp_path: Path) -> None:
    _service, built = _build(tmp_path)
    digest = hashlib.sha256(built.archive_path.read_bytes()).hexdigest()
    assert built.archive_sha256 == digest
    assert built.sidecar_path.read_text(encoding="utf-8") == (
        f"{digest}  {built.archive_path.name}\n"
    )
    assert package_module.LEGACY_BUNDLE_UNSUPPORTED_CODE == "legacy_bundle_unsupported"
