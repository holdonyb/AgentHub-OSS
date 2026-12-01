from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError

from app.core.deps import Actor, DbSession, require_min_role
from app.core.privacy_controls import model_context_allowed
from app.voice_agent import VoiceAgentError, voice_agent
from app.voice_action_service import authorization, commit_preview, lock_context, public_target, resolve_target, save_preview

router = APIRouter(prefix="/api/voice-actions/v1", tags=["voice-actions"])


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class PreviewIn(StrictInput):
    context_id: str = Field(min_length=1, max_length=128)
    target_revision: int = Field(ge=1, le=2147483647)
    session_id: str = Field(min_length=1, max_length=180)
    project_id: str | None = Field(default=None, min_length=1, max_length=64)
    utterance: str = Field(min_length=1, max_length=10000)
    source: Literal["web", "android", "capswriter"] = "web"


class InvalidateIn(StrictInput):
    target_revision: int = Field(ge=1, le=2147483647)


class CommitIn(StrictInput):
    mutation_id: str = Field(min_length=1, max_length=128)
    context_id: str = Field(min_length=1, max_length=128)
    target_revision: int = Field(ge=1, le=2147483647)
    confirmation_token: str = Field(min_length=20, max_length=128)


@router.post("/previews")
async def preview(payload: PreviewIn, response: Response, db: DbSession,
                  actor: Actor = Depends(require_min_role("operator"))):
    response.headers["Cache-Control"] = "no-store"
    session, target = resolve_target(db, actor, payload.session_id, payload.project_id)
    epoch = authorization(db, actor, session, "session.read")
    context = {"selected_session": {"session_id": session.session_id, "worker_id": session.worker_id,
        "backend": session.backend, "project_name": target["project_name"],
        "title": target["session_title"], "status": session.status},
        "target": public_target(target), "pending_permissions": [], "latest_timeline": [],
        "confirmation_policy": "Preview only. Only the selected target is allowed. Approval responses must be handled manually."}
    if not model_context_allowed(db, actor, session):
        context["selected_session"].pop("project_name", None)
        context["selected_session"].pop("title", None)
        context["target"] = {key: value for key, value in context["target"].items() if key.endswith("_id")}
    db.rollback()  # Never hold a database transaction while awaiting the provider.
    try:
        decision = await voice_agent.decide(utterance=payload.utterance, context=context, source=payload.source)
    except (VoiceAgentError, httpx.RequestError, httpx.HTTPStatusError):
        raise HTTPException(status_code=502, detail={"code": "VOICE_PLAN_UNAVAILABLE",
            "message": "The voice plan could not be prepared. Try again."}) from None
    try:
        return save_preview(db, actor, context_id=payload.context_id, target_revision=payload.target_revision,
            session_id=payload.session_id, project_id=payload.project_id, decision=decision,
            initial_authorization=epoch, initial_target=target)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail={"code": "VOICE_TARGET_CHANGED",
            "message": "The voice target changed. Create a new preview."}) from None


@router.post("/contexts/{context_id}/invalidate")
def invalidate(context_id: str, payload: InvalidateIn, response: Response, db: DbSession,
               actor: Actor = Depends(require_min_role("viewer"))):
    response.headers["Cache-Control"] = "no-store"
    if not context_id or len(context_id) > 128:
        raise HTTPException(status_code=422, detail={"code": "VOICE_CONTEXT_INVALID"})
    try:
        lock_context(db, actor, context_id, payload.target_revision, None, invalidate=True)
        db.commit()
    except IntegrityError:
        db.rollback()
        lock_context(db, actor, context_id, payload.target_revision, None, invalidate=True)
        db.commit()
    return {"schema": "voice-actions.context.v1", "context_id": context_id,
        "target_revision": payload.target_revision}


@router.post("/previews/{preview_id}/commit")
def commit(preview_id: str, payload: CommitIn, response: Response, db: DbSession,
           actor: Actor = Depends(require_min_role("operator"))):
    response.headers["Cache-Control"] = "no-store"
    return commit_preview(db, actor, preview_id, payload.model_dump())
