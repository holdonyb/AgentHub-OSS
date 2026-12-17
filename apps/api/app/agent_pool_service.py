from __future__ import annotations

import json
import re
from dataclasses import asdict
from datetime import datetime, timezone

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from app.core.audit import write_event
from app.core.json import dumps_json, loads_json
from app.core.orchestration import (
    AssignmentCandidate,
    AssignmentExplanation,
    AssignmentRequest,
    explain_assignment,
    select_role_model,
)
from app.core.work_graph import canonical_sha256
from app.models import (
    AgentGrant,
    AgentProfile,
    ProjectGrant,
    SpaceMembership,
    WorkStepLease,
    WorkMutationReceipt,
    WorkProject,
    WorkRun,
    WorkTaskHead,
    new_id,
    utcnow,
)


PROJECT_CAPABILITIES = frozenset(
    {"work.create", "work.dispatch", "work.review", "agent.use", "project.manage"}
)
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}$")
MODEL_ROLES = frozenset({"planner", "implementer", "verifier", "reviewer"})


class AgentPoolServiceError(ValueError):
    """Stable, tenant-nondisclosing Agent Pool failure."""


def normalize_model_policy(value: object | None) -> dict[str, object]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise AgentPoolServiceError("AGENT_PROFILE_MODEL_POLICY_INVALID")
    default_model = value.get("default_model")
    if default_model is not None and (
        not isinstance(default_model, str)
        or not MODEL_ID_RE.fullmatch(default_model.strip())
    ):
        raise AgentPoolServiceError("AGENT_PROFILE_MODEL_POLICY_INVALID")
    role_models = value.get("role_models", {})
    if not isinstance(role_models, dict) or not set(role_models).issubset(MODEL_ROLES):
        raise AgentPoolServiceError("AGENT_PROFILE_MODEL_POLICY_INVALID")
    normalized_roles: dict[str, str] = {}
    for role, model in role_models.items():
        if not isinstance(model, str) or not MODEL_ID_RE.fullmatch(model.strip()):
            raise AgentPoolServiceError("AGENT_PROFILE_MODEL_POLICY_INVALID")
        normalized_roles[str(role)] = model.strip()
    fallbacks = value.get("fallback_models", [])
    if not isinstance(fallbacks, list) or len(fallbacks) > 16:
        raise AgentPoolServiceError("AGENT_PROFILE_MODEL_POLICY_INVALID")
    normalized_fallbacks: list[str] = []
    for model in fallbacks:
        if not isinstance(model, str) or not MODEL_ID_RE.fullmatch(model.strip()):
            raise AgentPoolServiceError("AGENT_PROFILE_MODEL_POLICY_INVALID")
        normalized_fallbacks.append(model.strip())
    return {
        "default_model": default_model.strip() if isinstance(default_model, str) else None,
        "role_models": normalized_roles,
        "fallback_models": normalized_fallbacks,
    }


def resolve_profile_model(profile: AgentProfile, role: str) -> str | None:
    return select_role_model(loads_json(profile.model_policy_json, {}), role)


def _utc_naive(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _profile_payload(profile: AgentProfile) -> dict[str, object]:
    return {
        "schema": "orchestration.agent-profile.v1",
        "profile_id": profile.profile_id,
        "display_name": profile.display_name,
        "owner_type": profile.owner_type,
        "owner_user_id": profile.owner_user_id,
        "provider": profile.provider,
        "worker_selector": loads_json(profile.worker_selector_json, {}),
        "capabilities": loads_json(profile.capabilities_json, []),
        "allowed_roles": loads_json(profile.allowed_roles_json, []),
        "model_policy": loads_json(profile.model_policy_json, {}),
        "max_concurrency": profile.max_concurrency,
        "cost_priority": profile.cost_priority,
        "status": profile.status,
        "version": profile.version,
    }


def _grant_payload(grant: AgentGrant) -> dict[str, object]:
    return {
        "schema": "orchestration.agent-grant.v1",
        "grant_id": grant.grant_id,
        "profile_id": grant.profile_id,
        "scope_type": grant.scope_type,
        "project_id": grant.project_id,
        "task_head_id": grant.task_head_id,
        "allowed_roles": loads_json(grant.allowed_roles_json, []),
        "authority_ceiling": grant.authority_ceiling,
        "expires_at": grant.expires_at.isoformat() if grant.expires_at else None,
        "state": grant.state,
        "version": grant.version,
    }


def _project_grant_payload(grant: ProjectGrant) -> dict[str, object]:
    return {
        "schema": "orchestration.project-grant.v1",
        "project_grant_id": grant.project_grant_id,
        "project_id": grant.project_id,
        "user_id": grant.user_id,
        "capabilities": loads_json(grant.capabilities_json, []),
        "state": grant.state,
        "version": grant.version,
    }


class AgentPoolService:
    def __init__(self, db: Session):
        self.db = db

    def list_profiles(
        self, *, space_id: str, viewer_user_id: str
    ) -> list[dict[str, object]]:
        rows = (
            self.db.query(AgentProfile)
            .filter(
                AgentProfile.space_id == space_id,
                or_(
                    AgentProfile.owner_type == "space",
                    AgentProfile.owner_user_id == viewer_user_id,
                ),
            )
            .order_by(AgentProfile.display_name.asc(), AgentProfile.profile_id.asc())
            .all()
        )
        return [_profile_payload(row) for row in rows]

    def get_profile(
        self, *, space_id: str, profile_id: str, viewer_user_id: str
    ) -> dict[str, object]:
        profile = self._require_profile(space_id, profile_id)
        if profile.owner_type == "user" and profile.owner_user_id != viewer_user_id:
            raise AgentPoolServiceError("AGENT_PROFILE_NOT_FOUND")
        return _profile_payload(profile)

    def list_agent_grants(
        self,
        *,
        space_id: str,
        viewer_user_id: str,
        profile_id: str | None = None,
        visible_project_ids: set[str] | None = None,
    ) -> list[dict[str, object]]:
        query = self.db.query(AgentGrant).filter(AgentGrant.space_id == space_id)
        filter_by_visible_projects = visible_project_ids is not None
        if profile_id is not None:
            profile = self._require_profile(space_id, profile_id)
            if profile.owner_type == "user" and profile.owner_user_id != viewer_user_id:
                raise AgentPoolServiceError("AGENT_PROFILE_NOT_FOUND")
            query = query.filter(AgentGrant.profile_id == profile_id)
            filter_by_visible_projects = (
                visible_project_ids is not None and profile.owner_type == "space"
            )
        if filter_by_visible_projects:
            assert visible_project_ids is not None
            if not visible_project_ids:
                return []
            query = query.filter(AgentGrant.project_id.in_(sorted(visible_project_ids)))
        rows = query.order_by(AgentGrant.created_at.asc(), AgentGrant.grant_id.asc()).all()
        return [_grant_payload(row) for row in rows]

    def list_project_grants(
        self, *, space_id: str, project_id: str
    ) -> list[dict[str, object]]:
        self._require_project(space_id, project_id)
        rows = (
            self.db.query(ProjectGrant)
            .filter(
                ProjectGrant.space_id == space_id,
                ProjectGrant.project_id == project_id,
            )
            .order_by(ProjectGrant.user_id.asc())
            .all()
        )
        return [_project_grant_payload(row) for row in rows]

    def create_profile(
        self,
        *,
        space_id: str,
        actor_id: str,
        mutation_id: str,
        expected_version: int,
        display_name: str,
        owner_type: str,
        provider: str,
        worker_selector: dict[str, object],
        capabilities: list[str],
        allowed_roles: list[str],
        max_concurrency: int,
        cost_priority: int,
        status: str,
        model_policy: dict[str, object] | None = None,
        can_manage_space_profiles: bool,
    ) -> dict[str, object]:
        request = {
            "schema": "orchestration.create-agent-profile.v1",
            "expected_version": expected_version,
            "display_name": display_name,
            "owner_type": owner_type,
            "provider": provider,
            "worker_selector": worker_selector,
            "capabilities": capabilities,
            "allowed_roles": allowed_roles,
            "max_concurrency": max_concurrency,
            "cost_priority": cost_priority,
            "status": status,
            **({"model_policy": model_policy} if model_policy is not None else {}),
        }
        replay = self._load_replay(
            space_id, actor_id, mutation_id, "create_agent_profile", request
        )
        if replay is not None:
            return replay
        if expected_version != 0:
            raise AgentPoolServiceError("AGENT_PROFILE_STALE_VERSION")
        if owner_type == "space" and not can_manage_space_profiles:
            raise AgentPoolServiceError("AGENT_PROFILE_MANAGE_FORBIDDEN")
        normalized_model_policy = normalize_model_policy(model_policy)
        profile = AgentProfile(
            profile_id=new_id("apf"),
            space_id=space_id,
            display_name=display_name,
            owner_type=owner_type,
            owner_user_id=actor_id if owner_type == "user" else None,
            provider=provider,
            worker_selector_json=dumps_json(worker_selector),
            capabilities_json=dumps_json(sorted(set(capabilities))),
            allowed_roles_json=dumps_json(sorted(set(allowed_roles))),
            model_policy_json=dumps_json(normalized_model_policy),
            max_concurrency=max_concurrency,
            cost_priority=cost_priority,
            status=status,
            version=1,
            created_by=actor_id,
        )
        self.db.add(profile)
        self.db.flush()
        result = _profile_payload(profile)
        self._store_receipt(
            space_id,
            actor_id,
            mutation_id,
            "create_agent_profile",
            request,
            result,
            "agent_profile",
            profile.profile_id,
            profile.version,
        )
        write_event(
            self.db,
            space_id=space_id,
            actor_type="user",
            actor_id=actor_id,
            source_type="agent_profile",
            source_id=profile.profile_id,
            event_type="orchestration.agent_profile.created",
            payload={"provider": provider, "owner_type": owner_type},
        )
        self.db.commit()
        return result

    def update_profile(
        self,
        *,
        space_id: str,
        actor_id: str,
        profile_id: str,
        mutation_id: str,
        expected_version: int,
        display_name: str,
        status: str,
        model_policy: dict[str, object] | None = None,
        can_manage_space_profiles: bool,
    ) -> dict[str, object]:
        request = {
            "schema": "orchestration.update-agent-profile.v1",
            "profile_id": profile_id,
            "expected_version": expected_version,
            "display_name": display_name,
            "status": status,
            **({"model_policy": model_policy} if model_policy is not None else {}),
        }
        replay = self._load_replay(
            space_id, actor_id, mutation_id, "update_agent_profile", request
        )
        if replay is not None:
            return replay
        profile = self._require_profile(space_id, profile_id)
        if profile.owner_type == "user" and profile.owner_user_id != actor_id:
            raise AgentPoolServiceError("AGENT_PROFILE_NOT_FOUND")
        if profile.owner_type == "space" and not can_manage_space_profiles:
            raise AgentPoolServiceError("AGENT_PROFILE_MANAGE_FORBIDDEN")
        if profile.version != expected_version:
            raise AgentPoolServiceError("AGENT_PROFILE_STALE_VERSION")
        profile.display_name = display_name
        profile.status = status
        if model_policy is not None:
            profile.model_policy_json = dumps_json(normalize_model_policy(model_policy))
        profile.version += 1
        profile.updated_at = utcnow()
        self.db.flush()
        result = _profile_payload(profile)
        self._store_receipt(
            space_id,
            actor_id,
            mutation_id,
            "update_agent_profile",
            request,
            result,
            "agent_profile",
            profile.profile_id,
            profile.version,
        )
        write_event(
            self.db,
            space_id=space_id,
            actor_type="user",
            actor_id=actor_id,
            source_type="agent_profile",
            source_id=profile.profile_id,
            event_type="orchestration.agent_profile.updated",
            payload={"version": profile.version, "status": profile.status},
        )
        self.db.commit()
        return result

    def create_agent_grant(
        self,
        *,
        space_id: str,
        actor_id: str,
        profile_id: str,
        mutation_id: str,
        expected_version: int,
        project_id: str,
        task_head_id: str | None,
        allowed_roles: list[str],
        authority_ceiling: str,
        expires_at: datetime | None,
        can_manage_space_profiles: bool,
    ) -> dict[str, object]:
        request = {
            "schema": "orchestration.create-agent-grant.v1",
            "profile_id": profile_id,
            "expected_version": expected_version,
            "project_id": project_id,
            "task_head_id": task_head_id,
            "allowed_roles": allowed_roles,
            "authority_ceiling": authority_ceiling,
            "expires_at": expires_at.isoformat() if expires_at else None,
        }
        profile = self._require_grant_manager(space_id, actor_id, profile_id, can_manage_space_profiles)
        replay = self._load_replay(
            space_id, actor_id, mutation_id, "create_agent_grant", request
        )
        if replay is not None:
            return replay
        if expected_version != 0:
            raise AgentPoolServiceError("AGENT_GRANT_STALE_VERSION")
        self._require_project(space_id, project_id)
        if not set(allowed_roles).issubset(set(loads_json(profile.allowed_roles_json, []))):
            raise AgentPoolServiceError("AGENT_GRANT_ROLE_EXCEEDS_PROFILE")
        scope_type = "work" if task_head_id else "project"
        if task_head_id:
            task = (
                self.db.query(WorkTaskHead)
                .filter(
                    WorkTaskHead.space_id == space_id,
                    WorkTaskHead.project_id == project_id,
                    WorkTaskHead.task_head_id == task_head_id,
                )
                .one_or_none()
            )
            if task is None:
                raise AgentPoolServiceError("WORK_NOT_FOUND")
        scope_key = f"work:{task_head_id}" if task_head_id else f"project:{project_id}"
        existing = (
            self.db.query(AgentGrant)
            .filter(
                AgentGrant.space_id == space_id,
                AgentGrant.profile_id == profile_id,
                AgentGrant.scope_key == scope_key,
            )
            .one_or_none()
        )
        if existing is not None:
            raise AgentPoolServiceError("AGENT_GRANT_ALREADY_EXISTS")
        grant = AgentGrant(
            grant_id=new_id("agr"),
            space_id=space_id,
            profile_id=profile_id,
            scope_type=scope_type,
            scope_key=scope_key,
            project_id=project_id,
            task_head_id=task_head_id,
            allowed_roles_json=dumps_json(sorted(set(allowed_roles))),
            authority_ceiling=authority_ceiling,
            version=1,
            state="active",
            created_by=actor_id,
            expires_at=_utc_naive(expires_at),
        )
        self.db.add(grant)
        self.db.flush()
        result = _grant_payload(grant)
        self._store_receipt(
            space_id,
            actor_id,
            mutation_id,
            "create_agent_grant",
            request,
            result,
            "agent_grant",
            grant.grant_id,
            grant.version,
        )
        write_event(
            self.db,
            space_id=space_id,
            actor_type="user",
            actor_id=actor_id,
            source_type="agent_grant",
            source_id=grant.grant_id,
            event_type="orchestration.agent_grant.created",
            payload={"profile_id": profile_id, "scope_type": scope_type},
        )
        self.db.commit()
        return result

    def revoke_agent_grant(
        self,
        *,
        space_id: str,
        actor_id: str,
        grant_id: str,
        mutation_id: str,
        expected_version: int,
        can_manage_space_profiles: bool,
    ) -> dict[str, object]:
        request = {
            "schema": "orchestration.revoke-agent-grant.v1",
            "grant_id": grant_id,
            "expected_version": expected_version,
        }
        grant = (
            self.db.query(AgentGrant)
            .filter(AgentGrant.space_id == space_id, AgentGrant.grant_id == grant_id)
            .one_or_none()
        )
        if grant is None:
            raise AgentPoolServiceError("AGENT_GRANT_NOT_FOUND")
        self._require_grant_manager(space_id, actor_id, grant.profile_id, can_manage_space_profiles)
        replay = self._load_replay(space_id, actor_id, mutation_id, "revoke_agent_grant", request)
        if replay is not None:
            return replay
        now = utcnow()
        changed = self.db.execute(update(AgentGrant).where(
            AgentGrant.space_id == space_id, AgentGrant.grant_id == grant_id,
            AgentGrant.version == expected_version,
        ).values(state="revoked", version=AgentGrant.version + 1, revoked_at=now, updated_at=now))
        if changed.rowcount != 1:
            replay = self._load_replay(space_id, actor_id, mutation_id, "revoke_agent_grant", request)
            if replay is not None:
                return replay
            raise AgentPoolServiceError("AGENT_GRANT_STALE_VERSION")
        self.db.refresh(grant)
        self._fence_grant_leases(grant)
        self.db.flush()
        result = _grant_payload(grant)
        self._store_receipt(
            space_id,
            actor_id,
            mutation_id,
            "revoke_agent_grant",
            request,
            result,
            "agent_grant",
            grant.grant_id,
            grant.version,
        )
        write_event(
            self.db,
            space_id=space_id,
            actor_type="user",
            actor_id=actor_id,
            source_type="agent_grant",
            source_id=grant.grant_id,
            event_type="orchestration.agent_grant.revoked",
            payload={"profile_id": grant.profile_id, "version": grant.version},
        )
        self.db.commit()
        return result

    def _require_grant_manager(
        self, space_id: str, actor_id: str, profile_id: str, can_manage_space_profiles: bool,
    ) -> AgentProfile:
        profile = self._require_profile(space_id, profile_id)
        if profile.owner_type == "user" and profile.owner_user_id != actor_id:
            raise AgentPoolServiceError("AGENT_PROFILE_NOT_FOUND")
        if profile.owner_type == "space" and not can_manage_space_profiles:
            raise AgentPoolServiceError("AGENT_PROFILE_MANAGE_FORBIDDEN")
        return profile

    def _fence_grant_leases(self, grant: AgentGrant) -> None:
        # A later reauthorization must never revive attempts issued before revocation.
        runs = select(WorkRun.run_id).where(
            WorkRun.space_id == grant.space_id, WorkRun.project_id == grant.project_id,
        )
        if grant.task_head_id is not None:
            runs = runs.where(WorkRun.task_head_id == grant.task_head_id)
        self.db.execute(update(WorkStepLease).where(
            WorkStepLease.space_id == grant.space_id,
            WorkStepLease.profile_id == grant.profile_id,
            WorkStepLease.run_id.in_(runs), WorkStepLease.state == "active",
        ).values(state="revoked", terminal_reason="agent_grant_revoked",
                 version=WorkStepLease.version + 1, updated_at=utcnow()))

    def reauthorize_agent_grant(
        self, *, space_id: str, actor_id: str, grant_id: str, mutation_id: str,
        expected_version: int, allowed_roles: list[str], authority_ceiling: str,
        expires_at: datetime | None, can_manage_space_profiles: bool,
    ) -> dict[str, object]:
        grant = self.db.query(AgentGrant).filter(
            AgentGrant.space_id == space_id, AgentGrant.grant_id == grant_id,
        ).one_or_none()
        if grant is None:
            raise AgentPoolServiceError("AGENT_GRANT_NOT_FOUND")
        profile = self._require_grant_manager(space_id, actor_id, grant.profile_id, can_manage_space_profiles)
        request = {
            "schema": "orchestration.reauthorize-agent-grant.v1", "grant_id": grant_id,
            "expected_version": expected_version, "allowed_roles": allowed_roles,
            "authority_ceiling": authority_ceiling,
            "expires_at": expires_at.isoformat() if expires_at else None,
        }
        replay = self._load_replay(space_id, actor_id, mutation_id, "reauthorize_agent_grant", request)
        if replay is not None:
            return replay
        if not mutation_id or len(mutation_id.encode("utf-8")) > 128:
            raise AgentPoolServiceError("AGENT_GRANT_INVALID_MUTATION")
        if type(expected_version) is not int or expected_version < 1:
            raise AgentPoolServiceError("AGENT_GRANT_STALE_VERSION")
        if (not allowed_roles or len(allowed_roles) > 16 or len(set(allowed_roles)) != len(allowed_roles)
                or not set(allowed_roles).issubset(set(loads_json(profile.allowed_roles_json, [])))):
            raise AgentPoolServiceError("AGENT_GRANT_ROLE_EXCEEDS_PROFILE")
        if authority_ceiling not in {"read_workspace", "write_workspace", "elevated", "external_publish"}:
            raise AgentPoolServiceError("AGENT_GRANT_AUTHORITY_INVALID")
        expiry = _utc_naive(expires_at)
        if expiry is not None and expiry <= utcnow():
            raise AgentPoolServiceError("AGENT_GRANT_EXPIRY_INVALID")
        project = self._require_project(space_id, grant.project_id)
        if project.archived_at is not None:
            raise AgentPoolServiceError("AGENT_GRANT_SCOPE_INACTIVE")
        if grant.task_head_id is not None:
            task = self.db.query(WorkTaskHead).filter(
                WorkTaskHead.space_id == space_id, WorkTaskHead.project_id == grant.project_id,
                WorkTaskHead.task_head_id == grant.task_head_id, WorkTaskHead.lifecycle_state == "active",
            ).one_or_none()
            if task is None:
                raise AgentPoolServiceError("AGENT_GRANT_SCOPE_INACTIVE")
        changed = self.db.execute(update(AgentGrant).where(
            AgentGrant.space_id == space_id, AgentGrant.grant_id == grant_id,
            AgentGrant.version == expected_version, AgentGrant.state == "revoked",
        ).values(state="active", version=AgentGrant.version + 1, revoked_at=None,
                 allowed_roles_json=dumps_json(sorted(allowed_roles)), authority_ceiling=authority_ceiling,
                 expires_at=expiry, updated_at=utcnow()))
        if changed.rowcount != 1:
            replay = self._load_replay(space_id, actor_id, mutation_id, "reauthorize_agent_grant", request)
            if replay is not None:
                return replay
            raise AgentPoolServiceError("AGENT_GRANT_STALE_VERSION")
        self.db.refresh(grant)
        self._fence_grant_leases(grant)
        result = _grant_payload(grant)
        self._store_receipt(space_id, actor_id, mutation_id, "reauthorize_agent_grant", request,
                            result, "agent_grant", grant.grant_id, grant.version)
        write_event(self.db, space_id=space_id, actor_type="user", actor_id=actor_id,
                    source_type="agent_grant", source_id=grant.grant_id,
                    event_type="orchestration.agent_grant.reauthorized",
                    payload={"profile_id": grant.profile_id, "version": grant.version,
                             "previous_version": expected_version, "allowed_roles": allowed_roles,
                             "authority_ceiling": authority_ceiling, "expires_at": request["expires_at"]})
        self.db.commit()
        return result

    def create_project_grant(
        self,
        *,
        space_id: str,
        actor_id: str,
        mutation_id: str,
        expected_version: int,
        project_id: str,
        user_id: str,
        capabilities: list[str],
    ) -> dict[str, object]:
        request = {
            "schema": "orchestration.create-project-grant.v1",
            "expected_version": expected_version,
            "project_id": project_id,
            "user_id": user_id,
            "capabilities": capabilities,
        }
        replay = self._load_replay(
            space_id, actor_id, mutation_id, "create_project_grant", request
        )
        if replay is not None:
            return replay
        if expected_version != 0:
            raise AgentPoolServiceError("PROJECT_GRANT_STALE_VERSION")
        self._require_project(space_id, project_id)
        membership = (
            self.db.query(SpaceMembership)
            .filter(
                SpaceMembership.space_id == space_id,
                SpaceMembership.user_id == user_id,
            )
            .one_or_none()
        )
        if membership is None:
            raise AgentPoolServiceError("PROJECT_GRANT_SUBJECT_NOT_FOUND")
        if not set(capabilities).issubset(PROJECT_CAPABILITIES):
            raise AgentPoolServiceError("PROJECT_GRANT_CAPABILITY_INVALID")
        existing = (
            self.db.query(ProjectGrant)
            .filter(
                ProjectGrant.space_id == space_id,
                ProjectGrant.project_id == project_id,
                ProjectGrant.user_id == user_id,
            )
            .one_or_none()
        )
        if existing is not None:
            raise AgentPoolServiceError("PROJECT_GRANT_ALREADY_EXISTS")
        grant = ProjectGrant(
            project_grant_id=new_id("pgr"),
            space_id=space_id,
            project_id=project_id,
            user_id=user_id,
            capabilities_json=dumps_json(sorted(set(capabilities))),
            version=1,
            state="active",
            created_by=actor_id,
        )
        self.db.add(grant)
        self.db.flush()
        result = _project_grant_payload(grant)
        self._store_receipt(
            space_id,
            actor_id,
            mutation_id,
            "create_project_grant",
            request,
            result,
            "project_grant",
            grant.project_grant_id,
            grant.version,
        )
        write_event(
            self.db,
            space_id=space_id,
            actor_type="user",
            actor_id=actor_id,
            source_type="project_grant",
            source_id=grant.project_grant_id,
            event_type="orchestration.project_grant.created",
            payload={"project_id": project_id, "user_id": user_id},
        )
        self.db.commit()
        return result

    def explain_project_assignment(
        self,
        *,
        space_id: str,
        project_id: str,
        task_head_id: str | None,
        role: str,
        required_capabilities: list[str],
        reachable_worker_ids: list[str],
        preferred_providers: list[str],
        viewer_user_id: str,
        excluded_active_lease_id: str | None = None,
    ) -> AssignmentExplanation:
        self._require_project(space_id, project_id)
        now = utcnow()
        profiles = (
            self.db.query(AgentProfile)
            .filter(AgentProfile.space_id == space_id)
            .order_by(AgentProfile.profile_id.asc())
            .all()
        )
        grants = (
            self.db.query(AgentGrant)
            .filter(
                AgentGrant.space_id == space_id,
                AgentGrant.project_id == project_id,
                AgentGrant.state == "active",
            )
            .all()
        )
        active_lease_query = (
            self.db.query(
                WorkStepLease.profile_id,
                func.count(WorkStepLease.lease_id),
            )
            .filter(
                WorkStepLease.space_id == space_id,
                WorkStepLease.state == "active",
                WorkStepLease.expires_at > now,
            )
        )
        if excluded_active_lease_id is not None:
            active_lease_query = active_lease_query.filter(
                WorkStepLease.lease_id != excluded_active_lease_id
            )
        active_counts = dict(
            active_lease_query.group_by(WorkStepLease.profile_id).all()
        )
        candidates: list[AssignmentCandidate] = []
        for profile in profiles:
            authorization_scope: str | None = None
            effective_roles = set(loads_json(profile.allowed_roles_json, []))
            if profile.owner_type == "space":
                authorization_scope = "space"
            else:
                applicable = [
                    grant
                    for grant in grants
                    if grant.profile_id == profile.profile_id
                    and (grant.expires_at is None or grant.expires_at > now)
                    and (
                        (grant.scope_type == "work" and grant.task_head_id == task_head_id)
                        or grant.scope_type == "project"
                    )
                ]
                applicable.sort(
                    key=lambda grant: (
                        0 if grant.scope_type == "work" else 1,
                        grant.grant_id,
                    )
                )
                if applicable:
                    selected_grant = applicable[0]
                    authorization_scope = selected_grant.scope_type
                    effective_roles &= set(
                        loads_json(selected_grant.allowed_roles_json, [])
                    )
                if profile.owner_user_id != viewer_user_id and not applicable:
                    continue
            selector = loads_json(profile.worker_selector_json, {})
            worker_ids = selector.get("worker_ids", []) if isinstance(selector, dict) else []
            candidates.append(
                AssignmentCandidate(
                    profile_id=profile.profile_id,
                    provider=profile.provider,
                    status=profile.status,
                    allowed_roles=frozenset(effective_roles),
                    capabilities=frozenset(loads_json(profile.capabilities_json, [])),
                    worker_ids=frozenset(worker_ids),
                    max_concurrency=profile.max_concurrency,
                    active_assignments=int(active_counts.get(profile.profile_id, 0)),
                    authorization_scope=authorization_scope,
                    cost_priority=profile.cost_priority,
                    model_policy=normalize_model_policy(loads_json(profile.model_policy_json, {})),
                )
            )
        return explain_assignment(
            AssignmentRequest(
                role=role,
                required_capabilities=frozenset(required_capabilities),
                reachable_worker_ids=frozenset(reachable_worker_ids),
                preferred_providers=tuple(preferred_providers),
            ),
            candidates,
        )

    def _require_profile(self, space_id: str, profile_id: str) -> AgentProfile:
        profile = (
            self.db.query(AgentProfile)
            .filter(
                AgentProfile.space_id == space_id,
                AgentProfile.profile_id == profile_id,
            )
            .one_or_none()
        )
        if profile is None:
            raise AgentPoolServiceError("AGENT_PROFILE_NOT_FOUND")
        return profile

    def _require_project(self, space_id: str, project_id: str) -> WorkProject:
        project = (
            self.db.query(WorkProject)
            .filter(
                WorkProject.space_id == space_id,
                WorkProject.project_id == project_id,
            )
            .one_or_none()
        )
        if project is None:
            raise AgentPoolServiceError("PROJECT_NOT_FOUND")
        return project

    def _load_replay(
        self,
        space_id: str,
        actor_id: str,
        mutation_id: str,
        operation: str,
        request: dict[str, object],
    ) -> dict[str, object] | None:
        receipt = (
            self.db.query(WorkMutationReceipt)
            .filter(
                WorkMutationReceipt.space_id == space_id,
                WorkMutationReceipt.mutation_id == mutation_id,
            )
            .one_or_none()
        )
        if receipt is None:
            return None
        if (
            receipt.actor_class != "user"
            or receipt.actor_id != actor_id
            or receipt.operation != operation
            or receipt.request_sha256 != canonical_sha256(request)
        ):
            raise AgentPoolServiceError("ORCHESTRATION_MUTATION_ID_REUSED")
        value = json.loads(receipt.response_json)
        if not isinstance(value, dict):
            raise AgentPoolServiceError("ORCHESTRATION_RECEIPT_INVALID")
        return value

    def _store_receipt(
        self,
        space_id: str,
        actor_id: str,
        mutation_id: str,
        operation: str,
        request: dict[str, object],
        response: dict[str, object],
        target_type: str,
        target_id: str,
        target_version: int,
    ) -> None:
        response_json = json.dumps(
            response, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        response_bytes = len(response_json.encode("utf-8"))
        if response_bytes > 64 * 1024:
            raise AgentPoolServiceError("ORCHESTRATION_RECEIPT_TOO_LARGE")
        self.db.add(
            WorkMutationReceipt(
                receipt_id=new_id("wmr"),
                space_id=space_id,
                mutation_id=mutation_id,
                actor_class="user",
                actor_id=actor_id,
                operation=operation,
                request_sha256=canonical_sha256(request),
                response_json=response_json,
                response_bytes=response_bytes,
                http_status=200,
                target_type=target_type,
                target_id=target_id,
                target_version=target_version,
            )
        )
        self.db.flush()


def assignment_payload(explanation: AssignmentExplanation) -> dict[str, object]:
    return {
        "schema": "orchestration.assignment-explanation.v1",
        "selected_profile_id": explanation.selected_profile_id,
        "selected_worker_id": explanation.selected_worker_id,
        "selected_model": explanation.selected_model,
        "candidates": [asdict(item) for item in explanation.candidates],
    }


__all__ = [
    "AgentPoolService",
    "AgentPoolServiceError",
    "PROJECT_CAPABILITIES",
    "assignment_payload",
    "normalize_model_policy",
    "resolve_profile_model",
]
