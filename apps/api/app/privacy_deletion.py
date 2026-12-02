"""Explicit server-content deletion; local histories and backups are separate copies."""
from datetime import datetime, timezone
from hashlib import sha256

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select, update

from app.core.audit import write_event
from app.core.deps import Actor, DbSession, require_min_role
from app.core.json import dumps_json, loads_json
from app.models import (
    AgentPermission, AgentSession, AgentTaskExecution, AgentTimeline, Event, Job, Memory,
    NotificationDelivery, NotificationRecord, ResourceAccessDelegation,
    RuntimeCapability, RuntimeConversation, RuntimeEventRecord, RuntimeInstance,
    RuntimeProjectionRecord, RuntimeStreamCursor, RuntimeWriterLease,
    WorkArtifactEvidence, WorkCheckpoint, WorkExecutionLink, WorkHandoff, WorkMutationReceipt, utcnow,
)
from app.privacy_deletion_models import SessionPrivacyTombstone
from app.voice_action_models import VoiceActionContext, VoiceActionPreview

router = APIRouter(prefix="/api/privacy/v1", tags=["privacy"])


def _fail(code: str, status: int = 409):
    raise HTTPException(status, detail={"code": code})


def session_content_deleted(db, space_id: str | None, session_id: str) -> bool:
    return bool(space_id and db.get(SessionPrivacyTombstone, (space_id, session_id)) is not None)


def guard_session_content(db, space_id: str | None, session_id: str, *, lock: bool = False):
    if not space_id:
        return
    if lock:
        # Same row lock as deletion: a check before a concurrent delete is insufficient.
        db.execute(update(AgentSession).where(AgentSession.space_id == space_id,
            AgentSession.session_id == session_id).values(updated_at=AgentSession.updated_at))
    if session_content_deleted(db, space_id, session_id):
        _fail("SESSION_CONTENT_DELETED", 410)


def guard_runtime_content(db, space_id: str, runtime_id: str):
    conversation = db.scalar(select(RuntimeConversation).join(RuntimeInstance,
        RuntimeInstance.conversation_id == RuntimeConversation.conversation_id).where(
            RuntimeConversation.space_id == space_id, RuntimeInstance.space_id == space_id,
            RuntimeInstance.runtime_id == runtime_id))
    if conversation is not None:
        guard_session_content(db, space_id, conversation.compat_session_id, lock=True)


class DeleteSessionContentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_updated_at: datetime


def _authorize_deletion(db, actor: Actor, session: AgentSession):
    from app.core.resource_access import (
        _bound_projects,
        _member,
        require_project_access,
        require_worker_access,
    )
    if session.mode == "open_ingest" and not (session.worker_id or "").strip():
        _member(db, actor, "worker.manage")
        return
    require_worker_access(db, actor, session.worker_id, "session.control", session.workspace_root)
    require_worker_access(db, actor, session.worker_id, "worker.manage")
    for project_id in _bound_projects(db, str(actor.space_id), session.worker_id, session.workspace_root):
        require_project_access(db, actor, project_id, "project.manage")


def _receipt(db, actor: Actor, mutation_id: str, digest: str):
    row = db.scalar(select(WorkMutationReceipt).where(WorkMutationReceipt.space_id == actor.space_id,
                                                    WorkMutationReceipt.mutation_id == mutation_id))
    if row is None:
        return None
    if row.operation == "abandon_mutation":
        _fail("MUTATION_ABANDONED")
    if (row.actor_class != "user" or row.actor_id != actor.actor_id
        or row.operation != "privacy.session_content.delete" or row.request_sha256 != digest):
        _fail("MUTATION_ID_CONFLICT")
    return loads_json(row.response_json, {})


@router.post("/sessions/{session_id}/delete")
def delete_session_content(session_id: str, payload: DeleteSessionContentIn, response: Response,
                           db: DbSession, actor: Actor = Depends(require_min_role("admin"))):
    response.headers["Cache-Control"] = "no-store"
    if len(payload.mutation_id.encode("utf-8")) > 128:
        _fail("MUTATION_ID_INVALID", 422)
    session = db.scalar(select(AgentSession).where(AgentSession.space_id == actor.space_id,
                                                  AgentSession.session_id == session_id))
    if session is None:
        _fail("SESSION_NOT_FOUND", 404)
    _authorize_deletion(db, actor, session)
    digest = sha256(dumps_json({"session_id": session_id, **payload.model_dump(mode="json")}).encode()).hexdigest()
    replay = _receipt(db, actor, payload.mutation_id, digest)
    if replay is not None:
        return replay
    db.execute(update(AgentSession).where(AgentSession.id == session.id).values(updated_at=AgentSession.updated_at))
    db.refresh(session)
    _authorize_deletion(db, actor, session)
    replay = _receipt(db, actor, payload.mutation_id, digest)
    if replay is not None:
        return replay
    guard_session_content(db, actor.space_id, session_id)
    expected = payload.expected_updated_at
    if expected.tzinfo is not None:
        expected = expected.astimezone(timezone.utc).replace(tzinfo=None)
    if session.updated_at != expected:
        _fail("SESSION_CONTENT_STALE")
    jobs = list(db.scalars(select(Job).where(Job.space_id == actor.space_id, Job.target_session_id == session_id)))
    if session.status in {"running", "queued", "needs_reply"} or any(job.status in {"queued", "running"} for job in jobs):
        _fail("SESSION_CONTENT_BUSY")
    job_ids = [job.job_id for job in jobs]
    conversations = list(db.scalars(select(RuntimeConversation).where(RuntimeConversation.space_id == actor.space_id,
        RuntimeConversation.compat_session_id == session_id)))
    conversation_ids = [row.conversation_id for row in conversations]
    runtime_ids = list(db.scalars(select(RuntimeInstance.runtime_id).where(RuntimeInstance.space_id == actor.space_id,
        RuntimeInstance.conversation_id.in_(conversation_ids))))
    if (db.scalar(select(WorkExecutionLink.execution_link_id).where(WorkExecutionLink.space_id == actor.space_id,
            (WorkExecutionLink.session_id == session_id) | WorkExecutionLink.job_id.in_(job_ids)
            | WorkExecutionLink.runtime_id.in_(runtime_ids)).limit(1))
        or db.scalar(select(AgentTaskExecution.id).where(AgentTaskExecution.space_id == actor.space_id,
            (AgentTaskExecution.session_id == session_id) | AgentTaskExecution.job_id.in_(job_ids)).limit(1))
        or any(db.scalar(select(model.runtime_id).where(model.space_id == actor.space_id,
            model.runtime_id.in_(runtime_ids)).limit(1)) for model in (WorkCheckpoint, WorkHandoff, WorkArtifactEvidence))):
        _fail("SESSION_CONTENT_REFERENCED")
    now = utcnow()
    db.add(SessionPrivacyTombstone(space_id=str(actor.space_id), session_id=session_id, worker_id=session.worker_id,
        deleted_by=actor.actor_id, deleted_at=now, mutation_id=payload.mutation_id))
    db.flush()
    counts = {}
    from app.assistant_service import erase_session_references
    erase_session_references(db, str(actor.space_id), session_id)
    permission_ids = list(db.scalars(select(AgentPermission.permission_id).where(
        AgentPermission.space_id == actor.space_id, AgentPermission.session_id == session_id)))
    for label, model in (("timeline", AgentTimeline), ("permissions", AgentPermission)):
        counts[label] = db.execute(delete(model).where(model.space_id == actor.space_id, model.session_id == session_id)).rowcount
    notifications = list(db.scalars(select(NotificationRecord).where(NotificationRecord.space_id == actor.space_id,
        (NotificationRecord.session_id == session_id) |
        ((NotificationRecord.source_type == "job") & NotificationRecord.source_id.in_(job_ids)) |
        ((NotificationRecord.source_type == "permission") & NotificationRecord.source_id.in_(permission_ids)))))
    notification_ids = [row.id for row in notifications]
    db.execute(delete(NotificationDelivery).where(NotificationDelivery.notification_record_id.in_(notification_ids)))
    counts["notifications"] = db.execute(delete(NotificationRecord).where(NotificationRecord.id.in_(notification_ids))).rowcount
    previews = list(db.scalars(select(VoiceActionPreview).where(VoiceActionPreview.space_id == actor.space_id)))
    preview_ids = [row.preview_id for row in previews if loads_json(row.target_json, {}).get("session_id") == session_id]
    counts["voice_previews"] = db.execute(delete(VoiceActionPreview).where(VoiceActionPreview.preview_id.in_(preview_ids))).rowcount
    db.execute(delete(VoiceActionContext).where(VoiceActionContext.space_id == actor.space_id,
                                              VoiceActionContext.session_id == session_id))
    # Only explicitly linked derivatives can be identified as this session's copy.
    linked_sources = [value for value in (session_id, f"session:{session_id}", session.runtime_session_ref) if value]
    db.execute(delete(Memory).where(Memory.space_id == actor.space_id, Memory.source.in_(linked_sources)))
    # Runtime ledger content is not Work evidence; remove its projections and payloads together.
    db.execute(delete(RuntimeProjectionRecord).where(RuntimeProjectionRecord.space_id == actor.space_id,
        RuntimeProjectionRecord.conversation_id.in_(conversation_ids)))
    for model in (RuntimeCapability, RuntimeStreamCursor, RuntimeEventRecord):
        db.execute(delete(model).where(model.space_id == actor.space_id, model.runtime_id.in_(runtime_ids)))
    db.execute(update(RuntimeWriterLease).where(RuntimeWriterLease.space_id == actor.space_id,
        RuntimeWriterLease.runtime_id.in_(runtime_ids)).values(revoked_at=now, revocation_reason="session_content_deleted"))
    db.execute(update(RuntimeInstance).where(RuntimeInstance.space_id == actor.space_id,
        RuntimeInstance.runtime_id.in_(runtime_ids)).values(lifecycle_state="fenced", fenced_at=now,
            fence_reason="session_content_deleted", terminal_reason=None))
    counts["jobs"] = len(jobs)
    for job in jobs:
        job.payload_json, job.result_text, job.error_text = "{}", None, None
        job.updated_at = now
    db.execute(delete(ResourceAccessDelegation).where(ResourceAccessDelegation.space_id == actor.space_id,
        ResourceAccessDelegation.resource_type == "job", ResourceAccessDelegation.resource_id.in_(job_ids)))
    for key in ("title", "display_title", "heuristic_title", "activity_summary", "last_message", "last_role", "attention_reason"):
        setattr(session, key, "")
    session.custom_title = session.llm_title = None
    session.runtime_metadata_json = session.metadata_json = session.controls_json = "{}"
    session.status, session.attention_status = "terminated", "none"
    session.archived_at = session.updated_at = now
    # Erase legacy free-text error copies, retain audit identity/action/time.
    for event in db.scalars(select(Event).where(Event.space_id == actor.space_id,
        ((Event.source_type == "session") & (Event.source_id == session_id)) |
        ((Event.source_type == "job") & Event.source_id.in_(job_ids)) |
        ((Event.source_type == "permission") & Event.source_id.in_(permission_ids)))):
        event.payload_json = "{}"
    result = {"schema": "privacy.session-deletion.v1", "session_id": session_id,
        "deleted_at": now.isoformat() + "Z", "counts": counts, "scope": "agenthub_server"}
    encoded = dumps_json(result)
    db.add(WorkMutationReceipt(space_id=actor.space_id, mutation_id=payload.mutation_id,
        actor_class="user", actor_id=actor.actor_id, operation="privacy.session_content.delete", request_sha256=digest,
        response_json=encoded, response_bytes=len(encoded.encode()), http_status=200,
        target_type="session", target_id=session_id, target_version=None))
    write_event(db, space_id=actor.space_id, actor_type="user", actor_id=actor.actor_id, source_type="privacy",
        source_id=session_id, event_type="privacy.session_content.deleted", payload={"counts": counts, "scope": "agenthub_server"})
    db.commit()
    return result
