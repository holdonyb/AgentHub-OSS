from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.core.audit import write_event
from app.core.deps import Actor, DbSession, require_min_role
from app.core.json import dumps_json, loads_json
from app.core.resource_access import (
    INFERENCE_ONLY_CAPABILITIES, PROJECT_CAPABILITIES, WORKER_CAPABILITIES, _member, inference_only_worker, load_delegated_actor,
    require_project_access, require_worker_access,
)
from app.models import ProjectGrant, WorkMutationReceipt, Space, SpaceMembership, User, Worker, WorkerGrant, WorkProject, utcnow

router = APIRouter(prefix="/api/resource-access/v1", tags=["resource-access"])


@router.get("/catalog")
def access_catalog(db: DbSession, actor: Actor = Depends(require_min_role("admin"))):
    _member(db, actor, "worker.manage")
    return {
        "workers": [{"worker_id": row.worker_id, "name": row.machine_name, "inference_only": inference_only_worker(row)} for row in
                    db.scalars(select(Worker).where(Worker.space_id == actor.space_id).order_by(Worker.worker_id))],
        "projects": [{"project_id": row.project_id, "name": row.name} for row in
                     db.scalars(select(WorkProject).where(WorkProject.space_id == actor.space_id).order_by(WorkProject.name))],
        "members": [{"user_id": user.id, "email": user.email, "role": membership.role} for membership, user in
                    db.execute(select(SpaceMembership, User).join(User, User.id == SpaceMembership.user_id)
                               .where(SpaceMembership.space_id == actor.space_id, User.is_active.is_(True)))]}


class ResourceGrantMutationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_version: int = Field(ge=0)
    user_id: str = Field(min_length=1, max_length=64)
    state: Literal["active", "revoked"]
    capabilities: list[str] = Field(min_length=1, max_length=32)
    expires_at: datetime | None = None


def _manage(db, actor, kind, resource_id):
    current = _member(db, actor, "project.manage")
    model, key = (Worker, Worker.worker_id) if kind == "worker" else (WorkProject, WorkProject.project_id)
    resource = db.scalar(select(model).where(model.space_id == actor.space_id, key == resource_id))
    if resource is None:
        raise HTTPException(404, detail={"code": "RESOURCE_NOT_FOUND", "message": "Resource not found"})
    # Space administrators can provision access explicitly. This authority does
    # not implicitly grant read/execute access to private resource contents.
    if current.space_role not in {"owner", "admin"}:
        if kind == "worker":
            require_worker_access(db, actor, resource_id, "worker.manage")
        else:
            require_project_access(db, actor, resource_id, "project.manage")
    return resource


def _out(grant, kind):
    return {"schema": "resource-access.grant.v1", "resource_type": kind,
            "resource_id": grant.worker_id if kind == "worker" else grant.project_id,
            "grant_id": grant.worker_grant_id if kind == "worker" else grant.project_grant_id,
            "space_id": grant.space_id, "user_id": grant.user_id, "version": grant.version,
            "state": grant.state, "capabilities": loads_json(grant.capabilities_json, []),
            "expires_at": getattr(grant, "expires_at", None).isoformat() if getattr(grant, "expires_at", None) else None}


def _list(db, actor, kind, resource_id):
    _manage(db, actor, kind, resource_id)
    model, key = (WorkerGrant, WorkerGrant.worker_id) if kind == "worker" else (ProjectGrant, ProjectGrant.project_id)
    return {"items": [_out(g, kind) for g in db.scalars(select(model).where(
        model.space_id == actor.space_id, key == resource_id).order_by(model.user_id))]}


def _mutate(db, actor, kind, resource_id, payload):
    _manage(db, actor, kind, resource_id)
    allowed = WORKER_CAPABILITIES if kind == "worker" else PROJECT_CAPABILITIES
    if (len(payload.mutation_id.encode("utf-8")) > 128 or
        len(payload.capabilities) != len(set(payload.capabilities)) or not set(payload.capabilities) <= allowed or
        (kind == "project" and payload.expires_at is not None)):
        raise HTTPException(422, detail={"code": "RESOURCE_GRANT_INVALID", "message": "Invalid grant confirmation"})
    expires = payload.expires_at
    if expires and expires.tzinfo:
        expires = expires.astimezone(timezone.utc).replace(tzinfo=None)
    canonical = {"resource_type": kind, "resource_id": resource_id, **payload.model_dump(mode="json")}
    digest = hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    # Lock the tenant before replay/CAS so concurrent identical creates result
    # in one grant and one immutable receipt on SQLite as well as PostgreSQL.
    db.execute(update(Space).where(Space.space_id == actor.space_id, Space.archived_at.is_(None)).values(name=Space.name))
    resource = _manage(db, actor, kind, resource_id)
    receipt = db.scalar(select(WorkMutationReceipt).where(
        WorkMutationReceipt.space_id == actor.space_id, WorkMutationReceipt.mutation_id == payload.mutation_id))
    if receipt:
        if receipt.operation == "abandon_mutation":
            raise HTTPException(409, detail={"code": "MUTATION_ABANDONED", "message": "This mutation was abandoned"})
        if (receipt.actor_class != "user" or receipt.actor_id != actor.actor_id or
            receipt.operation != "resource_access.change" or receipt.request_sha256 != digest):
            raise HTTPException(409, detail={"code": "RESOURCE_MUTATION_REUSED", "message": "Mutation ID was already used"})
        return loads_json(receipt.response_json, {})
    if (kind == "worker" and payload.state == "active" and inference_only_worker(resource)
            and not set(payload.capabilities) <= INFERENCE_ONLY_CAPABILITIES):
        raise HTTPException(422, detail={"code": "RESOURCE_GRANT_INVALID", "message": "This worker only runs model inference"})
    load_delegated_actor(db, str(actor.space_id), payload.user_id)
    if expires and expires <= utcnow():
        raise HTTPException(422, detail={"code": "RESOURCE_GRANT_INVALID", "message": "Grant expiry must be in the future"})
    model, key = (WorkerGrant, WorkerGrant.worker_id) if kind == "worker" else (ProjectGrant, ProjectGrant.project_id)
    grant = db.scalar(select(model).where(model.space_id == actor.space_id,
        key == resource_id, model.user_id == payload.user_id).execution_options(populate_existing=True))
    if grant is None:
        if payload.expected_version != 0 or payload.state != "active":
            raise HTTPException(409, detail={"code": "RESOURCE_GRANT_STALE_VERSION", "message": "Refresh access before confirming"})
        grant = model(space_id=actor.space_id, user_id=payload.user_id, created_by=actor.actor_id,
                      capabilities_json=dumps_json(sorted(payload.capabilities)), version=1, state="active",
                      **{f"{kind}_id": resource_id})
        db.add(grant)
    else:
        if grant.version != payload.expected_version:
            raise HTTPException(409, detail={"code": "RESOURCE_GRANT_STALE_VERSION", "message": "Refresh access before confirming"})
        grant.version += 1
        grant.state = payload.state
        grant.capabilities_json = dumps_json(sorted(payload.capabilities))
        grant.revoked_at = utcnow() if payload.state == "revoked" else None
        grant.updated_at = utcnow()
    if kind == "worker":
        grant.expires_at = expires
    db.flush()
    result = _out(grant, kind)
    response_json = dumps_json(result)
    db.add(WorkMutationReceipt(space_id=actor.space_id, mutation_id=payload.mutation_id,
        actor_class="user", actor_id=actor.actor_id, operation="resource_access.change", request_sha256=digest,
        response_json=response_json, response_bytes=len(response_json.encode("utf-8")), http_status=200,
        target_type=f"{kind}_grant", target_id=result["grant_id"], target_version=grant.version))
    write_event(db, space_id=actor.space_id, actor_type="user", actor_id=actor.actor_id,
        source_type=kind, source_id=resource_id, event_type=f"resource_access.{kind}_grant.{payload.state}",
        payload={"user_id": payload.user_id, "version": grant.version, "capabilities": sorted(payload.capabilities)})
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        receipt = db.scalar(select(WorkMutationReceipt).where(WorkMutationReceipt.space_id == actor.space_id,
                            WorkMutationReceipt.mutation_id == payload.mutation_id))
        if receipt is not None and receipt.operation == "abandon_mutation":
            raise HTTPException(409, detail={"code": "MUTATION_ABANDONED", "message": "This mutation was abandoned"}) from None
        raise HTTPException(409, detail={"code": "RESOURCE_GRANT_STALE_VERSION", "message": "Refresh access before confirming"}) from None
    return result


@router.get("/workers/{worker_id}/grants")
def list_worker_grants(worker_id: str, db: DbSession, actor: Actor = Depends(require_min_role("operator"))):
    return _list(db, actor, "worker", worker_id)


@router.post("/workers/{worker_id}/grants")
def mutate_worker_grant(worker_id: str, payload: ResourceGrantMutationIn, db: DbSession,
                        actor: Actor = Depends(require_min_role("operator"))):
    return _mutate(db, actor, "worker", worker_id, payload)


@router.get("/projects/{project_id}/grants")
def list_project_grants(project_id: str, db: DbSession, actor: Actor = Depends(require_min_role("operator"))):
    return _list(db, actor, "project", project_id)


@router.post("/projects/{project_id}/grants")
def mutate_project_grant(project_id: str, payload: ResourceGrantMutationIn, db: DbSession,
                         actor: Actor = Depends(require_min_role("operator"))):
    return _mutate(db, actor, "project", project_id, payload)
