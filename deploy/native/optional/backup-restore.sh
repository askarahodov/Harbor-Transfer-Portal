#!/bin/sh
# Backup and restore the packaged install's persistent data directory.
#
# For DEB/RPM installs the data lives in /var/lib/harbor-transfer-portal
# (SQLite database, secrets, keys, staging, receipts) and is preserved by the
# package manager across upgrades and removal. This helper makes an offline,
# verifiable copy so the data can be moved to another host or restored after a
# failed upgrade.
#
# Usage (run as root, service stopped or quiesced):
#   deploy/native/optional/backup-restore.sh backup  <archive.tar.gz> [data-dir]
#   deploy/native/optional/backup-restore.sh restore <archive.tar.gz> [data-dir]
#   deploy/native/optional/backup-restore.sh verify  <archive.tar.gz>
#
# Default data-dir: /var/lib/harbor-transfer-portal (or $HTP_DATA_DIR).
# The archive contains the data dir contents plus a SHA256SUMS manifest:
#
#   harbor-transfer-portal-data/SHA256SUMS
#   harbor-transfer-portal-data/<files...>
#
# `restore` verifies SHA256SUMS before replacing the target and refuses to run
# if the target data dir still exists and is non-empty unless --force is given.
set -eu

DATA_DEFAULT=${HTP_DATA_DIR:-/var/lib/harbor-transfer-portal}
ROOT_NAME=harbor-transfer-portal-data

usage() {
  sed -n '2,21p' "$0" | sed 's/^# \{0,1\}//'
  exit 2
}

sha256() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$@"
  else
    shasum -a 256 "$@"
  fi
}

verify_archive() {
  archive=$1
  [ -f "$archive" ] || { echo "archive not found: $archive" >&2; exit 2; }
  WORK=$(mktemp -d)
  trap 'rm -rf "$WORK"' EXIT HUP INT TERM
  tar -xzf "$archive" -C "$WORK" "$ROOT_NAME/SHA256SUMS"
  # Extract the whole payload so every checksum can be checked against content.
  tar -xzf "$archive" -C "$WORK"
  if command -v sha256sum >/dev/null 2>&1; then
    ( cd "$WORK/$ROOT_NAME" && sha256sum -c SHA256SUMS >/dev/null ) \
      || { echo "SHA256SUMS check failed for $archive" >&2; exit 1; }
  elif command -v shasum >/dev/null 2>&1; then
    ( cd "$WORK/$ROOT_NAME" && shasum -a 256 -c SHA256SUMS >/dev/null ) \
      || { echo "SHA256SUMS check failed for $archive" >&2; exit 1; }
  else
    # Minimal hosts (rockylinux:9) ship no sha256sum and no Perl shasum;
    # python3 is a documented runtime dependency of the portal.
    python3 - "$WORK/$ROOT_NAME" <<'PYCHECK' \
      || { echo "SHA256SUMS check failed for $archive" >&2; exit 1; }
import hashlib, pathlib, sys
root = pathlib.Path(sys.argv[1])
for line in (root / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
    if not line.strip():
        continue
    expected, name = line.split(None, 1)
    name = name.lstrip("*")
    digest = hashlib.sha256((root / name).read_bytes()).hexdigest()
    if digest != expected:
        raise SystemExit(f"checksum mismatch: {name}")
PYCHECK
  fi
  printf 'OK: %s data checksums verified\n' "$archive"
}

do_backup() {
  archive=$1
  data_dir=$2
  [ -d "$data_dir" ] || { echo "data dir not found: $data_dir" >&2; exit 2; }
  mkdir -p "$(dirname "$archive")"
  STAGE=$(mktemp -d)
  trap 'rm -rf "$STAGE"' EXIT HUP INT TERM
  mkdir -p "$STAGE/$ROOT_NAME"
  # Skip run/ (transient pid + socket) but keep logs/db/secrets/receipts.
  ( cd "$data_dir" && tar -cf - --exclude=run . ) \
    | ( cd "$STAGE/$ROOT_NAME" && tar -xf - )
  # Use whichever hashing command the host has: sha256sum, Perl shasum, or
  # python3 (present on every Portal host, including minimal Rocky).
  (
    cd "$STAGE/$ROOT_NAME" || exit 1
    if command -v sha256sum >/dev/null 2>&1; then
      find . -type f ! -name SHA256SUMS -print0 | xargs -0 -r sha256sum > SHA256SUMS
    elif command -v shasum >/dev/null 2>&1; then
      find . -type f ! -name SHA256SUMS -print0 | xargs -0 -r shasum -a 256 > SHA256SUMS
    else
      python3 - <<'PYSUM' > SHA256SUMS
import hashlib, pathlib
for path in sorted(pathlib.Path('.').rglob('*')):
    if path.is_file() and path.name != 'SHA256SUMS':
        print(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.as_posix()}")
PYSUM
    fi
  )
  tar -C "$STAGE" -czf "$archive" "$ROOT_NAME"
  printf 'backup: %s -> %s\n' "$data_dir" "$archive"
  verify_archive "$archive"
}

do_restore() {
  archive=$1
  data_dir=$2
  force=$3
  verify_archive "$archive"
  if [ -d "$data_dir" ] && [ -n "$(ls -A "$data_dir" 2>/dev/null)" ] && [ "$force" != 1 ]; then
    echo "refusing to overwrite non-empty $data_dir (use --force)" >&2
    exit 1
  fi
  KEEP=$(mktemp -d)
  if [ -d "$data_dir" ]; then
    mv "$data_dir" "$KEEP/old"
  fi
  mkdir -p "$data_dir"
  tar -xzf "$archive" -C "$KEEP" "$ROOT_NAME"
  cp -a "$KEEP/$ROOT_NAME/." "$data_dir/"
  rm -f "$data_dir/SHA256SUMS"
  printf 'restore: %s -> %s\n' "$archive" "$data_dir"
}

action=${1:-}
[ -n "$action" ] || usage
shift || true
force=0
args=
for arg in "$@"; do
  case "$arg" in
    --force) force=1 ;;
    *) args="$args $arg" ;;
  esac
done
set -- $args

case "$action" in
  backup)
    [ "$#" -ge 1 ] || usage
    do_backup "$1" "${2:-$DATA_DEFAULT}"
    ;;
  restore)
    [ "$#" -ge 1 ] || usage
    do_restore "$1" "${2:-$DATA_DEFAULT}" "$force"
    ;;
  verify)
    [ "$#" -ge 1 ] || usage
    verify_archive "$1"
    ;;
  -h|--help) usage ;;
  *) usage ;;
esac
