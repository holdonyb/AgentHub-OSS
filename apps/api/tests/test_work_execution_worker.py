from __future__ import annotations

from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess

import pytest

from agenthub_worker import executor
import agenthub_worker.runtime as runtime_module
from agenthub_worker.runtime import WorkerRuntime
from test_worker_runtime import FakeClient


def _job(provider="codex", ceiling="write_workspace"):
    now = datetime.now(timezone.utc)
    identity = {"lease_id": "lease-work", "lease_epoch": 1, "attempt_number": 1, "runtime_id": "runtime-work", "runtime_generation": 1}
    controls = (
        {"yolo": False, "approval_mode": "never", "sandbox_mode": "read-only" if ceiling == "read_workspace" else "workspace-write"}
        if provider == "codex" else
        {"yolo": False, "interaction_bridge": "none", "permission_mode": "plan" if ceiling == "read_workspace" else "acceptEdits"}
    )
    return {
        "job_id": "job-work", "kind": "session_input", "backend": provider,
        "target_session_id": "session-work", "workspace_root": ".",
        "work_lease": {**identity, "job_id": "job-work", "lease_version": 1,
                       "server_now": now.isoformat(), "expires_at": (now + timedelta(seconds=300)).isoformat()},
        "payload": {
            "prompt": "Produce a report", "controls": controls,
            "native_turn_mode": "default",
            "work_execution": {
                **identity,
                "schema": "orchestration.work-execution.v1",
                "enforce_workspace_controls": True, "authority_ceiling": ceiling,
            },
        },
    }


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_explicit_role_model_reaches_controlled_cli(monkeypatch, tmp_path, provider):
    job = _job(provider)
    job["workspace_root"] = str(tmp_path)
    job["payload"]["controls"]["model"] = "team-code-v1"
    calls = []
    def run(args, cwd, timeout, **kwargs):
        calls.append(args)
        return "report"
    monkeypatch.setattr(executor, "_run_backend_command", run)
    executor.execute_job(job, registered_workspace_roots=(tmp_path,))
    assert len(calls) == 1 and "team-code-v1" in calls[0]
    job["payload"]["controls"]["model"] = "--extra-argument"
    with pytest.raises(ValueError, match="Invalid model"):
        executor.execute_job(job, registered_workspace_roots=(tmp_path,))
    assert len(calls) == 1


@pytest.mark.parametrize("provider,ceiling", [("codex", "read_workspace"), ("codex", "write_workspace"), ("claude", "read_workspace"), ("claude", "write_workspace")])
def test_controlled_work_uses_cli_with_explicit_authority(monkeypatch, tmp_path, provider, ceiling):
    captured = {}

    def run(args, cwd, timeout, **kwargs):
        captured.update(args=args, cwd=cwd, kwargs=kwargs)
        return "Actual assistant report"

    def forbidden(*args, **kwargs):
        pytest.fail("Strict Work must not reuse an uncontrolled native/interactive bridge")

    monkeypatch.setattr(executor, "_run_backend_command", run)
    monkeypatch.setattr(executor, "run_codex_turn", forbidden)
    monkeypatch.setattr(executor, "run_codex_owner_turn", forbidden)
    monkeypatch.setattr(executor, "_execute_claude_interactive_bridge", forbidden)
    monkeypatch.setattr(executor, "_supports_tmux_interactive_bridge", lambda: True)
    job = _job(provider, ceiling)
    job["workspace_root"] = str(tmp_path)
    result = executor.execute_job(job, registered_workspace_roots=(tmp_path,))
    assert result == "Actual assistant report"
    args = captured["args"]
    assert captured["kwargs"]["require_terminal_output"] is True
    assert Path(captured["cwd"]) == tmp_path.resolve()
    assert "session-work" in args
    assert "--dangerously-bypass-approvals-and-sandbox" not in args
    assert "bypassPermissions" not in args
    if provider == "codex":
        assert args[args.index("--sandbox") + 1] == ("read-only" if ceiling == "read_workspace" else "workspace-write")
        assert args[args.index("--ask-for-approval") + 1] == "never"
    else:
        assert args[args.index("--permission-mode") + 1] == ("plan" if ceiling == "read_workspace" else "acceptEdits")


@pytest.mark.parametrize("mutation", ["yolo", "sandbox", "extra_dirs", "provider", "authority", "root_override", "attachment_override", "secret_refs"])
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
    elif mutation == "root_override":
        job["payload"]["runtime_session_ref"] = "/outside/project/session.jsonl"
    elif mutation == "attachment_override":
        job["payload"]["attachments"] = [{"filename": "outside.txt"}]
    elif mutation == "secret_refs":
        job["payload"]["controls"]["secret_refs"] = ["UNAUTHORIZED"]
    else:
        job["payload"]["work_execution"]["authority_ceiling"] = "publish"
    monkeypatch.setattr(executor, "_run_backend_command", lambda *args, **kwargs: pytest.fail("Must fail before executing"))
    with pytest.raises(ValueError, match="Work"):
        executor.execute_job(job)


def test_controlled_work_rejects_oversized_stdout(monkeypatch, tmp_path):
    monkeypatch.setattr(executor.shutil, "which", lambda command: command)
    monkeypatch.setattr(executor, "run_strict_process", lambda args, **kwargs: (subprocess.CompletedProcess(args, 0, "clipped report", ""), True))
    with pytest.raises(RuntimeError, match="1 MiB"):
        executor._run_backend_command(["claude"], str(tmp_path), 60, require_terminal_output=True)


def test_controlled_work_does_not_fork_on_context_exhaustion(monkeypatch, tmp_path):
    def fail(*args, **kwargs):
        raise RuntimeError("maximum context length exceeded")

    monkeypatch.setattr(executor, "_run_backend_command", fail)
    monkeypatch.setattr(executor, "build_codex_compact_handoff_command", lambda *args, **kwargs: pytest.fail("Leased runtime cannot silently change"))
    job = _job()
    job["workspace_root"] = str(tmp_path)
    with pytest.raises(RuntimeError, match="context"):
        executor.execute_job(job, registered_workspace_roots=(tmp_path,))


@pytest.mark.parametrize("case", ["relative", "missing", "file", "outside", "unregistered"])
def test_controlled_work_rejects_invalid_workspace_before_cli(monkeypatch, tmp_path, case):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    file = allowed / "not-a-directory"
    file.write_text("synthetic", encoding="utf-8")
    job = _job("claude")
    job["workspace_root"] = {"relative": ".", "missing": str(allowed / "missing"),
        "file": str(file), "outside": str(outside), "unregistered": str(allowed)}[case]
    monkeypatch.setattr(executor, "_run_backend_command", lambda *args, **kwargs: pytest.fail("Invalid workspace must not reach a CLI"))
    with pytest.raises(ValueError, match="Work"):
        executor.execute_job(job, registered_workspace_roots=() if case == "unregistered" else (allowed,))


def test_controlled_work_spawns_in_exact_absolute_registered_directory(monkeypatch, tmp_path):
    workspace = tmp_path / "allowed" / "project"
    workspace.mkdir(parents=True)
    job = _job("claude")
    job["workspace_root"] = str(workspace)
    captured = {}
    monkeypatch.setattr(executor.shutil, "which", lambda command: command)

    def run(args, **kwargs):
        captured.update(kwargs)
        return subprocess.CompletedProcess(args, 0, "Actual assistant report", ""), False

    monkeypatch.setattr(executor, "run_strict_process", run)
    assert executor.execute_job(job, registered_workspace_roots=(tmp_path / "allowed",)) == "Actual assistant report"
    assert captured["cwd"] == str(workspace.resolve())


def test_controlled_work_rechecks_directory_after_command_construction(monkeypatch, tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    job = _job("claude")
    job["workspace_root"] = str(workspace)
    build = executor.build_backend_command

    def remove_after_admission(*args, **kwargs):
        command = build(*args, **kwargs)
        workspace.rmdir()
        return command

    monkeypatch.setattr(executor, "build_backend_command", remove_after_admission)
    monkeypatch.setattr(executor.shutil, "which", lambda command: command)
    monkeypatch.setattr(executor, "run_strict_process", lambda *args, **kwargs: pytest.fail("Missing workspace must not fall back to Worker cwd"))
    with pytest.raises(ValueError, match="Work workspace is unavailable"):
        executor.execute_job(job, registered_workspace_roots=(tmp_path,))


def test_controlled_work_rejects_symlink_retarget_before_spawn(monkeypatch, tmp_path):
    original = tmp_path / "original"
    replacement = tmp_path / "replacement"
    original.mkdir()
    replacement.mkdir()
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(original, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Directory symlink creation is unavailable")
    job = _job("claude")
    job["workspace_root"] = str(alias)
    build = executor.build_backend_command

    def retarget_after_admission(*args, **kwargs):
        command = build(*args, **kwargs)
        alias.unlink()
        alias.symlink_to(replacement, target_is_directory=True)
        return command

    monkeypatch.setattr(executor, "build_backend_command", retarget_after_admission)
    monkeypatch.setattr(executor.shutil, "which", lambda command: command)
    monkeypatch.setattr(executor, "run_strict_process", lambda *args, **kwargs: pytest.fail("Retargeted workspace must not execute"))
    with pytest.raises(ValueError, match="changed after execution admission"):
        executor.execute_job(job, registered_workspace_roots=(tmp_path,))


@pytest.mark.parametrize("cwd_kind", ["relative", "missing"])
def test_strict_backend_boundary_never_falls_back_to_worker_cwd(monkeypatch, tmp_path, cwd_kind):
    monkeypatch.setattr(executor.shutil, "which", lambda command: command)
    monkeypatch.setattr(executor, "run_strict_process", lambda *args, **kwargs: pytest.fail("Must reject before spawn"))
    cwd = "." if cwd_kind == "relative" else str(tmp_path / "missing")
    with pytest.raises(ValueError, match="Work"):
        executor._run_backend_command(["claude"], cwd, 60, require_terminal_output=True)


def test_legacy_backend_retains_existing_cwd_fallback(monkeypatch, tmp_path):
    captured = {}
    monkeypatch.setattr(executor.shutil, "which", lambda command: command)

    class Process:
        returncode = 0

        def communicate(self, timeout):
            return "Legacy assistant report", ""

    def popen(*args, **kwargs):
        captured.update(kwargs)
        return Process()

    monkeypatch.setattr(executor.subprocess, "Popen", popen)
    assert executor._run_backend_command(["claude"], str(tmp_path / "missing"), 60) == "Legacy assistant report"
    assert captured["cwd"] is None


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_controlled_work_does_not_count_diagnostics_as_terminal_output(monkeypatch, tmp_path, provider):
    monkeypatch.setattr(executor, "resolve_codex_executable", lambda: "codex")
    monkeypatch.setattr(executor.shutil, "which", lambda command: command)
    monkeypatch.setattr(executor, "run_strict_process", lambda args, **kwargs: (subprocess.CompletedProcess(args, 0, "" if provider == "claude" else "transport log", "diagnostics"), False))
    output = tmp_path / "last-message.txt"
    output.write_text("", encoding="utf-8")
    with pytest.raises(RuntimeError, match="without a terminal assistant report"):
        executor._run_backend_command([provider], str(tmp_path), 60, output_file=str(output), require_terminal_output=True)


def test_controlled_work_uses_codex_last_message_bytes(monkeypatch, tmp_path):
    monkeypatch.setattr(executor, "resolve_codex_executable", lambda: "codex")
    monkeypatch.setattr(executor, "run_strict_process", lambda args, **kwargs: (subprocess.CompletedProcess(args, 0, "transport log", "diagnostics"), False))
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


def test_personal_codex_config_opt_out_is_local_and_only_for_strict_work(monkeypatch, tmp_path):
    job = _job("codex", "read_workspace")
    job["workspace_root"] = str(tmp_path)
    job["payload"]["controls"]["model"] = "team-reader"
    flag = "--ignore-user-config"
    env = "AGENTHUB_WORK_CODEX_IGNORE_USER_CONFIG"
    monkeypatch.delenv(env, raising=False)
    assert flag not in executor.build_backend_command(job)
    monkeypatch.setenv(env, "true")
    command = executor.build_backend_command(job)
    assert command.count(flag) == 1 and command.index("resume") < command.index(flag)
    assert "read-only" in command and "team-reader" in command
    assert '--json' in command and 'sandbox_mode="read-only"' in command and 'approval_policy="never"' in command
    del job["payload"]["work_execution"]
    assert flag not in executor.build_backend_command(job)
    other = _job("claude", "read_workspace")
    other["workspace_root"] = str(tmp_path)
    assert flag not in executor.build_backend_command(other)


def test_capacity_event_uses_only_typed_codex_errors():
    from app.work_execution_observation import _failure
    from agenthub_worker.executor import _codex_capacity_event
    event = b'{"type":"error","message":"Reconnecting 1/5 (Selected model is at capacity.)"}'
    assert _codex_capacity_event(event)
    for value in [event.replace(b'"error"', b'"item.completed"'), event[1:],
                  b'{"type":"error","message":"invalid"}', b"Selected model is at capacity"]:
        assert not _codex_capacity_event(value)
    assert _failure("failed", "WORK_PROVIDER_AT_CAPACITY") == "provider_busy"
    assert _failure("failed", "Work Step lease expired before completion") == "timeout"
    assert _failure("succeeded", "WORK_PROVIDER_AT_CAPACITY") is None


def test_busy_model_stops_reconnect_without_forwarding_output(tmp_path):
    import sys
    from agenthub_worker.strict_process import run_strict_process, strict_process_supported
    if not strict_process_supported():
        pytest.skip("Requires Windows Job Objects or a delegated cgroup")
    code = ("import time,json;print(json.dumps(dict(type='error',message="
            "'Reconnecting... Selected model is at capacity. SECRET')) ,flush=True);time.sleep(30)")
    with pytest.raises(RuntimeError, match="^WORK_PROVIDER_AT_CAPACITY$"):
        run_strict_process([sys.executable, "-c", code], cwd=str(tmp_path), env=None, timeout_seconds=8,
                           cancellation_event=None, reject_provider_capacity=executor._codex_capacity_event)
