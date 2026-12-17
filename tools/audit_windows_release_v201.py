#!/usr/bin/env python3
"""Read-only forensic checks of the exact published Windows v2.0.1 ZIP.

Use trusted host Python, NEVER the interpreter or scripts in the sample.
Do not start any binary from the archive. Reports contain only paths/hashes.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path, PurePosixPath

ZIP_SHA = "8bde031e17d33ac85c592f639bdc8f7a9f58725186827a057dfc4956c1cbf0d9"
EXE_SHA = "3edd06f383323517b9bb7f4875aa74890d37c7126329c6294e6212efe72dc2c4"
REGCTL_SHA = "70f195ff4923082340738c796880864f66a296e6c5d3296bf743310653ad761f"
ROOT_NAME = "harbor-transfer-portal-native-windows-x86_64"
MAX_BYTES = 2 * 1024**3
MAX_MEMBERS = 100_000
PE_SUFFIXES = {".exe", ".dll", ".pyd", ".sys", ".ocx", ".scr", ".com", ".cpl"}
WINDOWS_RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", re.I)


def require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def safe_parts(name: str) -> tuple[str, ...]:
    require("\\" not in name, "backslash in archive path")
    parts = PurePosixPath(name).parts
    require(bool(parts) and parts[0] == ROOT_NAME, "unexpected ZIP root")
    require(all(p not in {".", ".."} and not p.endswith((" ", "."))
                and not WINDOWS_RESERVED.match(p)
                and not re.search(r'[<>:"|?*\x00-\x1f]', p)
                for p in parts), "unsafe Windows path")
    require(name.rstrip("/") == "/".join(parts), "non-canonical ZIP path")
    return parts


def extract(archive: Path, destination: Path) -> Path:
    destination.mkdir(parents=True, exist_ok=False)
    seen: set[str] = set()
    with zipfile.ZipFile(archive) as bundle:
        members = bundle.infolist()
        require(0 < len(members) <= MAX_MEMBERS, "invalid member count")
        require(sum(m.file_size for m in members) <= MAX_BYTES, "oversize ZIP")
        for member in members:
            parts = safe_parts(member.filename)
            key = "/".join(parts).casefold()
            require(key not in seen, "case-insensitive duplicate ZIP path")
            seen.add(key)
            mode = (member.external_attr >> 16) & 0xFFFF
            require(stat.S_IFMT(mode) in {0, stat.S_IFREG, stat.S_IFDIR},
                    "non-regular ZIP member")
            require(not (member.flag_bits & 1), "encrypted ZIP member")
            path = destination.joinpath(*parts)
            if member.is_dir():
                path.mkdir(parents=True, exist_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(member) as source, path.open("xb") as target:
                    shutil.copyfileobj(source, target, 1024**2)
                require(path.stat().st_size == member.file_size, "member size mismatch")
    return destination / ROOT_NAME


def source_parity(root: Path, source: Path) -> int:
    pairs = {
        "run.cmd": "deploy/native/launcher/run.cmd",
        "bundle_manifest.py": "deploy/native/bundle_manifest.py",
        "app/portal_main.py": "deploy/native/portal_main.py",
        "app/alembic.ini": "backend/alembic.ini",
        "app/pyproject.toml": "backend/pyproject.toml",
        "app/requirements-runtime.lock": "backend/requirements-runtime.lock",
    }
    for packaged, tracked in (("app/app", "backend/app"), ("app/alembic", "backend/alembic")):
        expected = {
            p.relative_to(source / tracked).as_posix()
            for p in (source / tracked).rglob("*")
            if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
        }
        actual = {
            p.relative_to(root / packaged).as_posix()
            for p in (root / packaged).rglob("*") if p.is_file()
        }
        require(actual == expected, f"source file set mismatch: {packaged}")
        pairs.update({f"{packaged}/{p}": f"{tracked}/{p}" for p in expected})
    for packaged, tracked in pairs.items():
        a = (root / packaged).read_bytes()
        b = (source / tracked).read_bytes()
        if Path(packaged).suffix.lower() in {".py", ".cmd", ".ini", ".toml", ".lock", ".md", ".json", ".txt"}:
            a, b = a.replace(b"\r\n", b"\n"), b.replace(b"\r\n", b"\n")
        require(a == b, f"source mismatch: {packaged}")
    return len(pairs)


def upstream_runtime(root: Path, upstream: Path, source: Path) -> int:
    pins = json.loads((source / "deploy/native/runtime-pins.json").read_text(encoding="utf-8"))
    require(digest(upstream) == pins["platforms"]["windows-x86_64"]["sha256"],
            "upstream CPython archive pin mismatch")
    count = 0
    with tarfile.open(upstream, "r:gz") as archive:
        for member in archive:
            parts = PurePosixPath(member.name).parts
            if not member.isfile() or not parts or parts[0] != "python":
                continue
            if PurePosixPath(member.name).suffix.lower() not in PE_SUFFIXES:
                continue
            require(".." not in parts, "invalid upstream runtime member")
            expected = archive.extractfile(member)
            require(expected is not None, "cannot read runtime member")
            with expected:
                sha = hashlib.file_digest(expected, "sha256").hexdigest()
            actual = root / "python/runtime" / Path(*parts[1:])
            require(actual.is_file() and digest(actual) == sha,
                    f"upstream PE mismatch: {member.name}")
            count += 1
    require(count > 0, "no upstream PE files compared")
    return count


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("archive", "installer", "source", "dest", "report", "upstream"):
        parser.add_argument("--" + key, type=Path, required=True)
    args = parser.parse_args()
    args.report.mkdir(parents=True, exist_ok=True)
    report: dict = {"status": "FAILED", "archive": args.archive.name}
    try:
        require(digest(args.archive) == ZIP_SHA, "published ZIP digest mismatch")
        require(digest(args.installer) == EXE_SHA, "published installer digest mismatch")
        root = extract(args.archive, args.dest)
        manifest = json.loads((root / "bundle-manifest.json").read_text(encoding="utf-8"))
        require(manifest["version"] == "2.0.1" and manifest["platform"] == "windows-x86_64",
                "manifest identity mismatch")
        # Run the verifier from the immutable trusted checkout, NOT the sample.
        subprocess.run([sys.executable, str(args.source / "deploy/native/bundle_manifest.py"),
                        "--verify", "--root", str(root)], check=True)
        inventory = []
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            with path.open("rb") as stream:
                mz = stream.read(2) == b"MZ"
            if mz or path.suffix.lower() in PE_SUFFIXES:
                inventory.append({"path": path.relative_to(root).as_posix(),
                                  "size": path.stat().st_size, "sha256": digest(path), "mz": mz})
        (args.report / "pe-inventory.json").write_text(json.dumps(inventory, indent=2), encoding="utf-8")
        require(digest(root / "bin/regctl.exe") == REGCTL_SHA, "regctl upstream pin mismatch")
        subprocess.run([sys.executable, str(args.source / "deploy/native/helm-security/verify.py"),
                        "--binary", str(root / "bin/helm.exe"), "--target", "windows/amd64"], check=True)
        report.update({"source_files_matched": source_parity(root, args.source),
                       "upstream_cpython_pe_matched": upstream_runtime(root, args.upstream, args.source),
                       "pe_count": len(inventory), "zip_sha256": ZIP_SHA,
                       "installer_sha256": EXE_SHA, "status": "STATIC_CHECKS_PASSED"})
    except Exception as exc:
        report["error"] = str(exc)
        raise
    finally:
        (args.report / "static-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
