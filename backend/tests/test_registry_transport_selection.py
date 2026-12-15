"""Regression tests for ``REGISTRY_TOOL`` transport selection (#670).

The Reviewer's blocking finding was that ``create_registry_client`` always
built Skopeo/Nexus regardless of ``REGISTRY_TOOL``. These tests pin the tool
choice at the factory, in the Nexus Docker v2 path, across the OCI layout
interop boundary, and the cross-platform process-tree teardown.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from app.config import RegistryTool, Settings
from app.services.harbor_settings import EffectiveHarborSettings
from app.services.nexus_service import ImageReference, NexusService, NexusServiceError
from app.services.regctl_service import (
    CommandResult,
    RegctlImageReference,
    RegctlService,
)
from app.services.registry_client import (
    _HarborClientWrapper,
    create_registry_client,
    resolve_image_transport,
)
from app.services.skopeo_service import SkopeoService
from app.utils.process_tree import stop_process_tree, terminate_process_tree

DIGEST = "sha256:" + "a" * 64


class _Session:
    pass


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "harbor_url": "https://harbor.local:8443",
        "skopeo_payload_root": tmp_path,
        "skopeo_temp_root": tmp_path / "skopeo-tmp",
        "regctl_temp_root": tmp_path / "regctl-tmp",
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)  # type: ignore[arg-type]


# -- factory ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "transport"),
    [
        (RegistryTool.SKOPEO, SkopeoService),
        (RegistryTool.REGCTL, RegctlService),
    ],
)
def test_resolve_image_transport_follows_registry_tool(
    tmp_path: Path, tool: RegistryTool, transport: type
) -> None:
    assert resolve_image_transport(_settings(tmp_path, registry_tool=tool)) is transport


def test_registry_tool_from_env_selects_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REGISTRY_TOOL", "regctl")
    settings = Settings(_env_file=None, skopeo_payload_root=tmp_path, regctl_temp_root=tmp_path)
    assert resolve_image_transport(settings) is RegctlService


def test_harbor_factory_returns_regctl_client_for_regctl_tool(tmp_path: Path) -> None:
    settings = _settings(tmp_path, registry_tool=RegistryTool.REGCTL)
    client = create_registry_client("harbor", _Session(), settings)  # type: ignore[arg-type]
    assert isinstance(client, _HarborClientWrapper)
    assert isinstance(client._impl.client, RegctlService)


def test_harbor_factory_returns_skopeo_client_by_default(tmp_path: Path) -> None:
    client = create_registry_client("harbor", _Session(), _settings(tmp_path))  # type: ignore[arg-type]
    assert isinstance(client, _HarborClientWrapper)
    assert isinstance(client._impl.client, SkopeoService)


def test_unknown_registry_tool_is_a_configuration_error(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    # Bypass the enum-typedef validation to simulate a corrupted/unknown value
    # reaching the factory at runtime (e.g. from an unsupported override).
    object.__setattr__(settings, "registry_tool", "podman")
    with pytest.raises(ValueError, match="REGISTRY_TOOL"):
        resolve_image_transport(settings)


def test_settings_rejects_unknown_registry_tool_from_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REGISTRY_TOOL", "podman")
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(_env_file=None, skopeo_payload_root=tmp_path)


# -- Nexus Docker v2 path rides the selected transport ---------------------


class _RecordingRunner:
    def __init__(self, *, manifest_head: str = DIGEST) -> None:
        self.manifest_head = manifest_head
        self.calls: list[tuple[str, ...]] = []

    async def run(
        self,
        argv: tuple[str, ...],
        *,
        timeout_seconds: float,
        output_limit_bytes: int,
        redact_values: tuple[str, ...] = (),
        environment: dict[str, str] | None = None,
        cwd: Path | None = None,
        use_isolated_home: bool = True,
    ) -> CommandResult:
        self.calls.append(argv)
        if argv[1:3] == ("manifest", "head"):
            return CommandResult(0, self.manifest_head, "")
        if argv[1:3] == ("image", "config"):
            return CommandResult(0, json.dumps({"architecture": "amd64", "os": "linux"}), "")
        if argv[0] == "skopeo":
            payload = json.dumps({"Digest": DIGEST, "Architecture": "amd64", "Os": "linux"})
            return CommandResult(0, payload, "")
        raise AssertionError(f"unexpected argv: {argv}")


def _nexus_settings(tmp_path: Path, tool: RegistryTool) -> Settings:
    return _settings(
        tmp_path,
        registry_tool=tool,
        nexus_url="https://nexus.local:8089",
        nexus_verify_tls=True,
    )


def test_nexus_inspect_uses_regctl_binary_when_regctl_selected(tmp_path: Path) -> None:
    runner = _RecordingRunner()
    service = NexusService(  # type: ignore[arg-type]
        _Session(), _nexus_settings(tmp_path, RegistryTool.REGCTL), runner=runner
    )
    inspection = asyncio.run(
        service.inspect_image(
            ImageReference(
                repository="baseimage/busybox", reference="1.36"
            )
        )
    )
    assert inspection.digest == DIGEST
    assert runner.calls, "no command executed"
    assert runner.calls[0][0] == "regctl"
    assert any("nexus.local:8089/baseimage/busybox:1.36" in argv for argv in runner.calls)


def test_nexus_inspect_uses_skopeo_binary_when_skopeo_selected(tmp_path: Path) -> None:
    runner = _RecordingRunner()
    service = NexusService(  # type: ignore[arg-type]
        _Session(), _nexus_settings(tmp_path, RegistryTool.SKOPEO), runner=runner
    )
    asyncio.run(
        service.inspect_image(
            ImageReference(
                repository="baseimage/busybox", reference="1.36"
            )
        )
    )
    assert runner.calls[0][0] == "skopeo"


def test_nexus_regctl_error_is_mapped_to_stable_nexus_code(tmp_path: Path) -> None:
    class _FailingRunner(_RecordingRunner):
        async def run(self, argv, **kwargs):  # type: ignore[override]
            self.calls.append(argv)
            return CommandResult(1, "", "unauthorized: authentication required")

    service = NexusService(  # type: ignore[arg-type]
        _Session(), _nexus_settings(tmp_path, RegistryTool.REGCTL), runner=_FailingRunner()
    )
    with pytest.raises(NexusServiceError) as excinfo:
        asyncio.run(
            service.inspect_image(
                ImageReference(
                    repository="baseimage/busybox", reference="1.36"
                )
            )
        )
    assert excinfo.value.code == "nexus_auth_failed"


class _NexusFakeRegctl:
    """Fake RegctlService driving the private Nexus regctl hooks deterministically."""

    def __init__(self, *, layout: Path, digest: str = DIGEST) -> None:
        self.layout = layout
        self.digest = digest
        self.calls: list[str] = []

    async def inspect_image(self, image: RegctlImageReference):
        from app.services.regctl_service import RegctlImageInspection

        self.calls.append("inspect_image")
        return RegctlImageInspection(digest=self.digest)

    async def export_image(self, image: RegctlImageReference, destination: Path):
        from app.services.regctl_service import RegctlExportResult

        self.calls.append("export_image")
        _write_layout(destination)
        return RegctlExportResult(self.digest, self.digest, destination.resolve())

    async def import_image(self, payload: Path, target, *, expected_digest: str):
        from app.services.regctl_service import RegctlImportResult

        self.calls.append("import_image")
        return RegctlImportResult(expected_digest, expected_digest, True)

    async def inspect_target(self, image, *, expected_digest=None):
        from app.services.regctl_service import RegctlTargetInspection, RegctlTargetState

        self.calls.append("inspect_target")
        if expected_digest is not None and expected_digest == self.digest:
            return RegctlTargetInspection(RegctlTargetState.SAME_DIGEST, self.digest)
        return RegctlTargetInspection(RegctlTargetState.PRESENT, self.digest)


def _write_layout(path: Path) -> Path:
    (path / "blobs" / "sha256").mkdir(parents=True, exist_ok=True)
    (path / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}', encoding="utf-8")
    (path / "index.json").write_text('{"schemaVersion":2,"manifests":[]}', encoding="utf-8")
    return path


def test_nexus_regctl_round_trip_preview_and_verify(tmp_path: Path) -> None:
    nexus = NexusService(  # type: ignore[arg-type]
        _Session(), _nexus_settings(tmp_path, RegistryTool.REGCTL)
    )
    fake = _NexusFakeRegctl(layout=tmp_path)
    nexus._regctl = fake  # type: ignore[assignment]
    image = ImageReference(repository="baseimage/busybox", reference="1.36")

    destination = tmp_path / "payload"
    export = asyncio.run(nexus.export_image(image, destination))
    assert export.payload_digest == DIGEST
    assert (destination / "index.json").is_file()

    target = asyncio.run(nexus.inspect_target(image, expected_digest=DIGEST))
    assert target.state.value == "same_digest"

    imported = asyncio.run(nexus.import_image(destination, image, expected_digest=DIGEST))
    assert imported.verified is True
    assert fake.calls == ["export_image", "inspect_target", "import_image"]


# -- process tree teardown -------------------------------------------------


async def _drain(stream) -> None:
    while True:
        chunk = await stream.read(8192)
        if not chunk:
            return


@pytest.mark.asyncio
async def test_stop_process_tree_kills_cancelled_transport(tmp_path: Path) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import subprocess,sys,time; "
        "subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
        "time.sleep(60)",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    assert process.stdout is not None and process.stderr is not None
    drain = [
        asyncio.create_task(_drain(process.stdout)),
        asyncio.create_task(_drain(process.stderr)),
    ]
    await stop_process_tree(process, sig=signal.SIGINT, escalate_after=0.2)
    assert process.returncode is not None
    for task in drain:
        task.cancel()


@pytest.mark.asyncio
async def test_stop_process_tree_is_bounded_on_timeout(tmp_path: Path) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; time.sleep(60)",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    await stop_process_tree(process)
    assert process.returncode is not None


@pytest.mark.asyncio
async def test_stop_process_tree_escalates_when_child_ignores_graceful_signal(
    tmp_path: Path,
) -> None:
    # Regression: a child that ignores the graceful signal must still be killed
    # once the escalation window elapses. Previously the hard kill only ran when
    # the group signal was "delivered", so the process survived and the awaiting
    # caller blocked forever (the whole pytest run hung).
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import signal,time; signal.signal(signal.SIGINT, signal.SIG_IGN); time.sleep(60)",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    await asyncio.wait_for(
        stop_process_tree(process, sig=signal.SIGINT, escalate_after=0.2),
        timeout=20,
    )
    assert process.returncode is not None


def test_terminate_process_tree_is_noop_without_pid() -> None:
    class _NoPid:
        pid = None

    assert terminate_process_tree(_NoPid()) is False  # type: ignore[arg-type]


def test_process_tree_module_imports_without_sigkill(monkeypatch: pytest.MonkeyPatch) -> None:
    # Regression (#672): on Windows ``signal`` has no SIGKILL. A module-level
    # default argument referencing it crashed the bundle's regctl timeout check
    # with AttributeError before the transfer runner could even be imported.
    import importlib

    import app.utils.process_tree as process_tree

    real_signal = signal
    fake_signal = type("_WindowsSignal", (), {})()
    for name in dir(real_signal):
        setattr(fake_signal, name, getattr(real_signal, name))
    monkeypatch.delattr(fake_signal, "SIGKILL", raising=False)
    monkeypatch.setattr(process_tree, "signal", fake_signal)
    try:
        importlib.reload(process_tree)
    finally:
        monkeypatch.undo()
        importlib.reload(process_tree)
    assert process_tree._kill_signal() == 9


# -- OCI layout interop ----------------------------------------------------


def _which(*tools: str) -> bool:
    return all(shutil.which(tool) for tool in tools)


def _registry_available() -> tuple[bool, str]:
    if not _which("docker", "regctl"):
        return False, "docker and/or regctl not on PATH"
    probe = subprocess.run(["docker", "info"], capture_output=True, check=False, timeout=60)
    if probe.returncode != 0:
        return False, "docker daemon is not reachable"
    return True, ""


def _sha256_hex(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def _build_image_oci_layout(root: Path, *, multi_arch: bool) -> tuple[Path, str]:
    """Write a real OCI image-layout with one config + one layer blob.

    ``multi_arch`` wraps the manifest in an index (manifest list) so the
    top-level digest is the index digest, exactly what ``skopeo copy --all``
    and ``regctl image copy`` must preserve. Returns ``(layout, top_digest)``.
    """
    blobs = root / "blobs" / "sha256"
    blobs.mkdir(parents=True)

    layer = b'{"layer":"data"}'
    layer_digest = _sha256_hex(layer)
    (blobs / layer_digest).write_bytes(layer)

    config = json.dumps(
        {
            "architecture": "amd64",
            "os": "linux",
            "rootfs": {"type": "layers", "diff_ids": [f"sha256:{layer_digest}"]},
        }
    ).encode()
    config_digest = _sha256_hex(config)
    (blobs / config_digest).write_bytes(config)

    manifest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": f"sha256:{config_digest}",
                "size": len(config),
            },
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar",
                    "digest": f"sha256:{layer_digest}",
                    "size": len(layer),
                }
            ],
        }
    ).encode()
    manifest_digest = _sha256_hex(manifest)
    (blobs / manifest_digest).write_bytes(manifest)

    if multi_arch:
        index = json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "manifests": [
                    {
                        "mediaType": "application/vnd.oci.image.manifest.v1+json",
                        "digest": f"sha256:{manifest_digest}",
                        "size": len(manifest),
                        "platform": {"architecture": "amd64", "os": "linux"},
                    }
                ],
            }
        ).encode()
        index_digest = _sha256_hex(index)
        (blobs / index_digest).write_bytes(index)
        top = index_digest
        top_media_type = "application/vnd.oci.image.index.v1+json"
        top_size = len(index)
    else:
        top = manifest_digest
        top_media_type = "application/vnd.oci.image.manifest.v1+json"
        top_size = len(manifest)

    (root / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}', encoding="utf-8")
    # The ref.name annotation is what both Skopeo and regctl use to resolve the
    # layout tag (``ocidir://…:<tag>``); without it regctl reports "could not
    # find entry in index.json".
    (root / "index.json").write_text(
        json.dumps(
            {
                "schemaVersion": 2,
                "manifests": [
                    {
                        "mediaType": top_media_type,
                        "digest": f"sha256:{top}",
                        "size": top_size,
                        "annotations": {"org.opencontainers.image.ref.name": "1.36"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return root, f"sha256:{top}"


def _regctl(settings: Settings) -> RegctlService:
    from app.services.regctl_service import AsyncioCommandRunner as RegctlRunner

    service = RegctlService(_Session(), settings, runner=RegctlRunner(settings.regctl_temp_root))  # type: ignore[arg-type]
    service.harbor_settings = type(  # type: ignore[assignment]
        "Fake",
        (),
        {
            "resolve": lambda self: EffectiveHarborSettings(
                url=None, username=None, password=None, verify_tls=True, ca_file=None
            )
        },
    )()
    return service


def _skopeo(settings: Settings) -> SkopeoService:
    from app.services.skopeo_service import AsyncioCommandRunner as SkopeoRunner

    return SkopeoService(_Session(), settings, runner=SkopeoRunner(settings.skopeo_temp_root))  # type: ignore[arg-type]


@pytest.mark.skipif(
    not _which("regctl"),
    reason="regctl binary is not installed; OCI layout digest parity needs the real tool",
)
@pytest.mark.parametrize("multi_arch", [False, True])
def test_regctl_reads_layout_digest(tmp_path: Path, multi_arch: bool) -> None:
    """regctl reports the exact top-level digest (manifest or multi-arch index)."""
    layout, digest = _build_image_oci_layout(tmp_path / "img", multi_arch=multi_arch)
    image = RegctlImageReference("baseimage/busybox", "1.36")
    inspection = asyncio.run(_regctl(_settings(tmp_path))._inspect_oci(layout, image))
    assert inspection.digest == digest


@pytest.mark.skipif(
    not _which("skopeo", "regctl"),
    reason="skopeo and regctl binaries are not both installed; cross-tool parity needs both",
)
@pytest.mark.parametrize("multi_arch", [False, True])
def test_skopeo_and_regctl_agree_on_oci_layout_digest(tmp_path: Path, multi_arch: bool) -> None:
    """Both transports parse the same OCI layout to the same digest.

    A layout produced by either tool (identical on-disk format) is read by the
    other; digest preservation is what guarantees Skopeo-export -> regctl-import
    and regctl-export -> Skopeo-import land on the same digest, including a
    multi-arch manifest list. CI installs both pinned binaries, so this runs
    there rather than skipping (#672).
    """
    layout, digest = _build_image_oci_layout(tmp_path / "img", multi_arch=multi_arch)
    settings = _settings(tmp_path)

    regctl_digest = asyncio.run(
        _regctl(settings)._inspect_oci(layout, RegctlImageReference("baseimage/busybox", "1.36"))
    ).digest
    skopeo_digest = asyncio.run(_skopeo(settings)._inspect_oci(layout)).digest

    assert regctl_digest == digest
    assert skopeo_digest == digest


# -- multi-arch manifest list, real registry round-trip --------------------


def _docker_registry_run(port: int) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        ["docker", "run", "--rm", "-p", f"127.0.0.1:{port}:5000", "registry:2"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _direct_opener() -> object:
    import urllib.request

    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _wait_http(url: str, timeout: float = 60.0) -> None:
    import time
    import urllib.error
    import urllib.request

    opener = _direct_opener()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with opener.open(f"{url}/v2/", timeout=2) as response:  # type: ignore[attr-defined]
                if response.status == 200:
                    return
        except (urllib.error.HTTPError, urllib.error.URLError, OSError):
            pass
        time.sleep(0.5)
    raise AssertionError(f"registry {url} did not become ready")


def _seed_index_via_api(base_url: str, repository: str, tag: str, layout: Path) -> str:
    """Push an OCI layout (incl. a multi-arch index) with the Docker v2 HTTP API."""
    import urllib.error
    import urllib.request

    opener = _direct_opener()
    index = json.loads((layout / "index.json").read_text(encoding="utf-8"))
    top = index["manifests"][0]
    index_digest = top["digest"]
    blobs_dir = layout / "blobs" / "sha256"
    # Walk the layout index and push every referenced blob (config, layers and
    # child manifests) before publishing the index itself.
    pending = [child["digest"] for child in json.loads(
        (blobs_dir / index_digest.split(":", 1)[1]).read_bytes()
    )["manifests"]]
    seen: set[str] = set()
    while pending:
        digest = pending.pop()
        if digest in seen:
            continue
        seen.add(digest)
        payload = (blobs_dir / digest.split(":", 1)[1]).read_bytes()
        # distribution requires a POST upload start before the blob PUT.
        start = urllib.request.Request(
            f"{base_url}/v2/{repository}/blobs/uploads/", method="POST"
        )
        with opener.open(start, timeout=30) as response:  # type: ignore[attr-defined]
            assert response.status in (201, 202), response.status
            location = response.headers["Location"]
        separator = "&" if "?" in location else "?"
        request = urllib.request.Request(
            f"{location}{separator}digest={digest}",
            data=payload,
            method="PUT",
            headers={"Content-Type": "application/octet-stream"},
        )
        with opener.open(request, timeout=30) as response:  # type: ignore[attr-defined]
            assert response.status in (201, 202), response.status
        document = json.loads(payload)
        if document.get("config"):
            pending.append(document["config"]["digest"])
        for layer in document.get("layers", []):
            pending.append(layer["digest"])
        for child in document.get("manifests", []):
            pending.append(child["digest"])
    request = urllib.request.Request(
        f"{base_url}/v2/{repository}/manifests/{tag}",
        data=(blobs_dir / index_digest.split(":", 1)[1]).read_bytes(),
        method="PUT",
        headers={"Content-Type": "application/vnd.oci.image.index.v1+json"},
    )
    with opener.open(request, timeout=30) as response:  # type: ignore[attr-defined]
        assert response.status in (201, 200), response.status
    return index_digest


def _registry_index_digest(base_url: str, repository: str, tag: str) -> str:
    import urllib.request

    opener = _direct_opener()
    request = urllib.request.Request(
        f"{base_url}/v2/{repository}/manifests/{tag}",
        method="HEAD",
        headers={"Accept": "application/vnd.oci.image.index.v1+json"},
    )
    with opener.open(request, timeout=30) as response:  # type: ignore[attr-defined]
        return response.headers["Docker-Content-Digest"]


@pytest.mark.parametrize(
    ("tool", "service_cls"),
    [(RegistryTool.REGCTL, RegctlService), (RegistryTool.SKOPEO, SkopeoService)],
)
def test_multi_arch_index_round_trip_keeps_index_digest(
    tmp_path: Path, tool: RegistryTool, service_cls: type
) -> None:
    """Export -> import of a manifest list keeps the top-level *index* digest.

    Seeds a real registry:2 with a two-platform OCI index via the HTTP API,
    exports it through the selected transport and imports it under a new
    repository; the index digest must be identical on both sides. Skips only
    outside CI; in CI both binaries are provisioned so it must run.
    """
    available, reason = _registry_available()
    if not available:
        pytest.skip(reason)
    if tool is RegistryTool.SKOPEO and not _which("skopeo"):
        pytest.skip("skopeo binary is not installed")

    layout, index_digest = _build_image_oci_layout(tmp_path / "img", multi_arch=True)
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    registry = _docker_registry_run(port)
    base_url = f"http://127.0.0.1:{port}"
    try:
        _wait_http(base_url)
        _seed_index_via_api(base_url, "library/multiarch", "1.0.0", layout)
        assert _registry_index_digest(base_url, "library/multiarch", "1.0.0") == index_digest

        settings = _settings(
            tmp_path,
            registry_tool=tool,
            harbor_url=base_url,
            harbor_verify_tls=False,
        )
        if tool is RegistryTool.SKOPEO:
            from app.services.skopeo_service import AsyncioCommandRunner as SkopeoRunner

            runner = SkopeoRunner(settings.skopeo_temp_root)
        else:
            from app.services.regctl_service import AsyncioCommandRunner as RegctlRunner

            runner = RegctlRunner(settings.regctl_temp_root)
        service = service_cls(_Session(), settings, runner=runner)  # type: ignore[arg-type]
        service.harbor_settings = type(  # type: ignore[assignment]
            "Fake",
            (),
            {
                "resolve": lambda self: EffectiveHarborSettings(
                    url=base_url,
                    username=None,
                    password=None,
                    verify_tls=False,
                    ca_file=None,
                )
            },
        )()
        if tool is RegistryTool.REGCTL:
            image = RegctlImageReference("library/multiarch", "1.0.0")
            target = RegctlImageReference("library/multiarch-copy", "1.0.0")
        else:
            image = ImageReference("library/multiarch", "1.0.0")
            target = ImageReference("library/multiarch-copy", "1.0.0")

        inspection = asyncio.run(service.inspect_image(image))
        assert inspection.digest == index_digest

        payload = tmp_path / "payload"
        exported = asyncio.run(service.export_image(image, payload))
        assert exported.payload_digest == index_digest

        imported = asyncio.run(
            service.import_image(payload, target, expected_digest=index_digest)
        )
        assert imported.verified is True
        assert imported.target_digest == index_digest
        assert _registry_index_digest(base_url, "library/multiarch-copy", "1.0.0") == index_digest
    finally:
        registry.terminate()
        try:
            registry.wait(timeout=30)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            registry.kill()
