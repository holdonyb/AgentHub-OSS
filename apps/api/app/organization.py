"""Shared objectives and durable responsibilities, scoped by existing grants."""
from hashlib import sha256
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select, update

from app.core.audit import write_event
from app.core.deps import Actor, DbSession, ROLE_RANK, require_min_role
from app.core.json import dumps_json, loads_json
from app.core.notifications import emit_organization_notifications
from app.core.resource_access import _epoch, load_delegated_actor, require_project_access, visible_project_ids
from app.models import (AgentProfile, Space, SpaceMembership, User, WorkArtifactEvidence, WorkMutationReceipt,
    WorkProject, WorkRun, WorkTaskHead, WorkTaskRevision)
from app.organization_models import (OrganizationAssignment, OrganizationDecision, OrganizationObjective,
    OrganizationResponsibility, OrganizationRevision, OrganizationSettings, OrganizationWorkLink)
from app.organization_models import OrganizationSignal

router = APIRouter(prefix="/api/organization", tags=["organization"])
ENTITIES = {"objective": OrganizationObjective, "responsibility": OrganizationResponsibility}


def fail(code, message, status=409):
    raise HTTPException(status, {"code": code, "message": message})


def enabled(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    if not request.app.state.settings.organization_enabled:
        fail("ORGANIZATION_DISABLED", "组织功能尚未启用。", 404)


class Mutation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    request_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    expected_version: int = Field(ge=0)


class SettingsIn(Mutation):
    state: Literal["running", "paused"] = "paused"
    purpose: str = Field(default="", max_length=4000)
    max_attempts: int = Field(default=100, ge=1, le=10000)
    max_concurrency: int = Field(default=4, ge=1, le=32)


class ContentIn(Mutation):
    title: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=8000)
    project_ids: list[str] = Field(min_length=1, max_length=10)

    @field_validator("title")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("请填写名称。")
        return value.strip()


class ObjectiveIn(ContentIn):
    criteria: list[str] = Field(min_length=1, max_length=12)
    priority: int = Field(default=50, ge=0, le=100)
    state: Literal["draft", "active", "paused", "cancelled"] | None = None
    max_attempts: int = Field(default=20, ge=1, le=1000)
    max_repairs: int = Field(default=2, ge=0, le=10)

    @field_validator("criteria")
    @classmethod
    def bounded_criteria(cls, values):
        if any(not v.strip() or len(v) > 2000 for v in values):
            raise ValueError("请填写有效的验收条件。")
        return [v.strip() for v in values]


class ResponsibilityIn(ContentIn):
    state: Literal["active", "paused", "archived"] | None = None


class AssignmentIn(Mutation):
    user_id: str = Field(min_length=1, max_length=64)
    profile_id: str | None = Field(default=None, max_length=64)
    checkpoint: str = Field(default="", max_length=8000)


class AcceptAssignmentIn(Mutation):
    pass


class WorkLinkIn(Mutation):
    responsibility_id: str = Field(min_length=1, max_length=64)
    task_head_id: str = Field(min_length=1, max_length=64)


class WorkObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    task_head_id: str = Field(min_length=1, max_length=64)
    version: int = Field(ge=1)
    projection_revision: int = Field(ge=1)
    run_id: str | None = Field(default=None, max_length=64)


class DecisionIn(Mutation):
    kind: Literal["principle", "accept", "rework", "adopt", "supersede", "withdraw"]
    note: str = Field(min_length=1, max_length=4000)
    target_decision_id: str | None = Field(default=None, max_length=64)
    task_head_ids: list[str] = Field(default_factory=list, max_length=40)
    observed_work: list[WorkObservation] = Field(default_factory=list, max_length=40)


def _target_decision_id(sources) -> str | None:
    if not isinstance(sources, list):
        return None
    for item in sources:
        if isinstance(item, dict) and isinstance(item.get("target_decision_id"), str) and item["target_decision_id"]:
            return item["target_decision_id"]
    return None


def replaced_decision_map(db, space_id: str, objective_id: str) -> dict[str, tuple[str, str]]:
    replaced: dict[str, tuple[str, str]] = {}
    rows = db.scalars(select(OrganizationDecision).where(
        OrganizationDecision.space_id == space_id,
        OrganizationDecision.objective_id == objective_id,
        OrganizationDecision.kind.in_(["supersede", "withdraw"]),
    ).order_by(OrganizationDecision.created_at.desc(), OrganizationDecision.id.desc()))
    for item in rows:
        target_id = _target_decision_id(loads_json(item.sources_json, []))
        if target_id and target_id not in replaced:
            replaced[target_id] = (item.kind, item.id)
    return replaced


def decision_output(item: OrganizationDecision, replaced_by: dict[str, tuple[str, str]]) -> dict:
    data = output(item)
    target_id = _target_decision_id(data.get("sources"))
    replacement = replaced_by.get(item.id)
    if item.kind in {"principle", "supersede"}:
        if replacement is not None:
            rep_kind, rep_id = replacement
            status = "withdrawn" if rep_kind == "withdraw" else "superseded"
            replaced_by_id = rep_id
        else:
            status = "active"
            replaced_by_id = None
    else:
        status = item.kind
        replaced_by_id = None
    return {
        **data,
        "status": status,
        "target_decision_id": target_id,
        "replaced_by_decision_id": replaced_by_id,
    }


def active_formal_decision(db, space_id: str, objective_id: str, objective_version: int, replaced_by: dict[str, tuple[str, str]] | None = None):
    if replaced_by is None:
        replaced_by = replaced_decision_map(db, space_id, objective_id)
    rows = db.scalars(select(OrganizationDecision).where(
        OrganizationDecision.space_id == space_id,
        OrganizationDecision.objective_id == objective_id,
        OrganizationDecision.objective_version == objective_version,
        OrganizationDecision.kind.in_(["principle", "supersede"]),
    ).order_by(OrganizationDecision.created_at.desc(), OrganizationDecision.id.desc()))
    for item in rows:
        if item.id not in replaced_by:
            return decision_output(item, replaced_by)
    return None


def active_decisions_for_context(db, space_id: str, objective_id: str, objective_version: int, *, limit: int = 10) -> list[dict]:
    replaced_by = replaced_decision_map(db, space_id, objective_id)
    rows = db.scalars(select(OrganizationDecision).where(
        OrganizationDecision.space_id == space_id,
        OrganizationDecision.objective_id == objective_id,
        OrganizationDecision.objective_version == objective_version,
        OrganizationDecision.kind.notin_(["conflict", "withdraw"]),
    ).order_by(OrganizationDecision.created_at.desc(), OrganizationDecision.id.desc()))
    result = []
    for item in rows:
        if item.kind in {"principle", "supersede"} and item.id in replaced_by:
            continue
        result.append({
            "id": item.id,
            "kind": item.kind,
            "status": "active" if item.kind in {"principle", "supersede"} else item.kind,
            "note": item.note[:1500],
            "created_by": item.created_by,
            "sources": loads_json(item.sources_json, []),
        })
        if len(result) >= limit:
            break
    return result


def current(db, actor, minimum="viewer"):
    actor = load_delegated_actor(db, str(actor.space_id), actor.actor_id)
    if ROLE_RANK.get(actor.space_role, 0) < ROLE_RANK[minimum]:
        fail("ORGANIZATION_FORBIDDEN", "当前角色不能执行这项操作。", 403)
    return actor


def projects(db, actor, ids, action="project.read"):
    ids = sorted(set(ids))
    for project_id in ids:
        require_project_access(db, actor, project_id, action)
    return ids


def entity(db, actor, kind, identifier, action="project.read"):
    current(db, actor)
    row = db.scalar(select(ENTITIES[kind]).where(ENTITIES[kind].space_id == actor.space_id,
        ENTITIES[kind].id == identifier).execution_options(populate_existing=True))
    if row is None:
        fail("ORGANIZATION_NOT_FOUND", "这项组织记录不可访问。", 404)
    projects(db, actor, loads_json(row.project_ids_json, []), action)
    return row


def output(row):
    result = {c.name: getattr(row, c.name) for c in row.__table__.columns}
    result.pop("authorization_json", None)
    for name in ("project_ids", "criteria", "sources"):
        if name + "_json" in result:
            result[name] = loads_json(result.pop(name + "_json"), [])
    return result


def assignment_authorization(db, actor, responsibility):
    actor = current(db, actor, "operator")
    return {"membership": actor.space_membership.id, "role": actor.space_role,
        "projects": [_epoch(require_project_access(db, actor, pid, "project.read"), "project.read")
            for pid in sorted(loads_json(responsibility.project_ids_json, []))]}


def responsibility_output(db, row):
    result = output(row)
    assignments = db.scalars(select(OrganizationAssignment).where(
        OrganizationAssignment.space_id == row.space_id,
        OrganizationAssignment.responsibility_id == row.id,
        OrganizationAssignment.state.in_(["active", "pending"]),
    ).order_by(OrganizationAssignment.created_at.desc(), OrganizationAssignment.id.desc()))
    result["assignments"] = [output(item) for item in assignments
        if item.state == "active" or (row.state == "active" and item.responsibility_version == row.version)]
    return result


def objective_output(db, row):
    result = output(row)
    if row.state != "achieved":
        return result
    decision = db.scalar(select(OrganizationDecision).where(OrganizationDecision.space_id == row.space_id,
        OrganizationDecision.objective_id == row.id, OrganizationDecision.kind == "accept")
        .order_by(OrganizationDecision.created_at.desc()).limit(1))
    valid = bool(decision and decision.objective_version == row.content_version)
    for source in loads_json(decision.sources_json, []) if decision else []:
        head = db.scalar(select(WorkTaskHead).where(WorkTaskHead.space_id == row.space_id,
            WorkTaskHead.task_head_id == source["task_head_id"]).execution_options(populate_existing=True))
        valid = valid and head is not None and head.review_state == "accepted" and head.version == source["version"] \
            and head.projection_revision == source["projection_revision"] and head.current_run_id == source["run_id"]
    if not valid:
        result["state"], result["evidence_changed"] = "needs_review", True
    return result


def snapshot(db, actor, kind, row):
    db.add(OrganizationRevision(space_id=actor.space_id, entity_kind=kind, entity_id=row.id,
        version=row.version, content_json=dumps_json(jsonable_encoder(output(row))), created_by=actor.actor_id))


def cas(db, row, version):
    if version < 1:
        fail("ORGANIZATION_VERSION_CONFLICT", "记录已改变，请刷新后重新确认。")
    model = type(row)
    result = db.execute(update(model).where(model.space_id == row.space_id,
        model.id == row.id, model.version == version).values(version=version + 1),
        execution_options={"synchronize_session": False})
    if result.rowcount != 1:
        fail("ORGANIZATION_VERSION_CONFLICT", "记录已被其他成员修改，请刷新后重新确认。")
    db.refresh(row)


def mutation(db, actor, payload, operation, execute):
    """Serialize a Space's writes; receipts are scoped to the actual operator."""
    current(db, actor, "operator")
    db.execute(update(Space).where(Space.space_id == actor.space_id).values(name=Space.name))
    key = "organization:" + sha256((actor.actor_id + ":" + payload.request_key).encode()).hexdigest()
    digest = sha256(dumps_json(payload.model_dump()).encode()).hexdigest()
    receipt = db.scalar(select(WorkMutationReceipt).where(WorkMutationReceipt.space_id == actor.space_id,
        WorkMutationReceipt.mutation_id == key))
    if receipt:
        if receipt.operation != operation or receipt.request_sha256 != digest:
            fail("ORGANIZATION_REQUEST_CONFLICT", "这个请求编号已用于其他操作。")
        if receipt.http_status >= 400:
            raise HTTPException(receipt.http_status, detail=loads_json(receipt.response_json, {}))
        return loads_json(receipt.response_json, {})
    try:
        if operation.startswith("organization.decision:"):
            # A rejected adoption must not retain earlier link mutations. Keep
            # this savepoint local to decisions; WorkGraph owns its transactions.
            with db.begin_nested():
                value = jsonable_encoder(execute())
        else:
            value = jsonable_encoder(execute())
    except HTTPException as error:
        if not (operation.startswith("organization.decision:") and isinstance(error.detail, dict)
                and error.detail.get("code") == "ORGANIZATION_VERSION_CONFLICT"):
            raise
        row = entity(db, actor, "objective", operation.split(":", 1)[1], "work.review")
        conflict = OrganizationDecision(space_id=actor.space_id, objective_id=row.id, objective_version=row.content_version,
            kind="conflict", note=payload.note, sources_json=dumps_json([{"requested_kind": payload.kind,
                "expected_version": payload.expected_version, "current_version": row.version}]), created_by=actor.actor_id)
        db.add(conflict); db.flush()
        detail = {**error.detail, "conflict_id": conflict.id}
        body = dumps_json(detail)
        db.add(WorkMutationReceipt(space_id=actor.space_id, mutation_id=key, actor_class="user", actor_id=actor.actor_id,
            operation=operation, request_sha256=digest, response_json=body, response_bytes=len(body.encode()),
            http_status=409, target_type="organization", target_id=row.id, target_version=row.version))
        write_event(db, space_id=actor.space_id, actor_type="user", actor_id=actor.actor_id,
            source_type="organization", source_id=row.id, event_type="organization.decision.conflict",
            payload={"version": row.version, "conflict_id": conflict.id})
        db.commit()
        raise HTTPException(409, detail=detail)
    body = dumps_json(value)
    db.add(WorkMutationReceipt(space_id=actor.space_id, mutation_id=key, actor_class="user", actor_id=actor.actor_id,
        operation=operation, request_sha256=digest, response_json=body, response_bytes=len(body.encode()),
        http_status=200, target_type="organization", target_id=value.get("id", actor.space_id), target_version=value.get("version", 1)))
    write_event(db, space_id=actor.space_id, actor_type="user", actor_id=actor.actor_id,
        source_type="organization", source_id=value.get("id", actor.space_id), event_type=operation,
        payload={"version": value.get("version", 1)})
    db.commit()
    return value


@router.get("", dependencies=[Depends(enabled)])
def overview(db: DbSession, actor: Actor = Depends(require_min_role("viewer"))):
    actor = current(db, actor)
    config = db.get(OrganizationSettings, actor.space_id)
    result = {"settings": output(config) if config else {"space_id": actor.space_id, "version": 0, "state": "paused",
        "purpose": "", "max_attempts": 100, "max_concurrency": 4}, "objectives": [], "responsibilities": []}
    # Compute actor's readable project IDs once per request (live grant + expiry check).
    existing_projects = {
        row.project_id: row
        for row in db.scalars(select(WorkProject).where(WorkProject.space_id == actor.space_id))
    }
    allowed_projects = set(visible_project_ids(db, actor, "project.read")) & set(existing_projects.keys())

    objective_rows = [
        row for row in db.scalars(select(OrganizationObjective).where(
            OrganizationObjective.space_id == actor.space_id
        ).order_by(OrganizationObjective.created_at.desc(), OrganizationObjective.id).limit(200))
        if (pids := loads_json(row.project_ids_json, [])) and set(pids) <= allowed_projects
    ]
    # Batch-check achieved objectives' latest accept decisions & referenced task heads.
    achieved_ids = [row.id for row in objective_rows if row.state == "achieved"]
    latest_accept_by_obj: dict[str, OrganizationDecision] = {}
    referenced_heads: dict[str, WorkTaskHead] = {}
    if achieved_ids:
        for dec in db.scalars(select(OrganizationDecision).where(
            OrganizationDecision.space_id == actor.space_id,
            OrganizationDecision.objective_id.in_(achieved_ids),
            OrganizationDecision.kind == "accept",
        ).order_by(OrganizationDecision.created_at.desc(), OrganizationDecision.id.desc())):
            if dec.objective_id not in latest_accept_by_obj:
                latest_accept_by_obj[dec.objective_id] = dec
        head_ids = {
            src["task_head_id"]
            for dec in latest_accept_by_obj.values()
            for src in loads_json(dec.sources_json, [])
            if isinstance(src, dict) and src.get("task_head_id")
        }
        if head_ids:
            referenced_heads = {
                head.task_head_id: head
                for head in db.scalars(select(WorkTaskHead).where(
                    WorkTaskHead.space_id == actor.space_id,
                    WorkTaskHead.task_head_id.in_(head_ids),
                ))
            }
    for row in objective_rows:
        value = output(row)
        if row.state == "achieved":
            dec = latest_accept_by_obj.get(row.id)
            valid = bool(dec and dec.objective_version == row.content_version)
            for source in loads_json(dec.sources_json, []) if dec else []:
                head = referenced_heads.get(source["task_head_id"])
                valid = (
                    valid
                    and head is not None
                    and head.review_state == "accepted"
                    and head.version == source["version"]
                    and head.projection_revision == source["projection_revision"]
                    and head.current_run_id == source["run_id"]
                )
            if not valid:
                value["state"], value["evidence_changed"] = "needs_review", True
        result["objectives"].append(value)

    resp_rows = [
        row for row in db.scalars(select(OrganizationResponsibility).where(
            OrganizationResponsibility.space_id == actor.space_id
        ).order_by(OrganizationResponsibility.created_at.desc(), OrganizationResponsibility.id).limit(200))
        if (pids := loads_json(row.project_ids_json, [])) and set(pids) <= allowed_projects
    ]
    assignments_by_resp: dict[str, list[OrganizationAssignment]] = {}
    if resp_rows:
        resp_ids = [row.id for row in resp_rows]
        for assignment in db.scalars(select(OrganizationAssignment).where(
            OrganizationAssignment.space_id == actor.space_id,
            OrganizationAssignment.responsibility_id.in_(resp_ids),
            OrganizationAssignment.state.in_(["active", "pending"]),
        ).order_by(OrganizationAssignment.created_at.desc(), OrganizationAssignment.id.desc())):
            assignments_by_resp.setdefault(assignment.responsibility_id, []).append(assignment)
    for row in resp_rows:
        value = output(row)
        value["assignments"] = [
            output(item)
            for item in assignments_by_resp.get(row.id, ())
            if item.state == "active" or (row.state == "active" and item.responsibility_version == row.version)
        ]
        result["responsibilities"].append(value)

    # Membership is team metadata; no private companion or session material is read.
    result["members"] = [{"user_id": user.id, "label": user.email, "role": membership.role} for membership, user in db.execute(
        select(SpaceMembership, User).join(User, User.id == SpaceMembership.user_id).where(
            SpaceMembership.space_id == actor.space_id, User.is_active.is_(True)).limit(200))]
    result["projects"] = [
        {"project_id": proj.project_id, "name": proj.name}
        for proj in sorted(
            (existing_projects[pid] for pid in allowed_projects if existing_projects[pid].archived_at is None),
            key=lambda p: p.name,
        )[:500]
    ]
    return result


@router.put("", dependencies=[Depends(enabled)])
def configure(payload: SettingsIn, db: DbSession, actor: Actor = Depends(require_min_role("admin"))):
    current(db, actor, "admin")
    def execute():
        row = db.get(OrganizationSettings, actor.space_id)
        if row is None:
            if payload.expected_version != 0:
                fail("ORGANIZATION_VERSION_CONFLICT", "请刷新组织设置。")
            row = OrganizationSettings(space_id=actor.space_id, version=1)
            db.add(row)
        else:
            changed = db.execute(update(OrganizationSettings).where(OrganizationSettings.space_id == actor.space_id,
                OrganizationSettings.version == payload.expected_version).values(version=payload.expected_version + 1),
                execution_options={"synchronize_session": False})
            if changed.rowcount != 1:
                fail("ORGANIZATION_VERSION_CONFLICT", "组织设置已改变，请刷新。")
            db.refresh(row)
        for key in ("state", "purpose", "max_attempts", "max_concurrency"):
            setattr(row, key, getattr(payload, key))
        db.flush()
        return output(row)
    return mutation(db, actor, payload, "organization.configure", execute)


def save_content(db, actor, kind, identifier, payload):
    current(db, actor, "admin" if kind == "responsibility" else "operator")
    ids = projects(db, actor, payload.project_ids, "work.create")
    row = entity(db, actor, kind, identifier, "work.create") if identifier else None
    def execute():
        nonlocal row
        if row:
            cas(db, row, payload.expected_version)
            if not set(loads_json(row.project_ids_json, [])) <= set(ids):
                fail("ORGANIZATION_SCOPE_CHANGE", "已有来源范围需要保留；请归档后建立新的目标或职责。")
            semantic_change = row.description != payload.description or set(loads_json(row.project_ids_json, [])) != set(ids)
            if kind == "objective":
                semantic_change = semantic_change or loads_json(row.criteria_json, []) != payload.criteria
            if semantic_change:
                row.content_version += 1
        else:
            if payload.expected_version:
                fail("ORGANIZATION_VERSION_CONFLICT", "请重新创建记录。")
            if db.scalar(select(func.count()).select_from(ENTITIES[kind]).where(ENTITIES[kind].space_id == actor.space_id)) >= 200:
                fail("ORGANIZATION_LIMIT", "当前组织已达到记录数量上限。")
            row = ENTITIES[kind](space_id=actor.space_id, created_by=actor.actor_id, version=1)
            db.add(row)
        row.title, row.description = payload.title, payload.description
        row.state = payload.state if payload.state is not None else (row.state or "active")
        row.project_ids_json = dumps_json(ids)
        if kind == "objective":
            row.criteria_json, row.priority = dumps_json(payload.criteria), payload.priority
            row.max_attempts, row.max_repairs = payload.max_attempts, payload.max_repairs
        db.flush()
        snapshot(db, actor, kind, row)
        return output(row)
    return mutation(db, actor, payload, "organization." + kind + ".save:" + (identifier or "new"), execute)


@router.post("/objectives", dependencies=[Depends(enabled)])
def create_objective(payload: ObjectiveIn, db: DbSession, actor: Actor = Depends(require_min_role("operator"))):
    return save_content(db, actor, "objective", None, payload)


@router.put("/objectives/{identifier}", dependencies=[Depends(enabled)])
def update_objective(identifier: str, payload: ObjectiveIn, db: DbSession, actor: Actor = Depends(require_min_role("operator"))):
    return save_content(db, actor, "objective", identifier, payload)


@router.post("/responsibilities", dependencies=[Depends(enabled)])
def create_responsibility(payload: ResponsibilityIn, db: DbSession, actor: Actor = Depends(require_min_role("admin"))):
    return save_content(db, actor, "responsibility", None, payload)


@router.put("/responsibilities/{identifier}", dependencies=[Depends(enabled)])
def update_responsibility(identifier: str, payload: ResponsibilityIn, db: DbSession, actor: Actor = Depends(require_min_role("admin"))):
    return save_content(db, actor, "responsibility", identifier, payload)


@router.post("/responsibilities/{identifier}/assignments", dependencies=[Depends(enabled)])
def assign(identifier: str, payload: AssignmentIn, db: DbSession, actor: Actor = Depends(require_min_role("admin"))):
    row = entity(db, actor, "responsibility", identifier, "work.create")
    target = load_delegated_actor(db, actor.space_id, payload.user_id)
    projects(db, target, loads_json(row.project_ids_json, []))
    if payload.profile_id:
        profile = db.scalar(select(AgentProfile).where(AgentProfile.space_id == actor.space_id, AgentProfile.profile_id == payload.profile_id))
        if profile is None or (profile.owner_type == "user" and profile.owner_user_id != payload.user_id):
            fail("ORGANIZATION_PROFILE_UNAVAILABLE", "所选执行配置未向负责人开放。", 403)
    def execute():
        cas(db, row, payload.expected_version)
        target = load_delegated_actor(db, actor.space_id, payload.user_id)
        authorization = assignment_authorization(db, target, row)
        db.execute(update(OrganizationAssignment).where(OrganizationAssignment.space_id == actor.space_id,
            OrganizationAssignment.responsibility_id == identifier, OrganizationAssignment.state == "pending").values(state="ended"))
        item = OrganizationAssignment(space_id=actor.space_id, responsibility_id=identifier, user_id=payload.user_id,
            profile_id=payload.profile_id, checkpoint=payload.checkpoint, responsibility_version=row.version,
            authorization_json=dumps_json(authorization), state="pending", created_by=actor.actor_id)
        db.add(item); db.flush(); snapshot(db, actor, "responsibility", row)
        emit_organization_notifications(
            db,
            space_id=actor.space_id,
            source_type="organization_responsibility",
            source_id=row.id,
            transition_key="org:handoff:proposed:" + item.id,
            notification_type="organization_handoff",
            title=f"职责交接待确认：{row.title}",
            body="有新的职责交接等待你的确认，请打开组织协作查看交接说明。",
            severity="warning",
            recipient_user_ids=[payload.user_id],
        )
        return {**output(item), "version": row.version}
    return mutation(db, actor, payload, "organization.assign:" + identifier, execute)


@router.post("/assignments/{identifier}/accept", dependencies=[Depends(enabled)])
def accept_assignment(identifier: str, payload: AcceptAssignmentIn, db: DbSession, actor: Actor = Depends(require_min_role("operator"))):
    item = db.scalar(select(OrganizationAssignment).where(OrganizationAssignment.space_id == actor.space_id, OrganizationAssignment.id == identifier))
    if item is None or item.user_id != actor.actor_id:
        fail("ORGANIZATION_ASSIGNMENT_UNAVAILABLE", "这项交接不属于当前成员。", 404)
    row = entity(db, actor, "responsibility", item.responsibility_id)
    def execute():
        if item.state != "pending" or item.responsibility_version != row.version or row.state != "active":
            fail("ORGANIZATION_HANDOFF_CHANGED", "职责或交接已改变，请重新确认。")
        if assignment_authorization(db, actor, row) != loads_json(item.authorization_json, {}):
            fail("ORGANIZATION_HANDOFF_CHANGED", "接手权限已改变，请重新安排交接。", 403)
        cas(db, row, payload.expected_version)
        db.execute(update(OrganizationAssignment).where(OrganizationAssignment.space_id == actor.space_id,
            OrganizationAssignment.responsibility_id == row.id, OrganizationAssignment.state == "active").values(state="ended"))
        item.state = "active"
        snapshot(db, actor, "responsibility", row)
        emit_organization_notifications(
            db,
            space_id=actor.space_id,
            source_type="organization_responsibility",
            source_id=row.id,
            transition_key="org:handoff:accepted:" + item.id,
            notification_type="organization_handoff",
            title=f"职责已完成接手：{row.title}",
            body="成员已确认接手这项职责，请打开组织协作查看最新负责人。",
            severity="info",
            exclude_user_id=actor.actor_id,
        )
        return {**output(item), "version": row.version}
    return mutation(db, actor, payload, "organization.assignment.accept:" + identifier, execute)


@router.get("/objectives/{identifier}", dependencies=[Depends(enabled)])
def detail(identifier: str, db: DbSession, actor: Actor = Depends(require_min_role("viewer"))):
    row = entity(db, actor, "objective", identifier)
    links = []
    responsibilities = {}
    project_ids = loads_json(row.project_ids_json, [])
    work_links = list(db.scalars(select(OrganizationWorkLink).where(
        OrganizationWorkLink.space_id == actor.space_id,
        OrganizationWorkLink.objective_id == identifier,
    ).order_by(OrganizationWorkLink.created_at, OrganizationWorkLink.id).limit(200)))

    heads_by_id: dict[str, WorkTaskHead] = {}
    revisions_by_id: dict[str, WorkTaskRevision] = {}
    runs_by_id: dict[str, WorkRun] = {}
    evidence_by_head_run: dict[tuple[str, str], list[dict]] = {}
    if work_links:
        link_head_ids = [item.task_head_id for item in work_links]
        heads_by_id = {
            h.task_head_id: h
            for h in db.scalars(select(WorkTaskHead).where(
                WorkTaskHead.space_id == actor.space_id,
                WorkTaskHead.task_head_id.in_(link_head_ids),
            ))
        }
        rev_ids = [h.current_task_revision_id for h in heads_by_id.values() if h.current_task_revision_id]
        if rev_ids:
            revisions_by_id = {
                r.task_revision_id: r
                for r in db.scalars(select(WorkTaskRevision).where(WorkTaskRevision.task_revision_id.in_(rev_ids)))
            }
        run_ids = [h.current_run_id for h in heads_by_id.values() if h.current_run_id]
        if run_ids:
            runs_by_id = {
                r.run_id: r
                for r in db.scalars(select(WorkRun).where(
                    WorkRun.space_id == actor.space_id,
                    WorkRun.run_id.in_(run_ids),
                ))
            }
            for ev in db.scalars(select(WorkArtifactEvidence).where(
                WorkArtifactEvidence.space_id == actor.space_id,
                WorkArtifactEvidence.task_head_id.in_(link_head_ids),
                WorkArtifactEvidence.run_id.in_(run_ids),
            ).order_by(WorkArtifactEvidence.created_at.desc(), WorkArtifactEvidence.artifact_evidence_id.desc())):
                bucket = evidence_by_head_run.setdefault((ev.task_head_id, ev.run_id), [])
                if len(bucket) < 6:
                    bucket.append({"id": ev.artifact_evidence_id, "kind": ev.content_kind, "captured_at": ev.captured_at})

    from app.organization_runtime import work_guard
    for link in work_links:
        head = heads_by_id.get(link.task_head_id)
        if head is None or head.project_id not in project_ids:
            continue
        # project_ids were already verified for project.read by entity(db, actor, "objective", identifier).
        blocked_reason = None
        try:
            work_guard(db, actor.space_id, head.task_head_id)
        except HTTPException as error:
            blocked_reason = error.detail.get("code", "ORGANIZATION_UNAVAILABLE") if isinstance(error.detail, dict) else "ORGANIZATION_UNAVAILABLE"
        revision = revisions_by_id.get(head.current_task_revision_id) if head.current_task_revision_id else None
        links.append({**output(link), "title": revision.canonical_title if revision else None,
            "execution_state": head.execution_state, "review_state": head.review_state,
            "project_id": head.project_id, "current_run_id": head.current_run_id, "task_version": head.version,
            "projection_revision": head.projection_revision, "blocked_reason": blocked_reason})
        if link.superseded_by is not None or link.objective_version != row.content_version:
            continue
        if link.responsibility_id not in responsibilities:
            try:
                responsibility = entity(db, actor, "responsibility", link.responsibility_id)
                responsibilities[link.responsibility_id] = responsibility_output(db, responsibility)
            except HTTPException:
                responsibilities[link.responsibility_id] = None
        run = runs_by_id.get(head.current_run_id) if head.current_run_id else None
        if run and (run.space_id, run.task_head_id, run.task_revision_id) == (
                actor.space_id, head.task_head_id, head.current_task_revision_id):
            links[-1]["evidence"] = evidence_by_head_run.get((head.task_head_id, run.run_id), [])
    candidates = [
        {"task_head_id": head.task_head_id, "title": revision.canonical_title, "project_id": head.project_id}
        for head, revision in db.execute(select(WorkTaskHead, WorkTaskRevision).join(WorkTaskRevision,
            WorkTaskRevision.task_revision_id == WorkTaskHead.current_task_revision_id).where(
            WorkTaskHead.space_id == actor.space_id, WorkTaskHead.project_id.in_(project_ids),
            WorkTaskHead.lifecycle_state == "active").order_by(WorkTaskHead.updated_at.desc()).limit(100))
    ]
    attention = [{"task_head_id": signal.task_head_id, "reason": signal.note} for signal in db.scalars(select(OrganizationSignal).where(
        OrganizationSignal.space_id == actor.space_id, OrganizationSignal.objective_id == identifier,
        OrganizationSignal.state == "attention", OrganizationSignal.task_head_id.in_([link["task_head_id"] for link in links])).limit(100))] if links else []
    decision_query = select(OrganizationDecision).where(OrganizationDecision.space_id == actor.space_id,
        OrganizationDecision.objective_id == identifier).order_by(OrganizationDecision.created_at.desc(), OrganizationDecision.id.desc())
    replaced_by = replaced_decision_map(db, actor.space_id, identifier)
    # Query the current active formal decision independently from the recent activity window.
    decision = active_formal_decision(db, actor.space_id, identifier, row.content_version, replaced_by)
    return {**objective_output(db, row), "work": links, "available_work": candidates, "attention": attention,
        "decisions": [decision_output(item, replaced_by) for item in db.scalars(decision_query.limit(100))],
        "handoff": {"decision": decision,
            "responsibilities": [item for item in responsibilities.values() if item is not None]}}


@router.post("/objectives/{identifier}/work", dependencies=[Depends(enabled)])
def link_work(identifier: str, payload: WorkLinkIn, db: DbSession, actor: Actor = Depends(require_min_role("operator"))):
    row = entity(db, actor, "objective", identifier)
    responsibility = entity(db, actor, "responsibility", payload.responsibility_id)
    head = db.scalar(select(WorkTaskHead).where(WorkTaskHead.space_id == actor.space_id, WorkTaskHead.task_head_id == payload.task_head_id))
    if head is None:
        fail("ORGANIZATION_WORK_UNAVAILABLE", "无法访问所选工作。", 404)
    require_project_access(db, actor, head.project_id, "work.create")
    if head.project_id not in set(loads_json(row.project_ids_json, [])) & set(loads_json(responsibility.project_ids_json, [])):
        fail("ORGANIZATION_WORK_SCOPE", "工作不在目标和职责共同范围内。", 403)
    def execute():
        cas(db, row, payload.expected_version)
        previous = db.scalar(select(OrganizationWorkLink).where(OrganizationWorkLink.space_id == actor.space_id,
            OrganizationWorkLink.task_head_id == head.task_head_id))
        if previous:
            fail("ORGANIZATION_WORK_LINKED", "这项工作已关联组织目标。")
        link = OrganizationWorkLink(space_id=actor.space_id, objective_id=row.id, objective_version=row.content_version,
            responsibility_id=responsibility.id, responsibility_version=responsibility.version,
            task_head_id=head.task_head_id, trigger_key="manual:" + head.task_head_id, created_by=actor.actor_id)
        db.add(link); db.flush(); snapshot(db, actor, "objective", row)
        return {**output(link), "version": row.version}
    return mutation(db, actor, payload, "organization.work.link:" + identifier, execute)


@router.post("/objectives/{identifier}/decisions", dependencies=[Depends(enabled)])
def decide(identifier: str, payload: DecisionIn, db: DbSession, actor: Actor = Depends(require_min_role("operator"))):
    row = entity(db, actor, "objective", identifier, "work.review")
    def execute():
        sources, heads = [], {}
        entity(db, actor, "objective", identifier, "work.review")
        if row.version != payload.expected_version:
            fail("ORGANIZATION_VERSION_CONFLICT", "记录已被其他成员修改，请刷新后重新确认。")
        for head_id in sorted(set(payload.task_head_ids)):
            head = db.scalar(select(WorkTaskHead).where(WorkTaskHead.space_id == actor.space_id,
                WorkTaskHead.task_head_id == head_id).with_for_update().execution_options(populate_existing=True))
            if head is None or head.project_id not in loads_json(row.project_ids_json, []):
                fail("ORGANIZATION_DECISION_SOURCE", "决定引用的工作不在目标范围内。", 403)
            require_project_access(db, actor, head.project_id, "work.review")
            heads[head_id] = head
            sources.append({"task_head_id": head_id, "version": head.version, "projection_revision": head.projection_revision,
                "run_id": head.current_run_id})
        if payload.kind in {"accept", "adopt", "rework"} and sorted([v.model_dump() for v in payload.observed_work], key=lambda x: x["task_head_id"]) != sources:
            fail("ORGANIZATION_EVIDENCE_CHANGED", "工作证据已改变，请重新查看后验收。")
        if payload.kind == "adopt":
            if not sources:
                fail("ORGANIZATION_ACCEPTANCE_MISSING", "请选择需要重新验证的工作。")
            for source in sources:
                link = db.scalar(select(OrganizationWorkLink).where(OrganizationWorkLink.space_id == actor.space_id,
                    OrganizationWorkLink.objective_id == identifier, OrganizationWorkLink.task_head_id == source["task_head_id"]))
                if link is None or heads[source["task_head_id"]].review_state != "accepted":
                    fail("ORGANIZATION_ACCEPTANCE_MISSING", "只有已验收的关联工作可以重新采用。")
                link.objective_version = row.content_version
        if payload.kind == "accept":
            links = list(db.scalars(select(OrganizationWorkLink).where(OrganizationWorkLink.space_id == actor.space_id,
                OrganizationWorkLink.objective_id == identifier, OrganizationWorkLink.superseded_by.is_(None))))
            if not links or {l.task_head_id for l in links} != set(payload.task_head_ids):
                fail("ORGANIZATION_ACCEPTANCE_MISSING", "请先验收全部关联工作。")
            for link in links:
                head = heads[link.task_head_id]
                if head.review_state != "accepted" or link.objective_version != row.content_version:
                    fail("ORGANIZATION_ACCEPTANCE_STALE", "部分工作尚未验收，或依据的目标已经改变。")
        if payload.kind in {"supersede", "withdraw"}:
            if not payload.target_decision_id:
                fail("ORGANIZATION_DECISION_TARGET", "请选择需要替代或撤回的正式决定。", 422)
            target = db.scalar(select(OrganizationDecision).where(
                OrganizationDecision.space_id == actor.space_id,
                OrganizationDecision.objective_id == row.id,
                OrganizationDecision.id == payload.target_decision_id,
            ))
            if target is None:
                fail("ORGANIZATION_DECISION_TARGET", "未找到目标正式决定。", 404)
            if target.kind not in {"principle", "supersede"}:
                fail("ORGANIZATION_DECISION_TARGET", "只能替代或撤回正式决定。", 409)
            if target.objective_version != row.content_version:
                fail("ORGANIZATION_DECISION_STALE", "只能替代或撤回当前目标版本下的正式决定。", 409)
            if target.id in replaced_decision_map(db, actor.space_id, row.id):
                fail("ORGANIZATION_DECISION_ALREADY_REPLACED", "这条正式决定已被替代或撤回，请刷新后查看最新决定。", 409)
            sources = [{"target_decision_id": target.id, "relation": payload.kind}, *sources]
        elif payload.target_decision_id is not None:
            fail("ORGANIZATION_DECISION_TARGET", "只有替代或撤回操作可以指定目标决定。", 422)
        based_on = row.content_version
        cas(db, row, payload.expected_version)
        if payload.kind in {"accept", "rework"}:
            row.state = "achieved" if payload.kind == "accept" else "active"
        decision = OrganizationDecision(space_id=actor.space_id, objective_id=row.id, objective_version=based_on,
            kind=payload.kind, note=payload.note, sources_json=dumps_json(sources), created_by=actor.actor_id)
        db.add(decision); db.flush(); snapshot(db, actor, "objective", row)
        if payload.kind == "rework":
            for head_id in heads:
                link = db.scalar(select(OrganizationWorkLink).where(OrganizationWorkLink.space_id == actor.space_id,
                    OrganizationWorkLink.objective_id == identifier, OrganizationWorkLink.task_head_id == head_id,
                    OrganizationWorkLink.mandate_id.is_not(None), OrganizationWorkLink.superseded_by.is_(None)))
                if link:
                    db.add(OrganizationSignal(space_id=actor.space_id, objective_id=identifier,
                        source_key="feedback:" + decision.id + ":" + head_id, source_version=heads[head_id].version,
                        task_head_id=head_id, state="feedback", note=payload.note, created_by=actor.actor_id))
        notification_specs = {
            "principle": ("organization_decision", f"共同目标记录了新正式决定：{row.title}", "请打开组织协作查看最新正式决定。", "info"),
            "supersede": ("organization_decision", f"共同目标的正式决定已替代：{row.title}", "原正式决定已被替代，请打开组织协作核对最新决定。", "warning"),
            "withdraw": ("organization_decision", f"共同目标的正式决定已撤回：{row.title}", "一条正式决定已被撤回，请打开组织协作查看当前状态。", "warning"),
            "rework": ("organization_attention", f"共同目标需要返工：{row.title}", "成员提交了返工要求，请打开组织协作跟进处理。", "warning"),
            "accept": ("organization_decision", f"共同目标已验收达成：{row.title}", "共同目标已完成验收确认，请打开组织协作查看结果。", "info"),
        }
        if payload.kind in notification_specs:
            notif_type, notif_title, notif_body, notif_severity = notification_specs[payload.kind]
            emit_organization_notifications(
                db,
                space_id=actor.space_id,
                source_type="organization_objective",
                source_id=row.id,
                transition_key=f"org:decision:{payload.kind}:{decision.id}",
                notification_type=notif_type,
                title=notif_title,
                body=notif_body,
                severity=notif_severity,
                exclude_user_id=actor.actor_id,
            )
        replaced_by = replaced_decision_map(db, actor.space_id, row.id)
        return {**decision_output(decision, replaced_by), "version": row.version, "state": row.state}
    return mutation(db, actor, payload, "organization.decision:" + identifier, execute)
