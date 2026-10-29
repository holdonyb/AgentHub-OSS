import json
from datetime import timedelta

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
