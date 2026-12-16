#!/usr/bin/env python3
"""Build a narrowly patched Helm from a verified upstream Git commit and locked modules.

Shared Docker/Native builder; it never publishes artifacts. No automatic fallback to an upstream
binary, Go toolchain upgrade, mutable ref, or unlocked dependency resolution.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent


def run(args: list[str], cwd: Path, env: dict[str, str], *, capture: bool = False) -> str:
    result = subprocess.run(args, cwd=cwd, env=env, check=True, text=True,
                            stdout=subprocess.PIPE if capture else None)
    return result.stdout.strip() if capture else ""


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def build(target_os: str, arch: str, output: Path) -> None:
    pins = json.loads((ROOT / "pins.json").read_text(encoding="utf-8"))
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    # Do not let a user/workspace Go config alter the compiler or graph.
    env.update(GOTOOLCHAIN="local", GOENV="off", GOWORK="off", GOFLAGS="",
               GOSUMDB="sum.golang.org", GOPROXY="https://proxy.golang.org",
               GOPRIVATE="", GONOSUMDB="", GONOPROXY="", GOINSECURE="",
               CGO_ENABLED="0", GOOS=target_os, GOARCH=arch)
    env.pop("GOEXPERIMENT", None)
    env.pop("GOTOOLDIR", None)
    env.pop("GOROOT", None)
    for name in ("GOAMD64", "GOARM64", "GO386", "GOARM", "GOMIPS", "GOMIPS64"):
        env.pop(name, None)
    with tempfile.TemporaryDirectory(prefix="htp-helm-") as directory:
        source = Path(directory)
        if run(["go", "env", "GOVERSION"], source, env, capture=True) != pins["go_version"]:
            raise RuntimeError(f"Exact Go compiler required: {pins['go_version']}")
        run(["git", "init", "-q"], source, env)
        run(["git", "fetch", "--depth=1", "--no-tags", pins["upstream"],
             f"refs/tags/{pins['tag']}"], source, env)
        if run(["git", "rev-parse", "FETCH_HEAD^{commit}"], source, env, capture=True) != pins["commit"]:
            raise RuntimeError("Upstream release tag no longer matches pinned source commit")
        run(["git", "-c", "core.autocrlf=false", "checkout", "--detach", "-q",
             pins["commit"]], source, env)
        for name in ("go.mod", "go.sum"):
            locked = ROOT / name
            if b"\r" in locked.read_bytes():
                raise RuntimeError(f"{name}: expected canonical LF checkout; check .gitattributes")
            shutil.copyfile(locked, source / name)
        expected = {name: sha256(source / name) for name in ("go.mod", "go.sum")}
        run(["go", "mod", "download"], source, env)
        run(["go", "mod", "verify"], source, env)
        graph = run(["go", "list", "-mod=readonly", "-m", "all"], source, env, capture=True)
        for upgrade in pins["upgrades"]:
            if f"{upgrade['module']} {upgrade['to']}" not in graph.splitlines():
                raise RuntimeError(f"Unexpected resolved dependency: {upgrade['module']}")
        prefix = "helm.sh/helm/v4/internal/version"
        ldflags = (f"-s -w -X {prefix}.version={pins['tag']} "
                   f"-X {prefix}.metadata={pins['build_version'].split('+', 1)[1]} -X {prefix}.gitCommit={pins['commit']} "
                   f"-X {prefix}.gitTreeState=dirty")
        run(["go", "build", "-mod=readonly", "-trimpath", "-buildvcs=false",
             "-ldflags", ldflags, "-o", str(output), "./cmd/helm"], source, env)
        for name, digest in expected.items():
            if sha256(source / name) != digest:
                raise RuntimeError(f"Build changed locked dependency file {name}")
        info = run(["go", "version", "-m", str(output)], source, env, capture=True)
        if pins["go_version"] not in info.splitlines()[0] or not any(
            row.split()[:3] == ["dep", "golang.org/x/net", "v0.64.0"]
            for row in info.splitlines()
        ):
            raise RuntimeError("Compiled binary is missing required security versions")
        print(info)
        provenance = {"source_commit": pins["commit"], "source_tag": pins["tag"],
                      "version": pins["build_version"], "go_version": pins["go_version"],
                      "target": f"{target_os}/{arch}", "sha256": sha256(output),
                      "module_locks": expected, "upgrades": pins["upgrades"]}
        output.with_name(output.name + ".provenance.json").write_text(
            json.dumps(provenance, indent=2) + "\n", encoding="utf-8"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--os", required=True, choices=["linux", "windows"])
    parser.add_argument("--arch", required=True, choices=["amd64", "arm64"])
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    build(args.os, args.arch, args.out)


if __name__ == "__main__":
    main()
