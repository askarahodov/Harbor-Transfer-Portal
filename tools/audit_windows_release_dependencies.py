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



def inventory_runtime(runtime: Path, attributed: set[str]) -> tuple[list[dict], list[dict], list[dict]]:
    """Account for every runtime file; file names alone never establish provenance."""
    require(runtime.is_dir() and not runtime.is_symlink(), "invalid runtime root")
    startup: list[dict] = []
    active: list[dict] = []
    unexplained: list[dict] = []
    for path in sorted(runtime.rglob("*")):
        require(not path.is_symlink(), "unexpected runtime symlink")
        if path.is_dir():
            continue
        require(path.is_file(), "unexpected non-regular runtime member")
        rel = path.relative_to(runtime).as_posix()
        suffix = path.suffix.lower()
        hook = suffix in {".pth", "._pth"} or path.name.lower() in {
            "sitecustomize.py", "usercustomize.py",
        }
        with path.open("rb") as stream:
            mz = stream.read(2) == b"MZ"
        sensitive = hook or mz or suffix in PE_SUFFIXES or suffix in {
            ".py", ".pyc", ".pyo", ".pyw", ".cmd", ".bat", ".ps1", ".zip",
        }
        if hook or rel not in attributed:
            record = {"path": rel, "sha256": digest(path)}
            if hook:
                startup.append({**record, "attributed": rel in attributed})
            if rel not in attributed:
                unexplained.append(record)
                if sensitive:
                    active.append(record)
    return startup, active, unexplained


def provenance_blockers(report: dict, expected: dict[str, str]) -> list[str]:
    """An incomplete report is a failure, never an implicit empty result."""
    required_lists = (
        "errors", "upstream_differences", "packages", "unexpected_distributions",
        "startup_hooks", "unattributed_executables_or_scripts", "unattributed_runtime_files",
    )
    blockers = [f"missing_or_invalid:{key}" for key in required_lists
                if not isinstance(report.get(key), list)]
    if blockers:
        return blockers
    if not isinstance(report.get("upstream_matched_count"), int) or report["upstream_matched_count"] <= 0:
        blockers.append("no_upstream_match_evidence")
    for key in ("errors", "upstream_differences", "unexpected_distributions",
                "unattributed_executables_or_scripts", "unattributed_runtime_files"):
        if report[key]:
            blockers.append(key)
    seen: dict[str, str] = {}
    for package in report["packages"]:
        if not isinstance(package, dict) or not isinstance(package.get("name"), str) or not isinstance(package.get("version"), str):
            blockers.append("invalid_package_report")
            continue
        name = normalize(package["name"])
        if name in seen:
            blockers.append(f"duplicate_package_report:{name}")
        seen[name] = package["version"]
        for key in ("differences", "remapped_wheel_members"):
            if not isinstance(package.get(key), list) or package[key]:
                blockers.append(f"{key}:{name}")
    if seen != expected:
        blockers.append("locked_package_report_mismatch")
    if any(not isinstance(hook, dict) or hook.get("attributed") is not True
           for hook in report["startup_hooks"]):
        blockers.append("unattributed_startup_hook")
    return sorted(set(blockers))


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
        all_names: set[str] = set()
        unexpected = []
        for dist in runtime.rglob("*.dist-info"):
            require(dist.is_dir() and not dist.is_symlink(), "invalid distribution directory")
            meta = metadata(dist / "METADATA")
            require(isinstance(meta["Name"], str) and isinstance(meta["Version"], str),
                    "invalid distribution metadata")
            name = normalize(meta["Name"])
            require(name not in all_names, f"duplicate distribution {name}")
            all_names.add(name)
            if name in expected:
                require(meta["Version"] == expected[name], f"installed version mismatch {name}")
                seen[name] = dist
            else:
                # CPython may ship its own distributions (e.g. pip). Accept
                # their identity only by exact upstream attribution, not name.
                # The reverse inventory below must still account for every file.
                if not all((dist / member).relative_to(runtime).as_posix() in attributed
                           for member in ("METADATA", "WHEEL")):
                    unexpected.append({"name": name, "version": meta["Version"],
                                       "path": dist.relative_to(runtime).as_posix()})
        report["unexpected_distributions"] = unexpected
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
        # Forward checks alone miss files added to the released payload.
        startup, active, unexplained = inventory_runtime(runtime, attributed)
        report["startup_hooks"] = startup
        report["unattributed_executables_or_scripts"] = active
        report["unattributed_runtime_files"] = unexplained
        blockers = provenance_blockers(report, expected)
        report["blockers"] = blockers
        report["status"] = "REVIEW_REQUIRED" if blockers else "PROVENANCE_MATCHED"
        require(not blockers, "unresolved runtime provenance; review evidence: " + ", ".join(blockers))
    except Exception as exc:
        report["error"] = str(exc)
        raise
    finally:
        (args.report / "python-provenance.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
