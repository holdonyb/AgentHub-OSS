from __future__ import annotations

from app.core.resource_access import (
    require_work_resource_access,
    require_worker_access,
    visible_project_ids,
    visible_worker_ids,
)
from app.models import AgentGrant

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.agent_pool_service import (
    AgentPoolService,
    AgentPoolServiceError,
    assignment_payload,
)
from app.core.deps import ROLE_RANK, Actor, DbSession, require_min_role
from app.orchestration_service import (
    AcquireWorkStepLeaseCommand,
    DispatchWorkRunCommand,
    OrchestrationServiceError,
    ReassignWorkStepLeaseCommand,
    RevokeWorkStepLeaseCommand,
    StartWorkRunControlCommand,
    UpdateWorkRunBudgetCommand,
    UpdateWorkRunControlCommand,
    WorkStepLeaseService,
)


router = APIRouter(prefix="/api/orchestration/v1", tags=["orchestration-v1"])

AgentRole = Literal["planner", "implementer", "verifier", "reviewer"]
Provider = Annotated[
    str, Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9._:-]{0,63}$")
]
ProfileStatus = Literal["ready", "paused", "offline", "disabled"]
AuthorityCeiling = Literal[
    "read_workspace", "write_workspace", "elevated", "external_publish"
]
ProjectCapability = Literal[
    "work.create", "work.dispatch", "work.review", "agent.use", "project.manage"
]


class OrchestrationStrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class WorkerSelectorIn(OrchestrationStrictModel):
    worker_ids: list[str] = Field(default_factory=list, max_length=256)

    @field_validator("worker_ids")
    @classmethod
    def validate_worker_ids(cls, value: list[str]) -> list[str]:
        if any(not item or len(item.encode("utf-8")) > 160 for item in value):
            raise ValueError("worker selector contains an invalid worker id")
        if len(set(value)) != len(value):
            raise ValueError("worker selector contains duplicate worker ids")
        return value


class ModelPolicyIn(OrchestrationStrictModel):
    default_model: str | None = Field(default=None, min_length=1, max_length=160)
    role_models: dict[str, str] = Field(default_factory=dict, max_length=4)
    fallback_models: list[str] = Field(default_factory=list, max_length=16)

    @field_validator("role_models")
    @classmethod
    def validate_role_models(cls, value: dict[str, str]) -> dict[str, str]:
        allowed = {"planner", "implementer", "verifier", "reviewer"}
        if not set(value).issubset(allowed):
            raise ValueError("model policy contains an unsupported role")
        return value

    @field_validator("default_model", "fallback_models")
    @classmethod
    def validate_model_ids(cls, value):
        values = value if isinstance(value, list) else [value]
        for item in values:
            if item is not None and (not isinstance(item, str) or not item.strip() or len(item.encode("utf-8")) > 160):
                raise ValueError("invalid model identifier")
        return value


class AgentProfileCreateIn(OrchestrationStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_version: Literal[0]
    display_name: str = Field(min_length=1, max_length=240)
    owner_type: Literal["space", "user"]
    provider: Provider
    worker_selector: WorkerSelectorIn
    capabilities: list[str] = Field(min_length=1, max_length=128)
    allowed_roles: list[AgentRole] = Field(min_length=1, max_length=16)
    max_concurrency: int = Field(ge=1, le=100)
    cost_priority: int = Field(ge=0, le=1000)
    status: ProfileStatus
    model_policy: ModelPolicyIn | None = None

    @field_validator("capabilities")
    @classmethod
    def validate_capabilities(cls, value: list[str]) -> list[str]:
        if any(not item or len(item.encode("utf-8")) > 120 for item in value):
            raise ValueError("invalid capability")
        if len(set(value)) != len(value):
            raise ValueError("duplicate capability")
        return value


class AgentProfileUpdateIn(OrchestrationStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_version: int = Field(ge=1)
    display_name: str = Field(min_length=1, max_length=240)
    status: ProfileStatus
    model_policy: ModelPolicyIn | None = None


class AgentGrantCreateIn(OrchestrationStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_version: Literal[0]
    project_id: str = Field(min_length=1, max_length=64)
    task_head_id: str | None = Field(default=None, min_length=1, max_length=64)
    allowed_roles: list[AgentRole] = Field(min_length=1, max_length=16)
    authority_ceiling: AuthorityCeiling
    expires_at: datetime | None = None


class RevokeGrantIn(OrchestrationStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_version: int = Field(ge=1)


class AgentGrantReauthorizeIn(RevokeGrantIn):
    allowed_roles: list[AgentRole] = Field(min_length=1, max_length=16)
    authority_ceiling: AuthorityCeiling
    expires_at: datetime | None = None


class ProjectGrantCreateIn(OrchestrationStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_version: Literal[0]
    user_id: str = Field(min_length=1, max_length=64)
    capabilities: list[ProjectCapability] = Field(min_length=1, max_length=5)


class AssignmentExplainIn(OrchestrationStrictModel):
    task_head_id: str | None = Field(default=None, min_length=1, max_length=64)
    role: AgentRole
    required_capabilities: list[str] = Field(default_factory=list, max_length=128)
    reachable_worker_ids: list[str] = Field(min_length=1, max_length=256)
    preferred_providers: list[Provider] = Field(default_factory=list, max_length=16)


class WorkStepLeaseAcquireIn(OrchestrationStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_version: int = Field(ge=1)
    attempt_number: int = Field(ge=1)
    profile_id: str = Field(min_length=1, max_length=64)
    worker_id: str = Field(min_length=1, max_length=160)
    runtime_id: str = Field(min_length=1, max_length=64)
    runtime_generation: int = Field(ge=1)
    role: AgentRole
    lease_ttl_seconds: int = Field(ge=1, le=86_400)
    handoff_id: str | None = Field(default=None, min_length=1, max_length=64)
    observed_handoff_sha256: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )


class WorkStepLeaseRevokeIn(OrchestrationStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=120)


class WorkStepLeaseReassignIn(OrchestrationStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_version: int = Field(ge=1)
    expected_step_version: int = Field(ge=1)
    profile_id: str = Field(min_length=1, max_length=64)
    worker_id: str = Field(min_length=1, max_length=160)
    runtime_id: str = Field(min_length=1, max_length=64)
    runtime_generation: int = Field(ge=1)
    role: AgentRole
    lease_ttl_seconds: int = Field(ge=1, le=86_400)
    handoff_id: str = Field(min_length=1, max_length=64)
    observed_handoff_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(min_length=1, max_length=120)


class WorkRunControlStartIn(OrchestrationStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_run_version: int = Field(ge=1)
    expected_version: Literal[0]
    max_attempts: int | None = Field(default=None, ge=1, le=1_000_000)
    max_cost_units: int | None = Field(
        default=None, ge=0, le=1_000_000_000_000_000
    )


class WorkRunBudgetMutationIn(OrchestrationStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_version: int = Field(ge=1)
    max_attempts: int = Field(ge=1, le=1_000_000)
    max_cost_units: int = Field(ge=0, le=1_000_000_000_000_000)
    reason: str = Field(min_length=1, max_length=120)


class WorkRunControlMutationIn(OrchestrationStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=120)


class WorkRunDispatchIn(OrchestrationStrictModel):
    mutation_id: str = Field(min_length=1, max_length=128)
    expected_run_version: int = Field(ge=1)
    expected_control_version: int = Field(ge=1)
    max_steps: int = Field(default=2, ge=1, le=32)
    lease_ttl_seconds: int = Field(default=300, ge=1, le=86_400)


_CONFLICT_CODES = {
    "AGENT_PROFILE_STALE_VERSION",
    "AGENT_GRANT_STALE_VERSION",
    "PROJECT_GRANT_STALE_VERSION",
    "AGENT_GRANT_ALREADY_EXISTS",
    "PROJECT_GRANT_ALREADY_EXISTS",
    "ORCHESTRATION_MUTATION_ID_REUSED",
    "STEP_LEASE_STALE_VERSION",
    "STEP_LEASE_STALE_LEASE_VERSION",
    "STEP_LEASE_ATTEMPT_EXISTS",
    "STEP_LEASE_NOT_ACTIVE",
    "STEP_LEASE_CAPACITY_EXHAUSTED",
    "STEP_LEASE_WORKSPACE_BUSY",
    "STEP_LEASE_PARALLEL_LIMIT",
    "STEP_LEASE_SERIAL_EXECUTION_REQUIRED",
    "STEP_LEASE_DEPENDENCIES_NOT_READY",
    "STEP_LEASE_WORKER_UNAVAILABLE",
    "ORCHESTRATION_RUN_CONTROL_EXISTS",
    "ORCHESTRATION_RUN_CONTROL_STALE_VERSION",
    "ORCHESTRATION_RUN_CONTROL_STATE_INVALID",
    "ORCHESTRATION_RUN_NOT_ACTIVE",
    "ORCHESTRATION_RUN_PAUSED",
    "ORCHESTRATION_RUN_STALE_VERSION",
    "ORCHESTRATION_RUN_DISPATCH_CONFLICT",
    "ORCHESTRATION_RUN_BUDGET_BELOW_RESERVED",
    "STEP_LEASE_BUDGET_EXCEEDED",
}
_NOT_FOUND_CODES = {
    "AGENT_PROFILE_NOT_FOUND",
    "AGENT_GRANT_NOT_FOUND",
    "PROJECT_NOT_FOUND",
    "WORK_NOT_FOUND",
    "PROJECT_GRANT_SUBJECT_NOT_FOUND",
    "STEP_LEASE_STEP_NOT_FOUND",
    "STEP_LEASE_NOT_FOUND",
    "ORCHESTRATION_RUN_NOT_FOUND",
    "ORCHESTRATION_RUN_CONTROL_NOT_FOUND",
}
_FORBIDDEN_CODES = {
    "AGENT_PROFILE_MANAGE_FORBIDDEN",
    "STEP_LEASE_AGENT_NOT_AUTHORIZED",
}


def _raise_service_error(error: AgentPoolServiceError) -> None:
    code = str(error)
    status = (
        409
        if code in _CONFLICT_CODES
        else 404
        if code in _NOT_FOUND_CODES
        else 403
        if code in _FORBIDDEN_CODES
        else 422
    )
    messages = {
        "AGENT_PROFILE_NOT_FOUND": "Agent profile not found",
        "AGENT_GRANT_NOT_FOUND": "Agent grant not found",
        "PROJECT_NOT_FOUND": "Project not found",
        "WORK_NOT_FOUND": "Work not found",
        "AGENT_PROFILE_STALE_VERSION": "Agent profile version is stale",
        "AGENT_GRANT_STALE_VERSION": "Agent grant version is stale",
        "PROJECT_GRANT_STALE_VERSION": "Project grant version is stale",
        "ORCHESTRATION_MUTATION_ID_REUSED": "Mutation id was already used",
    }
    raise HTTPException(
        status_code=status,
        detail={"message": messages.get(code, "Orchestration request rejected"), "code": code},
    ) from error


def _raise_lease_service_error(error: OrchestrationServiceError) -> None:
    code = str(error)
    status = (
        409
        if code in _CONFLICT_CODES
        else 404
        if code in _NOT_FOUND_CODES
        else 403
        if code in _FORBIDDEN_CODES
        else 422
    )
    raise HTTPException(
        status_code=status,
        detail={"message": "Work Step lease request rejected", "code": code},
    ) from error


@router.get("/agent-profiles")
def list_agent_profiles(
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
):
    assert actor.space_id is not None and actor.user is not None
    return {
        "schema": "orchestration.agent-profile-list.v1",
        "items": AgentPoolService(db).list_profiles(
            space_id=actor.space_id, viewer_user_id=actor.user.id
        ),
    }


@router.get("/agent-profiles/{profile_id}")
def get_agent_profile(
    profile_id: str,
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
):
    assert actor.space_id is not None and actor.user is not None
    try:
        return AgentPoolService(db).get_profile(
            space_id=actor.space_id,
            profile_id=profile_id,
            viewer_user_id=actor.user.id,
        )
    except AgentPoolServiceError as error:
        _raise_service_error(error)


@router.post("/agent-profiles")
def create_agent_profile(
    payload: AgentProfileCreateIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    assert actor.space_id is not None and actor.user is not None
    try:
        return AgentPoolService(db).create_profile(
            space_id=actor.space_id,
            actor_id=actor.user.id,
            mutation_id=payload.mutation_id,
            expected_version=payload.expected_version,
            display_name=payload.display_name,
            owner_type=payload.owner_type,
            provider=payload.provider,
            worker_selector=payload.worker_selector.model_dump(mode="json"),
            capabilities=payload.capabilities,
            allowed_roles=payload.allowed_roles,
            max_concurrency=payload.max_concurrency,
            cost_priority=payload.cost_priority,
            status=payload.status,
            model_policy=(payload.model_policy.model_dump(mode="json") if payload.model_policy else None),
            can_manage_space_profiles=ROLE_RANK.get(actor.space_role or "", 0)
            >= ROLE_RANK["admin"],
        )
    except AgentPoolServiceError as error:
        db.rollback()
        _raise_service_error(error)


@router.patch("/agent-profiles/{profile_id}")
def update_agent_profile(
    profile_id: str,
    payload: AgentProfileUpdateIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    assert actor.space_id is not None and actor.user is not None
    try:
        return AgentPoolService(db).update_profile(
            space_id=actor.space_id,
            actor_id=actor.user.id,
            profile_id=profile_id,
            mutation_id=payload.mutation_id,
            expected_version=payload.expected_version,
            display_name=payload.display_name,
            status=payload.status,
            model_policy=(payload.model_policy.model_dump(mode="json") if payload.model_policy else None),
            can_manage_space_profiles=ROLE_RANK.get(actor.space_role or "", 0)
            >= ROLE_RANK["admin"],
        )
    except AgentPoolServiceError as error:
        db.rollback()
        _raise_service_error(error)


@router.get("/agent-profiles/{profile_id}/grants")
def list_agent_profile_grants(
    profile_id: str,
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
):
    assert actor.space_id is not None and actor.user is not None
    readable_projects = set(visible_project_ids(db, actor, "project.read"))
    try:
        return {
            "schema": "orchestration.agent-grant-list.v1",
            "items": AgentPoolService(db).list_agent_grants(
                space_id=actor.space_id,
                viewer_user_id=actor.user.id,
                profile_id=profile_id,
                visible_project_ids=readable_projects,
            ),
        }
    except AgentPoolServiceError as error:
        _raise_service_error(error)


@router.post("/agent-profiles/{profile_id}/grants")
def create_agent_profile_grant(
    profile_id: str,
    payload: AgentGrantCreateIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_work_resource_access(db, actor, "project", payload.project_id, "agent.use")
    assert actor.space_id is not None and actor.user is not None
    try:
        return AgentPoolService(db).create_agent_grant(
            space_id=actor.space_id,
            actor_id=actor.user.id,
            profile_id=profile_id,
            mutation_id=payload.mutation_id,
            expected_version=payload.expected_version,
            project_id=payload.project_id,
            task_head_id=payload.task_head_id,
            allowed_roles=payload.allowed_roles,
            authority_ceiling=payload.authority_ceiling,
            expires_at=payload.expires_at,
            can_manage_space_profiles=ROLE_RANK.get(actor.space_role or "", 0)
            >= ROLE_RANK["admin"],
        )
    except AgentPoolServiceError as error:
        db.rollback()
        _raise_service_error(error)


@router.post("/agent-grants/{grant_id}/revoke")
def revoke_agent_grant(
    grant_id: str,
    payload: RevokeGrantIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    assert actor.space_id is not None and actor.user is not None
    try:
        return AgentPoolService(db).revoke_agent_grant(
            space_id=actor.space_id,
            actor_id=actor.user.id,
            grant_id=grant_id,
            mutation_id=payload.mutation_id,
            expected_version=payload.expected_version,
            can_manage_space_profiles=ROLE_RANK.get(actor.space_role or "", 0)
            >= ROLE_RANK["admin"],
        )
    except AgentPoolServiceError as error:
        db.rollback()
        _raise_service_error(error)


@router.post("/agent-grants/{grant_id}/reauthorize")
def reauthorize_agent_grant(
    grant_id: str, payload: AgentGrantReauthorizeIn, db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    grant = db.query(AgentGrant).filter(AgentGrant.space_id == actor.space_id, AgentGrant.grant_id == grant_id).one_or_none()
    if grant is None:
        raise HTTPException(404, detail={"code": "AGENT_GRANT_NOT_FOUND", "message": "Grant not found"})
    require_work_resource_access(db, actor, "project", grant.project_id, "agent.use")
    assert actor.space_id is not None and actor.user is not None
    try:
        return AgentPoolService(db).reauthorize_agent_grant(
            space_id=actor.space_id, actor_id=actor.user.id, grant_id=grant_id,
            mutation_id=payload.mutation_id, expected_version=payload.expected_version,
            allowed_roles=payload.allowed_roles, authority_ceiling=payload.authority_ceiling,
            expires_at=payload.expires_at,
            can_manage_space_profiles=ROLE_RANK.get(actor.space_role or "", 0) >= ROLE_RANK["admin"],
        )
    except AgentPoolServiceError as error:
        db.rollback()
        _raise_service_error(error)


@router.get("/projects/{project_id}/grants")
def list_project_grants(
    project_id: str,
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
):
    require_work_resource_access(db, actor, "project", project_id, "project.manage")
    assert actor.space_id is not None and actor.user is not None
    try:
        return {
            "schema": "orchestration.project-grant-list.v1",
            "items": AgentPoolService(db).list_project_grants(
                space_id=actor.space_id, project_id=project_id
            ),
        }
    except AgentPoolServiceError as error:
        _raise_service_error(error)


@router.post("/projects/{project_id}/grants")
def create_project_grant(
    project_id: str,
    payload: ProjectGrantCreateIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("admin")),
):
    require_work_resource_access(db, actor, "project", project_id, "project.manage")
    assert actor.space_id is not None and actor.user is not None
    try:
        return AgentPoolService(db).create_project_grant(
            space_id=actor.space_id,
            actor_id=actor.user.id,
            mutation_id=payload.mutation_id,
            expected_version=payload.expected_version,
            project_id=project_id,
            user_id=payload.user_id,
            capabilities=payload.capabilities,
        )
    except AgentPoolServiceError as error:
        db.rollback()
        _raise_service_error(error)


@router.post("/projects/{project_id}/assignment-explanations")
def explain_project_assignment(
    project_id: str,
    payload: AssignmentExplainIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
):
    require_work_resource_access(db, actor, "project", project_id, "work.dispatch")
    assert actor.space_id is not None
    try:
        explanation = AgentPoolService(db).explain_project_assignment(
            space_id=actor.space_id,
            project_id=project_id,
            task_head_id=payload.task_head_id,
            role=payload.role,
            required_capabilities=payload.required_capabilities,
            reachable_worker_ids=[worker_id for worker_id in payload.reachable_worker_ids if worker_id in visible_worker_ids(db, actor, "worker.execute")],
            preferred_providers=payload.preferred_providers,
            viewer_user_id=actor.user.id,
        )
        return assignment_payload(explanation)
    except AgentPoolServiceError as error:
        _raise_service_error(error)


@router.get("/work-runs/{run_id}/readiness")
def get_work_run_readiness(
    run_id: str,
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
):
    require_work_resource_access(db, actor, "run", run_id, "project.read")
    assert actor.space_id is not None
    try:
        return WorkStepLeaseService(db).get_run_readiness(
            space_id=actor.space_id, run_id=run_id
        ).payload()
    except OrchestrationServiceError as error:
        _raise_lease_service_error(error)


@router.get("/work-runs/{run_id}/control")
def get_work_run_control(
    run_id: str,
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
):
    require_work_resource_access(db, actor, "run", run_id, "project.read")
    assert actor.space_id is not None
    try:
        return WorkStepLeaseService(db).get_run_control(
            space_id=actor.space_id, run_id=run_id
        ).payload()
    except OrchestrationServiceError as error:
        _raise_lease_service_error(error)


@router.post("/work-runs/{run_id}/start")
def start_work_run_control(
    run_id: str,
    payload: WorkRunControlStartIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_work_resource_access(db, actor, "run", run_id, "work.dispatch")
    assert actor.space_id is not None and actor.user is not None
    try:
        return WorkStepLeaseService(db).start_run_control(
            space_id=actor.space_id,
            actor_id=actor.user.id,
            run_id=run_id,
            command=StartWorkRunControlCommand(
                mutation_id=payload.mutation_id,
                expected_run_version=payload.expected_run_version,
                expected_version=payload.expected_version,
                max_attempts=payload.max_attempts,
                max_cost_units=payload.max_cost_units,
            ),
        ).payload()
    except OrchestrationServiceError as error:
        db.rollback()
        _raise_lease_service_error(error)


@router.post("/work-runs/{run_id}/dispatch")
def dispatch_work_run(
    run_id: str,
    payload: WorkRunDispatchIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_work_resource_access(db, actor, "run", run_id, "work.dispatch")
    assert actor.space_id is not None and actor.user is not None
    try:
        return WorkStepLeaseService(db).dispatch_run(
            space_id=actor.space_id,
            actor_id=actor.user.id,
            run_id=run_id,
            command=DispatchWorkRunCommand(
                mutation_id=payload.mutation_id,
                expected_run_version=payload.expected_run_version,
                expected_control_version=payload.expected_control_version,
                max_steps=payload.max_steps,
                lease_ttl_seconds=payload.lease_ttl_seconds,
            ),
        ).payload()
    except OrchestrationServiceError as error:
        db.rollback()
        _raise_lease_service_error(error)


@router.post("/work-runs/{run_id}/budget")
def update_work_run_budget(
    run_id: str,
    payload: WorkRunBudgetMutationIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_work_resource_access(db, actor, "run", run_id, "work.dispatch")
    assert actor.space_id is not None and actor.user is not None
    try:
        return WorkStepLeaseService(db).update_run_budget(
            space_id=actor.space_id,
            actor_id=actor.user.id,
            run_id=run_id,
            command=UpdateWorkRunBudgetCommand(
                mutation_id=payload.mutation_id,
                expected_version=payload.expected_version,
                max_attempts=payload.max_attempts,
                max_cost_units=payload.max_cost_units,
                reason=payload.reason,
            ),
        ).payload()
    except OrchestrationServiceError as error:
        db.rollback()
        _raise_lease_service_error(error)


@router.post("/work-runs/{run_id}/{action}")
def update_work_run_control(
    run_id: str,
    action: Literal["pause", "resume", "cancel"],
    payload: WorkRunControlMutationIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_work_resource_access(db, actor, "run", run_id, "work.dispatch")
    assert actor.space_id is not None and actor.user is not None
    try:
        return WorkStepLeaseService(db).update_run_control(
            space_id=actor.space_id,
            actor_id=actor.user.id,
            run_id=run_id,
            command=UpdateWorkRunControlCommand(
                mutation_id=payload.mutation_id,
                expected_version=payload.expected_version,
                action=action,
                reason=payload.reason,
            ),
        ).payload()
    except OrchestrationServiceError as error:
        db.rollback()
        _raise_lease_service_error(error)


@router.get("/work-steps/{step_id}/leases")
def list_work_step_leases(
    step_id: str,
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
):
    require_work_resource_access(db, actor, "step", step_id, "project.read")
    assert actor.space_id is not None
    try:
        return {
            "schema": "orchestration.work-step-lease-list.v1",
            "items": [
                item.payload()
                for item in WorkStepLeaseService(db).list_leases(
                    space_id=actor.space_id, step_id=step_id
                )
            ],
        }
    except OrchestrationServiceError as error:
        _raise_lease_service_error(error)


@router.post("/work-steps/{step_id}/leases")
def acquire_work_step_lease(
    step_id: str,
    payload: WorkStepLeaseAcquireIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_worker_access(db, actor, payload.worker_id, "worker.execute")
    require_work_resource_access(db, actor, "step", step_id, "work.dispatch")
    assert actor.space_id is not None and actor.user is not None
    try:
        result = WorkStepLeaseService(db).acquire(
            space_id=actor.space_id,
            actor_id=actor.user.id,
            command=AcquireWorkStepLeaseCommand(
                mutation_id=payload.mutation_id,
                step_id=step_id,
                expected_step_version=payload.expected_version,
                attempt_number=payload.attempt_number,
                profile_id=payload.profile_id,
                worker_id=payload.worker_id,
                runtime_id=payload.runtime_id,
                runtime_generation=payload.runtime_generation,
                role=payload.role,
                lease_ttl_seconds=payload.lease_ttl_seconds,
                handoff_id=payload.handoff_id,
                observed_handoff_sha256=payload.observed_handoff_sha256,
            ),
        )
        return result.payload()
    except OrchestrationServiceError as error:
        db.rollback()
        _raise_lease_service_error(error)


@router.post("/work-step-leases/{lease_id}/revoke")
def revoke_work_step_lease(
    lease_id: str,
    payload: WorkStepLeaseRevokeIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_work_resource_access(db, actor, "lease", lease_id, "work.dispatch")
    assert actor.space_id is not None and actor.user is not None
    try:
        result = WorkStepLeaseService(db).revoke(
            space_id=actor.space_id,
            actor_id=actor.user.id,
            lease_id=lease_id,
            command=RevokeWorkStepLeaseCommand(
                mutation_id=payload.mutation_id,
                expected_version=payload.expected_version,
                reason=payload.reason,
            ),
        )
        return result.payload()
    except OrchestrationServiceError as error:
        db.rollback()
        _raise_lease_service_error(error)


@router.get("/work-step-leases/{lease_id}/reassignment-preview")
def preview_work_step_lease_reassignment(
    lease_id: str,
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
):
    require_work_resource_access(db, actor, "lease", lease_id, "work.dispatch")
    assert actor.space_id is not None and actor.user is not None
    allowed_workers = set(visible_worker_ids(db, actor, "worker.execute"))
    try:
        return WorkStepLeaseService(db).preview_reassignment(
            space_id=actor.space_id,
            viewer_user_id=actor.user.id,
            lease_id=lease_id,
            allowed_worker_ids=allowed_workers,
        )
    except OrchestrationServiceError as error:
        _raise_lease_service_error(error)


@router.post("/work-step-leases/{lease_id}/reassign")
def reassign_work_step_lease(
    lease_id: str,
    payload: WorkStepLeaseReassignIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("operator")),
):
    require_worker_access(db, actor, payload.worker_id, "worker.execute")
    require_work_resource_access(db, actor, "lease", lease_id, "work.dispatch")
    assert actor.space_id is not None and actor.user is not None
    try:
        result = WorkStepLeaseService(db).reassign(
            space_id=actor.space_id,
            actor_id=actor.user.id,
            lease_id=lease_id,
            command=ReassignWorkStepLeaseCommand(
                mutation_id=payload.mutation_id,
                expected_version=payload.expected_version,
                expected_step_version=payload.expected_step_version,
                profile_id=payload.profile_id,
                worker_id=payload.worker_id,
                runtime_id=payload.runtime_id,
                runtime_generation=payload.runtime_generation,
                role=payload.role,
                lease_ttl_seconds=payload.lease_ttl_seconds,
                handoff_id=payload.handoff_id,
                observed_handoff_sha256=payload.observed_handoff_sha256,
                reason=payload.reason,
            ),
        )
        return result.payload()
    except OrchestrationServiceError as error:
        db.rollback()
        _raise_lease_service_error(error)


__all__ = ["router"]
