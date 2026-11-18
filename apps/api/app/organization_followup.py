"""Schedule one bounded, advisory manager turn per accepted WorkGraph run."""
from datetime import datetime, timedelta
from hashlib import sha256
from logging import getLogger
from typing import Literal

from fastapi import Depends, HTTPException
from pydantic import Field
from sqlalchemy import select, update

from app import assistant_execution, assistant_service
from app.assistant_models import AssistantThread, AssistantTurn
from app.assistant_work_models import AssistantWorkScope
from app.core.deps import Actor, DbSession, require_min_role
from app.core.json import dumps_json, loads_json
from app.core.resource_access import load_delegated_actor
from app.core.settings_store import get_setting, set_setting
from app.models import SettingEntry, Space, WorkTaskHead, utcnow
from app.organization import Mutation, fail, mutation
from app.organization_models import OrganizationMandate, OrganizationSignal, OrganizationWorkLink
from app.organization_runtime import mandate, router, work_guard

logger = getLogger("agenthub.organization.followup")
SCOPE = "organization_followup"


class FollowupIn(Mutation):
    enabled: bool
    worker_id: str = Field(default="", max_length=160)
    backend: Literal["codex", "claude"] = "codex"
    model: str = Field(default="", max_length=160, pattern=r"^[A-Za-z0-9._:/-]*$")


def setting(db, mandate_id):
    return get_setting(db, scope_type=SCOPE, scope_id=mandate_id, key="rule",
        default={"version": 0, "enabled": False})


@router.put("/mandates/{identifier}/followup")
def configure(identifier: str, payload: FollowupIn, db: DbSession, actor: Actor = Depends(require_min_role("operator"))):
    row = db.get(OrganizationMandate, identifier)
    if row is None or row.space_id != actor.space_id or row.created_by != actor.actor_id:
        fail("ORGANIZATION_MANDATE_UNAVAILABLE", "这份运行授权不可访问。", 404)

    def save():
        previous = setting(db, identifier)
        if previous["version"] != payload.expected_version:
            fail("ORGANIZATION_VERSION_CONFLICT", "回顾设置已经变化，请刷新。")
        value = {"version": previous["version"] + 1, "enabled": payload.enabled}
        if payload.enabled:
            mandate(db, actor, identifier)
            route = {"worker_id": payload.worker_id, "backend": payload.backend, "model": payload.model}
            if not route["worker_id"]:
                fail("ASSISTANT_RUNTIME_UNAVAILABLE", "请选择回顾使用的模型来源。", 422)
            assistant_execution.validate_route(db, actor, route)
            value.update(route=route, starts_at=utcnow().isoformat())
        set_setting(db, scope_type=SCOPE, scope_id=identifier, key="rule", value=value)
        return value

    return mutation(db, actor, payload, "organization.followup:" + identifier, save)


def validate_source(db, actor, source):
    rule = setting(db, source["mandate_id"])
    head = db.get(WorkTaskHead, source["task_head_id"], populate_existing=True)
    if (not rule["enabled"] or rule["version"] != source["rule_version"] or not head
            or head.space_id != actor.space_id or head.review_state != "accepted"
            or (head.current_run_id, head.current_task_revision_id, head.projection_revision) != (
                source["run_id"], source["task_revision_id"], source["projection_revision"])):
        fail("ORGANIZATION_FOLLOWUP_CHANGED", "回顾已停止，验收依据或回顾设置已改变。", 403)
    work_guard(db, actor.space_id, head.task_head_id)


def result_for(db, actor, mandate_id):
    rule = setting(db, mandate_id)
    item = db.scalar(select(OrganizationSignal).where(OrganizationSignal.space_id == actor.space_id,
        OrganizationSignal.mandate_id == mandate_id, OrganizationSignal.created_by == actor.actor_id,
        OrganizationSignal.state == "followup").order_by(OrganizationSignal.created_at.desc()).limit(1))
    if not item:
        return rule
    turn = db.get(AssistantTurn, item.note)
    selected = db.get(AssistantWorkScope, item.note)
    if turn and selected:
        try:
            from app.assistant_work import scope
            scope(db, actor, turn.turn_id)
            if assistant_service.references_accessible(db, actor, turn.turn_id):
                return {**rule, "latest": {"state": turn.status, "answer": turn.answer, "error": turn.error}}
        except HTTPException:
            pass
    return {**rule, "latest": {"state": "unavailable"}}


def queue(db, identifier):
    link = db.get(OrganizationWorkLink, identifier)
    if link is None:
        return False
    db.execute(update(Space).where(Space.space_id == link.space_id).values(name=Space.name))
    db.refresh(link)
    rule = setting(db, link.mandate_id)
    if link.superseded_by or not rule["enabled"] or link.created_at <= datetime.fromisoformat(rule["starts_at"]):
        return False
    head = db.scalar(select(WorkTaskHead).where(WorkTaskHead.space_id == link.space_id,
        WorkTaskHead.task_head_id == link.task_head_id).with_for_update().execution_options(populate_existing=True))
    if not head or head.review_state != "accepted" or not link.run_id or head.current_run_id != link.run_id:
        return False
    event = "accepted:" + sha256(f"{link.id}:{link.run_id}".encode()).hexdigest()
    if db.scalar(select(OrganizationSignal.id).where(OrganizationSignal.space_id == link.space_id,
            OrganizationSignal.objective_id == link.objective_id, OrganizationSignal.source_key == event)):
        return False
    actor = load_delegated_actor(db, link.space_id, link.created_by)
    authorization = work_guard(db, link.space_id, link.task_head_id)
    route = rule["route"]
    worker = assistant_execution.validate_route(db, actor, route)
    if worker.status != "online" or not worker.last_heartbeat_at or worker.last_heartbeat_at < utcnow() - timedelta(minutes=3):
        return False
    thread = AssistantThread(space_id=link.space_id, actor_id=actor.actor_id, title="验收回顾")
    db.add(thread)
    db.flush()
    turn_id, token = assistant_service.begin_turn(db, actor, thread.thread_id, {
        "request_key": event, "text": "一项工作已验收。根据本次验收证据指出目标目前的进展、最重要的未决问题和建议下一步。请说明依据。",
        "allow_dispatch": False, "work": {"project_ids": loads_json(authorization.project_ids_json, []),
            "authority": "read_workspace", "objective_id": link.objective_id, "mandate_id": authorization.id},
    }, commit=False)
    db.flush()
    selected = db.get(AssistantWorkScope, turn_id)
    context = loads_json(selected.context_json, {})
    context["followup"] = {"rule_version": rule["version"], "mandate_id": authorization.id,
        "task_head_id": head.task_head_id, "run_id": head.current_run_id,
        "task_revision_id": head.current_task_revision_id, "projection_revision": head.projection_revision}
    selected.context_json = dumps_json(context)
    db.add(OrganizationSignal(space_id=link.space_id, objective_id=link.objective_id, mandate_id=link.mandate_id,
        source_key=event, source_version=1, task_head_id=head.task_head_id, note=turn_id,
        state="followup", created_by=actor.actor_id))
    db.flush()
    assistant_execution.start(db, actor, thread.thread_id, turn_id, token, {**route, "followup_only": True}, commit=False)
    db.commit()
    return True


def tick(app):
    cursor = getattr(app.state, "organization_followup_cursor", "")
    with app.state.SessionLocal() as db:
        accepted = select(OrganizationWorkLink.id).join(WorkTaskHead,
            (WorkTaskHead.space_id == OrganizationWorkLink.space_id) &
            (WorkTaskHead.task_head_id == OrganizationWorkLink.task_head_id)).join(SettingEntry,
            (SettingEntry.scope_id == OrganizationWorkLink.mandate_id) & (SettingEntry.scope_type == SCOPE) &
            (SettingEntry.key == "rule")).where(OrganizationWorkLink.superseded_by.is_(None),
                WorkTaskHead.current_run_id == OrganizationWorkLink.run_id, WorkTaskHead.review_state == "accepted")
        page = list(db.scalars(accepted.where(OrganizationWorkLink.id > cursor).order_by(OrganizationWorkLink.id).limit(16)))
        if not page and cursor:
            page = list(db.scalars(accepted.order_by(OrganizationWorkLink.id).limit(16)))
    queued = 0
    for identifier in page:
        app.state.organization_followup_cursor = identifier
        with app.state.SessionLocal() as db:
            try:
                queued += queue(db, identifier)
            except HTTPException:
                db.rollback()
            except Exception:
                db.rollback()
                logger.exception("Automatic follow-up could not be queued for %s", identifier)
    return queued
