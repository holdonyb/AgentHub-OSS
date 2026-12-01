from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import Settings
from app.core.database import reset_database
from app.factory import create_app
from app.models import (
    AgentSession,
    Event,
    RuntimeCapability,
    RuntimeConversation,
    RuntimeEventRecord,
    RuntimeInstance,
    RuntimeProjectionRecord,
    new_id,
    utcnow,
)
from conftest import bootstrap_owner, create_worker


EPOCH = "33333333-3333-4333-8333-333333333333"


@pytest.fixture()
def shadow_client(tmp_path: Path) -> TestClient:
    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'runtime-shadow.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        runtime_fabric_enabled=True,
        runtime_fabric_shadow_enabled=True,
        file_transfer_dir=str(tmp_path / "transfers"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.state.db_engine.dispose()


def _worker(client: TestClient) -> tuple[str, dict[str, str]]:
    bootstrap_owner(client)
    created = create_worker(client)
    worker_id = created["worker"]["worker_id"]
    return worker_id, {"Authorization": f"Bearer {created['worker_token']}"}


def _session(worker_id: str, *, status: str = "ready") -> dict[str, Any]:
    return {
        "session_id": "legacy-session",
        "backend": "codex",
        "worker_id": worker_id,
        "workspace_root": "E:/private/project",
        "project_name": "Private Project",
        "runtime_session_ref": "provider-conversation",
        "status": status,
        "activity_summary": "private activity",
        "last_message": "private message",
        "last_activity_at": "2026-08-12T01:00:00Z",
    }


def _discover(
    client: TestClient,
    worker_id: str,
    headers: dict[str, str],
    *,
    status: str = "ready",
    prefix: str = "/api/internal",
):
    return client.post(
        f"{prefix}/sessions/discovered",
        headers=headers,
        json={"worker_id": worker_id, "sessions": [_session(worker_id, status=status)]},
    )


def _open_structured(client: TestClient, worker_id: str, headers: dict[str, str]) -> dict[str, Any]:
    response = client.post(
        "/api/internal/runtime/v1/open",
        headers=headers,
        json={
            "worker_id": worker_id,
            "producer_epoch": EPOCH,
            "provider": "codex",
            "provider_scope_ref": "default",
            "provider_conversation_ref": "provider-conversation",
            "provider_runtime_ref": "provider-conversation",
            "compat_session_id": "legacy-session",
            "adapter": {"name": "codex-app-server", "version": "1"},
            "protocol_version": "1",
            "mode": "attach",
            "open_idempotency_key": "structured-open",
            "previous": {"runtime_id": None, "generation": None},
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_shadow_flag_defaults_off_and_legacy_response_is_unchanged(client: TestClient) -> None:
    worker_id, headers = _worker(client)

    response = _discover(client, worker_id, headers)

    assert response.status_code == 200
    assert response.json() == {"items": [{"session_id": "legacy-session"}]}
    with client.app.state.SessionLocal() as db:
        assert db.scalar(select(RuntimeConversation)) is None


def test_shadow_and_event_ingestion_flags_are_independent_and_rollback_retains_ledger(
    shadow_client: TestClient,
) -> None:
    worker_id, headers = _worker(shadow_client)
    assert _discover(shadow_client, worker_id, headers).status_code == 200
    with shadow_client.app.state.SessionLocal() as db:
        event_count = len(db.scalars(select(RuntimeEventRecord)).all())
        conversation_id = db.scalar(select(RuntimeConversation.conversation_id))
    assert event_count > 0
    assert conversation_id is not None

    shadow_client.app.state.settings.runtime_fabric_shadow_enabled = False
    shadow_client.app.state.settings.runtime_fabric_enabled = False
    response = _discover(shadow_client, worker_id, headers, status="running")
    blocked_open = shadow_client.post("/api/internal/runtime/v1/open", headers=headers, json={})

    assert response.status_code == 200
    assert response.json() == {"items": [{"session_id": "legacy-session"}]}
    assert blocked_open.status_code == 404
    assert blocked_open.json()["detail"]["code"] == "RUNTIME_FABRIC_DISABLED"
    with shadow_client.app.state.SessionLocal() as db:
        assert len(db.scalars(select(RuntimeEventRecord)).all()) == event_count
        assert db.get(RuntimeConversation, conversation_id) is not None
        session = db.scalar(select(AgentSession).where(AgentSession.session_id == "legacy-session"))
        assert session is not None
        assert session.status == "running"


@pytest.mark.parametrize("prefix", ["/api/internal", "/api/worker"])
def test_legacy_discovery_creates_low_authority_shadow_without_sensitive_payload(
    shadow_client: TestClient,
    prefix: str,
) -> None:
    worker_id, headers = _worker(shadow_client)

    response = _discover(shadow_client, worker_id, headers, prefix=prefix)

    assert response.status_code == 200
    assert response.json() == {"items": [{"session_id": "legacy-session"}]}
    with shadow_client.app.state.SessionLocal() as db:
        conversation = db.scalar(select(RuntimeConversation))
        runtime = db.scalar(select(RuntimeInstance))
        projection = db.scalar(select(RuntimeProjectionRecord))
        events = db.scalars(select(RuntimeEventRecord).order_by(RuntimeEventRecord.producer_seq)).all()
        assert conversation is not None
        assert conversation.provider_scope_ref == f"legacy-worker:{worker_id}"
        assert conversation.compat_session_id == "legacy-session"
        assert runtime is not None
        assert runtime.adapter_name == "legacy-compat"
        assert runtime.generation == 1
        assert projection is not None
        assert projection.execution_state == "idle"
        assert projection.execution_source == "legacy_discovery"
        assert {event.source for event in events} == {"legacy_discovery"}
        serialized = " ".join(event.payload_json for event in events)
        assert "private activity" not in serialized
        assert "private message" not in serialized
        assert "E:/private/project" not in serialized


def test_later_legacy_snapshot_cannot_override_structured_state_and_records_payload_free_mismatch(
    shadow_client: TestClient,
) -> None:
    worker_id, headers = _worker(shadow_client)
    shadow_client.app.state.settings.runtime_fabric_shadow_enabled = False
    assert _discover(shadow_client, worker_id, headers, status="running").status_code == 200
    opened = _open_structured(shadow_client, worker_id, headers)
    shadow_client.app.state.settings.runtime_fabric_shadow_enabled = True
    structured = shadow_client.post(
        "/api/internal/runtime/v1/events",
        headers={**headers, "X-AgentHub-Runtime-Lease": opened["lease_token"]},
        json={
            "batch_id": "structured-running",
            "worker_id": worker_id,
            "runtime_id": opened["runtime_id"],
            "generation": opened["generation"],
            "producer_epoch": EPOCH,
            "stream_id": "provider-events",
            "first_seq": 1,
            "last_seq": 1,
            "events": [
                {
                    "seq": 1,
                    "event_id": "structured-running-1",
                    "provider_event_id": "provider-running-1",
                    "event_type": "execution.changed",
                    "source": "provider_structured",
                    "payload_schema": "execution.changed.v1",
                    "provider_at": "2026-08-12T01:01:00Z",
                    "observed_at": "2026-08-12T01:01:00Z",
                    "payload": {"execution": "running"},
                }
            ],
        },
    )
    assert structured.status_code == 200, structured.text

    response = _discover(shadow_client, worker_id, headers, status="ready")

    assert response.status_code == 200
    assert response.json() == {"items": [{"session_id": "legacy-session"}]}
    with shadow_client.app.state.SessionLocal() as db:
        projection = db.scalar(select(RuntimeProjectionRecord))
        assert projection is not None
        assert projection.execution_state == "running"
        assert projection.execution_source == "provider_structured"
        legacy_rows = db.scalars(
            select(RuntimeEventRecord).where(
                RuntimeEventRecord.runtime_id == opened["runtime_id"],
                RuntimeEventRecord.source == "legacy_discovery",
            )
        ).all()
        assert legacy_rows
        assert {row.producer_epoch for row in legacy_rows} == {f"legacy-worker:{worker_id}"}
        mismatch = db.scalar(
            select(Event)
            .where(Event.event_type == "runtime.shadow.mismatch")
            .order_by(Event.created_at.desc())
        )
        assert mismatch is not None
        payload = json.loads(mismatch.payload_json)
        assert set(payload) <= {
            "classification",
            "field",
            "canonical_source",
            "legacy_source",
            "generation",
            "projection_revision",
        }
        assert "running" not in mismatch.payload_json
        assert "ready" not in mismatch.payload_json
        assert "private" not in mismatch.payload_json


def test_shadow_failure_does_not_roll_back_or_change_legacy_discovery(
    shadow_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker_id, headers = _worker(shadow_client)

    def fail_shadow(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("private failure detail")

    monkeypatch.setattr("app.runtime_compat.RuntimeCompatibilityService.observe_session", fail_shadow)

    response = _discover(shadow_client, worker_id, headers)

    assert response.status_code == 200
    assert response.json() == {"items": [{"session_id": "legacy-session"}]}
    with shadow_client.app.state.SessionLocal() as db:
        assert db.scalar(select(AgentSession).where(AgentSession.session_id == "legacy-session")) is not None
        failure = db.scalar(select(Event).where(Event.event_type == "runtime.shadow.failed"))
        assert failure is not None
        assert "private failure detail" not in failure.payload_json


def test_legacy_timeline_is_append_only_shadow_and_cannot_replace_structured_winner(
    shadow_client: TestClient,
) -> None:
    worker_id, headers = _worker(shadow_client)
    assert _discover(shadow_client, worker_id, headers).status_code == 200
    first = shadow_client.post(
        "/api/internal/sessions/legacy-session/timeline",
        headers=headers,
        json={
            "worker_id": worker_id,
            "replace": True,
            "items": [{"seq": 1, "item_type": "assistant_message", "role": "assistant", "text": "old"}],
        },
    )
    assert first.status_code == 200, first.text

    with shadow_client.app.state.SessionLocal() as db:
        legacy = db.scalar(
            select(RuntimeEventRecord).where(RuntimeEventRecord.payload_schema == "timeline.item.v1")
        )
        assert legacy is not None
        structured_payload = {
            "provider_item_id": "legacy-seq:1",
            "provider_revision": 3,
            "text": "structured revision",
        }
        payload_json = json.dumps(structured_payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        structured = RuntimeEventRecord(
            runtime_event_id=new_id("rte"),
            producer_event_id="structured-timeline-3",
            space_id=legacy.space_id,
            conversation_id=legacy.conversation_id,
            runtime_id=legacy.runtime_id,
            generation=legacy.generation,
            producer_epoch="44444444-4444-4444-8444-444444444444",
            stream_id="structured-timeline",
            producer_seq=1,
            provider_event_id="provider-item-1-r3",
            event_type="timeline.item",
            source="provider_structured",
            payload_schema="timeline.item.v1",
            provider_at=None,
            observed_at=utcnow(),
            received_at=utcnow(),
            expires_at=None,
            payload_json=payload_json,
            payload_sha256=hashlib.sha256(payload_json.encode("utf-8")).hexdigest(),
            payload_bytes=len(payload_json.encode("utf-8")),
            fold_status="folded",
            projection_revision_applied=2,
        )
        db.add(structured)
        db.commit()
        structured_id = structured.runtime_event_id

    second = shadow_client.post(
        "/api/internal/sessions/legacy-session/timeline",
        headers=headers,
        json={
            "worker_id": worker_id,
            "replace": True,
            "items": [{"seq": 1, "item_type": "assistant_message", "role": "assistant", "text": "older"}],
        },
    )
    assert second.status_code == 200, second.text
    assert second.json()["items"][0]["text"] == "older"
    with shadow_client.app.state.SessionLocal() as db:
        assert db.get(RuntimeEventRecord, structured_id) is not None
        latest_legacy = db.scalar(
            select(RuntimeEventRecord)
            .where(
                RuntimeEventRecord.payload_schema == "timeline.item.v1",
                RuntimeEventRecord.source == "legacy_replace",
            )
            .order_by(RuntimeEventRecord.received_at.desc(), RuntimeEventRecord.runtime_event_id.desc())
        )
        assert latest_legacy is not None
        assert latest_legacy.fold_status == "no_projection_change"


def test_provider_snapshot_shadows_only_registered_capabilities(shadow_client: TestClient) -> None:
    worker_id, headers = _worker(shadow_client)
    assert _discover(shadow_client, worker_id, headers).status_code == 200

    response = shadow_client.post(
        "/api/internal/providers/snapshot",
        headers=headers,
        json={
            "worker_id": worker_id,
            "providers": [
                {
                    "backend": "codex",
                    "status": "ready",
                    "features": {
                        "permission_events": True,
                        "timeline_revisions": False,
                        "unregistered_secret": "must-not-enter-ledger",
                    },
                    "diagnostics": {"private": "must-not-enter-ledger"},
                    "fetched_at": "2026-08-12T01:02:00Z",
                }
            ],
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["items"][0]["backend"] == "codex"
    with shadow_client.app.state.SessionLocal() as db:
        capabilities = db.scalars(select(RuntimeCapability).order_by(RuntimeCapability.capability_key)).all()
        assert [item.capability_key for item in capabilities] == ["permission_events", "timeline_revisions"]
        assert {item.winning_source for item in capabilities} == {"configured_fallback"}
        payloads = " ".join(
            db.scalars(
                select(RuntimeEventRecord.payload_json).where(
                    RuntimeEventRecord.payload_schema == "capability.changed.v1"
                )
            ).all()
        )
        assert "unregistered_secret" not in payloads
        assert "must-not-enter-ledger" not in payloads
