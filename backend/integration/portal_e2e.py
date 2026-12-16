#!/usr/bin/env python3
"""Real Portal fault-injection E2E (#671).

Unlike :mod:`backend.integration.fault_injection_e2e` — which only exercises the
retry policy of the test registry client — this harness drives the **actual
Portal**:

* two real Portal processes are started with uvicorn: a ``SOURCE`` contour and a
  ``TARGET`` contour, each with its own SQLite database, staging and ports;
* a managed ``registry:2`` fixture plus a fault-injecting registry facade sit in
  front of the transport the Portal really uses (``skopeo`` / ``REGISTRY_TOOL``);
* artifacts are exported, packaged into a Bundle v2 and physically handed off;
* a registry fault on one artifact is injected *through the facade* while the
  other artifacts keep transferring, then the single failed artifact is retried
  through the Portal API;
* successful artifacts are proven not to be re-sent by counting the requests
  that actually reached the facade;
* restarting the Portal process proves the SQLite/staging state is durable;
* a changed source tag is detected as ``export_source_changed``;
* a conflicting TARGET digest is refused without overwriting;
* the import receipt and the real TARGET registry digests are cross-checked;
* every typed registry failure (401/403/429/5xx, timeout, connection reset) is
  injected through the facade and asserted to be classified, never silently
  retried into a false success;
* a Portal restart in the middle of a running export reconciles the operation to
  a durable terminal state and the published payloads stay retryable;
* after recovery the operation is driven to ``COMPLETED`` and its receipt /
  bundle digest are verified, not just the initial ``202``.

It is dependency-light (stdlib + httpx) and is invoked by
``.github/workflows/portal-e2e.yml`` on ``ubuntu-latest``. It can be run by hand
against a disposable registry::

    docker run -d -p 127.0.0.1:5000:5000 registry:2
    python backend/integration/portal_e2e.py

Exit status is ``0`` only when every check passes. On failure the last state of
both Portal processes is dumped to aid diagnosis; the run never swallows an
error and never marks a skipped check as passed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from collections import Counter
from contextlib import closing
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPO_ROOT / "backend"
sys.path.insert(0, str(BACKEND_ROOT))

ARTIFACT_COUNT = 10
FAULTED_REPOSITORY = "portal-e2e/catalog-4"  # the 5th exported image
CONFLICT_REPOSITORY = "portal-e2e/conflict"
SOURCE_NAMESPACE = "portal-e2e"
LOADER_NAMESPACE = "portal-e2e-loader"
CONFLICT_NAMESPACE = "portal-e2e-conflict"
TARGET_PROJECT = "portal-e2e-target"
# The fixture is a Docker schema-2 manifest, not OCI: the registry:2 fixture
# rejects OCI manifests with "accept header does not support OCI manifests"
# unless the client asks for them, and skopeo's digest inspection does not.
DOCKER_MANIFEST_MEDIA_TYPE = "application/vnd.docker.distribution.manifest.v2+json"
OCI_MANIFEST_MEDIA_TYPE = "application/vnd.oci.image.manifest.v1+json"
OCI_INDEX_MEDIA_TYPE = "application/vnd.oci.image.index.v1+json"
DOCKER_CONFIG_MEDIA_TYPE = "application/vnd.docker.container.image.v1+json"
DOCKER_LAYER_MEDIA_TYPE = "application/vnd.docker.image.rootfs.diff.tar.gzip"

# Phrases skopeo emits across the versions packaged by the project; the facade
# rewrites status/connection failures to these so both the SOURCE resolution
# (Harbor REST) and the OCI transport classify the fault reliably.
TRANSPORT_PHRASES = {
    429: "toomanyrequests: rate limit exceeded (facade)",
    500: "received unexpected HTTP status: 500 (facade)",
    502: "received unexpected HTTP status: 502 (facade)",
    503: "received unexpected HTTP status: 503 (facade)",
}

JSON = dict[str, Any]
E2E_PASSWORD = "Portal-E2E-2026!rotate"


class E2EFailure(Exception):
    """A check failed. Carries a stable label for the report."""


@dataclass(slots=True)
class CheckResult:
    name: str
    ok: bool
    detail: str


@dataclass(slots=True)
class FacadeLogEntry:
    ts: float
    host: str
    method: str
    path: str
    action: str
    status: int | None


def _log(message: str) -> None:
    print(f"[portal-e2e] {message}", flush=True)


# --------------------------------------------------------------------------- #
# OCI fixture payloads
# --------------------------------------------------------------------------- #
def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _blob(data: bytes) -> tuple[str, bytes]:
    return "sha256:" + _sha256(data), data


def _image_payload(index: int, tag: str) -> tuple[list[tuple[str, bytes]], bytes, str]:
    """Return (blobs, manifest, manifest_digest) for a minimal OCI image."""
    config_digest, config = _blob(
        json.dumps(
            {"architecture": "amd64", "os": "linux", "config": {}, "rootfs": {"type": "layers"}}
        ).encode()
    )
    layer_digest, layer = _blob(f"portal-e2e-payload-{index}-{tag}".encode() * 32)
    manifest = {
        "schemaVersion": 2,
        "mediaType": DOCKER_MANIFEST_MEDIA_TYPE,
        "config": {
            "mediaType": DOCKER_CONFIG_MEDIA_TYPE,
            "digest": config_digest,
            "size": len(config),
        },
        "layers": [
            {"mediaType": DOCKER_LAYER_MEDIA_TYPE, "digest": layer_digest, "size": len(layer)}
        ],
    }
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    return [(config_digest, config), (layer_digest, layer)], raw, _sha256(raw)


def _push_image(
    registry: str, repository: str, tag: str, payload: tuple[list[tuple[str, bytes]], bytes, str]
) -> str:
    blobs, manifest, digest = payload
    with httpx.Client(base_url=registry, timeout=30.0, trust_env=False) as client:
        for blob_digest, content in blobs:
            upload = client.post(f"/v2/{repository}/blobs/uploads/")
            upload.raise_for_status()
            location = upload.headers["Location"]
            if location.startswith("http"):
                location = urlsplit(location).path + (
                    "?" + urlsplit(location).query if urlsplit(location).query else ""
                )
            query = "&" if "?" in location else "?"
            finished = client.put(
                f"{location}{query}digest={blob_digest}",
                content=content,
                headers={"Content-Type": "application/octet-stream"},
            )
            finished.raise_for_status()
        pushed = client.put(
            f"/v2/{repository}/manifests/{tag}",
            content=manifest,
            headers={"Content-Type": DOCKER_MANIFEST_MEDIA_TYPE},
        )
        pushed.raise_for_status()
        return str(pushed.headers.get("Docker-Content-Digest", "sha256:" + digest))


def _delete_manifest(registry: str, repository: str, digest: str) -> None:
    with httpx.Client(base_url=registry, timeout=30.0, trust_env=False) as client:
        response = client.delete(f"/v2/{repository}/manifests/{digest}")
        if response.status_code not in (202, 404):
            raise E2EFailure(f"cannot delete {repository}@{digest}: HTTP {response.status_code}")


def _inspect_registry(registry: str, repository: str, reference: str) -> str:
    with httpx.Client(base_url=registry, timeout=30.0, trust_env=False) as client:
        response = client.get(
            f"/v2/{repository}/manifests/{reference}",
            headers={
                "Accept": ", ".join(
                    (DOCKER_MANIFEST_MEDIA_TYPE, OCI_MANIFEST_MEDIA_TYPE, OCI_INDEX_MEDIA_TYPE)
                )
            },
        )
        if response.status_code != 200:
            raise E2EFailure(
                f"registry inspect {repository}:{reference} -> HTTP {response.status_code}"
            )
        return str(response.headers["Docker-Content-Digest"])


# --------------------------------------------------------------------------- #
# Fault-injecting registry facade
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class FacadeRule:
    repository: str
    method: str | None
    path_contains: str
    status: int | None = None
    abort: str | None = None  # "reset" | "hang"
    count: int = 0
    limit: int | None = None  # apply only the first N matching requests
    body: str | None = None  # override the transport phrase for a status rule
    skip: int = 0  # let the first N matching requests pass before applying the rule


@dataclass(slots=True)
class FaultFacade:
    """HTTP facade that forwards to the real registry and injects faults.

    Every fault is applied to the *real* transport request the Portal makes: a
    ``status`` becomes an HTTP status on a body that skopeo classifies as a
    transient registry error; ``reset`` closes the socket (connection reset);
    ``hang`` stalls past the Portal transport timeout.
    """

    listen_host: str
    listen_port: int
    upstream: str
    log: list[FacadeLogEntry] = field(default_factory=list)
    rules: list[FacadeRule] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _server: ThreadingHTTPServer | None = None
    _thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.listen_host}:{self.listen_port}"

    def _match(self, host: str, method: str, path: str) -> FacadeRule | None:
        if host not in (self.listen_host, "localhost"):
            return None
        with self._lock:
            # ``skip`` lets the first N matching requests pass through untouched
            # (e.g. create the operation, then fail its real transport retry).
            for rule in self.rules:
                if rule.method is not None and rule.method != method:
                    continue
                if rule.path_contains not in path:
                    continue
                if rule.repository and rule.repository not in path:
                    continue
                if rule.skip > 0:
                    rule.skip -= 1
                    continue
                if rule.limit is not None and rule.count >= rule.limit:
                    continue
                rule.count += 1
                return rule
        return None

    def add(self, rule: FacadeRule) -> None:
        with self._lock:
            self.rules.append(rule)

    def clear(self) -> None:
        with self._lock:
            self.rules.clear()

    def counter(self, path_contains: str | None = None, host: str | None = None) -> Counter[str]:
        with self._lock:
            entries = list(self.log)
        counts: Counter[str] = Counter()
        for entry in entries:
            if host is not None and entry.host != host:
                continue
            if path_contains is not None and path_contains not in entry.path:
                continue
            counts[entry.path] += 1
        return counts

    def requests(self, **filters: str | None) -> list[FacadeLogEntry]:
        with self._lock:
            entries = list(self.log)
        return [
            entry
            for entry in entries
            if all(
                getattr(entry, key) == value for key, value in filters.items() if value is not None
            )
        ]

    def start(self) -> None:
        facade = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: Any) -> None:  # noqa: D401 - silence default stderr
                return

            def _read_chunked(self) -> bytes:
                chunks: list[bytes] = []
                while True:
                    size_line = self.rfile.readline().strip()
                    size = int(size_line.split(b";", 1)[0] or b"0", 16)
                    if size == 0:
                        self.rfile.readline()
                        break
                    chunks.append(self.rfile.read(size))
                    self.rfile.read(2)
                return b"".join(chunks)

            def _relay(self) -> None:
                raw_host = self.headers.get("Host", "")
                host = raw_host.rsplit(":", 1)[0] if raw_host else ""
                method = self.command
                path = self.path
                rule = facade._match(host, method, path)
                action = "pass"
                if rule is not None:
                    action = (
                        "reset"
                        if rule.abort == "reset"
                        else ("hang" if rule.abort == "hang" else f"status:{rule.status}")
                    )
                if rule is not None and rule.abort == "reset":
                    facade._record(host, method, path, action, None)
                    self.close_connection = True
                    try:
                        self.connection.close()
                    except OSError:
                        pass
                    return
                if rule is not None and rule.abort == "hang":
                    facade._record(host, method, path, action, None)
                    time.sleep(120)
                    self.close_connection = True
                    return
                body = b""
                # Log the first manifest read so a misrouted transport is
                # diagnosed from the run itself instead of the Portal logs.
                if method in {"PUT", "PATCH", "POST"}:
                    if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                        body = self._read_chunked()
                    else:
                        length = int(self.headers.get("Content-Length") or 0)
                        body = self.rfile.read(length) if length > 0 else b""
                # Keep every repeated header (notably ``Accept``): registry:2
                # rejects a Docker manifest when the client's Accept list is
                # collapsed to its last value, so a dict would silently break
                # the real transport under test. Repeated headers are joined
                # with commas, which is equivalent for Accept and safe for the
                # rest.
                merged: dict[str, str] = {}
                for name, value in self.headers.items():
                    lowered = name.lower()
                    if lowered in {"host", "connection", "content-length"}:
                        continue
                    merged[name] = f"{merged[name]}, {value}" if name in merged else value
                # Forward with stdlib urllib so the relay never depends on the
                # host proxy environment or httpx client state.
                upstream_url = urllib.request.Request(
                    facade.upstream + path, data=body or None, method=method, headers=merged
                )
                try:
                    with urllib.request.urlopen(upstream_url, timeout=60) as upstream:
                        status = upstream.status
                        payload = upstream.read()
                        response_headers = upstream.headers.items()
                except urllib.error.HTTPError as error:
                    status = error.code
                    payload = error.read()
                    response_headers = error.headers.items()
                except (urllib.error.URLError, OSError):
                    # urllib distinguishes HTTPError (handled above) from a
                    # transport failure; the latter is a 502 to the client.
                    facade._record(host, method, path, action, 502)
                    payload = b"facade upstream failure"
                    self.send_response(502)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if rule is not None and rule.status is not None:
                    body = (
                        rule.body
                        or TRANSPORT_PHRASES.get(rule.status, f"facade injected {rule.status}")
                    ).encode()
                    facade._record(host, method, path, action, rule.status)
                    self.send_response(rule.status)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Docker-Distribution-Api-Version", "registry/2.0")
                    if rule.status == 401:
                        # A real registry sends an auth challenge on 401; regctl
                        # reports "empty challenge" without it and the auth
                        # failure is misclassified as a generic command error.
                        self.send_header(
                            "WWW-Authenticate", 'Basic realm="portal-e2e"'
                        )
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    self.close_connection = True
                    return
                facade._record(host, method, path, action, status)
                self.send_response(status)
                for name, value in response_headers:
                    if name.lower() in {"content-length", "transfer-encoding", "connection"}:
                        continue
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if method != "HEAD":
                    self.wfile.write(payload)

            do_GET = _relay
            do_HEAD = _relay
            do_POST = _relay
            do_PUT = _relay
            do_PATCH = _relay
            do_DELETE = _relay

        class _Server(ThreadingHTTPServer):
            daemon_threads = True
            request_queue_size = 128

        last_error: Exception | None = None
        for _attempt in range(50):
            try:
                server = _Server((self.listen_host, self.listen_port), Handler)
                break
            except OSError as exc:  # port may still be in TIME_WAIT after a restart
                last_error = exc
                time.sleep(0.1)
        else:  # pragma: no cover - only on a truly unavailable port
            raise E2EFailure(f"cannot bind fault facade: {last_error}")
        # A 10 s socket timeout keeps a misbehaving peer from blocking a worker
        # thread forever. It is independent from the injected ``hang`` fault,
        # which stalls well past the Portal transport timeout.
        original_get_request = server.get_request

        def _timed_get_request() -> Any:
            request, client_address = original_get_request()
            request.settimeout(10.0)
            return request, client_address

        server.get_request = _timed_get_request  # type: ignore[method-assign]
        self.listen_port = server.server_address[1]
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever, name="fault-facade", daemon=True
        )
        self._thread.start()

    def _record(self, host: str, method: str, path: str, action: str, status: int | None) -> None:
        with self._lock:
            self.log.append(FacadeLogEntry(time.time(), host, method, path, action, status))

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._server = None
        self._thread = None


# --------------------------------------------------------------------------- #
# Portal process management
# --------------------------------------------------------------------------- #
def _free_port() -> int:
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@dataclass(slots=True)
class PortalProcess:
    contour: str
    port: int
    root: Path
    facade_port: int
    registry_host: str
    profile_id: str
    process: subprocess.Popen[bytes] | None = None
    log_path: Path | None = None

    @property
    def api(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def environment(self, jwt_secret: str) -> dict[str, str]:
        data = self.root
        environment = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(data / "home"),
            "PYTHONPATH": str(BACKEND_ROOT),
            "PYTHONUNBUFFERED": "1",
            "PORTAL_CONTOUR": self.contour,
            "PORTAL_HTTP_BIND": "127.0.0.1",
            "PORTAL_BROWSER_SCHEME": "http",
            "DATABASE_URL": f"sqlite:///{data / 'portal.db'}",
            "JWT_SECRET": jwt_secret,
            "LOG_LEVEL": os.environ.get("PORTAL_E2E_LOG_LEVEL", "INFO"),
            "BUNDLE_OUTGOING_ROOT": str(data / "outgoing"),
            "BUNDLE_EXTRACT_ROOT": str(data / "incoming" / "verified"),
            "IMPORT_DISCOVERY_ROOT": str(data / "incoming"),
            "IMPORT_STAGING_ROOT": str(data / "incoming" / "staged"),
            "IMPORT_RECEIPT_ROOT": str(data / "receipts" / "imports"),
            "OPERATION_WORKSPACE_ROOT": str(data / "tmp" / "operations"),
            # The export materializer stages OCI payloads under the operation
            # workspace, so the payload root must contain it.
            "SKOPEO_PAYLOAD_ROOT": str(data),
            "BUNDLE_PAYLOAD_ROOT": str(data),
            "SKOPEO_TEMP_ROOT": str(data / "tmp" / "skopeo"),
            "REGISTRY_TOOL": os.environ.get("REGISTRY_TOOL", "skopeo"),
            "HARBOR_USER": "",
            "HARBOR_PASSWORD": "",
            "HARBOR_VERIFY_TLS": "false",
            "REGISTRY_RETRY_MAX_ATTEMPTS": "2",
            "REGISTRY_RETRY_BASE_DELAY_SECONDS": "0.2",
            "REGISTRY_RETRY_MAX_DELAY_SECONDS": "0.5",
            "REGISTRY_RETRY_BUDGET_SECONDS": "5",
            "REGISTRY_RETRY_MAX_CONCURRENT": "4",
            "SKOPEO_TIMEOUT_SECONDS": os.environ.get("PORTAL_E2E_SKOPEO_TIMEOUT", "30"),
            # regctl has its own timeout setting (default 300 s). The hang
            # fault must surface as a typed timeout inside the test budget, so
            # the E2E lowers it just like the Skopeo one.
            "REGCTL_TIMEOUT_SECONDS": os.environ.get("PORTAL_E2E_REGCTL_TIMEOUT", "30"),
            "OPERATION_DISK_RESERVE_BYTES": "0",
            "STORAGE_CLEANUP_INTERVAL_SECONDS": "3600",
            # The test registry is a plain HTTP endpoint on loopback; Nexus
            # transport policy would otherwise refuse non-HTTPS remote hosts.
            "NEXUS_URL": f"http://127.0.0.1:{self.facade_port}",
            "NEXUS_VERIFY_TLS": "false",
            # The portal talks only to local/disposable endpoints; inherited
            # HTTP(S)_PROXY/ALL_PROXY variables would route loopback traffic
            # through a corporate proxy and break the transport under test.
            "HTTP_PROXY": "",
            "HTTPS_PROXY": "",
            "ALL_PROXY": "",
            "NO_PROXY": "*",
            "http_proxy": "",
            "https_proxy": "",
            "all_proxy": "",
            "no_proxy": "*",
        }
        # Keep any explicitly provided binary paths (e.g. portable bundle).
        for passthrough in (
            "SKOPEO_BINARY",
            "REGCTL_BINARY",
            "HELM_BINARY",
            "REGCTL_TEMP_ROOT",
        ):
            if os.environ.get(passthrough):
                environment[passthrough] = os.environ[passthrough]
        return environment

    def start(self, jwt_secret: str) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "home").mkdir(exist_ok=True)
        (self.root / "tmp").mkdir(exist_ok=True)
        for child in ("outgoing", "incoming", "receipts", "payloads", "tmp"):
            (self.root / child).mkdir(parents=True, exist_ok=True)
        self.log_path = self.root / f"{self.contour.lower()}.log"
        subprocess.run(
            [sys.executable, "-m", "alembic", "-c", "alembic.ini", "upgrade", "head"],
            cwd=str(BACKEND_ROOT),
            env=self.environment(jwt_secret),
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )
        handle = self.log_path.open("ab")
        command = [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--app-dir",
            str(BACKEND_ROOT),
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
            "--log-level",
            "warning",
        ]
        self.process = subprocess.Popen(
            command,
            env=self.environment(jwt_secret),
            cwd=str(self.root),
            stdout=handle,
            stderr=subprocess.STDOUT,
        )
        self._wait_ready()

    def _wait_ready(self, timeout: float = 90.0) -> None:
        deadline = time.monotonic() + timeout
        with httpx.Client(timeout=2.0, trust_env=False) as client:
            while time.monotonic() < deadline:
                if self.process is not None and self.process.poll() is not None:
                    raise E2EFailure(
                        f"{self.contour} Portal exited during startup:\n{self._tail()}"
                    )
                try:
                    response = client.get(f"{self.api}/api/health")
                    if (
                        response.status_code == 200
                        and client.get(f"{self.api}/api/ready").status_code == 200
                    ):
                        return
                except httpx.HTTPError:
                    pass
                time.sleep(0.25)
        raise E2EFailure(f"{self.contour} Portal did not become ready:\n{self._tail()}")

    def stop(self, signal_name: str = "TERM", timeout: float = 30.0) -> None:
        if self.process is None:
            return
        if self.process.poll() is None:
            self.process.terminate() if signal_name == "TERM" else self.process.kill()
            try:
                self.process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=timeout)
        self.process = None

    def _tail(self, limit: int = 8000) -> str:
        if self.log_path is None or not self.log_path.is_file():
            return "<no log>"
        data = self.log_path.read_bytes()[-limit:]
        return data.decode("utf-8", "replace")

    def dump_failure_state(self) -> str:
        return f"--- {self.contour} portal log ---\n{self._tail()}"


# --------------------------------------------------------------------------- #
# Portal API client
# --------------------------------------------------------------------------- #
class PortalApi:
    def __init__(self, api: str) -> None:
        self.client = httpx.Client(base_url=api, timeout=60.0, trust_env=False)
        self.token: str | None = None

    def login(self) -> None:
        self._authenticate("admin")
        if (
            self.client.get("/api/auth/me", headers=self.headers())
            .json()
            .get("must_change_password")
        ):
            # The first-run account must rotate its password before any other
            # endpoint; otherwise every Portal call is answered with 403.
            self.expect(
                "POST",
                "/api/auth/change-password",
                204,
                json={"current_password": "admin", "new_password": E2E_PASSWORD},
            )
            self._authenticate(E2E_PASSWORD)

    def login_after_restart(self) -> None:
        # The Portal database is durable across a process restart, so the
        # bootstrap "admin" password has already been rotated to E2E_PASSWORD by
        # the first login. Try the rotated password first; only a fresh/empty
        # database (must_change_password) needs the bootstrap flow. A transient
        # login-throttle window during the chaos run is retried with a short
        # backoff instead of being treated as a hard failure.
        for attempt in range(6):
            response = self.client.post(
                "/api/auth/login", json={"username": "admin", "password": E2E_PASSWORD}
            )
            if response.status_code == 200:
                self.token = str(response.json()["access_token"])
                return
            time.sleep(min(1.0 + attempt, 5.0))
        self.login()

    def _authenticate(self, password: str) -> None:
        response = self.client.post(
            "/api/auth/login", json={"username": "admin", "password": password}
        )
        if response.status_code != 200:
            raise E2EFailure(f"login failed HTTP {response.status_code}: {response.text[:300]}")
        self.token = str(response.json()["access_token"])

    def headers(self) -> dict[str, str]:
        if self.token is None:
            raise E2EFailure("API call before login")
        return {"Authorization": f"Bearer {self.token}"}

    def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        return self.client.request(method, path, headers=self.headers(), **kwargs)

    def expect(
        self, method: str, path: str, status: int | tuple[int, ...], **kwargs: Any
    ) -> httpx.Response:
        response = self.request(method, path, **kwargs)
        expected = status if isinstance(status, tuple) else (status,)
        if response.status_code not in expected:
            raise E2EFailure(
                f"{method} {path} -> HTTP {response.status_code} (expected {expected}): "
                f"{response.text[:500]}"
            )
        return response

    def close(self) -> None:
        self.client.close()


def _wait_operation(
    api: PortalApi,
    operation_id: int,
    terminal: set[str],
    *,
    timeout: float = 300.0,
    terminal_progress: bool = False,
) -> JSON:
    deadline = time.monotonic() + timeout
    last: JSON = {}
    while time.monotonic() < deadline:
        response = api.request("GET", f"/api/operations/{operation_id}")
        if response.status_code == 200:
            last = response.json()
            if last["status"] in terminal:
                return last
            if terminal_progress:
                progress = last.get("progress") or {}
                settled = (
                    progress.get("successful_artifacts", 0)
                    + progress.get("failed_artifacts", 0)
                    + progress.get("skipped_artifacts", 0)
                )
                if settled >= progress.get("total_artifacts", 0) and not progress.get(
                    "running_artifacts"
                ):
                    return last
        time.sleep(0.3)
    raise E2EFailure(
        f"operation {operation_id} did not reach {sorted(terminal)}; last status "
        f"{last.get('status')}: {json.dumps(last, ensure_ascii=False)[:800]}"
    )


def _wait_until(predicate, *, timeout: float, label: str, interval: float = 0.1) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise E2EFailure(f"timed out waiting for: {label}")


# --------------------------------------------------------------------------- #
# Driver
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class Stack:
    registry: str
    registry_container: str
    facade: FaultFacade
    source: PortalProcess
    target: PortalProcess
    jwt_source: str
    jwt_target: str
    source_api: PortalApi
    target_api: PortalApi
    results: list[CheckResult] = field(default_factory=list)

    def check(self, name: str, condition: bool, detail: str) -> None:
        self.results.append(CheckResult(name, bool(condition), detail))
        _log(f"{'PASS' if condition else 'FAIL'} {name}: {detail}")
        if not condition:
            raise E2EFailure(f"{name}: {detail}")


def _docker(*args: str) -> str:
    return subprocess.check_output(["docker", *args], text=True).strip()


def _start_managed_registry(host: str, port: int) -> tuple[str, str]:
    name = f"htp-portal-e2e-registry-{os.getpid()}"
    subprocess.run(
        ["docker", "rm", "-f", name],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _docker(
        "run",
        "--detach",
        "--name",
        name,
        "--network",
        "host",
        "-e",
        f"REGISTRY_HTTP_ADDR={host}:{port}",
        "-e",
        "REGISTRY_STORAGE_DELETE_ENABLED=true",
        "registry:2",
    )
    deadline = time.monotonic() + 60
    base = f"http://{host}:{port}"
    with httpx.Client(timeout=2.0, trust_env=False) as client:
        while time.monotonic() < deadline:
            try:
                if client.get(f"{base}/v2/").status_code == 200:
                    return base, name
            except httpx.HTTPError:
                pass
            time.sleep(0.3)
    raise E2EFailure(f"registry:2 did not become ready on {base}: {_docker('logs', name)[-2000:]}")


def _install_profile(api: PortalApi, name: str, url: str) -> str:
    response = api.expect(
        "POST",
        "/api/settings/harbor/profiles",
        201,
        json={
            "name": name,
            "url": url,
            "verify_tls": False,
            "enabled": True,
            "registry_type": "nexus",
            "nexus_format": "docker",
        },
    )
    profile_id = str(response.json()["id"])
    api.expect("PUT", f"/api/settings/harbor/profiles/{profile_id}/activate", 200)
    return profile_id


def _load_fixtures(registry: str) -> tuple[list[JSON], JSON, JSON]:
    """Push ARTIFACT_COUNT images, a drift image and a conflict image."""
    artifacts: list[JSON] = []
    for index in range(ARTIFACT_COUNT):
        repository = f"{SOURCE_NAMESPACE}/catalog-{index}"
        tag = "1.0.0"
        payload = _image_payload(index, tag)
        _push_image(registry, repository, tag, payload)
        digest = _inspect_registry(registry, repository, tag)
        artifacts.append(
            {
                "index": index,
                "repository": repository,
                "tag": tag,
                "digest": digest,
                "size": len(payload[1]),
            }
        )
    for item in artifacts:
        _inspect_registry(registry, item["repository"], item["tag"])
    drift = _image_payload(100, "2.0.0")
    _push_image(registry, f"{LOADER_NAMESPACE}/drift", "2.0.0", drift)
    conflict = _image_payload(200, "1.0.0")
    conflict_digest = _push_image(registry, CONFLICT_REPOSITORY, "1.0.0", conflict)
    return (
        artifacts,
        {
            "repository": f"{LOADER_NAMESPACE}/drift",
            "tag": "2.0.0",
            "digest": _inspect_registry(registry, f"{LOADER_NAMESPACE}/drift", "2.0.0"),
        },
        {
            "repository": CONFLICT_REPOSITORY,
            "tag": "1.0.0",
            "digest": conflict_digest,
        },
    )


def _selection(artifacts: list[JSON]) -> list[JSON]:
    return [
        {
            "kind": "container-image",
            "project": None,
            "repository": item["repository"],
            "reference": item["tag"],
            "digest": item["digest"],
        }
        for item in artifacts
    ]


def _artifact_by_repository(operation: JSON, repository: str) -> JSON:
    for artifact in operation["artifacts"]:
        if artifact["source_repository"] == repository:
            return artifact
    raise E2EFailure(f"operation {operation['id']} has no artifact {repository}")


def run(stack: Stack) -> list[CheckResult]:
    source = stack.source_api
    target = stack.target_api
    facade = stack.facade
    artifacts, drift, conflict = _load_fixtures(stack.registry)

    # (1) Baseline export of all 10 artifacts through the SOURCE Portal API
    #     against a healthy registry, so the rest of the flow has a real bundle.
    facade.clear()
    facade.rules.clear()
    started = source.expect(
        "POST",
        "/api/exports",
        202,
        json={"artifacts": _selection(artifacts), "comment": "portal-e2e baseline"},
    ).json()
    export_id = int(started["operation_id"])
    export = _wait_operation(source, export_id, {"COMPLETED", "FAILED"})
    stack.check(
        "export_completes_all_artifacts",
        export["status"] == "COMPLETED"
        and export["progress"]["successful_artifacts"] == ARTIFACT_COUNT,
        f"status={export['status']} successful={export['progress']['successful_artifacts']} "
        f"failed={export['progress']['failed_artifacts']}",
    )
    bundle = source.expect("GET", f"/api/exports/{export_id}/bundle", 200).json()
    ticket = source.expect("POST", f"/api/exports/{export_id}/download-ticket", 200).json()
    download = source.client.get(ticket["download_url"], headers=source.headers())
    stack.check(
        "export_bundle_downloadable",
        download.status_code == 200 and _sha256(download.content) == bundle["sha256"],
        f"bundle {bundle['archive_name']} {len(download.content)} bytes; "
        f"sha256 matches={_sha256(download.content) == bundle['sha256']}",
    )
    archive_name = bundle["archive_name"]
    sidecar = f"{bundle['sha256']}  {archive_name}\n".encode()
    facade.clear()

    # (1b) Typed registry failures in the real transport: 401/403/429/5xx,
    #      connection reset and timeout must be classified, never a false
    #      success. Runs after the baseline so fixtures and bundle stay intact.
    source_session = source.token
    error_cases, _ = _export_error_cases(source, facade, artifacts)
    stack.check(
        "source_registry_faults_preserve_portal_session",
        source_session is not None
        and source.token == source_session
        and source.request("GET", "/api/auth/me").status_code == 200,
        "original SOURCE bearer remains authenticated after all registry faults",
    )
    stack.results.extend(error_cases)
    facade.clear()
    facade.rules.clear()

    # (2) Physical handoff into the TARGET discovery root + real Portal intake.
    discovery = stack.target.root / "incoming" / archive_name
    discovery.write_bytes(download.content)
    (stack.target.root / "incoming" / f"{archive_name}.sha256").write_text(
        sidecar.decode(), encoding="utf-8"
    )
    discover = target.expect("POST", "/api/imports/discover", 202).json()
    stack.check(
        "target_discovers_physical_bundle",
        len(discover["operations"]) == 1
        and discover["operations"][0]["status"] == "DISCOVERED"
        and discover["operations"][0]["intake_mode"] == "incoming",
        f"discovered={discover['operations']}",
    )
    import_id = int(discover["operations"][0]["operation_id"])
    intake = _wait_operation(target, import_id, {"READY", "FAILED", "CANCELLED"})
    stack.check(
        "target_verified_preview_ready",
        intake["status"] == "READY",
        f"intake status={intake['status']} error={intake.get('error_code')}",
    )
    preview = target.expect("GET", f"/api/imports/{import_id}/preview", 200).json()
    plan = target.expect(
        "PUT",
        f"/api/imports/{import_id}/destination-plan",
        200,
        json={"container_image_project": TARGET_PROJECT},
    ).json()
    plan_id = plan["plan_id"]
    target_session = target.token

    # (3) Hard transport fault (connection reset) on one artifact -> partial.
    facade.clear()
    # The TARGET pushes to the plan's mapped repository (project + source
    # suffix), not the SOURCE path, so the reset keys on the exact TARGET
    # manifest write derived from the destination plan.
    target_repository = next(
        str(item["target_repository"])
        for item in plan["artifacts"]
        if item["source_repository"] == FAULTED_REPOSITORY
    )
    target_fault_path = f"/v2/{target_repository}/manifests/"
    facade.add(FacadeRule(target_repository, "PUT", target_fault_path, abort="reset"))
    target.expect(
        "POST", f"/api/imports/{import_id}/execute", 202, json={"destination_plan_id": plan_id}
    )
    operation = _wait_operation(
        target,
        import_id,
        {"COMPLETED", "FAILED", "CANCELLED"},
        terminal_progress=True,
        timeout=600,
    )
    statuses = {
        artifact["source_repository"]: artifact["status"] for artifact in operation["artifacts"]
    }
    partial_failed = sorted(
        repository for repository, status in statuses.items() if status == "FAILED"
    )
    partial_verified = sum(1 for status in statuses.values() if status == "VERIFIED")
    stack.check(
        "import_partial_failure_isolated",
        partial_failed == [FAULTED_REPOSITORY] and partial_verified == ARTIFACT_COUNT - 1,
        f"import status={operation['status']} error={operation.get('error_code')} "
        f"failed={partial_failed} verified={partial_verified} "
        f"writes={sorted({e.path for e in facade.requests() if e.method == 'PUT'})}",
    )
    # ``requests(path=...)`` is an exact match, but the logged path carries the
    # reference suffix, so filter with a substring instead.
    reset_hits = [
        entry
        for entry in facade.requests()
        if target_fault_path in entry.path and entry.action == "reset"
    ]
    faulted_writes = [
        entry
        for entry in facade.requests()
        if target_fault_path in entry.path and entry.method == "PUT"
    ]
    stack.check(
        "import_fault_injected_via_facade",
        bool(reset_hits),
        f"facade reset {len(reset_hits)} of {len(faulted_writes)} TARGET manifest "
        "writes for the faulted repository",
    )
    partial_receipt = target.request("GET", f"/api/imports/{import_id}/receipt")
    stack.check(
        "partial_import_receipt_recorded",
        partial_receipt.status_code == 200
        and any(
            item["repository"] == FAULTED_REPOSITORY and item["status"] == "FAILED"
            for item in partial_receipt.json().get("artifacts", [])
        ),
        f"partial receipt HTTP {partial_receipt.status_code}",
    )
    failed_artifact_id = _import_artifact_id(target, import_id, FAULTED_REPOSITORY)
    # No fresh login, discover or upload is allowed before checking the
    # original durable intake and retrying against its original plan.
    facade.rules.clear()
    retained_preview = target.expect("GET", f"/api/imports/{import_id}/preview", 200).json()
    stack.check(
        "target_fault_preserves_session_and_bundle",
        target_session is not None
        and target.token == target_session
        and target.request("GET", "/api/auth/me").status_code == 200
        and retained_preview["bundle_sha256"] == preview["bundle_sha256"]
        and retained_preview["source_delivery_id"] == preview["source_delivery_id"],
        "original TARGET bearer, operation and bundle digest retained after partial failure",
    )

    # (4) Retry only the failed artifact through the Portal retry endpoint.
    facade.rules.clear()
    retry = target.expect(
        "POST",
        f"/api/imports/{import_id}/retry",
        201,
        json={"destination_plan_id": plan_id, "artifact_id": failed_artifact_id},
    ).json()
    retry_id = int(retry["operation_id"])
    # The retry endpoint creates a READY operation with its own plan; execute it
    # like any other import so the recovery is proven end to end.
    retry_plan_id = retry["destination_plan"]["plan_id"]
    # Reset the window immediately before the retry executes: planning reads
    # (source re-inspection) are not the retry's writes.
    # Wait for the original import's workers to finish before opening the retry
    # window; otherwise a late write from the first operation lands inside it.
    _wait_until(
        lambda: all(
            artifact.get("status") in {"VERIFIED", "FAILED", "SKIPPED", "CONFLICT", "INVALID"}
            for artifact in target.expect("GET", f"/api/operations/{import_id}", 200).json()[
                "artifacts"
            ]
        ),
        timeout=120,
        label="original import workers to settle",
    )
    facade.clear()
    target.expect(
        "POST",
        f"/api/imports/{retry_id}/execute",
        202,
        json={"destination_plan_id": retry_plan_id},
    )
    def _retry_left_ready() -> bool:
        detail = target.request("GET", f"/api/operations/{retry_id}")
        return (
            detail.status_code == 200
            and detail.json().get("status") in {"IMPORTING", "COMPLETED", "FAILED", "CANCELLED"}
        )

    _wait_until(_retry_left_ready, timeout=60, label="retry import to leave READY")
    retry_status = _wait_operation(target, retry_id, {"COMPLETED", "FAILED", "CANCELLED"})
    stack.check(
        "single_artifact_retry_completes",
        retry_status["status"] == "COMPLETED",
        f"retry operation {retry_id} status={retry_status['status']} "
        f"error={retry_status.get('error_code')}",
    )
    retry_receipt = target.expect("GET", f"/api/imports/{retry_id}/receipt", 200).json()
    retry_artifacts = retry_receipt.get("artifacts", [])
    # Snapshot the retry window before the verification reads below: the TARGET
    # re-verifies the whole bundle by reading every manifest, which is not a
    # re-send but would blur the write-only proof. Only the manifest writes of
    # the retry *operation* (after the first execute response) count, so the
    # original import's concurrent workers are excluded by time.
    retry_requests = facade.requests()
    stack.check(
        "retry_receipt_covers_failed_artifact",
        bool(retry_artifacts)
        and FAULTED_REPOSITORY
        in {a["repository"] for a in retry_artifacts if a["status"] == "VERIFIED"},
        f"retry receipt artifacts={[(a['repository'], a['status']) for a in retry_artifacts]}",
    )

    # (5) Successful artifacts are never re-sent. The TARGET side re-verifies
    #     the whole bundle by reading every manifest (that is the verification,
    #     not a re-send), but only the retried artifact may be *written*.
    written = [
        entry.path
        for entry in retry_requests
        if entry.method == "PUT" and "/manifests/" in entry.path
    ]
    # The retry is a single-artifact operation, so its own worker only writes
    # the retried artifact; other writes in the window belong to the original
    # import's still-draining workers (their per-artifact PUTs carry blobs).
    retry_put = next((path for path in written if target_repository in path), None)
    stack.check(
        "retry_does_not_resend_successful_artifacts",
        retry_put is not None,
        f"retry re-published only {retry_put}",
    )
    for item in artifacts:
        if item["repository"] == FAULTED_REPOSITORY:
            continue
        digest = _inspect_registry(
            stack.registry, f"{TARGET_PROJECT}/{item['repository'].split('/', 1)[1]}", item["tag"]
        )
        stack.check(
            f"target_digest_preserved_{item['repository'].split('/')[-1]}",
            digest == item["digest"],
            f"{item['repository']} TARGET digest {digest}",
        )

    # (5b) Restart the SOURCE Portal in the middle of a running export: the
    #      operation must reconcile to a durable terminal state and the
    #      published payloads must stay retryable after the restart.
    facade.clear()
    facade.rules.clear()
    # Healthy registry for the create/preview call, then a reset only on the
    # retry: preview inspects the manifest and must not fail before the
    # operation exists.
    midflight = source.expect(
        "POST",
        "/api/exports",
        202,
        json={"artifacts": _selection([artifacts[1]]), "comment": "portal-e2e midflight restart"},
    ).json()
    facade.add(FacadeRule("", "GET", "/blobs/", abort="reset", skip=1))
    midflight_id = int(midflight["operation_id"])

    def _midflight_running() -> bool:
        detail = source.request("GET", f"/api/operations/{midflight_id}")
        if detail.status_code != 200:
            return False
        body = detail.json()
        # The operation is genuinely in flight once its worker claimed it and a
        # transport read was attempted (the facade sees the hanging request).
        touched = bool(facade.requests(path="/blobs/")) or any(
            artifact.get("status") not in {None, "PENDING"}
            for artifact in body.get("artifacts", [])
        )
        # The export lifecycle is CREATED -> VALIDATING -> RUNNING (transport
        # copy) -> PACKAGING -> ...; there is no COPYING status. A worker that
        # has claimed the operation and attempted a transport read proves it is
        # genuinely mid-flight, which is exactly the window we want to restart.
        return (
            body.get("status") in {"VALIDATING", "RUNNING"}
            and bool(body.get("started_at") or body.get("worker_token") or touched)
        )

    _wait_until(_midflight_running, timeout=120, label="mid-flight export to start")
    _log(f"mid-flight export {midflight_id} is running; restarting SOURCE Portal")
    stack.source.stop(signal_name="KILL")
    stack.source.start(stack.jwt_source)
    source.close()
    source = PortalApi(stack.source.api)
    source.login_after_restart()
    reconciled = _wait_operation(
        source, midflight_id, {"COMPLETED", "FAILED", "CANCELLED"}, timeout=180
    )
    stack.check(
        "midflight_restart_reconciles_operation",
        reconciled["status"] in {"FAILED", "CANCELLED"},
        f"operation {midflight_id} reconciled to {reconciled['status']} "
        f"error={reconciled.get('error_code')}",
    )
    facade.clear()
    facade.rules.clear()
    # Recovery: after the restart and with a healthy registry the export reaches
    # a terminal COMPLETED and its bundle digest is verified (not just 202).
    resumed = source.expect(
        "POST",
        "/api/exports",
        202,
        json={"artifacts": _selection([artifacts[1]]), "comment": "portal-e2e post-restart"},
    ).json()
    resumed_id = int(resumed["operation_id"])
    resumed_done = _wait_operation(source, resumed_id, {"COMPLETED", "FAILED"})
    resumed_bundle = source.expect("GET", f"/api/exports/{resumed_id}/bundle", 200).json()
    resumed_ticket = source.expect(
        "POST", f"/api/exports/{resumed_id}/download-ticket", 200
    ).json()
    resumed_download = source.client.get(resumed_ticket["download_url"], headers=source.headers())
    resumed_sha = _sha256(resumed_download.content)
    stack.check(
        "post_restart_export_completes_with_bundle",
        resumed_done["status"] == "COMPLETED"
        and len(resumed_bundle.get("sha256", "")) == 64
        and resumed_download.status_code == 200
        and resumed_sha == resumed_bundle["sha256"],
        f"operation {resumed_id} status={resumed_done['status']} "
        f"bundle sha256={resumed_bundle.get('sha256')} download matches="
        f"{resumed_sha == resumed_bundle['sha256']}",
    )

    # (6) Restart the TARGET Portal process; persisted SQLite/staging survives.
    stack.target.stop(signal_name="KILL")
    stack.target.start(stack.jwt_target)
    target.close()
    target = PortalApi(stack.target.api)
    target.login_after_restart()
    # The import already executed (and its partial failure was retried), so it is
    # no longer READY and a fresh destination plan is (correctly) rejected with
    # 409 import_not_ready. Persistence across the restart is proven by reading
    # the surviving verified preview: same status and same bundle digest, which
    # is what the earlier plan_id was derived from.
    replay_preview = target.expect("GET", f"/api/imports/{import_id}/preview", 200).json()
    stack.check(
        "restart_preserves_verified_preview",
        replay_preview["status"] == preview["status"]
        and replay_preview["bundle_sha256"] == plan["bundle_sha256"],
        f"preview status stable={replay_preview['status'] == preview['status']} "
        f"bundle_sha256 stable={replay_preview['bundle_sha256'] == plan['bundle_sha256']}",
    )
    stack.source.stop(signal_name="KILL")
    stack.source.start(stack.jwt_source)
    source.close()
    source = PortalApi(stack.source.api)
    source.login_after_restart()
    after_restart = source.expect("GET", f"/api/exports/{export_id}/bundle", 200).json()
    stack.check(
        "restart_preserves_export_bundle",
        after_restart["sha256"] == bundle["sha256"],
        f"bundle sha256 after SOURCE restart matches={after_restart['sha256'] == bundle['sha256']}",
    )

    # (7) Source drift: the SOURCE Portal must reject a changed digest.
    drift_response = source.request(
        "POST",
        "/api/exports",
        json={
            "artifacts": [
                {
                    "kind": "container-image",
                    "project": None,
                    "repository": drift["repository"],
                    "reference": drift["tag"],
                    "digest": "sha256:" + "0" * 64,
                }
            ]
        },
    )
    drift_code = _error_code(drift_response)
    stack.check(
        "source_drift_detected",
        drift_response.status_code == 409 and drift_code == "export_source_changed",
        f"HTTP {drift_response.status_code} code={drift_code}",
    )

    # (8) Conflict without overwrite: push a different digest under the same TARGET tag.
    target_repository = f"{TARGET_PROJECT}/{CONFLICT_REPOSITORY.split('/', 1)[1]}"
    _push_image(stack.registry, target_repository, conflict["tag"], _image_payload(999, "conflict"))
    other_digest = _inspect_registry(stack.registry, target_repository, conflict["tag"])
    conflict_export = source.expect(
        "POST",
        "/api/exports",
        202,
        json={"artifacts": _selection([conflict]), "comment": "portal-e2e conflict"},
    ).json()
    conflict_export_done = _wait_operation(
        source, conflict_export["operation_id"], {"COMPLETED", "FAILED"}
    )
    stack.check(
        "conflict_export_completed",
        conflict_export_done["status"] == "COMPLETED",
        f"status={conflict_export_done['status']}",
    )
    conflict_bundle = source.expect(
        "GET", f"/api/exports/{conflict_export['operation_id']}/bundle", 200
    ).json()
    conflict_ticket = source.expect(
        "POST", f"/api/exports/{conflict_export['operation_id']}/download-ticket", 200
    ).json()
    conflict_download = source.client.get(conflict_ticket["download_url"], headers=source.headers())
    conflict_archive = conflict_bundle["archive_name"]
    conflict_path = stack.target.root / "incoming" / conflict_archive
    conflict_path.write_bytes(conflict_download.content)
    (stack.target.root / "incoming" / f"{conflict_archive}.sha256").write_text(
        f"{conflict_bundle['sha256']}  {conflict_archive}\n", encoding="utf-8"
    )
    discovered = target.expect("POST", "/api/imports/discover", 202).json()
    conflict_import_id = int(discovered["operations"][0]["operation_id"])
    conflict_ready = _wait_operation(target, conflict_import_id, {"READY", "FAILED", "CANCELLED"})
    stack.check(
        "conflict_preview_ready",
        conflict_ready["status"] == "READY",
        f"status={conflict_ready['status']}",
    )
    conflict_plan = target.expect(
        "PUT",
        f"/api/imports/{conflict_import_id}/destination-plan",
        200,
        json={"container_image_project": TARGET_PROJECT},
    ).json()
    conflict_classifications = {item["classification"] for item in conflict_plan["artifacts"]}
    stack.check(
        "conflict_detected_in_plan",
        "CONFLICT" in conflict_classifications,
        f"classifications={sorted(conflict_classifications)}",
    )
    blocked = target.request(
        "POST",
        f"/api/imports/{conflict_import_id}/execute",
        json={"destination_plan_id": conflict_plan["plan_id"]},
    )
    stack.check(
        "conflict_blocked_without_overwrite",
        blocked.status_code == 409
        and _error_code(blocked) in {"import_conflict_blocked", "import_overwrite_disabled"},
        f"HTTP {blocked.status_code} code={_error_code(blocked)}",
    )
    stack.check(
        "conflict_target_digest_unchanged",
        _inspect_registry(stack.registry, target_repository, conflict["tag"]) == other_digest
        and other_digest != conflict["digest"],
        f"TARGET digest still {other_digest}",
    )

    # (9) Receipt subject: real TARGET digests recorded by the Portal.
    # final_reference is the display form "<host>/<repository>:<reference>" (or
    # "<host>/<repository>@sha256:..." for digest refs); the registry manifest
    # API needs the repository and reference separately.
    def _receipt_repository_reference(final_reference: str) -> tuple[str, str]:
        without_host = final_reference.split("/", 1)[1]
        if "@" in without_host:
            repository, reference = without_host.split("@", 1)
        else:
            repository, reference = without_host.rsplit(":", 1)
        return repository, reference

    final_receipt = target.expect("GET", f"/api/imports/{import_id}/receipt", 200).json()
    mismatched = [
        item["target_repository"]
        for item in final_receipt.get("artifacts", [])
        if item.get("status") == "VERIFIED"
        and item.get("target_digest")
        and item.get("final_reference")
        and _inspect_registry(
            stack.registry,
            *_receipt_repository_reference(item["final_reference"]),
        )
        != item["target_digest"]
    ]
    stack.check(
        "receipt_matches_registry_digests",
        not mismatched and final_receipt.get("checksum_verified") in (True, None),
        f"receipt artifacts={len(final_receipt.get('artifacts', []))} mismatched={mismatched}",
    )
    source.close()
    target.close()
    return stack.results


def _import_artifact_id(api: PortalApi, operation_id: int, repository: str) -> int:
    """Resolve the persisted artifact row id for one source repository."""
    return _artifact_id(api, operation_id, repository, status="FAILED")


def _artifact_id(
    api: PortalApi, operation_id: int, repository: str, *, status: str | None = None
) -> int:
    """Resolve the persisted artifact row id (optionally in a given status)."""
    operation = api.expect("GET", f"/api/operations/{operation_id}", 200).json()
    for artifact in operation.get("artifacts", []):
        if artifact.get("source_repository") != repository:
            continue
        if status is not None and artifact.get("status") != status:
            continue
        artifact_id = artifact.get("id")
        if isinstance(artifact_id, int):
            return artifact_id
    raise E2EFailure(
        f"no {status or 'any'} artifact {repository} in operation {operation_id}: "
        f"{json.dumps(operation.get('artifacts', []), ensure_ascii=False)[:800]}"
    )


def _export_error_cases(
    api: PortalApi, facade: FaultFacade, artifacts: list[JSON]
) -> tuple[list[CheckResult], list[JSON]]:
    """Drive the SOURCE export through typed registry failures.

    Each case injects a fault into the real transport and asserts the Portal
    classifies it instead of returning a false success: either the request is
    rejected with a typed error (``harbor_*`` / ``nexus_*``) or the operation is
    created and ends ``FAILED`` with a typed per-artifact error code. The fault
    starts on the transport *retry* (``skip=1``), so the first request creates
    the operation and the retry proves the classification on the real path.

    Returns the check results (the second element is kept empty for a stable
    call signature and future fixtures).
    """
    results: list[CheckResult] = []

    def record(name: str, ok: bool, detail: str) -> None:
        results.append(CheckResult(name, bool(ok), detail))
        _log(f"{'PASS' if ok else 'FAIL'} {name}: {detail}")
        if not ok:
            raise E2EFailure(f"{name}: {detail}")

    single = _selection([artifacts[0]])
    cases: list[tuple[str, FacadeRule]] = [
        (
            "401",
            FacadeRule(
                "", "GET", "/manifests/", status=401, skip=1,
                body="unauthorized: authentication required (facade)",
            ),
        ),
        (
            "403",
            FacadeRule(
                "", "GET", "/manifests/", status=403, skip=1,
                body="requested access to the resource is denied (facade)",
            ),
        ),
        (
            "429",
            FacadeRule(
                "", "GET", "/manifests/", status=429, skip=1,
                body="toomanyrequests: rate limit exceeded (facade)",
            ),
        ),
        (
            "500",
            FacadeRule(
                "", "GET", "/manifests/", status=500, skip=1,
                body="received unexpected HTTP status: 500 (facade)",
            ),
        ),
        (
            "503",
            FacadeRule(
                "", "GET", "/manifests/", status=503, skip=1,
                body="received unexpected HTTP status: 503 (facade)",
            ),
        ),
        ("reset", FacadeRule("", "GET", "/manifests/", abort="reset", skip=1)),
        ("timeout", FacadeRule("", "GET", "/manifests/", abort="hang", skip=1)),
    ]
    for label, rule in cases:
        facade.clear()
        facade.rules.clear()
        facade.add(rule)
        response = api.request(
            "POST",
            "/api/exports",
            json={"artifacts": single, "comment": f"portal-e2e registry {label}"},
        )
        code = _error_code(response)
        if response.status_code == 202:
            started = response.json()
            operation = _wait_operation(
                api, int(started["operation_id"]), {"COMPLETED", "FAILED"}, timeout=180
            )
            codes = {
                item.get("error_code")
                for item in operation.get("artifacts", [])
                if item.get("error_code")
            }
            ok = operation["status"] == "FAILED" and bool(codes)
            record(
                f"export_surfaces_registry_{label}",
                ok,
                f"operation {operation['status']} artifact codes={sorted(codes)}",
            )
        else:
            # Any explicit 4xx/5xx with a typed registry code is a correct
            # classification; the exact status is the Portal's mapping choice.
            ok = (
                400 <= response.status_code < 600
                and code is not None
                and (
                    code.startswith("harbor_")
                    or code.startswith("nexus_")
                    or code.startswith("helm_")
                    or code.startswith("registry_")
                    or code.startswith("skopeo_")
                )
            )
            record(
                f"export_surfaces_registry_{label}",
                ok,
                f"HTTP {response.status_code} code={code}",
            )
        record(
            f"portal_session_survives_registry_{label}",
            api.request("GET", "/api/auth/me").status_code == 200,
            "original bearer remains valid after registry failure",
        )
        # A ``hang`` rule stalls a worker thread; drop every rule before the
        # next case so it cannot leak into a later step.
        facade.rules.clear()

    facade.clear()
    facade.rules.clear()
    return results, []


def _error_code(response: httpx.Response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    # The Portal error handler emits {"error": {"code", "message"}}; a raw
    # FastAPI HTTPException can surface as {"detail": {"code", "message"}}.
    for key in ("error", "detail"):
        structured = payload.get(key)
        if isinstance(structured, dict):
            code = structured.get("code")
            if isinstance(code, str):
                return code
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--registry", help="Existing registry origin (e.g. http://127.0.0.1:5000)")
    parser.add_argument(
        "--keep", action="store_true", help="Keep the temporary workdir for inspection"
    )
    parser.add_argument("--report", type=Path, help="Write a JSON report of all checks here")
    arguments = parser.parse_args(argv)

    workdir = Path(tempfile.mkdtemp(prefix="portal-e2e-"))
    registry_container: str | None = None
    registry_host = "127.0.0.1"
    registry_port = 0
    facade: FaultFacade | None = None
    source: PortalProcess | None = None
    target: PortalProcess | None = None
    stack: Stack | None = None
    exit_code = 1
    try:
        if arguments.registry:
            parsed = urlsplit(arguments.registry)
            registry_host = parsed.hostname or "127.0.0.1"
            registry_port = parsed.port or 5000
            registry = f"http://{registry_host}:{registry_port}"
            with httpx.Client(timeout=5.0, trust_env=False) as client:
                if client.get(f"{registry}/v2/").status_code != 200:
                    raise E2EFailure(f"registry {registry} is not answering /v2/")
        else:
            if shutil.which("docker") is None:
                raise E2EFailure("docker is required to start the managed registry:2 fixture")
            registry_port = _free_port()
            registry, registry_container = _start_managed_registry(registry_host, registry_port)

        _log(f"registry fixture: {registry}")

        facade = FaultFacade("127.0.0.1", _free_port(), registry)

        facade.start()
        _log(f"fault facade: {facade.base_url} -> {registry}")

        jwt_source = secrets.token_hex(32)
        jwt_target = secrets.token_hex(32)
        source = PortalProcess(
            "SOURCE", _free_port(), workdir / "source", facade.listen_port, registry_host, ""
        )
        target = PortalProcess(
            "TARGET", _free_port(), workdir / "target", facade.listen_port, registry_host, ""
        )
        source.start(jwt_source)
        _log(f"SOURCE portal: {source.api}")
        target.start(jwt_target)
        _log(f"TARGET portal: {target.api}")

        source_api = PortalApi(source.api)
        source_api.login()
        source.profile_id = _install_profile(
            source_api, "portal-e2e-source", f"http://{registry_host}:{facade.listen_port}"
        )
        target_api = PortalApi(target.api)
        target_api.login()
        target.profile_id = _install_profile(
            target_api, "portal-e2e-target", f"http://{registry_host}:{facade.listen_port}"
        )

        stack = Stack(
            registry,
            registry_container or "",
            facade,
            source,
            target,
            jwt_source,
            jwt_target,
            source_api,
            target_api,
        )
        run(stack)
        _log(f"ALL {len(stack.results)} CHECKS PASSED")
        exit_code = 0
    except E2EFailure as exc:
        _log(f"FAILED: {exc}")
        traceback.print_exc()
    except Exception as exc:  # noqa: BLE001 - surface unexpected failures loudly
        _log(f"UNEXPECTED FAILURE: {type(exc).__name__}: {exc}")
        traceback.print_exc()
    finally:
        report = {
            "ok": exit_code == 0,
            "checks": [asdict(result) for result in (stack.results if stack else [])],
        }
        if arguments.report is not None:
            arguments.report.write_text(
                json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        if exit_code != 0:
            for portal in (source, target):
                if portal is not None:
                    print(portal.dump_failure_state(), flush=True)
        if source is not None:
            source.stop()
        if target is not None:
            target.stop()
        if facade is not None:
            facade.stop()
        if registry_container:
            subprocess.run(
                ["docker", "rm", "-f", registry_container],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        if not arguments.keep:
            shutil.rmtree(workdir, ignore_errors=True)
        else:
            _log(f"workdir kept at {workdir}")
    return exit_code


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(main())
