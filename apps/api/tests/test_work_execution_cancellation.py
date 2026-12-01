from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import io
import json
import os
from pathlib import Path
import sys
import threading
import time

import pytest

from agenthub_worker import runtime as runtime_module
from agenthub_worker.runtime import WorkerRuntime
from agenthub_worker.work_lease import WorkLeaseWatchdog
from agenthub_worker.strict_process import (
    WorkExecutionCancelled, _BoundedCapture, run_strict_process,
)
from app.models import RuntimeInstance, WorkArtifactEvidence, WorkRun, WorkStep, Worker, utcnow
from app.orchestration_service import WorkStepLeaseService
from app.routers.worker_relay import heartbeat_public
from app.routers.workers import heartbeat_worker
from app.schemas import WorkerHeartbeatIn
from test_work_execution_delivery import _actor, _request, _running
from test_work_execution_worker import _job
from test_work_step_leases import lease_session_factory  # noqa: F401
from test_worker_runtime import FakeClient


@pytest.mark.parametrize("fence", ["live", "cancelled", "revoked", "expired", "generation", "timeout", "run"])
def test_stop_signal_only_targets_fenced_owned_strict_work(lease_session_factory, fence):
    with lease_session_factory() as db:
        job, lease = _running(db, strict=True)
        if fence == "cancelled":
            job.status = "cancelled"
        elif fence == "revoked":
            lease.state = "revoked"
        elif fence == "expired":
            lease.expires_at = utcnow() - timedelta(seconds=1)
        elif fence == "generation":
            db.get(RuntimeInstance, "rtm-lease").lifecycle_state = "fenced"
        elif fence == "timeout":
            job.claimed_at = utcnow() - timedelta(hours=2)
        elif fence == "run":
            db.get(WorkRun, "wrn-lease").state = "cancelled"
        db.commit()
        service = WorkStepLeaseService(db)
        ids = service.cancelled_active_work_job_ids(space_id="spc-lease", worker_id="worker-a", active_job_ids=[job.job_id, "unknown"])
        assert ids == ([] if fence == "live" else [job.job_id])
        assert service.cancelled_active_work_job_ids(space_id="spc-lease", worker_id="other-worker", active_job_ids=[job.job_id]) == []
        assert service.cancelled_active_work_job_ids(space_id="other-space", worker_id="worker-a", active_job_ids=[job.job_id]) == []
        assert db.query(WorkArtifactEvidence).count() == 0


@pytest.mark.parametrize("public", [False, True])
def test_heartbeat_returns_cancel_even_when_orchestration_is_disabled(lease_session_factory, public):
    with lease_session_factory() as db:
        job, _ = _running(db, strict=True)
        job.status = "cancelled"
        db.commit()
        request = _request()
        request.app.state.settings.orchestration_v1_api_enabled = False
        payload = WorkerHeartbeatIn(status="online", active_job_ids=[job.job_id])
        kwargs = dict(payload=payload, request=request, db=db, actor=_actor(db))
        result = heartbeat_public(**kwargs) if public else heartbeat_worker("worker-a", **kwargs)
        assert result["cancelled_work_job_ids"] == [job.job_id]


@pytest.mark.parametrize("background", [False, True])
def test_runtime_discards_report_after_authenticated_stop(monkeypatch, background):
    client = FakeClient(jobs=[_job()])
    client.heartbeat = lambda payload: {"cancelled_work_job_ids": ["job-work", "unrelated"]}
    runtime = WorkerRuntime(client, "worker-a", [Path(".")], lambda: {"codex": True}, lambda roots: [], background_jobs=background)
    completed = []
    failed = []
    client.complete_job = lambda *args: completed.append(args)
    client.fail_job = lambda *args: failed.append(args)

    def execute(*args, **kwargs):
        runtime.heartbeat_once()
        assert kwargs["cancellation_event"].is_set()
        return "Late success must be discarded"

    monkeypatch.setattr(runtime_module, "execute_job", execute)
    try:
        runtime._drain_jobs()
        if background:
            runtime._executor.shutdown(wait=True)
        assert runtime._active_job_ids_snapshot() == []
        assert completed == failed == []
    finally:
        runtime.shutdown()


def test_capture_drains_large_logs_with_bounded_memory():
    capture = _BoundedCapture(16)
    capture.drain(io.BytesIO(b"a" * 1_000_000))
    assert len(capture.data) == 16
    assert capture.truncated


def _process_is_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x100000, False, pid)
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(handle, 0) == 258
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        stat = Path(f"/proc/{pid}/stat")
        return not stat.exists() or stat.read_text().split()[2] != "Z"
    except ProcessLookupError:
        return False


@pytest.mark.parametrize("stop_reason", ["cancel", "lease_expiry"])
def test_cancel_terminates_real_owned_cli_and_descendant(tmp_path, stop_reason):
    from agenthub_worker.strict_process import strict_process_supported
    if not strict_process_supported():
        pytest.skip("Actual strict process test requires Windows Job Objects or delegated cgroup v2")
    pid_file = tmp_path / "child.pid"
    parent = tmp_path / "parent.py"
    parent.write_text(
        "import pathlib, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n"
        "time.sleep(10)\n", encoding="utf-8",
    )
    work = _job()
    cancellation = WorkLeaseWatchdog(work, request_started=time.monotonic()) if stop_reason == "lease_expiry" else threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run_strict_process, [sys.executable, str(parent)], cwd=str(tmp_path), env=None, timeout_seconds=15, cancellation_event=cancellation)
        try:
            deadline = time.monotonic() + 5
            while not pid_file.exists() and not future.done() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert pid_file.exists(), future.exception() if future.done() else "child never started"
            pid = int(pid_file.read_text())
            if stop_reason == "lease_expiry":
                from datetime import datetime, timezone
                now = datetime.now(timezone.utc)
                renewal = {**work["work_lease"], "lease_version": 2,
                           "server_now": now.isoformat(), "expires_at": (now + timedelta(seconds=5.3)).isoformat()}
                assert cancellation.renew(renewal, request_started=time.monotonic())
                # No more heartbeat or explicit cancel: the independent timer stops the tree.
            else:
                cancellation.set()
            with pytest.raises(WorkExecutionCancelled):
                future.result(timeout=10)
            deadline = time.monotonic() + 2
            while _process_is_alive(pid) and time.monotonic() < deadline:
                time.sleep(0.02)
            assert not _process_is_alive(pid)
        finally:
            cancellation.set()


def test_pre_cancelled_work_never_starts_a_process(monkeypatch):
    from agenthub_worker import strict_process
    event = threading.Event()
    event.set()
    monkeypatch.setattr(strict_process.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("cancelled process started"))
    with pytest.raises(WorkExecutionCancelled):
        run_strict_process([sys.executable], cwd=None, env=None, timeout_seconds=5, cancellation_event=event)
