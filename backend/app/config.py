from enum import StrEnum
from pathlib import Path
from typing import Self

from pydantic import AnyHttpUrl, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app import __version__

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
JWT_SECRET_PLACEHOLDER = "replace-with-random-high-entropy-secret"
_ALLOWED_LOG_LEVELS = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}


class PortalContour(StrEnum):
    SOURCE = "SOURCE"
    TARGET = "TARGET"


class BrowserScheme(StrEnum):
    HTTP = "http"
    HTTPS = "https"


class RegistryTool(StrEnum):
    SKOPEO = "skopeo"
    REGCTL = "regctl"


def validate_harbor_base_url(value: AnyHttpUrl | None) -> AnyHttpUrl | None:
    if value is None:
        return None
    if value.username is not None or value.password is not None:
        raise ValueError("HARBOR_URL must not contain credentials")
    if value.query is not None or value.fragment is not None:
        raise ValueError("HARBOR_URL must not contain query or fragment")
    if value.path not in (None, "", "/"):
        raise ValueError("HARBOR_URL must point to the Harbor origin without a subpath")
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPOSITORY_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "Harbor Transfer Portal"
    app_version: str = __version__
    portal_contour: PortalContour = PortalContour.SOURCE
    portal_http_bind: str = "127.0.0.1"
    portal_browser_scheme: BrowserScheme = BrowserScheme.HTTP
    database_url: str = "sqlite:///./data/harbor-transfer-portal.db"
    log_level: str = "INFO"
    log_json: bool = False

    harbor_url: AnyHttpUrl | None = None
    harbor_user: str | None = None
    harbor_password: SecretStr | None = None
    harbor_password_file: Path | None = None
    harbor_managed_secret_file: Path = Path("./data/secrets/harbor-password")
    harbor_verify_tls: bool = True
    harbor_ca_file: Path | None = None
    harbor_managed_ca_file: Path = Path("./data/secrets/harbor-ca.pem")
    harbor_ca_max_bytes: int = Field(default=262_144, ge=1, le=1_048_576)
    harbor_connect_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    harbor_read_timeout_seconds: float = Field(default=20.0, gt=0, le=300)

    nexus_url: AnyHttpUrl | None = None
    nexus_user: str | None = None
    nexus_password: SecretStr | None = None
    nexus_password_file: Path | None = None
    nexus_verify_tls: bool = True
    nexus_ca_file: Path | None = None
    nexus_connect_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    nexus_read_timeout_seconds: float = Field(default=20.0, gt=0, le=300)

    registry_retry_max_attempts: int = Field(default=3, ge=1, le=10)
    registry_retry_base_delay_seconds: float = Field(default=0.5, ge=0, le=60)
    registry_retry_max_delay_seconds: float = Field(default=8.0, ge=0, le=120)
    registry_retry_budget_seconds: float = Field(default=20.0, ge=0, le=300)
    registry_retry_max_concurrent: int = Field(default=2, ge=1, le=32)

    skopeo_binary: str = "skopeo"
    skopeo_timeout_seconds: float = Field(default=300.0, gt=0, le=3600)
    skopeo_output_limit_bytes: int = Field(default=65_536, ge=4096, le=1_048_576)
    skopeo_payload_root: Path = Path("./data")
    skopeo_temp_root: Path = Path("./data/tmp")

    # Image transport tool selection (#644). Docker Edition keeps skopeo; the
    # Native Edition portable archive sets REGISTRY_TOOL=regctl and points
    # REGCTL_BINARY at the bundled static binary.
    registry_tool: RegistryTool = RegistryTool.SKOPEO
    regctl_binary: str = "regctl"
    regctl_timeout_seconds: float = Field(default=300.0, gt=0, le=3600)
    regctl_output_limit_bytes: int = Field(default=65_536, ge=4096, le=1_048_576)
    regctl_temp_root: Path = Path("./data/tmp/regctl")

    helm_binary: str = "helm"
    helm_timeout_seconds: float = Field(default=300.0, gt=0, le=3600)
    helm_output_limit_bytes: int = Field(default=65_536, ge=4096, le=1_048_576)
    helm_workspace_root: Path = Path("./data/packages")
    helm_temp_root: Path = Path("./data/tmp/helm")

    bundle_payload_root: Path = Path("./data")
    bundle_temp_root: Path = Path("./data/tmp/bundles")
    bundle_outgoing_root: Path = Path("./data/outgoing")
    bundle_extract_root: Path = Path("./data/incoming/verified")
    bundle_max_archive_bytes: int = Field(
        default=50 * 1024**3,
        ge=1,
        le=1024**4,
    )
    bundle_max_extracted_bytes: int = Field(
        default=100 * 1024**3,
        ge=1,
        le=2 * 1024**4,
    )
    bundle_max_member_count: int = Field(default=100_000, ge=4, le=1_000_000)
    bundle_max_path_bytes: int = Field(default=512, ge=64, le=4096)
    bundle_max_metadata_bytes: int = Field(default=2 * 1024**2, ge=4096, le=16 * 1024**2)
    bundle_max_compression_ratio: float = Field(default=200.0, ge=1.0, le=10_000.0)

    import_discovery_root: Path = Path("./data/incoming")
    import_staging_root: Path = Path("./data/incoming/staged")
    import_receipt_root: Path = Path("./data/receipts/imports")
    import_max_upload_bytes: int = Field(default=50 * 1024**3, ge=1, le=1024**4)
    import_stream_chunk_bytes: int = Field(
        default=1024**2,
        ge=64 * 1024,
        le=8 * 1024**2,
    )
    import_allow_overwrite: bool = False

    export_bundle_retention_seconds: int = Field(
        default=7 * 24 * 60 * 60,
        ge=60 * 60,
        le=365 * 24 * 60 * 60,
    )
    import_bundle_retention_seconds: int = Field(
        default=7 * 24 * 60 * 60,
        ge=60 * 60,
        le=365 * 24 * 60 * 60,
    )
    storage_cleanup_interval_seconds: int = Field(
        default=60 * 60,
        ge=60,
        le=24 * 60 * 60,
    )

    operation_workspace_root: Path = Path("./data/tmp/operations")
    operation_max_concurrent: int = Field(default=2, ge=1, le=32)
    operation_disk_reserve_bytes: int = Field(default=512 * 1024**2, ge=0, le=1024**4)
    operation_shutdown_timeout_seconds: float = Field(default=10.0, gt=0, le=120)

    jwt_secret: SecretStr | None = None
    jwt_access_token_minutes: int = Field(default=60, ge=1, le=1440)
    jwt_inactivity_timeout_minutes: int = Field(default=60, ge=1, le=1440)
    login_rate_limit_window_seconds: int = Field(default=300, ge=1, le=86400)
    login_rate_limit_username_max_failures: int = Field(default=5, ge=1, le=100)
    login_rate_limit_address_max_failures: int = Field(default=20, ge=1, le=1000)
    login_rate_limit_lockout_seconds: int = Field(default=900, ge=1, le=86400)

    cors_origins: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_browser_transport(self) -> Self:
        if (
            self.portal_browser_scheme is BrowserScheme.HTTP
            and self.portal_http_bind != "127.0.0.1"
        ):
            raise ValueError(
                "PORTAL_BROWSER_SCHEME=https is required when PORTAL_HTTP_BIND is non-loopback"
            )
        return self

    @field_validator("harbor_url")
    @classmethod
    def validate_harbor_url(cls, value: AnyHttpUrl | None) -> AnyHttpUrl | None:
        return validate_harbor_base_url(value)

    @field_validator("jwt_secret")
    @classmethod
    def validate_jwt_secret(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        secret = value.get_secret_value().strip()
        if len(secret) < 32 or secret == JWT_SECRET_PLACEHOLDER:
            raise ValueError("JWT_SECRET must be a unique secret of at least 32 characters")
        return SecretStr(secret)

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, value: str) -> str:
        normalized = value.strip().upper()
        if normalized not in _ALLOWED_LOG_LEVELS:
            raise ValueError("LOG_LEVEL must be one of CRITICAL, ERROR, WARNING, INFO, DEBUG")
        return normalized


def get_settings() -> Settings:
    return Settings()
