from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

from agenthub_worker import runtime as runtime_module, work_lease
from agenthub_worker.runtime import WorkerRuntime
from agenthub_worker.work_lease import WorkLeaseWatchdog
from app.models import utcnow
from app.orchestration_service import OrchestrationServiceError, WorkStepLeaseService
from app.routers.worker_relay import heartbeat_public
from app.routers.workers import heartbeat_worker
from app.schemas import WorkerHeartbeatIn
from test_work_execution_delivery import _actor, _request, _running
from test_work_execution_worker import _job
from test_work_step_leases import lease_session_factory  # noqa: F401
from test_worker_runtime import FakeClient


def _snapshot(job, *, ttl=300, version=1):
    # Deliberately unrelated to the Worker's wall clock.
    now = datetime(2040, 1, 1, tzinfo=timezone.utc)
    return {**job["work_lease"], "lease_version": version,
            "server_now": now.isoformat(), "expires_at": (now + timedelta(seconds=ttl)).isoformat()}


@pytest.fixture
def clock(monkeypatch):
    value = [100.0]
    monkeypatch.setattr(work_lease.time, "monotonic", lambda: value[0])
    class Timer:
        def __init__(self, *args): pass
        def start(self): pass
        def cancel(self): pass
    monkeypatch.setattr(work_lease.threading, "Timer", Timer)
    return value


def test_local_deadline_uses_request_start_and_stops_without_network(clock):
    job = _job()
    job["work_lease"] = _snapshot(job, ttl=30)
    # Network delay consumes the lease, rather than granting extra runtime.
    clock[0] = 110
    event = WorkLeaseWatchdog(job, request_started=100)
    assert not event.is_set()
    clock[0] = 125
    assert event.is_set()
    assert not event.renew(_snapshot(job, version=2), request_started=125)
    assert event.is_set()
    with pytest.raises(RuntimeError):
        event.clear()


@pytest.mark.parametrize("mismatch", ["job_id", "lease_id", "lease_epoch", "attempt_number", "runtime_id", "runtime_generation"])
def test_renewal_cannot_extend_a_different_attempt(clock, mismatch):
    job = _job()
    job["work_lease"] = _snapshot(job, ttl=30)
    event = WorkLeaseWatchdog(job, request_started=100)
    response = _snapshot(job, version=2)
    response[mismatch] = "different"
    clock[0] = 110
    assert not event.renew(response, request_started=110)
    clock[0] = 125
    assert event.is_set()


def test_late_and_reordered_responses_never_revive_or_extend(clock):
    job = _job()
    job["work_lease"] = _snapshot(job, ttl=30)
    event = WorkLeaseWatchdog(job, request_started=100)
    clock[0] = 110
    assert event.renew(_snapshot(job, ttl=30, version=3), request_started=110)
    # Higher DB version from an earlier request still cannot extend this lease.
    assert not event.renew(_snapshot(job, ttl=300, version=4), request_started=105)
    assert not event.renew(_snapshot(job, ttl=300, version=2), request_started=111)
    clock[0] = 135
    assert not event.renew(_snapshot(job, ttl=300, version=5), request_started=135)
    assert event.is_set()


@pytest.mark.parametrize("bad", [None, {}, {"server_now": "bad"}])
def test_missing_or_invalid_claim_fails_before_executor(monkeypatch, bad):
    job = _job()
    job["work_lease"] = bad
    client = FakeClient(jobs=[job])
    runtime = WorkerRuntime(client, "worker-a", [Path(".")], lambda: {"codex": True}, lambda roots: [])
    monkeypatch.setattr(runtime_module, "execute_job", lambda *args, **kwargs: pytest.fail("Unleased process started"))
    try:
        runtime._drain_jobs()
        assert client.completed == client.failed == []
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("public", [False, True])
def test_heartbeat_reports_server_owned_exact_renewal(lease_session_factory, public):
    with lease_session_factory() as db:
        job, lease = _running(db, strict=True)
        lease.expires_at = utcnow() + timedelta(seconds=30)
        db.commit()
        before = lease.version
        payload = WorkerHeartbeatIn(status="online", active_job_ids=[job.job_id, "unknown"])
        kwargs = dict(payload=payload, request=_request(), db=db, actor=_actor(db))
        result = heartbeat_public(**kwargs) if public else heartbeat_worker("worker-a", **kwargs)
        snapshots = result["active_work_leases"]
        assert len(snapshots) == 1
        assert snapshots[0]["job_id"] == job.job_id
        assert snapshots[0]["lease_id"] == lease.lease_id
        assert snapshots[0]["lease_epoch"] == lease.lease_epoch
        assert snapshots[0]["runtime_generation"] == lease.runtime_generation
        assert snapshots[0]["lease_version"] > before
        assert result["cancelled_work_job_ids"] == []


def test_server_watchdog_is_bounded_by_job_timeout_and_rejects_expiry(lease_session_factory):
    with lease_session_factory() as db:
        job, lease = _running(db, strict=True)
        timeout = json.loads(job.payload_json)["timeout_seconds"]
        job.claimed_at = utcnow() - timedelta(seconds=timeout - 10)
        lease.expires_at = utcnow() + timedelta(seconds=100)
        db.commit()
        service = WorkStepLeaseService(db)
        value = service.job_lease_watchdog(space_id=job.space_id, worker_id=job.worker_id, job=job)
        assert value is not None
        assert 0 < (datetime.fromisoformat(value["expires_at"]) - datetime.fromisoformat(value["server_now"])).total_seconds() <= 10
        lease.expires_at = utcnow() - timedelta(seconds=1)
        db.commit()
        with pytest.raises(OrchestrationServiceError):
            service.job_lease_watchdog(space_id=job.space_id, worker_id=job.worker_id, job=job)
