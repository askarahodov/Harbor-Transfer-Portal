from __future__ import annotations

from datetime import datetime
from typing import Annotated, Final, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.domain.bundle import BundleSource, ContainerImageArtifact, HelmChartArtifact

# Bundle v2 (ADR-010): unsigned `.tar.gz` container with a single canonical
# `manifest.json` and per-artifact payload entries. There is no signature,
# trust fingerprint, key metadata or signed handoff in this format.
BUNDLE_FORMAT_NAME: Final = "htp-bundle"
BUNDLE_MAJOR_VERSION = 2
BUNDLE_SCHEMA_VERSION: Final = "2.0"
REQUIRED_MANIFEST_PATH = "manifest.json"
# Per-artifact integrity failure that is contained to a single artifact: the
# archive structure and every other payload stay verifiable, so the remaining
# valid artifacts can be imported while this one is reported as invalid.
PAYLOAD_CHECKSUM_MISMATCH_CODE: Final = "bundle_payload_checksum_mismatch"

_ArtifactBase = ContainerImageArtifact | HelmChartArtifact


class ContainerImageV2Artifact(BaseModel):
    id: str
    type: Literal["container-image"]
    media_type: str = Field(min_length=1)
    repository: str
    reference: str
    source_reference: str = Field(min_length=1)
    source_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    size_bytes: int = Field(ge=0)
    payload_path: str = Field(min_length=1)
    payload_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    payload_size: int = Field(ge=0)


class HelmChartV2Artifact(BaseModel):
    id: str
    type: Literal["helm-chart"]
    media_type: str = Field(min_length=1)
    repository: str
    name: str
    version: str
    source_reference: str = Field(min_length=1)
    source_digest: str | None = Field(default=None, pattern=r"^sha256:[a-f0-9]{64}$")
    digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    size_bytes: int = Field(ge=0)
    payload_path: str = Field(min_length=1)
    payload_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    payload_size: int = Field(ge=0)


BundleV2Artifact = Annotated[
    ContainerImageV2Artifact | HelmChartV2Artifact,
    Field(discriminator="type"),
]


class BundleV2Portal(BaseModel):
    version: str = Field(min_length=1)
    created_by: str = Field(min_length=1)


class BundleV2Manifest(BaseModel):
    format: Literal["htp-bundle"] = BUNDLE_FORMAT_NAME
    schema_version: Literal["2.0"] = BUNDLE_SCHEMA_VERSION
    delivery_id: str = Field(pattern=r"^DELIVERY-[0-9]{8}-[A-Z0-9]{6,32}$")
    created_at: datetime
    portal: BundleV2Portal
    source: BundleSource
    comment: str | None = Field(default=None, max_length=2000)
    artifacts: list[BundleV2Artifact] = Field(min_length=1)

    @field_validator("created_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        offset = value.utcoffset() if value.tzinfo is not None else None
        if offset is None:
            raise ValueError("created_at must be timezone-aware UTC")
        if offset.total_seconds() != 0:
            raise ValueError("created_at must be UTC")
        return value

    @model_validator(mode="after")
    def validate_artifacts(self) -> BundleV2Manifest:
        identifiers = [artifact.id for artifact in self.artifacts]
        if len(identifiers) != len(set(identifiers)):
            raise ValueError("artifact ids must be unique")
        paths = [artifact.payload_path for artifact in self.artifacts]
        if len(paths) != len(set(paths)):
            raise ValueError("artifact payload paths must be unique")
        return self

    def to_v1_artifacts(self) -> list[_ArtifactBase]:
        """Project v2 artifacts onto the legacy descriptor shape used downstream.

        Only the integrity/identity fields carry over; signature/trust fields are
        never produced by the v2 path.
        """
        projected: list[_ArtifactBase] = []
        for artifact in self.artifacts:
            if isinstance(artifact, ContainerImageV2Artifact):
                projected.append(
                    ContainerImageArtifact(
                        repository=artifact.repository,
                        reference=artifact.reference,
                        source_digest=artifact.source_digest,
                        payload_path=artifact.payload_path,
                        payload_sha256=artifact.payload_sha256,
                        payload_size=artifact.payload_size,
                    )
                )
            else:
                projected.append(
                    HelmChartArtifact(
                        repository=artifact.repository,
                        name=artifact.name,
                        version=artifact.version,
                        source_digest=artifact.source_digest,
                        payload_path=artifact.payload_path,
                        payload_sha256=artifact.payload_sha256,
                        payload_size=artifact.payload_size,
                    )
                )
        return projected
