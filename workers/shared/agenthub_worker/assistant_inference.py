"""Subscription-backed, tool-free manager inference in an empty temporary directory.

No credential extraction, runtime-session reuse, provider fallback or direct work tools.
The server executes the returned structured tool requests after rechecking access.

An elastic machine that the control plane enrolled for its model gateway holds no
subscription. It hands each round to that gateway instead, see ``_execute_hosted_gateway``.
"""
import json
import os
from pathlib import Path
import shutil
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from urllib.parse import quote, urlsplit

import httpx

from agenthub_worker.adapters.gateways import GatewayProfile, discover_gateway_profiles
from agenthub_worker.cli_resolver import (
    STRIPPED_AGENTHUB_ENV_KEYS,
    resolve_backend_executable,
    resolve_windows_shim_command,
)
from agenthub_worker.codex_app_server import resolve_codex_executable

OUTPUT_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["content", "tool_calls"],
    "properties": {"content": {"type": "string"}, "tool_calls": {"type": "array", "maxItems": 4,
        "items": {"type": "object", "additionalProperties": False, "required": ["id", "name", "arguments"],
            "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "arguments": {"type": "string"}}}}}}

DIRECT_INFERENCE_BACKENDS = frozenset(
    {
        "codex",
        "claude",
        "agy",
        "grok",
        "gemini",
        "dsh",
        "qwen",
        "workbuddy",
        "codebuddy",
    }
)

DSH_DISABLED_MANAGER_PLUGINS = (
    "session-persistence-jsonl",
    "code-runtime",
    "tool-bash",
    "tool-pwsh",
    "tool-jobs",
    "tool-fs",
    "tool-fs-search",
    "tool-str-replace-editor",
    "tool-subagent",
    "tool-subagent-fork",
    "tool-subagent-control",
    "tool-subagent-list-agents",
    "tool-subagent-report",
    "tool-workflow",
    "tool-web",
    "tool-skill",
    "tool-todo",
    "tool-goal",
    "tool-ralph",
)


def resolve_inference_target(backend: str) -> tuple[str | None, GatewayProfile | None]:
    cleaned = str(backend or "").strip().lower()
    if not cleaned:
        return None, None
    if cleaned in DIRECT_INFERENCE_BACKENDS:
        return cleaned, None
    gateways = discover_gateway_profiles()
    profile = gateways.get(cleaned)
    if profile is not None and profile.base_backend in {"claude", "gemini"}:
        return profile.base_backend, profile
    return None, None


def environment(gateway: GatewayProfile | None = None):
    # Native login remains in the runtime's own credential store. Explicit API
    # overrides must not turn an existing-subscription selection into a paid API,
    # except when an explicit virtual gateway profile injects its isolated env in memory.
    removed = {
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDECODE",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_GEMINI_BASE_URL",
        "GOOGLE_GENAI_USE_VERTEXAI",
        *STRIPPED_AGENTHUB_ENV_KEYS,
    }
    env = {key: value for key, value in os.environ.items() if key.upper() not in removed}
    if env.get("AGENTHUB_ASSISTANT_CODEX_HOME"):
        env["CODEX_HOME"] = env["AGENTHUB_ASSISTANT_CODEX_HOME"]
    env["DSH_PERMISSION_MODE"] = "read-only"
    if gateway is not None:
        if gateway.base_backend == "gemini":
            env.pop("GOOGLE_API_KEY", None)
        env.update(gateway.subprocess_env())
    return env


def runtime_failure(stdout, stderr):
    """Classify bounded CLI diagnostics without returning credential-bearing text."""
    diagnostics = (stdout[:100000] + "\n" + stderr[:100000]).lower()
    codes = set()
    for line in stdout[:100000].splitlines():
        try:
            value = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(value, dict) and type(value.get("api_error_status")) is int:
            codes.add(value["api_error_status"])
    if codes & {401, 403} or any(marker in diagnostics for marker in (
            "401 unauthorized", "403 forbidden", "status=401", "status=403", "invalid_jwt")):
        return "ASSISTANT_AUTH_EXPIRED: Sign in again on the selected computer"
    if 429 in codes or "429 too many requests" in diagnostics or "status=429" in diagnostics:
        return "ASSISTANT_QUOTA_EXHAUSTED: The selected subscription is rate limited or out of quota"
    if "unknown configuration field" in diagnostics or "unexpected argument" in diagnostics:
        return "ASSISTANT_RUNTIME_UPGRADE_REQUIRED: Update the selected native runtime"
    return "ASSISTANT_RUNTIME_FAILED: Check native login, quota, model and runtime version"


def _command_prefix(executable):
    if isinstance(executable, (list, tuple)):
        return [str(part) for part in executable]
    return resolve_windows_shim_command(str(executable))


def _write_dsh_manager_patch(directory: Path, model: str, prompt_text: str | None = None) -> Path:
    lines: list[str] = [
        "- id: sandbox-policy",
        "  config:",
        '    mode: "read-only"',
    ]
    for plugin_id in DSH_DISABLED_MANAGER_PLUGINS:
        lines.extend([f"- id: {plugin_id}", "  disabled: true"])
    if model:
        if "/" in model:
            prov, mod = model.split("/", 1)
            lines.extend(
                [
                    "- id: agent-default-model",
                    "  config:",
                    f"    provider: {json.dumps(prov)}",
                    f"    model: {json.dumps(mod)}",
                ]
            )
        else:
            lines.extend(
                [
                    "- id: agent-default-model",
                    "  config:",
                    f"    model: {json.dumps(model)}",
                ]
            )
    if prompt_text is not None:
        schema_suffix = (
            "\n\nRespond ONLY with a single raw JSON object (no markdown fences, no commentary) "
            "conforming strictly to this JSON Schema: "
            + json.dumps(OUTPUT_SCHEMA, separators=(",", ":"))
        )
        lines.extend(
            [
                "- id: headless-runner",
                "  config:",
                f"    task: {json.dumps(prompt_text + schema_suffix, ensure_ascii=False)}",
            ]
        )
    patch_path = directory / "dsh-manager-patch.yml"
    patch_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(patch_path, 0o600)
    except OSError:
        pass
    return patch_path


def _normalize_command_backend(backend: str) -> str:
    cleaned = str(backend or "").strip().lower()
    if ":" in cleaned:
        base, _slug = cleaned.split(":", 1)
        if base in {"claude", "gemini"}:
            return base
    if cleaned in {"zai", "qcode"}:
        return "claude"
    return cleaned


def command(backend, executable, directory, model):
    if not isinstance(model, str) or (model and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}", model)):
        raise ValueError("Invalid model identifier")
    effective_backend = _normalize_command_backend(backend)
    prefix = _command_prefix(executable)
    schema_text = json.dumps(OUTPUT_SCHEMA)
    if effective_backend == "claude":
        args = [*prefix, "--print", "--safe-mode", "--tools", "", "--strict-mcp-config", "--mcp-config",
            '{"mcpServers":{}}', "--disable-slash-commands", "--no-session-persistence", "--setting-sources", "",
            "--permission-mode", "dontAsk", "--output-format", "json", "--json-schema", schema_text]
    elif effective_backend in {"workbuddy", "codebuddy"}:
        args = [*prefix, "-p", "--tools", "", "--no-session-persistence",
            "--permission-mode", "plan", "--output-format", "json", "--json-schema", schema_text]
    elif effective_backend == "agy":
        args = [*prefix, "-p", "--disable-slash-commands", "--sandbox", "--mode", "plan",
            "--output-format", "json", "--json-schema", schema_text]
    elif effective_backend == "grok":
        args = [*prefix, "--disable-web-search", "--no-subagents", "--tools", "", "--permission-mode", "plan",
            "--output-format", "json", "--json-schema", schema_text]
    elif effective_backend in {"gemini", "qwen"}:
        args = [*prefix]
        if effective_backend == "gemini":
            args.append("--skip-trust")
        args.extend(["--approval-mode", "plan", "--allowed-mcp-server-names", "", "-e", "", "-o", "json"])
    elif effective_backend == "dsh":
        patch_file = directory / "dsh-manager-patch.yml"
        if not patch_file.is_file():
            _write_dsh_manager_patch(directory, model)
        args = [*prefix, "--profile", "headless", "--patch", str(patch_file)]
    else:
        args = [*prefix, "exec", "--strict-config", "--ignore-user-config", "--ignore-rules", "--ephemeral",
            "--skip-git-repo-check", "--sandbox", "read-only", "--color", "never", "--json",
            "--output-schema", str(directory / "response.schema.json"), "-o", str(directory / "answer.json")]
        config = {"approval_policy": "never", "web_search": "disabled", "project_doc_max_bytes": 0,
            "agents.enabled": False, "apps._default.enabled": False, "model_reasoning_effort": "medium",
            "features.shell_tool": False, "features.unified_exec": False, "features.view_image": False,
            "features.apps": False, "features.plugins": False, "features.remote_plugin": False,
            "features.browser_use": False, "features.in_app_browser": False, "features.computer_use": False,
            "features.image_generation": False, "features.multi_agent": False, "features.code_mode": False,
            "features.code_mode_host": False, "features.memories": False, "features.hooks": False,
            "features.goals": False}
        for key, value in config.items():
            args.extend(["-c", key + "=" + json.dumps(value)])
    if model and effective_backend != "dsh":
        args.extend(["-m" if effective_backend in {"grok", "gemini", "qwen"} else "--model", model])
    if effective_backend == "grok":
        args.extend(["--prompt-file", str(directory / "prompt.json")])
    elif effective_backend in {"gemini", "qwen"}:
        schema_instruction = (
            "Respond ONLY with a single raw JSON object (no markdown fences, no commentary) "
            "conforming strictly to this JSON Schema: "
            + json.dumps(OUTPUT_SCHEMA, separators=(",", ":"))
        )
        args.extend(["-p", schema_instruction])
    elif effective_backend == "dsh":
        args.append("manager-inference")
    elif effective_backend == "codex":
        args.append("-")
    return args


def claude_executable():
    found = shutil.which("claude.exe") or shutil.which("claude")
    if found and os.name == "nt" and Path(found).suffix.lower() in {".cmd", ".bat", ".ps1"}:
        # Run the known npm distribution's native binary, never a command shell.
        native = Path(found).parent / "node_modules/@anthropic-ai/claude-code/bin/claude.exe"
        if not native.is_file():
            raise RuntimeError("ASSISTANT_RUNTIME_UPGRADE_REQUIRED: Install the native Claude Code binary")
        return str(native)
    return found


def check_subscription(backend, executable, cwd, env):
    prefix = _command_prefix(executable)
    args = [*prefix, "login", "status"] if backend == "codex" else [*prefix, "auth", "status", "--json"]
    status = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if backend == "codex":
        allowed = status.returncode == 0 and "chatgpt" in (status.stdout + status.stderr).lower()
    else:
        try:
            state = json.loads(status.stdout)
            allowed = status.returncode == 0 and state.get("loggedIn") is True and state.get("authMethod") in {"claude.ai", "oauth_token"} and state.get("apiProvider") == "firstParty"
        except ValueError:
            allowed = False
    if not allowed:
        if backend == "codex" and env.get("CODEX_HOME") and Path(env["CODEX_HOME"]).resolve() != (Path.home() / ".codex").resolve():
            raise RuntimeError("ASSISTANT_AUTH_CONTEXT_MISMATCH: The worker uses a separate Codex login directory; select the authenticated CLI home explicitly")
        raise RuntimeError("ASSISTANT_SUBSCRIPTION_LOGIN_REQUIRED: Sign in to the selected native subscription on this computer")


def _parse_json_object_from_text(raw_text: str) -> dict:
    cleaned = str(raw_text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
        cleaned = cleaned.strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    first_brace = cleaned.find("{")
    last_brace = cleaned.rfind("}")
    if first_brace >= 0 and last_brace > first_brace:
        parsed = json.loads(cleaned[first_brace : last_brace + 1])
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("Invalid native inference response")


def _parse_stdout_inference_envelope(raw_bytes: bytes) -> tuple[dict, object]:
    if len(raw_bytes) > 2_000_000:
        raise ValueError("Assistant response exceeds the supported size")
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    envelope = _parse_json_object_from_text(text)
    if "content" in envelope and "tool_calls" in envelope and isinstance(envelope.get("tool_calls"), list):
        return envelope, envelope.get("usage")
    usage = envelope.get("usage") or envelope.get("stats")
    if isinstance(envelope.get("structured_output"), dict):
        return envelope["structured_output"], usage
    for key in ("result", "response", "reply", "output", "text", "content"):
        candidate = envelope.get(key)
        if isinstance(candidate, dict) and "content" in candidate and "tool_calls" in candidate:
            return candidate, usage
        if isinstance(candidate, str) and candidate.strip():
            return _parse_json_object_from_text(candidate), usage
    raise ValueError("Invalid native inference response")


def _normalize_tool_calls(calls: list) -> list[dict]:
    normalized: list[dict] = []
    for index, call in enumerate(calls):
        if not isinstance(call, dict):
            continue
        fn_block = call.get("function") if isinstance(call.get("function"), dict) else None
        raw_name = call.get("name") if call.get("name") is not None else (fn_block.get("name") if fn_block else None)
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        name = raw_name.strip()
        raw_id = call.get("id")
        if isinstance(raw_id, str) and raw_id.strip():
            call_id = raw_id.strip()
        elif isinstance(raw_id, (int, float)) and not isinstance(raw_id, bool):
            call_id = f"call_{int(raw_id)}"
        else:
            call_id = f"call_{index + 1}"
        raw_args = call["arguments"] if "arguments" in call else (fn_block.get("arguments") if fn_block else None)
        if isinstance(raw_args, str):
            arguments = raw_args
        elif raw_args is None:
            arguments = "{}"
        elif isinstance(raw_args, (dict, list, int, float, bool)):
            arguments = json.dumps(raw_args, ensure_ascii=False, separators=(",", ":"))
        else:
            continue
        normalized.append(
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": arguments},
            }
        )
    return normalized


HOSTED_GATEWAY_ENV = "AGENTHUB_ASSISTANT_GATEWAY"
HOSTED_GATEWAY_MODE = "hosted-v1"
HOSTED_RUNTIME_ENV_PATH = "/etc/agenthub-cloud/runtime.env"
HOSTED_GATEWAY_TIMEOUT_SECONDS = 110


def _hosted_runtime_env_file() -> Path | None:
    return Path(HOSTED_RUNTIME_ENV_PATH) if sys.platform.startswith("linux") else None


def hosted_gateway_enabled() -> bool:
    """True on an elastic machine that the control plane enrolled for its model gateway.

    systemd passes the flag to the Worker service. The installer starts the first Worker
    process before that service exists, and that process usually claims the first round,
    so the flag is also read from the root-owned file the boot script wrote it to. An
    explicit environment value always wins.
    """
    value = os.environ.get(HOSTED_GATEWAY_ENV)
    path = _hosted_runtime_env_file() if value is None else None
    if path is not None:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        value = next((line.partition("=")[2] for line in lines if line.partition("=")[0] == HOSTED_GATEWAY_ENV), None)
    return (value or "").strip() == HOSTED_GATEWAY_MODE


def _job_attempt(job) -> str:
    claimed = datetime.fromisoformat(str(job.get("claimed_at", "")).replace("Z", "+00:00"))
    return claimed.replace(tzinfo=None).isoformat(timespec="microseconds") + "Z"


def _gateway_refusal(response) -> str:
    """The control plane's stable error code for a refused round, or an empty string."""
    try:
        code = response.json()["detail"]["code"]
    except (ValueError, TypeError, KeyError):
        return ""
    return code if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code) else ""


def _execute_hosted_gateway(job, client, raw_backend):
    """Run one round on the control plane's model gateway. This machine holds no model credential.

    Only the identity of the claimed job is sent. The control plane uses the round it queued,
    so nothing here chooses the prompt, the model or the provider. There is no fallback to a
    local CLI: a round the gateway does not complete fails.
    """
    payload = job.get("payload", {})
    job_id = quote(str(job["job_id"]), safe="")
    try:
        base_url = str(client.base_url).rstrip("/")
        path = client._worker_path(
            f"/api/internal/jobs/{job_id}/assistant-gateway", f"/api/worker/jobs/{job_id}/assistant-gateway"
        )
        post, headers = client._client.post, client._headers()
    except AttributeError:
        raise RuntimeError("ASSISTANT_GATEWAY_UNAVAILABLE: This worker has no connection to the hosted model service") from None
    target = urlsplit(base_url)
    if not headers or (target.scheme != "https" and target.hostname not in {"127.0.0.1", "::1", "localhost"}):
        raise RuntimeError("ASSISTANT_GATEWAY_UNAVAILABLE: The hosted model service requires an authenticated HTTPS connection")
    timeout = min(HOSTED_GATEWAY_TIMEOUT_SECONDS, max(1, int(payload.get("timeout_seconds", 180))))
    try:
        response = post(base_url + path, json={"worker_id": job["worker_id"], "attempt": _job_attempt(job)},
            headers=headers, timeout=timeout)
    except httpx.HTTPError:
        raise RuntimeError("ASSISTANT_GATEWAY_UNAVAILABLE: The hosted model service could not be reached") from None
    code = _gateway_refusal(response) if response.status_code != 200 else ""
    if response.status_code == 429:
        raise RuntimeError("ASSISTANT_QUOTA_EXHAUSTED: The hosted model service is rate limited or this turn is out of budget")
    if code and response.status_code in {403, 404, 409}:
        raise RuntimeError(f"ASSISTANT_CANCELLED: Request is no longer authorized ({code})")
    try:
        if response.status_code != 200:
            raise ValueError
        reply = response.json()
        message = reply["message"]
        content, calls = message.get("content") or "", message.get("tool_calls") or []
        if not isinstance(content, str) or not isinstance(calls, list) or len(content) > 20000 or len(calls) > 4:
            raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError):
        raise RuntimeError("ASSISTANT_GATEWAY_UNAVAILABLE: The hosted model service did not complete this round "
            f"({code or response.status_code})") from None
    model, usage = reply.get("model"), reply.get("usage")
    return json.dumps(
        {
            "message": {
                "role": "assistant",
                "content": content,
                "tool_calls": _normalize_tool_calls(calls),
            },
            "source": {
                "kind": "hosted_gateway",
                "backend": raw_backend,
                "worker_id": job["worker_id"],
                "model": model if isinstance(model, str) else None,
                "cost": None,
            },
            "usage": usage if isinstance(usage, dict) else None,
        },
        ensure_ascii=False,
    )


def execute(job, client):
    payload, raw_backend = job.get("payload", {}), str(job.get("backend") or "").strip().lower()
    base_backend, gateway = resolve_inference_target(raw_backend)
    if base_backend is None or payload.get("schema") != "assistant-inference.v1" or client is None:
        raise ValueError("Invalid assistant inference request")
    if hosted_gateway_enabled():
        return _execute_hosted_gateway(job, client, raw_backend)
    if base_backend == "codex":
        executable = resolve_codex_executable()
    elif base_backend == "claude":
        executable = claude_executable() or resolve_backend_executable("claude")
    else:
        executable = resolve_backend_executable(base_backend)
    if not executable:
        raise RuntimeError("ASSISTANT_RUNTIME_MISSING: Install the selected native runtime")
    model = str(payload.get("model") or "")
    if not isinstance(model, str) or (model and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}", model)):
        raise ValueError("Invalid model identifier")
    # Put context on stdin (or 0o600 temp file inside isolated manager tempdir), never the process command line or a repository file.
    prompt = json.dumps({"instruction": "You are the inference engine for AgentHub. Follow the supplied system messages. "
        "Do not use local tools. Return either an answer or tool_calls for the server to authorize and execute. "
        "Tool arguments must be encoded as JSON strings. Only names in available_tools are valid.",
        "messages": payload.get("messages"), "available_tools": payload.get("tools", [])}, ensure_ascii=False)
    if len(prompt.encode()) > 256000:
        raise ValueError("Assistant context exceeds the supported size")
    env = environment(gateway)
    attempt = datetime.fromisoformat(str(job.get("claimed_at", "")).replace("Z", "+00:00")).replace(tzinfo=None).isoformat(timespec="microseconds") + "Z"
    with tempfile.TemporaryDirectory(prefix="agenthub-manager-") as temporary:
        directory = Path(temporary)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
        (directory / "response.schema.json").write_text(json.dumps(OUTPUT_SCHEMA), encoding="utf-8")
        if base_backend == "grok":
            (directory / "prompt.json").write_text(prompt, encoding="utf-8")
        elif base_backend == "dsh":
            _write_dsh_manager_patch(directory, model, prompt_text=prompt)
        if gateway is None and base_backend in {"codex", "claude"}:
            check_subscription(base_backend, executable, temporary, env)
        if not client.assistant_lease(job["job_id"], attempt):
            raise RuntimeError("ASSISTANT_CANCELLED: Request is no longer authorized")
        with tempfile.TemporaryFile() as input_file, tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            input_file.write(prompt.encode()); input_file.seek(0)
            process = subprocess.Popen(command(raw_backend, executable, directory, model),
                cwd=temporary, env=env, stdin=input_file, stdout=output, stderr=errors,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), start_new_session=os.name != "nt")
            deadline = time.monotonic() + min(180, max(1, int(payload.get("timeout_seconds", 180))))
            next_check = time.monotonic() + 2
            owner = None
            try:
                if os.name == "nt":
                    from agenthub_worker.strict_process import _WindowsJob
                    owner = _WindowsJob(process)
                while process.poll() is None:
                    now = time.monotonic()
                    if now >= deadline:
                        raise RuntimeError("ASSISTANT_RUNTIME_TIMEOUT: Native inference timed out")
                    if output.tell() > 2_000_000 or errors.tell() > 2_000_000:
                        raise RuntimeError("ASSISTANT_OUTPUT_LIMIT: Runtime output exceeded its limit")
                    if now >= next_check:
                        if not client.assistant_lease(job["job_id"], attempt):
                            raise RuntimeError("ASSISTANT_CANCELLED: Request stopped or access changed")
                        next_check = time.monotonic() + 2
                    time.sleep(.2)
                if process.returncode:
                    output.seek(0)
                    errors.seek(0)
                    raise RuntimeError(runtime_failure(output.read(100000).decode("utf-8", errors="replace"),
                        errors.read(100000).decode("utf-8", errors="replace")))
            finally:
                if owner is not None:
                    owner.close()
                if process.poll() is None:
                    from agenthub_worker.executor import _terminate_process_tree
                    _terminate_process_tree(process)
                    process.wait(timeout=5)
            if base_backend == "codex":
                with (directory / "answer.json").open("rb") as answer_file:
                    answer = answer_file.read(2_000_001)
                if len(answer) > 2_000_000:
                    raise ValueError("Assistant response exceeds the supported size")
                raw = json.loads(answer)
                usage = None
            else:
                output.seek(0)
                raw, usage = _parse_stdout_inference_envelope(output.read(2_000_001))
        content, calls = raw.get("content", ""), raw.get("tool_calls", [])
        if not isinstance(content, str) or not isinstance(calls, list) or len(content) > 20000 or len(calls) > 4:
            raise ValueError("Invalid native inference response")
        return json.dumps(
            {
                "message": {
                    "role": "assistant",
                    "content": content,
                    "tool_calls": _normalize_tool_calls(calls),
                },
                "source": {
                    "kind": "existing_subscription",
                    "backend": raw_backend,
                    "worker_id": job["worker_id"],
                    "model": payload.get("model") or None,
                    "cost": None,
                },
                "usage": usage,
            },
            ensure_ascii=False,
        )
