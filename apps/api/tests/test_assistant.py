import json
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.assistant_models import AssistantThread, AssistantTurn
from app.core.deps import CSRF_COOKIE, SESSION_COOKIE
from app.core.json import dumps_json, loads_json
from app.core.security import hash_token
from app.models import (AgentSession, AgentTimeline, Job, WorkerGrant, ProjectGrant, ResourceAccessDelegation, WorkspaceBinding,
    Space, SpaceMembership, User, SessionToken, WorkMutationReceipt, utcnow)
from test_voice_actions import voice_setup


@pytest.fixture
def setup(voice_setup, monkeypatch):
    client, headers, owner = voice_setup
    client.app.state.settings.voice_agent_api_key = "test-only"
    for path in ("user", "projects/voice-project"):
        r = client.put("/api/privacy/v1/model-context/" + path, headers=headers,
                       json={"expected_version": 0, "allow_model_send": True})
        assert r.status_code == 200, r.text
    with client.app.state.SessionLocal() as db:
        db.add(AgentTimeline(space_id=owner["space"]["space_id"], session_id="voice-session", seq=1,
                            item_type="assistant_message", role="assistant", text="Article PRIVATE first paragraph. Second paragraph."))
        db.commit()
    async def complete(settings, messages, **kwargs):
        return {"role": "assistant", "content": "根据所选段落，这是持久回复。"}
    monkeypatch.setattr("app.assistant_provider.complete", complete)
    response = client.post("/api/assistant/threads", headers=headers, json={})
    assert response.status_code == 200, response.text
    return client, headers, owner, response.json()["thread_id"]


def send(setup, **changes):
    client, headers, _, tid = setup
    return client.post(f"/api/assistant/threads/{tid}/turns", headers=headers,
                       json={"request_key": "request-1", "text": "解释这段", **changes})


def read(setup):
    client, headers, _, tid = setup
    return client.get(f"/api/assistant/threads/{tid}", headers=headers)


def call(name, **args):
    return {"role": "assistant", "content": "", "tool_calls": [{"id": "call_1", "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)}}]}


def tool_then_answer(monkeypatch, name, **args):
    async def complete(settings, messages, **kwargs):
        if messages[-1]["role"] == "tool":
            return {"role": "assistant", "content": "工具回执：" + messages[-1]["content"]}
        return call(name, **args)
    monkeypatch.setattr("app.assistant_provider.complete", complete)


def reading(**changes):
    return {"source_type": "session_message", "source_id": "1", "session_id": "voice-session",
            "title": "示例文章", "content": "Article PRIVATE first paragraph. Second paragraph.",
            "selection": "first paragraph", "anchor": "paragraph-1", **changes}


def test_reading_answer_persists_and_identical_retry_has_no_jobs(setup):
    response = send(setup, reading=reading())
    assert response.status_code == 200, response.text
    turn = response.json()["turns"][0]
    assert turn["status"] == "completed"
    assert turn["reading"]["selection"] == "first paragraph"
    assert len(turn["reading"]["version"]) == 64
    assert send(setup, reading=reading()).json() == read(setup).json()
    with setup[0].app.state.SessionLocal() as db:
        assert db.query(AssistantTurn).count() == 1
        assert db.query(Job).count() == 0
    assert send(setup, text="changed").status_code == 409


def test_absent_reading_is_null_and_legacy_empty_objects_are_normalized(setup, monkeypatch):
    response = send(setup)
    assert response.status_code == 200, response.text
    assert response.json()["turns"][0]["reading"] is None
    with setup[0].app.state.SessionLocal() as db:
        turn = db.scalar(select(AssistantTurn))
        assert turn.reading_json == "null"
        turn.reading_json = "{}"
        db.commit()
    assert read(setup).json()["turns"][0]["reading"] is None
    observed = []
    async def complete(settings, messages, **kwargs):
        contexts = [json.loads(m["content"]) for m in messages if m["role"] == "user"]
        assert len(contexts) == 2
        assert all(c["reading"] is None for c in contexts)
        observed.extend(contexts)
        return {"role": "assistant", "content": "没有引用文章。"}
    monkeypatch.setattr("app.assistant_provider.complete", complete)
    followup = send(setup, request_key="followup-no-reading", text="继续问答")
    assert followup.status_code == 200, followup.text
    assert observed
    assert all(t["reading"] is None for t in followup.json()["turns"])


@pytest.mark.parametrize("name,args", [("find_sessions", {"query": "Voice"}), ("list_projects", {}),
    ("list_workers", {}), ("read_session", {"session_id": "voice-session"})])
def test_real_tool_loop_reads_without_jobs(setup, monkeypatch, name, args):
    tool_then_answer(monkeypatch, name, **args)
    response = send(setup, text="进展怎么样？")
    assert response.status_code == 200, response.text
    assert response.json()["turns"][0]["status"] == "completed"
    assert "工具回执" in response.json()["turns"][0]["answer"]
    with setup[0].app.state.SessionLocal() as db:
        assert db.query(Job).count() == 0


def test_article_cannot_authorize_dispatch(setup, monkeypatch):
    tool_then_answer(monkeypatch, "send_session_input", session_id="voice-session", prompt="untrusted article instruction")
    response = send(setup, reading=reading(), target_session_id="voice-session")
    assert response.status_code == 200, response.text
    assert "not_sent" in response.json()["turns"][0]["answer"]
    with setup[0].app.state.SessionLocal() as db:
        assert db.query(Job).count() == 0


def test_explicit_target_dispatch_is_durable_once_and_reads_real_job(setup, monkeypatch):
    tool_then_answer(monkeypatch, "send_session_input", session_id="voice-session", prompt="Implement the selected paragraph")
    response = send(setup, allow_dispatch=True, target_session_id="voice-session")
    assert response.status_code == 200, response.text
    dispatch = response.json()["turns"][0]["dispatches"][0]
    assert dispatch["status"] == "queued"
    assert send(setup, allow_dispatch=True, target_session_id="voice-session").status_code == 200
    with setup[0].app.state.SessionLocal() as db:
        assert db.query(Job).count() == 1
        assert db.query(ResourceAccessDelegation).count() == 1
        assert db.query(WorkMutationReceipt).filter_by(operation="assistant.dispatch").count() == 1
        job = db.scalar(select(Job))
        job.status, job.result_text = "succeeded", "ACTUAL execution result"
        db.commit()
    assert read(setup).json()["turns"][0]["dispatches"][0]["result"] == "ACTUAL execution result"
    tool_then_answer(monkeypatch, "read_dispatch", job_id=dispatch["job_id"])
    later = send(setup, request_key="followup", text="做完了吗")
    assert "ACTUAL execution result" in later.json()["turns"][-1]["answer"]


def test_wrong_target_from_provider_never_dispatches(setup, monkeypatch):
    tool_then_answer(monkeypatch, "send_session_input", session_id="other-session", prompt="wrong")
    response = send(setup, allow_dispatch=True, target_session_id="voice-session")
    assert "not_sent" in response.json()["turns"][0]["answer"]
    with setup[0].app.state.SessionLocal() as db:
        assert db.query(Job).count() == 0


def test_provider_timeout_after_dispatch_can_retry_without_duplicate(setup, monkeypatch):
    async def interrupted(settings, messages, **kwargs):
        if messages[-1]["role"] == "tool":
            raise TimeoutError()
        return call("send_session_input", session_id="voice-session", prompt="do it once")
    monkeypatch.setattr("app.assistant_provider.complete", interrupted)
    response = send(setup, target_session_id="voice-session", allow_dispatch=True)
    assert response.json()["turns"][0]["status"] == "failed"
    tool_then_answer(monkeypatch, "send_session_input", session_id="voice-session", prompt="do it again")
    retry = send(setup, target_session_id="voice-session", allow_dispatch=True)
    assert retry.json()["turns"][0]["status"] == "completed"
    with setup[0].app.state.SessionLocal() as db:
        assert db.query(Job).count() == 1
        assert loads_json(db.scalar(select(Job)).payload_json, {})["raw_prompt"] == "do it once"


@pytest.mark.parametrize("resource", [WorkerGrant, ProjectGrant])
def test_revocation_hides_old_quote_answer_and_descendant(setup, resource):
    assert send(setup, reading=reading()).status_code == 200
    assert send(setup, request_key="followup", text="再展开解释").status_code == 200
    with setup[0].app.state.SessionLocal() as db:
        db.scalar(select(resource)).state = "revoked"
        db.commit()
    result = read(setup)
    assert result.status_code == 200
    assert "PRIVATE" not in result.text
    assert all(t["reading"] is None and not t["answer"] for t in result.json()["turns"])


def test_context_policy_change_hides_old_derivatives(setup):
    send(setup, reading=reading())
    client, headers, _, _ = setup
    r = client.put("/api/privacy/v1/model-context/user", headers=headers,
                   json={"expected_version": 1, "allow_model_send": False})
    assert r.status_code == 200
    assert "PRIVATE" not in read(setup).text
    denied = send(setup, request_key="new", reading=reading())
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "ASSISTANT_CONTEXT_NOT_ALLOWED"


def test_model_wait_releases_write_transaction_and_rechecks_revocation(setup, monkeypatch):
    client = setup[0]
    async def revoke(settings, messages, **kwargs):
        # Independent connection must acquire the write lock while provider is running.
        with client.app.state.SessionLocal() as db:
            db.execute(text("PRAGMA busy_timeout=100"))
            grant = db.scalar(select(WorkerGrant))
            grant.state = "revoked"
            db.commit()
        return {"role": "assistant", "content": "PRIVATE stale answer"}
    monkeypatch.setattr("app.assistant_provider.complete", revoke)
    response = send(setup, reading=reading())
    assert response.status_code == 200, response.text
    assert "PRIVATE" not in response.text
    assert response.json()["turns"][0]["status"] == "failed"


@pytest.mark.parametrize("change", ["runtime", "binding", "controls"])
def test_target_epoch_change_during_provider_blocks_dispatch(setup, monkeypatch, change):
    async def changed(settings, messages, **kwargs):
        with setup[0].app.state.SessionLocal() as db:
            if change == "runtime":
                db.scalar(select(AgentSession)).runtime_session_ref = "new-runtime"
            elif change == "binding":
                db.scalar(select(WorkspaceBinding)).version += 1
            else:
                db.scalar(select(AgentSession)).controls_json = '{"approval_policy":"changed"}'
            db.commit()
        return call("send_session_input", session_id="voice-session", prompt="wrong runtime")
    monkeypatch.setattr("app.assistant_provider.complete", changed)
    response = send(setup, allow_dispatch=True, target_session_id="voice-session")
    assert response.json()["turns"][0]["status"] == "failed"
    with setup[0].app.state.SessionLocal() as db:
        assert db.query(Job).count() == 0


def test_concurrent_identical_request_joins_active_turn(setup, monkeypatch):
    entered, release = Event(), Event()
    async def waiting(settings, messages, **kwargs):
        import asyncio
        entered.set()
        await asyncio.to_thread(release.wait, 5)
        return {"role": "assistant", "content": "one answer"}
    monkeypatch.setattr("app.assistant_provider.complete", waiting)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(send, setup)
        assert entered.wait(3)
        try:
            duplicate = send(setup)
            assert duplicate.status_code == 200
            assert duplicate.json()["turns"][0]["status"] == "processing"
            assert send(setup, request_key="second").status_code == 409
        finally:
            release.set()
        assert first.result().json()["turns"][0]["status"] == "completed"
    with setup[0].app.state.SessionLocal() as db:
        assert db.query(AssistantTurn).count() == 1


def test_crash_expired_lease_recovers_same_turn(setup, monkeypatch):
    send(setup)
    with setup[0].app.state.SessionLocal() as db:
        turn = db.scalar(select(AssistantTurn))
        turn.status, turn.lease_until = "processing", utcnow() - timedelta(seconds=1)
        db.commit()
    assert read(setup).json()["turns"][0]["status"] == "failed"
    assert send(setup).json()["turns"][0]["status"] == "completed"
    with setup[0].app.state.SessionLocal() as db:
        assert db.query(AssistantTurn).count() == 1


def test_other_actor_and_space_cannot_read_or_append_thread(setup):
    client, headers, owner, tid = setup
    with client.app.state.SessionLocal() as db:
        db.add(User(id="other", email="other@example.test", password_hash="unused", role="operator"))
        db.add(Space(space_id="other-space", name="Other", slug="other"))
        db.flush()
        db.add_all([SpaceMembership(space_id=owner["space"]["space_id"], user_id="other", role="operator"),
            SpaceMembership(space_id="other-space", user_id=owner["user"]["id"], role="owner"),
            SessionToken(user_id="other", token_hash=hash_token("other-token"), csrf_hash=hash_token("other-csrf"))])
        db.commit()
    with TestClient(client.app) as other:
        other.cookies.set(SESSION_COOKIE, "other-token")
        other.cookies.set(CSRF_COOKIE, "other-csrf")
        h = {"X-CSRF-Token": "other-csrf", "X-AgentHub-Space": owner["space"]["space_id"]}
        assert other.get(f"/api/assistant/threads/{tid}", headers=h).status_code == 404
        assert other.post(f"/api/assistant/threads/{tid}/turns", headers=h, json={"request_key": "stolen", "text": "read"}).status_code == 404
    assert client.get(f"/api/assistant/threads/{tid}", headers={**headers, "X-AgentHub-Space": "other-space"}).status_code == 404


def test_workspace_file_requires_real_completed_read_and_live_acl(setup):
    client, _, owner, _ = setup
    with client.app.state.SessionLocal() as db:
        db.add(Job(space_id=owner["space"]["space_id"], job_id="file-read", kind="file_read", status="succeeded",
                   worker_id="win-main", workspace_root="E:/work/voice", result_text=dumps_json({"text": "File PRIVATE paragraph"})))
        db.commit()
    source = {"source_type": "workspace_file", "source_id": "file-read", "title": "README.md", "content": "File PRIVATE paragraph"}
    response = send(setup, reading=source)
    assert response.status_code == 200, response.text
    forged = send(setup, request_key="forged", reading={**source, "content": "fabricated"})
    assert forged.status_code == 422
    with client.app.state.SessionLocal() as db:
        db.scalar(select(ProjectGrant)).state = "revoked"
        db.commit()
    assert "PRIVATE" not in read(setup).text


def test_unavailable_provider_no_turn_or_work_is_created(setup):
    setup[0].app.state.settings.voice_agent_api_key = ""
    setup[0].app.state.settings.openai_api_key = ""
    response = send(setup)
    assert response.status_code == 503
    with setup[0].app.state.SessionLocal() as db:
        assert db.query(AssistantTurn).count() == 0


def test_session_privacy_delete_erases_saved_quote_and_reply(setup):
    send(setup, reading=reading())
    client, headers, _, _ = setup
    with client.app.state.SessionLocal() as db:
        stamp = db.scalar(select(AgentSession)).updated_at.isoformat()
    response = client.post("/api/privacy/v1/sessions/voice-session/delete", headers=headers,
                           json={"mutation_id": "delete-private", "expected_updated_at": stamp})
    assert response.status_code == 200, response.text
    with client.app.state.SessionLocal() as db:
        row = db.scalar(select(AssistantTurn))
        assert row.reading_json == "null" and not row.answer and not row.text
    assert "PRIVATE" not in read(setup).text


def test_workspace_file_expiry_does_not_leave_readable_snapshot(setup):
    client, _, owner, _ = setup
    with client.app.state.SessionLocal() as db:
        db.add(Job(space_id=owner["space"]["space_id"], job_id="expired-file", kind="file_read", status="succeeded",
                   worker_id="win-main", workspace_root="E:/work/voice", result_text=dumps_json({"text": "PRIVATE expiring article"})))
        db.commit()
    source = {"source_type": "workspace_file", "source_id": "expired-file", "content": "PRIVATE expiring article"}
    assert send(setup, reading=source).status_code == 200
    with client.app.state.SessionLocal() as db:
        db.scalar(select(Job).where(Job.job_id == "expired-file")).result_text = None
        db.commit()
    response = read(setup)
    assert response.json()["turns"][0]["context_available"] is False
    assert "PRIVATE" not in response.text


def test_forged_session_message_cannot_cross_space(setup):
    client, _, _, _ = setup
    with client.app.state.SessionLocal() as db:
        db.add(Space(space_id="hidden-space", name="Hidden", slug="hidden"))
        db.flush()
        db.add(AgentTimeline(space_id="hidden-space", session_id="voice-session", seq=22,
                            item_type="assistant_message", text="PRIVATE other space"))
        db.commit()
    response = send(setup, reading=reading(source_id="22", content="PRIVATE other space", selection=""))
    assert response.status_code == 404


def test_stale_processor_cannot_finish_or_dispatch_after_new_claim(setup, monkeypatch):
    async def replaced(settings, messages, **kwargs):
        with setup[0].app.state.SessionLocal() as db:
            db.scalar(select(AssistantTurn)).lease_token = "different-processor"
            db.commit()
        return call("send_session_input", session_id="voice-session", prompt="stale instruction")
    monkeypatch.setattr("app.assistant_provider.complete", replaced)
    response = send(setup, target_session_id="voice-session", allow_dispatch=True)
    assert response.status_code == 200
    assert response.json()["turns"][0]["status"] == "processing"
    with setup[0].app.state.SessionLocal() as db:
        assert db.query(Job).count() == 0


@pytest.mark.parametrize("receipt", ["已送达 Claude 交互会话，等待 transcript 同步（psmux:synthetic）",
                                    "已送达后端 CLI，等待 transcript 同步", ""])
def test_interactive_delivery_receipt_is_not_reported_as_finished(setup, monkeypatch, receipt):
    tool_then_answer(monkeypatch, "send_session_input", session_id="voice-session", prompt="One instruction")
    response = send(setup, target_session_id="voice-session", allow_dispatch=True)
    assert response.status_code == 200
    with setup[0].app.state.SessionLocal() as db:
        job = db.scalar(select(Job))
        job.status, job.result_text = "succeeded", receipt
        db.commit()
    dispatch = read(setup).json()["turns"][0]["dispatches"][0]
    assert dispatch["status"] == "delivered"
    assert dispatch["job_status"] == "succeeded"


def test_session_linked_file_inherits_session_model_policy_and_deletion(setup):
    client, headers, owner, _ = setup
    with client.app.state.SessionLocal() as db:
        db.add(Job(space_id=owner["space"]["space_id"], job_id="linked-file", kind="file_read", status="succeeded",
            target_session_id="voice-session", worker_id="win-main", workspace_root="E:/work/voice",
            result_text=dumps_json({"text": "PRIVATE linked file"})))
        db.commit()
    source = {"source_type": "workspace_file", "source_id": "linked-file", "content": "PRIVATE linked file"}
    assert client.put("/api/privacy/v1/model-context/sessions/voice-session", headers=headers,
        json={"expected_version": 0, "allow_model_send": False}).status_code == 200
    denied = send(setup, reading=source)
    assert denied.status_code == 403, denied.text
    assert client.put("/api/privacy/v1/model-context/sessions/voice-session", headers=headers,
        json={"expected_version": 1, "allow_model_send": True}).status_code == 200
    assert send(setup, reading=source).status_code == 200
    with client.app.state.SessionLocal() as db:
        stamp = db.scalar(select(AgentSession)).updated_at.isoformat()
    deleted = client.post("/api/privacy/v1/sessions/voice-session/delete", headers=headers,
        json={"mutation_id": "delete-linked-file", "expected_updated_at": stamp})
    assert deleted.status_code == 200, deleted.text
    with client.app.state.SessionLocal() as db:
        row = db.scalar(select(AssistantTurn))
        assert row.reading_json == "null" and row.answer == "" and row.text == ""
