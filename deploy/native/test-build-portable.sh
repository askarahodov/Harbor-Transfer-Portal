#!/bin/sh
# Contract test for the Native Edition portable bundle (#645/#646).
#
# Builds the bundle twice in a temporary output directory and asserts:
#
#   1. the Linux layout has the required files and directories;
#   2. the manifest lists every file and verifies (SHA-256 of every file);
#   3. tampering (editing a file, adding a file) makes verification fail;
#   4. --skip-runtime still produces a complete, verifiable tree;
#   5. the windows-x86_64 layout uses run.cmd and Windows tool slots;
#   6. guard rails reject unsupported platforms and unguarded downloads;
#   7. if an embedded runtime was produced, the launcher starts the portal and
#      /api/health answers, the SPA is served, and API 404s are not swallowed.
#
# It never downloads tool binaries (no --download) and never needs Docker.
# `bash -n`/`sh -n` syntax checks are covered by `make test-native-bundle`.
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
TMP=$(mktemp -d)
PORT=${HTP_TEST_PORT:-18765}
PID=
cleanup() {
  if [ -n "$PID" ]; then kill "$PID" 2>/dev/null || true; fi
  rm -rf "$TMP"
}
trap cleanup EXIT HUP INT TERM

fail() {
  printf 'FAIL: %s\n' "$*" >&2
  exit 1
}
pass() {
  printf 'ok - %s\n' "$*"
}

# Static syntax checks for every shell script under deploy/native/.
for script in "$ROOT"/deploy/native/build-portable.sh "$ROOT"/deploy/native/launcher/run.sh "$ROOT"/deploy/native/test-build-portable.sh; do
  sh -n "$script" || fail "sh -n failed for $script"
done
pass 'shell scripts parse'

MANIFEST="$ROOT/deploy/native/bundle_manifest.py"
python3 -m py_compile "$MANIFEST" "$ROOT/deploy/native/portal_main.py" || fail 'python syntax'
pass 'python helpers compile'

# The bundle builder requires a prebuilt frontend/dist. CI has no Node in this
# job, so stage a minimal but real SPA tree in frontend/dist unless the caller
# already produced a full build. The directory is removed again on exit.
FRONTEND_DIST="$ROOT/frontend/dist"
MADE_FRONTEND=0
if [ ! -f "$FRONTEND_DIST/index.html" ]; then
  MADE_FRONTEND=1
  mkdir -p "$FRONTEND_DIST/assets"
  printf '<!doctype html><html><body><div id="app"></div></body></html>\n' > "$FRONTEND_DIST/index.html"
  printf 'window.__HTP_TEST__=true;\n' > "$FRONTEND_DIST/assets/app-test.js"
fi
restore_frontend() {
  if [ "$MADE_FRONTEND" = 1 ]; then rm -rf "$FRONTEND_DIST"; fi
}
trap 'restore_frontend; cleanup' EXIT HUP INT TERM

# --- guard rails -------------------------------------------------------------
if "$ROOT/deploy/native/build-portable.sh" --platform macos --out "$TMP/x" >/dev/null 2>&1; then
  fail 'unsupported platform was accepted'
fi
if "$ROOT/deploy/native/build-portable.sh" --download --out "$TMP/x" >/dev/null 2>&1; then
  fail '--download without --allow-network was accepted'
fi
pass 'guard rails reject unsupported platform and unguarded download'

# --- Linux, structure only ---------------------------------------------------
LINUX_OUT="$TMP/linux"
"$ROOT/deploy/native/build-portable.sh" --skip-runtime --out "$LINUX_OUT" >/dev/null \
  || fail 'linux --skip-runtime build failed'
LINUX="$LINUX_OUT/harbor-transfer-portal-native-linux-x86_64"
for required in run.sh VERSION bundle-manifest.json bundle_manifest.py \
  app/portal_main.py app/alembic.ini app/frontend/index.html bin/regctl.README bin/helm.README data; do
  [ -e "$LINUX/$required" ] || fail "linux bundle missing $required"
done
[ -x "$LINUX/run.sh" ] || fail 'run.sh is not executable'
pass 'linux layout complete'

python3 "$MANIFEST" --verify --root "$LINUX" >/dev/null || fail 'linux manifest did not verify'
pass 'linux manifest verifies (SHA-256 of every file)'

listed=$(python3 -c 'import json,sys; print(len(json.load(open(sys.argv[1]))["files"]))' "$LINUX/bundle-manifest.json")
actual=$(cd "$LINUX" && find . -type f ! -name bundle-manifest.json | wc -l | tr -d ' ')
[ "$listed" = "$actual" ] || fail "manifest lists $listed files, bundle has $actual"
pass "manifest lists all $actual files"

# Tamper detection: modify and add.
cp "$LINUX/app/portal_main.py" "$TMP/portal_main.bak"
printf '\n# tampered\n' >> "$LINUX/app/portal_main.py"
if python3 "$MANIFEST" --verify --root "$LINUX" >/dev/null 2>&1; then
  fail 'modified file was not detected'
fi
cp "$TMP/portal_main.bak" "$LINUX/app/portal_main.py"
printf 'extra\n' > "$LINUX/app/unexpected.txt"
if python3 "$MANIFEST" --verify --root "$LINUX" >/dev/null 2>&1; then
  fail 'added file was not detected'
fi
rm -f "$LINUX/app/unexpected.txt"
python3 "$MANIFEST" --verify --root "$LINUX" >/dev/null || fail 'restored bundle does not verify'
pass 'tamper detection (modified and added files)'

# --- Windows layout ----------------------------------------------------------
WIN_OUT="$TMP/windows"
"$ROOT/deploy/native/build-portable.sh" --platform windows-x86_64 --skip-runtime --out "$WIN_OUT" >/dev/null \
  || fail 'windows layout build failed'
WIN="$WIN_OUT/harbor-transfer-portal-native-windows-x86_64"
for required in run.cmd bin/regctl.exe.README bin/helm.exe.README bundle-manifest.json; do
  [ -e "$WIN/$required" ] || fail "windows bundle missing $required"
done
[ ! -e "$WIN/run.sh" ] || fail 'windows bundle must not ship run.sh'
python3 "$MANIFEST" --verify --root "$WIN" >/dev/null || fail 'windows manifest did not verify'
pass 'windows layout (run.cmd + .exe tool slots), not built or run here'

# --- Linux runtime smoke (only if the build host embedded a runtime) ---------
FULL_OUT="$TMP/full"
"$ROOT/deploy/native/build-portable.sh" --out "$FULL_OUT" >/dev/null 2>&1 || true
FULL="$FULL_OUT/harbor-transfer-portal-native-linux-x86_64"
if [ -d "$FULL/python/runtime" ] && [ -f "$FULL/app/frontend/index.html" ]; then
  python3 "$MANIFEST" --verify --root "$FULL" >/dev/null || fail 'full bundle manifest did not verify'
  HTP_PORT=$PORT "$FULL/run.sh" start >/dev/null 2>&1 || {
    [ -f "$FULL/data/logs/portal.log" ] && tail -20 "$FULL/data/logs/portal.log" >&2
    fail 'launcher did not report healthy'
  }
  PID=$(cat "$FULL/data/run/portal.pid")
  health=$(curl -fsS --max-time 3 --noproxy '*' "http://127.0.0.1:$PORT/api/health") \
    || fail '/api/health did not answer'
  printf '%s' "$health" | grep -q '"status":"ok"' || fail "unexpected health body: $health"
  pass "/api/health answered: $health"
  code=$(curl -s -o /dev/null -w '%{http_code}' --noproxy '*' "http://127.0.0.1:$PORT/")
  [ "$code" = 200 ] || fail "SPA root returned $code"
  code=$(curl -s -o /dev/null -w '%{http_code}' --noproxy '*' "http://127.0.0.1:$PORT/transfer/deep-link")
  [ "$code" = 200 ] || fail "SPA deep link returned $code"
  code=$(curl -s -o /dev/null -w '%{http_code}' --noproxy '*' "http://127.0.0.1:$PORT/api/does-not-exist")
  [ "$code" = 404 ] || fail "API 404 was swallowed (got $code)"
  pass 'SPA served by backend; API 404 not swallowed'
  HTP_PORT=$PORT "$FULL/run.sh" stop >/dev/null 2>&1 || true
  PID=
else
  pass 'runtime smoke SKIPPED (no embedded Python runtime on this host; --skip-runtime structure verified)'
fi

printf 'native portable bundle: all checks passed\n'
