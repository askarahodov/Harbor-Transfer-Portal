#!/bin/sh
# Contract test for the Native Edition portable bundle (#645/#646/#673).
#
# Builds the bundle in temporary output directories and asserts:
#
#   1. the Linux layout has the required files and directories;
#   2. the manifest lists every file and verifies (SHA-256 of every file);
#   3. tampering (editing a file, adding a file) makes verification fail;
#   4. a bundle without an embedded runtime is refused (no silent placeholder);
#   5. a virtualenv runtime (pyvenv.cfg) is refused with an explanation;
#   6. the windows-x86_64 layout uses run.cmd and the Windows Helm digest;
#   7. guard rails reject unsupported platforms and unguarded downloads;
#   8. the Windows Helm pin is the Windows archive digest, never the Linux one.
#
# The real build-and-run qualification runs on the matching GitHub runners in
# .github/workflows/native-qualification.yml (windows-latest / ubuntu-latest).
# It never downloads tool binaries and never needs Docker.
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
for script in "$ROOT"/deploy/native/build-portable.sh "$ROOT"/deploy/native/provision-runtime.sh \
  "$ROOT"/deploy/native/launcher/run.sh "$ROOT"/deploy/native/test-build-portable.sh; do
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

# --- Runtime is mandatory ----------------------------------------------------
if "$ROOT/deploy/native/build-portable.sh" --skip-runtime --out "$TMP/skip" >/dev/null 2>&1; then
  fail '--skip-runtime was accepted (a bundle without a runtime is not a deliverable)'
fi
# No runtime flag at all must also fail (no implicit venv/uv fallback).
if "$ROOT/deploy/native/build-portable.sh" --out "$TMP/noruntime" >/dev/null 2>&1; then
  fail 'a build without an embedded runtime was accepted'
fi
pass 'build without an embedded runtime is refused'

# --- Virtualenv runtime is refused ------------------------------------------
VENV_RUNTIME="$TMP/venv-runtime"
mkdir -p "$VENV_RUNTIME/bin"
printf 'home = /usr\ninclude-system-site-packages = false\n' > "$VENV_RUNTIME/pyvenv.cfg"
cat > "$VENV_RUNTIME/bin/python3.12" <<'EOF'
#!/bin/sh
exit 0
EOF
chmod +x "$VENV_RUNTIME/bin/python3.12"
if "$ROOT/deploy/native/build-portable.sh" --python-runtime-dir "$VENV_RUNTIME" \
  --out "$TMP/venv-out" >"$TMP/venv.log" 2>&1; then
  fail 'a virtualenv runtime (pyvenv.cfg) was accepted'
fi
grep -qi 'pyvenv' "$TMP/venv.log" || fail 'virtualenv rejection did not explain pyvenv.cfg'
pass 'virtualenv runtime (pyvenv.cfg) is refused with an explanation'

# --- Build cache boundary (SEC-06 / #694) -----------------------------------
PROVISION="$ROOT/deploy/native/provision-runtime.sh"
CACHE_OUT="$TMP/cache boundary/runtime with spaces"
# An explicitly nested cache must fail before download or creation.
if sh "$PROVISION" --platform linux-x86_64 --out "$CACHE_OUT" \
  --cache-dir "$CACHE_OUT/cache" >"$TMP/nested-cache.log" 2>&1; then
  fail 'provisioner accepted cache inside runtime'
fi
grep -q 'runtime and build cache must be disjoint directories' "$TMP/nested-cache.log" \
  || fail 'nested cache refusal did not identify the boundary'
[ ! -e "$CACHE_OUT/cache" ] || fail 'nested cache was created before rejection'
# Without a pre-seeded archive the provisioner must fail, but the default
# cache must be a sibling, not a child of the runtime.
if sh "$PROVISION" --platform linux-x86_64 --out "$CACHE_OUT" \
  >"$TMP/default-cache.log" 2>&1; then
  fail 'provisioner unexpectedly found an offline archive'
fi
grep -q 'runtime archive not found' "$TMP/default-cache.log" || fail 'unexpected default-cache failure'
[ -d "$CACHE_OUT.runtime-cache" ] || fail 'default cache is not outside the runtime'
[ ! -e "$CACHE_OUT/.runtime-cache" ] || fail 'default cache polluted the runtime'
pass 'provisioner isolates default cache and refuses a nested cache'

# --- Linux, structure only (fake standalone runtime, no download) -----------
# A minimal directory with the standalone interpreter path satisfies the runtime
# contract; this validates the tree/manifest without provisioning Python or the
# network. The fake interpreter answers the import probe the builder runs.
FAKE_RUNTIME="$TMP/fake-runtime"
mkdir -p "$FAKE_RUNTIME/bin" "$FAKE_RUNTIME/lib"
cat > "$FAKE_RUNTIME/bin/python3.12" <<'EOF'
#!/bin/sh
# Accept "-c 'import fastapi, uvicorn'" (exit 0) and anything else (exit 0).
exit 0
EOF
chmod +x "$FAKE_RUNTIME/bin/python3.12"

# Preserve contaminated input for diagnosis; reject rather than delete it.
mkdir -p "$FAKE_RUNTIME/.runtime-cache"
printf 'build-only input\n' > "$FAKE_RUNTIME/.runtime-cache/upstream.tar.gz"
if "$ROOT/deploy/native/build-portable.sh" --python-runtime-dir "$FAKE_RUNTIME" \
  --out "$TMP/contaminated" >"$TMP/cache-build.log" 2>&1; then
  fail 'builder accepted runtime with embedded build cache'
fi
grep -q 'build cache inside runtime' "$TMP/cache-build.log" || fail 'builder did not explain build cache rejection'
[ -f "$FAKE_RUNTIME/.runtime-cache/upstream.tar.gz" ] || fail 'builder modified the input runtime'
[ ! -e "$TMP/contaminated/harbor-transfer-portal-native-linux-x86_64" ] || fail 'contaminated bundle published'
rm -rf "$FAKE_RUNTIME/.runtime-cache"
pass 'builder refuses a runtime containing a build cache'

LINUX_OUT="$TMP/linux"
"$ROOT/deploy/native/build-portable.sh" --python-runtime-dir "$FAKE_RUNTIME" \
  --out "$LINUX_OUT" >/dev/null 2>&1 || fail 'linux structure build failed'
LINUX="$LINUX_OUT/harbor-transfer-portal-native-linux-x86_64"
for required in run.sh VERSION bundle-manifest.json bundle_manifest.py \
  app/portal_main.py app/alembic.ini app/frontend/index.html bin/regctl.README bin/helm.README data \
  python/runtime/bin/python3.12; do
  [ -e "$LINUX/$required" ] || fail "linux bundle missing $required"
done
[ -x "$LINUX/run.sh" ] || fail 'run.sh is not executable'
# The packaged (RPM/DEB) install points the launcher at /var/lib via
# HTP_DATA_DIR; the portable default must stay <bundle>/data.
grep -q 'HTP_DATA_DIR' "$LINUX/run.sh" || fail 'run.sh does not support HTP_DATA_DIR'
# The launcher must find the standalone interpreter, not a venv.
grep -q 'python/runtime/bin/python3' "$LINUX/run.sh" || fail 'run.sh does not resolve the standalone runtime'
pass 'linux layout complete (standalone runtime, run.sh supports HTP_DATA_DIR)'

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
WIN_RUNTIME="$TMP/win-runtime"
mkdir -p "$WIN_RUNTIME"
cat > "$WIN_RUNTIME/python.exe" <<'EOF'
#!/bin/sh
exit 0
EOF
chmod +x "$WIN_RUNTIME/python.exe"
"$ROOT/deploy/native/build-portable.sh" --platform windows-x86_64 \
  --python-runtime-dir "$WIN_RUNTIME" --out "$WIN_OUT" >/dev/null 2>&1 \
  || fail 'windows layout build failed'
WIN="$WIN_OUT/harbor-transfer-portal-native-windows-x86_64"
for required in run.cmd bin/regctl.exe.README bin/helm.exe.README bundle-manifest.json python/runtime/python.exe; do
  [ -e "$WIN/$required" ] || fail "windows bundle missing $required"
done
[ ! -e "$WIN/run.sh" ] || fail 'windows bundle must not ship run.sh'
python3 "$MANIFEST" --verify --root "$WIN" >/dev/null || fail 'windows manifest did not verify'
pass 'windows layout (run.cmd + .exe tool slots + standalone runtime), not built or run here'

# --- Windows Helm digest is platform-correct --------------------------------
linux_sha=$(awk -F= '/^ARG HELM_SHA256_AMD64=/{print $2; exit}' "$ROOT/backend/Dockerfile")
windows_sha=$(awk -F= '/^ARG HELM_SHA256_WINDOWS_AMD64=/{print $2; exit}' "$ROOT/backend/Dockerfile")
[ -n "$windows_sha" ] || fail 'Windows Helm digest is not pinned in backend/Dockerfile'
[ "$windows_sha" != "$linux_sha" ] || fail 'Windows Helm digest must not reuse the Linux digest'
grep -q "$windows_sha" "$WIN/bin/helm.exe.README" || fail 'windows bundle did not record the Windows Helm digest'
grep -q "$linux_sha" "$WIN/bin/helm.exe.README" && fail 'windows bundle reused the Linux Helm digest'
pass 'Windows Helm digest pinned separately and recorded'

printf 'native portable bundle: all checks passed\n'
