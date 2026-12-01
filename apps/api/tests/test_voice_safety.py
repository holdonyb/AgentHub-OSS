from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.models import AgentPermission, AgentTimeline
from app.voice_agent import AgentHubVoiceAgent, VoiceAgentError
from conftest import auth_headers, bootstrap_owner, create_worker, login


def _setup_sessions(client: TestClient) -> tuple[dict, str]:
    bootstrap_owner(client)
    auth = login(client)
    headers = auth_headers(auth)
    create_worker(client)
    for session_id in ("selected", "other"):
        result = client.post("/api/sessions", headers=headers, json={
            "session_id": session_id, "backend": "codex", "worker_id": "win-main",
            "workspace_root": "E:/work/private-workspace", "project_name": "Project",
            "namespace": "default", "mode": "direct_reply", "status": "ready",
            "runtime_session_ref": "private-runtime-path.jsonl", "title": session_id,
        })
        assert result.status_code == 200, result.text
    return headers, auth["space"]["space_id"]


def _permission(space_id: str, session_id: str) -> AgentPermission:
    return AgentPermission(
        permission_id=f"permission-{session_id}", space_id=space_id,
        session_id=session_id, worker_id="win-main", backend="codex", kind="question",
        title="Choose storage", description="Select an option", status="pending",
        detail_json=json.dumps({"raw_secret": "PRIVATE-PERMISSION-PAYLOAD", "questions": [{
            "id": "storage", "question": "Which storage?", "options": [{
                "label": "Local", "description": "Local disk", "secret": "PRIVATE-OPTION",
            }],
        }]}),
        actions_json='{"secret":"PRIVATE-ACTION"}',
    )


def _provider(monkeypatch, decision, captured):
    monkeypatch.setattr("app.voice_agent.get_settings", lambda: SimpleNamespace(
        voice_agent_provider="agenthub", voice_agent_api_key="test-key", openai_api_key="",
        voice_agent_model="test-model", voice_agent_base_url="https://provider.test/v1",
        voice_agent_timeout_seconds=1,
    ))

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, **kwargs):
            captured.update(kwargs["json"])
            return httpx.Response(200, request=httpx.Request("POST", url), json={
                "choices": [{"message": {"content": json.dumps(decision)}}],
            })

    monkeypatch.setattr("app.voice_agent.httpx.AsyncClient", FakeClient)


def test_real_planner_serializes_only_selected_bounded_context(client, monkeypatch):
    headers, space_id = _setup_sessions(client)
    from app.core.resource_access import grant_project_creator
    from app.models import RepositoryRef, SpaceMembership, WorkProject, WorkspaceBinding

    with client.app.state.SessionLocal() as db:
        owner = db.query(SpaceMembership).filter_by(space_id=space_id, role="owner").one().user_id
        project = WorkProject(project_id="context-project", space_id=space_id, name="Context", created_by=owner)
        db.add(project)
        db.flush()
        grant_project_creator(db, project, owner)
        db.add(RepositoryRef(repository_ref_id="context-repo", space_id=space_id, project_id=project.project_id,
            remote_fingerprint="a" * 64, base_commit="b" * 40, created_by_actor_class="user", created_by_actor_id=owner))
        db.flush()
        db.add(WorkspaceBinding(space_id=space_id, workspace_binding_id="context-binding", project_id=project.project_id,
            repository_ref_id="context-repo", worker_id="win-main", workspace_root="E:/work/private-workspace",
            workspace_root_key="c" * 64, remote_fingerprint="a" * 64, observed_base_commit="b" * 40,
            created_by_actor_class="user", created_by_actor_id=owner))
        db.add_all([_permission(space_id, "selected"), _permission(space_id, "other")])
        db.add_all([
            AgentTimeline(space_id=space_id, session_id="selected", seq=1,
                          item_type="assistant_message", role="assistant", text="visible " * 400,
                          payload_json='{"secret":"PRIVATE-TIMELINE-PAYLOAD"}'),
            AgentTimeline(space_id=space_id, session_id="selected", seq=2,
                          item_type="tool_call", role="assistant", text="PRIVATE-TOOL-TEXT"),
            AgentTimeline(space_id=space_id, session_id="other", seq=1,
                          item_type="user_message", role="user", text="PRIVATE-OTHER-TEXT"),
        ])
        db.commit()
    for target in ("user", "projects/context-project"):
        consent = client.put('/api/privacy/v1/model-context/' + target, headers=headers,
            json={"expected_version": 0, "allow_model_send": True})
        assert consent.status_code == 200, consent.text
    captured = {}
    _provider(monkeypatch, {"spoken_text": "Ready", "tool_calls": []}, captured)
    result = client.post("/api/voice/turn", headers=headers, json={
        "session_id": "selected", "utterance": "What is the current status?",
    })
    assert result.status_code == 200, result.text
    context = json.loads(captured["messages"][1]["content"])["context"]
    assert context["selected_session"]["session_id"] == "selected"
    assert [p["permission_id"] for p in context["pending_permissions"]] == ["permission-selected"]
    assert context["pending_permissions"][0]["detail"]["questions"][0]["options"][0]["label"] == "Local"
    assert len(context["latest_timeline"]) == 1
    assert len(context["latest_timeline"][0]["text"]) == 1200
    outgoing = json.dumps(context)
    assert "PRIVATE-" not in outgoing
    assert "private-workspace" not in outgoing
    assert "private-runtime-path" not in outgoing
    assert "permission-other" not in outgoing
    assert "payload" not in context["latest_timeline"][0]


@pytest.mark.parametrize("tool", ["send_session_input", "read_session_state", "create_btw"])
def test_voice_cannot_retarget_another_session(client, monkeypatch, tool):
    headers, _ = _setup_sessions(client)

    async def decide(**kwargs):
        return {"spoken_text": "Done successfully", "tool_calls": [{
            "name": tool, "arguments": {"session_id": "other", "prompt": "Unwanted work"},
        }]}

    monkeypatch.setattr("app.routers.voice.voice_agent.decide", decide)
    result = client.post("/api/voice/turn", headers=headers, json={
        "session_id": "selected", "utterance": "Continue here",
    })
    if tool == "read_session_state":
        assert result.status_code == 200, result.text
        assert result.json()["status"] == "failed"
        assert result.json()["actions"][0]["error"]["code"] == "VOICE_TARGET_MISMATCH"
        assert "successfully" not in result.json()["spoken_text"]
    else:
        assert result.status_code == 409, result.text
        assert result.json()["detail"]["code"] == "VOICE_CONFIRMATION_REQUIRED"
    assert client.get("/api/jobs", headers=headers).json()["items"] == []


def test_voice_cannot_answer_another_sessions_permission(client, monkeypatch):
    headers, space_id = _setup_sessions(client)
    with client.app.state.SessionLocal() as db:
        db.add(_permission(space_id, "other"))
        db.commit()

    async def decide(**kwargs):
        return {"spoken_text": "Approved", "tool_calls": [{
            "name": "respond_permission", "arguments": {
                "permission_id": "permission-other", "action": "allow",
            },
        }]}

    monkeypatch.setattr("app.routers.voice.voice_agent.decide", decide)
    result = client.post("/api/voice/turn", headers=headers, json={
        "session_id": "selected", "utterance": "Allow the current request",
    })
    assert result.status_code == 409, result.text
    assert result.json()["detail"]["code"] == "VOICE_CONFIRMATION_REQUIRED"
    with client.app.state.SessionLocal() as db:
        assert db.query(AgentPermission).filter_by(permission_id="permission-other").one().status == "pending"


@pytest.mark.parametrize("payload, status", [
    ({"utterance": "Continue"}, 400),
    ({"session_id": "missing", "utterance": "Continue"}, 404),
    ({"session_id": "selected", "utterance": "   "}, 400),
])
def test_voice_rejects_invalid_target_before_provider(client, monkeypatch, payload, status):
    headers, _ = _setup_sessions(client)

    async def decide(**kwargs):
        pytest.fail("Invalid input must not reach the provider")

    monkeypatch.setattr("app.routers.voice.voice_agent.decide", decide)
    result = client.post("/api/voice/turn", headers=headers, json=payload)
    assert result.status_code == status, result.text


def test_viewer_cannot_invoke_voice_agent(client, monkeypatch):
    headers, _ = _setup_sessions(client)
    invite = client.post("/api/invites", headers=headers, json={
        "email": "viewer@example.com", "role": "viewer", "expires_in_hours": 1,
    }).json()
    result = client.post("/api/invites/accept", json={
        "invite_token": invite["invite_token"], "email": "viewer@example.com",
        "password": "Correct Horse Battery Staple 42",
    })
    assert result.status_code == 200, result.text
    viewer_headers = auth_headers(login(client, "viewer@example.com"))

    async def decide(**kwargs):
        pytest.fail("Viewer must not invoke provider or tools")

    monkeypatch.setattr("app.routers.voice.voice_agent.decide", decide)
    result = client.post("/api/voice/turn", headers=viewer_headers, json={
        "session_id": "selected", "utterance": "Continue",
    })
    assert result.status_code == 403, result.text


@pytest.mark.parametrize("calls", [None, {}, 1, [None], [{"name": "run_shell"}],
    [{"name": "send_session_input", "arguments": "bad"}],
    [{"name": "read_session_state", "arguments": {}}] * 5,
])
def test_provider_rejects_malformed_or_excessive_calls(monkeypatch, calls):
    _provider(monkeypatch, {"spoken_text": "Done", "tool_calls": calls}, {})
    with pytest.raises(VoiceAgentError):
        asyncio.run(AgentHubVoiceAgent().decide(utterance="Continue", context={}, source="web"))


def test_legacy_voice_write_tools_require_confirmation_even_with_invalid_arguments(client, monkeypatch):
    headers, _ = _setup_sessions(client)

    async def decide(**kwargs):
        return {"spoken_text": "Created", "tool_calls": [{
            "name": "create_btw", "arguments": {"prompt": ""},
        }]}

    monkeypatch.setattr("app.routers.voice.voice_agent.decide", decide)
    result = client.post("/api/voice/turn", headers=headers, json={
        "session_id": "selected", "utterance": "Ask a side question",
    })
    assert result.status_code == 409, result.text
    assert result.json()["detail"]["code"] == "VOICE_CONFIRMATION_REQUIRED"
