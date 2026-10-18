from __future__ import annotations

from concurrent.futures import Future
from pathlib import Path

import pytest

from agenthub_worker import executor
import agenthub_worker.runtime as runtime_module
from agenthub_worker.runtime import WorkerRuntime
from test_worker_executor import fake_popen_factory
from test_worker_runtime import FakeClient


def _job(provider="codex", ceiling="write_workspace"):
    controls = (
        {"yolo": False, "approval_mode": "never", "sandbox_mode": "read-only" if ceiling == "read_workspace" else "workspace-write"}
        if provider == "codex" else
        {"yolo": False, "interaction_bridge": "none", "permission_mode": "plan" if ceiling == "read_workspace" else "acceptEdits"}
    )
    return {
        "job_id": "job-work", "kind": "session_input", "backend": provider,
        "target_session_id": "session-work", "workspace_root": ".",
        "payload": {
            "prompt": "Produce a report", "controls": controls,
            "native_turn_mode": "default",
            "work_execution": {
                "schema": "orchestration.work-execution.v1",
                "enforce_workspace_controls": True, "authority_ceiling": ceiling,
            },
        },
    }


@pytest.mark.parametrize("provider,ceiling", [("codex", "read_workspace"), ("codex", "write_workspace"), ("claude", "read_workspace"), ("claude", "write_workspace")])
def test_controlled_work_uses_cli_with_explicit_authority(monkeypatch, provider, ceiling):
    captured = {}

    def run(args, cwd, timeout, **kwargs):
        captured.update(args=args, kwargs=kwargs)
        return "Actual assistant report"

    def forbidden(*args, **kwargs):
        pytest.fail("Strict Work must not reuse an uncontrolled native/interactive bridge")

    monkeypatch.setattr(executor, "_run_backend_command", run)
    monkeypatch.setattr(executor, "run_codex_turn", forbidden)
    monkeypatch.setattr(executor, "run_codex_owner_turn", forbidden)
    monkeypatch.setattr(executor, "_execute_claude_interactive_bridge", forbidden)
    monkeypatch.setattr(executor, "_supports_tmux_interactive_bridge", lambda: True)
    result = executor.execute_job(_job(provider, ceiling))
    assert result == "Actual assistant report"
    args = captured["args"]
    assert captured["kwargs"]["require_terminal_output"] is True
    assert "session-work" in args
    assert "--dangerously-bypass-approvals-and-sandbox" not in args
    assert "bypassPermissions" not in args
    if provider == "codex":
        assert args[args.index("--sandbox") + 1] == ("read-only" if ceiling == "read_workspace" else "workspace-write")
        assert args[args.index("--ask-for-approval") + 1] == "never"
    else:
        assert args[args.index("--permission-mode") + 1] == ("plan" if ceiling == "read_workspace" else "acceptEdits")


@pytest.mark.parametrize("mutation", ["yolo", "sandbox", "extra_dirs", "provider", "authority"])
def test_controlled_work_rejects_missing_or_widened_controls(monkeypatch, mutation):
    job = _job()
    if mutation == "yolo":
        job["payload"]["controls"]["yolo"] = True
    elif mutation == "sandbox":
        job["payload"]["controls"]["sandbox_mode"] = "danger-full-access"
    elif mutation == "extra_dirs":
        job["payload"]["controls"]["extra_workspace_dirs"] = ["/outside"]
    elif mutation == "provider":
        job["backend"] = "opencode"
    else:
        job["payload"]["work_execution"]["authority_ceiling"] = "publish"
    monkeypatch.setattr(executor, "_run_backend_command", lambda *args, **kwargs: pytest.fail("Must fail before executing"))
    with pytest.raises(ValueError, match="Work"):
        executor.execute_job(job)


def test_controlled_work_does_not_fork_on_context_exhaustion(monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("maximum context length exceeded")

    monkeypatch.setattr(executor, "_run_backend_command", fail)
    monkeypatch.setattr(executor, "build_codex_compact_handoff_command", lambda *args, **kwargs: pytest.fail("Leased runtime cannot silently change"))
    with pytest.raises(RuntimeError, match="context"):
        executor.execute_job(_job())


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_controlled_work_does_not_count_diagnostics_as_terminal_output(monkeypatch, tmp_path, provider):
    monkeypatch.setattr(executor, "resolve_codex_executable", lambda: "codex")
    monkeypatch.setattr(executor.shutil, "which", lambda command: command)
    monkeypatch.setattr(executor.subprocess, "Popen", fake_popen_factory(stdout="" if provider == "claude" else "transport log", stderr="diagnostics"))
    output = tmp_path / "last-message.txt"
    output.write_text("", encoding="utf-8")
    with pytest.raises(RuntimeError, match="without a terminal assistant report"):
        executor._run_backend_command([provider], str(tmp_path), 60, output_file=str(output), require_terminal_output=True)


def test_controlled_work_uses_codex_last_message_bytes(monkeypatch, tmp_path):
    monkeypatch.setattr(executor, "resolve_codex_executable", lambda: "codex")
    monkeypatch.setattr(executor.subprocess, "Popen", fake_popen_factory(stdout="transport log", stderr="diagnostics"))
    output = tmp_path / "last-message.txt"
    output.write_text("Verified patch report ✓", encoding="utf-8")
    assert executor._run_backend_command(["codex"], str(tmp_path), 60, output_file=str(output), require_terminal_output=True) == "Verified patch report ✓"


@pytest.mark.parametrize("fails", [False, True])
def test_synchronous_runtime_reports_only_its_current_job(monkeypatch, fails):
    client = FakeClient(jobs=[{"job_id": "job-sync", "kind": "session_input"}])
    runtime = WorkerRuntime(client=client, worker_id="test-worker", workspace_roots=[Path(".")], discover_capabilities=lambda: {"codex": True}, discover_sessions=lambda roots: [])

    def run(*args, **kwargs):
        runtime.heartbeat_once()
        assert client.heartbeats[-1]["active_job_ids"] == ["job-sync"]
        if fails:
            raise RuntimeError("test failure")
        return "report"

    monkeypatch.setattr(runtime_module, "execute_job", run)
    runtime._drain_jobs()
    runtime.heartbeat_once()
    assert client.heartbeats[-1]["active_job_ids"] == []


def test_background_runtime_excludes_finished_futures_from_renewal():
    client = FakeClient()
    runtime = WorkerRuntime(client=client, worker_id="test-worker", workspace_roots=[Path(".")], discover_capabilities=lambda: {"codex": True}, discover_sessions=lambda roots: [], background_jobs=True)
    active = Future()
    finished = Future()
    finished.set_result(None)
    try:
        with runtime._active_jobs_lock:
            runtime._active_jobs[active] = "job-live"
            runtime._active_jobs[finished] = "job-finished"
        runtime.heartbeat_once()
        assert client.heartbeats[-1]["active_job_ids"] == ["job-live"]
    finally:
        active.set_result(None)
        runtime.shutdown()
