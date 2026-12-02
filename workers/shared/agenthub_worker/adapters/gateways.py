"""Zero-mutation gateway virtual profiles (`zai`, `qcode`, `~/.cc-switch/cc-switch.db`, and env).

SECURITY INVARIANT:
Extracted credentials (`ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `OPENAI_API_KEY`, etc.)
live strictly inside `_PrivateEnvStore` in Worker memory for child `subprocess` execution ONLY.
They MUST NEVER appear in `ProviderSnapshot`, `diagnostics`, logs, `__repr__`, or exceptions.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any
from urllib.parse import urlsplit, urlunsplit


SAFE_INJECTED_ENV_KEYS = frozenset(
    {
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_MODEL",
        "ANTHROPIC_SMALL_FAST_MODEL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS",
        "GOOGLE_GEMINI_BASE_URL",
        "GEMINI_API_KEY",
        "GEMINI_MODEL",
        "OPENAI_BASE_URL",
        "OPENAI_API_KEY",
    }
)

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9_-]+")


class _PrivateEnvStore:
    """Opaque credential holder that refuses to format secret values in repr/str."""

    __slots__ = ("_values",)

    def __init__(self, values: Mapping[str, str]) -> None:
        self._values: dict[str, str] = {
            str(k): str(v)
            for k, v in values.items()
            if str(k) in SAFE_INJECTED_ENV_KEYS and "\x00" not in str(v)
        }

    def copy_for_subprocess(self) -> dict[str, str]:
        return dict(self._values)

    def keys(self) -> list[str]:
        return sorted(self._values.keys())

    def __repr__(self) -> str:
        return f"_PrivateEnvStore(keys={self.keys()!r}, values='[REDACTED]')"

    __str__ = __repr__


def _sanitize_public_url(raw_url: str) -> str:
    """Strip any userinfo or query parameters from a URL before exposing it in diagnostics."""
    cleaned = str(raw_url or "").strip()
    if not cleaned:
        return ""
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return ""
    host = parts.hostname or ""
    if not host:
        return ""
    netloc = f"{host}:{parts.port}" if parts.port else host
    return urlunsplit((parts.scheme or "https", netloc, parts.path or "", "", ""))


def _slugify(raw: str) -> str:
    lowered = str(raw or "").strip().lower()
    # Keep ASCII letters/digits/hyphens; fall back to deterministic short slug when CJK-only.
    slug = _SLUG_CLEAN_RE.sub("-", lowered).strip("-_")
    if slug:
        return slug[:40].rstrip("-_")
    return "profile"


def _classify_convenience_alias(provider_id: str, name: str, website_url: str, base_url: str) -> str | None:
    combined = f"{provider_id} {name} {website_url} {base_url}".lower()
    if any(marker in combined for marker in ("z.ai", "bigmodel.cn", "open.bigmodel", "zhipu", "glm")) or provider_id.lower() == "zai" or name.strip().lower() == "zai":
        return "zai"
    if "qcode" in combined:
        return "qcode"
    return None


@dataclass
class GatewayProfile:
    backend: str
    base_backend: str
    display_name: str
    base_url: str
    source: str
    models: list[dict[str, str]] = field(default_factory=list)
    _private_env: _PrivateEnvStore = field(repr=False, default_factory=lambda: _PrivateEnvStore({}))

    def __post_init__(self) -> None:
        self.base_url = _sanitize_public_url(self.base_url)

    def subprocess_env(self) -> dict[str, str]:
        env = self._private_env.copy_for_subprocess()
        if self.base_backend == "claude" and "ANTHROPIC_AUTH_TOKEN" in env and "ANTHROPIC_API_KEY" not in env:
            # Prevent ambient ANTHROPIC_API_KEY from overriding injected gateway token.
            env["ANTHROPIC_API_KEY"] = ""
        return env

    def public_diagnostics(self, *, base_available: bool) -> dict[str, Any]:
        return {
            "available": bool(base_available),
            "gateway": True,
            "display_name": self.display_name,
            "base_backend": self.base_backend,
            "base_url": _sanitize_public_url(self.base_url),
            "source": self.source,
            "auth_status": "ready" if base_available else "unknown",
            "models": list(self.models),
            "feature_overrides": {},
        }


def _cc_switch_disabled(env: Mapping[str, str]) -> bool:
    raw = str(env.get("AGENTHUB_DISABLE_CC_SWITCH") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _resolve_cc_switch_db_path(
    *,
    home: Path | str | None = None,
    base_env: Mapping[str, str] | None = None,
) -> Path | None:
    env = os.environ if base_env is None else base_env
    if _cc_switch_disabled(env):
        return None
    explicit = str(env.get("AGENTHUB_CC_SWITCH_DB") or "").strip()
    if explicit:
        candidate = Path(explicit).expanduser()
        return candidate if candidate.is_file() else None
    eff_home = Path(home) if home is not None else Path(
        str(env.get("USERPROFILE") or env.get("HOME") or Path.home())
    )
    candidate = eff_home / ".cc-switch" / "cc-switch.db"
    return candidate if candidate.is_file() else None


def _extract_claude_gateway_models(env_cfg: Mapping[str, Any]) -> list[dict[str, str]]:
    models: list[dict[str, str]] = []
    seen: set[str] = set()
    for key in (
        "ANTHROPIC_MODEL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        "ANTHROPIC_SMALL_FAST_MODEL",
    ):
        val = str(env_cfg.get(key) or "").strip()
        if val and val not in seen:
            seen.add(val)
            models.append({"id": val, "label": val})
    if not models:
        models = [{"id": "sonnet", "label": "sonnet"}, {"id": "opus", "label": "opus"}]
    return models


def discover_gateway_profiles(
    *,
    home: Path | str | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, GatewayProfile]:
    """Discover zero-mutation virtual gateway backends from env vars and `~/.cc-switch/cc-switch.db`."""
    env = os.environ if base_env is None else base_env
    profiles: dict[str, GatewayProfile] = {}

    # 1. Built-in env-driven gateways (`zai`, `qcode`)
    zai_key = str(env.get("ZAI_API_KEY") or "").strip()
    if zai_key:
        zai_url = str(env.get("ZAI_ANTHROPIC_BASE_URL") or "https://api.z.ai/api/anthropic").strip()
        profiles["zai"] = GatewayProfile(
            backend="zai",
            base_backend="claude",
            display_name="Z.AI (GLM)",
            base_url=zai_url,
            source="env",
            models=[
                {"id": "glm-5", "label": "GLM-5"},
                {"id": "glm-4.7", "label": "GLM-4.7"},
            ],
            _private_env=_PrivateEnvStore(
                {
                    "ANTHROPIC_BASE_URL": zai_url,
                    "ANTHROPIC_AUTH_TOKEN": zai_key,
                    "ANTHROPIC_API_KEY": "",
                }
            ),
        )

    qcode_key = str(env.get("QCODE_API_KEY") or "").strip()
    if qcode_key:
        qcode_url = str(env.get("QCODE_ANTHROPIC_BASE_URL") or "https://api.qcode.vip").strip()
        profiles["qcode"] = GatewayProfile(
            backend="qcode",
            base_backend="claude",
            display_name="QCode",
            base_url=qcode_url,
            source="env",
            models=[{"id": "sonnet", "label": "sonnet"}, {"id": "opus", "label": "opus"}],
            _private_env=_PrivateEnvStore(
                {
                    "ANTHROPIC_BASE_URL": qcode_url,
                    "ANTHROPIC_AUTH_TOKEN": qcode_key,
                    "ANTHROPIC_API_KEY": "",
                }
            ),
        )

    # 2. Read-only `~/.cc-switch/cc-switch.db` auto-discovery
    db_path = _resolve_cc_switch_db_path(home=home, base_env=env)
    if db_path is None:
        return profiles

    connection: sqlite3.Connection | None = None
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=1.5)
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT id, name, app_type, settings_config, website_url FROM providers"
        ).fetchall()
    except (OSError, sqlite3.Error):
        rows = []
    finally:
        if connection is not None:
            connection.close()

    used_slugs: set[str] = set()
    for row in rows:
        raw_id = str(row["id"] or "").strip()
        raw_name = str(row["name"] or raw_id or "Provider").strip()
        app_type = str(row["app_type"] or "").strip().lower()
        website_url = str(row["website_url"] or "").strip()
        raw_settings = row["settings_config"]
        if not isinstance(raw_settings, str) or not raw_settings.strip():
            continue
        try:
            parsed_cfg = json.loads(raw_settings)
        except (ValueError, TypeError):
            continue
        if not isinstance(parsed_cfg, dict):
            continue
        env_cfg = parsed_cfg.get("env")
        if not isinstance(env_cfg, dict):
            continue

        if app_type == "claude":
            base_url = str(env_cfg.get("ANTHROPIC_BASE_URL") or "").strip()
            auth_token = str(env_cfg.get("ANTHROPIC_AUTH_TOKEN") or "").strip()
            api_key = str(env_cfg.get("ANTHROPIC_API_KEY") or "").strip()
            if not base_url or not (auth_token or api_key):
                continue
            base_slug = _slugify(raw_id or raw_name)
            slug = base_slug
            counter = 2
            while f"claude:{slug}" in used_slugs:
                slug = f"{base_slug}-{counter}"
                counter += 1
            backend_id = f"claude:{slug}"
            used_slugs.add(backend_id)

            injected = {
                str(k): str(v)
                for k, v in env_cfg.items()
                if str(k) in SAFE_INJECTED_ENV_KEYS and isinstance(v, (str, int, float)) and str(v).strip()
            }
            models = _extract_claude_gateway_models(env_cfg)
            profile = GatewayProfile(
                backend=backend_id,
                base_backend="claude",
                display_name=f"Claude · {raw_name}",
                base_url=base_url,
                source="cc-switch",
                models=models,
                _private_env=_PrivateEnvStore(injected),
            )
            profiles[backend_id] = profile

            alias = _classify_convenience_alias(raw_id, raw_name, website_url, base_url)
            if alias and alias not in profiles:
                alias_label = "Z.AI (GLM)" if alias == "zai" else ("QCode" if alias == "qcode" else raw_name)
                profiles[alias] = GatewayProfile(
                    backend=alias,
                    base_backend="claude",
                    display_name=alias_label,
                    base_url=base_url,
                    source="cc-switch",
                    models=models,
                    _private_env=_PrivateEnvStore(injected),
                )

        elif app_type == "gemini":
            base_url = str(env_cfg.get("GOOGLE_GEMINI_BASE_URL") or "").strip()
            gem_key = str(env_cfg.get("GEMINI_API_KEY") or "").strip()
            if not base_url or not gem_key:
                continue
            base_slug = _slugify(raw_id or raw_name)
            slug = base_slug
            counter = 2
            while f"gemini:{slug}" in used_slugs:
                slug = f"{base_slug}-{counter}"
                counter += 1
            backend_id = f"gemini:{slug}"
            used_slugs.add(backend_id)
            injected = {
                str(k): str(v)
                for k, v in env_cfg.items()
                if str(k) in SAFE_INJECTED_ENV_KEYS and isinstance(v, (str, int, float)) and str(v).strip()
            }
            gem_model = str(env_cfg.get("GEMINI_MODEL") or "").strip()
            models = [{"id": gem_model, "label": gem_model}] if gem_model else [{"id": "gemini-2.5-pro", "label": "Gemini 2.5 Pro"}]
            profiles[backend_id] = GatewayProfile(
                backend=backend_id,
                base_backend="gemini",
                display_name=f"Gemini · {raw_name}",
                base_url=base_url,
                source="cc-switch",
                models=models,
                _private_env=_PrivateEnvStore(injected),
            )

    return profiles
