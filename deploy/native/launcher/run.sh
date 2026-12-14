#!/bin/sh
# Harbor Transfer Portal — Native Edition launcher (Linux x86_64).
#
# Runs the portal from this directory WITHOUT installation: no Docker, no WSL,
# no system Python, no Nginx, no admin rights. Everything the portal needs is
# embedded next to this script:
#
#   python/runtime/bin/python3.12   embedded CPython (python-build-standalone)
#   app/                     backend + static frontend
#   bin/regctl, bin/helm     transfer tooling (pinned, verified by manifest)
#   data/                    SQLite, bundles, logs, secrets (created on first run)
#
#   ./run.sh              start the portal and wait for /api/health
#   ./run.sh start        same as above
#   ./run.sh foreground   run in the foreground (Ctrl+C to stop)
#   ./run.sh stop         stop a portal started by this launcher
#   ./run.sh status       report whether the portal answers /api/health
#   ./run.sh verify       re-check every bundled file against bundle-manifest.json
#   ./run.sh help         show this help
#
# Portable semantics: everything is relative to this directory. Copy the whole
# folder (or unzip the portable archive) anywhere, then run ./run.sh.
#
# HTP_DATA_DIR overrides the data directory (default: <bundle>/data). The
# packaged install sets it to /var/lib/harbor-transfer-portal so persistent
# data never lives inside the (replaceable) application tree under /opt.
set -eu

BASE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$BASE"

HOST=${HTP_BIND_HOST:-127.0.0.1}
PORT=${HTP_PORT:-8000}
# Persistent data lives next to the launcher by default (portable semantics).
# Packages (RPM/DEB) set HTP_DATA_DIR=/var/lib/harbor-transfer-portal so the
# SQLite DB, secrets, staging, receipts and logs survive upgrades and removal.
# A relative HTP_DATA_DIR is resolved against the bundle directory.
DATA_DIR=${HTP_DATA_DIR:-$BASE/data}
case "$DATA_DIR" in
  /*) ;;
  *) DATA_DIR="$BASE/$DATA_DIR" ;;
esac
LOG_DIR="$DATA_DIR/logs"
RUN_DIR="$DATA_DIR/run"
PID_FILE="$RUN_DIR/portal.pid"
LOG_FILE="$LOG_DIR/portal.log"
HEALTH_URL="http://$HOST:$PORT/api/health"

fail() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 2
}

usage() {
  sed -n '2,28p' "$0" | sed 's/^# \{0,1\}//'
}

health_ok() {
  # Always bypass HTTP(S)_PROXY for the loopback health probe: a corporate
  # proxy must not answer (or refuse) a request to 127.0.0.1.
  if command -v curl >/dev/null 2>&1; then
    curl -fsS --max-time 2 --noproxy '*' "$HEALTH_URL" >/dev/null 2>&1
  else
    "$PY" - "$HEALTH_URL" <<'PY' >/dev/null 2>&1
import sys, urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
opener.open(sys.argv[1], timeout=2).read()
PY
  fi
}

find_python() {
  for candidate in "$BASE/python/runtime/bin/python3.12" "$BASE/python/runtime/bin/python3" "$BASE/python/runtime/bin/python"; do
    if [ -x "$candidate" ]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  return 1
}

prepare_runtime() {
  mkdir -p "$DATA_DIR" "$LOG_DIR" "$RUN_DIR" \
    "$DATA_DIR/database" "$DATA_DIR/packages" "$DATA_DIR/incoming" \
    "$DATA_DIR/outgoing" "$DATA_DIR/receipts" "$DATA_DIR/tmp" "$DATA_DIR/secrets"
  if [ -z "${JWT_SECRET:-}" ]; then
    umask 077
    secret_file="$DATA_DIR/secrets/jwt-secret"
    if [ ! -s "$secret_file" ]; then
      PYTHONDONTWRITEBYTECODE=1 "$PY" - "$secret_file" <<'PY'
import sys
from pathlib import Path
from secrets import token_urlsafe
path = Path(sys.argv[1])
path.write_text(token_urlsafe(48) + "\n", encoding="utf-8")
path.chmod(0o600)
PY
    fi
    JWT_SECRET=$(cat "$secret_file")
    export JWT_SECRET
  fi
  DATABASE_URL=${DATABASE_URL:-sqlite:///$DATA_DIR/database/harbor-transfer-portal.db}
  PORTAL_HTTP_BIND=${PORTAL_HTTP_BIND:-$HOST}
  REGISTRY_TOOL=${REGISTRY_TOOL:-regctl}
  REGCTL_BINARY=${REGCTL_BINARY:-$BASE/bin/regctl}
  HELM_BINARY=${HELM_BINARY:-$BASE/bin/helm}
  SKOPEO_PAYLOAD_ROOT=${SKOPEO_PAYLOAD_ROOT:-$DATA_DIR}
  SKOPEO_TEMP_ROOT=${SKOPEO_TEMP_ROOT:-$DATA_DIR/tmp}
  BUNDLE_PAYLOAD_ROOT=${BUNDLE_PAYLOAD_ROOT:-$DATA_DIR}
  HTP_STATIC_DIR=${HTP_STATIC_DIR:-$BASE/app/frontend}
  PATH="$BASE/bin:$PATH"
  export DATABASE_URL PORTAL_HTTP_BIND REGISTRY_TOOL REGCTL_BINARY HELM_BINARY \
    SKOPEO_PAYLOAD_ROOT SKOPEO_TEMP_ROOT BUNDLE_PAYLOAD_ROOT HTP_STATIC_DIR PATH
}

migrate() {
  (cd "$BASE/app" && PYTHONDONTWRITEBYTECODE=1 "$PY" -m alembic -c alembic.ini upgrade head)
}

run_uvicorn() {
  cd "$BASE/app"
  exec "$PY" -m uvicorn portal_main:app --host "$HOST" --port "$PORT" \
    --app-dir "$BASE/app" --no-access-log
}

wait_health() {
  attempt=0
  while [ "$attempt" -lt 60 ]; do
    if health_ok; then
      printf 'portal is ready: %s\n' "$HEALTH_URL"
      return 0
    fi
    attempt=$((attempt + 1))
    sleep 1
  done
  return 1
}

[ -f "$BASE/bundle-manifest.json" ] || fail 'bundle-manifest.json is missing; this is not a valid portable bundle'

action=${1:-start}
[ "$#" -le 1 ] || { usage; exit 2; }

case "$action" in
  help|-h|--help) usage; exit 0 ;;
  verify)
    PYTHONDONTWRITEBYTECODE=1 python3 "$BASE/bundle_manifest.py" --verify --root "$BASE"
    ;;
  start|foreground|stop|status) ;;
  *) usage; fail "unknown command: $action" ;;
esac

if [ "$action" = stop ]; then
  if [ ! -f "$PID_FILE" ]; then
    printf 'no portal started by this launcher\n'
    exit 0
  fi
  pid=$(cat "$PID_FILE")
  if kill -0 "$pid" 2>/dev/null; then
    # Graceful first, then a bounded wait before forcing. Returning while the
    # process is still alive would report "stopped" while the port answers.
    kill "$pid" 2>/dev/null || true
    waited=0
    while kill -0 "$pid" 2>/dev/null; do
      waited=$((waited + 1))
      [ "$waited" -ge 15 ] && break
      sleep 1
    done
    if kill -0 "$pid" 2>/dev/null; then
      kill -9 "$pid" 2>/dev/null || true
      sleep 1
    fi
  fi
  rm -f "$PID_FILE"
  if health_ok; then
    printf 'WARNING: portal still answers at %s after stop\n' "$HEALTH_URL" >&2
    exit 1
  fi
  printf 'stopped portal pid %s\n' "$pid"
  exit 0
fi

PY=$(find_python) || fail 'embedded Python runtime not found under python/runtime (invalid bundle)'
export PY
export PYTHONDONTWRITEBYTECODE=1

if [ "$action" = status ]; then
  if health_ok; then
    printf 'portal healthy: %s\n' "$HEALTH_URL"
    exit 0
  fi
  printf 'portal not responding at %s\n' "$HEALTH_URL"
  exit 1
fi

prepare_runtime

if [ "$action" = foreground ]; then
  migrate
  run_uvicorn
fi

if health_ok; then
  printf 'portal already running: %s\n' "$HEALTH_URL"
  exit 0
fi

migrate
nohup "$0" foreground >>"$LOG_FILE" 2>&1 &
printf '%s\n' "$!" > "$PID_FILE"
if wait_health; then
  printf 'logs: %s\n' "$LOG_FILE"
  exit 0
fi
printf 'ERROR: portal did not become healthy; see %s\n' "$LOG_FILE" >&2
exit 1
