"""Non-OCI Nexus Helm HTTP repository transport.

Repository access is scoped to the configured service identity; Docker OCI transports
are never used for Helm. All outgoing URLs are derived from a trusted Nexus UI origin.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import re
import ssl
import stat
import tarfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
import yaml
from sqlalchemy.orm import Session

from app.config import Settings
from app.services.harbor_profiles import HarborProfileService
from app.services.harbor_settings import HarborSettingsError, HarborSettingsService
from app.services.helm_oci_service import (
    HelmChartReference,
    HelmPackageMetadata,
    HelmPullResult,
    HelmPushResult,
    HelmServiceError,
    HelmTargetInspection,
    HelmTargetState,
)
from app.services.nexus_discovery import NexusDiscoveryService
from app.services.nexus_transport import nexus_transport_error
from app.services.retry_policy import (
    RetryBudget,
    RetryPolicy,
    is_retryable_status,
    parse_retry_after,
)

_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_CHART = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}\Z")
_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,127}\Z")
_SHA256 = re.compile(r"[a-f0-9]{64}\Z")
_MAX_INDEX = 4 * 1024 * 1024
_MAX_CHART = 100 * 1024 * 1024


def _transient_transport_error(exc: BaseException) -> bool:
    """True for connect/read timeouts, resets and temporary DNS failures only."""
    if _helm_tls_error(exc):
        return False
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)):
        return True
    return False


def _helm_tls_error(exc: BaseException) -> bool:
    # httpcore may retain the SSL error as a cause or flatten its diagnostic.
    # Never return raw transport messages or endpoint/credential information.
    pending = [exc]
    visited: set[int] = set()
    while pending:
        cause = pending.pop()
        if id(cause) in visited:
            continue
        visited.add(id(cause))
        if isinstance(cause, ssl.SSLError):
            return True
        if cause.__cause__ is not None:
            pending.append(cause.__cause__)
        if cause.__context__ is not None:
            pending.append(cause.__context__)
    diagnostic = str(exc).lower()
    return "certificate verify failed" in diagnostic or "certificate_verify_failed" in diagnostic


class _UniqueKeysLoader(yaml.SafeLoader):
    """Fail closed on duplicate YAML mapping keys, including nested metadata."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict:
        self.flatten_mapping(node)
        mapping: dict = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                duplicate = key in mapping
            except TypeError as exc:
                raise yaml.constructor.ConstructorError(
                    "while reading YAML mapping", node.start_mark,
                    "unhashable mapping key", key_node.start_mark,
                ) from exc
            if duplicate:
                raise yaml.constructor.ConstructorError(
                    "while reading YAML mapping", node.start_mark,
                    "duplicate mapping key", key_node.start_mark,
                )
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def _load_unambiguous_yaml(data: bytes) -> object:
    loader = _UniqueKeysLoader(data)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


@dataclass(frozen=True)
class HelmChartVersion:
    name: str
    version: str
    path: str
    digest: str


@dataclass(frozen=True)
class HelmHttpResult:
    available: bool
    items: tuple[HelmChartVersion, ...] = ()
    code: str | None = None
    message: str | None = None


_TRANSIENT_HELM_CODES = frozenset(
    {"helm_index_unavailable", "helm_repository_unavailable", "helm_chart_unavailable"}
)


class NexusHelmHttpError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        retry_after: float | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.retryable = retryable
        self.retry_after = retry_after
        super().__init__(message)


def helm_retry_verdict(exc: BaseException) -> tuple[str, str] | None:
    """Retry only transient Helm transport failures (never writes)."""
    if not isinstance(exc, NexusHelmHttpError):
        return None
    if exc.retryable and exc.code in _TRANSIENT_HELM_CODES:
        return exc.code, exc.message
    return None


class NexusHelmHttpService:
    """Bounded, read/write Helm hosted protocol with no OCI or URL redirects."""

    def __init__(self, session: Session, settings: Settings, profile_id: str) -> None:
        profile = HarborProfileService(session, settings).operation_snapshot(profile_id)
        if profile.registry_type != "nexus":
            raise HarborSettingsError("registry_type_mismatch", "Требуется Nexus Helm HTTP profile")
        self.allowed_repository: str | None = None
        if profile.nexus_format == "helm":
            # A dedicated Helm profile uses the Nexus UI origin itself, not the
            # Docker connector. Keep exact repository identity bound to its profile.
            effective = HarborSettingsService(session, settings).resolve_profile(profile.id)
            self.base_url = effective.url or ""
            self.allowed_repository = profile.nexus_search_repository
            self.username = effective.username
            self.password = effective.password
            self.verify = (
                str(effective.ca_file)
                if effective.verify_tls and effective.ca_file is not None
                else effective.verify_tls
            )
            self.timeout = httpx.Timeout(
                settings.nexus_read_timeout_seconds,
                connect=settings.nexus_connect_timeout_seconds,
            )
        else:
            # Preserve existing Docker profiles that also browse Helm via their
            # explicitly configured Nexus UI search origin.
            discovery = NexusDiscoveryService(session, settings, profile_id)
            self.base_url = discovery.search_url or ""
            self.username = discovery.username
            self.password = discovery.password
            self.verify = discovery.verify
            self.timeout = discovery.timeout
        self.retry_policy = RetryPolicy(
            max_attempts=getattr(settings, "registry_retry_max_attempts", 3),
            base_delay=getattr(settings, "registry_retry_base_delay_seconds", 0.5),
            max_delay=getattr(settings, "registry_retry_max_delay_seconds", 8.0),
            budget=getattr(settings, "registry_retry_budget_seconds", 20.0),
            max_concurrent=getattr(settings, "registry_retry_max_concurrent", 2),
        )
        self._retry_semaphore = asyncio.Semaphore(self.retry_policy.max_concurrent)

    def _retry_budget(self) -> RetryBudget:
        # Services built through __new__ (tests, adapters) may not run __init__.
        policy = getattr(self, "retry_policy", None) or RetryPolicy()
        semaphore = getattr(self, "_retry_semaphore", None)
        if semaphore is None:
            semaphore = asyncio.Semaphore(policy.max_concurrent)
            self._retry_semaphore = semaphore
        return RetryBudget(policy, semaphore=semaphore)

    def _base(self) -> str:
        try:
            parsed = urlsplit(self.base_url)
            hostname, port = parsed.hostname, parsed.port
            valid = (
                parsed.scheme == "https"
                and hostname is not None
                and port != 0
                and parsed.path in ("", "/")
                and not parsed.query
                and not parsed.fragment
                and parsed.username is None
                and parsed.password is None
            )
        except ValueError:
            valid = False
        if not valid:
            raise NexusHelmHttpError("helm_url_invalid", "Требуется корневой Nexus UI HTTPS URL")
        return self.base_url.rstrip("/")

    def _repository(self, repository: str) -> str:
        if _REPO.fullmatch(repository) is None:
            raise NexusHelmHttpError("helm_repository_invalid", "Некорректное имя Helm repository")
        if (
            getattr(self, "allowed_repository", None) is not None
            and repository != self.allowed_repository
        ):
            raise NexusHelmHttpError(
                "helm_repository_mismatch", "Helm repository не совпадает с выбранным профилем"
            )
        return repository

    def _client(self) -> httpx.AsyncClient:
        transport_error = nexus_transport_error(self.base_url, bool(self.verify))
        if transport_error is not None:
            raise NexusHelmHttpError(*transport_error)
        auth = (
            httpx.BasicAuth(self.username, self.password or "")
            if self.username
            else None
        )
        return httpx.AsyncClient(
            auth=auth, verify=self.verify, timeout=self.timeout,
            follow_redirects=False, trust_env=False,
        )

    async def _require_hosted_repository(
        self, client: httpx.AsyncClient, repository: str
    ) -> None:
        """Confirm exact TARGET identity before planning or uploading a Helm chart."""
        url = (
            self._base() + "/service/rest/v1/repositories/"
            + quote(self._repository(repository))
        )

        async def fetch() -> httpx.Response:
            try:
                response = await client.get(url)
            except httpx.HTTPError as exc:
                raise NexusHelmHttpError(
                    "helm_repository_unavailable",
                    "Нет доступа к Helm repository",
                    retryable=_transient_transport_error(exc),
                ) from exc
            if response.status_code != 200:
                # Only 429/5xx are transient. Redirects and every other bound
                # status prove identity is wrong or access is denied: fail once.
                raise NexusHelmHttpError(
                    "helm_repository_unavailable",
                    "Нет доступа к Helm repository",
                    retryable=is_retryable_status(response.status_code),
                    retry_after=parse_retry_after(response.headers.get("Retry-After")),
                )
            return response

        response = await self._retry_budget().run(
            fetch, classify=helm_retry_verdict, name="helm:repository"
        )
        try:
            details = response.json()
        except ValueError as exc:
            raise NexusHelmHttpError(
                "helm_repository_invalid", "Некорректный ответ Nexus"
            ) from exc
        if (
            not isinstance(details, dict)
            or details.get("name") != repository
            or details.get("format") != "helm"
            or details.get("type") != "hosted"
        ):
            raise NexusHelmHttpError(
                "helm_repository_read_only",
                "Запись разрешена только в подтверждённый Helm hosted repository",
            )

    async def _load_index(
        self, client: httpx.AsyncClient, repository: str, *, strict: bool = False
    ) -> HelmHttpResult:
        url = self._base() + "/repository/" + quote(self._repository(repository)) + "/index.yaml"

        async def fetch() -> HelmHttpResult:
            return await self._read_index(client, url, repository, strict=strict)

        return await self._retry_budget().run(
            fetch, classify=helm_retry_verdict, name="helm:index"
        )

    async def _read_index(
        self, client: httpx.AsyncClient, url: str, repository: str, *, strict: bool = False
    ) -> HelmHttpResult:
        try:
            async with client.stream("GET", url) as response:
                if response.status_code in (401, 403):
                    return HelmHttpResult(
                        False, code="helm_repository_denied",
                        message=(
                            "HTTP 401: авторизация Helm repository не подтверждена"
                            if response.status_code == 401
                            else "HTTP 403: нет прав на чтение Helm repository"
                        ),
                    )
                if response.status_code == 404:
                    return HelmHttpResult(
                        False, code="helm_index_missing",
                        message="HTTP 404: Helm index.yaml отсутствует",
                    )
                if response.status_code != 200:
                    retry_after = parse_retry_after(response.headers.get("Retry-After"))
                    raise NexusHelmHttpError(
                        "helm_index_unavailable",
                        "Не удалось прочитать Helm index.yaml",
                        retryable=is_retryable_status(response.status_code),
                        retry_after=retry_after,
                    )
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    content.extend(chunk)
                    if len(content) > _MAX_INDEX:
                        return HelmHttpResult(False, code="helm_index_too_large",
                                              message="Helm index.yaml превышает лимит")
        except httpx.HTTPError as exc:
            raise NexusHelmHttpError(
                "helm_index_unavailable",
                ("Не удалось проверить TLS-сертификат Helm repository"
                 if _helm_tls_error(exc) else "Helm repository недоступен"),
                retryable=_transient_transport_error(exc),
            ) from exc
        try:
            data = _load_unambiguous_yaml(bytes(content))
        except (yaml.YAMLError, UnicodeError):
            return HelmHttpResult(False, code="helm_index_invalid",
                                  message="Неверный формат Helm index.yaml")
        if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
            return HelmHttpResult(False, code="helm_index_invalid",
                                  message="Некорректный Helm index.yaml")
        found: list[HelmChartVersion] = []
        seen_versions: set[tuple[str, str]] = set()
        for name, versions in data["entries"].items():
            if not isinstance(name, str) or _CHART.fullmatch(name) is None:
                if strict:
                    return HelmHttpResult(
                        False, code="helm_index_invalid",
                        message="Helm index содержит некорректное имя chart",
                    )
                continue
            if not isinstance(versions, list):
                if strict:
                    return HelmHttpResult(
                        False, code="helm_index_invalid",
                        message="Helm index содержит некорректный список версий",
                    )
                continue
            if len(versions) > 500:
                return HelmHttpResult(
                    False, code="helm_index_too_large",
                    message="Helm index.yaml содержит слишком много версий",
                )
            for item in versions:
                if not isinstance(item, dict):
                    if strict:
                        return HelmHttpResult(
                            False, code="helm_index_invalid",
                            message="Helm index содержит некорректную запись версии",
                        )
                    continue
                version, digest, urls = item.get("version"), item.get("digest"), item.get("urls")
                if (
                    not isinstance(version, str) or _VERSION.fullmatch(version) is None
                    or not isinstance(digest, str) or _SHA256.fullmatch(digest.lower()) is None
                    or not isinstance(urls, list) or not urls
                    or not isinstance(urls[0], str)
                ):
                    if strict:
                        return HelmHttpResult(
                            False, code="helm_index_invalid",
                            message="Helm index содержит непроверяемую версию",
                        )
                    continue
                filename = f"{name}-{version}.tgz"
                # Never follow advertised URLs. Inspect every mirror URL,
                # not only the first; hidden unsafe alternatives must not
                # turn a malformed catalog into a valid signed export.
                allowed_paths = {
                    filename,
                    f"/{filename}",
                    f"/repository/{repository}/{filename}",
                }
                unsafe = False
                for advertised in urls:
                    if not isinstance(advertised, str):
                        unsafe = True
                        break
                    try:
                        parsed_url = urlsplit(advertised)
                    except ValueError:
                        unsafe = True
                        break
                    if (
                        parsed_url.path not in allowed_paths
                        or parsed_url.query or parsed_url.fragment
                        or parsed_url.username or parsed_url.password
                        or "\\" in advertised
                        or (parsed_url.scheme and parsed_url.scheme not in {"http", "https"})
                        or (parsed_url.netloc and parsed_url.path != (
                            f"/repository/{repository}/{filename}"
                        ))
                    ):
                        unsafe = True
                        break
                if unsafe:
                    if strict:
                        return HelmHttpResult(
                            False, code="helm_index_invalid",
                            message="Helm index содержит небезопасный URL пакета",
                        )
                    continue
                identity = (name, version)
                if strict and identity in seen_versions:
                    return HelmHttpResult(
                        False, code="helm_index_invalid",
                        message="Helm index содержит повторяющуюся chart/version",
                    )
                seen_versions.add(identity)
                found.append(HelmChartVersion(name, version, filename, digest.lower()))
                if len(found) > 500:
                    return HelmHttpResult(
                        False, code="helm_index_too_large",
                        message="Helm index.yaml содержит слишком много charts",
                    )
        return HelmHttpResult(True, tuple(found))

    async def probe_repository(self, repository: str) -> HelmHttpResult:
        """Verify read-only repository identity and index without implying write access."""
        repository = self._repository(repository)
        url = self._base() + "/service/rest/v1/repositories/" + quote(repository)
        try:
            client = self._client()
        except (ValueError, OSError):
            return HelmHttpResult(
                False, code="helm_repository_unavailable",
                message="Ошибка TLS/CA или конфигурации Helm подключения",
            )
        async with client:
            try:
                async with client.stream("GET", url) as response:
                    if response.status_code in (401, 403):
                        return HelmHttpResult(
                            False, code="helm_repository_denied",
                            message=(
                                "HTTP 401: авторизация Helm metadata не подтверждена"
                                if response.status_code == 401
                                else "HTTP 403: нет прав на чтение Helm metadata"
                            ),
                        )
                    if response.status_code == 404:
                        return HelmHttpResult(
                            False, code="helm_repository_unavailable",
                            message="HTTP 404: Helm repository metadata недоступны",
                        )
                    if response.status_code != 200:
                        return HelmHttpResult(False, code="helm_repository_unavailable",
                                              message="Metadata Helm repository недоступны")
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        content.extend(chunk)
                        if len(content) > 65536:
                            return HelmHttpResult(
                                False, code="helm_repository_invalid",
                                message="Metadata Helm repository превышают лимит",
                            )
                details = json.loads(content)
            except (ValueError, UnicodeError):
                return HelmHttpResult(False, code="helm_repository_invalid",
                                      message="Некорректные metadata Helm repository")
            except httpx.HTTPError as exc:
                return HelmHttpResult(
                    False, code="helm_repository_unavailable",
                    message=("Не удалось проверить TLS-сертификат Helm repository"
                             if _helm_tls_error(exc) else "Metadata Helm repository недоступны"),
                )
            if (
                not isinstance(details, dict)
                or details.get("name") != repository
                or details.get("format") != "helm"
                or details.get("type") not in ("hosted", "proxy", "group")
            ):
                return HelmHttpResult(False, code="helm_repository_invalid",
                                      message="Формат или имя Helm repository не совпадает")
            try:
                return await self._load_index(client, repository, strict=True)
            except NexusHelmHttpError as exc:
                return HelmHttpResult(False, code=exc.code, message=exc.message)

    async def list_charts(self, repository: str) -> HelmHttpResult:
        self._base()
        self._repository(repository)
        async with self._client() as client:
            return await self._load_index(client, repository)

    async def download_chart(
        self, repository: str, name: str, version: str, destination: Path
    ) -> HelmChartVersion:
        if _CHART.fullmatch(name) is None or _VERSION.fullmatch(version) is None:
            raise NexusHelmHttpError("helm_reference_invalid", "Некорректный Helm chart/version")
        if destination.exists() or destination.is_symlink():
            raise NexusHelmHttpError("helm_destination_exists", "Файл назначения уже существует")
        async with self._client() as client:
            # SOURCE must never sign an ambiguously indexed chart. The
            # exploratory catalog can filter malformed entries, but bundle
            # materialization requires the same fail-closed rules as TARGET.
            inventory = await self._load_index(client, repository, strict=True)
            if not inventory.available:
                raise NexusHelmHttpError(inventory.code or "helm_index_unavailable",
                                         inventory.message or "Helm index недоступен")
            entry = next(
                (v for v in inventory.items if v.name == name and v.version == version), None
            )
            if entry is None:
                raise NexusHelmHttpError("helm_chart_not_found", "Helm chart/version не найден")
            url = self._base() + "/repository/" + quote(repository) + "/" + quote(entry.path)

            async def fetch() -> bytearray:
                try:
                    async with client.stream("GET", url) as response:
                        if response.status_code != 200:
                            raise NexusHelmHttpError(
                                "helm_chart_unavailable",
                                "Helm package недоступен",
                                retryable=is_retryable_status(response.status_code),
                                retry_after=parse_retry_after(
                                    response.headers.get("Retry-After")
                                ),
                            )
                        buffer = bytearray()
                        async for chunk in response.aiter_bytes():
                            buffer.extend(chunk)
                            if len(buffer) > _MAX_CHART:
                                raise NexusHelmHttpError(
                                    "helm_chart_too_large", "Helm package превышает лимит"
                                )
                        return buffer
                except NexusHelmHttpError:
                    raise
                except httpx.HTTPError as exc:
                    raise NexusHelmHttpError(
                        "helm_chart_unavailable",
                        "Helm package недоступен",
                        retryable=_transient_transport_error(exc),
                    ) from exc

            chunks = await self._retry_budget().run(
                fetch, classify=helm_retry_verdict, name="helm:pull"
            )
        if hashlib.sha256(chunks).hexdigest() != entry.digest:
            raise NexusHelmHttpError("helm_digest_mismatch", "Checksum Helm package не совпадает")
        self._validate_package(bytes(chunks), name, version)
        # O_EXCL prevents overwriting an existing chart. Caller owns cleanup.
        fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(chunks)
        return entry

    @staticmethod
    def _validate_package(data: bytes, name: str, version: str) -> None:
        """Reject malformed archives, unsafe members and mismatched Chart.yaml."""
        try:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
                # Parse one header at a time: getmembers() would first cache
                # the entire untrusted tar directory before applying limits.
                seen_members: set[str] = set()
                total_size = 0
                chart_metadata_seen = False
                for member in archive:
                    if len(seen_members) >= 1000:
                        raise ValueError("archive member limit")
                    total_size += member.size
                    if total_size > _MAX_CHART:
                        raise ValueError("archive size limit")
                    normalized_name = member.name.rstrip("/")
                    if normalized_name in seen_members:
                        raise ValueError("duplicate archive member")
                    seen_members.add(normalized_name)
                    if (
                        member.issym() or member.islnk() or member.isdev()
                        or member.name.startswith("/")
                        or not normalized_name
                        or any(
                            p in ("", ".", "..")
                            for p in normalized_name.split("/")
                        )
                        or not (member.isfile() or member.isdir())
                    ):
                        raise ValueError("unsafe archive member")
                    if member.name == f"{name}/Chart.yaml":
                        if not member.isfile() or member.size > 64 * 1024:
                            raise ValueError("Chart.yaml invalid")
                        stream = archive.extractfile(member)
                        if stream is None:
                            raise ValueError("Chart.yaml unreadable")
                        manifest = _load_unambiguous_yaml(stream.read(64 * 1024 + 1))
                        if (
                            not isinstance(manifest, dict)
                            or manifest.get("name") != name
                            or manifest.get("version") != version
                        ):
                            raise ValueError("Chart.yaml identity mismatch")
                        chart_metadata_seen = True
                if not chart_metadata_seen:
                    raise ValueError("Chart.yaml missing")
        except (tarfile.TarError, yaml.YAMLError, OSError, ValueError) as exc:
            raise NexusHelmHttpError(
                "helm_package_invalid", "Некорректный или небезопасный Helm package"
            ) from exc

    @staticmethod
    def _read_package_bytes(package: Path) -> bytes:
        """Read a bounded snapshot without following a swapped-in symlink."""
        if package.suffix != ".tgz":
            raise NexusHelmHttpError("helm_package_invalid", "Ожидается обычный Helm .tgz файл")
        try:
            fd = os.open(package, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise NexusHelmHttpError(
                        "helm_package_invalid", "Ожидается обычный Helm .tgz файл"
                    )
                if info.st_size > _MAX_CHART:
                    raise NexusHelmHttpError(
                        "helm_chart_too_large", "Helm package превышает лимит"
                    )
                data = handle.read(_MAX_CHART + 1)
                if len(data) > _MAX_CHART:
                    raise NexusHelmHttpError(
                        "helm_chart_too_large", "Helm package превышает лимит"
                    )
                return data
        except OSError as exc:
            raise NexusHelmHttpError(
                "helm_package_invalid", "Helm package недоступен или небезопасен"
            ) from exc

    async def upload_chart(
        self, repository: str, name: str, version: str, package: Path,
        *, expected_digest: str | None = None,
    ) -> str:
        """Upload to Helm hosted via Components API. Never overwrite an existing version."""
        self._base()
        self._repository(repository)
        if _CHART.fullmatch(name) is None or _VERSION.fullmatch(version) is None:
            raise NexusHelmHttpError("helm_reference_invalid", "Некорректный Helm chart/version")
        data = self._read_package_bytes(package)
        digest = hashlib.sha256(data).hexdigest()
        # Check the signed SOURCE digest against the exact byte snapshot
        # supplied in the upload body, not an earlier read of the path.
        if expected_digest is not None and expected_digest != "sha256:" + digest:
            raise NexusHelmHttpError(
                "helm_payload_digest_mismatch",
                "Helm package не совпадает с подписанным SOURCE digest",
            )
        self._validate_package(data, name, version)
        async with self._client() as client:
            # TARGET planning and write must agree on the exact hosted identity.
            await self._require_hosted_repository(client, repository)
            # A malformed entry must never be interpreted as an absent version
            # during pre-write conflict detection.
            current = await self._load_index(client, repository, strict=True)
            if not current.available and current.code != "helm_index_missing":
                raise NexusHelmHttpError(
                    current.code or "helm_index_unavailable",
                    current.message or "Нет доступа к index.yaml",
                )
            if any(v.name == name and v.version == version for v in current.items):
                raise NexusHelmHttpError("helm_target_exists", "Helm chart/version уже существует")
            try:
                response = await client.post(
                    self._base() + "/service/rest/v1/components",
                    params={"repository": repository},
                    files={"helm.asset": (f"{name}-{version}.tgz", data, "application/gzip")},
                )
            except httpx.HTTPError as exc:
                raise NexusHelmHttpError("helm_upload_failed", "Helm upload недоступен") from exc
            if response.status_code not in (200, 201, 204):
                raise NexusHelmHttpError("helm_upload_failed", "Helm repository отклонил upload")
            # Nexus updates Helm index.yaml asynchronously after a successful
            # Components upload. Never resend the POST: only retry read-only
            # postchecks and fail closed if the version is not published.
            for attempt in range(20):
                observed = await self._load_index(client, repository, strict=True)
                match = next(
                    (v for v in observed.items if v.name == name and v.version == version),
                    None,
                ) if observed.available else None
                if match is not None:
                    if match.digest != digest:
                        raise NexusHelmHttpError(
                            "helm_postcheck_failed",
                            "Helm index содержит другой checksum после upload",
                        )
                    break
                if not observed.available and observed.code not in {"helm_index_missing"}:
                    raise NexusHelmHttpError(
                        "helm_postcheck_failed", "Helm index недоступен после upload"
                    )
                if attempt < 19:
                    await asyncio.sleep(0.5)
            else:
                raise NexusHelmHttpError(
                    "helm_postcheck_failed", "Helm chart/version отсутствует в index после upload"
                )
        return digest


class NexusHelmAdapter:
    """Translate classic Helm HTTP semantics to the bundle pipeline's chart interface."""

    def __init__(self, session: Session, settings: Settings, profile_id: str) -> None:
        self.client = NexusHelmHttpService(session, settings, profile_id)

    @staticmethod
    def _error(exc: NexusHelmHttpError) -> HelmServiceError:
        return HelmServiceError(exc.code, exc.message)

    async def inspect_target(
        self, chart: HelmChartReference, *, expected_digest: str | None = None
    ) -> HelmTargetInspection:
        try:
            async with self.client._client() as http:
                result = await self.client._load_index(http, chart.repository, strict=True)
                # Reading an index proves neither hosted type nor repository identity.
                # TARGET must refuse NEW/SAME/CONFLICT planning for proxy/group or
                # foreign repositories, even when the chart is already indexed.
                if result.available or result.code == "helm_index_missing":
                    await self.client._require_hosted_repository(http, chart.repository)
        except NexusHelmHttpError as exc:
            raise self._error(exc) from exc
        if not result.available and result.code == "helm_index_missing":
            # A new hosted repository may have no index before its first upload.
            return HelmTargetInspection(HelmTargetState.ABSENT, None)
        if not result.available:
            raise HelmServiceError(
                result.code or "helm_index_unavailable",
                result.message or "Helm index.yaml недоступен",
            )
        match = next(
            (v for v in result.items if v.name == chart.name and v.version == chart.version),
            None,
        )
        if match is None:
            return HelmTargetInspection(HelmTargetState.ABSENT, None)
        digest = "sha256:" + match.digest
        state = (
            HelmTargetState.SAME_DIGEST
            if expected_digest == digest
            else HelmTargetState.CONFLICTING_DIGEST
            if expected_digest is not None
            else HelmTargetState.PRESENT
        )
        return HelmTargetInspection(state, digest)

    async def pull_chart(
        self, chart: HelmChartReference, destination: Path
    ) -> HelmPullResult:
        destination.mkdir(parents=True, exist_ok=True, mode=0o700)
        output = destination / f"{chart.name}-{chart.version}.tgz"
        try:
            item = await self.client.download_chart(
                chart.repository, chart.name, chart.version, output
            )
        except NexusHelmHttpError as exc:
            raise self._error(exc) from exc
        package = HelmPackageMetadata(output, chart.name, chart.version, item.digest)
        return HelmPullResult("sha256:" + item.digest, package)

    async def push_chart(
        self, package: Path, target: HelmChartReference, *,
        source_digest: str | None = None, allow_existing: bool = False,
    ) -> HelmPushResult:
        if allow_existing:
            raise HelmServiceError(
                "helm_overwrite_unsupported",
                "Nexus Helm HTTP overwrite запрещён: требуется отдельная approval-политика",
            )
        try:
            digest = await self.client.upload_chart(
                target.repository, target.name, target.version, package,
                expected_digest=source_digest,
            )
        except NexusHelmHttpError as exc:
            raise self._error(exc) from exc
        target_digest = "sha256:" + digest
        if source_digest is not None and source_digest != target_digest:
            raise HelmServiceError(
                "helm_payload_digest_mismatch",
                "Helm HTTP payload не совпадает с подписанным SOURCE digest",
            )
        return HelmPushResult(
            package=HelmPackageMetadata(package, target.name, target.version, digest),
            target_digest=target_digest,
            source_digest=source_digest,
            digest_matches_source=(
                source_digest == target_digest if source_digest is not None else None
            ),
        )
