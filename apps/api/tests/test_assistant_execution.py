import json
from datetime import timedelta

import pytest

from sqlalchemy import select

from app.assistant_execution import advance
from app.assistant_execution_models import AssistantExecution
from app.assistant_models import AssistantTurn
from app.core.json import dumps_json, loads_json
from app.core.security import hash_token
from app.models import Job, Worker, utcnow
from test_assistant import setup, send, read
from test_voice_actions import voice_setup


def native(setup):
    client = setup[0]
    client.app.state.settings.voice_agent_api_key = ""
    client.app.state.settings.openai_api_key = ""
    with client.app.state.SessionLocal() as db:
        worker = db.scalar(select(Worker).where(Worker.worker_id == "win-main"))
        worker.capabilities_json = dumps_json({"assistant_inference_v1": True})
        worker.token_hash = hash_token("inference-worker")
        db.commit()
    return {"worker_id": "win-main", "backend": "codex", "model": ""}


def finish(setup, message):
    with setup[0].app.state.SessionLocal() as db:
        run = db.scalar(select(AssistantExecution))
        job = db.scalar(select(Job).where(Job.job_id == run.job_id))
        job.status = "succeeded"
        job.completed_at = utcnow()
        job.result_text = json.dumps({"message": message})
        db.commit()
        advance(db, run.turn_id)
        db.commit()


def test_native_manager_returns_immediate_durable_receipt_without_api(setup):
    route = native(setup)
    response = send(setup, runtime=route)
    assert response.status_code == 200, response.text
    turn = response.json()["turns"][0]
    assert turn["status"] == "processing"
    assert turn["inference"]["billing_source"] == "existing_subscription"
    assert turn["inference"]["cost"] is None
    assert turn["inference"]["receipt"]["stage"] == "queued"
    assert send(setup, runtime=route).status_code == 200
    with setup[0].app.state.SessionLocal() as db:
        assert db.query(Job).count() == 1
    finish(setup, {"content": "Native subscription answer"})
    assert read(setup).json()["turns"][0]["answer"] == "Native subscription answer"
    assert send(setup, runtime=route).json() == read(setup).json()


def test_native_round_dispatch_is_separate_and_not_replayed(setup):
    route = native(setup)
    response = send(setup, runtime=route, target_session_id="voice-session", allow_dispatch=True)
    assert response.status_code == 200, response.text
    finish(setup, {"content": "", "tool_calls": [{"id": "send-one", "type": "function", "function": {
        "name": "send_session_input", "arguments": json.dumps({"session_id": "voice-session", "prompt": "Make the requested change"})}}]})
    with setup[0].app.state.SessionLocal() as db:
        run = db.scalar(select(AssistantExecution))
        turn = db.get(AssistantTurn, run.turn_id)
        assert turn.job_id != run.job_id
        assert db.query(Job).filter(Job.kind == "session_input").count() == 1
        assert db.query(Job).filter(Job.kind == "assistant_inference").count() == 2
        advance(db, turn.turn_id)
        db.commit()
    finish(setup, {"content": "Instruction queued; not yet completed"})
    assert len(read(setup).json()["turns"][0]["dispatches"]) == 1


def test_native_inference_requires_current_source_permission_at_claim(setup):
    from test_assistant import reading
    route = native(setup)
    assert send(setup, runtime=route, reading=reading()).status_code == 200
    client, headers, _, _ = setup
    r = client.put("/api/privacy/v1/model-context/projects/voice-project", headers=headers,
                   json={"expected_version": 1, "allow_model_send": False})
    assert r.status_code == 200, r.text
    r = client.post("/api/internal/jobs/claim", headers={"Authorization": "Bearer inference-worker"}, json={"worker_id": "win-main"})
    assert r.status_code == 204, r.text
    assert read(setup).json()["turns"][0]["context_available"] is False


def test_native_rejects_old_worker_and_never_falls_back_to_api(setup):
    response = send(setup, runtime={"worker_id": "win-main", "backend": "codex"})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "ASSISTANT_WORKER_UPGRADE_REQUIRED"
    with setup[0].app.state.SessionLocal() as db:
        assert db.query(AssistantTurn).count() == 0


def test_native_cancel_fences_recovery_claim_and_identical_retry(setup):
    route = native(setup)
    result = send(setup, runtime=route).json()
    client, headers, _, thread_id = setup
    turn_id = result["turns"][0]["turn_id"]
    response = client.post(f"/api/assistant/threads/{thread_id}/turns/{turn_id}/cancel", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["turns"][0]["status"] == "cancelled"
    assert send(setup, runtime=route).json()["turns"][0]["status"] == "cancelled"
    with client.app.state.SessionLocal() as db:
        advance(db, turn_id)
        db.commit()
        assert db.query(Job).count() == 1
        assert db.scalar(select(Job)).status == "cancelled"


def test_native_private_job_is_hidden_from_other_worker_users(setup):
    from app.models import User, SpaceMembership, WorkerGrant
    from app.core.deps import Actor
    from app.core.resource_access import filter_jobs_query, require_job_access, load_delegated_actor
    from fastapi import HTTPException
    import pytest
    route = native(setup)
    send(setup, runtime=route)
    with setup[0].app.state.SessionLocal() as db:
        space_id = setup[2]["space"]["space_id"]
        db.add(User(id="colleague", email="colleague@example.test", password_hash="unused", role="operator"))
        db.flush()
        db.add(SpaceMembership(space_id=space_id, user_id="colleague", role="operator"))
        db.add(WorkerGrant(space_id=space_id, worker_id="win-main", user_id="colleague",
            capabilities_json=dumps_json(["worker.read", "worker.execute", "session.read"]), created_by=setup[2]["user"]["id"]))
        db.commit()
        actor = load_delegated_actor(db, space_id, "colleague")
        assert filter_jobs_query(db, actor, db.query(Job)).all() == []
        with pytest.raises(HTTPException) as error:
            require_job_access(db, actor, db.scalar(select(Job)))
        assert error.value.status_code == 404


def test_privacy_delete_scrubs_native_context_and_all_round_jobs(setup):
    from test_assistant import reading
    from app.assistant_service import erase_session_references
    route = native(setup)
    send(setup, runtime=route, reading=reading())
    finish(setup, {"content": "", "tool_calls": [{"id": "read", "type": "function", "function": {
        "name": "list_workers", "arguments": "{}"}}]})
    with setup[0].app.state.SessionLocal() as db:
        assert db.query(Job).count() == 2
        erase_session_references(db, setup[2]["space"]["space_id"], "voice-session")
        db.commit()
        assert db.scalar(select(AssistantExecution)).messages_json == "[]"
        for job in db.scalars(select(Job)):
            assert job.payload_json == "{}" and job.result_text is None
        assert db.scalar(select(AssistantTurn)).text == ""


def test_native_lease_is_bound_to_claim_and_cancel(setup):
    from app.job_receipts import timestamp
    route = native(setup)
    result = send(setup, runtime=route).json()
    client, headers, _, thread_id = setup
    turn_id = result["turns"][0]["turn_id"]
    with client.app.state.SessionLocal() as db:
        job = db.scalar(select(Job))
        job.status, job.claimed_at = "running", utcnow()
        db.commit()
        job_id, attempt = job.job_id, timestamp(job.claimed_at)
    worker_headers = {"Authorization": "Bearer inference-worker"}
    path = f"/api/internal/jobs/{job_id}/assistant-lease"
    assert client.get(path, headers=worker_headers, params={"attempt": attempt}).json() == {"active": True}
    assert client.get(path, headers=worker_headers, params={"attempt": "old-claim"}).status_code == 409
    client.post(f"/api/assistant/threads/{thread_id}/turns/{turn_id}/cancel", headers=headers)
    assert client.get(path, headers=worker_headers, params={"attempt": attempt}).status_code == 404


def test_inference_worker_requires_dedicated_grant_and_fences_revocation(setup, monkeypatch):
    from fastapi import HTTPException
    from fastapi.testclient import TestClient
    from app.core.resource_access import load_delegated_actor, require_worker_access
    from app.job_receipts import timestamp

    route = native(setup)
    owner, owner_headers, auth, _ = setup
    settings = owner.app.state.settings
    monkeypatch.setattr("app.core.resource_access.get_settings", lambda: settings)
    space = auth["space"]["space_id"]
    invite = owner.post("/api/invites", headers=owner_headers,
        json={"email": "inference-member@example.com", "role": "operator"}).json()
    member = TestClient(owner.app)
    accepted = member.post("/api/invites/accept", json={"invite_token": invite["invite_token"],
        "email": "inference-member@example.com", "password": "IsolatedInferenceTesting123!"})
    assert accepted.status_code == 200, accepted.text
    member_auth = accepted.json()
    member_id = member_auth["user"]["id"]
    headers = {"X-CSRF-Token": member_auth["csrf_token"], "X-AgentHub-Space": space}
    grant_path = "/api/resource-access/v1/workers/win-main/grants"

    def grant(version, capabilities, state="active"):
        response = owner.post(grant_path, headers=owner_headers, json={"mutation_id": f"member-{version}",
            "expected_version": version, "user_id": member_id, "state": state, "capabilities": capabilities})
        assert response.status_code == 200, response.text

    grant(0, ["worker.execute"])
    settings.inference_only_worker_ids = frozenset({"win-main"})
    assert member.get("/api/assistant/runtimes", headers=headers).json()["items"] == []
    assert owner.post(grant_path, headers=owner_headers, json={"mutation_id": "too-broad",
        "expected_version": 1, "user_id": member_id, "state": "active",
        "capabilities": ["worker.infer", "worker.execute"]}).status_code == 422
    grant(1, ["worker.infer"])
    assert member.get("/api/assistant/runtimes", headers=headers).json()["items"][0]["supported"] is False
    with owner.app.state.SessionLocal() as db:
        worker = db.scalar(select(Worker).where(Worker.worker_id == "win-main"))
        worker.capabilities_json = dumps_json({"assistant_inference_v1": True, "assistant_inference_only_v1": True})
        actor = load_delegated_actor(db, space, member_id)
        with pytest.raises(HTTPException):
            require_worker_access(db, actor, worker.worker_id, "worker.execute")
        db.commit()
    assert member.get("/api/assistant/runtimes", headers=headers).json()["items"][0]["supported"] is True
    thread = member.post("/api/assistant/threads", headers=headers, json={}).json()["thread_id"]
    turn = send((member, headers, member_auth, thread), runtime=route)
    assert turn.status_code == 200, turn.text
    worker_headers = {"Authorization": "Bearer inference-worker"}
    claim = member.post("/api/internal/jobs/claim", headers=worker_headers, json={"worker_id": "win-main"})
    assert claim.status_code == 200, claim.text
    with owner.app.state.SessionLocal() as db:
        job = db.scalar(select(Job))
        job_id, attempt = job.job_id, timestamp(job.claimed_at)
    lease = f"/api/internal/jobs/{job_id}/assistant-lease"
    assert member.get(lease, headers=worker_headers, params={"attempt": attempt}).json() == {"active": True}
    grant(2, ["worker.infer"], state="revoked")
    grant(3, ["worker.infer"])
    assert member.get(lease, headers=worker_headers, params={"attempt": attempt}).status_code in {403, 404, 409}
    assert owner.get(f"/api/assistant/threads/{thread}", headers=owner_headers).status_code == 404
    finish(setup, {"content": "A late result from the old grant"})
    assert read((member, headers, member_auth, thread)).json()["turns"][0]["status"] == "failed"


def test_native_failed_tool_rolls_back_round_side_effects(setup):
    route = native(setup)
    send(setup, runtime=route, target_session_id="voice-session", allow_dispatch=True)
    finish(setup, {"content": "", "tool_calls": [
        {"id": "send", "type": "function", "function": {"name": "send_session_input", "arguments": json.dumps({"session_id": "voice-session", "prompt": "Change it"})}},
        {"id": "invalid", "type": "function", "function": {"name": "read_session", "arguments": json.dumps({"session_id": "unauthorized"})}},
    ]})
    with setup[0].app.state.SessionLocal() as db:
        assert db.scalar(select(AssistantTurn)).status == "failed"
        assert db.query(Job).filter(Job.kind == "session_input").count() == 0


def test_waiting_round_rotates_scheduler_order_and_missing_receipt_is_readable(setup):
    route = native(setup)
    send(setup, runtime=route)
    with setup[0].app.state.SessionLocal() as db:
        run = db.scalar(select(AssistantExecution))
        run.updated_at = utcnow() - timedelta(hours=1)
        db.commit()
        before = run.updated_at
        advance(db, run.turn_id)
        db.commit()
        assert run.updated_at > before
        db.delete(db.scalar(select(Job)))
        db.commit()
    assert read(setup).status_code == 200


def test_runtime_catalog_uses_heartbeat_age(setup):
    native(setup)
    with setup[0].app.state.SessionLocal() as db:
        worker = db.scalar(select(Worker).where(Worker.worker_id == "win-main"))
        worker.status, worker.last_heartbeat_at = "online", utcnow() - timedelta(days=1)
        db.commit()
    response = setup[0].get("/api/assistant/runtimes", headers=setup[1])
    assert response.status_code == 200
    assert all(item["status"] == "offline" for item in response.json()["items"])


@pytest.mark.parametrize('crash_write', [False, True])
def test_native_remote_result_is_durable_and_fences_competing_scheduler(setup, monkeypatch, tmp_path, crash_write):
    from app import remote_projects as remote
    from test_assistant_work import enable
    from app.models import WorkMutationReceipt
    monkeypatch.setattr('app.assistant_execution.tick', lambda app: None)
    enable(setup, monkeypatch)
    route = native(setup)
    client, headers, owner, _ = setup
    config = tmp_path / 'connections.json'
    config.write_text(dumps_json({'local': {'url': 'https://bridge.example/mcp', 'project': 'agent:pc:only-project',
        'space_id': owner['space']['space_id'], 'project_id': 'voice-project',
        'token_file': str(tmp_path / 'secret'), 'allow_write': crash_write}}))
    monkeypatch.setattr(remote, 'get_settings', lambda: client.app.state.settings)
    client.app.state.settings.webcodex_connections_file = str(config)
    response = client.put('/api/remote-projects/voice-project', headers=headers, json={
        'request_key': 'bridge', 'expected_version': 0, 'connection': 'local', 'enabled': True,
        'allow_write': crash_write, 'user_ids': [owner['user']['id']]})
    assert response.status_code == 200, response.text
    response = send(setup, runtime=route, work={'project_ids': ['voice-project'],
        'authority': 'write_workspace' if crash_write else 'read_workspace', **({} if crash_write else {'file_read_only': True})})
    assert response.status_code == 200, response.text
    turn_id = response.json()['turns'][0]['turn_id']
    calls = []
    def remote_read(*args):
        calls.append(args)
        # The pre-dispatch receipt is durable. A second API process must not
        # consume its temporary unknown state while the first request is live.
        with client.app.state.SessionLocal() as competing:
            advance(competing, turn_id)
            competing.commit()
            run = competing.get(AssistantExecution, turn_id)
            assert run.round_number == 0
            assert competing.query(Job).filter(Job.kind == 'assistant_inference').count() == 1
        if crash_write:
            raise RuntimeError('simulated process loss after dispatch')
        return {'text': '# AgentHub\n', 'returned_lines': 1}
    monkeypatch.setattr(remote, 'call_webcodex', remote_read)
    tool = 'apply_remote_patch' if crash_write else 'read_remote_file'
    arguments = {'project_id': 'voice-project', 'path': 'README.md', **(
        {'patch': '*** Begin Patch\n*** Update File: README.md\n@@\n-old\n+new\n*** End Patch\n'} if crash_write else {'start_line': 1, 'limit': 8})}
    message = {'content': '', 'tool_calls': [{'id': 'remote-file', 'type': 'function', 'function': {
        'name': tool, 'arguments': json.dumps(arguments)}}]}
    if crash_write:
        with pytest.raises(RuntimeError, match='simulated process loss'):
            finish(setup, message)
        with client.app.state.SessionLocal() as db:
            # The live claim blocks recovery until expiry. After expiry the
            # original receipt is returned; an uncertain write is never resent.
            advance(db, turn_id)
            db.commit()
            run = db.get(AssistantExecution, turn_id)
            assert run.round_number == 0
            route_state = loads_json(run.route_json, {})
            route_state['_remote_round']['lease_until'] = (utcnow() - timedelta(seconds=1)).isoformat()
            run.route_json = dumps_json(route_state)
            db.commit()
            advance(db, turn_id)
            db.commit()
    else:
        finish(setup, message)
    with client.app.state.SessionLocal() as db:
        run = db.get(AssistantExecution, turn_id)
        assert run.round_number == 1 and run.tool_count == 1
        messages = loads_json(run.messages_json, [])
        result = json.loads(messages[-1]['content'])
        assert result['status'] == ('unknown' if crash_write else 'succeeded')
        receipt = db.scalar(select(WorkMutationReceipt).where(WorkMutationReceipt.operation == 'remote.' + tool))
        saved = loads_json(receipt.response_json, {})
        if crash_write:
            assert 'result' not in result and saved['status'] == 'unknown'
        else:
            assert result['result']['text'] == saved['result']['text'] == '# AgentHub\n'
        assert db.get(AssistantTurn, turn_id).status == 'processing'
    assert len(calls) == 1
    finish(setup, {'content': '首个标题是 AgentHub，已读取本地项目。'})
    assert read(setup).json()['turns'][0]['status'] == 'completed'


def test_inference_only_creator_grant_and_legacy_read_isolation(setup, monkeypatch):
    from fastapi import HTTPException
    from app.core.config import Settings
    from app.core.resource_access import (
        grant_worker_creator,
        load_delegated_actor,
        require_worker_access,
        visible_worker_ids,
    )
    from app.models import WorkerGrant

    assert Settings(inference_only_worker_ids="").inference_only_worker_ids == frozenset()
    assert Settings(inference_only_worker_ids="team-a, team-b").inference_only_worker_ids == frozenset({"team-a", "team-b"})
    assert Settings(inference_only_worker_ids='["team-a", "team-c"]').inference_only_worker_ids == frozenset({"team-a", "team-c"})

    owner, owner_headers, auth, _ = setup
    settings = owner.app.state.settings
    monkeypatch.setattr("app.core.resource_access.get_settings", lambda: settings)
    space = auth["space"]["space_id"]
    owner_id = auth["user"]["id"]

    # 1. Enrolling an inference-only worker must NOT grant worker.infer or disallowed capabilities to creator.
    with owner.app.state.SessionLocal() as db:
        dedicated = Worker(
            space_id=space,
            worker_id="team-codex-b",
            machine_name="team-codex-b",
            os="linux",
            token_hash="hash-b",
            connection_mode="public_relay",
            transport_state="polling",
            reachable_backends_json=dumps_json(["codex"]),
            workspace_roots_json="[]",
            capabilities_json=dumps_json({"codex": True, "assistant_inference_v1": True, "assistant_inference_only_v1": True}),
            status="online",
            last_heartbeat_at=utcnow(),
        )
        db.add(dedicated)
        db.flush()
        created = grant_worker_creator(db, dedicated, owner_id)
        assert created is not None
        assert loads_json(created.capabilities_json, []) == ["worker.manage", "worker.read"]
        db.commit()
    runtimes = owner.get("/api/assistant/runtimes", headers=owner_headers).json()["items"]
    assert all(item["worker_id"] != "team-codex-b" for item in runtimes)

    # 2. A legacy worker.execute-only grant must NOT confer worker.read or execute visibility once pinned inference-only.
    invite = owner.post("/api/invites", headers=owner_headers,
        json={"email": "legacy-exec@example.com", "role": "operator"}).json()
    from fastapi.testclient import TestClient
    member = TestClient(owner.app)
    member_auth = member.post("/api/invites/accept", json={"invite_token": invite["invite_token"],
        "email": "legacy-exec@example.com", "password": "LegacyExecTesting123!"}).json()
    member_id = member_auth["user"]["id"]
    assert owner.post("/api/resource-access/v1/workers/win-main/grants", headers=owner_headers, json={
        "mutation_id": "legacy-exec-only", "expected_version": 0, "user_id": member_id,
        "state": "active", "capabilities": ["worker.execute"],
    }).status_code == 200
    settings.inference_only_worker_ids = frozenset({"win-main"})
    with owner.app.state.SessionLocal() as db:
        actor = load_delegated_actor(db, space, member_id)
        assert "win-main" not in visible_worker_ids(db, actor, "worker.read")
        assert "win-main" not in visible_worker_ids(db, actor, "worker.execute")
        with pytest.raises(HTTPException) as exc:
            require_worker_access(db, actor, "win-main", "worker.read")
        assert exc.value.status_code == 404
        # Ensure grant row still exists and is active, confirming isolation is enforced at evaluation time.
        row = db.scalar(select(WorkerGrant).where(WorkerGrant.worker_id == "win-main", WorkerGrant.user_id == member_id))
        assert row is not None and row.state == "active"
