"""Offline render and smoke checks for the public website deployment.

The render and the nginx template are exercised on every platform through the
programs embedded in scripts/deploy-website.sh. The release switch, rollback and
pruning run the script itself with --render-only against temporary paths, which
needs bash but neither root nor nginx.
"""

from __future__ import annotations

import functools
import hashlib
import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "deploy-website.sh"
TEMPLATE = REPO_ROOT / "deploy" / "nginx" / "agenthub-website.conf.template"
GUIDE = REPO_ROOT / "docs" / "WEBSITE_DEPLOYMENT.md"

DOMAIN = "myagenthub.dev"
GITHUB_REPO = "agenthub-test/AgentHub-OSS"
HOSTED_URL = "https://app.myagenthub.dev"
RELEASE_ID = "20260101T000000Z-1"
PLACEHOLDER = "__AGENTHUB_"

needs_bash = pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None or shutil.which("python3") is None,
    reason="the release switch runs the shell script, which needs bash and python3",
)

INDEX_PAGE = """<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="UTF-8" />
    <title>AgentHub</title>
    <meta name="agenthub:hosted-app-url" content="__AGENTHUB_HOSTED_APP_URL__" />
    <meta name="agenthub:github-repo" content="__AGENTHUB_GITHUB_REPO__" />
    <link rel="canonical" href="https://myagenthub.dev/" />
    <link rel="icon" type="image/svg+xml" href="/assets/agenthub-mark.svg" />
    <link rel="stylesheet" href="/styles.css" />
    <script src="/site.js"></script>
  </head>
  <body>
    <a href="#main">跳到主要内容</a>
    <a href="/app/?mode=register" data-app-entry="register">注册</a>
    <a href="/app/?mode=login" data-app-entry="login">登录</a>
    <a href="/download/">下载</a>
    <a href="/en/" hreflang="en">English</a>
    <a href="https://github.com/__AGENTHUB_GITHUB_REPO__/releases/latest">GitHub Release</a>
    <img src="/assets/shot.png" srcset="/assets/shot.png 1x, /assets/shot-2x.png 2x" alt="" />
  </body>
</html>
"""

DOWNLOAD_PAGE = """<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="UTF-8" />
    <title>下载</title>
    <meta name="agenthub:hosted-app-url" content="__AGENTHUB_HOSTED_APP_URL__" />
    <link rel="stylesheet" href="../styles.css" />
  </head>
  <body>
    <a href="../">首页</a>
    <a href="/downloads/agenthub-native-android-release.apk">安装原生版</a>
    <a href="/downloads/SHA256SUMS">SHA256SUMS</a>
    <a href="/install.sh">install.sh</a>
    <a href="/install-docker.ps1">install-docker.ps1</a>
    <a href="/docs">文档</a>
    <a href="mailto:hello@myagenthub.dev">联系</a>
  </body>
</html>
"""

SIMPLE_PAGE = """<!doctype html>
<html lang="zh-CN">
  <head><meta charset="UTF-8" /><title>AgentHub</title><link rel="stylesheet" href="/styles.css" /></head>
  <body><a href="/">首页</a></body>
</html>
"""


def write(path: Path, content: str | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)


def make_source(root: Path) -> Path:
    """A small synthetic checkout with every kind of file the deploy handles."""
    write(root / "website" / "index.html", INDEX_PAGE)
    write(root / "website" / "download" / "index.html", DOWNLOAD_PAGE)
    write(root / "website" / "app" / "index.html", SIMPLE_PAGE)
    write(root / "website" / "en" / "index.html", SIMPLE_PAGE)
    write(root / "website" / "404.html", SIMPLE_PAGE)
    write(root / "website" / "styles.css", 'body { background: url("/assets/pattern.svg"); }\n')
    write(root / "website" / "site.js", "const PLACEHOLDER = /__AGENTHUB_[A-Z0-9_]+__/;\n")
    write(root / "website" / "assets" / "pattern.svg", "<svg xmlns='http://www.w3.org/2000/svg'/>\n")
    write(root / "website" / "README.md", "notes for people editing the site\n")
    write(root / "website" / "site.test.mjs", "// checks for site.js\n")
    write(root / "website" / "tests" / "fixture.html", '<a href="/nowhere/">not published</a>\n')
    write(root / "website" / ".DS_Store", b"\x00")
    write(root / "docs" / "assets" / "shot.png", b"\x89PNG synthetic shot")
    write(root / "docs" / "assets" / "shot-2x.png", b"\x89PNG synthetic shot 2x")
    write(root / "docs" / "assets" / "agenthub-readme-hero.png", b"\x89PNG synthetic hero")
    write(root / "assets" / "brand" / "agenthub-mark.svg", "<svg xmlns='http://www.w3.org/2000/svg'/>\n")
    write(root / "assets" / "brand" / "agenthub-icon.png", b"\x89PNG synthetic icon")
    write(root / "scripts" / "install.sh", "#!/usr/bin/env bash\necho install\n")
    write(root / "scripts" / "install-docker.sh", "#!/usr/bin/env bash\necho install-docker\n")
    write(root / "scripts" / "install-docker.ps1", "Write-Output 'install-docker'\r\n")
    write(root / "deploy" / "nginx" / "agenthub-website.conf.template", TEMPLATE.read_bytes())
    return root


def embedded_program(marker: str) -> str:
    text = SCRIPT.read_text(encoding="utf-8")
    opening = f"<<'{marker}'\n"
    start = text.index(opening) + len(opening)
    return text[start:text.index(f"\n{marker}\n", start)] + "\n"


def build_site(
    source: Path,
    target: Path,
    *,
    hosted: str = "",
    downloads: str = "",
    require_downloads: bool = False,
    registration_closed: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run the render exactly as the script does, without the shell around it."""
    return subprocess.run(
        [
            sys.executable,
            "-",
            str(source),
            str(target),
            RELEASE_ID,
            GITHUB_REPO,
            hosted,
            downloads,
            "1" if require_downloads else "0",
            "synthetic-revision",
            "1" if registration_closed else "0",
        ],
        input=embedded_program("AGENTHUB_WEBSITE_BUILD"),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def render_nginx(output: Path, sections: str = "", hosted: str = "") -> subprocess.CompletedProcess[str]:
    values = [
        "__AGENTHUB_ROOT_DOMAIN__", DOMAIN,
        "__AGENTHUB_TLS_CERT__", f"/etc/letsencrypt/live/{DOMAIN}/fullchain.pem",
        "__AGENTHUB_TLS_KEY__", f"/etc/letsencrypt/live/{DOMAIN}/privkey.pem",
        "__AGENTHUB_SITE_ROOT__", "/var/www/agenthub-site",
        "__AGENTHUB_DOWNLOADS_PARENT__", "/srv/agenthub",
        "__AGENTHUB_GITHUB_REPO__", GITHUB_REPO,
        "__AGENTHUB_HOSTED_APP_URL__", hosted,
    ]
    return subprocess.run(
        [sys.executable, "-", str(TEMPLATE), str(output), sections, *values],
        input=embedded_program("AGENTHUB_WEBSITE_NGINX"),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def deploy(*arguments: str, hosted_env: str | None = None) -> subprocess.CompletedProcess[str]:
    environment = {key: value for key, value in os.environ.items() if key != "AGENTHUB_HOSTED_APP_URL"}
    if hosted_env is not None:
        environment["AGENTHUB_HOSTED_APP_URL"] = hosted_env
    return subprocess.run(
        ["bash", str(SCRIPT), *arguments],
        cwd=REPO_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def staging_arguments(source: Path, stage: Path) -> list[str]:
    return [
        "--domain", DOMAIN,
        "--github-repo", GITHUB_REPO,
        "--source-root", str(source),
        "--site-root", str(stage / "site"),
        "--cert-dir", str(stage / "certs"),
        "--nginx-available-dir", str(stage / "nginx" / "sites-available"),
        "--nginx-enabled-dir", str(stage / "nginx" / "sites-enabled"),
        "--render-only",
    ]


def releases(stage: Path) -> list[str]:
    return sorted(path.name for path in (stage / "site" / "releases").iterdir())


def assert_nginx_shape(text: str) -> None:
    """A structural check for a file that cannot be passed to nginx -t here."""
    depth = 0
    for number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        assert line.endswith((";", "{", "}")), f"line {number} is not a complete directive: {raw_line!r}"
        depth += line.count("{") - line.count("}")
        assert depth >= 0, f"line {number} closes a block that is not open"
    assert depth == 0, "a block is never closed"


def server_blocks(config: str) -> list[str]:
    return ["server {" + block for block in config.split("\nserver {")[1:]]


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def fetch(base: str, path: str) -> tuple[int, str, bytes]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(base + path, timeout=10) as response:
            return response.status, response.headers.get_content_type(), response.read()
    except urllib.error.HTTPError as error:
        return error.code, "", b""


# --- Render: every static file, checked before anything is published ----------


def test_render_publishes_the_whole_site_with_deploy_time_values(tmp_path: Path) -> None:
    source = make_source(tmp_path / "source")
    target = tmp_path / "release"
    result = build_site(source, target, hosted=HOSTED_URL)
    assert result.returncode == 0, result.stderr

    published = {path.relative_to(target).as_posix() for path in target.rglob("*") if path.is_file()}
    assert published == {
        "index.html",
        "404.html",
        "styles.css",
        "site.js",
        "app/index.html",
        "download/index.html",
        "en/index.html",
        "assets/pattern.svg",
        # Referenced by the pages and taken from the shared docs and brand assets.
        "assets/shot.png",
        "assets/shot-2x.png",
        "assets/agenthub-mark.svg",
        # Stable public assets and entry points that earlier releases already served.
        "assets/agenthub-readme-hero.png",
        "assets/agenthub-icon.png",
        "favicon.svg",
        "install.sh",
        "install-docker.sh",
        "install-docker.ps1",
        "site-release.json",
    }

    index = (target / "index.html").read_text(encoding="utf-8")
    assert f'<meta name="agenthub:hosted-app-url" content="{HOSTED_URL}" />' in index
    assert f'<meta name="agenthub:github-repo" content="{GITHUB_REPO}" />' in index
    assert f'href="https://github.com/{GITHUB_REPO}/releases/latest"' in index
    assert 'href="/app/?mode=register"' in index and 'href="/app/?mode=login"' in index
    assert "注册" in index
    for asset in ("styles.css", "site.js"):
        digest = hashlib.sha256((target / asset).read_bytes()).hexdigest()[:16]
        assert f'"/{asset}?v={digest}"' in index
    for path in target.rglob("*"):
        if path.suffix in {".html", ".css", ".json"}:
            assert PLACEHOLDER not in path.read_text(encoding="utf-8"), path
    # A script may talk about placeholders; only real tokens are replaced.
    assert (target / "site.js").read_bytes() == (source / "website" / "site.js").read_bytes()
    assert (target / "install.sh").read_bytes() == (source / "scripts" / "install.sh").read_bytes()
    assert (target / "install-docker.ps1").read_bytes() == (source / "scripts" / "install-docker.ps1").read_bytes()
    assert (target / "assets" / "shot.png").read_bytes() == b"\x89PNG synthetic shot"
    if os.name != "nt":
        assert (target / "install.sh").stat().st_mode & 0o777 == 0o755
        assert (target / "index.html").stat().st_mode & 0o777 == 0o644
        assert (target / "download").stat().st_mode & 0o777 == 0o755

    manifest = json.loads((target / "site-release.json").read_text(encoding="utf-8"))
    assert manifest["release"] == RELEASE_ID
    assert manifest["source_revision"] == "synthetic-revision"
    assert manifest["github_repo"] == GITHUB_REPO
    assert manifest["hosted_app_url"] == HOSTED_URL
    assert {entry["path"] for entry in manifest["files"]} == published - {"site-release.json"}
    for entry in manifest["files"]:
        data = (target / entry["path"]).read_bytes()
        assert entry["bytes"] == len(data)
        assert entry["sha256"] == hashlib.sha256(data).hexdigest()

    for skipped in ("website/README.md", "website/site.test.mjs", "website/tests/", "website/.DS_Store"):
        assert f"not published" in result.stdout and skipped in result.stdout
    assert "/downloads/agenthub-native-android-release.apk" not in result.stdout


def test_render_without_a_hosted_app_keeps_the_site_self_hosted(tmp_path: Path) -> None:
    target = tmp_path / "release"
    result = build_site(make_source(tmp_path / "source"), target)
    assert result.returncode == 0, result.stderr

    index = (target / "index.html").read_text(encoding="utf-8")
    assert '<meta name="agenthub:hosted-app-url" content="" />' in index
    assert PLACEHOLDER not in index
    assert json.loads((target / "site-release.json").read_text(encoding="utf-8"))["hosted_app_url"] is None


def test_render_reports_download_links_that_are_not_published_yet(tmp_path: Path) -> None:
    source = make_source(tmp_path / "source")
    downloads = tmp_path / "data" / "downloads"
    downloads.mkdir(parents=True)

    warned = build_site(source, tmp_path / "first", downloads=str(downloads))
    assert warned.returncode == 0, warned.stderr
    assert "WARNING: /downloads/SHA256SUMS is linked by the site but missing" in warned.stdout
    assert "WARNING: /downloads/agenthub-native-android-release.apk is linked by the site but missing" in warned.stdout

    strict = build_site(source, tmp_path / "second", downloads=str(downloads), require_downloads=True)
    assert strict.returncode == 1
    assert "/downloads/SHA256SUMS is linked by the site but missing" in strict.stderr
    assert not (tmp_path / "second" / "site-release.json").exists()

    (downloads / "SHA256SUMS").write_text("synthetic\n", encoding="utf-8")
    (downloads / "agenthub-native-android-release.apk").write_bytes(b"synthetic apk")
    complete = build_site(source, tmp_path / "third", downloads=str(downloads), require_downloads=True)
    assert complete.returncode == 0, complete.stderr
    assert "WARNING" not in complete.stdout


@pytest.mark.parametrize(
    ("relative", "content", "hosted", "expected"),
    [
        ("website/extra.html", '<a href="/missing/">x</a>', "", "website/extra.html links to /missing/"),
        ("website/download/extra.html", '<a href="../nowhere.html">x</a>', "", "links to /nowhere.html"),
        ("website/extra.html", '<a href="../../outside.html">x</a>', "", "links to /../"),
        ("website/extra.html", '<img src="/assets/absent.png" alt="" />', "", "links to /assets/absent.png"),
        ("website/extra.css", "a { background: url(/assets/absent.svg); }", "", "links to /assets/absent.svg"),
        ("website/extra.html", "<p>__AGENTHUB_UNKNOWN_VALUE__</p>", "", "__AGENTHUB_UNKNOWN_VALUE__"),
        ("website/extra.js", "const site = '__AGENTHUB_SITE_URL__';", "", "__AGENTHUB_SITE_URL__"),
        ("website/tool.exe", b"MZ", "", "website/tool.exe is not a published file type"),
        ("website/install.sh", "#!/bin/sh\n", "", "website/install.sh collides"),
        ("website/site-release.json", "{}", "", "website/site-release.json collides"),
        ("website/latin.html", "caf\xe9".encode("latin-1"), "", "website/latin.html is not valid UTF-8"),
        ("scripts/install.sh", "#!/usr/bin/env bash\r\necho install\r\n", "", "Windows line endings"),
        ("website/index.html", SIMPLE_PAGE, HOSTED_URL, "no page uses __AGENTHUB_HOSTED_APP_URL__"),
    ],
)
def test_render_stops_before_publishing_a_broken_site(
    tmp_path: Path, relative: str, content: str | bytes, hosted: str, expected: str
) -> None:
    source = make_source(tmp_path / "source")
    if relative == "website/index.html":
        (source / "website" / "download" / "index.html").write_text(SIMPLE_PAGE, encoding="utf-8")
    write(source / relative, content)
    target = tmp_path / "release"

    result = build_site(source, target, hosted=hosted)

    assert result.returncode == 1
    assert expected in result.stderr
    assert "the live site is unchanged" in result.stderr
    assert not (target / "site-release.json").exists()


def test_render_requires_the_public_install_entry_points(tmp_path: Path) -> None:
    source = make_source(tmp_path / "source")
    (source / "scripts" / "install-docker.sh").unlink()
    result = build_site(source, tmp_path / "release")
    assert result.returncode == 1
    assert "scripts/install-docker.sh is missing" in result.stderr


@pytest.mark.skipif(os.name == "nt", reason="creating symbolic links needs extra privileges on Windows")
def test_render_refuses_symbolic_links(tmp_path: Path) -> None:
    source = make_source(tmp_path / "source")
    secret = tmp_path / "outside.txt"
    secret.write_text("not part of the site\n", encoding="utf-8")
    (source / "website" / "notes.txt").symlink_to(secret)
    (source / "website" / "linked").symlink_to(tmp_path, target_is_directory=True)

    result = build_site(source, tmp_path / "release")

    assert result.returncode == 1
    assert "website/notes.txt is a symbolic link" in result.stderr
    assert "website/linked is a symbolic link" in result.stderr


def test_rendered_site_answers_over_http(tmp_path: Path) -> None:
    target = tmp_path / "release"
    result = build_site(make_source(tmp_path / "source"), target, hosted=HOSTED_URL)
    assert result.returncode == 0, result.stderr

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(target)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        for path in ("/", "/download/", "/download", "/app/?mode=register", "/app/?mode=login", "/en/", "/404.html"):
            status, content_type, _ = fetch(base, path)
            assert (status, content_type) == (200, "text/html"), path
        assert HOSTED_URL.encode("utf-8") in fetch(base, "/")[2]
        assert fetch(base, "/styles.css")[:2] == (200, "text/css")
        assert fetch(base, "/assets/agenthub-mark.svg")[:2] == (200, "image/svg+xml")
        assert fetch(base, "/assets/shot.png")[:2] == (200, "image/png")
        assert fetch(base, "/install.sh")[2].startswith(b"#!/usr/bin/env bash\n")
        assert json.loads(fetch(base, "/site-release.json")[2])["hosted_app_url"] == HOSTED_URL
        for path in ("/README.md", "/site.test.mjs", "/tests/fixture.html", "/.DS_Store", "/missing/"):
            assert fetch(base, path)[0] == 404, path
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


@pytest.mark.parametrize("hosted", ["", HOSTED_URL])
def test_the_real_website_renders_and_passes_its_checks(tmp_path: Path, hosted: str) -> None:
    """The gate for the site in this repository: all links resolve and no placeholder is left."""
    target = tmp_path / "release"
    result = build_site(REPO_ROOT, target, hosted=hosted)
    assert result.returncode == 0, result.stderr

    for name in ("index.html", "styles.css", "install.sh", "install-docker.sh", "install-docker.ps1", "favicon.svg"):
        assert (target / name).is_file(), name
    for page in ("download", "install", "release", "press", "app"):
        assert (target / page / "index.html").is_file(), page
    pages = [path for path in target.rglob("*.html")]
    assert pages
    for path in pages:
        assert PLACEHOLDER not in path.read_text(encoding="utf-8"), path
    manifest = json.loads((target / "site-release.json").read_text(encoding="utf-8"))
    assert manifest["hosted_app_url"] == (hosted or None)
    assert len(manifest["files"]) == sum(1 for path in target.rglob("*") if path.is_file()) - 1
    website_files = {
        path.relative_to(REPO_ROOT / "website").as_posix()
        for path in (REPO_ROOT / "website").rglob("*")
        if path.is_file() and path.suffix in {".html", ".css", ".js"} and ".test." not in path.name
    }
    assert website_files <= {entry["path"] for entry in manifest["files"]}


def test_paused_signup_preserves_login_and_hosted_downloads(tmp_path: Path) -> None:
    target = tmp_path / "paused"
    result = build_site(REPO_ROOT, target, hosted=HOSTED_URL, registration_closed=True)
    assert result.returncode == 0, result.stderr
    manifest = json.loads((target / "site-release.json").read_bytes())
    assert not manifest["registration_enabled"]
    assert manifest["entry"] == {"register": None, "login": "/app/?mode=login"}
    for lang, message in [("", "托管注册暂未开放"), ("en", "Hosted sign-ups are paused")]:
        for page in ["", "app", "download", "install", "release"]:
            body = (target / lang / page / "index.html").read_text(encoding="utf-8")
            assert 'name="agenthub:registration" content="closed"' in body
            assert 'data-app-entry="register"' not in body
            assert 'data-app-entry="login"' in body
            assert "data-paused-only" in body and message in body


@pytest.mark.parametrize("damage", ["", "hash", "size", "origin", "channel", "duplicate", "missing", "tag"])
def test_strict_hosted_release_checks_the_installers(tmp_path: Path, damage: str) -> None:
    downloads = tmp_path / "downloads"
    (downloads / "desktop").mkdir(parents=True)
    packages = {}
    sums = []
    for platform, path in {
        "win-x64": "desktop/AgentHub-1.5.0-x64.exe",
        "android-native": "agenthub-native-android-release.apk",
        "android-webview": "agenthub-android-release.apk",
    }.items():
        file = downloads / path
        file.write_bytes(platform.encode())
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        packages[platform] = {"filename": file.name, "sha256": digest, "size": file.stat().st_size}
        sums.append(f"{digest}  {file.name}\n")
    manifest = {
        "channel": "self-host" if damage == "channel" else "hosted",
        "version": "1.5.0",
        "tag": "v1.4.0" if damage == "tag" else "v1.5.0",
        "hosted_app_url": "https://unrelated.example.org" if damage == "origin" else HOSTED_URL,
        "packages": packages,
    }
    if damage == "hash":
        file.write_bytes(b"x" * file.stat().st_size)
    elif damage == "size":
        packages["win-x64"]["size"] += 1
    elif damage == "duplicate":
        sums.append(sums[0])
    elif damage == "missing":
        (downloads / "agenthub-native-android-release.apk").unlink()
    (downloads / "SHA256SUMS").write_bytes("".join(sums).encode())
    (downloads / "desktop/desktop-updates-manifest.json").write_bytes(json.dumps(manifest).encode())
    target = tmp_path / "release"
    result = build_site(REPO_ROOT, target, hosted=HOSTED_URL, downloads=str(downloads), require_downloads=True)
    assert result.returncode == int(bool(damage)), result.stderr
    if damage:
        assert "hosted download check failed" in result.stderr
        assert not (target / "site-release.json").exists()


# --- nginx: the website never claims the hosted app's host name ---------------


def test_nginx_serves_the_current_release_and_fails_closed_on_missing_paths(tmp_path: Path) -> None:
    output = tmp_path / "agenthub-website.conf"
    result = render_nginx(output, sections="app-placeholder")
    assert result.returncode == 0, result.stderr
    config = output.read_text(encoding="utf-8")
    assert_nginx_shape(config)
    assert PLACEHOLDER not in config and "@section" not in config and "@end" not in config

    site = next(block for block in server_blocks(config) if f"server_name {DOMAIN};" in block)
    assert "listen 443 ssl http2;" in site
    assert f"ssl_certificate /etc/letsencrypt/live/{DOMAIN}/fullchain.pem;" in site
    assert "root /var/www/agenthub-site/current;" in site
    assert "try_files $uri $uri/ =404;" in site
    assert "/index.html;" not in site.replace("index index.html;", "")
    assert "error_page 404 /404.html;" in site
    assert f"return 302 https://github.com/{GITHUB_REPO}/tree/main/docs;" in site
    assert "location = /download {" not in site
    assert "location ~ /\\.(?!well-known/) {" in site
    for header in ("Strict-Transport-Security", "X-Frame-Options", "X-Content-Type-Options", "Referrer-Policy"):
        assert site.count(f"add_header {header} ") == 3

    downloads = site.split("location /downloads/ {", 1)[1].split("}\n\n", 1)[0]
    assert "root /srv/agenthub;" in downloads
    assert "application/vnd.android.package-archive apk;" in downloads
    assert 'add_header Cache-Control "no-store" always;' in downloads
    assert "try_files" not in downloads and "index.html" not in downloads

    # Every plain-HTTP server only answers ACME challenges and redirects to HTTPS.
    for block in server_blocks(config):
        if "listen 80;" in block:
            assert "location /.well-known/acme-challenge/ {" in block
            assert "return 301 https://" in block or "return 302 https://" in block
            assert "root /var/www/agenthub-site" not in block
    www = next(block for block in server_blocks(config) if f"server_name www.{DOMAIN};" in block)
    assert f"return 301 https://{DOMAIN}$request_uri;" in www


def test_nginx_app_host_follows_the_hosted_app(tmp_path: Path) -> None:
    app_host = f"server_name app.{DOMAIN};"

    placeholder = tmp_path / "placeholder.conf"
    assert render_nginx(placeholder, sections="app-placeholder").returncode == 0
    text = placeholder.read_text(encoding="utf-8")
    assert text.count(app_host) == 2
    assert "index app/index.html;" in text and "try_files $uri $uri/ /app/index.html;" in text

    # The hosted app owns app.DOMAIN: the website must not answer for it at all.
    hosted = tmp_path / "hosted.conf"
    assert render_nginx(hosted, sections="", hosted=HOSTED_URL).returncode == 0
    text = hosted.read_text(encoding="utf-8")
    assert_nginx_shape(text)
    assert app_host not in text and "app/index.html" not in text and HOSTED_URL not in text
    assert f"server_name {DOMAIN};" in text and f"server_name docs.{DOMAIN};" in text

    # The hosted app lives elsewhere: app.DOMAIN only forwards to it.
    elsewhere = "https://console.myagenthub.dev"
    redirect = tmp_path / "redirect.conf"
    assert render_nginx(redirect, sections="app-redirect", hosted=elsewhere).returncode == 0
    text = redirect.read_text(encoding="utf-8")
    assert_nginx_shape(text)
    assert text.count(app_host) == 2
    assert text.count(f"return 302 {elsewhere}$request_uri;") == 2
    assert "app/index.html" not in text

    unknown = render_nginx(tmp_path / "unknown.conf", sections="app-proxy")
    assert unknown.returncode == 1
    assert "unknown section" in unknown.stderr
    assert not (tmp_path / "unknown.conf").exists()


def test_nginx_render_refuses_a_template_it_cannot_fully_resolve(tmp_path: Path) -> None:
    program = embedded_program("AGENTHUB_WEBSITE_NGINX")
    for body, expected in (
        ("server_name __AGENTHUB_ROOT_DOMAIN__ __AGENTHUB_NEW_VALUE__;\n", "__AGENTHUB_NEW_VALUE__"),
        ("# @section app-placeholder\nserver_name a;\n", "never closed"),
        ("# @end app-redirect\n", "not open"),
        ("# @section app-unknown\n# @end app-unknown\n", "unknown section"),
    ):
        template = tmp_path / "template.conf"
        template.write_text(body, encoding="utf-8")
        output = tmp_path / "output.conf"
        result = subprocess.run(
            [sys.executable, "-", str(template), str(output), "", "__AGENTHUB_ROOT_DOMAIN__", DOMAIN],
            input=program,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert result.returncode == 1, body
        assert expected in result.stderr
        assert not output.exists()


# --- The script: one-step switch, rollback, and a live site that never breaks --


def test_script_keeps_its_safety_properties() -> None:
    script = SCRIPT.read_text(encoding="utf-8")
    assert script.startswith("#!/usr/bin/env bash\nset -Eeuo pipefail\n")
    assert "\r" not in script
    for option in ("--hosted-app-url", "--app-vhost", "--render-only", "--rollback", "--require-downloads", "--keep-releases"):
        assert option in script
    # The site is rendered from the whole tree, not from a list of file names.
    assert 'cp "$source_root/website/' not in script
    assert "os.walk(website)" in script
    # The configuration is validated before the release is switched, and both
    # are put back when nginx refuses to reload.
    assert script.index("if ! nginx -t; then") < script.index('switch_link "$current_link" "releases/$release_id"')
    assert script.index('switch_link "$current_link" "releases/$release_id"') < script.index("if ! systemctl reload nginx; then")
    assert "os.replace(staged, link_path)" in script
    assert "hosted-deploy.py\" normalize-url" in script
    assert 'rm -rf "$site_root"' not in script and "rm -rf -- \"$site_root\"" not in script

    guide = GUIDE.read_text(encoding="utf-8")
    for reference in ("--hosted-app-url", "--rollback", "--render-only", "site-release.json", "?mode=register", "?mode=login"):
        assert reference in guide


@needs_bash
def test_script_help_and_required_arguments(tmp_path: Path) -> None:
    usage = deploy("--help")
    assert usage.returncode == 0
    assert "Usage: deploy-website.sh" in usage.stdout

    source = make_source(tmp_path / "source")
    stage = tmp_path / "stage"
    arguments = staging_arguments(source, stage)

    without_repo = deploy(*[item for item in arguments if item not in ("--github-repo", GITHUB_REPO)])
    assert without_repo.returncode == 1
    assert "--github-repo is required" in without_repo.stderr

    bad_domain = deploy(*["Example.Test" if item == DOMAIN else item for item in arguments])
    assert bad_domain.returncode == 1
    assert "--domain must be" in bad_domain.stderr

    assert deploy(*arguments, "--downloads-dir", str(stage / "files")).returncode == 1
    assert deploy(*arguments, "--app-vhost", "proxy").returncode == 1
    assert deploy(*arguments, "--keep-releases", "0").returncode == 1
    assert not (stage / "site" / "current").exists()


@needs_bash
def test_deploy_switches_releases_in_one_step_and_can_roll_back(tmp_path: Path) -> None:
    source = make_source(tmp_path / "source")
    stage = tmp_path / "stage"
    site = stage / "site"
    arguments = staging_arguments(source, stage)

    first = deploy(*arguments)
    assert first.returncode == 0, first.stderr
    current = site / "current"
    assert current.is_symlink()
    first_release = os.readlink(current)
    assert first_release.startswith("releases/") and releases(stage) == [first_release.split("/", 1)[1]]
    assert (current / "index.html").is_file() and (current / "site-release.json").is_file()
    assert not (site / "previous").exists()
    assert f"app.{DOMAIN}: placeholder" in first.stdout
    assert "hosted app: not configured" in first.stdout

    config_path = stage / "nginx" / "sites-available" / "agenthub-website.conf"
    enabled = stage / "nginx" / "sites-enabled" / "agenthub-website.conf"
    config = config_path.read_text(encoding="utf-8")
    assert_nginx_shape(config)
    assert PLACEHOLDER not in config
    assert f"root {site.resolve()}/current;" in config
    assert f"root {site.resolve()};" in config
    assert f"ssl_certificate {stage / 'certs'}/fullchain.pem;" in config
    assert enabled.is_symlink() and enabled.resolve() == config_path.resolve()
    assert (site / "downloads").is_dir()

    # A second deploy publishes changed content as a new release and remembers the first one.
    write(source / "website" / "styles.css", "body { color: #123456; }\n")
    second = deploy(*arguments)
    assert second.returncode == 0, second.stderr
    second_release = os.readlink(current)
    assert second_release != first_release
    assert os.readlink(site / "previous") == first_release
    assert "#123456" in (current / "styles.css").read_text(encoding="utf-8")
    assert "#123456" not in (site / first_release / "styles.css").read_text(encoding="utf-8")
    assert (config_path.parent / "agenthub-website.conf.previous").read_text(encoding="utf-8") == config

    rolled_back = deploy("--rollback", "--site-root", str(site))
    assert rolled_back.returncode == 0, rolled_back.stderr
    assert os.readlink(current) == first_release
    assert os.readlink(site / "previous") == second_release
    assert "#123456" not in (current / "styles.css").read_text(encoding="utf-8")

    # Old releases are pruned, but never the live one or the one kept for rollback.
    third = deploy(*arguments, "--keep-releases", "1")
    assert third.returncode == 0, third.stderr
    third_release = os.readlink(current)
    assert os.readlink(site / "previous") == first_release
    assert set(releases(stage)) == {first_release.split("/", 1)[1], third_release.split("/", 1)[1]}
    assert not [entry.name for entry in site.iterdir() if ".next." in entry.name]


@needs_bash
@pytest.mark.parametrize("keep", [1, 2, 3])
def test_pruning_counts_both_protected_links_even_after_clock_rollback(tmp_path: Path, keep: int) -> None:
    source = make_source(tmp_path / "source")
    stage = tmp_path / "stage"
    site = stage / "site"
    arguments = staging_arguments(source, stage)
    assert deploy(*arguments).returncode == 0
    live = (site / "current").resolve()
    # Simulate two unprotected releases made before a backwards clock step.
    future = ["20991231T235959Z-91", "20991231T235959Z-92"]
    for name in future:
        write(site / "releases" / name / "site-release.json", "{}")
    # Matching names alone must not make unrelated directories eligible.
    unmanaged = site / "releases" / "20000101T000000Z-33" / "other"
    write(unmanaged, "keep")
    result = deploy(*arguments, "--keep-releases", str(keep))
    assert result.returncode == 0, result.stderr
    assert (site / "previous").resolve(strict=True) == live
    assert (site / "current").resolve(strict=True) != live
    assert [name for name in future if (site / "releases" / name).exists()] == (future[-1:] if keep == 3 else [])
    assert unmanaged.read_text(encoding="utf-8") == "keep"


@needs_bash
def test_failed_deploy_leaves_the_live_site_untouched(tmp_path: Path) -> None:
    source = make_source(tmp_path / "source")
    stage = tmp_path / "stage"
    site = stage / "site"
    arguments = staging_arguments(source, stage)
    assert deploy(*arguments).returncode == 0
    live_release = os.readlink(site / "current")
    live_config = (stage / "nginx" / "sites-available" / "agenthub-website.conf").read_bytes()
    live_page = (site / "current" / "index.html").read_bytes()

    write(source / "website" / "index.html", INDEX_PAGE.replace('href="/download/"', 'href="/moved/"'))
    broken = deploy(*arguments)
    assert broken.returncode == 1
    assert "links to /moved/" in broken.stderr

    rejected_origin = deploy(*arguments, "--hosted-app-url", "http://app.myagenthub.dev")
    assert rejected_origin.returncode == 1
    assert "must use https://" in rejected_origin.stderr
    assert "Nothing was deployed" in rejected_origin.stderr

    assert os.readlink(site / "current") == live_release
    assert releases(stage) == [live_release.split("/", 1)[1]]
    assert (site / "current" / "index.html").read_bytes() == live_page
    assert (stage / "nginx" / "sites-available" / "agenthub-website.conf").read_bytes() == live_config
    assert not [entry.name for entry in (stage / "nginx" / "sites-available").iterdir() if entry.name.startswith(".")]


@needs_bash
def test_deploy_with_a_hosted_app_never_shadows_its_host_name(tmp_path: Path) -> None:
    source = make_source(tmp_path / "source")
    stage = tmp_path / "stage"
    arguments = staging_arguments(source, stage)
    config_path = stage / "nginx" / "sites-available" / "agenthub-website.conf"

    # The origin can come from the same variable that the client builds use.
    hosted = deploy(*arguments, hosted_env=" https://App.MyAgentHub.dev/ ")
    assert hosted.returncode == 0, hosted.stderr
    assert f"app.{DOMAIN}: none" in hosted.stdout
    assert f"sign up: {HOSTED_URL}/?mode=register, sign in: {HOSTED_URL}/?mode=login" in hosted.stdout
    config = config_path.read_text(encoding="utf-8")
    assert f"server_name app.{DOMAIN};" not in config
    index = (stage / "site" / "current" / "index.html").read_text(encoding="utf-8")
    assert f'content="{HOSTED_URL}"' in index
    manifest = json.loads((stage / "site" / "current" / "site-release.json").read_text(encoding="utf-8"))
    assert manifest["hosted_app_url"] == HOSTED_URL

    shadowing = deploy(*arguments, "--hosted-app-url", HOSTED_URL, "--app-vhost", "placeholder")
    assert shadowing.returncode == 1
    assert "would shadow the hosted app" in shadowing.stderr
    assert config_path.read_text(encoding="utf-8") == config

    own_host = deploy(*arguments, "--hosted-app-url", f"https://www.{DOMAIN}")
    assert own_host.returncode == 1
    assert "which this website serves itself" in own_host.stderr

    elsewhere = deploy(*arguments, "--hosted-app-url", "https://console.myagenthub.dev")
    assert elsewhere.returncode == 0, elsewhere.stderr
    assert f"app.{DOMAIN}: redirect" in elsewhere.stdout
    assert "return 302 https://console.myagenthub.dev$request_uri;" in config_path.read_text(encoding="utf-8")

    # Removing the hosted app returns the site, and app.DOMAIN, to the self-hosted entry.
    selfhosted = deploy(*arguments)
    assert selfhosted.returncode == 0, selfhosted.stderr
    assert f"app.{DOMAIN}: placeholder" in selfhosted.stdout
    index = (stage / "site" / "current" / "index.html").read_text(encoding="utf-8")
    assert '<meta name="agenthub:hosted-app-url" content="" />' in index


@needs_bash
def test_deploy_keeps_downloads_and_files_from_the_earlier_layout(tmp_path: Path) -> None:
    source = make_source(tmp_path / "source")
    stage = tmp_path / "stage"
    site = stage / "site"
    write(site / "index.html", "<p>earlier layout</p>\n")
    write(site / "downloads" / "agenthub-native-android-release.apk", b"synthetic apk")
    write(site / "downloads" / "SHA256SUMS", "synthetic\n")

    result = deploy(*staging_arguments(source, stage), "--require-downloads")

    assert result.returncode == 0, result.stderr
    assert "earlier layout" in result.stdout
    assert (site / "index.html").read_text(encoding="utf-8") == "<p>earlier layout</p>\n"
    assert (site / "downloads" / "agenthub-native-android-release.apk").read_bytes() == b"synthetic apk"
    assert (site / "current" / "index.html").read_text(encoding="utf-8") != "<p>earlier layout</p>\n"
    assert not (site / "current" / "downloads").exists()
