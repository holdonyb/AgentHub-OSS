from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agenthub_worker.adapters.gateways import GatewayProfile, discover_gateway_profiles
from agenthub_worker.adapters.plugins import OpenAdapterPlugin, discover_open_adapter_plugins
from agenthub_worker.adapters.registry import (
    NATIVE_ADAPTER_SPECS,
    probe_native_adapter_auth,
    probe_native_adapter_models,
)
from agenthub_worker.cli_resolver import (
    build_sanitized_child_env,
    is_cli_command_available,
    resolve_backend_executable,
)

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 workers fall back when TOML support is absent.
    tomllib = None  # type: ignore[assignment]

CORE_PROVIDER_KEYS = ("codex", "claude", "kimi", "opencode")
VALID_AUTH_STATUSES = frozenset({"ready", "auth_required", "handoff_required", "unknown"})
PROVIDER_STATIC_PROBE_TTL_SECONDS = 1800.0
PROVIDER_AUTH_DIAGNOSTIC_TTL_SECONDS = 600.0


def _stat_signature(path: Path) -> tuple[bool, int, int]:
    try:
        st = path.stat()
    except OSError:
        return (False, 0, 0)
    return (
        True,
        int(st.st_size),
        int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000))),
    )


def _preferred_claude_interactive_bridge() -> str:
    return "psmux" if os.name == "nt" else "tmux"


def _model_entry(model_id: str, label: str | None = None) -> dict[str, str]:
    normalized = model_id.strip()
    return {"id": normalized, "label": (label or normalized).strip()}


def _dedupe_models(models: list[dict[str, str]]) -> list[dict[str, str]]:
    ordered: list[dict[str, str]] = []
    seen: set[str] = set()
    for model in models:
        model_id = str(model.get("id") or "").strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        ordered.append({"id": model_id, "label": str(model.get("label") or model_id).strip()})
    return ordered


def _normalize_auth_status(raw: Any) -> str:
    val = str(raw or "unknown").strip()
    return val if val in VALID_AUTH_STATUSES else "unknown"


@dataclass
class AgentProvider:
    backend: str
    executable: str
    default_models: list[dict[str, str]] = field(default_factory=list)
    modes: list[dict[str, str]] = field(default_factory=list)
    features: dict[str, Any] = field(default_factory=dict)
    display_name: str = ""
    _diagnostic_cache: dict[str, Any] | None = field(default=None, init=False, repr=False)
    _diagnostic_cache_at: float = field(default=0.0, init=False, repr=False)
    _diagnostic_cache_ttl_seconds: float = field(
        default=PROVIDER_AUTH_DIAGNOSTIC_TTL_SECONDS, init=False, repr=False
    )
    _diagnostic_auth_sig: tuple[Any, ...] | None = field(default=None, init=False, repr=False)
    _static_probe_cache: dict[str, Any] | None = field(default=None, init=False, repr=False)
    _static_probe_cache_at: float = field(default=0.0, init=False, repr=False)
    _static_probe_ttl_seconds: float = field(
        default=PROVIDER_STATIC_PROBE_TTL_SECONDS, init=False, repr=False
    )
    _static_probe_sig: tuple[Any, ...] | None = field(default=None, init=False, repr=False)

    def invalidate_diagnostic_cache(self, *, include_static: bool = True) -> None:
        self._diagnostic_cache = None
        self._diagnostic_cache_at = 0.0
        self._diagnostic_auth_sig = None
        if include_static:
            self._static_probe_cache = None
            self._static_probe_cache_at = 0.0
            self._static_probe_sig = None

    def _static_env_signature(self) -> tuple[str, ...]:
        if self.backend == "codex":
            return (str(os.getenv("AGENTHUB_CODEX_NATIVE_GOAL_COMMAND") or "").strip().lower(),)
        if self.backend == "claude":
            return (str(os.getenv("AGENTHUB_CLAUDE_INTERACTIVE_BRIDGE") or "").strip().lower(),)
        return ()

    def _auth_config_signature(self) -> tuple[Any, ...]:
        home = Path(os.getenv("USERPROFILE") or os.getenv("HOME") or str(Path.home()))
        if self.backend == "codex":
            codex_home = Path(os.getenv("CODEX_HOME") or (home / ".codex"))
            return (
                _stat_signature(codex_home / "auth.json"),
                _stat_signature(codex_home / "config.toml"),
                _stat_signature(codex_home / "models_cache.json"),
                bool(str(os.getenv("OPENAI_API_KEY") or "").strip()),
            )
        if self.backend == "claude":
            claude_home = Path(os.getenv("CLAUDE_CODE_HOME") or (home / ".claude"))
            return (
                _stat_signature(claude_home / ".credentials.json"),
                _stat_signature(claude_home / "settings.json"),
                _stat_signature(home / ".claude.json"),
                bool(str(os.getenv("ANTHROPIC_API_KEY") or "").strip()),
            )
        if self.backend == "kimi":
            kimi_home = Path(os.getenv("KIMI_HOME") or (home / ".kimi"))
            cred_dir = kimi_home / "credentials"
            cred_sigs: list[tuple[str, tuple[bool, int, int]]] = []
            if cred_dir.is_dir():
                try:
                    for p in sorted(cred_dir.glob("*.json"), key=lambda item: item.name.lower()):
                        cred_sigs.append((p.name, _stat_signature(p)))
                except OSError:
                    pass
            return (_stat_signature(kimi_home / "config.toml"), tuple(cred_sigs))
        if self.backend == "opencode":
            xdg_data = Path(os.getenv("XDG_DATA_HOME") or (home / ".local" / "share"))
            xdg_config = Path(os.getenv("XDG_CONFIG_HOME") or (home / ".config"))
            return (
                _stat_signature(xdg_data / "opencode" / "auth.json"),
                _stat_signature(home / ".local" / "share" / "opencode" / "auth.json"),
                _stat_signature(xdg_config / "opencode" / "opencode.json"),
            )
        if self.backend == "agy":
            agy_dir = home / ".gemini" / "antigravity-cli"
            return (
                _stat_signature(agy_dir / "auth.json"),
                _stat_signature(home / ".gemini" / "antigravity" / "auth.json"),
                (agy_dir / "conversation_summaries.db").exists(),
                (home / ".gemini" / "antigravity").exists(),
            )
        if self.backend == "dsh":
            dsh_dir = Path(os.getenv("DSH_HOME") or (home / ".dsh"))
            return (
                _stat_signature(dsh_dir / ".credentials.yaml"),
                bool(str(os.getenv("DEEPSEEK_API_KEY") or "").strip()),
            )
        if self.backend == "grok":
            grok_home = Path(os.getenv("GROK_HOME") or (home / ".grok"))
            return (
                _stat_signature(grok_home / "auth.json"),
                _stat_signature(grok_home / "models_cache.json"),
                bool(str(os.getenv("XAI_API_KEY") or "").strip()),
            )
        if self.backend == "gemini":
            gem_home = Path(os.getenv("GEMINI_CLI_HOME") or (home / ".gemini"))
            return (
                _stat_signature(gem_home / "oauth_creds.json"),
                _stat_signature(gem_home / "google_accounts.json"),
                bool(str(os.getenv("GEMINI_API_KEY") or "").strip()),
                bool(str(os.getenv("GOOGLE_API_KEY") or "").strip()),
            )
        if self.backend == "qwen":
            qwen_home = Path(os.getenv("QWEN_HOME") or (home / ".qwen"))
            return (
                _stat_signature(qwen_home / "oauth_creds.json"),
                bool(str(os.getenv("DASHSCOPE_API_KEY") or "").strip()),
                bool(str(os.getenv("OPENAI_API_KEY") or "").strip()),
            )
        if self.backend == "pi":
            return (_stat_signature(home / ".pi" / "agent" / "auth.json"),)
        return ()

    def _resolve_command_prefix(self, binary_name: str | None = None) -> list[str] | None:
        target = binary_name or self.executable
        try:
            return resolve_backend_executable(target, which=shutil.which)
        except RuntimeError:
            return None

    def is_available(self, *, windows: bool | None = None) -> bool:
        return is_cli_command_available(self.executable, which=shutil.which, windows=windows)

    def get_diagnostic(self) -> dict[str, Any]:
        now = time.monotonic()
        if self._diagnostic_cache is None and self._diagnostic_cache_at == 0.0:
            self._static_probe_cache = None
            self._static_probe_cache_at = 0.0
            self._static_probe_sig = None

        auth_sig = self._auth_config_signature()
        static_env_sig = self._static_env_signature()
        if (
            self._diagnostic_cache is not None
            and (now - self._diagnostic_cache_at) < self._diagnostic_cache_ttl_seconds
            and self._diagnostic_auth_sig == auth_sig
            and self._static_probe_sig is not None
            and self._static_probe_sig[1] == static_env_sig
        ):
            return dict(self._diagnostic_cache)

        prefix: list[str] | None = None
        path = ""
        version = ""
        feature_overrides: dict[str, Any] = {}
        can_reuse_static = (
            self._static_probe_cache is not None
            and (now - self._static_probe_cache_at) < self._static_probe_ttl_seconds
            and self._static_probe_sig is not None
            and self._static_probe_sig[1] == static_env_sig
        )
        if can_reuse_static and self._static_probe_cache is not None:
            cached_prefix = self._static_probe_cache.get("prefix")
            if isinstance(cached_prefix, list) and cached_prefix:
                prefix = list(cached_prefix)
                path = str(self._static_probe_cache.get("path") or prefix[-1])
                version = str(self._static_probe_cache.get("version") or "")
                feature_overrides = dict(self._static_probe_cache.get("feature_overrides") or {})

        if prefix is None:
            prefix = self._resolve_command_prefix()
            if prefix is None:
                return {"available": False, "error": f"{self.executable} not found"}
            path = prefix[-1]
            run_args = [self.executable, "--version"] if len(prefix) == 1 else [*prefix, "--version"]
            version = ""
            try:
                completed = subprocess.run(
                    run_args,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    capture_output=True,
                    timeout=5,
                    check=False,
                    executable=prefix[0],
                    env=build_sanitized_child_env(),
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                version = (completed.stdout or completed.stderr or "").strip()[:240]
            except Exception as exc:  # noqa: BLE001 - diagnostics must not break worker heartbeats
                version = f"version probe failed: {exc}"
            feature_overrides = self._probe_feature_overrides()
            self._static_probe_cache = {
                "prefix": list(prefix),
                "path": path,
                "version": version,
                "feature_overrides": dict(feature_overrides),
            }
            self._static_probe_cache_at = now
            self._static_probe_sig = (tuple(prefix), static_env_sig)

        auth_status = _normalize_auth_status(self.auth_status())
        diagnostics: dict[str, Any] = {
            "available": True,
            "path": path,
            "version": version,
            "auth_status": auth_status,
            "feature_overrides": dict(feature_overrides),
            "models": self._probe_models(),
        }
        if self.display_name:
            diagnostics["display_name"] = self.display_name
        self._diagnostic_cache = dict(diagnostics)
        self._diagnostic_cache_at = now
        self._diagnostic_auth_sig = self._auth_config_signature()
        return diagnostics

    def auth_status(self) -> str:
        home_value = os.getenv("USERPROFILE") or os.getenv("HOME") or str(Path.home())
        home = Path(home_value)
        probed_status = self._probe_auth_status()
        if probed_status:
            return _normalize_auth_status(probed_status)
        if self.backend == "opencode":
            return "ready" if (home / ".local" / "share" / "opencode" / "auth.json").exists() else "auth_required"
        if self.backend == "kimi":
            credential_dir = home / ".kimi" / "credentials"
            try:
                has_credentials = any(path.is_file() and path.stat().st_size >= 0 for path in credential_dir.glob("*.json"))
            except OSError:
                has_credentials = False
            return "ready" if has_credentials else "auth_required"
        if self.backend == "codex":
            return "ready" if (home / ".codex" / "auth.json").exists() else "auth_required"
        if self.backend in NATIVE_ADAPTER_SPECS:
            return _normalize_auth_status(probe_native_adapter_auth(self.backend, home=home))
        return "unknown"

    def _probe_auth_status(self) -> str | None:
        if not self.is_available():
            return None
        if self.backend == "claude":
            return self._probe_claude_auth_status()
        if self.backend == "codex":
            return self._probe_codex_auth_status()
        if self.backend == "opencode":
            return self._probe_opencode_auth_status()
        return None

    def _run_auth_probe(self, args: list[str]) -> subprocess.CompletedProcess[str] | None:
        prefix = self._resolve_command_prefix(args[0]) if args else None
        if args and prefix is None:
            return None
        run_args = args if (not prefix or len(prefix) == 1) else [*prefix, *args[1:]]
        try:
            return subprocess.run(
                run_args,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=5,
                check=False,
                executable=prefix[0] if prefix else None,
                env=build_sanitized_child_env(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            return None

    def _probe_claude_auth_status(self) -> str | None:
        completed = self._run_auth_probe(["claude", "auth", "status"])
        if completed is None:
            return None
        text = f"{completed.stdout}\n{completed.stderr}".lower()
        if '"loggedin": true' in text or '"loggedin":true' in text:
            return "ready"
        if '"loggedin": false' in text or '"loggedin":false' in text or "not logged in" in text:
            return "auth_required"
        return None

    def _probe_codex_auth_status(self) -> str | None:
        completed = self._run_auth_probe(["codex", "login", "status"])
        if completed is None:
            return None
        text = f"{completed.stdout}\n{completed.stderr}".lower()
        if "not logged in" in text or "logged out" in text:
            return "auth_required"
        if "logged in" in text:
            return "ready"
        return None

    def _probe_opencode_auth_status(self) -> str | None:
        completed = self._run_auth_probe(["opencode", "providers", "list"])
        if completed is not None:
            text = f"{completed.stdout}\n{completed.stderr}".lower()
            match = re.search(r"(\d+)\s+credentials?", text)
            if match and int(match.group(1)) > 0:
                return "ready"
            if self._opencode_config_is_ready():
                return "ready"
            if match:
                return "auth_required"
            if "credentials" in text and "0 credentials" in text:
                return "auth_required"
        elif self._opencode_config_is_ready():
            return "ready"
        return None

    def _opencode_config_is_ready(self) -> bool:
        completed = self._run_auth_probe(["opencode", "debug", "config"])
        if completed is None:
            return False
        try:
            config = json.loads(completed.stdout or "{}")
        except json.JSONDecodeError:
            return False
        if not isinstance(config, dict):
            return False
        provider_config = config.get("provider")
        if isinstance(provider_config, dict):
            for value in provider_config.values():
                if not isinstance(value, dict):
                    continue
                options = value.get("options")
                if isinstance(options, dict) and str(options.get("apiKey") or "").strip():
                    return True
                if str(value.get("apiKey") or "").strip():
                    return True
        enabled = {
            str(item).strip().lower()
            for item in (config.get("enabled_providers") or [])
            if str(item).strip()
        }
        disabled = {
            str(item).strip().lower()
            for item in (config.get("disabled_providers") or [])
            if str(item).strip()
        }
        provider_env = {
            "anthropic": "ANTHROPIC_API_KEY",
            "openai": "OPENAI_API_KEY",
            "xai": "XAI_API_KEY",
            "groq": "GROQ_API_KEY",
            "deepseek": "DEEPSEEK_API_KEY",
            "together": "TOGETHER_API_KEY",
            "openrouter": "OPENROUTER_API_KEY",
            "moonshotai": "MOONSHOT_API_KEY",
            "zai": "ZAI_API_KEY",
        }
        for provider_name, env_name in provider_env.items():
            if enabled and provider_name not in enabled:
                continue
            if provider_name in disabled:
                continue
            if str(os.getenv(env_name) or "").strip():
                return True
        return False

    def snapshot(self, available: bool | None = None) -> dict[str, Any]:
        is_available = self.is_available() if available is None else available
        diagnostics = self.get_diagnostic() if is_available else {"available": False}
        auth_status = _normalize_auth_status(diagnostics.get("auth_status"))
        features = dict(self.features)
        if self.display_name and "display_name" not in features:
            features["display_name"] = self.display_name
        feature_overrides = diagnostics.get("feature_overrides")
        if isinstance(feature_overrides, dict):
            features.update(feature_overrides)
        models = diagnostics.get("models")
        if not isinstance(models, list) or not models:
            models = self.default_models
        return {
            "backend": self.backend,
            "status": "ready" if is_available else "unavailable",
            "auth_status": auth_status,
            "models": models,
            "modes": self.modes,
            "features": features,
            "diagnostics": diagnostics,
        }

    def _probe_models(self) -> list[dict[str, str]]:
        if not self.is_available():
            return self.default_models
        if self.backend == "codex":
            return self._probe_codex_models()
        if self.backend == "kimi":
            return self._probe_kimi_models()
        if self.backend == "opencode":
            return self._probe_opencode_models()
        if self.backend == "claude":
            return self._probe_claude_models()
        if self.backend in NATIVE_ADAPTER_SPECS:
            return probe_native_adapter_models(self.backend, self.default_models)
        return self.default_models

    def _probe_feature_overrides(self) -> dict[str, Any]:
        if not self.is_available():
            return {}
        if self.backend == "codex":
            return self._probe_codex_feature_overrides()
        if self.backend == "claude":
            return self._probe_claude_feature_overrides()
        if self.backend == "opencode":
            return self._probe_opencode_feature_overrides()
        if self.backend == "kimi":
            return self._probe_kimi_feature_overrides()
        return {}

    @staticmethod
    def _bool_env_override(name: str) -> bool | None:
        raw = str(os.getenv(name) or "").strip().lower()
        if not raw:
            return None
        if raw in {"1", "true", "yes", "on", "enabled"}:
            return True
        if raw in {"0", "false", "no", "off", "disabled"}:
            return False
        return None

    def _probe_codex_feature_overrides(self) -> dict[str, Any]:
        env_override = self._bool_env_override("AGENTHUB_CODEX_NATIVE_GOAL_COMMAND")
        if env_override is not None:
            return {"native_goal_command": env_override}
        completed = self._run_auth_probe(["codex", "features", "list"])
        if completed is None:
            return {}
        text = f"{completed.stdout}\n{completed.stderr}".lower()
        match = re.search(r"^\s*goals\s+\S+\s+(true|false)\b", text, re.MULTILINE)
        if not match:
            return {}
        return {"native_goal_command": match.group(1) == "true"}

    def _probe_claude_feature_overrides(self) -> dict[str, Any]:
        overrides: dict[str, Any] = {
            "native_goal_command": False,
            "native_plan_command": False,
        }
        bridge_env = str(os.getenv("AGENTHUB_CLAUDE_INTERACTIVE_BRIDGE") or "").strip().lower()
        if bridge_env in {"1", "true", "yes", "on", "enabled", "interactive", "auto"}:
            overrides["interaction_bridge"] = _preferred_claude_interactive_bridge()
            overrides["native_runtime_prompts"] = True
        elif bridge_env in {"tmux", "psmux"}:
            overrides["interaction_bridge"] = bridge_env
            overrides["native_runtime_prompts"] = True
        agents = self._run_auth_probe(["claude", "agents"])
        if agents is not None:
            text = f"{agents.stdout}\n{agents.stderr}"
            overrides["plan_agent"] = bool(re.search(r"^\s*Plan\b", text, re.MULTILINE))
        return overrides

    def _probe_opencode_feature_overrides(self) -> dict[str, Any]:
        overrides: dict[str, Any] = {
            "native_goal_command": False,
            "native_plan_command": False,
        }
        agents = self._run_auth_probe(["opencode", "agent", "list"])
        if agents is not None:
            text = f"{agents.stdout}\n{agents.stderr}".lower()
            overrides["plan_agent"] = re.search(r"^\s*plan\b", text, re.MULTILINE) is not None
            overrides["plan_exit"] = "plan_exit" in text
        return overrides

    def _probe_kimi_feature_overrides(self) -> dict[str, Any]:
        return {
            "native_goal_command": False,
            "native_plan_command": False,
        }

    def _probe_codex_models(self) -> list[dict[str, str]]:
        completed = self._run_auth_probe(["codex", "debug", "models"])
        if completed is not None:
            parsed = _parse_codex_models_payload(completed.stdout)
            if parsed:
                return parsed
        config_path = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex") / "models_cache.json"
        try:
            payload = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = None
        parsed = _parse_codex_models_payload(payload)
        if parsed:
            return parsed
        return self.default_models

    def _probe_claude_models(self) -> list[dict[str, str]]:
        settings_path = Path(os.getenv("CLAUDE_CODE_HOME") or Path.home() / ".claude") / "settings.json"
        try:
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            settings = {}
        models = list(self.default_models)
        env = settings.get("env")
        if isinstance(env, dict):
            for key in ("ANTHROPIC_MODEL", "CLAUDE_MODEL", "ANTHROPIC_SMALL_FAST_MODEL"):
                value = str(env.get(key) or "").strip()
                if value:
                    models.insert(0, _model_entry(value))
        return _dedupe_models(models)

    def _probe_kimi_models(self) -> list[dict[str, str]]:
        if tomllib is None:
            return self.default_models
        config_path = Path(os.getenv("KIMI_HOME") or Path.home() / ".kimi") / "config.toml"
        try:
            config = tomllib.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            return self.default_models
        models: list[dict[str, str]] = []
        default_model = str(config.get("default_model") or "").strip()
        if default_model:
            models.append(_model_entry(default_model))
        declared = config.get("models")
        if isinstance(declared, dict):
            for model_id in declared.keys():
                normalized = str(model_id).strip()
                if normalized:
                    models.append(_model_entry(normalized))
        return _dedupe_models(models or list(self.default_models))

    def _probe_opencode_models(self) -> list[dict[str, str]]:
        completed = self._run_auth_probe(["opencode", "models"])
        if completed is None:
            return self.default_models
        models = [
            _model_entry(line.strip())
            for line in (completed.stdout or "").splitlines()
            if line.strip() and "/" in line
        ]
        return _dedupe_models(models or list(self.default_models))


def _models_from_env(name: str, fallback: list[str]) -> list[dict[str, str]]:
    value = os.getenv(name, "")
    model_ids = [item.strip() for item in value.split(",") if item.strip()] or fallback
    return [{"id": model_id, "label": model_id} for model_id in model_ids]


def _parse_codex_models_payload(payload: Any) -> list[dict[str, str]]:
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return []
    if isinstance(payload, dict):
        payload = payload.get("models")
    if not isinstance(payload, list):
        return []
    models: list[dict[str, str]] = []
    for item in payload:
        if isinstance(item, dict):
            model_id = str(item.get("slug") or item.get("id") or "").strip()
            if not model_id:
                continue
            label = str(item.get("display_name") or item.get("label") or model_id).strip()
            models.append(_model_entry(model_id, label))
        elif isinstance(item, str) and item.strip():
            models.append(_model_entry(item))
    return _dedupe_models(models)


PROVIDERS: dict[str, AgentProvider] = {
    "codex": AgentProvider(
        backend="codex",
        executable="codex",
        display_name="OpenAI Codex",
        default_models=_models_from_env("AGENTHUB_CODEX_MODELS", ["gpt-5.4", "gpt-5.4-mini", "gpt-5.2"]),
        modes=[
            {"id": "plan", "label": "Plan", "kind": "reply_mode"},
            {"id": "direct", "label": "Direct", "kind": "reply_mode"},
            {"id": "read-only", "label": "read-only", "kind": "sandbox_mode"},
            {"id": "workspace-write", "label": "workspace-write", "kind": "sandbox_mode"},
            {"id": "danger-full-access", "label": "danger-full-access", "kind": "sandbox_mode"},
            {"id": "never", "label": "never", "kind": "approval_mode"},
            {"id": "on-request", "label": "on-request", "kind": "approval_mode"},
            {"id": "on-failure", "label": "on-failure", "kind": "approval_mode"},
            {"id": "untrusted", "label": "untrusted", "kind": "approval_mode"},
        ],
        features={
            "yolo": True,
            "app_server_target": True,
            "native_plan_mode": True,
            "native_goal_command": True,
            "native_fast_mode": True,
            "interaction_bridge": "native",
            "request_user_input": True,
            "approvals": True,
            "plan_exit": True,
            "goal": True,
        },
    ),
    "claude": AgentProvider(
        backend="claude",
        executable="claude",
        display_name="Claude Code",
        default_models=_models_from_env("AGENTHUB_CLAUDE_MODELS", ["sonnet", "opus"]),
        modes=[
            {"id": "default", "label": "default", "kind": "permission_mode"},
            {"id": "auto", "label": "auto", "kind": "permission_mode"},
            {"id": "plan", "label": "plan", "kind": "permission_mode"},
            {"id": "dontAsk", "label": "dontAsk", "kind": "permission_mode"},
            {"id": "bypassPermissions", "label": "bypassPermissions", "kind": "permission_mode"},
            {"id": "compatibility", "label": "compatibility", "kind": "interaction_bridge"},
            {"id": "tmux", "label": "tmux", "kind": "interaction_bridge"},
            {"id": "psmux", "label": "psmux", "kind": "interaction_bridge"},
        ],
        features={
            "permission_mode": True,
            "stream_json": True,
            "interaction_bridge": "compatibility",
            "plan_result_choices": True,
            "goal": True,
            "native_runtime_prompts": False,
        },
    ),
    "kimi": AgentProvider(
        backend="kimi",
        executable="kimi",
        display_name="Kimi Code",
        default_models=_models_from_env("AGENTHUB_KIMI_MODELS", ["kimi-k2.5"]),
        modes=[
            {"id": "thinking", "label": "thinking", "kind": "thinking"},
            {"id": "no-thinking", "label": "no-thinking", "kind": "thinking"},
        ],
        features={
            "yolo": True,
            "thinking": True,
            "agent": True,
            "wire": True,
            "acp": True,
            "interaction_bridge": "compatibility",
            "plan_result_choices": True,
            "native_runtime_prompts": False,
            "structured_protocols": ["acp", "wire"],
        },
    ),
    "opencode": AgentProvider(
        backend="opencode",
        executable="opencode",
        display_name="OpenCode",
        default_models=_models_from_env(
            "AGENTHUB_OPENCODE_MODELS",
            ["openai/gpt-5", "anthropic/claude-sonnet-4", "moonshotai/kimi-k2"],
        ),
        modes=[
            {"id": "plan", "label": "Plan", "kind": "reply_mode"},
            {"id": "direct", "label": "Direct", "kind": "reply_mode"},
            {"id": "plan", "label": "plan", "kind": "agent"},
            {"id": "build", "label": "build", "kind": "agent"},
        ],
        features={
            "agent": True,
            "attach": True,
            "share": True,
            "stream_json": True,
            "yolo": True,
            "interaction_bridge": "compatibility",
            "plan_result_choices": True,
            "plan_exit": True,
            "goal": True,
            "native_runtime_prompts": False,
            "attachments": True,
        },
    ),
}

for _spec_id, _spec in NATIVE_ADAPTER_SPECS.items():
    PROVIDERS[_spec_id] = AgentProvider(
        backend=_spec.backend,
        executable=_spec.executable,
        display_name=_spec.display_name,
        default_models=list(_spec.default_models),
        modes=list(_spec.modes),
        features=dict(_spec.features),
    )


def _gateway_snapshot(profile: GatewayProfile, base_available: bool) -> dict[str, Any]:
    base_provider = PROVIDERS.get(profile.base_backend)
    modes = list(base_provider.modes) if base_provider is not None else []
    base_features = dict(base_provider.features) if base_provider is not None else {}
    base_features.update(
        {
            "display_name": profile.display_name,
            "gateway": True,
            "base_backend": profile.base_backend,
            "source": profile.source,
        }
    )
    diagnostics = profile.public_diagnostics(base_available=base_available)
    return {
        "backend": profile.backend,
        "status": "ready" if base_available else "unavailable",
        "auth_status": _normalize_auth_status(diagnostics.get("auth_status")),
        "models": list(profile.models),
        "modes": modes,
        "features": base_features,
        "diagnostics": diagnostics,
    }


def _plugin_snapshot(plugin: OpenAdapterPlugin, available: bool | None = None) -> dict[str, Any]:
    is_available = plugin.is_available() if available is None else available
    diagnostics = plugin.public_diagnostics() if is_available else {"available": False, "plugin": True, "protocol": plugin.protocol}
    return {
        "backend": plugin.adapter_id,
        "status": "ready" if is_available else "unavailable",
        "auth_status": _normalize_auth_status(diagnostics.get("auth_status")),
        "models": list(plugin.models),
        "modes": list(plugin.modes),
        "features": {
            "display_name": plugin.display_name,
            "plugin": True,
            "protocol": plugin.protocol,
            "interaction_bridge": "compatibility",
        },
        "diagnostics": diagnostics,
    }


def discover_registered_backend_capabilities(*, windows: bool | None = None) -> dict[str, bool]:
    """Probe availability across all built-in CLI adapters, gateway profiles, and open plugins."""
    capabilities: dict[str, bool] = {}
    for backend, provider in PROVIDERS.items():
        capabilities[backend] = provider.is_available(windows=windows)

    gateways = discover_gateway_profiles()
    for backend_id, profile in gateways.items():
        if backend_id in capabilities:
            continue
        capabilities[backend_id] = bool(capabilities.get(profile.base_backend))

    plugins = discover_open_adapter_plugins()
    for plugin_id, plugin in plugins.items():
        if plugin_id in capabilities:
            continue
        capabilities[plugin_id] = plugin.is_available()

    return capabilities


def invalidate_provider_diagnostics_cache(
    backend: str | None = None,
    *,
    include_static: bool = True,
) -> None:
    """Explicitly invalidate cached CLI diagnostics (e.g. after `provider_login`/`provider_logout`)."""
    from agenthub_worker.adapters import registry as _registry_mod

    if backend is None:
        for provider in PROVIDERS.values():
            provider.invalidate_diagnostic_cache(include_static=include_static)
        _registry_mod._AGY_MODELS_CACHE.clear()
        return

    normalized = str(backend).strip().lower()
    targets = {normalized}
    if ":" in normalized:
        targets.add(normalized.split(":", 1)[0])
    gateway = discover_gateway_profiles().get(normalized)
    if gateway is not None:
        targets.add(gateway.base_backend)
    for target in targets:
        prov = PROVIDERS.get(target)
        if prov is not None:
            prov.invalidate_diagnostic_cache(include_static=include_static)
        if target == "agy":
            _registry_mod._AGY_MODELS_CACHE.clear()


def provider_snapshots_from_capabilities(capabilities: dict[str, bool]) -> list[dict[str, Any]]:
    snapshots: list[dict[str, Any]] = []
    emitted: set[str] = set()

    # Always emit the 4 core providers + any installed/explicitly-reported native CLI adapter
    for backend, provider in PROVIDERS.items():
        is_avail = bool(capabilities.get(backend))
        if backend in CORE_PROVIDER_KEYS or is_avail or backend in capabilities:
            snapshots.append(provider.snapshot(is_avail))
            emitted.add(backend)

    gateways = discover_gateway_profiles()
    for backend_id, profile in gateways.items():
        if backend_id in emitted:
            continue
        if backend_id in capabilities:
            base_avail = bool(capabilities.get(backend_id))
        else:
            base_provider = PROVIDERS.get(profile.base_backend)
            base_avail = bool(
                capabilities.get(profile.base_backend)
                if profile.base_backend in capabilities
                else (base_provider.is_available() if base_provider else False)
            )
        if base_avail or backend_id in capabilities:
            snapshots.append(_gateway_snapshot(profile, base_avail))
            emitted.add(backend_id)

    plugins = discover_open_adapter_plugins()
    for plugin_id, plugin in plugins.items():
        if plugin_id in emitted:
            continue
        is_avail = bool(capabilities[plugin_id]) if plugin_id in capabilities else plugin.is_available()
        if is_avail or plugin_id in capabilities:
            snapshots.append(_plugin_snapshot(plugin, is_avail))
            emitted.add(plugin_id)

    return snapshots
