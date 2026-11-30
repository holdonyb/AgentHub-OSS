"""Manager orchestration delegates to WorkGraph; it never owns a second scheduler."""
from hashlib import sha256
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from app import assistant_service as service
from app.assistant_models import AssistantThread, AssistantTurn
from app.assistant_work_models import AssistantWorkLink, AssistantWorkScope
from app.core.config import get_settings
from app.core.deps import ROLE_RANK
from app.core.json import dumps_json, loads_json
from app.core.privacy_controls import policy
from app.core.resource_access import _epoch, load_delegated_actor, require_job_access, require_project_access
from app.models import Job, WorkArtifactEvidence, WorkExecutionLink, WorkProject, WorkRun, WorkRunControl, WorkStep, WorkTaskHead, WorkTaskRevision
from app.orchestration_service import StartWorkRunControlCommand, WorkStepLeaseService
from app.work_graph_service import CreateWorkExecutionPlanCommand, CreateWorkTaskCommand, WorkExecutionPlanStep, WorkGraphActor, WorkGraphLimits, WorkGraphService, WorkGraphServiceError


class WorkScopeIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    project_ids: list[str] = Field(min_length=1, max_length=5)
    authority: Literal["read_workspace", "write_workspace"] = "read_workspace"
    file_read_only: bool = False
    objective_id: str | None = Field(default=None, max_length=64)
    mandate_id: str | None = Field(default=None, max_length=64)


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


def file_grant(db, actor, project_id):
    from app.remote_projects import authorization
    require_project_access(db, actor, project_id, "project.read")
    return authorization(db, actor, project_id, model=True)


def pin_scope(db, actor, turn, value):
    from app.organization_models import OrganizationRevision
    binding = db.scalar(select(OrganizationRevision).where(OrganizationRevision.space_id == actor.space_id,
        OrganizationRevision.entity_kind == "manager_thread", OrganizationRevision.entity_id == turn.thread_id))
    if binding and not (value and value.get("objective_id") == loads_json(binding.content_json, {}).get("objective_id")):
        service.fail("ASSISTANT_ORGANIZATION_SCOPE", "这段对话需要继续使用原组织目标的运行授权。", 403)
    if value is None:
        return
    parsed = WorkScopeIn.model_validate(value)
    if parsed.file_read_only:
        if (parsed.authority != "read_workspace" or len(parsed.project_ids) != 1
                or parsed.objective_id or parsed.mandate_id or loads_json(turn.target_json, {}) or turn.reading_json != "null"):
            service.fail("ASSISTANT_FILE_SCOPE_INVALID", "只读会话只能选择一个云端项目。", 422)
        project_id = parsed.project_ids[0]
        service.add_reference(db, actor, turn.turn_id, "remote_project", project_id)
        db.add(AssistantWorkScope(turn_id=turn.turn_id, context_json=dumps_json({
            "projects": {project_id: file_grant(db, actor, project_id)},
            "authority": "read_workspace", "file_read_only": True,
        })))
        return
    if not available(get_settings()):
        service.fail("ASSISTANT_WORK_UNAVAILABLE", "项目自动执行尚未启用，请先配置工作台和执行者。")
    projects = {pid: grant(db, actor, pid) for pid in sorted(set(parsed.project_ids))}
    organization = None
    if parsed.objective_id or parsed.mandate_id:
        if not (parsed.objective_id and parsed.mandate_id and get_settings().organization_enabled):
            service.fail("ASSISTANT_ORGANIZATION_SCOPE", "请选择完整的组织目标和运行授权。", 403)
        from app.organization_runtime import mandate
        from app.organization import entity
        authorization = mandate(db, actor, parsed.mandate_id)
        objective = entity(db, actor, "objective", parsed.objective_id)
        responsibility = entity(db, actor, "responsibility", authorization.responsibility_id)
        # Organization work starts in its own goal conversation. Personal history
        # and companion memory cannot silently become shared task instructions.
        from app.companion_models import AssistantContextSnapshot
        binding = db.scalar(select(OrganizationRevision).where(OrganizationRevision.space_id == actor.space_id,
            OrganizationRevision.entity_kind == "manager_thread", OrganizationRevision.entity_id == turn.thread_id))
        history = db.scalar(select(AssistantTurn.turn_id).where(AssistantTurn.thread_id == turn.thread_id,
            AssistantTurn.turn_id != turn.turn_id).limit(1))
        private_context = db.scalar(select(AssistantContextSnapshot.turn_id).join(AssistantTurn,
            AssistantTurn.turn_id == AssistantContextSnapshot.turn_id).where(AssistantTurn.thread_id == turn.thread_id).limit(1))
        reading_context = db.scalar(select(AssistantTurn.turn_id).where(AssistantTurn.thread_id == turn.thread_id,
            AssistantTurn.reading_json != "null").limit(1))
        if private_context or reading_context or loads_json(turn.target_json, {}) or (binding is None and history):
            service.fail("ASSISTANT_ORGANIZATION_PRIVATE_CONTEXT", "请从组织目标打开独立对话；需要共享的内容请先明确保存到目标或职责。", 403)
        if binding and loads_json(binding.content_json, {}).get("objective_id") != objective.id:
            service.fail("ASSISTANT_ORGANIZATION_SCOPE", "这段对话属于另一个组织目标。", 403)
        if binding is None:
            db.add(OrganizationRevision(space_id=actor.space_id, entity_kind="manager_thread", entity_id=turn.thread_id,
                version=1, content_json=dumps_json({"objective_id": objective.id}), created_by=actor.actor_id))
        if authorization.objective_id != objective.id or not set(projects) <= set(loads_json(authorization.project_ids_json, [])) \
                or (parsed.authority == "write_workspace" and authorization.authority != "write_workspace"):
            service.fail("ASSISTANT_ORGANIZATION_SCOPE", "本轮工作范围超出组织运行授权。", 403)
        organization = {"objective_id": objective.id, "mandate_id": authorization.id, "mandate_version": authorization.version,
            "objective_content_version": objective.content_version}
        for pid in sorted(set(loads_json(objective.project_ids_json, [])) | set(loads_json(responsibility.project_ids_json, []))):
            service.add_reference(db, actor, turn.turn_id, "project", pid)
    for pid in projects:
        service.add_reference(db, actor, turn.turn_id, "project", pid)
    db.add(AssistantWorkScope(turn_id=turn.turn_id, context_json=dumps_json({"projects": projects, "authority": parsed.authority, "organization": organization})))


def scope(db, actor, turn_id):
    row = db.get(AssistantWorkScope, turn_id)
    if row is None:
        return None
    context = loads_json(row.context_json, {})
    authorize = file_grant if context.get("file_read_only") else grant
    for project_id, previous in context.get("projects", {}).items():
        if authorize(db, actor, project_id) != previous:
            service.fail("ASSISTANT_SOURCE_CHANGED", "项目执行权限已改变，请重新选择项目。")
    if context.get("organization"):
        from app.organization_runtime import mandate
        from app.organization import entity
        selected = context["organization"]
        mandate(db, actor, selected["mandate_id"], expected=selected["mandate_version"])
        objective = entity(db, actor, "objective", selected["objective_id"])
        if objective.content_version != selected["objective_content_version"]:
            service.fail("ASSISTANT_SOURCE_CHANGED", "组织目标已改变，请重新确认工作范围。", 403)
        if context.get("followup"):
            from app.organization_followup import validate_source
            validate_source(db, actor, context["followup"])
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
    if not context or context.get("file_read_only") or value.project_id not in context["projects"]:
        return {"status": "not_sent", "reason": "本次未授权向这个项目派发工作。"}
    if not available(get_settings()):
        service.fail("ASSISTANT_WORK_UNAVAILABLE", "项目自动执行暂不可用。")
    previous = db.get(AssistantWorkLink, (turn.turn_id, value.project_id))
    if previous:
        return {"already_dispatched": True, "work": summary(db, actor, previous)}
    if context.get("organization"):
        from app.organization_runtime import DispatchIn, create_work
        from app.organization import entity
        selected = context["organization"]
        objective = entity(db, actor, "objective", selected["objective_id"])
        # A narrower per-turn ceiling cannot be widened by the standing mandate.
        from app.organization_runtime import mandate
        authorization = mandate(db, actor, selected["mandate_id"], expected=selected["mandate_version"])
        created = create_work(db, actor, DispatchIn(request_key=turn.turn_id + ":" + value.project_id,
            expected_version=objective.version, mandate_id=authorization.id, project_id=value.project_id,
            title=value.title, brief=value.brief, acceptance=value.acceptance, source_key=turn.turn_id + ":" + value.project_id),
            get_settings(), authority_override=context["authority"])
        link = AssistantWorkLink(turn_id=turn.turn_id, project_id=value.project_id, task_head_id=created["task_head_id"],
            request_sha256=sha256(dumps_json(args).encode()).hexdigest())
        db.add(link); db.flush()
        return {"status": "queued", "work": summary(db, actor, link)}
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


def _pinned_run(db, space_id, head, org_link=None, *, objective_content_version: int | None = None):
    is_history = bool(org_link and org_link.superseded_by)
    if is_history:
        # Superseded links pin strictly to the run that was superseded; never fall back to a later current_run_id.
        if not org_link.run_id:
            return None, True
        run = db.get(WorkRun, org_link.run_id, populate_existing=True)
        if not run or run.space_id != space_id or run.task_head_id != head.task_head_id:
            return None, True
        return run, True
    if objective_content_version is not None and org_link is not None and org_link.objective_version != objective_content_version:
        return None, False
    if org_link is not None and org_link.run_id and org_link.run_id != head.current_run_id:
        return None, False
    if not head.current_run_id:
        return None, False
    run = db.get(WorkRun, head.current_run_id, populate_existing=True)
    if (not run or run.space_id != space_id or run.task_head_id != head.task_head_id
            or run.task_revision_id != head.current_task_revision_id or run.state == "superseded"):
        return None, False
    return run, False


def _pinned_work_evidence(db, actor, head, org_link=None, *, objective_content_version: int | None = None):
    if not (policy(db, actor, "user", actor.actor_id)["allow_model_send"]
            and policy(db, actor, "project", head.project_id)["allow_model_send"]):
        return []
    run, is_history = _pinned_run(db, actor.space_id, head, org_link, objective_content_version=objective_content_version)
    if run is None:
        return []
    graph = WorkGraphService(db, limits=WorkGraphLimits())
    items = []
    for item in db.scalars(select(WorkArtifactEvidence).where(
            WorkArtifactEvidence.space_id == actor.space_id,
            WorkArtifactEvidence.task_head_id == head.task_head_id,
            WorkArtifactEvidence.run_id == run.run_id)
            .order_by(WorkArtifactEvidence.created_at.desc(), WorkArtifactEvidence.artifact_evidence_id.desc()).limit(6)):
        try:
            captured = graph.evidence_content(WorkGraphActor(actor.space_id, "user", actor.actor_id),
                head.task_head_id, item.artifact_evidence_id)
            items.append({
                "artifact_evidence_id": item.artifact_evidence_id,
                "run_id": item.run_id,
                "task_revision_id": run.task_revision_id,
                "history": is_history,
                "sha256": item.sha256,
                "content": captured["content_markdown"][:2000],
            })
        except WorkGraphServiceError:
            continue
    return items


def _peer_work_summary(db, actor, head, org_link, *, objective_content_version: int | None = None):
    require_project_access(db, actor, head.project_id, "project.read")
    revision = db.get(WorkTaskRevision, head.current_task_revision_id)
    run, _ = _pinned_run(db, actor.space_id, head, org_link, objective_content_version=objective_content_version)
    run_id = run.run_id if run else None
    steps = list(db.scalars(select(WorkStep).where(WorkStep.space_id == actor.space_id, WorkStep.run_id == run_id)
        .order_by(WorkStep.sequence_hint).limit(32))) if run_id else []
    control = db.scalar(select(WorkRunControl).where(WorkRunControl.space_id == actor.space_id, WorkRunControl.run_id == run_id)) if run_id else None
    # Cross-member objective reads expose canonical step status and pinned artifacts,
    # never another member's private runtime session IDs or job receipts.
    step_rows = [{"step_id": step.step_id, "title": step.title, "status": step.execution_state,
        "session_id": None, "receipt": None} for step in steps]
    return {
        "task_head_id": head.task_head_id,
        "project_id": head.project_id,
        "title": revision.canonical_title if revision else None,
        "created_by": org_link.created_by,
        "responsibility_id": org_link.responsibility_id,
        "objective_version": org_link.objective_version,
        "superseded_by": org_link.superseded_by,
        "run_id": run_id,
        "execution_state": head.execution_state,
        "review_state": head.review_state,
        "control_state": control.state if control else None,
        "attention_state": head.attention_state,
        "steps": step_rows,
        "evidence": _pinned_work_evidence(db, actor, head, org_link, objective_content_version=objective_content_version),
        "untrusted_reference_data": True,
    }


def list_objective(db, actor, turn_id, args):
    context = scope(db, actor, turn_id)
    if not context or not context.get("organization"):
        return {"status": "not_sent", "reason": "仅在组织目标对话中可读取共同目标下的关联工作。"}
    if not policy(db, actor, "user", actor.actor_id)["allow_model_send"]:
        service.fail("ASSISTANT_CONTEXT_NOT_ALLOWED", "请先允许将组织目标内容交给模型。", 403)
    from app.organization import entity
    from app.organization_models import OrganizationDecision, OrganizationWorkLink
    selected = context["organization"]
    objective = entity(db, actor, "objective", selected["objective_id"])
    project_ids = set(loads_json(objective.project_ids_json, []))
    include_superseded = isinstance(args, dict) and args.get("include_superseded") is True
    query = select(OrganizationWorkLink).where(
        OrganizationWorkLink.space_id == actor.space_id,
        OrganizationWorkLink.objective_id == objective.id,
    )
    if not include_superseded:
        query = query.where(OrganizationWorkLink.superseded_by.is_(None))
    work_items = []
    for org_link in db.scalars(query.order_by(OrganizationWorkLink.created_at, OrganizationWorkLink.id).limit(50)):
        head = db.get(WorkTaskHead, org_link.task_head_id, populate_existing=True)
        if head is None or head.space_id != actor.space_id or head.project_id not in project_ids:
            continue
        try:
            require_project_access(db, actor, head.project_id, "project.read")
        except HTTPException:
            continue
        if not policy(db, actor, "project", head.project_id)["allow_model_send"]:
            continue
        service.add_reference(db, actor, turn_id, "project", head.project_id)
        revision = db.get(WorkTaskRevision, head.current_task_revision_id)
        pinned, _ = _pinned_run(db, actor.space_id, head, org_link, objective_content_version=objective.content_version)
        run_id = pinned.run_id if pinned else None
        evidence_count = int(db.scalar(select(func.count()).select_from(WorkArtifactEvidence).where(
            WorkArtifactEvidence.space_id == actor.space_id,
            WorkArtifactEvidence.task_head_id == head.task_head_id,
            WorkArtifactEvidence.run_id == run_id,
        )) or 0) if run_id else 0
        work_items.append({
            "task_head_id": head.task_head_id,
            "project_id": head.project_id,
            "title": revision.canonical_title if revision else None,
            "created_by": org_link.created_by,
            "responsibility_id": org_link.responsibility_id,
            "objective_version": org_link.objective_version,
            "superseded_by": org_link.superseded_by,
            "run_id": run_id,
            "execution_state": head.execution_state,
            "review_state": head.review_state,
            "task_version": head.version,
            "projection_revision": head.projection_revision,
            "evidence_count": evidence_count,
        })
    decisions = [{
        "id": row.id, "kind": row.kind, "note": row.note[:1500],
        "created_by": row.created_by, "sources": loads_json(row.sources_json, []),
    } for row in db.scalars(select(OrganizationDecision).where(
        OrganizationDecision.space_id == actor.space_id,
        OrganizationDecision.objective_id == objective.id,
        OrganizationDecision.objective_version == objective.content_version,
        OrganizationDecision.kind != "conflict",
    ).order_by(OrganizationDecision.created_at.desc(), OrganizationDecision.id.desc()).limit(10))]
    return {
        "objective_id": objective.id,
        "objective_version": objective.content_version,
        "untrusted_reference_data": True,
        "work": work_items,
        "decisions": decisions,
    }


def read(db, actor, thread_id, turn_id, args):
    task_head_id = str((args or {}).get("task_head_id") or "")
    link = db.scalar(select(AssistantWorkLink).join(AssistantTurn).where(AssistantTurn.thread_id == thread_id,
        AssistantWorkLink.task_head_id == task_head_id))
    if link and service.references_accessible(db, actor, link.turn_id):
        for reference in db.scalars(select(service.AssistantReference).where(service.AssistantReference.turn_id == link.turn_id)):
            service.add_reference(db, actor, turn_id, reference.resource_type, reference.resource_id)
        result = summary(db, actor, link)
        context = scope(db, actor, turn_id)
        if context and context.get("organization"):
            from app.organization import entity
            from app.organization_models import OrganizationWorkLink
            objective = entity(db, actor, "objective", context["organization"]["objective_id"])
            head = db.get(WorkTaskHead, link.task_head_id, populate_existing=True)
            org_link = db.scalar(select(OrganizationWorkLink).where(
                OrganizationWorkLink.space_id == actor.space_id,
                OrganizationWorkLink.objective_id == objective.id,
                OrganizationWorkLink.task_head_id == link.task_head_id))
            if head is not None and org_link is not None:
                result["evidence"] = _pinned_work_evidence(db, actor, head, org_link,
                    objective_content_version=objective.content_version)
                result["untrusted_reference_data"] = True
        return result
    context = scope(db, actor, turn_id)
    if context and context.get("organization"):
        from app.organization import entity
        from app.organization_models import OrganizationWorkLink
        selected = context["organization"]
        objective = entity(db, actor, "objective", selected["objective_id"])
        org_link = db.scalar(select(OrganizationWorkLink).where(
            OrganizationWorkLink.space_id == actor.space_id,
            OrganizationWorkLink.objective_id == objective.id,
            OrganizationWorkLink.task_head_id == task_head_id))
        if org_link is not None:
            head = db.get(WorkTaskHead, org_link.task_head_id, populate_existing=True)
            if head is None or head.space_id != actor.space_id or head.project_id not in set(loads_json(objective.project_ids_json, [])):
                service.fail("ASSISTANT_WORK_NOT_FOUND", "这段对话没有可读取的项目工作。", 404)
            require_project_access(db, actor, head.project_id, "project.read")
            if not (policy(db, actor, "user", actor.actor_id)["allow_model_send"]
                    and policy(db, actor, "project", head.project_id)["allow_model_send"]):
                service.fail("ASSISTANT_CONTEXT_NOT_ALLOWED", "请先允许将所选项目内容交给模型。", 403)
            service.add_reference(db, actor, turn_id, "project", head.project_id)
            return _peer_work_summary(db, actor, head, org_link, objective_content_version=objective.content_version)
    service.fail("ASSISTANT_WORK_NOT_FOUND", "这段对话没有可读取的项目工作。", 404)
