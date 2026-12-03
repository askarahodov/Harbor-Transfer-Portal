from __future__ import annotations

import asyncio
import logging
import ssl
import threading
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field, field_validator, model_validator

from app.config import Settings
from app.services.retry_policy import (
    RetryBudget,
    RetryPolicy,
    is_retryable_status,
    parse_retry_after,
)

logger = logging.getLogger(__name__)


class HarborProject(BaseModel):
    project_id: int
    name: str
    public: bool = False


class HarborRepository(BaseModel):
    id: int | None = None
    name: str
    artifact_count: int | None = None
    pull_count: int | None = None


class HarborTag(BaseModel):
    name: str
    push_time: datetime | None = None


class HarborArtifact(BaseModel):
    digest: str
    type: str | None = None
    media_type: str | None = None
    manifest_media_type: str | None = None
    artifact_type: str | None = None
    size: int | None = None
    push_time: datetime | None = None
    tags: list[HarborTag] = Field(default_factory=list)
    extra_attrs: dict[str, Any] = Field(default_factory=dict)
    annotations: dict[str, Any] = Field(default_factory=dict)

    @field_validator("tags", mode="before")
    @classmethod
    def normalize_null_tags(cls, value: Any) -> Any:
        return [] if value is None else value

    @model_validator(mode="after")
    def normalize_missing_type(self) -> HarborArtifact:
        if self.type:
            return self
        media_signal = (self.media_type or "").casefold()
        artifact_signal = (self.artifact_type or "").casefold()
        annotations_signal = " ".join(str(value) for value in self.annotations.values()).casefold()
        signal = " ".join((media_signal, artifact_signal, annotations_signal))
        if "helm" in signal:
            self.type = "CHART"
        elif "image" in media_signal or "container" in media_signal:
            self.type = "IMAGE"
        return self


class HarborSystemInfo(BaseModel):
    harbor_version: str | None = None
    auth_mode: str | None = None


@dataclass(frozen=True, slots=True)
class HarborPage[T]:
    items: tuple[T, ...]
    total: int


@dataclass(slots=True)
class HarborClientError(Exception):
    code: str
    message: str
    status_code: int | None = None
    retry_after: float | None = None

    def __str__(self) -> str:
        return self.message


_TRANSIENT_HARBOR_CODES = frozenset(
    {"timeout", "connection_failed", "rate_limited", "harbor_unavailable"}
)


def _run_retry_sync[T](coroutine: Coroutine[Any, Any, T]) -> T:
    # HarborClient is a synchronous client, but callers may already be inside
    # an event loop (orchestrators). Run the retry loop on a helper thread with
    # its own loop so we never block or nest loops in the caller's loop.
    result: list[T] = []
    failure: list[BaseException] = []

    def target() -> None:
        try:
            result.append(asyncio.run(coroutine))
        except BaseException as exc:  # noqa: BLE001 - re-raised in caller thread
            failure.append(exc)

    worker = threading.Thread(target=target, name="harbor-retry", daemon=True)
    worker.start()
    worker.join()
    if failure:
        raise failure[0]
    return result[0]


def _harbor_retry_verdict(exc: BaseException) -> tuple[str, str] | None:
    if not isinstance(exc, HarborClientError):
        return None
    if exc.code not in _TRANSIENT_HARBOR_CODES:
        return None
    if exc.status_code is not None and not is_retryable_status(exc.status_code):
        return None
    return exc.code, exc.message


def _is_tls_error(exc: BaseException) -> bool:
    current: BaseException | None = exc
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        if isinstance(current, ssl.SSLError):
            return True
        if "certificate verify failed" in str(current).casefold():
            return True
        current = current.__cause__ or current.__context__
    return False


def _fuzzy_query(field: str, needle: str | None) -> str | None:
    if not needle:
        return None
    value = needle.strip()
    if not value:
        return None
    if any(character in value for character in (",", "=", "\n", "\r", "\x00")):
        raise ValueError("Harbor search needle contains unsupported query delimiters")
    return f"{field}=~{value}"


def _encode_repository_name(repository: str) -> str:
    # Harbor decodes repository_name while routing the API path. Its own portal
    # therefore double-encodes this parameter so nested repository slashes
    # survive until the repository lookup (nested/repo -> nested%252Frepo).
    return quote(quote(repository, safe=""), safe="")


class HarborClient:
    def __init__(
        self,
        *,
        base_url: str,
        username: str | None = None,
        password: str | None = None,
        verify: bool | str = True,
        connect_timeout: float = 5.0,
        read_timeout: float = 20.0,
        page_size: int = 100,
        transport: httpx.BaseTransport | None = None,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        if page_size < 1 or page_size > 100:
            raise ValueError("page_size must be between 1 and 100")
        self.base_url = base_url.rstrip("/")
        self.verify = verify
        self.page_size = page_size
        self.retry_policy = retry_policy or RetryPolicy()
        auth = httpx.BasicAuth(username, password or "") if username else None
        self._client = httpx.Client(
            base_url=self.base_url,
            auth=auth,
            verify=verify,
            timeout=httpx.Timeout(read_timeout, connect=connect_timeout),
            headers={"Accept": "application/json"},
            transport=transport,
        )

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> HarborClient:
        if settings.harbor_url is None:
            raise ValueError("HARBOR_URL is required")
        verify: bool | str
        if settings.harbor_ca_file is not None:
            verify = str(settings.harbor_ca_file)
        else:
            verify = settings.harbor_verify_tls
        if verify is False:
            logger.warning("Harbor TLS certificate verification is explicitly disabled")
        password = settings.harbor_password.get_secret_value() if settings.harbor_password else None
        return cls(
            base_url=str(settings.harbor_url),
            username=settings.harbor_user,
            password=password,
            verify=verify,
            connect_timeout=settings.harbor_connect_timeout_seconds,
            read_timeout=settings.harbor_read_timeout_seconds,
            transport=transport,
            retry_policy=RetryPolicy(
                max_attempts=settings.registry_retry_max_attempts,
                base_delay=settings.registry_retry_base_delay_seconds,
                max_delay=settings.registry_retry_max_delay_seconds,
                budget=settings.registry_retry_budget_seconds,
                max_concurrent=settings.registry_retry_max_concurrent,
            ),
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> HarborClient:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:  # type: ignore[no-untyped-def]
        self.close()

    def system_info(self) -> HarborSystemInfo:
        response = self._request("GET", "/api/v2.0/systeminfo")
        return HarborSystemInfo.model_validate(self._json_object(response))

    def list_projects(self) -> list[HarborProject]:
        return [
            HarborProject.model_validate(item)
            for item in self._paginate("/api/v2.0/projects")
        ]

    def list_projects_page(
        self,
        page: int,
        page_size: int,
        *,
        search_needle: str | None = None,
    ) -> HarborPage[HarborProject]:
        params: dict[str, str] = {"sort": "name"}
        query = _fuzzy_query("name", search_needle)
        if query:
            params["q"] = query
        payload, total = self._fetch_page("/api/v2.0/projects", page, page_size, params=params)
        return HarborPage(
            items=tuple(HarborProject.model_validate(item) for item in payload),
            total=total,
        )

    def create_project(self, name: str, *, public: bool = False) -> None:
        self._request(
            "POST",
            "/api/v2.0/projects",
            json={"project_name": name, "public": public},
        )

    def list_repositories(self, project: str) -> list[HarborRepository]:
        encoded_project = quote(project, safe="")
        path = f"/api/v2.0/projects/{encoded_project}/repositories"
        return [HarborRepository.model_validate(item) for item in self._paginate(path)]

    def list_repositories_page(
        self,
        project: str,
        page: int,
        page_size: int,
        *,
        search_needle: str | None = None,
    ) -> HarborPage[HarborRepository]:
        encoded_project = quote(project, safe="")
        path = f"/api/v2.0/projects/{encoded_project}/repositories"
        params: dict[str, str] = {"sort": "name"}
        query = _fuzzy_query("name", search_needle)
        if query:
            params["q"] = query
        payload, total = self._fetch_page(path, page, page_size, params=params)
        return HarborPage(
            items=tuple(HarborRepository.model_validate(item) for item in payload),
            total=total,
        )

    def list_artifacts(self, project: str, repository: str) -> list[HarborArtifact]:
        encoded_project = quote(project, safe="")
        encoded_repo = _encode_repository_name(repository)
        path = f"/api/v2.0/projects/{encoded_project}/repositories/{encoded_repo}/artifacts"
        return [
            HarborArtifact.model_validate(item)
            for item in self._paginate(path, params={"with_tag": "true"})
        ]

    def list_artifacts_page(
        self,
        project: str,
        repository: str,
        page: int,
        page_size: int,
        *,
        search_needle: str | None = None,
        search_digest: bool = False,
    ) -> HarborPage[HarborArtifact]:
        encoded_project = quote(project, safe="")
        encoded_repo = _encode_repository_name(repository)
        path = f"/api/v2.0/projects/{encoded_project}/repositories/{encoded_repo}/artifacts"
        params: dict[str, str] = {"with_tag": "true", "sort": "-push_time"}
        query = _fuzzy_query("digest" if search_digest else "tags", search_needle)
        if query:
            params["q"] = query
        payload, total = self._fetch_page(path, page, page_size, params=params)
        return HarborPage(
            items=tuple(HarborArtifact.model_validate(item) for item in payload),
            total=total,
        )

    def get_artifact(self, project: str, repository: str, reference: str) -> HarborArtifact:
        encoded_project = quote(project, safe="")
        encoded_repo = _encode_repository_name(repository)
        encoded_reference = quote(reference, safe="")
        path = (
            f"/api/v2.0/projects/{encoded_project}/repositories/{encoded_repo}"
            f"/artifacts/{encoded_reference}"
        )
        response = self._request("GET", path, params={"with_tag": "true"})
        return HarborArtifact.model_validate(self._json_object(response))

    def reference_digest(self, project: str, repository: str, reference: str) -> str | None:
        try:
            return self.get_artifact(project, repository, reference).digest
        except HarborClientError as exc:
            if exc.code == "not_found":
                return None
            raise

    def inspect_image(self, repository: str, reference: str) -> HarborArtifact:
        """Inspect an image in Harbor, returning its metadata (similar to skopeo inspect)."""
        # Parse repository to get project and repository name
        # repository format: "project/repository"
        parts = repository.split("/", 1)
        if len(parts) != 2:
            raise ValueError("repository must be in format 'project/repository'")
        project, repo = parts
        return self.get_artifact(project, repo, reference)

    def _fetch_page(
        self,
        path: str,
        page: int,
        page_size: int,
        *,
        params: dict[str, str] | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        if page < 1:
            raise ValueError("page must be >= 1")
        if page_size < 1 or page_size > 100:
            raise ValueError("page_size must be between 1 and 100")
        query: dict[str, str | int] = dict(params or {})
        query.update({"page": page, "page_size": page_size})
        response = self._request("GET", path, params=query)
        payload = self._json_list(response)
        total_header = response.headers.get("X-Total-Count")
        if total_header is None or not total_header.isdigit():
            raise HarborClientError(
                "invalid_response",
                "Harbor pagination response is missing a valid X-Total-Count",
            )
        return payload, int(total_header)

    def _paginate(
        self,
        path: str,
        params: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        page = 1
        collected: list[dict[str, Any]] = []
        while True:
            query: dict[str, str | int] = dict(params or {})
            query.update({"page": page, "page_size": self.page_size})
            response = self._request("GET", path, params=query)
            payload = self._json_list(response)
            collected.extend(payload)
            total_header = response.headers.get("X-Total-Count")
            total = int(total_header) if total_header and total_header.isdigit() else None
            if (total is not None and len(collected) >= total) or len(payload) < self.page_size:
                return collected
            page += 1

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        budget = RetryBudget(self.retry_policy)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(
                budget.run(
                    lambda: asyncio.to_thread(self._request_once, method, path, **kwargs),
                    classify=_harbor_retry_verdict,
                    name=f"harbor:{method}",
                )
            )
        return _run_retry_sync(
            budget.run(
                lambda: asyncio.to_thread(self._request_once, method, path, **kwargs),
                classify=_harbor_retry_verdict,
                name=f"harbor:{method}",
            )
        )

    def _request_once(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = self._client.request(method, path, **kwargs)
        except httpx.TimeoutException as exc:
            raise HarborClientError("timeout", "Local Harbor request timed out") from exc
        except httpx.ConnectError as exc:
            if _is_tls_error(exc):
                raise HarborClientError(
                    "tls_failed",
                    "Local Harbor TLS verification failed",
                ) from exc
            raise HarborClientError(
                "connection_failed",
                "Unable to connect to local Harbor",
            ) from exc
        except httpx.HTTPError as exc:
            raise HarborClientError(
                "connection_failed",
                "Unable to connect to local Harbor",
            ) from exc

        if response.is_success:
            return response
        mapping = {
            401: ("unauthorized", "Harbor authentication failed"),
            403: ("forbidden", "Harbor denied access"),
            404: ("not_found", "Harbor resource was not found"),
            409: ("conflict", "Harbor resource already exists"),
            429: ("rate_limited", "Harbor rate limit was reached"),
        }
        if response.status_code in mapping:
            code, message = mapping[response.status_code]
            raise HarborClientError(
                code,
                message,
                response.status_code,
                parse_retry_after(response.headers.get("Retry-After")),
            )
        if response.status_code >= 500:
            raise HarborClientError(
                "harbor_unavailable",
                "Local Harbor is temporarily unavailable",
                response.status_code,
            )
        raise HarborClientError("harbor_error", "Local Harbor request failed", response.status_code)

    @staticmethod
    def _json_object(response: httpx.Response) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError as exc:
            raise HarborClientError("invalid_response", "Harbor returned invalid JSON") from exc
        if not isinstance(payload, dict):
            raise HarborClientError(
                "invalid_response",
                "Harbor returned an invalid object response",
            )
        return payload

    @staticmethod
    def _json_list(response: httpx.Response) -> list[dict[str, Any]]:
        try:
            payload = response.json()
        except ValueError as exc:
            raise HarborClientError("invalid_response", "Harbor returned invalid JSON") from exc
        if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
            raise HarborClientError("invalid_response", "Harbor returned an invalid list response")
        return payload
