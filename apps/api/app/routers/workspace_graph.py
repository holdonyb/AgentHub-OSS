from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.core.deps import Actor, DbSession, require_min_role, require_worker
from app.models import FileRef, RepositoryRef, WorkProject, WorkspaceBinding
from app.schemas import (
    FileRefCaptureIn,
    RepositoryRefCreateIn,
    WorkspaceBindingCreateIn,
)
from app.workspace_graph_service import (
    BindWorkspaceCommand,
    CaptureFileRefCommand,
    CreateRepositoryRefCommand,
    WorkspaceGraphActor,
    WorkspaceGraphService,
    WorkspaceGraphServiceError,
)


router = APIRouter(prefix="/api/work-graph/v2", tags=["workspace-graph-v1"])
worker_router = APIRouter(tags=["workspace-graph-v1-worker"])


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


def _actor(actor: Actor) -> WorkspaceGraphActor:
    assert actor.space_id is not None
    return WorkspaceGraphActor(actor.space_id, actor.actor_type, actor.actor_id)


def _raise_domain_error(error: WorkspaceGraphServiceError) -> None:
    code = str(error)
    if code in {
        "WORKSPACE_MUTATION_ID_REUSED",
        "WORKSPACE_VERSION_CONFLICT",
        "WORKSPACE_BASE_MISMATCH",
        "WORKSPACE_DIRTY_CONFLICT",
        "WORKSPACE_STALE_DIGEST",
        "WORKSPACE_BINDING_INACTIVE",
    }:
        status = 409
    elif code in {"WORKSPACE_NOT_FOUND", "WORKSPACE_REPLAY_TARGET_MISSING"}:
        status = 404
    elif code == "WORKSPACE_WRONG_WORKER":
        status = 403
    elif code == "WORKSPACE_RECEIPT_TOO_LARGE":
        status = 413
    else:
        status = 422
    raise HTTPException(
        status_code=status,
        detail={"message": "Workspace Graph request was rejected", "code": code},
    ) from error


@router.post("/projects/{project_id}/repositories")
def create_repository_ref(
    project_id: str,
    payload: RepositoryRefCreateIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    _require_api(request, writes=True)
    try:
        result = WorkspaceGraphService(db).create_repository_ref(
            _actor(actor),
            CreateRepositoryRefCommand(
                payload.mutation_id,
                project_id,
                payload.expected_version,
                payload.remote_url,
                payload.base_commit,
            ),
        )
        db.commit()
    except WorkspaceGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return {"schema": "workspace-graph.repository-ref.v1", **asdict(result)}


@router.get("/projects/{project_id}/workspace")
def get_project_workspace(
    project_id: str,
    request: Request,
    db: DbSession,
    limit: int = Query(default=100, ge=1, le=500),
    actor: Actor = Depends(require_min_role("viewer")),
):
    _require_api(request)
    project = (
        db.query(WorkProject)
        .filter(
            WorkProject.space_id == actor.space_id,
            WorkProject.project_id == project_id,
        )
        .one_or_none()
    )
    if project is None:
        raise HTTPException(
            status_code=404,
            detail={"message": "Workspace project not found", "code": "WORKSPACE_NOT_FOUND"},
        )
    repositories = (
        db.query(RepositoryRef)
        .filter(
            RepositoryRef.space_id == actor.space_id,
            RepositoryRef.project_id == project_id,
        )
        .order_by(RepositoryRef.created_at.desc(), RepositoryRef.repository_ref_id.desc())
        .limit(limit)
        .all()
    )
    bindings = (
        db.query(WorkspaceBinding)
        .filter(
            WorkspaceBinding.space_id == actor.space_id,
            WorkspaceBinding.project_id == project_id,
        )
        .order_by(WorkspaceBinding.created_at.desc(), WorkspaceBinding.workspace_binding_id.desc())
        .limit(limit)
        .all()
    )
    file_refs = (
        db.query(FileRef)
        .filter(FileRef.space_id == actor.space_id, FileRef.project_id == project_id)
        .order_by(FileRef.captured_at.desc(), FileRef.file_ref_id.desc())
        .limit(limit)
        .all()
    )
    return {
        "schema": "workspace-graph.project.v1",
        "project_id": project_id,
        "repositories": [
            {
                "repository_ref_id": row.repository_ref_id,
                "project_id": row.project_id,
                "remote_fingerprint": row.remote_fingerprint,
                "base_commit": row.base_commit,
                "version": row.version,
            }
            for row in repositories
        ],
        "bindings": [
            {
                "workspace_binding_id": row.workspace_binding_id,
                "project_id": row.project_id,
                "repository_ref_id": row.repository_ref_id,
                "worker_id": row.worker_id,
                "remote_fingerprint": row.remote_fingerprint,
                "observed_base_commit": row.observed_base_commit,
                "state": row.state,
                "version": row.version,
            }
            for row in bindings
        ],
        "file_refs": [
            {
                "file_ref_id": row.file_ref_id,
                "project_id": row.project_id,
                "repository_ref_id": row.repository_ref_id,
                "workspace_binding_id": row.workspace_binding_id,
                "worker_id": row.worker_id,
                "relative_path": row.relative_path,
                "captured_base_commit": row.captured_base_commit,
                "sha256": row.sha256,
                "byte_size": row.byte_size,
                "producer_kind": row.producer_kind,
                "producer_id": row.producer_id,
                "version": row.version,
            }
            for row in file_refs
        ],
    }


@worker_router.post("/api/internal/work-graph/v2/projects/{project_id}/workspace-bindings")
@worker_router.post("/api/worker/work-graph/v2/projects/{project_id}/workspace-bindings")
def bind_workspace(
    project_id: str,
    payload: WorkspaceBindingCreateIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    _require_api(request, writes=True)
    try:
        result = WorkspaceGraphService(db).bind_workspace(
            _actor(actor),
            BindWorkspaceCommand(
                payload.mutation_id,
                project_id,
                payload.repository_ref_id,
                payload.expected_version,
                actor.actor_id,
                payload.workspace_root,
                payload.observed_base_commit,
                payload.dirty,
            ),
        )
        db.commit()
    except WorkspaceGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return {"schema": "workspace-graph.workspace-binding.v1", **asdict(result)}


@worker_router.post("/api/internal/work-graph/v2/projects/{project_id}/file-refs")
@worker_router.post("/api/worker/work-graph/v2/projects/{project_id}/file-refs")
def capture_file_ref(
    project_id: str,
    payload: FileRefCaptureIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    _require_api(request, writes=True)
    try:
        result = WorkspaceGraphService(db).capture_file_ref(
            _actor(actor),
            CaptureFileRefCommand(
                payload.mutation_id,
                project_id,
                payload.repository_ref_id,
                payload.workspace_binding_id,
                payload.expected_version,
                actor.actor_id,
                payload.relative_path,
                payload.captured_base_commit,
                payload.expected_sha256,
                payload.observed_sha256,
                payload.byte_size,
                payload.producer_kind,
                payload.producer_id,
            ),
        )
        db.commit()
    except WorkspaceGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return {"schema": "workspace-graph.file-ref.v1", **asdict(result)}


__all__ = ["router", "worker_router"]
