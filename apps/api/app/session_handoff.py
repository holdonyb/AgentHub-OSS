"""Explicit, versioned context transfer between native engines on one workspace."""
from hashlib import sha256
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select, update

from app import assistant_service as assistant
from app.core.audit import write_event
from app.core.config import get_settings
from app.core.deps import Actor, DbSession, require_min_role
from app.core.job_blobs import resolve_job_payload_json
from app.core.json import dumps_json, loads_json
from app.core.privacy_controls import model_context_allowed
from app.core.resource_access import _epoch, require_job_access, require_project_access, require_session_access, require_worker_access
from app.models import AgentSession, FileRef, Job, Worker, WorkspaceBinding, WorkCheckpoint, WorkExecutionLink, WorkMutationReceipt, WorkRun, WorkStep, WorkTaskHead, WorkTaskRevision
from app.routers import sessions
from app.services import BACKEND_SLUG_RE, NON_BACKEND_CAPABILITY_KEYS, job_out, reachable_agent_backends

router = APIRouter(prefix="/api/sessions", tags=["session-handoff"])


class HandoffIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    request_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    context_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    backend: str = Field(min_length=1, max_length=64)
    mode: Literal["continue", "review"] = "continue"
    prompt: str = Field(min_length=1, max_length=8000)

    @field_validator("backend")
    @classmethod
    def _validate_backend(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not BACKEND_SLUG_RE.fullmatch(normalized) or normalized in NON_BACKEND_CAPABILITY_KEYS:
            raise ValueError("Invalid backend identifier")
        return normalized


def source_guard(db, actor, session):
    if not model_context_allowed(db, actor, session):
        assistant.fail("HANDOFF_CONTEXT_NOT_ALLOWED", "请先在隐私设置中允许将此会话的内容交给模型。", 403)
    return assistant.source_authorization(db, actor, "session", session.session_id)


def file_guard(db, actor, session, project_ids):
    return {"worker": _epoch(require_worker_access(db, actor, session.worker_id, "file.read", session.workspace_root), "file.read"),
        "projects": {pid: _epoch(require_project_access(db, actor, pid, "file.read"), "file.read") for pid in sorted(project_ids)}}


def build_context(db, actor, session):
    authorization = {"source": source_guard(db, actor, session)}
    context = sessions._session_handoff_context(db, session)
    context.update(schema="agenthub.handoff.v1", goal=context["title"], completed=[], pending=[], acceptance=[],
        checkpoints=[], workspace_versions=[], file_versions=[], source_updated_at=session.updated_at.isoformat())
    bindings = list(db.scalars(select(WorkspaceBinding).where(WorkspaceBinding.space_id == actor.space_id,
        WorkspaceBinding.worker_id == session.worker_id, WorkspaceBinding.workspace_root == session.workspace_root,
        WorkspaceBinding.state == "active").order_by(WorkspaceBinding.workspace_binding_id)))
    projects = {binding.project_id for binding in bindings}
    for binding in bindings:
        require_project_access(db, actor, binding.project_id, "project.read")
        context["workspace_versions"].append({"project_id": binding.project_id, "binding_id": binding.workspace_binding_id,
            "base_commit": binding.observed_base_commit, "observed_at": binding.updated_at.isoformat()})
    try:
        files_auth = file_guard(db, actor, session, projects)
    except HTTPException:
        files_auth = None
    if files_auth and bindings:
        seen = set()
        for file in db.scalars(select(FileRef).where(FileRef.space_id == actor.space_id,
                FileRef.workspace_binding_id.in_([binding.workspace_binding_id for binding in bindings]))
                .order_by(FileRef.captured_at.desc(), FileRef.file_ref_id).limit(40)):
            if file.relative_path in seen:
                continue
            seen.add(file.relative_path)
            context["file_versions"].append({"path": file.relative_path, "sha256": file.sha256,
                "base_commit": file.captured_base_commit, "captured_at": file.captured_at.isoformat()})
        if context["file_versions"]:
            authorization["files"] = files_auth
    link = db.scalar(select(WorkExecutionLink).where(WorkExecutionLink.space_id == actor.space_id,
        WorkExecutionLink.session_id == session.session_id).order_by(WorkExecutionLink.linked_at.desc()).limit(1))
    run = db.get(WorkRun, link.run_id) if link else None
    if run and run.project_id in projects:
        for step in db.scalars(select(WorkStep).where(WorkStep.space_id == actor.space_id, WorkStep.run_id == run.run_id)
                .order_by(WorkStep.sequence_hint, WorkStep.step_id).limit(32)):
            context["completed" if step.execution_state == "succeeded" else "pending"].append({
                "step_id": step.step_id, "title": step.title, "status": step.execution_state, "version": step.version})
        head = db.get(WorkTaskHead, run.task_head_id)
        revision = db.get(WorkTaskRevision, head.current_task_revision_id) if head else None
        if revision:
            context["task"] = {"task_head_id": head.task_head_id, "run_id": run.run_id, "task_version": head.version,
                "run_version": run.version, "revision_sha256": revision.envelope_sha256, "step_id": link.step_id}
            context["goal"] = revision.canonical_brief_markdown[:8000]
            context["acceptance"] = loads_json(revision.acceptance_criteria_json, [])[:32]
        checkpoint = db.scalar(select(WorkCheckpoint).where(WorkCheckpoint.space_id == actor.space_id,
            WorkCheckpoint.execution_link_id == link.execution_link_id).order_by(WorkCheckpoint.created_at.desc()).limit(1))
        if checkpoint:
            context["checkpoints"] = [{"checkpoint_id": checkpoint.checkpoint_id, "sha256": checkpoint.envelope_sha256,
                "summary": checkpoint.summary_markdown[:8000], "state": loads_json(checkpoint.state_json, {})}]
    # Unknown completed work and missing versions remain explicit empty records.
    if len(dumps_json(context).encode()) > 64000:
        assistant.fail("HANDOFF_CONTEXT_TOO_LARGE", "交接内容较多，请先在原任务中保存精简的 checkpoint。")
    return context, authorization


def revalidate_handoff(db, actor, job):
    payload = loads_json(resolve_job_payload_json(db, job), {})
    expected = payload.get("handoff_authorization")
    if not isinstance(expected, dict):
        return
    session = require_session_access(db, actor, job.target_session_id)
    current = {"source": source_guard(db, actor, session)}
    if "files" in expected:
        current["files"] = file_guard(db, actor, session, expected["files"].get("projects", {}).keys())
    if current != expected:
        assistant.fail("HANDOFF_SOURCE_CHANGED", "交接来源的权限已改变，请重新发起交接。")


@router.get("/{session_id}/handoff")
def preview(session_id: str, response: Response, db: DbSession, actor: Actor = Depends(require_min_role("operator"))):
    response.headers["Cache-Control"] = "no-store"
    session = require_session_access(db, actor, session_id, "session.input")
    context, _ = build_context(db, actor, session)
    worker = db.scalar(select(Worker).where(Worker.space_id == actor.space_id, Worker.worker_id == session.worker_id))
    return {"context": context, "context_sha256": sha256(dumps_json(context).encode()).hexdigest(),
        "backends": reachable_agent_backends(loads_json(worker.reachable_backends_json, [])) if worker else []}


@router.post("/{session_id}/handoff")
def handoff(session_id: str, payload: HandoffIn, response: Response, db: DbSession, actor: Actor = Depends(require_min_role("operator"))):
    response.headers["Cache-Control"] = "no-store"
    if not payload.prompt.strip():
        assistant.fail("HANDOFF_PROMPT_REQUIRED", "请填写接续或审查的要求。", 422)
    session = require_session_access(db, actor, session_id, "session.input")
    sessions._reject_subagent_direct_mutation(session)
    require_worker_access(db, actor, session.worker_id, "worker.execute", session.workspace_root)
    # Serialize duplicate commits on the existing source, without editing it.
    db.execute(update(AgentSession).where(AgentSession.id == session.id).values(updated_at=AgentSession.updated_at))
    mutation = "handoff:" + sha256((actor.actor_id + ":" + payload.request_key).encode()).hexdigest()
    digest = sha256(dumps_json({"source": session_id, **payload.model_dump()}).encode()).hexdigest()
    previous = db.scalar(select(WorkMutationReceipt).where(WorkMutationReceipt.space_id == actor.space_id,
        WorkMutationReceipt.mutation_id == mutation))
    if previous:
        if previous.actor_id != actor.actor_id or previous.operation != "session.handoff" or previous.request_sha256 != digest:
            assistant.fail("HANDOFF_REQUEST_CONFLICT", "该请求编号已用于其他交接。")
        job = db.scalar(select(Job).where(Job.space_id == actor.space_id, Job.job_id == loads_json(previous.response_json, {}).get("job_id")))
        if job is None:
            assistant.fail("HANDOFF_RECEIPT_UNAVAILABLE", "交接回执已不可用。", 404)
        require_job_access(db, actor, job)
        revalidate_handoff(db, actor, job)
        return {"job": job_out(job, reader_id=actor.actor_id)}
    context, authorization = build_context(db, actor, session)
    if sha256(dumps_json(context).encode()).hexdigest() != payload.context_sha256:
        assistant.fail("HANDOFF_CONTEXT_CHANGED", "原任务已有新进展，请刷新交接内容后再发送。")
    if payload.mode == "continue":
        if context.get("task"):
            assistant.fail("HANDOFF_USE_WORK_CONTROLS", "请在项目任务中更换执行者，保留当前步骤与验收记录。")
        if db.scalar(select(Job.job_id).where(Job.space_id == actor.space_id, Job.target_session_id == session_id,
                Job.status == "running").limit(1)) or session.status in {"busy", "working", "running"}:
            assistant.fail("HANDOFF_SOURCE_BUSY", "原任务仍在执行，请等待它结束或停止当前任务后再接续。")
    sessions._require_worker_backend_available(db, actor.space_id, session.worker_id, payload.backend)
    sessions._reject_unsupported_virtual_session(session, action="fork")
    controls = sessions._normalize_controls({}, backend=payload.backend)
    if payload.mode == "review":
        base_backend = payload.backend.split(":", 1)[0]
        if base_backend == "codex":
            controls.update({"yolo": False, "sandbox_mode": "read-only"})
        elif base_backend == "opencode":
            controls.update({"yolo": False, "agent": "plan"})
        else:
            controls.update({"yolo": False, "permission_mode": "plan"})
    job = sessions._create_worker_job(db=db, actor=actor, kind="session_fork", target_session_id=session_id,
        worker_id=session.worker_id, backend=payload.backend, workspace_root=session.workspace_root, namespace=session.namespace,
        payload={"prompt": payload.prompt.strip(), "title": context["title"][:130] + (" · 审查" if payload.mode == "review" else " · 接续"),
            "controls": controls, "project_name": session.project_name, "source_session_id": session_id,
            "source_title": context["title"], "handoff_context": context, "handoff_authorization": authorization,
            "handoff_mode": payload.mode, "start_mode": "fork", "timeout_seconds": get_settings().default_session_job_timeout_seconds})
    encoded = dumps_json({"job_id": job.job_id})
    db.add(WorkMutationReceipt(space_id=actor.space_id, mutation_id=mutation, actor_class="user", actor_id=actor.actor_id,
        operation="session.handoff", request_sha256=digest, response_json=encoded, response_bytes=len(encoded.encode()),
        http_status=200, target_type="session", target_id=session_id, target_version=None))
    write_event(db, space_id=actor.space_id, actor_type="user", actor_id=actor.actor_id, source_type="job", source_id=job.job_id,
        event_type="session.handoff.queued", payload={"source_session_id": session_id, "backend": payload.backend, "mode": payload.mode})
    db.commit()
    return {"job": job_out(job, reader_id=actor.actor_id)}
