from __future__ import annotations

from app.core.resource_access import capture_snapshot_job_authorization, capture_transfer_authorization, require_worker_work_access, revalidate_transfer_authorization

from app.core.resource_access import require_project_access

from dataclasses import asdict
import hashlib

from agenthub_protocol.workspace_snapshot import (
    SnapshotObject,
    SnapshotObjectObservation,
    WorkspaceSnapshotError,
)
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.core.deps import Actor, DbSession, require_min_role, require_worker
from app.models import (
    FileRef,
    FileTransfer,
    RepositoryRef,
    WorkProject,
    WorkspaceBinding,
    WorkspaceSnapshot,
    WorkspaceSnapshotReceipt,
)
from app.routers.workspace_files import transfer_download_ticket
from app.schemas import (
    FileRefCaptureIn,
    RepositoryRefCreateIn,
    WorkspaceBindingCreateIn,
    WorkspaceSnapshotAcknowledgeIn,
    WorkspaceSnapshotRegisterIn,
    WorkspaceSnapshotTransferAllocateIn,
)
from app.workspace_graph_service import (
    AcknowledgeWorkspaceSnapshotCommand,
    AllocateWorkspaceSnapshotTransfersCommand,
    BindWorkspaceCommand,
    CaptureFileRefCommand,
    CreateRepositoryRefCommand,
    RegisterWorkspaceSnapshotCommand,
    WorkspaceGraphActor,
    WorkspaceGraphService,
    WorkspaceGraphServiceError,
    WorkspaceSnapshotTransferSpec,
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
        "WORKSPACE_SNAPSHOT_TRANSFER_NOT_READY",
        "WORKSPACE_SNAPSHOT_TRANSFER_MISMATCH",
        "WORKSPACE_SNAPSHOT_BASE_MISMATCH",
        "WORKSPACE_SNAPSHOT_MANIFEST_MISMATCH",
        "WORKSPACE_SNAPSHOT_OBJECT_MISMATCH",
        "WORKSPACE_SNAPSHOT_OBJECT_SET_MISMATCH",
        "WORKSPACE_SNAPSHOT_INCOMPLETE",
        "WORKSPACE_SNAPSHOT_ALREADY_REGISTERED",
        "WORKSPACE_SNAPSHOT_ALREADY_ACKNOWLEDGED",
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
    require_project_access(db, actor, project_id, "project.manage")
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
    require_project_access(db, actor, project_id, "project.read")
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
    snapshots = (
        db.query(WorkspaceSnapshot)
        .filter(
            WorkspaceSnapshot.space_id == actor.space_id,
            WorkspaceSnapshot.project_id == project_id,
        )
        .order_by(WorkspaceSnapshot.created_at.desc(), WorkspaceSnapshot.snapshot_id.desc())
        .limit(limit)
        .all()
    )
    snapshot_receipts = (
        db.query(WorkspaceSnapshotReceipt)
        .filter(
            WorkspaceSnapshotReceipt.space_id == actor.space_id,
            WorkspaceSnapshotReceipt.project_id == project_id,
        )
        .order_by(
            WorkspaceSnapshotReceipt.created_at.desc(),
            WorkspaceSnapshotReceipt.workspace_snapshot_receipt_id.desc(),
        )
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
        "snapshots": [
            {
                "snapshot_id": row.snapshot_id,
                "project_id": row.project_id,
                "repository_ref_id": row.repository_ref_id,
                "source_worker_id": row.source_worker_id,
                "source_execution_link_id": row.source_execution_link_id,
                "handoff_id": row.handoff_id,
                "base_commit": row.base_commit,
                "head_commit": row.head_commit,
                "manifest_sha256": row.manifest_sha256,
                "object_count": row.object_count,
                "total_size_bytes": row.total_size_bytes,
                "version": row.version,
            }
            for row in snapshots
        ],
        "snapshot_receipts": [
            {
                "workspace_snapshot_receipt_id": row.workspace_snapshot_receipt_id,
                "snapshot_id": row.snapshot_id,
                "handoff_id": row.handoff_id,
                "receiver_worker_id": row.receiver_worker_id,
                "observed_manifest_sha256": row.observed_manifest_sha256,
                "receiver_base_commit": row.receiver_base_commit,
                "decision": row.decision,
                "reason_classification": row.reason_classification,
            }
            for row in snapshot_receipts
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
    require_worker_work_access(db, actor, project_id=project_id, workspace_root=payload.workspace_root, prepare_only=True)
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
    require_worker_work_access(db, actor, project_id=project_id)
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


@worker_router.post(
    "/api/internal/work-graph/v2/projects/{project_id}/snapshot-transfer-allocations"
)
@worker_router.post(
    "/api/worker/work-graph/v2/projects/{project_id}/snapshot-transfer-allocations"
)
def allocate_workspace_snapshot_transfers(
    project_id: str,
    payload: WorkspaceSnapshotTransferAllocateIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    _require_api(request, writes=True)
    delegating_actor = require_worker_work_access(db, actor, project_id=project_id, execution_link_id=payload.source_execution_link_id)
    settings = request.app.state.settings
    try:
        result = WorkspaceGraphService(
            db,
            transfer_ttl_seconds=settings.file_transfer_ttl_seconds,
            max_transfer_bytes=settings.max_file_transfer_bytes,
        ).allocate_workspace_snapshot_transfers(
            _actor(actor),
            AllocateWorkspaceSnapshotTransfersCommand(
                payload.mutation_id,
                project_id,
                payload.repository_ref_id,
                payload.source_workspace_binding_id,
                payload.handoff_id,
                payload.source_execution_link_id,
                payload.expected_version,
                tuple(
                    WorkspaceSnapshotTransferSpec(
                        capture_id=item.capture_id,
                        kind=item.kind,
                        sha256=item.sha256,
                        size_bytes=item.size_bytes,
                        relative_path=item.relative_path,
                        file_ref_id=item.file_ref_id,
                    )
                    for item in payload.objects
                ),
            ),
        )
        for allocation in result.objects:
            transfer = db.query(FileTransfer).filter(FileTransfer.space_id == actor.space_id, FileTransfer.transfer_id == allocation.transfer_id).one()
            transfer.created_by = delegating_actor.actor_id
            capture_transfer_authorization(db, transfer, delegating_actor)
        db.commit()
    except WorkspaceGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    return {
        "schema": "workspace-graph.snapshot-transfer-allocation.v1",
        "handoff_id": result.handoff_id,
        "objects": [asdict(item) for item in result.objects],
    }


@worker_router.post("/api/internal/work-graph/v2/projects/{project_id}/snapshots")
@worker_router.post("/api/worker/work-graph/v2/projects/{project_id}/snapshots")
def register_workspace_snapshot(
    project_id: str,
    payload: WorkspaceSnapshotRegisterIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    _require_api(request, writes=True)
    delegated_actor = require_worker_work_access(db, actor, project_id=project_id, execution_link_id=payload.source_execution_link_id)
    try:
        result = WorkspaceGraphService(db).register_workspace_snapshot(
            _actor(actor),
            RegisterWorkspaceSnapshotCommand(
                payload.mutation_id,
                project_id,
                payload.repository_ref_id,
                payload.source_workspace_binding_id,
                payload.handoff_id,
                payload.source_execution_link_id,
                payload.expected_version,
                payload.base_commit,
                payload.head_commit,
                tuple(
                    SnapshotObject(
                        object_id=item.object_id,
                        kind=item.kind,
                        sha256=item.sha256,
                        size_bytes=item.size_bytes,
                        relative_path=item.relative_path,
                        file_ref_id=item.file_ref_id,
                    )
                    for item in payload.objects
                ),
            ),
        )
        receiver_job_id = "job_" + hashlib.sha256(f"workspace-snapshot-apply:{result.snapshot_id}".encode("utf-8")).hexdigest()[:32]
        capture_snapshot_job_authorization(db, delegated_actor, receiver_job_id)
        db.commit()
    except (WorkspaceGraphServiceError, WorkspaceSnapshotError) as error:
        db.rollback()
        _raise_domain_error(error)
    return {"schema": "workspace-graph.workspace-snapshot.v1", **asdict(result)}


@worker_router.post(
    "/api/internal/work-graph/v2/projects/{project_id}/snapshot-receipts"
)
@worker_router.post(
    "/api/worker/work-graph/v2/projects/{project_id}/snapshot-receipts"
)
def acknowledge_workspace_snapshot(
    project_id: str,
    payload: WorkspaceSnapshotAcknowledgeIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    _require_api(request, writes=True)
    require_worker_work_access(db, actor, project_id=project_id)
    try:
        result = WorkspaceGraphService(db).acknowledge_workspace_snapshot(
            _actor(actor),
            AcknowledgeWorkspaceSnapshotCommand(
                payload.mutation_id,
                project_id,
                payload.snapshot_id,
                payload.handoff_id,
                payload.receiver_workspace_binding_id,
                payload.expected_version,
                payload.observed_manifest_sha256,
                payload.receiver_base_commit,
                tuple(
                    SnapshotObjectObservation(
                        object_id=item.object_id,
                        sha256=item.sha256,
                        size_bytes=item.size_bytes,
                        complete=item.complete,
                    )
                    for item in payload.observations
                ),
            ),
        )
        db.commit()
    except (WorkspaceGraphServiceError, WorkspaceSnapshotError) as error:
        db.rollback()
        _raise_domain_error(error)
    return {
        "schema": "workspace-graph.workspace-snapshot-receipt.v1",
        "project_id": project_id,
        **asdict(result),
    }


@worker_router.get(
    "/api/internal/work-graph/v2/snapshots/{snapshot_id}/pull-tickets"
)
@worker_router.get(
    "/api/worker/work-graph/v2/snapshots/{snapshot_id}/pull-tickets"
)
def get_workspace_snapshot_pull_tickets(
    snapshot_id: str,
    receiver_workspace_binding_id: str,
    expected_version: int,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    _require_api(request)
    snapshot = db.query(WorkspaceSnapshot).filter(WorkspaceSnapshot.space_id == actor.space_id, WorkspaceSnapshot.snapshot_id == snapshot_id).one_or_none()
    if snapshot is None:
        raise HTTPException(404, detail={"code": "WORKSPACE_NOT_FOUND", "message": "Snapshot not found"})
    require_worker_work_access(db, actor, project_id=snapshot.project_id)
    try:
        plan = WorkspaceGraphService(
            db,
            transfer_ttl_seconds=request.app.state.settings.file_transfer_ttl_seconds,
        ).get_workspace_snapshot_pull_objects(
            _actor(actor),
            snapshot_id,
            receiver_workspace_binding_id,
            expected_version,
        )
    except WorkspaceGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    db.commit()
    tickets = []
    for item in plan.objects:
        transfer = (
            db.query(FileTransfer)
            .filter(
                FileTransfer.space_id == actor.space_id,
                FileTransfer.transfer_id == item.transfer_id,
            )
            .one()
        )
        revalidate_transfer_authorization(db, transfer)
        ticket = transfer_download_ticket(
            transfer, request, use_transfer_expiry=True
        )
        tickets.append(
            {
                "object_id": item.transfer_id,
                "sha256": item.sha256,
                "size_bytes": item.size_bytes,
                **ticket,
            }
        )
    return {
        "schema": "workspace-graph.workspace-snapshot-pull.v1",
        "snapshot_id": plan.snapshot_id,
        "manifest_version": plan.manifest_version,
        "canonical_manifest_json": plan.canonical_manifest_json,
        "manifest_sha256": plan.manifest_sha256,
        "objects": tickets,
    }


@worker_router.get(
    "/api/internal/work-graph/v2/snapshots/{snapshot_id}/objects/{object_id}/pull-ticket"
)
@worker_router.get(
    "/api/worker/work-graph/v2/snapshots/{snapshot_id}/objects/{object_id}/pull-ticket"
)
def get_workspace_snapshot_object_pull_ticket(
    snapshot_id: str,
    object_id: str,
    receiver_workspace_binding_id: str,
    expected_version: int,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    _require_api(request)
    snapshot = db.query(WorkspaceSnapshot).filter(WorkspaceSnapshot.space_id == actor.space_id, WorkspaceSnapshot.snapshot_id == snapshot_id).one_or_none()
    if snapshot is None:
        raise HTTPException(404, detail={"code": "WORKSPACE_NOT_FOUND", "message": "Snapshot not found"})
    require_worker_work_access(db, actor, project_id=snapshot.project_id)
    try:
        plan = WorkspaceGraphService(
            db,
            transfer_ttl_seconds=request.app.state.settings.file_transfer_ttl_seconds,
        ).get_workspace_snapshot_pull_objects(
            _actor(actor),
            snapshot_id,
            receiver_workspace_binding_id,
            expected_version,
            object_id,
        )
    except WorkspaceGraphServiceError as error:
        db.rollback()
        _raise_domain_error(error)
    db.commit()
    item = plan.objects[0]
    transfer = (
        db.query(FileTransfer)
        .filter(
            FileTransfer.space_id == actor.space_id,
            FileTransfer.transfer_id == item.transfer_id,
        )
        .one()
    )
    revalidate_transfer_authorization(db, transfer)
    return {
        "schema": "workspace-graph.workspace-snapshot-object-pull.v1",
        "snapshot_id": plan.snapshot_id,
        "manifest_sha256": plan.manifest_sha256,
        "object": {
            "object_id": item.transfer_id,
            "sha256": item.sha256,
            "size_bytes": item.size_bytes,
            **transfer_download_ticket(
                transfer, request, use_transfer_expiry=True
            ),
        },
    }


__all__ = ["router", "worker_router"]
