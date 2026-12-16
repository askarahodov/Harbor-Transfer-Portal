#!/usr/bin/env python3
"""Bind actual patched Helm bytes to source/module provenance."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import tarfile
import zipfile

ROOT = Path(__file__).resolve().parent


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify(binary: Path, target: str) -> None:
    pins = json.loads((ROOT / "pins.json").read_text(encoding="utf-8"))
    provenance = json.loads(binary.with_name(binary.name + ".provenance.json").read_text(encoding="utf-8"))
    expected = {
        "source_commit": pins["commit"],
        "source_tag": pins["tag"],
        "version": pins["build_version"],
        "go_version": pins["go_version"],
        "target": target,
        "sha256": digest(binary),
        "module_locks": {name: digest(ROOT / name) for name in ("go.mod", "go.sum")},
        "upgrades": pins["upgrades"],
    }
    if provenance != expected:
        mismatches = sorted(
            key for key in expected.keys() | provenance.keys()
            if key not in expected or key not in provenance or expected[key] != provenance[key]
        )
        raise ValueError(f"{binary}: invalid or mismatched Helm provenance fields: {mismatches}")
    print(f"Verified Helm {target}: {expected['sha256']}")


def extract_portables(dist: Path, out: Path) -> None:
    """Extract only the expected regular binary and provenance, never archive paths."""
    for pattern, target, binary_name in (
        ("*.tar.gz", "linux/amd64", "helm"),
        ("*.zip", "windows/amd64", "helm.exe"),
    ):
        archives = list(dist.glob(pattern))
        if len(archives) != 1:
            raise ValueError(f"Expected exactly one {target} portable archive")
        directory = out / target.replace("/", "-")
        directory.mkdir(parents=True, exist_ok=False)
        suffixes = (binary_name, binary_name + ".provenance.json")
        archive = archives[0]
        if pattern == "*.zip":
            with zipfile.ZipFile(archive) as bundle:
                for name in suffixes:
                    members = [m for m in bundle.infolist() if m.filename.endswith("/bin/" + name)]
                    if len(members) != 1 or members[0].is_dir() or not 0 < members[0].file_size <= (128 << 20):
                        raise ValueError(f"Invalid member {name} in {archive}")
                    if (members[0].external_attr >> 16) & 0o170000 == 0o120000:
                        raise ValueError("Symlink in ZIP")
                    with bundle.open(members[0]) as source, (directory / name).open("xb") as dest:
                        shutil.copyfileobj(source, dest)
        else:
            with tarfile.open(archive, "r:gz") as bundle:
                for name in suffixes:
                    members = [m for m in bundle.getmembers() if m.name.endswith("/bin/" + name)]
                    if len(members) != 1 or not members[0].isfile() or not 0 < members[0].size <= (128 << 20):
                        raise ValueError(f"Invalid member {name} in {archive}")
                    with bundle.extractfile(members[0]) as source, (directory / name).open("xb") as dest:
                        shutil.copyfileobj(source, dest)
        verify(directory / binary_name, target)
        # Trivy must inspect the extracted Go executable, not skip a regular
        # non-executable file. chmod changes permissions, never payload bytes.
        (directory / binary_name).chmod(0o755)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--target")
    parser.add_argument("--dist", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.binary and args.target and not args.dist and not args.out:
        verify(args.binary, args.target)
    elif args.dist and args.out and not args.binary and not args.target:
        extract_portables(args.dist, args.out)
    else:
        parser.error("Use --binary/--target or --dist/--out")


if __name__ == "__main__":
    main()
