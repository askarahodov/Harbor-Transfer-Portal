#!/bin/sh
# Build DEB and RPM packages from an already-built Linux portable bundle.
#
# This is the packaging entry point used by the Native Edition qualification
# workflow (.github/workflows/native-qualification.yml). Packages are optional
# conveniences: the portable TAR.GZ needs no installation.
#
# Usage:
#   deploy/native/optional/build-packages.sh --portable <bundle.tar.gz> \
#     --version <X.Y.Z> --out <dir> [--rpm] [--deb]
#
# Requires: tar, dpkg-deb (for DEB), rpmbuild (for RPM).
set -eu

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH= cd -- "$HERE/../../.." && pwd)

PORTABLE=
VERSION=
OUT="$ROOT/dist/native-packages"
DO_RPM=1
DO_DEB=1

usage() {
  sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'
  exit 2
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --portable) [ "$#" -ge 2 ] || usage; PORTABLE=$2; shift 2 ;;
    --version) [ "$#" -ge 2 ] || usage; VERSION=$2; shift 2 ;;
    --out) [ "$#" -ge 2 ] || usage; OUT=$2; shift 2 ;;
    --rpm) DO_RPM=1; shift ;;
    --deb) DO_DEB=1; shift ;;
    -h|--help) usage ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

[ -n "$PORTABLE" ] || usage
[ -f "$PORTABLE" ] || { echo "portable archive not found: $PORTABLE" >&2; exit 2; }
[ -d "$ROOT/deploy/native/optional" ] || { echo 'run from the repository checkout' >&2; exit 2; }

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
[ -n "$VERSION" ] || VERSION=$(cat "$BUNDLE/VERSION")
[ -n "$VERSION" ] || { echo 'cannot determine version' >&2; exit 1; }

mkdir -p "$OUT"
BUNDLE_NAME=$(basename "$BUNDLE")

# --- DEB ---------------------------------------------------------------------
if [ "$DO_DEB" = 1 ]; then
  command -v dpkg-deb >/dev/null 2>&1 || { echo 'dpkg-deb is required for DEB' >&2; exit 2; }
  PKG="$WORK/deb/harbor-transfer-portal"
  mkdir -p "$PKG/DEBIAN" "$PKG/opt" "$PKG/lib/systemd/system" \
    "$PKG/etc/default" "$PKG/var/lib/harbor-transfer-portal"
  cp -a "$BUNDLE" "$PKG/opt/harbor-transfer-portal"
  # dpkg-deb --root-owner-group sets ownership; chown would need root and the
  # build host runs unprivileged.
  install -m 0644 "$HERE/deb/systemd/harbor-transfer-portal.service" \
    "$PKG/lib/systemd/system/harbor-transfer-portal.service"
  sed "s/^Version: .*/Version: $VERSION/" "$HERE/deb/control" > "$PKG/DEBIAN/control"
  cat > "$PKG/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e
if ! getent group harbor-transfer-portal >/dev/null; then
  addgroup --system harbor-transfer-portal >/dev/null
fi
if ! getent passwd harbor-transfer-portal >/dev/null; then
  adduser --system --ingroup harbor-transfer-portal --home /opt/harbor-transfer-portal \
    --no-create-home --shell /usr/sbin/nologin harbor-transfer-portal >/dev/null
fi
chown -R harbor-transfer-portal:harbor-transfer-portal /opt/harbor-transfer-portal/data
chown -R harbor-transfer-portal:harbor-transfer-portal /var/lib/harbor-transfer-portal
systemctl daemon-reload
systemctl enable --now harbor-transfer-portal.service
EOF
  cat > "$PKG/DEBIAN/prerm" <<'EOF'
#!/bin/sh
set -e
if [ "$1" = remove ]; then
  systemctl --no-reload disable --now harbor-transfer-portal.service || true
fi
EOF
  chmod 0755 "$PKG/DEBIAN/postinst" "$PKG/DEBIAN/prerm"
  dpkg-deb --build --root-owner-group "$PKG" \
    "$OUT/harbor-transfer-portal_${VERSION}_amd64.deb" >/dev/null
  echo "built: $OUT/harbor-transfer-portal_${VERSION}_amd64.deb"
fi

# --- RPM ---------------------------------------------------------------------
if [ "$DO_RPM" = 1 ]; then
  command -v rpmbuild >/dev/null 2>&1 || { echo 'rpmbuild is required for RPM' >&2; exit 2; }
  TOP="$WORK/rpm"
  mkdir -p "$TOP/BUILD" "$TOP/BUILDROOT" "$TOP/RPMS" "$TOP/SOURCES" "$TOP/SPECS" "$TOP/SRPMS"
  tar -C "$WORK/bundle" -czf "$TOP/SOURCES/harbor-transfer-portal-native.tar.gz" "$BUNDLE_NAME"
  # The spec expects a fixed bundle directory name; normalise it.
  sed "s|^mv harbor-transfer-portal-native-linux-x86_64|mv $BUNDLE_NAME|" \
    "$HERE/rpm/harbor-transfer-portal.spec" > "$TOP/SPECS/harbor-transfer-portal.spec"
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
