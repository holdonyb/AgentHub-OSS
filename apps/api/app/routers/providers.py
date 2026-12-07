from __future__ import annotations

from app.core.resource_access import capture_job_authorization, require_worker_access, visible_worker_ids

from fastapi import APIRouter, Depends, HTTPException, Request

from app.core.audit import write_event
from app.core.deps import Actor, DbSession, require_min_role, require_worker
from app.core.job_blobs import set_job_bodies
from app.core.json import dumps_json, loads_json
from app.models import Job, ProviderSnapshot, Worker, utcnow
from app.routers.internal import _assert_worker_binding
from app.routers.internal import _runtime_limits
from app.runtime_compat import RuntimeCompatibilityService, run_shadow_operation
from app.schemas import ProviderSnapshotsIn
from app.services import NON_BACKEND_CAPABILITY_KEYS, job_out, provider_snapshot_out, reachable_agent_backends

router = APIRouter()
AUTH_STATUSES = {"ready", "auth_required", "handoff_required", "unknown"}


@router.get("/api/providers")
def list_provider_snapshots(
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
):
    from app.routers.open_agents import list_enabled_space_connectors

    rows = (
        db.query(ProviderSnapshot)
        .filter(ProviderSnapshot.space_id == actor.space_id, ProviderSnapshot.worker_id.in_(visible_worker_ids(db, actor)))
        .order_by(ProviderSnapshot.worker_id.asc(), ProviderSnapshot.backend.asc())
        .all()
    )
    items = [provider_snapshot_out(row) for row in rows]
    for entry, stored in list_enabled_space_connectors(db, actor.space_id):
        backend_id = str(stored.get("backend_id") or "")
        display_name = str(stored.get("display_name") or backend_id)
        transport = str(stored.get("transport") or "openai-chat")
        default_model = str(stored.get("default_model") or "").strip()
        models = (
            [{"id": default_model, "label": default_model}]
            if default_model
            else [{"id": "default", "label": "Default"}]
        )
        stamp = entry.updated_at or entry.created_at
        items.append(
            {
                "space_id": actor.space_id,
                "worker_id": "open-connector",
                "backend": backend_id,
                "status": "available",
                "available": True,
                "auth_status": "ready",
                "models": models,
                "modes": [],
                "features": {
                    "display_name": display_name,
                    "open_connector": True,
                    "transport": transport,
                },
                "diagnostics": {
                    "available": True,
                    "auth_status": "ready",
                    "open_connector": True,
                    "transport": transport,
                },
                "fetched_at": stamp,
                "updated_at": stamp,
            }
        )
    return {"items": items}


def _require_provider_worker_backend(db: DbSession, space_id: str | None, worker_id: str, backend: str) -> Worker:
    worker = db.query(Worker).filter(Worker.space_id == space_id, Worker.worker_id == worker_id).one_or_none()
    if worker is None:
        raise HTTPException(status_code=409, detail={"message": "Worker is not registered", "code": "WORKER_UNAVAILABLE"})
    if worker.status == "offline":
        raise HTTPException(status_code=409, detail={"message": "Worker is offline", "code": "WORKER_OFFLINE"})
    reachable = set(reachable_agent_backends(loads_json(worker.reachable_backends_json, [])))
    normalized_backend = backend.strip().lower()
    if normalized_backend in NON_BACKEND_CAPABILITY_KEYS or normalized_backend not in reachable:
        raise HTTPException(
            status_code=409,
            detail={"message": f"Worker {worker_id} cannot run {backend}", "code": "WORKER_BACKEND_UNAVAILABLE"},
        )
    return worker


def _create_provider_job(action: str, worker_id: str, backend: str, db: DbSession, actor: Actor) -> dict[str, object]:
    require_worker_access(db, actor, worker_id, "worker.manage")
    backend_name = backend.strip().lower()
    _require_provider_worker_backend(db, actor.space_id, worker_id, backend_name)
    job = Job(
        space_id=actor.space_id,
        kind=f"provider_{action}",
        worker_id=worker_id,
        backend=backend_name,
        namespace="default",
        created_by=actor.actor_id,
    )
    set_job_bodies(db, job, payload_json=dumps_json({"backend": backend_name, "action": action}))
    db.add(job)
    db.flush()
    capture_job_authorization(db, job, actor)
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.actor_id,
        source_type="job",
        source_id=job.job_id,
        event_type=f"provider.{action}",
        payload={"worker_id": worker_id, "backend": backend_name},
    )
    db.commit()
    return {"job": job_out(job)}


@router.post("/api/providers/{worker_id}/{backend}/login")
def login_provider(
    worker_id: str,
    backend: str,
    db: DbSession,
    actor: Actor = Depends(require_min_role("admin")),
):
    return _create_provider_job("login", worker_id, backend, db, actor)


@router.post("/api/providers/{worker_id}/{backend}/logout")
def logout_provider(
    worker_id: str,
    backend: str,
    db: DbSession,
    actor: Actor = Depends(require_min_role("admin")),
):
    return _create_provider_job("logout", worker_id, backend, db, actor)


@router.post("/api/internal/providers/snapshot")
def publish_provider_snapshots(
    payload: ProviderSnapshotsIn,
    request: Request,
    db: DbSession,
    actor: Actor = Depends(require_worker),
):
    worker = _assert_worker_binding(actor, payload.worker_id)
    now = utcnow()
    saved: list[ProviderSnapshot] = []
    for item in payload.providers:
        snapshot = (
            db.query(ProviderSnapshot)
            .filter(
                ProviderSnapshot.space_id == worker.space_id,
                ProviderSnapshot.worker_id == worker.worker_id,
                ProviderSnapshot.backend == item.backend,
            )
            .one_or_none()
        )
        if snapshot is None:
            snapshot = ProviderSnapshot(space_id=worker.space_id, worker_id=worker.worker_id, backend=item.backend)
            db.add(snapshot)
        snapshot.status = item.status
        snapshot.models_json = dumps_json(item.models)
        snapshot.modes_json = dumps_json(item.modes)
        snapshot.features_json = dumps_json(item.features)
        diagnostics = dict(item.diagnostics)
        diagnostics_auth_status = diagnostics.get("auth_status")
        diagnostics["auth_status"] = (
            diagnostics_auth_status
            if item.auth_status == "unknown" and diagnostics_auth_status in AUTH_STATUSES
            else item.auth_status
        )
        snapshot.diagnostics_json = dumps_json(diagnostics)
        snapshot.fetched_at = item.fetched_at or now
        snapshot.updated_at = now
        saved.append(snapshot)
    run_shadow_operation(
        db,
        enabled=request.app.state.settings.runtime_fabric_shadow_enabled,
        space_id=worker.space_id,
        worker_id=worker.worker_id,
        operation="provider_snapshot",
        callback=lambda: RuntimeCompatibilityService(
            db,
            limits=_runtime_limits(request),
        ).observe_provider_snapshots(worker, payload.providers),
    )
    db.commit()
    return {"items": [provider_snapshot_out(item) for item in saved]}
