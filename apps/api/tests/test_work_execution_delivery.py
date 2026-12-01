from __future__ import annotations

import json
from datetime import timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

import app.orchestration_service as orchestration_module
from app.core.config import Settings
from app.core.deps import Actor
from app.core.work_capabilities import STRICT_WORK_CAPABILITIES
from app.models import (
    AgentArtifact, AgentProfile, Job, RuntimeInstance, WorkArtifactEvidence,
    WorkArtifactVerification, WorkReviewDecision, WorkRun, WorkStep,
    WorkStepLease, WorkExecutionLink, Worker, utcnow,
)
from app.orchestration_service import OrchestrationServiceError, WorkStepLeaseService
from app.routers.internal import complete_job
from app.routers.worker_relay import heartbeat_public
from app.routers.workers import heartbeat_worker
from app.schemas import CompleteJobIn, WorkerHeartbeatIn
from app.task_lifecycle import project_task_job_lifecycle
from test_work_step_leases import _command, lease_session_factory  # noqa: F401


def _request() -> Request:
    settings = Settings(
        work_graph_v2_api_enabled=True,
        work_graph_v2_canonical_writes_enabled=True,
        orchestration_v1_api_enabled=True,
        orchestration_v1_writes_enabled=True,
    )
    return Request({"type": "http", "app": SimpleNamespace(state=SimpleNamespace(settings=settings))})


def _actor(db) -> Actor:
    worker = db.query(Worker).filter(Worker.worker_id == "worker-a").one()
    return Actor("worker", worker.worker_id, "worker_token", worker=worker, space_id="spc-lease")


def _running(db, *, strict: bool = False):
    if strict:
        step = db.get(WorkStep, "wst-lease")
        step.authority_policy_json = json.dumps({"ceiling": "write_workspace", "enforce_workspace_controls": True})
        db.query(Worker).filter(Worker.worker_id == "worker-a").one().capabilities_json = json.dumps({key: True for key in STRICT_WORK_CAPABILITIES})
        db.commit()
    result = WorkStepLeaseService(db).acquire(
        space_id="spc-lease", actor_id="usr-owner", command=_command(),
    )
    job = db.query(Job).filter(Job.job_id == result.job_id).one()
    job.status = "running"
    job.claimed_at = utcnow()
    project_task_job_lifecycle(db, job, state="running", at=job.claimed_at, work_graph_enabled=True)
    worker = db.query(Worker).filter(Worker.worker_id == "worker-a").one()
    worker.last_heartbeat_at = utcnow()
    db.commit()
    return job, db.get(WorkStepLease, result.lease_id)


def _complete(db, job, text: str):
    return complete_job(
        job.job_id, CompleteJobIn(worker_id="worker-a", result_text=text),
        request=_request(), db=db, actor=_actor(db),
    )


def test_terminal_completion_creates_one_bound_unverified_delivery(lease_session_factory):
    with lease_session_factory() as db:
        job, lease = _running(db, strict=True)
        text = "# Delivery\n\n实际报告 ✓ — tests passed."
        _complete(db, job, text)
        artifact = db.query(AgentArtifact).one()
        evidence = db.query(WorkArtifactEvidence).one()
        run = db.get(WorkRun, "wrn-lease")
        assert artifact.content_markdown == text
        assert evidence.artifact_id == artifact.artifact_id
        link = db.query(WorkExecutionLink).filter(WorkExecutionLink.job_id == job.job_id).one()
        assert evidence.execution_link_id == link.execution_link_id
        assert evidence.execution_id == link.execution_id
        assert evidence.run_id == run.run_id
        assert evidence.step_id == "wst-lease"
        assert (evidence.runtime_id, evidence.runtime_generation) == ("rtm-lease", 2)
        assert evidence.criterion_snapshot_digest == run.criterion_snapshot_digest
        assert json.loads(evidence.criterion_keys_json) == ["tests"]
        assert evidence.byte_size == len(text.encode("utf-8"))
        assert evidence.sha256 == sha256(text.encode("utf-8")).hexdigest()
        assert evidence.source_kind == "inline"
        assert evidence.hash_verified_at_creation is True
        assert db.query(WorkArtifactVerification).count() == 0
        assert db.query(WorkReviewDecision).count() == 0
        assert lease.state == "released"
        with pytest.raises(HTTPException) as duplicate:
            _complete(db, job, text)
        assert duplicate.value.status_code == 409
        assert db.query(WorkArtifactEvidence).count() == 1


@pytest.mark.parametrize("text", ["", " \n", "已送达后端 CLI，等待 transcript 同步", "dry_run: codex exec", "界" * (350 * 1024)], ids=["empty", "whitespace", "placeholder", "dry-run", "oversized-utf8"])
def test_synthetic_empty_or_oversized_output_is_not_evidence(lease_session_factory, text):
    with lease_session_factory() as db:
        job, _ = _running(db)
        _complete(db, job, text)
        assert db.query(AgentArtifact).count() == 1
        assert db.query(WorkArtifactEvidence).count() == 0


@pytest.mark.parametrize("state", ["cancelled", "failed", "running", "unrecorded", "different_text"])
def test_direct_lifecycle_success_does_not_revive_a_job_or_invent_report(lease_session_factory, state):
    with lease_session_factory() as db:
        job, lease = _running(db)
        job.status = state if state in {"cancelled", "failed", "running"} else "succeeded"
        job.completed_at = None if state == "unrecorded" else utcnow()
        job.result_text = "Recorded report"
        db.commit()
        original_status = job.status
        project_task_job_lifecycle(
            db, job, state="succeeded", at=utcnow(), work_graph_enabled=True,
            detail_text="Unrecorded substitute" if state == "different_text" else "Recorded report",
        )
        db.commit()
        assert job.status == original_status
        assert db.get(WorkStep, "wst-lease").execution_state == "running"
        assert lease.state == "active"
        assert db.query(WorkArtifactEvidence).count() == 0
        assert db.query(AgentArtifact).count() == 0


@pytest.mark.parametrize("fence", ["expired", "revoked", "generation", "cancelled", "run", "envelope"])
def test_fenced_completion_never_adds_delivery(lease_session_factory, fence):
    with lease_session_factory() as db:
        job, lease = _running(db)
        if fence == "expired":
            lease.expires_at = utcnow() - timedelta(seconds=1)
        elif fence == "revoked":
            lease.state = "revoked"
        elif fence == "generation":
            db.get(RuntimeInstance, "rtm-lease").lifecycle_state = "fenced"
        elif fence == "cancelled":
            job.status = "cancelled"
        elif fence == "run":
            db.get(WorkRun, "wrn-lease").state = "cancelled"
        else:
            payload = json.loads(job.payload_json)
            payload["work_execution"]["lease_epoch"] += 1
            job.payload_json = json.dumps(payload)
        db.commit()
        with pytest.raises(HTTPException):
            _complete(db, job, "A late report must not enter review")
        assert db.query(WorkArtifactEvidence).count() == 0


def test_heartbeat_keeps_exact_long_running_attempt_alive_until_timeout(lease_session_factory, monkeypatch):
    with lease_session_factory() as db:
        job, lease = _running(db)
        started = job.claimed_at
        payload = json.loads(job.payload_json)
        payload["timeout_seconds"] = 900
        job.payload_json = json.dumps(payload)
        db.commit()
        service = WorkStepLeaseService(db)
        worker = _actor(db).worker
        for elapsed in (240, 480, 720):
            now = started + timedelta(seconds=elapsed)
            monkeypatch.setattr(orchestration_module, "utcnow", lambda: now)
            worker.last_heartbeat_at = now
            assert service.renew_active_job_leases(
                space_id="spc-lease", worker_id="worker-a", active_job_ids=[job.job_id],
            ) == 1
            db.commit()
            assert lease.expires_at <= started + timedelta(seconds=900)
            assert lease.state == "active"
        assert lease.expires_at == started + timedelta(seconds=900)
        now = started + timedelta(seconds=901)
        worker.last_heartbeat_at = now
        assert service.renew_active_job_leases(
            space_id="spc-lease", worker_id="worker-a", active_job_ids=[job.job_id],
        ) == 0
        assert lease.state == "expired"


@pytest.mark.parametrize("fence", ["unreported", "wrong_worker", "expired", "revoked", "generation", "offline", "stale_worker", "completed", "cancelled_run"])
def test_heartbeat_cannot_renew_unreported_or_fenced_attempt(lease_session_factory, fence):
    with lease_session_factory() as db:
        job, lease = _running(db)
        lease.expires_at = utcnow() + timedelta(seconds=20)
        worker = _actor(db).worker
        if fence == "expired":
            lease.expires_at = utcnow() - timedelta(seconds=1)
        elif fence == "revoked":
            lease.state = "revoked"
        elif fence == "generation":
            db.get(RuntimeInstance, "rtm-lease").lifecycle_state = "fenced"
        elif fence == "offline":
            worker.status = "offline"
        elif fence == "stale_worker":
            worker.last_heartbeat_at = utcnow() - timedelta(days=1)
        elif fence == "completed":
            job.status = "succeeded"
        elif fence == "cancelled_run":
            db.get(WorkRun, "wrn-lease").state = "cancelled"
        db.commit()
        before = lease.expires_at
        assert WorkStepLeaseService(db).renew_active_job_leases(
            space_id="spc-lease", worker_id="other-worker" if fence == "wrong_worker" else "worker-a",
            active_job_ids=[] if fence == "unreported" else [job.job_id],
        ) == 0
        assert lease.expires_at == before


@pytest.mark.parametrize("relay", [False, True])
def test_private_and_public_heartbeat_routes_renew_reported_work(lease_session_factory, relay):
    with lease_session_factory() as db:
        job, lease = _running(db)
        lease.expires_at = utcnow() + timedelta(seconds=20)
        db.commit()
        before = lease.expires_at
        payload = WorkerHeartbeatIn(active_job_ids=[job.job_id])
        if relay:
            heartbeat_public(payload, request=_request(), db=db, actor=_actor(db))
        else:
            heartbeat_worker("worker-a", payload, request=_request(), db=db, actor=_actor(db))
        assert lease.expires_at > before


def test_strict_policy_maps_controls_and_rejects_downgrade(lease_session_factory):
    with lease_session_factory() as db:
        job, _ = _running(db, strict=True)
        payload = json.loads(job.payload_json)
        assert payload["controls"] == {"yolo": False, "approval_mode": "never", "sandbox_mode": "workspace-write"}
        assert payload["work_execution"]["enforce_workspace_controls"] is True
        payload["controls"] = {"yolo": True}
        job.payload_json = json.dumps(payload)
        with pytest.raises(OrchestrationServiceError, match="STEP_LEASE_JOB_MISMATCH"):
            WorkStepLeaseService(db).validate_job_lease(space_id="spc-lease", worker_id="worker-a", job=job)


def test_strict_policy_rejects_unsupported_provider_before_dispatch(lease_session_factory):
    with lease_session_factory() as db:
        db.get(WorkStep, "wst-lease").authority_policy_json = '{"ceiling":"read_workspace","enforce_workspace_controls":true}'
        db.get(AgentProfile, "apf-space-codex").provider = "opencode"
        db.commit()
        with pytest.raises(OrchestrationServiceError, match="STEP_LEASE_PROVIDER_CONTROLS_UNSUPPORTED"):
            WorkStepLeaseService(db).acquire(space_id="spc-lease", actor_id="usr-owner", command=_command())
        assert db.query(Job).count() == 0


@pytest.mark.parametrize("key", STRICT_WORK_CAPABILITIES)
@pytest.mark.parametrize("capability", [None, False, "true", 1])
def test_strict_plan_requires_explicit_worker_controls_capability(lease_session_factory, key, capability):
    with lease_session_factory() as db:
        step = db.get(WorkStep, "wst-lease")
        step.authority_policy_json = '{"ceiling":"read_workspace","enforce_workspace_controls":true}'
        worker = db.query(Worker).filter(Worker.worker_id == "worker-a").one()
        capabilities = {name: True for name in STRICT_WORK_CAPABILITIES}
        capabilities.pop(key)
        if capability is not None:
            capabilities[key] = capability
        worker.capabilities_json = json.dumps(capabilities)
        db.commit()
        service = WorkStepLeaseService(db)
        assignment, reasons = service._resolve_automatic_assignment(
            space_id="spc-lease", actor_id="usr-owner", run=db.get(WorkRun, "wrn-lease"),
            step=step, role="implementer",
        )
        assert assignment is None
        assert "worker_controls_unsupported" in reasons
        with pytest.raises(OrchestrationServiceError, match="STEP_LEASE_WORKER_CONTROLS_UNSUPPORTED"):
            service.acquire(space_id="spc-lease", actor_id="usr-owner", command=_command())
        assert db.query(Job).count() == 0


@pytest.mark.parametrize("key", STRICT_WORK_CAPABILITIES)
def test_strict_job_is_fenced_if_worker_loses_controls_capability(lease_session_factory, key):
    with lease_session_factory() as db:
        job, _ = _running(db, strict=True)
        db.query(Worker).filter(Worker.worker_id == "worker-a").one().capabilities_json = json.dumps({name: True for name in STRICT_WORK_CAPABILITIES if name != key})
        db.commit()
        with pytest.raises(OrchestrationServiceError, match="STEP_LEASE_WORKER_CONTROLS_UNSUPPORTED"):
            WorkStepLeaseService(db).validate_job_lease(space_id="spc-lease", worker_id="worker-a", job=job)
        with pytest.raises(HTTPException):
            _complete(db, job, "Old worker cannot complete this strict job")
        assert db.query(WorkArtifactEvidence).count() == 0
