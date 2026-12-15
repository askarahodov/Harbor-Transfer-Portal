#!/bin/sh
# Build the Native Edition portable bundle (ADR-010 §4, issues #645/#646).
#
# The result is a self-contained directory (and, optionally, a .zip / .tar.gz)
# that runs the Harbor Transfer Portal without Docker, WSL, Nginx, admin rights
# or a system Python. It contains:
#
#   python/          embedded CPython runtime (python-build-standalone, pinned
#                    in deploy/native/runtime-pins.json) + backend wheels
#   app/             backend package, alembic, portal_main.py, frontend/
#   bin/             regctl and helm (pinned versions/SHA from
#                    tools/native_tooling_manifest.py + backend/Dockerfile)
#   data/            writable data dir created next to the launcher at runtime
#   run.sh | run.cmd launcher (no install step)
#   VERSION, bundle-manifest.json
#
# The bundle is the PRIMARY Windows artifact: a portable directory/ZIP that
# runs from any location without installation. The EXE wrapper and RPM/DEB
# recipes under deploy/native/optional/ are OPTIONAL and are not built here.
#
# Usage:
#   deploy/native/build-portable.sh [--platform linux-x86_64|windows-x86_64]
#                                   [--out DIR]
#                                   [--python-runtime-dir DIR | --download-runtime]
#                                   [--runtime-pins FILE] [--runtime-cache DIR]
#                                   [--skip-frontend] [--archive zip|tar.gz]
#                                   [--download] [--allow-network]
#
# Defaults: platform linux-x86_64, out=dist/native, no archive.
#
# Embedded runtime (mandatory). The bundle embeds a self-contained CPython from
# python-build-standalone, pinned by deploy/native/runtime-pins.json (release,
# exact asset, SHA-256). Supply it one of two ways:
#   --python-runtime-dir DIR   a ready, already-extracted CPython runtime tree
#                              (produced by deploy/native/provision-runtime.sh)
#   --download-runtime         provision it with deploy/native/provision-runtime.sh
#                              (download + SHA-256 verify + safe extract)
# A virtualenv is NOT autonomous (pyvenv.cfg points at the build host), so a
# runtime directory containing pyvenv.cfg is rejected with an explanation.
# There is no --skip-runtime: a bundle without a real runtime is not a
# deliverable.
#
# Windows artifacts are NOT built or tested on a Linux CI host: there is no
# Windows/Wine toolchain. Use --platform windows-x86_64 to lay out the tree
# (launcher + pinned tool slots) and copy it to a clean Windows host for the
# actual build/run; see docs/native-portable-bundle.md.
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)

PLATFORM=linux-x86_64
OUT_DIR="$ROOT/dist/native"
SKIP_FRONTEND=0
ARCHIVE=
DOWNLOAD=0
ALLOW_NETWORK=0
PYTHON_VERSION=3.12
PYTHON_RUNTIME_DIR=
DOWNLOAD_RUNTIME=0
RUNTIME_PINS="$ROOT/deploy/native/runtime-pins.json"
RUNTIME_CACHE=
HELM_VERSION=
HELM_SHA_AMD64=
REGCTL_VERSION=
REGCTL_SHA_LINUX=
REGCTL_SHA_WINDOWS=

fail() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 2
}

usage() {
  sed -n '2,45p' "$0" | sed 's/^# \{0,1\}//'
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --platform) [ "$#" -ge 2 ] || fail '--platform needs a value'; PLATFORM=$2; shift 2 ;;
    --out) [ "$#" -ge 2 ] || fail '--out needs a value'; OUT_DIR=$2; shift 2 ;;
    --skip-runtime) fail '--skip-runtime is not supported: the portable bundle requires an embedded CPython runtime (use --python-runtime-dir or --download-runtime)' ;;
    --skip-frontend) SKIP_FRONTEND=1; shift ;;
    --archive) [ "$#" -ge 2 ] || fail '--archive needs a value'; ARCHIVE=$2; shift 2 ;;
    --download) DOWNLOAD=1; shift ;;
    --allow-network) ALLOW_NETWORK=1; shift ;;
    --python-runtime-dir) [ "$#" -ge 2 ] || fail '--python-runtime-dir needs a value'; PYTHON_RUNTIME_DIR=$2; shift 2 ;;
    --python-runtime) [ "$#" -ge 2 ] || fail '--python-runtime is not supported; use --python-runtime-dir'; PYTHON_RUNTIME_DIR=$2; shift 2 ;;
    --download-runtime) DOWNLOAD_RUNTIME=1; shift ;;
    --runtime-pins) [ "$#" -ge 2 ] || fail '--runtime-pins needs a value'; RUNTIME_PINS=$2; shift 2 ;;
    --runtime-cache) [ "$#" -ge 2 ] || fail '--runtime-cache needs a value'; RUNTIME_CACHE=$2; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) fail "unknown argument: $1" ;;
  esac
done

if [ "$DOWNLOAD_RUNTIME" = 1 ] && [ -n "$PYTHON_RUNTIME_DIR" ]; then
  fail '--download-runtime and --python-runtime-dir are mutually exclusive'
fi

case "$PLATFORM" in
  linux-x86_64) LAUNCHER=run.sh ;;
  windows-x86_64) LAUNCHER=run.cmd ;;
  *) fail "unsupported platform: $PLATFORM (linux-x86_64|windows-x86_64)" ;;
esac
case "$ARCHIVE" in
  ''|zip|tar.gz) ;;
  *) fail "--archive must be zip or tar.gz" ;;
esac
if [ "$ARCHIVE" = zip ] && ! command -v zip >/dev/null 2>&1 && ! command -v python3 >/dev/null 2>&1; then
  fail 'zip or python3 is required for --archive zip'
fi

command -v sha256sum >/dev/null 2>&1 || fail 'sha256sum is required'
command -v python3 >/dev/null 2>&1 || fail 'python3 (build host) is required'

VERSION=$(sed -n 's/^__version__ = "\([A-Za-z0-9._-][A-Za-z0-9._-]*\)"$/\1/p' "$ROOT/backend/app/__init__.py")
[ -n "$VERSION" ] || fail 'cannot determine version from backend/app/__init__.py'

# Tool pins: the Dockerfile is the source of truth for Helm; regctl pins live in
# tools/native_tooling_manifest.py (verified by tools/native_tooling_manifest.py).
HELM_VERSION=$(awk -F= '/^ARG HELM_VERSION=/{print $2; exit}' "$ROOT/backend/Dockerfile")
HELM_SHA_AMD64=$(awk -F= '/^ARG HELM_SHA256_AMD64=/{print $2; exit}' "$ROOT/backend/Dockerfile")
HELM_SHA_WINDOWS=$(awk -F= '/^ARG HELM_SHA256_WINDOWS_AMD64=/{print $2; exit}' "$ROOT/backend/Dockerfile")
REGCTL_VERSION=$(sed -n 's/^REGCTL_VERSION = "\(.*\)"$/\1/p' "$ROOT/tools/native_tooling_manifest.py")
REGCTL_SHA_LINUX=$(sed -n 's/^ *("linux", "amd64"): "\([0-9a-f]\{64\}\)",$/\1/p' "$ROOT/tools/native_tooling_manifest.py")
REGCTL_SHA_WINDOWS=$(sed -n 's/^ *("windows", "amd64"): "\([0-9a-f]\{64\}\)",$/\1/p' "$ROOT/tools/native_tooling_manifest.py")
[ -n "$HELM_VERSION" ] && [ -n "$HELM_SHA_AMD64" ] && [ -n "$HELM_SHA_WINDOWS" ] \
  || fail 'cannot read Helm pins from backend/Dockerfile'
[ -n "$REGCTL_VERSION" ] && [ -n "$REGCTL_SHA_LINUX" ] && [ -n "$REGCTL_SHA_WINDOWS" ] \
  || fail 'cannot read regctl pins from tools/native_tooling_manifest.py'

STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT HUP INT TERM

BUNDLE="$STAGE/harbor-transfer-portal-native-$PLATFORM"
mkdir -p "$BUNDLE/app" "$BUNDLE/bin" "$BUNDLE/data"

printf '==> bundle %s version %s (%s)\n' "$PLATFORM" "$VERSION" "$BUNDLE"

# --- backend sources ---------------------------------------------------------
cp -R "$ROOT/backend/app" "$BUNDLE/app/app"
cp "$ROOT/backend/alembic.ini" "$BUNDLE/app/alembic.ini"
cp -R "$ROOT/backend/alembic" "$BUNDLE/app/alembic"
cp "$ROOT/backend/pyproject.toml" "$BUNDLE/app/pyproject.toml"
cp "$ROOT/backend/requirements-runtime.lock" "$BUNDLE/app/requirements-runtime.lock"
cp "$ROOT/deploy/native/portal_main.py" "$BUNDLE/app/portal_main.py"
cp "$ROOT/deploy/native/bundle_manifest.py" "$BUNDLE/bundle_manifest.py"
find "$BUNDLE/app" -name '__pycache__' -type d -prune -exec rm -rf {} +
find "$BUNDLE/app" -name '*.pyc' -delete

# --- frontend static tree ----------------------------------------------------
mkdir -p "$BUNDLE/app/frontend"
if [ "$SKIP_FRONTEND" = 1 ]; then
  FRONTEND_STATUS=skipped
  printf 'placeholder: run "npm run build" in frontend/ and copy dist/ here\n' \
    > "$BUNDLE/app/frontend/PLACEHOLDER.txt"
elif [ -f "$ROOT/frontend/dist/index.html" ]; then
  FRONTEND_STATUS=present
  cp -R "$ROOT/frontend/dist/." "$BUNDLE/app/frontend/"
else
  fail 'frontend/dist/index.html not found; run "cd frontend && npm run build" first (or --skip-frontend)'
fi

# --- launcher ----------------------------------------------------------------
if [ "$PLATFORM" = windows-x86_64 ]; then
  cp "$ROOT/deploy/native/launcher/run.cmd" "$BUNDLE/run.cmd"
else
  cp "$ROOT/deploy/native/launcher/run.sh" "$BUNDLE/run.sh"
  chmod 0755 "$BUNDLE/run.sh"
fi
printf '%s\n' "$VERSION" > "$BUNDLE/VERSION"

# --- transfer tooling --------------------------------------------------------
if [ "$PLATFORM" = windows-x86_64 ]; then
  REGCTL_ASSET=regctl-windows-amd64.exe
  REGCTL_SHA=$REGCTL_SHA_WINDOWS
  HELM_ASSET="helm-$HELM_VERSION-windows-amd64.zip"
  HELM_SHA=$HELM_SHA_WINDOWS
else
  REGCTL_ASSET=regctl-linux-amd64
  REGCTL_SHA=$REGCTL_SHA_LINUX
  HELM_ASSET="helm-$HELM_VERSION-linux-amd64.tar.gz"
  HELM_SHA=$HELM_SHA_AMD64
fi

verify_sha256() {
  # $1 = file, $2 = expected sha256
  actual=$(sha256sum "$1" | cut -d' ' -f1)
  [ "$actual" = "$2" ] || fail "SHA-256 mismatch for $1: expected $2, got $actual"
}

install_binary() {
  # $1 = verified source, $2 = destination
  cp "$1" "$2"
  chmod 0755 "$2"
}

install_verified() {
  # $1 = source file, $2 = expected sha256, $3 = destination
  verify_sha256 "$1" "$2"
  install_binary "$1" "$3"
}

if [ "$DOWNLOAD" = 1 ]; then
  [ "$ALLOW_NETWORK" = 1 ] || fail '--download requires --allow-network (build host only)'
  command -v curl >/dev/null 2>&1 || fail 'curl is required for --download'
  curl -fsSL -o "$STAGE/$REGCTL_ASSET" \
    "https://github.com/regclient/regclient/releases/download/$REGCTL_VERSION/$REGCTL_ASSET"
  install_verified "$STAGE/$REGCTL_ASSET" "$REGCTL_SHA" "$BUNDLE/bin/$([ "$PLATFORM" = windows-x86_64 ] && echo regctl.exe || echo regctl)"
  curl -fsSL -o "$STAGE/$HELM_ASSET" "https://get.helm.sh/$HELM_ASSET"
  if [ "$PLATFORM" = windows-x86_64 ]; then
    # Verify the Windows archive against its own digest *before* unpacking, and
    # extract safely (no absolute paths, no traversal, no links).
    verify_sha256 "$STAGE/$HELM_ASSET" "$HELM_SHA"
    mkdir -p "$STAGE/helm-unpacked"
    python3 - "$STAGE/$HELM_ASSET" "$STAGE/helm-unpacked" <<'PY_UNPACK'
import pathlib, sys, zipfile
archive, destination = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]).resolve()
with zipfile.ZipFile(archive) as bundle:
    for member in bundle.infolist():
        target = (destination / member.filename).resolve()
        if not target.is_relative_to(destination):
            raise SystemExit(f"unsafe zip member: {member.filename}")
        mode = (member.external_attr >> 16) & 0o170000
        if mode == 0o120000:
            raise SystemExit(f"symlink not allowed: {member.filename}")
        bundle.extract(member, destination)
PY_UNPACK
    HELM_BIN=$(find "$STAGE/helm-unpacked" -name 'helm.exe' -type f | head -n1)
    [ -n "$HELM_BIN" ] || fail "helm.exe not found in $HELM_ASSET"
    cp "$HELM_BIN" "$BUNDLE/bin/helm.exe"
    chmod 0644 "$BUNDLE/bin/helm.exe"
  else
    # The release *archive* is pinned in backend/Dockerfile.
    verify_sha256 "$STAGE/$HELM_ASSET" "$HELM_SHA"
    tar -xzf "$STAGE/$HELM_ASSET" -C "$STAGE"
    install_binary "$STAGE/linux-amd64/helm" "$BUNDLE/bin/helm"
  fi
else
  # No network on the offline build host: create explicit tool slots so the
  # bundle structure is complete and the manifest records what is missing.
  if [ "$PLATFORM" = windows-x86_64 ]; then
    printf 'TOOL-SLOT regctl.exe %s %s\n' "$REGCTL_VERSION" "$REGCTL_SHA_WINDOWS" > "$BUNDLE/bin/regctl.exe.README"
    printf 'TOOL-SLOT helm.exe %s %s\n' "$HELM_VERSION" "$HELM_SHA_WINDOWS" > "$BUNDLE/bin/helm.exe.README"
  else
    printf 'TOOL-SLOT regctl %s %s\n' "$REGCTL_VERSION" "$REGCTL_SHA_LINUX" > "$BUNDLE/bin/regctl.README"
    printf 'TOOL-SLOT helm %s %s\n' "$HELM_VERSION" "$HELM_SHA_AMD64" > "$BUNDLE/bin/helm.README"
  fi
fi

# --- embedded CPython runtime -------------------------------------------------
# The bundle embeds a self-contained CPython (python-build-standalone, pinned by
# SHA-256). A virtualenv is explicitly rejected: pyvenv.cfg points at the build
# host, so the artifact would not be portable. Exactly one of --python-runtime-dir
# (a ready runtime tree) or --download-runtime (provision via the shared script)
# must be supplied; without a runtime the build FAILS.
mkdir -p "$BUNDLE/python"
RUNTIME_SRC=
if [ "$DOWNLOAD_RUNTIME" = 1 ]; then
  RUNTIME_SRC="$STAGE/provisioned-runtime"
  PROVISION_ARGS="--platform $PLATFORM --out $RUNTIME_SRC --pins $RUNTIME_PINS \
    --requirements $BUNDLE/app/requirements-runtime.lock --download"
  [ -n "$RUNTIME_CACHE" ] && PROVISION_ARGS="$PROVISION_ARGS --cache-dir $RUNTIME_CACHE"
  # shellcheck disable=SC2086
  sh "$ROOT/deploy/native/provision-runtime.sh" $PROVISION_ARGS
elif [ -n "$PYTHON_RUNTIME_DIR" ]; then
  [ -d "$PYTHON_RUNTIME_DIR" ] || fail "python runtime dir not found: $PYTHON_RUNTIME_DIR"
  # A virtualenv (or anything with pyvenv.cfg) is NOT autonomous.
  if [ -e "$PYTHON_RUNTIME_DIR/pyvenv.cfg" ] \
    || find "$PYTHON_RUNTIME_DIR" -maxdepth 2 -name pyvenv.cfg -print -quit | grep -q .; then
    fail "python runtime dir $PYTHON_RUNTIME_DIR is a virtualenv (pyvenv.cfg found).
       A venv references the build host's interpreter and is not portable.
       Use a python-build-standalone runtime (deploy/native/provision-runtime.sh)."
  fi
  RUNTIME_SRC=$PYTHON_RUNTIME_DIR
else
  fail 'no embedded Python runtime: pass --python-runtime-dir <dir> or --download-runtime'
fi

cp -RL "$RUNTIME_SRC/." "$BUNDLE/python/runtime/"
if [ "$PLATFORM" = windows-x86_64 ]; then
  RUNTIME_PY="$BUNDLE/python/runtime/python.exe"
  [ -e "$RUNTIME_PY" ] || RUNTIME_PY="$BUNDLE/python/runtime/Scripts/python.exe"
else
  RUNTIME_PY="$BUNDLE/python/runtime/bin/python$PYTHON_VERSION"
  [ -e "$RUNTIME_PY" ] || RUNTIME_PY="$BUNDLE/python/runtime/bin/python3"
fi
[ -e "$RUNTIME_PY" ] || fail "embedded runtime missing interpreter: $RUNTIME_PY"
# The embedded runtime must carry its dependencies; --download-runtime installs
# them, a supplied runtime dir must already include them.
if [ "$DOWNLOAD_RUNTIME" != 1 ]; then
  "$RUNTIME_PY" -c 'import fastapi, uvicorn' >/dev/null 2>&1 \
    || fail "embedded runtime at $PYTHON_RUNTIME_DIR cannot import fastapi/uvicorn;
       provision it with deploy/native/provision-runtime.sh --requirements"
fi
RUNTIME_STATUS=embedded

# --- manifest ----------------------------------------------------------------
python3 "$ROOT/deploy/native/bundle_manifest.py" --write \
  --root "$BUNDLE" \
  --version "$VERSION" \
  --platform "$PLATFORM" \
  --launcher "$LAUNCHER" \
  --component "python=$PYTHON_VERSION ($RUNTIME_STATUS)" \
  --component "helm=$HELM_VERSION" \
  --component "regctl=$REGCTL_VERSION" \
  --component "frontend=$FRONTEND_STATUS"

python3 "$ROOT/deploy/native/bundle_manifest.py" --verify --root "$BUNDLE"

# --- publish -----------------------------------------------------------------
mkdir -p "$OUT_DIR"
TARGET="$OUT_DIR/$(basename "$BUNDLE")"
rm -rf "$TARGET"
cp -R "$BUNDLE" "$TARGET"
printf '==> bundle directory: %s\n' "$TARGET"

if [ -n "$ARCHIVE" ]; then
  (
    cd "$STAGE"
    if [ "$ARCHIVE" = zip ]; then
      if command -v zip >/dev/null 2>&1; then
        zip -qr -X "$OUT_DIR/$(basename "$BUNDLE").zip" "$(basename "$BUNDLE")"
      else
        # Git Bash on windows-latest has no zip; use the stdlib.
        python3 - "$OUT_DIR/$(basename "$BUNDLE").zip" "$(basename "$BUNDLE")" <<'PY_ZIP'
import pathlib, sys, zipfile
archive, root = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
    for path in sorted(root.rglob("*")):
        if path.is_file():
            bundle.write(path, path.as_posix())
PY_ZIP
      fi
    else
      tar -czf "$OUT_DIR/$(basename "$BUNDLE").tar.gz" "$(basename "$BUNDLE")"
    fi
  )
  printf '==> archive: %s\n' "$OUT_DIR/$(basename "$BUNDLE").$ARCHIVE"
fi

printf 'OK: portable bundle %s (%s) version %s\n' "$PLATFORM" "$RUNTIME_STATUS" "$VERSION"
