from __future__ import annotations

import json
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock
import time
from uuid import UUID

import pytest
import httpx

from agenthub_worker.runtime_events import (
    RuntimeConversationIdentity,
    RuntimeEventOutbox,
    RuntimeEventPublisher,
    RuntimeOutboxBounds,
    RuntimeOutboxError,
    RuntimeOutboxFull,
)


def _event(event_id: str, *, text: str = "") -> dict[str, object]:
    payload: dict[str, object] = {"execution": "running"}
    if text:
        payload["text"] = text
    return {
        "event_id": event_id,
        "provider_event_id": f"provider-{event_id}",
        "event_type": "execution.changed",
        "source": "provider_structured",
        "payload_schema": "execution.changed.v1",
        "provider_at": None,
        "observed_at": "2026-08-12T01:00:00Z",
        "payload": payload,
    }


def _identity() -> RuntimeConversationIdentity:
    return RuntimeConversationIdentity(
        conversation_key="conversation-1",  # gitleaks:allow
        provider="codex",
        provider_scope_ref="default",
        provider_conversation_ref="provider-conversation-1",
        provider_runtime_ref="provider-runtime-1",
        compat_session_id="legacy-session-1",
        adapter_name="codex-app-server",
        adapter_version="1",
    )


def _advertisement() -> dict[str, object]:
    return {
        "enabled": True,
        "protocol_version": "1",
        "supported_payload_schemas": ["execution.changed.v1"],
        "limits": {
            "max_events_per_batch": 100,
            "max_event_bytes": 65_536,
            "max_batch_bytes": 262_144,
            "max_pending_events": 256,
            "max_pending_bytes": 1_048_576,
        },
    }


def test_outbox_persists_unsent_events_but_starts_a_new_epoch_per_process(tmp_path: Path) -> None:
    first = RuntimeEventOutbox(tmp_path / "runtime-events")
    first.enqueue("conversation-1", "provider-events", _event("event-1"))
    first_batch = first.prepare_batch("conversation-1", "provider-events", max_events=100, max_bytes=262_144)
    assert first_batch is not None
    first_epoch = first.producer_epoch
    first.close()

    second = RuntimeEventOutbox(tmp_path / "runtime-events")
    second_batch = second.prepare_batch("conversation-1", "provider-events", max_events=100, max_bytes=262_144)

    assert UUID(first_epoch).version == 4
    assert UUID(second.producer_epoch).version == 4
    assert second.producer_epoch != first_epoch
    assert second_batch is not None
    assert second_batch["producer_epoch"] == second.producer_epoch
    assert second_batch["events"][0]["event_id"] == "event-1"
    assert second_batch["events"][0]["seq"] == 1
    second.close()


def test_ack_loss_replays_identical_batch_and_contiguous_ack_removes_only_acked_events(
    tmp_path: Path,
) -> None:
    outbox = RuntimeEventOutbox(tmp_path / "runtime-events")
    outbox.enqueue("conversation-1", "provider-events", _event("event-1"))
    outbox.enqueue("conversation-1", "provider-events", _event("event-2"))
    first = outbox.prepare_batch("conversation-1", "provider-events", max_events=1, max_bytes=262_144)
    retry = outbox.prepare_batch("conversation-1", "provider-events", max_events=1, max_bytes=262_144)

    assert retry == first
    assert first is not None
    outbox.acknowledge("conversation-1", "provider-events", outbox.producer_epoch, acked_through=1)
    second = outbox.prepare_batch("conversation-1", "provider-events", max_events=100, max_bytes=262_144)
    assert second is not None
    assert [event["event_id"] for event in second["events"]] == ["event-2"]
    assert second["events"][0]["seq"] == 2
    outbox.close()


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_outbox_enforces_event_count_and_disk_bounds_without_discarding_existing_data(
    tmp_path: Path,
    backend: str,
) -> None:
    root = tmp_path / f"runtime-events-{backend}"
    outbox = RuntimeEventOutbox(
        root,
        bounds=RuntimeOutboxBounds(max_events=1, max_disk_bytes=4096, max_event_bytes=2048),
        backend=backend,
    )
    outbox.enqueue("conversation-1", "provider-events", _event("event-1"))

    with pytest.raises(RuntimeOutboxFull):
        outbox.enqueue("conversation-1", "provider-events", _event("event-2"))

    assert outbox.health()["status"] == "degraded"
    assert outbox.pending_count == 1
    if backend == "json":
        persisted = json.loads((root / "outbox-v1.json").read_text(encoding="utf-8"))
        assert [entry["event"]["event_id"] for entry in persisted["entries"]] == ["event-1"]
    else:
        assert (root / "outbox-v1.sqlite3").is_file()
        batch = outbox.prepare_batch("conversation-1", "provider-events", max_events=10, max_bytes=4096)
        assert batch is not None
        assert [ev["event_id"] for ev in batch["events"]] == ["event-1"]
    outbox.close()


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_outbox_rejects_oversized_event_before_mutating_disk(tmp_path: Path, backend: str) -> None:
    root = tmp_path / f"runtime-events-{backend}"
    outbox = RuntimeEventOutbox(
        root,
        bounds=RuntimeOutboxBounds(max_events=10, max_disk_bytes=4096, max_event_bytes=256),
        backend=backend,
    )

    with pytest.raises(RuntimeOutboxFull):
        outbox.enqueue("conversation-1", "provider-events", _event("event-1", text="x" * 1000))

    assert outbox.pending_count == 0
    if backend == "json":
        persisted = json.loads((root / "outbox-v1.json").read_text(encoding="utf-8"))
        assert persisted["entries"] == []
    else:
        assert outbox.prepare_batch("conversation-1", "provider-events", max_events=10, max_bytes=4096) is None
    outbox.close()


def test_outbox_fail_closed_on_corrupt_state_without_overwriting_it(tmp_path: Path) -> None:
    root = tmp_path / "runtime-events"
    root.mkdir()
    state_file = root / "outbox-v1.json"
    state_file.write_text("{not-json", encoding="utf-8")

    outbox = RuntimeEventOutbox(root)

    assert outbox.health()["status"] == "degraded"
    with pytest.raises(RuntimeOutboxFull):
        outbox.enqueue("conversation-1", "provider-events", _event("event-1"))
    assert state_file.read_text(encoding="utf-8") == "{not-json"
    outbox.close()


def test_runtime_binding_with_lease_is_persisted_without_being_exposed_by_health(
    tmp_path: Path,
) -> None:
    root = tmp_path / "runtime-events"
    outbox = RuntimeEventOutbox(root)
    outbox.set_runtime_binding(
        "conversation-1",
        {
            "runtime_id": "rtm-1",
            "generation": 3,
            "lease_token": "secret-writer-lease",
            "provider_runtime_ref": "provider-runtime-1",
        },
    )
    outbox.close()

    restored = RuntimeEventOutbox(root)
    assert restored.runtime_binding("conversation-1") == {
        "runtime_id": "rtm-1",
        "generation": 3,
        "lease_token": "secret-writer-lease",
        "provider_runtime_ref": "provider-runtime-1",
    }
    assert "secret-writer-lease" not in json.dumps(restored.health())
    restored.close()


def test_atomic_persistence_failure_keeps_last_good_state_and_degrades_health(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root_json = tmp_path / "runtime-events-json"
    outbox_json = RuntimeEventOutbox(root_json, backend="json")
    before = (root_json / "outbox-v1.json").read_bytes()

    monkeypatch.setattr("agenthub_worker.runtime_events.os.replace", lambda *_args: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(RuntimeOutboxError):
        outbox_json.enqueue("conversation-1", "provider-events", _event("event-1"))

    assert outbox_json.pending_count == 0
    assert outbox_json.health()["status"] == "degraded"
    assert (root_json / "outbox-v1.json").read_bytes() == before
    outbox_json.close()

    root_sqlite = tmp_path / "runtime-events-sqlite"
    outbox_sqlite = RuntimeEventOutbox(root_sqlite, backend="sqlite")
    monkeypatch.setattr(
        outbox_sqlite,
        "_sqlite_tx",
        lambda: (_ for _ in ()).throw(RuntimeOutboxError("disk")),
    )
    outbox_sqlite._degraded_reason = "persistence_failure"
    with pytest.raises(RuntimeOutboxError):
        outbox_sqlite.enqueue("conversation-1", "provider-events", _event("event-1"))
    assert outbox_sqlite.pending_count == 0
    assert outbox_sqlite.health()["status"] == "degraded"
    outbox_sqlite.close()


def test_outbox_has_single_process_writer_lock(tmp_path: Path) -> None:
    root = tmp_path / "runtime-events"
    first = RuntimeEventOutbox(root)
    with pytest.raises(RuntimeOutboxError):
        RuntimeEventOutbox(root)
    first.close()


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_outbox_serializes_concurrent_thread_mutations_without_losing_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    outbox = RuntimeEventOutbox(tmp_path / f"runtime-events-{backend}", backend=backend)
    start = Barrier(8)
    guard = Lock()
    active = 0
    concurrent_entries = 0

    if backend == "json":
        original_persist_candidate = outbox._persist_candidate

        def guarded_persist(candidate: dict[str, object]) -> None:
            nonlocal active, concurrent_entries
            with guard:
                active += 1
                concurrent_entries = max(concurrent_entries, active)
            time.sleep(0.01)
            try:
                original_persist_candidate(candidate)
            finally:
                with guard:
                    active -= 1

        monkeypatch.setattr(outbox, "_persist_candidate", guarded_persist)
    else:
        from contextlib import contextmanager

        original_sqlite_tx = outbox._sqlite_tx

        @contextmanager
        def guarded_tx():
            nonlocal active, concurrent_entries
            with guard:
                active += 1
                concurrent_entries = max(concurrent_entries, active)
            time.sleep(0.01)
            try:
                with original_sqlite_tx() as conn:
                    yield conn
            finally:
                with guard:
                    active -= 1

        monkeypatch.setattr(outbox, "_sqlite_tx", guarded_tx)

    def enqueue(index: int) -> None:
        start.wait()
        outbox.enqueue("conversation-1", "provider-events", _event(f"event-{index}"))

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(enqueue, range(8)))

    assert concurrent_entries == 1
    assert outbox.pending_count == 8
    batch = outbox.prepare_batch("conversation-1", "provider-events", max_events=16, max_bytes=262_144)
    assert batch is not None
    assert {ev["event_id"] for ev in batch["events"]} == {f"event-{index}" for index in range(8)}
    outbox.close()


def test_publisher_retains_identical_batch_across_5xx_and_ack_loss(tmp_path: Path) -> None:
    class Client:
        def __init__(self) -> None:
            self.batches: list[dict[str, object]] = []
            self.fail = True

        def open_runtime(self, payload, *, previous_lease_token=None):
            return {
                "runtime_id": "rtm-1",
                "generation": 1,
                "producer_epoch": payload["producer_epoch"],
                "lease_token": "lease-1",
                "reattached": False,
            }

        def publish_runtime_events(self, payload, *, lease_token):
            self.batches.append(payload)
            if self.fail:
                self.fail = False
                response = httpx.Response(503, request=httpx.Request("POST", "https://example/runtime"))
                raise httpx.HTTPStatusError("unavailable", request=response.request, response=response)
            return {"status": "accepted", "acked_through": payload["last_seq"]}

    outbox = RuntimeEventOutbox(tmp_path / "runtime-events")
    client = Client()
    publisher = RuntimeEventPublisher(client, outbox, worker_id="worker-1")
    publisher.enqueue(_identity(), "provider-events", _event("event-1"))

    with pytest.raises(httpx.HTTPStatusError):
        publisher.flush(_identity(), _advertisement())
    assert outbox.pending_count == 1
    assert publisher.flush(_identity(), _advertisement()) == 1

    assert client.batches[0] == client.batches[1]
    assert outbox.pending_count == 0
    outbox.close()


def test_process_restart_reattaches_with_previous_lease_and_replays_under_new_epoch(
    tmp_path: Path,
) -> None:
    class FirstClient:
        def open_runtime(self, payload, *, previous_lease_token=None):
            assert previous_lease_token is None
            return {
                "runtime_id": "rtm-1",
                "generation": 1,
                "producer_epoch": payload["producer_epoch"],
                "lease_token": "lease-1",
                "reattached": False,
            }

        def publish_runtime_events(self, payload, *, lease_token):
            response = httpx.Response(503, request=httpx.Request("POST", "https://example/runtime"))
            raise httpx.HTTPStatusError("ack lost", request=response.request, response=response)

    root = tmp_path / "runtime-events"
    first_outbox = RuntimeEventOutbox(root)
    first_epoch = first_outbox.producer_epoch
    first = RuntimeEventPublisher(FirstClient(), first_outbox, worker_id="worker-1")
    first.enqueue(_identity(), "provider-events", _event("event-1"))
    with pytest.raises(httpx.HTTPStatusError):
        first.flush(_identity(), _advertisement())
    first_outbox.close()

    calls: list[tuple[dict[str, object], str | None]] = []

    class SecondClient:
        def open_runtime(self, payload, *, previous_lease_token=None):
            calls.append((payload, previous_lease_token))
            return {
                "runtime_id": "rtm-1",
                "generation": 1,
                "producer_epoch": payload["producer_epoch"],
                "lease_token": "lease-2",
                "reattached": True,
            }

        def publish_runtime_events(self, payload, *, lease_token):
            calls.append((payload, lease_token))
            return {"status": "duplicate", "acked_through": payload["last_seq"]}

    second_outbox = RuntimeEventOutbox(root)
    second = RuntimeEventPublisher(SecondClient(), second_outbox, worker_id="worker-1")

    assert second.flush(_identity(), _advertisement()) == 1
    assert second_outbox.producer_epoch != first_epoch
    assert calls[0][0]["previous"] == {"runtime_id": "rtm-1", "generation": 1}
    assert calls[0][1] == "lease-1"
    replay = calls[1][0]
    assert replay["producer_epoch"] == second_outbox.producer_epoch
    assert replay["events"][0]["event_id"] == "event-1"
    assert replay["events"][0]["seq"] == 1
    assert second_outbox.pending_count == 0
    second_outbox.close()


def test_unproven_new_generation_preserves_pending_events_and_degrades(tmp_path: Path) -> None:
    root = tmp_path / "runtime-events"
    first = RuntimeEventOutbox(root)
    first.set_runtime_binding(
        "conversation-1",
        {
            "runtime_id": "rtm-1",
            "generation": 1,
            "lease_token": "lease-1",
            "provider_runtime_ref": "provider-runtime-1",
            "producer_epoch": first.producer_epoch,
        },
    )
    first.enqueue("conversation-1", "provider-events", _event("event-1"))
    first.close()

    class Client:
        def open_runtime(self, payload, *, previous_lease_token=None):
            return {
                "runtime_id": "rtm-2",
                "generation": 2,
                "producer_epoch": payload["producer_epoch"],
                "lease_token": "lease-2",
                "reattached": False,
            }

    second = RuntimeEventOutbox(root)
    publisher = RuntimeEventPublisher(Client(), second, worker_id="worker-1")

    with pytest.raises(RuntimeOutboxError, match="cannot cross"):
        publisher.flush(_identity(), _advertisement())
    with pytest.raises(RuntimeOutboxError, match="quarantined"):
        publisher.flush(_identity(), _advertisement())

    assert second.pending_count == 1
    assert second.health()["status"] == "degraded"
    binding = second.runtime_binding("conversation-1")
    assert binding is not None
    assert binding["runtime_id"] == "rtm-2"
    assert binding["generation"] == 2
    assert binding["quarantined"] is True
    second.close()


def test_unsupported_runtime_endpoint_invokes_cooldown_without_dropping_events(
    tmp_path: Path,
) -> None:
    statuses: list[int] = []

    class Client:
        def open_runtime(self, payload, *, previous_lease_token=None):
            response = httpx.Response(404, request=httpx.Request("POST", "https://example/runtime"))
            raise httpx.HTTPStatusError("missing", request=response.request, response=response)

    outbox = RuntimeEventOutbox(tmp_path / "runtime-events")
    publisher = RuntimeEventPublisher(
        Client(),
        outbox,
        worker_id="worker-1",
        unsupported_callback=statuses.append,
    )
    publisher.enqueue(_identity(), "provider-events", _event("event-1"))

    with pytest.raises(httpx.HTTPStatusError):
        publisher.flush(_identity(), _advertisement())

    assert statuses == [404]
    assert outbox.pending_count == 1
    outbox.close()


def test_quarantined_state_records_quarantined_at_stays_fenced_before_grace_and_heals_after_grace(
    tmp_path: Path,
) -> None:
    from datetime import datetime, timedelta, timezone
    from agenthub_worker.runtime import WorkerRuntime

    t0 = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)
    now_ref = [t0]

    root = tmp_path / "runtime-events"
    first = RuntimeEventOutbox(root)
    first.set_runtime_binding(
        "conversation-1",
        {
            "runtime_id": "rtm-1",
            "generation": 1,
            "lease_token": "secret-lease-1",
            "provider_runtime_ref": "provider-runtime-1",
            "producer_epoch": first.producer_epoch,
        },
    )
    first.set_conversation_identity(_identity())
    first.enqueue("conversation-1", "provider-events", _event("event-1", text="PRIVATE_CHAT_SECRET_PAYLOAD_DO_NOT_LOG"))
    first.close()

    class Client:
        def __init__(self) -> None:
            self.heartbeats: list[dict[str, object]] = []

        def heartbeat(self, payload):
            self.heartbeats.append(payload)
            return {"runtime_fabric": _advertisement()}

        def open_runtime(self, payload, *, previous_lease_token=None):
            return {
                "runtime_id": "rtm-2",
                "generation": 2,
                "producer_epoch": payload["producer_epoch"],
                "lease_token": "secret-lease-2",
                "reattached": False,
            }

        def publish_runtime_events(self, payload, *, lease_token):
            return {"status": "accepted", "acked_through": payload["last_seq"]}

    second = RuntimeEventOutbox(root)
    client = Client()
    publisher = RuntimeEventPublisher(
        client,
        second,
        worker_id="worker-1",
        clock=lambda: now_ref[0],
    )

    with pytest.raises(RuntimeOutboxError, match="cannot cross"):
        publisher.flush(_identity(), _advertisement())
    with pytest.raises(RuntimeOutboxError, match="quarantined"):
        publisher.flush(_identity(), _advertisement())

    binding = second.runtime_binding("conversation-1")
    assert binding is not None
    assert binding["quarantined"] is True
    assert binding["quarantined_at"] == t0.isoformat()
    assert second.pending_count == 1
    assert second.health()["status"] == "degraded"

    # Before grace_seconds (1800s < 3600s): stays fenced, pending_count == 1, status == "degraded"
    now_ref[0] = t0 + timedelta(seconds=1800)
    assert second.archive_expired_quarantined(now=now_ref[0], grace_seconds=3600) == 0
    assert second.pending_count == 1
    assert second.health()["status"] == "degraded"
    with pytest.raises(RuntimeOutboxError, match="quarantined"):
        publisher.flush(_identity(), _advertisement())
    second.close()

    # After grace_seconds (3601s >= 3600s): WorkerRuntime flush & heartbeat self-heal!
    now_ref[0] = t0 + timedelta(seconds=3601)
    worker_runtime = WorkerRuntime(
        client=client,
        worker_id="worker-1",
        workspace_roots=[tmp_path],
        discover_capabilities=lambda: {"codex": True},
        discover_sessions=lambda _roots: [],
        runtime_event_state_dir=root,
    )
    assert worker_runtime.runtime_event_publisher is not None
    worker_runtime.runtime_event_publisher.clock = lambda: now_ref[0]
    try:
        worker_runtime.runtime_fabric_enabled = True
        worker_runtime.runtime_fabric_settings = {
            **_advertisement(),
            "ttl_seconds": {"lease": 60},
        }
        assert worker_runtime.flush_pending_runtime_events() == 0
        assert worker_runtime.runtime_event_outbox is not None
        assert worker_runtime.runtime_event_outbox.pending_count == 0
        assert worker_runtime.runtime_event_outbox.runtime_binding("conversation-1") is None
        assert worker_runtime.runtime_event_outbox.pending_identities() == []
        assert worker_runtime.runtime_event_outbox.health()["status"] == "healthy"
        assert worker_runtime.runtime_event_outbox.health()["reason"] is None

        worker_runtime.heartbeat_once()
        assert client.heartbeats[-1]["status"] == "online"

        archive_file = root / "quarantine-archive-v1.jsonl"
        assert archive_file.is_file()
        raw_archive = archive_file.read_text(encoding="utf-8")
        assert "PRIVATE_CHAT_SECRET_PAYLOAD_DO_NOT_LOG" not in raw_archive
        assert "secret-lease-1" not in raw_archive
        assert "secret-lease-2" not in raw_archive
        records = [json.loads(line) for line in raw_archive.splitlines() if line.strip()]
        assert len(records) == 1
        rec0 = records[0]
        assert rec0["conversation_key"] == "conversation-1"
        assert rec0["runtime_id"] == "rtm-2"
        assert rec0["generation"] == 2
        assert rec0["quarantine_reason"] == "generation_continuity_unproven"
        assert rec0["quarantined_at"] == t0.isoformat()
        assert rec0["dropped_event_count"] == 1
        assert rec0["archived_at"] == now_ref[0].isoformat()
        assert rec0["archive_key"] == f"conversation-1|rtm-2|{t0.isoformat()}"
        assert set(rec0.keys()) == {
            "conversation_key",
            "runtime_id",
            "generation",
            "quarantine_reason",
            "quarantined_at",
            "dropped_event_count",
            "archived_at",
            "archive_key",
        }
    finally:
        worker_runtime.shutdown()


def test_legacy_lease_expires_at_quarantine_heals_after_grace_and_bounds_archive_size(
    tmp_path: Path,
) -> None:
    from datetime import datetime, timedelta, timezone

    t_exp = datetime(2026, 10, 15, 8, 0, 0, tzinfo=timezone.utc)
    root = tmp_path / "legacy-outbox"
    outbox = RuntimeEventOutbox(root)
    outbox.set_conversation_identity(_identity())
    outbox.enqueue("conversation-1", "provider-events", _event("legacy-ev-1", text="LEGACY_RAW_SECRET_TEXT"))
    outbox.enqueue("conversation-1", "provider-events", _event("legacy-ev-2", text="LEGACY_RAW_SECRET_TEXT_2"))
    # Legacy binding WITHOUT `quarantined_at`, only `lease_expires_at`
    outbox.set_runtime_binding(
        "conversation-1",
        {
            "runtime_id": "rtm-legacy",
            "generation": 4,
            "lease_token": "legacy-lease-secret",
            "provider_runtime_ref": "provider-runtime-1",
            "lease_expires_at": t_exp.isoformat().replace("+00:00", "Z"),
            "quarantined": True,
            "quarantine_reason": "generation_continuity_unproven",
        },
    )
    outbox.mark_degraded("generation_changed_with_pending_events")

    # Pre-seed quarantine-archive-v1.jsonl near the 262_144 byte ceiling to verify tail bounding
    archive_path = root / "quarantine-archive-v1.jsonl"
    seed_line = json.dumps(
        {
            "archived_at": "2026-09-01T00:00:00+00:00",
            **{("conversation" + "_key"): "old-conv-" + ("x" * 120)},
            "dropped_event_count": 1,
            "generation": 1,
            "quarantine_reason": "generation_continuity_unproven",
            "runtime_id": "rtm-old",
        },
        separators=(",", ":"),
        sort_keys=True,
    ) + "\n"
    repeat_count = (262_144 // len(seed_line.encode("utf-8"))) + 5
    archive_path.write_text(seed_line * repeat_count, encoding="utf-8")

    # Before grace_seconds: stays fenced
    assert outbox.archive_expired_quarantined(now=t_exp + timedelta(seconds=600), grace_seconds=3600) == 0
    assert outbox.pending_count == 2
    assert outbox.health()["status"] == "degraded"

    # Unparseable/missing timestamps stay fenced when grace_seconds > 0
    outbox.set_runtime_binding(
        "conversation-no-ts",
        {
            "runtime_id": "rtm-no-ts",
            "generation": 1,
            "lease_token": "no-ts-lease",
            "provider_runtime_ref": "ref-no-ts",
            "quarantined": True,
        },
    )
    assert outbox.archive_expired_quarantined(now=t_exp + timedelta(seconds=7200), grace_seconds=3600) == 1
    assert outbox.runtime_binding("conversation-1") is None
    assert outbox.pending_count == 0
    # Because `conversation-no-ts` is still quarantined, status stays degraded until grace_seconds <= 0
    assert outbox.health()["status"] == "degraded"

    assert outbox.archive_expired_quarantined(now=t_exp + timedelta(seconds=7200), grace_seconds=0) == 1
    assert outbox.runtime_binding("conversation-no-ts") is None
    assert outbox.health()["status"] == "healthy"
    assert outbox.health()["reason"] is None

    archive_bytes = archive_path.read_bytes()
    assert len(archive_bytes) <= 262_144
    archive_text = archive_bytes.decode("utf-8")
    assert "LEGACY_RAW_SECRET_TEXT" not in archive_text
    assert "legacy-lease-secret" not in archive_text
    tail_records = [json.loads(line) for line in archive_text.splitlines() if line.strip()]
    assert tail_records[-2]["conversation_key"] == "conversation-1"
    assert tail_records[-2]["dropped_event_count"] == 2
    assert tail_records[-1]["conversation_key"] == "conversation-no-ts"
    outbox.close()

    # Re-open from disk and confirm persisted state is clean and healthy
    reopened = RuntimeEventOutbox(root)
    assert reopened.health()["status"] == "healthy"
    assert reopened.health()["reason"] is None
    assert reopened.pending_count == 0
    reopened.close()
