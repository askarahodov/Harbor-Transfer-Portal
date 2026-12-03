"""Bounded package-level profiling; no registry or production data."""
from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
import tempfile
import time
import tracemalloc
from pathlib import Path

import pytest

from app.config import PortalContour, Settings
from app.domain.bundle import BundleSource
from app.services.bundle_package_service import BundlePackageService, ContainerImagePackageInput
from app.services.key_management import KeyManagementService
from app.services.media_handoff import MediaHandoffService

MIB = 1024 * 1024


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def test_signed_bundle_streaming_profile(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Larger profiles are opt-in. Never allocate a full-size bytes object.
    size_mib = int(os.environ.get("HTP_BUNDLE_PROFILE_MIB", "16"))
    assert 8 <= size_mib <= 256, "profile size must be 8..256 MiB"
    assert shutil.disk_usage(tmp_path).free >= (size_mib * 6 + 64) * MIB
    with tempfile.TemporaryDirectory(prefix="bundle-profile-", dir=tmp_path) as directory:
        root = Path(directory)
        source_root = root / "source"
        target_root = root / "target"
        layout = source_root / "payload" / "image"
        blob = layout / "blobs" / "sha256" / "profile"
        blob.parent.mkdir(parents=True)
        (layout / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}', encoding="utf-8")
        (layout / "index.json").write_text('{"schemaVersion":2}', encoding="utf-8")
        rng = random.Random(42)
        with blob.open("wb") as stream:
            for _ in range(size_mib):
                stream.write(rng.randbytes(MIB))
        digest = _sha256(blob)
        source = Settings(
            _env_file=None,
            portal_contour=PortalContour.SOURCE,
            bundle_payload_root=source_root / "payload",
            bundle_temp_root=source_root / "temp",
            bundle_outgoing_root=source_root / "outgoing",
            bundle_signing_private_key_file=source_root / "keys" / "signing.pem",
            bundle_trusted_public_keys_dir=source_root / "trusted",
        )
        target = Settings(
            _env_file=None,
            portal_contour=PortalContour.TARGET,
            bundle_extract_root=target_root / "verified",
            bundle_trusted_public_keys_dir=target_root / "trusted",
            bundle_signing_private_key_file=target_root / "no-private-key.pem",
        )
        key_manager = KeyManagementService(source)
        key_manager.generate_signing_private_key()
        public = key_manager.signing_public_key()
        KeyManagementService(target).add_trusted_public_key(public.pem.decode("ascii"))
        incoming = target_root / "incoming"
        incoming.mkdir(parents=True)

        tracemalloc.start()
        try:
            start = time.perf_counter()
            built = BundlePackageService(source).build_bundle_legacy_v1(
                source=BundleSource(contour="SOURCE", harbor="https://harbor.source.local"),
                created_by="synthetic-profile",
                artifacts=[
                    ContainerImagePackageInput(
                        repository="team/profile",
                        reference="1.0.0",
                        source_digest="sha256:" + digest,
                        source_path=layout,
                        payload_path="images/profile",
                    ),
                ],
            )
            after_build = time.perf_counter()
            for item in (built.archive_path, built.sidecar_path, built.handoff_path):
                shutil.copyfile(item, incoming / item.name)
            after_copy = time.perf_counter()
            handoff = MediaHandoffService(target).verify_from_root(
                (incoming / built.handoff_path.name).read_bytes(), incoming
            )
            after_handoff = time.perf_counter()
            extracted = target.bundle_extract_root / "profile"
            verified = BundlePackageService(target).verify_bundle_legacy_v1(
                incoming / built.archive_path.name,
                sidecar_path=incoming / built.sidecar_path.name,
                extract_to=extracted,
            )
            after_verify = time.perf_counter()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert handoff.bundle_sha256 == verified.archive_sha256 == built.archive_sha256
        assert handoff.signing_key_fingerprint == verified.signing_key_fingerprint
        assert verified.signing_key_fingerprint == public.fingerprint
        assert verified.manifest == built.manifest
        assert not target.bundle_signing_private_key_file.exists()
        assert _sha256(extracted / "images/profile/blobs/sha256/profile") == digest
        with capsys.disabled():
            print(
                "BUNDLE_PROFILE_JSON "
                + json.dumps(
                    {
                        "payload_bytes": size_mib * MIB,
                        "archive_bytes": built.archive_size,
                        "build_seconds": round(after_build - start, 3),
                        "copy_seconds": round(after_copy - after_build, 3),
                        "handoff_seconds": round(after_handoff - after_copy, 3),
                        "verify_extract_seconds": round(after_verify - after_handoff, 3),
                        "python_traced_peak_bytes": peak,
                    },
                    sort_keys=True,
                )
            )
