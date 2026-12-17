#!/usr/bin/env bash
set -Eeuo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd -P || true)"
repo_root="$(cd "$script_dir/.." 2>/dev/null && pwd -P || true)"

# The website publishes this file as a standalone bootstrap. When it is
# executed from a checkout, use that checkout. When it is streamed with
# `curl | bash`, fetch a source archive first.
if [[ -f "$repo_root/scripts/install-selfhost-linux.sh" ]]; then
  exec bash "$repo_root/scripts/install-selfhost-linux.sh" "$@"
fi

repo_url="${AGENTHUB_REPO_URL:-https://github.com/holdonyb/AgentHub-OSS.git}"
source_ref="${AGENTHUB_SOURCE_REF:-main}"
for command_name in curl tar; do
  if ! command -v "$command_name" >/dev/null 2>&1; then
    printf 'AgentHub installer requires %s. Install it and retry.\n' "$command_name" >&2
    exit 1
  fi
done

archive_url="${repo_url%.git}/archive/refs/heads/${source_ref}.tar.gz"
temp_root="$(mktemp -d "${TMPDIR:-/tmp}/agenthub-install.XXXXXX")"
cleanup() { rm -rf "$temp_root"; }
trap cleanup EXIT
archive_path="$temp_root/source.tar.gz"
curl --fail --silent --show-error --location --retry 3 "$archive_url" -o "$archive_path"
tar -xzf "$archive_path" -C "$temp_root"
source_root="$(find "$temp_root" -mindepth 1 -maxdepth 1 -type d -name 'AgentHub-OSS-*' -print -quit)"
if [[ -z "$source_root" || ! -f "$source_root/scripts/install-selfhost-linux.sh" ]]; then
  printf '%s\n' "Unable to fetch AgentHub source from $archive_url" >&2
  exit 1
fi
exec bash "$source_root/scripts/install-selfhost-linux.sh" --source-root "$source_root" "$@"
