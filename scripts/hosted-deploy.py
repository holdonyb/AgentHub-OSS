#!/usr/bin/env python3
"""Operate one isolated hosted AgentHub instance.

The hosted stack (deploy/docker-compose.hosted.yml) is kept apart from
self-hosted installs: it has its own Compose project, env file, volumes and
state directory. Every command fails closed, and no command prints a secret.

`normalize-url`, `check`, `render` and any command run with --dry-run need
neither Docker nor root, so they can be exercised against staging paths.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import http.client
import json
import os
import re
import secrets
import shlex
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.utils import parseaddr
from pathlib import Path
from typing import Any, Callable, Iterator, NamedTuple

REPO_ROOT = Path(__file__).resolve().parents[1]
BASE_COMPOSE = "deploy/docker-compose.hosted.yml"
TLS_COMPOSE = "deploy/docker-compose.hosted-tls.yml"
WEB_EDGE_CONFIG = "deploy/docker/nginx-hosted.conf"
TLS_EDGE_CONFIG = "deploy/docker/Caddyfile.hosted"

DEFAULT_PROJECT = "agenthub-hosted"
DEFAULT_ENV_FILE = "/etc/agenthub-hosted/hosted.env"
DEFAULT_STATE_DIR = "/var/lib/agenthub-hosted"
DEFAULT_HTTP_PORT = 8090
DEFAULT_NETWORK_PREFIX = "172.30.253"
DATA_VOLUME = "hosted-data"
DATA_MOUNT = "/var/lib/agenthub"
DEFAULT_DATABASE_URL = "sqlite+pysqlite:////var/lib/agenthub/agenthub.db"
SQLITE_URL_PREFIX = "sqlite+pysqlite:///"
POSTGRES_URL_PREFIX = "postgresql+psycopg://"
LOG_PREFIX = "[agenthub-hosted]"
MAX_RESPONSE_BYTES = 1024 * 1024

# --- Trusted hosted app origin -------------------------------------------------
#
# This is the same rule set as packages/client-core/hosted-app-url.cjs, which the
# Web, desktop and mobile builds use. The deployment must never accept an origin
# that a client would refuse, so the shared fixtures are replayed against this
# port in apps/api/tests/test_hosted_deploy.py.

HOSTED_APP_URL_ENV = "AGENTHUB_HOSTED_APP_URL"
HOSTED_APP_URL_REJECTIONS = {
    "empty": "is empty",
    "invalid_url": "is not a valid absolute https:// URL",
    "https_required": "must use https://",
    "origin_only": "must be a bare origin without credentials, path, query, or fragment",
    "public_hostname_required": "must use a public DNS hostname, not an IP literal or single-label host",
    "reserved_domain": "must not use a reserved example, test, or local-only domain",
}
RESERVED_HOSTED_DOMAINS = ("example.com", "example.net", "example.org")
RESERVED_HOSTED_TLDS = ("example", "invalid", "test", "localhost", "local", "internal")
_URL_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):")
_HTTPS_AUTHORITY = re.compile(r"^https://[^/]", re.IGNORECASE)
_HOSTED_HOSTNAME = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$"
)
_PORT = re.compile(r"^[0-9]{1,5}$")


class HostedDeployError(Exception):
    """An operator-facing failure. The message never contains a secret value."""


def inspect_hosted_app_url(value: object) -> tuple[str | None, str | None]:
    """Return (canonical origin, None) or (None, rejection reason)."""
    raw = value.strip() if isinstance(value, str) else ""
    if not raw:
        return None, "empty"
    scheme = _URL_SCHEME.match(raw)
    if scheme is None:
        return None, "invalid_url"
    if scheme.group(1).lower() != "https":
        return None, "https_required"
    if _HTTPS_AUTHORITY.match(raw) is None or re.search(r"[\s\\]", raw):
        return None, "invalid_url"
    if any(mark in raw for mark in "@?#"):
        return None, "origin_only"
    authority, _, path = raw[len("https://"):].partition("/")
    if path:
        return None, "origin_only"
    if authority.startswith("["):
        return None, "public_hostname_required"
    host, colon, port_text = authority.partition(":")
    port = ""
    if colon and port_text:
        if _PORT.match(port_text) is None or not 1 <= int(port_text) <= 65535:
            return None, "invalid_url"
        if int(port_text) != 443:
            port = f":{int(port_text)}"
    hostname = host.lower()
    if _HOSTED_HOSTNAME.match(hostname) is None:
        return None, "public_hostname_required"
    tld = hostname.rsplit(".", 1)[-1]
    if tld in RESERVED_HOSTED_TLDS or any(
        hostname == domain or hostname.endswith(f".{domain}") for domain in RESERVED_HOSTED_DOMAINS
    ):
        return None, "reserved_domain"
    return f"https://{hostname}{port}", None


def normalize_hosted_app_url(value: object, *, name: str = HOSTED_APP_URL_ENV) -> str:
    """Return the canonical origin, or fail without echoing the rejected value."""
    url, reason = inspect_hosted_app_url(value)
    if url is None:
        raise HostedDeployError(f"{name} {HOSTED_APP_URL_REJECTIONS[reason or 'invalid_url']}.")
    return url


def split_origin(origin: str) -> tuple[str, int]:
    host, _, port = origin[len("https://"):].partition(":")
    return host, int(port) if port else 443


# --- Env file ------------------------------------------------------------------


class Finding(NamedTuple):
    level: str
    code: str
    message: str


_ENV_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_TRUE = {"1", "true", "t", "yes", "y", "on"}
_FALSE = {"0", "false", "f", "no", "n", "off"}
_PLACEHOLDER = re.compile(r"change[-_ ]?me|replace|placeholder|example|your[-_ ]", re.IGNORECASE)
_SQLITE_DATA_PATH = re.compile(r"^/var/lib/agenthub/[A-Za-z0-9._-]+\.db$")
_GCP_PROJECT_ID = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
_GCP_ZONE = re.compile(r"^[a-z]+-[a-z]+[0-9]+-[a-z]$")
_PROJECT_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_BACKUP_ID = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[a-z0-9-]+$")
_PRIVATE_PREFIX = re.compile(
    r"^(?:10\.[0-9]{1,3}\.[0-9]{1,3}|172\.(?:1[6-9]|2[0-9]|3[01])\.[0-9]{1,3}|192\.168\.[0-9]{1,3})$"
)
# Server-side model and speech keys from apps/api/app/core/config.py.
SHARED_PROVIDER_KEYS = (
    "AGENTHUB_OPENAI_API_KEY",
    "OPENAI_API_KEY",
    "AGENTHUB_OPENAI_ASR_API_KEY",
    "AGENTHUB_VOICE_AGENT_API_KEY",
    "AGENTHUB_DOUBAO_ASR_API_KEY",
    "AGENTHUB_DOUBAO_ASR_ACCESS_KEY",
)


def env_file_findings(path: Path) -> list[Finding]:
    if path.is_symlink():
        return [Finding("error", "env_file.symlink", f"{path} must be a regular file, not a symbolic link.")]
    if not path.is_file():
        raise HostedDeployError(
            f"Hosted env file not found: {path}. Create it with `hosted-deploy.py init --hosted-app-url ...`."
        )
    if os.name != "nt" and path.stat().st_mode & 0o077:
        return [
            Finding(
                "error",
                "env_file.mode",
                f"{path} must not be readable by group or others. Run: chmod 600 {path}",
            )
        ]
    return []


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _ENV_LINE.match(line)
        if match is None:
            raise HostedDeployError(f"{path}:{number}: expected KEY=VALUE")
        key, value = match.group(1), match.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        elif re.search(r"\s#", value):
            # Compose would strip the comment, so this tool would validate a different value.
            raise HostedDeployError(f"{path}:{number}: put the comment on its own line")
        if key in values:
            raise HostedDeployError(f"{path}:{number}: {key} is defined more than once")
        values[key] = value
    return values


def _flag(values: dict[str, str], key: str, default: bool = False) -> bool | None:
    raw = values.get(key)
    if raw is None or not raw.strip():
        return default
    lowered = raw.strip().lower()
    if lowered in _TRUE:
        return True
    if lowered in _FALSE:
        return False
    return None


def _port(values: dict[str, str], key: str, default: int) -> int | None:
    raw = values.get(key, "").strip()
    if not raw:
        return default
    if _PORT.match(raw) is None or not 1 <= int(raw) <= 65535:
        return None
    return int(raw)


def _string_list(values: dict[str, str], key: str, default: list[str]) -> list[str]:
    """Read a list the way the API settings do: a JSON array or comma-separated text."""
    if key not in values:
        return list(default)
    raw = values[key].strip()
    items: list[Any] = raw.split(",")
    if raw.startswith("[") and raw.endswith("]"):
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = raw[1:-1].split(",")
        if isinstance(parsed, list):
            items = parsed
    cleaned = (str(item).strip().strip("'\"") for item in items)
    return [item for item in cleaned if item]


def evaluate(
    values: dict[str, str],
    *,
    project: str,
    edge: str,
    env_path: Path,
    repo_root: Path,
) -> tuple[dict[str, Any], list[Finding]]:
    """Validate hosted settings and describe the deployment without any secret."""
    findings: list[Finding] = []

    def error(code: str, message: str) -> None:
        findings.append(Finding("error", code, message))

    def warn(code: str, message: str) -> None:
        findings.append(Finding("warning", code, message))

    for key in sorted(values):
        if "$" in values[key]:
            error(
                "env.interpolation",
                f"{key} contains '$', which Docker Compose would interpolate. "
                "Use a value without '$' (percent-encode it inside a database URL).",
            )

    # Public origin. Everything else that names the instance is derived from it.
    raw_url = values.get(HOSTED_APP_URL_ENV, "")
    hosted_url, reason = inspect_hosted_app_url(raw_url)
    host: str | None = None
    https_port = 443
    if hosted_url is None:
        error("hosted_url", f"{HOSTED_APP_URL_ENV} {HOSTED_APP_URL_REJECTIONS[reason or 'invalid_url']}.")
    else:
        host, https_port = split_origin(hosted_url)
        if raw_url.strip() != hosted_url:
            error("hosted_url.canonical", f"{HOSTED_APP_URL_ENV} must be written in its canonical form: {hosted_url}")

    domain = values.get("AGENTHUB_DOMAIN", "").strip()
    if host is not None:
        if edge == "caddy" and domain != host:
            error("edge.domain", f"AGENTHUB_DOMAIN must be {host}, the host name of {HOSTED_APP_URL_ENV}.")
        elif edge != "caddy" and domain and domain != host:
            error("edge.domain", f"AGENTHUB_DOMAIN must be {host} or left unset.")
    published_https = _port(values, "AGENTHUB_PUBLIC_HTTPS_PORT", 443)
    published_http = _port(values, "AGENTHUB_PUBLIC_HTTP_PORT", 80)
    if published_https is None or published_http is None:
        error("edge.port", "AGENTHUB_PUBLIC_HTTP_PORT and AGENTHUB_PUBLIC_HTTPS_PORT must be port numbers.")
    elif edge == "caddy":
        if hosted_url is not None and published_https != https_port:
            error(
                "edge.port",
                f"AGENTHUB_PUBLIC_HTTPS_PORT must match the port of {HOSTED_APP_URL_ENV} ({https_port}).",
            )
        if published_http != 80:
            warn(
                "edge.http_port",
                "Port 80 is not published. Certificate issuance over HTTP and the HTTP to HTTPS redirect "
                "will not work.",
            )

    # Secrets are checked for presence and strength only; they are never echoed.
    secret_key = values.get("AGENTHUB_SECRET_ENCRYPTION_KEY", "")
    bootstrap_token = values.get("AGENTHUB_BOOTSTRAP_TOKEN", "")
    if len(secret_key) < 32:
        error("secret.encryption_key", "AGENTHUB_SECRET_ENCRYPTION_KEY must be a random value of at least 32 characters.")
    elif _PLACEHOLDER.search(secret_key):
        error("secret.encryption_key", "AGENTHUB_SECRET_ENCRYPTION_KEY still looks like a placeholder.")
    if len(bootstrap_token) < 24:
        error("secret.bootstrap_token", "AGENTHUB_BOOTSTRAP_TOKEN must be a random value of at least 24 characters.")
    elif _PLACEHOLDER.search(bootstrap_token):
        error("secret.bootstrap_token", "AGENTHUB_BOOTSTRAP_TOKEN still looks like a placeholder.")
    if secret_key and secret_key == bootstrap_token:
        error("secret.reuse", "AGENTHUB_BOOTSTRAP_TOKEN and AGENTHUB_SECRET_ENCRYPTION_KEY must be different values.")

    # Values the hosted stack pins. A conflicting line would be silently ignored
    # by Compose, so it is rejected here instead.
    environment = values.get("AGENTHUB_ENVIRONMENT", "").strip().lower()
    if environment and environment != "production":
        error("pinned.environment", "AGENTHUB_ENVIRONMENT is pinned to production for a hosted instance.")
    for key in ("AGENTHUB_HOSTED_ENABLED", "AGENTHUB_COOKIE_SECURE", "AGENTHUB_RATE_LIMIT_ENABLED"):
        if key in values and _flag(values, key, True) is not True:
            error("pinned.flag", f"{key} is pinned to true for a hosted instance.")
    for key in ("AGENTHUB_CORS_ORIGINS", "AGENTHUB_PUBLIC_BASE_URL", "AGENTHUB_CLOUD_RUNTIME_PUBLIC_BASE_URL"):
        if key in values and hosted_url is not None and values[key].strip() != hosted_url:
            error("pinned.origin", f"{key} is pinned to {HOSTED_APP_URL_ENV}. Remove it from the env file.")
    for key in ("AGENTHUB_TRUSTED_PROXY_IPS", "AGENTHUB_FILE_TRANSFER_DIR"):
        if key in values:
            warn("pinned.ignored", f"{key} is set by the hosted stack; the value in the env file is ignored.")
    if values.get("AGENTHUB_WORKER_REGISTRATION_TOKEN", "").strip():
        warn(
            "worker.legacy_token",
            "AGENTHUB_WORKER_REGISTRATION_TOKEN is not needed: the hosted edge blocks legacy worker "
            "registration and machines enroll with per-space tokens.",
        )

    # Self sign-up. The API refuses to start with an incomplete mail setup, so
    # the same rules are checked here before anything is restarted.
    registration = _flag(values, "AGENTHUB_HOSTED_REGISTRATION_ENABLED", False)
    smtp_host = values.get("AGENTHUB_SMTP_HOST", "").strip()
    smtp_from = values.get("AGENTHUB_SMTP_FROM", "").strip()
    method = values.get("AGENTHUB_HOSTED_REGISTRATION_METHOD", "email_code").strip()
    if method not in {"email_code", "username"}:
        error("signup.method", "Registration method must be email_code or username.")
    if registration is None:
        error("signup.flag", "AGENTHUB_HOSTED_REGISTRATION_ENABLED must be true or false.")
    elif registration and method == "username":
        if values.get("AGENTHUB_HOSTED_ALLOWED_EMAIL_DOMAINS", "").strip() not in {"", "[]"}:
            error("signup.domains", "Username registration cannot enforce an email domain allowlist.")
    elif registration:
        if not smtp_host or "@" not in parseaddr(smtp_from)[1]:
            error(
                "signup.mail",
                "Open sign-up needs AGENTHUB_SMTP_HOST and a valid AGENTHUB_SMTP_FROM address, because "
                "every new account confirms its mailbox.",
            )
        if bool(values.get("AGENTHUB_SMTP_USERNAME", "").strip()) != bool(values.get("AGENTHUB_SMTP_PASSWORD", "")):
            error("signup.mail_login", "AGENTHUB_SMTP_USERNAME and AGENTHUB_SMTP_PASSWORD must be set together.")
        if (values.get("AGENTHUB_SMTP_SECURITY", "").strip().lower() or "starttls") not in {"starttls", "ssl"}:
            error("signup.mail_security", "AGENTHUB_SMTP_SECURITY must be starttls or ssl.")
    else:
        warn(
            "signup.closed",
            "Self sign-up is closed, which is the fail-closed default. Existing accounts can sign in; "
            "new accounts need AGENTHUB_HOSTED_REGISTRATION_ENABLED=true and outgoing mail.",
        )

    # Database. The URL may carry a password, so only its kind is reported.
    database_url = values.get("AGENTHUB_DATABASE_URL", "").strip() or DEFAULT_DATABASE_URL
    database: str | None = None
    sqlite_path: str | None = None
    if database_url.startswith(SQLITE_URL_PREFIX):
        candidate = database_url[len(SQLITE_URL_PREFIX):]
        if _SQLITE_DATA_PATH.match(candidate):
            database, sqlite_path = "sqlite", candidate
        else:
            error(
                "database.path",
                "AGENTHUB_DATABASE_URL must keep the SQLite file directly inside /var/lib/agenthub, "
                "the hosted data volume.",
            )
    elif database_url.startswith(POSTGRES_URL_PREFIX):
        database = "postgresql"
        target = database_url[len(POSTGRES_URL_PREFIX):].rpartition("@")[2]
        if target.startswith("["):
            server = target[1:].partition("]")[0]
        else:
            server = re.split(r"[:/?]", target, maxsplit=1)[0]
        if server.lower() in {"", "localhost", "127.0.0.1", "::1"}:
            error(
                "database.host",
                "AGENTHUB_DATABASE_URL points at the API container itself. Use the address of the "
                "PostgreSQL server.",
            )
    else:
        error("database.scheme", "AGENTHUB_DATABASE_URL must start with sqlite+pysqlite:/// or postgresql+psycopg://.")
    if database == "sqlite" and registration:
        warn(
            "database.sqlite",
            "Sign-up is open on SQLite, which serializes every write. Move to PostgreSQL before many "
            "members use the instance at once.",
        )

    # Provider keys in the env file are shared by every registered member and
    # sit outside the hosted quotas, so they are called out by name only.
    shared_keys = sorted(key for key in SHARED_PROVIDER_KEYS if values.get(key, "").strip())
    if shared_keys:
        warn(
            "credentials.shared",
            f"{', '.join(shared_keys)} would be usable by every registered member and is not covered by "
            "hosted quotas. Remove it unless that is intended.",
        )

    # Elastic cloud machines. Defaults mirror apps/api/app/core/config.py.
    cloud_enabled = _flag(values, "AGENTHUB_CLOUD_RUNTIME_ENABLED", False)
    cloud = {
        "enabled": bool(cloud_enabled),
        "provider": values.get("AGENTHUB_CLOUD_RUNTIME_PROVIDER", "").strip() or "gcp",
        "project_id": values.get("AGENTHUB_CLOUD_RUNTIME_PROJECT_ID", "").strip(),
        "zone": values.get("AGENTHUB_CLOUD_RUNTIME_ZONE", "").strip() or "us-central1-a",
        "machine_type": values.get("AGENTHUB_CLOUD_RUNTIME_MACHINE_TYPE", "").strip() or "e2-small",
        "network": values.get("AGENTHUB_CLOUD_RUNTIME_NETWORK", "").strip() or "global/networks/default",
        "backend": values.get("AGENTHUB_CLOUD_RUNTIME_BACKEND", "").strip() or "codex",
        "expected_worker_sha256": values.get("AGENTHUB_CLOUD_RUNTIME_WORKER_PACKAGE_SHA256", "").strip().lower(),
    }
    cloud_paused = any(
        values.get(key, "").strip() == "0"
        for key in ("AGENTHUB_HOSTED_GLOBAL_MACHINE_LIMIT", "AGENTHUB_HOSTED_GLOBAL_TURN_LIMIT")
    )
    if cloud_enabled is None:
        error("cloud.flag", "AGENTHUB_CLOUD_RUNTIME_ENABLED must be true or false.")
    elif cloud_enabled:
        if cloud["expected_worker_sha256"] and not re.fullmatch(r"[0-9a-f]{64}", cloud["expected_worker_sha256"]):
            error("cloud.digest", "The expected Linux worker SHA-256 must contain exactly 64 hexadecimal characters.")
        if cloud["provider"] != "gcp":
            error("cloud.provider", "AGENTHUB_CLOUD_RUNTIME_PROVIDER must be gcp.")
        if _GCP_PROJECT_ID.match(cloud["project_id"]) is None:
            error("cloud.project", "AGENTHUB_CLOUD_RUNTIME_PROJECT_ID must be a GCP project ID when cloud machines are enabled.")
        if _GCP_ZONE.match(cloud["zone"]) is None:
            error("cloud.zone", "AGENTHUB_CLOUD_RUNTIME_ZONE must be a GCP zone such as us-central1-a.")
        if cloud["backend"] not in {"codex", "claude"}:
            error("cloud.backend", "AGENTHUB_CLOUD_RUNTIME_BACKEND must be codex or claude.")
        elif cloud["backend"] not in _string_list(values, "AGENTHUB_HOSTED_CLOUD_BACKENDS", ["codex"]):
            error("cloud.hosted_backend", "AGENTHUB_HOSTED_CLOUD_BACKENDS must include AGENTHUB_CLOUD_RUNTIME_BACKEND.")
        gateway = values.get("AGENTHUB_HOSTED_GATEWAY_PROVIDER", "configured")
        if gateway not in {"configured", "vertex", "local"}:
            error("cloud.gateway", "AGENTHUB_HOSTED_GATEWAY_PROVIDER must be configured, local or vertex.")
        elif gateway == "local":
            local_key = values.get("AGENTHUB_HOSTED_LOCAL_KEY", "")
            if not re.fullmatch(r"[a-f0-9]{64}", local_key) or local_key in {
                bootstrap_token, secret_key, *(values.get(name) for name in SHARED_PROVIDER_KEYS)
            }:
                error("cloud.local_key", "Local inference needs a separate 32-byte hex key.")
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", values.get("AGENTHUB_HOSTED_LOCAL_MODEL", "Qwen3-8B")):
                error("cloud.model", "Use the model alias configured on the local server.")
        elif gateway == "vertex":
            if not re.fullmatch(r"google/gemini-[a-z0-9.-]{1,80}", values.get("AGENTHUB_HOSTED_VERTEX_MODEL", "google/gemini-3.5-flash-lite")):
                error("cloud.model", "The Vertex gateway needs a valid google/gemini model identifier.")
        elif not any(values.get(key, "").strip() for key in ("AGENTHUB_OPENAI_API_KEY", "AGENTHUB_VOICE_AGENT_API_KEY")):
            warn("cloud.gateway", "No model provider is configured. Hosted tasks are unavailable until the gateway is configured.")
        if cloud_paused:
            warn(
                "cloud.paused",
                "A global hosted limit is 0, so cloud execution is paused for everyone. Machines that "
                "already exist are still stopped and deleted on schedule.",
            )
        if cloud["network"] == "global/networks/default":
            warn(
                "cloud.network",
                "Cloud machines use the default VPC network. Point AGENTHUB_CLOUD_RUNTIME_NETWORK at a "
                "dedicated network without inbound allow rules before real usage.",
            )
    else:
        warn(
            "cloud.disabled",
            "Cloud machines are disabled, which is the fail-closed default. Members cannot start one "
            "until AGENTHUB_CLOUD_RUNTIME_ENABLED=true is set together with a GCP project.",
        )

    # Local wiring of the Compose stack.
    http_port = _port(values, "AGENTHUB_HTTP_PORT", DEFAULT_HTTP_PORT)
    if http_port is None:
        error("stack.http_port", "AGENTHUB_HTTP_PORT must be a port number.")
        http_port = DEFAULT_HTTP_PORT
    prefix = values.get("AGENTHUB_HOSTED_NETWORK_PREFIX", "").strip() or DEFAULT_NETWORK_PREFIX
    if _PRIVATE_PREFIX.match(prefix) is None or any(int(octet) > 255 for octet in prefix.split(".")):
        error(
            "stack.network",
            "AGENTHUB_HOSTED_NETWORK_PREFIX must be the first three octets of a private IPv4 range, "
            "for example 172.30.253.",
        )
        prefix = DEFAULT_NETWORK_PREFIX
    stack_files = [BASE_COMPOSE, WEB_EDGE_CONFIG]
    if edge == "caddy":
        stack_files += [TLS_COMPOSE, TLS_EDGE_CONFIG]
    for relative in stack_files:
        if not (repo_root / relative).is_file():
            error("stack.missing", f"Missing stack file: {relative}")

    plan: dict[str, Any] = {
        "project": project,
        "env_file": str(env_path),
        "edge": edge,
        "compose_files": [BASE_COMPOSE] + ([TLS_COMPOSE] if edge == "caddy" else []),
        "hosted_app_url": hosted_url,
        "domain": host,
        "public_https_port": https_port,
        "entry_urls": {
            "register": f"{hosted_url}/?mode=register" if hosted_url else None,
            "login": f"{hosted_url}/?mode=login" if hosted_url else None,
        },
        "client_build_env": {HOSTED_APP_URL_ENV: hosted_url},
        "http_port": http_port,
        "local_health_url": f"http://127.0.0.1:{http_port}/healthz",
        "network": {
            "subnet": f"{prefix}.0/28",
            "gateway": f"{prefix}.1",
            "edge": f"{prefix}.2",
            "web": f"{prefix}.3",
            "api": f"{prefix}.4",
        },
        "database": database,
        "sqlite_path": sqlite_path,
        "registration_open": bool(registration),
        "cloud_runtime": {**cloud, "paused": cloud_paused},
        # Only the API needs the instance service account. Review these rules,
        # then apply them on the host so the Web and TLS containers cannot reach
        # the metadata server.
        "host_hardening": [
            f"iptables -I DOCKER-USER -s {prefix}.2 -d 169.254.169.254 -j DROP",
            f"iptables -I DOCKER-USER -s {prefix}.3 -d 169.254.169.254 -j DROP",
        ],
    }
    return plan, findings


# --- Execution -----------------------------------------------------------------


class Context:
    def __init__(self, args: argparse.Namespace) -> None:
        self.repo_root = Path(args.repo_root).resolve()
        self.env_file = Path(args.env_file).expanduser().absolute()
        self.state_dir = Path(args.state_dir).expanduser().absolute()
        self.project = str(args.project)
        self.edge = str(args.edge)
        self.docker = str(args.docker)
        self.dry_run = bool(args.dry_run)
        self.worker_pin: str | None = None
        if _PROJECT_NAME.match(self.project) is None:
            raise HostedDeployError("--project must contain only lowercase letters, numbers, hyphens, or underscores.")

    @property
    def api_image(self) -> str:
        return f"{self.project}-api"

    @property
    def web_image(self) -> str:
        return f"{self.project}-web"

    @property
    def data_volume(self) -> str:
        return f"{self.project}_{DATA_VOLUME}"

    @property
    def edge_services(self) -> list[str]:
        return ["caddy"] if self.edge == "caddy" else []


class Runner:
    """Runs commands, or records them when the operation is a dry run."""

    def __init__(self, dry_run: bool, echo: bool = True) -> None:
        self.dry_run = dry_run
        self.echo = echo
        self.plan: list[str] = []

    def say(self, message: str) -> None:
        if self.echo:
            log(message)

    def note(self, step: str) -> None:
        self.plan.append(f"# {step}")
        if self.echo:
            print(f"DRY-RUN  # {step}", flush=True)

    def run(
        self,
        command: list[str],
        *,
        env: dict[str, str] | None = None,
        check: bool = True,
        capture: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        printable = shlex.join(SNIPPET_LABELS.get(argument, argument) for argument in command)
        if self.dry_run:
            self.plan.append(printable)
            if self.echo:
                print(f"DRY-RUN  {printable}", flush=True)
            return subprocess.CompletedProcess(command, 0, "", "")
        try:
            result = subprocess.run(
                command,
                env=env,
                check=False,
                text=True,
                stdout=subprocess.PIPE if capture else None,
                stderr=subprocess.PIPE if capture else None,
            )
        except FileNotFoundError:
            raise HostedDeployError(f"Command not found: {command[0]}") from None
        if check and result.returncode != 0:
            if capture and result.stderr:
                sys.stderr.write(result.stderr)
            raise HostedDeployError(f"Command failed with exit code {result.returncode}: {printable}")
        return result


def log(message: str) -> None:
    print(f"{LOG_PREFIX} {message}", flush=True)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def compose_env(ctx: Context) -> dict[str, str]:
    """The env file is the single source of truth: no ambient AGENTHUB_* or COMPOSE_* value leaks in."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("AGENTHUB_", "COMPOSE_"))
    }
    env["AGENTHUB_HOSTED_ENV_FILE"] = str(ctx.env_file)
    if ctx.worker_pin:
        env["AGENTHUB_CLOUD_RUNTIME_WORKER_PACKAGE_SHA256"] = ctx.worker_pin
    return env


def compose(
    ctx: Context,
    runner: Runner,
    *arguments: str,
    check: bool = True,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    command = [
        ctx.docker,
        "compose",
        "-p",
        ctx.project,
        "--env-file",
        str(ctx.env_file),
        "-f",
        str(ctx.repo_root / BASE_COMPOSE),
    ]
    if ctx.edge == "caddy":
        command += ["-f", str(ctx.repo_root / TLS_COMPOSE)]
    return runner.run(command + list(arguments), env=compose_env(ctx), check=check, capture=capture)


def _exists(ctx: Context, runner: Runner, kind: str, name: str) -> bool:
    if runner.dry_run:
        return True
    return runner.run([ctx.docker, kind, "inspect", name], check=False, capture=True).returncode == 0


def load_and_evaluate(ctx: Context) -> tuple[dict[str, Any], list[Finding]]:
    findings = env_file_findings(ctx.env_file)
    values = parse_env_file(ctx.env_file)
    plan, more = evaluate(values, project=ctx.project, edge=ctx.edge, env_path=ctx.env_file, repo_root=ctx.repo_root)
    return plan, findings + more


def report(findings: list[Finding]) -> None:
    """Findings go to stderr, so stdout stays clean for JSON and for dry-run plans."""
    for finding in findings:
        print(f"{LOG_PREFIX} {finding.level.upper()}: {finding.message}", file=sys.stderr, flush=True)


def require_valid(findings: list[Finding]) -> None:
    report(findings)
    if any(finding.level == "error" for finding in findings):
        raise HostedDeployError("The hosted configuration is not safe to use. Nothing was changed.")


@contextlib.contextmanager
def operation_lock(ctx: Context) -> Iterator[None]:
    """Serialize operations on one instance. A dry run touches nothing."""
    if ctx.dry_run:
        yield
        return
    ctx.state_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(ctx.state_dir, 0o700)
    with open(ctx.state_dir / "operation.lock", "a+", encoding="utf-8") as handle:
        try:
            import fcntl
        except ImportError:  # Advisory locks are a Linux host feature.
            yield
            return
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise HostedDeployError("Another hosted-deploy operation is running for this instance.") from None
        yield


def load_state(ctx: Context) -> dict[str, Any]:
    path = ctx.state_dir / "state.json"
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        raise HostedDeployError(f"{path} is not valid JSON. Inspect it before continuing.") from None
    return loaded if isinstance(loaded, dict) else {}


def write_private_json(path: Path, document: dict[str, Any]) -> None:
    staged = path.with_name(path.name + ".tmp")
    staged.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(staged, 0o600)
    os.replace(staged, path)


def update_state(ctx: Context, **changes: Any) -> None:
    if ctx.dry_run:
        return
    state = load_state(ctx)
    state.update(changes)
    write_private_json(ctx.state_dir / "state.json", state)


def source_revision(repo_root: Path) -> str:
    # A release archive has no Git metadata. Never attribute it to an
    # unrelated checkout above the directory where it was unpacked.
    if (repo_root / ".git").exists():
        try:
            result = subprocess.run(
                ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
                check=False,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            return "unknown"
        revision = result.stdout.strip() if result.returncode == 0 else ""
    else:
        marker = repo_root / ".source-revision"
        try:
            if marker.is_symlink() or not marker.is_file() or marker.stat().st_size > 66:
                return "unknown"
            revision = marker.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            return "unknown"
    return revision if re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", revision) else "unknown"


# --- HTTP ----------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


def http_call(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = 15.0,
    redirects: bool = True,
    proxies: bool = True,
) -> tuple[int, dict[str, str], bytes]:
    if not url.startswith(("http://", "https://")):
        raise ValueError("Only http and https URLs are requested")
    handlers: list[Any] = []
    if not proxies:
        handlers.append(urllib.request.ProxyHandler({}))
    if not redirects:
        handlers.append(_NoRedirect())
    headers = {"User-Agent": "agenthub-hosted-deploy"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.build_opener(*handlers).open(request, timeout=timeout) as response:
            received = {key.lower(): value for key, value in response.headers.items()}
            return int(response.status), received, response.read(MAX_RESPONSE_BYTES)
    except urllib.error.HTTPError as error:
        received = {key.lower(): value for key, value in (error.headers.items() if error.headers else [])}
        body = error.read(MAX_RESPONSE_BYTES) if error.fp is not None else b""
        return int(error.code), received, body


def _json_object(body: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


_NETWORK_ERRORS = (OSError, http.client.HTTPException)


def wait_for_local_health(ctx: Context, runner: Runner, plan: dict[str, Any], timeout: int) -> None:
    url = plan["local_health_url"]
    if runner.dry_run:
        runner.note(f"wait until {url} returns 200 (up to {timeout}s)")
        return
    deadline = time.monotonic() + timeout
    while True:
        try:
            if http_call(url, timeout=5.0, proxies=False)[0] == 200:
                return
        except _NETWORK_ERRORS:
            pass
        if time.monotonic() >= deadline:
            raise HostedDeployError(f"The instance did not become healthy at {url} within {timeout} seconds.")
        time.sleep(2)


LOCAL_GATES: tuple[tuple[str, str, str, dict[str, Any] | None, int], ...] = (
    ("web console is served", "GET", "/", None, 200),
    ("worker bundle manifest is published", "GET", "/downloads/workers/worker-bundles-manifest.json", None, 200),
    ("internal worker API is blocked at the edge", "POST", "/api/internal/jobs/claim", {"worker_id": "deploy-gate"}, 403),
    ("legacy worker registration is blocked at the edge", "POST", "/api/workers/register", {}, 403),
)


def run_local_gates(runner: Runner, plan: dict[str, Any]) -> None:
    """Checks made on the loopback port while the public edge is still closed."""
    base = f"http://127.0.0.1:{plan['http_port']}"
    for name, method, path, payload, expected in LOCAL_GATES:
        if runner.dry_run:
            runner.note(f"gate: {name} ({method} {path} -> {expected})")
            continue
        try:
            status = http_call(base + path, method=method, payload=payload, redirects=False, proxies=False)[0]
        except _NETWORK_ERRORS as failure:
            raise HostedDeployError(f"Local gate failed: {name} ({type(failure).__name__}).") from None
        if status != expected:
            raise HostedDeployError(f"Local gate failed: {name} ({method} {path} returned {status}, expected {expected}).")


# --- Database migration, backup and restore -------------------------------------

# Runs inside the API image. An application start creates tables without an
# Alembic revision; migrating such a database would fail half way, so it is
# refused before Alembic touches anything.
MIGRATE_SNIPPET = """\
import os, sys
from sqlalchemy import create_engine, inspect
engine = create_engine(os.environ["AGENTHUB_DATABASE_URL"])
try:
    tables = set(inspect(engine).get_table_names())
finally:
    engine.dispose()
if tables and "alembic_version" not in tables:
    sys.exit(4)
from alembic.config import main
main(argv=["-c", "apps/api/alembic.ini", "upgrade", "head"])
"""

# The SQLite backup API gives a consistent copy even while the API is serving.
# The copy is made as the owner of the data directory so that no root-owned
# journal file is left behind for the API user.
BACKUP_SNIPPET = """\
import os, shutil, sqlite3, sys
source, target = sys.argv[1], sys.argv[2]
if not os.path.exists(source):
    sys.exit(3)
owner = os.stat(os.path.dirname(source))
staged = source + ".backup"
os.setegid(owner.st_gid)
os.seteuid(owner.st_uid)
try:
    src = sqlite3.connect(source)
    dst = sqlite3.connect(staged)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
finally:
    os.seteuid(0)
    os.setegid(0)
shutil.copyfile(staged, target)
os.remove(staged)
"""

RESTORE_SNIPPET = """\
import os, shutil, sys
source, target = sys.argv[1], sys.argv[2]
for suffix in ("-wal", "-shm"):
    try:
        os.remove(target + suffix)
    except FileNotFoundError:
        pass
owner = os.stat(os.path.dirname(target))
staged = target + ".restore"
shutil.copyfile(source, staged)
os.chown(staged, owner.st_uid, owner.st_gid)
os.chmod(staged, 0o600)
os.replace(staged, target)
"""

# Dry-run output and error messages name the helper instead of printing its source.
SNIPPET_LABELS = {
    MIGRATE_SNIPPET: "<database-migration>",
    BACKUP_SNIPPET: "<sqlite-backup>",
    RESTORE_SNIPPET: "<sqlite-restore>",
}


def migrate(ctx: Context, runner: Runner) -> None:
    result = compose(ctx, runner, "run", "--rm", "--no-deps", "-T", "api", "python", "-c", MIGRATE_SNIPPET, check=False)
    if result.returncode == 4:
        raise HostedDeployError(
            "The database has tables but no Alembic revision, so it was created by an application start "
            "rather than by this tool. Adopt it first (docs/SQLITE_ADOPTION_REHEARSAL.md)."
        )
    if result.returncode != 0:
        raise HostedDeployError(f"The database migration failed with exit code {result.returncode}.")


def sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _helper(ctx: Context, image: str, mounts: list[str], snippet: str, *arguments: str) -> list[str]:
    command = [ctx.docker, "run", "--rm", "--network", "none", "--user", "0:0"]
    for mount in mounts:
        command += ["-v", mount]
    return command + [image, "python", "-c", snippet, *arguments]


def take_backup(ctx: Context, runner: Runner, plan: dict[str, Any], label: str) -> dict[str, Any] | None:
    """Copy the SQLite database into the state directory. Returns None when there is no database yet."""
    backup_id = f"{utc_now().strftime('%Y%m%dT%H%M%SZ')}-{label}"
    backup_dir = ctx.state_dir / "backups" / backup_id
    command = _helper(
        ctx,
        f"{ctx.api_image}:latest",
        [f"{ctx.data_volume}:{DATA_MOUNT}", f"{backup_dir}:/backup"],
        BACKUP_SNIPPET,
        str(plan["sqlite_path"]),
        "/backup/agenthub.db",
    )
    if runner.dry_run:
        runner.run(command)
        return {"id": backup_id, "path": str(backup_dir)}
    backup_dir.mkdir(parents=True)
    with contextlib.suppress(OSError):
        os.chmod(backup_dir, 0o700)
    result = runner.run(command, check=False)
    if result.returncode == 3:
        backup_dir.rmdir()
        runner.say("no database file yet; nothing to back up")
        return None
    if result.returncode != 0:
        raise HostedDeployError(f"The database backup failed with exit code {result.returncode}.")
    copy = backup_dir / "agenthub.db"
    with contextlib.suppress(OSError):
        os.chmod(copy, 0o600)
    digest, size = sha256_file(copy)
    manifest = {
        "id": backup_id,
        "path": str(backup_dir),
        "created_at": utc_now().isoformat(),
        "project": ctx.project,
        "database": "sqlite",
        "sha256": digest,
        "bytes": size,
        "source_revision": source_revision(ctx.repo_root),
    }
    write_private_json(backup_dir / "manifest.json", manifest)
    update_state(ctx, last_backup=backup_id)
    runner.say(f"backup stored: {backup_dir}")
    return manifest


def load_backup(ctx: Context, backup_id: str) -> dict[str, Any]:
    if _BACKUP_ID.match(backup_id) is None:
        raise HostedDeployError("The backup ID is not valid.")
    backup_dir = ctx.state_dir / "backups" / backup_id
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file():
        raise HostedDeployError(f"Backup {backup_id} was not found in {ctx.state_dir / 'backups'}.")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except ValueError:
        manifest = None
    if not isinstance(manifest, dict):
        raise HostedDeployError(f"Backup {backup_id} has an unreadable manifest and was not used.")
    manifest["id"] = backup_id
    manifest["path"] = str(backup_dir)
    return manifest


def restore_backup(ctx: Context, runner: Runner, plan: dict[str, Any], backup: dict[str, Any], image: str) -> None:
    backup_dir = Path(backup["path"])
    if not runner.dry_run:
        digest, _ = sha256_file(backup_dir / "agenthub.db")
        if digest != backup.get("sha256"):
            raise HostedDeployError(f"Backup {backup['id']} failed its integrity check and was not restored.")
    runner.run(
        _helper(
            ctx,
            image,
            [f"{ctx.data_volume}:{DATA_MOUNT}", f"{backup_dir}:/backup:ro"],
            RESTORE_SNIPPET,
            "/backup/agenthub.db",
            str(plan["sqlite_path"]),
        )
    )
    runner.say(f"database restored from backup {backup['id']}")


def _retag(ctx: Context, runner: Runner, source: str, target: str) -> None:
    for image in (ctx.api_image, ctx.web_image):
        if _exists(ctx, runner, "image", f"{image}:{source}"):
            runner.run([ctx.docker, "image", "tag", f"{image}:{source}", f"{image}:{target}"])


# --- Commands ------------------------------------------------------------------


def bundled_worker_pin(ctx: Context, runner: Runner, plan: dict[str, Any], tag: str = "latest") -> str | None:
    """Measure the release itself. Never trust a digest fetched from its public URL."""
    cloud = plan["cloud_runtime"]
    if not cloud["enabled"]:
        return None
    result = runner.run(
        [ctx.docker, "run", "--rm", "--network", "none", "--read-only", "--cap-drop=ALL",
         "--entrypoint", "sha256sum", f"{ctx.web_image}:{tag}",
         "/usr/share/nginx/html/downloads/workers/agenthub-worker-linux.tar.gz"],
        capture=True,
    )
    if runner.dry_run:
        return None
    pin = result.stdout.partition(" ")[0].strip()
    if not re.fullmatch(r"[0-9a-f]{64}", pin):
        raise HostedDeployError("Could not measure the Linux worker in the web image.")
    expected = cloud.get("expected_worker_sha256")
    if expected and expected != pin:
        raise HostedDeployError("The web image does not match the explicitly configured Linux worker SHA-256.")
    return pin


def run_deploy(
    ctx: Context,
    runner: Runner,
    plan: dict[str, Any],
    *,
    pull: bool,
    health_timeout: int,
) -> dict[str, Any] | None:
    """Upgrade in place. The public edge stays closed until the new version passes its local gates."""
    compose(ctx, runner, "config", "--quiet")
    upgrading = _exists(ctx, runner, "image", f"{ctx.api_image}:latest")
    has_data = _exists(ctx, runner, "volume", ctx.data_volume)
    if upgrading:
        _retag(ctx, runner, "latest", "rollback")
    runner.say("building images")
    try:
        compose(ctx, runner, "build", *(["--pull"] if pull else []), "api", "web")
        ctx.worker_pin = bundled_worker_pin(ctx, runner, plan)
    except (Exception, KeyboardInterrupt):
        # An interrupted build can leave just one new :latest image.
        if upgrading:
            _retag(ctx, runner, "rollback", "latest")
        raise
    if upgrading:
        runner.say("closing the public edge and stopping the running version")
        compose(ctx, runner, "stop", *ctx.edge_services, "web", "api")

    backup: dict[str, Any] | None = None
    try:
        if has_data and plan["database"] == "sqlite":
            backup = take_backup(ctx, runner, plan, "pre-deploy")
        runner.say("applying database migrations")
        migrate(ctx, runner)
        runner.say("starting the new version behind the closed edge")
        compose(ctx, runner, "up", "-d", "--no-build", "api", "web")
        wait_for_local_health(ctx, runner, plan, health_timeout)
        run_local_gates(runner, plan)
        if ctx.edge_services:
            runner.say("opening the public edge")
            compose(ctx, runner, "up", "-d", "--no-build")
    except (Exception, KeyboardInterrupt) as raised:
        failure = str(raised) or type(raised).__name__
        if not upgrading:
            compose(ctx, runner, "stop", check=False)
            raise HostedDeployError(
                f"{failure} The first start did not pass its checks. The stack is stopped and its "
                "volumes are kept for inspection."
            ) from None
        log(f"deploy failed: {failure}")
        log("returning to the previous version")
        compose(ctx, runner, "stop", *ctx.edge_services, "web", "api", check=False)
        if backup is not None:
            restore_backup(ctx, runner, plan, backup, f"{ctx.api_image}:rollback")
        _retag(ctx, runner, "rollback", "latest")
        # Restore the digest belonging to the last known good image, even
        # when a new externally configured digest was part of this upgrade.
        prior = {**plan, "cloud_runtime": {**plan["cloud_runtime"], "expected_worker_sha256": ""}}
        ctx.worker_pin = bundled_worker_pin(ctx, runner, prior)
        compose(ctx, runner, "up", "-d", "--no-build")
        data_note = (
            f"The database was restored from backup {backup['id']}."
            if backup is not None
            else "The database was not restored by this tool; restore your own snapshot if the migration ran."
        )
        raise HostedDeployError(f"{failure} The previous version is running again. {data_note}") from None
    return backup


def cmd_normalize_url(args: argparse.Namespace) -> int:
    print(normalize_hosted_app_url(args.url))
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    ctx = Context(args)
    hosted_url = normalize_hosted_app_url(args.hosted_app_url)
    host, https_port = split_origin(hosted_url)
    if ctx.env_file.exists() or ctx.env_file.is_symlink():
        raise HostedDeployError(f"{ctx.env_file} already exists. It is never overwritten; edit it in place.")
    lines = [
        "# AgentHub hosted instance settings.",
        "# Keep this file private (mode 0600), outside any repository, and in your backups.",
        f"{HOSTED_APP_URL_ENV}={hosted_url}",
        f"AGENTHUB_DOMAIN={host}",
    ]
    if https_port != 443:
        lines.append(f"AGENTHUB_PUBLIC_HTTPS_PORT={https_port}")
    lines += [
        f"AGENTHUB_BOOTSTRAP_TOKEN={secrets.token_urlsafe(36)}",
        f"AGENTHUB_SECRET_ENCRYPTION_KEY={secrets.token_hex(32)}",
        "",
        "# Explicitly choose email_code with SMTP or username with sign-up limits.",
        "# AGENTHUB_HOSTED_REGISTRATION_METHOD=email_code",
        "# AGENTHUB_HOSTED_MAX_ACCOUNTS=25",
        "# AGENTHUB_HOSTED_VERIFICATION_IP_HOURLY_LIMIT=3",
        "# AGENTHUB_HOSTED_VERIFICATION_DAILY_LIMIT=10",
        "# Values must not contain '$'.",
        "AGENTHUB_HOSTED_REGISTRATION_ENABLED=false",
        "# AGENTHUB_SMTP_HOST=",
        "# AGENTHUB_SMTP_PORT=587",
        "# AGENTHUB_SMTP_SECURITY=starttls",
        "# AGENTHUB_SMTP_USERNAME=",
        "# AGENTHUB_SMTP_PASSWORD=",
        "# AGENTHUB_SMTP_FROM=",
        "",
        "# Cloud machines stay off until a GCP project is configured.",
        "AGENTHUB_CLOUD_RUNTIME_ENABLED=false",
        "# Leave empty to pin the Linux worker from each verified web image.",
        "# AGENTHUB_CLOUD_RUNTIME_WORKER_PACKAGE_SHA256=",
        "# AGENTHUB_CLOUD_RUNTIME_PROJECT_ID=",
        "# AGENTHUB_CLOUD_RUNTIME_ZONE=us-central1-a",
        "# AGENTHUB_CLOUD_RUNTIME_NETWORK=global/networks/agenthub-runtime",
        "# AGENTHUB_CLOUD_RUNTIME_SUBNETWORK=regions/us-central1/subnetworks/agenthub-runtime-central",
        "# Or select local with a dedicated key and the protected HTTPS edge.",
        "# AGENTHUB_HOSTED_LOCAL_KEY=",
        "# AGENTHUB_HOSTED_LOCAL_MODEL=Qwen3-8B",
        "# AGENTHUB_HOSTED_GATEWAY_PROVIDER=vertex",
        "# AGENTHUB_HOSTED_VERTEX_MODEL=google/gemini-3.5-flash-lite",
        "# AGENTHUB_HOSTED_GLOBAL_MACHINE_LIMIT=2",
        "# AGENTHUB_HOSTED_GLOBAL_TURN_LIMIT=20",
    ]
    if ctx.dry_run:
        log(f"dry run: would create {ctx.env_file} for {hosted_url}")
        return 0
    ctx.env_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(ctx.env_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines) + "\n")
    log(f"created {ctx.env_file} with generated secrets")
    log("next: review the file, then run `hosted-deploy.py check`")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    ctx = Context(args)
    plan, findings = load_and_evaluate(ctx)
    ok = not any(finding.level == "error" for finding in findings)
    if args.json:
        document = {"ok": ok, "plan": plan, "findings": [finding._asdict() for finding in findings]}
        print(json.dumps(document, indent=2, sort_keys=True))
        return 0 if ok else 1
    require_valid(findings)
    log(f"configuration is valid for {plan['hosted_app_url']}")
    return 0


def cmd_render(args: argparse.Namespace) -> int:
    ctx = Context(args)
    ctx.dry_run = True
    plan, findings = load_and_evaluate(ctx)
    ok = not any(finding.level == "error" for finding in findings)
    recorder = Runner(dry_run=True, echo=False)
    if ok:
        run_deploy(ctx, recorder, plan, pull=False, health_timeout=180)
    document = {
        "ok": ok,
        "plan": plan,
        "findings": [finding._asdict() for finding in findings],
        "deploy_steps": recorder.plan,
    }
    output_dir = Path(args.output_dir).expanduser().absolute()
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / "plan.json"
    target.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    report(findings)
    log(f"rendered {target}")
    return 0 if ok else 1


def cmd_deploy(args: argparse.Namespace) -> int:
    ctx = Context(args)
    plan, findings = load_and_evaluate(ctx)
    require_valid(findings)
    if plan["database"] == "postgresql" and not args.confirm_external_db_backup:
        raise HostedDeployError(
            "This instance uses an external PostgreSQL database, which this tool cannot snapshot. "
            "Take a provider snapshot or pg_dump first, then repeat with --confirm-external-db-backup."
        )
    runner = Runner(ctx.dry_run)
    with operation_lock(ctx):
        backup = run_deploy(ctx, runner, plan, pull=args.pull, health_timeout=args.health_timeout)
        update_state(
            ctx,
            last_deploy={
                "at": utc_now().isoformat(),
                "source_revision": source_revision(ctx.repo_root),
                "hosted_app_url": plan["hosted_app_url"],
                "edge": ctx.edge,
                "backup": backup["id"] if backup else None,
            },
        )
    log(f"deployed {plan['hosted_app_url']}")
    log("next: run `hosted-deploy.py verify` before announcing the instance")
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    """Restart the running version with the current env file. No build and no migration."""
    ctx = Context(args)
    plan, findings = load_and_evaluate(ctx)
    require_valid(findings)
    runner = Runner(ctx.dry_run)
    with operation_lock(ctx):
        compose(ctx, runner, "config", "--quiet")
        if not _exists(ctx, runner, "image", f"{ctx.api_image}:latest"):
            raise HostedDeployError("This instance has not been deployed yet. Run deploy first.")
        ctx.worker_pin = bundled_worker_pin(ctx, runner, plan)
        runner.say("applying the env file to the running version")
        compose(ctx, runner, "up", "-d", "--no-build", "api", "web")
        wait_for_local_health(ctx, runner, plan, args.health_timeout)
        run_local_gates(runner, plan)
        if ctx.edge_services:
            compose(ctx, runner, "up", "-d", "--no-build")
    log("settings applied")
    return 0


def cmd_backup(args: argparse.Namespace) -> int:
    ctx = Context(args)
    plan, findings = load_and_evaluate(ctx)
    require_valid(findings)
    if plan["database"] != "sqlite":
        raise HostedDeployError(
            "This instance uses an external PostgreSQL database. Back it up with a provider snapshot or pg_dump."
        )
    runner = Runner(ctx.dry_run)
    with operation_lock(ctx):
        backup = take_backup(ctx, runner, plan, "manual")
    return 0 if backup is not None else 1


def cmd_rollback(args: argparse.Namespace) -> int:
    ctx = Context(args)
    plan, findings = load_and_evaluate(ctx)
    require_valid(findings)
    runner = Runner(ctx.dry_run)
    with operation_lock(ctx):
        if not _exists(ctx, runner, "image", f"{ctx.api_image}:rollback"):
            raise HostedDeployError("No previous version is kept on this host, so there is nothing to roll back to.")
        backup: dict[str, Any] | None = None
        if args.data == "restore":
            if plan["database"] != "sqlite":
                raise HostedDeployError(
                    "Restore the PostgreSQL snapshot with your provider's tools, then run rollback --data keep."
                )
            if ctx.dry_run:
                backup_id = args.backup_id or "MOST-RECENT-BACKUP"
                backup = {"id": backup_id, "path": str(ctx.state_dir / "backups" / backup_id)}
            else:
                backup_id = args.backup_id or load_state(ctx).get("last_backup")
                if not backup_id:
                    raise HostedDeployError("No backup is recorded. Pass --backup-id, or use --data keep.")
                backup = load_backup(ctx, str(backup_id))
        ctx.worker_pin = bundled_worker_pin(ctx, runner, plan, "rollback")
        runner.say("closing the public edge and stopping the running version")
        compose(ctx, runner, "stop", *ctx.edge_services, "web", "api")
        if backup is not None:
            restore_backup(ctx, runner, plan, backup, f"{ctx.api_image}:rollback")
        _retag(ctx, runner, "rollback", "latest")
        compose(ctx, runner, "up", "-d", "--no-build", "api", "web")
        wait_for_local_health(ctx, runner, plan, args.health_timeout)
        if ctx.edge_services:
            compose(ctx, runner, "up", "-d", "--no-build")
        update_state(
            ctx,
            last_rollback={
                "at": utc_now().isoformat(),
                "data": args.data,
                "backup": backup["id"] if backup else None,
            },
        )
    log("the previous version is running again")
    return 0


def _certificate_days(host: str, port: int) -> float:
    context = ssl.create_default_context()
    with socket.create_connection((host, port), timeout=10.0) as raw:
        with context.wrap_socket(raw, server_hostname=host) as secured:
            certificate = secured.getpeercert()
    return (ssl.cert_time_to_seconds(str(certificate["notAfter"])) - time.time()) / 86400.0


Gate = Callable[[], "tuple[bool, str]"]


def public_gates(plan: dict[str, Any], args: argparse.Namespace) -> list[tuple[str, Gate]]:
    """Read-only checks against the public origin. Certificates are always verified."""
    base = str(plan["hosted_app_url"])
    host = str(plan["domain"])
    port = int(plan["public_https_port"])

    def status_gate(method: str, path: str, expected: tuple[int, ...], payload: dict[str, Any] | None = None) -> Gate:
        def run() -> tuple[bool, str]:
            status = http_call(base + path, method=method, payload=payload)[0]
            return status in expected, f"{method} {path} -> {status}"

        return run

    def certificate() -> tuple[bool, str]:
        days = _certificate_days(host, port)
        return days >= args.min_cert_days, f"certificate is valid for {days:.0f} more days"

    def health() -> tuple[bool, str]:
        status, headers, body = http_call(f"{base}/healthz")
        hsts = "max-age=" in headers.get("strict-transport-security", "")
        healthy = status == 200 and _json_object(body).get("status") == "ok"
        return healthy and hsts, f"GET /healthz -> {status}, HSTS {'present' if hsts else 'missing'}"

    def http_redirect() -> tuple[bool, str]:
        status, headers, _ = http_call(f"http://{host}/", redirects=False)
        secure = headers.get("location", "").lower().startswith("https://")
        return status in (301, 302, 307, 308) and secure, f"GET http://{host}/ -> {status}"

    def entry(mode: str) -> Gate:
        def run() -> tuple[bool, str]:
            status, headers, _ = http_call(f"{base}/?mode={mode}")
            html = headers.get("content-type", "").lower().startswith("text/html")
            framing = bool(headers.get("x-frame-options")) and headers.get("x-content-type-options", "").lower() == "nosniff"
            return status == 200 and html and framing, f"GET /?mode={mode} -> {status}"

        return run

    def hosted_status() -> tuple[bool, str]:
        status, _, body = http_call(f"{base}/api/auth/hosted")
        payload = _json_object(body)
        enabled = status == 200 and payload.get("enabled") is True
        registration = payload.get("registration_enabled") is True
        cloud = payload.get("cloud_enabled") is True
        ok = enabled and (registration or not args.require_registration) and (cloud or not args.require_cloud)
        detail = (
            f"hosted {'on' if enabled else 'off'}, registration {'open' if registration else 'closed'}, "
            f"cloud machines {'on' if cloud else 'off'}"
        )
        return ok, detail

    def bundle_manifest() -> tuple[bool, str]:
        status, _, body = http_call(f"{base}/downloads/workers/worker-bundles-manifest.json")
        return status == 200 and bool(_json_object(body)), f"GET worker bundle manifest -> {status}"

    def website() -> tuple[bool, str]:
        site = normalize_hosted_app_url(args.website_url, name="--website-url")
        status, _, body = http_call(f"{site}/site-release.json")
        same = _json_object(body).get("hosted_app_url") == base
        return status == 200 and same, f"website release manifest {'matches' if same else 'does not match'} this instance"

    invalid_enrollment = {
        "enrollment_token": "invalid",
        "worker_id": "verify-gate",
        "machine_name": "verify-gate",
        "os": "linux",
        "connection_mode": "public_relay",
        "transport_state": "polling",
        "reachable_backends": [],
        "workspace_roots": ["/tmp"],
        "capabilities": {},
    }
    gates: list[tuple[str, Gate]] = [
        ("tls-certificate", certificate),
        ("https-health", health),
    ]
    if port == 443:
        gates.append(("http-redirect", http_redirect))
    gates += [
        ("entry-register", entry("register")),
        ("entry-login", entry("login")),
        ("hosted-status", hosted_status),
        ("auth-required", status_gate("GET", "/api/auth/me", (401, 403))),
        ("internal-api-blocked", status_gate("POST", "/api/internal/jobs/claim", (403,), {"worker_id": "verify-gate"})),
        ("legacy-worker-register-blocked", status_gate("POST", "/api/workers/register", (403,), {})),
        # 429 means the limiter answered first, which also proves the relay is not open.
        ("worker-relay-rejects-invalid-enrollment", status_gate("POST", "/api/worker/enroll", (403, 429), invalid_enrollment)),
        ("worker-bundle-manifest", bundle_manifest),
        ("worker-bundle-linux", status_gate("HEAD", "/downloads/workers/agenthub-worker-linux.tar.gz", (200,))),
    ]
    if args.website_url:
        gates.append(("website-consistency", website))
    return gates


def cmd_verify(args: argparse.Namespace) -> int:
    ctx = Context(args)
    plan, findings = load_and_evaluate(ctx)
    require_valid(findings)
    results: list[dict[str, Any]] = []
    for name, gate in public_gates(plan, args):
        if ctx.dry_run:
            results.append({"gate": name, "ok": None, "detail": "not run (dry run)"})
            continue
        try:
            ok, detail = gate()
        except HostedDeployError as failure:
            ok, detail = False, str(failure)
        except (*_NETWORK_ERRORS, ValueError, KeyError) as failure:
            ok, detail = False, f"{type(failure).__name__}: {failure}"
        results.append({"gate": name, "ok": ok, "detail": detail})
    passed = all(result["ok"] is not False for result in results)
    if args.json:
        print(json.dumps({"ok": passed, "hosted_app_url": plan["hosted_app_url"], "gates": results}, indent=2))
    else:
        for result in results:
            label = "SKIP" if result["ok"] is None else "PASS" if result["ok"] else "FAIL"
            log(f"{label}  {result['gate']:<42} {result['detail']}")
        log("all verification gates passed" if passed else "verification failed; do not announce this instance")
    return 0 if passed else 1


def cmd_status(args: argparse.Namespace) -> int:
    ctx = Context(args)
    plan, findings = load_and_evaluate(ctx)
    report(findings)
    state = load_state(ctx)
    cloud = plan["cloud_runtime"]
    last_deploy = state.get("last_deploy") or {}
    log(f"project: {ctx.project}")
    log(f"hosted app: {plan['hosted_app_url']}")
    log(f"edge: {ctx.edge}")
    log(f"database: {plan['database']}")
    log(f"self sign-up: {'open' if plan['registration_open'] else 'closed'}")
    if not cloud["enabled"]:
        log("cloud machines: disabled")
    else:
        paused = ", paused by a global limit of 0" if cloud["paused"] else ""
        log(f"cloud machines: enabled in project {cloud['project_id']} ({cloud['zone']}){paused}")
    log(f"last deploy: {last_deploy.get('at', 'never')} (revision {last_deploy.get('source_revision', 'unknown')})")
    log(f"last backup: {state.get('last_backup', 'none')}")
    if not ctx.dry_run:
        try:
            compose(ctx, Runner(False), "ps", check=False)
        except HostedDeployError:
            log("Docker is not available here, so container status is not shown")
    return 0


def cloud_audit_commands(plan: dict[str, Any]) -> list[str]:
    project_id = plan["cloud_runtime"]["project_id"] or "PROJECT_ID"
    return [
        f'gcloud compute instances list --project {project_id} --filter="labels.managed-by=agenthub" '
        '--format="table(name,zone,status,creationTimestamp)"',
        f'gcloud compute disks list --project {project_id} --filter="labels.managed-by=agenthub" '
        '--format="table(name,zone,sizeGb,users)"',
    ]


def reclaim_cloud_machines(ctx: Context, runner: Runner) -> None:
    """Delete every machine a lease still owns and wait until the cloud confirms it.

    The reclaim command ships with the API and only works while cloud machines
    are still enabled, so it runs inside the running API container.
    """
    runner.say("reclaiming cloud machines; this waits for the cloud to confirm each deletion")
    result = compose(ctx, runner, "exec", "-T", "api", "python", "-m", "app.cloud_runtime_reaper", "drain", check=False)
    if result.returncode != 0:
        raise HostedDeployError(
            f"Cloud machines are not confirmed as reclaimed (exit code {result.returncode}). Any lease ID "
            "printed above still owns a machine. The API container must be running for this step; repeat "
            "the stage until it succeeds."
        )


def cmd_decommission(args: argparse.Namespace) -> int:
    ctx = Context(args)
    plan, findings = load_and_evaluate(ctx)
    require_valid(findings)
    runner = Runner(ctx.dry_run)
    cloud = plan["cloud_runtime"]
    uses_cloud = bool(cloud["project_id"])
    with operation_lock(ctx):
        if args.stage == "drain":
            compose(ctx, runner, "stop", *ctx.edge_services, "web")
            log("the public entry is closed; the API keeps running so cloud machines can still be reclaimed")
            if cloud["enabled"]:
                reclaim_cloud_machines(ctx, runner)
            if uses_cloud:
                log("confirm in the cloud project that both of these return no rows before the next stage:")
                for command in cloud_audit_commands(plan):
                    log(f"  {command}")
        elif args.stage == "stop":
            if uses_cloud and not args.confirm_no_cloud_machines:
                raise HostedDeployError(
                    "Cloud machines may still exist. Check that both commands return no rows, then repeat "
                    "with --confirm-no-cloud-machines:\n  " + "\n  ".join(cloud_audit_commands(plan))
                )
            if cloud["enabled"]:
                reclaim_cloud_machines(ctx, runner)
            compose(ctx, runner, "stop")
            backup = None
            if plan["database"] == "sqlite" and _exists(ctx, runner, "volume", ctx.data_volume):
                backup = take_backup(ctx, runner, plan, "final")
            compose(ctx, runner, "down")
            update_state(
                ctx,
                decommission={"stopped_at": utc_now().isoformat(), "final_backup": backup["id"] if backup else None},
            )
            log("the stack is removed; its volumes and backups are kept until the purge stage")
        else:
            if args.confirm_project != ctx.project:
                raise HostedDeployError(f"Purging deletes all data. Repeat with --confirm-project {ctx.project}.")
            final_backup = (load_state(ctx).get("decommission") or {}).get("final_backup")
            if plan["database"] == "sqlite" and not final_backup and not args.without_backup and not ctx.dry_run:
                raise HostedDeployError(
                    "No final backup is recorded. Run the stop stage first, or pass --without-backup to "
                    "delete the data anyway."
                )
            compose(ctx, runner, "down", "--volumes")
            log("volumes deleted")
            log(f"still to do by hand: remove {ctx.env_file}, expire backups in {ctx.state_dir / 'backups'},")
            log("revoke the instance service account role, and release the DNS record")
    return 0


# --- Command line ----------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--env-file", default=DEFAULT_ENV_FILE, help=f"Hosted env file, default {DEFAULT_ENV_FILE}")
    common.add_argument("--state-dir", default=DEFAULT_STATE_DIR, help=f"Backups and state, default {DEFAULT_STATE_DIR}")
    common.add_argument("--project", default=DEFAULT_PROJECT, help=f"Compose project name, default {DEFAULT_PROJECT}")
    common.add_argument(
        "--edge",
        choices=("caddy", "external"),
        default="caddy",
        help="caddy: bundled HTTPS edge (default). external: your own TLS proxy forwards to the loopback port",
    )
    common.add_argument("--docker", default="docker", help="Docker CLI to run")
    common.add_argument("--repo-root", default=str(REPO_ROOT), help="AgentHub source tree, default this checkout")
    common.add_argument("--dry-run", action="store_true", help="Print what would run; change nothing")

    parser = argparse.ArgumentParser(
        prog="hosted-deploy.py",
        description="Operate one isolated hosted AgentHub instance.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    normalize = commands.add_parser("normalize-url", help="Print the canonical trusted hosted app origin")
    normalize.add_argument("url")
    normalize.set_defaults(handler=cmd_normalize_url)

    init = commands.add_parser("init", parents=[common], help="Create the env file with generated secrets")
    init.add_argument("--hosted-app-url", required=True, help="Public HTTPS origin, for example https://app.myagenthub.dev")
    init.set_defaults(handler=cmd_init)

    check = commands.add_parser("check", parents=[common], help="Validate the configuration offline")
    check.add_argument("--json", action="store_true", help="Emit the plan and findings as JSON")
    check.set_defaults(handler=cmd_check)

    render = commands.add_parser("render", parents=[common], help="Write the deployment plan for review, offline")
    render.add_argument("--output-dir", required=True, help="Directory that receives plan.json")
    render.set_defaults(handler=cmd_render)

    deploy = commands.add_parser("deploy", parents=[common], help="Back up, migrate, start and gate a new version")
    deploy.add_argument("--pull", action="store_true", help="Refresh base images while building")
    deploy.add_argument("--health-timeout", type=int, default=180, help="Seconds to wait for /healthz, default 180")
    deploy.add_argument(
        "--confirm-external-db-backup",
        action="store_true",
        help="Required with PostgreSQL: you took a snapshot or pg_dump yourself",
    )
    deploy.set_defaults(handler=cmd_deploy)

    apply = commands.add_parser("apply", parents=[common], help="Restart the running version with the current env file")
    apply.add_argument("--health-timeout", type=int, default=180, help="Seconds to wait for /healthz, default 180")
    apply.set_defaults(handler=cmd_apply)

    backup = commands.add_parser("backup", parents=[common], help="Take a consistent SQLite backup")
    backup.set_defaults(handler=cmd_backup)

    rollback = commands.add_parser("rollback", parents=[common], help="Return to the previous version")
    rollback.add_argument(
        "--data",
        choices=("restore", "keep"),
        required=True,
        help="restore: also restore the database backup. keep: leave the database as it is",
    )
    rollback.add_argument("--backup-id", help="Backup to restore, default the most recent one")
    rollback.add_argument("--health-timeout", type=int, default=180, help="Seconds to wait for /healthz, default 180")
    rollback.set_defaults(handler=cmd_rollback)

    verify = commands.add_parser("verify", parents=[common], help="Run the read-only go-live gates over HTTPS")
    verify.add_argument("--require-registration", action="store_true", help="Fail unless self sign-up is open")
    verify.add_argument("--require-cloud", action="store_true", help="Fail unless cloud machines are enabled")
    verify.add_argument("--website-url", help="Also check that this website links to the same hosted app")
    verify.add_argument("--min-cert-days", type=int, default=14, help="Minimum certificate validity, default 14 days")
    verify.add_argument("--json", action="store_true", help="Emit results as JSON")
    verify.set_defaults(handler=cmd_verify)

    status = commands.add_parser("status", parents=[common], help="Show the instance and its last operations")
    status.set_defaults(handler=cmd_status)

    decommission = commands.add_parser("decommission", parents=[common], help="Retire the instance in stages")
    decommission.add_argument("--stage", choices=("drain", "stop", "purge"), required=True)
    decommission.add_argument("--confirm-no-cloud-machines", action="store_true", help="stop: no cloud machine or disk remains")
    decommission.add_argument("--confirm-project", default="", help="purge: repeat the Compose project name")
    decommission.add_argument("--without-backup", action="store_true", help="purge: delete data without a final backup")
    decommission.set_defaults(handler=cmd_decommission)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.handler(args))
    except (HostedDeployError, OSError) as failure:
        print(f"{LOG_PREFIX} ERROR: {failure}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
