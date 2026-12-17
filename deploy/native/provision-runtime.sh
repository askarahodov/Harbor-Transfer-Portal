#!/bin/sh
# Provision the autonomous CPython runtime for the Native Edition bundle.
#
# The portable bundle must NOT embed a virtualenv: a venv's pyvenv.cfg points
# at the interpreter of the machine that created it, so the artifact would stop
# working on any other host. Instead this script provisions a self-contained
# CPython from python-build-standalone (astral-sh), pinned in
# deploy/native/runtime-pins.json (release tag, exact asset name, SHA-256).
#
# Both native-qualification.yml and release-native.yml call this single script,
# so there is exactly one implementation of "get a real embedded Python".
#
# Usage:
#   deploy/native/provision-runtime.sh --platform linux-x86_64|windows-x86_64 \
#                                      --out DIR \
#                                      [--pins deploy/native/runtime-pins.json] \
#                                      [--requirements backend/requirements-runtime.lock] \
#                                      [--download] [--cache-dir DIR]
#
# --download downloads the pinned asset (through HTTPS_PROXY/HTTP_PROXY if set)
# and verifies its SHA-256 BEFORE extraction. Without --download the asset must
# already be present in --cache-dir (offline/air-gapped build host).
#
# Extraction is safe: absolute paths, ".." traversal and symlinks are rejected
# before anything is written. The runtime lands directly in --out (the layout
# the launcher expects: <out>/bin/python3.12 or <out>/python.exe).
#
# When --requirements is given, runtime wheels are installed into the embedded
# interpreter's own site-packages, so the result needs no system Python.
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)

PLATFORM=
OUT=
PINS="$ROOT/deploy/native/runtime-pins.json"
REQUIREMENTS=
DOWNLOAD=0
CACHE_DIR=

fail() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 2
}

usage() {
  sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//'
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --platform) [ "$#" -ge 2 ] || fail '--platform needs a value'; PLATFORM=$2; shift 2 ;;
    --out) [ "$#" -ge 2 ] || fail '--out needs a value'; OUT=$2; shift 2 ;;
    --pins) [ "$#" -ge 2 ] || fail '--pins needs a value'; PINS=$2; shift 2 ;;
    --requirements) [ "$#" -ge 2 ] || fail '--requirements needs a value'; REQUIREMENTS=$2; shift 2 ;;
    --cache-dir) [ "$#" -ge 2 ] || fail '--cache-dir needs a value'; CACHE_DIR=$2; shift 2 ;;
    --download) DOWNLOAD=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) fail "unknown argument: $1" ;;
  esac
done

[ -n "$PLATFORM" ] || fail '--platform is required (linux-x86_64|windows-x86_64)'
[ -n "$OUT" ] || fail '--out is required'
[ -f "$PINS" ] || fail "runtime pins not found: $PINS"
command -v python3 >/dev/null 2>&1 || fail 'python3 (build host, to read pins) is required'

# Read the single source of truth for the pins. This is the only place that
# decides which CPython asset is used; the SHA-256 is mandatory and well-formed.
PIN_LINE=$(python3 - "$PINS" "$PLATFORM" <<'PY_PINS'
import json, re, sys
pins_path, platform = sys.argv[1], sys.argv[2]
data = json.loads(open(pins_path, encoding="utf-8").read())
platforms = data.get("platforms")
if not isinstance(platforms, dict) or platform not in platforms:
    raise SystemExit(f"platform {platform!r} is not pinned in {pins_path}")
entry = platforms[platform]
asset = entry.get("asset")
url = entry.get("url")
digest = entry.get("sha256", "")
interpreter = entry.get("interpreter")
if not asset or not url or not interpreter:
    raise SystemExit(f"platform {platform!r} pin is incomplete (asset/url/interpreter)")
if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
    raise SystemExit(f"platform {platform!r} sha256 is not 64 lowercase hex chars")
if not asset.endswith(".tar.gz"):
    raise SystemExit(f"platform {platform!r} asset must be a .tar.gz")
print("\t".join((data["release"], asset, url, digest, interpreter)))
PY_PINS
) || fail "cannot read runtime pins for $PLATFORM"
IFS=$(printf '\t')
# shellcheck disable=SC2086
set -- $PIN_LINE
unset IFS
RELEASE=$1
ASSET=$2
URL=$3
SHA=$4
INTERPRETER=$5

# Build cache is not part of the installed runtime. Keep it separate even
# for a caller-supplied path, resolving aliases before any download or write.
[ -n "$CACHE_DIR" ] || CACHE_DIR="${OUT%/}.runtime-cache"
python3 - "$OUT" "$CACHE_DIR" <<'PY_CACHE'
from pathlib import Path
import sys

out, cache = (Path(arg).resolve() for arg in sys.argv[1:])
if out == cache or out in cache.parents or cache in out.parents:
    raise SystemExit("ERROR: runtime and build cache must be disjoint directories")
legacy = out / ".runtime-cache"
if legacy.exists() or legacy.is_symlink():
    raise SystemExit("ERROR: legacy build cache inside runtime; provision into a clean --out")
PY_CACHE
mkdir -p "$CACHE_DIR"
ARCHIVE="$CACHE_DIR/$ASSET"

if [ "$DOWNLOAD" = 1 ]; then
  command -v curl >/dev/null 2>&1 || fail 'curl is required for --download'
  printf '==> downloading %s (release %s)\n' "$ASSET" "$RELEASE"
  curl -fL --retry 3 --retry-delay 2 -o "$ARCHIVE.part" "$URL"
  [ -s "$ARCHIVE.part" ] || fail "download failed or empty: $URL"
  # Keep the existing Windows-compatible write sequence within the build cache.
  cat "$ARCHIVE.part" > "$ARCHIVE"
  rm -f "$ARCHIVE.part"
elif [ ! -f "$ARCHIVE" ]; then
  fail "runtime archive not found: $ARCHIVE (pass --download or pre-seed --cache-dir)"
fi

# Verify the digest BEFORE anything is extracted: a tampered archive must never
# reach the filesystem. Compute it with Python so platform-specific sha256sum
# output quirks (Git Bash "*file" suffix, CRLF) cannot corrupt the comparison.
ACTUAL=$(python3 - "$ARCHIVE" <<'PY_DIGEST'
import hashlib, sys
digest = hashlib.sha256()
with open(sys.argv[1], "rb") as handle:
    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
        digest.update(chunk)
print(digest.hexdigest())
PY_DIGEST
)
[ -n "$ACTUAL" ] || fail "cannot compute SHA-256 for $ASSET"
[ "$ACTUAL" = "$SHA" ] || fail "SHA-256 mismatch for $ASSET: expected $SHA, got $ACTUAL"
printf '==> verified %s sha256 %s\n' "$ASSET" "$SHA"

mkdir -p "$OUT"
# Safe extraction: reject absolute members, ".." traversal, symlinks/hardlinks
# and device files. python-build-standalone ships only the "python/" tree.
python3 - "$ARCHIVE" "$OUT" <<'PY_UNPACK'
import pathlib, sys, tarfile
archive, destination = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]).resolve()
with tarfile.open(archive, "r:gz") as bundle:
    for member in bundle.getmembers():
        name = member.name
        target = (destination / name).resolve()
        if target != destination and destination not in target.parents:
            raise SystemExit(f"unsafe tar member (traversal): {name}")
        if name.startswith("/") or ".." in pathlib.PurePosixPath(name).parts:
            raise SystemExit(f"unsafe tar member (absolute/parent): {name}")
        if member.islnk():
            raise SystemExit(f"hard link not allowed: {name}")
        if member.issym():
            # Relative symlinks whose target stays inside the extraction root are
            # part of the upstream layout (e.g. python/bin/python -> python3.12);
            # an absolute or escaping link could point at the build host.
            link_target = (target.parent / member.linkname).resolve()
            if link_target != destination and destination not in link_target.parents:
                raise SystemExit(f"symlink escapes the runtime root: {name} -> {member.linkname}")
            continue
        if not (member.isfile() or member.isdir()):
            raise SystemExit(f"unsupported tar member type: {name}")
    bundle.extractall(destination, filter="data")
PY_UNPACK

# python-build-standalone install_only layout is "python/<bin>"; move it up so
# the bundle layout matches what the launcher and build-portable.sh expect.
if [ -d "$OUT/python" ] && [ ! -e "$OUT/bin/python3.12" ] && [ ! -e "$OUT/python.exe" ]; then
  mv "$OUT/python" "$OUT/.runtime-moved"
  mv "$OUT/.runtime-moved"/* "$OUT"/ 2>/dev/null || true
  mv "$OUT/.runtime-moved"/.[!.]* "$OUT"/ 2>/dev/null || true
  rmdir "$OUT/.runtime-moved" 2>/dev/null || true
fi

RUNTIME_PY="$OUT/$INTERPRETER"
[ -f "$RUNTIME_PY" ] || fail "provisioned runtime missing interpreter: $RUNTIME_PY"
# A virtualenv is not autonomous; this runtime must not contain pyvenv.cfg.
if find "$OUT" -name pyvenv.cfg -print -quit | grep -q .; then
  fail 'provisioned runtime contains pyvenv.cfg (virtualenv, not autonomous)'
fi

if [ "$PLATFORM" != windows-x86_64 ]; then
  chmod 0755 "$RUNTIME_PY"
fi

# Prove the interpreter runs on the build host (each job provisions the runtime
# for its own OS, so the interpreter is executable here).
printf '==> interpreter: '
"$RUNTIME_PY" -c 'import sys; print(sys.executable, sys.version.split()[0])' \
  || fail "provisioned interpreter does not run: $RUNTIME_PY"

if [ -n "$REQUIREMENTS" ]; then
  [ -f "$REQUIREMENTS" ] || fail "requirements file not found: $REQUIREMENTS"
  SITE_TARGET=$("$RUNTIME_PY" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
  # uvloop is Linux/macOS-only. On Windows, filter it out of the lockfile so the
  # same lockfile can provision a valid Windows runtime.
  REQS_EFFECTIVE=$REQUIREMENTS
  if [ "$PLATFORM" = windows-x86_64 ] && grep -qi '^uvloop' "$REQUIREMENTS"; then
    REQS_EFFECTIVE="$CACHE_DIR/requirements-$PLATFORM.txt"
    grep -vi '^uvloop' "$REQUIREMENTS" > "$REQS_EFFECTIVE"
  fi
  "$RUNTIME_PY" -m pip install --quiet --no-cache-dir --target "$SITE_TARGET" \
    --only-binary=:all: --no-deps -r "$REQS_EFFECTIVE" \
    || fail "pip install of runtime requirements failed for $PLATFORM"
  "$RUNTIME_PY" -c 'import fastapi, uvicorn' >/dev/null \
    || fail 'embedded runtime cannot import fastapi/uvicorn after installing requirements'
  printf '==> installed runtime requirements into %s\n' "$SITE_TARGET"
fi

printf 'OK: autonomous runtime %s (%s) at %s\n' "$RELEASE" "$PLATFORM" "$OUT"
