from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
from threading import Barrier

import pytest
from fastapi import Response
from sqlalchemy import select

from app.core.audit import write_event
from app.core.json import dumps_json, loads_json
from app.core.resource_access import load_delegated_actor
from app.models import (AgentPermission, AgentSession, AgentTaskExecution, AgentTimeline, Event, Job, Memory,
    NotificationRecord, RuntimeConversation, RuntimeEventRecord, RuntimeInstance, SpaceMembership, WorkMutationReceipt, utcnow)
from app.privacy_deletion import DeleteSessionContentIn, delete_session_content
from app.privacy_deletion_models import SessionPrivacyTombstone
from app.voice_action_models import VoiceActionContext, VoiceActionPreview
from tests.test_resource_access import resource_clients, _grant  # noqa: F401

PATH = "/api/privacy/v1/sessions/acl-session-id/delete"
CANARY = "private-content-canary-821"


def _body(client, mutation="delete-session"):
    with client.app.state.SessionLocal() as db:
        session = db.scalar(select(AgentSession).where(AgentSession.session_id == "acl-session-id"))
        return {"mutation_id": mutation, "expected_updated_at": session.updated_at.isoformat()}


def _copies(client, owner):
    space_id, user_id = owner["space"]["space_id"], owner["user"]["id"]
    with client.app.state.SessionLocal() as db:
        session = db.scalar(select(AgentSession).where(AgentSession.session_id == "acl-session-id"))
        session.last_message, session.runtime_metadata_json = CANARY, dumps_json({"messages": [CANARY]})
        db.add_all([
            AgentTimeline(space_id=space_id, session_id=session.session_id, seq=1, item_type="assistant_message", text=CANARY, payload_json=dumps_json({"text": CANARY})),
            AgentPermission(space_id=space_id, permission_id="privacy-permission", session_id=session.session_id,
                worker_id="win-main", backend="codex", kind="approval", title=CANARY, description=CANARY, status="allowed"),
            Job(job_id="privacy-old-job", space_id=space_id, kind="session_input", target_session_id=session.session_id,
                worker_id="win-main", workspace_root=session.workspace_root, status="succeeded", created_by=user_id,
                payload_json=dumps_json({"prompt": CANARY}), result_text=CANARY, error_text=CANARY),
            NotificationRecord(space_id=space_id, recipient_user_id=user_id, transition_key="privacy-notification",
                notification_type="job", source_type="job", source_id="privacy-old-job", session_id=session.session_id,
                title=CANARY, body=CANARY),
            Memory(space_id=space_id, namespace="default", observation=CANARY, source=session.session_id, created_by=user_id),
            VoiceActionContext(space_id=space_id, actor_id=user_id, context_id="privacy-context", target_revision=1, session_id=session.session_id),
            VoiceActionPreview(preview_id="privacy-preview", space_id=space_id, actor_id=user_id, context_id="privacy-context",
                target_revision=1, target_json=dumps_json({"session_id": session.session_id}), authorization_json="{}",
                actions_json=dumps_json([{"prompt": CANARY}]), confirmation_sha256="a"*64, expires_at=utcnow()+timedelta(minutes=5)),
            Event(space_id=space_id, actor_type="user", actor_id=user_id, source_type="session", source_id=session.session_id,
                event_type="session.old_error", level="error", payload_json=dumps_json({"error_text": CANARY})),
        ])
        conversation = RuntimeConversation(conversation_id="privacy-conversation", space_id=space_id, provider="codex",
            provider_scope_ref="win-main", provider_conversation_ref="privacy-provider-ref", compat_session_id=session.session_id)
        db.add(conversation)
        db.flush()
        runtime = RuntimeInstance(runtime_id="privacy-runtime", space_id=space_id, conversation_id=conversation.conversation_id,
            generation=1, owner_worker_id="win-main", adapter_name="test", adapter_version="1", protocol_version="1")
        db.add(runtime)
        db.flush()
        encoded = dumps_json({"text": CANARY})
        db.add(RuntimeEventRecord(producer_event_id="private-provider-event", space_id=space_id,
            conversation_id=conversation.conversation_id, runtime_id=runtime.runtime_id, generation=1,
            producer_epoch="privacy-epoch", stream_id="timeline", producer_seq=1, event_type="timeline.append",
            source="test", payload_schema="timeline.v1", received_at=utcnow(), payload_json=encoded,
            payload_sha256=sha256(encoded.encode()).hexdigest(), payload_bytes=len(encoded.encode()), fold_status="folded"))
        db.commit()


def test_delete_removes_linked_private_copies_preserves_metadata_and_exact_replay(resource_clients):
    client, headers, owner, _, _, _ = resource_clients
    _copies(client, owner)
    body = _body(client)
    result = client.post(PATH, headers=headers, json=body)
    assert result.status_code == 200, result.text
    assert result.json()["scope"] == "agenthub_server"
    assert result.json()["counts"] == {"timeline": 1, "permissions": 1, "jobs": 1, "notifications": 1, "voice_previews": 1}
    assert client.post(PATH, headers=headers, json=body).json() == result.json()
    assert client.post(PATH, headers=headers, json={**body, "expected_updated_at": "2020-01-01T00:00:00"}).status_code == 409
    with client.app.state.SessionLocal() as db:
        assert db.get(SessionPrivacyTombstone, (owner["space"]["space_id"], "acl-session-id")) is not None
        for model in (AgentTimeline, AgentPermission, NotificationRecord, VoiceActionPreview, VoiceActionContext, Memory, RuntimeEventRecord):
            assert db.query(model).count() == 0
        session = db.scalar(select(AgentSession).where(AgentSession.session_id == "acl-session-id"))
        assert session.last_message == "" and session.runtime_metadata_json == "{}"
        job = db.scalar(select(Job).where(Job.job_id == "privacy-old-job"))
        assert job.payload_json == "{}" and job.result_text is None and job.error_text is None
        assert db.get(RuntimeInstance, "privacy-runtime").lifecycle_state == "fenced"
        assert all(CANARY not in event.payload_json for event in db.scalars(select(Event)))
        assert db.query(WorkMutationReceipt).filter_by(operation="privacy.session_content.delete").count() == 1
    assert client.get("/api/sessions", headers=headers).json()["items"] == []
    assert client.get("/api/sync/inbox", headers=headers).status_code == 200
    assert client.get("/api/sessions/acl-session-id", headers=headers).status_code == 410


def test_tombstone_blocks_discovery_timeline_input_and_permission_repopulation(resource_clients):
    client, headers, _, _, _, worker = resource_clients
    client.app.state.settings.runtime_fabric_enabled = True
    result = client.post(PATH, headers=headers, json=_body(client))
    assert result.status_code == 200, result.text
    worker_headers = {"Authorization": f"Bearer {worker['worker_token']}"}
    session = {"session_id": "acl-session-id", "worker_id": "win-main", "backend": "codex",
        "workspace_root": "E:/work", "project_name": CANARY, "runtime_session_ref": "acl-runtime", "last_message": CANARY}
    discovered = client.post("/api/internal/sessions/discovered", headers=worker_headers,
        json={"worker_id": "win-main", "sessions": [session]})
    assert discovered.status_code == 200 and discovered.json()["items"] == []
    timeline = client.post("/api/internal/sessions/acl-session-id/timeline", headers=worker_headers,
        json={"worker_id": "win-main", "items": [{"seq": 1, "item_type": "assistant_message", "text": CANARY}]})
    assert timeline.status_code == 410, timeline.text
    permission = client.post("/api/internal/permissions/requested", headers=worker_headers,
        json={"worker_id": "win-main", "permission": {"permission_id": "deleted-session-permission",
            "session_id": "acl-session-id", "backend": "codex", "kind": "tool_approval", "title": CANARY}})
    assert permission.status_code == 410, permission.text
    runtime = client.post("/api/internal/runtime/v1/open", headers=worker_headers,
        json={"worker_id": "win-main", "producer_epoch": "00000000-0000-0000-0000-000000000001",
            "provider": "codex", "provider_scope_ref": "win-main", "provider_conversation_ref": "acl-runtime",
            "compat_session_id": "acl-session-id", "adapter": {"name": "test", "version": "1"},
            "protocol_version": "1", "mode": "attach", "open_idempotency_key": "deleted-session-open"})
    assert runtime.status_code == 410, runtime.text
    assert client.post("/api/sessions", headers=headers, json=session).status_code == 410
    assert client.post("/api/sessions/acl-session-id/input", headers=headers, json={"prompt": CANARY}).status_code == 410
    with client.app.state.SessionLocal() as db:
        assert db.query(AgentTimeline).count() == 0
        assert db.query(AgentPermission).count() == 0
        assert db.query(Job).count() == 0


@pytest.mark.parametrize("blocker", ["active_job", "task_reference", "stale"])
def test_delete_rejects_active_referenced_or_stale_session_without_partial_clear(resource_clients, blocker):
    client, headers, owner, _, _, _ = resource_clients
    body = _body(client)
    with client.app.state.SessionLocal() as db:
        if blocker == "active_job":
            db.add(Job(space_id=owner["space"]["space_id"], kind="session_input", target_session_id="acl-session-id",
                       status="queued", worker_id="win-main", created_by=owner["user"]["id"]))
        elif blocker == "task_reference":
            db.add(AgentTaskExecution(space_id=owner["space"]["space_id"], task_id="private-task-reference",
                session_id="acl-session-id", status="succeeded"))
        else:
            body["expected_updated_at"] = "2020-01-01T00:00:00"
        db.commit()
    result = client.post(PATH, headers=headers, json=body)
    assert result.status_code == 409, result.text
    assert result.json()["detail"]["code"] == {"active_job": "SESSION_CONTENT_BUSY", "task_reference": "SESSION_CONTENT_REFERENCED", "stale": "SESSION_CONTENT_STALE"}[blocker]
    with client.app.state.SessionLocal() as db:
        assert db.query(SessionPrivacyTombstone).count() == 0
        assert db.scalar(select(AgentSession).where(AgentSession.session_id == "acl-session-id")).last_message == "private-message"


def test_delete_and_replay_require_current_machine_management_and_role(resource_clients):
    client, headers, owner, other, member_headers, _ = resource_clients
    body = _body(client)
    assert _grant(client, headers).status_code == 200
    assert other.post(PATH, headers=member_headers, json=body).status_code == 403
    assert client.post(PATH, headers=headers, json=body).status_code == 200
    with client.app.state.SessionLocal() as db:
        membership = db.scalar(select(SpaceMembership).where(SpaceMembership.space_id == owner["space"]["space_id"],
            SpaceMembership.user_id == owner["user"]["id"]))
        membership.role = "viewer"
        db.commit()
    assert client.post(PATH, headers=headers, json=body).status_code == 403


def test_identical_concurrent_deletions_return_one_receipt(resource_clients):
    client, _, owner, _, _, _ = resource_clients
    payload = DeleteSessionContentIn(**_body(client))
    barrier = Barrier(2)
    def run():
        with client.app.state.SessionLocal() as db:
            actor = load_delegated_actor(db, owner["space"]["space_id"], owner["user"]["id"])
            barrier.wait()
            return delete_session_content("acl-session-id", payload, Response(), db, actor)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: run(), range(2)))
    assert results[0] == results[1]
    with client.app.state.SessionLocal() as db:
        assert db.query(SessionPrivacyTombstone).count() == 1
        assert db.query(WorkMutationReceipt).filter_by(operation="privacy.session_content.delete").count() == 1


def test_abandoned_delete_cannot_later_clear_content(resource_clients):
    client, headers, _, _, _, _ = resource_clients
    body = _body(client)
    abandoned = client.post("/api/work-graph/v2/mutations/delete-session/abandon", headers=headers)
    assert abandoned.status_code == 200, abandoned.text
    response = client.post(PATH, headers=headers, json=body)
    assert response.status_code == 409 and response.json()["detail"]["code"] == "MUTATION_ABANDONED"
    with client.app.state.SessionLocal() as db:
        assert db.query(SessionPrivacyTombstone).count() == 0


def test_new_and_legacy_error_events_never_expose_free_text_or_credentials(resource_clients):
    client, headers, owner, _, _, _ = resource_clients
    payload = {"code": "VOICE_PROVIDER_FAILED", "error_text": CANARY, "message": CANARY,
               "authorization": CANARY, "diagnostics": {"prepared_bytes": 12, "provider_message": CANARY}}
    with client.app.state.SessionLocal() as db:
        current = write_event(db, space_id=owner["space"]["space_id"], actor_type="user", actor_id=owner["user"]["id"],
            source_type="voice", source_id="voice-private", event_type="voice.turn.failed", level="warning", payload=payload)
        db.add(Event(space_id=owner["space"]["space_id"], actor_type="user", actor_id=owner["user"]["id"],
            source_type="voice", source_id="voice-legacy", event_type="voice.turn.failed", level="error", payload_json=dumps_json(payload)))
        db.flush()
        assert CANARY not in current.payload_json
        db.commit()
    response = client.get("/api/events", headers=headers)
    assert response.status_code == 200 and CANARY not in response.text
    assert "VOICE_PROVIDER_FAILED" in response.text
