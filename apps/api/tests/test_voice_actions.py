from datetime import timedelta

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.json import loads_json
from app.core.security import hash_token
from app.core.deps import CSRF_COOKIE, SESSION_COOKIE
from app.core.resource_access import grant_project_creator
from app.models import (AgentSession, Job, ProjectGrant, RepositoryRef, ResourceAccessDelegation,
    VoiceActionPreview, WorkerGrant, WorkMutationReceipt, WorkProject, WorkspaceBinding, utcnow,
    User, SpaceMembership, SessionToken)
from conftest import auth_headers, bootstrap_owner, create_worker


@pytest.fixture
def voice_setup(client, monkeypatch):
    owner = bootstrap_owner(client)
    headers = auth_headers(owner)
    create_worker(client)
    space, user = owner["space"]["space_id"], owner["user"]["id"]
    with client.app.state.SessionLocal() as db:
        project = WorkProject(project_id="voice-project", space_id=space, name="Voice project", created_by=user)
        db.add(project)
        db.flush()
        grant_project_creator(db, project, user)
        db.add(RepositoryRef(repository_ref_id="voice-repo", space_id=space, project_id=project.project_id,
            remote_fingerprint="a" * 64, base_commit="b" * 40, created_by_actor_class="user", created_by_actor_id=user))
        db.flush()
        db.add(WorkspaceBinding(space_id=space, workspace_binding_id="voice-binding", project_id=project.project_id,
            repository_ref_id="voice-repo", worker_id="win-main", workspace_root="E:/work/voice",
            workspace_root_key="c" * 64, remote_fingerprint="a" * 64, observed_base_commit="b" * 40,
            created_by_actor_class="user", created_by_actor_id=user))
        db.add(AgentSession(space_id=space, session_id="voice-session", worker_id="win-main", backend="codex",
            workspace_root="E:/work/voice", project_name="Voice project", runtime_session_ref="native-voice-session", title="Voice session", status="ready"))
        db.commit()
    async def decide(**kwargs):
        assert "workspace_root" not in str(kwargs["context"])
        assert kwargs["context"]["pending_permissions"] == []
        return {"tool_calls": [{"name": "send_session_input", "arguments": {"prompt": "PRIVATE voice instruction"}}]}
    monkeypatch.setattr("app.routers.voice_actions.voice_agent.decide", decide)
    return client, headers, owner


def preview(setup, **changes):
    client, headers, _ = setup
    return client.post("/api/voice-actions/v1/previews", headers=headers, json={
        "context_id": "web-context", "target_revision": 1, "session_id": "voice-session",
        "utterance": "Send this instruction", "source": "web", **changes})


def commit(setup, plan, **changes):
    client, headers, _ = setup
    return client.post(f'/api/voice-actions/v1/previews/{plan["preview_id"]}/commit', headers=headers, json={
        "mutation_id": "voice-mutation", "context_id": plan["context_id"], "target_revision": plan["target_revision"],
        "confirmation_token": plan["confirmation_token"], **changes})


def test_preview_never_executes_and_confirmation_commits_exactly_once(voice_setup):
    client, _, _ = voice_setup
    response = preview(voice_setup)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    plan = response.json()
    assert plan["requires_confirmation"] is True
    assert plan["target"]["project_name"] == "Voice project"
    assert "workspace_root" not in plan["target"]
    with client.app.state.SessionLocal() as db:
        assert db.query(Job).count() == 0
    result = commit(voice_setup, plan)
    assert result.status_code == 200, result.text
    assert commit(voice_setup, plan).json() == result.json()
    with client.app.state.SessionLocal() as db:
        assert db.query(Job).count() == 1
        job = db.scalar(select(Job))
        assert loads_json(job.payload_json, {})["raw_prompt"] == "PRIVATE voice instruction"
        assert db.query(ResourceAccessDelegation).filter_by(resource_type="job", resource_id=job.job_id).count() == 1
        receipt = db.scalar(select(WorkMutationReceipt).where(WorkMutationReceipt.mutation_id == "voice-mutation"))
        assert "PRIVATE" not in receipt.response_json
        assert db.get(VoiceActionPreview, plan["preview_id"]).actions_json == "[]"
    assert commit(voice_setup, plan, mutation_id="second-mutation").status_code == 409


@pytest.mark.parametrize("grant_type", [WorkerGrant, ProjectGrant])
def test_revoke_then_regrant_invalidates_old_preview(voice_setup, grant_type):
    client, _, _ = voice_setup
    plan = preview(voice_setup).json()
    with client.app.state.SessionLocal() as db:
        grant = db.scalar(select(grant_type))
        grant.version += 2
        grant.state = "active"
        db.commit()
    response = commit(voice_setup, plan)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "VOICE_PREVIEW_STALE"
    with client.app.state.SessionLocal() as db:
        assert db.query(Job).count() == 0


def test_target_switch_invalidates_preview_even_when_switching_back(voice_setup):
    client, headers, _ = voice_setup
    plan = preview(voice_setup).json()
    invalidated = client.post("/api/voice-actions/v1/contexts/web-context/invalidate", headers=headers,
        json={"target_revision": 2})
    assert invalidated.status_code == 200
    assert commit(voice_setup, plan).json()["detail"]["code"] == "VOICE_TARGET_CHANGED"
    assert preview(voice_setup).status_code == 409
    next_plan = preview(voice_setup, target_revision=3)
    assert next_plan.status_code == 200, next_plan.text
    assert commit(voice_setup, next_plan.json()).status_code == 200


@pytest.mark.parametrize("tamper", ["token", "expiry", "binding", "session", "revoked"])
def test_commit_rechecks_confirmation_target_lifetime_and_current_access(voice_setup, tamper):
    client, _, _ = voice_setup
    plan = preview(voice_setup).json()
    if tamper == "token":
        plan["confirmation_token"] = "x" * 40
    else:
        with client.app.state.SessionLocal() as db:
            if tamper == "expiry": db.get(VoiceActionPreview, plan["preview_id"]).expires_at = utcnow() - timedelta(seconds=1)
            elif tamper == "binding": db.get(WorkspaceBinding, "voice-binding").version += 1
            elif tamper == "session": db.scalar(select(AgentSession)).runtime_session_ref = "different-runtime"
            else: db.scalar(select(WorkerGrant)).state = "revoked"
            db.commit()
    assert commit(voice_setup, plan).status_code in {403, 404, 409}
    with client.app.state.SessionLocal() as db:
        assert db.query(Job).count() == 0


@pytest.mark.parametrize("call", [
    {"name": "respond_permission", "arguments": {"action": "allow"}},
    {"name": "send_session_input", "arguments": {"session_id": "other-session", "prompt": "wrong target"}},
    {"name": "send_session_input", "arguments": {"workspace_root": "E:/private", "prompt": "wrong root"}},
])
def test_planner_cannot_approve_or_change_target(voice_setup, monkeypatch, call):
    async def decide(**kwargs): return {"tool_calls": [call]}
    monkeypatch.setattr("app.routers.voice_actions.voice_agent.decide", decide)
    response = preview(voice_setup)
    assert response.status_code == 422, response.text
    with voice_setup[0].app.state.SessionLocal() as db:
        assert db.query(Job).count() == 0


def test_unbound_target_requires_clarification_without_calling_provider(voice_setup, monkeypatch):
    async def decide(**kwargs): raise AssertionError("An ambiguous target must not reach the provider")
    monkeypatch.setattr("app.routers.voice_actions.voice_agent.decide", decide)
    with voice_setup[0].app.state.SessionLocal() as db:
        db.get(WorkspaceBinding, "voice-binding").state = "disabled"
        db.commit()
    assert preview(voice_setup).json()["detail"]["code"] == "VOICE_TARGET_AMBIGUOUS"


def test_read_only_preview_has_no_confirmable_write(voice_setup, monkeypatch):
    async def decide(**kwargs): return {"tool_calls": [{"name": "read_session_state", "arguments": {}}]}
    monkeypatch.setattr("app.routers.voice_actions.voice_agent.decide", decide)
    response = preview(voice_setup)
    assert response.status_code == 200, response.text
    assert response.json()["requires_confirmation"] is False
    assert response.json()["confirmation_token"] is None
    with voice_setup[0].app.state.SessionLocal() as db:
        assert db.query(Job).count() == 0


def test_abandon_fences_late_voice_commit_and_status_survives_disabled_work_graph(voice_setup):
    client, headers, _ = voice_setup
    plan = preview(voice_setup).json()
    client.app.state.settings.work_graph_v2_api_enabled = False
    response = client.post("/api/work-graph/v2/mutations/voice-mutation/abandon", json={}, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "abandoned"
    assert commit(voice_setup, plan).json()["detail"]["code"] == "MUTATION_ABANDONED"
    with client.app.state.SessionLocal() as db:
        assert db.query(Job).count() == 0


def test_context_and_confirmation_are_bound_to_the_current_account(voice_setup):
    client, _, owner = voice_setup
    plan = preview(voice_setup).json()
    with client.app.state.SessionLocal() as db:
        db.add(User(id="voice-other", email="voice-other@example.test", password_hash="unused", role="operator"))
        db.flush()
        db.add(SpaceMembership(space_id=owner["space"]["space_id"], user_id="voice-other", role="operator"))
        db.add(SessionToken(user_id="voice-other", token_hash=hash_token("voice-other-token"), csrf_hash=hash_token("voice-other-csrf")))
        db.commit()
    other = TestClient(client.app)
    other.cookies.set(SESSION_COOKIE, "voice-other-token")
    other.cookies.set(CSRF_COOKIE, "voice-other-csrf")
    headers = {"X-CSRF-Token": "voice-other-csrf", "X-AgentHub-Space": owner["space"]["space_id"]}
    try:
        denied = other.post(f'/api/voice-actions/v1/previews/{plan["preview_id"]}/commit', headers=headers,
            json={"mutation_id": "stolen", "context_id": plan["context_id"], "target_revision": 1,
                "confirmation_token": plan["confirmation_token"]})
        assert denied.status_code == 404
        assert other.post("/api/voice-actions/v1/contexts/web-context/invalidate", headers=headers,
            json={"target_revision": 99}).status_code == 200
        # The attacker's context cannot invalidate a different principal's context.
        assert commit(voice_setup, plan).status_code == 200
    finally:
        other.close()


def test_multiple_actions_roll_back_together(voice_setup, monkeypatch):
    from app import voice_action_service
    async def decide(**kwargs): return {"tool_calls": [
        {"name": "send_session_input", "arguments": {"prompt": "first"}},
        {"name": "create_btw", "arguments": {"prompt": "second"}},
    ]}
    monkeypatch.setattr("app.routers.voice_actions.voice_agent.decide", decide)
    original = voice_action_service._queue_action
    def queue(db, actor, session, action):
        if action["name"] == "create_btw":
            raise HTTPException(409, detail={"code": "WORKER_UNAVAILABLE"})
        return original(db, actor, session, action)
    monkeypatch.setattr(voice_action_service, "_queue_action", queue)
    plan = preview(voice_setup).json()
    response = commit(voice_setup, plan)
    assert response.status_code == 409
    with voice_setup[0].app.state.SessionLocal() as db:
        assert db.query(Job).count() == 0
        assert db.query(ResourceAccessDelegation).count() == 0
        assert db.query(WorkMutationReceipt).filter_by(mutation_id="voice-mutation").count() == 0


def test_committed_replay_still_rechecks_access(voice_setup):
    plan = preview(voice_setup).json()
    assert commit(voice_setup, plan).status_code == 200
    with voice_setup[0].app.state.SessionLocal() as db:
        db.scalar(select(WorkerGrant)).state = "revoked"
        db.commit()
    assert commit(voice_setup, plan).status_code in {403, 404}
