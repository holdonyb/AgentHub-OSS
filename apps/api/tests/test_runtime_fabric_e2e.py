from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from agenthub_worker.runtime_events import (
    RuntimeConversationIdentity,
    RuntimeEventOutbox,
    RuntimeEventPublisher,
)
from app.core.config import Settings
from app.core.database import reset_database
from app.factory import create_app
from app.models import RuntimeEventRecord, RuntimeProjectionRecord
from conftest import bootstrap_owner, create_worker


@pytest.fixture()
def runtime_e2e_client(tmp_path: Path) -> TestClient:
    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'runtime-e2e.db').as_posix()}",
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
        with TestClient(app) as client:
            yield client
    finally:
        app.state.db_engine.dispose()


def _prepare(client: TestClient) -> tuple[str, dict[str, str]]:
    bootstrap_owner(client)
    worker = create_worker(client, "runtime-e2e-worker")
    worker_id = worker["worker"]["worker_id"]
    headers = {"Authorization": f"Bearer {worker['worker_token']}"}
    response = client.post(
        "/api/internal/sessions/discovered",
        headers=headers,
        json={
            "worker_id": worker_id,
            "sessions": [
                {
                    "session_id": "runtime-e2e-session",
                    "backend": "codex",
                    "worker_id": worker_id,
                    "workspace_root": "E:/work/AgentHub",
                    "project_name": "AgentHub",
                    "runtime_session_ref": "provider-e2e-conversation",
                }
            ],
        },
    )
    assert response.status_code == 200, response.text
    return worker_id, headers


def _identity() -> RuntimeConversationIdentity:
    return RuntimeConversationIdentity(
        conversation_key="codex:e2e",
        provider="codex",
        provider_scope_ref="default",
        provider_conversation_ref="codex_ref_e2e_conversation",
        provider_runtime_ref="codex_ref_e2e_runtime",
        compat_session_id="runtime-e2e-session",
        adapter_name="codex-app-server",
        adapter_version="1",
    )


def _advertisement() -> dict[str, Any]:
    return {
        "enabled": True,
        "protocol_version": "1",
        "supported_payload_schemas": [
            "attention.changed.v1",
            "capability.changed.v1",
            "connectivity.changed.v1",
            "execution.changed.v1",
            "health.changed.v1",
            "timeline.item.v1",
        ],
        "limits": {
            "max_events_per_batch": 100,
            "max_event_bytes": 65_536,
            "max_batch_bytes": 262_144,
            "max_pending_events": 256,
            "max_pending_bytes": 1_048_576,
        },
    }


def _event(
    event_id: str,
    *,
    event_type: str,
    source: str,
    payload_schema: str,
    payload: dict[str, Any],
    provider_event_id: str | None = None,
) -> dict[str, Any]:
    return {
        "event_id": event_id,
        "provider_event_id": provider_event_id,
        "event_type": event_type,
        "source": source,
        "payload_schema": payload_schema,
        # Deliberately identical timestamps: producer sequence, not wall clock,
        # defines causal order inside this stream.
        "provider_at": "2026-08-12T01:00:00Z",
        "observed_at": "2026-08-12T01:00:00Z",
        "payload": payload,
    }


class _ApiBridge:
    def __init__(self, client: TestClient, headers: dict[str, str]) -> None:
        self.client = client
        self.headers = headers

    def open_runtime(
        self,
        payload: dict[str, Any],
        *,
        previous_lease_token: str | None = None,
    ) -> dict[str, Any]:
        headers = dict(self.headers)
        if previous_lease_token:
            headers["X-AgentHub-Runtime-Lease"] = previous_lease_token
        response = self.client.post("/api/internal/runtime/v1/open", headers=headers, json=payload)
        assert response.status_code == 200, response.text
        return response.json()

    def publish_runtime_events(
        self,
        payload: dict[str, Any],
        *,
        lease_token: str,
    ) -> dict[str, Any]:
        response = self.client.post(
            "/api/internal/runtime/v1/events",
            headers={**self.headers, "X-AgentHub-Runtime-Lease": lease_token},
            json=payload,
        )
        assert response.status_code == 200, response.text
        return response.json()


class _LoseFirstPublishAckBridge(_ApiBridge):
    def __init__(self, client: TestClient, headers: dict[str, str]) -> None:
        super().__init__(client, headers)
        self.lost_ack = False

    def publish_runtime_events(
        self,
        payload: dict[str, Any],
        *,
        lease_token: str,
    ) -> dict[str, Any]:
        committed = super().publish_runtime_events(payload, lease_token=lease_token)
        if not self.lost_ack:
            self.lost_ack = True
            raise TimeoutError("simulated terminal acknowledgement loss")
        return committed


@pytest.mark.parametrize("retry_mode", ["restart", "delayed"])
def test_terminal_event_ack_loss_replays_through_the_real_publisher(
    runtime_e2e_client: TestClient,
    tmp_path: Path,
    retry_mode: str,
) -> None:
    worker_id, headers = _prepare(runtime_e2e_client)
    identity = _identity()
    state_root = tmp_path / f"terminal-ack-loss-state-{retry_mode}"
    outbox = RuntimeEventOutbox(state_root)
    publisher = RuntimeEventPublisher(
        _LoseFirstPublishAckBridge(runtime_e2e_client, headers),
        outbox,
        worker_id=worker_id,
    )
    publisher.enqueue(
        identity,
        "provider-events",
        _event(
            "terminal-ack-loss",
            event_type="execution.changed",
            source="provider_structured",
            payload_schema="execution.changed.v1",
            payload={"execution": "succeeded"},
            provider_event_id="provider-terminal-ack-loss",
        ),
    )

    with pytest.raises(TimeoutError, match="acknowledgement loss"):
        publisher.flush(identity, _advertisement())
    if retry_mode == "restart":
        previous_epoch = outbox.producer_epoch
        outbox.close()
        outbox = RuntimeEventOutbox(state_root)
        assert outbox.producer_epoch != previous_epoch
        publisher = RuntimeEventPublisher(
            _ApiBridge(runtime_e2e_client, headers),
            outbox,
            worker_id=worker_id,
        )
    else:
        publisher = RuntimeEventPublisher(
            _ApiBridge(runtime_e2e_client, headers),
            outbox,
            worker_id=worker_id,
            clock=lambda: datetime(2100, 1, 1, tzinfo=timezone.utc),
        )
    assert publisher.flush(identity, _advertisement()) == 1
    assert outbox.pending_count == 0
    outbox.close()

    with runtime_e2e_client.app.state.SessionLocal() as db:
        rows = db.scalars(
            select(RuntimeEventRecord).where(
                RuntimeEventRecord.provider_event_id == "provider-terminal-ack-loss"
            )
        ).all()
        projection = db.scalar(select(RuntimeProjectionRecord))
    assert len(rows) == 1
    assert projection is not None and projection.execution_state == "succeeded"


def test_runtime_fabric_worker_to_server_restart_permission_timeline_and_rollback_e2e(
    runtime_e2e_client: TestClient,
    tmp_path: Path,
) -> None:
    worker_id, headers = _prepare(runtime_e2e_client)
    identity = _identity()
    state_root = tmp_path / "worker-state"
    bridge = _ApiBridge(runtime_e2e_client, headers)

    first_outbox = RuntimeEventOutbox(state_root)
    first_publisher = RuntimeEventPublisher(bridge, first_outbox, worker_id=worker_id)
    for event in (
        _event(
            "e2e-running",
            event_type="execution.changed",
            source="provider_structured",
            payload_schema="execution.changed.v1",
            payload={"execution": "running"},
            provider_event_id="provider-running",
        ),
        _event(
            "e2e-permission",
            event_type="attention.changed",
            source="provider_structured",
            payload_schema="attention.changed.v1",
            payload={"attention_kind": "permission", "request_id": "request-e2e"},
            provider_event_id="provider-permission",
        ),
        _event(
            "e2e-permission-resolved",
            event_type="attention.changed",
            source="provider_structured",
            payload_schema="attention.changed.v1",
            payload={"attention_kind": "none", "request_id": "request-e2e"},
            provider_event_id="provider-permission-resolved",
        ),
        _event(
            "e2e-timeline-structured",
            event_type="timeline.item",
            source="provider_structured",
            payload_schema="timeline.item.v1",
            payload={"provider_item_id": "item-e2e", "provider_revision": 3, "text": "structured"},
            provider_event_id="provider-item-e2e-r3",
        ),
        _event(
            "e2e-timeline-backfill",
            event_type="timeline.item",
            source="transcript_backfill",
            payload_schema="timeline.item.v1",
            payload={"provider_item_id": "item-e2e", "provider_revision": None, "text": "older"},
        ),
    ):
        first_publisher.enqueue(identity, "provider-events", event)
    assert first_publisher.flush(identity, _advertisement()) == 5
    first_binding = first_outbox.runtime_binding(identity.conversation_key)
    assert first_binding is not None
    first_epoch = first_outbox.producer_epoch
    first_outbox.close()

    restarted_outbox = RuntimeEventOutbox(state_root)
    restarted_publisher = RuntimeEventPublisher(bridge, restarted_outbox, worker_id=worker_id)
    restarted_publisher.enqueue(
        identity,
        "provider-events",
        _event(
            "e2e-succeeded",
            event_type="execution.changed",
            source="provider_structured",
            payload_schema="execution.changed.v1",
            payload={"execution": "succeeded"},
            provider_event_id="provider-succeeded",
        ),
    )
    assert restarted_publisher.flush(identity, _advertisement()) == 1
    assert restarted_outbox.producer_epoch != first_epoch
    restarted_outbox.close()

    projection_response = runtime_e2e_client.get(
        "/api/sessions/runtime-e2e-session/runtime-projection/v1"
    )
    assert projection_response.status_code == 200, projection_response.text
    projection = projection_response.json()["projection"]
    assert projection["generation"] == 2
    assert projection["execution"]["state"] == "succeeded"
    assert projection["attention_kind"]["state"] == "none"
    assert projection["attention_kind"]["request_id"] == "request-e2e"

    with runtime_e2e_client.app.state.SessionLocal() as db:
        rows = db.scalars(select(RuntimeEventRecord).order_by(RuntimeEventRecord.received_at)).all()
        stored_projection = db.scalar(select(RuntimeProjectionRecord))
        assert stored_projection is not None
        current_rows = [row for row in rows if row.runtime_id == stored_projection.runtime_id]
        assert len(current_rows) == 6
        assert [row.fold_status for row in current_rows if row.payload_schema == "timeline.item.v1"] == [
            "folded",
            "no_projection_change",
        ]
        assert stored_projection.revision == projection["revision"]
        ledger_count_before_rollback = len(rows)

    stale = runtime_e2e_client.post(
        "/api/internal/runtime/v1/events",
        headers={**headers, "X-AgentHub-Runtime-Lease": str(first_binding["lease_token"])},
        json={
            "batch_id": "stale-old-epoch",
            "worker_id": worker_id,
            "runtime_id": first_binding["runtime_id"],
            "generation": first_binding["generation"],
            "producer_epoch": first_epoch,
            "stream_id": "provider-events",
            "first_seq": 6,
            "last_seq": 6,
            "events": [
                {
                    "seq": 6,
                    **_event(
                        "e2e-stale",
                        event_type="execution.changed",
                        source="provider_structured",
                        payload_schema="execution.changed.v1",
                        payload={"execution": "running"},
                    ),
                }
            ],
        },
    )
    assert stale.status_code in {403, 409}
    assert stale.json()["detail"]["code"] in {
        "RUNTIME_GENERATION_FENCED",
        "RUNTIME_LEASE_INVALID",
        "RUNTIME_PRODUCER_EPOCH_FENCED",
    }

    runtime_e2e_client.app.state.settings.runtime_fabric_enabled = False
    assert runtime_e2e_client.get(
        "/api/sessions/runtime-e2e-session/runtime-projection/v1"
    ).status_code == 404
    legacy = runtime_e2e_client.get("/api/sessions/runtime-e2e-session")
    assert legacy.status_code == 200
    assert "runtime_projection" not in legacy.json()["session"]
    with runtime_e2e_client.app.state.SessionLocal() as db:
        assert len(db.scalars(select(RuntimeEventRecord)).all()) == ledger_count_before_rollback


@pytest.mark.parametrize("advertised_by_worker", [False, True])
def test_feature_off_preserves_old_and_new_worker_legacy_paths(
    tmp_path: Path,
    advertised_by_worker: bool,
) -> None:
    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / f'mixed-{advertised_by_worker}.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        runtime_fabric_enabled=False,
        runtime_fabric_shadow_enabled=False,
        file_transfer_dir=str(tmp_path / "transfers"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as client:
            bootstrap_owner(client)
            worker = create_worker(client, f"mixed-worker-{advertised_by_worker}")
            worker_id = worker["worker"]["worker_id"]
            headers = {"Authorization": f"Bearer {worker['worker_token']}"}
            heartbeat = client.post(
                f"/api/workers/{worker_id}/heartbeat",
                headers=headers,
                json={
                    "status": "online",
                    "capabilities": {"runtime_events_v1": advertised_by_worker},
                },
            )
            assert heartbeat.status_code == 200, heartbeat.text
            assert heartbeat.json()["runtime_fabric"]["enabled"] is False
            discovered = client.post(
                "/api/internal/sessions/discovered",
                headers=headers,
                json={
                    "worker_id": worker_id,
                    "sessions": [
                        {
                            "session_id": f"mixed-session-{advertised_by_worker}",
                            "backend": "codex",
                            "worker_id": worker_id,
                            "workspace_root": "E:/work",
                            "project_name": "mixed",
                            "runtime_session_ref": "provider-mixed",
                        }
                    ],
                },
            )
            assert discovered.status_code == 200, discovered.text
            assert client.get(f"/api/sessions/mixed-session-{advertised_by_worker}").status_code == 200
            assert client.post("/api/internal/runtime/v1/open", headers=headers, json={}).status_code == 404
            with app.state.SessionLocal() as db:
                assert db.scalar(select(RuntimeProjectionRecord)) is None
    finally:
        app.state.db_engine.dispose()


def test_unproven_provider_restart_quarantines_pending_events_across_retries(
    runtime_e2e_client: TestClient,
    tmp_path: Path,
) -> None:
    worker_id, headers = _prepare(runtime_e2e_client)
    identity = _identity()
    root = tmp_path / "quarantine-state"
    bridge = _ApiBridge(runtime_e2e_client, headers)

    first_outbox = RuntimeEventOutbox(root)
    first_publisher = RuntimeEventPublisher(bridge, first_outbox, worker_id=worker_id)
    first_publisher.enqueue(
        identity,
        "provider-events",
        _event(
            "quarantine-initial",
            event_type="execution.changed",
            source="provider_structured",
            payload_schema="execution.changed.v1",
            payload={"execution": "running"},
        ),
    )
    assert first_publisher.flush(identity, _advertisement()) == 1
    first_publisher.enqueue(
        identity,
        "provider-events",
        _event(
            "quarantine-pending",
            event_type="execution.changed",
            source="provider_structured",
            payload_schema="execution.changed.v1",
            payload={"execution": "failed"},
        ),
    )
    first_outbox.close()

    restarted_outbox = RuntimeEventOutbox(root)
    restarted = RuntimeEventPublisher(bridge, restarted_outbox, worker_id=worker_id)
    unproven_identity = replace(identity, provider_runtime_ref="provider-e2e-runtime-replaced")

    with pytest.raises(RuntimeError, match="cannot cross"):
        restarted.flush(unproven_identity, _advertisement())
    with pytest.raises(RuntimeError, match="quarantined"):
        restarted.flush(unproven_identity, _advertisement())

    binding = restarted_outbox.runtime_binding(identity.conversation_key)
    assert binding is not None
    assert binding["quarantined"] is True
    assert restarted_outbox.pending_count == 1
    with runtime_e2e_client.app.state.SessionLocal() as db:
        projection = db.scalar(select(RuntimeProjectionRecord))
        assert projection is not None
        assert projection.generation == 3
        assert db.scalars(
            select(RuntimeEventRecord).where(
                RuntimeEventRecord.runtime_id == projection.runtime_id
            )
        ).all() == []
    restarted_outbox.close()
