from __future__ import annotations

from app.core.resource_access import grant_worker_creator

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Request, Response

from app.core.audit import write_event
from app.core.deps import Actor, DbSession, require_worker
from app.core.event_retention import should_emit_sampled_telemetry_event
from app.core.security import constant_time_equal, hash_token
from app.core.settings_store import get_worker_runtime_defaults
from app.core.spaces import ensure_default_space
from app.models import Worker, WorkerEnrollment, utcnow
from app.orchestration_service import WorkStepLeaseService
from app.routers.internal import (
    _assert_worker_binding,
    _recover_orphaned_running_jobs,
    _recover_stale_running_jobs,
    _runtime_fabric_advertisement,
    _touch_deferred_running_jobs,
    claim_job as claim_job_internal,
    complete_job as complete_job_internal,
    discovered_sessions as discovered_sessions_internal,
    fail_job as fail_job_internal,
    runtime_events as runtime_events_internal,
    runtime_open as runtime_open_internal,
)
from app.routers.permissions import get_permission_for_worker, request_permission, resolve_permission_from_worker
from app.routers.providers import publish_provider_snapshots
from app.routers.remote_assist import active_worker_remote_assist_directives, get_remote_assist_hub
from app.routers.secrets import resolve_worker_secrets
from app.routers.timeline import publish_session_timeline
from app.routers.workers import _upsert_worker
from app.schemas import (
    ClaimJobIn,
    CompleteJobIn,
    DiscoveredSessionsIn,
    FailJobIn,
    PermissionRequestedIn,
    PermissionResolvedIn,
    ProviderSnapshotsIn,
    RuntimeEventBatchIn,
    RuntimeOpenIn,
    SecretResolveIn,
    TimelinePublishIn,
    WorkerEnrollIn,
    WorkerHeartbeatIn,
    WorkerRelayClaimJobIn,
)
from app.services import worker_out

router = APIRouter()


@router.post("/api/worker/enroll")
def enroll_worker(payload: WorkerEnrollIn, db: DbSession):
    now = utcnow()
    enrollment_hash = hash_token(payload.enrollment_token)
    enrollment = db.query(WorkerEnrollment).filter(WorkerEnrollment.token_hash == enrollment_hash).one_or_none()
    if (
        enrollment is None
        or enrollment.used_at is not None
        or enrollment.revoked_at is not None
        or enrollment.expires_at <= now
    ):
        raise HTTPException(status_code=403, detail={"message": "Enrollment token is invalid or expired", "code": "WORKER_ENROLLMENT_INVALID"})
    existing_worker = (
        db.query(Worker)
        .filter(Worker.space_id == enrollment.space_id, Worker.worker_id == payload.worker_id)
        .one_or_none()
    )
    if (
        existing_worker is not None
        and (
            not payload.worker_token
            or not constant_time_equal(existing_worker.token_hash, hash_token(payload.worker_token))
        )
    ):
        raise HTTPException(
            status_code=409,
            detail={"message": "Worker is already enrolled", "code": "WORKER_ALREADY_ENROLLED"},
        )

    consumed = (
        db.query(WorkerEnrollment)
        .filter(
            WorkerEnrollment.id == enrollment.id,
            WorkerEnrollment.used_at.is_(None),
            WorkerEnrollment.revoked_at.is_(None),
            WorkerEnrollment.expires_at > now,
        )
        .update({WorkerEnrollment.used_at: now}, synchronize_session=False)
    )
    if consumed != 1:
        db.rollback()
        raise HTTPException(status_code=403, detail={"message": "Enrollment token is invalid or expired", "code": "WORKER_ENROLLMENT_INVALID"})

    worker, issued_token = _upsert_worker(
        db,
        space_id=enrollment.space_id,
        payload=payload,
        worker_token=payload.worker_token if existing_worker is None else None,
    )
    grant_worker_creator(db, worker, enrollment.created_by)
    write_event(
        db,
        space_id=enrollment.space_id,
        actor_type="worker",
        actor_id=worker.worker_id,
        source_type="worker",
        source_id=worker.worker_id,
        event_type="worker.enroll",
        payload={"connection_mode": worker.connection_mode, "label": enrollment.label},
    )
    db.commit()
    return {
        "worker": worker_out(worker),
        "worker_token": issued_token,
        "runtime_settings": get_worker_runtime_defaults(db, space_id=enrollment.space_id),
    }


@router.post("/api/worker/heartbeat")
def heartbeat_public(
    payload: WorkerHeartbeatIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    worker = actor.worker
    assert worker is not None
    prev_status = worker.status
    prev_transport_state = worker.transport_state
    now = utcnow()
    worker.status = payload.status
    worker.last_heartbeat_at = now
    worker.updated_at = now
    if payload.transport_state is not None:
        worker.transport_state = payload.transport_state
    if payload.worker_version is not None:
        worker.worker_version = payload.worker_version
    if payload.reachable_backends is not None:
        from app.core.json import dumps_json

        worker.reachable_backends_json = dumps_json(payload.reachable_backends)
    if payload.workspace_roots is not None:
        from app.core.json import dumps_json

        worker.workspace_roots_json = dumps_json(payload.workspace_roots)
    if payload.capabilities is not None:
        from app.core.json import dumps_json

        worker.capabilities_json = dumps_json(payload.capabilities)
    if payload.active_job_ids is not None:
        _recover_orphaned_running_jobs(db, worker.worker_id, worker.space_id, payload.active_job_ids)
    if payload.deferred_job_ids is not None:
        _touch_deferred_running_jobs(db, worker.worker_id, worker.space_id, payload.deferred_job_ids)
    _recover_stale_running_jobs(db, worker.worker_id, worker.space_id)
    cancelled_work_job_ids = []
    active_work_leases = []
    if payload.active_job_ids is not None and request.app.state.settings.orchestration_v1_api_enabled:
        WorkStepLeaseService(db).renew_active_job_leases(
            space_id=str(worker.space_id), worker_id=worker.worker_id,
            active_job_ids=payload.active_job_ids,
        )
    if payload.active_job_ids is not None:
        # Stop fences remain effective even when new orchestration is disabled.
        cancelled_work_job_ids = WorkStepLeaseService(db).cancelled_active_work_job_ids(
            space_id=str(worker.space_id), worker_id=worker.worker_id,
            active_job_ids=payload.active_job_ids,
        )
        active_work_leases = WorkStepLeaseService(db).active_job_lease_watchdogs(
            space_id=str(worker.space_id), worker_id=worker.worker_id,
            active_job_ids=payload.active_job_ids,
        )
    remote_assist_directives = active_worker_remote_assist_directives(
        db,
        worker,
        get_remote_assist_hub(request.app),
    )
    state_changed = (worker.status != prev_status) or (worker.transport_state != prev_transport_state)
    if should_emit_sampled_telemetry_event(
        db,
        space_id=worker.space_id,
        source_id=worker.worker_id,
        event_type="worker.heartbeat",
        force=state_changed,
        now=now,
    ):
        write_event(
            db,
            space_id=worker.space_id,
            actor_type="worker",
            actor_id=worker.worker_id,
            source_type="worker",
            source_id=worker.worker_id,
            event_type="worker.heartbeat",
            payload={"status": worker.status, "transport_state": worker.transport_state, "relay": True},
        )
    db.commit()
    space_id = worker.space_id or actor.space_id or ensure_default_space(db).space_id
    return {
        "worker": worker_out(worker),
        "runtime_settings": get_worker_runtime_defaults(db, space_id=space_id),
        "runtime_fabric": _runtime_fabric_advertisement(request),
        "cancelled_work_job_ids": cancelled_work_job_ids,
        "active_work_leases": active_work_leases,
        "remote_assist_directives": remote_assist_directives,
    }


@router.post("/api/worker/jobs/claim")
def claim_job_public(
    response: Response,
    request: Request,
    db: DbSession,
    payload: WorkerRelayClaimJobIn | None = Body(default=None),
    actor: Actor = Depends(require_worker),
):
    worker = (
        _assert_worker_binding(actor, payload.worker_id)
        if payload is not None and payload.worker_id is not None
        else actor.worker
    )
    assert worker is not None
    return claim_job_internal(
        ClaimJobIn(
            worker_id=worker.worker_id,
            deferred_job_ids=payload.deferred_job_ids if payload is not None else None,
        ),
        response=response,
        request=request,
        db=db,
        actor=actor,
    )


@router.post("/api/worker/jobs/{job_id}/complete")
def complete_job_public(job_id: str, payload: CompleteJobIn, request: Request, db: DbSession, actor: Actor = Depends(require_worker)):
    worker = _assert_worker_binding(actor, payload.worker_id)
    return complete_job_internal(job_id, payload, request=request, db=db, actor=Actor(actor.actor_type, actor.actor_id, actor.auth_mode, worker=worker, space_id=worker.space_id))


@router.post("/api/worker/jobs/{job_id}/fail")
def fail_job_public(job_id: str, payload: FailJobIn, request: Request, db: DbSession, actor: Actor = Depends(require_worker)):
    worker = _assert_worker_binding(actor, payload.worker_id)
    return fail_job_internal(job_id, payload, request=request, db=db, actor=Actor(actor.actor_type, actor.actor_id, actor.auth_mode, worker=worker, space_id=worker.space_id))


@router.post("/api/worker/sessions/discovered")
def discovered_sessions_public(
    payload: DiscoveredSessionsIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    return discovered_sessions_internal(payload, request, db=db, actor=actor)


@router.post("/api/worker/providers/snapshot")
def publish_provider_snapshots_public(
    payload: ProviderSnapshotsIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    return publish_provider_snapshots(payload, request, db=db, actor=actor)


@router.post("/api/worker/sessions/{session_id}/timeline")
def publish_session_timeline_public(
    session_id: str,
    payload: TimelinePublishIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    return publish_session_timeline(session_id, payload, request, db=db, actor=actor)


@router.post("/api/worker/permissions/requested")
def request_permission_public(payload: PermissionRequestedIn, db: DbSession, actor: Actor = Depends(require_worker)):
    return request_permission(payload, db=db, actor=actor)


@router.get("/api/worker/permissions/{permission_id}")
def get_permission_public(permission_id: str, db: DbSession, actor: Actor = Depends(require_worker)):
    return get_permission_for_worker(permission_id, db=db, actor=actor)


@router.post("/api/worker/permissions/{permission_id}/resolved")
def resolve_permission_public(
    permission_id: str,
    payload: PermissionResolvedIn,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    return resolve_permission_from_worker(permission_id, payload, db=db, actor=actor)


@router.post("/api/worker/secrets/resolve")
def resolve_worker_secrets_public(
    payload: SecretResolveIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    return resolve_worker_secrets(payload, request=request, db=db, actor=actor)


@router.post("/api/worker/runtime/v1/open")
def runtime_open_public(
    payload: RuntimeOpenIn,
    request: Request,
    response: Response,
    db: DbSession,
    actor: Actor = Depends(require_worker),
    runtime_lease: str | None = Header(default=None, alias="X-AgentHub-Runtime-Lease"),
):
    return runtime_open_internal(
        payload,
        request,
        response,
        db=db,
        actor=actor,
        runtime_lease=runtime_lease,
    )


@router.post("/api/worker/runtime/v1/events")
def runtime_events_public(
    payload: RuntimeEventBatchIn,
    request: Request,
    response: Response,
    db: DbSession,
    actor: Actor = Depends(require_worker),
    runtime_lease: str = Header(alias="X-AgentHub-Runtime-Lease"),
):
    return runtime_events_internal(
        payload,
        request,
        response,
        db=db,
        actor=actor,
        runtime_lease=runtime_lease,
    )
