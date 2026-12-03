"""Open Adapter Plugin System (`~/.agenthub/adapters/*.json`, `$AGENTHUB_ADAPTERS_DIR`, entry points)
and live `AOAP v1` (`aoap-jsonl`) + `ACP` (`acp` stdio JSON-RPC 2.0) execution drivers.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib import metadata as importlib_metadata
import ipaddress
import json
import os
from pathlib import Path
import queue
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit
import uuid

import httpx

from agenthub_worker.adapters.registry import (
    IncrementalCliStreamParser,
    ThrottledProgressReporter,
    _format_stream_tool_call,
    _validate_model,
    _validate_session_id,
    _validate_workspace_root_arg,
    parse_cli_json_output,
)
from agenthub_worker.cli_resolver import (
    build_sanitized_child_env,
    resolve_backend_executable,
    resolve_node_executable,
    resolve_windows_shim_command,
)
from agenthub_worker.strict_process import WorkExecutionCancelled

SUPPORTED_PLUGIN_PROTOCOLS = frozenset(
    {"aoap-jsonl", "acp", "stream-json", "plain-text", "openai-chat"}
)
_ADAPTER_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,63}$")
MAX_PLUGIN_STREAM_CHARS = 2_000_000


class _PluginPrivateEnv:
    """Keeps plugin `env` secrets out of repr/diagnostics/snapshots."""

    __slots__ = ("_values",)

    def __init__(self, values: Mapping[str, Any] | None) -> None:
        cleaned: dict[str, str] = {}
        if isinstance(values, Mapping):
            for key, value in values.items():
                k = str(key or "").strip()
                if not k or "\x00" in str(value):
                    continue
                cleaned[k] = str(value)
        self._values = cleaned

    def to_subprocess_env(self) -> dict[str, str]:
        return dict(self._values)

    def keys(self) -> list[str]:
        return sorted(self._values.keys())

    def __repr__(self) -> str:
        return f"_PluginPrivateEnv(keys={self.keys()!r}, values='[REDACTED]')"

    __str__ = __repr__


@dataclass
class OpenAdapterPlugin:
    adapter_id: str
    display_name: str
    protocol: str
    command: list[str] = field(default_factory=list)
    start_args: list[str] = field(default_factory=list)
    resume_args: list[str] = field(default_factory=list)
    models: list[dict[str, str]] = field(default_factory=list)
    modes: list[dict[str, str]] = field(default_factory=list)
    base_url: str = ""
    api_key_env: str = ""
    manifest_path: Path | None = None
    _private_env: _PluginPrivateEnv = field(repr=False, default_factory=lambda: _PluginPrivateEnv(None))

    def subprocess_env(self) -> dict[str, str]:
        return self._private_env.to_subprocess_env()

    def resolve_command_prefix(self) -> list[str] | None:
        if self.protocol == "openai-chat" and not self.command:
            return ["openai-chat"] if self.base_url else None
        if not self.command:
            return None
        first = str(self.command[0]).strip()
        if not first:
            return None
        rest = [str(part) for part in self.command[1:]]

        # Relative to manifest directory or absolute executable path
        candidate_path = Path(first)
        if not candidate_path.is_absolute() and self.manifest_path is not None and ("/" in first or "\\" in first):
            candidate_path = (self.manifest_path.parent / candidate_path).resolve()
        if candidate_path.is_file():
            resolved_first = resolve_windows_shim_command(str(candidate_path))
            return [*resolved_first, *rest]

        lower_first = first.lower()
        if lower_first in {"python", "python3", "python.exe"}:
            return [sys.executable, *rest]
        if lower_first in {"node", "node.exe"}:
            node = resolve_node_executable(22) or resolve_node_executable(18)
            if node:
                return [node, *rest]

        resolved = resolve_backend_executable(first)
        if resolved is None:
            return None
        return [*resolved, *rest]

    def is_available(self) -> bool:
        try:
            return self.resolve_command_prefix() is not None
        except RuntimeError:
            return False

    def public_diagnostics(self) -> dict[str, Any]:
        available = self.is_available()
        return {
            "available": available,
            "plugin": True,
            "display_name": self.display_name,
            "protocol": self.protocol,
            "auth_status": "ready" if available else "unknown",
            "models": list(self.models),
            "feature_overrides": {},
        }


def _normalize_plugin_models(raw_models: Any) -> list[dict[str, str]]:
    models: list[dict[str, str]] = []
    seen: set[str] = set()
    if isinstance(raw_models, list):
        for item in raw_models:
            if isinstance(item, str) and item.strip():
                mid = item.strip()
                if mid not in seen:
                    seen.add(mid)
                    models.append({"id": mid, "label": mid})
            elif isinstance(item, dict):
                mid = str(item.get("id") or "").strip()
                if mid and mid not in seen:
                    seen.add(mid)
                    models.append({"id": mid, "label": str(item.get("label") or mid).strip()})
    if not models:
        models.append({"id": "default", "label": "Default"})
    return models


def parse_adapter_manifest(data: Any, *, manifest_path: Path | None = None) -> OpenAdapterPlugin | None:
    if not isinstance(data, dict):
        return None
    adapter_id = str(data.get("id") or "").strip()
    if not adapter_id or not _ADAPTER_ID_RE.fullmatch(adapter_id):
        return None
    protocol = str(data.get("protocol") or "aoap-jsonl").strip().lower()
    if protocol not in SUPPORTED_PLUGIN_PROTOCOLS:
        return None
    display_name = str(data.get("display_name") or adapter_id).strip() or adapter_id
    raw_command = data.get("command")
    if isinstance(raw_command, str) and raw_command.strip():
        command = [raw_command.strip()]
    elif isinstance(raw_command, list):
        command = [str(part) for part in raw_command if str(part).strip()]
    else:
        command = []
    if protocol != "openai-chat" and not command:
        return None

    start_args = [str(x) for x in (data.get("start_args") or [])] if isinstance(data.get("start_args"), list) else []
    resume_args = [str(x) for x in (data.get("resume_args") or [])] if isinstance(data.get("resume_args"), list) else []
    raw_modes = data.get("modes")
    modes = [m for m in raw_modes if isinstance(m, dict) and m.get("id")] if isinstance(raw_modes, list) else []

    return OpenAdapterPlugin(
        adapter_id=adapter_id,
        display_name=display_name,
        protocol=protocol,
        command=command,
        start_args=start_args,
        resume_args=resume_args,
        models=_normalize_plugin_models(data.get("models")),
        modes=modes,
        base_url=str(data.get("base_url") or "").strip(),
        api_key_env=str(data.get("api_key_env") or "").strip(),
        manifest_path=manifest_path,
        _private_env=_PluginPrivateEnv(data.get("env") if isinstance(data.get("env"), Mapping) else None),
    )


def _adapter_manifest_dirs(
    *,
    home: Path | str | None = None,
    base_env: Mapping[str, str] | None = None,
) -> list[Path]:
    env = os.environ if base_env is None else base_env
    eff_home = Path(home) if home is not None else Path(
        str(env.get("USERPROFILE") or env.get("HOME") or Path.home())
    )
    dirs: list[Path] = []
    configured = str(env.get("AGENTHUB_ADAPTERS_DIR") or "").strip()
    if configured:
        for part in configured.split(os.pathsep):
            if part.strip():
                dirs.append(Path(part.strip()).expanduser())
    dirs.append(eff_home / ".agenthub" / "adapters")

    unique: list[Path] = []
    seen: set[str] = set()
    for directory in dirs:
        key = str(directory).replace("\\", "/").rstrip("/").lower()
        if key and key not in seen:
            seen.add(key)
            unique.append(directory)
    return unique


def discover_open_adapter_plugins(
    *,
    home: Path | str | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, OpenAdapterPlugin]:
    """Load declarative JSON adapter manifests and `agenthub.worker_adapters` entry points."""
    plugins: dict[str, OpenAdapterPlugin] = {}

    for directory in _adapter_manifest_dirs(home=home, base_env=base_env):
        if not directory.is_dir():
            continue
        try:
            manifest_files = sorted(directory.glob("*.json"))
        except OSError:
            continue
        for manifest_file in manifest_files:
            try:
                raw = json.loads(manifest_file.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError):
                continue
            plugin = parse_adapter_manifest(raw, manifest_path=manifest_file)
            if plugin is not None and plugin.adapter_id not in plugins:
                plugins[plugin.adapter_id] = plugin

    try:
        eps = importlib_metadata.entry_points(group="agenthub.worker_adapters")
    except Exception:
        eps = ()
    for ep in eps:
        try:
            loaded = ep.load()
            items = loaded() if callable(loaded) else loaded
            manifests = items if isinstance(items, list) else [items]
            for item in manifests:
                plugin = item if isinstance(item, OpenAdapterPlugin) else parse_adapter_manifest(item)
                if plugin is not None and plugin.adapter_id not in plugins:
                    plugins[plugin.adapter_id] = plugin
        except Exception:
            continue

    return plugins


def aoap_sessions_dir(*, home: Path | str | None = None) -> Path:
    configured = os.getenv("AGENTHUB_DISCOVERY_RUNTIME_DIR", "").strip()
    if configured:
        return Path(configured) / "aoap_sessions"
    eff_home = Path(home) if home is not None else Path(
        str(os.getenv("USERPROFILE") or os.getenv("HOME") or Path.home())
    )
    return eff_home / ".agenthub" / "aoap_sessions"


def record_plugin_session_turn(
    *,
    adapter_id: str,
    session_id: str,
    workspace_root: str,
    prompt: str,
    reply_text: str,
    protocol: str,
) -> Path:
    """Persist AOAP/ACP turn to local session store so session discovery & timelines stay synced."""
    safe_adapter = re.sub(r"[^A-Za-z0-9._-]+", "_", adapter_id)
    safe_session = re.sub(r"[^A-Za-z0-9._-]+", "_", session_id)
    session_file = aoap_sessions_dir() / safe_adapter / f"{safe_session}.jsonl"
    session_file.parent.mkdir(parents=True, exist_ok=True)
    now_iso = datetime.now(timezone.utc).isoformat()

    lines: list[str] = []
    if not session_file.exists():
        lines.append(
            json.dumps(
                {
                    "type": "session",
                    "session_id": session_id,
                    "backend": adapter_id,
                    "protocol": protocol,
                    "workspace_root": workspace_root,
                    "timestamp": now_iso,
                },
                ensure_ascii=False,
            )
        )
    lines.append(
        json.dumps(
            {"type": "message", "role": "user", "text": prompt, "timestamp": now_iso},
            ensure_ascii=False,
        )
    )
    if reply_text.strip():
        lines.append(
            json.dumps(
                {"type": "message", "role": "assistant", "text": reply_text.strip(), "timestamp": now_iso},
                ensure_ascii=False,
            )
        )
    with session_file.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    return session_file


def _redact_url_in_text(text: str) -> str:
    def _clean(match: re.Match[str]) -> str:
        raw = match.group(0)
        try:
            parts = urlsplit(raw)
            host = parts.hostname or "endpoint"
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            netloc = f"{host}:{parts.port}" if parts.port else host
            return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
        except ValueError:
            return "[REDACTED_URL]"

    return re.sub(r"https?://[^\s'\"<>]+", _clean, text, flags=re.IGNORECASE)


def _validate_plugin_http_endpoint(raw_url: str) -> str:
    cleaned = raw_url.strip()
    if not cleaned or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise ValueError("Invalid openai-chat base_url")
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in {"https", "http"} or parsed.username or parsed.password or not parsed.hostname:
        raise ValueError("Invalid openai-chat base_url")
    host = parsed.hostname.strip().lower().rstrip(".")
    port = parsed.port or (443 if scheme == "https" else 80)
    if host in {"metadata", "metadata.google.internal", "instance-data"} or host.endswith(
        (".internal", ".nip.io", ".sslip.io", ".xip.io")
    ):
        raise ValueError("Blocked metadata or rebinding host in openai-chat base_url")
    if host in {"localhost", "127.0.0.1"}:
        return cleaned
    if scheme != "https":
        raise ValueError("Remote openai-chat base_url must use https://")
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            raise ValueError("Blocked IP in openai-chat base_url")
        return cleaned
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise RuntimeError(f"Unable to resolve openai-chat endpoint host: {host}") from exc
    for _fam, _stype, _proto, _canon, sockaddr in infos:
        resolved_ip = ipaddress.ip_address(str(sockaddr[0]).split("%", 1)[0])
        if isinstance(resolved_ip, ipaddress.IPv6Address) and resolved_ip.ipv4_mapped is not None:
            resolved_ip = resolved_ip.ipv4_mapped
        if (
            resolved_ip.is_private
            or resolved_ip.is_loopback
            or resolved_ip.is_link_local
            or resolved_ip.is_multicast
            or resolved_ip.is_reserved
            or resolved_ip.is_unspecified
        ):
            raise ValueError("openai-chat endpoint resolved to a blocked private or metadata IP")
    return cleaned


def _render_template_args(
    templates: list[str],
    *,
    prompt: str,
    session_id: str,
    workspace_root: str,
    model: str,
    append_trailing_prompt: bool = True,
    existing_prefix: list[str] | tuple[str, ...] = (),
) -> list[str]:
    safe_workspace = _validate_workspace_root_arg(workspace_root)
    safe_model = _validate_model(model)
    safe_session_id = _validate_session_id(session_id) if str(session_id or "").strip() else ""
    rendered: list[str] = []
    mapping = {
        "{prompt}": prompt,
        "{session_id}": safe_session_id,
        "{workspace_root}": safe_workspace,
        "{model}": safe_model,
    }
    used_prompt = False
    for token in templates:
        out = token
        if "{prompt}" in out:
            used_prompt = True
        for placeholder, val in mapping.items():
            out = out.replace(placeholder, val)
        if out:
            if (
                token == "{prompt}"
                and out.startswith("-")
                and "--" not in existing_prefix
                and "--" not in rendered
            ):
                rendered.append("--")
            rendered.append(out)
    if append_trailing_prompt and not used_prompt and templates:
        if prompt.startswith("-") and "--" not in existing_prefix and "--" not in rendered:
            rendered.append("--")
        rendered.append(prompt)
    return rendered


def build_plugin_preview_command(
    plugin: OpenAdapterPlugin,
    *,
    action: str,
    session_id: str,
    workspace_root: str,
    prompt: str,
    model: str,
) -> list[str]:
    prefix = plugin.resolve_command_prefix() or list(plugin.command or [plugin.adapter_id])
    extra_templates = plugin.start_args if action == "start" else plugin.resume_args
    if plugin.protocol in {"aoap-jsonl", "acp"}:
        rendered_extra = _render_template_args(
            extra_templates,
            prompt=prompt,
            session_id=session_id,
            workspace_root=workspace_root,
            model=model,
            append_trailing_prompt=False,
            existing_prefix=prefix,
        )
        return [*prefix, *rendered_extra]
    if extra_templates:
        return [
            *prefix,
            *_render_template_args(
                extra_templates,
                prompt=prompt,
                session_id=session_id,
                workspace_root=workspace_root,
                model=model,
                append_trailing_prompt=True,
                existing_prefix=prefix,
            ),
        ]
    if prompt.startswith("-") and "--" not in prefix:
        return [*prefix, "--", prompt]
    return [*prefix, prompt]


def _terminate_plugin_process(process: subprocess.Popen[Any]) -> None:
    if os.name == "nt":
        if process.poll() is not None:
            return
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                check=False,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired):
            process.kill()
        return

    killpg = getattr(os, "killpg", None)
    sigterm = getattr(signal, "SIGTERM", 15)
    sigkill = getattr(signal, "SIGKILL", 9)
    terminate_fn = getattr(process, "terminate", None)
    wait_fn = getattr(process, "wait", None)
    if process.poll() is None:
        if callable(killpg):
            try:
                killpg(process.pid, sigterm)
            except (ProcessLookupError, PermissionError, OSError):
                if callable(terminate_fn):
                    try:
                        terminate_fn()
                    except OSError:
                        pass
        elif callable(terminate_fn):
            try:
                terminate_fn()
            except OSError:
                pass
        if callable(wait_fn):
            try:
                wait_fn(timeout=0.5)
            except (OSError, subprocess.TimeoutExpired):
                pass
    if callable(killpg):
        try:
            killpg(process.pid, sigkill)
        except (ProcessLookupError, PermissionError, OSError):
            if process.poll() is None:
                try:
                    process.kill()
                except OSError:
                    pass
    elif process.poll() is None:
        try:
            process.kill()
        except OSError:
            pass


def _run_streaming_plugin_popen(
    run_args: list[str],
    *,
    cwd: str | None,
    env: dict[str, str],
    timeout_seconds: int,
    adapter_label: str,
    stdin_text: str | None = None,
    on_line: Any = None,
    cancellation_event: threading.Event | None = None,
) -> tuple[int, str, str]:
    if cancellation_event is not None and cancellation_event.is_set():
        raise WorkExecutionCancelled(f"{adapter_label} execution was cancelled before starting")
    process = subprocess.Popen(
        run_args,
        cwd=cwd if cwd and os.path.isdir(cwd) else None,
        env=env,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        start_new_session=(os.name != "nt"),
    )
    if getattr(process, "stdout", None) is None or getattr(process, "stderr", None) is None:
        stdout_text, stderr_text = process.communicate(input=stdin_text, timeout=timeout_seconds)
        if on_line is not None and stdout_text:
            for raw_line in stdout_text.splitlines(keepends=True):
                on_line(raw_line)
        return int(process.returncode or 0), (stdout_text or "")[:MAX_PLUGIN_STREAM_CHARS], stderr_text or ""

    line_queue: queue.Queue[str | None] = queue.Queue()
    stdout_chunks: list[str] = []
    stdout_char_count = 0
    stderr_chunks: list[str] = []

    def _read_stdout() -> None:
        assert process.stdout is not None
        try:
            for raw in process.stdout:
                line_queue.put(raw)
        except OSError:
            pass
        finally:
            line_queue.put(None)

    def _read_stderr() -> None:
        assert process.stderr is not None
        try:
            for raw in process.stderr:
                if len(stderr_chunks) < 400:
                    stderr_chunks.append(raw)
        except OSError:
            pass

    stdout_thread = threading.Thread(target=_read_stdout, daemon=True)
    stderr_thread = threading.Thread(target=_read_stderr, daemon=True)
    stdout_thread.start()
    stderr_thread.start()

    stdin_thread: threading.Thread | None = None
    if stdin_text is not None and process.stdin is not None:
        stdin_pipe = process.stdin

        def _write_stdin() -> None:
            try:
                stdin_pipe.write(stdin_text)
                stdin_pipe.flush()
            except (BrokenPipeError, OSError, ValueError):
                pass
            finally:
                try:
                    stdin_pipe.close()
                except (BrokenPipeError, OSError, ValueError):
                    pass

        stdin_thread = threading.Thread(target=_write_stdin, daemon=True)
        stdin_thread.start()

    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    eof = False
    try:
        while not eof:
            if cancellation_event is not None and cancellation_event.is_set():
                _terminate_plugin_process(process)
                raise WorkExecutionCancelled(f"{adapter_label} execution was cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_plugin_process(process)
                detail = "".join(stderr_chunks).strip() or "".join(stdout_chunks).strip()
                suffix = f": {detail[:1000]}" if detail else ""
                raise RuntimeError(f"{adapter_label} timed out after {timeout_seconds} seconds{suffix}")
            try:
                item = line_queue.get(timeout=min(0.1, remaining))
            except queue.Empty:
                if process.poll() is not None and line_queue.empty():
                    break
                continue
            if item is None:
                eof = True
                break
            if stdout_char_count < MAX_PLUGIN_STREAM_CHARS:
                clipped = item[: MAX_PLUGIN_STREAM_CHARS - stdout_char_count]
                stdout_chunks.append(clipped)
                stdout_char_count += len(clipped)
            if callable(on_line):
                on_line(item)
        while not line_queue.empty():
            item = line_queue.get_nowait()
            if item is not None:
                if stdout_char_count < MAX_PLUGIN_STREAM_CHARS:
                    clipped = item[: MAX_PLUGIN_STREAM_CHARS - stdout_char_count]
                    stdout_chunks.append(clipped)
                    stdout_char_count += len(clipped)
                if callable(on_line):
                    on_line(item)
        try:
            process.wait(timeout=max(1.0, min(5.0, deadline - time.monotonic())))
        except subprocess.TimeoutExpired as exc:
            _terminate_plugin_process(process)
            raise RuntimeError(f"{adapter_label} timed out after {timeout_seconds} seconds") from exc
    finally:
        if process.poll() is None:
            _terminate_plugin_process(process)
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        if getattr(process, "stdin", None) is not None:
            try:
                process.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass
        if stdin_thread is not None:
            stdin_thread.join(timeout=1)
        stdout_thread.join(timeout=2)
        stderr_thread.join(timeout=2)

    if cancellation_event is not None and cancellation_event.is_set():
        raise WorkExecutionCancelled(f"{adapter_label} execution was cancelled")
    return int(process.returncode or 0), "".join(stdout_chunks), "".join(stderr_chunks)


def _run_aoap_jsonl(
    plugin: OpenAdapterPlugin,
    *,
    action: str,
    session_id: str,
    workspace_root: str,
    prompt: str,
    model: str,
    controls: dict[str, Any],
    extra_env: Mapping[str, str] | None,
    timeout_seconds: int,
    progress_callback: Any = None,
    cancellation_event: threading.Event | None = None,
) -> tuple[str, str]:
    prefix = plugin.resolve_command_prefix()
    if prefix is None:
        raise RuntimeError(f"Adapter executable not found for {plugin.adapter_id}")
    extra_args = _render_template_args(
        plugin.start_args if action == "start" else plugin.resume_args,
        prompt=prompt,
        session_id=session_id,
        workspace_root=workspace_root,
        model=model,
        append_trailing_prompt=False,
        existing_prefix=prefix,
    )
    run_args = [*prefix, *extra_args]
    merged_env = {**plugin.subprocess_env(), **(dict(extra_env) if extra_env else {})}
    child_env = build_sanitized_child_env(merged_env)

    request_line = (
        json.dumps(
            {
                "protocol": "aoap.v1",
                "action": action,
                "session_id": session_id,
                "workspace_root": workspace_root,
                "prompt": prompt,
                "controls": controls,
            },
            ensure_ascii=False,
        )
        + "\n"
    )

    stream_parser = IncrementalCliStreamParser()
    reporter = ThrottledProgressReporter(progress_callback)

    def _on_line(raw_line: str) -> None:
        for ev in stream_parser.feed_line(raw_line):
            reporter.emit(ev)

    returncode, _stdout_text, stderr_text = _run_streaming_plugin_popen(
        run_args,
        cwd=workspace_root,
        env=child_env,
        timeout_seconds=timeout_seconds,
        adapter_label=f"AOAP adapter {plugin.adapter_id}",
        stdin_text=request_line,
        on_line=_on_line,
        cancellation_event=cancellation_event,
    )
    reporter.flush()

    effective_session_id = stream_parser.session_id or session_id
    error_message = stream_parser.error_message
    reply_text = stream_parser.final_text()

    if returncode != 0:
        detail = error_message or stderr_text.strip() or reply_text or "exited without output"
        raise RuntimeError(f"AOAP adapter {plugin.adapter_id} exited {returncode}: {detail[:1000]}")
    if error_message and not reply_text:
        raise RuntimeError(f"AOAP adapter {plugin.adapter_id} error: {error_message[:1000]}")

    record_plugin_session_turn(
        adapter_id=plugin.adapter_id,
        session_id=effective_session_id,
        workspace_root=workspace_root,
        prompt=prompt,
        reply_text=reply_text,
        protocol="aoap-jsonl",
    )
    return effective_session_id, reply_text


def _extract_acp_chunk_text(update: dict[str, Any]) -> str:
    content = update.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if isinstance(content.get("text"), str):
            return content["text"]
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    if isinstance(update.get("text"), str):
        return update["text"]
    if isinstance(update.get("delta"), str):
        return update["delta"]
    return ""


def _run_acp_stdio(
    plugin: OpenAdapterPlugin,
    *,
    action: str,
    session_id: str,
    workspace_root: str,
    prompt: str,
    model: str,
    controls: dict[str, Any],
    extra_env: Mapping[str, str] | None,
    timeout_seconds: int,
    progress_callback: Any = None,
    cancellation_event: threading.Event | None = None,
) -> tuple[str, str]:
    if cancellation_event is not None and cancellation_event.is_set():
        raise WorkExecutionCancelled(f"ACP adapter {plugin.adapter_id} execution was cancelled before starting")
    prefix = plugin.resolve_command_prefix()
    if prefix is None:
        raise RuntimeError(f"ACP adapter executable not found for {plugin.adapter_id}")
    extra_args = _render_template_args(
        plugin.start_args if action == "start" else plugin.resume_args,
        prompt=prompt,
        session_id=session_id,
        workspace_root=workspace_root,
        model=model,
        append_trailing_prompt=False,
        existing_prefix=prefix,
    )
    run_args = [*prefix, *extra_args]
    merged_env = {**plugin.subprocess_env(), **(dict(extra_env) if extra_env else {})}
    child_env = build_sanitized_child_env(merged_env)

    process = subprocess.Popen(
        run_args,
        cwd=workspace_root if workspace_root and os.path.isdir(workspace_root) else None,
        env=child_env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        start_new_session=(os.name != "nt"),
    )

    line_queue: queue.Queue[str | None] = queue.Queue()
    stderr_chunks: list[str] = []

    def _read_stdout() -> None:
        assert process.stdout is not None
        try:
            for raw in process.stdout:
                line_queue.put(raw)
        finally:
            line_queue.put(None)

    def _read_stderr() -> None:
        assert process.stderr is not None
        for raw in process.stderr:
            if len(stderr_chunks) < 200:
                stderr_chunks.append(raw)

    threading.Thread(target=_read_stdout, daemon=True).start()
    threading.Thread(target=_read_stderr, daemon=True).start()

    deadline = time.monotonic() + max(5.0, float(timeout_seconds))
    chunks: list[str] = []
    chunks_char_count = 0
    seen_acp_tools: set[str] = set()
    reporter = ThrottledProgressReporter(progress_callback)

    def _send_rpc(payload: dict[str, Any]) -> None:
        assert process.stdin is not None
        process.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        process.stdin.flush()

    def _await_response(expected_id: int) -> dict[str, Any]:
        nonlocal chunks_char_count
        while True:
            if cancellation_event is not None and cancellation_event.is_set():
                _terminate_plugin_process(process)
                raise WorkExecutionCancelled(f"ACP adapter {plugin.adapter_id} execution was cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_plugin_process(process)
                raise RuntimeError(f"ACP adapter {plugin.adapter_id} timed out waiting for RPC id={expected_id}")
            try:
                raw_line = line_queue.get(timeout=min(remaining, 0.1))
            except queue.Empty:
                if process.poll() is not None and line_queue.empty():
                    err = "".join(stderr_chunks).strip()
                    raise RuntimeError(
                        f"ACP adapter {plugin.adapter_id} exited prematurely ({process.returncode}): {err[:1000]}"
                    )
                continue
            if raw_line is None:
                err = "".join(stderr_chunks).strip()
                raise RuntimeError(f"ACP adapter {plugin.adapter_id} closed stdout before RPC id={expected_id}: {err[:1000]}")
            stripped = raw_line.strip()
            if not stripped or not stripped.startswith("{"):
                continue
            try:
                msg = json.loads(stripped)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue

            method = str(msg.get("method") or "")
            if method == "session/update":
                params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                update = params.get("update") if isinstance(params.get("update"), dict) else params
                kind = str(update.get("sessionUpdate") or update.get("type") or "")
                if kind in {"agent_message_chunk", "assistant_delta", "message_chunk"}:
                    piece = _extract_acp_chunk_text(update)
                    if piece and chunks_char_count < MAX_PLUGIN_STREAM_CHARS:
                        clipped = piece[: MAX_PLUGIN_STREAM_CHARS - chunks_char_count]
                        chunks.append(clipped)
                        chunks_char_count += len(clipped)
                        reporter.emit(
                            {
                                "kind": "assistant_delta",
                                "item_type": "assistant_message",
                                "role": "assistant",
                                "delta": clipped,
                                "text": "".join(chunks),
                                "is_tool_boundary": False,
                                "session_id": str(params.get("sessionId") or session_id or ""),
                            }
                        )
                elif kind in {"tool_call", "tool_call_update"}:
                    tc_id = str(update.get("toolCallId") or update.get("id") or "").strip()
                    if not tc_id or tc_id not in seen_acp_tools:
                        if tc_id:
                            seen_acp_tools.add(tc_id)
                        tc_name = str(update.get("title") or update.get("name") or update.get("toolName") or "tool").strip()
                        reporter.emit(
                            {
                                "kind": "tool_call",
                                "item_type": "tool_call",
                                "role": "system",
                                "tool_name": tc_name,
                                "tool_call_id": tc_id or None,
                                "text": _format_stream_tool_call(tc_name, update.get("rawInput") or update.get("input")),
                                "is_tool_boundary": True,
                                "session_id": str(params.get("sessionId") or session_id or ""),
                            }
                        )
                continue

            if "method" in msg and "id" in msg:
                # Incoming JSON-RPC request from agent (e.g. session/request_permission)
                req_id = msg["id"]
                if method == "session/request_permission" and controls.get("yolo") is True:
                    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                    options = params.get("options") if isinstance(params.get("options"), list) else []
                    option_id = "allow"
                    for opt in options:
                        if isinstance(opt, dict) and "allow" in str(opt.get("kind") or opt.get("optionId") or "").lower():
                            option_id = str(opt.get("optionId") or opt.get("id") or "allow")
                            break
                    _send_rpc(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"outcome": {"outcome": "selected", "optionId": option_id}},
                        }
                    )
                else:
                    _send_rpc(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"outcome": {"outcome": "cancelled"}},
                        }
                    )
                continue

            if msg.get("id") == expected_id:
                if "error" in msg and msg["error"] is not None:
                    err_obj = msg["error"]
                    code = err_obj.get("code") if isinstance(err_obj, dict) else None
                    err_msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
                    raise RuntimeError(f"ACP RPC error ({code}): {err_msg}")
                result = msg.get("result")
                return result if isinstance(result, dict) else {"value": result}

    try:
        # 1. initialize
        _send_rpc(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": 1,
                    "clientCapabilities": {"fs": {"readTextFile": True, "writeTextFile": True}},
                    "clientInfo": {"name": "agenthub-worker", "version": "1.4.1"},
                },
            }
        )
        _await_response(1)

        # 2. session/new or session/load
        active_session_id = session_id
        if action == "resume" and session_id:
            try:
                _send_rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "session/load",
                        "params": {
                            "sessionId": session_id,
                            "cwd": os.path.abspath(workspace_root),
                            "mcpServers": [],
                        },
                    }
                )
                load_res = _await_response(2)
                active_session_id = str(load_res.get("sessionId") or session_id).strip() or session_id
            except RuntimeError as exc:
                if "-32601" not in str(exc) and "not found" not in str(exc).lower():
                    raise
                _send_rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 20,
                        "method": "session/new",
                        "params": {"cwd": os.path.abspath(workspace_root), "mcpServers": []},
                    }
                )
                new_res = _await_response(20)
                active_session_id = str(new_res.get("sessionId") or session_id).strip() or session_id
        else:
            _send_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "session/new",
                    "params": {"cwd": os.path.abspath(workspace_root), "mcpServers": []},
                }
            )
            new_res = _await_response(2)
            active_session_id = str(new_res.get("sessionId") or session_id or uuid.uuid4()).strip()

        # 3. session/prompt
        _send_rpc(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {
                    "sessionId": active_session_id,
                    "prompt": [{"type": "text", "text": prompt}],
                },
            }
        )
        prompt_res = _await_response(3)
        reporter.flush()
        reply_text = "".join(chunks).strip()
        if not reply_text:
            for key in ("text", "reply", "content", "message"):
                if isinstance(prompt_res.get(key), str) and prompt_res[key].strip():
                    reply_text = prompt_res[key].strip()
                    break

        record_plugin_session_turn(
            adapter_id=plugin.adapter_id,
            session_id=active_session_id,
            workspace_root=workspace_root,
            prompt=prompt,
            reply_text=reply_text,
            protocol="acp",
        )
        return active_session_id, reply_text
    finally:
        try:
            if process.stdin:
                process.stdin.close()
        except OSError:
            pass
        _terminate_plugin_process(process)


def execute_open_adapter_plugin(
    plugin: OpenAdapterPlugin,
    *,
    action: str,
    session_id: str | None,
    workspace_root: str,
    prompt: str,
    model: str,
    controls: dict[str, Any],
    extra_env: Mapping[str, str] | None = None,
    timeout_seconds: int = 300,
    progress_callback: Any = None,
    cancellation_event: threading.Event | None = None,
) -> tuple[str, str]:
    """Execute a start or resume turn against an `OpenAdapterPlugin`, returning `(session_id, reply_text)`."""
    effective_sid = str(session_id or "").strip() or str(uuid.uuid4())
    safe_model = _validate_model(model)
    if plugin.protocol == "aoap-jsonl":
        return _run_aoap_jsonl(
            plugin,
            action=action,
            session_id=effective_sid,
            workspace_root=workspace_root,
            prompt=prompt,
            model=safe_model,
            controls=controls,
            extra_env=extra_env,
            timeout_seconds=timeout_seconds,
            progress_callback=progress_callback,
            cancellation_event=cancellation_event,
        )
    if plugin.protocol == "acp":
        return _run_acp_stdio(
            plugin,
            action=action,
            session_id=effective_sid,
            workspace_root=workspace_root,
            prompt=prompt,
            model=safe_model,
            controls=controls,
            extra_env=extra_env,
            timeout_seconds=timeout_seconds,
            progress_callback=progress_callback,
            cancellation_event=cancellation_event,
        )
    if plugin.protocol == "openai-chat":
        if not plugin.base_url:
            raise RuntimeError(f"openai-chat adapter {plugin.adapter_id} requires base_url")
        env_map = {**os.environ, **plugin.subprocess_env(), **(dict(extra_env) if extra_env else {})}
        api_key = str(env_map.get(plugin.api_key_env) or "").strip() if plugin.api_key_env else ""
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        chosen_model = safe_model or (plugin.models[0]["id"] if plugin.models else "default")
        endpoint = plugin.base_url.rstrip("/")
        if not endpoint.endswith("/chat/completions"):
            endpoint = f"{endpoint}/chat/completions"
        validated_endpoint = _validate_plugin_http_endpoint(endpoint)
        try:
            with httpx.Client(
                follow_redirects=False,
                trust_env=False,
                timeout=min(float(timeout_seconds), 120.0),
            ) as http_client:
                resp = http_client.post(
                    validated_endpoint,
                    headers=headers,
                    json={"model": chosen_model, "messages": [{"role": "user", "content": prompt}]},
                )
        except httpx.HTTPError as exc:
            raise RuntimeError(
                f"openai-chat adapter {plugin.adapter_id} request failed: {_redact_url_in_text(str(exc))[:240]}"
            ) from exc
        if 300 <= resp.status_code < 400:
            raise RuntimeError(
                f"openai-chat adapter {plugin.adapter_id} blocked HTTP redirect ({resp.status_code})"
            )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"openai-chat adapter {plugin.adapter_id} returned HTTP {resp.status_code}"
            )
        body = resp.json()
        choices = body.get("choices") if isinstance(body, dict) else []
        reply_text = ""
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            reply_text = str(msg.get("content") or "").strip()
        record_plugin_session_turn(
            adapter_id=plugin.adapter_id,
            session_id=effective_sid,
            workspace_root=workspace_root,
            prompt=prompt,
            reply_text=reply_text,
            protocol="openai-chat",
        )
        return effective_sid, reply_text

    # `stream-json` or `plain-text` CLI plugin
    cmd = build_plugin_preview_command(
        plugin,
        action=action,
        session_id=effective_sid,
        workspace_root=workspace_root,
        prompt=prompt,
        model=model,
    )
    merged_env = {**plugin.subprocess_env(), **(dict(extra_env) if extra_env else {})}
    stream_parser = IncrementalCliStreamParser() if plugin.protocol == "stream-json" else None
    reporter = ThrottledProgressReporter(progress_callback)

    def _on_plugin_line(raw_line: str) -> None:
        if stream_parser is not None:
            for ev in stream_parser.feed_line(raw_line):
                reporter.emit(ev)

    returncode, stdout_text, stderr_text = _run_streaming_plugin_popen(
        cmd,
        cwd=workspace_root,
        env=build_sanitized_child_env(merged_env),
        timeout_seconds=timeout_seconds,
        adapter_label=f"Plugin {plugin.adapter_id}",
        on_line=_on_plugin_line if stream_parser is not None else None,
        cancellation_event=cancellation_event,
    )
    reporter.flush()
    if returncode != 0:
        detail = (stderr_text or stdout_text or "").strip()
        raise RuntimeError(f"Plugin {plugin.adapter_id} exited {returncode}: {detail[:1000]}")
    raw_out = stdout_text.strip()
    reply_text = (
        stream_parser.final_text()
        if stream_parser is not None
        else raw_out
    )
    record_plugin_session_turn(
        adapter_id=plugin.adapter_id,
        session_id=effective_sid,
        workspace_root=workspace_root,
        prompt=prompt,
        reply_text=reply_text,
        protocol=plugin.protocol,
    )
    return effective_sid, reply_text
