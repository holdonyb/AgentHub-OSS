from __future__ import annotations

from app.core.resource_access import capture_execution_link_authorization, capture_snapshot_job_authorization, require_worker_access, require_worker_work_access

from app.core.resource_access import require_task_access, filter_tasks_query, grant_project_creator, require_project_access, require_work_resource_access, visible_project_ids

import hashlib
import json

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import and_, case, or_

from app.core.deps import Actor, DbSession, require_min_role, require_worker
from app.core.work_graph import WorkGraphLimits
from app.work_execution_observation import execution_observations
from app.models import (
    AgentArtifact,
    AgentTask,
    WorkArtifactEvidence,
    WorkArtifactVerification,
    WorkAdoptionItem,
    WorkAdoptionRun,
    WorkCheckpoint,
    WorkExecutionLink,
    WorkHandoff,
    WorkHandoffReceipt,
    WorkProject,
    WorkReviewDecision,
    WorkRun,
    WorkShadowComparison,
    WorkStep,
    WorkStepDependency,
    WorkTaskHead,
    WorkTaskRelation,
    WorkTaskRevision,
)
from app.schemas import (
    WorkAdoptionBatchIn,
    WorkAdoptionStartIn,
    WorkArtifactEvidenceCreateIn,
    WorkArtifactVerificationIn,
    WorkCheckpointCreateIn,
    WorkCompletionProposalIn,
    WorkExecutionBindIn,
    WorkExecutionPlanCreateIn,
    WorkHandoffAcknowledgeIn,
    WorkHandoffCreateIn,
    WorkProjectCreateIn,
    WorkProjectUpdateIn,
    WorkReviewChangesIn,
    WorkReviewDecisionIn,
    WorkRunCreateIn,
    WorkStepCreateIn,
    WorkStepDependencyCreateIn,
    WorkStepTransitionIn,
    WorkTaskRelationCreateIn,
    WorkTaskCreateIn,
    WorkTaskRelationDeleteIn,
    WorkVersionMutationIn,
)
from app.work_graph_service import (
    AcknowledgeWorkHandoffCommand,
    ActivateWorkRunCommand,
    AddWorkStepCommand,
    AddWorkStepDependencyCommand,
    ArchiveWorkProjectCommand,
    AdoptWorkAdoptionBatchCommand,
    AttachArtifactEvidenceCommand,
    BindExistingExecutionCommand,
    CreateWorkCheckpointCommand,
    CreateWorkExecutionPlanCommand,
    CreateWorkHandoffCommand,
    CreateWorkProjectCommand,
    CreateWorkRunCommand,
    CreateWorkTaskRelationCommand,
    CreateWorkTaskCommand,
    DeleteWorkTaskRelationCommand,
    DecideWorkReviewCommand,
    ProposeWorkCompletionCommand,
    ReplaceWorkCompletionCommand,
    RequestWorkReviewChangesCommand,
    RestoreWorkProjectCommand,
    StartWorkAdoptionCommand,
    TransitionLinkedStepCommand,
    UpdateWorkProjectCommand,
    VerifyArtifactEvidenceCommand,
    WorkGraphActor,
    WorkExecutionPlanStep,
    WorkGraphService,
    WorkGraphServiceError,
    WorkProjectResult,
)


router = APIRouter(prefix="/api/work-graph/v2", tags=["work-graph-v2"])
worker_router = APIRouter(tags=["work-graph-v2-worker"])


def _require_api(request: Request, *, writes: bool = False) -> None:
    settings = request.app.state.settings
    if not settings.work_graph_v2_api_enabled:
        raise HTTPException(
            status_code=404,
            detail={"message": "Work Graph V2 is disabled", "code": "WORK_GRAPH_DISABLED"},
        )
    if writes and not settings.work_graph_v2_canonical_writes_enabled:
        raise HTTPException(
            status_code=404,
            detail={
                "message": "Work Graph V2 canonical writes are disabled",
                "code": "WORK_GRAPH_WRITES_DISABLED",
            },
        )


def _limits(request: Request) -> WorkGraphLimits:
    settings = request.app.state.settings
    return WorkGraphLimits(
        max_tasks_per_project=settings.work_graph_v2_max_tasks_per_project,
        max_relations_per_project=settings.work_graph_v2_max_relations_per_project,
        max_steps_per_run=settings.work_graph_v2_max_steps_per_run,
        max_dependencies_per_run=settings.work_graph_v2_max_dependencies_per_run,
        max_checkpoint_bytes=settings.work_graph_v2_max_checkpoint_bytes,
        max_handoff_bytes=settings.work_graph_v2_max_handoff_bytes,
        max_artifacts_per_proposal=settings.work_graph_v2_max_artifacts_per_proposal,
        max_review_note_bytes=settings.work_graph_v2_max_review_note_bytes,
        max_receipt_response_bytes=settings.work_graph_v2_max_receipt_response_bytes,
    )


def _domain_actor(actor: Actor) -> WorkGraphActor:
    assert actor.space_id is not None
    return WorkGraphActor(actor.space_id, actor.actor_type, actor.actor_id)


def _project_out(project: WorkProject) -> dict[str, object]:
    return {
        "project_id": project.project_id,
        "name": project.name,
        "description_markdown": project.description_markdown,
        "version": project.version,
        "graph_version": project.graph_version,
        "archived": project.archived_at is not None,
    }


def _project_result_out(result: WorkProjectResult) -> dict[str, object]:
    return result.to_receipt_response() | {"schema": "work-graph.project.v2"}


def _raise_domain_error(error: WorkGraphServiceError) -> None:
    code = str(error)
    if (
        code == "WORK_GRAPH_MUTATION_ID_REUSED"
        or code.endswith("VERSION_CONFLICT")
        or code.endswith("_STALE")
        or code in {
            "WORK_GRAPH_ACTIVE_RUN_EXISTS", "WORK_GRAPH_RUN_FROZEN",
            "WORK_GRAPH_STATE_INVALID", "WORK_GRAPH_ATTEMPT_EXISTS",
        }
    ):
        status = 409
    elif code.endswith("_NOT_FOUND"):
        status = 404
    elif code.endswith("_FORBIDDEN") or code in {
        "WORK_GRAPH_PRODUCER_FENCED",
        "WORK_GRAPH_RUNTIME_WORKER_MISMATCH",
    }:
        status = 403
    elif code == "WORK_GRAPH_LIMIT_EXCEEDED":
        status = 413
    else:
        status = 422
    raise HTTPException(
        status_code=status,
        detail={"message": "Work Graph request was rejected", "code": code},
    ) from error


@router.get("/projects")
def list_projects(
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
):
    _require_api(request)
    items = (
        db.query(WorkProject).filter(WorkProject.project_id.in_(visible_project_ids(db, actor)))
        .filter(WorkProject.space_id == actor.space_id)
        .order_by(WorkProject.created_at.asc(), WorkProject.project_id.asc())
        .all()
    )
    return {"items": [_project_out(project) for project in items]}


@router.get("/shadow-comparisons")
def list_shadow_comparisons(
    request: Request,
    db: DbSession,
    limit: int = Query(default=100, ge=1, le=500),
    actor: Actor = Depends(require_min_role("viewer")),
):
    _require_api(request)
    items = (
        db.query(WorkShadowComparison)
        .filter(WorkShadowComparison.space_id == actor.space_id, WorkShadowComparison.task_id.in_(filter_tasks_query(db, actor, db.query(AgentTask.task_id)).subquery()))
        .order_by(
            WorkShadowComparison.created_at.desc(),
            WorkShadowComparison.shadow_comparison_id.desc(),
        )
        .limit(limit)
        .all()
    )
    return {
        "items": [
            {
                "shadow_comparison_id": item.shadow_comparison_id,
                "source_mutation_id": item.source_mutation_id,
                "source_audit_id": item.source_audit_id,
                "task_id": item.task_id,
                "classifier_name": item.classifier_name,
                "classifier_version": item.classifier_version,
                "source_status": item.source_status,
                "canonical_status": item.canonical_status,
                "source_sha256": item.source_sha256,
                "canonical_sha256": item.canonical_sha256,
                "classification": item.classification,
                "created_at": item.created_at,
            }
            for item in items
        ]
    }


@router.get("/inbox")
def get_work_inbox(
    request: Request,
    db: DbSession,
    lens: str = Query(
        default="needs_attention",
        pattern="^(my_work|needs_attention|needs_review|team_queue)$",
    ),
    limit: int = Query(default=100, ge=1, le=500),
    q: str = Query(default="", max_length=160),
    project_id: str | None = Query(default=None, min_length=1, max_length=64),
    state: str = Query(
        default="all",
        pattern="^(all|not_started|queued|running|blocked|succeeded|failed|cancelled|review|accepted|changes_requested|rejected|attention)$",
    ),
    actor: Actor = Depends(require_min_role("viewer")),
):
    _require_api(request)
    search = q.strip()
    visible_projects = set(visible_project_ids(db, actor))
    base_query = (
        db.query(WorkTaskHead, WorkTaskRevision, WorkProject).filter(WorkTaskHead.project_id.in_(visible_projects))
        .join(
            WorkTaskRevision,
            and_(
                WorkTaskRevision.space_id == WorkTaskHead.space_id,
                WorkTaskRevision.task_revision_id == WorkTaskHead.current_task_revision_id,
            ),
        )
        .join(
            WorkProject,
            and_(
                WorkProject.space_id == WorkTaskHead.space_id,
                WorkProject.project_id == WorkTaskHead.project_id,
            ),
        )
        .filter(
            WorkTaskHead.space_id == actor.space_id,
            WorkTaskHead.lifecycle_state == "active",
        )
    )
    unfiltered_base_query = base_query
    if project_id:
        # An inaccessible project behaves like an empty filter result. This keeps
        # the endpoint useful for saved views without turning it into a project
        # existence oracle.
        base_query = base_query.filter(WorkTaskHead.project_id == project_id)
    if search:
        escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        base_query = base_query.filter(
            or_(
                WorkTaskRevision.canonical_title.ilike(pattern, escape="\\"),
                WorkTaskRevision.canonical_brief_markdown.ilike(pattern, escape="\\"),
                WorkProject.name.ilike(pattern, escape="\\"),
            )
        )
    if state != "all":
        if state == "review":
            base_query = base_query.filter(
                or_(
                    WorkTaskHead.review_state == "pending",
                    WorkTaskHead.attention_state == "review_required",
                )
            )
        elif state == "accepted":
            base_query = base_query.filter(WorkTaskHead.review_state == "accepted")
        elif state == "changes_requested":
            base_query = base_query.filter(WorkTaskHead.review_state == "changes_requested")
        elif state == "rejected":
            base_query = base_query.filter(WorkTaskHead.review_state == "rejected")
        elif state == "attention":
            # Failed execution is actionable even when the projection did not
            # persist a separate attention state. Keep this filter aligned with
            # the Project Center's attention count and the needs-attention lens.
            base_query = base_query.filter(
                or_(
                    WorkTaskHead.attention_state != "none",
                    WorkTaskHead.execution_state == "failed",
                )
            )
        else:
            base_query = base_query.filter(WorkTaskHead.execution_state == state)

    def filtered_query(selected_lens: str):
        if selected_lens == "my_work":
            return base_query.filter(
                WorkTaskRevision.created_by_actor_class == "user",
                WorkTaskRevision.created_by_actor_id == actor.actor_id,
            )
        if selected_lens == "needs_attention":
            return base_query.filter(
                or_(
                    WorkTaskHead.attention_state != "none",
                    WorkTaskHead.execution_state == "failed",
                )
            )
        if selected_lens == "needs_review":
            return base_query.filter(
                or_(
                    WorkTaskHead.review_state == "pending",
                    WorkTaskHead.attention_state == "review_required",
                )
            )
        return base_query

    def unfiltered_query(selected_lens: str):
        if selected_lens == "my_work":
            return unfiltered_base_query.filter(
                WorkTaskRevision.created_by_actor_class == "user",
                WorkTaskRevision.created_by_actor_id == actor.actor_id,
            )
        if selected_lens == "needs_attention":
            return unfiltered_base_query.filter(
                or_(
                    WorkTaskHead.attention_state != "none",
                    WorkTaskHead.execution_state == "failed",
                )
            )
        if selected_lens == "needs_review":
            return unfiltered_base_query.filter(
                or_(
                    WorkTaskHead.review_state == "pending",
                    WorkTaskHead.attention_state == "review_required",
                )
            )
        return unfiltered_base_query

    counts = {
        selected_lens: filtered_query(selected_lens).count()
        for selected_lens in (
            "my_work",
            "needs_attention",
            "needs_review",
            "team_queue",
        )
    }
    unfiltered_counts = {
        selected_lens: unfiltered_query(selected_lens).count()
        for selected_lens in (
            "my_work",
            "needs_attention",
            "needs_review",
            "team_queue",
        )
    }
    attention_priority = case(
        (WorkTaskHead.attention_state == "blocked", 0),
        (WorkTaskHead.attention_state == "approval_required", 1),
        (WorkTaskHead.attention_state == "review_required", 2),
        else_=3,
    )
    rows = (
        filtered_query(lens)
        .order_by(
            attention_priority.asc(),
            WorkTaskHead.updated_at.desc(),
            WorkTaskHead.task_head_id.asc(),
        )
        .limit(limit + 1)
        .all()
    )
    truncated = len(rows) > limit
    return {
        "schema": "work-graph.inbox.v2",
        "lens": lens,
        "filters": {
            "q": search,
            "project_id": project_id,
            "state": state,
        },
        "projects": [
            {"project_id": project.project_id, "name": project.name}
            for project in db.query(WorkProject)
            .filter(WorkProject.space_id == actor.space_id, WorkProject.project_id.in_(visible_projects))
            .order_by(WorkProject.name.asc(), WorkProject.project_id.asc())
            .all()
        ],
        "unfiltered_counts": unfiltered_counts,
        "counts": counts,
        "items": [
            {
                "task_head_id": head.task_head_id,
                "task_id": head.task_id,
                "project_id": head.project_id,
                "project_name": project.name,
                "version": head.version,
                "projection_revision": head.projection_revision,
                "lifecycle_state": head.lifecycle_state,
                "execution_state": head.execution_state,
                "review_state": head.review_state,
                "attention_state": head.attention_state,
                "current_run_id": head.current_run_id,
                "title": revision.canonical_title,
                "brief_markdown": revision.canonical_brief_markdown,
                "updated_at": head.updated_at,
            }
            for head, revision, project in rows[:limit]
        ],
        "truncated": truncated,
    }


@router.post("/projects")
def create_project(
    payload: WorkProjectCreateIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    _require_api(request, writes=True)
    try:
        result = WorkGraphService(db, limits=_limits(request)).create_project(
            _domain_actor(actor),
            CreateWorkProjectCommand(
                mutation_id=payload.mutation_id,
                name=payload.name,
                description_markdown=payload.description_markdown,
            ),
        )
        grant_project_creator(db, db.get(WorkProject, result.project_id), actor.actor_id)
        require_project_access(db, actor, result.project_id, "project.read")
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return _project_result_out(result)


@router.post("/tasks")
def create_work_task(
    payload: WorkTaskCreateIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    _require_api(request, writes=True)
    require_work_resource_access(db, actor, "project", payload.project_id, "work.create")
    try:
        result = WorkGraphService(db, limits=_limits(request)).create_task(
            _domain_actor(actor),
            CreateWorkTaskCommand(
                payload.mutation_id, payload.project_id, payload.expected_version,
                payload.title, payload.brief_markdown, tuple(payload.acceptance_criteria),
                payload.verification_contract,
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response()


@router.get("/projects/{project_id}")
def get_project(
    project_id: str,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
):
    _require_api(request)
    require_work_resource_access(db, actor, "project", project_id, "project.read")
    project = (
        db.query(WorkProject).filter(WorkProject.project_id.in_(visible_project_ids(db, actor)))
        .filter(
            WorkProject.space_id == actor.space_id,
            WorkProject.project_id == project_id,
        )
        .one_or_none()
    )
    if project is None:
        raise HTTPException(
            status_code=404,
            detail={"message": "Work project not found", "code": "WORK_GRAPH_PROJECT_NOT_FOUND"},
        )
    return _project_out(project)


@router.get("/projects/{project_id}/graph")
def get_project_graph(
    project_id: str,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
    graph_version: int | None = Query(default=None, ge=1),
    cursor: str | None = Query(default=None, min_length=1, max_length=64),
    limit: int = Query(default=100, ge=1, le=200),
):
    _require_api(request)
    require_work_resource_access(db, actor, "project", project_id, "project.read")
    project = (
        db.query(WorkProject).filter(WorkProject.project_id.in_(visible_project_ids(db, actor)))
        .filter(
            WorkProject.space_id == actor.space_id,
            WorkProject.project_id == project_id,
        )
        .one_or_none()
    )
    if project is None:
        raise HTTPException(
            status_code=404,
            detail={"message": "Work project not found", "code": "WORK_GRAPH_PROJECT_NOT_FOUND"},
        )
    if graph_version is not None and graph_version != project.graph_version:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Work graph snapshot changed",
                "code": "WORK_GRAPH_VERSION_CONFLICT",
                "current_graph_version": project.graph_version,
            },
        )
    query = db.query(WorkTaskHead).filter(
        WorkTaskHead.space_id == actor.space_id,
        WorkTaskHead.project_id == project.project_id,
    )
    if cursor is not None:
        query = query.filter(WorkTaskHead.task_head_id > cursor)
    heads = query.order_by(WorkTaskHead.task_head_id.asc()).limit(limit + 1).all()
    has_more = len(heads) > limit
    heads = heads[:limit]
    revisions = {
        revision.task_revision_id: revision
        for revision in db.query(WorkTaskRevision)
        .filter(
            WorkTaskRevision.space_id == actor.space_id,
            WorkTaskRevision.task_revision_id.in_(
                [head.current_task_revision_id for head in heads]
            ),
        )
        .all()
    }
    task_items: list[dict[str, object]] = []
    for head in heads:
        revision = revisions[head.current_task_revision_id]
        task_items.append({
            "task_head_id": head.task_head_id,
            "task_id": head.task_id,
            "project_id": head.project_id,
            "version": head.version,
            "projection_revision": head.projection_revision,
            "lifecycle_state": head.lifecycle_state,
            "execution_state": head.execution_state,
            "review_state": head.review_state,
            "attention_state": head.attention_state,
            "current_run_id": head.current_run_id,
            "title": revision.canonical_title,
        })
    relations = (
        db.query(WorkTaskRelation)
        .filter(
            WorkTaskRelation.space_id == actor.space_id,
            WorkTaskRelation.project_id == project.project_id,
        )
        .order_by(WorkTaskRelation.relation_id.asc())
        .all()
    )
    return {
        "schema": "work-graph.project-graph.v2",
        "project": _project_out(project),
        "graph_version": project.graph_version,
        "items": task_items,
        "relations": [
            {
                "relation_id": relation.relation_id,
                "kind": relation.kind,
                "source_task_head_id": relation.source_task_head_id,
                "target_task_head_id": relation.target_task_head_id,
            }
            for relation in relations
        ],
        "next_cursor": heads[-1].task_head_id if has_more and heads else None,
    }


@router.get("/tasks/{task_head_id}/merge-check")
def get_merge_check(
    task_head_id: str,
    request: Request,
    response: Response,
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
):
    from app.workspace_verification import approved_merge_manifest

    _require_api(request)
    require_work_resource_access(db, actor, "task", task_head_id, "work.review")
    response.headers["Cache-Control"] = "no-store"
    try:
        return approved_merge_manifest(db, actor.space_id, task_head_id)
    except WorkGraphServiceError as error:
        _raise_domain_error(error)
    except (KeyError, TypeError, ValueError, RecursionError) as error:
        raise HTTPException(status_code=409, detail={"code": "WORK_GRAPH_REVIEW_TARGET_STALE"}) from error


@router.get("/tasks/{task_head_id}")
def get_task_detail(
    task_head_id: str,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
    run_id: str | None = None,
):
    _require_api(request)
    require_work_resource_access(db, actor, "task", task_head_id, "project.read")
    head = (
        db.query(WorkTaskHead)
        .filter(
            WorkTaskHead.space_id == actor.space_id,
            WorkTaskHead.task_head_id == task_head_id,
        )
        .one_or_none()
    )
    if head is None:
        raise HTTPException(
            status_code=404,
            detail={"message": "Work task not found", "code": "WORK_GRAPH_TASK_NOT_FOUND"},
        )
    runs = (
        db.query(WorkRun)
        .filter(WorkRun.space_id == actor.space_id, WorkRun.task_head_id == head.task_head_id)
        .order_by(WorkRun.revision.desc())
        .all()
    )
    selected_id = run_id if run_id is not None else head.current_run_id
    current_run = next((run for run in runs if run.run_id == selected_id), None)
    historical = run_id is not None and run_id != head.current_run_id
    if run_id is not None and not current_run:
        raise HTTPException(status_code=404, detail={"code": "WORK_GRAPH_RUN_NOT_FOUND"})
    revision_id = current_run.task_revision_id if historical else head.current_task_revision_id
    revision = db.query(WorkTaskRevision).filter_by(
        space_id=actor.space_id, task_head_id=head.task_head_id, task_revision_id=revision_id,
    ).one()
    steps = [] if current_run is None else (
        db.query(WorkStep)
        .filter(WorkStep.space_id == actor.space_id, WorkStep.run_id == current_run.run_id)
        .order_by(WorkStep.sequence_hint.asc(), WorkStep.step_id.asc())
        .all()
    )
    dependencies = [] if current_run is None else (
        db.query(WorkStepDependency)
        .filter(
            WorkStepDependency.space_id == actor.space_id,
            WorkStepDependency.run_id == current_run.run_id,
        )
        .order_by(WorkStepDependency.step_dependency_id.asc())
        .all()
    )
    executions = [] if current_run is None else (
        db.query(WorkExecutionLink)
        .filter(
            WorkExecutionLink.space_id == actor.space_id,
            WorkExecutionLink.run_id == current_run.run_id,
        )
        .order_by(
            WorkExecutionLink.step_id.asc(),
            WorkExecutionLink.attempt_number.asc(),
            WorkExecutionLink.execution_link_id.asc(),
        )
        .all()
    )
    observed = execution_observations(db, actor, current_run, executions)
    checkpoints = [] if current_run is None else (
        db.query(WorkCheckpoint)
        .filter(
            WorkCheckpoint.space_id == actor.space_id,
            WorkCheckpoint.run_id == current_run.run_id,
        )
        .order_by(WorkCheckpoint.created_at.asc(), WorkCheckpoint.checkpoint_id.asc())
        .all()
    )
    handoffs = [] if current_run is None else (
        db.query(WorkHandoff)
        .filter(
            WorkHandoff.space_id == actor.space_id,
            WorkHandoff.run_id == current_run.run_id,
        )
        .order_by(WorkHandoff.created_at.asc(), WorkHandoff.handoff_id.asc())
        .all()
    )
    receipts_by_handoff = {
        receipt.handoff_id: receipt
        for receipt in db.query(WorkHandoffReceipt)
        .filter(
            WorkHandoffReceipt.space_id == actor.space_id,
            WorkHandoffReceipt.handoff_id.in_([handoff.handoff_id for handoff in handoffs]),
        )
        .order_by(WorkHandoffReceipt.created_at.asc())
        .all()
    }
    evidence = [] if current_run is None else (
        db.query(WorkArtifactEvidence)
        .filter(
            WorkArtifactEvidence.space_id == actor.space_id,
            WorkArtifactEvidence.run_id == current_run.run_id,
        )
        .order_by(WorkArtifactEvidence.created_at.asc())
        .all()
    )
    artifacts = {
        artifact.artifact_id: artifact
        for artifact in db.query(AgentArtifact)
        .filter(
            AgentArtifact.space_id == actor.space_id,
            AgentArtifact.artifact_id.in_([item.artifact_id for item in evidence]),
        )
        .all()
    }
    latest_verifications: dict[tuple[str, str], WorkArtifactVerification] = {}
    for verification in (
        db.query(WorkArtifactVerification)
        .filter(
            WorkArtifactVerification.space_id == actor.space_id,
            WorkArtifactVerification.artifact_evidence_id.in_(
                [item.artifact_evidence_id for item in evidence]
            ),
        )
        .order_by(
            WorkArtifactVerification.sequence.asc(),
            WorkArtifactVerification.created_at.asc(),
            WorkArtifactVerification.artifact_verification_id.asc(),
        )
        .all()
    ):
        latest_verifications[
            (verification.artifact_evidence_id, verification.criterion_key)
        ] = verification
    evidence_items: list[dict[str, object]] = []
    for item in evidence:
        artifact = artifacts.get(item.artifact_id)
        criterion_keys = json.loads(item.criterion_keys_json)
        criterion_verifications = []
        for criterion_key in criterion_keys:
            latest = latest_verifications.get(
                (item.artifact_evidence_id, criterion_key)
            )
            if latest is not None:
                criterion_verifications.append({
                    "artifact_verification_id": latest.artifact_verification_id,
                    "criterion_key": criterion_key,
                    "decision": latest.decision,
                    "sequence": latest.sequence,
                    "reason_classification": latest.reason_classification,
                    **({"verifier_actor_class": latest.verifier_actor_class,
                        "verifier_actor_id": latest.verifier_actor_id}
                       if latest.verifier_actor_class == "server" else {}),
                })
        decisions = {
            verification["criterion_key"]: verification["decision"]
            for verification in criterion_verifications
        }
        if "rejected" in decisions.values():
            verification_state = "rejected"
        elif criterion_keys and all(
            decisions.get(criterion_key) == "criterion_verified"
            for criterion_key in criterion_keys
        ):
            verification_state = "criterion_verified"
        elif item.hash_verified_at_creation:
            verification_state = "hash_verified"
        else:
            verification_state = "unverified"
        evidence_items.append({
            "artifact_evidence_id": item.artifact_evidence_id,
            "execution_link_id": item.execution_link_id,
            "artifact_id": item.artifact_id,
            "step_id": item.step_id,
            "title": artifact.title if artifact is not None else "",
            "content_kind": item.content_kind,
            "mime_type": item.mime_type,
            "byte_size": item.byte_size,
            "sha256": item.sha256,
            "criterion_keys": criterion_keys,
            "criterion_verifications": criterion_verifications,
            "verification_state": verification_state,
        })
    reviews = (
        db.query(WorkReviewDecision)
        .filter(
            WorkReviewDecision.space_id == actor.space_id,
            WorkReviewDecision.task_head_id == head.task_head_id,
        )
        .order_by(WorkReviewDecision.created_at.asc())
        .all()
    )
    if run_id is not None:
        reviews = [review for review in reviews if review.run_id == run_id]
    proposal = next((
        review for review in reviews
        if review.review_decision_id == head.latest_review_decision_id
        and review.decision == "propose_completion" and head.review_state == "pending"
    ), None)
    current_proposal = None if proposal is None else {
        "proposal_id": proposal.review_decision_id,
        "run_id": proposal.run_id,
        "task_version": proposal.task_version,
        "run_revision": proposal.run_revision,
        "artifact_set_digest": proposal.artifact_set_digest,
        "artifact_evidence_ids": json.loads(proposal.artifact_evidence_ids_json),
        "note_markdown": proposal.note_markdown,
        "is_current": WorkGraphService(db).review_proposal_is_current(
            head, current_run, proposal, evidence,
        ),
    }
    return {
        "schema": "work-graph.task-detail.v2",
        "observed_run_id": current_run.run_id if current_run else None,
        "task": {
            "task_head_id": head.task_head_id, "task_id": head.task_id,
            "project_id": head.project_id, "version": head.version,
            "projection_revision": head.projection_revision,
            "lifecycle_state": head.lifecycle_state,
            "execution_state": head.execution_state,
            "review_state": head.review_state,
            "attention_state": head.attention_state,
            "current_run_id": head.current_run_id,
            "latest_review_decision_id": head.latest_review_decision_id,
            "title": revision.canonical_title,
            "brief_markdown": revision.canonical_brief_markdown,
            "acceptance_criteria": json.loads(revision.acceptance_criteria_json),
            "criterion_digest": revision.criterion_digest,
            "task_revision_id": revision.task_revision_id, "task_revision_digest": revision.envelope_sha256,
        },
        "runs": [
            {
                "run_id": run.run_id, "revision": run.revision,
                "version": run.version, "topology_revision": run.topology_revision,
                "state": run.state, "predecessor_run_id": run.predecessor_run_id,
                "criterion_snapshot_digest": run.criterion_snapshot_digest,
            }
            for run in runs
        ],
        "steps": [
            {
                "step_id": step.step_id, "key": step.key, "kind": step.kind,
                "title": step.title, "objective_markdown": step.objective_markdown,
                "version": step.version, "sequence_hint": step.sequence_hint,
                "execution_state": step.execution_state,
            }
            for step in steps
        ],
        "dependencies": [
            {
                "step_dependency_id": dependency.step_dependency_id,
                "prerequisite_step_id": dependency.prerequisite_step_id,
                "dependent_step_id": dependency.dependent_step_id,
            }
            for dependency in dependencies
        ],
        "executions": [
            {
                "execution_link_id": execution.execution_link_id,
                "step_id": execution.step_id,
                "attempt_number": execution.attempt_number,
                "execution_id": execution.execution_id,
                "job_id": execution.job_id,
                **observed[execution.execution_link_id],
                "runtime_id": execution.runtime_id,
                "runtime_generation": execution.runtime_generation,
                "linked_at": execution.linked_at,
                "link_reason": execution.link_reason,
            }
            for execution in executions
        ],
        "checkpoints": [
            {
                "checkpoint_id": checkpoint.checkpoint_id,
                "step_id": checkpoint.step_id,
                "predecessor_checkpoint_id": checkpoint.predecessor_checkpoint_id,
                "summary_markdown": checkpoint.summary_markdown,
                "envelope_sha256": checkpoint.envelope_sha256,
                "created_at": checkpoint.created_at,
            }
            for checkpoint in checkpoints
        ],
        "handoffs": [
            {
                "handoff_id": handoff.handoff_id, "step_id": handoff.step_id,
                "requested_role": handoff.requested_role,
                "envelope_sha256": handoff.envelope_sha256,
                "receipt_decision": (
                    receipts_by_handoff[handoff.handoff_id].decision
                    if handoff.handoff_id in receipts_by_handoff else None
                ),
            }
            for handoff in handoffs
        ],
        "evidence": evidence_items,
        "current_proposal": current_proposal,
        "completion_submission_available": bool(
            not historical and current_run is not None and current_run.state == "active"
            and head.lifecycle_state == "active"
            and head.review_state in {"not_requested", "changes_requested"}
            and steps and all(step.execution_state == "succeeded" for step in steps)
        ),
        "reviews": [
            {
                "review_decision_id": review.review_decision_id, "run_id": review.run_id,
                "proposal_id": review.proposal_id, "decision": review.decision,
                "task_version": review.task_version,
                "run_revision": review.run_revision,
                "artifact_set_digest": review.artifact_set_digest,
                "note_markdown": review.note_markdown,
                "reviewer_actor_class": review.reviewer_actor_class,
                "reviewer_actor_id": review.reviewer_actor_id,
                "created_at": review.created_at,
            }
            for review in reviews
        ],
    }


@router.get("/tasks/{task_head_id}/evidence/{artifact_evidence_id}/content")
def get_evidence_content(
    task_head_id: str,
    artifact_evidence_id: str,
    request: Request,
    response: Response,
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
):
    _require_api(request)
    require_work_resource_access(db, actor, "task", task_head_id, "project.read")
    try:
        content = WorkGraphService(db).evidence_content(
            _domain_actor(actor), task_head_id, artifact_evidence_id,
        )
    except WorkGraphServiceError as error:
        _raise_domain_error(error)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return content


@router.patch("/projects/{project_id}")
def update_project(
    project_id: str,
    payload: WorkProjectUpdateIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    _require_api(request, writes=True)
    require_work_resource_access(db, actor, "project", project_id, "project.manage")
    try:
        result = WorkGraphService(db, limits=_limits(request)).update_project(
            _domain_actor(actor),
            UpdateWorkProjectCommand(
                payload.mutation_id, project_id, payload.expected_version,
                payload.name, payload.description_markdown,
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return _project_result_out(result)


@router.post("/projects/{project_id}/archive")
def archive_project(
    project_id: str,
    payload: WorkVersionMutationIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    _require_api(request, writes=True)
    require_work_resource_access(db, actor, "project", project_id, "project.manage")
    try:
        result = WorkGraphService(db, limits=_limits(request)).archive_project(
            _domain_actor(actor),
            ArchiveWorkProjectCommand(
                payload.mutation_id, project_id, payload.expected_version
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return _project_result_out(result)


@router.post("/projects/{project_id}/restore")
def restore_project(
    project_id: str,
    payload: WorkVersionMutationIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    _require_api(request, writes=True)
    require_work_resource_access(db, actor, "project", project_id, "project.manage")
    try:
        result = WorkGraphService(db, limits=_limits(request)).restore_project(
            _domain_actor(actor),
            RestoreWorkProjectCommand(
                payload.mutation_id, project_id, payload.expected_version
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return _project_result_out(result)


@router.post("/projects/{project_id}/relations")
def create_relation(
    project_id: str,
    payload: WorkTaskRelationCreateIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    _require_api(request, writes=True)
    require_work_resource_access(db, actor, "project", project_id, "work.create")
    try:
        result = WorkGraphService(db, limits=_limits(request)).create_task_relation(
            _domain_actor(actor),
            CreateWorkTaskRelationCommand(
                payload.mutation_id, project_id, payload.expected_graph_version,
                payload.kind, payload.source_task_head_id,
                payload.target_task_head_id,
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response() | {"schema": "work-graph.task-relation.v2"}


@router.delete("/projects/{project_id}/relations/{relation_id}")
def delete_relation(
    project_id: str,
    relation_id: str,
    payload: WorkTaskRelationDeleteIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    _require_api(request, writes=True)
    require_work_resource_access(db, actor, "project", project_id, "work.create")
    try:
        result = WorkGraphService(db, limits=_limits(request)).delete_task_relation(
            _domain_actor(actor),
            DeleteWorkTaskRelationCommand(
                payload.mutation_id, project_id, relation_id,
                payload.expected_graph_version,
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response() | {"schema": "work-graph.task-relation.v2"}


@router.post("/tasks/{task_head_id}/execution-plan")
def create_execution_plan(
    task_head_id: str,
    payload: WorkExecutionPlanCreateIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    _require_api(request, writes=True)
    require_work_resource_access(db, actor, "task", task_head_id, "work.create")
    try:
        result = WorkGraphService(db, limits=_limits(request)).create_execution_plan(
            _domain_actor(actor),
            CreateWorkExecutionPlanCommand(
                payload.mutation_id, task_head_id, payload.expected_task_version,
                tuple(WorkExecutionPlanStep(
                    step.key, step.kind, step.title, step.objective_markdown,
                    tuple(step.required_capabilities), step.authority_ceiling,
                    tuple(step.depends_on),
                ) for step in payload.steps),
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response() | {"schema": "work-graph.run.v2"}


@router.post("/runs")
def create_run(
    payload: WorkRunCreateIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    _require_api(request, writes=True)
    require_work_resource_access(db, actor, "task", payload.task_head_id, "work.create")
    try:
        result = WorkGraphService(db, limits=_limits(request)).create_run(
            _domain_actor(actor),
            CreateWorkRunCommand(
                payload.mutation_id, payload.task_head_id,
                payload.expected_task_version,
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response() | {"schema": "work-graph.run.v2"}


@router.post("/runs/{run_id}/steps")
def add_step(
    run_id: str,
    payload: WorkStepCreateIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    _require_api(request, writes=True)
    require_work_resource_access(db, actor, "run", run_id, "work.create")
    try:
        result = WorkGraphService(db, limits=_limits(request)).add_step(
            _domain_actor(actor),
            AddWorkStepCommand(
                payload.mutation_id, run_id, payload.expected_run_version,
                payload.key, payload.kind, payload.title,
                payload.objective_markdown, payload.sequence_hint,
                json.dumps(payload.required_capabilities, separators=(",", ":")),
                json.dumps(payload.authority_policy, separators=(",", ":")),
                payload.custom_subtype,
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response() | {"schema": "work-graph.run.v2"}


@router.post("/runs/{run_id}/dependencies")
def add_dependency(
    run_id: str,
    payload: WorkStepDependencyCreateIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    _require_api(request, writes=True)
    require_work_resource_access(db, actor, "run", run_id, "work.create")
    try:
        result = WorkGraphService(db, limits=_limits(request)).add_step_dependency(
            _domain_actor(actor),
            AddWorkStepDependencyCommand(
                payload.mutation_id, run_id, payload.expected_run_version,
                payload.prerequisite_step_id, payload.dependent_step_id,
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response() | {"schema": "work-graph.run.v2"}


@router.post("/runs/{run_id}/activate")
def activate_run(
    run_id: str,
    payload: WorkVersionMutationIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    _require_api(request, writes=True)
    require_work_resource_access(db, actor, "run", run_id, "work.create")
    try:
        result = WorkGraphService(db, limits=_limits(request)).activate_run(
            _domain_actor(actor),
            ActivateWorkRunCommand(
                payload.mutation_id, run_id, payload.expected_version
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response() | {"schema": "work-graph.run.v2"}


@router.post("/executions/bind")
def bind_existing_execution(
    payload: WorkExecutionBindIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    _require_api(request, writes=True)
    require_work_resource_access(db, actor, "step", payload.step_id, "work.dispatch")
    try:
        result = WorkGraphService(db, limits=_limits(request)).bind_existing_execution(
            _domain_actor(actor),
            BindExistingExecutionCommand(
                mutation_id=payload.mutation_id,
                run_id=payload.run_id,
                step_id=payload.step_id,
                expected_step_version=payload.expected_step_version,
                attempt_number=payload.attempt_number,
                execution_id=payload.execution_id,
                job_id=payload.job_id,
                runtime_id=payload.runtime_id,
                runtime_generation=payload.runtime_generation,
                link_reason=payload.link_reason,
            ),
        )
        capture_execution_link_authorization(db, actor, result.execution_link_id)
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response() | {"schema": "work-graph.execution-link.v2"}


@router.post("/adoptions")
def start_adoption(
    payload: WorkAdoptionStartIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    _require_api(request, writes=True)
    for source_task_id in payload.source_task_ids:
        source = db.query(AgentTask).filter(AgentTask.space_id == actor.space_id, AgentTask.task_id == source_task_id).one_or_none()
        if source is None:
            raise HTTPException(404, detail={"code": "TASK_NOT_FOUND", "message": "Task not found"})
        require_task_access(db, actor, source, write=True)
    imported_id = WorkGraphService._imported_project_id(str(actor.space_id))
    existing_project = db.get(WorkProject, imported_id)
    if existing_project is not None:
        require_project_access(db, actor, imported_id, "work.create")
    try:
        result = WorkGraphService(db, limits=_limits(request)).start_adoption(
            _domain_actor(actor),
            StartWorkAdoptionCommand(
                payload.mutation_id, tuple(payload.source_task_ids)
            ),
        )
        if existing_project is None:
            grant_project_creator(db, db.get(WorkProject, result.project_id), actor.actor_id)
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response() | {"schema": "work-graph.adoption.v2"}


@router.post("/adoptions/{adoption_run_id}/batches")
def adopt_next_batch(
    adoption_run_id: str,
    payload: WorkAdoptionBatchIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    _require_api(request, writes=True)
    require_work_resource_access(db, actor, "adoption", adoption_run_id, "work.create")
    adoption = db.get(WorkAdoptionRun, adoption_run_id)
    for source_task_id in json.loads(adoption.selection_json).get("task_ids", []):
        source = db.query(AgentTask).filter(AgentTask.space_id == actor.space_id, AgentTask.task_id == source_task_id).one_or_none()
        if source is None:
            raise HTTPException(404, detail={"code": "TASK_NOT_FOUND", "message": "Task not found"})
        require_task_access(db, actor, source, write=True)
    try:
        result = WorkGraphService(db, limits=_limits(request)).adopt_next_batch(
            _domain_actor(actor),
            AdoptWorkAdoptionBatchCommand(
                payload.mutation_id, adoption_run_id,
                payload.expected_version, payload.batch_size,
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response() | {"schema": "work-graph.adoption-batch.v2"}


@router.get("/adoptions/{adoption_run_id}")
def get_adoption(
    adoption_run_id: str,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
):
    _require_api(request)
    require_work_resource_access(db, actor, "adoption", adoption_run_id, "project.read")
    run = (
        db.query(WorkAdoptionRun)
        .filter(
            WorkAdoptionRun.space_id == actor.space_id,
            WorkAdoptionRun.adoption_run_id == adoption_run_id,
        )
        .one_or_none()
    )
    if run is None:
        raise HTTPException(
            status_code=404,
            detail={"message": "Adoption run not found", "code": "WORK_GRAPH_ADOPTION_NOT_FOUND"},
        )
    items = (
        db.query(WorkAdoptionItem)
        .filter(
            WorkAdoptionItem.space_id == actor.space_id,
            WorkAdoptionItem.adoption_run_id == run.adoption_run_id,
        )
        .order_by(WorkAdoptionItem.source_task_id.asc())
        .all()
    )
    return {
        "schema": "work-graph.adoption-detail.v2",
        "adoption_run_id": run.adoption_run_id, "project_id": run.project_id,
        "version": run.version, "state": run.state,
        "selected_count": run.selected_count,
        "processed_count": run.processed_count,
        "adopted_count": run.adopted_count,
        "no_op_count": run.no_op_count,
        "quarantined_count": run.quarantined_count,
        "items": [
            {
                "source_task_id": item.source_task_id,
                "outcome": item.outcome,
                "reason_classification": item.classification_code,
                "task_head_id": item.task_head_id,
            }
            for item in items
        ],
    }


@worker_router.post("/api/internal/work-graph/v2/steps/transition")
@worker_router.post("/api/worker/work-graph/v2/steps/transition")
def transition_step(
    payload: WorkStepTransitionIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    _require_api(request, writes=True)
    require_worker_work_access(db, actor, execution_id=payload.execution_id)
    try:
        result = WorkGraphService(db, limits=_limits(request)).transition_linked_step(
            _domain_actor(actor),
            TransitionLinkedStepCommand(
                payload.mutation_id, payload.execution_id,
                payload.expected_step_version, payload.state,
                payload.runtime_id, payload.runtime_generation,
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response() | {"schema": "work-graph.step-transition.v2"}


@worker_router.post("/api/internal/work-graph/v2/checkpoints")
@worker_router.post("/api/worker/work-graph/v2/checkpoints")
def create_checkpoint(
    payload: WorkCheckpointCreateIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    _require_api(request, writes=True)
    require_worker_work_access(db, actor, execution_link_id=payload.execution_link_id)
    try:
        result = WorkGraphService(db, limits=_limits(request)).create_checkpoint(
            _domain_actor(actor),
            CreateWorkCheckpointCommand(
                payload.mutation_id, payload.run_id, payload.step_id,
                payload.expected_task_version, payload.expected_run_version,
                payload.expected_step_version, payload.predecessor_checkpoint_id,
                payload.execution_link_id, payload.runtime_id,
                payload.runtime_generation, payload.summary_markdown,
                payload.state, payload.payload_schema,
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response() | {"schema": "work-graph.checkpoint.v2"}


@worker_router.post("/api/internal/work-graph/v2/handoffs")
@worker_router.post("/api/worker/work-graph/v2/handoffs")
def create_handoff(
    payload: WorkHandoffCreateIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    _require_api(request, writes=True)
    delegated_actor = require_worker_work_access(db, actor, execution_link_id=payload.execution_link_id)
    if payload.receiver_worker_selector:
        require_worker_access(db, delegated_actor, payload.receiver_worker_selector, "worker.execute")
    try:
        result = WorkGraphService(db, limits=_limits(request)).create_handoff(
            _domain_actor(actor),
            CreateWorkHandoffCommand(
                payload.mutation_id, payload.run_id, payload.step_id,
                payload.expected_task_version, payload.expected_run_version,
                payload.expected_step_version, payload.source_checkpoint_id,
                payload.execution_link_id, payload.runtime_id,
                payload.runtime_generation, payload.objective_markdown,
                payload.constraints, payload.acceptance_criteria,
                payload.unresolved_risks, payload.artifact_refs,
                payload.checkpoint_refs, payload.workspace_context,
                payload.requested_role, payload.authority_policy,
                payload.required_capabilities, payload.receiver_worker_selector,
                payload.receiver_provider_selector, payload.receiver_runtime_selector,
                payload.envelope_schema,
            ),
        )
        snapshot_job_id = "job_" + hashlib.sha256(f"workspace-snapshot:{result.handoff_id}".encode("utf-8")).hexdigest()[:32]
        capture_snapshot_job_authorization(db, delegated_actor, snapshot_job_id)
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response() | {"schema": "work-graph.handoff.v2"}


@worker_router.post("/api/internal/work-graph/v2/handoffs/{handoff_id}/ack")
@worker_router.post("/api/worker/work-graph/v2/handoffs/{handoff_id}/ack")
def acknowledge_handoff(
    handoff_id: str,
    payload: WorkHandoffAcknowledgeIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    _require_api(request, writes=True)
    handoff = db.query(WorkHandoff).filter(WorkHandoff.space_id == actor.space_id, WorkHandoff.handoff_id == handoff_id).one_or_none()
    run = db.query(WorkRun).filter(WorkRun.space_id == actor.space_id, WorkRun.run_id == handoff.run_id).one_or_none() if handoff else None
    if run is None:
        raise HTTPException(404, detail={"code": "WORK_GRAPH_HANDOFF_NOT_FOUND", "message": "Handoff not found"})
    require_worker_work_access(db, actor, project_id=run.project_id)
    try:
        result = WorkGraphService(db, limits=_limits(request)).acknowledge_handoff(
            _domain_actor(actor),
            AcknowledgeWorkHandoffCommand(
                payload.mutation_id, handoff_id,
                payload.observed_envelope_sha256, payload.decision,
                payload.reason_classification, payload.receiver_runtime_id,
                payload.receiver_runtime_generation,
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response() | {"schema": "work-graph.handoff-receipt.v2"}


@worker_router.post("/api/internal/work-graph/v2/evidence")
@worker_router.post("/api/worker/work-graph/v2/evidence")
def attach_evidence(
    payload: WorkArtifactEvidenceCreateIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    _require_api(request, writes=True)
    require_worker_work_access(db, actor, execution_link_id=payload.execution_link_id, run_id=payload.run_id)
    try:
        result = WorkGraphService(db, limits=_limits(request)).attach_artifact_evidence(
            _domain_actor(actor),
            AttachArtifactEvidenceCommand(
                payload.mutation_id, payload.artifact_id, payload.run_id,
                payload.step_id, payload.checkpoint_id, payload.execution_link_id,
                payload.runtime_id, payload.runtime_generation,
                payload.content_kind, payload.source_kind, payload.mime_type,
                payload.byte_size, payload.sha256, tuple(payload.criterion_keys),
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response() | {"schema": "work-graph.artifact-evidence.v2"}


@worker_router.post("/api/internal/work-graph/v2/completion-proposals")
@worker_router.post("/api/worker/work-graph/v2/completion-proposals")
def propose_completion(
    payload: WorkCompletionProposalIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    _require_api(request, writes=True)
    require_worker_work_access(db, actor, run_id=payload.run_id)
    try:
        result = WorkGraphService(db, limits=_limits(request)).propose_completion(
            _domain_actor(actor),
            ProposeWorkCompletionCommand(
                payload.mutation_id, payload.run_id,
                payload.expected_task_version, payload.expected_run_revision,
                tuple(payload.artifact_evidence_ids), payload.note_markdown,
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response() | {"schema": "work-graph.review-proposal.v2"}


@router.post("/completion-proposals")
def submit_verified_delivery(
    payload: WorkCompletionProposalIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    _require_api(request, writes=True)
    require_work_resource_access(db, actor, "run", payload.run_id, "work.review")
    try:
        result = WorkGraphService(db, limits=_limits(request)).propose_completion(
            _domain_actor(actor),
            ProposeWorkCompletionCommand(
                payload.mutation_id, payload.run_id,
                payload.expected_task_version, payload.expected_run_revision,
                tuple(payload.artifact_evidence_ids), payload.note_markdown,
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response() | {"schema": "work-graph.review-proposal.v2"}


@router.post("/reviews/{proposal_id}/replace")
def replace_completion_proposal(
    proposal_id: str, payload: WorkCompletionProposalIn, request: Request, db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    _require_api(request, writes=True)
    require_work_resource_access(db, actor, "review", proposal_id, "work.review")
    try:
        result = WorkGraphService(db, limits=_limits(request)).replace_completion_proposal(
            _domain_actor(actor), ReplaceWorkCompletionCommand(
                payload.mutation_id, payload.run_id, payload.expected_task_version,
                payload.expected_run_revision, tuple(payload.artifact_evidence_ids),
                payload.note_markdown, proposal_id,
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response() | {"schema": "work-graph.review-proposal.v2"}


@router.post("/evidence/{artifact_evidence_id}/verify")
def verify_evidence(
    artifact_evidence_id: str,
    payload: WorkArtifactVerificationIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    _require_api(request, writes=True)
    require_work_resource_access(db, actor, "evidence", artifact_evidence_id, "work.review")
    try:
        result = WorkGraphService(db, limits=_limits(request)).verify_artifact_evidence(
            _domain_actor(actor),
            VerifyArtifactEvidenceCommand(
                payload.mutation_id, artifact_evidence_id, payload.criterion_key,
                payload.predecessor_artifact_verification_id, payload.sequence,
                payload.decision, payload.reason_classification,
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response() | {"schema": "work-graph.artifact-verification.v2"}


@router.post("/reviews/{proposal_id}/decision")
def decide_review(
    proposal_id: str,
    payload: WorkReviewDecisionIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    _require_api(request, writes=True)
    require_work_resource_access(db, actor, "review", proposal_id, "work.review")
    try:
        result = WorkGraphService(db, limits=_limits(request)).decide_review(
            _domain_actor(actor),
            DecideWorkReviewCommand(
                payload.mutation_id, proposal_id, payload.expected_task_version,
                payload.expected_run_revision, payload.decision,
                payload.note_markdown,
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response() | {"schema": "work-graph.review-decision.v2"}


@router.post("/reviews/{proposal_id}/request-changes")
def request_review_changes(
    proposal_id: str,
    payload: WorkReviewChangesIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    _require_api(request, writes=True)
    require_work_resource_access(db, actor, "review", proposal_id, "work.review")
    try:
        result = WorkGraphService(db, limits=_limits(request)).request_review_changes(
            _domain_actor(actor),
            RequestWorkReviewChangesCommand(
                payload.mutation_id, proposal_id, payload.expected_task_version,
                payload.expected_run_revision, payload.reason,
            ),
        )
        db.commit()
    except WorkGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return result.to_receipt_response() | {"schema": "work-graph.review-changes.v2"}
