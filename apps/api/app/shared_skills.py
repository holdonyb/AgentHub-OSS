"""Shared instructions are versioned content, never a source of execution authority."""
from hashlib import sha256
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update

from app import assistant_service as service
from app.core.audit import write_event
from app.core.deps import Actor, DbSession
from app.core.deps import require_min_role
from app.core.json import dumps_json, loads_json
from app.core.privacy_controls import policy
from app.core.resource_access import _epoch, load_delegated_actor, require_project_access
from app.models import Space, WorkMutationReceipt, WorkTaskHead, utcnow
from app.organization import WorkObservation, entity
from app.organization_models import OrganizationWorkLink
from app.shared_skill_models import SharedSkill, SharedSkillRevision

router = APIRouter(prefix="/api/team/skills", tags=["shared-skills"])


class SkillContentIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(ge=0)
    name: str = Field(min_length=1, max_length=120)
    content: str = Field(min_length=1, max_length=12000)


class SkillCreateIn(SkillContentIn):
    project_id: str | None = Field(default=None, max_length=64)
    request_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    accepted_work: WorkObservation | None = None


class ActivateIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(ge=1)
    revision: int = Field(ge=1)


class ArchiveIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(ge=1)
    archived: bool


def readable(db, actor, skill_id, *, allow_archived=False):
    load_delegated_actor(db, str(actor.space_id), actor.actor_id)
    row = db.scalar(select(SharedSkill).where(SharedSkill.space_id == actor.space_id, SharedSkill.skill_id == skill_id))
    if row is None or (row.archived and not allow_archived):
        service.fail("SHARED_SKILL_UNAVAILABLE", "这个技能已不可用。", 404)
    if row.project_id:
        require_project_access(db, actor, row.project_id, "project.read")
    return row


def authorization(db, actor, skill_id):
    row = readable(db, actor, skill_id)
    current_actor = load_delegated_actor(db, str(actor.space_id), actor.actor_id)
    user_policy = policy(db, actor, "user", actor.actor_id)
    project_policy = policy(db, actor, "project", row.project_id) if row.project_id else None
    if not user_policy["allow_model_send"] or (project_policy and not project_policy["allow_model_send"]):
        service.fail("ASSISTANT_CONTEXT_NOT_ALLOWED", "请先允许将技能所属项目的内容交给模型。", 403)
    return {"access_version": row.access_version, "membership": current_actor.space_membership.id,
        "privacy": [user_policy, project_policy],
        "project": _epoch(require_project_access(db, actor, row.project_id, "project.read"), "project.read") if row.project_id else None}


def output(row):
    return {"skill_id": row.skill_id, "name": row.name, "project_id": row.project_id,
        "active_revision": row.active_revision, "latest_revision": row.latest_revision, "version": row.version,
        "archived": row.archived, "updated_at": row.updated_at}


def catalog(db, actor, *, include_archived=False):
    load_delegated_actor(db, str(actor.space_id), actor.actor_id)
    result = []
    for row in db.scalars(select(SharedSkill).where(SharedSkill.space_id == actor.space_id).order_by(SharedSkill.updated_at.desc()).limit(500)):
        try:
            readable(db, actor, row.skill_id, allow_archived=include_archived)
            result.append(output(row))
        except HTTPException:
            continue
    return result


def audit(db, actor, row, event):
    write_event(db, space_id=actor.space_id, actor_type="user", actor_id=actor.actor_id,
        source_type="shared_skill", source_id=row.skill_id, event_type=event,
        payload={"version": row.version, "revision": row.active_revision, "project_id": row.project_id, "archived": row.archived})


@router.get("")
def list_skills(response: Response, db: DbSession, actor: Actor = Depends(require_min_role("viewer"))):
    response.headers["Cache-Control"] = "no-store"
    return {"items": catalog(db, actor, include_archived=True)}


@router.get("/{skill_id}")
def detail(skill_id: str, response: Response, db: DbSession, actor: Actor = Depends(require_min_role("viewer"))):
    response.headers["Cache-Control"] = "no-store"
    row = readable(db, actor, skill_id, allow_archived=True)
    revisions = list(db.scalars(select(SharedSkillRevision).where(SharedSkillRevision.skill_id == skill_id)
        .order_by(SharedSkillRevision.revision.desc()).limit(200)))
    active = next(item for item in revisions if item.revision == row.active_revision)
    return {**output(row), "content": active.content, "sha256": active.sha256,
        "revisions": [{"revision": item.revision, "sha256": item.sha256, "created_at": item.created_at} for item in revisions]}


@router.post("")
def create(payload: SkillCreateIn, response: Response, db: DbSession, actor: Actor = Depends(require_min_role("admin"))):
    response.headers["Cache-Control"] = "no-store"
    if payload.expected_version or not payload.name.strip() or not payload.content.strip():
        service.fail("SHARED_SKILL_INVALID", "请填写技能名称与内容，并刷新后重试。", 422)
    if payload.project_id:
        require_project_access(db, actor, payload.project_id, "work.create")
    db.execute(update(Space).where(Space.space_id == actor.space_id).values(name=Space.name))
    key = "skill-create:" + sha256((actor.actor_id + ":" + payload.request_key).encode()).hexdigest()
    data = payload.model_dump()
    if payload.accepted_work is None:
        data.pop("accepted_work")
    digest = sha256(dumps_json(data).encode()).hexdigest()
    previous = db.scalar(select(WorkMutationReceipt).where(WorkMutationReceipt.space_id == actor.space_id, WorkMutationReceipt.mutation_id == key))
    if previous:
        if previous.actor_id != actor.actor_id or previous.operation != "skill.create" or previous.request_sha256 != digest:
            service.fail("SHARED_SKILL_CONFLICT", "请求编号已用于其他技能。")
        return output(readable(db, actor, loads_json(previous.response_json, {})["skill_id"], allow_archived=True))
    if db.scalar(select(func.count()).select_from(SharedSkill).where(SharedSkill.space_id == actor.space_id)) >= 500:
        service.fail("SHARED_SKILL_LIMIT", "当前空间已达到技能数量上限。")
    content = payload.content
    if payload.accepted_work:
        source = payload.accepted_work
        head = db.get(WorkTaskHead, source.task_head_id, populate_existing=True)
        link = db.scalar(select(OrganizationWorkLink).where(OrganizationWorkLink.space_id == actor.space_id,
            OrganizationWorkLink.task_head_id == source.task_head_id, OrganizationWorkLink.superseded_by.is_(None)))
        if (not head or not link or head.space_id != actor.space_id or head.project_id != payload.project_id
                or head.review_state != "accepted" or (head.version, head.projection_revision, head.current_run_id) != (
                    source.version, source.projection_revision, source.run_id)):
            service.fail("SHARED_SKILL_SOURCE_CHANGED", "请刷新并选择当前已验收的工作。")
        objective = entity(db, actor, "objective", link.objective_id)
        if objective.content_version != link.objective_version:
            service.fail("SHARED_SKILL_SOURCE_CHANGED", "目标已更新，请先复验成果。")
        content += f"\n\n---\n验收来源 {head.task_head_id} · 运行 {head.current_run_id or '—'} · 版本 {head.version}"
    row = SharedSkill(space_id=actor.space_id, project_id=payload.project_id, name=payload.name.strip(), created_by=actor.actor_id)
    db.add(row); db.flush()
    db.add(SharedSkillRevision(skill_id=row.skill_id, revision=1, content=content,
        sha256=sha256(content.encode()).hexdigest(), created_by=actor.actor_id))
    body = dumps_json({"skill_id": row.skill_id})
    db.add(WorkMutationReceipt(space_id=actor.space_id, mutation_id=key, actor_class="user", actor_id=actor.actor_id,
        operation="skill.create", request_sha256=digest, response_json=body, response_bytes=len(body.encode()), http_status=200,
        target_type="shared_skill", target_id=row.skill_id, target_version=1))
    audit(db, actor, row, "skill.created"); db.commit()
    return output(row)


def lock(db, actor, skill_id, version):
    row = readable(db, actor, skill_id, allow_archived=True)
    if row.project_id:
        require_project_access(db, actor, row.project_id, "work.create")
    changed = db.execute(update(SharedSkill).where(SharedSkill.skill_id == skill_id, SharedSkill.version == version)
        .values(version=version + 1, updated_at=utcnow()))
    if changed.rowcount != 1:
        service.fail("SHARED_SKILL_VERSION_CONFLICT", "技能已在其他地方修改，请刷新后重试。")
    db.refresh(row)
    return row


@router.put("/{skill_id}")
def revise(skill_id: str, payload: SkillContentIn, response: Response, db: DbSession, actor: Actor = Depends(require_min_role("admin"))):
    response.headers["Cache-Control"] = "no-store"
    if not payload.name.strip() or not payload.content.strip():
        service.fail("SHARED_SKILL_INVALID", "请填写技能名称与内容。", 422)
    row = lock(db, actor, skill_id, payload.expected_version)
    if row.latest_revision >= 200:
        service.fail("SHARED_SKILL_LIMIT", "当前技能已达到版本数量上限，请创建后续技能。")
    row.name, row.latest_revision = payload.name.strip(), row.latest_revision + 1
    row.active_revision = row.latest_revision
    db.add(SharedSkillRevision(skill_id=skill_id, revision=row.active_revision, content=payload.content,
        sha256=sha256(payload.content.encode()).hexdigest(), created_by=actor.actor_id))
    audit(db, actor, row, "skill.revised"); db.commit()
    return output(row)


@router.post("/{skill_id}/activate")
def activate(skill_id: str, payload: ActivateIn, response: Response, db: DbSession, actor: Actor = Depends(require_min_role("admin"))):
    response.headers["Cache-Control"] = "no-store"
    row = lock(db, actor, skill_id, payload.expected_version)
    if db.get(SharedSkillRevision, (skill_id, payload.revision)) is None:
        service.fail("SHARED_SKILL_REVISION_UNAVAILABLE", "这个技能版本不存在。", 404)
    row.active_revision = payload.revision
    audit(db, actor, row, "skill.activated"); db.commit()
    return output(row)


@router.post("/{skill_id}/archive")
def archive(skill_id: str, payload: ArchiveIn, response: Response, db: DbSession, actor: Actor = Depends(require_min_role("admin"))):
    response.headers["Cache-Control"] = "no-store"
    row = lock(db, actor, skill_id, payload.expected_version)
    if row.archived != payload.archived:
        row.archived = payload.archived
        row.access_version += 1
    audit(db, actor, row, "skill.archived" if row.archived else "skill.restored"); db.commit()
    return output(row)
