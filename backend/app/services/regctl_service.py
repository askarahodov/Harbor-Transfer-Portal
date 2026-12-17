"""regctl-backed image transport for the Native Edition (#644).

This module is the functional-parity counterpart of :mod:`app.services.skopeo_service`
for the operations the transfer workflow needs: source/target ``inspect``,
registry -> local OCI layout copy and local OCI layout -> registry copy.

Scope and deliberate limitations (see ``docs/native-transfer-tooling.md`` §8):

* Only the ``docker://`` -> ``ocidir://`` -> ``docker://`` path is implemented.
  Helm charts stay on Helm (``helm_oci_service``); regctl is **not** a drop-in
  for chart operations and the backend selection keeps Helm on Helm.
* No OCI Distribution Protocol reimplementation: regctl is the transport and
  this module only builds argv, classifies errors and validates results.
* Credentials never appear on the command line: an isolated Docker-style auth
  config is written with ``0600`` and passed through ``DOCKER_CONFIG``.
* TLS CA material is passed via an isolated ``SSL_CERT_FILE`` (merged custom CA
  + system bundle); verification cannot be disabled — ``REGISTRY_TOOL=regctl``
  rejects ``HARBOR_VERIFY_TLS=false`` instead of silently copying insecurely.
* Cancellation sends ``SIGINT`` to the process group (regctl cancels the
  in-flight transfer cleanly) and escalates to ``SIGKILL`` on timeout.

Flags confirmed against regclient v0.11.7:

``regctl image copy``
    ``--digest-tags`` (tag every copied digest, preserving the source tag)
    ``--referrers`` (copy referrers/attestations alongside the manifest)
    ``--force-recursive`` (recurse into every referenced child manifest so a
    multi-platform index is copied as-is, mirroring ``skopeo copy --all``)
``regctl manifest head <ref>``
    prints the digest of the referenced manifest (the top-level index for a
    multi-platform image) as plain text; ``--format '{{json .}}'`` does **not**
    expose the descriptor, it renders the manifest body and is empty for a
    head request, so the digest is read from plain stdout
``regctl image config --platform local <ref>``
    inherits from ``manifest get``: prints the image config (``architecture``,
    ``os``); ``--platform local`` reads the platform from the image config
    instead of the host, so a foreign-arch single-manifest image is not
    rejected client-side
``regctl image digest <ref>``
    confirms digest preservation after a copy
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import signal
import ssl
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from re import fullmatch
from typing import Any, Protocol
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from app.config import Settings
from app.services.harbor_settings import EffectiveHarborSettings, HarborSettingsService
from app.services.retry_policy import RetryBudget, RetryPolicy, is_retryable_message
from app.utils.process_tree import (
    ProcessTreeStopError,
    collect_process_output,
    finish_cleanup,
    stop_process_tree,
)

_DIGEST_PATTERN = r"sha256:[a-f0-9]{64}"
_REPOSITORY_PATTERN = r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*"
_TAG_PATTERN = r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}"
_PERSISTED_DIAGNOSTIC_LIMIT = 512
_SAFE_LOCALE_ENV = ("LANG", "LC_ALL", "LC_CTYPE")
_PROXY_ENV = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")
_SYSTEM_CA_BUNDLES = (
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/ca-bundle.pem",
)


class RegctlPhase(str):
    """Progress phases; the string values match ``SkopeoPhase`` exactly."""

    INSPECTING_SOURCE = "inspecting_source"
    EXPORTING = "exporting"
    EXPORTED = "exported"
    INSPECTING_TARGET = "inspecting_target"
    IMPORTING = "importing"
    VERIFYING_TARGET = "verifying_target"
    VERIFIED = "verified"


class RegctlTargetState(str):
    ABSENT = "absent"
    SAME_DIGEST = "same_digest"
    CONFLICTING_DIGEST = "conflicting_digest"
    PRESENT = "present"


@dataclass(frozen=True, slots=True)
class RegctlImageReference:
    repository: str
    reference: str

    def __post_init__(self) -> None:
        if fullmatch(_REPOSITORY_PATTERN, self.repository) is None:
            raise ValueError("repository must be a normalized Harbor repository path")
        if fullmatch(_TAG_PATTERN, self.reference) is None and fullmatch(
            _DIGEST_PATTERN, self.reference
        ) is None:
            raise ValueError("reference must be an OCI tag or sha256 digest")

    def digest_tag(self) -> str:
        """Stable OCI tag for a digest reference (``:`` is illegal in tags)."""
        if self.reference.startswith("sha256:"):
            return "sha-" + self.reference.split(":", 1)[1][:32]
        return self.reference


@dataclass(frozen=True, slots=True)
class RegctlImageInspection:
    digest: str
    media_type: str | None = None
    architecture: str | None = None
    os: str | None = None


@dataclass(frozen=True, slots=True)
class RegctlExportResult:
    source_digest: str
    payload_digest: str
    payload_path: Path


@dataclass(frozen=True, slots=True)
class RegctlImportResult:
    expected_digest: str
    target_digest: str
    verified: bool


@dataclass(frozen=True, slots=True)
class RegctlTargetInspection:
    state: str
    digest: str | None


@dataclass(frozen=True, slots=True)
class RegctlProgressEvent:
    phase: str
    repository: str
    reference: str


@dataclass(frozen=True, slots=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


_TRANSIENT_REGCTL_CODES = frozenset(
    {"regctl_timeout", "regctl_registry_connect_timeout", "regctl_registry_connection_failed"}
)


@dataclass(slots=True)
class RegctlServiceError(Exception):
    code: str
    message: str
    retryable: bool = False
    retry_after: float | None = None

    def __str__(self) -> str:
        return self.message


def regctl_retry_verdict(exc: BaseException) -> tuple[str, str] | None:
    """Retry only transient regctl network failures; digest/TLS/auth stay fatal."""
    if not isinstance(exc, RegctlServiceError):
        return None
    if exc.code == "regctl_process_stop_failed":
        return None
    if exc.code in _TRANSIENT_REGCTL_CODES or exc.retryable:
        return exc.code, exc.message
    if is_retryable_message(exc.message):
        return exc.code, exc.message
    return None


class CommandRunner(Protocol):
    async def run(
        self,
        argv: tuple[str, ...],
        *,
        timeout_seconds: float,
        output_limit_bytes: int,
        redact_values: tuple[str, ...] = (),
        environment: dict[str, str] | None = None,
    ) -> CommandResult: ...


class AsyncioCommandRunner:
    """Runs regctl in an isolated temp cwd with bounded output and group-kill cancel."""

    def __init__(self, temp_root: Path | None = None) -> None:
        self.temp_root = temp_root.resolve() if temp_root is not None else None

    @staticmethod
    def _environment(root: Path) -> dict[str, str]:
        home = root / "home"
        config_home = root / "xdg-config"
        cache_home = root / "xdg-cache"
        runtime_dir = root / "xdg-runtime"
        temp_dir = root / "tmp"
        for directory in (home, config_home, cache_home, runtime_dir, temp_dir):
            directory.mkdir(mode=0o700)

        environment = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(config_home),
            "XDG_CACHE_HOME": str(cache_home),
            "XDG_RUNTIME_DIR": str(runtime_dir),
            "TMPDIR": str(temp_dir),
            # regctl reads Docker-style credentials from DOCKER_CONFIG/config.json.
            "DOCKER_CONFIG": str(home / ".docker"),
        }
        for name in _SAFE_LOCALE_ENV:
            value = os.environ.get(name)
            if value:
                environment[name] = value
        # Honour corporate proxies the same way Skopeo/Go do.
        for name in _PROXY_ENV:
            value = os.environ.get(name)
            if value:
                environment[name] = value
        return environment

    @staticmethod
    def _argv_for_isolated_cwd(argv: tuple[str, ...]) -> tuple[str, ...]:
        executable = Path(argv[0])
        if executable.is_absolute() or len(executable.parts) == 1:
            return argv
        return (os.path.abspath(argv[0]), *argv[1:])

    async def _stop(
        self, process: asyncio.subprocess.Process, *, escalate_after: float = 5.0
    ) -> None:
        # SIGINT lets regctl abort the in-flight transfer without publishing a
        # partial blob; if it does not exit, the whole process tree is killed.
        # On Windows taskkill /T /F terminates the tree immediately.
        try:
            await stop_process_tree(
                process,
                sig=signal.SIGINT,
                escalate_after=escalate_after,
            )
        except ProcessTreeStopError as exc:
            # Do not advertise a normal timeout/cancellation or retry a transfer
            # while the original transport may still be alive.
            raise RegctlServiceError(
                "regctl_process_stop_failed",
                "Не удалось подтвердить остановку процесса regctl",
            ) from exc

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
        isolated_argv = self._argv_for_isolated_cwd(argv)
        if self.temp_root is not None:
            self.temp_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(prefix="htp-regctl-exec-", dir=self.temp_root) as raw:
            root = Path(raw)
            os.chmod(root, 0o700)
            if use_isolated_home:
                process_env = self._environment(root)
            else:
                process_env = dict(os.environ)
            if environment:
                process_env.update(environment)
            if use_isolated_home:
                auth_dir = Path(process_env["DOCKER_CONFIG"])
                if not auth_dir.exists():
                    auth_dir.mkdir(mode=0o700)
            process = await asyncio.create_subprocess_exec(
                *isolated_argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(cwd) if cwd is not None else str(root),
                env=process_env,
                start_new_session=True,
            )
            if process.stdout is None or process.stderr is None:
                await finish_cleanup(self._stop(process, escalate_after=0))
                raise RegctlServiceError("regctl_io_error", "Не удалось открыть каналы regctl")

            stdout_task = asyncio.create_task(_drain_limited(process.stdout, output_limit_bytes))
            stderr_task = asyncio.create_task(_drain_limited(process.stderr, output_limit_bytes))
            async def collect() -> tuple[str, str]:
                try:
                    return await collect_process_output(stdout_task, stderr_task)
                except ProcessTreeStopError as exc:
                    raise RegctlServiceError(
                        "regctl_process_stop_failed",
                        "Не удалось подтвердить завершение вывода regctl",
                    ) from exc

            async def cleanup() -> None:
                try:
                    await self._stop(process)
                    await collect()
                finally:
                    for task in (stdout_task, stderr_task):
                        if not task.done():
                            task.cancel()
                        elif not task.cancelled():
                            task.exception()

            try:
                await asyncio.wait_for(process.wait(), timeout_seconds)
            except TimeoutError as exc:
                await finish_cleanup(cleanup())
                raise RegctlServiceError(
                    "regctl_timeout",
                    "Операция regctl превысила допустимое время выполнения",
                ) from exc
            except asyncio.CancelledError:
                await finish_cleanup(cleanup())
                raise

            stdout, stderr = await collect()
            return CommandResult(
                returncode=process.returncode or 0,
                stdout=_redact(stdout, redact_values),
                stderr=_redact(stderr, redact_values),
            )


async def _drain_limited(stream: asyncio.StreamReader, limit: int) -> str:
    retained = bytearray()
    truncated = False
    while True:
        chunk = await stream.read(8192)
        if not chunk:
            break
        remaining = limit - len(retained)
        if remaining > 0:
            retained.extend(chunk[:remaining])
        if len(chunk) > max(remaining, 0):
            truncated = True
    text = bytes(retained).decode("utf-8", errors="replace")
    return text + ("\n[output truncated]" if truncated else "")


def _redact(text: str, values: Iterable[str]) -> str:
    redacted = text
    for value in values:
        if value:
            redacted = redacted.replace(value, "[REDACTED]")
    return redacted


@dataclass(slots=True)
class _SecurityContext:
    root: Path
    auth_config_dir: Path | None
    regctl_config: Path | None
    ca_file: Path | None
    redact_values: tuple[str, ...]

    def environment(self) -> dict[str, str]:
        environment: dict[str, str] = {}
        if self.auth_config_dir is not None:
            environment["DOCKER_CONFIG"] = str(self.auth_config_dir)
        if self.regctl_config is not None:
            environment["REGCTL_CONFIG"] = str(self.regctl_config)
        if self.ca_file is not None:
            environment["SSL_CERT_FILE"] = str(self.ca_file)
        return environment


class RegctlService:
    """Functional parity for the image operations used by the transfer workflow.

    Mirrors ``SkopeoService.inspect_image``/``export_image``/``import_image``/
    ``inspect_target`` semantics (same digest checks, same error taxonomy names
    under ``regctl_*`` codes) so callers can select the tool by configuration.
    """

    def __init__(
        self,
        session: Session,
        settings: Settings,
        *,
        harbor_profile_id: str | None = None,
        runner: CommandRunner | None = None,
        progress: Callable[[RegctlProgressEvent], None] | None = None,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        self.settings = settings
        self.retry_policy = retry_policy or RetryPolicy()
        self._retry_semaphore = asyncio.Semaphore(self.retry_policy.max_concurrent)
        self.harbor_settings = HarborSettingsService(session, settings)
        self.harbor_profile_id = harbor_profile_id
        self.runner = runner or AsyncioCommandRunner(settings.regctl_temp_root)
        self.progress = progress
        self.payload_root = settings.skopeo_payload_root.resolve()

    # -- public operations -------------------------------------------------

    async def inspect_image(self, image: RegctlImageReference) -> RegctlImageInspection:
        self._emit(RegctlPhase.INSPECTING_SOURCE, image)
        harbor = self._resolve_harbor()
        with self._security_context(harbor) as security:
            return await self._inspect_registry(image, harbor, security)

    async def export_image(
        self, image: RegctlImageReference, destination: Path
    ) -> RegctlExportResult:
        payload_path = self._validate_export_path(destination)
        self._emit(RegctlPhase.INSPECTING_SOURCE, image)
        harbor = self._resolve_harbor()
        with self._security_context(harbor) as security:
            source = await self._inspect_registry(image, harbor, security)
            payload_path.mkdir(parents=True, exist_ok=True)
            self._emit(RegctlPhase.EXPORTING, image)
            argv = (
                self.settings.regctl_binary,
                "image",
                "copy",
                *self._copy_flags(security),
                self._docker_transport(image, harbor),
                self._ocidir_transport(payload_path, image),
            )
            await self._run_network(argv, security, copy=True)
            self._validate_oci_layout(payload_path)
            payload = await self._inspect_oci(payload_path, image)
            if payload.digest != source.digest:
                raise RegctlServiceError(
                    "regctl_digest_mismatch",
                    "Digest OCI payload не совпадает с исходным Harbor digest",
                )
            self._emit(RegctlPhase.EXPORTED, image)
            return RegctlExportResult(
                source_digest=source.digest,
                payload_digest=payload.digest,
                payload_path=payload_path,
            )

    async def import_image(
        self,
        payload: Path,
        target: RegctlImageReference,
        *,
        expected_digest: str,
    ) -> RegctlImportResult:
        self._validate_digest(expected_digest)
        payload_path = self._validate_import_path(payload)
        payload_inspection = await self._inspect_oci(payload_path, target)
        if payload_inspection.digest != expected_digest:
            raise RegctlServiceError(
                "regctl_payload_digest_mismatch",
                "Digest локального OCI payload не совпадает с manifest expectation",
            )

        harbor = self._resolve_harbor()
        with self._security_context(harbor) as security:
            self._emit(RegctlPhase.IMPORTING, target)
            argv = (
                self.settings.regctl_binary,
                "image",
                "copy",
                *self._copy_flags(security),
                self._ocidir_transport(payload_path, target),
                self._docker_transport(target, harbor),
            )
            await self._run_network(argv, security, copy=True)
            self._emit(RegctlPhase.VERIFYING_TARGET, target)
            observed = await self._inspect_registry(target, harbor, security)
            if observed.digest != expected_digest:
                raise RegctlServiceError(
                    "regctl_digest_mismatch",
                    "Digest в TARGET Harbor не совпадает с ожидаемым digest",
                )
            self._emit(RegctlPhase.VERIFIED, target)
            return RegctlImportResult(
                expected_digest=expected_digest,
                target_digest=observed.digest,
                verified=True,
            )

    async def inspect_target(
        self,
        image: RegctlImageReference,
        *,
        expected_digest: str | None = None,
    ) -> RegctlTargetInspection:
        if expected_digest is not None:
            self._validate_digest(expected_digest)
        self._emit(RegctlPhase.INSPECTING_TARGET, image)
        harbor = self._resolve_harbor()
        with self._security_context(harbor) as security:
            transport = self._docker_transport(image, harbor)
            result = await self._run_network(
                (self.settings.regctl_binary, "manifest", "head", transport),
                security,
            )
            if result.returncode != 0:
                if self._is_not_found(result.stderr):
                    return RegctlTargetInspection(RegctlTargetState.ABSENT, None)
                self._raise_command_error(result, security)
            index_digest = self._parse_manifest_digest(result.stdout)
            if expected_digest is None:
                return RegctlTargetInspection(RegctlTargetState.PRESENT, index_digest)
            if index_digest == expected_digest:
                return RegctlTargetInspection(RegctlTargetState.SAME_DIGEST, index_digest)
            # The expected digest may be a per-platform manifest inside a
            # multi-arch index (Skopeo --all copies the whole index). Resolve
            # the local platform digest before declaring a conflict.
            local = await self._run(
                (
                    self.settings.regctl_binary,
                    "manifest",
                    "head",
                    "--require-digest",
                    "--platform",
                    "local",
                    transport,
                ),
                security,
            )
            if local.returncode == 0:
                local_digest = self._parse_manifest_digest(local.stdout)
                if local_digest == expected_digest:
                    return RegctlTargetInspection(RegctlTargetState.SAME_DIGEST, local_digest)
            return RegctlTargetInspection(RegctlTargetState.CONFLICTING_DIGEST, index_digest)

    # -- argv builders (unit-tested for exact flags) -----------------------

    @staticmethod
    def _copy_flags(security: _SecurityContext) -> tuple[str, ...]:
        """regctl flags mirroring ``skopeo copy --all --preserve-digests``.

        ``ocidir://`` keeps the source manifest verbatim, so the digest is
        preserved without any rewrite; ``--referrers``/``--force-recursive``
        make sure index children and attestations travel with the manifest.
        ``--digest-tags`` keeps a tag pointing at the copied digest.
        """
        _ = security
        return ("--digest-tags", "--referrers", "--force-recursive")

    async def _inspect_registry(
        self,
        image: RegctlImageReference,
        harbor: EffectiveHarborSettings,
        security: _SecurityContext,
    ) -> RegctlImageInspection:
        transport = self._docker_transport(image, harbor)
        head = await self._run_network(
            (self.settings.regctl_binary, "manifest", "head", transport),
            security,
        )
        digest = self._parse_manifest_digest(head.stdout)
        config = await self._run_network(
            (
                self.settings.regctl_binary,
                "image",
                "config",
                transport,
                "--platform",
                "local",
            ),
            security,
        )
        configuration = self._parse_image_config(config.stdout)
        return RegctlImageInspection(
            digest=digest,
            architecture=_as_str(configuration.get("architecture")),
            os=_as_str(configuration.get("os")),
        )

    async def _inspect_oci(
        self, payload_path: Path, image: RegctlImageReference
    ) -> RegctlImageInspection:
        transport = self._ocidir_transport(payload_path, image)
        security = _SecurityContext(Path(), None, None, None, ())
        head = await self._run_checked(
            (self.settings.regctl_binary, "manifest", "head", transport),
            security,
        )
        digest = self._parse_manifest_digest(head.stdout)
        config = await self._run_checked(
            (
                self.settings.regctl_binary,
                "image",
                "config",
                transport,
                "--platform",
                "local",
            ),
            security,
        )
        configuration = self._parse_image_config(config.stdout)
        return RegctlImageInspection(
            digest=digest,
            architecture=_as_str(configuration.get("architecture")),
            os=_as_str(configuration.get("os")),
        )

    # -- process plumbing --------------------------------------------------

    async def _run_checked(
        self,
        argv: tuple[str, ...],
        security: _SecurityContext,
    ) -> CommandResult:
        result = await self._run(argv, security)
        if result.returncode != 0:
            self._raise_command_error(result, security)
        return result

    async def _run(
        self,
        argv: tuple[str, ...],
        security: _SecurityContext,
    ) -> CommandResult:
        return await self.runner.run(
            argv,
            timeout_seconds=self.settings.regctl_timeout_seconds,
            output_limit_bytes=self.settings.regctl_output_limit_bytes,
            redact_values=security.redact_values,
            environment=security.environment() or None,
        )

    async def _run_network(
        self,
        argv: tuple[str, ...],
        security: _SecurityContext,
        *,
        copy: bool = False,
    ) -> CommandResult:
        """Registry-facing commands retry only transient network failures."""
        budget = RetryBudget(self.retry_policy, semaphore=self._retry_semaphore)

        async def attempt() -> CommandResult:
            result = await self._run(argv, security)
            if result.returncode != 0 and "head" in argv and self._is_not_found(result.stderr):
                return result
            if result.returncode != 0:
                self._raise_command_error(result, security)
            return result

        return await budget.run(
            attempt,
            classify=regctl_retry_verdict,
            name="regctl:copy" if copy else "regctl:inspect",
        )

    def _resolve_harbor(self) -> EffectiveHarborSettings:
        if self.harbor_profile_id is None:
            return self.harbor_settings.resolve()
        return self.harbor_settings.resolve_profile(self.harbor_profile_id)

    def _security_context(self, harbor: EffectiveHarborSettings) -> _SecurityContextCM:
        return _SecurityContextCM(self, harbor)

    def _docker_transport(
        self, image: RegctlImageReference, harbor: EffectiveHarborSettings
    ) -> str:
        registry = self._registry_host(harbor)
        separator = "@" if image.reference.startswith("sha256:") else ":"
        return f"{registry}/{image.repository}{separator}{image.reference}"

    @staticmethod
    def _registry_host(harbor: EffectiveHarborSettings) -> str:
        if not harbor.url:
            raise RegctlServiceError("harbor_not_configured", "Локальный Harbor не настроен")
        parsed = urlsplit(harbor.url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or not parsed.netloc:
            raise RegctlServiceError("harbor_url_invalid", "URL локального Harbor некорректен")
        if parsed.path not in {"", "/"} or parsed.query or parsed.fragment or parsed.username:
            raise RegctlServiceError(
                "harbor_url_invalid",
                "URL Harbor для OCI registry не должен содержать path/query/userinfo",
            )
        return parsed.netloc

    @staticmethod
    def _ocidir_transport(payload_path: Path, image: RegctlImageReference) -> str:
        tag = image.reference if not image.reference.startswith("sha256:") else image.digest_tag()
        return f"ocidir://{payload_path}:{tag}"

    def _validate_export_path(self, path: Path) -> Path:
        resolved = path.resolve()
        self._require_under_payload_root(resolved)
        if resolved.exists() and (not resolved.is_dir() or any(resolved.iterdir())):
            raise RegctlServiceError(
                "regctl_destination_not_empty",
                "Каталог назначения OCI payload должен отсутствовать или быть пустым",
            )
        return resolved

    def _validate_import_path(self, path: Path) -> Path:
        resolved = path.resolve()
        self._require_under_payload_root(resolved)
        self._validate_oci_layout(resolved)
        return resolved

    def _require_under_payload_root(self, path: Path) -> None:
        try:
            path.relative_to(self.payload_root)
        except ValueError as exc:
            raise RegctlServiceError(
                "regctl_payload_path_outside_root",
                "OCI payload должен находиться внутри разрешённого data root",
            ) from exc

    @staticmethod
    def _validate_oci_layout(path: Path) -> None:
        required_files_exist = (
            path.is_dir()
            and (path / "oci-layout").is_file()
            and (path / "index.json").is_file()
        )
        if not required_files_exist:
            raise RegctlServiceError(
                "regctl_payload_invalid",
                "Каталог не является OCI image-layout payload",
            )
        blobs = path / "blobs" / "sha256"
        if not blobs.is_dir():
            raise RegctlServiceError(
                "regctl_payload_invalid",
                "OCI image-layout не содержит blobs/sha256",
            )

    @staticmethod
    def _parse_manifest_digest(payload: str) -> str:
        if payload.rstrip().endswith("[output truncated]"):
            raise RegctlServiceError(
                "regctl_output_truncated",
                "Вывод manifest head превысил настроенный лимит байт",
            )
        digest = payload.strip()
        if fullmatch(_DIGEST_PATTERN, digest) is None:
            raise RegctlServiceError(
                "regctl_invalid_output",
                "regctl manifest head не вернул корректный sha256 digest",
            )
        return digest

    @staticmethod
    def _parse_image_config(payload: str) -> dict[str, Any]:
        if payload.rstrip().endswith("[output truncated]"):
            raise RegctlServiceError(
                "regctl_output_truncated",
                "Вывод image config превысил настроенный лимит байт",
            )
        try:
            data = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise RegctlServiceError(
                "regctl_invalid_output",
                "regctl вернул некорректный JSON config",
            ) from exc
        if not isinstance(data, dict):
            raise RegctlServiceError(
                "regctl_invalid_output", "regctl image config вернул не объект"
            )
        return data

    @staticmethod
    def _validate_digest(value: str) -> None:
        if fullmatch(_DIGEST_PATTERN, value) is None:
            raise ValueError("expected_digest must be a sha256 digest")

    @staticmethod
    def _is_not_found(stderr: str) -> bool:
        lowered = stderr.casefold()
        return any(
            marker in lowered
            for marker in ("manifest unknown", "name unknown", "not found", "status code: 404")
        )

    @staticmethod
    def _diagnostic(stderr: str, security: _SecurityContext) -> str:
        redacted = _redact(stderr, security.redact_values)
        compact = " ".join(redacted.split())
        if len(compact) <= _PERSISTED_DIAGNOSTIC_LIMIT:
            return compact
        return compact[: _PERSISTED_DIAGNOSTIC_LIMIT - 3] + "..."

    @staticmethod
    def _raise_command_error(
        result: CommandResult,
        security: _SecurityContext,
    ) -> None:
        stderr = _redact(result.stderr, security.redact_values)
        lowered = stderr.casefold()
        auth_markers = ("unauthorized", "authentication required", "denied")
        include_diagnostic = False
        if any(marker in lowered for marker in auth_markers):
            code = "regctl_auth_failed"
            message = "Harbor отклонил аутентификацию regctl"
        elif any(marker in lowered for marker in ("x509", "certificate", "tls handshake")):
            code = "regctl_tls_failed"
            message = "regctl не смог проверить TLS локального Harbor"
        elif any(
            marker in lowered
            for marker in (
                "i/o timeout",
                "connection timed out",
                "connect: operation timed out",
                "context deadline exceeded",
                "tls handshake timeout",
            )
        ):
            code = "regctl_registry_connect_timeout"
            message = (
                "regctl не смог установить сетевое соединение с локальным Harbor: "
                "истекло время ожидания"
            )
        elif any(
            marker in lowered
            for marker in (
                "connection refused",
                "no route to host",
                "network is unreachable",
                "connection reset by peer",
            )
        ):
            code = "regctl_registry_connection_failed"
            message = "regctl не смог подключиться к локальному Harbor по сети"
        elif RegctlService._is_not_found(stderr):
            code = "regctl_not_found"
            message = "Запрошенный OCI artifact не найден"
        elif any(
            marker in lowered
            for marker in (
                "digest mismatch",
                "digest does not match",
                "failed to preserve digest",
            )
        ):
            code = "regctl_digest_preservation_failed"
            message = "regctl не смог сохранить OCI digest при копировании"
            include_diagnostic = True
        else:
            code = "regctl_command_failed"
            message = "regctl завершился с ошибкой"
            include_diagnostic = True

        if include_diagnostic:
            diagnostic = RegctlService._diagnostic(stderr, security)
            if diagnostic:
                message = f"{message}: {diagnostic}"
        raise RegctlServiceError(code, message)

    def _emit(self, phase: str, image: RegctlImageReference) -> None:
        if self.progress is not None:
            self.progress(RegctlProgressEvent(phase, image.repository, image.reference))


def _as_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _system_ca_bundle() -> Path | None:
    try:
        bundles = ssl.get_default_verify_paths()
    except OSError:
        bundles = None
    candidates: list[str] = []
    if bundles is not None:
        for candidate in (bundles.cafile, bundles.openssl_cafile):
            if candidate:
                candidates.append(candidate)
    candidates.extend(_SYSTEM_CA_BUNDLES)
    for candidate in candidates:
        path = Path(candidate)
        if path.is_file():
            return path
    return None


class _SecurityContextCM:
    """Builds an isolated auth config and CA bundle for a network operation."""

    def __init__(self, service: RegctlService, harbor: EffectiveHarborSettings) -> None:
        self.service = service
        self.harbor = harbor

    def __enter__(self) -> _SecurityContext:
        settings = self.service.settings
        temp_root = settings.regctl_temp_root.resolve()
        temp_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.temp_dir = tempfile.TemporaryDirectory(prefix="htp-regctl-", dir=temp_root)
        root = Path(self.temp_dir.name)
        os.chmod(root, 0o700)
        auth_config_dir: Path | None = None
        ca_file: Path | None = None
        redact_values: list[str] = []
        harbor = self.harbor

        # regctl has no per-invocation TLS flag: host settings live in an
        # isolated REGCTL_CONFIG. An HTTP Harbor origin is only possible when
        # verification is disabled, so it is honoured here; HTTPS without
        # verification stays unsupported instead of silently copying insecurely.
        registry = self.service._registry_host(harbor)
        scheme = urlsplit(harbor.url or "").scheme
        insecure = scheme == "http"
        if not harbor.verify_tls and not insecure:
            raise RegctlServiceError(
                "regctl_tls_verify_disabled",
                "regctl-транспорт не поддерживает отключение проверки TLS; "
                "включите HARBOR_VERIFY_TLS или используйте skopeo",
            )
        regctl_config = self._write_regctl_config(root, registry, harbor, insecure=insecure)

        if harbor.username is not None or harbor.password is not None:
            username = harbor.username or ""
            password = harbor.password or ""
            encoded = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
            auth_config_dir = root / "docker"
            auth_config_dir.mkdir(mode=0o700)
            auth_file = auth_config_dir / "config.json"
            auth_file.write_text(
                json.dumps({"auths": {registry: {"auth": encoded}}}),
                encoding="utf-8",
            )
            os.chmod(auth_file, 0o600)
            redact_values.extend((username, password, encoded))

        if harbor.ca_file is not None and harbor.verify_tls:
            if not harbor.ca_file.is_file():
                raise RegctlServiceError(
                    "harbor_ca_unavailable",
                    "Настроенный CA-файл локального Harbor недоступен",
                )
            system_bundle = _system_ca_bundle()
            merged = root / "ca-bundle.pem"
            parts: list[bytes] = []
            if system_bundle is not None:
                parts.append(system_bundle.read_bytes())
            parts.append(harbor.ca_file.read_bytes())
            merged.write_bytes(b"\n".join(parts))
            os.chmod(merged, 0o600)
            ca_file = merged

        return _SecurityContext(
            root=root,
            auth_config_dir=auth_config_dir,
            regctl_config=regctl_config,
            ca_file=ca_file,
            redact_values=tuple(redact_values),
        )

    def _write_regctl_config(
        self,
        root: Path,
        registry: str,
        harbor: EffectiveHarborSettings,
        *,
        insecure: bool,
    ) -> Path | None:
        hosts: dict[str, dict[str, object]] = {}
        if insecure:
            hosts[registry] = {"tls": "disabled"}
        elif harbor.ca_file is not None:
            if not harbor.ca_file.is_file():
                raise RegctlServiceError(
                    "harbor_ca_unavailable",
                    "Настроенный CA-файл локального Harbor недоступен",
                )
            hosts[registry] = {"hostname": registry, "cacert": harbor.ca_file.read_text()}
        if not hosts:
            return None
        config_path = root / "regctl-config.json"
        config_path.write_text(json.dumps({"hosts": hosts}), encoding="utf-8")
        os.chmod(config_path, 0o600)
        return config_path

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.temp_dir.cleanup()


__all__ = [
    "AsyncioCommandRunner",
    "CommandResult",
    "CommandRunner",
    "RegctlExportResult",
    "RegctlImageInspection",
    "RegctlImageReference",
    "RegctlImportResult",
    "RegctlPhase",
    "RegctlProgressEvent",
    "RegctlService",
    "RegctlServiceError",
    "RegctlTargetInspection",
    "RegctlTargetState",
    "regctl_retry_verdict",
]
