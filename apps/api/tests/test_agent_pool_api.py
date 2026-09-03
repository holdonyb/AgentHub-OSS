from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.database import reset_database
from app.core.work_graph import canonical_sha256
from app.factory import create_app
from app.models import (
    AgentProfile,
    RuntimeConversation,
    RuntimeInstance,
    Space,
    WorkProject,
    WorkRun,
    WorkStep,
    WorkTaskHead,
    WorkTaskRevision,
    Worker,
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
                token_hash="lease-api-token-hash",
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
        operator_headers = auth_headers(operator)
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
                "project_id": "wpr-does-not-matter",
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
    payload = {
        "mutation_id": "mut-project-grant-owner",
        "expected_version": 0,
        "user_id": owner["user"]["id"],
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
    assert listed.json()["items"] == [created.json()]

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
