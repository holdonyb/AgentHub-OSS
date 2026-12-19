#!/usr/bin/env bash
set -Eeuo pipefail

install_root="/opt/agenthub"
project_name="agenthub"
source_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
public_base_url=""
domain=""
admin_email=""
http_bind="127.0.0.1"
http_port="8080"
enable_public="0"
skip_packages="0"
skip_build="0"

usage() {
  cat <<'EOF'
Usage: install-docker-selfhost.sh [options]

Install the AgentHub Docker control plane on one Linux host. The command is
safe to re-run. Existing .env and Docker volumes are preserved.

Options:
  --source-root PATH       Source checkout or extracted release directory
  --install-root PATH      Durable install directory, default /opt/agenthub
  --project-name NAME      Isolate Compose network/volumes, default agenthub
  --domain DOMAIN          Public DNS name. Enables Caddy HTTPS with --public
  --public-base-url URL    External URL, default http://localhost:8080 or https://DOMAIN
  --admin-email EMAIL      Recorded for the operator; DNS/ACME still need to be ready
  --http-bind ADDRESS      Host bind for the local web port, default 127.0.0.1
  --http-port PORT         Local web port, default 8080
  --public                 Enable Caddy on ports 80/443
  --skip-packages          Do not install Docker packages
  --skip-build             Start existing images without rebuilding
  -h, --help               Show this help
EOF
}

log() { printf '[agenthub-docker] %s\n' "$*"; }
fail() { printf '[agenthub-docker] ERROR: %s\n' "$*" >&2; exit 1; }
require_value() { [[ -n "${2:-}" ]] || fail "Missing value for $1"; }

random_hex() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 32
  else
    python3 - <<'PY'
import secrets
print(secrets.token_hex(32))
PY
  fi
}

random_token() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -base64 36 | tr -d '=+/\n' | cut -c1-48
  else
    python3 - <<'PY'
import secrets
print(secrets.token_urlsafe(36))
PY
  fi
}

install_packages() {
  if [[ "$skip_packages" == "1" ]]; then return; fi
  [[ "$(id -u)" -eq 0 ]] || fail "Docker package installation requires root. Use sudo or --skip-packages."
  command -v apt-get >/dev/null 2>&1 || fail "This installer currently supports Debian/Ubuntu hosts."
  log "installing Docker and Compose"
  apt-get update
  apt-get install -y ca-certificates curl openssl rsync tar docker.io docker-compose-v2 || \
    apt-get install -y ca-certificates curl openssl rsync tar docker.io docker-compose-plugin
  systemctl enable --now docker
}

copy_source_tree() {
  local source resolved_target
  source="$(cd "$source_root" && pwd -P)"
  mkdir -p "$install_root"
  resolved_target="$(cd "$install_root" && pwd -P)"
  if [[ "$source" == "$resolved_target" ]]; then return; fi
  log "copying source to $resolved_target"
  # Preserve unrelated files in a user-selected install root. Docker volumes
  # and .env are already excluded, and stale source files are harmless on the
  # next image build. Never let an installer erase a neighboring application.
  rsync -a \
    --exclude '.git' --exclude '.env' --exclude '.runtime' \
    --exclude 'node_modules' --exclude 'apps/*/node_modules' \
    --exclude 'apps/web/dist' --exclude 'data' \
    "$source"/ "$resolved_target"/
}

write_env_file() {
  local env_path="$install_root/.env"
  [[ -f "$env_path" ]] && { log "keeping existing env file: $env_path"; return; }
  local effective_url="$public_base_url"
  local secure="false"
  if [[ -z "$effective_url" ]]; then
    if [[ -n "$domain" ]]; then effective_url="https://$domain"; else effective_url="http://localhost:$http_port"; fi
  fi
  [[ "$effective_url" == https://* ]] && secure="true"
  log "writing production env file"
  cat >"$env_path" <<EOF
AGENTHUB_ENVIRONMENT=production
AGENTHUB_DATABASE_URL=sqlite+pysqlite:////var/lib/agenthub/agenthub.db
AGENTHUB_BOOTSTRAP_TOKEN=$(random_token)
AGENTHUB_WORKER_REGISTRATION_TOKEN=$(random_token)
AGENTHUB_SECRET_ENCRYPTION_KEY=$(random_hex)
AGENTHUB_PUBLIC_BASE_URL=$effective_url
AGENTHUB_COOKIE_SECURE=$secure
AGENTHUB_CORS_ORIGINS=$effective_url
AGENTHUB_RATE_LIMIT_ENABLED=true
AGENTHUB_RUNTIME_FABRIC_ENABLED=true
AGENTHUB_WORK_GRAPH_ENABLED=true
AGENTHUB_WORK_GRAPH_V2_API_ENABLED=true
AGENTHUB_WORK_GRAPH_V2_CANONICAL_WRITES_ENABLED=true
AGENTHUB_ORGANIZATION_ENABLED=true
AGENTHUB_ORCHESTRATION_V1_API_ENABLED=true
AGENTHUB_ORCHESTRATION_V1_WRITES_ENABLED=true
AGENTHUB_ORCHESTRATION_V1_SCHEDULER_ENABLED=false
AGENTHUB_HTTP_BIND=$http_bind
AGENTHUB_HTTP_PORT=$http_port
AGENTHUB_DOMAIN=$domain
EOF
  chmod 600 "$env_path"
}

compose() {
  local profile_args=()
  [[ "$enable_public" == "1" ]] && profile_args+=(--profile public)
  # Relative paths in the checked-in compose file are anchored at the
  # compose-file directory. Do not override that with --project-directory:
  # its `context: ..` would otherwise resolve to the parent of install_root.
  (cd "$install_root" && docker compose -p "$project_name" --env-file "$install_root/.env" -f deploy/docker-compose.selfhost.yml "${profile_args[@]}" "$@")
}

wait_for_health() {
  local url="http://127.0.0.1:$http_port/healthz"
  for _ in $(seq 1 60); do
    if curl --fail --silent --show-error "$url" >/dev/null 2>&1; then return; fi
    sleep 2
  done
  compose ps
  compose logs --tail=100 api web || true
  fail "AgentHub did not become healthy at $url"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --source-root) require_value "$1" "${2:-}"; source_root="$2"; shift 2 ;;
    --install-root) require_value "$1" "${2:-}"; install_root="$2"; shift 2 ;;
    --project-name) require_value "$1" "${2:-}"; project_name="$2"; shift 2 ;;
    --domain) require_value "$1" "${2:-}"; domain="$2"; shift 2 ;;
    --public-base-url) require_value "$1" "${2:-}"; public_base_url="$2"; shift 2 ;;
    --admin-email) require_value "$1" "${2:-}"; admin_email="$2"; shift 2 ;;
    --http-bind) require_value "$1" "${2:-}"; http_bind="$2"; shift 2 ;;
    --http-port) require_value "$1" "${2:-}"; http_port="$2"; shift 2 ;;
    --public) enable_public="1"; shift ;;
    --skip-packages) skip_packages="1"; shift ;;
    --skip-build) skip_build="1"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) fail "Unknown argument: $1" ;;
  esac
done

[[ -d "$source_root" ]] || fail "Source root does not exist: $source_root"
[[ "$project_name" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || fail "--project-name must contain only lowercase letters, numbers, hyphens, or underscores"
[[ "$enable_public" != "1" || -n "$domain" ]] || fail "--public requires --domain"
[[ "$enable_public" != "1" || -z "$public_base_url" || "$public_base_url" == https://* ]] || fail "--public requires an https public base URL"
install_packages
command -v docker >/dev/null 2>&1 || fail "Docker is not installed"
docker compose version >/dev/null 2>&1 || fail "Docker Compose v2 is not available"
copy_source_tree
write_env_file
cd "$install_root"
if [[ "$skip_build" == "1" ]]; then
  log "starting existing images"
  compose up -d
else
  log "building and starting AgentHub"
  compose up -d --build
fi
wait_for_health

effective_url="$public_base_url"
if [[ -z "$effective_url" ]]; then
  [[ -n "$domain" ]] && effective_url="https://$domain" || effective_url="http://localhost:$http_port"
fi
log "ready: $effective_url"
log "owner bootstrap token: sudo grep AGENTHUB_BOOTSTRAP_TOKEN $install_root/.env"
log "worker enrollment starts in Web → Add Worker; local files stay on the worker machine"
log "admin email recorded: ${admin_email:-not supplied}"
