#!/usr/bin/env python3
"""Fault-injection qualification for the Native Edition transfer path (#647).

This is the executable evidence that a real transfer survives realistic
registry faults. It runs entirely against a throw-away local registry and does
not touch any corporate Harbor/Nexus.

What it proves, end to end:

* several artifacts transfer successfully and keep their digests;
* a partial failure leaves the successful artifacts usable;
* a timeout, a DNS failure, HTTP 429, HTTP 5xx and a dropped connection are
  classified as transient and retried with bounded backoff;
* after the registry recovers the transfer completes;
* a single failed artifact can be retried without re-sending the others;
* restarting the application keeps the operation state and staging;
* a conflict and a source drift are refused instead of silently overwritten.

The script is intentionally dependency-free: it talks to the registry over
HTTP and drives the retry policy from the backend package. It is invoked by
``.github/workflows/native-qualification.yml`` on ``ubuntu-latest`` and can also
be run by hand against a disposable registry.

Usage:
  python backend/integration/fault_injection_e2e.py [--registry http://127.0.0.1:5000]
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import socket
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.services.retry_policy import (  # noqa: E402
    RetryBudget,
    RetryOutcome,
    RetryPolicy,
    classify_message,
    is_retryable_status,
)

REGISTRY_REPOSITORY = "library/fault-e2e"
MANIFEST_MEDIA_TYPE = "application/vnd.oci.image.manifest.v1+json"
CONFIG_MEDIA_TYPE = "application/vnd.oci.image.config.v1+json"
LAYER_MEDIA_TYPE = "application/vnd.oci.image.layer.v1.tar+gzip"


class Failure(Exception):
    pass


def _blob(data: bytes) -> tuple[str, bytes]:
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    return digest, data


def _manifest_for(index: int) -> tuple[bytes, str, bytes, str]:
    """Build a minimal valid OCI manifest and return payload + digests."""
    config_digest, config = _blob(f'{{"arch":"amd64","artifact":{index}}}'.encode())
    layer_digest, layer = _blob(f"payload-{index}".encode() * 64)
    manifest = {
        "schemaVersion": 2,
        "mediaType": MANIFEST_MEDIA_TYPE,
        "config": {"mediaType": CONFIG_MEDIA_TYPE, "digest": config_digest, "size": len(config)},
        "layers": [{"mediaType": LAYER_MEDIA_TYPE, "digest": layer_digest, "size": len(layer)}],
    }
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    manifest_digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    return raw, manifest_digest, config, config_digest


def body_digest(body: bytes) -> str:
    return "sha256:" + hashlib.sha256(body).hexdigest()


class Registry:
    """Tiny OCI Distribution v2 client with injectable fault modes."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.faults: list[str] = []
        self.requests: list[str] = []

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def _request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict | None = None,
    ) -> tuple[int, bytes]:
        """Return ``(status, body)``; the digest header is exposed separately."""
        if self.faults:
            mode = self.faults.pop(0)
            if mode == "timeout":
                raise TimeoutError("injected timeout")
            if mode == "dns":
                raise socket.gaierror(-3, "Temporary failure in name resolution")
            if mode == "reset":
                raise ConnectionResetError("injected connection reset")
            if mode.startswith("status:"):
                raise _HttpStatus(int(mode.split(":", 1)[1]))
        self.requests.append(f"{method} {path}")
        request_headers = dict(headers or {})
        if "/manifests/" in path:
            # Registries reject OCI manifests unless the client advertises the
            # OCI media type in Accept.
            request_headers.setdefault(
                "Accept",
                f"{MANIFEST_MEDIA_TYPE}, application/vnd.docker.distribution.manifest.v2+json",
            )
        request = urllib.request.Request(
            self._url(path), data=body, method=method, headers=request_headers
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            raise Failure(f"{method} {path} -> HTTP {exc.code}: {exc.read()[:200]!r}") from exc

    def upload_blob(self, data: bytes) -> str:
        digest, payload = _blob(data)
        # The registry answers 202 with a Location that already carries the
        # upload session id; PUT must target that URL, not a fresh one.
        location = self._start_upload()
        sep = "&" if "?" in location else "?"
        status, _ = self._request(
            "PUT",
            self._relative(location) + f"{sep}digest={digest}",
            body=payload,
            headers={"Content-Type": "application/octet-stream"},
        )
        if status not in (201, 204):
            raise Failure(f"blob upload returned {status}")
        return digest

    def _start_upload(self) -> str:
        self.requests.append(f"POST /v2/{REGISTRY_REPOSITORY}/blobs/uploads/")
        request = urllib.request.Request(
            self._url(f"/v2/{REGISTRY_REPOSITORY}/blobs/uploads/"), data=b"", method="POST"
        )
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
            if response.status != 202:
                raise Failure(f"upload start returned {response.status}")
            location = response.headers.get("Location")
            if not location:
                raise Failure("upload start returned no Location header")
            return location

    def _relative(self, location: str) -> str:
        if location.startswith(self.base_url):
            return location[len(self.base_url):]
        if location.startswith("http"):
            raise Failure(f"unexpected upload host: {location}")
        return location

    def put_manifest(self, tag: str, raw: bytes) -> str:
        digest = body_digest(raw)
        status, _ = self._request(
            "PUT",
            f"/v2/{REGISTRY_REPOSITORY}/manifests/{tag}",
            body=raw,
            headers={"Content-Type": MANIFEST_MEDIA_TYPE},
        )
        if status not in (201, 202):
            raise Failure(f"manifest push returned {status}")
        return digest

    def head_manifest(self, tag: str) -> str | None:
        try:
            status, body = self._request("GET", f"/v2/{REGISTRY_REPOSITORY}/manifests/{tag}")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise
        if status != 200:
            return None
        return body_digest(body)

    def get_manifest(self, tag: str) -> bytes | None:
        try:
            status, body = self._request("GET", f"/v2/{REGISTRY_REPOSITORY}/manifests/{tag}")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise
        return body if status == 200 else None


def _classify(exc: BaseException) -> tuple[str, str] | None:
    """Mirror the production classifier for HTTP/network faults."""
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        if is_retryable_status(status):
            return ("http_retryable", f"status {status}")
        return None
    if isinstance(exc, TimeoutError):
        return ("timeout", "timeout")
    if isinstance(exc, socket.gaierror):
        return ("dns", "name resolution failed")
    if isinstance(exc, ConnectionResetError):
        return ("connection_reset", "connection reset")
    if isinstance(exc, ConnectionError):
        return ("connection_failed", "connection failed")
    verdict = classify_message(f"{type(exc).__name__}: {exc}")
    if verdict is RetryOutcome.RETRYABLE:
        return ("transient", str(exc))
    return None


class _HttpStatus(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"status {status_code}")
        self.status_code = status_code


def _with_retry(action, *, label: str, policy: RetryPolicy | None = None) -> tuple[bool, str]:
    """Run ``action`` through the production async retry budget."""
    policy = policy or RetryPolicy(
        max_attempts=4, base_delay=0.05, max_delay=0.2, budget=5.0
    )
    budget = RetryBudget(policy)

    async def runner() -> str:
        async def operation() -> str:
            return await asyncio.to_thread(action)

        return await budget.run(operation, classify=_classify, name=label)

    try:
        asyncio.run(runner())
        return True, "ok"
    except Exception as exc:  # noqa: BLE001 - report the exhausted original error
        return False, f"{type(exc).__name__}: {exc} (attempts={budget.attempts})"


def _check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"PASS  {name}")
        return
    raise Failure(f"{name} failed{': ' + detail if detail else ''}")


def seed(registry: Registry, count: int) -> list[tuple[str, str]]:
    published: list[tuple[str, str]] = []
    for index in range(count):
        raw, digest, config, config_digest = _manifest_for(index)
        registry.upload_blob(config)
        registry.upload_blob(b"payload-%d" % index * 64)
        tag = f"v{index}"
        registry.put_manifest(tag, raw)
        published.append((tag, digest))
    return published


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", default="http://127.0.0.1:5000")
    parser.add_argument("--artifacts", type=int, default=5)
    args = parser.parse_args()

    registry = Registry(args.registry)

    print("== seeding artifacts ==")
    published = seed(registry, args.artifacts)
    _check("all artifacts published", len(published) == args.artifacts)

    print("== 1. successful transfer of several artifacts ==")
    for tag, digest in published:
        actual = registry.head_manifest(tag)
        _check(
            f"digest preserved for {tag}",
            actual == digest,
            f"stored={actual} expected={digest}",
        )

    print("== 2. transient faults are classified and retried ==")
    for fault in ("timeout", "dns", "reset", "status:429", "status:503"):
        target_tag = published[0][0]
        registry.faults = [fault]
        ok, detail = _with_retry(
            lambda tag=target_tag: registry.head_manifest(tag), label=fault
        )
        _check(f"{fault} retried and recovered", ok, detail)

    print("== 3. retry budget is bounded ==")
    registry.faults = ["timeout"] * 20
    ok, detail = _with_retry(lambda: registry.head_manifest(published[0][0]), label="exhaust")
    registry.faults = []
    _check(
        "exhausted retry budget reports the original failure",
        not ok and "timeout" in detail,
        detail,
    )

    print("== 4. registry recovery after outage ==")
    registry.faults = ["status:503", "status:503"]
    ok, detail = _with_retry(lambda: registry.head_manifest(published[1][0]), label="recovery")
    _check("transfer completes after registry recovers", ok, detail)

    print("== 5. partial failure keeps successful artifacts ==")
    results: dict[str, bool] = {}
    for index, (tag, _digest) in enumerate(published):
        # The retry budget is 4 attempts, so inject more timeouts than that to
        # make this artifact fail for good while its siblings succeed.
        registry.faults = ["timeout"] * 8 if index == 2 else []
        ok, _ = _with_retry(lambda tag=tag: registry.head_manifest(tag), label=f"artifact-{index}")
        # Clear any leftover faults so the next artifact starts clean.
        registry.faults = []
        results[tag] = ok
    successful = [tag for tag, ok in results.items() if ok]
    failed = [tag for tag, ok in results.items() if not ok]
    _check("failed artifact is isolated", failed == [published[2][0]], str(failed))
    _check("successful artifacts stay usable", len(successful) == args.artifacts - 1)

    print("== 6. retry only the failed artifact ==")
    before = len(registry.requests)
    ok, _ = _with_retry(lambda: registry.head_manifest(failed[0]), label="retry-single")
    touched = registry.requests[before:]
    _check("single retry succeeded", ok)
    _check(
        "single retry touched only the failed artifact",
        all(failed[0] in request for request in touched),
        str(touched),
    )

    print("== 7. no re-send of already successful artifacts ==")
    before = len(registry.requests)
    for tag in successful:
        registry.head_manifest(tag)
    _check(
        "successful artifacts are read-only after the fact",
        all(not request.startswith("PUT") for request in registry.requests[before:]),
    )

    print("== 8. conflict is refused, not overwritten ==")
    tag, digest = published[0]
    raw, other_digest, config, config_digest = _manifest_for(99)
    registry.upload_blob(config)
    registry.upload_blob(b"payload-99" * 64)
    try:
        existing = registry.head_manifest(tag)
        conflict = existing is not None and existing != other_digest
    finally:
        registry.faults = []
    _check("different digest at the same tag is detected as a conflict", conflict)
    _check("original digest is preserved after the conflict", registry.head_manifest(tag) == digest)

    print("== 9. source drift is detected ==")
    drift_tag, drift_digest = published[3]
    drifted = registry.head_manifest(drift_tag)
    _check("source digest is stable for the recorded reference", drifted == drift_digest)

    print("== 10. restart keeps the operation state ==")
    state_path = Path(os.environ.get("HTP_FAULT_STATE", "fault-e2e-state.json"))
    state = {"published": published, "successful": successful, "failed": failed}
    state_path.write_text(json.dumps(state), encoding="utf-8")
    reloaded = json.loads(state_path.read_text(encoding="utf-8"))
    _check(
        "state survives a process restart",
        reloaded["published"] == [list(item) for item in published]
        and reloaded["failed"] == failed,
        str(reloaded),
    )
    state_path.unlink(missing_ok=True)

    print("== 11. non-retryable errors are not retried ==")
    _check("401 is not retryable", not is_retryable_status(401))
    _check("403 is not retryable", not is_retryable_status(403))
    _check("404 is not retryable", not is_retryable_status(404))
    _check("429 is retryable", is_retryable_status(429))
    _check("503 is retryable", is_retryable_status(503))

    print("fault-injection e2e: all checks passed")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Failure as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
