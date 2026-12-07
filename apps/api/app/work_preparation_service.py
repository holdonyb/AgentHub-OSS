from datetime import timedelta
from hashlib import sha256

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import object_session

from app.core.deps import Actor
from app.core.job_blobs import (
    resolve_job_error_text,
    resolve_job_payload_json,
    set_job_bodies,
)
from app.core.json import dumps_json, loads_json
from app.core.work_capabilities import supports_strict_work
from app.models import (AgentSession, Job, RepositoryRef, RuntimeConversation, RuntimeInstance,
                        Space, SpaceMembership, User, Worker, WorkProject, WorkMutationReceipt, new_id, utcnow)
from app.workspace_graph_service import BindWorkspaceCommand, WorkspaceGraphActor, WorkspaceGraphService


class WorkspaceObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema: str
    workspace_root: str = Field(min_length=1, max_length=4096)
    base_commit: str = Field(pattern=r"^[a-f0-9]{40,64}$")
    remote_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    dirty: bool
    runtime_id: str = Field(min_length=1, max_length=64)


def fail(code, message, status=409):
    raise HTTPException(status_code=status, detail={"code": code, "message": message})


def project_for_preparation(db, actor, project_id, *, write=False):
    from app.core.resource_access import require_project_access
    require_project_access(db, actor, project_id, "project.manage" if write else "project.read")
    if write:
        require_project_access(db, actor, project_id, "work.dispatch")
    project = db.query(WorkProject).filter_by(space_id=actor.space_id, project_id=project_id).one_or_none()
    if project is None or project.archived_at is not None:
        fail("WORK_PROJECT_NOT_FOUND", "Project is unavailable", 404)
    return project


def session_runtime(db, space_id, session):
    return db.query(RuntimeInstance).join(RuntimeConversation,
        RuntimeConversation.conversation_id == RuntimeInstance.conversation_id).filter(
        RuntimeInstance.space_id == space_id, RuntimeConversation.space_id == space_id,
        RuntimeConversation.compat_session_id == session.session_id,
        RuntimeConversation.provider == session.backend,
        RuntimeInstance.owner_worker_id == session.worker_id,
        RuntimeInstance.lifecycle_state == "active",
        RuntimeInstance.generation == RuntimeConversation.active_generation,
    ).one_or_none()


def job_summary(job, *, db=None):
    sess = db if db is not None else object_session(job)
    err = (
        (resolve_job_error_text(sess, job) if sess is not None else job.error_text)
        if job.status == "failed"
        else None
    )
    return {"job_id": job.job_id, "status": job.status, "session_id": job.target_session_id,
            "worker_id": job.worker_id, "error_message": err}


def prepare_workspace(db, actor, project_id, mutation_id, session_id, *, heartbeat_offline_seconds=180):
    from app.core.resource_access import require_worker_access, capture_job_authorization
    project = project_for_preparation(db, actor, project_id, write=True)
    session = db.query(AgentSession).filter_by(space_id=actor.space_id, session_id=session_id).one_or_none()
    if session is None or session.archived_at is not None:
        fail("SESSION_NOT_FOUND", "Session is unavailable", 404)
    require_worker_access(db, actor, session.worker_id, "worker.execute", workspace_root=session.workspace_root)
    worker = db.query(Worker).filter_by(space_id=actor.space_id, worker_id=session.worker_id).one()
    if session.backend not in {"codex", "claude"}:
        fail("WORK_PREPARATION_PROVIDER_UNSUPPORTED", "This provider does not support Work execution")
    identity = dumps_json([actor.space_id, actor.actor_id, mutation_id])
    job_id = "prep_" + sha256(identity.encode()).hexdigest()[:55]
    # Serialize competing preparations for a project, including an exact retry.
    db.query(WorkProject).filter_by(project_id=project.project_id, space_id=actor.space_id).update(
        {WorkProject.updated_at: WorkProject.updated_at}, synchronize_session=False)
    existing = db.query(Job).filter_by(space_id=actor.space_id, job_id=job_id).one_or_none()
    receipt = db.query(WorkMutationReceipt).filter_by(space_id=actor.space_id, mutation_id=mutation_id).one_or_none()
    if receipt and (receipt.actor_class != "user" or receipt.actor_id != actor.actor_id
                    or receipt.operation != "prepare_workspace"):
        fail("WORK_MUTATION_ID_REUSED", "This request identifier is no longer available")
    if existing:
        previous = loads_json(resolve_job_payload_json(db, existing), {})
        if existing.created_by != actor.actor_id or previous.get("project_id") != project_id or existing.target_session_id != session_id:
            fail("WORK_MUTATION_ID_REUSED", "This request identifier belongs to a different preparation")
        return existing
    if worker.status != "online" or not worker.last_heartbeat_at or worker.last_heartbeat_at < utcnow() - timedelta(seconds=heartbeat_offline_seconds):
        fail("WORKER_OFFLINE", "The selected Worker is offline")
    if not supports_strict_work(worker, preparation=True):
        fail("WORKER_UPGRADE_REQUIRED", "The Worker requires strict process containment to prepare an execution environment")
    active = db.query(Job).filter(Job.space_id == actor.space_id, Job.kind == "workspace_prepare",
        Job.worker_id == session.worker_id, Job.workspace_root == session.workspace_root,
        Job.status.in_(["queued", "running"])).first()
    if active is not None:
        fail("WORK_PREPARATION_IN_PROGRESS", "This workspace is already being prepared")
    runtime = session_runtime(db, actor.space_id, session)
    job = Job(job_id=job_id, space_id=actor.space_id, kind="workspace_prepare",
        worker_id=session.worker_id, target_session_id=session_id, backend=session.backend,
        workspace_root=session.workspace_root, namespace=session.namespace, created_by=actor.actor_id)
    set_job_bodies(db, job, payload_json=dumps_json({"schema": "work-graph.prepare-job.v1", "project_id": project_id,
        "mutation_id": mutation_id, "session_runtime_ref": session.runtime_session_ref,
        "runtime_id": runtime.runtime_id if runtime else None, "timeout_seconds": 120}))
    db.add(job)
    db.flush()
    capture_job_authorization(db, job, actor, project_id=project_id)
    response = dumps_json(job_summary(job))
    db.add(WorkMutationReceipt(space_id=actor.space_id, mutation_id=mutation_id,
        actor_class="user", actor_id=actor.actor_id, operation="prepare_workspace",
        request_sha256=sha256(dumps_json([project_id, session_id]).encode()).hexdigest(),
        response_json=response, response_bytes=len(response.encode()), http_status=200,
        target_type="job", target_id=job.job_id, target_version=1))
    db.flush()
    return job


def finalize_workspace_preparation(db, job, result_text):
    from app.core.resource_access import require_worker_access, revalidate_job_authorization
    revalidate_job_authorization(db, job)
    if len(result_text.encode("utf-8")) > 8192:
        fail("WORK_PREPARATION_INVALID", "Workspace observation is too large", 422)
    try:
        observation = WorkspaceObservation.model_validate_json(result_text)
    except ValueError:
        fail("WORK_PREPARATION_INVALID", "Worker returned an invalid workspace observation", 422)
    if observation.schema != "work-graph.workspace-observation.v1" or observation.dirty:
        fail("WORKSPACE_DIRTY_CONFLICT", "Workspace must be clean before binding")
    payload = loads_json(resolve_job_payload_json(db, job), {})
    membership = db.query(SpaceMembership).filter_by(space_id=job.space_id, user_id=job.created_by).one_or_none()
    user = db.get(User, job.created_by)
    if not membership or not user or not user.is_active:
        fail("WORK_PREPARATION_FORBIDDEN", "The preparation is no longer authorized", 403)
    actor = Actor("user", user.id, "delegated", user=user, space_id=job.space_id,
                  space_role=membership.role, space=db.get(Space, job.space_id))
    project = project_for_preparation(db, actor, payload["project_id"], write=True)
    session = db.query(AgentSession).filter_by(space_id=job.space_id, session_id=job.target_session_id).one_or_none()
    if session is None or session.worker_id != job.worker_id or session.workspace_root != job.workspace_root or session.archived_at:
        fail("WORK_PREPARATION_SESSION_CHANGED", "The selected session changed; prepare again")
    require_worker_access(db, actor, job.worker_id, "worker.execute", workspace_root=job.workspace_root)
    worker = db.query(Worker).filter_by(space_id=job.space_id, worker_id=job.worker_id).one()
    def canonical(value):
        normalized = value.replace("\\", "/").rstrip("/")
        return normalized.casefold() if worker.os.lower().startswith("win") else normalized
    if canonical(observation.workspace_root) != canonical(job.workspace_root):
        fail("WORKSPACE_TARGET_MISMATCH", "Worker inspected a different workspace")
    runtime = session_runtime(db, job.space_id, session)
    if (runtime is None or runtime.runtime_id != observation.runtime_id
            or payload.get("runtime_id") and payload["runtime_id"] != observation.runtime_id):
        fail("WORK_PREPARATION_RUNTIME_CHANGED", "The execution runtime changed; prepare again")
    db.query(WorkProject).filter_by(project_id=project.project_id, space_id=job.space_id).update(
        {WorkProject.updated_at: WorkProject.updated_at}, synchronize_session=False)
    db.refresh(project)
    references = db.query(RepositoryRef).filter_by(space_id=job.space_id, project_id=project.project_id).all()
    if references and any(ref.remote_fingerprint != observation.remote_fingerprint for ref in references):
        fail("WORKSPACE_REPOSITORY_MISMATCH", "This project is bound to a different repository")
    repository = next((ref for ref in references if ref.base_commit == observation.base_commit), None)
    if repository is None:
        repository = RepositoryRef(repository_ref_id=new_id("rrf"), space_id=job.space_id,
            project_id=project.project_id, remote_fingerprint=observation.remote_fingerprint,
            base_commit=observation.base_commit, version=1, created_by_actor_class="user", created_by_actor_id=user.id)
        db.add(repository)
        project.graph_version += 1
        db.flush()
    WorkspaceGraphService(db).bind_workspace(WorkspaceGraphActor(job.space_id, "worker", job.worker_id),
        BindWorkspaceCommand("bind_" + job.job_id, project.project_id, repository.repository_ref_id,
            repository.version, job.worker_id, observation.workspace_root, observation.base_commit, False))
