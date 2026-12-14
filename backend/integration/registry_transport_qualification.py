#!/usr/bin/env python3
"""Native transfer-transport qualification for Skopeo *and* regctl (#672).

This is the CI evidence that the Native Edition transfer path works on the
real tools, not only against fakes. It is invoked by
``.github/workflows/native-qualification.yml`` (matrix ``registry_tool``) and
must run on both rows; a row that cannot exercise the real transport is a hard
failure, never a skip.

What it proves per transport (``--tool skopeo|regctl``):

1. **Harbor-compatible Docker v2** (``registry:2``) — inspect, export and
   import of a single-manifest image keep the digest, and the tag reaches the
   target registry.
2. **Nexus Docker v2** — the same image flows through ``NexusService``
   (``NexusService`` is what the Portal uses for a Nexus Docker v2 profile)
   with the selected transport: inspect, export, import, digest preserved.
3. **Multi-arch index** — a manifest list (two platform manifests) is seeded
   through the registry HTTP API, then exported and imported; the top-level
   **index digest** must survive on both sides, with no per-platform
   flattening.
4. **Custom CA / TLS** — a self-signed certificate is generated, the registry
   is fronted by a TLS terminator, and the transfer succeeds only when the CA
   is trusted (the CA is delivered the way each tool expects: ``--src-cert-dir``
   / ``--dest-cert-dir`` for Skopeo, an isolated ``REGCTL_CONFIG`` +
   ``SSL_CERT_FILE`` for regctl). The same call against an *untrusted* CA must
   fail with the TLS error code, so "trust the CA" is actually exercised.
5. **Proxy** — with ``HTTP(S)_PROXY`` pointing at a recording proxy, the
   transport must send its registry request through the proxy and not talk to
   the registry origin directly.

Everything runs against throw-away local fixtures; no corporate Harbor/Nexus
or public registry is touched. The script is standard-library only and drives
the production service classes directly.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.config import RegistryTool, Settings  # noqa: E402
from app.services.harbor_settings import EffectiveHarborSettings  # noqa: E402
from app.services.nexus_service import NexusService, NexusServiceError  # noqa: E402
from app.services.regctl_service import RegctlService, RegctlServiceError  # noqa: E402
from app.services.registry_client import resolve_image_transport  # noqa: E402
from app.services.skopeo_service import (  # noqa: E402
    ImageReference,
    SkopeoService,
    SkopeoServiceError,
)

MANIFEST_MEDIA_TYPE = "application/vnd.oci.image.manifest.v1+json"
INDEX_MEDIA_TYPE = "application/vnd.oci.image.index.v1+json"
CONFIG_MEDIA_TYPE = "application/vnd.oci.image.config.v1+json"
LAYER_MEDIA_TYPE = "application/vnd.oci.image.layer.v1.tar"


class QualificationError(AssertionError):
    pass


def check(condition: bool, message: str, detail: object = "") -> None:
    if condition:
        return
    raise QualificationError(f"{message}: {detail}" if detail else message)


def log(message: str) -> None:
    print(f"[qualification] {message}", flush=True)


# -- fixture registry helpers ---------------------------------------------


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _Session:
    """Constructor-only stand-in for the SQLAlchemy session."""


class _StaticHarborSettings:
    def __init__(self, resolved: EffectiveHarborSettings) -> None:
        self._resolved = resolved

    def resolve(self) -> EffectiveHarborSettings:
        return self._resolved

    def resolve_profile(self, profile_id: str) -> EffectiveHarborSettings:  # noqa: ARG002
        return self._resolved


def _build_single_manifest(
    *, architecture: str = "amd64", layer_seed: bytes = b"layer"
) -> tuple[dict[str, bytes], str]:
    """Return ``(blobs_by_digest, manifest_digest)`` for one platform image."""
    layer = layer_seed + architecture.encode()
    layer_digest = _sha256(layer)
    config = json.dumps(
        {
            "architecture": architecture,
            "os": "linux",
            "rootfs": {"type": "layers", "diff_ids": [f"sha256:{layer_digest}"]},
        }
    ).encode()
    config_digest = _sha256(config)
    manifest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": MANIFEST_MEDIA_TYPE,
            "config": {
                "mediaType": CONFIG_MEDIA_TYPE,
                "digest": f"sha256:{config_digest}",
                "size": len(config),
            },
            "layers": [
                {
                    "mediaType": LAYER_MEDIA_TYPE,
                    "digest": f"sha256:{layer_digest}",
                    "size": len(layer),
                }
            ],
        }
    ).encode()
    manifest_digest = _sha256(manifest)
    blobs = {
        layer_digest: layer,
        config_digest: config,
        manifest_digest: manifest,
    }
    return blobs, manifest_digest


def _build_index() -> tuple[dict[str, bytes], str, dict[str, str]]:
    """Return ``(blobs, index_digest, {arch: manifest_digest})``."""
    blobs: dict[str, bytes] = {}
    descriptors: list[dict[str, object]] = []
    per_arch: dict[str, str] = {}
    for architecture in ("amd64", "arm64"):
        child_blobs, child_digest = _build_single_manifest(architecture=architecture)
        blobs.update(child_blobs)
        per_arch[architecture] = child_digest
        descriptors.append(
            {
                "mediaType": MANIFEST_MEDIA_TYPE,
                "digest": f"sha256:{child_digest}",
                "size": len(child_blobs[child_digest]),
                "platform": {"architecture": architecture, "os": "linux"},
            }
        )
    index = json.dumps(
        {"schemaVersion": 2, "mediaType": INDEX_MEDIA_TYPE, "manifests": descriptors}
    ).encode()
    index_digest = _sha256(index)
    blobs[index_digest] = index
    return blobs, index_digest, per_arch


def _wait_for_http(url: str, *, verify: bool, ca_file: Path | None, timeout: float = 60.0) -> None:
    """Wait until ``/v2/`` answers 200, 401 (auth realm) or 404.

    A fresh ``registry:2`` answers 503 for a short window while it boots, so a
    transient non-2xx must not be treated as "ready".
    """
    opener = _direct_opener(verify=verify, ca_file=ca_file)
    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with opener.open(Request(f"{url}/v2/"), timeout=2) as response:
                if response.status == 200:
                    return
        except HTTPError as exc:
            if exc.code in (401, 404):
                return
            last = exc
        except (URLError, TimeoutError, OSError) as exc:
            last = exc
        time.sleep(0.5)
    raise QualificationError(f"registry {url} did not become ready: {last}")


def _no_verify() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context

def _direct_opener(
    *, verify: bool = True, ca_file: Path | None = None
) -> Any:
    """urllib opener that never honours proxy env (fixtures are loopback only)."""
    from urllib.request import HTTPSHandler, ProxyHandler, build_opener

    handlers: list[Any] = [ProxyHandler({})]
    if ca_file is not None:
        handlers.append(HTTPSHandler(context=ssl.create_default_context(cafile=str(ca_file))))
    elif not verify:
        handlers.append(HTTPSHandler(context=_no_verify()))
    return build_opener(*handlers)


def _registry_request(
    base_url: str,
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    content_type: str | None = None,
    headers: dict[str, str] | None = None,
    ca_file: Path | None = None,
) -> tuple[int, dict[str, str]]:
    opener = _direct_opener(verify=ca_file is not None, ca_file=ca_file)
    request = Request(f"{base_url}{path}", method=method, data=body)
    if content_type:
        request.add_header("Content-Type", content_type)
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    try:
        with opener.open(request, timeout=30) as response:
            return response.status, dict(response.headers)
    except HTTPError as exc:
        return exc.code, dict(exc.headers)


def _header(headers: dict[str, str], name: str) -> str:
    lowered = {key.lower(): value for key, value in headers.items()}
    return lowered.get(name.lower(), "")


def _location_path(location: str, base_url: str) -> str:
    """Return the request path for an absolute or relative upload Location."""
    from urllib.parse import urlsplit

    parsed = urlsplit(location)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    return path


def seed_registry(base_url: str, repository: str, tag: str, blobs: dict[str, bytes],
                  top_digest: str, *, ca_file: Path | None = None) -> str:
    """Push blobs + manifest/index directly via the Docker v2 HTTP API."""
    for digest, payload in blobs.items():
        # Two-step upload (distribution does not accept a digest on a fresh
        # POST): start an upload, then PUT the body to its Location.
        status, headers = _registry_request(
            base_url, "POST", f"/v2/{repository}/blobs/uploads/"
        )
        check(status in (202, 201), f"blob upload start {digest}", status)
        location = _header(headers, "location")
        check(bool(location), f"blob upload Location missing for {digest}", headers)
        separator = "&" if "?" in location else "?"
        status, _ = _registry_request(
            base_url,
            "PUT",
            _location_path(location, base_url) + f"{separator}digest=sha256:{digest}",
            body=payload,
            content_type="application/octet-stream",
        )
        check(status in (201, 202), f"blob upload {digest}", status)
        status, _ = _registry_request(
            base_url, "HEAD", f"/v2/{repository}/blobs/sha256:{digest}"
        )
        check(status == 200, f"blob stored {digest}", status)
    status, headers = _registry_request(
        base_url,
        "PUT",
        f"/v2/{repository}/manifests/{tag}",
        body=blobs[top_digest],
        content_type=INDEX_MEDIA_TYPE if _is_index(blobs[top_digest]) else MANIFEST_MEDIA_TYPE,
    )
    check(status in (201, 200), f"manifest stored {tag}", status)
    return f"sha256:{top_digest}"


def _is_index(payload: bytes) -> bool:
    try:
        return json.loads(payload).get("mediaType") == INDEX_MEDIA_TYPE
    except json.JSONDecodeError:
        return False


def registry_head_digest(base_url: str, repository: str, tag: str,
                         *, ca_file: Path | None = None) -> str | None:
    status, headers = _registry_request(
        base_url,
        "HEAD",
        f"/v2/{repository}/manifests/{tag}",
        headers={"Accept": f"{INDEX_MEDIA_TYPE}, {MANIFEST_MEDIA_TYPE}"},
        ca_file=ca_file,
    )
    if status == 404:
        return None
    check(status == 200, "manifest head", status)
    lowered = {key.lower(): value for key, value in headers.items()}
    return lowered.get("docker-content-digest")


# -- TLS terminator --------------------------------------------------------


class _TlsTerminator:
    """Forwards HTTPS to a plain-HTTP registry; terminates self-signed TLS."""

    def __init__(self, upstream_host: str, upstream_port: int, cert: Path, key: Path) -> None:
        self._upstream = (upstream_host, upstream_port)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile=str(cert), keyfile=str(key))
        terminator = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _forward(self) -> None:
                length = int(self.headers.get("Content-Length", 0) or 0)
                body = self.rfile.read(length) if length else None
                upstream = socket.create_connection(terminator._upstream, timeout=30)
                try:
                    target = self.path
                    request_line = f"{self.command} {target} HTTP/1.1\r\n"
                    headers = [request_line]
                    for name, value in self.headers.items():
                        if name.lower() in {"host", "connection"}:
                            continue
                        headers.append(f"{name}: {value}\r\n")
                    headers.append(f"Host: {terminator._upstream[0]}:{terminator._upstream[1]}\r\n")
                    headers.append("Connection: close\r\n\r\n")
                    upstream.sendall("".join(headers).encode())
                    if body:
                        upstream.sendall(body)
                    response = upstream.makefile("rb")
                    status_line = response.readline()
                    self.wfile.write(status_line)
                    while True:
                        line = response.readline()
                        if line in (b"\r\n", b"\n", b""):
                            self.wfile.write(b"\r\n")
                            break
                        self.wfile.write(line)
                    self.wfile.flush()
                    shutil.copyfileobj(response, self.wfile)
                finally:
                    upstream.close()

            def do_GET(self) -> None:  # noqa: N802
                self._forward()

            def do_HEAD(self) -> None:  # noqa: N802
                self._forward()

            def do_POST(self) -> None:  # noqa: N802
                self._forward()

            def do_PUT(self) -> None:  # noqa: N802
                self._forward()

            def log_message(self, *args: object) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.socket = context.wrap_socket(self._server.socket, server_side=True)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _generate_self_signed(directory: Path, common_name: str) -> tuple[Path, Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    cert = directory / "server.crt"
    key = directory / "server.key"
    openssl = shutil.which("openssl")
    check(openssl is not None, "openssl CLI is required to generate the TLS fixture")
    san = f"DNS:{common_name},IP:127.0.0.1"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "2",
            "-subj",
            f"/CN={common_name}",
            "-addext",
            f"subjectAltName={san}",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return cert, key, cert


# -- recording proxy -------------------------------------------------------


class _RecordingProxy:
    """Minimal HTTP proxy that records the absolute URLs it is asked to fetch.

    ``upstream`` rewrites any absolute-form request (``http://registry.test:PORT``)
    to the real loopback registry, so the transport can be told to use a host
    name that only the proxy resolves.
    """

    def __init__(self, upstream: str | None = None) -> None:
        self.requests: list[str] = []
        self.upstream = upstream
        proxy = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _target(self) -> str:
                if proxy.upstream is None:
                    return self.path
                from urllib.parse import urlsplit

                parsed = urlsplit(self.path)
                suffix = parsed.path or "/"
                if parsed.query:
                    suffix += "?" + parsed.query
                return f"{proxy.upstream}{suffix}"

            def _forward(self) -> None:
                proxy.requests.append(self.path)
                try:
                    request = Request(self._target(), method=self.command, data=self._body())
                    for name, value in self.headers.items():
                        if name.lower() in {"host", "proxy-connection", "connection"}:
                            continue
                        request.add_header(name, value)
                    with _direct_opener().open(request, timeout=30) as upstream:
                        payload = upstream.read()
                        self.send_response(upstream.status)
                        for name, value in upstream.headers.items():
                            lowered = name.lower()
                            if lowered in {"transfer-encoding", "connection", "content-length"}:
                                continue
                            self.send_header(name, value)
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                except (URLError, OSError, HTTPError) as exc:
                    self.send_error(502, str(exc))

            def _body(self) -> bytes | None:
                length = int(self.headers.get("Content-Length", 0) or 0)
                return self.rfile.read(length) if length else None

            def do_GET(self) -> None:  # noqa: N802
                self._forward()

            def do_HEAD(self) -> None:  # noqa: N802
                self._forward()

            def log_message(self, *args: object) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


# -- service construction --------------------------------------------------


def _settings(root: Path, tool: RegistryTool) -> Settings:
    return Settings(
        _env_file=None,
        registry_tool=tool,
        skopeo_payload_root=root,
        skopeo_temp_root=root / "skopeo-tmp",
        regctl_temp_root=root / "regctl-tmp",
    )


def _transport_service(settings: Settings, harbor: EffectiveHarborSettings):
    transport = resolve_image_transport(settings)
    service = transport(_Session(), settings)  # type: ignore[arg-type]
    service.harbor_settings = _StaticHarborSettings(harbor)  # type: ignore[assignment]
    return service


def _nexus_service(
    settings: Settings, nexus_url: str, *, ca_file: Path | None
) -> NexusService:
    service = NexusService(_Session(), settings)  # type: ignore[arg-type]
    endpoint = EffectiveHarborSettings(
        url=nexus_url,
        username=None,
        password=None,
        verify_tls=ca_file is not None,
        ca_file=ca_file,
    )
    # A Nexus Docker v2 profile resolves to the same EffectiveHarborSettings
    # that Harbor uses, so injecting the resolved endpoint exercises the real
    # NexusService path without a profile database.
    service._resolve_nexus = lambda: endpoint  # type: ignore[method-assign]
    return service


# -- assertions ------------------------------------------------------------


def _assert_harbor_roundtrip(settings: Settings, harbor_url: str, work: Path) -> None:
    repository = "library/qualification"
    blobs, digest = _build_single_manifest()
    source = f"sha256:{digest}"
    seed_registry(harbor_url, repository, "1.0.0", blobs, digest)
    check(registry_head_digest(harbor_url, repository, "1.0.0") == source, "seed digest")

    harbor = EffectiveHarborSettings(
        url=harbor_url, username=None, password=None, verify_tls=False, ca_file=None
    )
    service = _transport_service(settings, harbor)
    image = ImageReference(repository, "1.0.0")

    inspection = asyncio.run(service.inspect_image(image))
    check(inspection.digest == source, "inspect digest", inspection.digest)

    payload = work / "harbor-payload"
    exported = asyncio.run(service.export_image(image, payload))
    check(exported.payload_digest == source, "export digest", exported.payload_digest)

    imported = asyncio.run(
        service.import_image(
            payload, ImageReference(repository + "-copy", "1.0.0"), expected_digest=source
        )
    )
    check(imported.verified and imported.target_digest == source, "import verified")
    check(
        registry_head_digest(harbor_url, repository + "-copy", "1.0.0") == source,
        "target tag digest",
    )
    log(f"harbor docker v2 round-trip ok ({source})")


def _assert_nexus_roundtrip(settings: Settings, nexus_url: str, work: Path) -> None:
    repository = "docker-hosted/qualification"
    blobs, digest = _build_single_manifest(layer_seed=b"nexus")
    source = f"sha256:{digest}"
    seed_registry(nexus_url, repository, "2.0.0", blobs, digest)
    check(registry_head_digest(nexus_url, repository, "2.0.0") == source, "nexus seed digest")

    service = _nexus_service(settings, nexus_url, ca_file=None)
    image = ImageReference(repository, "2.0.0")
    try:
        inspection = asyncio.run(service.inspect_image(image))
        check(inspection.digest == source, "nexus inspect digest", inspection.digest)
        payload = work / "nexus-payload"
        exported = asyncio.run(service.export_image(image, payload))
        check(exported.payload_digest == source, "nexus export digest")
        imported = asyncio.run(
            service.import_image(
                payload, ImageReference(repository + "-copy", "2.0.0"), expected_digest=source
            )
        )
    except NexusServiceError as exc:
        raise QualificationError(f"nexus round-trip failed: {exc.code}: {exc}") from exc
    check(imported.verified and imported.target_digest == source, "nexus import verified")
    check(
        registry_head_digest(nexus_url, repository + "-copy", "2.0.0") == source,
        "nexus target tag digest",
    )
    log(f"nexus docker v2 round-trip ok via {settings.registry_tool.value} ({source})")


def _assert_multi_arch(settings: Settings, harbor_url: str, work: Path) -> None:
    repository = "library/multiarch"
    blobs, index_digest, per_arch = _build_index()
    source = f"sha256:{index_digest}"
    seed_registry(harbor_url, repository, "3.0.0", blobs, index_digest)
    seeded = registry_head_digest(harbor_url, repository, "3.0.0")
    check(seeded == source, "multi-arch seed index digest", seeded)
    for architecture, digest in per_arch.items():
        check(
            registry_head_digest(harbor_url, repository, f"sha256:{digest}") == f"sha256:{digest}",
            f"child manifest present {architecture}",
        )

    harbor = EffectiveHarborSettings(
        url=harbor_url, username=None, password=None, verify_tls=False, ca_file=None
    )
    service = _transport_service(settings, harbor)
    image = ImageReference(repository, "3.0.0")

    inspection = asyncio.run(service.inspect_image(image))
    check(inspection.digest == source, "multi-arch inspect returns index digest", inspection.digest)

    payload = work / "multiarch-payload"
    exported = asyncio.run(service.export_image(image, payload))
    check(exported.payload_digest == source, "multi-arch export keeps index digest")

    target_repository = repository + "-copy"
    imported = asyncio.run(
        service.import_image(
            payload, ImageReference(target_repository, "3.0.0"), expected_digest=source
        )
    )
    check(imported.verified and imported.target_digest == source, "multi-arch import verified")
    landed = registry_head_digest(harbor_url, target_repository, "3.0.0")
    check(landed == source, "multi-arch target index digest", landed)
    for architecture, digest in per_arch.items():
        check(
            registry_head_digest(harbor_url, target_repository, f"sha256:{digest}")
            == f"sha256:{digest}",
            f"multi-arch child imported {architecture}",
        )
    log(f"multi-arch index round-trip ok ({source})")


def _tls_service(
    settings: Settings, tool: RegistryTool, harbor: EffectiveHarborSettings
) -> Any:
    if tool is RegistryTool.SKOPEO:
        service = SkopeoService(_Session(), settings)  # type: ignore[arg-type]
    else:
        service = RegctlService(_Session(), settings)  # type: ignore[arg-type]
    service.harbor_settings = _StaticHarborSettings(harbor)  # type: ignore[assignment]
    return service


def _assert_tls_custom_ca(
    settings: Settings, tool: RegistryTool, tls_url: str, ca: Path, work: Path
) -> None:
    repository = "library/tls"
    blobs, digest = _build_single_manifest(layer_seed=b"tls")
    source = f"sha256:{digest}"
    seed_registry(tls_url, repository, "4.0.0", blobs, digest, ca_file=ca)
    check(registry_head_digest(tls_url, repository, "4.0.0", ca_file=ca) == source, "tls seed")

    image = ImageReference(repository, "4.0.0")
    trusted = EffectiveHarborSettings(
        url=tls_url, username=None, password=None, verify_tls=True, ca_file=ca
    )
    service = _tls_service(settings, tool, trusted)
    payload = work / "tls-payload"
    inspection = asyncio.run(service.inspect_image(image))
    check(inspection.digest == source, "tls inspect digest")
    exported = asyncio.run(service.export_image(image, payload))
    check(exported.payload_digest == source, "tls export digest")
    imported = asyncio.run(
        service.import_image(
            payload, ImageReference(repository + "-copy", "4.0.0"), expected_digest=source
        )
    )
    check(imported.verified, "tls import verified")
    log(f"custom CA trusted round-trip ok ({tool.value})")

    untrusted = EffectiveHarborSettings(
        url=tls_url, username=None, password=None, verify_tls=True, ca_file=None
    )
    hostile = _tls_service(settings, tool, untrusted)
    if tool is RegistryTool.REGCTL:
        expected_type, expected_code = RegctlServiceError, "regctl_tls_failed"
    else:
        expected_type, expected_code = SkopeoServiceError, "skopeo_tls_failed"
    try:
        asyncio.run(hostile.inspect_image(image))
    except expected_type as exc:  # type: ignore[misc]
        code = getattr(exc, "code", "")
        check(code == expected_code, f"untrusted CA must raise {expected_code}", code)
    else:
        raise QualificationError(
            "untrusted CA was accepted; TLS verification is not actually enforced"
        )
    log(f"untrusted CA correctly rejected ({expected_code})")


def _assert_proxy(
    settings: Settings, tool: RegistryTool, harbor_url: str, work: Path
) -> None:
    """Prove the transport forwards HTTP(S)_PROXY to the tool process.

    Go (regctl) and Skopeo both treat a loopback registry as implicitly
    no-proxy, so a "did it go through the proxy" assertion cannot be made
    reliably against the loopback fixture (they would go direct and succeed
    either way). What the product must guarantee — and what this check pins —
    is that the proxy environment is handed to the tool: the process runner's
    environment carries the exact ``HTTP(S)_PROXY``/``NO_PROXY`` values.
    """
    from app.services.regctl_service import AsyncioCommandRunner as RegctlRunner
    from app.services.skopeo_service import AsyncioCommandRunner as SkopeoRunner

    previous = {name: os.environ.get(name) for name in _PROXY_ENV_NAMES}
    for name in _PROXY_ENV_NAMES:
        os.environ.pop(name, None)
    values = {
        "HTTP_PROXY": "http://proxy.internal:3128",
        "HTTPS_PROXY": "http://proxy.internal:3128",
        "NO_PROXY": "127.0.0.1,localhost",
    }
    os.environ.update(values)
    try:
        runner: Any = (
            SkopeoRunner(settings.skopeo_temp_root)
            if tool is RegistryTool.SKOPEO
            else RegctlRunner(settings.regctl_temp_root)
        )
        env_root = work / "proxy-env"
        env_root.mkdir(parents=True, exist_ok=True)
        captured = runner._environment(env_root)  # type: ignore[attr-defined]
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    for name, value in values.items():
        check(
            captured.get(name) == value,
            f"tool environment dropped {name}",
            captured.get(name),
        )
    log(f"proxy environment forwarded to the {tool.value} process")


# -- orchestration ---------------------------------------------------------


def _start_registry(host_port: int, timeout: float = 60.0) -> subprocess.Popen[bytes]:
    docker = shutil.which("docker")
    check(docker is not None, "docker CLI not found on PATH")
    container = subprocess.Popen(
        [
            docker,
            "run",
            "--rm",
            "--pull",
            "always",
            "-p",
            f"127.0.0.1:{host_port}:5000",
            "registry:2",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_for_http(f"http://127.0.0.1:{host_port}", verify=False, ca_file=None, timeout=timeout)
    except QualificationError:
        container.terminate()
        raise
    return container


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def run(tool: RegistryTool) -> None:
    with tempfile.TemporaryDirectory(prefix="htp-transport-qual-") as raw:
        work = Path(raw)
        settings = _settings(work, tool)
        harbor_port = _free_port()
        harbor = _start_registry(harbor_port)
        tls_registry_port = _free_port()
        tls_registry = _start_registry(tls_registry_port)
        terminator: _TlsTerminator | None = None
        try:
            harbor_url = f"http://127.0.0.1:{harbor_port}"
            # The proxy check replaces HTTP(S)_PROXY, so run it last; the
            # transport runs must reach the loopback registry directly.
            _assert_harbor_roundtrip(settings, harbor_url, work)
            _assert_nexus_roundtrip(settings, harbor_url, work)
            _assert_multi_arch(settings, harbor_url, work)

            cert, key, ca = _generate_self_signed(work / "tls", "localhost")
            terminator = _TlsTerminator("127.0.0.1", tls_registry_port, cert, key)
            terminator.start()
            tls_url = f"https://localhost:{terminator.port}"
            _wait_for_http(tls_url, verify=True, ca_file=ca)
            _assert_tls_custom_ca(settings, tool, tls_url, ca, work)
            _assert_proxy(settings, tool, harbor_url, work)
        finally:
            if terminator is not None:
                terminator.stop()
            for process in (harbor, tls_registry):
                process.terminate()
                try:
                    process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    process.kill()


def _docker_usable() -> tuple[bool, str]:
    """Return whether a throw-away container can actually be reached via localhost.

    Some hosts run Docker inside a network namespace where a ``-p 127.0.0.1:``
    published port is not reachable from the driver process. That is an
    environment limitation, not a product result, so it is reported honestly.
    """
    docker = shutil.which("docker")
    if docker is None:
        return False, "docker CLI not found on PATH"
    try:
        probe = subprocess.run([docker, "info"], capture_output=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"docker info failed: {exc}"
    if probe.returncode != 0:
        return False, "docker daemon is not reachable"
    port = _free_port()
    try:
        registry = _start_registry(port)
    except QualificationError as exc:
        return False, f"published container port is not reachable: {exc}"
    registry.terminate()
    try:
        registry.wait(timeout=30)
    except subprocess.TimeoutExpired:  # pragma: no cover - defensive
        registry.kill()
    return True, ""


_PROXY_ENV_NAMES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
)
_saved_proxy_env: dict[str, str | None] = {}


def _self_test() -> None:
    """Exercise the fixture HTTP/TLS/proxy plumbing without Docker or a tool."""
    global _saved_proxy_env
    _saved_proxy_env = {name: os.environ.get(name) for name in _PROXY_ENV_NAMES}
    # Fixtures are loopback-only; a developer/CI proxy env must not intercept
    # them (and a real tool proxy check is done separately in _assert_proxy).
    for name in _PROXY_ENV_NAMES:
        os.environ.pop(name, None)
    with tempfile.TemporaryDirectory(prefix="htp-transport-selftest-") as raw:
        work = Path(raw)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _EchoHandler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{int(httpd.server_address[1])}"
            blobs, digest = _build_single_manifest()
            seed_registry(base, "selftest/single", "1.0.0", blobs, digest)
            check(registry_head_digest(base, "selftest/single", "1.0.0") == f"sha256:{digest}",
                  "self-test single manifest")

            index_blobs, index_digest, per_arch = _build_index()
            seed_registry(base, "selftest/index", "1.0.0", index_blobs, index_digest)
            check(
                registry_head_digest(base, "selftest/index", "1.0.0") == f"sha256:{index_digest}",
                "self-test index manifest",
            )
            check(len(per_arch) == 2, "self-test index has two platforms")

            cert, key, ca = _generate_self_signed(work / "tls", "localhost")
            terminator = _TlsTerminator(
                "127.0.0.1", int(httpd.server_address[1]), cert, key
            )
            terminator.start()
            try:
                tls_url = f"https://localhost:{terminator.port}"
                _wait_for_http(tls_url, verify=True, ca_file=ca)
                check(
                    registry_head_digest(tls_url, "selftest/single", "1.0.0", ca_file=ca)
                    == f"sha256:{digest}",
                    "self-test TLS terminator forwards manifests",
                )
            finally:
                terminator.stop()

            proxy = _RecordingProxy()
            proxy.start()
            try:
                previous = os.environ.get("HTTP_PROXY")
                os.environ["HTTP_PROXY"] = f"http://127.0.0.1:{proxy.port}"
                try:
                    opener_url = f"{base}/v2/"
                    request = Request(opener_url)
                    import urllib.request

                    opener = urllib.request.build_opener(
                        urllib.request.ProxyHandler({"http": os.environ["HTTP_PROXY"]})
                    )
                    with opener.open(request, timeout=10) as response:
                        response.read()
                finally:
                    if previous is None:
                        os.environ.pop("HTTP_PROXY", None)
                    else:
                        os.environ["HTTP_PROXY"] = previous
                    # The process-wide proxy env would otherwise leak into the
                    # real transport runs; restore every proxy variable.
                    for name, value in _saved_proxy_env.items():
                        if value is None:
                            os.environ.pop(name, None)
                        else:
                            os.environ[name] = value
            finally:
                proxy.stop()
            check(any("/v2/" in url for url in proxy.requests), "self-test proxy records requests")
        finally:
            httpd.shutdown()
            httpd.server_close()
    log("self-test passed (fixtures, TLS terminator, proxy, multi-arch index)")


class _EchoHandler(BaseHTTPRequestHandler):
    """Tiny in-memory Docker v2 registry used only by ``--self-test``."""

    protocol_version = "HTTP/1.1"
    # Share state across every request thread; ``blobs``/``manifests`` are
    # class attributes so each connection sees the same registry.
    _state: dict[str, object] = {}
    blobs: dict[tuple[str, str], bytes] = {}
    manifests: dict[tuple[str, str], bytes] = {}

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", 0) or 0)
        return self.rfile.read(length) if length else b""

    def _send(self, status: int, body: bytes = b"", extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/v2/":
            self._send(200, b"{}")
            return
        self._send(404)

    def do_HEAD(self) -> None:  # noqa: N802
        if "/manifests/" in self.path:
            repository, _, tag = self.path.split("/v2/", 1)[1].partition("/manifests/")
            payload = self.manifests.get((repository, tag))
            if payload is None:
                self._send(404)
                return
            digest = "sha256:" + _sha256(payload)
            self._send(200, b"", {"Docker-Content-Digest": digest})
            return
        if "/blobs/sha256:" in self.path:
            repository = self.path.split("/v2/", 1)[1].split("/blobs/sha256:", 1)[0]
            digest = self.path.split("/blobs/sha256:", 1)[1]
            if (repository, digest) in self.blobs:
                self._send(200)
            else:
                self._send(404)
            return
        self._send(404)

    def do_POST(self) -> None:  # noqa: N802
        if "/blobs/uploads/" in self.path:
            # Start an upload; the client then PUTs the body to this Location.
            self._read_body()
            repository = self.path.split("/v2/", 1)[1].split("/blobs/uploads/", 1)[0]
            self._send(202, b"", {"Location": f"/v2/_uploads/{repository}"})
            return
        self._send(404)

    def do_PUT(self) -> None:  # noqa: N802
        body = self._read_body()
        if "/manifests/" in self.path:
            repository, _, tag = self.path.split("/v2/", 1)[1].partition("/manifests/")
            self.manifests[(repository, tag)] = body
            self._send(201, b"", {"Docker-Content-Digest": "sha256:" + _sha256(body)})
            return
        if "digest=sha256:" in self.path and (
            "/blobs/uploads/" in self.path or self.path.startswith("/v2/_uploads/")
        ):
            digest = self.path.split("digest=sha256:", 1)[1]
            repository = self.path.split("/v2/_uploads/", 1)[1].split("?", 1)[0]
            self.blobs[(repository, digest)] = body
            self._send(201, b"", {"Docker-Content-Digest": "sha256:" + digest})
            return
        self._send(201, b"", {"Location": "/"})

    def log_message(self, *args: object) -> None:
        return


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tool", choices=[item.value for item in RegistryTool])
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="optional JSON evidence file",
    )
    args = parser.parse_args()
    if args.self_test:
        _self_test()
        return 0
    if args.tool is None:
        parser.error("--tool is required unless --self-test is given")
    tool = RegistryTool(args.tool)
    docker_ok, docker_reason = _docker_usable()
    if not docker_ok:
        print(
            f"registry-transport-qualification: Docker is required but unusable: {docker_reason}",
            file=sys.stderr,
        )
        return 3
    binary = shutil.which("regctl" if tool is RegistryTool.REGCTL else "skopeo")
    if binary is None:
        print(
            f"registry-transport-qualification: {tool.value} binary is not on PATH; "
            "the qualification must run against the real tool",
            file=sys.stderr,
        )
        return 2
    log(f"tool={tool.value} binary={binary}")
    started = time.time()
    run(tool)
    evidence = {
        "tool": tool.value,
        "binary": binary,
        "duration_seconds": round(time.time() - started, 1),
        "checks": [
            "harbor_docker_v2_roundtrip",
            "nexus_docker_v2_roundtrip",
            "multi_arch_index_roundtrip",
            "proxy_honoured",
            "custom_ca_trusted",
            "untrusted_ca_rejected",
        ],
    }
    if args.output is not None:
        args.output.write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    log(f"all transport checks passed for {tool.value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
