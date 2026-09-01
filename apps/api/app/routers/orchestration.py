from __future__ import annotations

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.agent_pool_service import (
    AgentPoolService,
    AgentPoolServiceError,
    assignment_payload,
)
from app.core.deps import ROLE_RANK, Actor, DbSession, require_min_role


router = APIRouter(prefix="/api/orchestration/v1", tags=["orchestration-v1"])

AgentRole = Literal["planner", "implementer", "verifier", "reviewer"]
Provider = Literal["codex", "claude", "opencode"]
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
    preferred_providers: list[Provider] = Field(default_factory=list, max_length=3)


_CONFLICT_CODES = {
    "AGENT_PROFILE_STALE_VERSION",
    "AGENT_GRANT_STALE_VERSION",
    "PROJECT_GRANT_STALE_VERSION",
    "AGENT_GRANT_ALREADY_EXISTS",
    "PROJECT_GRANT_ALREADY_EXISTS",
    "ORCHESTRATION_MUTATION_ID_REUSED",
}
_NOT_FOUND_CODES = {
    "AGENT_PROFILE_NOT_FOUND",
    "AGENT_GRANT_NOT_FOUND",
    "PROJECT_NOT_FOUND",
    "WORK_NOT_FOUND",
    "PROJECT_GRANT_SUBJECT_NOT_FOUND",
}
_FORBIDDEN_CODES = {"AGENT_PROFILE_MANAGE_FORBIDDEN"}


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
    actor: Actor = Depends(require_min_role("viewer")),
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
    actor: Actor = Depends(require_min_role("viewer")),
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
    try:
        return {
            "schema": "orchestration.agent-grant-list.v1",
            "items": AgentPoolService(db).list_agent_grants(
                space_id=actor.space_id,
                viewer_user_id=actor.user.id,
                profile_id=profile_id,
            ),
        }
    except AgentPoolServiceError as error:
        _raise_service_error(error)


@router.post("/agent-profiles/{profile_id}/grants")
def create_agent_profile_grant(
    profile_id: str,
    payload: AgentGrantCreateIn,
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
):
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
    actor: Actor = Depends(require_min_role("viewer")),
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


@router.get("/projects/{project_id}/grants")
def list_project_grants(
    project_id: str,
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
):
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
    assert actor.space_id is not None
    try:
        explanation = AgentPoolService(db).explain_project_assignment(
            space_id=actor.space_id,
            project_id=project_id,
            task_head_id=payload.task_head_id,
            role=payload.role,
            required_capabilities=payload.required_capabilities,
            reachable_worker_ids=payload.reachable_worker_ids,
            preferred_providers=payload.preferred_providers,
            viewer_user_id=actor.user.id,
        )
        return assignment_payload(explanation)
    except AgentPoolServiceError as error:
        _raise_service_error(error)


__all__ = ["router"]
