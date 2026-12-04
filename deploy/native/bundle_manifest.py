#!/usr/bin/env python3
"""Generate or verify the portable bundle ``bundle-manifest.json`` (#645/#646).

The portable Native Edition archive ships a manifest that pins the version of
every bundled component and the SHA-256 of every regular file. It is a build
artifact, not a source file, and it is written by ``build-portable.sh`` after
the bundle tree is assembled.

Two modes:

``--write``
    Walk the bundle directory, hash every file, and write
    ``bundle-manifest.json`` at its root. The manifest itself is excluded from
    the file list (its digest cannot contain itself).

``--verify``
    Re-walk the bundle and fail when any listed file is missing, has a
    different SHA-256, or when a file exists that the manifest does not list
    (added or tampered file). Also fails on a malformed manifest, on a path
    escaping the bundle root, and on a missing/empty launcher.

The manifest format is deliberately small and versioned so the verification
contract can evolve without silent drift::

    {
      "schema_version": 1,
      "format": "harbor-transfer-portal-native-portable",
      "edition": "native-portable",
      "version": "1.1.4",
      "platform": "linux-x86_64",
      "generated_at": "2026-12-03T00:00:00Z",
      "components": {"python": "...", "helm": "...", "regctl": "..."},
      "launcher": "run.sh",
      "files": [{"path": "...", "size": 0, "sha256": "..."}]
    }

Only the standard library is used so the script runs on a bare host Python and
inside CI without project dependencies.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

MANIFEST_NAME = "bundle-manifest.json"
SCHEMA_VERSION = 1
MANIFEST_FORMAT = "harbor-transfer-portal-native-portable"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_LAUNCHERS = {"run.sh", "run.cmd"}


class ManifestError(ValueError):
    """Raised when the manifest or bundle tree is inconsistent."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _iter_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ManifestError(f"symlink not allowed in portable bundle: {path}")
        if path.is_file():
            files.append(path)
    return files


def build_manifest(
    root: Path,
    *,
    version: str,
    platform: str,
    components: dict[str, str],
    launcher: str,
    generated_at: str | None = None,
) -> dict[str, object]:
    if not root.is_dir():
        raise ManifestError(f"bundle directory not found: {root}")
    if launcher not in _LAUNCHERS:
        raise ManifestError(f"unsupported launcher: {launcher!r}")
    launcher_path = root / launcher
    if not launcher_path.is_file() or launcher_path.stat().st_size == 0:
        raise ManifestError(f"launcher missing or empty: {launcher}")

    entries: list[dict[str, object]] = []
    for path in _iter_files(root):
        relative = path.relative_to(root).as_posix()
        if relative == MANIFEST_NAME:
            continue
        entries.append(
            {
                "path": relative,
                "size": path.stat().st_size,
                "sha256": _sha256(path),
            }
        )
    if not any(entry["path"] == launcher for entry in entries):
        raise ManifestError(f"launcher not part of bundle tree: {launcher}")

    return {
        "schema_version": SCHEMA_VERSION,
        "format": MANIFEST_FORMAT,
        "edition": "native-portable",
        "version": version,
        "platform": platform,
        "generated_at": generated_at
        or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "components": dict(components),
        "runtime_bundled": "embedded" in components.get("python", ""),
        "launcher": launcher,
        "files": entries,
    }


def write_manifest(root: Path, manifest: dict[str, object]) -> Path:
    target = root / MANIFEST_NAME
    target.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return target


def _safe_relative(raw: object) -> str:
    if not isinstance(raw, str) or not raw:
        raise ManifestError(f"invalid manifest path entry: {raw!r}")
    candidate = Path(raw)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ManifestError(f"manifest path escapes bundle root: {raw!r}")
    return candidate.as_posix()


def verify_manifest(root: Path) -> dict[str, object]:
    """Verify the bundle against ``bundle-manifest.json``; return the manifest."""
    manifest_path = root / MANIFEST_NAME
    if not manifest_path.is_file():
        raise ManifestError(f"missing manifest: {manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ManifestError(f"manifest is not valid JSON: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ManifestError("manifest root must be an object")
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise ManifestError(
            f"unsupported manifest schema_version: {manifest.get('schema_version')!r}"
        )
    if manifest.get("format") != MANIFEST_FORMAT:
        raise ManifestError(f"unexpected manifest format: {manifest.get('format')!r}")

    launcher = manifest.get("launcher")
    if launcher not in _LAUNCHERS:
        raise ManifestError(f"manifest launcher is invalid: {launcher!r}")

    entries = manifest.get("files")
    if not isinstance(entries, list) or not entries:
        raise ManifestError("manifest has no file entries")

    listed: dict[str, str] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ManifestError(f"malformed manifest file entry: {entry!r}")
        relative = _safe_relative(entry.get("path"))
        sha = entry.get("sha256")
        if not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha):
            raise ManifestError(f"invalid sha256 for {relative}: {sha!r}")
        if relative in listed:
            raise ManifestError(f"duplicate manifest entry: {relative}")
        listed[relative] = sha

    actual: dict[str, str] = {}
    for path in _iter_files(root):
        relative = path.relative_to(root).as_posix()
        if relative == MANIFEST_NAME:
            continue
        actual[relative] = _sha256(path)

    missing = sorted(set(listed) - set(actual))
    unexpected = sorted(set(actual) - set(listed))
    if missing:
        raise ManifestError("files missing from bundle: " + ", ".join(missing))
    if unexpected:
        raise ManifestError("files not listed in manifest: " + ", ".join(unexpected))
    mismatched = sorted(name for name, sha in listed.items() if actual[name] != sha)
    if mismatched:
        raise ManifestError("SHA-256 mismatch: " + ", ".join(mismatched))
    if launcher not in actual:
        raise ManifestError(f"launcher not present in bundle: {launcher}")
    return manifest


def _parse_component(value: str) -> tuple[str, str]:
    name, sep, version = value.partition("=")
    if not sep or not name or not version:
        raise argparse.ArgumentTypeError(f"expected NAME=VERSION, got {value!r}")
    return name, version


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", required=True, type=Path, help="bundle directory")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="write the manifest")
    mode.add_argument("--verify", action="store_true", help="verify the bundle")
    parser.add_argument("--version", help="portal version (write mode)")
    parser.add_argument("--platform", help="bundle platform label (write mode)")
    parser.add_argument("--launcher", default="run.sh", help="launcher file name")
    parser.add_argument(
        "--component",
        action="append",
        default=[],
        type=_parse_component,
        metavar="NAME=VERSION",
        help="bundled component version (repeatable, write mode)",
    )
    args = parser.parse_args(argv)

    try:
        if args.write:
            if not args.version or not args.platform:
                parser.error("--write requires --version and --platform")
            manifest = build_manifest(
                args.root,
                version=args.version,
                platform=args.platform,
                components=dict(args.component),
                launcher=args.launcher,
            )
            path = write_manifest(args.root, manifest)
            print(
                f"bundle-manifest: wrote {path} "
                f"({len(manifest['files'])} files, version {args.version})"
            )
            return 0
        manifest = verify_manifest(args.root)
        print(
            f"bundle-manifest: OK ({len(manifest['files'])} files, "
            f"version {manifest.get('version')}, platform {manifest.get('platform')})"
        )
        return 0
    except ManifestError as exc:
        print(f"bundle-manifest: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
