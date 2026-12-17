from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.database import reset_database
from app.core.resource_access import grant_project_creator, grant_worker_creator
from app.core.security import hash_token
from app.core.work_graph import canonical_sha256
from app.factory import create_app
from app.models import (
    AgentGrant,
    AgentProfile,
    AgentSession,
    AgentTask,
    AgentTaskExecution,
    Event,
    Job,
    RepositoryRef,
    RuntimeConversation,
    RuntimeInstance,
    Space,
    SpaceMembership,
    User,
    WorkCheckpoint,
    WorkExecutionLink,
    WorkHandoff,
    WorkHandoffReceipt,
    WorkProject,
    WorkRun,
    WorkStep,
    WorkStepLease,
    WorkTaskHead,
    WorkTaskRevision,
    Worker,
    WorkspaceBinding,
    utcnow,
)
from tests.conftest import auth_headers, bootstrap_owner, login


@pytest.fixture()
def agent_pool_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    db_path = tmp_path / "agenthub-agent-pool.db"
    monkeypatch.setenv(
        "AGENTHUB_DATABASE_URL", f"sqlite+pysqlite:///{db_path.as_posix()}"
    )
    monkeypatch.setenv("AGENTHUB_BOOTSTRAP_TOKEN", "bootstrap-test-token")
    monkeypatch.setenv("AGENTHUB_COOKIE_SECURE", "false")
    monkeypatch.setenv("AGENTHUB_RATE_LIMIT_ENABLED", "false")
    monkeypatch.setenv("AGENTHUB_ORCHESTRATION_V1_API_ENABLED", "true")
    monkeypatch.setenv("AGENTHUB_ORCHESTRATION_V1_WRITES_ENABLED", "true")
    monkeypatch.setenv("AGENTHUB_FILE_TRANSFER_DIR", str(tmp_path / "transfers"))
    app = create_app()
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.state.db_engine.dispose()


def _create_project(client: TestClient, space_id: str, user_id: str) -> str:
    project_id = "wpr-agent-pool"
    with client.app.state.SessionLocal() as db:
        db.add(
            WorkProject(
                project_id=project_id,
                space_id=space_id,
                name="Agent Pool",
                created_by=user_id,
            )
        )
        db.flush()
        grant_project_creator(db, db.get(WorkProject, project_id), user_id)
        db.commit()
    return project_id


def _seed_leasable_step(client: TestClient, space_id: str, user_id: str) -> None:
    criteria = [
        {"key": "tests", "text": "Tests pass", "verification_contract": "automated_test"}
    ]
    with client.app.state.SessionLocal() as db:
        db.add(
            Worker(
                space_id=space_id,
                worker_id="worker-lease-api",
                machine_name="Lease API worker",
                os="linux",
                token_hash=hash_token("lease-api-worker-token"),
                reachable_backends_json='["codex"]',
                workspace_roots_json='["/work"]',
                capabilities_json="{}",
                status="online",
            )
        )
        db.add(
            WorkProject(
                project_id="wpr-lease-api",
                space_id=space_id,
                name="Lease API",
                created_by=user_id,
            )
        )
        db.add(
            AgentSession(
                space_id=space_id,
                session_id="session-lease-api",
                backend="codex",
                worker_id="worker-lease-api",
                workspace_root="/work/agenthub",
                project_name="agenthub",
                runtime_session_ref="codex-lease-api",
                status="ready",
            )
        )
        db.add(
            RuntimeConversation(
                conversation_id="cnv-lease-api",
                space_id=space_id,
                provider="codex",
                provider_scope_ref="worker-lease-api",
                provider_conversation_ref="codex-lease-api",
                compat_session_id="session-lease-api",
                active_generation=3,
            )
        )
        db.flush()
        db.add_all(
            [
                AgentTask(
                    space_id=space_id,
                    task_id="tsk-lease-api",
                    title="Lease through API",
                    brief_markdown="Verify the public orchestration boundary",
                    success_criteria_markdown="Tests pass",
                    status="running",
                    created_by=user_id,
                ),
                RepositoryRef(
                    repository_ref_id="rrf-lease-api",
                    space_id=space_id,
                    project_id="wpr-lease-api",
                    remote_fingerprint="f" * 64,
                    base_commit="a" * 40,
                    created_by_actor_class="user",
                    created_by_actor_id=user_id,
                ),
            ]
        )
        db.flush()
        db.add(
            WorkspaceBinding(
                workspace_binding_id="wbd-lease-api",
                space_id=space_id,
                project_id="wpr-lease-api",
                repository_ref_id="rrf-lease-api",
                worker_id="worker-lease-api",
                workspace_root="/work/agenthub",
                workspace_root_key="b" * 64,
                remote_fingerprint="f" * 64,
                observed_base_commit="a" * 40,
                state="active",
                created_by_actor_class="worker",
                created_by_actor_id="worker-lease-api",
            )
        )
        db.add(
            RuntimeInstance(
                runtime_id="rtm-lease-api",
                space_id=space_id,
                conversation_id="cnv-lease-api",
                generation=3,
                owner_worker_id="worker-lease-api",
                adapter_name="codex",
                adapter_version="1",
                protocol_version="1",
                lifecycle_state="active",
            )
        )
        db.add(
            WorkTaskHead(
                task_head_id="wth-lease-api",
                space_id=space_id,
                project_id="wpr-lease-api",
                task_id="tsk-lease-api",
                current_task_revision_id="wtr-lease-api",
                current_run_id=None,
            )
        )
        db.add(
            WorkTaskRevision(
                task_revision_id="wtr-lease-api",
                space_id=space_id,
                task_head_id="wth-lease-api",
                project_id="wpr-lease-api",
                task_id="tsk-lease-api",
                revision_number=1,
                canonical_title="Lease through API",
                canonical_brief_markdown="Verify the public orchestration boundary",
                acceptance_criteria_json='[{"key":"tests","text":"Tests pass","verification_contract":"automated_test"}]',
                criterion_schema_version=1,
                criterion_digest=canonical_sha256(criteria),
                envelope_sha256=canonical_sha256({"task": "lease-api"}),
                source_classification="created",
                created_by_actor_class="user",
                created_by_actor_id=user_id,
            )
        )
        db.flush()
        db.add(
            WorkRun(
                run_id="wrn-lease-api",
                space_id=space_id,
                project_id="wpr-lease-api",
                task_head_id="wth-lease-api",
                task_id="tsk-lease-api",
                based_on_task_version=1,
                task_revision_id="wtr-lease-api",
                task_revision_digest=canonical_sha256({"task": "lease-api"}),
                criterion_snapshot_digest=canonical_sha256(criteria),
                revision=1,
                version=1,
                state="active",
            )
        )
        db.flush()
        head = db.get(WorkTaskHead, "wth-lease-api")
        assert head is not None
        head.current_run_id = "wrn-lease-api"
        db.add(
            WorkStep(
                step_id="wst-lease-api",
                space_id=space_id,
                run_id="wrn-lease-api",
                key="implement",
                kind="implement",
                title="Implement",
                objective_markdown="Implement safely",
                required_capabilities_json='["code","git"]',
                authority_policy_json='{"ceiling":"write_workspace"}',
                execution_state="not_started",
            )
        )
        db.add(
            AgentProfile(
                profile_id="apf-lease-api",
                space_id=space_id,
                display_name="Codex API Builder",
                owner_type="space",
                provider="codex",
                worker_selector_json='{"worker_ids":["worker-lease-api"]}',
                capabilities_json='["code","git"]',
                allowed_roles_json='["implementer"]',
                max_concurrency=1,
                cost_priority=10,
                status="ready",
                created_by=user_id,
            )
        )
        db.flush()
        grant_project_creator(db, db.get(WorkProject, "wpr-lease-api"), user_id)
        grant_worker_creator(db, db.query(Worker).filter(Worker.worker_id == "worker-lease-api", Worker.space_id == space_id).one(), user_id)
        db.commit()


def _profile_payload(*, mutation_id: str, name: str, provider: str) -> dict[str, object]:
    return {
        "mutation_id": mutation_id,
        "expected_version": 0,
        "display_name": name,
        "owner_type": "space",
        "provider": provider,
        "worker_selector": {"worker_ids": ["worker-a"]},
        "capabilities": ["code", "git"],
        "allowed_roles": ["implementer"],
        "max_concurrency": 2,
        "cost_priority": 20,
        "status": "ready",
    }


def _lease_payload(mutation_id: str = "mut-worker-fenced-acquire") -> dict[str, object]:
    return {
        "mutation_id": mutation_id,
        "expected_version": 1,
        "attempt_number": 1,
        "profile_id": "apf-lease-api",
        "worker_id": "worker-lease-api",
        "runtime_id": "rtm-lease-api",
        "runtime_generation": 3,
        "role": "implementer",
        "lease_ttl_seconds": 300,
        "handoff_id": None,
        "observed_handoff_sha256": None,
    }


def _convert_profile_to_granted_personal(
    client: TestClient, *, space_id: str, user_id: str
) -> None:
    with client.app.state.SessionLocal() as db:
        profile = db.get(AgentProfile, "apf-lease-api")
        assert profile is not None
        profile.owner_type = "user"
        profile.owner_user_id = user_id
        db.add(
            AgentGrant(
                grant_id="agr-lease-api",
                space_id=space_id,
                profile_id=profile.profile_id,
                scope_type="project",
                scope_key="project:wpr-lease-api",
                project_id="wpr-lease-api",
                task_head_id=None,
                allowed_roles_json='["implementer"]',
                authority_ceiling="write_workspace",
                state="active",
                created_by=user_id,
            )
        )
        db.commit()


def test_agent_pool_is_disabled_by_default(client: TestClient) -> None:
    auth = bootstrap_owner(client)
    response = client.get(
        "/api/orchestration/v1/agent-profiles", headers=auth_headers(auth)
    )
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "ORCHESTRATION_DISABLED"


def test_owner_can_create_replay_and_list_profiles_without_credentials(
    agent_pool_client: TestClient,
) -> None:
    auth = bootstrap_owner(agent_pool_client)
    payload = _profile_payload(
        mutation_id="mut-profile-codex", name="Codex Builder", provider="codex"
    )

    created = agent_pool_client.post(
        "/api/orchestration/v1/agent-profiles",
        headers=auth_headers(auth),
        json=payload,
    )
    assert created.status_code == 200, created.text
    replay = agent_pool_client.post(
        "/api/orchestration/v1/agent-profiles",
        headers=auth_headers(auth),
        json=payload,
    )
    assert replay.status_code == 200
    assert replay.json() == created.json()

    item = created.json()
    assert item["schema"] == "orchestration.agent-profile.v1"
    assert item["version"] == 1
    assert item["owner_type"] == "space"
    assert item["provider"] == "codex"
    assert "credential" not in created.text.lower()
    assert "secret" not in created.text.lower()

    listed = agent_pool_client.get(
        "/api/orchestration/v1/agent-profiles", headers=auth_headers(auth)
    )
    assert listed.status_code == 200
    assert listed.json()["items"] == [item]

    rejected = agent_pool_client.post(
        "/api/orchestration/v1/agent-profiles",
        headers=auth_headers(auth),
        json={**payload, "mutation_id": "mut-profile-secret", "api_key": "plaintext"},
    )
    assert rejected.status_code == 422
    assert "plaintext" not in rejected.text


def test_cross_space_profiles_are_not_disclosed(agent_pool_client: TestClient) -> None:
    auth = bootstrap_owner(agent_pool_client)
    with agent_pool_client.app.state.SessionLocal() as db:
        db.add(Space(space_id="spc-pool-other", name="Other", slug="pool-other"))
        db.commit()

    created = agent_pool_client.post(
        "/api/orchestration/v1/agent-profiles",
        headers=auth_headers(auth),
        json=_profile_payload(
            mutation_id="mut-profile-visible", name="Visible", provider="codex"
        ),
    )
    assert created.status_code == 200
    foreign_id = "apf-foreign"
    from app.models import AgentProfile

    with agent_pool_client.app.state.SessionLocal() as db:
        db.add(
            AgentProfile(
                profile_id=foreign_id,
                space_id="spc-pool-other",
                display_name="Private foreign profile",
                owner_type="space",
                provider="claude",
                worker_selector_json="{}",
                capabilities_json="[]",
                allowed_roles_json='["planner"]',
                max_concurrency=1,
                cost_priority=10,
                status="ready",
                created_by="usr-other",
            )
        )
        db.commit()

    response = agent_pool_client.get(
        f"/api/orchestration/v1/agent-profiles/{foreign_id}",
        headers=auth_headers(auth),
    )
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "AGENT_PROFILE_NOT_FOUND"
    assert "Private foreign profile" not in response.text


def test_personal_profile_requires_active_scoped_grant_for_assignment(
    agent_pool_client: TestClient,
) -> None:
    auth = bootstrap_owner(agent_pool_client)
    headers = auth_headers(auth)
    space_id = auth["space"]["space_id"]
    user_id = auth["user"]["id"]
    project_id = _create_project(agent_pool_client, space_id, user_id)
    with agent_pool_client.app.state.SessionLocal() as db:
        worker = Worker(space_id=space_id, worker_id="worker-a", machine_name="Assignment target", os="linux", token_hash="assignment-worker-token")
        db.add(worker)
        db.flush()
        grant_worker_creator(db, worker, user_id)
        db.commit()

    profile_payload = {
        **_profile_payload(
            mutation_id="mut-profile-private",
            name="Private OpenCode Reviewer",
            provider="opencode",
        ),
        "owner_type": "user",
        "capabilities": ["review"],
        "allowed_roles": ["reviewer"],
    }
    profile = agent_pool_client.post(
        "/api/orchestration/v1/agent-profiles",
        headers=headers,
        json=profile_payload,
    )
    assert profile.status_code == 200, profile.text

    explain_payload = {
        "role": "reviewer",
        "required_capabilities": ["review"],
        "reachable_worker_ids": ["worker-a"],
    }
    before = agent_pool_client.post(
        f"/api/orchestration/v1/projects/{project_id}/assignment-explanations",
        headers=headers,
        json=explain_payload,
    )
    assert before.status_code == 200, before.text
    assert before.json()["selected_profile_id"] is None
    assert before.json()["candidates"][0]["reason_codes"] == ["not_authorized"]

    grant = agent_pool_client.post(
        f"/api/orchestration/v1/agent-profiles/{profile.json()['profile_id']}/grants",
        headers=headers,
        json={
            "mutation_id": "mut-grant-private-reviewer",
            "expected_version": 0,
            "project_id": project_id,
            "task_head_id": None,
            "allowed_roles": ["reviewer"],
            "authority_ceiling": "write_workspace",
            "expires_at": None,
        },
    )
    assert grant.status_code == 200, grant.text

    after = agent_pool_client.post(
        f"/api/orchestration/v1/projects/{project_id}/assignment-explanations",
        headers=headers,
        json=explain_payload,
    )
    assert after.status_code == 200
    assert after.json()["selected_profile_id"] == profile.json()["profile_id"]
    assert after.json()["selected_worker_id"] == "worker-a"
    assert after.json()["candidates"][0]["authorization_scope"] == "project"

    revoked = agent_pool_client.post(
        f"/api/orchestration/v1/agent-grants/{grant.json()['grant_id']}/revoke",
        headers=headers,
        json={"mutation_id": "mut-revoke-private", "expected_version": 1},
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["version"] == 2

    final = agent_pool_client.post(
        f"/api/orchestration/v1/projects/{project_id}/assignment-explanations",
        headers=headers,
        json=explain_payload,
    )
    assert final.status_code == 200
    assert final.json()["selected_profile_id"] is None
    assert final.json()["candidates"][0]["reason_codes"] == ["not_authorized"]


def test_model_policy_role_default_and_replay(agent_pool_client):
    from app.agent_pool_service import resolve_profile_model
    client = agent_pool_client
    headers = auth_headers(bootstrap_owner(client))
    path = "/api/orchestration/v1/agent-profiles"
    creation = _profile_payload(mutation_id="create-role-model", name="Writer", provider="codex")
    created = client.post(path, headers=headers, json=creation)
    assert created.status_code == 200, created.text
    profile = created.json()
    url = path + "/" + profile["profile_id"]
    update = {"mutation_id": "edit-role-model", "status": "ready", "display_name": "Writer",
              "expected_version": 1, "model_policy": {"default_model": "default-code",
                  "role_models": {"implementer": "team-code"}, "fallback_models": ["local-code"]}}
    for invalid in [{"role_models": {"implementer": "--args"}}, {"role_models": {"other": "abc"}},
                    {"default_model": "a b"}, {"fallback_models": ["x"] * 17}, {"custom": "args"}]:
        denied = client.patch(url, headers=headers, json={**update, "model_policy": invalid})
        assert denied.status_code == 422, denied.text
    first = client.patch(url, headers=headers, json=update)
    assert first.status_code == 200 and first.json()["model_policy"] == update["model_policy"]
    assert client.patch(url, headers=headers, json=update).json() == first.json()
    legacy = {**update, "mutation_id": "legacy", "expected_version": 2, "status": "paused"}
    legacy.pop("model_policy")
    assert client.patch(url, headers=headers, json=legacy).json()["model_policy"] == update["model_policy"]
    with client.app.state.SessionLocal() as db:
        row = db.get(AgentProfile, profile["profile_id"])
        assert resolve_profile_model(row, "implementer") == "team-code"
        assert resolve_profile_model(row, "planner") == "default-code"
        row.model_policy_json = '{"fallback_models":["internal-code"]}'
        assert resolve_profile_model(row, "planner") == "internal-code"


def test_profile_updates_reject_stale_versions(agent_pool_client: TestClient) -> None:
    auth = bootstrap_owner(agent_pool_client)
    headers = auth_headers(auth)
    profile = agent_pool_client.post(
        "/api/orchestration/v1/agent-profiles",
        headers=headers,
        json=_profile_payload(
            mutation_id="mut-profile-versioned", name="Versioned", provider="codex"
        ),
    ).json()

    updated = agent_pool_client.patch(
        f"/api/orchestration/v1/agent-profiles/{profile['profile_id']}",
        headers=headers,
        json={
            "mutation_id": "mut-profile-update",
            "expected_version": 1,
            "display_name": "Paused profile",
            "status": "paused",
        },
    )
    assert updated.status_code == 200
    assert updated.json()["version"] == 2
    stale = agent_pool_client.patch(
        f"/api/orchestration/v1/agent-profiles/{profile['profile_id']}",
        headers=headers,
        json={
            "mutation_id": "mut-profile-stale",
            "expected_version": 1,
            "display_name": "Stale",
            "status": "ready",
        },
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "AGENT_PROFILE_STALE_VERSION"


def test_ungranted_personal_profile_is_private_even_within_same_space(
    agent_pool_client: TestClient,
) -> None:
    owner = bootstrap_owner(agent_pool_client)
    owner_headers = auth_headers(owner)
    project_id = _create_project(agent_pool_client, owner["space"]["space_id"], owner["user"]["id"])
    private_profile = agent_pool_client.post(
        "/api/orchestration/v1/agent-profiles",
        headers=owner_headers,
        json={
            **_profile_payload(
                mutation_id="mut-private-hidden",
                name="Owner private agent",
                provider="opencode",
            ),
            "owner_type": "user",
        },
    )
    assert private_profile.status_code == 200, private_profile.text
    invite = agent_pool_client.post(
        "/api/invites",
        headers=owner_headers,
        json={
            "email": "pool-operator@example.com",
            "role": "operator",
            "expires_in_hours": 1,
        },
    )
    assert invite.status_code == 200
    accepted = agent_pool_client.post(
        "/api/invites/accept",
        json={
            "invite_token": invite.json()["invite_token"],
            "email": "pool-operator@example.com",
            "password": "Correct Horse Battery Staple 42",
        },
    )
    assert accepted.status_code == 200

    with TestClient(agent_pool_client.app) as operator_browser:
        operator = login(operator_browser, "pool-operator@example.com")
        operator_headers = {**auth_headers(operator), "X-AgentHub-Space": owner["space"]["space_id"]}
        with agent_pool_client.app.state.SessionLocal() as db:
            grant_project_creator(db, db.get(WorkProject, project_id), operator["user"]["id"])
            db.commit()
        listed = operator_browser.get(
            "/api/orchestration/v1/agent-profiles", headers=operator_headers
        )
        assert listed.status_code == 200
        assert listed.json()["items"] == []
        hidden = operator_browser.get(
            f"/api/orchestration/v1/agent-profiles/{private_profile.json()['profile_id']}",
            headers=operator_headers,
        )
        assert hidden.status_code == 404
        assert hidden.json()["detail"]["code"] == "AGENT_PROFILE_NOT_FOUND"
        cannot_share = operator_browser.post(
            f"/api/orchestration/v1/agent-profiles/{private_profile.json()['profile_id']}/grants",
            headers=operator_headers,
            json={
                "mutation_id": "mut-foreign-private-grant",
                "expected_version": 0,
                "project_id": project_id,
                "task_head_id": None,
                "allowed_roles": ["implementer"],
                "authority_ceiling": "write_workspace",
                "expires_at": None,
            },
        )
        assert cannot_share.status_code == 404
        assert cannot_share.json()["detail"]["code"] == "AGENT_PROFILE_NOT_FOUND"


def test_project_grant_is_tenant_scoped_and_idempotent(
    agent_pool_client: TestClient,
) -> None:
    owner = bootstrap_owner(agent_pool_client)
    headers = auth_headers(owner)
    project_id = _create_project(
        agent_pool_client, owner["space"]["space_id"], owner["user"]["id"]
    )
    with agent_pool_client.app.state.SessionLocal() as db:
        subject = User(id="usr-project-grantee", email="project-grantee@example.com", password_hash="unused", role="operator")
        db.add(subject)
        db.flush()
        db.add(SpaceMembership(space_id=owner["space"]["space_id"], user_id=subject.id, role="operator"))
        db.commit()
    payload = {
        "mutation_id": "mut-project-grant-owner",
        "expected_version": 0,
        "user_id": "usr-project-grantee",
        "capabilities": ["work.dispatch", "agent.use"],
    }
    created = agent_pool_client.post(
        f"/api/orchestration/v1/projects/{project_id}/grants",
        headers=headers,
        json=payload,
    )
    assert created.status_code == 200, created.text
    replay = agent_pool_client.post(
        f"/api/orchestration/v1/projects/{project_id}/grants",
        headers=headers,
        json=payload,
    )
    assert replay.status_code == 200
    assert replay.json() == created.json()
    listed = agent_pool_client.get(
        f"/api/orchestration/v1/projects/{project_id}/grants", headers=headers
    )
    assert listed.status_code == 200
    assert created.json() in listed.json()["items"]
    assert {item["user_id"] for item in listed.json()["items"]} == {owner["user"]["id"], "usr-project-grantee"}

    foreign_subject = agent_pool_client.post(
        f"/api/orchestration/v1/projects/{project_id}/grants",
        headers=headers,
        json={**payload, "mutation_id": "mut-project-grant-foreign", "user_id": "usr-foreign"},
    )
    assert foreign_subject.status_code == 404
    assert foreign_subject.json()["detail"]["code"] == "PROJECT_GRANT_SUBJECT_NOT_FOUND"


def test_step_lease_api_acquires_lists_replays_and_revokes(
    agent_pool_client: TestClient,
) -> None:
    auth = bootstrap_owner(agent_pool_client)
    headers = auth_headers(auth)
    _seed_leasable_step(
        agent_pool_client, auth["space"]["space_id"], auth["user"]["id"]
    )
    payload = {
        "mutation_id": "mut-lease-api-acquire",
        "expected_version": 1,
        "attempt_number": 1,
        "profile_id": "apf-lease-api",
        "worker_id": "worker-lease-api",
        "runtime_id": "rtm-lease-api",
        "runtime_generation": 3,
        "role": "implementer",
        "lease_ttl_seconds": 300,
        "handoff_id": None,
        "observed_handoff_sha256": None,
    }
    created = agent_pool_client.post(
        "/api/orchestration/v1/work-steps/wst-lease-api/leases",
        headers=headers,
        json=payload,
    )
    assert created.status_code == 200, created.text
    replay = agent_pool_client.post(
        "/api/orchestration/v1/work-steps/wst-lease-api/leases",
        headers=headers,
        json=payload,
    )
    assert replay.status_code == 200
    assert replay.json() == created.json()
    assert created.json()["schema"] == "orchestration.work-step-lease.v1"
    assert created.json()["runtime_generation"] == 3

    listed = agent_pool_client.get(
        "/api/orchestration/v1/work-steps/wst-lease-api/leases", headers=headers
    )
    assert listed.status_code == 200
    assert listed.json()["items"] == [created.json()]

    revoked = agent_pool_client.post(
        f"/api/orchestration/v1/work-step-leases/{created.json()['lease_id']}/revoke",
        headers=headers,
        json={
            "mutation_id": "mut-lease-api-revoke",
            "expected_version": 1,
            "reason": "operator_override",
        },
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["state"] == "revoked"
    assert revoked.json()["version"] == 2

    stale = agent_pool_client.post(
        f"/api/orchestration/v1/work-step-leases/{created.json()['lease_id']}/revoke",
        headers=headers,
        json={
            "mutation_id": "mut-lease-api-stale",
            "expected_version": 1,
            "reason": "stale",
        },
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "STEP_LEASE_STALE_LEASE_VERSION"


def test_run_readiness_api_exposes_server_owned_dependency_state(
    agent_pool_client: TestClient,
) -> None:
    auth = bootstrap_owner(agent_pool_client)
    headers = auth_headers(auth)
    _seed_leasable_step(
        agent_pool_client,
        auth["space"]["space_id"],
        auth["user"]["id"],
    )

    response = agent_pool_client.get(
        "/api/orchestration/v1/work-runs/wrn-lease-api/readiness",
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["schema"] == "orchestration.run-readiness.v1"
    assert body["run_state"] == "active"
    assert body["dispatchable"] is True
    assert body["ready_step_ids"] == ["wst-lease-api"]
    assert body["steps"] == [
        {
            "step_id": "wst-lease-api",
            "step_version": 1,
            "execution_state": "not_started",
            "status": "ready",
            "reason_codes": [],
            "blocking_step_ids": [],
        }
    ]
    assert "/work/agenthub" not in response.text


def test_run_control_api_starts_pauses_resumes_and_cancels(
    agent_pool_client: TestClient,
) -> None:
    auth = bootstrap_owner(agent_pool_client)
    headers = auth_headers(auth)
    _seed_leasable_step(
        agent_pool_client,
        auth["space"]["space_id"],
        auth["user"]["id"],
    )
    start_payload = {
        "mutation_id": "mut-api-run-start",
        "expected_run_version": 1,
        "expected_version": 0,
    }
    started = agent_pool_client.post(
        "/api/orchestration/v1/work-runs/wrn-lease-api/start",
        headers=headers,
        json=start_payload,
    )
    assert started.status_code == 200, started.text
    assert started.json()["state"] == "running"
    assert {
        key: started.json()[key]
        for key in (
            "max_attempts",
            "max_cost_units",
            "reserved_attempts",
            "reserved_cost_units",
            "budget_revision",
        )
    } == {
        "max_attempts": 8,
        "max_cost_units": 8000,
        "reserved_attempts": 0,
        "reserved_cost_units": 0,
        "budget_revision": 0,
    }
    replay = agent_pool_client.post(
        "/api/orchestration/v1/work-runs/wrn-lease-api/start",
        headers=headers,
        json=start_payload,
    )
    assert replay.status_code == 200
    assert replay.json() == started.json()

    paused = agent_pool_client.post(
        "/api/orchestration/v1/work-runs/wrn-lease-api/pause",
        headers=headers,
        json={
            "mutation_id": "mut-api-run-pause",
            "expected_version": 1,
            "reason": "operator_pause",
        },
    )
    assert paused.status_code == 200, paused.text
    assert (paused.json()["state"], paused.json()["version"]) == ("paused", 2)
    current = agent_pool_client.get(
        "/api/orchestration/v1/work-runs/wrn-lease-api/control",
        headers=headers,
    )
    assert current.status_code == 200
    assert current.json() == paused.json()

    resumed = agent_pool_client.post(
        "/api/orchestration/v1/work-runs/wrn-lease-api/resume",
        headers=headers,
        json={
            "mutation_id": "mut-api-run-resume",
            "expected_version": 2,
            "reason": "operator_resume",
        },
    )
    assert resumed.status_code == 200, resumed.text
    cancelled = agent_pool_client.post(
        "/api/orchestration/v1/work-runs/wrn-lease-api/cancel",
        headers=headers,
        json={
            "mutation_id": "mut-api-run-cancel",
            "expected_version": 3,
            "reason": "operator_cancelled",
        },
    )
    assert cancelled.status_code == 200, cancelled.text
    assert (cancelled.json()["state"], cancelled.json()["version"]) == (
        "cancelled",
        4,
    )


def test_run_budget_api_requires_versioned_human_update_before_overage(
    agent_pool_client: TestClient,
) -> None:
    auth = bootstrap_owner(agent_pool_client)
    headers = auth_headers(auth)
    _seed_leasable_step(
        agent_pool_client,
        auth["space"]["space_id"],
        auth["user"]["id"],
    )
    started = agent_pool_client.post(
        "/api/orchestration/v1/work-runs/wrn-lease-api/start",
        headers=headers,
        json={
            "mutation_id": "mut-api-budget-start",
            "expected_run_version": 1,
            "expected_version": 0,
            "max_attempts": 1,
            "max_cost_units": 0,
        },
    )
    assert started.status_code == 200, started.text
    blocked = agent_pool_client.post(
        "/api/orchestration/v1/work-runs/wrn-lease-api/dispatch",
        headers=headers,
        json={
            "mutation_id": "mut-api-budget-blocked",
            "expected_run_version": 1,
            "expected_control_version": 1,
            "max_steps": 1,
            "lease_ttl_seconds": 300,
        },
    )
    assert blocked.status_code == 200, blocked.text
    assert blocked.json()["decisions"][0]["reason_codes"] == ["budget_exhausted"]

    update_payload = {
        "mutation_id": "mut-api-budget-approve",
        "expected_version": 1,
        "max_attempts": 1,
        "max_cost_units": 10,
        "reason": "owner_approved_initial_attempt",
    }
    updated = agent_pool_client.post(
        "/api/orchestration/v1/work-runs/wrn-lease-api/budget",
        headers=headers,
        json=update_payload,
    )
    assert updated.status_code == 200, updated.text
    assert (
        updated.json()["version"],
        updated.json()["max_cost_units"],
        updated.json()["budget_revision"],
    ) == (2, 10, 1)
    replay = agent_pool_client.post(
        "/api/orchestration/v1/work-runs/wrn-lease-api/budget",
        headers=headers,
        json=update_payload,
    )
    assert replay.status_code == 200
    assert replay.json() == updated.json()

    dispatched = agent_pool_client.post(
        "/api/orchestration/v1/work-runs/wrn-lease-api/dispatch",
        headers=headers,
        json={
            "mutation_id": "mut-api-budget-dispatch",
            "expected_run_version": 1,
            "expected_control_version": 2,
            "max_steps": 1,
            "lease_ttl_seconds": 300,
        },
    )
    assert dispatched.status_code == 200, dispatched.text
    assert dispatched.json()["state"] == "dispatched"
    current = agent_pool_client.get(
        "/api/orchestration/v1/work-runs/wrn-lease-api/control",
        headers=headers,
    )
    assert current.status_code == 200
    assert (
        current.json()["reserved_attempts"],
        current.json()["reserved_cost_units"],
        current.json()["budget_revision"],
    ) == (1, 10, 2)


def test_foreign_space_member_cannot_read_or_mutate_run_control(
    agent_pool_client: TestClient,
) -> None:
    auth = bootstrap_owner(agent_pool_client)
    primary_headers = auth_headers(auth)
    _seed_leasable_step(
        agent_pool_client,
        auth["space"]["space_id"],
        auth["user"]["id"],
    )
    started = agent_pool_client.post(
        "/api/orchestration/v1/work-runs/wrn-lease-api/start",
        headers=primary_headers,
        json={
            "mutation_id": "mut-api-run-tenant-start",
            "expected_run_version": 1,
            "expected_version": 0,
        },
    )
    assert started.status_code == 200, started.text

    with agent_pool_client.app.state.SessionLocal() as db:
        db.add(Space(space_id="spc-control-other", name="Other", slug="control-other"))
        db.flush()
        db.add(
            SpaceMembership(
                space_id="spc-control-other",
                user_id=auth["user"]["id"],
                role="owner",
            )
        )
        db.commit()

    foreign_headers = {
        **primary_headers,
        "X-AgentHub-Space": "spc-control-other",
    }
    current = agent_pool_client.get(
        "/api/orchestration/v1/work-runs/wrn-lease-api/control",
        headers=foreign_headers,
    )
    assert current.status_code == 404
    assert current.json()["detail"]["code"] == "RESOURCE_ACCESS_DENIED"
    paused = agent_pool_client.post(
        "/api/orchestration/v1/work-runs/wrn-lease-api/pause",
        headers=foreign_headers,
        json={
            "mutation_id": "mut-api-run-tenant-pause",
            "expected_version": 1,
            "reason": "foreign_space",
        },
    )
    assert paused.status_code == 404
    assert paused.json()["detail"]["code"] == "RESOURCE_ACCESS_DENIED"
    assert started.json()["control_id"] not in paused.text
    budget = agent_pool_client.post(
        "/api/orchestration/v1/work-runs/wrn-lease-api/budget",
        headers=foreign_headers,
        json={
            "mutation_id": "mut-api-run-tenant-budget",
            "expected_version": 1,
            "max_attempts": 9,
            "max_cost_units": 9000,
            "reason": "foreign_space",
        },
    )
    assert budget.status_code == 404
    assert budget.json()["detail"]["code"] == "RESOURCE_ACCESS_DENIED"
    assert started.json()["control_id"] not in budget.text


def test_run_dispatch_api_assigns_ready_step_without_client_runtime_ids(
    agent_pool_client: TestClient,
) -> None:
    auth = bootstrap_owner(agent_pool_client)
    headers = auth_headers(auth)
    _seed_leasable_step(
        agent_pool_client,
        auth["space"]["space_id"],
        auth["user"]["id"],
    )
    started = agent_pool_client.post(
        "/api/orchestration/v1/work-runs/wrn-lease-api/start",
        headers=headers,
        json={
            "mutation_id": "mut-api-auto-dispatch-start",
            "expected_run_version": 1,
            "expected_version": 0,
        },
    )
    assert started.status_code == 200, started.text
    payload = {
        "mutation_id": "mut-api-auto-dispatch",
        "expected_run_version": 1,
        "expected_control_version": 1,
        "max_steps": 8,
        "lease_ttl_seconds": 300,
    }
    response = agent_pool_client.post(
        "/api/orchestration/v1/work-runs/wrn-lease-api/dispatch",
        headers=headers,
        json=payload,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert (
        body["schema"],
        body["state"],
        body["ready_step_count"],
        body["evaluated_step_count"],
        body["dispatched_count"],
    ) == ("orchestration.run-dispatch.v1", "dispatched", 1, 1, 1)
    assert body["decisions"] == [
        {
            "step_id": "wst-lease-api",
            "step_version": 2,
            "role": "implementer",
            "state": "dispatched",
            "selected_profile_id": "apf-lease-api",
            "selected_worker_id": "worker-lease-api",
            "selected_runtime_id": "rtm-lease-api",
            "selected_runtime_generation": 3,
            "lease_id": body["decisions"][0]["lease_id"],
            "reason_codes": [],
        }
    ]
    replay = agent_pool_client.post(
        "/api/orchestration/v1/work-runs/wrn-lease-api/dispatch",
        headers=headers,
        json=payload,
    )
    assert replay.status_code == 200
    assert replay.json() == body


def test_worker_claim_and_completion_require_and_release_step_lease(
    agent_pool_client: TestClient,
) -> None:
    auth = bootstrap_owner(agent_pool_client)
    headers = auth_headers(auth)
    _seed_leasable_step(
        agent_pool_client, auth["space"]["space_id"], auth["user"]["id"]
    )
    created = agent_pool_client.post(
        "/api/orchestration/v1/work-steps/wst-lease-api/leases",
        headers=headers,
        json=_lease_payload(),
    )
    assert created.status_code == 200, created.text
    worker_headers = {"Authorization": "Bearer lease-api-worker-token"}
    claimed = agent_pool_client.post(
        "/api/internal/jobs/claim",
        headers=worker_headers,
        json={"worker_id": "worker-lease-api"},
    )
    assert claimed.status_code == 200, claimed.text

    assert claimed.json()["job"]["job_id"] == created.json()["job_id"]
    assert claimed.json()["job"]["payload"]["work_execution"]["lease_epoch"] == 1

    completed = agent_pool_client.post(
        f"/api/internal/jobs/{created.json()['job_id']}/complete",
        headers=worker_headers,
        json={"worker_id": "worker-lease-api", "result_text": "Verified result"},
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["job"]["status"] == "succeeded"
    leases = agent_pool_client.get(
        "/api/orchestration/v1/work-steps/wst-lease-api/leases", headers=headers
    )
    assert leases.status_code == 200
    assert leases.json()["items"][0]["state"] == "released"
    assert leases.json()["items"][0]["terminal_reason"] == "job_succeeded"

    with agent_pool_client.app.state.SessionLocal() as db:
        step = db.get(WorkStep, "wst-lease-api")
        execution = (
            db.query(AgentTaskExecution)
            .filter(AgentTaskExecution.job_id == created.json()["job_id"])
            .one()
        )
        lease = db.get(WorkStepLease, created.json()["lease_id"])
        assert step is not None and lease is not None
        terminal_snapshot = (step.version, execution.status, lease.version, lease.state)

    duplicate = agent_pool_client.post(
        f"/api/internal/jobs/{created.json()['job_id']}/complete",
        headers=worker_headers,
        json={"worker_id": "worker-lease-api", "result_text": "Duplicate result"},
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"]["code"] == "JOB_STATE_INVALID"
    with agent_pool_client.app.state.SessionLocal() as db:
        step = db.get(WorkStep, "wst-lease-api")
        execution = (
            db.query(AgentTaskExecution)
            .filter(AgentTaskExecution.job_id == created.json()["job_id"])
            .one()
        )
        lease = db.get(WorkStepLease, created.json()["lease_id"])
        assert step is not None and lease is not None
        assert (step.version, execution.status, lease.version, lease.state) == terminal_snapshot


def test_late_worker_completion_materializes_expired_lease_and_fails_closed(
    agent_pool_client: TestClient,
) -> None:
    auth = bootstrap_owner(agent_pool_client)
    headers = auth_headers(auth)
    _seed_leasable_step(
        agent_pool_client, auth["space"]["space_id"], auth["user"]["id"]
    )
    created = agent_pool_client.post(
        "/api/orchestration/v1/work-steps/wst-lease-api/leases",
        headers=headers,
        json=_lease_payload("mut-expired-worker-attempt"),
    )
    assert created.status_code == 200, created.text
    worker_headers = {"Authorization": "Bearer lease-api-worker-token"}
    claimed = agent_pool_client.post(
        "/api/internal/jobs/claim",
        headers=worker_headers,
        json={"worker_id": "worker-lease-api"},
    )
    assert claimed.status_code == 200, claimed.text

    with agent_pool_client.app.state.SessionLocal() as db:
        lease = db.get(WorkStepLease, created.json()["lease_id"])
        assert lease is not None
        lease.expires_at = utcnow() - timedelta(seconds=1)
        db.commit()

    completed = agent_pool_client.post(
        f"/api/internal/jobs/{created.json()['job_id']}/complete",
        headers=worker_headers,
        json={"worker_id": "worker-lease-api", "result_text": "Too late"},
    )
    assert completed.status_code == 409
    assert completed.json()["detail"]["code"] == "STEP_LEASE_INACTIVE"

    with agent_pool_client.app.state.SessionLocal() as db:
        lease = db.get(WorkStepLease, created.json()["lease_id"])
        job = db.query(Job).filter(Job.job_id == created.json()["job_id"]).one()
        execution = (
            db.query(AgentTaskExecution)
            .filter(AgentTaskExecution.job_id == created.json()["job_id"])
            .one()
        )
        step = db.get(WorkStep, "wst-lease-api")
        head = db.get(WorkTaskHead, "wth-lease-api")
        assert lease is not None and step is not None and head is not None
        assert (lease.state, lease.terminal_reason) == ("expired", "lease_expired")
        assert (job.status, execution.status) == ("failed", "failed")
        assert (step.execution_state, step.terminal_reason) == (
            "blocked",
            "lease_expired",
        )
        assert (head.execution_state, head.attention_state) == ("blocked", "blocked")
        assert (
            db.query(Event)
            .filter(Event.event_type == "orchestration.step_lease.expired")
            .count()
        ) == 1


def test_runtime_generation_replacement_fences_queued_work_job(
    agent_pool_client: TestClient,
) -> None:
    auth = bootstrap_owner(agent_pool_client)
    headers = auth_headers(auth)
    _seed_leasable_step(
        agent_pool_client, auth["space"]["space_id"], auth["user"]["id"]
    )
    created = agent_pool_client.post(
        "/api/orchestration/v1/work-steps/wst-lease-api/leases",
        headers=headers,
        json=_lease_payload("mut-runtime-replaced-acquire"),
    )
    assert created.status_code == 200, created.text

    with agent_pool_client.app.state.SessionLocal() as db:
        runtime = db.get(RuntimeInstance, "rtm-lease-api")
        conversation = db.get(RuntimeConversation, "cnv-lease-api")
        assert runtime is not None and conversation is not None
        runtime.lifecycle_state = "fenced"
        conversation.active_generation = 4
        db.commit()

    claimed = agent_pool_client.post(
        "/api/internal/jobs/claim",
        headers={"Authorization": "Bearer lease-api-worker-token"},
        json={"worker_id": "worker-lease-api"},
    )
    assert claimed.status_code == 204
    with agent_pool_client.app.state.SessionLocal() as db:
        job = db.query(Job).filter(Job.job_id == created.json()["job_id"]).one_or_none()
        lease = db.get(WorkStepLease, created.json()["lease_id"])
        step = db.get(WorkStep, "wst-lease-api")
        execution = (
            db.query(AgentTaskExecution)
            .filter(AgentTaskExecution.job_id == created.json()["job_id"])
            .one()
        )
        assert job is not None and lease is not None and step is not None
        assert (job.status, job.error_text) == ("failed", "STEP_LEASE_RUNTIME_FENCED")
        assert execution.status == "failed"
        assert (lease.state, lease.terminal_reason) == (
            "revoked",
            "STEP_LEASE_RUNTIME_FENCED",
        )
        assert (step.execution_state, step.terminal_reason) == (
            "blocked",
            "STEP_LEASE_RUNTIME_FENCED",
        )


def test_worker_failure_releases_lease_without_snapshot_retry(
    agent_pool_client: TestClient,
) -> None:
    auth = bootstrap_owner(agent_pool_client)
    headers = auth_headers(auth)
    _seed_leasable_step(
        agent_pool_client, auth["space"]["space_id"], auth["user"]["id"]
    )
    created = agent_pool_client.post(
        "/api/orchestration/v1/work-steps/wst-lease-api/leases",
        headers=headers,
        json=_lease_payload("mut-worker-failure-acquire"),
    )
    assert created.status_code == 200, created.text
    worker_headers = {"Authorization": "Bearer lease-api-worker-token"}
    claimed = agent_pool_client.post(
        "/api/internal/jobs/claim",
        headers=worker_headers,
        json={"worker_id": "worker-lease-api"},
    )
    assert claimed.status_code == 200, claimed.text
    failed = agent_pool_client.post(
        f"/api/internal/jobs/{created.json()['job_id']}/fail",
        headers=worker_headers,
        json={"worker_id": "worker-lease-api", "error_text": "Agent exited"},
    )
    assert failed.status_code == 200, failed.text
    assert failed.json()["job"]["status"] == "failed"
    with agent_pool_client.app.state.SessionLocal() as db:
        job = db.query(Job).filter(Job.job_id == created.json()["job_id"]).one()
        lease = db.get(WorkStepLease, created.json()["lease_id"])
        assert lease is not None
        assert "_snapshot_retry_attempt" not in json.loads(job.payload_json)
        assert (lease.state, lease.terminal_reason) == ("released", "job_failed")


def test_revoked_personal_grant_fences_job_before_claim(
    agent_pool_client: TestClient,
) -> None:
    auth = bootstrap_owner(agent_pool_client)
    headers = auth_headers(auth)
    space_id = auth["space"]["space_id"]
    user_id = auth["user"]["id"]
    _seed_leasable_step(agent_pool_client, space_id, user_id)
    _convert_profile_to_granted_personal(
        agent_pool_client, space_id=space_id, user_id=user_id
    )
    created = agent_pool_client.post(
        "/api/orchestration/v1/work-steps/wst-lease-api/leases",
        headers=headers,
        json=_lease_payload("mut-personal-grant-acquire"),
    )
    assert created.status_code == 200, created.text

    with agent_pool_client.app.state.SessionLocal() as db:
        grant = db.get(AgentGrant, "agr-lease-api")
        assert grant is not None
        grant.state = "revoked"
        grant.version += 1
        grant.revoked_at = utcnow()
        grant.updated_at = utcnow()
        db.commit()

    claimed = agent_pool_client.post(
        "/api/internal/jobs/claim",
        headers={"Authorization": "Bearer lease-api-worker-token"},
        json={"worker_id": "worker-lease-api"},
    )
    assert claimed.status_code == 204
    with agent_pool_client.app.state.SessionLocal() as db:
        job = db.query(Job).filter(Job.job_id == created.json()["job_id"]).one_or_none()
        lease = db.get(WorkStepLease, created.json()["lease_id"])
        assert job is not None and lease is not None
        assert (job.status, job.error_text) == (
            "failed",
            "STEP_LEASE_AGENT_NOT_AUTHORIZED",
        )
        assert (lease.state, lease.terminal_reason) == (
            "revoked",
            "STEP_LEASE_AGENT_NOT_AUTHORIZED",
        )


def test_revoked_personal_grant_fences_running_job_before_completion(
    agent_pool_client: TestClient,
) -> None:
    auth = bootstrap_owner(agent_pool_client)
    headers = auth_headers(auth)
    space_id = auth["space"]["space_id"]
    user_id = auth["user"]["id"]
    _seed_leasable_step(agent_pool_client, space_id, user_id)
    _convert_profile_to_granted_personal(
        agent_pool_client, space_id=space_id, user_id=user_id
    )
    created = agent_pool_client.post(
        "/api/orchestration/v1/work-steps/wst-lease-api/leases",
        headers=headers,
        json=_lease_payload("mut-running-grant-acquire"),
    )
    assert created.status_code == 200, created.text
    worker_headers = {"Authorization": "Bearer lease-api-worker-token"}
    claimed = agent_pool_client.post(
        "/api/internal/jobs/claim",
        headers=worker_headers,
        json={"worker_id": "worker-lease-api"},
    )
    assert claimed.status_code == 200, claimed.text
    with agent_pool_client.app.state.SessionLocal() as db:
        grant = db.get(AgentGrant, "agr-lease-api")
        assert grant is not None
        grant.state = "revoked"
        grant.version += 1
        grant.revoked_at = utcnow()
        grant.updated_at = utcnow()
        db.commit()

    completed = agent_pool_client.post(
        f"/api/internal/jobs/{created.json()['job_id']}/complete",
        headers=worker_headers,
        json={"worker_id": "worker-lease-api", "result_text": "Unauthorized result"},
    )
    assert completed.status_code == 409
    assert completed.json()["detail"]["code"] == "STEP_LEASE_AGENT_NOT_AUTHORIZED"
    with agent_pool_client.app.state.SessionLocal() as db:
        job = db.query(Job).filter(Job.job_id == created.json()["job_id"]).one()
        execution = (
            db.query(AgentTaskExecution)
            .filter(AgentTaskExecution.job_id == created.json()["job_id"])
            .one()
        )
        lease = db.get(WorkStepLease, created.json()["lease_id"])
        step = db.get(WorkStep, "wst-lease-api")
        assert lease is not None and step is not None
        assert (job.status, job.error_text) == (
            "failed",
            "STEP_LEASE_AGENT_NOT_AUTHORIZED",
        )
        assert execution.status == "failed"
        assert (lease.state, lease.terminal_reason) == (
            "revoked",
            "STEP_LEASE_AGENT_NOT_AUTHORIZED",
        )
        assert (step.execution_state, step.terminal_reason) == (
            "blocked",
            "STEP_LEASE_AGENT_NOT_AUTHORIZED",
        )


def test_reassign_cancels_old_job_and_fences_late_completion(
    agent_pool_client: TestClient,
) -> None:
    auth = bootstrap_owner(agent_pool_client)
    headers = auth_headers(auth)
    space_id = auth["space"]["space_id"]
    _seed_leasable_step(agent_pool_client, space_id, auth["user"]["id"])
    source = agent_pool_client.post(
        "/api/orchestration/v1/work-steps/wst-lease-api/leases",
        headers=headers,
        json=_lease_payload("mut-reassign-source-acquire"),
    )
    assert source.status_code == 200, source.text
    worker_headers = {"Authorization": "Bearer lease-api-worker-token"}
    claimed = agent_pool_client.post(
        "/api/internal/jobs/claim",
        headers=worker_headers,
        json={"worker_id": "worker-lease-api"},
    )
    assert claimed.status_code == 200, claimed.text

    before_handoff = agent_pool_client.get(
        f"/api/orchestration/v1/work-step-leases/{source.json()['lease_id']}/reassignment-preview",
        headers=headers,
    )
    assert before_handoff.status_code == 200, before_handoff.text
    assert before_handoff.json()["can_reassign"] is False
    assert before_handoff.json()["candidates"][0]["reason_codes"] == [
        "handoff_not_acknowledged"
    ]

    handoff_sha = "8" * 64
    with agent_pool_client.app.state.SessionLocal() as db:
        link = (
            db.query(WorkExecutionLink)
            .filter(WorkExecutionLink.job_id == source.json()["job_id"])
            .one()
        )
        db.add(
            WorkCheckpoint(
                checkpoint_id="wcp-lease-api-reassign",
                space_id=space_id,
                task_head_id="wth-lease-api",
                run_id="wrn-lease-api",
                step_id="wst-lease-api",
                task_version=1,
                run_version=1,
                step_version=2,
                execution_link_id=link.execution_link_id,
                runtime_id="rtm-lease-api",
                runtime_generation=3,
                summary_markdown="Continue on a replacement Attempt",
                state_json="{}",
                payload_schema="checkpoint.v1",
                envelope_sha256="7" * 64,
            )
        )
        db.flush()
        db.add(
            WorkHandoff(
                handoff_id="who-lease-api-reassign",
                space_id=space_id,
                task_head_id="wth-lease-api",
                run_id="wrn-lease-api",
                step_id="wst-lease-api",
                task_version=1,
                run_version=1,
                step_version=2,
                source_checkpoint_id="wcp-lease-api-reassign",
                execution_link_id=link.execution_link_id,
                runtime_id="rtm-lease-api",
                runtime_generation=3,
                objective_markdown="Continue implementation",
                constraints_json="[]",
                acceptance_criteria_json='[{"key":"tests","text":"Tests pass"}]',
                unresolved_risks_json="[]",
                artifact_refs_json="[]",
                checkpoint_refs_json='["wcp-lease-api-reassign"]',
                workspace_context_json="{}",
                requested_role="implementer",
                authority_policy_json='{"ceiling":"write_workspace"}',
                required_capabilities_json='["code","git"]',
                envelope_schema="handoff.v1",
                envelope_sha256=handoff_sha,
            )
        )
        db.flush()
        db.add(
            WorkHandoffReceipt(
                handoff_receipt_id="whr-lease-api-reassign",
                space_id=space_id,
                handoff_id="who-lease-api-reassign",
                receiver_worker_id="worker-lease-api",
                receiver_provider="codex",
                receiver_runtime_id="rtm-lease-api",
                receiver_runtime_generation=3,
                mutation_id="mut-lease-api-handoff-ack",
                observed_envelope_sha256=handoff_sha,
                decision="accepted",
                reason_classification="accepted",
            )
        )
        db.commit()

    preview = agent_pool_client.get(
        f"/api/orchestration/v1/work-step-leases/{source.json()['lease_id']}/reassignment-preview",
        headers=headers,
    )
    assert preview.status_code == 200, preview.text
    preview_body = preview.json()
    assert preview_body["schema"] == "orchestration.reassignment-preview.v1"
    assert preview_body["can_reassign"] is True
    assert preview_body["impact"] == {
        "cancel_source_job": True,
        "preserve_work_step_identity": True,
        "create_attempt_number": 2,
        "requires_exact_handoff_ack": True,
    }
    candidate = preview_body["candidates"][0]
    assert candidate["profile_id"] == "apf-lease-api"
    assert candidate["display_name"] == "Codex API Builder"
    assert candidate["worker_id"] == "worker-lease-api"
    assert candidate["runtime_id"] == "rtm-lease-api"
    assert candidate["runtime_generation"] == 3
    assert candidate["session_id"] == "session-lease-api"
    assert candidate["handoff_id"] == "who-lease-api-reassign"
    assert candidate["reason_codes"] == []

    replacement = agent_pool_client.post(
        f"/api/orchestration/v1/work-step-leases/{source.json()['lease_id']}/reassign",
        headers=headers,
        json={
            "mutation_id": "mut-lease-api-reassign",
            "expected_version": 1,
            "expected_step_version": 2,
            "profile_id": "apf-lease-api",
            "worker_id": "worker-lease-api",
            "runtime_id": "rtm-lease-api",
            "runtime_generation": 3,
            "role": "implementer",
            "lease_ttl_seconds": 300,
            "handoff_id": "who-lease-api-reassign",
            "observed_handoff_sha256": handoff_sha,
            "reason": "operator_override",
        },
    )
    assert replacement.status_code == 200, replacement.text
    assert replacement.json()["attempt_number"] == 2
    with agent_pool_client.app.state.SessionLocal() as db:
        source_job = (
            db.query(Job).filter(Job.job_id == source.json()["job_id"]).one_or_none()
        )
        source_execution = (
            db.query(AgentTaskExecution)
            .filter(AgentTaskExecution.job_id == source.json()["job_id"])
            .one()
        )
        assert source_job is not None
        assert source_job.status == "cancelled"
        assert source_execution.status == "cancelled"

    late = agent_pool_client.post(
        f"/api/internal/jobs/{source.json()['job_id']}/complete",
        headers=worker_headers,
        json={"worker_id": "worker-lease-api", "result_text": "Stale result"},
    )
    assert late.status_code == 409
    assert late.json()["detail"]["code"] == "JOB_STATE_INVALID"
    next_claim = agent_pool_client.post(
        "/api/internal/jobs/claim",
        headers=worker_headers,
        json={"worker_id": "worker-lease-api"},
    )
    assert next_claim.status_code == 200, next_claim.text
    assert next_claim.json()["job"]["job_id"] == replacement.json()["job_id"]


def test_foreign_space_member_cannot_preview_source_lease(
    agent_pool_client: TestClient,
) -> None:
    auth = bootstrap_owner(agent_pool_client)
    primary_headers = auth_headers(auth)
    _seed_leasable_step(
        agent_pool_client,
        auth["space"]["space_id"],
        auth["user"]["id"],
    )
    source = agent_pool_client.post(
        "/api/orchestration/v1/work-steps/wst-lease-api/leases",
        headers=primary_headers,
        json=_lease_payload("mut-cross-space-preview-source"),
    )
    assert source.status_code == 200, source.text

    with agent_pool_client.app.state.SessionLocal() as db:
        db.add(Space(space_id="spc-preview-other", name="Other", slug="preview-other"))
        db.flush()
        db.add(
            SpaceMembership(
                space_id="spc-preview-other",
                user_id=auth["user"]["id"],
                role="owner",
            )
        )
        db.commit()

    foreign_headers = {
        **primary_headers,
        "X-AgentHub-Space": "spc-preview-other",
    }
    response = agent_pool_client.get(
        f"/api/orchestration/v1/work-step-leases/{source.json()['lease_id']}/reassignment-preview",
        headers=foreign_headers,
    )
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "RESOURCE_ACCESS_DENIED"
    assert source.json()["worker_id"] not in response.text


def test_wrong_worker_cannot_claim_or_complete_leased_job(
    agent_pool_client: TestClient,
) -> None:
    auth = bootstrap_owner(agent_pool_client)
    headers = auth_headers(auth)
    space_id = auth["space"]["space_id"]
    _seed_leasable_step(agent_pool_client, space_id, auth["user"]["id"])
    with agent_pool_client.app.state.SessionLocal() as db:
        db.add(
            Worker(
                space_id=space_id,
                worker_id="worker-intruder",
                machine_name="Wrong worker",
                os="linux",
                token_hash=hash_token("intruder-worker-token"),
                reachable_backends_json='["codex"]',
                workspace_roots_json='["/work"]',
                capabilities_json="{}",
                status="online",
            )
        )
        db.commit()
    created = agent_pool_client.post(
        "/api/orchestration/v1/work-steps/wst-lease-api/leases",
        headers=headers,
        json=_lease_payload("mut-wrong-worker-acquire"),
    )
    assert created.status_code == 200, created.text
    intruder_headers = {"Authorization": "Bearer intruder-worker-token"}
    wrong_claim = agent_pool_client.post(
        "/api/internal/jobs/claim",
        headers=intruder_headers,
        json={"worker_id": "worker-lease-api"},
    )
    assert wrong_claim.status_code == 403
    wrong_complete = agent_pool_client.post(
        f"/api/internal/jobs/{created.json()['job_id']}/complete",
        headers=intruder_headers,
        json={"worker_id": "worker-intruder", "result_text": "Forged result"},
    )
    assert wrong_complete.status_code == 403
    assert wrong_complete.json()["detail"]["code"] == "JOB_WORKER_MISMATCH"
    with agent_pool_client.app.state.SessionLocal() as db:
        job = db.query(Job).filter(Job.job_id == created.json()["job_id"]).one_or_none()
        lease = db.get(WorkStepLease, created.json()["lease_id"])
        assert job is not None and lease is not None
        assert (job.status, lease.state) == ("queued", "active")
