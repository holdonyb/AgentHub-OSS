from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
import ctypes
import json
import os
from pathlib import Path
import queue
import statistics
import sys
import textwrap
import threading
import time
from typing import Any

import pytest

from agenthub_worker import codex_app_server, codex_warm_pool, executor
from agenthub_worker.codex_app_server import (
    CodexAppServerClient,
    run_codex_plan_turn,
    run_codex_turn,
)
from agenthub_worker.codex_warm_pool import (
    CodexDispatchTracker,
    CodexWarmPoolCandidate,
    CodexWarmPoolIsolationError,
    CodexWarmProcessPool,
    compute_codex_auth_fingerprint,
    evaluate_warm_pool_candidate,
    is_codex_warm_pool_enabled,
    spawn_contained_app_server_process,
)
from agenthub_worker.executor import execute_job
from agenthub_worker.runtime import WorkerRuntime
from agenthub_worker.strict_process import WorkExecutionCancelled


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        synchronize = 0x00100000
        query_limited = 0x00001000
        handle = kernel.OpenProcess(synchronize | query_limited, False, int(pid))
        if not handle:
            return False
        try:
            wait_rc = int(kernel.WaitForSingleObject(handle, 0))
            return wait_rc != 0
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _base_codex_job(
    workspace_root: Path,
    *,
    job_id: str = "job-warm-1",
    session_id: str = "sess-warm-1",
    prompt: str = "Explain architecture",
    native_turn_mode: str = "default",
    reply_mode: str = "direct",
    native_plan_mode: bool = False,
    sandbox_mode: str | None = "workspace-write",
    approval_mode: str | None = "on-request",
    extra_controls: dict[str, Any] | None = None,
    space_id: str = "space-alpha",
    namespace: str = "default",
    timeout_seconds: int = 60,
) -> dict[str, Any]:
    controls: dict[str, Any] = {}
    if sandbox_mode is not None:
        controls["sandbox_mode"] = sandbox_mode
    if approval_mode is not None:
        controls["approval_mode"] = approval_mode
    if extra_controls:
        controls.update(extra_controls)
    payload: dict[str, Any] = {
        "prompt": prompt,
        "reply_mode": reply_mode,
        "timeout_seconds": timeout_seconds,
        "controls": controls,
    }
    if native_turn_mode:
        payload["native_turn_mode"] = native_turn_mode
    if native_plan_mode:
        payload["native_plan_mode"] = True
    return {
        "job_id": job_id,
        "kind": "session_input",
        "backend": "codex",
        "space_id": space_id,
        "namespace": namespace,
        "target_session_id": session_id,
        "workspace_root": str(workspace_root),
        "payload": payload,
    }


class RecordingControlPlaneClient:
    """Test control-plane client tracking every permission, secret, and runtime-event side effect."""

    runtime_fabric_enabled = True

    def __init__(
        self,
        *,
        state_dir: Path | None = None,
        auto_approve_immediately: bool = True,
        resolved_secrets: dict[str, str] | None = None,
    ) -> None:
        self.runtime_event_state_dir = state_dir
        self.auto_approve_immediately = auto_approve_immediately
        self.resolved_secrets = dict(resolved_secrets or {})
        self._lock = threading.Lock()
        self.permission_requests: list[dict[str, Any]] = []
        self.permission_polls: list[str] = []
        self.permission_states: dict[str, dict[str, Any]] = {}
        self.permission_requested_event = threading.Event()
        self.runtime_events: list[tuple[Any, str, dict[str, Any]]] = []
        self.published_timelines: list[tuple[str, list[dict[str, Any]], bool]] = []
        self.completed_jobs: list[tuple[str, str]] = []
        self.failed_jobs: list[tuple[str, str]] = []
        self._jobs_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()

    def enqueue_job(self, job: dict[str, Any] | None) -> None:
        self._jobs_queue.put(job)

    def claim_job(self) -> dict[str, Any] | None:
        try:
            return self._jobs_queue.get_nowait()
        except queue.Empty:
            return None

    def heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True}

    def publish_sessions(self, sessions: list[dict[str, Any]]) -> None:
        return None

    def publish_provider_snapshots(self, providers: list[dict[str, Any]]) -> None:
        return None

    def publish_timeline(self, session_id: str, items: list[dict[str, Any]], *, replace: bool = False) -> None:
        with self._lock:
            self.published_timelines.append((session_id, list(items), replace))

    def queue_runtime_event(self, identity: Any, stream_id: str, event: dict[str, Any]) -> None:
        with self._lock:
            self.runtime_events.append((identity, stream_id, dict(event)))

    def flush_runtime_events(self, identity: Any) -> int:
        with self._lock:
            return len(self.runtime_events)

    def resolve_secrets(
        self,
        refs: list[str],
        *,
        environment: str,
        namespace: str,
        job_id: str,
    ) -> dict[str, str]:
        return dict(self.resolved_secrets)

    def request_permission(self, permission: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.permission_requests.append(dict(permission))
            perm_id = str(permission["permission_id"])
            if self.auto_approve_immediately:
                if permission.get("kind") == "question":
                    record = {
                        **permission,
                        "status": "answered",
                        "response": {
                            "action": "answer",
                            "response": {"label": "继续执行"},
                        },
                    }
                else:
                    record = {
                        **permission,
                        "status": "answered",
                        "response": {
                            "action": "answer",
                            "response": {"choice": "approved"},
                        },
                    }
            else:
                record = {**permission, "status": "pending", "response": {}}
            self.permission_states[perm_id] = record
            self.permission_requested_event.set()
            return dict(record)

    def get_permission(self, permission_id: str) -> dict[str, Any]:
        with self._lock:
            self.permission_polls.append(permission_id)
            return dict(self.permission_states[permission_id])

    def answer_permission(self, permission_id: str, choice: str = "approved") -> None:
        with self._lock:
            current = self.permission_states[permission_id]
            self.permission_states[permission_id] = {
                **current,
                "status": "answered",
                "response": {"action": "answer", "response": {"choice": choice, "label": choice}},
            }

    def complete_job(self, job_id: str, result_text: str) -> None:
        with self._lock:
            self.completed_jobs.append((job_id, result_text))

    def fail_job(self, job_id: str, error_text: str) -> None:
        with self._lock:
            self.failed_jobs.append((job_id, error_text))


class InMemoryScriptedProcess:
    """Deterministic in-memory stdio server driving real CodexAppServerClient JSON-RPC framing."""

    def __init__(
        self,
        handler: Callable[["InMemoryScriptedProcess", dict[str, Any]], None],
    ) -> None:
        self._handler = handler
        self.pid = 900_000 + id(self) % 90_000
        self.returncode: int | None = None
        self._stdout_lines: queue.Queue[str | None] = queue.Queue()
        self._stderr_lines: queue.Queue[str | None] = queue.Queue()
        self.received_requests: list[dict[str, Any]] = []
        self.destroyed = False
        self._lock = threading.Lock()

        parent = self

        class _StdinWriter:
            closed = False

            def write(self, data: str) -> int:
                if self.closed or parent.destroyed:
                    raise BrokenPipeError("stdin closed")
                for raw_line in data.splitlines():
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    msg = json.loads(stripped)
                    parent.received_requests.append(msg)
                    parent._handler(parent, msg)
                return len(data)

            def flush(self) -> None:
                return None

            def close(self) -> None:
                self.closed = True

        class _QueueLineReader:
            def __init__(self, q: queue.Queue[str | None]) -> None:
                self._q = q
                self.closed = False

            def __iter__(self) -> "_QueueLineReader":
                return self

            def __next__(self) -> str:
                item = self._q.get()
                if item is None:
                    self.closed = True
                    raise StopIteration
                return item

            def close(self) -> None:
                if not self.closed:
                    self.closed = True
                    self._q.put(None)

        self.stdin = _StdinWriter()
        self.stdout = _QueueLineReader(self._stdout_lines)
        self.stderr = _QueueLineReader(self._stderr_lines)

    def send(self, payload: dict[str, Any]) -> None:
        with self._lock:
            if self.destroyed:
                return
            self._stdout_lines.put(json.dumps(payload, separators=(",", ":")) + "\n")

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        return 0 if self.returncode is None else self.returncode

    def terminate(self) -> None:
        self.kill()

    def kill(self) -> None:
        with self._lock:
            if self.destroyed:
                return
            self.destroyed = True
            self.returncode = -9
            self.stdin.closed = True
            self._stdout_lines.put(None)
            self._stderr_lines.put(None)


def _attach_scripted_process(
    proc: InMemoryScriptedProcess,
    *,
    early_correlation_window_seconds: float = 5.0,
) -> CodexAppServerClient:
    client = CodexAppServerClient(
        executable="codex.exe",
        early_correlation_window_seconds=early_correlation_window_seconds,
    )
    client._process = proc  # type: ignore[assignment]
    t_out = threading.Thread(target=client._read_stdout, args=(proc.stdout,), daemon=True)
    t_err = threading.Thread(target=client._read_stderr, args=(proc.stderr,), daemon=True)
    client._stdout_thread = t_out
    client._stderr_thread = t_err
    t_out.start()
    t_err.start()
    return client


def _make_standard_scripted_factory(
    spawned_procs: list[InMemoryScriptedProcess],
    *,
    turn_Gate: Callable[[int, InMemoryScriptedProcess, dict[str, Any]], bool] | None = None,
    early_correlation_window_seconds: float = 5.0,
) -> Callable[[CodexWarmPoolCandidate], CodexAppServerClient]:
    turn_seq = [0]
    seq_lock = threading.Lock()

    def factory(_candidate: CodexWarmPoolCandidate) -> CodexAppServerClient:
        def handler(proc: InMemoryScriptedProcess, msg: dict[str, Any]) -> None:
            method = msg.get("method")
            req_id = msg.get("id")
            params = msg.get("params") or {}
            if method == "initialize":
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"serverInfo": {"name": "mock"}}})
                return
            if method == "thread/resume":
                tid = params.get("threadId")
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"threadId": tid}})
                return
            if method == "turn/start":
                with seq_lock:
                    turn_seq[0] += 1
                    idx = turn_seq[0]
                if turn_Gate is not None and turn_Gate(idx, proc, msg):
                    return
                tid = params.get("threadId")
                turn_id = f"turn_{idx}"
                prompt_text = ((params.get("input") or [{}])[0]).get("text", "")
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"turn": {"id": turn_id}}})
                proc.send(
                    {
                        "method": "item/agentMessage/delta",
                        "params": {"threadId": tid, "turnId": turn_id, "delta": f"reply:{prompt_text}:{turn_id}"},
                    }
                )
                proc.send(
                    {
                        "method": "turn/completed",
                        "params": {"threadId": tid, "turnId": turn_id, "turn": {"id": turn_id, "status": "completed"}},
                    }
                )

        proc = InMemoryScriptedProcess(handler)
        spawned_procs.append(proc)
        client = _attach_scripted_process(
            proc,
            early_correlation_window_seconds=early_correlation_window_seconds,
        )
        client.initialize()
        return client

    return factory


def test_warm_pool_disabled_by_default_and_dual_worker_runtime_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENTHUB_CODEX_WARM_POOL_ENABLED", raising=False)
    assert is_codex_warm_pool_enabled() is False
    default_pool = CodexWarmProcessPool()
    assert default_pool.enabled is False

    monkeypatch.setenv("AGENTHUB_CODEX_WARM_POOL_ENABLED", "0")
    assert CodexWarmProcessPool().enabled is False

    monkeypatch.setenv("AGENTHUB_CODEX_WARM_POOL_ENABLED", "1")
    assert is_codex_warm_pool_enabled() is True

    monkeypatch.setattr(codex_app_server, "resolve_codex_executable", lambda: "codex.exe")
    procs_a: list[InMemoryScriptedProcess] = []
    procs_b: list[InMemoryScriptedProcess] = []
    pool_a = CodexWarmProcessPool(enabled=True, client_factory=_make_standard_scripted_factory(procs_a))
    pool_b = CodexWarmProcessPool(enabled=True, client_factory=_make_standard_scripted_factory(procs_b))

    ws = tmp_path / "repo"
    ws.mkdir()
    client_a = RecordingControlPlaneClient(state_dir=tmp_path / "rt-a")
    client_b = RecordingControlPlaneClient(state_dir=tmp_path / "rt-b")

    rt_a = WorkerRuntime(
        client=client_a,
        worker_id="worker-shared-id",
        workspace_roots=[ws],
        discover_capabilities=lambda: {"codex": True},
        discover_sessions=lambda _roots: [],
        codex_warm_pool=pool_a,
    )
    rt_b = WorkerRuntime(
        client=client_b,
        worker_id="worker-shared-id",
        workspace_roots=[ws],
        discover_capabilities=lambda: {"codex": True},
        discover_sessions=lambda _roots: [],
        codex_warm_pool=pool_b,
    )
    try:
        assert rt_a.codex_warm_pool is pool_a
        assert rt_b.codex_warm_pool is pool_b
        assert rt_a.codex_warm_pool is not rt_b.codex_warm_pool

        job1 = _base_codex_job(ws, job_id="j-a1", session_id="sess-same", prompt="hello-a1")
        job2 = _base_codex_job(ws, job_id="j-b1", session_id="sess-same", prompt="hello-b1")
        client_a.enqueue_job(job1)
        client_b.enqueue_job(job2)
        rt_a._drain_jobs()
        rt_b._drain_jobs()

        assert len(procs_a) == 1
        assert len(procs_b) == 1
        assert procs_a[0] is not procs_b[0]
        assert pool_a.stats()["idle_count"] == 1
        assert pool_b.stats()["idle_count"] == 1

        # Shutting down rt_a destroys only pool_a's warm process; rt_b's warm process remains alive & warm!
        rt_a.shutdown(wait=True)
        assert procs_a[0].destroyed is True
        assert procs_b[0].destroyed is False
        assert pool_a.stats()["closed"] is True
        assert pool_b.stats()["idle_count"] == 1

        job3 = _base_codex_job(ws, job_id="j-b2", session_id="sess-same", prompt="hello-b2")
        client_b.enqueue_job(job3)
        rt_b._drain_jobs()
        assert len(procs_b) == 1
        assert pool_b.stats()["warm_hits"] == 1
        assert client_b.completed_jobs[-1][0] == "j-b2"
        assert "hello-b2" in client_b.completed_jobs[-1][1]
    finally:
        rt_a.shutdown(wait=True)
        rt_b.shutdown(wait=True)


def test_eight_dimension_key_isolation_and_max_four_lru_eviction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()
    codex_home1 = tmp_path / "codex-home-1"
    codex_home2 = tmp_path / "codex-home-2"
    codex_home1.mkdir()
    codex_home2.mkdir()
    (codex_home1 / "auth.json").write_text('{"token":"tok-1"}', encoding="utf-8")
    (codex_home2 / "auth.json").write_text('{"token":"tok-2"}', encoding="utf-8")

    pool = CodexWarmProcessPool(enabled=True, max_processes=4, client_factory=lambda _c: None)
    base_env = {"PATH": os.environ.get("PATH", ""), "CODEX_HOME": str(codex_home1)}
    base_job = _base_codex_job(ws1)

    base_cand, reason = evaluate_warm_pool_candidate(
        base_job,
        worker_id="w1",
        warm_pool=pool,
        executable="codex.exe",
        base_env=base_env,
    )
    assert reason == "eligible" and base_cand is not None

    # Mutate each of the 8 dimensions independently and verify distinct key!
    c_scope, _ = evaluate_warm_pool_candidate(
        _base_codex_job(ws1, space_id="space-beta"),
        worker_id="w1",
        warm_pool=pool,
        executable="codex.exe",
        base_env=base_env,
    )
    c_session, _ = evaluate_warm_pool_candidate(
        _base_codex_job(ws1, session_id="sess-warm-2"),
        worker_id="w1",
        warm_pool=pool,
        executable="codex.exe",
        base_env=base_env,
    )
    c_cmd, _ = evaluate_warm_pool_candidate(
        base_job,
        worker_id="w1",
        warm_pool=pool,
        executable="codex-alt.exe",
        base_env=base_env,
    )
    c_auth, _ = evaluate_warm_pool_candidate(
        base_job,
        worker_id="w1",
        warm_pool=pool,
        executable="codex.exe",
        base_env={"PATH": os.environ.get("PATH", ""), "CODEX_HOME": str(codex_home2)},
    )
    c_ws, _ = evaluate_warm_pool_candidate(
        _base_codex_job(ws2),
        worker_id="w1",
        warm_pool=pool,
        executable="codex.exe",
        base_env=base_env,
    )
    c_sandbox, _ = evaluate_warm_pool_candidate(
        _base_codex_job(ws1, sandbox_mode="read-only"),
        worker_id="w1",
        warm_pool=pool,
        executable="codex.exe",
        base_env=base_env,
    )
    c_approval, _ = evaluate_warm_pool_candidate(
        _base_codex_job(ws1, approval_mode="never"),
        worker_id="w1",
        warm_pool=pool,
        executable="codex.exe",
        base_env=base_env,
    )
    c_env, _ = evaluate_warm_pool_candidate(
        base_job,
        worker_id="w1",
        warm_pool=pool,
        executable="codex.exe",
        base_env={**base_env, "CUSTOM_NON_SECRET_VAR": "v2"},
    )

    variants = [c_scope, c_session, c_cmd, c_auth, c_ws, c_sandbox, c_approval, c_env]
    assert all(v is not None for v in variants)
    keys = [base_cand.key, *[v.key for v in variants if v is not None]]
    assert len(set(keys)) == 9

    # Verify max_processes=4 LRU eviction across 5 distinct sessions
    monkeypatch.setattr(codex_app_server, "resolve_codex_executable", lambda: "codex.exe")
    spawned: list[InMemoryScriptedProcess] = []
    live_pool = CodexWarmProcessPool(
        enabled=True,
        max_processes=4,
        client_factory=_make_standard_scripted_factory(spawned),
    )
    try:
        ctrl_client = RecordingControlPlaneClient()
        for idx in range(5):
            res = execute_job(
                _base_codex_job(ws1, job_id=f"j-{idx}", session_id=f"sess-lru-{idx}", prompt=f"p-{idx}"),
                client=ctrl_client,
                worker_id="w1",
                warm_pool=live_pool,
            )
            assert f"p-{idx}" in res
        stats = live_pool.stats()
        assert stats["spawns"] == 5
        assert stats["idle_count"] == 4
        assert stats["capacity_evictions"] == 1
        assert spawned[0].destroyed is True
        assert all(not p.destroyed for p in spawned[1:])
    finally:
        live_pool.close()


def test_same_key_concurrent_contention_bypasses_immediately_to_cold_oneshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(codex_app_server, "resolve_codex_executable", lambda: "codex.exe")

    turn1_entered = threading.Event()
    release_turn1 = threading.Event()
    warm_procs: list[InMemoryScriptedProcess] = []
    cold_procs: list[InMemoryScriptedProcess] = []

    def warm_gate(idx: int, proc: InMemoryScriptedProcess, msg: dict[str, Any]) -> bool:
        if idx == 1:
            req_id = msg["id"]
            tid = msg["params"]["threadId"]
            proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"turn": {"id": "turn_warm_1"}}})
            turn1_entered.set()

            def _finish_later() -> None:
                release_turn1.wait(timeout=5.0)
                proc.send(
                    {
                        "method": "item/agentMessage/delta",
                        "params": {"threadId": tid, "turnId": "turn_warm_1", "delta": "warm-turn-1-done"},
                    }
                )
                proc.send(
                    {
                        "method": "turn/completed",
                        "params": {
                            "threadId": tid,
                            "turnId": "turn_warm_1",
                            "turn": {"id": "turn_warm_1", "status": "completed"},
                        },
                    }
                )

            threading.Thread(target=_finish_later, daemon=True).start()
            return True
        return False

    pool = CodexWarmProcessPool(
        enabled=True,
        client_factory=_make_standard_scripted_factory(warm_procs, turn_Gate=warm_gate),
    )

    # Patch cold CodexAppServerClient.start to attach an independent cold scripted process
    def fake_cold_start(self: CodexAppServerClient) -> None:
        if self._process is not None:
            return

        def cold_handler(proc: InMemoryScriptedProcess, msg: dict[str, Any]) -> None:
            method = msg.get("method")
            req_id = msg.get("id")
            params = msg.get("params") or {}
            if method == "initialize":
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "thread/resume":
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"threadId": params.get("threadId")}})
            elif method == "turn/start":
                tid = params.get("threadId")
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"turn": {"id": "turn_cold_contended"}}})
                proc.send(
                    {
                        "method": "item/agentMessage/delta",
                        "params": {"threadId": tid, "turnId": "turn_cold_contended", "delta": "cold-bypass-ok"},
                    }
                )
                proc.send(
                    {
                        "method": "turn/completed",
                        "params": {
                            "threadId": tid,
                            "turnId": "turn_cold_contended",
                            "turn": {"id": "turn_cold_contended", "status": "completed"},
                        },
                    }
                )

        c_proc = InMemoryScriptedProcess(cold_handler)
        cold_procs.append(c_proc)
        self._process = c_proc  # type: ignore[assignment]
        t_out = threading.Thread(target=self._read_stdout, args=(c_proc.stdout,), daemon=True)
        t_err = threading.Thread(target=self._read_stderr, args=(c_proc.stderr,), daemon=True)
        self._stdout_thread = t_out
        self._stderr_thread = t_err
        t_out.start()
        t_err.start()

    monkeypatch.setattr(CodexAppServerClient, "start", fake_cold_start)

    ctrl_client = RecordingControlPlaneClient()
    try:
        with ThreadPoolExecutor(max_workers=2) as ex:
            fut1 = ex.submit(
                execute_job,
                _base_codex_job(ws, job_id="j-contend-1", session_id="sess-same-key", prompt="turn-1"),
                client=ctrl_client,
                worker_id="w1",
                warm_pool=pool,
            )
            assert turn1_entered.wait(timeout=3.0)

            # While fut1 holds the lease on sess-same-key, fut2 arrives with the EXACT SAME key
            t0 = time.monotonic()
            res2 = execute_job(
                _base_codex_job(ws, job_id="j-contend-2", session_id="sess-same-key", prompt="turn-2"),
                client=ctrl_client,
                worker_id="w1",
                warm_pool=pool,
            )
            elapsed2 = time.monotonic() - t0
            assert res2 == "cold-bypass-ok"
            assert elapsed2 < 1.0
            assert not fut1.done()  # Completed without waiting for Turn 1!
            assert len(cold_procs) == 1
            assert cold_procs[0].destroyed is True
            assert pool.stats()["contention_bypasses"] == 1

            release_turn1.set()
            assert fut1.result(timeout=3.0) == "warm-turn-1-done"
            assert pool.stats()["idle_count"] == 1
    finally:
        release_turn1.set()
        pool.close()


def test_mandatory_bypasses_secret_refs_secret_env_disable_warm_pool_controls_and_linux_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(codex_app_server, "resolve_codex_executable", lambda: "codex.exe")

    warm_procs: list[InMemoryScriptedProcess] = []
    cold_envs: list[dict[str, str] | None] = []
    pool = CodexWarmProcessPool(enabled=True, client_factory=_make_standard_scripted_factory(warm_procs))

    def fake_cold_start(self: CodexAppServerClient) -> None:
        cold_envs.append(dict(self._child_env) if self._child_env is not None else None)

        def cold_handler(proc: InMemoryScriptedProcess, msg: dict[str, Any]) -> None:
            method = msg.get("method")
            req_id = msg.get("id")
            params = msg.get("params") or {}
            if method == "initialize":
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "thread/resume":
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"threadId": params.get("threadId")}})
            elif method == "turn/start":
                tid = params.get("threadId")
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"turn": {"id": "turn_cold"}}})
                proc.send(
                    {
                        "method": "item/agentMessage/delta",
                        "params": {"threadId": tid, "turnId": "turn_cold", "delta": "cold-ok"},
                    }
                )
                proc.send(
                    {
                        "method": "turn/completed",
                        "params": {"threadId": tid, "turnId": "turn_cold", "turn": {"id": "turn_cold", "status": "completed"}},
                    }
                )

        c_proc = InMemoryScriptedProcess(cold_handler)
        self._process = c_proc  # type: ignore[assignment]
        t_out = threading.Thread(target=self._read_stdout, args=(c_proc.stdout,), daemon=True)
        t_err = threading.Thread(target=self._read_stderr, args=(c_proc.stderr,), daemon=True)
        self._stdout_thread = t_out
        self._stderr_thread = t_err
        t_out.start()
        t_err.start()

    monkeypatch.setattr(CodexAppServerClient, "start", fake_cold_start)

    try:
        # 1a. secret_refs non-empty declaration even when resolved dict is empty (whitespace ref -> {}!)
        ctrl_empty = RecordingControlPlaneClient(resolved_secrets={})
        res_empty_ref = execute_job(
            _base_codex_job(ws, job_id="j-secref-empty", extra_controls={"secret_refs": ["   "]}),
            client=ctrl_empty,
            worker_id="w1",
            warm_pool=pool,
        )
        assert res_empty_ref == "cold-ok"
        assert pool.stats()["spawns"] == 0
        # Also verify direct run_codex_turn with secret_refs=["API_TOKEN"] + secret_env={} bypasses!
        res_decl_only = run_codex_turn(
            _base_codex_job(ws, job_id="j-secref-decl", extra_controls={"secret_refs": ["API_TOKEN"]}),
            collaboration_mode="default",
            client=ctrl_empty,
            worker_id="w1",
            timeout_seconds=30,
            warm_pool=pool,
            secret_env={},
        )
        assert res_decl_only == "cold-ok"
        assert pool.stats()["spawns"] == 0

        # 1b. secret_env non-empty (both via execute_job and direct secret_env without secret_refs)
        ctrl_sec = RecordingControlPlaneClient(resolved_secrets={"MY_CUSTOM_TOKEN": "super-secret-val"})
        res_sec = execute_job(
            _base_codex_job(ws, job_id="j-secenv-1", extra_controls={"secret_refs": ["MY_CUSTOM_TOKEN"]}),
            client=ctrl_sec,
            worker_id="w1",
            warm_pool=pool,
        )
        assert res_sec == "cold-ok"
        assert pool.stats()["spawns"] == 0
        assert cold_envs[-1] is not None and cold_envs[-1].get("MY_CUSTOM_TOKEN") == "super-secret-val"

        res_sec_direct = run_codex_turn(
            _base_codex_job(ws, job_id="j-secenv-2"),
            collaboration_mode="default",
            client=ctrl_empty,
            worker_id="w1",
            timeout_seconds=30,
            warm_pool=pool,
            secret_env={"DIRECT_SECRET": "val"},
        )
        assert res_sec_direct == "cold-ok"
        assert pool.stats()["spawns"] == 0

        # 1c. disable_warm_pool truthy
        res_disabled = execute_job(
            _base_codex_job(ws, job_id="j-disable-wp", extra_controls={"disable_warm_pool": True}),
            client=ctrl_empty,
            worker_id="w1",
            warm_pool=pool,
        )
        assert res_disabled == "cold-ok"
        assert pool.stats()["spawns"] == 0

        # 1d. Unspecified sandbox_mode or approval_policy bypasses warm pool
        res_unspec = execute_job(
            _base_codex_job(ws, job_id="j-unspec", sandbox_mode=None, approval_mode=None),
            client=ctrl_empty,
            worker_id="w1",
            warm_pool=pool,
        )
        assert res_unspec == "cold-ok"
        assert pool.stats()["spawns"] == 0

        # 1e. Linux cgroup pre-exec gate: when Linux cgroup containment is unavailable, bypass to cold
        os_pool = CodexWarmProcessPool(enabled=True)  # requires_os_containment == True
        try:
            with monkeypatch.context() as mp:
                mp.setattr(codex_warm_pool, "_host_os_name", lambda: "posix")
                mp.setattr(codex_warm_pool, "_host_platform", lambda: "linux")
                mp.setattr(codex_warm_pool, "linux_containment_available", lambda: False)
                cand_linux, reason_linux = evaluate_warm_pool_candidate(
                    _base_codex_job(ws),
                    worker_id="w1",
                    warm_pool=os_pool,
                    executable="codex",
                )
                assert cand_linux is None
                assert reason_linux == "containment_unavailable"
        finally:
            os_pool.close()
    finally:
        pool.close()


def test_ttl_eviction_and_sixteen_turn_max_eviction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(codex_app_server, "resolve_codex_executable", lambda: "codex.exe")

    # 1. Exact 16-turn eviction
    procs_16: list[InMemoryScriptedProcess] = []
    pool_16 = CodexWarmProcessPool(
        enabled=True,
        max_turns_per_process=16,
        client_factory=_make_standard_scripted_factory(procs_16),
    )
    ctrl = RecordingControlPlaneClient()
    try:
        for turn_no in range(1, 16):
            execute_job(
                _base_codex_job(ws, job_id=f"j-t{turn_no}", prompt=f"msg-{turn_no}"),
                client=ctrl,
                worker_id="w1",
                warm_pool=pool_16,
            )
            assert len(procs_16) == 1
            assert procs_16[0].destroyed is False
            assert pool_16.stats()["idle_count"] == 1

        # 16th turn succeeds, then immediately evicts & destroys process #1 on return!
        res_16 = execute_job(
            _base_codex_job(ws, job_id="j-t16", prompt="msg-16"),
            client=ctrl,
            worker_id="w1",
            warm_pool=pool_16,
        )
        assert "msg-16" in res_16
        stats_after_16 = pool_16.stats()
        assert stats_after_16["spawns"] == 1
        assert stats_after_16["warm_hits"] == 15
        assert stats_after_16["max_turns_evictions"] == 1
        assert stats_after_16["idle_count"] == 0
        assert procs_16[0].destroyed is True

        # 17th turn spawns fresh process #2
        res_17 = execute_job(
            _base_codex_job(ws, job_id="j-t17", prompt="msg-17"),
            client=ctrl,
            worker_id="w1",
            warm_pool=pool_16,
        )
        assert "msg-17" in res_17
        assert len(procs_16) == 2
        assert pool_16.stats()["spawns"] == 2
        assert pool_16.stats()["idle_count"] == 1
    finally:
        pool_16.close()

    # 2. Idle TTL eviction (both fake clock and real quiet background reaper!)
    now_val = [1000.0]
    procs_ttl: list[InMemoryScriptedProcess] = []
    pool_ttl = CodexWarmProcessPool(
        enabled=True,
        idle_ttl_seconds=300.0,
        clock=lambda: now_val[0],
        client_factory=_make_standard_scripted_factory(procs_ttl),
    )
    try:
        execute_job(_base_codex_job(ws, job_id="j-ttl-1"), client=ctrl, worker_id="w1", warm_pool=pool_ttl)
        assert pool_ttl.stats()["idle_count"] == 1
        now_val[0] += 299.9
        assert pool_ttl.stats()["idle_count"] == 1
        assert procs_ttl[0].destroyed is False

        now_val[0] += 0.2  # 300.1s >= 300.0s
        assert pool_ttl.stats()["idle_count"] == 0
        assert pool_ttl.stats()["ttl_evictions"] == 1
        assert procs_ttl[0].destroyed is True
    finally:
        pool_ttl.close()

    # Real quiet reaper test
    procs_quiet: list[InMemoryScriptedProcess] = []
    pool_quiet = CodexWarmProcessPool(
        enabled=True,
        idle_ttl_seconds=0.12,
        client_factory=_make_standard_scripted_factory(procs_quiet),
    )
    try:
        execute_job(_base_codex_job(ws, job_id="j-quiet-1"), client=ctrl, worker_id="w1", warm_pool=pool_quiet)
        assert procs_quiet[0].destroyed is False
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not procs_quiet[0].destroyed:
            time.sleep(0.03)
        assert procs_quiet[0].destroyed is True
        assert pool_quiet.stats()["ttl_evictions"] == 1
    finally:
        pool_quiet.close()


def test_auth_fp_rotation_evicts_both_on_borrow_and_on_return(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    auth_file = codex_home / "auth.json"
    auth_file.write_text('{"access_token":"tok-initial-111"}', encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(codex_app_server, "resolve_codex_executable", lambda: "codex.exe")

    procs: list[InMemoryScriptedProcess] = []
    mutate_mid_turn = [False]

    def gate(idx: int, _proc: InMemoryScriptedProcess, _msg: dict[str, Any]) -> bool:
        if mutate_mid_turn[0]:
            # Rotate credentials while lease is actively executing!
            auth_file.write_text(f'{{"access_token":"tok-midturn-{idx}"}}', encoding="utf-8")
        return False

    pool = CodexWarmProcessPool(
        enabled=True,
        client_factory=_make_standard_scripted_factory(procs, turn_Gate=gate),
    )
    ctrl = RecordingControlPlaneClient()
    try:
        # Turn 1 pools P0 with auth_fp_1
        execute_job(_base_codex_job(ws, job_id="j-auth-1"), client=ctrl, worker_id="w1", warm_pool=pool)
        assert len(procs) == 1
        assert pool.stats()["idle_count"] == 1
        assert procs[0].destroyed is False

        # Case A: Rotate auth.json while P0 is idle -> Turn 2 evicts & destroys P0 on borrow!
        fp_before = compute_codex_auth_fingerprint()
        auth_file.write_text('{"access_token":"tok-rotated-222"}', encoding="utf-8")
        fp_after = compute_codex_auth_fingerprint()
        assert fp_after != fp_before

        execute_job(_base_codex_job(ws, job_id="j-auth-2"), client=ctrl, worker_id="w1", warm_pool=pool)
        assert procs[0].destroyed is True
        assert len(procs) == 2
        assert pool.stats()["auth_mismatch_evictions"] == 1
        assert pool.stats()["idle_count"] == 1

        # Case B: Rotate auth.json MID-TURN -> release() detects auth_fp mismatch on return & destroys P1!
        mutate_mid_turn[0] = True
        execute_job(_base_codex_job(ws, job_id="j-auth-3"), client=ctrl, worker_id="w1", warm_pool=pool)
        assert procs[1].destroyed is True
        assert pool.stats()["auth_mismatch_evictions"] == 2
        assert pool.stats()["idle_count"] == 0
    finally:
        pool.close()


def test_thread_resume_id_mismatch_kills_warm_process_before_turn_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(codex_app_server, "resolve_codex_executable", lambda: "codex.exe")

    procs: list[InMemoryScriptedProcess] = []
    return_wrong_resume = [False]
    turn_start_calls = [0]

    def factory(_cand: CodexWarmPoolCandidate) -> CodexAppServerClient:
        def handler(proc: InMemoryScriptedProcess, msg: dict[str, Any]) -> None:
            method = msg.get("method")
            req_id = msg.get("id")
            params = msg.get("params") or {}
            if method == "initialize":
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "thread/resume":
                returned_tid = "hijacked-other-thread" if return_wrong_resume[0] else params.get("threadId")
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"threadId": returned_tid}})
            elif method == "turn/start":
                turn_start_calls[0] += 1
                tid = params.get("threadId")
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"turn": {"id": "turn_1"}}})
                proc.send(
                    {
                        "method": "turn/completed",
                        "params": {"threadId": tid, "turnId": "turn_1", "turn": {"id": "turn_1", "status": "completed"}},
                    }
                )

        proc = InMemoryScriptedProcess(handler)
        procs.append(proc)
        client = _attach_scripted_process(proc)
        client.initialize()
        return client

    pool = CodexWarmProcessPool(enabled=True, client_factory=factory)
    ctrl = RecordingControlPlaneClient()
    try:
        execute_job(_base_codex_job(ws, job_id="j-res-1", session_id="sess-expected"), client=ctrl, worker_id="w1", warm_pool=pool)
        assert turn_start_calls[0] == 1
        assert pool.stats()["idle_count"] == 1

        # Next turn: warm process returns mismatched threadId on thread/resume -> killed BEFORE turn/start!
        return_wrong_resume[0] = True
        with pytest.raises(CodexWarmPoolIsolationError, match="thread/resume thread_id mismatch"):
            execute_job(
                _base_codex_job(ws, job_id="j-res-2", session_id="sess-expected"),
                client=ctrl,
                worker_id="w1",
                warm_pool=pool,
            )
        assert turn_start_calls[0] == 1  # Zero new turn/start dispatched!
        assert procs[0].destroyed is True
        assert pool.stats()["idle_count"] == 0
    finally:
        pool.close()


def test_interleaved_legitimate_early_approval_buffered_before_turn_start_succeeds_without_deadlock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(codex_app_server, "resolve_codex_executable", lambda: "codex.exe")

    procs: list[InMemoryScriptedProcess] = []
    permission_count_at_turn_start_reply: list[int] = []
    ctrl = RecordingControlPlaneClient(state_dir=tmp_path / "rt-state", auto_approve_immediately=True)

    def factory(_cand: CodexWarmPoolCandidate) -> CodexAppServerClient:
        turn_idx = [0]

        def handler(proc: InMemoryScriptedProcess, msg: dict[str, Any]) -> None:
            method = msg.get("method")
            req_id = msg.get("id")
            params = msg.get("params") or {}
            if method == "initialize":
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {}})
                return
            if method == "thread/resume":
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"threadId": params.get("threadId")}})
                return
            if method == "turn/start":
                turn_idx[0] += 1
                tid = params.get("threadId")
                if turn_idx[0] == 1:
                    proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"turn": {"id": "turn_1"}}})
                    proc.send(
                        {
                            "method": "item/agentMessage/delta",
                            "params": {"threadId": tid, "turnId": "turn_1", "delta": "turn1-ok"},
                        }
                    )
                    proc.send(
                        {
                            "method": "turn/completed",
                            "params": {"threadId": tid, "turnId": "turn_1", "turn": {"id": "turn_1", "status": "completed"}},
                        }
                    )
                    return

                # Turn 2: emit early approval + early delta BEFORE sending turn/start response!
                proc.send(
                    {
                        "jsonrpc": "2.0",
                        "id": 701,
                        "method": "item/commandExecution/requestApproval",
                        "params": {
                            "threadId": tid,
                            "turnId": "turn_2",
                            "approvalId": "appr-early-legit",
                            "callId": "call-early-1",
                            "command": ["pytest", "-q"],
                            "reason": "Run unit tests",
                        },
                    }
                )
                proc.send(
                    {
                        "method": "item/agentMessage/delta",
                        "params": {"threadId": tid, "turnId": "turn_2", "delta": "before-approval:"},
                    }
                )

                def _send_turn_start_response_shortly() -> None:
                    time.sleep(0.05)
                    # Before turn/start response arrives, client.request_permission MUST still be 0!
                    permission_count_at_turn_start_reply.append(len(ctrl.permission_requests))
                    proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"turn": {"id": "turn_2"}}})

                threading.Thread(target=_send_turn_start_response_shortly, daemon=True).start()
                return

            # Server receives approval response for id == 701!
            if req_id == 701 and "result" in msg:
                decision = (msg.get("result") or {}).get("decision")
                proc.send(
                    {
                        "method": "item/agentMessage/delta",
                        "params": {"threadId": "sess-interleaved", "turnId": "turn_2", "delta": f"after-{decision}"},
                    }
                )
                proc.send(
                    {
                        "method": "turn/completed",
                        "params": {
                            "threadId": "sess-interleaved",
                            "turnId": "turn_2",
                            "turn": {"id": "turn_2", "status": "completed"},
                        },
                    }
                )

        proc = InMemoryScriptedProcess(handler)
        procs.append(proc)
        client = _attach_scripted_process(proc)
        client.initialize()
        return client

    pool = CodexWarmProcessPool(enabled=True, client_factory=factory)
    try:
        r1 = execute_job(
            _base_codex_job(ws, job_id="j-il-1", session_id="sess-interleaved", prompt="first"),
            client=ctrl,
            worker_id="w1",
            warm_pool=pool,
        )
        assert r1 == "turn1-ok"
        assert len(ctrl.permission_requests) == 0

        r2 = execute_job(
            _base_codex_job(ws, job_id="j-il-2", session_id="sess-interleaved", prompt="second"),
            client=ctrl,
            worker_id="w1",
            warm_pool=pool,
        )
        assert r2 == "before-approval:after-approved"
        assert permission_count_at_turn_start_reply == [0]  # Strictly 0 before actual_turn_id confirmed!
        assert len(ctrl.permission_requests) == 1
        assert pool.stats()["warm_hits"] == 1
        assert pool.stats()["idle_count"] == 1
        assert procs[0].destroyed is False
    finally:
        pool.close()


@pytest.mark.parametrize(
    "rogue_scenario",
    [
        "prior_turn_1_approval",
        "untagged_missing_thread_id",
        "untagged_missing_turn_id",
        "untagged_user_input_missing_both",
        "cross_thread_early_approval",
        "buffered_turn_x_mismatch_actual_turn_id",
        "buffered_early_approval_turn_start_timeout",
        "buffered_early_approval_empty_actual_turn_id",
    ],
)
def test_all_rogue_early_approval_cases_fail_closed_with_zero_permission_side_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rogue_scenario: str,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(codex_app_server, "resolve_codex_executable", lambda: "codex.exe")

    procs: list[InMemoryScriptedProcess] = []
    ctrl = RecordingControlPlaneClient(state_dir=tmp_path / f"rt-{rogue_scenario}", auto_approve_immediately=True)

    def factory(_cand: CodexWarmPoolCandidate) -> CodexAppServerClient:
        turn_idx = [0]

        def handler(proc: InMemoryScriptedProcess, msg: dict[str, Any]) -> None:
            method = msg.get("method")
            req_id = msg.get("id")
            params = msg.get("params") or {}
            if method == "initialize":
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {}})
                return
            if method == "thread/resume":
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"threadId": params.get("threadId")}})
                return
            if method == "turn/start":
                turn_idx[0] += 1
                tid = params.get("threadId")
                if turn_idx[0] == 1:
                    proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"turn": {"id": "turn_1"}}})
                    proc.send(
                        {
                            "method": "turn/completed",
                            "params": {"threadId": tid, "turnId": "turn_1", "turn": {"id": "turn_1", "status": "completed"}},
                        }
                    )
                    return

                # Turn 2 on reused warm process (known_past_turn_ids == {"turn_1"})
                if rogue_scenario == "prior_turn_1_approval":
                    proc.send(
                        {
                            "jsonrpc": "2.0",
                            "id": 801,
                            "method": "item/commandExecution/requestApproval",
                            "params": {"threadId": tid, "turnId": "turn_1", "command": ["rm", "-rf"]},
                        }
                    )
                    proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"turn": {"id": "turn_2"}}})
                elif rogue_scenario == "untagged_missing_thread_id":
                    proc.send(
                        {
                            "jsonrpc": "2.0",
                            "id": 802,
                            "method": "item/commandExecution/requestApproval",
                            "params": {"turnId": "turn_2", "command": ["whoami"]},
                        }
                    )
                elif rogue_scenario == "untagged_missing_turn_id":
                    proc.send(
                        {
                            "jsonrpc": "2.0",
                            "id": 803,
                            "method": "item/fileChange/requestApproval",
                            "params": {"threadId": tid, "reason": "patch"},
                        }
                    )
                elif rogue_scenario == "untagged_user_input_missing_both":
                    proc.send(
                        {
                            "jsonrpc": "2.0",
                            "id": 804,
                            "method": "item/tool/requestUserInput",
                            "params": {"questions": [{"id": "q1", "question": "secret?", "options": [{"label": "a"}]}]},
                        }
                    )
                elif rogue_scenario == "cross_thread_early_approval":
                    proc.send(
                        {
                            "jsonrpc": "2.0",
                            "id": 805,
                            "method": "item/commandExecution/requestApproval",
                            "params": {"threadId": "foreign-thread-99", "turnId": "turn_2", "command": ["ls"]},
                        }
                    )
                elif rogue_scenario == "buffered_turn_x_mismatch_actual_turn_id":
                    proc.send(
                        {
                            "jsonrpc": "2.0",
                            "id": 806,
                            "method": "item/commandExecution/requestApproval",
                            "params": {"threadId": tid, "turnId": "turn_rogue_x", "command": ["curl"]},
                        }
                    )
                    proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"turn": {"id": "turn_2"}}})
                elif rogue_scenario == "buffered_early_approval_turn_start_timeout":
                    proc.send(
                        {
                            "jsonrpc": "2.0",
                            "id": 807,
                            "method": "item/commandExecution/requestApproval",
                            "params": {"threadId": tid, "turnId": "turn_2", "command": ["hang"]},
                        }
                    )
                    # Intentionally never send id == req_id turn/start response!
                elif rogue_scenario == "buffered_early_approval_empty_actual_turn_id":
                    proc.send(
                        {
                            "jsonrpc": "2.0",
                            "id": 808,
                            "method": "item/commandExecution/requestApproval",
                            "params": {"threadId": tid, "turnId": "turn_2", "command": ["empty"]},
                        }
                    )
                    proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"turn": {}}})

        proc = InMemoryScriptedProcess(handler)
        procs.append(proc)
        client = _attach_scripted_process(proc, early_correlation_window_seconds=0.2)
        client.initialize()
        return client

    pool = CodexWarmProcessPool(enabled=True, client_factory=factory)
    try:
        # Turn 1 succeeds and populates known_past_turn_ids = {"turn_1"}
        execute_job(
            _base_codex_job(ws, job_id="j-rogue-1", session_id="sess-rogue"),
            client=ctrl,
            worker_id="w1",
            warm_pool=pool,
        )
        ctrl.runtime_events.clear()
        assert len(ctrl.permission_requests) == 0

        # Turn 2 injects rogue early approval -> MUST fail closed with 0 permission requests!
        with pytest.raises(CodexWarmPoolIsolationError):
            execute_job(
                _base_codex_job(ws, job_id="j-rogue-2", session_id="sess-rogue"),
                client=ctrl,
                worker_id="w1",
                warm_pool=pool,
            )

        assert len(ctrl.permission_requests) == 0
        assert len(ctrl.runtime_events) == 0
        assert procs[0].destroyed is True
        assert pool.stats()["idle_count"] == 0
    finally:
        pool.close()


@pytest.mark.parametrize(
    ("mode_kind", "simulated_failure"),
    [
        ("default", "timeout"),
        ("default", "capacity_error_after_write"),
        ("default", "active_writer_error_after_write"),
        ("plan", "disconnect_error_after_write"),
        ("plan", "timeout"),
    ],
)
def test_lost_turn_start_response_after_write_blocks_all_retries_and_cli_fallbacks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode_kind: str,
    simulated_failure: str,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(codex_app_server, "resolve_codex_executable", lambda: "codex.exe")

    turn_submissions = [0]
    fallback_calls = [0]

    monkeypatch.setattr(
        executor,
        "run_codex_owner_turn",
        lambda *a, **kw: (fallback_calls.__setitem__(0, fallback_calls[0] + 1), "OWNER")[1],
    )
    monkeypatch.setattr(
        executor,
        "_execute_session_input_cli",
        lambda *a, **kw: (fallback_calls.__setitem__(0, fallback_calls[0] + 1), "CLI")[1],
    )
    monkeypatch.setattr(
        executor,
        "_execute_codex_native_plan_cli_fallback",
        lambda *a, **kw: (fallback_calls.__setitem__(0, fallback_calls[0] + 1), "PLAN_CLI")[1],
    )
    monkeypatch.setattr(
        executor,
        "_run_backend_command",
        lambda *a, **kw: (fallback_calls.__setitem__(0, fallback_calls[0] + 1), "RAW_CLI")[1],
    )

    procs: list[InMemoryScriptedProcess] = []

    def factory(_cand: CodexWarmPoolCandidate) -> CodexAppServerClient:
        def handler(proc: InMemoryScriptedProcess, msg: dict[str, Any]) -> None:
            method = msg.get("method")
            req_id = msg.get("id")
            params = msg.get("params") or {}
            if method == "initialize":
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "thread/resume":
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"threadId": params.get("threadId")}})
            elif method == "turn/start":
                turn_submissions[0] += 1
                if simulated_failure == "timeout":
                    return  # Drop turn/start response until timeout!
                if simulated_failure == "capacity_error_after_write":
                    proc.send(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32000, "message": "Selected model is at capacity. Please try a different model."},
                        }
                    )
                elif simulated_failure == "active_writer_error_after_write":
                    # Even if error text mimics active writer or codex app-server failure AFTER write!
                    proc.send(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32600, "message": "codex app-server thread/resume failed: already has an active writer"},
                        }
                    )
                elif simulated_failure == "disconnect_error_after_write":
                    proc.kill()

        proc = InMemoryScriptedProcess(handler)
        procs.append(proc)
        client = _attach_scripted_process(proc)
        client.initialize()
        return client

    monkeypatch.setattr(executor, "_job_timeout_seconds", lambda _payload: 1)
    pool = CodexWarmProcessPool(enabled=True, client_factory=factory)
    ctrl = RecordingControlPlaneClient()
    try:
        if mode_kind == "default":
            job = _base_codex_job(ws, job_id="j-noreplay-def", native_turn_mode="default")
        else:
            job = _base_codex_job(
                ws,
                job_id="j-noreplay-plan",
                native_turn_mode="",
                reply_mode="plan",
                native_plan_mode=True,
            )

        with pytest.raises((TimeoutError, RuntimeError)):
            execute_job(job, client=ctrl, worker_id="w1", warm_pool=pool)

        assert turn_submissions[0] == 1
        assert fallback_calls[0] == 0
        assert procs[0].destroyed is True
        assert pool.stats()["idle_count"] == 0
    finally:
        pool.close()


@pytest.mark.parametrize("approval_kind", ["command_approval", "user_input"])
@pytest.mark.parametrize("cancel_trigger", ["event_set", "pool_close"])
def test_cancellation_during_both_approval_wait_loops_and_late_return_after_pool_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    approval_kind: str,
    cancel_trigger: str,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(codex_app_server, "resolve_codex_executable", lambda: "codex.exe")

    procs: list[InMemoryScriptedProcess] = []
    ctrl = RecordingControlPlaneClient(auto_approve_immediately=False)

    def factory(_cand: CodexWarmPoolCandidate) -> CodexAppServerClient:
        def handler(proc: InMemoryScriptedProcess, msg: dict[str, Any]) -> None:
            method = msg.get("method")
            req_id = msg.get("id")
            params = msg.get("params") or {}
            if method == "initialize":
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "thread/resume":
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"threadId": params.get("threadId")}})
            elif method == "turn/start":
                tid = params.get("threadId")
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"turn": {"id": "turn_wait_1"}}})
                if approval_kind == "command_approval":
                    proc.send(
                        {
                            "jsonrpc": "2.0",
                            "id": 901,
                            "method": "item/commandExecution/requestApproval",
                            "params": {"threadId": tid, "turnId": "turn_wait_1", "command": ["git", "push"]},
                        }
                    )
                else:
                    proc.send(
                        {
                            "jsonrpc": "2.0",
                            "id": 902,
                            "method": "item/tool/requestUserInput",
                            "params": {
                                "threadId": tid,
                                "turnId": "turn_wait_1",
                                "itemId": "item-u1",
                                "questions": [{"id": "q1", "question": "Continue?", "options": [{"label": "Yes"}]}],
                            },
                        }
                    )

        proc = InMemoryScriptedProcess(handler)
        procs.append(proc)
        client = _attach_scripted_process(proc)
        client.initialize()
        return client

    pool = CodexWarmProcessPool(enabled=True, client_factory=factory)
    cancel_event = threading.Event()
    try:
        with ThreadPoolExecutor(max_workers=1) as ex:
            fut = ex.submit(
                execute_job,
                _base_codex_job(ws, job_id="j-cancel-wait", timeout_seconds=60),
                client=ctrl,
                worker_id="w1",
                cancellation_event=cancel_event if cancel_trigger == "event_set" else None,
                warm_pool=pool,
            )
            assert ctrl.permission_requested_event.wait(timeout=3.0)
            t0 = time.monotonic()
            if cancel_trigger == "event_set":
                cancel_event.set()
            else:
                pool.close()
            with pytest.raises(WorkExecutionCancelled):
                fut.result(timeout=2.0)
            assert (time.monotonic() - t0) < 1.0
            assert procs[0].destroyed is True
            assert pool.stats()["idle_count"] == 0
    finally:
        pool.close()

    # Explicitly verify late return after pool.close() immediately destroys the process!
    late_procs: list[InMemoryScriptedProcess] = []
    late_pool = CodexWarmProcessPool(enabled=True, client_factory=_make_standard_scripted_factory(late_procs))
    cand, _ = evaluate_warm_pool_candidate(
        _base_codex_job(ws, session_id="sess-late"),
        worker_id="w1",
        warm_pool=late_pool,
        executable="codex.exe",
    )
    assert cand is not None
    lease = late_pool.borrow(cand)
    assert lease is not None
    late_pool.close()
    kept = late_pool.release(lease, clean=True, completed_turn_id="turn_late_1")
    assert kept is False
    assert late_procs[0].destroyed is True
    assert late_pool.stats()["idle_count"] == 0
    assert late_pool.stats()["late_return_destroys"] >= 1


@pytest.mark.skipif(os.name != "nt", reason="Win32 dual-handle Job Object tests run on Windows")
def test_win32_suspended_dual_handle_assign_and_resume_failure_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = tmp_path / "should_never_exist.txt"
    child_code = f"from pathlib import Path; Path({str(marker)!r}).write_text('ran'); import time; time.sleep(30)"

    # 1. AssignProcessToJobObject failure while suspended -> TerminateProcess BEFORE 1st instruction!
    observed_pids: list[int] = []
    orig_create = codex_warm_pool._get_win32_kernel

    monkeypatch.setattr(codex_warm_pool, "_win32_assign_process_to_job", lambda _k, _j, _p: False)
    with pytest.raises(OSError, match="AssignProcessToJobObject failed"):
        spawn_contained_app_server_process([sys.executable, "-c", child_code], cwd=str(tmp_path))
    assert not marker.exists()

    # 2. ResumeThread failure (returns 0xFFFFFFFF) -> TerminateJobObject BEFORE 1st instruction!
    monkeypatch.undo()
    import _winapi

    real_cp = _winapi.CreateProcess

    def tracking_cp(*args: Any, **kwargs: Any) -> Any:
        hp, ht, pid, tid = real_cp(*args, **kwargs)
        observed_pids.append(int(pid))
        return hp, ht, pid, tid

    monkeypatch.setattr(_winapi, "CreateProcess", tracking_cp)
    monkeypatch.setattr(codex_warm_pool, "_win32_resume_thread", lambda _k, _ht: 0xFFFFFFFF)
    with pytest.raises(RuntimeError, match="ResumeThread failed"):
        spawn_contained_app_server_process([sys.executable, "-c", child_code], cwd=str(tmp_path))

    assert len(observed_pids) == 1
    assert not marker.exists()
    assert _is_pid_alive(observed_pids[0]) is False
    assert callable(orig_create)


def test_first_instruction_grandchild_spawn_and_parent_exits_first_zero_survivors(
    tmp_path: Path,
) -> None:
    if os.name != "nt" and not codex_warm_pool.warm_pool_containment_supported():
        pytest.skip("OS containment unavailable on this non-Windows runner")

    pids_file = tmp_path / "spawned_pids.json"
    # Very first statement in child immediately spawns a long-running grandchild inheriting pipes,
    # writes both PIDs, and the parent child exits immediately via os._exit(0) while grandchild lives!
    child_script = tmp_path / "first_inst_escape.py"
    child_script.write_text(
        textwrap.dedent(
            f"""\
            import subprocess, sys, os, json
            grandchild = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(120)"],
            )
            with open({str(pids_file)!r}, "w", encoding="utf-8") as fh:
                json.dump({{"child_pid": os.getpid(), "grandchild_pid": grandchild.pid}}, fh)
                fh.flush()
            os._exit(0)
            """
        ),
        encoding="utf-8",
    )

    client = CodexAppServerClient(
        executable=sys.executable,
        launched_argv=[sys.executable, "-u", str(child_script)],
        use_contained_process=True,
        cwd=str(tmp_path),
    )
    client.start()
    stdout_reader = client._stdout_thread
    stderr_reader = client._stderr_thread
    assert stdout_reader is not None and stderr_reader is not None

    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not pids_file.is_file():
            time.sleep(0.02)
        assert pids_file.is_file(), "Child did not write grandchild PID file"
        recorded = json.loads(pids_file.read_text(encoding="utf-8"))
        child_pid = int(recorded["child_pid"])
        grandchild_pid = int(recorded["grandchild_pid"])

        # Wait until parent child has exited while grandchild is STILL alive holding inherited pipes!
        wait_parent_exit = time.monotonic() + 5.0
        while time.monotonic() < wait_parent_exit and _is_pid_alive(child_pid):
            time.sleep(0.02)
        assert _is_pid_alive(child_pid) is False
        assert _is_pid_alive(grandchild_pid) is True

        # Now destroy via client.force_kill() -> Job Object / cgroup kills surviving grandchild,
        # pipes hit EOF, and reader threads join cleanly!
        client.force_kill()

        wait_dead = time.monotonic() + 3.0
        while time.monotonic() < wait_dead and (
            _is_pid_alive(child_pid) or _is_pid_alive(grandchild_pid)
        ):
            time.sleep(0.02)

        surviving_pids = [
            pid for pid in (child_pid, grandchild_pid) if _is_pid_alive(pid)
        ]
        assert surviving_pids == []
        assert not stdout_reader.is_alive()
        assert not stderr_reader.is_alive()
    finally:
        client.force_kill()


def test_real_subprocess_warm_pool_reuse_and_latency_speedup_vs_cold_spawn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.name != "nt" and not codex_warm_pool.warm_pool_containment_supported():
        pytest.skip("OS containment unavailable on this non-Windows runner")

    ws = tmp_path / "bench-ws"
    ws.mkdir()

    # Real stdio JSON-RPC mock Codex app-server executable script:
    # Cold process startup pays realistic initialization overhead (~120ms); warm turns respond in ~2ms!
    mock_server_script = tmp_path / "mock_codex_app_server.py"
    mock_server_script.write_text(
        textwrap.dedent(
            """\
            import json, os, sys, time
            time.sleep(0.12)  # Cold process binary boot + runtime init overhead
            turn_n = 0
            for raw in sys.stdin:
                line = raw.strip()
                if not line:
                    continue
                msg = json.loads(line)
                method = msg.get("method")
                req_id = msg.get("id")
                params = msg.get("params") or {}
                if method == "initialize":
                    out = {"jsonrpc": "2.0", "id": req_id, "result": {"pid": os.getpid()}}
                    sys.stdout.write(json.dumps(out) + "\\n")
                    sys.stdout.flush()
                elif method == "thread/resume":
                    out = {"jsonrpc": "2.0", "id": req_id, "result": {"threadId": params.get("threadId")}}
                    sys.stdout.write(json.dumps(out) + "\\n")
                    sys.stdout.flush()
                elif method == "turn/start":
                    turn_n += 1
                    tid = params.get("threadId")
                    turn_id = f"real_turn_{os.getpid()}_{turn_n}"
                    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"turn": {"id": turn_id}}}) + "\\n")
                    sys.stdout.write(json.dumps({
                        "method": "item/agentMessage/delta",
                        "params": {"threadId": tid, "turnId": turn_id, "delta": f"pid={os.getpid()}:n={turn_n}"}
                    }) + "\\n")
                    sys.stdout.write(json.dumps({
                        "method": "turn/completed",
                        "params": {"threadId": tid, "turnId": turn_id, "turn": {"id": turn_id, "status": "completed"}}
                    }) + "\\n")
                    sys.stdout.flush()
            """
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(codex_app_server, "resolve_codex_executable", lambda: sys.executable)
    monkeypatch.setattr(
        codex_warm_pool,
        "resolve_windows_shim_command",
        lambda _exe: [sys.executable, "-u", str(mock_server_script), "--shim"],
    )
    monkeypatch.setattr(
        codex_app_server,
        "resolve_windows_shim_command",
        lambda _exe: [sys.executable, "-u", str(mock_server_script), "--shim"],
    )

    ctrl = RecordingControlPlaneClient()

    # 1. Measure 5 cold turns (warm_pool disabled)
    cold_pool = CodexWarmProcessPool(enabled=False)
    cold_latencies: list[float] = []
    cold_pids: set[str] = set()
    for i in range(5):
        t0 = time.perf_counter()
        out = execute_job(
            _base_codex_job(ws, job_id=f"j-cold-{i}", session_id="sess-bench", prompt=f"q-{i}"),
            client=ctrl,
            worker_id="w-bench",
            warm_pool=cold_pool,
        )
        cold_latencies.append(time.perf_counter() - t0)
        cold_pids.add(out.split(":")[0])
    assert len(cold_pids) == 5

    # 2. Measure 1st warm-pool seed turn + 5 warm-hit turns
    warm_pool = CodexWarmProcessPool(enabled=True)
    warm_hit_latencies: list[float] = []
    warm_pids: set[str] = set()
    warm_proc_pid = 0
    try:
        seed_out = execute_job(
            _base_codex_job(ws, job_id="j-warm-seed", session_id="sess-bench", prompt="seed"),
            client=ctrl,
            worker_id="w-bench",
            warm_pool=warm_pool,
        )
        warm_pids.add(seed_out.split(":")[0])
        warm_proc_pid = int(seed_out.split(":")[0].split("=")[1])
        assert _is_pid_alive(warm_proc_pid) is True

        for i in range(5):
            t0 = time.perf_counter()
            out = execute_job(
                _base_codex_job(ws, job_id=f"j-warm-{i}", session_id="sess-bench", prompt=f"q-{i}"),
                client=ctrl,
                worker_id="w-bench",
                warm_pool=warm_pool,
            )
            warm_hit_latencies.append(time.perf_counter() - t0)
            warm_pids.add(out.split(":")[0])

        stats = warm_pool.stats()
        assert stats["spawns"] == 1
        assert stats["warm_hits"] == 5
        assert len(warm_pids) == 1  # Exact same warm OS process reused across all 6 turns!

        cold_median = statistics.median(cold_latencies)
        warm_median = statistics.median(warm_hit_latencies)
        assert warm_median < cold_median * 0.5, (
            f"Expected warm median ({warm_median:.4f}s) < 50% of cold median ({cold_median:.4f}s)"
        )
    finally:
        warm_pool.close()

    # Verify closing warm_pool reaps the pooled OS process cleanly
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and _is_pid_alive(warm_proc_pid):
        time.sleep(0.02)
    assert _is_pid_alive(warm_proc_pid) is False


def test_clean_return_gate_rejects_leftover_stdout_or_backlog_messages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(codex_app_server, "resolve_codex_executable", lambda: "codex.exe")

    procs: list[InMemoryScriptedProcess] = []

    def factory(_cand: CodexWarmPoolCandidate) -> CodexAppServerClient:
        def handler(proc: InMemoryScriptedProcess, msg: dict[str, Any]) -> None:
            method = msg.get("method")
            req_id = msg.get("id")
            params = msg.get("params") or {}
            if method == "initialize":
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "thread/resume":
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"threadId": params.get("threadId")}})
            elif method == "turn/start":
                tid = params.get("threadId")
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"turn": {"id": "turn_dirty_1"}}})
                proc.send(
                    {
                        "method": "item/agentMessage/delta",
                        "params": {"threadId": tid, "turnId": "turn_dirty_1", "delta": "done-with-trailing-junk"},
                    }
                )
                proc.send(
                    {
                        "method": "turn/completed",
                        "params": {"threadId": tid, "turnId": "turn_dirty_1", "turn": {"id": "turn_dirty_1", "status": "completed"}},
                    }
                )
                # Trailing queued notification after turn/completed leaves _stdout non-empty!
                proc.send(
                    {
                        "method": "item/agentMessage/delta",
                        "params": {"threadId": tid, "turnId": "turn_dirty_1", "delta": "late-trailing-msg"},
                    }
                )

        proc = InMemoryScriptedProcess(handler)
        procs.append(proc)
        client = _attach_scripted_process(proc)
        client.initialize()
        return client

    pool = CodexWarmProcessPool(enabled=True, client_factory=factory)
    ctrl = RecordingControlPlaneClient()
    try:
        res = execute_job(
            _base_codex_job(ws, job_id="j-dirty-return", session_id="sess-dirty"),
            client=ctrl,
            worker_id="w1",
            warm_pool=pool,
        )
        assert res == "done-with-trailing-junk"
        # Clean return gate rejects returning dirty process to warm pool!
        assert procs[0].destroyed is True
        assert pool.stats()["idle_count"] == 0
        assert pool.stats()["unclean_evictions"] == 1
    finally:
        pool.close()


def test_worker_runtime_shutdown_interrupts_background_approval_wait_before_executor_join(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(codex_app_server, "resolve_codex_executable", lambda: "codex.exe")

    procs: list[InMemoryScriptedProcess] = []
    ctrl = RecordingControlPlaneClient(auto_approve_immediately=False)

    def factory(_cand: CodexWarmPoolCandidate) -> CodexAppServerClient:
        def handler(proc: InMemoryScriptedProcess, msg: dict[str, Any]) -> None:
            method = msg.get("method")
            req_id = msg.get("id")
            params = msg.get("params") or {}
            if method == "initialize":
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "thread/resume":
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"threadId": params.get("threadId")}})
            elif method == "turn/start":
                tid = params.get("threadId")
                proc.send({"jsonrpc": "2.0", "id": req_id, "result": {"turn": {"id": "turn_bg_1"}}})
                proc.send(
                    {
                        "jsonrpc": "2.0",
                        "id": 999,
                        "method": "item/commandExecution/requestApproval",
                        "params": {"threadId": tid, "turnId": "turn_bg_1", "command": ["npm", "publish"]},
                    }
                )

        proc = InMemoryScriptedProcess(handler)
        procs.append(proc)
        client = _attach_scripted_process(proc)
        client.initialize()
        return client

    pool = CodexWarmProcessPool(enabled=True, client_factory=factory)
    ctrl.enqueue_job(_base_codex_job(ws, job_id="j-rt-shutdown", timeout_seconds=120))

    runtime = WorkerRuntime(
        client=ctrl,
        worker_id="w-shutdown",
        workspace_roots=[ws],
        discover_capabilities=lambda: {"codex": True},
        discover_sessions=lambda _roots: [],
        background_jobs=True,
        max_concurrent_jobs=2,
        codex_warm_pool=pool,
    )
    runtime._drain_jobs_background()
    assert ctrl.permission_requested_event.wait(timeout=3.0)

    t0 = time.monotonic()
    runtime.shutdown(wait=True)
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0
    assert procs[0].destroyed is True
    assert pool.stats()["closed"] is True
    assert pool.stats()["idle_count"] == 0
    assert ctrl.failed_jobs == []

