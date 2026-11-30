#!/usr/bin/env sh
# Cross-platform source checkout launcher (Linux / Docker Desktop Linux engine).
# Production offline releases use deploy/offline/install.sh instead.
set -eu

cd "$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"

fail() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 2
}

usage() {
  cat <<'HELP'
Harbor Transfer Portal — source checkout
  ./run.sh             first start / rebuild after git update (build + start)
  ./run.sh build       build images only, preserve containers and data
  ./run.sh build-plain verbose build log for diagnosing BuildKit/DNS failures
  ./run.sh build-clean verbose no-cache rebuild of images (keeps all data)
  ./run.sh start       start existing images WITHOUT building; wait for health
  ./run.sh doctor      check Git, Docker Engine and Compose v2
  ./run.sh status      list services and health
  ./run.sh logs        follow service logs (Ctrl+C to stop watching)
  ./run.sh stop        stop containers, KEEP persistent volumes
  ./run.sh help        show this help

Use separate .env, COMPOSE_PROJECT_NAME and PORTAL_VERSION for a test RC.
Never use 'docker compose down -v' on an installation with retained data.
HELP
}

action=${1:-up}
[ "$#" -le 1 ] || { usage; exit 2; }

case "$action" in
  up|build|build-plain|build-clean|start|doctor|status|logs|stop) ;;
  help|-h|--help) usage; exit 0 ;;
  *) usage; fail "unknown command: $action" ;;
esac

require() {
  command -v "$1" >/dev/null 2>&1 || fail "$1 not found on PATH"
}

revision() {
  git rev-parse --verify HEAD 2>/dev/null || fail 'Cannot determine Git SHA; use a Git checkout'
}

tag_version() {
  git describe --tags --exact-match HEAD 2>/dev/null | sed -n 's/^v\([0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*\)$/\1/p'
}

effective_version() {
  # A checkout of a release tag must not build "dev" images: prefer the exact
  # tag, but keep an explicit non-dev PORTAL_VERSION from the environment/.env.
  current=${PORTAL_VERSION:-$(sed -n 's/^PORTAL_VERSION=//p' .env 2>/dev/null | head -n 1)}
  current=${current:-dev}
  if [ "$current" = dev ]; then
    tagged=$(tag_version)
    if [ -n "$tagged" ]; then
      printf '%s' "$tagged"
      return 0
    fi
  fi
  printf '%s' "$current"
}

doctor() {
  require git
  require docker
  git --version
  docker --version
  docker compose version || fail 'Docker Compose v2 is required'
  docker info >/dev/null 2>&1 || fail 'Docker Engine not running; start Docker Desktop or Docker service'
  docker_os=$(docker info --format '{{.OSType}}') || fail 'Cannot inspect Docker engine'
  [ "$docker_os" = linux ] || fail 'Switch Docker Desktop to Linux containers'
  printf 'Docker engine: linux containers OK\n'
  if [ -f .env ] && [ ! -L .env ]; then
    printf '.env: existing configuration kept\n'
  elif [ -e .env ] || [ -L .env ]; then
    fail '.env must be a regular file (not directory/symlink)'
  else
    printf '.env: not created yet (first up will create it)\n'
  fi
}

ensure_env() {
  [ -e .env ] || [ -L .env ] || {
    [ -f .env.example ] || fail 'Missing .env.example'
    (umask 077; cp .env.example .env) || fail 'Failed to create .env'
    printf 'Created .env from template (existing values will not be overwritten).\n'
  }
  [ -f .env ] && [ ! -L .env ] || fail '.env must be a regular non-symlink file'
}

show_url() {
  port=${PORTAL_HTTP_PORT:-$(sed -n 's/^PORTAL_HTTP_PORT=//p' .env | head -n 1)}
  bind=${PORTAL_HTTP_BIND:-$(sed -n 's/^PORTAL_HTTP_BIND=//p' .env | head -n 1)}
  port=${port:-8080}
  bind=${bind:-127.0.0.1}
  printf 'Portal listener: http://%s:%s/  (Docs: /docs/)\n' "$bind" "$port"
  printf 'Product version: %s\n' "${release_version:-${PORTAL_VERSION:-dev}}"
  printf 'On a NEW database: login admin/admin and change the password immediately.\n'
}

build_images() {
  printf 'Building images for Git revision %s (version %s)...\n' "$vcs" "$release_version"
  case "$action" in
    build-plain)
      PORTAL_VERSION="$release_version" PORTAL_VCS_REF="$vcs" docker compose --progress plain build || fail \
        'Verbose build failed. Check BuildKit output, disk, DNS/proxy; no containers or volumes were removed'
      ;;
    build-clean)
      PORTAL_VERSION="$release_version" PORTAL_VCS_REF="$vcs" docker compose --progress plain build --no-cache || fail \
        'No-cache build failed. Check BuildKit output, disk, DNS/proxy; no containers or volumes were removed'
      ;;
    *)
      PORTAL_VERSION="$release_version" PORTAL_VCS_REF="$vcs" docker compose build || fail \
        'Image build failed. Run ./run.sh build-plain for full logs or build-clean if Docker layers are corrupt'
      ;;
  esac
}

wait_for_portal_api() {
  # Container health is not the same as the published API being reachable: the
  # frontend healthcheck covers static files, so probe the real endpoint.
  probe_port=${PORTAL_HTTP_PORT:-$(sed -n 's/^PORTAL_HTTP_PORT=//p' .env | head -n 1)}
  probe_bind=${PORTAL_HTTP_BIND:-$(sed -n 's/^PORTAL_HTTP_BIND=//p' .env | head -n 1)}
  probe_port=${probe_port:-8080}
  probe_bind=${probe_bind:-127.0.0.1}
  case "$probe_bind" in 0.0.0.0|::) probe_bind=127.0.0.1 ;; esac
  probe_url="http://${probe_bind}:${probe_port}/api/health"
  if ! command -v curl >/dev/null 2>&1; then
    printf 'curl not available; skipping published API readiness probe (%s)\n' "$probe_url"
    return 0
  fi
  printf 'Waiting for published API %s ...\n' "$probe_url"
  attempt=0
  while [ "$attempt" -lt 120 ]; do
    if curl --noproxy '*' --silent --fail --max-time 2 -o /dev/null "$probe_url" 2>/dev/null; then
      printf 'Published API ready: %s\n' "$probe_url"
      return 0
    fi
    attempt=$((attempt + 1))
    sleep 0.5
  done
  fail "Published API did not become ready at ${probe_url} within 60s; run ./run.sh status and ./run.sh logs"
}

start_images() {
  printf 'Starting prebuilt images (no build, no pull) ...\n'
  PORTAL_VERSION="$release_version" PORTAL_VCS_REF="$vcs" docker compose up -d --no-build --pull never --wait --wait-timeout 180 || fail \
    'Startup/health check failed. Run ./run.sh status and ./run.sh logs; build missing images with ./run.sh build'
  PORTAL_VERSION="$release_version" PORTAL_VCS_REF="$vcs" docker compose ps
  show_url
  wait_for_portal_api
  printf 'Published address (host:port):\\n'
  PORTAL_VERSION="$release_version" PORTAL_VCS_REF="$vcs" docker compose port frontend 8080 || fail 'Cannot determine published frontend port'
  printf 'Check UI revision matches %s (start does not rebuild stale images).\n' "$vcs"
}

doctor
if [ "$action" = doctor ]; then exit 0; fi
ensure_env
docker compose config -q || fail 'Compose configuration is invalid; check .env and compose.yaml'
vcs=$(revision)
release_version=$(effective_version)
if [ "$release_version" != "${PORTAL_VERSION:-$(sed -n 's/^PORTAL_VERSION=//p' .env | head -n 1)}" ]; then
  printf 'Using release version %s from Git tag (PORTAL_VERSION is dev).\n' "$release_version"
fi

case "$action" in
  up) build_images; start_images ;;
  build|build-plain|build-clean) build_images; printf 'Build complete. Start with ./run.sh start\n' ;;
  start) start_images ;;
  status) PORTAL_VERSION="$release_version" PORTAL_VCS_REF="$vcs" docker compose ps ;;
  logs) PORTAL_VERSION="$release_version" PORTAL_VCS_REF="$vcs" docker compose logs -f ;;
  stop) PORTAL_VERSION="$release_version" PORTAL_VCS_REF="$vcs" docker compose down; printf 'Stopped. Persistent volume preserved.\n' ;;
esac
