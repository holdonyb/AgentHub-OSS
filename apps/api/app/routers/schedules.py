from __future__ import annotations

from app.core.resource_access import (
    RESERVED_JOB_KINDS,
    capture_schedule_authorization,
    filter_schedules_query,
    require_schedule_access,
    require_worker_access,
    visible_worker_ids,
)

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException

from app.core.audit import write_event
from app.core.deps import Actor, DbSession, require_min_role
from app.core.json import dumps_json, loads_json
from app.models import Schedule, utcnow
from app.routers.jobs import _validate_file_job_payload_paths
from app.core.secrets import assert_secret_controls_authorized
from app.routers.workspace_files import _require_workspace
from app.schemas import ScheduleCreateIn, SchedulePatchIn, WorkspaceFileTargetIn
from app.services import ALLOWED_JOB_KINDS, schedule_out

router = APIRouter()


def _validate_job_kind(job_kind: str) -> None:
    if job_kind in {"file_transfer_prepare", "file_transfer_apply"}:
        raise HTTPException(status_code=400, detail={"message": "File transfers must be created through the workspace transfer endpoint", "code": "FILE_TRANSFER_ENDPOINT_REQUIRED"})
    if job_kind in RESERVED_JOB_KINDS or job_kind not in ALLOWED_JOB_KINDS:
        raise HTTPException(status_code=400, detail={"message": "Job kind is not allowed", "code": "JOB_KIND_NOT_ALLOWED"})


@router.get("/api/schedules")
def list_schedules(db: DbSession, actor: Actor = Depends(require_min_role("viewer"))):
    schedules = filter_schedules_query(db, actor, db.query(Schedule)).order_by(Schedule.created_at.desc()).all()
    return {"items": [schedule_out(schedule) for schedule in schedules]}


def _validate_schedule_payload(
    db: DbSession,
    actor: Actor,
    *,
    job_kind: str,
    target_worker_id: str | None,
    body: dict[str, object],
) -> None:
    controls = body.get("controls") if isinstance(body.get("controls"), dict) else None
    assert_secret_controls_authorized(actor, controls, job_kind=job_kind, payload=body)
    if job_kind.startswith("file_"):
        raw_root = body.get("workspace_root")
        workspace_root = raw_root.strip() if isinstance(raw_root, str) and raw_root.strip() else None
        if not target_worker_id or not workspace_root:
            raise HTTPException(
                status_code=400,
                detail={"message": "File schedules require a worker and registered workspace root", "code": "WORKSPACE_TARGET_REQUIRED"},
            )
        _require_workspace(db, actor, WorkspaceFileTargetIn(worker_id=target_worker_id, workspace_root=workspace_root))
        _validate_file_job_payload_paths(job_kind, body)


@router.post("/api/schedules")
def create_schedule(payload: ScheduleCreateIn, db: DbSession, actor: Actor = Depends(require_min_role("admin"))):
    _validate_job_kind(payload.job_kind)
    _validate_schedule_payload(
        db,
        actor,
        job_kind=payload.job_kind,
        target_worker_id=payload.target_worker_id,
        body=payload.payload,
    )
    now = utcnow()
    schedule = Schedule(
        space_id=actor.space_id,
        name=payload.name,
        job_kind=payload.job_kind,
        enabled=payload.enabled,
        interval_seconds=payload.interval_seconds,
        target_worker_id=payload.target_worker_id,
        backend=payload.backend,
        namespace=payload.namespace,
        payload_json=dumps_json(payload.payload),
        created_by=actor.actor_id,
        next_run_at=now if payload.enabled else None,
    )
    db.add(schedule)
    db.flush()
    capture_schedule_authorization(db, schedule, actor)
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="schedule",
        source_id=schedule.schedule_id,
        event_type="schedule.create",
        payload={"job_kind": schedule.job_kind},
    )
    db.commit()
    return {"schedule": schedule_out(schedule)}


@router.patch("/api/schedules/{schedule_id}")
def update_schedule(
    schedule_id: str,
    payload: SchedulePatchIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("admin")),
):
    schedule = db.query(Schedule).filter(Schedule.space_id == actor.space_id, Schedule.schedule_id == schedule_id).one_or_none()
    if schedule is None:
        raise HTTPException(status_code=404, detail={"message": "Schedule not found", "code": "SCHEDULE_NOT_FOUND"})
    require_schedule_access(db, actor, schedule, write=True)
    changes = payload.model_dump(exclude_unset=True)
    if "job_kind" in changes:
        _validate_job_kind(str(changes["job_kind"]))
    for key, value in changes.items():
        if key == "payload":
            schedule.payload_json = dumps_json(value or {})
        elif hasattr(schedule, key):
            setattr(schedule, key, value)
    current_payload = loads_json(schedule.payload_json, {})
    _validate_schedule_payload(
        db,
        actor,
        job_kind=schedule.job_kind,
        target_worker_id=schedule.target_worker_id,
        body=current_payload if isinstance(current_payload, dict) else {},
    )
    capture_schedule_authorization(db, schedule, actor, replace=True)
    schedule.updated_at = utcnow()
    if schedule.enabled and schedule.next_run_at is None:
        schedule.next_run_at = utcnow() + timedelta(seconds=schedule.interval_seconds)
    if not schedule.enabled:
        schedule.next_run_at = None
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="schedule",
        source_id=schedule.schedule_id,
        event_type="schedule.update",
    )
    db.commit()
    return {"schedule": schedule_out(schedule)}


@router.delete("/api/schedules/{schedule_id}")
def delete_schedule(schedule_id: str, db: DbSession, actor: Actor = Depends(require_min_role("admin"))):
    schedule = db.query(Schedule).filter(Schedule.space_id == actor.space_id, Schedule.schedule_id == schedule_id).one_or_none()
    if schedule is None:
        raise HTTPException(status_code=404, detail={"message": "Schedule not found", "code": "SCHEDULE_NOT_FOUND"})
    require_schedule_access(db, actor, schedule, write=True)
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="schedule",
        source_id=schedule.schedule_id,
        event_type="schedule.delete",
    )
    db.delete(schedule)
    db.commit()
    return {"ok": True}
