#!/bin/sh
# Build the Native Edition portable bundle (ADR-010 §4, issues #645/#646).
#
# The result is a self-contained directory (and, optionally, a .zip / .tar.gz)
# that runs the Harbor Transfer Portal without Docker, WSL, Nginx, admin rights
# or a system Python. It contains:
#
#   python/          embedded Python runtime + backend wheels (runtime deps)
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
#                                   [--out DIR] [--skip-runtime]
#                                   [--skip-frontend] [--archive zip|tar.gz]
#                                   [--download] [--allow-network]
#
# Defaults: platform linux-x86_64, out=dist/native, no archive.
#
# --skip-runtime builds the full directory structure, launchers, manifest and
# tool slots without the embedded Python runtime (useful on a build host that
# cannot provision it). The manifest is marked "runtime_bundled": false so the
# artifact is never mistaken for a runnable portal.
#
# Windows artifacts are NOT built or tested on a Linux CI host: there is no
# Windows/Wine toolchain. Use --platform windows-x86_64 to lay out the tree
# (launcher + pinned tool slots) and copy it to a clean Windows host for the
# actual build/run; see docs/native-portable-bundle.md.
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)

PLATFORM=linux-x86_64
OUT_DIR="$ROOT/dist/native"
SKIP_RUNTIME=0
SKIP_FRONTEND=0
ARCHIVE=
DOWNLOAD=0
ALLOW_NETWORK=0
PYTHON_VERSION=3.12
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
  sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --platform) [ "$#" -ge 2 ] || fail '--platform needs a value'; PLATFORM=$2; shift 2 ;;
    --out) [ "$#" -ge 2 ] || fail '--out needs a value'; OUT_DIR=$2; shift 2 ;;
    --skip-runtime) SKIP_RUNTIME=1; shift ;;
    --skip-frontend) SKIP_FRONTEND=1; shift ;;
    --archive) [ "$#" -ge 2 ] || fail '--archive needs a value'; ARCHIVE=$2; shift 2 ;;
    --download) DOWNLOAD=1; shift ;;
    --allow-network) ALLOW_NETWORK=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) fail "unknown argument: $1" ;;
  esac
done

case "$PLATFORM" in
  linux-x86_64) LAUNCHER=run.sh ;;
  windows-x86_64) LAUNCHER=run.cmd ;;
  *) fail "unsupported platform: $PLATFORM (linux-x86_64|windows-x86_64)" ;;
esac
case "$ARCHIVE" in
  ''|zip|tar.gz) ;;
  *) fail "--archive must be zip or tar.gz" ;;
esac
if [ "$ARCHIVE" = zip ] && ! command -v zip >/dev/null 2>&1; then
  fail 'zip is required for --archive zip'
fi

command -v sha256sum >/dev/null 2>&1 || fail 'sha256sum is required'
command -v python3 >/dev/null 2>&1 || fail 'python3 (build host) is required'

VERSION=$(sed -n 's/^__version__ = "\([A-Za-z0-9._-][A-Za-z0-9._-]*\)"$/\1/p' "$ROOT/backend/app/__init__.py")
[ -n "$VERSION" ] || fail 'cannot determine version from backend/app/__init__.py'

# Tool pins: the Dockerfile is the source of truth for Helm; regctl pins live in
# tools/native_tooling_manifest.py (verified by tools/native_tooling_manifest.py).
HELM_VERSION=$(awk -F= '/^ARG HELM_VERSION=/{print $2; exit}' "$ROOT/backend/Dockerfile")
HELM_SHA_AMD64=$(awk -F= '/^ARG HELM_SHA256_AMD64=/{print $2; exit}' "$ROOT/backend/Dockerfile")
REGCTL_VERSION=$(sed -n 's/^REGCTL_VERSION = "\(.*\)"$/\1/p' "$ROOT/tools/native_tooling_manifest.py")
REGCTL_SHA_LINUX=$(sed -n 's/^ *("linux", "amd64"): "\([0-9a-f]\{64\}\)",$/\1/p' "$ROOT/tools/native_tooling_manifest.py")
REGCTL_SHA_WINDOWS=$(sed -n 's/^ *("windows", "amd64"): "\([0-9a-f]\{64\}\)",$/\1/p' "$ROOT/tools/native_tooling_manifest.py")
[ -n "$HELM_VERSION" ] && [ -n "$HELM_SHA_AMD64" ] || fail 'cannot read Helm pins from backend/Dockerfile'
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
else
  REGCTL_ASSET=regctl-linux-amd64
  REGCTL_SHA=$REGCTL_SHA_LINUX
  HELM_ASSET="helm-$HELM_VERSION-linux-amd64.tar.gz"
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
    python3 -c 'import sys,zipfile; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])' \
      "$STAGE/$HELM_ASSET" "$STAGE/helm-unpacked"
    HELM_BIN=$(find "$STAGE/helm-unpacked" -name 'helm.exe' -type f | head -n1)
    [ -n "$HELM_BIN" ] || fail "helm.exe not found in $HELM_ASSET"
    cp "$HELM_BIN" "$BUNDLE/bin/helm.exe"
    chmod 0644 "$BUNDLE/bin/helm.exe"
  else
    # HELM_SHA256_AMD64 pins the release *archive* (as in backend/Dockerfile).
    verify_sha256 "$STAGE/$HELM_ASSET" "$HELM_SHA_AMD64"
    tar -xzf "$STAGE/$HELM_ASSET" -C "$STAGE"
    install_binary "$STAGE/linux-amd64/helm" "$BUNDLE/bin/helm"
  fi
else
  # No network on the offline build host: create explicit tool slots so the
  # bundle structure is complete and the manifest records what is missing.
  if [ "$PLATFORM" = windows-x86_64 ]; then
    printf 'TOOL-SLOT regctl.exe %s %s\n' "$REGCTL_VERSION" "$REGCTL_SHA_WINDOWS" > "$BUNDLE/bin/regctl.exe.README"
    printf 'TOOL-SLOT helm.exe %s %s\n' "$HELM_VERSION" "$HELM_SHA_AMD64" > "$BUNDLE/bin/helm.exe.README"
  else
    printf 'TOOL-SLOT regctl %s %s\n' "$REGCTL_VERSION" "$REGCTL_SHA_LINUX" > "$BUNDLE/bin/regctl.README"
    printf 'TOOL-SLOT helm %s %s\n' "$HELM_VERSION" "$HELM_SHA_AMD64" > "$BUNDLE/bin/helm.README"
  fi
fi

# --- embedded Python runtime -------------------------------------------------
mkdir -p "$BUNDLE/python"
if [ "$SKIP_RUNTIME" = 1 ]; then
  RUNTIME_STATUS=absent
  printf 'placeholder: embed a standalone Python %s runtime + wheels here\n' "$PYTHON_VERSION" \
    > "$BUNDLE/python/PLACEHOLDER.txt"
elif [ "$PLATFORM" = windows-x86_64 ]; then
  fail 'embedding the Windows Python runtime is not supported on this build host; use --skip-runtime and provision on a Windows host'
elif command -v uv >/dev/null 2>&1 \
  && UV_PYTHON_INSTALL_DIR="$STAGE/uv-python" uv python install "$PYTHON_VERSION" >/dev/null 2>&1 \
  && PY_BIN=$(find "$STAGE/uv-python" -type f -name "python$PYTHON_VERSION" -perm -u+x 2>/dev/null | head -n1) \
  && [ -n "$PY_BIN" ] \
  && cp -RL "$(dirname "$(dirname "$PY_BIN")")" "$BUNDLE/python/runtime" \
  && RUNTIME_PY="$BUNDLE/python/runtime/bin/python$PYTHON_VERSION" \
  && RUNTIME_SITE=$("$RUNTIME_PY" -c 'import sysconfig; print(sysconfig.get_path("purelib"))') \
  && "$RUNTIME_PY" -m pip install --quiet --no-cache-dir --target "$RUNTIME_SITE" \
       --only-binary=:all: --no-deps -r "$BUNDLE/app/requirements-runtime.lock" >/dev/null 2>&1 \
  && PYTHONPATH="$RUNTIME_SITE" "$RUNTIME_PY" -c 'import fastapi, uvicorn' >/dev/null 2>&1; then
  rm -rf "$STAGE/uv-python"
  RUNTIME_STATUS=embedded
else
  rm -rf "$BUNDLE/python" "$STAGE/uv-python"
  mkdir -p "$BUNDLE/python"
  RUNTIME_STATUS=absent
  printf 'placeholder: embed a standalone Python %s runtime + wheels here\n' "$PYTHON_VERSION" \
    > "$BUNDLE/python/PLACEHOLDER.txt"
fi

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
      zip -qr -X "$OUT_DIR/$(basename "$BUNDLE").zip" "$(basename "$BUNDLE")"
    else
      tar -czf "$OUT_DIR/$(basename "$BUNDLE").tar.gz" "$(basename "$BUNDLE")"
    fi
  )
  printf '==> archive: %s\n' "$OUT_DIR/$(basename "$BUNDLE").$ARCHIVE"
fi

printf 'OK: portable bundle %s (%s) version %s\n' "$PLATFORM" "$RUNTIME_STATUS" "$VERSION"
