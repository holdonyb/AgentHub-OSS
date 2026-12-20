from __future__ import annotations

from app.core.resource_access import (
    capture_job_authorization,
    inference_only_worker,
    revalidate_job_authorization,
    revalidate_schedule_authorization,
)

import json
import re
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response

from app.core.audit import write_event
from app.core.config import get_settings
from app.core.deps import Actor, DbSession, require_worker
from app.core.event_retention import should_emit_sampled_telemetry_event
from app.core.job_blobs import resolve_job_payload_json, set_job_bodies, update_job_bodies
from app.core.job_recovery import (
    recover_orphaned_running_jobs,
    recover_stale_running_jobs,
    touch_deferred_running_jobs,
)
from app.core.json import dumps_json, loads_json
from app.core.secrets import purpose_hmac
from app.core.session_state import set_session_status
from app.core.snapshot_job_retry import (
    SNAPSHOT_JOB_MAX_ATTEMPTS,
    schedule_snapshot_job_retry,
)
from app.models import (
    AgentPermission,
    AgentSession,
    AgentTaskExecution,
    AgentTimeline,
    Job,
    Schedule,
    Space,
    SpaceMembership,
    User,
    Worker,
    utcnow,
)
from app.orchestration_service import OrchestrationServiceError, WorkStepLeaseService
from app.routers.sessions import _session_visibility_fingerprint, upsert_session
from app.runtime_fabric_service import (
    CAPABILITY_SCHEMA,
    STATE_SCHEMAS,
    TIMELINE_SCHEMA,
    RuntimeEventBatch,
    RuntimeEventInput,
    RuntimeFabricError,
    RuntimeFabricLimits,
    RuntimeFabricService,
    RuntimeOpenCommand,
)
from app.runtime_compat import RuntimeCompatibilityService, run_shadow_operation
from app.schemas import (
    ClaimJobIn,
    CompleteJobIn,
    DiscoveredSessionsIn,
    FailJobIn,
    RuntimeEventBatchIn,
    RuntimeOpenIn,
    WorkspaceFileTargetIn,
)
from app.routers.workspace_files import _require_workspace
from app.services import (
    ALLOWED_JOB_KINDS,
    ensure_codex_plan_exit_permission,
    ensure_missing_codex_plan_exit_permission_from_session_timeline,
    ensure_session_summary_timeline_row,
    job_out,
    strip_ansi,
    sync_session_from_timeline,
    upsert_timeline_items,
)
from app.task_lifecycle import project_task_job_lifecycle

router = APIRouter()
PLAN_OPTIONS_MARKER = "AGENTHUB_OPTIONS:"
PLAN_CHOICE_RE = re.compile(r"^\s*(?:[-*]|\d+[\.)、]|[A-Za-z][\.)、]|[一二三四五六七八九十]+[、\.)])\s*(?P<label>.+?)\s*$")
SIDECAR_JOB_KINDS = {
    "file_list",
    "file_search",
    "file_read",
    "file_write",
    "file_upload",
    "file_create",
    "file_mkdir",
    "file_rename",
    "file_transfer_prepare",
    "file_transfer_apply",
    "workspace_snapshot_prepare",
    "workspace_snapshot_apply",
    "session_btw",
    "session_fast_state_refresh",
    "session_fast_toggle",
}
FAST_SESSION_JOB_KINDS = {"session_fast_state_refresh", "session_fast_toggle"}


def _assert_worker_binding(actor: Actor, worker_id: str) -> Worker:
    assert actor.worker is not None
    if actor.worker.worker_id != worker_id:
        raise HTTPException(status_code=403, detail={"message": "Worker token is bound to another worker", "code": "WORKER_ID_MISMATCH"})
    return actor.worker


def _runtime_http_error(error: RuntimeFabricError) -> HTTPException:
    if error.code in {
        "RUNTIME_LEASE_INVALID",
        "RUNTIME_LEASE_EXPIRED",
        "RUNTIME_LEASE_OWNER_MISMATCH",
    }:
        status_code = 403
    elif error.code in {"RUNTIME_NOT_FOUND", "RUNTIME_WORKER_NOT_FOUND", "RUNTIME_COMPAT_SESSION_NOT_FOUND"}:
        status_code = 404
    elif error.code in {
        "RUNTIME_SCHEMA_UNSUPPORTED",
        "RUNTIME_SOURCE_NOT_GRANTED",
        "RUNTIME_EVENT_TYPE_MISMATCH",
        "RUNTIME_PAYLOAD_INVALID",
        "RUNTIME_CAPABILITY_UNREGISTERED",
        "RUNTIME_BATCH_COUNT_INVALID",
        "RUNTIME_BATCH_SEQUENCE_INVALID",
        "RUNTIME_OPEN_INVALID",
        "RUNTIME_OPEN_MODE_INVALID",
        "RUNTIME_PRODUCER_EPOCH_INVALID",
    }:
        status_code = 422
    elif error.code in {"RUNTIME_EVENT_TOO_LARGE", "RUNTIME_BATCH_TOO_LARGE"}:
        status_code = 413
    else:
        status_code = error.status_code
    return HTTPException(
        status_code=status_code,
        detail={"message": error.message, "code": error.code},
    )


def _utc_naive(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _rfc3339_z(value: datetime) -> str:
    return f"{value.replace(tzinfo=timezone.utc).isoformat().replace('+00:00', 'Z')}"


def _runtime_limits(request: Request) -> RuntimeFabricLimits:
    settings = request.app.state.settings
    return RuntimeFabricLimits(
        max_events_per_batch=settings.runtime_fabric_max_events_per_batch,
        max_event_bytes=settings.runtime_fabric_max_event_bytes,
        max_batch_bytes=settings.runtime_fabric_max_batch_bytes,
        max_pending_events=settings.runtime_fabric_max_pending_events,
        max_pending_bytes=settings.runtime_fabric_max_pending_bytes,
        state_ttl_seconds=settings.runtime_fabric_state_ttl_seconds,
        capability_ttl_seconds=settings.runtime_fabric_capability_ttl_seconds,
        provenance_skew_seconds=settings.runtime_fabric_provenance_skew_seconds,
        lease_renew_seconds=settings.runtime_fabric_lease_renew_seconds,
        lease_ttl_seconds=settings.runtime_fabric_lease_ttl_seconds,
    )


def _runtime_lease_token_deriver(request: Request):
    settings = request.app.state.settings
    return lambda material: f"rwl_{purpose_hmac('runtime-lease:v1', material, settings)}"


def _runtime_fabric_advertisement(request: Request) -> dict[str, object]:
    limits = _runtime_limits(request)
    return {
        "enabled": bool(request.app.state.settings.runtime_fabric_enabled),
        "protocol_version": "1",
        "supported_payload_schemas": sorted([*STATE_SCHEMAS, CAPABILITY_SCHEMA, TIMELINE_SCHEMA]),
        "limits": {
            "max_events_per_batch": limits.max_events_per_batch,
            "max_event_bytes": limits.max_event_bytes,
            "max_batch_bytes": limits.max_batch_bytes,
            "max_pending_events": limits.max_pending_events,
            "max_pending_bytes": limits.max_pending_bytes,
        },
        "ttl_seconds": {
            "structured_state": limits.state_ttl_seconds,
            "capability": limits.capability_ttl_seconds,
        },
    }


def _enqueue_due_schedules(db: DbSession, worker: Worker) -> None:
    now = utcnow()
    schedules = (
        db.query(Schedule)
        .filter(Schedule.space_id == worker.space_id)
        .filter(Schedule.enabled.is_(True))
        .filter(Schedule.next_run_at.is_not(None))
        .filter(Schedule.next_run_at <= now)
        .filter((Schedule.target_worker_id == worker.worker_id) | (Schedule.target_worker_id.is_(None)))
        .order_by(Schedule.next_run_at.asc())
        .all()
    )
    for schedule in schedules:
        try:
            delegated_actor = revalidate_schedule_authorization(db, schedule)
        except HTTPException:
            schedule.enabled = False
            schedule.next_run_at = None
            schedule.updated_at = now
            write_event(db, space_id=worker.space_id, actor_type="system", actor_id="resource-access", source_type="schedule", source_id=schedule.schedule_id, event_type="schedule.disabled", level="warning", payload={"reason": "resource_access_revoked"})
            continue
        if schedule.job_kind not in ALLOWED_JOB_KINDS or schedule.job_kind in {"file_transfer_prepare", "file_transfer_apply"}:
            schedule.enabled = False
            schedule.next_run_at = None
            schedule.updated_at = now
            write_event(
                db,
                space_id=worker.space_id,
                actor_type="system",
                actor_id="scheduler",
                source_type="schedule",
                source_id=schedule.schedule_id,
                event_type="schedule.disabled",
                level="warning",
                payload={"reason": "job_kind_not_allowed", "job_kind": schedule.job_kind},
            )
            continue

        payload = loads_json(schedule.payload_json, {})
        if not isinstance(payload, dict):
            payload = {}
        payload["schedule_id"] = schedule.schedule_id
        raw_sid = payload.get("target_session_id") or payload.get("session_id")
        raw_root = payload.get("workspace_root")
        job = Job(
            space_id=worker.space_id,
            kind=schedule.job_kind,
            target_session_id=raw_sid.strip() if isinstance(raw_sid, str) and raw_sid.strip() else None,
            worker_id=schedule.target_worker_id or worker.worker_id,
            backend=schedule.backend,
            workspace_root=raw_root.strip() if isinstance(raw_root, str) and raw_root.strip() else None,
            namespace=schedule.namespace,
            created_by=schedule.created_by,
        )
        set_job_bodies(db, job, payload_json=dumps_json(payload))
        db.add(job)
        db.flush()
        capture_job_authorization(db, job, delegated_actor)
        schedule.last_run_at = now
        schedule.next_run_at = now + timedelta(seconds=schedule.interval_seconds)
        schedule.updated_at = now
        write_event(
            db,
            space_id=worker.space_id,
            actor_type="system",
            actor_id="scheduler",
            source_type="schedule",
            source_id=schedule.schedule_id,
            event_type="schedule.enqueue",
            payload={"job_id": job.job_id, "job_kind": job.kind, "worker_id": job.worker_id},
        )


def _session_has_running_job(db: DbSession, session_id: str | None, space_id: str | None) -> bool:
    if not session_id:
        return False
    return (
        db.query(Job.job_id)
        .filter(Job.space_id == space_id)
        .filter(Job.target_session_id == session_id)
        .filter(Job.status == "running")
        .first()
        is not None
    )


def _session_is_running(db: DbSession, session_id: str | None, space_id: str | None) -> bool:
    if not session_id:
        return False
    session = db.query(AgentSession).filter(AgentSession.space_id == space_id, AgentSession.session_id == session_id).one_or_none()
    if session is None or session.status != "running":
        return False
    if session.last_activity_at is None:
        return True
    runtime_busy_seconds = max(get_settings().claimed_job_stale_seconds * 2, 1800)
    return session.last_activity_at + timedelta(seconds=runtime_busy_seconds) > utcnow()


def _job_is_claimable(db: DbSession, job: Job) -> bool:
    if job.kind not in SIDECAR_JOB_KINDS and _session_has_running_job(db, job.target_session_id, job.space_id):
        return False
    if job.kind == "session_input" and _session_is_running(db, job.target_session_id, job.space_id):
        return False
    return True


def _work_step_lease_http_error(error: OrchestrationServiceError) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "message": "Work Step lease is no longer valid",
            "code": str(error),
        },
    )


def _job_transition_time(job: Job) -> datetime:
    """A clock correction must not put a claim or result before its job."""
    return max(utcnow(), job.created_at, job.updated_at, job.claimed_at or datetime.min)


def _fence_invalid_work_step_job(
    db: DbSession, job: Job, worker: Worker, error: OrchestrationServiceError
) -> None:
    now = _job_transition_time(job)
    code = str(error)
    job.status = "failed"
    update_job_bodies(db, job, error_text=code)
    job.completed_at = now
    job.updated_at = now
    execution = (
        db.query(AgentTaskExecution)
        .filter(
            AgentTaskExecution.space_id == worker.space_id,
            AgentTaskExecution.job_id == job.job_id,
        )
        .one_or_none()
    )
    if execution is not None:
        execution.status = "failed"
        execution.updated_at = now
    WorkStepLeaseService(db).fence_job_lease(
        space_id=str(worker.space_id), job=job, terminal_reason=code
    )
    if job.target_session_id and job.kind == "session_input":
        session = (
            db.query(AgentSession)
            .filter(
                AgentSession.space_id == job.space_id,
                AgentSession.session_id == job.target_session_id,
            )
            .one_or_none()
        )
        if session is not None:
            set_session_status(session, "failed", source="orchestration", at=now)
            session.updated_at = now
    write_event(
        db,
        space_id=worker.space_id,
        actor_type="system",
        actor_id="orchestration",
        source_type="job",
        source_id=job.job_id,
        event_type="orchestration.job.fenced",
        level="warning",
        payload={"reason": code, "worker_id": worker.worker_id},
    )
    db.flush()


def _job_has_valid_work_step_lease(
    db: DbSession, job: Job, worker: Worker
) -> bool:
    service = WorkStepLeaseService(db)
    try:
        service.validate_job_lease(
            space_id=str(worker.space_id), worker_id=worker.worker_id, job=job
        )
        return True
    except OrchestrationServiceError as error:
        _fence_invalid_work_step_job(db, job, worker, error)
        return False


def _require_valid_work_step_lease(
    db: DbSession, job: Job, worker: Worker
) -> None:
    try:
        WorkStepLeaseService(db).validate_job_lease(
            space_id=str(worker.space_id), worker_id=worker.worker_id, job=job
        )
    except OrchestrationServiceError as error:
        _fence_invalid_work_step_job(db, job, worker, error)
        db.commit()
        raise _work_step_lease_http_error(error) from error


def _job_updates_target_session(job: Job) -> bool:
    return job.kind == "session_input"


def _job_updates_runtime_metadata(job: Job) -> bool:
    return job.kind in FAST_SESSION_JOB_KINDS


def _touch_session_activity(
    session: AgentSession,
    *,
    at: datetime | None = None,
    message: str | None = None,
    role: str | None = None,
    summary: str | None = None,
) -> datetime:
    touched_at = at or utcnow()
    session.last_activity_at = max(touched_at, session.last_activity_at or datetime.min)
    session.updated_at = max(touched_at, session.updated_at or datetime.min)
    if message is not None:
        session.last_message = message
    if role is not None:
        session.last_role = role
    if summary is not None:
        session.activity_summary = summary
    return touched_at


def _attach_btw_result(db: DbSession, job: Job, session: AgentSession, result_text: str) -> None:
    payload = loads_json(resolve_job_payload_json(db, job), {})
    if not isinstance(payload, dict):
        payload = {}
    prompt = payload.get("prompt") if isinstance(payload.get("prompt"), str) else ""
    upsert_timeline_items(
        db,
        session.session_id,
        [
            {
                "item_type": "assistant_message",
                "role": "assistant",
                "text": result_text,
                "payload": {
                    "source": "btw",
                    "job_id": job.job_id,
                    "prompt": prompt,
                },
            }
        ],
        space_id=session.space_id,
    )
    sync_session_from_timeline(db, session)


def _update_fast_mode_runtime_metadata(session: AgentSession, job: Job, result_text: str, *, at: datetime) -> None:
    payload = loads_json(result_text, {})
    if not isinstance(payload, dict):
        payload = {}
    current = loads_json(session.runtime_metadata_json, {})
    if not isinstance(current, dict):
        current = {}
    fast_mode = {
        "state": str(payload.get("state") or "unknown"),
        "service_tier": payload.get("service_tier"),
        "reasoning_effort": payload.get("reasoning_effort"),
        "raw": payload.get("raw") if isinstance(payload.get("raw"), dict) else {},
        "job_id": job.job_id,
        "observed_at": at.isoformat().replace("+00:00", "Z"),
        "supported": session.backend.strip().lower() == "codex",
    }
    current["fast_mode"] = fast_mode
    session.runtime_metadata_json = dumps_json(current)
    session.updated_at = at


def _recover_stale_running_jobs(db: DbSession, worker_id: str, space_id: str | None = None) -> int:
    return recover_stale_running_jobs(db, worker_id, space_id)


def _recover_orphaned_running_jobs(db: DbSession, worker_id: str, space_id: str | None, active_job_ids: list[str]) -> int:
    return recover_orphaned_running_jobs(db, worker_id, space_id, active_job_ids)


def _touch_deferred_running_jobs(
    db: DbSession,
    worker_id: str,
    space_id: str | None,
    deferred_job_ids: list[str] | None,
) -> int:
    return touch_deferred_running_jobs(db, worker_id, space_id, deferred_job_ids)


def _compact_choice_label(value: str, limit: int = 120) -> str:
    label = re.sub(r"^[`*_~\s]+|[`*_~\s]+$", "", " ".join(value.split()))
    return f"{label[: limit - 1]}…" if len(label) > limit else label


def _extract_plan_choices(result_text: str) -> list[dict[str, str]]:
    lines = result_text.splitlines()
    marker_index = next((index for index, line in enumerate(lines) if PLAN_OPTIONS_MARKER in line), -1)
    candidate_lines = lines[marker_index + 1 :] if marker_index >= 0 else []
    choices: list[dict[str, str]] = []
    for line in candidate_lines:
        if len(choices) >= 6:
            break
        match = PLAN_CHOICE_RE.match(line)
        if match is None:
            if choices and line.strip():
                break
            continue
        label = _compact_choice_label(match.group("label"))
        if not label:
            continue
        choices.append({"id": f"choice_{len(choices) + 1}", "label": label})
    return choices or [
        {"id": "execute", "label": "按这个计划执行"},
        {"id": "revise", "label": "调整计划"},
    ]


def _ensure_plan_result_timeline_item(db: DbSession, job: Job, session: AgentSession, result_text: str) -> None:
    if not result_text.strip():
        return
    payload = loads_json(resolve_job_payload_json(db, job), {})
    if not isinstance(payload, dict) or payload.get("reply_mode") != "plan":
        return
    existing = (
        db.query(AgentTimeline)
        .filter(AgentTimeline.space_id == session.space_id)
        .filter(AgentTimeline.session_id == session.session_id)
        .filter(AgentTimeline.item_type == "assistant_message")
        .filter(AgentTimeline.role == "assistant")
        .filter(AgentTimeline.text == result_text)
        .first()
    )
    if existing is not None:
        return
    upsert_timeline_items(
        db,
        session.session_id,
        [
            {
                "item_type": "assistant_message",
                "role": "assistant",
                "text": result_text,
                "payload": {
                    "source": "job_complete_plan_result",
                    "job_id": job.job_id,
                    "reply_mode": "plan",
                    "native_plan_mode": payload.get("native_plan_mode") is True,
                },
            }
        ],
        space_id=session.space_id,
    )
    sync_session_from_timeline(db, session)


def _create_plan_choice_permission(db: DbSession, job: Job, session: AgentSession, result_text: str) -> bool:
    payload = loads_json(resolve_job_payload_json(db, job), {})
    if not isinstance(payload, dict) or payload.get("reply_mode") != "plan":
        return False
    if payload.get("native_plan_mode") is True:
        permission = ensure_codex_plan_exit_permission(
            db,
            session,
            plan_text=result_text,
            source_type="job",
            job_id=job.job_id,
            raw_prompt=payload.get("raw_prompt") if isinstance(payload.get("raw_prompt"), str) else "",
        )
        return permission is not None and permission.status == "pending"
    permission = AgentPermission(
        space_id=session.space_id,
        session_id=session.session_id,
        worker_id=session.worker_id,
        backend=session.backend,
        kind="question",
        title="选择下一步执行方式",
        description="计划已生成，选择一个方向后 AgentHub 会继续投递到当前 session。",
        detail_json=dumps_json(
            {
                "source": "plan_result",
                "job_id": job.job_id,
                "raw_prompt": payload.get("raw_prompt") if isinstance(payload.get("raw_prompt"), str) else "",
            }
        ),
        actions_json=dumps_json({"choices": _extract_plan_choices(result_text)}),
        status="pending",
        response_json=dumps_json({}),
    )
    db.add(permission)
    db.flush()
    set_session_status(session, "needs_reply", source="permission")
    _touch_session_activity(
        session,
        message=result_text or session.last_message,
        role="assistant",
        summary="等待你选择下一步执行方式",
    )
    write_event(
        db,
        space_id=session.space_id,
        actor_type="system",
        actor_id="plan-mode",
        source_type="permission",
        source_id=permission.permission_id,
        event_type="permission.request",
        payload={"session_id": session.session_id, "kind": permission.kind, "job_id": job.job_id},
    )
    return True


def _file_job_creator_is_authorized(db: DbSession, job: Job) -> bool:
    if not job.created_by or not job.space_id:
        return False
    return db.query(SpaceMembership.id).join(User, User.id == SpaceMembership.user_id).join(
        Space, Space.space_id == SpaceMembership.space_id,
    ).filter(
        User.id == job.created_by, User.is_active.is_(True),
        SpaceMembership.space_id == job.space_id,
        SpaceMembership.role.in_(("operator", "admin", "owner")),
        Space.archived_at.is_(None),
    ).first() is not None


@router.post("/api/internal/jobs/claim")
def claim_job(
    payload: ClaimJobIn,
    response: Response,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    worker = _assert_worker_binding(actor, payload.worker_id)
    if worker.status == "offline":
        response.status_code = 204
        return None
    inference_only = inference_only_worker(worker)
    if not inference_only:
        _enqueue_due_schedules(db, worker)
    if payload.deferred_job_ids is not None:
        _touch_deferred_running_jobs(db, worker.worker_id, worker.space_id, payload.deferred_job_ids)
    _recover_stale_running_jobs(db, worker.worker_id, worker.space_id)
    candidates = (
        db.query(Job)
        .filter(Job.space_id == worker.space_id)
        .filter(Job.status == "queued")
        .filter((Job.worker_id == payload.worker_id) | (Job.worker_id.is_(None)))
        .order_by(Job.priority.asc(), Job.created_at.asc())
    )
    if inference_only:
        candidates = candidates.filter(Job.kind == "assistant_inference", Job.worker_id == worker.worker_id)
    job = None
    for candidate in candidates.all():
        try:
            revalidate_job_authorization(db, candidate)
        except HTTPException:
            candidate.status = "failed"
            update_job_bodies(db, candidate, error_text="Job authorization is no longer valid; submit a new job")
            candidate.completed_at = candidate.updated_at = _job_transition_time(candidate)
            write_event(db, space_id=worker.space_id, actor_type="system", actor_id="resource-access", source_type="job", source_id=candidate.job_id, event_type="job.fail", level="warning", payload={"code": "RESOURCE_ACCESS_REVOKED"})
            continue
        if not _job_has_valid_work_step_lease(db, candidate, worker) or not _job_is_claimable(db, candidate):
            continue
        if candidate.kind.startswith("file_"):
            try:
                if not _file_job_creator_is_authorized(db, candidate):
                    raise HTTPException(status_code=403, detail={
                        "message": "File job creator no longer has access", "code": "FILE_ACCESS_REVOKED",
                    })
                if not candidate.worker_id or not candidate.workspace_root:
                    raise ValueError("Missing file job target")
                _, candidate.workspace_root = _require_workspace(db, actor, WorkspaceFileTargetIn(
                    worker_id=candidate.worker_id, workspace_root=candidate.workspace_root,
                ), allow_descendant=True)
            except (HTTPException, ValueError) as exc:
                code = exc.detail.get("code", "WORKSPACE_ROOT_NOT_ALLOWED") if isinstance(exc, HTTPException) and isinstance(exc.detail, dict) else "WORKSPACE_ROOT_NOT_ALLOWED"
                candidate.status = "failed"
                update_job_bodies(db, candidate, error_text="File job authorization is no longer valid")
                candidate.completed_at = candidate.updated_at = _job_transition_time(candidate)
                write_event(db, space_id=worker.space_id, actor_type="system", actor_id="file-access",
                            source_type="job", source_id=candidate.job_id, event_type="job.fail",
                            level="warning", payload={"kind": candidate.kind, "code": code})
                continue
        job = candidate
        break
    if job is None:
        db.commit()
        response.status_code = 204
        return None
    job.worker_id = payload.worker_id
    job.status = "running"
    now = _job_transition_time(job)
    job.claimed_at = now
    job.updated_at = now
    project_task_job_lifecycle(
        db, job, state="running", at=now,
        work_graph_enabled=request.app.state.settings.work_graph_canonical_projection_enabled,
        work_graph_shadow_enabled=request.app.state.settings.work_graph_shadow_projection_enabled,
    )
    target_session = (
        db.query(AgentSession)
        .filter(AgentSession.space_id == job.space_id, AgentSession.session_id == job.target_session_id)
        .one_or_none()
        if job.target_session_id
        else None
    )
    if target_session and _job_updates_target_session(job):
        set_session_status(target_session, "running", source="job", at=now)
        _touch_session_activity(target_session, at=now, summary=target_session.activity_summary or "worker 已领取，正在运行")
    write_event(
        db,
        space_id=worker.space_id,
        actor_type="worker",
        actor_id=worker.worker_id,
        source_type="job",
        source_id=job.job_id,
        event_type="job.claim",
        payload={"kind": job.kind},
    )
    serialized = job_out(
        job,
        include_private_payload=True,
        session_role=target_session.session_role if target_session else None,
        subagent_role=target_session.subagent_role if target_session else None,
    )
    private_payload = serialized.get("payload")
    if (target_session is not None and isinstance(private_payload, dict)
            and "work_execution" not in private_payload):
        serialized["payload"] = {
            **serialized["payload"],
            "session_role": target_session.session_role,
            "subagent_role": target_session.subagent_role,
        }
    serialized["work_lease"] = WorkStepLeaseService(db).job_lease_watchdog(
        space_id=job.space_id, worker_id=worker.worker_id, job=job,
    )
    if job.kind == "workspace_verify" or (isinstance(private_payload, dict)
            and isinstance(private_payload.get("work_execution"), dict)
            and private_payload["work_execution"].get("commit_required")):
        from agenthub_protocol.verification import claim_signature
        serialized["verification_signature"] = claim_signature(serialized, worker.token_hash)
    db.commit()
    return {"job": serialized}


@router.post("/api/internal/jobs/{job_id}/complete")
def complete_job(
    job_id: str,
    payload: CompleteJobIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    worker = _assert_worker_binding(actor, payload.worker_id)
    job = db.query(Job).filter(Job.space_id == worker.space_id, Job.job_id == job_id).one_or_none()
    if job is None:
        raise HTTPException(status_code=404, detail={"message": "Job not found", "code": "JOB_NOT_FOUND"})
    if job.worker_id != worker.worker_id:
        raise HTTPException(status_code=403, detail={"message": "Job is not claimed by this worker", "code": "JOB_WORKER_MISMATCH"})
    if job.status != "running":
        raise HTTPException(status_code=409, detail={"message": "Job is not running", "code": "JOB_STATE_INVALID"})
    _require_valid_work_step_lease(db, job, worker)
    revalidate_job_authorization(db, job)
    if job.kind == "workspace_prepare":
        from app.work_preparation_service import finalize_workspace_preparation
        from app.workspace_graph_service import WorkspaceGraphServiceError
        try:
            # Validation can provision a RepositoryRef before binding fails.
            # Roll that entire observation back while retaining the outer Job
            # transaction needed to record a definitive, visible failure.
            with db.begin_nested():
                finalize_workspace_preparation(db, job, payload.result_text or "")
        except (WorkspaceGraphServiceError, HTTPException) as error:
            if isinstance(error, HTTPException):
                code = error.detail.get("code") if isinstance(error.detail, dict) else None
                if error.status_code not in {409, 422} or not isinstance(code, str) or not code.startswith(("WORKSPACE_", "WORK_PREPARATION_")):
                    raise
                status_code = error.status_code
            else:
                code, status_code = str(error), 409
            # Store a stable code only, never the reported root, observation or
            # exception body. A concurrent cancel/terminal callback wins the CAS.
            if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,95}", code):
                code = "WORK_PREPARATION_REJECTED"
            now = _job_transition_time(job)
            changed = db.query(Job).filter(Job.space_id == worker.space_id, Job.job_id == job_id,
                Job.worker_id == worker.worker_id, Job.kind == "workspace_prepare", Job.status == "running").update(
                    {Job.status: "failed", Job.completed_at: now, Job.updated_at: now}, synchronize_session=False)
            if changed != 1:
                db.rollback()
                raise HTTPException(status_code=409, detail={"code": "JOB_STATE_INVALID", "message": "Job is not running"}) from None
            db.refresh(job)
            update_job_bodies(db, job, result_text=None, error_text=code)
            job.updated_at = now
            write_event(db, space_id=worker.space_id, actor_type="worker", actor_id=worker.worker_id,
                source_type="job", source_id=job_id, event_type="job.fail", level="warning",
                payload={"kind": "workspace_prepare", "code": code})
            db.commit()
            raise HTTPException(status_code=status_code, detail={"code": code,
                "message": "Workspace preparation was rejected; prepare again after resolving the conflict",
                "job_id": job_id, "job_terminal_status": "failed"}) from None
    result_text = payload.result_text
    passed = True
    if job.kind == "session_input":
        envelope = loads_json(resolve_job_payload_json(db, job), {}).get("work_execution")
        if isinstance(envelope, dict) and envelope.get("commit_required"):
            from app.workspace_verification import record_commit
            try:
                result_text = record_commit(db, job, envelope["commit_required"], result_text or "")
            except (ValueError, RecursionError) as error:
                db.rollback()
                raise HTTPException(status_code=422, detail={
                    "code": "WORK_WRITER_COMMIT_INVALID", "message": "Missing or invalid writer commit",
                }) from error
    if job.kind == "workspace_verify":
        from app.workspace_verification import finalize_verification_result
        try:
            report = finalize_verification_result(db, job, result_text or "")
        except (ValueError, RecursionError) as error:
            db.rollback()
            raise HTTPException(status_code=422, detail={
                "code": "WORK_VERIFICATION_RESULT_INVALID", "message": "Invalid verification report",
            }) from error
        result_text = json.dumps(report, sort_keys=True, separators=(",", ":"))
        passed = report["passed"]
    job.status = "succeeded" if passed else "failed"
    update_job_bodies(db, job, result_text=result_text,
                      error_text=None if passed else "WORK_VERIFICATION_FAILED")
    now = _job_transition_time(job)
    job.completed_at = now
    job.updated_at = now
    if job.target_session_id and job.kind == "session_btw":
        session = db.query(AgentSession).filter(AgentSession.space_id == job.space_id, AgentSession.session_id == job.target_session_id).one_or_none()
        if session:
            preserved_status = session.status
            _attach_btw_result(db, job, session, result_text or "")
            set_session_status(session, preserved_status, source="job", at=now)
            _touch_session_activity(session, at=now)
    elif job.target_session_id and _job_updates_runtime_metadata(job):
        session = db.query(AgentSession).filter(AgentSession.space_id == job.space_id, AgentSession.session_id == job.target_session_id).one_or_none()
        if session:
            _update_fast_mode_runtime_metadata(session, job, result_text or "", at=now)
    elif job.target_session_id and _job_updates_target_session(job):
        session = db.query(AgentSession).filter(AgentSession.space_id == job.space_id, AgentSession.session_id == job.target_session_id).one_or_none()
        if session:
            _ensure_plan_result_timeline_item(db, job, session, result_text or "")
            _touch_session_activity(
                session,
                at=now,
                message=result_text or session.last_message,
                role="assistant",
                summary=result_text or session.activity_summary,
            )
            if not _create_plan_choice_permission(db, job, session, result_text or ""):
                set_session_status(session, "ready", source="job", at=now)
            ensure_session_summary_timeline_row(db, session)
            if (
                (session.backend or "").strip().lower() == "codex"
                and session.archived_at is None
                and re.search(r"</?\s*proposed_plan\b", strip_ansi(result_text or ""), flags=re.IGNORECASE)
            ):
                ensure_missing_codex_plan_exit_permission_from_session_timeline(
                    db,
                    session,
                    source_type="job",
                )
    project_task_job_lifecycle(
        db,
        job,
        state=job.status,
        at=now,
        detail_text=result_text or "",
        work_graph_enabled=request.app.state.settings.work_graph_canonical_projection_enabled,
        work_graph_shadow_enabled=request.app.state.settings.work_graph_shadow_projection_enabled,
    )
    WorkStepLeaseService(db).release_job_lease(
        space_id=str(worker.space_id),
        worker_id=worker.worker_id,
        job=job,
        terminal_reason=f"job_{job.status}",
    )
    write_event(
        db,
        space_id=worker.space_id,
        actor_type="worker",
        actor_id=worker.worker_id,
        source_type="job",
        source_id=job.job_id,
        event_type="job.complete" if passed else "job.fail",
    )
    db.commit()
    return {"job": job_out(job)}


@router.post("/api/internal/jobs/{job_id}/fail")
def fail_job(
    job_id: str,
    payload: FailJobIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    worker = _assert_worker_binding(actor, payload.worker_id)
    job = db.query(Job).filter(Job.space_id == worker.space_id, Job.job_id == job_id).one_or_none()
    if job is None:
        raise HTTPException(status_code=404, detail={"message": "Job not found", "code": "JOB_NOT_FOUND"})
    if job.worker_id != worker.worker_id:
        raise HTTPException(status_code=403, detail={"message": "Job is not claimed by this worker", "code": "JOB_WORKER_MISMATCH"})
    if job.status != "running":
        raise HTTPException(status_code=409, detail={"message": "Job is not running", "code": "JOB_STATE_INVALID"})
    _require_valid_work_step_lease(db, job, worker)
    now = _job_transition_time(job)
    should_retry, retry_attempt = schedule_snapshot_job_retry(
        job, error_text=payload.error_text, at=now, db=db
    )
    if should_retry:
        write_event(
            db,
            space_id=worker.space_id,
            actor_type="worker",
            actor_id=worker.worker_id,
            source_type="job",
            source_id=job.job_id,
            event_type="job.retry_scheduled",
            level="warning",
            payload={
                "error": payload.error_text,
                "attempt": retry_attempt,
                "max_attempts": SNAPSHOT_JOB_MAX_ATTEMPTS,
            },
        )
        db.commit()
        return {"job": job_out(job)}
    job.status = "failed"
    update_job_bodies(db, job, error_text=payload.error_text)
    job.completed_at = now
    job.updated_at = now
    if job.target_session_id and _job_updates_runtime_metadata(job):
        session = db.query(AgentSession).filter(AgentSession.space_id == job.space_id, AgentSession.session_id == job.target_session_id).one_or_none()
        if session:
            _update_fast_mode_runtime_metadata(
                session,
                job,
                dumps_json(
                    {
                        "state": "unknown",
                        "service_tier": None,
                        "reasoning_effort": None,
                        "raw": {},
                        "error": payload.error_text,
                    }
                ),
                at=now,
            )
    if job.target_session_id and _job_updates_target_session(job):
        session = db.query(AgentSession).filter(AgentSession.space_id == job.space_id, AgentSession.session_id == job.target_session_id).one_or_none()
        if session:
            set_session_status(session, "failed", source="job", at=now)
            _touch_session_activity(
                session,
                at=now,
                message=payload.error_text or session.last_message,
                role="system",
                summary=payload.error_text or session.activity_summary,
            )
            ensure_session_summary_timeline_row(db, session)
    project_task_job_lifecycle(
        db,
        job,
        state="failed",
        at=now,
        detail_text=payload.error_text or "",
        work_graph_enabled=request.app.state.settings.work_graph_canonical_projection_enabled,
        work_graph_shadow_enabled=request.app.state.settings.work_graph_shadow_projection_enabled,
    )
    WorkStepLeaseService(db).release_job_lease(
        space_id=str(worker.space_id),
        worker_id=worker.worker_id,
        job=job,
        terminal_reason="job_failed",
    )
    write_event(
        db,
        space_id=worker.space_id,
        actor_type="worker",
        actor_id=worker.worker_id,
        source_type="job",
        source_id=job.job_id,
        event_type="job.fail",
        level="warning",
        payload={"kind": job.kind, "code": "FILE_JOB_FAILED"} if job.kind.startswith("file_") else {"error": payload.error_text},
    )
    db.commit()
    return {"job": job_out(job)}


def _discovered_session_change_fingerprint(session: AgentSession) -> tuple[object, ...]:
    return (
        _session_visibility_fingerprint(session),
        session.execution_status,
        session.execution_status_seq,
        session.attention_status,
        session.attention_reason,
        session.attention_revision,
        session.runtime_metadata_json,
        session.metadata_json,
    )


@router.post("/api/internal/sessions/discovered")
def discovered_sessions(
    payload: DiscoveredSessionsIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    worker = _assert_worker_binding(actor, payload.worker_id)
    from app.privacy_deletion import session_content_deleted
    sessions = []
    changed_count = 0
    unique_sessions = {}
    for item in payload.sessions:
        unique_sessions.setdefault(item.session_id, item)
    candidate_sids = [
        sid for sid, item in unique_sessions.items() if item.worker_id == worker.worker_id
    ]
    existing_by_sid: dict[str, AgentSession] = {}
    if candidate_sids:
        for chunk_start in range(0, len(candidate_sids), 500):
            chunk = candidate_sids[chunk_start : chunk_start + 500]
            for row in (
                db.query(AgentSession)
                .filter(
                    AgentSession.space_id == worker.space_id,
                    AgentSession.session_id.in_(chunk),
                )
                .all()
            ):
                existing_by_sid[row.session_id] = row
    for item in unique_sessions.values():
        if item.worker_id != worker.worker_id:
            raise HTTPException(status_code=400, detail={"message": "Discovered session worker mismatch", "code": "SESSION_WORKER_MISMATCH"})
        if session_content_deleted(db, worker.space_id, item.session_id):
            continue
        existing = existing_by_sid.get(item.session_id)
        before_fp = None if existing is None else _discovered_session_change_fingerprint(existing)
        before_updated_at = None if existing is None else existing.updated_at
        upserted = upsert_session(
            db,
            item,
            space_id=worker.space_id,
            sanitize_subagent_privileges=True,
        )
        if (
            before_fp is None
            or upserted.updated_at != before_updated_at
            or _discovered_session_change_fingerprint(upserted) != before_fp
        ):
            changed_count += 1
        sessions.append(upserted)
    for session in sessions:
        run_shadow_operation(
            db,
            enabled=request.app.state.settings.runtime_fabric_shadow_enabled,
            space_id=worker.space_id,
            worker_id=worker.worker_id,
            operation="session_discovery",
            callback=lambda session=session: RuntimeCompatibilityService(
                db,
                limits=_runtime_limits(request),
            ).observe_session(session),
        )
    now = utcnow()
    if should_emit_sampled_telemetry_event(
        db,
        space_id=worker.space_id,
        source_id=worker.worker_id,
        event_type="session.discovery",
        force=(changed_count > 0),
        now=now,
    ):
        write_event(
            db,
            space_id=worker.space_id,
            actor_type="worker",
            actor_id=worker.worker_id,
            source_type="session",
            source_id=worker.worker_id,
            event_type="session.discovery",
            payload={"count": len(sessions), "changed_count": changed_count},
        )
    db.commit()
    return {"items": [{"session_id": session.session_id} for session in sessions]}


@router.post("/api/internal/runtime/v1/open")
def runtime_open(
    payload: RuntimeOpenIn,
    request: Request,
    response: Response,
    db: DbSession,
    actor: Actor = Depends(require_worker),
    runtime_lease: str | None = Header(default=None, alias="X-AgentHub-Runtime-Lease"),
):
    worker = _assert_worker_binding(actor, payload.worker_id)
    from app.privacy_deletion import guard_session_content
    guard_session_content(db, worker.space_id, payload.compat_session_id, lock=True)
    if worker.space_id is None:
        raise HTTPException(
            status_code=409,
            detail={"message": "Worker has no tenant binding", "code": "WORKER_SPACE_REQUIRED"},
        )
    command = RuntimeOpenCommand(
        space_id=worker.space_id,
        worker_id=worker.worker_id,
        producer_epoch=payload.producer_epoch,
        provider=payload.provider,
        provider_scope_ref=payload.provider_scope_ref,
        provider_conversation_ref=payload.provider_conversation_ref,
        provider_runtime_ref=payload.provider_runtime_ref,
        compat_session_id=payload.compat_session_id,
        adapter_name=payload.adapter.name,
        adapter_version=payload.adapter.version,
        protocol_version=payload.protocol_version,
        mode=payload.mode,
        open_idempotency_key=payload.open_idempotency_key,
        previous_runtime_id=payload.previous.runtime_id,
        previous_generation=payload.previous.generation,
    )
    limits = _runtime_limits(request)
    try:
        opened = RuntimeFabricService(
            db,
            limits=limits,
            token_deriver=_runtime_lease_token_deriver(request),
        ).open(
            command,
            previous_lease_token=runtime_lease,
        )
    except RuntimeFabricError as error:
        raise _runtime_http_error(error) from error
    response.headers["Cache-Control"] = "no-store"
    return {
        "conversation_id": opened.conversation_id,
        "runtime_id": opened.runtime_id,
        "generation": opened.generation,
        "producer_epoch": opened.producer_epoch,
        "lease_token": opened.lease_token,
        "lease_revision": opened.lease_revision,
        "lease_renew_by": _rfc3339_z(opened.lease_renew_by),
        "lease_expires_at": _rfc3339_z(opened.lease_expires_at),
        "projection_revision": opened.projection_revision,
        "reattached": opened.reattached,
        "protocol_version": "1",
        "supported_payload_schemas": sorted([*STATE_SCHEMAS, CAPABILITY_SCHEMA, TIMELINE_SCHEMA]),
        "limits": {
            "max_events_per_batch": limits.max_events_per_batch,
            "max_event_bytes": limits.max_event_bytes,
            "max_batch_bytes": limits.max_batch_bytes,
            "max_pending_events": limits.max_pending_events,
            "max_pending_bytes": limits.max_pending_bytes,
        },
        "ttl_seconds": {
            "structured_state": limits.state_ttl_seconds,
            "capability": limits.capability_ttl_seconds,
        },
    }


@router.post("/api/internal/runtime/v1/events")
def runtime_events(
    payload: RuntimeEventBatchIn,
    request: Request,
    response: Response,
    db: DbSession,
    actor: Actor = Depends(require_worker),
    runtime_lease: str = Header(alias="X-AgentHub-Runtime-Lease"),
):
    worker = _assert_worker_binding(actor, payload.worker_id)
    from app.privacy_deletion import guard_runtime_content
    guard_runtime_content(db, worker.space_id, payload.runtime_id)
    if worker.space_id is None:
        raise HTTPException(
            status_code=409,
            detail={"message": "Worker has no tenant binding", "code": "WORKER_SPACE_REQUIRED"},
        )
    batch = RuntimeEventBatch(
        batch_id=payload.batch_id,
        space_id=worker.space_id,
        worker_id=worker.worker_id,
        runtime_id=payload.runtime_id,
        generation=payload.generation,
        producer_epoch=payload.producer_epoch,
        stream_id=payload.stream_id,
        first_seq=payload.first_seq,
        last_seq=payload.last_seq,
        events=tuple(
            RuntimeEventInput(
                seq=event.seq,
                event_id=event.event_id,
                provider_event_id=event.provider_event_id,
                event_type=event.event_type,
                source=event.source,
                payload_schema=event.payload_schema,
                provider_at=_utc_naive(event.provider_at),
                observed_at=_utc_naive(event.observed_at),
                payload=event.payload,
            )
            for event in payload.events
        ),
    )
    limits = _runtime_limits(request)
    try:
        accepted = RuntimeFabricService(db, limits=limits).accept_events(
            batch,
            lease_token=runtime_lease,
        )
    except RuntimeFabricError as error:
        raise _runtime_http_error(error) from error
    response.headers["Cache-Control"] = "no-store"
    return {
        "status": accepted.status,
        "acked_through": accepted.acked_through,
        "duplicate_sequences": list(accepted.duplicate_sequences),
        "pending_sequences": list(accepted.pending_sequences),
        "missing_sequences": list(accepted.missing_sequences),
        "current_generation": accepted.current_generation,
        "projection_revision": accepted.projection_revision,
        "resync": (
            {"reason": "pending_gap_limit", "from_seq": accepted.acked_through + 1}
            if accepted.status == "resync_required"
            else None
        ),
    }
