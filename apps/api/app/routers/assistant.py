from typing import Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.assistant_models import AssistantThread
from app.assistant_provider import provider_ready
from app import assistant_service as service
from app.core.deps import Actor, DbSession, require_min_role
from app.core.resource_access import load_delegated_actor

router = APIRouter(prefix="/api/assistant", tags=["assistant"])


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ThreadIn(StrictInput):
    title: str = Field(default="管家对话", min_length=1, max_length=160)


class ReadingIn(StrictInput):
    source_type: Literal["pasted", "session_message", "workspace_file"]
    source_id: str | None = Field(default=None, max_length=180)
    session_id: str | None = Field(default=None, max_length=180)
    title: str = Field(default="阅读内容", max_length=240)
    content: str = Field(default="", max_length=32000)
    selection: str | None = Field(default=None, max_length=12000)
    anchor: str | None = Field(default=None, max_length=240)
    version: str | None = Field(default=None, max_length=128)


class TurnIn(StrictInput):
    request_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    text: str = Field(min_length=1, max_length=8000)
    reading: ReadingIn | None = None
    target_session_id: str | None = Field(default=None, max_length=180)
    allow_dispatch: bool = False


@router.get("/threads")
def list_threads(request: Request, response: Response, db: DbSession,
                 actor: Actor = Depends(require_min_role("viewer"))):
    response.headers["Cache-Control"] = "no-store"
    load_delegated_actor(db, str(actor.space_id), actor.actor_id)
    rows = db.scalars(select(AssistantThread).where(AssistantThread.space_id == actor.space_id,
        AssistantThread.actor_id == actor.actor_id).order_by(AssistantThread.updated_at.desc()).limit(50))
    return {"threads": [service.thread_summary(row) for row in rows], "provider_ready": provider_ready(request.app.state.settings)}


@router.post("/threads")
def create_thread(payload: ThreadIn, response: Response, db: DbSession,
                  actor: Actor = Depends(require_min_role("viewer"))):
    response.headers["Cache-Control"] = "no-store"
    load_delegated_actor(db, str(actor.space_id), actor.actor_id)
    thread = AssistantThread(space_id=actor.space_id, actor_id=actor.actor_id, title=payload.title.strip() or "管家对话")
    db.add(thread)
    db.commit()
    return service.thread_summary(thread)


@router.get("/threads/{thread_id}")
def get_thread(thread_id: str, request: Request, response: Response, db: DbSession,
               actor: Actor = Depends(require_min_role("viewer"))):
    response.headers["Cache-Control"] = "no-store"
    return service.detail(db, actor, thread_id, request.app.state.settings)


@router.post("/threads/{thread_id}/turns")
async def turn(thread_id: str, payload: TurnIn, request: Request, response: Response, db: DbSession,
               actor: Actor = Depends(require_min_role("viewer"))):
    response.headers["Cache-Control"] = "no-store"
    service.thread_for(db, actor, thread_id)
    if not payload.text.strip():
        service.fail("ASSISTANT_TEXT_REQUIRED", "请输入问题或指令。", 422)
    settings = request.app.state.settings
    if not provider_ready(settings):
        service.fail("ASSISTANT_PROVIDER_UNAVAILABLE", "管家模型尚未配置，请在服务器配置模型地址、名称及密钥。", 503)
    claimed = service.begin_turn(db, actor, thread_id, payload.model_dump())
    if claimed:
        await service.process_turn(db, actor, thread_id, *claimed, settings)
    return service.detail(db, actor, thread_id, settings)
