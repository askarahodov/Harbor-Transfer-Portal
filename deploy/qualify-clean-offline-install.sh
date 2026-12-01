#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd -P)
CANONICAL_VERSION=$(sed -n 's/^__version__ = "\([A-Za-z0-9._-][A-Za-z0-9._-]*\)"$/\1/p' "$ROOT/backend/app/__init__.py")
VERSION=${1:-$CANONICAL_VERSION}
TMP=$(mktemp -d)
DIST="$TMP/dist"
ARCHIVE="$DIST/harbor-transfer-portal-v${VERSION}-offline-install.tar.gz"
BACKEND_IMAGE="harbor-transfer-portal-backend:$VERSION"
FRONTEND_IMAGE="harbor-transfer-portal-frontend:$VERSION"
VOLUME_NAME=harbor-transfer-portal_portal-data
NETWORK_NAME=harbor-transfer-portal_default
cleanup_enabled=0

fail() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

[ -n "$CANONICAL_VERSION" ] || fail 'cannot determine canonical release version'
[ "$VERSION" = "$CANONICAL_VERSION" ] \
  || fail "qualification version $VERSION does not match canonical $CANONICAL_VERSION"

cleanup() {
  status=$?
  set +e
  # Never mutate Docker if the disposable-host preflight did not pass.
  if [ "$cleanup_enabled" = 1 ]; then
    for kit in "$TMP/source/harbor-transfer-portal-v${VERSION}-offline-install" \
               "$TMP/target/harbor-transfer-portal-v${VERSION}-offline-install"; do
      if [ -f "$kit/compose.yaml" ] && [ -f "$kit/.env" ]; then
        docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
          down --remove-orphans --volumes >/dev/null 2>&1
      fi
    done
    docker volume rm -f "$VOLUME_NAME" >/dev/null 2>&1
    docker network rm "$NETWORK_NAME" >/dev/null 2>&1
    docker image rm -f "$BACKEND_IMAGE" "$FRONTEND_IMAGE" >/dev/null 2>&1
  fi
  rm -rf "$TMP"
  trap - EXIT HUP INT TERM
  exit "$status"
}
trap cleanup EXIT HUP INT TERM

require_command() {
  command -v "$1" >/dev/null 2>&1 || fail "required command not found: $1"
}

frontend_container_base() {
  printf '%s\n' 'http://127.0.0.1:8080'
}

for command in docker tar sha256sum stat; do
  require_command "$command"
done

docker info >/dev/null 2>&1 || fail 'Docker Engine is not available'
docker compose version >/dev/null 2>&1 || fail 'Docker Compose v2 is not available'

case "$VERSION" in
  *[!A-Za-z0-9._-]*|'') fail 'VERSION contains unsupported characters' ;;
esac

assert_clean_runtime() {
  # A failed Docker query is not proof that resources are absent.
  volumes=$(docker volume ls --format '{{.Name}}') || fail 'cannot inventory Docker volumes'
  networks=$(docker network ls --format '{{.Name}}') || fail 'cannot inventory Docker networks'
  containers=$(docker ps -a --format '{{.Names}}') || fail 'cannot inventory Docker containers'
  if printf '%s\n' "$volumes" | grep -Fx "$VOLUME_NAME" >/dev/null; then
    fail "qualification volume already exists: $VOLUME_NAME"
  fi
  if printf '%s\n' "$networks" | grep -Fx "$NETWORK_NAME" >/dev/null; then
    fail "qualification network already exists: $NETWORK_NAME"
  fi
  if printf '%s\n' "$containers" | grep -E '^harbor-transfer-portal-(backend|frontend)-1
}

assert_release_images_absent() {
  images=$(docker image ls --format '{{.Repository}}:{{.Tag}}') || fail 'cannot inventory Docker images'
  if printf '%s\n' "$images" | grep -Fx "$BACKEND_IMAGE" >/dev/null; then
    fail "release backend image unexpectedly exists before install: $BACKEND_IMAGE"
  fi
  if printf '%s\n' "$images" | grep -Fx "$FRONTEND_IMAGE" >/dev/null; then
    fail "release frontend image unexpectedly exists before install: $FRONTEND_IMAGE"
  fi
}

assert_release_image_identity() {
  for image in "$BACKEND_IMAGE" "$FRONTEND_IMAGE"; do
    image_version=$(docker image inspect \
      --format '{{ index .Config.Labels "org.opencontainers.image.version" }}' "$image")
    [ "$image_version" = "$VERSION" ] \
      || fail "loaded image version mismatch for $image: $image_version"
  done
}

wait_runtime() {
  kit=$1
  base=$(frontend_container_base)
  attempts=0
  while [ "$attempts" -lt 30 ]; do
    if docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
      exec -T frontend wget -q -O /dev/null "$base/healthz" >/dev/null 2>&1 \
      && docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
        exec -T backend python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=2).read()" >/dev/null 2>&1; then
      return 0
    fi
    attempts=$((attempts + 1))
    sleep 2
  done
  fail 'offline-installed runtime did not become healthy'
}

verify_port_publication() {
  kit=$1
  frontend_id=$(docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" ps -q frontend)
  backend_id=$(docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" ps -q backend)
  frontend_bindings=$(docker inspect --format '{{json .HostConfig.PortBindings}}' "$frontend_id")
  backend_bindings=$(docker inspect --format '{{json .HostConfig.PortBindings}}' "$backend_id")
  case "$frontend_bindings" in
    *'"8080/tcp"'*) ;;
    *) fail "offline runtime did not publish frontend port 8080: $frontend_bindings" ;;
  esac
  case "$backend_bindings" in
    *'"8000/tcp"'*) fail "offline runtime unexpectedly publishes backend port 8000: $backend_bindings" ;;
  esac
}

verify_install() {
  contour=$1
  kit=$2
  base=$(frontend_container_base)

  [ -f "$kit/.env" ] && [ ! -L "$kit/.env" ] || fail 'installer did not create a regular .env'
  mode=$(stat -c '%a' "$kit/.env")
  [ "$mode" = 600 ] || fail "installer created .env with unexpected mode: $mode"
  grep -Fx "PORTAL_CONTOUR=$contour" "$kit/.env" >/dev/null || fail "installed contour is not $contour"
  grep -Fx "PORTAL_VERSION=$VERSION" "$kit/.env" >/dev/null || fail 'installed version does not match release kit'
  grep -Fx 'PORTAL_HTTP_BIND=127.0.0.1' "$kit/.env" >/dev/null \
    || fail 'installed browser listener is not loopback-only by default'
  grep -Fx 'PORTAL_BROWSER_SCHEME=http' "$kit/.env" >/dev/null \
    || fail 'installed browser scheme is not explicit HTTP diagnostic default'
  grep -Eq '^JWT_SECRET=[0-9a-f]{64,}$' "$kit/.env" || fail 'installer did not generate a strong JWT secret'
  grep -Fx "$VERSION" "$kit/release-version.txt" >/dev/null || fail 'release-version.txt mismatch'
  grep -F "\"version\": \"$VERSION\"" "$kit/release-manifest.json" >/dev/null \
    || fail 'release manifest version mismatch'

  docker image inspect "$BACKEND_IMAGE" >/dev/null 2>&1 || fail 'bundled backend image was not loaded'
  docker image inspect "$FRONTEND_IMAGE" >/dev/null 2>&1 || fail 'bundled frontend image was not loaded'
  assert_release_image_identity

  wait_runtime "$kit"
  verify_port_publication "$kit"
  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T frontend wget -q -O - "http://backend:8000/api/health" \
    | grep -F '"status":"ok"' >/dev/null
  health=$(docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T frontend wget -q -O - "$base/api/health")
  printf '%s' "$health" | grep -F '"status":"ok"' >/dev/null
  printf '%s' "$health" | grep -F "\"version\":\"$VERSION\"" >/dev/null \
    || fail 'installed runtime version does not match release kit'
  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T frontend wget -q -O - "$base/runtime-config.js" \
    | grep -F "contour: '$contour'" >/dev/null
  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T backend python -m alembic -c /app/alembic.ini current --check-heads >/dev/null
  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T backend sh -c "skopeo --version | grep -F '1.9.3' >/dev/null"
  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T backend sh -c "helm version --short | grep -F 'v3.22.0' >/dev/null"
}

qualify_contour() {
  contour=$1
  destination=$2

  assert_clean_runtime
  assert_release_images_absent
  mkdir -p "$destination"
  tar -xzf "$ARCHIVE" -C "$destination"
  kit="$destination/harbor-transfer-portal-v${VERSION}-offline-install"
  [ -x "$kit/install.sh" ] || fail 'release install.sh is missing or not executable'

  printf 'Qualifying clean offline install for %s...\n' "$contour"
  (
    cd "$kit"
    PORTAL_CONTOUR="$contour" sh ./install.sh
  )
  verify_install "$contour" "$kit"

  env_before=$(sha256sum "$kit/.env" | awk '{print $1}')
  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T backend sh -c "printf 'clean-install-persistent\\n' > /app/data/.clean-install-qualification"

  # Re-running the documented command for the same version must preserve config and state.
  (
    cd "$kit"
    PORTAL_CONTOUR="$contour" sh ./install.sh >/dev/null
  )
  env_after=$(sha256sum "$kit/.env" | awk '{print $1}')
  [ "$env_before" = "$env_after" ] || fail 'matching-version installer rerun changed .env'
  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T backend test -f /app/data/.clean-install-qualification

  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" restart >/dev/null
  wait_runtime "$kit"
  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T backend test -f /app/data/.clean-install-qualification

  # Exercise the real backup/restore path on the clean host, including the
  # restricted temporary archive mount used by the restore helper container.
  backup_archive=$(cd "$kit" && sh ./backup.sh)
  [ -f "$backup_archive" ] && [ -f "$backup_archive.sha256" ] \
    || fail 'clean-host backup did not produce archive and checksum sidecar'
  (
    cd "$(dirname "$backup_archive")"
    sha256sum -c "$(basename "$backup_archive").sha256" >/dev/null
  )
  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T backend sh -c "printf 'mutated-after-backup\\n' > /app/data/.clean-install-qualification"
  (
    cd "$kit"
    sh ./restore.sh "$backup_archive" --confirm-restore "$kit"
  )
  wait_runtime "$kit"
  restored_marker=$(docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T backend cat /app/data/.clean-install-qualification | tr -d '\r\n')
  [ "$restored_marker" = clean-install-persistent ] \
    || fail 'clean-host restore did not recover persistent data from backup'

  # CI qualification intentionally tears down this isolated test installation completely
  # before exercising the same immutable archive in the opposite contour.
  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    down --remove-orphans --volumes >/dev/null
  docker image rm -f "$BACKEND_IMAGE" "$FRONTEND_IMAGE" >/dev/null
  assert_clean_runtime
  assert_release_images_absent
}

publish_qualified_release() {
  output_dir=${PORTAL_RELEASE_OUTPUT_DIR:-}
  [ -n "$output_dir" ] || return 0

  case "$output_dir" in
    "$TMP"|"$TMP"/*) fail 'PORTAL_RELEASE_OUTPUT_DIR must be outside qualification temporary directory' ;;
  esac

  mkdir -p "$output_dir"
  [ -d "$output_dir" ] && [ ! -L "$output_dir" ] \
    || fail 'PORTAL_RELEASE_OUTPUT_DIR must be a regular directory'

  output_archive="$output_dir/$(basename "$ARCHIVE")"
  output_checksum="$output_archive.sha256"
  [ ! -e "$output_archive" ] && [ ! -e "$output_checksum" ] \
    || fail 'qualified release output already exists'

  cp "$ARCHIVE" "$output_archive"
  cp "$ARCHIVE.sha256" "$output_checksum"
  chmod 0644 "$output_archive" "$output_checksum"
  (
    cd "$output_dir"
    sha256sum -c "$(basename "$output_checksum")" >/dev/null
  )
  printf 'Qualified release output preserved in %s\n' "$output_dir"
}

cd "$ROOT"
# This qualification is for an exclusive, disposable Docker host only.
# Establish absence of fixed-name resources before arming destructive cleanup.
assert_clean_runtime
assert_release_images_absent
cleanup_enabled=1

printf 'Build phase: creating release images and immutable offline kit...\n'
sh deploy/build-release-images.sh "$VERSION"
mkdir -p "$DIST"
sh deploy/build-offline-kit.sh "$VERSION" "$DIST"
[ -f "$ARCHIVE" ] || fail 'offline release archive was not created'
[ -f "$ARCHIVE.sha256" ] || fail 'offline release archive checksum was not created'
(
  cd "$DIST"
  sha256sum -c "$(basename "$ARCHIVE").sha256" >/dev/null
)

# Install phase boundary: the release-tagged images are deliberately absent.
docker image rm -f "$BACKEND_IMAGE" "$FRONTEND_IMAGE" >/dev/null
assert_release_images_absent

qualify_contour SOURCE "$TMP/source"
qualify_contour TARGET "$TMP/target"
publish_qualified_release

printf 'Clean-host offline install qualification passed for SOURCE and TARGET using the same archive.\n'
 >/dev/null; then
    fail 'qualification containers already exist before install'
  fi
}

assert_release_images_absent() {
  if docker image inspect "$BACKEND_IMAGE" >/dev/null 2>&1; then
    fail "release backend image unexpectedly exists before install: $BACKEND_IMAGE"
  fi
  if docker image inspect "$FRONTEND_IMAGE" >/dev/null 2>&1; then
    fail "release frontend image unexpectedly exists before install: $FRONTEND_IMAGE"
  fi
}

assert_release_image_identity() {
  for image in "$BACKEND_IMAGE" "$FRONTEND_IMAGE"; do
    image_version=$(docker image inspect \
      --format '{{ index .Config.Labels "org.opencontainers.image.version" }}' "$image")
    [ "$image_version" = "$VERSION" ] \
      || fail "loaded image version mismatch for $image: $image_version"
  done
}

wait_runtime() {
  kit=$1
  base=$(frontend_container_base)
  attempts=0
  while [ "$attempts" -lt 30 ]; do
    if docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
      exec -T frontend wget -q -O /dev/null "$base/healthz" >/dev/null 2>&1 \
      && docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
        exec -T backend python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=2).read()" >/dev/null 2>&1; then
      return 0
    fi
    attempts=$((attempts + 1))
    sleep 2
  done
  fail 'offline-installed runtime did not become healthy'
}

verify_port_publication() {
  kit=$1
  frontend_id=$(docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" ps -q frontend)
  backend_id=$(docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" ps -q backend)
  frontend_bindings=$(docker inspect --format '{{json .HostConfig.PortBindings}}' "$frontend_id")
  backend_bindings=$(docker inspect --format '{{json .HostConfig.PortBindings}}' "$backend_id")
  case "$frontend_bindings" in
    *'"8080/tcp"'*) ;;
    *) fail "offline runtime did not publish frontend port 8080: $frontend_bindings" ;;
  esac
  case "$backend_bindings" in
    *'"8000/tcp"'*) fail "offline runtime unexpectedly publishes backend port 8000: $backend_bindings" ;;
  esac
}

verify_install() {
  contour=$1
  kit=$2
  base=$(frontend_container_base)

  [ -f "$kit/.env" ] && [ ! -L "$kit/.env" ] || fail 'installer did not create a regular .env'
  mode=$(stat -c '%a' "$kit/.env")
  [ "$mode" = 600 ] || fail "installer created .env with unexpected mode: $mode"
  grep -Fx "PORTAL_CONTOUR=$contour" "$kit/.env" >/dev/null || fail "installed contour is not $contour"
  grep -Fx "PORTAL_VERSION=$VERSION" "$kit/.env" >/dev/null || fail 'installed version does not match release kit'
  grep -Fx 'PORTAL_HTTP_BIND=127.0.0.1' "$kit/.env" >/dev/null \
    || fail 'installed browser listener is not loopback-only by default'
  grep -Fx 'PORTAL_BROWSER_SCHEME=http' "$kit/.env" >/dev/null \
    || fail 'installed browser scheme is not explicit HTTP diagnostic default'
  grep -Eq '^JWT_SECRET=[0-9a-f]{64,}$' "$kit/.env" || fail 'installer did not generate a strong JWT secret'
  grep -Fx "$VERSION" "$kit/release-version.txt" >/dev/null || fail 'release-version.txt mismatch'
  grep -F "\"version\": \"$VERSION\"" "$kit/release-manifest.json" >/dev/null \
    || fail 'release manifest version mismatch'

  docker image inspect "$BACKEND_IMAGE" >/dev/null 2>&1 || fail 'bundled backend image was not loaded'
  docker image inspect "$FRONTEND_IMAGE" >/dev/null 2>&1 || fail 'bundled frontend image was not loaded'
  assert_release_image_identity

  wait_runtime "$kit"
  verify_port_publication "$kit"
  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T frontend wget -q -O - "http://backend:8000/api/health" \
    | grep -F '"status":"ok"' >/dev/null
  health=$(docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T frontend wget -q -O - "$base/api/health")
  printf '%s' "$health" | grep -F '"status":"ok"' >/dev/null
  printf '%s' "$health" | grep -F "\"version\":\"$VERSION\"" >/dev/null \
    || fail 'installed runtime version does not match release kit'
  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T frontend wget -q -O - "$base/runtime-config.js" \
    | grep -F "contour: '$contour'" >/dev/null
  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T backend python -m alembic -c /app/alembic.ini current --check-heads >/dev/null
  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T backend sh -c "skopeo --version | grep -F '1.9.3' >/dev/null"
  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T backend sh -c "helm version --short | grep -F 'v3.22.0' >/dev/null"
}

qualify_contour() {
  contour=$1
  destination=$2

  assert_clean_runtime
  assert_release_images_absent
  mkdir -p "$destination"
  tar -xzf "$ARCHIVE" -C "$destination"
  kit="$destination/harbor-transfer-portal-v${VERSION}-offline-install"
  [ -x "$kit/install.sh" ] || fail 'release install.sh is missing or not executable'

  printf 'Qualifying clean offline install for %s...\n' "$contour"
  (
    cd "$kit"
    PORTAL_CONTOUR="$contour" sh ./install.sh
  )
  verify_install "$contour" "$kit"

  env_before=$(sha256sum "$kit/.env" | awk '{print $1}')
  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T backend sh -c "printf 'clean-install-persistent\\n' > /app/data/.clean-install-qualification"

  # Re-running the documented command for the same version must preserve config and state.
  (
    cd "$kit"
    PORTAL_CONTOUR="$contour" sh ./install.sh >/dev/null
  )
  env_after=$(sha256sum "$kit/.env" | awk '{print $1}')
  [ "$env_before" = "$env_after" ] || fail 'matching-version installer rerun changed .env'
  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T backend test -f /app/data/.clean-install-qualification

  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" restart >/dev/null
  wait_runtime "$kit"
  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T backend test -f /app/data/.clean-install-qualification

  # Exercise the real backup/restore path on the clean host, including the
  # restricted temporary archive mount used by the restore helper container.
  backup_archive=$(cd "$kit" && sh ./backup.sh)
  [ -f "$backup_archive" ] && [ -f "$backup_archive.sha256" ] \
    || fail 'clean-host backup did not produce archive and checksum sidecar'
  (
    cd "$(dirname "$backup_archive")"
    sha256sum -c "$(basename "$backup_archive").sha256" >/dev/null
  )
  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T backend sh -c "printf 'mutated-after-backup\\n' > /app/data/.clean-install-qualification"
  (
    cd "$kit"
    sh ./restore.sh "$backup_archive" --confirm-restore "$kit"
  )
  wait_runtime "$kit"
  restored_marker=$(docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    exec -T backend cat /app/data/.clean-install-qualification | tr -d '\r\n')
  [ "$restored_marker" = clean-install-persistent ] \
    || fail 'clean-host restore did not recover persistent data from backup'

  # CI qualification intentionally tears down this isolated test installation completely
  # before exercising the same immutable archive in the opposite contour.
  docker compose --env-file "$kit/.env" -f "$kit/compose.yaml" \
    down --remove-orphans --volumes >/dev/null
  docker image rm -f "$BACKEND_IMAGE" "$FRONTEND_IMAGE" >/dev/null
  assert_clean_runtime
  assert_release_images_absent
}

publish_qualified_release() {
  output_dir=${PORTAL_RELEASE_OUTPUT_DIR:-}
  [ -n "$output_dir" ] || return 0

  case "$output_dir" in
    "$TMP"|"$TMP"/*) fail 'PORTAL_RELEASE_OUTPUT_DIR must be outside qualification temporary directory' ;;
  esac

  mkdir -p "$output_dir"
  [ -d "$output_dir" ] && [ ! -L "$output_dir" ] \
    || fail 'PORTAL_RELEASE_OUTPUT_DIR must be a regular directory'

  output_archive="$output_dir/$(basename "$ARCHIVE")"
  output_checksum="$output_archive.sha256"
  [ ! -e "$output_archive" ] && [ ! -e "$output_checksum" ] \
    || fail 'qualified release output already exists'

  cp "$ARCHIVE" "$output_archive"
  cp "$ARCHIVE.sha256" "$output_checksum"
  chmod 0644 "$output_archive" "$output_checksum"
  (
    cd "$output_dir"
    sha256sum -c "$(basename "$output_checksum")" >/dev/null
  )
  printf 'Qualified release output preserved in %s\n' "$output_dir"
}

cd "$ROOT"
assert_clean_runtime

printf 'Build phase: creating release images and immutable offline kit...\n'
sh deploy/build-release-images.sh "$VERSION"
mkdir -p "$DIST"
sh deploy/build-offline-kit.sh "$VERSION" "$DIST"
[ -f "$ARCHIVE" ] || fail 'offline release archive was not created'
[ -f "$ARCHIVE.sha256" ] || fail 'offline release archive checksum was not created'
(
  cd "$DIST"
  sha256sum -c "$(basename "$ARCHIVE").sha256" >/dev/null
)

# Install phase boundary: the release-tagged images are deliberately absent.
docker image rm -f "$BACKEND_IMAGE" "$FRONTEND_IMAGE" >/dev/null
assert_release_images_absent

qualify_contour SOURCE "$TMP/source"
qualify_contour TARGET "$TMP/target"
publish_qualified_release

printf 'Clean-host offline install qualification passed for SOURCE and TARGET using the same archive.\n'
