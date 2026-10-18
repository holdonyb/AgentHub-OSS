from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from sqlalchemy import select

from app.agent_pool_service import AgentPoolService, AgentPoolServiceError
from app.models import AgentGrant, AgentProfile, Event, SpaceMembership, WorkProject, WorkStepLease, utcnow
from tests.conftest import auth_headers, bootstrap_owner
from tests.test_agent_pool_api import agent_pool_client, _create_project, _profile_payload, _seed_leasable_step, _convert_profile_to_granted_personal, _lease_payload  # noqa: F401


def _setup(client, *, personal=True):
    auth = bootstrap_owner(client)
    headers = auth_headers(auth)
    project = _create_project(client, auth["space"]["space_id"], auth["user"]["id"])
    profile = client.post("/api/orchestration/v1/agent-profiles", headers=headers, json={
        **_profile_payload(mutation_id="profile", name="Recovery Agent", provider="codex"),
        "owner_type": "user" if personal else "space",
    })
    assert profile.status_code == 200, profile.text
    create_path = f"/api/orchestration/v1/agent-profiles/{profile.json()['profile_id']}/grants"
    body = {"mutation_id": "grant", "expected_version": 0, "project_id": project,
            "allowed_roles": ["implementer"], "authority_ceiling": "read_workspace", "expires_at": None}
    grant = client.post(create_path, headers=headers, json=body)
    assert grant.status_code == 200, grant.text
    path = f"/api/orchestration/v1/agent-grants/{grant.json()['grant_id']}"
    revoked = client.post(f"{path}/revoke", headers=headers, json={"mutation_id": "revoke", "expected_version": 1})
    assert revoked.status_code == 200, revoked.text
    return auth, headers, path, create_path, body


def _body(**overrides):
    return {"mutation_id": "reauthorize", "expected_version": 2, "allowed_roles": ["implementer"],
            "authority_ceiling": "write_workspace", "expires_at": None, **overrides}


def test_reauthorization_is_explicit_versioned_and_replay_never_revives_revoked_access(agent_pool_client):
    client = agent_pool_client
    _, headers, path, create_path, original = _setup(client)
    replay_create = client.post(create_path, headers=headers, json=original)
    assert replay_create.status_code == 200
    grant_id = path.rsplit("/", 1)[1]
    with client.app.state.SessionLocal() as db:
        assert db.get(AgentGrant, grant_id).state == "revoked"
    response = client.post(f"{path}/reauthorize", headers=headers, json=_body())
    assert response.status_code == 200, response.text
    assert response.json()["version"] == 3
    assert response.json()["state"] == "active"
    assert response.json()["authority_ceiling"] == "write_workspace"
    with client.app.state.SessionLocal() as db:
        assert db.get(AgentGrant, grant_id).revoked_at is None
    assert client.post(f"{path}/reauthorize", headers=headers, json=_body()).json() == response.json()
    changed = client.post(f"{path}/reauthorize", headers=headers, json=_body(authority_ceiling="read_workspace"))
    assert changed.status_code == 409
    assert client.post(f"{path}/revoke", headers=headers,
                       json={"mutation_id": "revoke-again", "expected_version": 3}).status_code == 200
    assert client.post(f"{path}/reauthorize", headers=headers, json=_body()).json() == response.json()
    with client.app.state.SessionLocal() as db:
        grant = db.get(AgentGrant, grant_id)
        assert (grant.state, grant.version) == ("revoked", 4)
        assert db.query(AgentGrant).count() == 1
        assert db.query(Event).filter(Event.event_type == "orchestration.agent_grant.reauthorized").count() == 1


@pytest.mark.parametrize("invalid", ["version", "role", "duplicate_role", "expiry", "project", "scope_change", "active"])
def test_reauthorization_rejects_invalid_or_stale_confirmation(agent_pool_client, invalid):
    client = agent_pool_client
    _, headers, path, _, original = _setup(client)
    body = _body()
    if invalid == "version":
        body["expected_version"] = 1
    elif invalid == "role":
        body["allowed_roles"] = ["reviewer"]
    elif invalid == "duplicate_role":
        body["allowed_roles"] = ["implementer", "implementer"]
    elif invalid == "expiry":
        body["expires_at"] = (utcnow() - timedelta(seconds=1)).isoformat()
    elif invalid == "project":
        with client.app.state.SessionLocal() as db:
            db.get(WorkProject, original["project_id"]).archived_at = utcnow()
            db.commit()
    elif invalid == "scope_change":
        body["project_id"] = "other-project"
    else:
        assert client.post(f"{path}/reauthorize", headers=headers, json=_body()).status_code == 200
        body = _body(mutation_id="second-reauthorize", expected_version=3)
    response = client.post(f"{path}/reauthorize", headers=headers, json=body)
    assert response.status_code in ({403} if invalid == "project" else {409, 422}), response.text
    with client.app.state.SessionLocal() as db:
        grant = db.get(AgentGrant, path.rsplit("/", 1)[1])
        assert grant.version == (3 if invalid == "active" else 2)


def test_replay_rechecks_current_profile_management_permission(agent_pool_client):
    client = agent_pool_client
    auth, headers, path, _, _ = _setup(client, personal=False)
    assert client.post(f"{path}/reauthorize", headers=headers, json=_body()).status_code == 200
    with client.app.state.SessionLocal() as db:
        membership = db.scalar(select(SpaceMembership).where(
            SpaceMembership.space_id == auth["space"]["space_id"], SpaceMembership.user_id == auth["user"]["id"],
        ))
        membership.role = "viewer"
        db.commit()
    assert client.post(f"{path}/reauthorize", headers=headers, json=_body()).status_code == 403


def test_personal_grant_rejects_a_different_actor_and_space_even_on_replay(agent_pool_client):
    client = agent_pool_client
    auth, headers, path, _, _ = _setup(client)
    assert client.post(f"{path}/reauthorize", headers=headers, json=_body()).status_code == 200
    with client.app.state.SessionLocal() as db:
        for space_id, actor_id in [(auth["space"]["space_id"], "different-user"), ("foreign-space", auth["user"]["id"])]:
            with pytest.raises(AgentPoolServiceError, match="NOT_FOUND"):
                AgentPoolService(db).reauthorize_agent_grant(
                    space_id=space_id, actor_id=actor_id, grant_id=path.rsplit("/", 1)[1],
                    can_manage_space_profiles=True, **_body(),
                )


def test_reauthorization_does_not_revive_an_existing_attempt(agent_pool_client):
    client = agent_pool_client
    auth = bootstrap_owner(client)
    headers = auth_headers(auth)
    space, user = auth["space"]["space_id"], auth["user"]["id"]
    _seed_leasable_step(client, space, user)
    _convert_profile_to_granted_personal(client, space_id=space, user_id=user)
    acquired = client.post("/api/orchestration/v1/work-steps/wst-lease-api/leases", headers=headers, json=_lease_payload())
    assert acquired.status_code == 200, acquired.text
    path = "/api/orchestration/v1/agent-grants/agr-lease-api"
    assert client.post(f"{path}/revoke", headers=headers, json={"mutation_id": "revoke", "expected_version": 1}).status_code == 200
    assert client.post(f"{path}/reauthorize", headers=headers, json=_body()).status_code == 200
    with client.app.state.SessionLocal() as db:
        lease = db.get(WorkStepLease, acquired.json()["lease_id"])
        assert lease.state == "revoked"
        assert lease.terminal_reason == "agent_grant_revoked"


def test_identical_concurrent_reauthorizations_change_one_version(agent_pool_client):
    client = agent_pool_client
    auth, _, path, _, _ = _setup(client)
    barrier = Barrier(2)

    def reauthorize():
        with client.app.state.SessionLocal() as db:
            barrier.wait()
            return AgentPoolService(db).reauthorize_agent_grant(
                space_id=auth["space"]["space_id"], actor_id=auth["user"]["id"],
                grant_id=path.rsplit("/", 1)[1], can_manage_space_profiles=True, **_body(),
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: reauthorize(), range(2)))
    assert results[0] == results[1]
    with client.app.state.SessionLocal() as db:
        assert db.get(AgentGrant, path.rsplit("/", 1)[1]).version == 3


def test_reauthorization_route_obeys_orchestration_feature_gate(client):
    auth = bootstrap_owner(client)
    response = client.post("/api/orchestration/v1/agent-grants/missing/reauthorize", headers=auth_headers(auth), json=_body())
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "ORCHESTRATION_DISABLED"
