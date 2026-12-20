#!/usr/bin/env bash
set -Eeuo pipefail

domain=""
site_root="/var/www/agenthub-site"
github_repo="YOUR_ORG/AgentHub-OSS"
hosted_app_url="${AGENTHUB_HOSTED_APP_URL:-}"
app_vhost="auto"
downloads_dir=""
nginx_available_dir="/etc/nginx/sites-available"
nginx_enabled_dir="/etc/nginx/sites-enabled"
cert_dir=""
keep_releases="5"
render_only="0"
rollback="0"
require_downloads="0"
registration_closed="0"
source_revision=""
script_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source_root="$script_root"

staging=""
pending_conf=""
conf_backup=""
legacy_layout="0"
release_id_pattern='^[0-9]{8}T[0-9]{6}Z-[0-9]+$'

usage() {
  cat <<'EOF'
Usage: deploy-website.sh --domain myagenthub.dev --github-repo OWNER/REPO [options]
       deploy-website.sh --rollback [--site-root PATH]

Publish the static AgentHub website and its nginx vhost for the public root domain.

Every run renders the whole website/ tree into a new release directory, checks
it, and only then switches the "current" link in one step. A failed render or a
rejected nginx configuration leaves the live site untouched.

Options:
  --domain DOMAIN                 Root domain, for example myagenthub.dev
  --github-repo OWNER/REPO        Repository that hosts the releases and docs
  --hosted-app-url URL            Trusted https:// origin of the hosted app. Optional;
                                  defaults to AGENTHUB_HOSTED_APP_URL. Without it the
                                  site only offers the self-hosted path
  --app-vhost MODE                app.DOMAIN: auto (default), placeholder, redirect, none.
                                  auto never claims a host name that the hosted app owns
  --site-root PATH                Site root, default /var/www/agenthub-site
  --downloads-dir PATH            Release downloads served at /downloads/, default
                                  SITE_ROOT/downloads. The directory must be named downloads
  --require-downloads             Require linked files and verify hosted client hashes
  --registration-closed           Keep login and downloads, hide sign-up while enrollment is paused
  --source-revision SHA           Full Git revision when deploying a source archive
  --cert-dir PATH                 TLS cert directory, default /etc/letsencrypt/live/DOMAIN
  --nginx-available-dir PATH      Nginx sites-available dir, default /etc/nginx/sites-available
  --nginx-enabled-dir PATH        Nginx sites-enabled dir, default /etc/nginx/sites-enabled
  --source-root PATH              Repository root, default current repo root
  --keep-releases N               Releases kept, default 5 (always keep current and previous)
  --render-only                   Render and switch inside the given paths only. Skips
                                  nginx -t and the reload, so it needs no root
  --rollback                      Switch back to the previous release and exit
  -h, --help                      Show this help
EOF
}

log() {
  printf '[agenthub-website] %s\n' "$*"
}

fail() {
  printf '[agenthub-website] ERROR: %s\n' "$*" >&2
  exit 1
}

require_value() {
  local key="$1"
  local value="${2:-}"
  if [[ -z "$value" ]]; then
    fail "Missing value for $key"
  fi
}

cleanup() {
  if [[ -n "$staging" && "$staging" == */releases/.staging-* && -d "$staging" ]]; then
    rm -rf -- "$staging"
  fi
  if [[ -n "$pending_conf" && -f "$pending_conf" ]]; then
    rm -f -- "$pending_conf"
  fi
}
trap cleanup EXIT

# Renders website/ into one release directory and verifies it. Nothing is
# published unless every check passes.
build_release() {
  python3 - "$source_root" "$1" "$release_id" "$github_repo" "$hosted_app_url" "$downloads_dir" "$require_downloads" "$source_revision" "$registration_closed" <<'AGENTHUB_WEBSITE_BUILD'
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

source_root = Path(sys.argv[1])
target = Path(sys.argv[2])
release_id, github_repo, hosted_app_url, downloads_dir, require_downloads, source_revision = sys.argv[3:9]
registration_closed = sys.argv[9:10] == ["1"]
website = source_root / "website"
PREFIX = "[agenthub-website]"

# Deploy-time values. This table is the whole substitution contract with
# website/: any other __AGENTHUB_*__ token stops the deploy.
SUBSTITUTIONS = {
    "__AGENTHUB_GITHUB_REPO__": github_repo,
    "__AGENTHUB_HOSTED_APP_URL__": hosted_app_url,
}
PLACEHOLDER = re.compile(r"__AGENTHUB_[A-Z0-9_]+__")
TEXT_TYPES = {".html", ".htm", ".css", ".js", ".mjs", ".json", ".webmanifest", ".xml", ".txt", ".svg"}
BINARY_TYPES = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".ico",
    ".woff", ".woff2", ".ttf", ".otf", ".mp4", ".webm", ".pdf", ".map",
}
DEVELOPMENT_DIRS = {"node_modules", "tests", "test", "__tests__", "__pycache__"}
DEVELOPMENT_FILES = {"package.json", "package-lock.json", "tsconfig.json", "Thumbs.db"}
INSTALL_SCRIPTS = (
    ("scripts/install.sh", "install.sh", 0o755),
    ("scripts/install-docker.sh", "install-docker.sh", 0o755),
    ("scripts/install-docker.ps1", "install-docker.ps1", 0o644),
)
# Published under /assets/ for as long as the site has existed. They stay
# available so links shared earlier keep working.
STABLE_ASSETS = (
    "agenthub-readme-hero.png",
    "agenthub-architecture-overview.png",
    "agenthub-release-showcase.svg",
    "agenthub-android-login-raw.png",
    "agenthub-android-approval-real.png",
    "agenthub-web-approval-real.png",
    "agenthub-web-codex-real.png",
    "agenthub-web-worker-status-real.png",
    "agenthub-mark.svg",
    "agenthub-icon.png",
)
SHARED_ASSET_ROOTS = (source_root / "docs" / "assets", source_root / "assets" / "brand", source_root / "assets")

problems = []
notices = []
published = {}
hosted_token_uses = 0


def publish(relative, data, mode=0o644):
    destination = target / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data)
    os.chmod(destination, mode)
    published[relative] = destination


def is_development_file(name):
    return (
        name.startswith(".")
        or name in DEVELOPMENT_FILES
        or name.endswith((".md", "~", ".swp", ".orig", ".bak"))
        or ".test." in name
        or ".spec." in name
    )


def shared_asset(name):
    for root in SHARED_ASSET_ROOTS:
        candidate = root / name
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    return None


class References(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found = []

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if not value:
                continue
            if name in ("href", "src", "poster", "xlink:href"):
                self.found.append(value)
            elif name == "srcset":
                for candidate in value.split(","):
                    parts = candidate.split()
                    if parts:
                        self.found.append(parts[0])


CSS_URL = re.compile(r"url\(\s*(['\"]?)([^'\")]+)\1\s*\)")
CSS_IMPORT = re.compile(r"@import\s+(['\"])([^'\"]+)\1")


def references_in(relative, text):
    if relative.endswith((".html", ".htm")):
        parser = References()
        parser.feed(text)
        parser.close()
        return parser.found
    if relative.endswith(".css"):
        return [match[1] for match in CSS_URL.findall(text)] + [match[1] for match in CSS_IMPORT.findall(text)]
    return []


def site_path(reference, page):
    """The site path a reference points at, or None when it leaves this site."""
    value = reference.strip()
    if not value or value.startswith("#") or value.startswith("//"):
        return None
    parts = urlsplit(value)
    if parts.scheme or parts.netloc:
        return None
    path = unquote(parts.path)
    if not path:
        return None
    if not path.startswith("/"):
        path = "/" + page.rpartition("/")[0] + "/" + path
    segments = []
    for segment in path.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if not segments:
                return "/../"
            segments.pop()
            continue
        segments.append(segment)
    normalized = "/" + "/".join(segments)
    if path.endswith("/") and segments:
        normalized += "/"
    return normalized


def is_published(path):
    relative = path.lstrip("/")
    if not relative or path.endswith("/"):
        return relative + "index.html" in published
    return relative in published or relative + "/index.html" in published


if not (website / "index.html").is_file():
    print(f"{PREFIX} ERROR: {website} has no index.html", file=sys.stderr)
    raise SystemExit(1)

pages = {}
for directory, subdirectories, files in os.walk(website):
    base = Path(directory)
    kept = []
    for name in sorted(subdirectories):
        child = base / name
        relative = child.relative_to(website).as_posix()
        if child.is_symlink():
            problems.append(f"website/{relative} is a symbolic link; publish real files only")
        elif name in DEVELOPMENT_DIRS or (name.startswith(".") and name != ".well-known"):
            notices.append(f"not published (development files): website/{relative}/")
        else:
            kept.append(name)
    subdirectories[:] = kept
    for name in sorted(files):
        path = base / name
        relative = path.relative_to(website).as_posix()
        suffix = path.suffix.lower()
        if path.is_symlink():
            problems.append(f"website/{relative} is a symbolic link; publish real files only")
        elif is_development_file(name):
            notices.append(f"not published (development file): website/{relative}")
        elif relative == "site-release.json" or relative in {entry[1] for entry in INSTALL_SCRIPTS}:
            problems.append(f"website/{relative} collides with a file that the deploy publishes itself")
        elif suffix in TEXT_TYPES:
            try:
                text = path.read_bytes().decode("utf-8")
            except UnicodeDecodeError:
                problems.append(f"website/{relative} is not valid UTF-8")
                continue
            hosted_token_uses += text.count("__AGENTHUB_HOSTED_APP_URL__")
            for token, value in SUBSTITUTIONS.items():
                text = text.replace(token, value)
            if registration_closed and suffix == ".html":
                text = text.replace("<head>", '<head>\n    <meta name="agenthub:registration" content="closed" />', 1)
                # Do not leave a working sign-up link in old or script-free browsers.
                text = re.sub(r'<a\b[^>]*\bdata-app-entry="register"[^>]*>[^<]*</a>', "", text)
            unknown = sorted(set(PLACEHOLDER.findall(text)))
            if unknown:
                problems.append(f"website/{relative} uses placeholders the deploy does not provide: {', '.join(unknown)}")
                continue
            publish(relative, text.encode("utf-8"))
            pages[relative] = text
        elif suffix in BINARY_TYPES:
            publish(relative, path.read_bytes())
        else:
            problems.append(f"website/{relative} is not a published file type; move it out of website/ or add its type to scripts/deploy-website.sh")

# Tie each document to its JS and CSS, even if a browser has the previous
# release cached. Hash the published bytes, after deploy-time substitutions.
for asset in ("styles.css", "site.js"):
    if asset not in published:
        continue
    digest = hashlib.sha256(published[asset].read_bytes()).hexdigest()[:16]
    for relative, document in list(pages.items()):
        if not relative.endswith((".html", ".htm")):
            continue
        updated = document.replace(f'"/{asset}"', f'"/{asset}?v={digest}"')
        if updated != document:
            pages[relative] = updated
            publish(relative, updated.encode("utf-8"))

for source, name, mode in INSTALL_SCRIPTS:
    path = source_root / source
    if not path.is_file():
        problems.append(f"{source} is missing; the site publishes it as /{name}")
        continue
    data = path.read_bytes()
    if name.endswith(".sh") and b"\r" in data:
        problems.append(f"{source} has Windows line endings and would fail when piped to a shell")
        continue
    publish(name, data, mode)

for name in STABLE_ASSETS:
    if f"assets/{name}" not in published:
        source = shared_asset(name)
        if source is not None:
            publish(f"assets/{name}", source.read_bytes())
if "favicon.svg" not in published and "assets/agenthub-mark.svg" in published:
    publish("favicon.svg", published["assets/agenthub-mark.svg"].read_bytes())

download_links = set()
broken = set()
for relative in sorted(pages):
    for reference in references_in(relative, pages[relative]):
        path = site_path(reference, relative)
        if path is None or path in ("/docs", "/docs/"):
            continue
        if path.startswith("/downloads/"):
            download_links.add(path)
            continue
        if path.startswith("/assets/") and not is_published(path):
            source = shared_asset(path[len("/assets/"):])
            if source is not None:
                publish(path.lstrip("/"), source.read_bytes())
        if not is_published(path):
            broken.add(f"website/{relative} links to {path}, which the site does not contain")
problems.extend(sorted(broken))

if hosted_app_url and not hosted_token_uses:
    problems.append("a hosted app URL was given, but no page uses __AGENTHUB_HOSTED_APP_URL__, so the site could not link to it")

if downloads_dir:
    for path in sorted(download_links):
        if not (Path(downloads_dir) / path[len("/downloads/"):]).is_file():
            message = f"{path} is linked by the site but missing from {downloads_dir}"
            if require_downloads == "1":
                problems.append(message)
            else:
                notices.append(f"WARNING: {message}; publish it with scripts/sync-android-release-assets.sh")

if hosted_app_url and require_downloads == "1":
    # Hosted clients are selected at runtime. Static link checks cannot see
    # these URLs, and a self-host build can have exactly the same version.
    downloads = Path(downloads_dir)
    try:
        builds = json.loads((downloads / "desktop/desktop-updates-manifest.json").read_text(encoding="utf-8"))
        if builds["channel"] != "hosted" or builds["hosted_app_url"] != hosted_app_url:
            raise ValueError("client and website origins must match")
        version = builds["version"]
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?", version):
            raise ValueError("invalid hosted build version")
        if builds["tag"] != f"v{version}":
            raise ValueError("invalid hosted build tag")
        sums = (downloads / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
        if len(sums) != 3 or any(not re.fullmatch(r"[a-f0-9]{64}  [A-Za-z0-9._-]+", line) for line in sums):
            raise ValueError("invalid hosted SHA256SUMS")
        for platform, name in [
            ("win-x64", f"desktop/AgentHub-{version}-x64.exe"),
            ("android-native", "agenthub-native-android-release.apk"),
            ("android-webview", "agenthub-android-release.apk"),
        ]:
            package = builds["packages"][platform]
            path = downloads / name
            if path.is_symlink() or not path.is_file() or package["filename"] != path.name:
                raise ValueError(f"invalid or missing installer for {platform}")
            size = path.stat().st_size
            if size <= 0 or size != package["size"]:
                raise ValueError(f"incorrect installer size for {platform}")
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            checksum = digest.hexdigest()
            expected = [line for line in sums if line.endswith("  " + path.name)]
            if checksum != package["sha256"] or expected != [f"{checksum}  {path.name}"]:
                raise ValueError(f"incorrect installer SHA-256 for {platform}")
    except (KeyError, OSError, ValueError, TypeError) as failure:
        problems.append(f"hosted download check failed: {failure}")

if problems:
    for problem in problems:
        print(f"{PREFIX} ERROR: {problem}", file=sys.stderr)
    print(f"{PREFIX} ERROR: the site was not rendered; the live site is unchanged", file=sys.stderr)
    raise SystemExit(1)

files = []
for relative in sorted(published):
    data = published[relative].read_bytes()
    files.append({"path": relative, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
manifest = {
    "schema": "agenthub.site-release.v1",
    "entry": {"register": None if registration_closed else "/app/?mode=register", "login": "/app/?mode=login"},
    "locales": sorted({path.parts[0] for path in map(Path, published) if path.name == "index.html" and len(path.parts) == 2 and len(path.parts[0]) == 2} | {"zh-CN"}),
    "release": release_id,
    "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "source_revision": source_revision,
    "github_repo": github_repo,
    "hosted_app_url": hosted_app_url or None,
    "registration_enabled": bool(hosted_app_url) and not registration_closed,
    "files": files,
}
publish("site-release.json", (json.dumps(manifest, indent=2) + "\n").encode("utf-8"))
for directory, _, _ in os.walk(target):
    os.chmod(directory, 0o755)

for notice in notices:
    print(f"{PREFIX} {notice}")
checked = sum(1 for relative in pages if relative.endswith((".html", ".htm", ".css")))
print(f"{PREFIX} rendered {len(published)} files and checked the links of {checked} pages and style sheets")
AGENTHUB_WEBSITE_BUILD
}

# Renders the nginx template: keeps the enabled sections, fills in the values,
# and refuses to write a file that still contains a placeholder.
render_nginx_conf() {
  python3 - "$source_root/deploy/nginx/agenthub-website.conf.template" "$1" "$2" \
    "__AGENTHUB_ROOT_DOMAIN__" "$domain" \
    "__AGENTHUB_TLS_CERT__" "$cert_dir/fullchain.pem" \
    "__AGENTHUB_TLS_KEY__" "$cert_dir/privkey.pem" \
    "__AGENTHUB_SITE_ROOT__" "$site_root" \
    "__AGENTHUB_DOWNLOADS_PARENT__" "${downloads_dir%/downloads}" \
    "__AGENTHUB_GITHUB_REPO__" "$github_repo" \
    "__AGENTHUB_HOSTED_APP_URL__" "$hosted_app_url" <<'AGENTHUB_WEBSITE_NGINX'
import re
import sys
from pathlib import Path

template_path, output_path, enabled_text = sys.argv[1:4]
values = dict(zip(sys.argv[4::2], sys.argv[5::2]))
enabled = {name for name in enabled_text.split(",") if name}
KNOWN_SECTIONS = {"app-placeholder", "app-redirect"}
MARKER = re.compile(r"^\s*# @(section|end) ([a-z-]+)\s*$")
PREFIX = "[agenthub-website]"


def stop(message):
    print(f"{PREFIX} ERROR: {template_path}: {message}", file=sys.stderr)
    raise SystemExit(1)


if not enabled <= KNOWN_SECTIONS:
    stop(f"unknown section requested: {', '.join(sorted(enabled - KNOWN_SECTIONS))}")

kept = []
current = None
for number, line in enumerate(Path(template_path).read_text(encoding="utf-8").splitlines(), start=1):
    marker = MARKER.match(line)
    if marker is None:
        if current is None or current in enabled:
            kept.append(line)
        continue
    kind, name = marker.groups()
    if name not in KNOWN_SECTIONS:
        stop(f"line {number}: unknown section {name}")
    if kind == "section":
        if current is not None:
            stop(f"line {number}: section {name} starts inside section {current}")
        current = name
    elif current != name:
        stop(f"line {number}: section {name} ends but is not open")
    else:
        current = None
if current is not None:
    stop(f"section {current} is never closed")

text = "\n".join(kept).rstrip("\n") + "\n"
for token, value in values.items():
    text = text.replace(token, value)
unresolved = sorted(set(re.findall(r"__AGENTHUB_[A-Z0-9_]+__", text)))
if unresolved:
    stop(f"unresolved placeholders: {', '.join(unresolved)}")
Path(output_path).write_bytes(re.sub(r"\n{3,}", "\n\n", text).encode("utf-8"))
AGENTHUB_WEBSITE_NGINX
}

# Replaces a symbolic link in one rename, so readers never see it missing.
switch_link() {
  local link_path="$1"
  local link_target="$2"
  if [[ -e "$link_path" && ! -L "$link_path" ]]; then
    fail "$link_path exists and is not a symbolic link. Move it away and run the deploy again."
  fi
  python3 - "$link_path" "$link_target" <<'AGENTHUB_WEBSITE_LINK'
import os
import sys

link_path, link_target = sys.argv[1], sys.argv[2]
staged = f"{link_path}.next.{os.getpid()}"
if os.path.lexists(staged):
    os.remove(staged)
os.symlink(link_target, staged)
os.replace(staged, link_path)
AGENTHUB_WEBSITE_LINK
}

link_target_of() {
  if [[ -L "$1" ]]; then
    readlink "$1"
  fi
}

install_nginx_conf() {
  local sections="$1"
  pending_conf="$(mktemp "$nginx_available_dir/.agenthub-website.XXXXXX")"
  render_nginx_conf "$pending_conf" "$sections"
  chmod 0644 "$pending_conf"
  conf_backup=""
  if [[ -f "$site_conf" ]]; then
    conf_backup="$site_conf.previous"
    cp -p -- "$site_conf" "$conf_backup"
  fi
  mv -f -- "$pending_conf" "$site_conf"
  pending_conf=""
  if [[ "$nginx_available_dir" != "$nginx_enabled_dir" ]]; then
    ln -sfn "$site_conf" "$nginx_enabled_dir/agenthub-website.conf"
  fi
}

restore_nginx_conf() {
  if [[ -n "$conf_backup" ]]; then
    cp -p -- "$conf_backup" "$site_conf"
    return
  fi
  rm -f -- "$site_conf"
  if [[ -L "$nginx_enabled_dir/agenthub-website.conf" ]]; then
    rm -f -- "$nginx_enabled_dir/agenthub-website.conf"
  fi
}

rollback_release() {
  local target current_target
  target="$(link_target_of "$previous_link")"
  if [[ -z "$target" ]]; then
    fail "No previous release is recorded in $site_root"
  fi
  if [[ "$target" != releases/* || ! -f "$site_root/$target/site-release.json" ]]; then
    fail "The previous release ($target) is no longer on disk"
  fi
  current_target="$(link_target_of "$current_link")"
  switch_link "$current_link" "$target"
  if [[ -n "$current_target" && "$current_target" != "$target" ]]; then
    switch_link "$previous_link" "$current_target"
  fi
  log "rolled back to release ${target#releases/}"
}

prune_releases() {
  local current_name previous_name entry name index total slots protected=0
  local -a candidates=()
  current_name="$(link_target_of "$current_link")"
  current_name="${current_name#releases/}"
  previous_name="$(link_target_of "$previous_link")"
  previous_name="${previous_name#releases/}"
  for entry in "$releases_dir"/*; do
    name="${entry##*/}"
    if [[ ! -d "$entry" || -L "$entry" ]]; then
      continue
    fi
    if [[ ! "$name" =~ $release_id_pattern || ! -f "$entry/site-release.json" ]]; then
      continue
    fi
    # Protect the actual links before applying the retention budget. A
    # rollback, clock correction or PID wrap can put either link anywhere
    # in the timestamp-sorted list.
    if [[ "$name" == "$current_name" || "$name" == "$previous_name" ]]; then
      protected=$((protected + 1))
      continue
    fi
    candidates+=("$name")
  done
  total="${#candidates[@]}"
  slots=$((keep_releases > protected ? keep_releases - protected : 0))
  for ((index = 0; index < total - slots; index++)); do
    name="${candidates[index]}"
    rm -rf -- "${releases_dir:?}/$name"
    log "removed old release $name"
  done
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --domain)
      require_value "$1" "${2:-}"
      domain="$2"
      shift 2
      ;;
    --site-root)
      require_value "$1" "${2:-}"
      site_root="$2"
      shift 2
      ;;
    --github-repo)
      require_value "$1" "${2:-}"
      github_repo="$2"
      shift 2
      ;;
    --hosted-app-url)
      require_value "$1" "${2:-}"
      hosted_app_url="$2"
      shift 2
      ;;
    --source-revision)
      require_value "$1" "${2:-}"
      source_revision="$2"
      [[ "$source_revision" =~ ^[a-f0-9]{40}$ ]] || fail "--source-revision must be a full commit SHA"
      shift 2
      ;;
    --registration-closed)
      registration_closed="1"
      shift
      ;;
    --app-vhost)
      require_value "$1" "${2:-}"
      app_vhost="$2"
      shift 2
      ;;
    --downloads-dir)
      require_value "$1" "${2:-}"
      downloads_dir="$2"
      shift 2
      ;;
    --require-downloads)
      require_downloads="1"
      shift
      ;;
    --cert-dir)
      require_value "$1" "${2:-}"
      cert_dir="$2"
      shift 2
      ;;
    --nginx-available-dir)
      require_value "$1" "${2:-}"
      nginx_available_dir="$2"
      shift 2
      ;;
    --nginx-enabled-dir)
      require_value "$1" "${2:-}"
      nginx_enabled_dir="$2"
      shift 2
      ;;
    --source-root)
      require_value "$1" "${2:-}"
      source_root="$2"
      shift 2
      ;;
    --keep-releases)
      require_value "$1" "${2:-}"
      keep_releases="$2"
      shift 2
      ;;
    --render-only)
      render_only="1"
      shift
      ;;
    --rollback)
      rollback="1"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      fail "Unknown argument: $1"
      ;;
  esac
done

command -v python3 >/dev/null 2>&1 || fail "python3 is required"

# Paths end up inside the nginx configuration, so they are limited to
# characters that cannot change its meaning.
safe_path_pattern='^/[A-Za-z0-9._/@+-]+$'

mkdir -p "$site_root"
site_root="$(cd "$site_root" && pwd -P)"
[[ "$site_root" =~ $safe_path_pattern ]] || fail "--site-root may only contain letters, digits, and . _ / @ + -"
releases_dir="$site_root/releases"
current_link="$site_root/current"
previous_link="$site_root/previous"
mkdir -p "$releases_dir"

if command -v flock >/dev/null 2>&1; then
  exec 9>"$site_root/.deploy.lock"
  flock -n 9 || fail "Another website deploy is running for $site_root"
else
  log "flock is not available; continuing without a deploy lock"
fi

if [[ "$rollback" == "1" ]]; then
  rollback_release
  exit 0
fi

domain_pattern='^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$'
repo_pattern='^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$'
if [[ -z "$domain" ]]; then
  usage
  fail "--domain is required"
fi
[[ "$domain" =~ $domain_pattern ]] || fail "--domain must be a lowercase DNS name such as myagenthub.dev"
[[ "$github_repo" =~ $repo_pattern ]] || fail "--github-repo is required: pass the OWNER/REPO that hosts the releases, otherwise every GitHub link on the site would be broken"
[[ "$keep_releases" =~ ^[1-9][0-9]*$ ]] || fail "--keep-releases must be a positive number"
[[ -f "$source_root/website/index.html" ]] || fail "No website/index.html under --source-root $source_root"
source_root="$(cd "$source_root" && pwd -P)"

if [[ -z "$cert_dir" ]]; then
  cert_dir="/etc/letsencrypt/live/$domain"
fi
[[ "$cert_dir" =~ $safe_path_pattern ]] || fail "--cert-dir must be an absolute path that only contains letters, digits, and . _ / @ + -"

if [[ -z "$downloads_dir" ]]; then
  downloads_dir="$site_root/downloads"
  mkdir -p "$downloads_dir"
fi
downloads_dir="${downloads_dir%/}"
[[ "$downloads_dir" =~ $safe_path_pattern && "$downloads_dir" == /*/downloads ]] || fail "--downloads-dir must be an absolute path to a directory named downloads"

# The hosted app origin follows the same rules as every AgentHub client. An
# origin that a client would refuse is never published.
hosted_host=""
if [[ -n "${hosted_app_url//[[:space:]]/}" ]]; then
  hosted_app_url="$(python3 "$script_root/scripts/hosted-deploy.py" normalize-url "$hosted_app_url")" \
    || fail "The hosted app URL was rejected. Nothing was deployed."
  hosted_host="${hosted_app_url#https://}"
  hosted_host="${hosted_host%%:*}"
  case "$hosted_host" in
    "$domain"|"www.$domain"|"docs.$domain")
      fail "The hosted app cannot use $hosted_host, which this website serves itself"
      ;;
  esac
else
  hosted_app_url=""
fi

if [[ "$registration_closed" == "1" && -z "$hosted_app_url" ]]; then
  fail "--registration-closed requires --hosted-app-url"
fi

case "$app_vhost" in
  auto|none) ;;
  placeholder)
    if [[ "$hosted_host" == "app.$domain" ]]; then
      fail "--app-vhost placeholder would shadow the hosted app at app.$domain"
    fi
    ;;
  redirect)
    if [[ -z "$hosted_app_url" ]]; then
      fail "--app-vhost redirect needs --hosted-app-url"
    fi
    if [[ "$hosted_host" == "app.$domain" ]]; then
      fail "--app-vhost redirect would send app.$domain to itself"
    fi
    ;;
  *)
    fail "--app-vhost must be auto, placeholder, redirect, or none"
    ;;
esac

mkdir -p "$nginx_available_dir" "$nginx_enabled_dir"
nginx_available_dir="$(cd "$nginx_available_dir" && pwd -P)"
nginx_enabled_dir="$(cd "$nginx_enabled_dir" && pwd -P)"
site_conf="$nginx_available_dir/agenthub-website.conf"

if [[ -z "$source_revision" ]]; then
  source_revision="$(git -C "$source_root" rev-parse HEAD 2>/dev/null || true)"
fi
if [[ -z "$source_revision" ]]; then
  source_revision="unknown"
fi
if [[ ! -L "$current_link" && -f "$site_root/index.html" ]]; then
  legacy_layout="1"
fi

release_id="$(date -u +%Y%m%dT%H%M%SZ)-$$"
staging="$releases_dir/.staging-$release_id"
build_release "$staging"

# app.DOMAIN is decided after the render, because the placeholder needs the
# site's own /app/ page.
if [[ "$app_vhost" == "auto" ]]; then
  if [[ -n "$hosted_app_url" ]]; then
    if [[ "$hosted_host" == "app.$domain" ]]; then
      app_vhost="none"
    else
      app_vhost="redirect"
    fi
  elif [[ -f "$staging/app/index.html" ]]; then
    app_vhost="placeholder"
  else
    app_vhost="none"
  fi
elif [[ "$app_vhost" == "placeholder" && ! -f "$staging/app/index.html" ]]; then
  fail "--app-vhost placeholder needs website/app/index.html"
fi
nginx_sections=""
if [[ "$app_vhost" != "none" ]]; then
  nginx_sections="app-$app_vhost"
fi

mv -- "$staging" "$releases_dir/$release_id"
staging=""

previous_target="$(link_target_of "$current_link")"
install_nginx_conf "$nginx_sections"
if [[ "$render_only" != "1" ]]; then
  if ! nginx -t; then
    restore_nginx_conf
    fail "nginx rejected the rendered configuration. The previous configuration is back in place and the live site is unchanged."
  fi
fi

switch_link "$current_link" "releases/$release_id"
if [[ -n "$previous_target" && "$previous_target" != "releases/$release_id" ]]; then
  switch_link "$previous_link" "$previous_target"
fi

if [[ "$render_only" != "1" ]]; then
  if ! systemctl reload nginx; then
    restore_nginx_conf
    if [[ -n "$previous_target" ]]; then
      switch_link "$current_link" "$previous_target"
    fi
    fail "nginx did not reload. The previous configuration and release are back in place."
  fi
fi

prune_releases

if [[ "$legacy_layout" == "1" ]]; then
  log "files from the earlier layout are still in $site_root but are no longer served; remove them once this release is verified"
fi
if [[ -n "$hosted_app_url" ]]; then
  log "hosted app: $hosted_app_url (sign up: $hosted_app_url/?mode=register, sign in: $hosted_app_url/?mode=login)"
else
  log "hosted app: not configured; the site offers the self-hosted path only"
fi
log "app.$domain: $app_vhost"
log "deployed release=$release_id site root=$site_root domain=$domain"
