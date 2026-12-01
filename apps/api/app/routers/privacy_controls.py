from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update

from app.core.audit import write_event
from app.core.deps import Actor, DbSession, require_space_user
from app.core.privacy_controls import MODEL_CONTEXT_KEY, policy, policy_scope
from app.core.resource_access import filter_sessions_query, require_project_access, require_session_access, visible_project_ids
from app.core.settings_store import set_setting
from app.models import AgentSession, Space, WorkProject

router = APIRouter(prefix="/api/privacy/v1/model-context", tags=["privacy"])


class PolicyIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(ge=0)
    allow_model_send: bool


@router.get("")
def get_policies(response: Response, db: DbSession, actor: Actor = Depends(require_space_user)):
    response.headers["Cache-Control"] = "no-store"
    projects = []
    for project in db.scalars(select(WorkProject).where(WorkProject.space_id == actor.space_id,
            WorkProject.project_id.in_(visible_project_ids(db, actor)))):
        manageable = True
        try:
            require_project_access(db, actor, project.project_id, "project.manage")
        except HTTPException:
            manageable = False
        projects.append({"project_id": project.project_id, "name": project.name,
                         "can_manage": manageable, **policy(db, actor, "project", project.project_id)})
    sessions = filter_sessions_query(db, actor, db.query(AgentSession).filter(AgentSession.space_id == actor.space_id)).all()
    return {"user": policy(db, actor, "user", actor.actor_id), "projects": projects,
            "sessions": [{"session_id": s.session_id, "title": s.custom_title or s.title or s.session_id,
                          **policy(db, actor, "session", s.session_id)} for s in sessions]}


def _write(db: DbSession, actor: Actor, kind: str, resource_id: str, payload: PolicyIn, response: Response):
    # Serialize first-use settings as well as updates on both SQLite and Postgres.
    db.execute(update(Space).where(Space.space_id == actor.space_id).values(name=Space.name))
    if kind == "project":
        require_project_access(db, actor, resource_id, "project.manage")
    elif kind == "session":
        require_session_access(db, actor, resource_id)
    current = policy(db, actor, kind, resource_id)
    if current["version"] != payload.expected_version:
        raise HTTPException(409, detail={"code": "PRIVACY_POLICY_CHANGED", "message": "Reload the current privacy settings."})
    value = {"allow_model_send": payload.allow_model_send, "version": current["version"] + 1}
    scope = policy_scope(actor, kind, resource_id)
    set_setting(db, scope_type=f"model_context_{kind}", scope_id=scope, key=MODEL_CONTEXT_KEY, value=value)
    write_event(db, space_id=actor.space_id, actor_type="user", actor_id=actor.actor_id,
                source_type="privacy", source_id=f"{kind}:{resource_id}", event_type="privacy.model_context_update",
                payload={"resource_type": kind, "allowed": payload.allow_model_send, "version": value["version"]})
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return value


@router.put("/user")
def update_user(payload: PolicyIn, response: Response, db: DbSession, actor: Actor = Depends(require_space_user)):
    return _write(db, actor, "user", actor.actor_id, payload, response)


@router.put("/projects/{project_id}")
def update_project(project_id: str, payload: PolicyIn, response: Response, db: DbSession, actor: Actor = Depends(require_space_user)):
    return _write(db, actor, "project", project_id, payload, response)


@router.put("/sessions/{session_id}")
def update_session(session_id: str, payload: PolicyIn, response: Response, db: DbSession, actor: Actor = Depends(require_space_user)):
    return _write(db, actor, "session", session_id, payload, response)
