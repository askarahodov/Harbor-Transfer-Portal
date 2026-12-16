#!/usr/bin/env python3
"""Compare the released Windows Python payload with official package bytes.

Never import, execute or install anything from the suspect archive or wheels.
PyPI is consulted only for public locked dependency versions and wheel hashes.
This is provenance evidence, not an assurance that upstream code is harmless.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import email.parser
import hashlib
import json
import re
import tarfile
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

from audit_windows_release_v201 import ROOT_NAME, PE_SUFFIXES, digest, require

MAX_WHEEL = 128 * 1024**2
PYPI = "https://pypi.org/pypi/"
UPSTREAM_HOSTS = {"pypi.org", "files.pythonhosted.org"}


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def fetch(url: str, limit: int) -> bytes:
    parsed = urllib.parse.urlsplit(url)
    require(parsed.scheme == "https" and parsed.hostname in UPSTREAM_HOSTS,
            "unexpected upstream host")
    with urllib.request.urlopen(url, timeout=60) as response:
        final = urllib.parse.urlsplit(response.geturl())
        require(final.scheme == "https" and final.hostname in UPSTREAM_HOSTS,
                "unexpected upstream redirect")
        data = response.read(limit + 1)
    require(len(data) <= limit, "upstream response too large")
    return data


def wheel_tags(filename: str) -> set[str]:
    parts = filename.removesuffix(".whl").rsplit("-", 3)
    if len(parts) != 4:
        return set()
    _, python, abi, platform = parts
    return {f"{p}-{a}-{t}" for p in python.split(".")
            for a in abi.split(".") for t in platform.split(".")}


def metadata(path: Path):
    return email.parser.BytesParser().parsebytes(path.read_bytes())


def wheel_member_path(member: str, site: Path) -> Path | None:
    parts = PurePosixPath(member).parts
    require(bool(parts) and not member.startswith("/") and "\\" not in member
            and ".." not in parts, "invalid upstream wheel member")
    if len(parts) > 2 and parts[0].endswith(".data"):
        if parts[1] not in {"purelib", "platlib"}:
            return None  # pip may rewrite scripts, headers or data destinations
        parts = parts[2:]
    return site.joinpath(*parts)


def inspect_package(dist: Path, cache: Path) -> dict:
    name = metadata(dist / "METADATA")["Name"]
    version = metadata(dist / "METADATA")["Version"]
    require(isinstance(name, str) and isinstance(version, str), "invalid distribution metadata")
    tags = set(metadata(dist / "WHEEL").get_all("Tag", []))
    require(bool(tags), f"missing installed wheel tags: {name}")
    url = PYPI + urllib.parse.quote(name, safe="") + "/" + urllib.parse.quote(version, safe="") + "/json"
    release = json.loads(fetch(url, 8 * 1024**2))
    candidates = [v for v in release["urls"] if v["filename"].endswith(".whl")
                  and wheel_tags(v["filename"]) & tags]
    require(bool(candidates), f"no matching official PyPI wheel: {name}=={version}")
    candidates.sort(key=lambda v: v["filename"])
    attempts = []
    for candidate in candidates:
        filename = candidate["filename"]
        require(PurePosixPath(filename).name == filename, "invalid wheel filename")
        data = fetch(candidate["url"], MAX_WHEEL)
        expected = candidate["digests"]["sha256"]
        require(hashlib.sha256(data).hexdigest() == expected, f"PyPI wheel hash mismatch: {filename}")
        archive = cache / filename
        archive.write_bytes(data)
        matched: list[str] = []
        differences: list[dict] = []
        remapped: list[str] = []
        try:
            with zipfile.ZipFile(archive) as wheel:
                require(sum(v.file_size for v in wheel.infolist()) <= 512 * 1024**2,
                        "oversize wheel expansion")
                for member in wheel.infolist():
                    if member.is_dir() or member.filename.endswith(".dist-info/RECORD"):
                        continue
                    target = wheel_member_path(member.filename, dist.parent)
                    if target is None:
                        remapped.append(member.filename)
                        continue
                    # Hash upstream bytes, and never extract upstream files.
                    with wheel.open(member) as stream:
                        sha = hashlib.file_digest(stream, "sha256").hexdigest()
                    relative = target.relative_to(dist.parent).as_posix()
                    if not target.is_file() or digest(target) != sha:
                        differences.append({"file": relative, "reason": "missing_or_different"})
                    else:
                        matched.append(relative)
        finally:
            archive.unlink(missing_ok=True)
        result = {"name": name, "version": version, "wheel": filename,
                  "wheel_sha256": expected, "matched": matched,
                  "differences": differences, "remapped_wheel_members": remapped}
        if not differences:
            return result
        attempts.append(result)
    return min(attempts, key=lambda x: len(x["differences"]))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("extracted", "upstream", "source", "report", "cache"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    args.report.mkdir(parents=True, exist_ok=True)
    args.cache.mkdir(parents=True, exist_ok=False)
    root = args.extracted / ROOT_NAME
    runtime = root / "python/runtime"
    report: dict = {"status": "FAILED", "packages": [], "errors": []}
    attributed: set[str] = set()
    try:
        # Identify all files that are still identical to the official CPython archive.
        pins = json.loads((args.source / "deploy/native/runtime-pins.json").read_text())
        require(digest(args.upstream) == pins["platforms"]["windows-x86_64"]["sha256"],
                "upstream CPython archive digest mismatch")
        upstream_diffs = []
        with tarfile.open(args.upstream, "r:gz") as archive:
            for member in archive:
                parts = PurePosixPath(member.name).parts
                if not member.isfile() or not parts or parts[0] != "python":
                    continue
                require(".." not in parts, "unsafe upstream member")
                path = runtime.joinpath(*parts[1:])
                with archive.extractfile(member) as stream:
                    sha = hashlib.file_digest(stream, "sha256").hexdigest()
                relative = path.relative_to(runtime).as_posix()
                if path.is_file() and digest(path) == sha:
                    attributed.add(relative)
                else:
                    upstream_diffs.append(relative)
        report["upstream_matched_count"] = len(attributed)
        report["upstream_differences"] = upstream_diffs
        expected = dict(
            (normalize(name), version) for name, version in (
                line.strip().split("==", 1) for line in
                (args.source / "backend/requirements-runtime.lock").read_text().splitlines()
                if line.strip() and not line.startswith("#")
            ) if normalize(name) != "uvloop"
        )
        seen: dict[str, Path] = {}
        for dist in runtime.rglob("*.dist-info"):
            if not dist.is_dir():
                continue
            meta = metadata(dist / "METADATA")
            name = normalize(meta["Name"])
            if name in expected:
                require(name not in seen, f"duplicate locked distribution {name}")
                require(meta["Version"] == expected[name], f"installed version mismatch {name}")
                seen[name] = dist
        missing = sorted(set(expected) - set(seen))
        require(not missing, f"missing locked distributions: {missing}")
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futures = {pool.submit(inspect_package, d, args.cache): (name, d)
                       for name, d in seen.items()}
            for future in concurrent.futures.as_completed(futures):
                name, dist = futures[future]
                try:
                    result = future.result()
                    for match in result.pop("matched"):
                        attributed.add((dist.parent / match).relative_to(runtime).as_posix())
                    report["packages"].append(result)
                    print(f"{name}: {result['wheel']}; differences={len(result['differences'])}", flush=True)
                except Exception as exc:
                    report["errors"].append({"package": name, "error": str(exc)})
        report["packages"].sort(key=lambda x: x["name"].lower())
        # Unattributed PE/startup code is not silently allowed. Generated
        # entrypoint launchers, .pth and customizations need explicit review too.
        startup = []
        unexplained = []
        for path in sorted(runtime.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(runtime).as_posix()
            with path.open("rb") as stream:
                mz = stream.read(2) == b"MZ"
            sensitive = (mz or path.suffix.lower() in PE_SUFFIXES
                         or path.suffix.lower() in {".pth", "._pth", ".cmd", ".bat", ".ps1", ".pyw"}
                         or path.name.lower() in {"sitecustomize.py", "usercustomize.py"})
            if path.suffix.lower() in {".pth", "._pth"} or path.name.lower() in {"sitecustomize.py", "usercustomize.py"}:
                startup.append({"path": rel, "sha256": digest(path), "attributed": rel in attributed})
            if sensitive and rel not in attributed:
                unexplained.append({"path": rel, "sha256": digest(path)})
        report["startup_hooks"] = startup
        report["unattributed_executables_or_scripts"] = unexplained
        report["status"] = "REVIEW_REQUIRED" if (report["errors"] or unexplained
                            or any(p["differences"] for p in report["packages"])) else "PROVENANCE_MATCHED"
        require(report["status"] == "PROVENANCE_MATCHED",
                "wheel mismatch, upstream lookup failure or unattributed active content; review evidence")
    except Exception as exc:
        report["error"] = str(exc)
        raise
    finally:
        (args.report / "python-provenance.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
