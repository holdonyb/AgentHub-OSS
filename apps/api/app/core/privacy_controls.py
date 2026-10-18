"""Explicit permission to include stored content in the voice model request."""
from hashlib import sha256

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import Actor
from app.core.resource_access import _bound_projects
from app.core.settings_store import get_setting
from app.models import AgentSession, VoiceActionPreview, utcnow

MODEL_CONTEXT_KEY = "privacy.voice_model_context.v1"


def policy_scope(actor: Actor, kind: str, resource_id: str) -> str:
    parts = [str(actor.space_id), kind, resource_id]
    if kind == "session":
        parts.append(actor.actor_id)
    return sha256("\0".join(parts).encode()).hexdigest()


def policy(db: Session, actor: Actor, kind: str, resource_id: str) -> dict:
    value = get_setting(db, scope_type=f"model_context_{kind}", scope_id=policy_scope(actor, kind, resource_id),
                        key=MODEL_CONTEXT_KEY, default={})
    value = value if isinstance(value, dict) else {}
    return {"allow_model_send": value.get("allow_model_send", kind == "session") is True,
            "version": int(value.get("version", 0))}


def model_context_allowed(db: Session, actor: Actor, session: AgentSession) -> bool:
    if not policy(db, actor, "user", actor.actor_id)["allow_model_send"]:
        return False
    if not policy(db, actor, "session", session.session_id)["allow_model_send"]:
        return False
    projects = _bound_projects(db, str(actor.space_id), session.worker_id, session.workspace_root)
    return bool(projects) and all(policy(db, actor, "project", pid)["allow_model_send"] for pid in projects)


def cleanup_expired_voice_content(db: Session) -> int:
    # Retain only the metadata required to reject or replay an old confirmation.
    rows = db.scalars(select(VoiceActionPreview).where(
        VoiceActionPreview.expires_at <= utcnow(), VoiceActionPreview.actions_json != "[]"))
    count = 0
    for row in rows:
        row.actions_json = "[]"
        count += 1
    return count
