#!/usr/bin/env python3
"""Verify native transfer tooling versions/SHA-256 across source-of-truth files.

`backend/Dockerfile` is the single source of truth for the Skopeo and Helm
versions and pinned Helm SHA-256 digests used by the Docker/Compose edition.
Native Edition (ADR-010, issue #643) ships the same tools as portable assets,
so `docs/native-transfer-tooling.md` must not drift from the Dockerfile.

This checker parses the Dockerfile, parses the pinned asset table from the
documentation, and fails when:

* the document is missing a platform/asset required by the Dockerfile;
* a documented version or SHA-256 disagrees with the Dockerfile;
* a documented SHA-256 is not a well-formed lowercase hex digest;
* a documented native ``regctl`` asset disagrees with the pinned
  ``REGCTL_SHA256_<PLATFORM>`` digests below (ADR-010 / #644).

It never downloads anything and never needs project dependencies.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DOCKERFILE = REPOSITORY_ROOT / "backend" / "Dockerfile"
DEFAULT_DOC = REPOSITORY_ROOT / "docs" / "native-transfer-tooling.md"

ASSET_TABLE_HEADING = "Таблица поставляемых (pinned) артефактов"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ARG_RE = re.compile(r'^ARG\s+([A-Z0-9_]+)=(.*)$')
_TOOL_COLUMNS = ("tool", "os", "arch", "version", "file", "sha256")
_ASSET_TOOLS = {"helm", "skopeo", "regctl"}
SUPPLEMENTAL_VERSIONS = {"aux", "provenance", "pinned"}

# Native Edition image-transfer tool (ADR-010 revision, issue #644). The
# Docker/Compose edition keeps Skopeo; the portable archive ships regctl on both
# target platforms. Values are the SHA-256 of the official regclient v0.11.7
# release assets (verified 2026-12-03).
REGCTL_VERSION = "v0.11.7"
REGCTL_SHA256: dict[tuple[str, str], str] = {
    ("linux", "amd64"): "3737fbbdd791e04e7a831640b681f3397a376498e80e2ad9b1b2d27296f239bc",
    ("windows", "amd64"): "70f195ff4923082340738c796880864f66a296e6c5d3296bf743310653ad761f",
}


class ManifestError(ValueError):
    """Raised when a source file cannot be parsed."""


@dataclass(frozen=True)
class DockerfilePins:
    skopeo_version: str
    helm_version: str
    helm_sha256: dict[str, str]


@dataclass(frozen=True)
class PinnedAsset:
    tool: str
    os: str
    arch: str
    version: str
    file: str
    sha256: str
    primary: bool


def parse_dockerfile(path: Path) -> DockerfilePins:
    if not path.is_file():
        raise ManifestError(f"missing Dockerfile: {path}")
    args: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = _ARG_RE.match(line.strip())
        if match is not None:
            args[match.group(1)] = match.group(2).strip()

    try:
        skopeo_version = args["SKOPEO_ALPINE_VERSION"]
        helm_version = args["HELM_VERSION"]
    except KeyError as exc:
        raise ManifestError(f"Dockerfile does not pin {exc.args[0]}") from exc

    helm_sha256: dict[str, str] = {}
    for key, value in args.items():
        match = re.fullmatch(r"HELM_SHA256_([A-Z0-9]+)", key)
        if match is None:
            continue
        arch = match.group(1).lower()
        helm_sha256[arch] = value
    if not helm_sha256:
        raise ManifestError("Dockerfile does not pin any HELM_SHA256_<ARCH> digest")

    return DockerfilePins(
        skopeo_version=skopeo_version,
        helm_version=helm_version,
        helm_sha256=helm_sha256,
    )


def _asset_table_lines(text: str) -> list[str]:
    lines = text.splitlines()
    try:
        start = next(
            index
            for index, line in enumerate(lines)
            if ASSET_TABLE_HEADING in line and line.lstrip().startswith("#")
        )
    except StopIteration as exc:
        raise ManifestError(f"document is missing heading: {ASSET_TABLE_HEADING!r}") from exc
    table: list[str] = []
    for line in lines[start + 1 :]:
        stripped = line.strip()
        if stripped.startswith("## "):
            break
        if stripped.startswith("|"):
            table.append(stripped)
    if not table:
        raise ManifestError("pinned asset table is empty")
    return table


def _normalize_header(cell: str) -> str:
    normalized = cell.strip().lower()
    return "file" if normalized in {"файл", "file"} else normalized


def _is_primary_version(version: str) -> bool:
    return version.lower() not in SUPPLEMENTAL_VERSIONS


def _version_matches(dockerfile_version: str, document_version: str) -> bool:
    """Match ``1.20.1`` against Alpine's ``1.20.1-r2`` and exact versions."""
    if dockerfile_version == document_version:
        return True
    return dockerfile_version.split("-", 1)[0] == document_version.split("-", 1)[0]


def _cells(line: str) -> list[str]:
    stripped = line.strip()
    if not stripped.startswith("|") or not stripped.endswith("|"):
        raise ManifestError(f"malformed table row: {line!r}")
    return stripped[1:-1].split("|")


def _cell_sha(raw: str) -> str:
    cleaned = raw.strip().strip("`").strip()
    if not _SHA256_RE.fullmatch(cleaned):
        raise ManifestError(f"invalid SHA-256 cell: {raw!r}")
    return cleaned


def parse_document(path: Path) -> list[PinnedAsset]:
    if not path.is_file():
        raise ManifestError(f"missing document: {path}")
    text = path.read_text(encoding="utf-8")
    version_match = re.search(
        r"Skopeo\s+`v?(?P<skopeo>[0-9][0-9A-Za-z.\-]*)`", text
    )
    if version_match is None:
        raise ManifestError("document does not state the pinned Skopeo version")
    rows = _asset_table_lines(text)
    header = [_normalize_header(cell) for cell in _cells(rows[0])]
    if tuple(header) != _TOOL_COLUMNS:
        raise ManifestError(
            f"pinned asset table header must be {' | '.join(_TOOL_COLUMNS)}, got {header}"
        )
    assets: list[PinnedAsset] = []
    for line in rows[1:]:
        cells = [cell.strip() for cell in _cells(line)]
        if all(set(cell) <= {"-", ":"} for cell in cells if cell):
            continue
        if len(cells) != len(_TOOL_COLUMNS):
            raise ManifestError(f"pinned asset row has {len(cells)} cells: {line}")
        tool = cells[0].lower()
        if tool not in _ASSET_TOOLS:
            raise ManifestError(f"unknown tool in pinned asset row: {tool}")
        version = cells[3].strip("`").strip().lstrip("v")
        file_name = cells[4].strip("`").strip()
        if not file_name:
            raise ManifestError(f"pinned asset row has empty file: {line}")
        assets.append(
            PinnedAsset(
                tool=tool,
                os=cells[1].lower(),
                arch=cells[2].lower(),
                version=version,
                file=file_name,
                sha256=_cell_sha(cells[5]),
                primary=_is_primary_version(version),
            )
        )
    if not assets:
        raise ManifestError("pinned asset table has no recognised rows")
    seen: set[str] = set()
    for asset in assets:
        if asset.file in seen:
            raise ManifestError(f"duplicate pinned asset file: {asset.file}")
        seen.add(asset.file)
    return assets


def check_repository(
    dockerfile: Path = DEFAULT_DOCKERFILE,
    document: Path = DEFAULT_DOC,
) -> list[str]:
    """Return a list of drift errors; empty list means consistent.

    Only the *primary* (``primary`` column) assets are compared against the
    Dockerfile digests. Auxiliary packages (for example ``containers-common``)
    and platform assets the Dockerfile does not build (Windows) are provenance
    pins; they still must be well-formed but are not tied to a Dockerfile arg.
    """
    errors: list[str] = []
    try:
        pins = parse_dockerfile(dockerfile)
        assets = parse_document(document)
    except ManifestError as exc:
        return [str(exc)]

    doc_skopeo = [a for a in assets if a.tool == "skopeo" and a.file.startswith("skopeo")]
    if not doc_skopeo:
        errors.append("document has no pinned Skopeo package row")
    else:
        versions = {a.version for a in doc_skopeo}
        if not any(_version_matches(pins.skopeo_version, v) for v in versions):
            errors.append(
                f"Skopeo version drift: Dockerfile pins {pins.skopeo_version!r}, "
                "document lists " + ", ".join(sorted(versions))
            )

    primary_helm = {
        (a.os, a.arch): a
        for a in assets
        if a.tool == "helm" and a.primary and a.os == "linux"
    }
    if not primary_helm:
        errors.append("document has no primary Helm asset row")
    for arch, expected in sorted(pins.helm_sha256.items()):
        matches = [
            (os_name, asset)
            for (os_name, asset_arch), asset in primary_helm.items()
            if asset_arch == arch
        ]
        if not matches:
            errors.append(f"document has no primary Helm {arch} asset row")
            continue
        for os_name, asset in matches:
            if asset.sha256 != expected:
                errors.append(
                    f"Helm {os_name}/{arch} SHA-256 drift: Dockerfile {expected}, "
                    f"document {asset.sha256}"
                )

    doc_text = document.read_text(encoding="utf-8")
    if pins.skopeo_version not in doc_text:
        errors.append(f"Skopeo version {pins.skopeo_version!r} missing from document")
    if pins.helm_version not in doc_text:
        errors.append(f"Helm version {pins.helm_version!r} missing from document")

    prefix = f"helm-{pins.helm_version}-"
    for asset in assets:
        if asset.tool == "helm" and not asset.file.startswith(prefix):
            errors.append(
                f"Helm {asset.os}/{asset.arch} filename {asset.file!r} does not match "
                f"Dockerfile version {pins.helm_version!r}"
            )

    regctl_assets = {(a.os, a.arch): a for a in assets if a.tool == "regctl"}
    for platform, expected_sha in sorted(REGCTL_SHA256.items()):
        asset = regctl_assets.get(platform)
        if asset is None:
            errors.append(f"document has no regctl {platform[0]}/{platform[1]} asset row")
            continue
        if asset.version != REGCTL_VERSION.lstrip("v"):
            errors.append(
                f"regctl {platform[0]}/{platform[1]} version drift: pinned "
                f"{REGCTL_VERSION!r}, document {asset.version!r}"
            )
        if asset.sha256 != expected_sha:
            errors.append(
                f"regctl {platform[0]}/{platform[1]} SHA-256 drift: pinned "
                f"{expected_sha}, document {asset.sha256}"
            )
    for platform, asset in sorted(regctl_assets.items()):
        if platform not in REGCTL_SHA256:
            errors.append(
                f"document has unexpected regctl asset for {platform[0]}/{platform[1]}"
            )
    # Production repository: official archive pins are provenance only.
    if dockerfile.resolve() == DEFAULT_DOCKERFILE.resolve():
        patched = REPOSITORY_ROOT / "deploy/native/helm-security"
        try:
            security_pins = json.loads((patched / "pins.json").read_text(encoding="utf-8"))
            docker_text = dockerfile.read_text(encoding="utf-8")
            if security_pins["tag"] != pins.helm_version or (
                f"ARG HELM_BUILD_VERSION={security_pins['build_version']}" not in docker_text
            ):
                errors.append("Patched Helm source/build version drift")
            if not (patched / "go.mod").is_file() or not (patched / "go.sum").is_file():
                errors.append("Patched Helm module locks missing")
        except (OSError, ValueError, KeyError) as exc:
            errors.append(f"Invalid patched Helm pins: {exc}")
    return errors


def emit_regctl_asset(os_name: str, arch: str = "amd64") -> str:
    """Print ``<release asset> <sha256>`` for a pinned regctl platform.

    Used by CI qualification jobs that must install the exact pinned binary
    (``.github/workflows/native-qualification.yml``) without duplicating the
    digest in YAML.
    """
    platform = (os_name.lower(), arch.lower())
    if platform not in REGCTL_SHA256:
        raise ManifestError(f"no pinned regctl asset for {platform[0]}/{platform[1]}")
    suffix = ".exe" if platform[0] == "windows" else ""
    return f"regctl-{platform[0]}-{platform[1]}{suffix} {REGCTL_SHA256[platform]}"


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["--regctl-asset"]:
        if len(argv) < 2:
            print("native-tooling-manifest: --regctl-asset requires <os> [arch]", file=sys.stderr)
            return 2
        try:
            print(emit_regctl_asset(argv[1], argv[2] if len(argv) > 2 else "amd64"))
        except ManifestError as exc:
            print(f"native-tooling-manifest: {exc}", file=sys.stderr)
            return 1
        return 0
    dockerfile = Path(argv[0]) if argv else DEFAULT_DOCKERFILE
    document = Path(argv[1]) if len(argv) > 1 else DEFAULT_DOC
    errors = check_repository(dockerfile, document)
    if errors:
        for error in errors:
            print(f"native-tooling-manifest: {error}", file=sys.stderr)
        return 1
    pins = parse_dockerfile(dockerfile)
    print(
        f"native-tooling-manifest: OK (skopeo {pins.skopeo_version}, "
        f"helm {pins.helm_version}, "
        f"{len(pins.helm_sha256)} helm digest(s), "
        f"regctl {REGCTL_VERSION} on {len(REGCTL_SHA256)} platform(s))"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
