"""Project-scoped MCP tools using the canonical Work lifecycle."""
from __future__ import annotations

import json

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.resource_access import require_worker_access
from app.core.work_capabilities import supports_strict_work
from app.models import (
    AgentArtifact, WorkArtifactEvidence, WorkProject, WorkRun, WorkStep, WorkTaskHead,
    WorkTaskRevision, WorkspaceBinding, Worker, utcnow,
)
from app.orchestration_service import (
    DispatchWorkRunCommand, StartWorkRunControlCommand, WorkStepLeaseService,
)
from app.work_graph_service import (
    CreateWorkExecutionPlanCommand, CreateWorkTaskCommand, WorkExecutionPlanStep,
    WorkGraphActor, WorkGraphService,
)
from app.external import oauth
from app.external.models import ExternalGrant, ExternalOperation, ExternalTokenFamily
from app.external.schemas import GetOperationInput, ListProjectsInput, SubmitTaskInput


def _deny(code: str = "EXTERNAL_AUTHORIZATION_REVOKED", status: int = 403):
    raise HTTPException(status, detail={"code": code})


def _snapshot(operation: ExternalOperation) -> dict:
    return {key: getattr(operation, key) for key in (
        "operation_id", "grant_id", "family_id", "client_id", "user_id", "space_id", "project_id", "binding_digest", "run_id",
    )}


def external_delegation_for_run(db: Session, run_id: str) -> dict | None:
    operation = db.scalar(select(ExternalOperation).where(ExternalOperation.run_id == run_id))
    return _snapshot(operation) if operation is not None else None


def external_delegation_for_task(db: Session, task_id: str) -> dict | None:
    operation = db.scalar(select(ExternalOperation).join(WorkTaskHead,
        WorkTaskHead.task_head_id == ExternalOperation.task_head_id).where(WorkTaskHead.task_id == task_id))
    return _snapshot(operation) if operation is not None else None


def revalidate_external_delegation(db: Session, context: dict) -> None:
    if not isinstance(context, dict):
        _deny()
    operation = db.get(ExternalOperation, context.get("operation_id"), populate_existing=True)
    if operation is None or _snapshot(operation) != context:
        _deny()
    family = db.get(ExternalTokenFamily, operation.family_id, populate_existing=True)
    grant = db.get(ExternalGrant, operation.grant_id, populate_existing=True)
    if (grant is None or family is None or family.grant_id != operation.grant_id
        or family.revoked_at is not None or family.expires_at <= utcnow()):
        _deny()
    try:
        grant, client, actor = oauth._grant(db, operation.grant_id, grant.resource)
    except oauth.OAuthError:
        _deny()
    if (grant.client_id != operation.client_id or grant.user_id != operation.user_id
        or grant.space_id != operation.space_id):
        _deny()
    principal = oauth.ExternalPrincipal(grant, client, family, actor)
    permission = oauth.require_project(db, principal, operation.project_id, "task:submit_read")
    if permission["binding_digest"] != operation.binding_digest:
        _deny()
    head = db.get(WorkTaskHead, operation.task_head_id, populate_existing=True)
    if head is None or head.current_run_id != operation.run_id:
        _deny("EXTERNAL_OPERATION_SUPERSEDED")
    steps = db.scalars(select(WorkStep).where(WorkStep.run_id == operation.run_id,
        WorkStep.space_id == operation.space_id).execution_options(populate_existing=True)).all()
    if not steps or any(json.loads(step.authority_policy_json) != {
        "ceiling": "read_workspace", "enforce_workspace_controls": True,
    } for step in steps):
        _deny("EXTERNAL_AUTHORITY_CHANGED")


def list_projects(db: Session, principal: oauth.ExternalPrincipal, _: ListProjectsInput) -> dict:
    result = []
    for project_id in sorted(json.loads(principal.grant.project_permissions_json))[:50]:
        try:
            permission = oauth.require_project(db, principal, project_id, "project:read")
        except HTTPException:
            continue
        project = db.get(WorkProject, project_id)
        if project is not None:
            result.append({"project_id": project_id, "name": project.name,
                           "actions": permission["actions"], "archived": project.archived_at is not None})
    return {"projects": result}


def _prepared_binding(db: Session, principal: oauth.ExternalPrincipal, project_id: str) -> WorkspaceBinding:
    rows = db.scalars(select(WorkspaceBinding).where(
        WorkspaceBinding.space_id == principal.grant.space_id,
        WorkspaceBinding.project_id == project_id, WorkspaceBinding.state == "active",
    )).all()
    # Initial external delegation never silently chooses another machine.
    if len(rows) != 1:
        _deny("EXTERNAL_ENVIRONMENT_NOT_READY", 409)
    binding = rows[0]
    require_worker_access(db, principal.actor, binding.worker_id, "worker.execute", workspace_root=binding.workspace_root)
    worker = db.scalar(select(Worker).where(Worker.space_id == binding.space_id, Worker.worker_id == binding.worker_id))
    if worker is None or worker.status != "online" or not supports_strict_work(worker):
        _deny("EXTERNAL_ENVIRONMENT_NOT_READY", 409)
    return binding


def _lookup_operation(db: Session, principal: oauth.ExternalPrincipal, operation_id: str) -> ExternalOperation:
    operation = db.scalar(select(ExternalOperation).where(
        ExternalOperation.operation_id == operation_id, ExternalOperation.client_id == principal.client.client_id,
        ExternalOperation.user_id == principal.actor.actor_id, ExternalOperation.space_id == principal.grant.space_id,
    ))
    if operation is None:
        _deny("EXTERNAL_OPERATION_NOT_FOUND", 404)
    permission = oauth.require_project(db, principal, operation.project_id, "task:read")
    if permission["binding_digest"] != operation.binding_digest:
        _deny("EXTERNAL_PROJECT_AUTHORIZATION_CHANGED")
    # A new consent never revives a revoked operation from an old grant/family.
    revalidate_external_delegation(db, _snapshot(operation))
    return operation


def _operation_result(db: Session, operation: ExternalOperation) -> dict:
    head = db.get(WorkTaskHead, operation.task_head_id)
    run = db.get(WorkRun, operation.run_id)
    if head is None or run is None:
        _deny("EXTERNAL_OPERATION_RESULT_UNAVAILABLE", 409)
    reports = db.scalars(select(AgentArtifact).join(WorkArtifactEvidence,
        AgentArtifact.artifact_id == WorkArtifactEvidence.artifact_id).where(
        WorkArtifactEvidence.space_id == operation.space_id, WorkArtifactEvidence.run_id == operation.run_id,
    ).order_by(AgentArtifact.created_at.desc()).limit(1)).all()
    report = reports[0].content_markdown if reports else None
    if report is not None:
        report = report.encode("utf-8")[:32768].decode("utf-8", errors="ignore")
    return {"operation_id": operation.operation_id, "project_id": operation.project_id,
            "task_head_id": operation.task_head_id, "run_id": operation.run_id,
            "execution_state": head.execution_state, "review_state": head.review_state,
            "run_state": run.state, "report": report, "authority": "read_workspace",
            "acceptance": "Human verification and acceptance are required."}


def get_operation(db: Session, principal: oauth.ExternalPrincipal, payload: GetOperationInput) -> dict:
    return _operation_result(db, _lookup_operation(db, principal, payload.operation_id))


def submit_task(db: Session, principal: oauth.ExternalPrincipal, payload: SubmitTaskInput) -> dict:
    permission = oauth.require_project(db, principal, payload.project_id, "task:submit_read")
    oauth.require_project(db, principal, payload.project_id, "task:read")
    existing = db.scalar(select(ExternalOperation).where(
        ExternalOperation.client_id == principal.client.client_id, ExternalOperation.user_id == principal.actor.actor_id,
        ExternalOperation.space_id == principal.grant.space_id, ExternalOperation.request_key == payload.request_key,
    ))
    request_sha256 = oauth.digest(payload.model_dump(exclude={"request_key"}))
    if existing is not None:
        if existing.request_sha256 != request_sha256:
            _deny("EXTERNAL_IDEMPOTENCY_CONFLICT", 409)
        return get_operation(db, principal, GetOperationInput(operation_id=existing.operation_id))
    _prepared_binding(db, principal, payload.project_id)
    operation = ExternalOperation(client_id=principal.client.client_id, grant_id=principal.grant.grant_id,
        family_id=principal.family.family_id, user_id=principal.actor.actor_id, space_id=principal.grant.space_id,
        project_id=payload.project_id, binding_digest=permission["binding_digest"], request_key=payload.request_key,
        request_sha256=request_sha256)
    db.add(operation)
    db.flush()
    project = db.get(WorkProject, payload.project_id, populate_existing=True)
    assert project is not None
    actor = WorkGraphActor(principal.grant.space_id, "user", principal.actor.actor_id)
    graph = WorkGraphService(db)
    task = graph.create_task(actor, CreateWorkTaskCommand(
        mutation_id=f"external_task_{operation.operation_id}", project_id=project.project_id,
        expected_version=project.graph_version, title=payload.title, brief_markdown=payload.brief,
        acceptance_criteria=tuple(payload.success_criteria),
    ))
    operation.task_head_id = task.task_head_id
    plan = graph.create_execution_plan(actor, CreateWorkExecutionPlanCommand(
        mutation_id=f"external_plan_{operation.operation_id}", task_head_id=task.task_head_id,
        expected_task_version=task.version,
        steps=(WorkExecutionPlanStep("review", "review", payload.title, payload.brief,
                                    (), "read_workspace", ()),),
    ))
    operation.run_id = plan.run_id
    db.flush()
    service = WorkStepLeaseService(db)
    control = service.start_run_control(space_id=actor.space_id, actor_id=actor.actor_id, run_id=plan.run_id,
        command=StartWorkRunControlCommand(f"external_start_{operation.operation_id}", plan.version, 0,
                                          max_attempts=1, max_cost_units=1000), commit=False)
    dispatch = service.dispatch_run(space_id=actor.space_id, actor_id=actor.actor_id, run_id=plan.run_id,
        command=DispatchWorkRunCommand(f"external_dispatch_{operation.operation_id}", plan.version,
                                       control.version, max_steps=1, lease_ttl_seconds=300),
        continuous=True, commit=False)
    if dispatch.dispatched_count != 1:
        _deny("EXTERNAL_ENVIRONMENT_NOT_READY", 409)
    db.flush()
    return _operation_result(db, operation)
