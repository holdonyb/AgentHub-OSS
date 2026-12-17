#!/usr/bin/env bash
set -Eeuo pipefail

base_url=""
json="0"

usage() {
  cat <<'EOF'
Usage: check-docker-selfhost.sh --base-url URL [--json]

Check the local Docker control plane without requiring an authenticated owner.
EOF
}

fail() { printf '[agenthub-docker-check] ERROR: %s\n' "$*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --base-url) [[ -n "${2:-}" ]] || fail "Missing value for --base-url"; base_url="${2%/}"; shift 2 ;;
    --json) json="1"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) fail "Unknown argument: $1" ;;
  esac
done
[[ -n "$base_url" ]] || { usage; fail "--base-url is required"; }

curl_json() {
  local path="$1"
  curl --fail --silent --show-error --max-time 15 "$base_url$path"
}

health="$(curl_json /healthz)" || fail "healthz failed"
root_status="$(curl --silent --show-error --max-time 15 -o /dev/null -w '%{http_code}' "$base_url/")"
manifest_status="$(curl --silent --show-error --max-time 15 -o /dev/null -w '%{http_code}' "$base_url/downloads/workers/worker-bundles-manifest.json")"
[[ "$root_status" == "200" ]] || fail "Web root returned $root_status"
[[ "$manifest_status" == "200" ]] || fail "Worker manifest returned $manifest_status"

if [[ "$json" == "1" ]]; then
  printf '{"health":%s,"root_status":%s,"worker_manifest_status":%s}\n' "$health" "$root_status" "$manifest_status"
else
  printf 'healthz: %s\nroot: %s\nworker manifest: %s\n' "$health" "$root_status" "$manifest_status"
fi
