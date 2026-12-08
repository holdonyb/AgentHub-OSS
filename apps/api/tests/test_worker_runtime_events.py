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


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_terminal_ack_retires_binding_and_permanent_409_conflicts_quarantine_and_self_heal(
    tmp_path: Path,
    backend: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timedelta, timezone
    from agenthub_worker.runtime import WorkerRuntime

    monkeypatch.setenv("AGENTHUB_OUTBOX_BACKEND", backend)
    now_utc = datetime(2026, 12, 8, 1, 0, 0, tzinfo=timezone.utc)
    now_ref = [now_utc]

    # 1) Turn 1 terminal ACK clears binding so Turn 2 opens Generation 2 cleanly (after lost-ACK replay check)
    turn_root = tmp_path / f"multi-turn-{backend}"
    outbox_t1 = RuntimeEventOutbox(turn_root, backend=backend)
    open_calls: list[dict[str, object]] = []

    class MultiTurnClient:
        def __init__(self) -> None:
            self.fail_first_publish = True
            self.next_gen = 1

        def open_runtime(self, payload, *, previous_lease_token=None):
            open_calls.append({"payload": payload, "previous_lease_token": previous_lease_token})
            if payload["previous"]["runtime_id"] == "rtm-gen-1" and previous_lease_token == "lease-gen-1":
                return {
                    "runtime_id": "rtm-gen-1",
                    "generation": 1,
                    "producer_epoch": payload["producer_epoch"],
                    "lease_token": "lease-replay-1",
                    "reattached": True,
                }
            gen = self.next_gen
            self.next_gen += 1
            return {
                "runtime_id": f"rtm-gen-{gen}",
                "generation": gen,
                "producer_epoch": payload["producer_epoch"],
                "lease_token": f"lease-gen-{gen}",
                "reattached": False,
            }

        def publish_runtime_events(self, payload, *, lease_token):
            if self.fail_first_publish:
                self.fail_first_publish = False
                resp = httpx.Response(503, request=httpx.Request("POST", "https://example/events"))
                raise httpx.HTTPStatusError("lost ack", request=resp.request, response=resp)
            return {
                "status": "duplicate" if lease_token == "lease-replay-1" else "accepted",
                "acked_through": payload["last_seq"],
            }

    mt_client = MultiTurnClient()
    pub_t1 = RuntimeEventPublisher(mt_client, outbox_t1, worker_id="w1", clock=lambda: now_ref[0])
    term_ev = {**_event("ev-t1-done"), "payload": {"execution": "succeeded"}}
    pub_t1.enqueue(_identity(), "provider-events", term_ev)
    with pytest.raises(httpx.HTTPStatusError):
        pub_t1.flush(_identity(), _advertisement())
    # Lost ACK preserves binding so restart can use terminal_replay
    assert outbox_t1.runtime_binding("conversation-1") is not None
    outbox_t1.close()

    outbox_t1_replay = RuntimeEventOutbox(turn_root, backend=backend)
    pub_t1_replay = RuntimeEventPublisher(mt_client, outbox_t1_replay, worker_id="w1", clock=lambda: now_ref[0])
    assert pub_t1_replay.flush(_identity(), _advertisement()) == 1
    # Once terminal batch is ACKed and queue is empty, binding is retired!
    assert outbox_t1_replay.runtime_binding("conversation-1") is None

    # Turn 2 on same conversation opens Generation 2 with previous={None, None}!
    pub_t1_replay.enqueue(_identity(), "provider-events", _event("ev-t2-run"))
    assert pub_t1_replay.flush(_identity(), _advertisement()) == 1
    assert open_calls[-1]["payload"]["previous"] == {"runtime_id": None, "generation": None}
    b_gen2 = outbox_t1_replay.runtime_binding("conversation-1")
    assert b_gen2 is not None and b_gen2["generation"] == 2
    outbox_t1_replay.close()

    # 2) Permanent 409 conflicts (aged > 3600s + young < 3600s) vs transient 409 (RUNTIME_OPEN_CONFLICT)
    conflict_root = tmp_path / f"conflict-heal-{backend}"
    seed_outbox = RuntimeEventOutbox(conflict_root, backend=backend)
    old_ts = (now_utc - timedelta(days=12)).isoformat()
    young_ts = (now_utc - timedelta(seconds=60)).isoformat()

    ident_fenced = RuntimeConversationIdentity(
        conversation_key="codex:aged-fenced",
        provider="codex",
        provider_scope_ref="default",
        provider_conversation_ref="codex_ref_aged_fenced",
        provider_runtime_ref="codex_ref_aged_fenced",
        compat_session_id="sid-1",
        adapter_name="codex-app-server",
        adapter_version="1",
    )
    ident_collision = RuntimeConversationIdentity(
        conversation_key="codex:aged-collision",
        provider="codex",
        provider_scope_ref="default",
        provider_conversation_ref="codex_ref_aged_collision",
        provider_runtime_ref="codex_ref_aged_collision",
        compat_session_id="sid-1",
        adapter_name="codex-app-server",
        adapter_version="1",
    )
    ident_young = RuntimeConversationIdentity(
        conversation_key="codex:young-collision",
        provider="codex",
        provider_scope_ref="default",
        provider_conversation_ref="codex_ref_young_collision",
        provider_runtime_ref="codex_ref_young_collision",
        compat_session_id="sid-2",
        adapter_name="codex-app-server",
        adapter_version="1",
    )
    ident_transient = RuntimeConversationIdentity(
        conversation_key="codex:transient-409",
        provider="codex",
        provider_scope_ref="default",
        provider_conversation_ref="codex_ref_transient",
        provider_runtime_ref="codex_ref_transient",
        compat_session_id="sid-3",
        adapter_name="codex-app-server",
        adapter_version="1",
    )

    seed_outbox.set_conversation_identity(ident_fenced)
    seed_outbox.set_runtime_binding(
        ident_fenced.conversation_key,
        {
            "runtime_id": "rtm-old-term",
            "generation": 1,
            "lease_token": "old-secret-lease",
            "provider_runtime_ref": ident_fenced.provider_runtime_ref,
            "producer_epoch": seed_outbox.producer_epoch,
        },
    )
    seed_outbox.enqueue(
        ident_fenced.conversation_key,
        "codex-app-server",
        {**_event("ev-aged-1", text="AGED_SECRET_1"), "observed_at": old_ts},
    )

    seed_outbox.set_conversation_identity(ident_collision)
    seed_outbox.enqueue(
        ident_collision.conversation_key,
        "codex-app-server",
        {**_event("ev-aged-2", text="AGED_SECRET_2"), "observed_at": old_ts},
    )

    seed_outbox.set_conversation_identity(ident_young)
    seed_outbox.enqueue(
        ident_young.conversation_key,
        "codex-app-server",
        {**_event("ev-young-1", text="YOUNG_SECRET"), "observed_at": young_ts},
    )

    seed_outbox.set_conversation_identity(ident_transient)
    seed_outbox.enqueue(
        ident_transient.conversation_key,
        "codex-app-server",
        {**_event("ev-trans-1"), "observed_at": young_ts},
    )
    seed_outbox.close()

    http_calls = {"open": 0, "events": 0, "transient_attempts": 0}

    class ConflictServerClient:
        def heartbeat(self, payload):
            return {"runtime_fabric": {**_advertisement(), "ttl_seconds": {"structured_state": 60}}}

        def open_runtime(self, payload, *, previous_lease_token=None):
            http_calls["open"] += 1
            ref = payload["provider_conversation_ref"]
            if ref in {"codex_ref_aged_collision", "codex_ref_young_collision"}:
                resp = httpx.Response(
                    409,
                    json={
                        "detail": {
                            "code": "RUNTIME_CONVERSATION_IDENTITY_CONFLICT",
                            "message": "Compatibility identity is already bound",
                        }
                    },
                    request=httpx.Request("POST", "https://example/open"),
                )
                raise httpx.HTTPStatusError("409 open", request=resp.request, response=resp)
            if ref == "codex_ref_transient":
                http_calls["transient_attempts"] += 1
                if http_calls["transient_attempts"] == 1:
                    resp = httpx.Response(
                        409,
                        json={
                            "detail": {
                                "code": "RUNTIME_OPEN_CONFLICT",
                                "message": "A concurrent runtime open won this conversation",
                            }
                        },
                        request=httpx.Request("POST", "https://example/open"),
                    )
                    raise httpx.HTTPStatusError("409 transient", request=resp.request, response=resp)
                return {
                    "runtime_id": "rtm-trans",
                    "generation": 1,
                    "producer_epoch": payload["producer_epoch"],
                    "lease_token": "lease-trans",
                    "reattached": False,
                }
            return {
                "runtime_id": "rtm-old-term",
                "generation": 1,
                "producer_epoch": payload["producer_epoch"],
                "lease_token": "lease-term-replay",
                "reattached": True,
            }

        def publish_runtime_events(self, payload, *, lease_token):
            http_calls["events"] += 1
            if payload["runtime_id"] == "rtm-old-term":
                resp = httpx.Response(
                    409,
                    json={
                        "detail": {
                            "code": "RUNTIME_GENERATION_FENCED",
                            "message": "Terminal runtime accepts only an exact committed batch replay",
                        }
                    },
                    request=httpx.Request("POST", "https://example/events"),
                )
                raise httpx.HTTPStatusError("409 fenced", request=resp.request, response=resp)
            return {"status": "accepted", "acked_through": payload["last_seq"]}

    wr = WorkerRuntime(
        client=ConflictServerClient(),
        worker_id="w1",
        workspace_roots=[tmp_path],
        discover_capabilities=lambda: {"codex": True},
        discover_sessions=lambda _roots: [],
        runtime_event_state_dir=conflict_root,
        runtime_outbox_bounds={"max_events": 4096, "max_disk_bytes": 16 * 1024 * 1024, "max_event_bytes": 65536},
    )
    assert wr.runtime_event_outbox is not None
    assert wr.runtime_event_outbox.backend == backend
    assert wr.runtime_event_publisher is not None
    wr.runtime_event_publisher.clock = lambda: now_ref[0]
    try:
        wr.runtime_fabric_enabled = True
        wr.runtime_fabric_settings = {**_advertisement(), "ttl_seconds": {"structured_state": 60}}

        # Tick 1: both aged conflicts quarantine AND immediately self-heal into archive;
        # young permanent conflict quarantines quietly; transient 409 defers once.
        capsys.readouterr()
        assert wr.flush_pending_runtime_events() == 0
        err_tick1 = capsys.readouterr().err
        # Only the transient 409 logs a deferred message; permanent quarantines do not spam!
        assert err_tick1.count("Runtime Fabric flush deferred") == 1
        assert wr.runtime_event_outbox.runtime_binding(ident_fenced.conversation_key) is None
        assert wr.runtime_event_outbox.runtime_binding(ident_collision.conversation_key) is None
        young_b = wr.runtime_event_outbox.runtime_binding(ident_young.conversation_key)
        assert young_b is not None and young_b["quarantined"] is True

        # Tick 2: transient 409 succeeds, young quarantined makes ZERO HTTP requests & ZERO stderr lines!
        opens_before_t2 = http_calls["open"]
        events_before_t2 = http_calls["events"]
        assert wr.flush_pending_runtime_events() == 1
        err_tick2 = capsys.readouterr().err
        assert err_tick2 == ""
        assert http_calls["open"] - opens_before_t2 == 1  # ONLY transient conversation called open!
        assert http_calls["events"] - events_before_t2 == 1
        assert wr.runtime_event_outbox.pending_count == 1  # ONLY young quarantined remains

        # Tick 3 ( still < 3600s ): ZERO HTTP calls, ZERO stderr!
        opens_before_t3 = http_calls["open"]
        assert wr.flush_pending_runtime_events() == 0
        assert http_calls["open"] == opens_before_t3
        assert capsys.readouterr().err == ""

        # Tick 4 ( >= 3600s ): young quarantined archives & self-heals to healthy!
        now_ref[0] = now_utc + timedelta(seconds=3601)
        assert wr.flush_pending_runtime_events() == 0
        assert wr.runtime_event_outbox.pending_count == 0
        assert wr.runtime_event_outbox.health()["status"] == "healthy"
        assert wr.runtime_event_outbox.health()["reason"] is None

        archive_text = (conflict_root / "quarantine-archive-v1.jsonl").read_text(encoding="utf-8")
        assert "AGED_SECRET_1" not in archive_text
        assert "AGED_SECRET_2" not in archive_text
        assert "YOUNG_SECRET" not in archive_text
        assert "old-secret-lease" not in archive_text
        archived_keys = [json.loads(line)["conversation_key"] for line in archive_text.splitlines() if line.strip()]
        assert set(archived_keys) == {
            "codex:aged-fenced",
            "codex:aged-collision",
            "codex:young-collision",
        }
    finally:
        wr.shutdown()

