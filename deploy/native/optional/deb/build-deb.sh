#!/bin/sh
# OPTIONAL TEMPLATE - untested. Assemble a .deb from an already-built portable
# bundle. This is NOT the primary Linux artifact; the portable bundle is.
#
# Usage:
#   deploy/native/optional/deb/build-deb.sh <bundle-dir> [output-dir]
#
# Requires dpkg-deb (Debian/Ubuntu build host). The bundle must be the Linux
# build from deploy/native/build-portable.sh with an embedded runtime.
set -eu

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
BUNDLE=${1:-}
OUT=${2:-"$PWD/dist"}
[ -n "$BUNDLE" ] || { echo "usage: $0 <bundle-dir> [output-dir]" >&2; exit 2; }
[ -d "$BUNDLE" ] || { echo "bundle not found: $BUNDLE" >&2; exit 2; }
[ -f "$BUNDLE/run.sh" ] || { echo "$BUNDLE is not a Linux portable bundle (run.sh missing)" >&2; exit 2; }
command -v dpkg-deb >/dev/null 2>&1 || { echo 'dpkg-deb is required' >&2; exit 2; }

VERSION=$(cat "$BUNDLE/VERSION")
STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT HUP INT TERM

PKG="$STAGE/harbor-transfer-portal"
mkdir -p "$PKG/DEBIAN" "$PKG/opt" "$PKG/lib/systemd/system" \
  "$PKG/etc/default" "$PKG/var/lib/harbor-transfer-portal"
cp -a "$BUNDLE" "$PKG/opt/harbor-transfer-portal"
cp "$HERE/systemd/harbor-transfer-portal.service" "$PKG/lib/systemd/system/"
sed "s/^Version: .*/Version: $VERSION/" "$HERE/control" > "$PKG/DEBIAN/control"
printf 'HTP_BIND_HOST=127.0.0.1\nHTP_PORT=8000\n' > "$PKG/etc/default/harbor-transfer-portal"
cat > "$PKG/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e
systemctl daemon-reload || true
systemctl enable --now harbor-transfer-portal.service || true
EOF
cat > "$PKG/DEBIAN/prerm" <<'EOF'
#!/bin/sh
set -e
if [ "$1" = remove ]; then
  systemctl --no-reload disable --now harbor-transfer-portal.service || true
fi
EOF
chmod 0755 "$PKG/DEBIAN/postinst" "$PKG/DEBIAN/prerm"

mkdir -p "$OUT"
dpkg-deb --build --root-owner-group "$PKG" \
  "$OUT/harbor-transfer-portal_${VERSION}_amd64.deb"
echo "built: $OUT/harbor-transfer-portal_${VERSION}_amd64.deb"
