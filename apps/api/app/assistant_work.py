"""Manager orchestration delegates to WorkGraph; it never owns a second scheduler."""
from hashlib import sha256
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app import assistant_service as service
from app.assistant_models import AssistantThread, AssistantTurn
from app.assistant_work_models import AssistantWorkLink, AssistantWorkScope
from app.core.config import get_settings
from app.core.deps import ROLE_RANK
from app.core.json import dumps_json, loads_json
from app.core.privacy_controls import policy
from app.core.resource_access import _epoch, load_delegated_actor, require_job_access, require_project_access
from app.models import Job, WorkExecutionLink, WorkProject, WorkRunControl, WorkStep, WorkTaskHead, WorkTaskRevision
from app.orchestration_service import StartWorkRunControlCommand, WorkStepLeaseService
from app.work_graph_service import CreateWorkExecutionPlanCommand, CreateWorkTaskCommand, WorkExecutionPlanStep, WorkGraphActor, WorkGraphService, WorkGraphLimits


class WorkScopeIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    project_ids: list[str] = Field(min_length=1, max_length=5)
    authority: Literal["read_workspace", "write_workspace"] = "read_workspace"


class WorkCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    project_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=120)
    brief: str = Field(min_length=1, max_length=8000)
    acceptance: list[str] = Field(min_length=1, max_length=12)


def available(settings):
    return bool(settings.work_graph_v2_api_enabled and settings.work_graph_v2_canonical_writes_enabled
        and settings.orchestration_v1_api_enabled and settings.orchestration_v1_writes_enabled
        and settings.orchestration_v1_scheduler_enabled)


def grant(db, actor, project_id):
    if ROLE_RANK.get(actor.space_role, 0) < ROLE_RANK["operator"]:
        service.fail("ASSISTANT_WORK_FORBIDDEN", "当前成员角色不能派发项目工作。", 403)
    if not policy(db, actor, "user", actor.actor_id)["allow_model_send"] or not policy(db, actor, "project", project_id)["allow_model_send"]:
        service.fail("ASSISTANT_CONTEXT_NOT_ALLOWED", "请先允许将所选项目内容交给模型。", 403)
    return [_epoch(require_project_access(db, actor, project_id, action), action) for action in ("project.read", "work.create", "work.dispatch")]


def pin_scope(db, actor, turn, value):
    if value is None:
        return
    if not available(get_settings()):
        service.fail("ASSISTANT_WORK_UNAVAILABLE", "项目自动执行尚未启用，请先配置工作台和执行者。")
    parsed = WorkScopeIn.model_validate(value)
    projects = {pid: grant(db, actor, pid) for pid in sorted(set(parsed.project_ids))}
    for pid in projects:
        service.add_reference(db, actor, turn.turn_id, "project", pid)
    db.add(AssistantWorkScope(turn_id=turn.turn_id, context_json=dumps_json({"projects": projects, "authority": parsed.authority})))


def scope(db, actor, turn_id):
    row = db.get(AssistantWorkScope, turn_id)
    if row is None:
        return None
    context = loads_json(row.context_json, {})
    for project_id, previous in context.get("projects", {}).items():
        if grant(db, actor, project_id) != previous:
            service.fail("ASSISTANT_SOURCE_CHANGED", "项目执行权限已改变，请重新选择项目。")
    return context


def revalidate_origin(db, task_head_id):
    link = db.scalar(select(AssistantWorkLink).where(AssistantWorkLink.task_head_id == task_head_id).limit(1))
    if link is None:
        return
    turn = db.get(AssistantTurn, link.turn_id)
    thread = db.get(AssistantThread, turn.thread_id)
    actor = load_delegated_actor(db, thread.space_id, thread.actor_id)
    scope(db, actor, turn.turn_id)
    if not service.references_accessible(db, actor, turn.turn_id):
        service.fail("ASSISTANT_SOURCE_CHANGED", "原交办的来源权限已改变，执行已停止。", 403)


def summary(db, actor, link):
    require_project_access(db, actor, link.project_id, "project.read")
    head = db.get(WorkTaskHead, link.task_head_id)
    revision = db.get(WorkTaskRevision, head.current_task_revision_id)
    steps = list(db.scalars(select(WorkStep).where(WorkStep.space_id == actor.space_id, WorkStep.run_id == head.current_run_id)
        .order_by(WorkStep.sequence_hint).limit(32)))
    control = db.scalar(select(WorkRunControl).where(WorkRunControl.space_id == actor.space_id, WorkRunControl.run_id == head.current_run_id))
    executions = list(db.scalars(select(WorkExecutionLink).where(WorkExecutionLink.space_id == actor.space_id,
        WorkExecutionLink.run_id == head.current_run_id).order_by(WorkExecutionLink.linked_at.desc()).limit(32)))
    from app.job_receipts import receipt
    executors = []
    for step in steps:
        execution = next((item for item in executions if item.step_id == step.step_id), None)
        job = db.scalar(select(Job).where(Job.space_id == actor.space_id, Job.job_id == execution.job_id)) if execution else None
        if job:
            try:
                require_job_access(db, actor, job)
            except HTTPException:
                job = None
        executors.append({"step_id": step.step_id, "title": step.title, "status": step.execution_state,
            "session_id": execution.session_id if execution and job else None, "receipt": receipt(db, job) if job else None})
    return {"task_head_id": head.task_head_id, "project_id": head.project_id, "title": revision.canonical_title,
        "run_id": head.current_run_id, "execution_state": head.execution_state, "review_state": head.review_state,
        "control_state": control.state if control else None,
        "attention_state": head.attention_state, "steps": executors}


def outputs(db, actor, turn_id):
    return [summary(db, actor, row) for row in db.scalars(select(AssistantWorkLink).where(AssistantWorkLink.turn_id == turn_id))]


def create(db, actor, turn, args):
    context = scope(db, actor, turn.turn_id)
    value = WorkCreateIn.model_validate(args)
    if not context or value.project_id not in context["projects"]:
        return {"status": "not_sent", "reason": "本次未授权向这个项目派发工作。"}
    if not available(get_settings()):
        service.fail("ASSISTANT_WORK_UNAVAILABLE", "项目自动执行暂不可用。")
    previous = db.get(AssistantWorkLink, (turn.turn_id, value.project_id))
    if previous:
        return {"already_dispatched": True, "work": summary(db, actor, previous)}
    settings = get_settings()
    limits = WorkGraphLimits(**{name: getattr(settings, "work_graph_v2_" + name) for name in (
        "max_tasks_per_project", "max_relations_per_project", "max_steps_per_run", "max_dependencies_per_run",
        "max_checkpoint_bytes", "max_handoff_bytes", "max_artifacts_per_proposal", "max_review_note_bytes", "max_receipt_response_bytes")})
    graph, domain_actor = WorkGraphService(db, limits=limits), WorkGraphActor(actor.space_id, "user", actor.actor_id)
    project = db.get(WorkProject, value.project_id)
    key = "assistant-work:" + sha256((turn.turn_id + value.project_id).encode()).hexdigest()
    task = graph.create_task(domain_actor, CreateWorkTaskCommand(key, value.project_id, project.graph_version,
        value.title.strip(), value.brief.strip(), tuple(value.acceptance)))
    write = context["authority"] == "write_workspace"
    steps = [WorkExecutionPlanStep("execute", "implement" if write else "research", "完成交办", value.brief,
        (), context["authority"], ())]
    if write:
        steps.append(WorkExecutionPlanStep("verify", "test", "验证结果", "按验收条件验证结果并保留证据；不得自行宣布验收通过。",
            (), context["authority"], ("execute",)))
    steps.append(WorkExecutionPlanStep("review", "review", "独立审查", "根据原目标、验收条件与已保存的版本检查结果；列出仍需修改或人工决定的内容。",
        (), "read_workspace", ("verify" if write else "execute",)))
    run = graph.create_execution_plan(domain_actor, CreateWorkExecutionPlanCommand(key + ":plan", task.task_head_id, task.version, tuple(steps)))
    WorkStepLeaseService(db).start_run_control(space_id=actor.space_id, actor_id=actor.actor_id, run_id=run.run_id,
        command=StartWorkRunControlCommand(key + ":start", run.version, 0, max_attempts=len(steps) * 2), commit=False)
    link = AssistantWorkLink(turn_id=turn.turn_id, project_id=value.project_id, task_head_id=task.task_head_id,
        request_sha256=sha256(dumps_json(args).encode()).hexdigest())
    db.add(link); db.flush()
    return {"status": "queued", "work": summary(db, actor, link)}


def read(db, actor, thread_id, turn_id, args):
    link = db.scalar(select(AssistantWorkLink).join(AssistantTurn).where(AssistantTurn.thread_id == thread_id,
        AssistantWorkLink.task_head_id == str(args.get("task_head_id") or "")))
    if not link or not service.references_accessible(db, actor, link.turn_id):
        service.fail("ASSISTANT_WORK_NOT_FOUND", "这段对话没有可读取的项目工作。", 404)
    for reference in db.scalars(select(service.AssistantReference).where(service.AssistantReference.turn_id == link.turn_id)):
        service.add_reference(db, actor, turn_id, reference.resource_type, reference.resource_id)
    return summary(db, actor, link)
