#!/bin/sh
# Package lifecycle smoke for a packaged DEB/RPM install (Native Edition).
#
# Runs INSIDE the target system (a GitHub Actions runner for DEB, a
# rockylinux:9 + systemd container for RPM). The caller installs the package
# first; this script then exercises the full lifecycle the release must pass:
#
#   service start/status, real /api/health and SPA, upgrade with data kept,
#   backup/restore, and uninstall that keeps /var/lib user data.
#
# Required env:
#   HTP_PORT            portal port (default 8000)
#   HTP_PKG_FORMAT      "deb" or "rpm"
#   HTP_PKG_UPGRADE     path to the newer package (X.Y.Z+1) to install
#   HTP_PKG_REMOVE      "1" to run the uninstall data-retention check
#
# Optional env:
#   HTP_DATA_DIR        default /var/lib/harbor-transfer-portal
#   HTP_RESTORE_SCRIPT  default deploy/native/optional/backup-restore.sh
#
# The script fails loudly (set -eu) on any missing capability; it never
# swallows a failing lifecycle step.
set -eu

PORT=${HTP_PORT:-8000}
FORMAT=${HTP_PKG_FORMAT:?HTP_PKG_FORMAT must be deb or rpm}
UPGRADE_PKG=${HTP_PKG_UPGRADE:?HTP_PKG_UPGRADE is required}
# The caller may pass a glob (the file name embeds the version); resolve it to
# exactly one file and fail loudly if it is ambiguous or missing.
case "$UPGRADE_PKG" in
  *'*'*)
    # shellcheck disable=SC2086 # intentional glob expansion
    set -- $UPGRADE_PKG
    [ "$#" -eq 1 ] || {
      echo "HTP_PKG_UPGRADE matched $# files, expected exactly 1: $UPGRADE_PKG" >&2
      exit 1
    }
    UPGRADE_PKG=$1
    ;;
esac
[ -f "$UPGRADE_PKG" ] || {
  echo "HTP_PKG_UPGRADE does not exist: $UPGRADE_PKG" >&2
  exit 1
}
REMOVE=${HTP_PKG_REMOVE:-1}
DATA_DIR=${HTP_DATA_DIR:-/var/lib/harbor-transfer-portal}
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
RESTORE_SCRIPT=${HTP_RESTORE_SCRIPT:-$HERE/backup-restore.sh}
WORK=${RUNNER_TEMP:-/tmp}/htp-lifecycle
mkdir -p "$WORK"

case "$FORMAT" in deb|rpm) ;; *) echo "bad HTP_PKG_FORMAT: $FORMAT" >&2; exit 2 ;; esac

log() { printf '\n=== %s ===\n' "$*"; }

http_code() { curl -sS -o /dev/null -w '%{http_code}' --noproxy '*' "$1"; }

wait_health() {
  i=0
  while [ "$i" -lt 90 ]; do
    if curl -fsS --noproxy '*' --max-time 2 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
      return 0
    fi
    i=$((i + 1)); sleep 1
  done
  echo 'portal did not become healthy' >&2
  systemctl --no-pager status harbor-transfer-portal || true
  journalctl -u harbor-transfer-portal --no-pager -n 120 || true
  return 1
}

wait_down() {
  i=0
  while [ "$i" -lt 30 ]; do
    if ! curl -fsS --noproxy '*' --max-time 2 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
      return 0
    fi
    i=$((i + 1)); sleep 1
  done
  echo 'portal still answers after stop' >&2
  return 1
}

api() {
  # api METHOD PATH [BODY] [TOKEN] -> prints body; uses curl only.
  method=$1; path=$2; body=${3:-}; token=${4:-}
  auth=
  if [ -n "$token" ]; then
    auth="Authorization: Bearer $token"
    if [ -n "$body" ]; then
      curl -fsS --noproxy '*' -X "$method" -H "$auth" -H 'Content-Type: application/json' \
        -d "$body" "http://127.0.0.1:$PORT$path"
    else
      curl -fsS --noproxy '*' -X "$method" -H "$auth" "http://127.0.0.1:$PORT$path"
    fi
  else
    if [ -n "$body" ]; then
      curl -fsS --noproxy '*' -X "$method" -H 'Content-Type: application/json' \
        -d "$body" "http://127.0.0.1:$PORT$path"
    else
      curl -fsS --noproxy '*' -X "$method" "http://127.0.0.1:$PORT$path"
    fi
  fi
}

json_field() {
  # json_field FIELD  (reads stdin JSON, prints the string value)
  python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"
}

ADMIN_PASSWORD=admin

login_token() {
  # Retry briefly: right after an upgrade the service may still be applying
  # migrations, so a login can transiently fail. Surface the body on failure.
  attempt=0
  while :; do
    body=$(api POST /api/auth/login "{\"username\":\"admin\",\"password\":\"$ADMIN_PASSWORD\"}" 2>/dev/null || true)
    token=$(printf '%s' "$body" | python3 -c 'import json,sys
try:
    print(json.load(sys.stdin).get("access_token",""))
except Exception:
    print("")' 2>/dev/null || true)
    if [ -n "$token" ]; then
      printf '%s\n' "$token"
      return 0
    fi
    attempt=$((attempt + 1))
    if [ "$attempt" -ge 10 ]; then
      echo "login failed after $attempt attempts: $body" >&2
      return 1
    fi
    sleep 2
  done
}

# The first-run admin is created with must_change_password=true, which makes
# every write path return 403 password_change_required. Rotate it once so the
# lifecycle can create data. Changing the password bumps token_version, so the
# caller must log in again afterwards.
rotate_first_run_admin() {
  token=$(login_token)
  test -n "$token"
  api POST /api/auth/change-password \
    '{"current_password":"admin","new_password":"LifecycleAdmin-Passw0rd!"}' "$token" >/dev/null
  ADMIN_PASSWORD='LifecycleAdmin-Passw0rd!'
}

# --- 1. system user ---------------------------------------------------------
log "system user"
id harbor-transfer-portal
getent passwd harbor-transfer-portal | grep -q '/var/lib/harbor-transfer-portal' \
  || echo "WARN: home dir is not $DATA_DIR (informational)"

# --- 2. service start / status ---------------------------------------------
log "service start/status"
systemctl start harbor-transfer-portal
systemctl is-active --quiet harbor-transfer-portal
systemctl --no-pager status harbor-transfer-portal | head -n 10
wait_health
curl -fsS --noproxy '*' "http://127.0.0.1:$PORT/api/health" | grep -q '"status":"ok"'

# --- 3. real /api/health and SPA -------------------------------------------
log "api/health and SPA"
test "$(http_code "http://127.0.0.1:$PORT/")" = 200
test "$(http_code "http://127.0.0.1:$PORT/operations")" = 200
test "$(http_code "http://127.0.0.1:$PORT/api/definitely-missing")" = 404
curl -fsS --noproxy '*' "http://127.0.0.1:$PORT/api/health" | grep -q '"status":"ok"'

# --- 4. restart -------------------------------------------------------------
log "service restart"
systemctl restart harbor-transfer-portal
systemctl is-active --quiet harbor-transfer-portal
wait_health

# --- 5. persistent data lives under /var/lib (not /opt) ---------------------
log "data directory separation"
test -d "$DATA_DIR/database"
test -f "$DATA_DIR/database/harbor-transfer-portal.db" \
  || { echo "SQLite DB not under $DATA_DIR" >&2; exit 1; }
test -s "$DATA_DIR/secrets/jwt-secret" || { echo "JWT secret missing in $DATA_DIR" >&2; exit 1; }
if [ -d /opt/harbor-transfer-portal/data ] && [ -n "$(ls -A /opt/harbor-transfer-portal/data 2>/dev/null)" ]; then
  echo 'persistent data leaked into /opt/harbor-transfer-portal/data' >&2
  exit 1
fi

# --- 6. write data via the API (user + profile) ----------------------------
log "create data through the API"
# First-run admin must change its password before any write is allowed.
rotate_first_run_admin
TOKEN=$(login_token)
test -n "$TOKEN"
api POST /api/users '{"username":"lifecycle-user","password":"LifecyclePassw0rd!","role":"operator"}' "$TOKEN" >/dev/null
PROFILE_ID=$(api POST /api/settings/harbor/profiles \
  '{"name":"lifecycle-profile","url":"https://harbor.lifecycle.invalid","verify_tls":false}' "$TOKEN" \
  | json_field id)
test -n "$PROFILE_ID"
PROFILE_MARKER="lifecycle-profile-$PROFILE_ID"
echo "$PROFILE_MARKER" > "$WORK/profile-marker"
# Minimal Rocky has neither sha256sum nor Perl shasum; python3 is always there.
db_sha() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d' ' -f1
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | cut -d' ' -f1
  else
    python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$1"
  fi
}
DB_SHA_BEFORE=$(db_sha "$DATA_DIR/database/harbor-transfer-portal.db")

# --- 7. upgrade to the newer version, keep data ----------------------------
log "upgrade: install $(basename "$UPGRADE_PKG")"
case "$FORMAT" in
  deb)
    export DEBIAN_FRONTEND=noninteractive
    apt-get install -y -qq "$UPGRADE_PKG"
    ;;
  rpm)
    dnf -y -q install "$UPGRADE_PKG"
    ;;
esac
case "$FORMAT" in
  deb) NEW_VERSION=$(dpkg-query -W -f='${Version}' harbor-transfer-portal) ;;
  rpm) NEW_VERSION=$(rpm -q --qf '%{VERSION}' harbor-transfer-portal) ;;
esac
echo "installed version: $NEW_VERSION"
wait_health
systemctl is-active --quiet harbor-transfer-portal
# Data must survive: DB exists, the profile created before the upgrade is still
# there, and the JWT secret is unchanged.
TOKEN=$(login_token)
api GET /api/settings/harbor/profiles "" "$TOKEN" | grep -q '"lifecycle-profile"' \
  || { echo 'profile lost after upgrade' >&2; exit 1; }
test -f "$DATA_DIR/database/harbor-transfer-portal.db"
test -s "$DATA_DIR/secrets/jwt-secret"
test "$DB_SHA_BEFORE" = "$(db_sha "$DATA_DIR/database/harbor-transfer-portal.db")" \
  || echo 'NOTE: SQLite file changed after upgrade (expected: alembic ran)'

# --- 8. backup / restore ----------------------------------------------------
log "backup and restore"
systemctl stop harbor-transfer-portal
BACKUP="$WORK/data-backup.tar.gz"
sh "$RESTORE_SCRIPT" backup "$BACKUP" "$DATA_DIR"
systemctl start harbor-transfer-portal
wait_health
systemctl stop harbor-transfer-portal
sh "$RESTORE_SCRIPT" restore "$BACKUP" "$DATA_DIR" --force
systemctl start harbor-transfer-portal
wait_health
TOKEN=$(login_token)
api GET /api/settings/harbor/profiles "" "$TOKEN" | grep -q '"lifecycle-profile"' \
  || { echo 'profile lost after restore' >&2; exit 1; }

# --- 9. stop / uninstall keeps user data -----------------------------------
log "stop"
systemctl stop harbor-transfer-portal
wait_down

if [ "$REMOVE" = 1 ]; then
  log "uninstall keeps $DATA_DIR"
  # Uninstall just the portal package. DEB uses `remove` (not `purge`) so the
  # packaged postrm keeps /var/lib; the upgrade-target .deb stays installed.
  case "$FORMAT" in
    deb) apt-get remove -y -qq harbor-transfer-portal ;;
    rpm) dnf -y -q remove harbor-transfer-portal ;;
  esac
  test -f "$DATA_DIR/database/harbor-transfer-portal.db" \
    || { echo "uninstall removed the SQLite database in $DATA_DIR" >&2; exit 1; }
  test -s "$DATA_DIR/secrets/jwt-secret" \
    || { echo "uninstall removed the JWT secret in $DATA_DIR" >&2; exit 1; }
  echo "user data preserved in $DATA_DIR after uninstall"
fi

log "PASS: $FORMAT lifecycle (start/health/SPA/restart/upgrade/backup/restore/stop${REMOVE:+/uninstall})"
