"""User-authored persistent preferences; associations never grant resource access."""
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, func, select, update

from app import assistant_service as service
from app.assistant_models import AssistantThread, AssistantTurn
from app.companion_models import AssistantCompanion, AssistantContextSnapshot, AssistantThreadCompanion
from app.core.deps import Actor, DbSession, require_min_role
from app.core.json import dumps_json, loads_json
from app.core.privacy_controls import policy
from app.core.resource_access import load_delegated_actor, require_project_access, visible_project_ids
from app.models import WorkProject, utcnow
from app.routers.assistant import RuntimeIn
from app.shared_skill_models import CompanionSkill, SharedSkillRevision
from app import shared_skills

router = APIRouter(prefix="/api/assistant", tags=["companions"])


class CompanionIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(ge=0)
    name: str = Field(min_length=1, max_length=80)
    instructions: str = Field(default="", max_length=8000)
    memory: str = Field(default="", max_length=8000)
    project_ids: list[str] = Field(default_factory=list, max_length=20)
    runtime: RuntimeIn | None = None
    skill_ids: list[str] = Field(default_factory=list, max_length=8)


class AttachIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    companion_id: str | None = Field(default=None, max_length=64)


def owned(db, actor, companion_id):
    load_delegated_actor(db, str(actor.space_id), actor.actor_id)
    row = db.scalar(select(AssistantCompanion).where(AssistantCompanion.space_id == actor.space_id,
        AssistantCompanion.actor_id == actor.actor_id, AssistantCompanion.companion_id == companion_id))
    if row is None:
        service.fail("COMPANION_NOT_FOUND", "这个管家不存在。", 404)
    return row


def output(db, actor, row):
    visible = set(visible_project_ids(db, actor))
    projects = loads_json(row.projects_json, [])
    skill_ids, unavailable_skills = [], 0
    for binding in db.scalars(select(CompanionSkill).where(CompanionSkill.companion_id == row.companion_id)):
        try:
            shared_skills.readable(db, actor, binding.skill_id)
            skill_ids.append(binding.skill_id)
        except HTTPException:
            unavailable_skills += 1
    return {"companion_id": row.companion_id, "name": row.name, "instructions": row.instructions,
        "skill_ids": skill_ids, "unavailable_skill_count": unavailable_skills,
        "memory": row.memory, "project_ids": [pid for pid in projects if pid in visible],
        "unavailable_project_count": sum(pid not in visible for pid in projects),
        "runtime": loads_json(row.runtime_json, None), "version": row.version}


def attached(db, actor, thread_id):
    binding = db.get(AssistantThreadCompanion, thread_id)
    return output(db, actor, owned(db, actor, binding.companion_id)) if binding else None


@router.get("/companions")
def list_companions(response: Response, db: DbSession, actor: Actor = Depends(require_min_role("viewer"))):
    response.headers["Cache-Control"] = "no-store"
    load_delegated_actor(db, str(actor.space_id), actor.actor_id)
    rows = db.scalars(select(AssistantCompanion).where(AssistantCompanion.space_id == actor.space_id,
        AssistantCompanion.actor_id == actor.actor_id).order_by(AssistantCompanion.updated_at.desc()).limit(50))
    projects = db.scalars(select(WorkProject).where(WorkProject.space_id == actor.space_id,
        WorkProject.project_id.in_(visible_project_ids(db, actor)), WorkProject.archived_at.is_(None)))
    return {"items": [output(db, actor, row) for row in rows], "skills": shared_skills.catalog(db, actor),
        "projects": [{"project_id": row.project_id, "name": row.name} for row in projects]}


def values(db, actor, payload):
    if not payload.name.strip():
        service.fail("COMPANION_NAME_REQUIRED", "请填写管家的名字。", 422)
    for project_id in payload.project_ids:
        require_project_access(db, actor, project_id, "project.read")
    for skill_id in payload.skill_ids:
        shared_skills.readable(db, actor, skill_id)
    if payload.runtime:
        from app.assistant_execution import validate_route
        validate_route(db, actor, payload.runtime.model_dump())
    return {"name": payload.name.strip(), "instructions": payload.instructions.strip(), "memory": payload.memory.strip(),
        "projects_json": dumps_json(sorted(set(payload.project_ids))), "runtime_json": dumps_json(payload.runtime.model_dump() if payload.runtime else None)}


@router.post("/companions")
def create_companion(payload: CompanionIn, response: Response, db: DbSession, actor: Actor = Depends(require_min_role("operator"))):
    response.headers["Cache-Control"] = "no-store"
    load_delegated_actor(db, str(actor.space_id), actor.actor_id)
    if payload.expected_version != 0:
        service.fail("COMPANION_VERSION_CONFLICT", "请刷新管家设置后重试。")
    # Bound private profiles without making a Space-wide shared persona.
    if db.scalar(select(func.count()).select_from(AssistantCompanion).where(AssistantCompanion.space_id == actor.space_id,
            AssistantCompanion.actor_id == actor.actor_id)) >= 50:
        service.fail("COMPANION_LIMIT", "已达到 50 个管家的上限，请编辑已有管家。")
    row = AssistantCompanion(space_id=actor.space_id, actor_id=actor.actor_id, **values(db, actor, payload))
    db.add(row); db.flush()
    for skill_id in sorted(set(payload.skill_ids)):
        db.add(CompanionSkill(companion_id=row.companion_id, skill_id=skill_id))
    db.commit()
    return output(db, actor, row)


@router.put("/companions/{companion_id}")
def update_companion(companion_id: str, payload: CompanionIn, response: Response, db: DbSession, actor: Actor = Depends(require_min_role("operator"))):
    response.headers["Cache-Control"] = "no-store"
    row = owned(db, actor, companion_id)
    changed = db.execute(update(AssistantCompanion).where(AssistantCompanion.companion_id == row.companion_id,
        AssistantCompanion.version == payload.expected_version).values(**values(db, actor, payload),
        version=payload.expected_version + 1, updated_at=utcnow()))
    if changed.rowcount != 1:
        service.fail("COMPANION_VERSION_CONFLICT", "管家设置已在其他地方修改，请刷新后再保存。")
    db.execute(delete(CompanionSkill).where(CompanionSkill.companion_id == row.companion_id))
    for skill_id in sorted(set(payload.skill_ids)):
        db.add(CompanionSkill(companion_id=row.companion_id, skill_id=skill_id))
    db.commit(); db.refresh(row)
    return output(db, actor, row)


@router.put("/threads/{thread_id}/companion")
def attach_companion(thread_id: str, payload: AttachIn, response: Response, db: DbSession, actor: Actor = Depends(require_min_role("operator"))):
    response.headers["Cache-Control"] = "no-store"
    service.thread_for(db, actor, thread_id)
    db.execute(update(AssistantThread).where(AssistantThread.thread_id == thread_id).values(updated_at=utcnow()))
    if db.scalar(select(AssistantTurn.turn_id).where(AssistantTurn.thread_id == thread_id,
            AssistantTurn.status == "processing", AssistantTurn.lease_until > utcnow()).limit(1)):
        service.fail("ASSISTANT_BUSY", "请等待当前回答完成后再更换管家。")
    row = db.get(AssistantThreadCompanion, thread_id)
    if payload.companion_id:
        owned(db, actor, payload.companion_id)
        if row:
            row.companion_id = payload.companion_id
        else:
            db.add(AssistantThreadCompanion(thread_id=thread_id, companion_id=payload.companion_id))
    elif row:
        db.delete(row)
    db.commit()
    return {"companion": attached(db, actor, thread_id)}


def context_for_turn(db, actor, turn):
    snapshot = db.get(AssistantContextSnapshot, turn.turn_id)
    if snapshot:
        return loads_json(snapshot.context_json, {})
    binding = db.get(AssistantThreadCompanion, turn.thread_id)
    if not binding:
        return None
    companion = owned(db, actor, binding.companion_id)
    context = {"name": companion.name, "instructions": companion.instructions, "memory": companion.memory,
        "companion_id": companion.companion_id, "version": companion.version, "projects": [], "skills": []}
    for binding in db.scalars(select(CompanionSkill).where(CompanionSkill.companion_id == companion.companion_id)):
        try:
            skill = shared_skills.readable(db, actor, binding.skill_id)
            service.add_reference(db, actor, turn.turn_id, "skill", skill.skill_id)
        except HTTPException:
            service.fail("COMPANION_SKILL_UNAVAILABLE", "所选技能的权限或状态已改变，请在管家设置中重新选择。")
        revision = db.get(SharedSkillRevision, (skill.skill_id, skill.active_revision))
        context["skills"].append({"skill_id": skill.skill_id, "name": skill.name, "revision": revision.revision,
            "sha256": revision.sha256, "content": revision.content})
    for project_id in loads_json(companion.projects_json, []):
        # Revocation blocks reuse; do not silently broaden or replace a binding.
        try:
            require_project_access(db, actor, project_id, "project.read")
        except HTTPException:
            service.fail("COMPANION_PROJECT_UNAVAILABLE", "关联项目的访问权限已改变，请在管家设置中更新关联。")
        if policy(db, actor, "user", actor.actor_id)["allow_model_send"] and policy(db, actor, "project", project_id)["allow_model_send"]:
            service.add_reference(db, actor, turn.turn_id, "project", project_id)
            project = db.scalar(select(WorkProject).where(WorkProject.space_id == actor.space_id, WorkProject.project_id == project_id))
            context["projects"].append({"project_id": project_id, "name": project.name})
    db.add(AssistantContextSnapshot(turn_id=turn.turn_id, companion_id=companion.companion_id,
        version=companion.version, context_json=dumps_json(context)))
    db.flush()
    return context
