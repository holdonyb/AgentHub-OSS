import json

import pytest

from agenthub_worker.assistant_inference import command, environment, runtime_failure, OUTPUT_SCHEMA


@pytest.mark.parametrize("stdout,stderr,expected", [
    ('{"type":"thread.started"}\n{"type":"error","message":"401 Unauthorized: invalid_jwt"}\n', '', 'ASSISTANT_AUTH_EXPIRED'),
    ('', 'Failed to refresh token status=401 Unauthorized credential=do-not-disclose', 'ASSISTANT_AUTH_EXPIRED'),
    ('{"api_error_status":429}', '', 'ASSISTANT_QUOTA_EXHAUSTED'),
    ('', 'Error loading config.toml: unknown configuration field `features.view_image`', 'ASSISTANT_RUNTIME_UPGRADE_REQUIRED'),
    ('{"type":"error","message":"service unavailable"}', '', 'ASSISTANT_RUNTIME_FAILED'),
])
def test_native_diagnostics_distinguish_login_quota_and_unsupported_runtime(stdout, stderr, expected):
    result = runtime_failure(stdout, stderr)
    assert result.startswith(expected + ':')
    assert 'do-not-disclose' not in result


def test_subscription_environment_drops_api_overrides_without_copying_credentials(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "do-not-use")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "do-not-use")
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.setenv("CODEX_HOME", "native-auth-location")
    result = environment()
    assert "OPENAI_API_KEY" not in result
    assert "ANTHROPIC_AUTH_TOKEN" not in result
    assert "CLAUDE_CODE_USE_BEDROCK" not in result
    assert result["CODEX_HOME"] == "native-auth-location"


def test_manager_commands_disable_native_tools_and_use_explicit_output_contract(tmp_path):
    codex = command("codex", "codex.exe", tmp_path, "selected-model")
    assert codex[-1] == "-"
    assert "--ignore-user-config" in codex and "--ephemeral" in codex
    for key in ("shell_tool", "unified_exec", "view_image", "apps", "plugins", "browser_use", "computer_use", "multi_agent", "code_mode_host", "hooks"):
        assert f"features.{key}=false" in codex
    assert "--sandbox" in codex and "read-only" in codex
    assert "--dangerously-bypass-approvals-and-sandbox" not in codex
    claude = command("claude", "claude.exe", tmp_path, "selected-model")
    assert claude[claude.index("--tools") + 1] == ""
    assert "--safe-mode" in claude and "--strict-mcp-config" in claude
    assert "--bare" not in claude  # Bare mode disables subscription login.
    assert "--no-session-persistence" in claude
    assert "--fallback-model" not in claude
    assert json.loads(claude[claude.index("--json-schema") + 1]) == OUTPUT_SCHEMA


@pytest.mark.parametrize("model", ['x & echo secret', 'x";rm', "x\nother", "-c", "a" * 161])
def test_manager_rejects_untrusted_model_argument(tmp_path, model):
    with pytest.raises(ValueError):
        command("codex", "codex.exe", tmp_path, model)


def test_explicit_manager_home_does_not_change_process_credentials(monkeypatch, tmp_path):
    import os
    monkeypatch.setenv("CODEX_HOME", "isolated-login")
    monkeypatch.setenv("AGENTHUB_ASSISTANT_CODEX_HOME", str(tmp_path))
    assert environment()["CODEX_HOME"] == str(tmp_path)
    assert os.environ["CODEX_HOME"] == "isolated-login"


def test_login_error_distinguishes_isolated_environment_without_reading_credentials(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from agenthub_worker import assistant_inference as inference
    monkeypatch.setattr(inference.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout="", stderr="Not logged in"))
    with pytest.raises(RuntimeError, match="ASSISTANT_AUTH_CONTEXT_MISMATCH"):
        inference.check_subscription("codex", "codex.exe", tmp_path, {"CODEX_HOME": str(tmp_path)})
    with pytest.raises(RuntimeError, match="ASSISTANT_SUBSCRIPTION_LOGIN_REQUIRED"):
        inference.check_subscription("codex", "codex.exe", tmp_path, {})


def test_worker_round_executes_without_a_model_and_terminates_when_lease_is_revoked(monkeypatch):
    import sys
    from types import SimpleNamespace
    from agenthub_worker import assistant_inference as inference
    monkeypatch.setattr(inference, "resolve_codex_executable", lambda: sys.executable)
    monkeypatch.setattr(inference, "check_subscription", lambda *args: None)
    spawned = []
    real_popen = inference.subprocess.Popen
    def spawn(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        spawned.append(process)
        return process
    monkeypatch.setattr(inference.subprocess, "Popen", spawn)
    job = {"job_id": "inference-1", "worker_id": "worker-1", "backend": "codex", "claimed_at": "2026-10-30T00:00:00Z",
        "payload": {"schema": "assistant-inference.v1", "messages": [], "tools": []}}
    monkeypatch.setattr(inference, "command", lambda *args: [sys.executable, "-c", "import json; from pathlib import Path; Path('answer.json').write_text(json.dumps({'content':'ready','tool_calls':[]}))"])
    assert json.loads(inference.execute(job, SimpleNamespace(assistant_lease=lambda *args: True)))["message"]["content"] == "ready"
    allowed = iter([True, False])
    monkeypatch.setattr(inference, "command", lambda *args: [sys.executable, "-c", "import time; time.sleep(30)"])
    with pytest.raises(RuntimeError, match="ASSISTANT_CANCELLED"):
        inference.execute(job, SimpleNamespace(assistant_lease=lambda *args: next(allowed)))
    assert all(process.poll() is not None for process in spawned)


def test_linux_worker_inference_only_backend_fails_closed_on_empty_or_invalid_env():
    from pathlib import Path
    import sys

    linux_worker_root = Path(__file__).resolve().parents[3] / "workers" / "local-linux"
    if str(linux_worker_root) not in sys.path:
        sys.path.insert(0, str(linux_worker_root))
    from agenthub_linux_worker.main import _resolve_inference_only_backend

    assert _resolve_inference_only_backend(None, {}) is None
    assert _resolve_inference_only_backend("codex", {}) == "codex"
    assert _resolve_inference_only_backend(None, {"AGENTHUB_INFERENCE_ONLY_BACKEND": "claude"}) == "claude"
    with pytest.raises(SystemExit):
        _resolve_inference_only_backend(None, {"AGENTHUB_INFERENCE_ONLY_BACKEND": ""})
    with pytest.raises(SystemExit):
        _resolve_inference_only_backend(None, {"AGENTHUB_INFERENCE_ONLY_BACKEND": "kimi"})
    with pytest.raises(SystemExit):
        _resolve_inference_only_backend("", {})
