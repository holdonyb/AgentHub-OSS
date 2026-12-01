from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import Settings
from app.core.database import reset_database
from app.core.security import hash_token
from app.factory import create_app
from app.models import (
    AgentSession,
    RuntimeEventRecord,
    RuntimeProjectionRecord,
    RuntimeWriterLease,
    Space,
    Worker,
)
from conftest import auth_headers, bootstrap_owner, create_worker, login


ROUTE_PREFIXES = ("/api/internal", "/api/worker")
EPOCH = "11111111-1111-4111-8111-111111111111"


@pytest.fixture()
def runtime_api_client(tmp_path: Path) -> TestClient:
    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'runtime-api.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        runtime_fabric_enabled=True,
        file_transfer_dir=str(tmp_path / "transfers"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.state.db_engine.dispose()


def _prepare_worker(client: TestClient) -> tuple[str, dict[str, str]]:
    bootstrap_owner(client)
    worker = create_worker(client)
    worker_id = worker["worker"]["worker_id"]
    headers = {"Authorization": f"Bearer {worker['worker_token']}"}
    discovered = client.post(
        "/api/internal/sessions/discovered",
        headers=headers,
        json={
            "worker_id": worker_id,
            "sessions": [
                {
                    "session_id": "legacy-session",
                    "backend": "codex",
                    "worker_id": worker_id,
                    "workspace_root": "E:/work/AgentHub",
                    "project_name": "AgentHub",
                    "runtime_session_ref": "provider-conversation",
                }
            ],
        },
    )
    assert discovered.status_code == 200, discovered.text
    return worker_id, headers


def _open_payload(worker_id: str) -> dict[str, Any]:
    return {
        "worker_id": worker_id,
        "producer_epoch": EPOCH,
        "provider": "codex",
        "provider_scope_ref": "default",
        "provider_conversation_ref": "provider-conversation",
        "provider_runtime_ref": "provider-runtime-1",
        "compat_session_id": "legacy-session",
        "adapter": {"name": "codex-app-server", "version": "1"},
        "protocol_version": "1",
        "mode": "attach",
        "open_idempotency_key": "open-request-1",
        "previous": {"runtime_id": None, "generation": None},
    }


def _event_payload(opened: dict[str, Any], worker_id: str) -> dict[str, Any]:
    return {
        "batch_id": "batch-1",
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
                "event_id": "producer-event-1",
                "provider_event_id": "provider-event-1",
                "event_type": "execution.changed",
                "source": "provider_structured",
                "payload_schema": "execution.changed.v1",
                "provider_at": "2026-08-12T00:59:59Z",
                "observed_at": "2026-08-12T01:00:00Z",
                "payload": {"execution": "running"},
            }
        ],
    }


def _open(client: TestClient, prefix: str, worker_id: str, headers: dict[str, str]) -> dict[str, Any]:
    response = client.post(f"{prefix}/runtime/v1/open", headers=headers, json=_open_payload(worker_id))
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


@pytest.mark.parametrize("prefix", ROUTE_PREFIXES)
def test_runtime_open_has_private_relay_parity_and_stores_only_token_hash(
    runtime_api_client: TestClient,
    prefix: str,
) -> None:
    worker_id, headers = _prepare_worker(runtime_api_client)

    opened = _open(runtime_api_client, prefix, worker_id, headers)

    assert opened["generation"] == 1
    assert opened["producer_epoch"] == EPOCH
    assert opened["lease_token"].startswith("rwl_")
    assert opened["lease_revision"] == 1
    assert opened["projection_revision"] == 0
    assert opened["protocol_version"] == "1"
    assert opened["supported_payload_schemas"] == [
        "attention.changed.v1",
        "capability.changed.v1",
        "connectivity.changed.v1",
        "execution.changed.v1",
        "health.changed.v1",
        "timeline.item.v1",
    ]
    assert opened["limits"] == {
        "max_events_per_batch": 100,
        "max_event_bytes": 65536,
        "max_batch_bytes": 262144,
        "max_pending_events": 256,
        "max_pending_bytes": 1048576,
    }
    with runtime_api_client.app.state.SessionLocal() as db:
        lease = db.scalar(select(RuntimeWriterLease))
        assert lease is not None
        assert lease.token_hash == hash_token(opened["lease_token"])
        assert opened["lease_token"] not in repr(lease.__dict__)


@pytest.mark.parametrize("prefix", ROUTE_PREFIXES)
def test_runtime_events_have_private_relay_parity_and_bounded_ack(
    runtime_api_client: TestClient,
    prefix: str,
) -> None:
    worker_id, headers = _prepare_worker(runtime_api_client)
    opened = _open(runtime_api_client, prefix, worker_id, headers)
    event_headers = {
        **headers,
        "X-AgentHub-Runtime-Lease": opened["lease_token"],
    }

    accepted = runtime_api_client.post(
        f"{prefix}/runtime/v1/events",
        headers=event_headers,
        json=_event_payload(opened, worker_id),
    )
    duplicate = runtime_api_client.post(
        f"{prefix}/runtime/v1/events",
        headers=event_headers,
        json=_event_payload(opened, worker_id),
    )

    assert accepted.status_code == 200, accepted.text
    assert accepted.headers["cache-control"] == "no-store"
    assert accepted.json() == {
        "status": "accepted",
        "acked_through": 1,
        "duplicate_sequences": [],
        "pending_sequences": [],
        "missing_sequences": [],
        "current_generation": 1,
        "projection_revision": 1,
        "resync": None,
    }
    assert duplicate.status_code == 200, duplicate.text
    assert duplicate.json()["status"] == "duplicate"
    assert duplicate.json()["duplicate_sequences"] == [1]
    with runtime_api_client.app.state.SessionLocal() as db:
        assert len(db.scalars(select(RuntimeEventRecord)).all()) == 1
        projection = db.scalar(select(RuntimeProjectionRecord))
        assert projection is not None and projection.execution_state == "running"


@pytest.mark.parametrize("prefix", ROUTE_PREFIXES)
def test_runtime_events_return_stable_fencing_and_schema_error_codes(
    runtime_api_client: TestClient,
    prefix: str,
) -> None:
    worker_id, headers = _prepare_worker(runtime_api_client)
    opened = _open(runtime_api_client, prefix, worker_id, headers)
    payload = _event_payload(opened, worker_id)

    wrong_lease = runtime_api_client.post(
        f"{prefix}/runtime/v1/events",
        headers={**headers, "X-AgentHub-Runtime-Lease": "rwl_wrong"},
        json=payload,
    )
    assert wrong_lease.status_code == 403
    assert wrong_lease.json()["detail"]["code"] == "RUNTIME_LEASE_INVALID"
    assert "rwl_wrong" not in wrong_lease.text

    payload["events"][0]["payload_schema"] = "unknown.v1"
    unknown_schema = runtime_api_client.post(
        f"{prefix}/runtime/v1/events",
        headers={**headers, "X-AgentHub-Runtime-Lease": opened["lease_token"]},
        json=payload,
    )
    assert unknown_schema.status_code == 422
    assert unknown_schema.json()["detail"]["code"] == "RUNTIME_SCHEMA_UNSUPPORTED"
    assert "running" not in unknown_schema.text


@pytest.mark.parametrize("prefix", ROUTE_PREFIXES)
def test_runtime_api_requires_worker_binding_strict_envelopes_and_timezone(
    runtime_api_client: TestClient,
    prefix: str,
) -> None:
    worker_id, headers = _prepare_worker(runtime_api_client)
    payload = _open_payload(worker_id)
    payload["unexpected"] = "fail-closed"
    extra = runtime_api_client.post(f"{prefix}/runtime/v1/open", headers=headers, json=payload)
    assert extra.status_code == 422
    assert extra.json()["detail"]["code"] == "RUNTIME_REQUEST_INVALID"

    opened = _open(runtime_api_client, prefix, worker_id, headers)
    events = _event_payload(opened, worker_id)
    events["events"][0]["provider_at"] = "2026-08-12T00:59:59"
    naive = runtime_api_client.post(
        f"{prefix}/runtime/v1/events",
        headers={**headers, "X-AgentHub-Runtime-Lease": opened["lease_token"]},
        json=events,
    )
    assert naive.status_code == 422
    assert naive.json()["detail"]["code"] == "RUNTIME_TIMESTAMP_TIMEZONE_REQUIRED"

    wrong_worker = _open_payload("other-worker")
    mismatch = runtime_api_client.post(
        f"{prefix}/runtime/v1/open",
        headers=headers,
        json=wrong_worker,
    )
    assert mismatch.status_code == 403
    assert mismatch.json()["detail"]["code"] == "WORKER_ID_MISMATCH"


@pytest.mark.parametrize("prefix", ROUTE_PREFIXES)
def test_runtime_api_rejects_unsupported_encoding_and_declared_oversize(
    runtime_api_client: TestClient,
    prefix: str,
) -> None:
    worker_id, headers = _prepare_worker(runtime_api_client)

    encoded = runtime_api_client.post(
        f"{prefix}/runtime/v1/open",
        headers={**headers, "Content-Encoding": "gzip"},
        json=_open_payload(worker_id),
    )
    assert encoded.status_code == 415
    assert encoded.json()["detail"]["code"] == "RUNTIME_CONTENT_ENCODING_UNSUPPORTED"

    oversized = runtime_api_client.post(
        f"{prefix}/runtime/v1/open",
        headers={**headers, "Content-Length": "300000"},
        content=b"{}",
    )
    assert oversized.status_code == 413
    assert oversized.json()["detail"]["code"] == "RUNTIME_BATCH_TOO_LARGE"

    actual_oversized = runtime_api_client.post(
        f"{prefix}/runtime/v1/open",
        headers={**headers, "Content-Type": "application/json", "Content-Length": "2"},
        content=b'{"padding":"' + (b"x" * 300_000) + b'"}',
    )
    assert actual_oversized.status_code == 413
    assert actual_oversized.json()["detail"]["code"] == "RUNTIME_BATCH_TOO_LARGE"

    def chunked_body():
        yield b'{"padding":"'
        yield b"x" * 150_000
        yield b"y" * 150_000
        yield b'"}'

    chunked = runtime_api_client.post(
        f"{prefix}/runtime/v1/open",
        headers={
            **headers,
            "Content-Type": "application/json",
            "Transfer-Encoding": "chunked",
        },
        content=chunked_body(),
    )
    assert chunked.status_code == 413
    assert chunked.json()["detail"]["code"] == "RUNTIME_BATCH_TOO_LARGE"


@pytest.mark.parametrize("prefix", ROUTE_PREFIXES)
def test_runtime_events_require_lease_header_without_echoing_request_data(
    runtime_api_client: TestClient,
    prefix: str,
) -> None:
    worker_id, headers = _prepare_worker(runtime_api_client)
    opened = _open(runtime_api_client, prefix, worker_id, headers)

    response = runtime_api_client.post(
        f"{prefix}/runtime/v1/events",
        headers=headers,
        json=_event_payload(opened, worker_id),
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "RUNTIME_LEASE_REQUIRED"
    assert "running" not in response.text


@pytest.mark.parametrize("prefix", ROUTE_PREFIXES)
def test_runtime_sparse_gap_requests_bounded_resync_as_a_normal_protocol_response(
    runtime_api_client: TestClient,
    prefix: str,
) -> None:
    worker_id, headers = _prepare_worker(runtime_api_client)
    opened = _open(runtime_api_client, prefix, worker_id, headers)
    payload = _event_payload(opened, worker_id)
    payload["first_seq"] = 257
    payload["last_seq"] = 257
    payload["events"][0]["seq"] = 257

    response = runtime_api_client.post(
        f"{prefix}/runtime/v1/events",
        headers={**headers, "X-AgentHub-Runtime-Lease": opened["lease_token"]},
        json=payload,
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "resync_required"
    assert response.json()["acked_through"] == 0
    assert response.json()["resync"] == {"reason": "pending_gap_limit", "from_seq": 1}
    with runtime_api_client.app.state.SessionLocal() as db:
        assert db.scalar(select(RuntimeEventRecord)) is None


@pytest.mark.parametrize("prefix", ROUTE_PREFIXES)
def test_runtime_api_requires_worker_authentication(runtime_api_client: TestClient, prefix: str) -> None:
    response = runtime_api_client.post(f"{prefix}/runtime/v1/open", json={})

    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "AUTH_REQUIRED"


def test_runtime_cors_allows_the_custom_lease_header(runtime_api_client: TestClient) -> None:
    response = runtime_api_client.options(
        "/api/worker/runtime/v1/events",
        headers={
            "Origin": "http://localhost:43073",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,x-agenthub-runtime-lease,content-type",
        },
    )

    assert response.status_code == 200
    assert "x-agenthub-runtime-lease" in response.headers["access-control-allow-headers"].lower()


def test_runtime_limits_and_ttls_are_injected_from_server_settings(tmp_path: Path) -> None:
    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'runtime-custom-limits.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        runtime_fabric_enabled=True,
        runtime_fabric_max_events_per_batch=1,
        runtime_fabric_max_event_bytes=4096,
        runtime_fabric_max_batch_bytes=8192,
        runtime_fabric_max_pending_events=8,
        runtime_fabric_max_pending_bytes=16384,
        runtime_fabric_state_ttl_seconds=120,
        runtime_fabric_capability_ttl_seconds=600,
        runtime_fabric_lease_renew_seconds=60,
        runtime_fabric_lease_ttl_seconds=180,
        file_transfer_dir=str(tmp_path / "transfers-custom"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as client:
            worker_id, headers = _prepare_worker(client)
            opened = _open(client, "/api/internal", worker_id, headers)
            assert opened["limits"] == {
                "max_events_per_batch": 1,
                "max_event_bytes": 4096,
                "max_batch_bytes": 8192,
                "max_pending_events": 8,
                "max_pending_bytes": 16384,
            }
            assert opened["ttl_seconds"] == {"structured_state": 120, "capability": 600}
            lease_renew_by = opened["lease_renew_by"]
            lease_expires_at = opened["lease_expires_at"]
            assert lease_renew_by.endswith("Z")
            assert lease_expires_at.endswith("Z")
            renew_at = datetime.fromisoformat(lease_renew_by.replace("Z", "+00:00"))
            expires_at = datetime.fromisoformat(lease_expires_at.replace("Z", "+00:00"))
            assert expires_at - renew_at == timedelta(seconds=120)

            payload = _event_payload(opened, worker_id)
            payload["last_seq"] = 2
            payload["events"].append(
                {
                    **payload["events"][0],
                    "seq": 2,
                    "event_id": "producer-event-2",
                    "provider_event_id": "provider-event-2",
                }
            )
            rejected = client.post(
                "/api/internal/runtime/v1/events",
                headers={**headers, "X-AgentHub-Runtime-Lease": opened["lease_token"]},
                json=payload,
            )
            assert rejected.status_code == 422
            assert rejected.json()["detail"]["code"] == "RUNTIME_BATCH_COUNT_INVALID"

            accepted = client.post(
                "/api/internal/runtime/v1/events",
                headers={**headers, "X-AgentHub-Runtime-Lease": opened["lease_token"]},
                json=_event_payload(opened, worker_id),
            )
            assert accepted.status_code == 200, accepted.text
            with app.state.SessionLocal() as db:
                row = db.scalar(select(RuntimeEventRecord))
                assert row is not None
                assert row.expires_at - row.received_at == timedelta(seconds=120)
    finally:
        app.state.db_engine.dispose()


@pytest.mark.parametrize("prefix", ROUTE_PREFIXES)
def test_runtime_api_derives_tenant_from_worker_and_rejects_cross_space_runtime_ids(
    runtime_api_client: TestClient,
    prefix: str,
) -> None:
    worker_id, headers = _prepare_worker(runtime_api_client)
    opened = _open(runtime_api_client, prefix, worker_id, headers)
    worker_two_token = "worker-two-token"
    with runtime_api_client.app.state.SessionLocal() as db:
        db.add(Space(space_id="spc-two", name="Two", slug="two"))
        db.commit()
        db.add(
            Worker(
                id="wrk-two",
                space_id="spc-two",
                worker_id="worker-2",
                machine_name="other",
                os="linux",
                token_hash=hash_token(worker_two_token),
            )
        )
        db.add(
            AgentSession(
                id="ses-two",
                space_id="spc-two",
                session_id="legacy-two",
                backend="codex",
                worker_id="worker-2",
                workspace_root="/srv/two",
                project_name="two",
                namespace="default",
                mode="workbench",
                runtime_session_ref="provider-two",
            )
        )
        db.commit()
    payload = _event_payload(opened, "worker-2")

    response = runtime_api_client.post(
        f"{prefix}/runtime/v1/events",
        headers={
            "Authorization": f"Bearer {worker_two_token}",
            "X-AgentHub-Runtime-Lease": opened["lease_token"],
        },
        json=payload,
    )

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "RUNTIME_NOT_FOUND"
    assert opened["conversation_id"] not in response.text
    with runtime_api_client.app.state.SessionLocal() as db:
        assert db.scalar(select(RuntimeEventRecord)) is None


@pytest.mark.parametrize("prefix", ROUTE_PREFIXES)
def test_runtime_api_fences_generation_and_producer_epoch_before_insertion(
    runtime_api_client: TestClient,
    prefix: str,
) -> None:
    worker_id, headers = _prepare_worker(runtime_api_client)
    opened = _open(runtime_api_client, prefix, worker_id, headers)
    event_headers = {**headers, "X-AgentHub-Runtime-Lease": opened["lease_token"]}

    stale_generation = _event_payload(opened, worker_id)
    stale_generation["generation"] = 2
    generation_response = runtime_api_client.post(
        f"{prefix}/runtime/v1/events",
        headers=event_headers,
        json=stale_generation,
    )
    assert generation_response.status_code == 409
    assert generation_response.json()["detail"]["code"] == "RUNTIME_GENERATION_FENCED"

    wrong_epoch = _event_payload(opened, worker_id)
    wrong_epoch["producer_epoch"] = "22222222-2222-4222-8222-222222222222"
    epoch_response = runtime_api_client.post(
        f"{prefix}/runtime/v1/events",
        headers=event_headers,
        json=wrong_epoch,
    )
    assert epoch_response.status_code == 409
    assert epoch_response.json()["detail"]["code"] == "RUNTIME_PRODUCER_EPOCH_FENCED"

    with runtime_api_client.app.state.SessionLocal() as db:
        assert db.scalar(select(RuntimeEventRecord)) is None


def test_runtime_api_rate_limit_returns_retry_after(tmp_path: Path) -> None:
    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'runtime-rate-limit.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=True,
        runtime_fabric_enabled=True,
        runtime_fabric_rate_limit_count=1,
        runtime_fabric_rate_limit_window_seconds=60,
        file_transfer_dir=str(tmp_path / "transfers-rate-limit"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as client:
            worker_id, headers = _prepare_worker(client)
            first = client.post(
                "/api/internal/runtime/v1/open",
                headers={**headers, "X-Forwarded-For": "198.51.100.10"},
                json=_open_payload(worker_id),
            )
            assert first.status_code == 200, first.text
            limited = client.post(
                "/api/internal/runtime/v1/open",
                headers={**headers, "X-Forwarded-For": "203.0.113.20"},
                json=_open_payload(worker_id),
            )
            assert limited.status_code == 429
            assert limited.json()["detail"]["code"] == "RUNTIME_RATE_LIMITED"
            assert int(limited.headers["retry-after"]) >= 1
    finally:
        app.state.db_engine.dispose()


def test_runtime_rate_limit_ignores_client_prepended_xff_through_a_trusted_proxy(
    tmp_path: Path,
) -> None:
    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'runtime-trusted-proxy-rate-limit.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=True,
        runtime_fabric_enabled=True,
        runtime_fabric_rate_limit_count=1,
        runtime_fabric_rate_limit_window_seconds=60,
        trusted_proxy_ips=["testclient"],
        file_transfer_dir=str(tmp_path / "transfers-trusted-proxy-rate-limit"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as client:
            worker_id, headers = _prepare_worker(client)
            first = client.post(
                "/api/internal/runtime/v1/open",
                headers={
                    **headers,
                    "X-Forwarded-For": "198.51.100.200, 203.0.113.10",
                },
                json=_open_payload(worker_id),
            )
            assert first.status_code == 200, first.text
            limited = client.post(
                "/api/internal/runtime/v1/open",
                headers={
                    **headers,
                    "X-Forwarded-For": "192.0.2.55, 203.0.113.10",
                },
                json=_open_payload(worker_id),
            )
            assert limited.status_code == 429
            assert limited.json()["detail"]["code"] == "RUNTIME_RATE_LIMITED"
    finally:
        app.state.db_engine.dispose()


@pytest.mark.parametrize("prefix", ROUTE_PREFIXES)
def test_runtime_api_rotates_lease_on_proven_new_epoch_reattach(
    runtime_api_client: TestClient,
    prefix: str,
) -> None:
    worker_id, headers = _prepare_worker(runtime_api_client)
    first = _open(runtime_api_client, prefix, worker_id, headers)
    second_epoch = "22222222-2222-4222-8222-222222222222"
    payload = _open_payload(worker_id)
    payload["producer_epoch"] = second_epoch
    payload["previous"] = {
        "runtime_id": first["runtime_id"],
        "generation": first["generation"],
    }

    reattached_response = runtime_api_client.post(
        f"{prefix}/runtime/v1/open",
        headers={**headers, "X-AgentHub-Runtime-Lease": first["lease_token"]},
        json=payload,
    )

    assert reattached_response.status_code == 200, reattached_response.text
    reattached = reattached_response.json()
    assert reattached["runtime_id"] == first["runtime_id"]
    assert reattached["generation"] == first["generation"]
    assert reattached["producer_epoch"] == second_epoch
    assert reattached["reattached"] is True
    assert reattached["lease_token"] != first["lease_token"]

    event_payload = _event_payload(reattached, worker_id)
    event_payload["producer_epoch"] = second_epoch
    stale_lease = runtime_api_client.post(
        f"{prefix}/runtime/v1/events",
        headers={**headers, "X-AgentHub-Runtime-Lease": first["lease_token"]},
        json=event_payload,
    )
    assert stale_lease.status_code == 403
    assert stale_lease.json()["detail"]["code"] == "RUNTIME_LEASE_INVALID"

    accepted = runtime_api_client.post(
        f"{prefix}/runtime/v1/events",
        headers={**headers, "X-AgentHub-Runtime-Lease": reattached["lease_token"]},
        json=event_payload,
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["acked_through"] == 1


def test_runtime_api_is_hidden_while_feature_flag_is_disabled(client: TestClient) -> None:
    response = client.post("/api/internal/runtime/v1/open", json={})

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "RUNTIME_FABRIC_DISABLED"


@pytest.mark.parametrize("prefix", ROUTE_PREFIXES)
def test_heartbeat_explicitly_advertises_runtime_fabric_contract(
    runtime_api_client: TestClient,
    prefix: str,
) -> None:
    worker_id, headers = _prepare_worker(runtime_api_client)
    path = (
        f"/api/workers/{worker_id}/heartbeat"
        if prefix == "/api/internal"
        else "/api/worker/heartbeat"
    )

    response = runtime_api_client.post(
        path,
        headers=headers,
        json={"status": "online", "capabilities": {"runtime_events_v1": True}},
    )

    assert response.status_code == 200, response.text
    advertised = response.json()["runtime_fabric"]
    assert advertised["enabled"] is True
    assert advertised["protocol_version"] == "1"
    assert "execution.changed.v1" in advertised["supported_payload_schemas"]
    assert advertised["limits"]["max_events_per_batch"] == 100
    assert advertised["ttl_seconds"] == {"structured_state": 90, "capability": 300}


def test_heartbeat_advertises_runtime_fabric_disabled_without_hiding_legacy_worker_api(
    client: TestClient,
) -> None:
    worker_id, headers = _prepare_worker(client)

    response = client.post(
        f"/api/workers/{worker_id}/heartbeat",
        headers=headers,
        json={"status": "online", "capabilities": {"runtime_events_v1": True}},
    )

    assert response.status_code == 200, response.text
    assert response.json()["runtime_fabric"]["enabled"] is False
def test_runtime_projection_read_is_additive_tenant_scoped_and_provenanced(
    runtime_api_client: TestClient,
) -> None:
    worker_id, headers = _prepare_worker(runtime_api_client)
    opened = _open(runtime_api_client, "/api/internal", worker_id, headers)
    accepted = runtime_api_client.post(
        "/api/internal/runtime/v1/events",
        headers={**headers, "X-AgentHub-Runtime-Lease": opened["lease_token"]},
        json=_event_payload(opened, worker_id),
    )
    assert accepted.status_code == 200, accepted.text

    response = runtime_api_client.get("/api/sessions/legacy-session/runtime-projection/v1")

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    projection = response.json()["projection"]
    assert projection["protocol_version"] == "1"
    assert projection["conversation_id"] == opened["conversation_id"]
    assert projection["runtime_id"] == opened["runtime_id"]
    assert projection["compat_session_id"] == "legacy-session"
    assert projection["generation"] == 1
    assert projection["revision"] == 1
    assert projection["execution"]["state"] == "running"
    assert projection["execution"]["source"] == "provider_structured"
    assert projection["execution"]["observed_at"] == "2026-08-12T01:00:00Z"
    assert projection["execution"]["event_id"].startswith("rte_")
    assert projection["execution"]["valid_until"] is not None
    assert "lease_token" not in response.text
    assert "producer_epoch" not in response.text


def test_runtime_projection_read_lazily_materializes_expired_authority(
    runtime_api_client: TestClient,
) -> None:
    worker_id, headers = _prepare_worker(runtime_api_client)
    opened = _open(runtime_api_client, "/api/internal", worker_id, headers)
    accepted = runtime_api_client.post(
        "/api/internal/runtime/v1/events",
        headers={**headers, "X-AgentHub-Runtime-Lease": opened["lease_token"]},
        json=_event_payload(opened, worker_id),
    )
    assert accepted.status_code == 200, accepted.text

    expired_at = datetime(2000, 1, 1)
    with runtime_api_client.app.state.SessionLocal() as db:
        projection = db.get(RuntimeProjectionRecord, opened["conversation_id"])
        assert projection is not None
        projection.execution_valid_until = expired_at
        projection.next_expiry_at = expired_at
        db.commit()

    response = runtime_api_client.get("/api/sessions/legacy-session/runtime-projection/v1")

    assert response.status_code == 200, response.text
    projection = response.json()["projection"]
    assert projection["execution"]["state"] == "unknown"
    assert projection["revision"] == 2


def test_existing_user_actions_write_canonical_ack_and_cancel_intent(
    runtime_api_client: TestClient,
) -> None:
    worker_id, headers = _prepare_worker(runtime_api_client)
    opened = _open(runtime_api_client, "/api/internal", worker_id, headers)
    events = _event_payload(opened, worker_id)
    events["last_seq"] = 2
    events["events"].append(
        {
            "seq": 2,
            "event_id": "producer-attention-1",
            "provider_event_id": "provider-attention-1",
            "event_type": "attention.changed",
            "source": "provider_structured",
            "payload_schema": "attention.changed.v1",
            "provider_at": "2026-08-12T01:00:00Z",
            "observed_at": "2026-08-12T01:00:00Z",
            "payload": {"attention_kind": "permission", "request_id": "request-1"},
        }
    )
    accepted = runtime_api_client.post(
        "/api/internal/runtime/v1/events",
        headers={**headers, "X-AgentHub-Runtime-Lease": opened["lease_token"]},
        json=events,
    )
    assert accepted.status_code == 200, accepted.text
    user_headers = auth_headers(login(runtime_api_client))

    seen = runtime_api_client.post(
        "/api/sessions/legacy-session/attention/seen",
        headers=user_headers,
    )
    assert seen.status_code == 200, seen.text
    after_seen = runtime_api_client.get(
        "/api/sessions/legacy-session/runtime-projection/v1"
    ).json()["projection"]
    assert after_seen["attention_kind"]["state"] == "permission"
    assert after_seen["attention_ack"]["state"] == "seen"
    assert after_seen["attention_ack"]["request_id"] == "request-1"

    resolved_payload = _event_payload(opened, worker_id)
    resolved_payload["batch_id"] = "batch-attention-resolved"
    resolved_payload["first_seq"] = 3
    resolved_payload["last_seq"] = 3
    resolved_payload["events"] = [
        {
            "seq": 3,
            "event_id": "producer-attention-resolved",
            "provider_event_id": "provider-attention-resolved",
            "event_type": "attention.changed",
            "source": "provider_structured",
            "payload_schema": "attention.changed.v1",
            "provider_at": "2026-08-12T01:00:01Z",
            "observed_at": "2026-08-12T01:00:01Z",
            "payload": {"attention_kind": "none", "request_id": "request-1"},
        }
    ]
    resolved = runtime_api_client.post(
        "/api/internal/runtime/v1/events",
        headers={**headers, "X-AgentHub-Runtime-Lease": opened["lease_token"]},
        json=resolved_payload,
    )
    assert resolved.status_code == 200, resolved.text
    after_resolved = runtime_api_client.get(
        "/api/sessions/legacy-session/runtime-projection/v1"
    ).json()["projection"]
    assert after_resolved["attention_kind"]["state"] == "none"
    assert after_resolved["attention_ack"]["state"] == "resolved"

    late_seen = runtime_api_client.post(
        "/api/sessions/legacy-session/attention/seen",
        headers=user_headers,
    )
    assert late_seen.status_code == 200, late_seen.text
    after_late_seen = runtime_api_client.get(
        "/api/sessions/legacy-session/runtime-projection/v1"
    ).json()["projection"]
    assert after_late_seen["attention_ack"]["state"] == "resolved"
    assert after_late_seen["revision"] == after_resolved["revision"]

    terminated = runtime_api_client.post(
        "/api/sessions/legacy-session/terminate",
        headers=user_headers,
    )
    assert terminated.status_code == 200, terminated.text
    after_terminate = runtime_api_client.get(
        "/api/sessions/legacy-session/runtime-projection/v1"
    ).json()["projection"]
    assert after_terminate["control"]["state"] == "cancel_requested"
    assert after_terminate["control"]["source"] == "human_control"
    assert after_terminate["execution"]["state"] == "running"


def test_runtime_projection_read_falls_back_without_changing_session_response(
    runtime_api_client: TestClient,
) -> None:
    _prepare_worker(runtime_api_client)
    runtime_api_client.app.state.settings.runtime_fabric_enabled = False

    unavailable = runtime_api_client.get("/api/sessions/legacy-session/runtime-projection/v1")
    legacy = runtime_api_client.get("/api/sessions/legacy-session")

    assert unavailable.status_code == 404
    assert unavailable.json()["detail"]["code"] == "RUNTIME_PROJECTION_UNAVAILABLE"
    assert legacy.status_code == 200
    assert "runtime_projection" not in legacy.json()["session"]
