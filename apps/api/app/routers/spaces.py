from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator

from app.core.audit import write_event
from app.core.deps import Actor, DbSession, require_user
from app.core.spaces import ensure_space_membership, slugify_space_name
from app.models import Space, SpaceMembership, new_id

router = APIRouter()


class SpaceCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    mode: Literal["private", "team"] = "private"

    @field_validator("name")
    @classmethod
    def nonblank_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Space name cannot be blank")
        return value


def _out(space: Space, role: str) -> dict[str, str]:
    return {"space_id": space.space_id, "name": space.name, "slug": space.slug, "mode": space.mode, "role": role}


@router.get("/api/spaces")
def list_spaces(db: DbSession, actor: Actor = Depends(require_user)):
    query = db.query(SpaceMembership).join(Space).filter(
        SpaceMembership.user_id == actor.actor_id, Space.archived_at.is_(None),
    )
    if actor.access_token is not None:
        # A space-bound token cannot enumerate its owner's other teams.
        query = query.filter(SpaceMembership.space_id == actor.space_id)
    memberships = query.order_by(SpaceMembership.created_at.asc(), SpaceMembership.id.asc()).all()
    return {"items": [{**_out(row.space, row.role), "active": row.space_id == actor.space_id} for row in memberships]}


@router.post("/api/spaces")
def create_space(payload: SpaceCreateIn, db: DbSession, actor: Actor = Depends(require_user)):
    if actor.auth_mode != "cookie":
        raise HTTPException(status_code=403, detail={"message": "Sign in to create a space", "code": "USER_SESSION_REQUIRED"})
    assert actor.user is not None
    space_id = new_id("spc")
    space = Space(
        space_id=space_id, name=payload.name,
        slug=f"{slugify_space_name(payload.name)[:120]}-{space_id[4:]}",
        mode=payload.mode, created_by=actor.user.id,
    )
    db.add(space)
    db.flush()
    ensure_space_membership(db, space_id, actor.user, role="owner")
    from app.core.resource_access import initialize_space_access
    initialize_space_access(db, space_id)
    write_event(db, space_id=space_id, actor_type="user", actor_id=actor.user.id,
                source_type="space", source_id=space_id, event_type="space.create")
    db.commit()
    return {"space": _out(space, "owner")}
