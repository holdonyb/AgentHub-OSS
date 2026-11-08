"""Explicit full-session publication within a shared objective.

Content stays at its source. A publication never grants worker or file control.
Settings and publication metadata use the existing versioned mutation receipts.
"""
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select

from app import assistant_service as assistant
from app.assistant_models import AssistantReference, AssistantThread, AssistantTurn
from app.assistant_work_models import AssistantWorkScope
from app.core.deps import Actor, DbSession, require_min_role
from app.core.json import loads_json
from app.core.resource_access import _bound_projects, _epoch, require_project_access, require_session_access
from app.core.settings_store import get_setting, set_setting
from app.models import AgentSession, AgentTimeline, WorkExecutionLink, WorkRun, WorkMutationReceipt
from app.organization import Mutation, current, enabled, entity, fail, mutation
from app.organization_models import OrganizationRevision, OrganizationWorkLink
from app.services import timeline_item_out

router = APIRouter(prefix="/api/organization/objectives", tags=["organization-sessions"], dependencies=[Depends(enabled)])


class ModeIn(Mutation):
    enabled: bool


class ShareIn(Mutation):
    shared: bool


def scope_id(actor, objective_id):
    return str(actor.space_id) + ":" + objective_id


def mode(db, actor, objective_id):
    return get_setting(db, scope_type="organization_sessions", scope_id=scope_id(actor, objective_id),
        key="mode", default={"version": 0, "enabled": False})


def share(db, actor, objective_id, kind, identifier):
    return get_setting(db, scope_type="organization_sessions", scope_id=scope_id(actor, objective_id),
        key=kind + ":" + identifier, default={"version": 0, "shared": False})


def candidates(db, actor, objective):
    """Only canonical task execution links and dedicated objective conversations."""
    native = db.scalars(select(AgentSession).join(WorkExecutionLink,
        (WorkExecutionLink.space_id == AgentSession.space_id) & (WorkExecutionLink.session_id == AgentSession.session_id))
        .join(WorkRun, (WorkRun.space_id == WorkExecutionLink.space_id) & (WorkRun.run_id == WorkExecutionLink.run_id))
        .join(OrganizationWorkLink, (OrganizationWorkLink.space_id == WorkRun.space_id) &
            (OrganizationWorkLink.task_head_id == WorkRun.task_head_id))
        .where(AgentSession.space_id == actor.space_id, OrganizationWorkLink.objective_id == objective.id)
        .distinct()).all()
    result = {("native", row.session_id): row for row in native}
    bindings = db.scalars(select(OrganizationRevision).where(OrganizationRevision.space_id == actor.space_id,
        OrganizationRevision.entity_kind == "manager_thread"))
    for binding in bindings:
        if loads_json(binding.content_json, {}).get("objective_id") == objective.id:
            thread = db.get(AssistantThread, binding.entity_id)
            if thread and thread.space_id == actor.space_id:
                result[("assistant", thread.thread_id)] = thread
    return result


def source_authorization(db, actor, objective, kind, source, *, publishing=False):
    actor = current(db, actor)
    projects = set(loads_json(objective.project_ids_json, []))
    base = {"membership": actor.space_membership.id, "role": actor.space_role,
        "projects": [_epoch(require_project_access(db, actor, pid, "project.read"), "project.read") for pid in sorted(projects)]}
    if kind == "native":
        require_session_access(db, actor, source.session_id, "session.input" if publishing else "session.read")
        bound = set(_bound_projects(db, str(actor.space_id), source.worker_id, source.workspace_root))
        if not bound or not bound <= projects:
            fail("SESSION_OUTSIDE_OBJECTIVE", "会话涉及此目标以外的项目，无法在这里共享。", 403)
        base["source"] = assistant.source_authorization(db, actor, "session", source.session_id)
        base["location"] = [source.worker_id, source.workspace_root, source.runtime_session_ref]
        return base
    if kind != "assistant" or source.actor_id != actor.actor_id:
        fail("SESSION_PUBLICATION_FORBIDDEN", "只有对话本人可以共享此会话。", 403)
    contexts = db.scalars(select(AssistantWorkScope.context_json).join(AssistantTurn, AssistantTurn.turn_id == AssistantWorkScope.turn_id)
        .where(AssistantTurn.thread_id == source.thread_id)).all()
    count = db.scalar(select(func.count()).select_from(AssistantTurn).where(AssistantTurn.thread_id == source.thread_id))
    if count != len(contexts):
        fail("SESSION_OUTSIDE_OBJECTIVE", "会话包含此目标以外的内容，请使用目标专属对话。", 403)
    for raw in contexts:
        context = loads_json(raw, {})
        if (context.get("organization") or {}).get("objective_id") != objective.id or not set(context.get("projects", {})) <= projects:
            fail("SESSION_OUTSIDE_OBJECTIVE", "会话包含此目标以外的内容，请使用目标专属对话。", 403)
    # Check references without loading all historical message bodies on every page.
    checked = {}
    for ref in db.scalars(select(AssistantReference).join(AssistantTurn, AssistantTurn.turn_id == AssistantReference.turn_id)
            .where(AssistantTurn.thread_id == source.thread_id)):
        if ref.resource_type not in {"project", "remote_project"} or ref.resource_id not in projects:
            fail("SESSION_SOURCE_RESTRICTED", "此对话含有未共享的外部来源。", 403)
        key = (ref.resource_type, ref.resource_id)
        if key not in checked:
            checked[key] = assistant.source_authorization(db, actor, *key)
        if checked[key] != loads_json(ref.authorization_json, {}):
            fail("SESSION_SOURCE_CHANGED", "会话来源授权已改变，请重新检查共享范围。", 403)
    return base


def shared_source(db, actor, objective, kind, identifier, source=None):
    if not mode(db, actor, objective.id)["enabled"]:
        fail("TRANSPARENCY_DISABLED", "此目标尚未开启全透明模式。", 404)
    publication = share(db, actor, objective.id, kind, identifier)
    source = source if source is not None else candidates(db, actor, objective).get((kind, identifier))
    if not publication["shared"] or source is None:
        fail("SHARED_SESSION_UNAVAILABLE", "会话尚未共享或已不可访问。", 404)
    publisher = assistant.load_delegated_actor(db, str(actor.space_id), publication["publisher"])
    if source_authorization(db, publisher, objective, kind, source) != publication["authorization"]:
        fail("SHARED_SESSION_REVOKED", "共享来源的授权已改变，需要重新共享。", 403)
    return source


def tool_records(db, actor, source, turn):
    records = loads_json(turn.tool_log_json, [])
    for record in records:
        if not record.get("operation_id"):
            continue
        receipt = db.scalar(select(WorkMutationReceipt).where(WorkMutationReceipt.space_id == actor.space_id,
            WorkMutationReceipt.actor_id == source.actor_id, WorkMutationReceipt.mutation_id == record["operation_id"]))
        if receipt and receipt.operation in {"remote.read_remote_file", "remote.apply_remote_patch"}:
            saved = loads_json(receipt.response_json, {})
            record["receipt"] = {key: value for key, value in saved.items() if key != "authorization"}
    return records


@router.get("/{objective_id}/sessions")
def overview(objective_id: str, db: DbSession, actor: Actor = Depends(require_min_role("viewer"))):
    objective = entity(db, actor, "objective", objective_id)
    result = []
    for (kind, identifier), source in candidates(db, actor, objective).items():
        publication = share(db, actor, objective_id, kind, identifier)
        accessible = False
        try:
            shared_source(db, actor, objective, kind, identifier, source)
            accessible = True
        except HTTPException:
            pass
        can_share = False
        try:
            source_authorization(db, actor, objective, kind, source, publishing=True)
            can_share = True
        except HTTPException:
            pass
        if not accessible and not can_share:
            continue
        result.append({"kind": kind, "id": identifier, "title": source.title,
            "status": source.status if kind == "native" else "conversation", "shared": accessible,
            "publication_version": publication["version"], "can_share": can_share,
            "publisher": publication.get("publisher"), "updated_at": source.updated_at})
    return {**mode(db, actor, objective_id), "sessions": result}


@router.put("/{objective_id}/sessions/mode")
def configure(objective_id: str, payload: ModeIn, db: DbSession, actor: Actor = Depends(require_min_role("operator"))):
    entity(db, actor, "objective", objective_id, "project.manage")
    def execute():
        previous = mode(db, actor, objective_id)
        if previous["version"] != payload.expected_version:
            fail("TRANSPARENCY_VERSION_CONFLICT", "共享设置已变化，请刷新。")
        value = {"version": previous["version"] + 1, "enabled": payload.enabled}
        set_setting(db, scope_type="organization_sessions", scope_id=scope_id(actor, objective_id), key="mode", value=value)
        return value
    return mutation(db, actor, payload, "organization.sessions.mode:" + objective_id, execute)


@router.put("/{objective_id}/sessions/{kind}/{identifier}/sharing")
def publish(objective_id: str, kind: str, identifier: str, payload: ShareIn, db: DbSession,
            actor: Actor = Depends(require_min_role("operator"))):
    objective = entity(db, actor, "objective", objective_id)
    source = candidates(db, actor, objective).get((kind, identifier))
    if source is None:
        fail("SESSION_NOT_LINKED", "会话未关联此目标。", 404)
    def execute():
        previous = share(db, actor, objective_id, kind, identifier)
        if previous["version"] != payload.expected_version:
            fail("TRANSPARENCY_VERSION_CONFLICT", "共享设置已变化，请刷新。")
        authorization = source_authorization(db, actor, objective, kind, source, publishing=True) if payload.shared else None
        if not payload.shared and previous.get("publisher") != actor.actor_id:
            entity(db, actor, "objective", objective_id, "project.manage")
        value = {"version": previous["version"] + 1, "shared": payload.shared,
            "publisher": actor.actor_id, "authorization": authorization}
        set_setting(db, scope_type="organization_sessions", scope_id=scope_id(actor, objective_id), key=kind + ":" + identifier, value=value)
        return {"version": value["version"], "shared": value["shared"]}
    return mutation(db, actor, payload, "organization.sessions.share:" + objective_id + ":" + kind + ":" + identifier, execute)


@router.get("/{objective_id}/sessions/{kind}/{identifier}")
def content(objective_id: str, kind: str, identifier: str, db: DbSession,
            after: int = Query(default=-1, ge=-1), limit: int = Query(default=50, ge=1, le=200),
            actor: Actor = Depends(require_min_role("viewer"))):
    objective = entity(db, actor, "objective", objective_id)
    source = shared_source(db, actor, objective, kind, identifier)
    if kind == "native":
        rows = db.scalars(select(AgentTimeline).where(AgentTimeline.space_id == actor.space_id,
            AgentTimeline.session_id == identifier, AgentTimeline.seq > after).order_by(AgentTimeline.seq).limit(limit + 1)).all()
        items = [timeline_item_out(row) for row in rows[:limit]]
        cursor = rows[min(len(rows), limit) - 1].seq if rows else after
    else:
        rows = db.scalars(select(AssistantTurn).where(AssistantTurn.thread_id == source.thread_id)
            .order_by(AssistantTurn.created_at, AssistantTurn.turn_id).offset(after + 1).limit(limit + 1)).all()
        items = [{"seq": after + index + 1, "item_type": "conversation", "role": "user_assistant",
            "text": row.text, "answer": row.answer, "status": row.status, "error": row.error,
            "tools": tool_records(db, actor, source, row), "created_at": row.created_at} for index, row in enumerate(rows[:limit])]
        cursor = after + min(len(rows), limit)
    return {"items": items, "has_more": len(rows) > limit, "next_after": cursor,
        "coverage": "recorded_content", "title": source.title}
