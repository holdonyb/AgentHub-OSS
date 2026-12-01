from datetime import timedelta

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app import remote_projects as remote
from app.assistant_models import AssistantThread, AssistantTurn
from app.core.json import dumps_json
from app.core.resource_access import load_delegated_actor
from app.models import ProjectGrant, WorkMutationReceipt, utcnow
from test_organization import team  # noqa: F401


@pytest.fixture
def bridge(team, monkeypatch, tmp_path):
    client, headers, owner = team[0]
    settings = client.app.state.settings
    monkeypatch.setattr(remote, "get_settings", lambda: settings)
    config = tmp_path / "connections.json"
    config.write_text(dumps_json({"local": {"url": "https://bridge.example/mcp", "project": "agent:pc:project",
        "space_id": owner["space"]["space_id"], "project_id": "org-backend", "token_file": str(tmp_path / "secret"), "allow_write": True}}))
    settings.webcodex_connections_file = str(config)
    for path in ("user", "projects/org-backend"):
        assert client.put('/api/privacy/v1/model-context/' + path, headers=headers,
            json={"expected_version": 0, "allow_model_send": True}).status_code == 200
    payload = {"request_key": "bind", "expected_version": 0, "connection": "local", "enabled": True,
        "allow_write": True, "user_ids": [owner["user"]["id"]]}
    result = client.put('/api/remote-projects/org-backend', headers=headers, json=payload)
    assert result.status_code == 200, result.text
    with client.app.state.SessionLocal() as db:
        thread = AssistantThread(space_id=owner["space"]["space_id"], actor_id=owner["user"]["id"])
        db.add(thread); db.flush()
        turn = AssistantTurn(thread_id=thread.thread_id, request_key="one", request_sha256="a" * 64,
            text="更新项目文件", lease_token="lease", lease_until=utcnow() + timedelta(minutes=10))
        db.add(turn); db.commit()
        turn_id = turn.turn_id
    return team, turn_id, payload


def invoke(bridge, name="apply_remote_patch", **changes):
    team, turn_id, _ = bridge
    with team[0][0].app.state.SessionLocal() as db:
        actor = load_delegated_actor(db, team[0][2]["space"]["space_id"], team[0][2]["user"]["id"])
        return remote.assistant_tool(db, actor, db.get(AssistantTurn, turn_id), {"projects": {"org-backend": []}, "authority": "write_workspace"},
            name, {"project_id": "org-backend", "path": "notes.txt", **({"patch": "*** Begin Patch\n*** Add File: notes.txt\n+new file\n*** End Patch\n"} if name == "apply_remote_patch" else {}), **changes})


def test_successful_write_is_not_repeated_and_destinations_cannot_be_rebound(bridge, monkeypatch):
    calls = []
    monkeypatch.setattr(remote, "call_webcodex", lambda *args: calls.append(args) or {"execution_state": "completed", "state_changed": True})
    first = invoke(bridge)
    assert first["status"] == "succeeded" and invoke(bridge) == first and len(calls) == 1
    with pytest.raises(HTTPException):
        invoke(bridge, patch="*** Begin Patch\n*** Add File: notes.txt\n+different\n*** End Patch\n")
    team, _, payload = bridge
    denied = team[0][0].put('/api/remote-projects/org-frontend', headers=team[0][1], json=payload)
    assert denied.status_code == 422
    overview = team[1][0].get('/api/remote-projects/org-backend', headers=team[1][1])
    assert "token_file" not in overview.text and "bridge.example" not in overview.text
    with team[0][0].app.state.SessionLocal() as db:
        actor = load_delegated_actor(db, team[1][2]["space"]["space_id"], team[1][2]["user"]["id"])
        with pytest.raises(HTTPException):
            remote.authorization(db, actor, "org-backend")


def test_ambiguous_mutation_is_durable_and_does_not_retry(bridge, monkeypatch):
    calls = []
    def lost(*args):
        calls.append(args)
        raise httpx.ReadTimeout("response lost after remote write")
    monkeypatch.setattr(remote, "call_webcodex", lost)
    assert invoke(bridge)["status"] == "unknown"
    assert invoke(bridge)["status"] == "unknown" and len(calls) == 1
    with pytest.raises(HTTPException):
        invoke(bridge, path="../outside.txt")
    with pytest.raises(HTTPException):
        invoke(bridge, patch="not a patch")
    with bridge[0][0][0].app.state.SessionLocal() as db:
        saved = db.scalar(select(WorkMutationReceipt).where(WorkMutationReceipt.operation == "remote.apply_remote_patch"))
        assert "new file" not in saved.response_json and "response lost" not in saved.response_json


def test_revocation_during_remote_read_withholds_content(bridge, monkeypatch):
    team, _, payload = bridge
    def revoked(*args):
        result = team[0][0].put('/api/remote-projects/org-backend', headers=team[0][1], json={**payload,
            "request_key": "revoke", "expected_version": 1, "enabled": False})
        assert result.status_code == 200, result.text
        return {"text": "MUST NOT LEAK"}
    monkeypatch.setattr(remote, "call_webcodex", revoked)
    with pytest.raises(HTTPException) as error:
        invoke(bridge, "read_remote_file")
    assert error.value.status_code == 403
    with team[0][0].app.state.SessionLocal() as db:
        saved = db.scalar(select(WorkMutationReceipt).where(WorkMutationReceipt.operation == "remote.read_remote_file"))
        assert "MUST NOT LEAK" not in saved.response_json


def test_legacy_webcodex_patch_is_exact_single_file_and_idempotent(bridge, monkeypatch):
    calls = []
    monkeypatch.setattr(remote, "call_webcodex", lambda *args: calls.append(args) or {"execution_state": "completed", "state_changed": True})
    patch = "*** Begin Patch\n*** Add File: notes.txt\n+hello\n*** End Patch\n"
    result = invoke(bridge, "apply_remote_patch", patch=patch)
    assert result["status"] == "succeeded"
    assert invoke(bridge, "apply_remote_patch", patch=patch) == result and len(calls) == 1
    assert calls[0][1] == "apply_patch" and calls[0][2]["matching_mode"] == "exact_unique"
    for invalid in (patch.replace("notes.txt", "../private.txt"), patch.replace("*** End Patch", "*** Add File: second.txt\n+x\n*** End Patch"),
                    patch.replace("Add File", "Delete File"), patch.replace("+hello", "*** Move to: other.txt\n+hello")):
        with pytest.raises(HTTPException):
            invoke(bridge, "apply_remote_patch", patch=invalid)


def test_transport_success_with_unknown_effect_is_not_reported_complete(bridge, monkeypatch):
    calls = []
    monkeypatch.setattr(remote, "call_webcodex", lambda *args: calls.append(args) or {"execution_state": "outcome_unknown", "state_changed": None})
    assert invoke(bridge)["status"] == "unknown"
    assert invoke(bridge)["status"] == "unknown" and len(calls) == 1


def test_revocation_still_works_when_private_bridge_configuration_is_missing(bridge):
    team, _, payload = bridge
    from pathlib import Path
    Path(team[0][0].app.state.settings.webcodex_connections_file).unlink()
    broken = team[0][0].get('/api/remote-projects/org-backend', headers=team[0][1]).json()
    assert broken["read_status"] == "connection_unavailable" and broken["connections"] == []
    response = team[0][0].put('/api/remote-projects/org-backend', headers=team[0][1], json={**payload,
        "request_key": "disable", "expected_version": 1, "enabled": False})
    assert response.status_code == 200, response.text


def test_member_reads_under_their_own_read_only_grant(bridge, monkeypatch):
    from app.assistant_service import _tool
    from app.assistant_work import pin_scope

    team, _, payload = bridge
    caller, headers, member = team[1]
    owner, owner_headers, _ = team[0]
    path = "/api/remote-projects/org-backend"
    with owner.app.state.SessionLocal() as db:
        project_grant = db.scalar(select(ProjectGrant).where(ProjectGrant.project_id == "org-backend",
            ProjectGrant.user_id == member["user"]["id"]))
        project_grant.capabilities_json = dumps_json(["project.read", "file.read"])
        db.commit()
    assert caller.get(path, headers=headers).json()["read_status"] == "no_access"
    grant = owner.put(path, headers=owner_headers, json={**payload, "request_key": "member-read",
        "expected_version": 1, "allow_write": False, "user_ids": [member["user"]["id"]]})
    assert grant.status_code == 200, grant.text
    assert caller.get(path, headers=headers).json()["read_status"] == "model_consent_required"
    assert caller.put("/api/privacy/v1/model-context/user", headers=headers,
        json={"expected_version": 0, "allow_model_send": True}).status_code == 200
    read_status = caller.get(path, headers=headers).json()
    assert read_status["read_status"] == "ready" and not read_status["allow_write"]
    assert "connection" not in read_status and "user_ids" not in read_status

    remote_calls = []
    monkeypatch.setattr(remote, "call_webcodex", lambda *args: remote_calls.append(args) or {"text": "member project README"})
    with owner.app.state.SessionLocal() as db:
        actor = load_delegated_actor(db, member["space"]["space_id"], member["user"]["id"])
        thread = AssistantThread(space_id=actor.space_id, actor_id=actor.actor_id)
        db.add(thread)
        db.flush()
        turn = AssistantTurn(thread_id=thread.thread_id, request_key="member", request_sha256="b" * 64,
            text="Read project README", lease_token="member-lease", lease_until=utcnow() + timedelta(minutes=10))
        db.add(turn)
        db.flush()
        pin_scope(db, actor, turn, {"project_ids": ["org-backend"], "authority": "read_workspace", "file_read_only": True})
        db.commit()
        thread_id, turn_id = thread.thread_id, turn.turn_id
        arguments = {"project_id": "org-backend", "path": "README.md"}
        result = _tool(db, actor, thread_id, turn_id, "member-lease", "read_remote_file", arguments)
        assert result["result"]["text"] == "member project README" and len(remote_calls) == 1
        for name in ("apply_remote_patch", "create_project_work", "find_sessions"):
            assert _tool(db, actor, thread_id, turn_id, "member-lease", name, arguments)["status"] == "not_sent"
        with pytest.raises(HTTPException):
            _tool(db, actor, thread_id, turn_id, "member-lease", "read_remote_file", {**arguments, "project_id": "org-frontend"})
        db.rollback()
        assert owner.put(path, headers=owner_headers, json={**payload, "request_key": "member-revoke",
            "expected_version": 2, "enabled": False, "allow_write": False, "user_ids": []}).status_code == 200
        db.expire_all()
        with pytest.raises(HTTPException):
            _tool(db, actor, thread_id, turn_id, "member-lease", "read_remote_file", arguments)
    assert len(remote_calls) == 1


@pytest.mark.parametrize("sse", [False, True])
def test_mcp_transport_pins_project_and_keeps_credential_only_in_header(tmp_path, monkeypatch, sse):
    import json
    token = tmp_path / "token"
    token.write_text("synthetic-private-token")
    connection = {"url": "https://bridge.example/mcp", "token_file": str(token), "project": "agent:pc:only-project"}
    def handle(request):
        body = json.loads(request.content)
        assert request.headers["Authorization"] == "Bearer synthetic-private-token"
        assert "synthetic-private-token" not in request.content.decode()
        assert body["params"]["arguments"]["project"] == "agent:pc:only-project"
        assert body["params"]["name"] == "read_file"
        result = {"jsonrpc": "2.0", "id": "operation", "result": {"structuredContent": {"success": True, "output": {"text": "file contents"}}}}
        return httpx.Response(200, headers={"Content-Type": "text/event-stream" if sse else "application/json"},
            content=("data: " + json.dumps(result) + "\n\n") if sse else json.dumps(result))
    client = httpx.Client
    monkeypatch.setattr(remote.httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(handle), **kwargs))
    assert remote.call_webcodex(connection, "read_file", {"project": "attacker-project", "path": "README.md"}, "operation") == {"text": "file contents"}
