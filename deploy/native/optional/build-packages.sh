#!/bin/sh
# Build DEB and RPM packages from an already-built Linux portable bundle.
#
# This is the packaging entry point used by the Native Edition qualification
# workflow (.github/workflows/native-qualification.yml) and the release
# packaging workflow (.github/workflows/release-native.yml). Packages are
# optional conveniences: the portable TAR.GZ needs no installation.
#
# Unified install layout (identical for DEB and RPM):
#   /opt/harbor-transfer-portal                      application tree
#   /etc/harbor-transfer-portal/harbor-transfer-portal.env   runtime config
#   /var/lib/harbor-transfer-portal                  persistent data
#                                                     (SQLite, keys, secrets,
#                                                     staging, receipts, logs)
#
# Usage:
#   deploy/native/optional/build-packages.sh --portable <bundle.tar.gz> \
#     --version <X.Y.Z> --out <dir> [--rpm] [--deb]
#
# Requires: tar, python3 (for the safe unpack); dpkg-deb (for DEB),
# rpmbuild (for RPM). --deb/--rpm are additive: passing neither builds both.
set -eu

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH= cd -- "$HERE/../../.." && pwd)

PORTABLE=
VERSION=
OUT="$ROOT/dist/native-packages"
DO_RPM=0
DO_DEB=0
ANY_FORMAT=0

APP_ROOT=/opt/harbor-transfer-portal
DATA_ROOT=/var/lib/harbor-transfer-portal
CONF_ROOT=/etc/harbor-transfer-portal

usage() {
  sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'
  exit 2
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --portable) [ "$#" -ge 2 ] || usage; PORTABLE=$2; shift 2 ;;
    --version) [ "$#" -ge 2 ] || usage; VERSION=$2; shift 2 ;;
    --out) [ "$#" -ge 2 ] || usage; OUT=$2; shift 2 ;;
    --rpm) DO_RPM=1; ANY_FORMAT=1; shift ;;
    --deb) DO_DEB=1; ANY_FORMAT=1; shift ;;
    -h|--help) usage ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

[ -n "$PORTABLE" ] || usage
[ -f "$PORTABLE" ] || { echo "portable archive not found: $PORTABLE" >&2; exit 2; }
[ -d "$ROOT/deploy/native/optional" ] || { echo 'run from the repository checkout' >&2; exit 2; }
if [ "$ANY_FORMAT" = 0 ]; then
  DO_DEB=1
  DO_RPM=1
fi

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT HUP INT TERM

# Unpack safely: reject absolute paths, traversal and links.
mkdir -p "$WORK/bundle"
python3 - "$PORTABLE" "$WORK/bundle" <<'PY'
import pathlib, sys, tarfile
archive, dest = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]).resolve()
with tarfile.open(archive, "r:gz") as bundle:
    for member in bundle.getmembers():
        target = (dest / member.name).resolve()
        if not target.is_relative_to(dest):
            raise SystemExit(f"unsafe archive member: {member.name}")
        if member.issym() or member.islnk():
            raise SystemExit(f"links not allowed: {member.name}")
        if not (member.isfile() or member.isdir()):
            raise SystemExit(f"unsupported member: {member.name}")
    bundle.extractall(dest)
PY

BUNDLE=$(find "$WORK/bundle" -maxdepth 1 -mindepth 1 -type d | head -n1)
[ -n "$BUNDLE" ] || { echo 'portable archive has no bundle directory' >&2; exit 1; }
[ -f "$BUNDLE/run.sh" ] || { echo 'portable archive is not a Linux bundle' >&2; exit 1; }
if [ -n "$VERSION" ]; then
  BUNDLE_VERSION=$(cat "$BUNDLE/VERSION" 2>/dev/null || true)
  if [ -n "$BUNDLE_VERSION" ] && [ "$BUNDLE_VERSION" != "$VERSION" ]; then
    echo "ERROR: --version $VERSION does not match bundle VERSION $BUNDLE_VERSION" >&2
    exit 2
  fi
else
  VERSION=$(cat "$BUNDLE/VERSION")
fi
[ -n "$VERSION" ] || { echo 'cannot determine version' >&2; exit 1; }

# The bundle ships an empty data/ placeholder for portable use. Packages move
# persistent data to /var/lib, so drop it from the payload.
rm -rf "$BUNDLE/data"

mkdir -p "$OUT"

# --- DEB ---------------------------------------------------------------------
if [ "$DO_DEB" = 1 ]; then
  command -v dpkg-deb >/dev/null 2>&1 || { echo 'dpkg-deb is required for DEB' >&2; exit 2; }
  PKG="$WORK/deb/harbor-transfer-portal"
  mkdir -p "$PKG/DEBIAN" "$PKG/opt" "$PKG/lib/systemd/system" \
    "$PKG${CONF_ROOT}" "$PKG${DATA_ROOT}"
  cp -a "$BUNDLE" "$PKG${APP_ROOT}"
  install -m 0644 "$HERE/deb/systemd/harbor-transfer-portal.service" \
    "$PKG/lib/systemd/system/harbor-transfer-portal.service"
  cat > "$PKG${CONF_ROOT}/harbor-transfer-portal.env" <<'EOF'
# Runtime configuration for the systemd unit (HTP_BIND_HOST, HTP_PORT, ...).
# Persistent data lives under /var/lib/harbor-transfer-portal (HTP_DATA_DIR is
# set by the unit). Keep credentials out of this file; use the portal UI.
HTP_BIND_HOST=127.0.0.1
HTP_PORT=8000
EOF
  sed "s/^Version: .*/Version: $VERSION/" "$HERE/deb/control" > "$PKG/DEBIAN/control"
  cat > "$PKG/DEBIAN/conffiles" <<EOF
${CONF_ROOT}/harbor-transfer-portal.env
EOF
  cat > "$PKG/DEBIAN/postinst" <<EOF
#!/bin/sh
set -e
if ! getent group harbor-transfer-portal >/dev/null; then
  addgroup --system harbor-transfer-portal >/dev/null
fi
if ! getent passwd harbor-transfer-portal >/dev/null; then
  adduser --system --ingroup harbor-transfer-portal --home ${DATA_ROOT} \\
    --no-create-home --shell /usr/sbin/nologin harbor-transfer-portal >/dev/null
fi
mkdir -p ${DATA_ROOT}/database ${DATA_ROOT}/secrets ${DATA_ROOT}/packages \\
  ${DATA_ROOT}/incoming ${DATA_ROOT}/outgoing ${DATA_ROOT}/receipts \\
  ${DATA_ROOT}/tmp ${DATA_ROOT}/logs ${DATA_ROOT}/run
# Preserve ownership/permissions of existing user data on upgrade.
chown -R harbor-transfer-portal:harbor-transfer-portal ${DATA_ROOT}
chmod 0750 ${DATA_ROOT} ${DATA_ROOT}/secrets
systemctl daemon-reload >/dev/null 2>&1 || true
systemctl enable --now harbor-transfer-portal.service >/dev/null 2>&1 || true
exit 0
EOF
  cat > "$PKG/DEBIAN/prerm" <<'EOF'
#!/bin/sh
set -e
if [ "$1" = remove ] || [ "$1" = upgrade ]; then
  systemctl --no-reload disable --now harbor-transfer-portal.service >/dev/null 2>&1 || true
fi
exit 0
EOF
  # purge is the ONLY operation that removes persistent data; plain remove
  # keeps /var/lib so an uninstall does not destroy the operator's data.
  cat > "$PKG/DEBIAN/postrm" <<EOF
#!/bin/sh
set -e
if [ "\$1" = purge ]; then
  rm -rf ${DATA_ROOT}
  rm -rf ${CONF_ROOT}
fi
systemctl daemon-reload >/dev/null 2>&1 || true
exit 0
EOF
  chmod 0755 "$PKG/DEBIAN/postinst" "$PKG/DEBIAN/prerm" "$PKG/DEBIAN/postrm"
  dpkg-deb --build --root-owner-group "$PKG" \
    "$OUT/harbor-transfer-portal_${VERSION}_amd64.deb" >/dev/null
  echo "built: $OUT/harbor-transfer-portal_${VERSION}_amd64.deb"
fi

# --- RPM ---------------------------------------------------------------------
if [ "$DO_RPM" = 1 ]; then
  command -v rpmbuild >/dev/null 2>&1 || { echo 'rpmbuild is required for RPM' >&2; exit 2; }
  TOP="$WORK/rpm"
  mkdir -p "$TOP/BUILD" "$TOP/BUILDROOT" "$TOP/RPMS" "$TOP/SOURCES" "$TOP/SPECS" "$TOP/SRPMS"
  BUNDLE_NAME=$(basename "$BUNDLE")
  tar -C "$WORK/bundle" -czf "$TOP/SOURCES/harbor-transfer-portal-native.tar.gz" "$BUNDLE_NAME"
  # The spec extracts any harbor-transfer-portal-native-* directory; no rename
  # is required, but keep the archive payload name stable.
  cp "$HERE/rpm/harbor-transfer-portal.spec" "$TOP/SPECS/harbor-transfer-portal.spec"
  rpmbuild -bb \
    --define "_topdir $TOP" \
    --define "portal_version $VERSION" \
    --define "service_unit $HERE/deb/systemd/harbor-transfer-portal.service" \
    "$TOP/SPECS/harbor-transfer-portal.spec" >/dev/null
  found=$(find "$TOP/RPMS" -name '*.rpm' | head -n1)
  [ -n "$found" ] || { echo 'rpmbuild produced no package' >&2; exit 1; }
  cp "$found" "$OUT/"
  echo "built: $OUT/$(basename "$found")"
fi

printf 'OK: packages for %s in %s\n' "$VERSION" "$OUT"
