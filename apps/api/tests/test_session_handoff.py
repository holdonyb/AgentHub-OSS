from sqlalchemy import select

from app.core.json import loads_json
from app.core.security import hash_token
from app.models import AgentTimeline, Job, Worker, WorkMutationReceipt
from test_assistant import setup
from test_voice_actions import voice_setup


def preview(setup):
    response = setup[0].get('/api/sessions/voice-session/handoff', headers=setup[1])
    assert response.status_code == 200, response.text
    return response.json()


def post(setup, plan, **changes):
    return setup[0].post('/api/sessions/voice-session/handoff', headers=setup[1], json={
        "request_key": "handoff-one", "context_sha256": plan["context_sha256"], "backend": "claude",
        "mode": "review", "prompt": "请检查交互实现并列出问题。", **changes})


def test_handoff_pins_workspace_context_and_idempotently_creates_native_review(setup):
    plan = preview(setup)
    assert plan["context"]["workspace_versions"][0]["base_commit"] == "b" * 40
    assert plan["context"]["completed"] == []
    response = post(setup, plan)
    assert response.status_code == 200, response.text
    assert post(setup, plan).json()["job"]["job_id"] == response.json()["job"]["job_id"]
    assert post(setup, plan, prompt="不同要求").status_code == 409
    with setup[0].app.state.SessionLocal() as db:
        assert db.query(Job).count() == 1
        job = db.scalar(select(Job))
        payload = loads_json(job.payload_json, {})
        assert job.kind == "session_fork" and job.backend == "claude"
        assert payload["controls"]["permission_mode"] == "plan"
        assert payload["handoff_context"] == plan["context"]
        assert "runtime_session_ref" not in payload
        assert "PRIVATE" not in db.scalar(select(WorkMutationReceipt)).response_json
    from agenthub_worker.executor import _build_session_fork_prompt
    prompt = _build_session_fork_prompt({"payload": payload})
    assert "Pinned AgentHub handoff records" in prompt
    assert "do not modify files" in prompt


def test_source_change_rejects_old_preview_before_creating_a_job(setup):
    plan = preview(setup)
    with setup[0].app.state.SessionLocal() as db:
        db.add(AgentTimeline(space_id=setup[2]["space"]["space_id"], session_id="voice-session", seq=2,
            item_type="assistant_message", role="assistant", text="New progress"))
        db.commit()
    response = post(setup, plan)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "HANDOFF_CONTEXT_CHANGED"
    with setup[0].app.state.SessionLocal() as db:
        assert db.query(Job).count() == 0


def test_handoff_revalidates_source_privacy_before_worker_claim(setup):
    plan = preview(setup)
    created = post(setup, plan)
    assert created.status_code == 200
    job_id = created.json()["job"]["job_id"]
    client, headers, _, _ = setup
    with client.app.state.SessionLocal() as db:
        db.scalar(select(Worker)).token_hash = hash_token("handoff-worker")
        db.commit()
    assert client.put('/api/privacy/v1/model-context/projects/voice-project', headers=headers,
        json={"expected_version": 1, "allow_model_send": False}).status_code == 200
    assert client.post('/api/internal/jobs/claim', headers={"Authorization": "Bearer handoff-worker"}, json={"worker_id": "win-main"}).status_code == 204
    assert post(setup, plan).status_code == 404
    assert client.get(f'/api/jobs/{job_id}', headers=headers).status_code == 404
