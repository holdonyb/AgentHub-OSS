"""Subscription-backed, tool-free manager inference in an empty temporary directory.

No credential extraction, runtime-session reuse, provider fallback or direct work tools.
The server executes the returned structured tool requests after rechecking access.
"""
import json
import os
from pathlib import Path
import shutil
import re
import subprocess
import tempfile
import time
from datetime import datetime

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


def environment():
    # Native login remains in the runtime's own credential store. Explicit API
    # overrides must not turn an existing-subscription selection into a paid API.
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
        *STRIPPED_AGENTHUB_ENV_KEYS,
    }
    env = {key: value for key, value in os.environ.items() if key.upper() not in removed}
    if env.get("AGENTHUB_ASSISTANT_CODEX_HOME"):
        env["CODEX_HOME"] = env["AGENTHUB_ASSISTANT_CODEX_HOME"]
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


def command(backend, executable, directory, model):
    if not isinstance(model, str) or (model and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}", model)):
        raise ValueError("Invalid model identifier")
    prefix = _command_prefix(executable)
    if backend == "claude":
        args = [*prefix, "--print", "--safe-mode", "--tools", "", "--strict-mcp-config", "--mcp-config",
            '{"mcpServers":{}}', "--disable-slash-commands", "--no-session-persistence", "--setting-sources", "",
            "--permission-mode", "dontAsk", "--output-format", "json", "--json-schema", json.dumps(OUTPUT_SCHEMA)]
    elif backend == "agy":
        args = [*prefix, "-p", "--disable-slash-commands", "--sandbox", "--mode", "plan",
            "--output-format", "json", "--json-schema", json.dumps(OUTPUT_SCHEMA)]
    elif backend == "grok":
        args = [*prefix, "--disable-web-search", "--no-subagents", "--tools", "", "--permission-mode", "plan",
            "--output-format", "json", "--json-schema", json.dumps(OUTPUT_SCHEMA)]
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
    if model:
        args.extend(["-m" if backend == "grok" else "--model", model])
    if backend == "grok":
        args.extend(["--prompt-file", str(directory / "prompt.json")])
    elif backend == "codex":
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


def execute(job, client):
    payload, backend = job.get("payload", {}), job.get("backend")
    if backend not in {"codex", "claude", "agy", "grok"} or payload.get("schema") != "assistant-inference.v1" or client is None:
        raise ValueError("Invalid assistant inference request")
    if backend == "codex":
        executable = resolve_codex_executable()
    elif backend == "claude":
        executable = claude_executable()
    else:
        executable = resolve_backend_executable(backend)
    if not executable:
        raise RuntimeError("ASSISTANT_RUNTIME_MISSING: Install the selected native runtime")
    # Put context on stdin, never the process command line or a repository file.
    prompt = json.dumps({"instruction": "You are the inference engine for AgentHub. Follow the supplied system messages. "
        "Do not use local tools. Return either an answer or tool_calls for the server to authorize and execute. "
        "Tool arguments must be encoded as JSON strings. Only names in available_tools are valid.",
        "messages": payload.get("messages"), "available_tools": payload.get("tools", [])}, ensure_ascii=False)
    if len(prompt.encode()) > 256000:
        raise ValueError("Assistant context exceeds the supported size")
    env = environment()
    attempt = datetime.fromisoformat(str(job.get("claimed_at", "")).replace("Z", "+00:00")).replace(tzinfo=None).isoformat(timespec="microseconds") + "Z"
    with tempfile.TemporaryDirectory(prefix="agenthub-manager-") as temporary:
        directory = Path(temporary)
        (directory / "response.schema.json").write_text(json.dumps(OUTPUT_SCHEMA), encoding="utf-8")
        if backend == "grok":
            (directory / "prompt.json").write_text(prompt, encoding="utf-8")
        if backend in {"codex", "claude"}:
            check_subscription(backend, executable, temporary, env)
        if not client.assistant_lease(job["job_id"], attempt):
            raise RuntimeError("ASSISTANT_CANCELLED: Request is no longer authorized")
        with tempfile.TemporaryFile() as input_file, tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            input_file.write(prompt.encode()); input_file.seek(0)
            process = subprocess.Popen(command(backend, executable, directory, str(payload.get("model") or "")),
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
            if backend == "codex":
                with (directory / "answer.json").open("rb") as answer_file:
                    answer = answer_file.read(2_000_001)
                if len(answer) > 2_000_000:
                    raise ValueError("Assistant response exceeds the supported size")
                raw = json.loads(answer)
                usage = None
            else:
                output.seek(0)
                envelope = json.loads(output.read(2_000_001))
                raw = envelope.get("structured_output") or json.loads(envelope.get("result", "{}"))
                usage = envelope.get("usage")
        content, calls = raw.get("content", ""), raw.get("tool_calls", [])
        if not isinstance(content, str) or not isinstance(calls, list) or len(content) > 20000 or len(calls) > 4:
            raise ValueError("Invalid native inference response")
        return json.dumps({"message": {"role": "assistant", "content": content, "tool_calls": [
            {"id": call["id"], "type": "function", "function": {"name": call["name"], "arguments": call["arguments"]}} for call in calls]},
            "source": {"kind": "existing_subscription", "backend": backend, "worker_id": job["worker_id"],
                "model": payload.get("model") or None, "cost": None}, "usage": usage}, ensure_ascii=False)
