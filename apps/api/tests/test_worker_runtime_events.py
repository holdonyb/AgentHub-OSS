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


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_g23_r2_real_api_generation_retirement_multistream_atomicity_rollback_and_full_outbox(
    tmp_path: Path,
    backend: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timedelta, timezone
    import os
    import sqlite3
    from fastapi.testclient import TestClient
    from app.core.config import Settings
    from app.core.database import reset_database
    from app.factory import create_app
    from agenthub_worker.runtime import WorkerRuntime
    from conftest import bootstrap_owner, create_worker

    monkeypatch.setenv("AGENTHUB_OUTBOX_BACKEND", backend)
    now_utc = datetime(2026, 12, 8, 2, 0, 0, tzinfo=timezone.utc)

    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / f'g23-api-{backend}.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        runtime_fabric_enabled=True,
        file_transfer_dir=str(tmp_path / f"transfers-{backend}"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as api_tc:
            bootstrap_owner(api_tc)
            w_info = create_worker(api_tc, f"w-g23-{backend}")
            worker_id = w_info["worker"]["worker_id"]
            w_headers = {"Authorization": f"Bearer {w_info['worker_token']}"}
            hb = api_tc.post(
                f"/api/workers/{worker_id}/heartbeat",
                headers=w_headers,
                json={"status": "online", "capabilities": {"runtime_events_v1": True}},
            )
            assert hb.status_code == 200, hb.text
            adv = hb.json()["runtime_fabric"]

            def _seed_compat_session(sid: str) -> None:
                r_disc = api_tc.post(
                    "/api/internal/sessions/discovered",
                    headers=w_headers,
                    json={
                        "worker_id": worker_id,
                        "sessions": [
                            {
                                "worker_id": worker_id,
                                "session_id": sid,
                                "backend": "codex",
                                "workspace_root": "/tmp/ws",
                                "project_name": "ws",
                                "runtime_session_ref": sid,
                            }
                        ],
                    },
                )
                assert r_disc.status_code == 200, r_disc.text

            class RealApiBridge:
                def __init__(self) -> None:
                    self.drop_next_events_ack = False
                    self.submitted_batches: list[dict[str, object]] = []

                def heartbeat(self, _payload):
                    return {"runtime_fabric": adv}

                def open_runtime(self, payload, *, previous_lease_token=None):
                    hdrs = dict(w_headers)
                    if previous_lease_token:
                        hdrs["X-AgentHub-Runtime-Lease"] = previous_lease_token
                    r = api_tc.post("/api/internal/runtime/v1/open", headers=hdrs, json=payload)
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/open"),
                        )
                        raise httpx.HTTPStatusError("open failed", request=resp.request, response=resp)
                    return r.json()

                def publish_runtime_events(self, payload, *, lease_token):
                    self.submitted_batches.append(payload)
                    hdrs = {**w_headers, "X-AgentHub-Runtime-Lease": lease_token}
                    r = api_tc.post("/api/internal/runtime/v1/events", headers=hdrs, json=payload)
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/events"),
                        )
                        raise httpx.HTTPStatusError("events failed", request=resp.request, response=resp)
                    if self.drop_next_events_ack:
                        self.drop_next_events_ack = False
                        resp = httpx.Response(503, request=httpx.Request("POST", "http://test/events"))
                        raise httpx.HTTPStatusError("dropped ack", request=resp.request, response=resp)
                    return r.json()

            # --- Check 1: Real API in-process terminal ACK + lost-ACK replay both reset stream cursor to seq=1 ---
            _seed_compat_session("sid-f1")
            ident_f1 = RuntimeConversationIdentity(
                conversation_key="codex:f1",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-f1",
                provider_runtime_ref="ref-f1",
                compat_session_id="sid-f1",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            bridge = RealApiBridge()
            f1_root = tmp_path / f"f1-{backend}"
            ob1 = RuntimeEventOutbox(f1_root, backend=backend)
            pub1 = RuntimeEventPublisher(bridge, ob1, worker_id=worker_id, clock=lambda: now_utc)
            pub1.enqueue(
                ident_f1,
                "codex-app-server",
                {**_event("f1-g1-done"), "payload": {"execution": "succeeded"}},
            )
            assert pub1.flush(ident_f1, adv) == 1
            assert ob1.runtime_binding(ident_f1.conversation_key) is None

            # Immediately flush next turn in-process WITHOUT restart -> MUST use first_seq == 1!
            pub1.enqueue(
                ident_f1,
                "codex-app-server",
                {**_event("f1-g2-run"), "payload": {"execution": "running"}},
            )
            assert pub1.flush(ident_f1, adv) == 1
            assert bridge.submitted_batches[-1]["first_seq"] == 1
            assert bridge.submitted_batches[-1]["generation"] == 2
            assert ob1.pending_count == 0

            # Now lost-ACK on Generation 2 terminal event -> restart -> replay -> Generation 3 starts at seq=1!
            bridge.drop_next_events_ack = True
            pub1.enqueue(
                ident_f1,
                "codex-app-server",
                {**_event("f1-g2-done"), "payload": {"execution": "succeeded"}},
            )
            with pytest.raises(httpx.HTTPStatusError):
                pub1.flush(ident_f1, adv)
            ob1.close()

            ob1_r = RuntimeEventOutbox(f1_root, backend=backend)
            pub1_r = RuntimeEventPublisher(bridge, ob1_r, worker_id=worker_id, clock=lambda: now_utc)
            assert pub1_r.flush(ident_f1, adv) == 1
            assert ob1_r.runtime_binding(ident_f1.conversation_key) is None
            pub1_r.enqueue(
                ident_f1,
                "codex-app-server",
                {**_event("f1-g3-run"), "payload": {"execution": "running"}},
            )
            assert pub1_r.flush(ident_f1, adv) == 1
            assert bridge.submitted_batches[-1]["first_seq"] == 1
            assert bridge.submitted_batches[-1]["generation"] == 3
            ob1_r.close()

            # --- Check 2: Multi-stream terminal ACK remembered across remaining duplicate stream (in-process & restart) ---
            for sub_mode in ("in_process", "restart_between_streams"):
                sid_m = f"sid-f2-{sub_mode}"
                _seed_compat_session(sid_m)
                ident_m = RuntimeConversationIdentity(
                    conversation_key=f"codex:f2-{sub_mode}",
                    provider="codex",
                    provider_scope_ref="default",
                    provider_conversation_ref=f"ref-f2-{sub_mode}",
                    provider_runtime_ref=f"ref-f2-{sub_mode}",
                    compat_session_id=sid_m,
                    adapter_name="codex-app-server",
                    adapter_version="1",
                )
                m_root = tmp_path / f"f2-{sub_mode}-{backend}"
                ob_m = RuntimeEventOutbox(m_root, backend=backend)
                pub_m = RuntimeEventPublisher(bridge, ob_m, worker_id=worker_id, clock=lambda: now_utc)

                if sub_mode == "in_process":
                    bridge.drop_next_events_ack = True
                    pub_m.enqueue(
                        ident_m,
                        "z-transcript",
                        {
                            "event_id": f"tl-{sub_mode}-1",
                            "provider_event_id": f"ptl-{sub_mode}-1",
                            "event_type": "timeline.item",
                            "source": "transcript_backfill",
                            "payload_schema": "timeline.item.v1",
                            "provider_at": None,
                            "observed_at": now_utc.isoformat(),
                            "payload": {"provider_item_id": "item-1", "provider_revision": None, "text": "hi"},
                        },
                    )
                    with pytest.raises(httpx.HTTPStatusError):
                        pub_m.flush(ident_m, adv)
                    pub_m.enqueue(
                        ident_m,
                        "codex-app-server",
                        {**_event(f"term-{sub_mode}"), "payload": {"execution": "succeeded"}},
                    )
                    assert pub_m.flush(ident_m, adv) == 2
                    assert ob_m.pending_count == 0
                    assert ob_m.runtime_binding(ident_m.conversation_key) is None
                    pub_m.enqueue(
                        ident_m,
                        "codex-app-server",
                        {**_event(f"next-{sub_mode}"), "payload": {"execution": "running"}},
                    )
                    assert pub_m.flush(ident_m, adv) == 1
                    assert bridge.submitted_batches[-1]["first_seq"] == 1
                    assert bridge.submitted_batches[-1]["generation"] == 2
                    ob_m.close()
                else:
                    # Commit `z-transcript` on the server with dropped ACK, then record a committed
                    # `codex-app-server` terminal ACK (`terminal_retiring = True`) before restart!
                    bridge.drop_next_events_ack = True
                    pub_m.enqueue(
                        ident_m,
                        "z-transcript",
                        {
                            "event_id": f"tl-{sub_mode}-1",
                            "provider_event_id": f"ptl-{sub_mode}-1",
                            "event_type": "timeline.item",
                            "source": "transcript_backfill",
                            "payload_schema": "timeline.item.v1",
                            "provider_at": None,
                            "observed_at": now_utc.isoformat(),
                            "payload": {"provider_item_id": "item-1", "provider_revision": None, "text": "hi"},
                        },
                    )
                    with pytest.raises(httpx.HTTPStatusError):
                        pub_m.flush(ident_m, adv)
                    cur_b_m = ob_m.runtime_binding(ident_m.conversation_key)
                    assert cur_b_m is not None
                    pub_m.enqueue(
                        ident_m,
                        "codex-app-server",
                        {**_event(f"term-{sub_mode}"), "payload": {"execution": "succeeded"}},
                    )
                    term_batch_m = ob_m.prepare_batch(
                        ident_m.conversation_key,
                        "codex-app-server",
                        max_events=1,
                        max_bytes=4096,
                    )
                    assert term_batch_m is not None
                    bridge.publish_runtime_events(
                        {
                            **term_batch_m,
                            "worker_id": worker_id,
                            "runtime_id": cur_b_m["runtime_id"],
                            "generation": cur_b_m["generation"],
                        },
                        lease_token=cur_b_m["lease_token"],
                    )
                    assert ob_m.acknowledge(
                        ident_m.conversation_key,
                        "codex-app-server",
                        ob_m.producer_epoch,
                        acked_through=1,
                        retire_generation=True,
                    )
                    b_mid = ob_m.runtime_binding(ident_m.conversation_key)
                    assert b_mid is not None and b_mid.get("terminal_retiring") is True
                    ob_m.close()

                    ob_m2 = RuntimeEventOutbox(m_root, backend=backend)
                    pub_m2 = RuntimeEventPublisher(bridge, ob_m2, worker_id=worker_id, clock=lambda: now_utc)
                    assert pub_m2.flush(ident_m, adv) == 1
                    assert ob_m2.pending_count == 0
                    assert ob_m2.runtime_binding(ident_m.conversation_key) is None
                    pub_m2.enqueue(
                        ident_m,
                        "codex-app-server",
                        {**_event(f"next-{sub_mode}"), "payload": {"execution": "running"}},
                    )
                    assert pub_m2.flush(ident_m, adv) == 1
                    assert bridge.submitted_batches[-1]["first_seq"] == 1
                    assert bridge.submitted_batches[-1]["generation"] == 2
                    ob_m2.close()

            # --- Check 3 & 4: Atomic single-commit retirement & rollback cache/byte preservation ---
            _seed_compat_session("sid-f34")
            ident_f34 = RuntimeConversationIdentity(
                conversation_key="codex:f34",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-f34",
                provider_runtime_ref="ref-f34",
                compat_session_id="sid-f34",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            f34_root = tmp_path / f"f34-{backend}"
            ob_34 = RuntimeEventOutbox(f34_root, backend=backend)
            pub_34 = RuntimeEventPublisher(bridge, ob_34, worker_id=worker_id, clock=lambda: now_utc)
            # Open generation 1 and flush a running event so binding + stream cursor exist
            pub_34.enqueue(ident_f34, "codex-app-server", {**_event("f34-run"), "payload": {"execution": "running"}})
            assert pub_34.flush(ident_f34, adv) == 1
            binding_before = ob_34.runtime_binding(ident_f34.conversation_key)
            bytes_before_clear = ob_34.health()["persisted_bytes"]
            assert binding_before is not None

            # Force commit/replace failure on clear_runtime_binding -> cache and persisted_bytes MUST NOT change!
            if backend == "sqlite":
                real_conn = ob_34._conn
                assert real_conn is not None

                class _FailCommitConnProxy:
                    def __init__(self, target):
                        self._t = target

                    def execute(self, sql, *a, **kw):
                        if str(sql).strip().upper() == "COMMIT":
                            raise sqlite3.OperationalError("simulated commit failure")
                        return self._t.execute(sql, *a, **kw)

                    def __getattr__(self, name):
                        return getattr(self._t, name)

                ob_34._conn = _FailCommitConnProxy(real_conn)  # type: ignore[assignment]
                try:
                    with pytest.raises(RuntimeOutboxError):
                        ob_34.clear_runtime_binding(ident_f34.conversation_key)
                finally:
                    ob_34._conn = real_conn
            else:
                def _fail_replace(_src, _dst):
                    raise OSError("simulated replace failure")

                with monkeypatch.context() as mp:
                    mp.setattr(os, "replace", _fail_replace)
                    with pytest.raises(RuntimeOutboxError):
                        ob_34.clear_runtime_binding(ident_f34.conversation_key)

            assert ob_34.runtime_binding(ident_f34.conversation_key) == binding_before
            assert ob_34.health()["persisted_bytes"] == bytes_before_clear
            if backend == "json":
                assert len((f34_root / "outbox-v1.json").read_bytes()) == bytes_before_clear
            ob_34.close()

            # Reopen and verify persisted state matches pre-failure state
            ob_34_re = RuntimeEventOutbox(f34_root, backend=backend)
            assert ob_34_re.runtime_binding(ident_f34.conversation_key) == binding_before
            if backend == "sqlite":
                assert ob_34_re.health()["persisted_bytes"] == bytes_before_clear

            # Force failure at commit boundary of terminal ACK -> neither ACK nor binding removal commits,
            # so restart replays terminal batch and then cleanly opens next generation!
            pub_34_re = RuntimeEventPublisher(bridge, ob_34_re, worker_id=worker_id, clock=lambda: now_utc)
            pub_34_re.enqueue(ident_f34, "codex-app-server", {**_event("f34-done"), "payload": {"execution": "succeeded"}})
            orig_ack = ob_34_re.acknowledge

            def _fail_ack_commit(*args, **kwargs):
                if backend == "sqlite":
                    rc = ob_34_re._conn
                    assert rc is not None
                    ob_34_re._conn = _FailCommitConnProxy(rc)  # type: ignore[assignment]
                    try:
                        return orig_ack(*args, **kwargs)
                    finally:
                        ob_34_re._conn = rc
                else:
                    with monkeypatch.context() as mp:
                        mp.setattr(
                            os,
                            "replace",
                            lambda _s, _d: (_ for _ in ()).throw(OSError("ack replace failed")),
                        )
                        return orig_ack(*args, **kwargs)

            ob_34_re.acknowledge = _fail_ack_commit  # type: ignore[method-assign]
            with pytest.raises(RuntimeOutboxError):
                pub_34_re.flush(ident_f34, adv)
            assert ob_34_re.pending_count == 1
            assert ob_34_re.runtime_binding(ident_f34.conversation_key) is not None
            ob_34_re.close()

            ob_34_final = RuntimeEventOutbox(f34_root, backend=backend)
            pub_34_final = RuntimeEventPublisher(bridge, ob_34_final, worker_id=worker_id, clock=lambda: now_utc)
            assert pub_34_final.flush(ident_f34, adv) == 1
            assert ob_34_final.pending_count == 0
            assert ob_34_final.runtime_binding(ident_f34.conversation_key) is None
            pub_34_final.enqueue(ident_f34, "codex-app-server", {**_event("f34-g2"), "payload": {"execution": "running"}})
            assert pub_34_final.flush(ident_f34, adv) == 1
            assert bridge.submitted_batches[-1]["first_seq"] == 1
            assert bridge.submitted_batches[-1]["generation"] == 2
            ob_34_final.close()

            # --- Check 5: Full-capacity (4,050 / 4,096B) permanent 409 recovery (aged & young) + archive-first durability ---
            for age_case, obs_dt in (
                ("aged", now_utc - timedelta(days=5)),
                ("young_at_disk_bound", now_utc - timedelta(seconds=10)),
            ):
                full_root = tmp_path / f"f5-{age_case}-{backend}"
                bounds_4k = RuntimeOutboxBounds(max_events=8, max_disk_bytes=4096, max_event_bytes=4096)
                ob_full = RuntimeEventOutbox(full_root, bounds=bounds_4k, backend=backend)
                ident_full = RuntimeConversationIdentity(
                    conversation_key=f"codex:full-{age_case}",
                    provider="codex",
                    provider_scope_ref="default",
                    provider_conversation_ref=f"ref-full-collision-{age_case}",
                    provider_runtime_ref=f"ref-full-collision-{age_case}",
                    compat_session_id="sid-f1",  # Already bound to ref-f1 -> guaranteed real-API 409!
                    adapter_name="codex-app-server",
                    adapter_version="1",
                )
                ob_full.set_conversation_identity(ident_full)
                # Size payload so persisted_bytes lands right around ~4,050 / 4,096 bytes (leaving < 60B free)
                base_bytes = ob_full.health()["persisted_bytes"]
                empty_big = {
                    **_event(f"ev-big-{age_case}", text=""),
                    "observed_at": obs_dt.isoformat(),
                }
                ov_big = (
                    len(json.dumps(empty_big, sort_keys=True, separators=(",", ":")).encode("utf-8"))
                    + len(ident_full.conversation_key.encode("utf-8"))
                    + len(b"codex-app-server")
                    + 62
                )
                target_pad = max(64, 4050 - base_bytes - ov_big)
                ev_big = {
                    **_event(f"ev-big-{age_case}", text="X" * target_pad),
                    "observed_at": obs_dt.isoformat(),
                }
                ob_full.enqueue(ident_full.conversation_key, "codex-app-server", ev_big)
                used_bytes = ob_full.health()["persisted_bytes"]
                assert 3950 <= used_bytes <= 4096, f"Expected near-full outbox, got {used_bytes}"
                ob_full.close()

                open_attempts = 0
                orig_open = bridge.open_runtime

                def _counting_open(payload, *, previous_lease_token=None):
                    nonlocal open_attempts
                    open_attempts += 1
                    return orig_open(payload, previous_lease_token=previous_lease_token)

                bridge.open_runtime = _counting_open  # type: ignore[method-assign]
                wr_full = WorkerRuntime(
                    client=bridge,
                    worker_id=worker_id,
                    workspace_roots=[tmp_path],
                    discover_capabilities=lambda: {"codex": True},
                    discover_sessions=lambda _roots: [],
                    runtime_event_state_dir=full_root,
                    runtime_outbox_bounds={"max_events": 8, "max_disk_bytes": 4096, "max_event_bytes": 4096},
                )
                assert wr_full.runtime_event_publisher is not None
                wr_full.runtime_event_publisher.clock = lambda: now_utc
                try:
                    wr_full.runtime_fabric_enabled = True
                    wr_full.runtime_fabric_settings = adv

                    # 5a) If archive write fails BEFORE quarantine-archive-v1.jsonl is durable, event stays recoverable!
                    real_os_replace = os.replace

                    def _fail_archive_replace(src, dst):
                        if Path(dst).name == "quarantine-archive-v1.jsonl":
                            raise OSError("archive disk write failed")
                        return real_os_replace(src, dst)

                    with monkeypatch.context() as mp:
                        mp.setattr(os, "replace", _fail_archive_replace)
                        capsys.readouterr()
                        assert wr_full.flush_pending_runtime_events() == 0
                    assert wr_full.runtime_event_outbox is not None
                    assert wr_full.runtime_event_outbox.pending_count == 1
                    capsys.readouterr()

                    # 5b) Now archive succeeds: Tick 1 archives durably & purges cleanly; Tick 2 makes 0 HTTP calls!
                    opens_before_ok = open_attempts
                    assert wr_full.flush_pending_runtime_events() == 0
                    assert capsys.readouterr().err == ""
                    assert open_attempts - opens_before_ok == 1
                    assert wr_full.runtime_event_outbox.pending_count == 0
                    assert wr_full.runtime_event_outbox.health()["status"] == "healthy"
                    assert wr_full.runtime_event_outbox.health()["reason"] is None
                    assert wr_full.runtime_event_outbox.health()["persisted_bytes"] <= 4096

                    # Tick 2: zero HTTP calls, zero stderr!
                    assert wr_full.flush_pending_runtime_events() == 0
                    assert open_attempts - opens_before_ok == 1
                    assert capsys.readouterr().err == ""

                    arch_file = full_root / "quarantine-archive-v1.jsonl"
                    assert arch_file.is_file()
                    arch_txt = arch_file.read_text(encoding="utf-8")
                    assert "XXXX" not in arch_txt
                finally:
                    bridge.open_runtime = orig_open  # type: ignore[method-assign]
                    wr_full.shutdown()
    finally:
        app.state.db_engine.dispose()


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_g23_r3_concurrent_delayed_ack_revalidation_archive_key_and_read_error(
    tmp_path: Path,
    backend: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timedelta, timezone
    import os
    from pathlib import Path as _Path
    import sqlite3
    import threading
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from app.core.config import Settings
    from app.core.database import reset_database
    from app.factory import create_app
    from app.models import RuntimeEventRecord
    from agenthub_worker.runtime import WorkerRuntime
    from conftest import bootstrap_owner, create_worker

    monkeypatch.setenv("AGENTHUB_OUTBOX_BACKEND", backend)
    t_base = datetime(2026, 12, 8, 2, 0, 0, tzinfo=timezone.utc)
    clock_ref = [t_base]

    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / f'g23-r3-{backend}.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        runtime_fabric_enabled=True,
        runtime_fabric_shadow_enabled=False,
        file_transfer_dir=str(tmp_path / f"transfers-r3-{backend}"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as api_tc:
            bootstrap_owner(api_tc)
            w_info = create_worker(api_tc, f"w-g23-r3-{backend}")
            worker_id = w_info["worker"]["worker_id"]
            w_headers = {"Authorization": f"Bearer {w_info['worker_token']}"}
            hb = api_tc.post(
                f"/api/workers/{worker_id}/heartbeat",
                headers=w_headers,
                json={"status": "online", "capabilities": {"runtime_events_v1": True}},
            )
            assert hb.status_code == 200
            adv = hb.json()["runtime_fabric"]
            api_lock = threading.Lock()

            def _seed_session(sid: str) -> None:
                with api_lock:
                    r = api_tc.post(
                        "/api/internal/sessions/discovered",
                        headers=w_headers,
                        json={
                            "worker_id": worker_id,
                            "sessions": [
                                {
                                    "worker_id": worker_id,
                                    "session_id": sid,
                                    "backend": "codex",
                                    "workspace_root": "/tmp/ws",
                                    "project_name": "ws",
                                    "runtime_session_ref": sid,
                                }
                            ],
                        },
                    )
                assert r.status_code == 200, r.text

            class Bridge:
                def __init__(self) -> None:
                    self.hold_event_id: str | None = None
                    self.held_enter = threading.Event()
                    self.held_release = threading.Event()
                    self.fail_before_send_event_id: str | None = None

                def heartbeat(self, _payload):
                    return {"runtime_fabric": adv}

                def open_runtime(self, payload, *, previous_lease_token=None):
                    hdrs = dict(w_headers)
                    if previous_lease_token:
                        hdrs["X-AgentHub-Runtime-Lease"] = previous_lease_token
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/open", headers=hdrs, json=payload)
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/open"),
                        )
                        raise httpx.HTTPStatusError("open error", request=resp.request, response=resp)
                    return r.json()

                def publish_runtime_events(self, payload, *, lease_token):
                    first_ev_id = payload["events"][0]["event_id"]
                    if self.fail_before_send_event_id == first_ev_id:
                        self.fail_before_send_event_id = None
                        raise httpx.ConnectError("transport failed before reaching server")
                    hdrs = {**w_headers, "X-AgentHub-Runtime-Lease": lease_token}
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/events", headers=hdrs, json=payload)
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/events"),
                        )
                        raise httpx.HTTPStatusError("events error", request=resp.request, response=resp)
                    body = r.json()
                    if self.hold_event_id == first_ev_id:
                        self.hold_event_id = None
                        self.held_enter.set()
                        assert self.held_release.wait(timeout=10.0)
                    return body

            bridge = Bridge()

            # 1) Delayed terminal ACK across overlapping flushes MUST NOT delete next generation's unsent event
            _seed_session("sid-r3-delay")
            ident_d = RuntimeConversationIdentity(
                conversation_key="codex:r3-delay",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r3-delay",
                provider_runtime_ref="ref-r3-delay",
                compat_session_id="sid-r3-delay",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            d_root = tmp_path / f"r3-delay-{backend}"
            wr_d = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=d_root,
            )
            assert wr_d.runtime_event_outbox is not None and wr_d.runtime_event_publisher is not None
            wr_d.runtime_event_publisher.clock = lambda: clock_ref[0]
            try:
                wr_d.runtime_fabric_enabled = True
                wr_d.runtime_fabric_settings = adv

                # Finish Generation 1 so we match Round 2's Gen 2 -> Gen 3 sequence
                wr_d.queue_runtime_event(
                    ident_d,
                    "codex-app-server",
                    {**_event("g1-done"), "payload": {"execution": "succeeded"}},
                )
                assert wr_d.flush_runtime_events(ident_d) == 1

                # Step 1: Thread A commits Gen 2 terminal event at seq=1, transport holds response
                wr_d.queue_runtime_event(
                    ident_d,
                    "codex-app-server",
                    {**_event("g2-done"), "payload": {"execution": "succeeded"}},
                )
                bridge.hold_event_id = "g2-done"
                t1_errors: list[Exception] = []

                def _thread_a() -> None:
                    try:
                        wr_d.flush_runtime_events(ident_d)
                    except Exception as exc:
                        t1_errors.append(exc)

                th_a = threading.Thread(target=_thread_a)
                th_a.start()
                assert bridge.held_enter.wait(timeout=10.0)

                # Step 2: Second flush replays g2-done -> duplicate ACK retires Gen 2 and clears queue
                assert wr_d.flush_pending_runtime_events() == 1
                assert wr_d.runtime_event_outbox.pending_count == 0
                assert wr_d.runtime_event_outbox.runtime_binding(ident_d.conversation_key) is None

                # Step 3: Enqueue Gen 3 event, open Gen 3, assign seq=1, fail transport BEFORE server
                bridge.fail_before_send_event_id = "g3-unsent"
                wr_d.queue_runtime_event(
                    ident_d,
                    "codex-app-server",
                    {
                        **_event("g3-unsent"),
                        "provider_event_id": "prov-g3-unsent",
                        "payload": {"execution": "running"},
                    },
                )
                with pytest.raises(httpx.ConnectError):
                    wr_d.flush_runtime_events(ident_d)
                b_g3 = wr_d.runtime_event_outbox.runtime_binding(ident_d.conversation_key)
                assert b_g3 is not None and b_g3["generation"] == 3
                assert wr_d.runtime_event_outbox.pending_count == 1

                # Step 4: Release delayed Gen 2 response -> MUST NOT delete g3-unsent or Gen 3 binding!
                bridge.held_release.set()
                th_a.join(timeout=10.0)
                assert not t1_errors
                assert wr_d.runtime_event_outbox.pending_count == 1
                b_after = wr_d.runtime_event_outbox.runtime_binding(ident_d.conversation_key)
                assert b_after is not None and b_after["generation"] == 3
            finally:
                wr_d.shutdown()

            # Reopen outbox and verify g3-unsent is still durable and flushes to the server ledger!
            ob_d_re = RuntimeEventOutbox(d_root, backend=backend)
            assert ob_d_re.pending_count == 1
            pub_d_re = RuntimeEventPublisher(bridge, ob_d_re, worker_id=worker_id, clock=lambda: clock_ref[0])
            assert pub_d_re.flush(ident_d, adv) == 1
            assert ob_d_re.pending_count == 0
            ob_d_re.close()
            with app.state.SessionLocal() as db:
                prov_ids = set(db.scalars(select(RuntimeEventRecord.provider_event_id)).all())
                assert "prov-g3-unsent" in prov_ids

            # 1b) Enqueue immediately after terminal ACK while flush loop is still running -> opens next gen cleanly (0 409s!)
            _seed_session("sid-r3-midloop")
            ident_ml = RuntimeConversationIdentity(
                conversation_key="codex:r3-midloop",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r3-midloop",
                provider_runtime_ref="ref-r3-midloop",
                compat_session_id="sid-r3-midloop",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            ob_ml = RuntimeEventOutbox(tmp_path / f"r3-ml-{backend}", backend=backend)
            pub_ml = RuntimeEventPublisher(bridge, ob_ml, worker_id=worker_id, clock=lambda: clock_ref[0])
            pub_ml.enqueue(
                ident_ml,
                "codex-app-server",
                {**_event("ml-term-1"), "payload": {"execution": "succeeded"}},
            )
            orig_ml_ack = ob_ml.acknowledge
            injected_midloop = False

            def _ack_then_enqueue(*args, **kwargs):
                nonlocal injected_midloop
                res = orig_ml_ack(*args, **kwargs)
                if not injected_midloop:
                    injected_midloop = True
                    pub_ml.enqueue(
                        ident_ml,
                        "codex-app-server",
                        {
                            **_event("ml-next-gen"),
                            "provider_event_id": "prov-ml-next-gen",
                            "payload": {"execution": "running"},
                        },
                    )
                return res

            ob_ml.acknowledge = _ack_then_enqueue  # type: ignore[method-assign]
            assert pub_ml.flush(ident_ml, adv) == 2
            assert ob_ml.pending_count == 0
            b_ml = ob_ml.runtime_binding(ident_ml.conversation_key)
            assert b_ml is not None and b_ml["generation"] == 2
            ob_ml.close()

            # 1c) JSON unseen-stream direct ACK rollback must NOT grow _json_stream_owners
            if backend == "json":
                ob_j = RuntimeEventOutbox(tmp_path / "r3-json-owners", backend="json")
                assert len(ob_j._json_stream_owners) == 0
                with monkeypatch.context() as mp:
                    mp.setattr(os, "replace", lambda _s, _d: (_ for _ in ()).throw(OSError("replace fail")))
                    with pytest.raises(RuntimeOutboxError):
                        ob_j.acknowledge("conv-unseen", "stream-unseen", ob_j.producer_epoch, acked_through=0)
                assert len(ob_j._json_stream_owners) == 0
                ob_j.close()

            # 2a) Two purges with identical observed_at & null runtime_id (plus 3rd identical event_id) keep distinct records
            p2a_root = tmp_path / f"r3-p2a-{backend}"
            wr_2a = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=p2a_root,
            )
            assert wr_2a.runtime_event_outbox is not None and wr_2a.runtime_event_publisher is not None
            wr_2a.runtime_event_publisher.clock = lambda: clock_ref[0]
            same_aged_obs = (t_base - timedelta(days=3)).isoformat()
            ident_2a = RuntimeConversationIdentity(
                conversation_key="codex:p2a",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-p2a-collision",
                provider_runtime_ref="ref-p2a-collision",
                compat_session_id="sid-r3-delay",  # Bound to ref-r3-delay -> real 409 open conflict!
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            try:
                wr_2a.runtime_fabric_enabled = True
                wr_2a.runtime_fabric_settings = adv

                # Purge 1: 1 event
                wr_2a.queue_runtime_event(
                    ident_2a,
                    "codex-app-server",
                    {**_event("p2a-ev-1"), "observed_at": same_aged_obs},
                )
                assert wr_2a.flush_pending_runtime_events() == 0
                assert wr_2a.runtime_event_outbox.pending_count == 0

                # Purge 2: 2 different events with identical observed_at and null runtime_id
                wr_2a.queue_runtime_event(
                    ident_2a,
                    "codex-app-server",
                    {**_event("p2a-ev-2"), "observed_at": same_aged_obs},
                )
                wr_2a.queue_runtime_event(
                    ident_2a,
                    "codex-app-server",
                    {**_event("p2a-ev-3"), "observed_at": same_aged_obs},
                )
                assert wr_2a.flush_pending_runtime_events() == 0
                assert wr_2a.runtime_event_outbox.pending_count == 0

                # Purge 3: even reusing p2a-ev-1 verbatim produces a 3rd record!
                wr_2a.queue_runtime_event(
                    ident_2a,
                    "codex-app-server",
                    {**_event("p2a-ev-1"), "observed_at": same_aged_obs},
                )
                assert wr_2a.flush_pending_runtime_events() == 0
                assert wr_2a.runtime_event_outbox.pending_count == 0

                recs_2a = [
                    json.loads(ln)
                    for ln in (p2a_root / "quarantine-archive-v1.jsonl").read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                assert [r["dropped_event_count"] for r in recs_2a] == [1, 2, 1]
                assert sum(r["dropped_event_count"] for r in recs_2a) == 4
                assert all(len(r) == 8 for r in recs_2a)
                assert wr_2a.runtime_event_outbox._archived_quarantine_keys_ring == [
                    r["archive_key"] for r in recs_2a
                ]

                # 3) Read OSError on existing archive preserves old archive & pending queue, then retries cleanly!
                archive_bytes_before_err = (p2a_root / "quarantine-archive-v1.jsonl").read_bytes()
                ident_2a_other = RuntimeConversationIdentity(
                    conversation_key="codex:p2a-other",
                    provider="codex",
                    provider_scope_ref="default",
                    provider_conversation_ref="ref-p2a-other-collision",
                    provider_runtime_ref="ref-p2a-other-collision",
                    compat_session_id="sid-r3-delay",
                    adapter_name="codex-app-server",
                    adapter_version="1",
                )
                wr_2a.queue_runtime_event(
                    ident_2a_other,
                    "codex-app-server",
                    {**_event("p2a-other-ev"), "observed_at": same_aged_obs},
                )
                orig_read_bytes = _Path.read_bytes

                def _fail_archive_read(self_path: _Path) -> bytes:
                    if self_path.name == "quarantine-archive-v1.jsonl":
                        raise OSError("simulated archive read failure")
                    return orig_read_bytes(self_path)

                capsys.readouterr()
                with monkeypatch.context() as mp:
                    mp.setattr(_Path, "read_bytes", _fail_archive_read)
                    assert wr_2a.flush_pending_runtime_events() == 0
                err_read = capsys.readouterr().err
                assert "Runtime Fabric flush deferred: RuntimeOutboxError" in err_read
                assert (p2a_root / "quarantine-archive-v1.jsonl").read_bytes() == archive_bytes_before_err
                assert wr_2a.runtime_event_outbox.pending_count == 1

                # Retry after read error clears -> preserves all 3 earlier records AND appends 4th!
                assert wr_2a.flush_pending_runtime_events() == 0
                assert capsys.readouterr().err == ""
                assert wr_2a.runtime_event_outbox.pending_count == 0
                recs_after_retry = [
                    json.loads(ln)
                    for ln in (p2a_root / "quarantine-archive-v1.jsonl").read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                assert len(recs_after_retry) == 4
                assert recs_after_retry[:3] == recs_2a
                assert wr_2a.runtime_event_outbox._archived_quarantine_keys_ring == [
                    r["archive_key"] for r in recs_after_retry
                ]
            finally:
                wr_2a.shutdown()

            # 2b) Full-capacity (4,050 / 4,096B) future observed_at (+2m), Step ① archive succeeds at 02:00:00Z,
            # Step ② purge commit fails, restart at 02:00:01Z -> SINGLE archive record (no split duplicate)!
            p2b_root = tmp_path / f"r3-p2b-{backend}"
            bounds_4k = RuntimeOutboxBounds(max_events=8, max_disk_bytes=4096, max_event_bytes=4096)
            ob_2b = RuntimeEventOutbox(p2b_root, bounds=bounds_4k, backend=backend)
            ident_2b = RuntimeConversationIdentity(
                conversation_key="codex:p2b",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-p2b-collision",
                provider_runtime_ref="ref-p2b-collision",
                compat_session_id="sid-r3-delay",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            ob_2b.set_conversation_identity(ident_2b)
            future_obs = (t_base + timedelta(minutes=2)).isoformat()
            pad_len = 4050 - ob_2b.health()["persisted_bytes"] - 260
            while pad_len > 64:
                try:
                    ob_2b.enqueue(
                        ident_2b.conversation_key,
                        "codex-app-server",
                        {**_event("p2b-ev", text="Z" * pad_len), "observed_at": future_obs},
                    )
                    break
                except RuntimeOutboxFull:
                    pad_len -= 16
            assert 3950 <= ob_2b.health()["persisted_bytes"] <= 4096
            pub_2b = RuntimeEventPublisher(bridge, ob_2b, worker_id=worker_id, clock=lambda: clock_ref[0])

            # Inject failure strictly on Step ② purge commit AFTER Step ① archive os.replace succeeds!
            if backend == "sqlite":
                rc_2b = ob_2b._conn
                assert rc_2b is not None

                class _FailPurgeCommitProxy:
                    def __init__(self, t):
                        self._t = t

                    def execute(self, sql, *a, **kw):
                        if str(sql).strip().upper() == "COMMIT":
                            raise sqlite3.OperationalError("step2 commit fail")
                        return self._t.execute(sql, *a, **kw)

                    def __getattr__(self, name):
                        return getattr(self._t, name)

                ob_2b._conn = _FailPurgeCommitProxy(rc_2b)  # type: ignore[assignment]
                try:
                    with pytest.raises(RuntimeOutboxError):
                        pub_2b.flush(ident_2b, adv)
                finally:
                    ob_2b._conn = rc_2b
            else:
                real_rep = os.replace

                def _fail_state_replace_only(src, dst):
                    if _Path(dst).name == "outbox-v1.json":
                        raise OSError("step2 state replace fail")
                    return real_rep(src, dst)

                with monkeypatch.context() as mp:
                    mp.setattr(os, "replace", _fail_state_replace_only)
                    with pytest.raises(RuntimeOutboxError):
                        pub_2b.flush(ident_2b, adv)

            assert (p2b_root / "quarantine-archive-v1.jsonl").is_file()
            assert ob_2b.pending_count == 1
            ob_2b.close()

            # Advance clock +1s (`02:00:01Z`), reopen, and complete recovery -> MUST still have 1 archive record!
            clock_ref[0] = t_base + timedelta(seconds=1)
            wr_2b_re = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=p2b_root,
                runtime_outbox_bounds={"max_events": 8, "max_disk_bytes": 4096, "max_event_bytes": 4096},
            )
            assert wr_2b_re.runtime_event_outbox is not None and wr_2b_re.runtime_event_publisher is not None
            wr_2b_re.runtime_event_publisher.clock = lambda: clock_ref[0]
            try:
                wr_2b_re.runtime_fabric_enabled = True
                wr_2b_re.runtime_fabric_settings = adv
                assert wr_2b_re.flush_pending_runtime_events() == 0
                assert wr_2b_re.runtime_event_outbox.pending_count == 0
                recs_2b = [
                    json.loads(ln)
                    for ln in (p2b_root / "quarantine-archive-v1.jsonl").read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                assert len(recs_2b) == 1
                assert recs_2b[0]["dropped_event_count"] == 1
                assert recs_2b[0]["quarantined_at"] == t_base.isoformat()
                assert wr_2b_re.runtime_event_outbox._archived_quarantine_keys_ring == [recs_2b[0]["archive_key"]]
            finally:
                wr_2b_re.shutdown()
    finally:
        app.state.db_engine.dispose()


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_g23_r4_prepare_fence_prefix_recovery_ring_eviction_seq_ack_and_partial_match(
    tmp_path: Path,
    backend: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timedelta, timezone
    import os
    from pathlib import Path as _Path
    import sqlite3
    import threading
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from app.core.config import Settings
    from app.core.database import reset_database
    from app.factory import create_app
    from app.models import RuntimeEventRecord
    from agenthub_worker.runtime import WorkerRuntime
    from conftest import bootstrap_owner, create_worker

    monkeypatch.setenv("AGENTHUB_OUTBOX_BACKEND", backend)
    t_now = datetime(2026, 12, 8, 3, 0, 0, tzinfo=timezone.utc)
    aged_obs = (t_now - timedelta(days=4)).isoformat()

    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / f'g23-r4-{backend}.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        runtime_fabric_enabled=True,
        runtime_fabric_shadow_enabled=False,
        file_transfer_dir=str(tmp_path / f"transfers-r4-{backend}"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as api_tc:
            bootstrap_owner(api_tc)
            w_info = create_worker(api_tc, f"w-g23-r4-{backend}")
            worker_id = w_info["worker"]["worker_id"]
            w_headers = {"Authorization": f"Bearer {w_info['worker_token']}"}
            hb = api_tc.post(
                f"/api/workers/{worker_id}/heartbeat",
                headers=w_headers,
                json={"status": "online", "capabilities": {"runtime_events_v1": True}},
            )
            assert hb.status_code == 200
            adv = hb.json()["runtime_fabric"]
            api_lock = threading.Lock()

            def _seed_session(sid: str) -> None:
                with api_lock:
                    r = api_tc.post(
                        "/api/internal/sessions/discovered",
                        headers=w_headers,
                        json={
                            "worker_id": worker_id,
                            "sessions": [
                                {
                                    "worker_id": worker_id,
                                    "session_id": sid,
                                    "backend": "codex",
                                    "workspace_root": "/tmp/ws",
                                    "project_name": "ws",
                                    "runtime_session_ref": sid,
                                }
                            ],
                        },
                    )
                assert r.status_code == 200, r.text

            class R4Bridge:
                def __init__(self) -> None:
                    self.events_statuses: list[int] = []
                    self.hold_before_publish_event_id: str | None = None
                    self.pub_enter = threading.Event()
                    self.pub_release = threading.Event()

                def heartbeat(self, _payload):
                    return {"runtime_fabric": adv}

                def open_runtime(self, payload, *, previous_lease_token=None):
                    hdrs = dict(w_headers)
                    if previous_lease_token:
                        hdrs["X-AgentHub-Runtime-Lease"] = previous_lease_token
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/open", headers=hdrs, json=payload)
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/open"),
                        )
                        raise httpx.HTTPStatusError("open error", request=resp.request, response=resp)
                    return r.json()

                def publish_runtime_events(self, payload, *, lease_token):
                    first_ev_id = payload["events"][0]["event_id"]
                    if self.hold_before_publish_event_id == first_ev_id:
                        self.hold_before_publish_event_id = None
                        self.pub_enter.set()
                        assert self.pub_release.wait(timeout=10.0)
                    hdrs = {**w_headers, "X-AgentHub-Runtime-Lease": lease_token}
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/events", headers=hdrs, json=payload)
                    self.events_statuses.append(r.status_code)
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/events"),
                        )
                        raise httpx.HTTPStatusError("events error", request=resp.request, response=resp)
                    return r.json()

            bridge = R4Bridge()

            # --- R3-1a: Pause BG flush at entry to prepare_batch after reading Gen-2 binding;
            # FG delivers Gen-2 terminal, opens Gen-3, delivers Gen-3 seq=1, queues Gen-3 2nd (aged) event.
            # BG resumes -> MUST NOT send Gen-3's 2nd event to Gen-2 or purge it! ---
            _seed_session("sid-r4-f1")
            ident_f1 = RuntimeConversationIdentity(
                conversation_key="codex:r4-f1",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r4-f1",
                provider_runtime_ref="ref-r4-f1",
                compat_session_id="sid-r4-f1",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            f1_root = tmp_path / f"r4-f1-{backend}"
            wr_f1 = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=f1_root,
            )
            assert wr_f1.runtime_event_outbox is not None and wr_f1.runtime_event_publisher is not None
            wr_f1.runtime_event_publisher.clock = lambda: t_now
            try:
                wr_f1.runtime_fabric_enabled = True
                wr_f1.runtime_fabric_settings = adv

                # Complete Gen 1 so active turn is Gen 2
                wr_f1.queue_runtime_event(
                    ident_f1,
                    "codex-app-server",
                    {**_event("r4-g1-done"), "payload": {"execution": "succeeded"}},
                )
                assert wr_f1.flush_runtime_events(ident_f1) == 1

                # Open Gen 2 with an initial running event, then queue Gen 2 terminal event
                wr_f1.queue_runtime_event(
                    ident_f1,
                    "codex-app-server",
                    {**_event("r4-g2-start"), "payload": {"execution": "running"}},
                )
                assert wr_f1.flush_runtime_events(ident_f1) == 1
                wr_f1.queue_runtime_event(
                    ident_f1,
                    "codex-app-server",
                    {
                        **_event("r4-g2-term"),
                        "provider_event_id": "prov-r4-g2-term",
                        "payload": {"execution": "succeeded"},
                    },
                )

                outbox_f1 = wr_f1.runtime_event_outbox
                orig_prepare = outbox_f1.prepare_batch
                bg_paused = threading.Event()
                bg_resume = threading.Event()
                pause_armed = True
                bg_thread_id: list[int] = []

                def _hooked_prepare(*args, **kwargs):
                    nonlocal pause_armed
                    if pause_armed and bg_thread_id and threading.get_ident() == bg_thread_id[0]:
                        pause_armed = False
                        bg_paused.set()
                        assert bg_resume.wait(timeout=10.0)
                    return orig_prepare(*args, **kwargs)

                outbox_f1.prepare_batch = _hooked_prepare  # type: ignore[method-assign]
                bg_result: list[int] = []
                bg_exc: list[BaseException] = []

                def _bg_worker() -> None:
                    bg_thread_id.append(threading.get_ident())
                    try:
                        bg_result.append(wr_f1.flush_pending_runtime_events())
                    except BaseException as exc:
                        bg_exc.append(exc)

                th_bg = threading.Thread(target=_bg_worker)
                th_bg.start()
                assert bg_paused.wait(timeout=10.0)

                # FG delivers Gen 2 terminal, opens Gen 3, delivers Gen 3 1st event, queues aged 2nd event
                assert wr_f1.flush_runtime_events(ident_f1) == 1
                assert outbox_f1.runtime_binding(ident_f1.conversation_key) is None
                wr_f1.queue_runtime_event(
                    ident_f1,
                    "codex-app-server",
                    {
                        **_event("r4-g3-ev1"),
                        "provider_event_id": "prov-r4-g3-ev1",
                        "payload": {"execution": "running"},
                    },
                )
                assert wr_f1.flush_runtime_events(ident_f1) == 1
                b_g3 = outbox_f1.runtime_binding(ident_f1.conversation_key)
                assert b_g3 is not None and b_g3["generation"] == 3

                wr_f1.queue_runtime_event(
                    ident_f1,
                    "codex-app-server",
                    {
                        **_event("r4-g3-ev2"),
                        "provider_event_id": "prov-r4-g3-ev2",
                        "observed_at": aged_obs,
                        "payload": {"execution": "running"},
                    },
                )

                statuses_before_resume = len(bridge.events_statuses)
                bg_resume.set()
                th_bg.join(timeout=10.0)
                assert not bg_exc
                assert bg_result == [0]
                assert bridge.events_statuses[statuses_before_resume:] == []
                assert not (f1_root / "quarantine-archive-v1.jsonl").exists()
                assert outbox_f1.pending_count == 1
                outbox_f1.prepare_batch = orig_prepare  # type: ignore[method-assign]
                assert wr_f1.flush_pending_runtime_events() == 1
                assert bridge.events_statuses[statuses_before_resume:] == [200]
                assert outbox_f1.pending_count == 0

                # --- R3-1b: Pause BG flush AFTER prepare_batch (right before HTTP publish) on Gen 3 terminal;
                # FG retires Gen 3, opens Gen 4, delivers Gen 4 ev1, queues aged Gen 4 ev2.
                # BG resumes, hits real 409 RUNTIME_GENERATION_FENCED on stale Gen 3 -> MUST NOT purge Gen 4 ev2! ---
                wr_f1.queue_runtime_event(
                    ident_f1,
                    "codex-app-server",
                    {
                        **_event("r4-g3-term"),
                        "provider_event_id": "prov-r4-g3-term",
                        "payload": {"execution": "succeeded"},
                    },
                )
                bridge.hold_before_publish_event_id = "r4-g3-term"
                bg2_exc: list[BaseException] = []

                def _bg2_worker() -> None:
                    try:
                        wr_f1.flush_pending_runtime_events()
                    except BaseException as exc:
                        bg2_exc.append(exc)

                th_bg2 = threading.Thread(target=_bg2_worker)
                th_bg2.start()
                assert bridge.pub_enter.wait(timeout=10.0)

                assert wr_f1.flush_runtime_events(ident_f1) == 1
                wr_f1.queue_runtime_event(
                    ident_f1,
                    "codex-app-server",
                    {
                        **_event("r4-g4-ev1"),
                        "provider_event_id": "prov-r4-g4-ev1",
                        "payload": {"execution": "running"},
                    },
                )
                assert wr_f1.flush_runtime_events(ident_f1) == 1
                wr_f1.queue_runtime_event(
                    ident_f1,
                    "codex-app-server",
                    {
                        **_event("r4-g4-ev2"),
                        "provider_event_id": "prov-r4-g4-ev2",
                        "observed_at": aged_obs,
                        "payload": {"execution": "running"},
                    },
                )
                bridge.pub_release.set()
                th_bg2.join(timeout=10.0)
                assert not bg2_exc
                assert not (f1_root / "quarantine-archive-v1.jsonl").exists()
                if outbox_f1.pending_count > 0:
                    assert wr_f1.flush_runtime_events(ident_f1) == 1
                assert outbox_f1.pending_count == 0
                b_g4 = outbox_f1.runtime_binding(ident_f1.conversation_key)
                assert b_g4 is not None and b_g4["generation"] == 4
            finally:
                wr_f1.shutdown()

            with app.state.SessionLocal() as db:
                ledger_ids = set(db.scalars(select(RuntimeEventRecord.provider_event_id)).all())
                assert {
                    "prov-r4-g2-term",
                    "prov-r4-g3-ev1",
                    "prov-r4-g3-ev2",
                    "prov-r4-g3-term",
                    "prov-r4-g4-ev1",
                    "prov-r4-g4-ev2",
                }.issubset(ledger_ids)

            # --- R3-2: Open conflict archives 1 aged event -> Step ② commit fails -> reopen ->
            # enqueue 2nd aged event on same conversation -> retry MUST yield [1, 1] = 2 drops and BOTH keys in ring! ---
            f2_root = tmp_path / f"r4-f2-{backend}"
            ob_f2 = RuntimeEventOutbox(f2_root, backend=backend)
            ident_f2 = RuntimeConversationIdentity(
                conversation_key="codex:r4-f2",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r4-f2-collision",
                provider_runtime_ref="ref-r4-f2-collision",
                compat_session_id="sid-r4-f1",  # Bound to ref-r4-f1 -> real open 409!
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            pub_f2 = RuntimeEventPublisher(bridge, ob_f2, worker_id=worker_id, clock=lambda: t_now)
            pub_f2.enqueue(
                ident_f2,
                "codex-app-server",
                {**_event("r4-f2-ev1"), "observed_at": aged_obs},
            )
            if backend == "sqlite":
                rc_f2 = ob_f2._conn
                assert rc_f2 is not None

                class _FailStep2Proxy:
                    def __init__(self, target):
                        self._t = target

                    def execute(self, sql, *a, **kw):
                        if str(sql).strip().upper() == "COMMIT":
                            raise sqlite3.OperationalError("forced step2 commit failure")
                        return self._t.execute(sql, *a, **kw)

                    def __getattr__(self, name):
                        return getattr(self._t, name)

                ob_f2._conn = _FailStep2Proxy(rc_f2)  # type: ignore[assignment]
                try:
                    with pytest.raises(RuntimeOutboxError):
                        pub_f2.flush(ident_f2, adv)
                finally:
                    ob_f2._conn = rc_f2
            else:
                real_rep_f2 = os.replace

                def _fail_json_replace_f2(src, dst):
                    if _Path(dst).name == "outbox-v1.json":
                        raise OSError("forced json step2 failure")
                    return real_rep_f2(src, dst)

                with monkeypatch.context() as mp:
                    mp.setattr(os, "replace", _fail_json_replace_f2)
                    with pytest.raises(RuntimeOutboxError):
                        pub_f2.flush(ident_f2, adv)

            assert ob_f2.pending_count == 1
            ob_f2.close()

            # Reopen, enqueue 2nd aged event BEFORE retrying, then drain via WorkerRuntime!
            wr_f2 = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=f2_root,
            )
            assert wr_f2.runtime_event_outbox is not None and wr_f2.runtime_event_publisher is not None
            wr_f2.runtime_event_publisher.clock = lambda: t_now
            try:
                wr_f2.runtime_fabric_enabled = True
                wr_f2.runtime_fabric_settings = adv
                wr_f2.queue_runtime_event(
                    ident_f2,
                    "codex-app-server",
                    {**_event("r4-f2-ev2"), "observed_at": aged_obs},
                )
                assert wr_f2.runtime_event_outbox.pending_count == 2
                assert wr_f2.flush_pending_runtime_events() == 0
                assert wr_f2.runtime_event_outbox.pending_count == 0
                assert wr_f2.runtime_event_outbox.pending_identities() == []
                assert wr_f2.runtime_event_outbox.runtime_binding(ident_f2.conversation_key) is None

                recs_f2 = [
                    json.loads(ln)
                    for ln in (f2_root / "quarantine-archive-v1.jsonl").read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                assert [r["dropped_event_count"] for r in recs_f2] == [1, 1]
                assert sum(r["dropped_event_count"] for r in recs_f2) == 2
                assert wr_f2.runtime_event_outbox._archived_quarantine_keys_ring == [
                    r["archive_key"] for r in recs_f2
                ]
            finally:
                wr_f2.shutdown()

            # --- R3-3: 514 one-event purges where #1 and #514 are verbatim identical (below 256KB archive cap)
            # MUST produce 514 archive records and 514 total drops! ---
            f3_root = tmp_path / f"r4-f3-{backend}"
            ob_f3 = RuntimeEventOutbox(f3_root, backend=backend)
            ident_f3 = RuntimeConversationIdentity(
                conversation_key="codex:r4-f3",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r4-f3",
                provider_runtime_ref="ref-r4-f3",
                compat_session_id="sid-r4-f3",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            q_binding_template = {
                "runtime_id": None,
                "generation": 0,
                "lease_token": "",
                "provider_runtime_ref": ident_f3.provider_runtime_ref,
                "producer_epoch": ob_f3.producer_epoch,
                "quarantined": True,
                "quarantine_reason": "runtime_conversation_identity_conflict",
                "quarantined_at": aged_obs,
            }
            identical_ev = {**_event("r4-f3-dup"), "observed_at": aged_obs}
            for i in range(514):
                ob_f3.set_conversation_identity(ident_f3)
                ev_i = identical_ev if i in {0, 513} else {**_event(f"r4-f3-mid-{i}"), "observed_at": aged_obs}
                ob_f3.enqueue(ident_f3.conversation_key, "codex-app-server", ev_i)
                assert (
                    ob_f3.quarantine_permanent_conflict(
                        ident_f3.conversation_key,
                        q_binding_template,
                        reason="runtime_conversation_identity_conflict",
                        now_utc=t_now,
                    )
                    is True
                )
                assert ob_f3.pending_count == 0
            raw_f3 = (f3_root / "quarantine-archive-v1.jsonl").read_bytes()
            assert len(raw_f3) < 262_144
            recs_f3 = [json.loads(ln) for ln in raw_f3.decode("utf-8").splitlines() if ln.strip()]
            assert len(recs_f3) == 514
            assert sum(int(r["dropped_event_count"]) for r in recs_f3) == 514
            assert len(ob_f3._archived_quarantine_keys_ring) == 512
            assert ob_f3._archived_quarantine_keys_ring[-1] == recs_f3[-1]["archive_key"]
            ob_f3.close()

            # --- R3-4: Input envelope carrying explicit `seq=1` (both live enqueue & reopened persisted row)
            # drains on first flush and returns 0 on second flush! ---
            _seed_session("sid-r4-f4")
            ident_f4 = RuntimeConversationIdentity(
                conversation_key="codex:r4-f4",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r4-f4",
                provider_runtime_ref="ref-r4-f4",
                compat_session_id="sid-r4-f4",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            f4_root = tmp_path / f"r4-f4-{backend}"
            ob_f4 = RuntimeEventOutbox(f4_root, backend=backend)
            pub_f4 = RuntimeEventPublisher(bridge, ob_f4, worker_id=worker_id, clock=lambda: t_now)
            pub_f4.enqueue(
                ident_f4,
                "codex-app-server",
                {**_event("r4-seq-live"), "seq": 1},
            )
            assert pub_f4.flush(ident_f4, adv) == 1
            assert ob_f4.pending_count == 0
            assert pub_f4.flush(ident_f4, adv) == 0

            # Also verify already-persisted event with explicit `"seq": 99` across reopen
            pub_f4.enqueue(
                ident_f4,
                "codex-app-server",
                {**_event("r4-seq-persisted"), "seq": 99},
            )
            ob_f4.close()
            ob_f4_re = RuntimeEventOutbox(f4_root, backend=backend)
            pub_f4_re = RuntimeEventPublisher(bridge, ob_f4_re, worker_id=worker_id, clock=lambda: t_now)
            assert pub_f4_re.flush(ident_f4, adv) == 1
            assert ob_f4_re.pending_count == 0
            assert pub_f4_re.flush(ident_f4, adv) == 0
            ob_f4_re.close()

            # --- R3-5: Direct outbox.acknowledge with partial canonical mismatch MUST reject atomically
            # (return False, delete 0 rows, and NEVER mark binding `terminal_retiring=True`)! ---
            f5_root = tmp_path / f"r4-f5-{backend}"
            ob_f5 = RuntimeEventOutbox(f5_root, backend=backend)
            ob_f5.set_runtime_binding(
                "conv-f5",
                {
                    "runtime_id": "rtm-f5",
                    "generation": 2,
                    "lease_token": "lease-f5",
                    "provider_runtime_ref": "ref-f5",
                    "producer_epoch": ob_f5.producer_epoch,
                },
            )
            ev1_nonterm = {**_event("f5-ev1"), "payload": {"execution": "running"}}
            ev2_nonterm = {**_event("f5-ev2"), "payload": {"execution": "running"}}
            fake_ev2_term = {**_event("f5-ev2"), "payload": {"execution": "succeeded"}}
            ob_f5.enqueue("conv-f5", "s1", ev1_nonterm)
            ob_f5.enqueue("conv-f5", "s1", ev2_nonterm)
            batch_f5 = ob_f5.prepare_batch(
                "conv-f5",
                "s1",
                max_events=10,
                max_bytes=65536,
                expected_runtime_id="rtm-f5",
                expected_generation=2,
            )
            assert batch_f5 is not None and len(batch_f5["events"]) == 2
            canon_ev1 = json.dumps(ev1_nonterm, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
            canon_fake_term = json.dumps(fake_ev2_term, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
            applied_mismatch = ob_f5.acknowledge(
                "conv-f5",
                "s1",
                ob_f5.producer_epoch,
                acked_through=2,
                retire_generation=True,
                expected_runtime_id="rtm-f5",
                expected_generation=2,
                acked_canonical_by_seq={1: canon_ev1, 2: canon_fake_term},
            )
            assert applied_mismatch is False
            assert ob_f5.pending_count == 2
            b_f5 = ob_f5.runtime_binding("conv-f5")
            assert b_f5 is not None and b_f5.get("terminal_retiring") is not True

            # Even when canonical bytes match nonterminal rows, retire_generation=True MUST NOT retire nonterminal rows!
            canon_ev2 = json.dumps(ev2_nonterm, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
            applied_nonterm = ob_f5.acknowledge(
                "conv-f5",
                "s1",
                ob_f5.producer_epoch,
                acked_through=2,
                retire_generation=True,
                expected_runtime_id="rtm-f5",
                expected_generation=2,
                acked_canonical_by_seq={1: canon_ev1, 2: canon_ev2},
            )
            assert applied_nonterm is True
            assert ob_f5.pending_count == 0
            b_f5_after = ob_f5.runtime_binding("conv-f5")
            assert b_f5_after is not None and b_f5_after.get("terminal_retiring") is not True
            ob_f5.close()
    finally:
        app.state.db_engine.dispose()


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_g23_r5_retiring_stream_isolation_atomic_grace_timestamp_and_prepare_conflict(
    tmp_path: Path,
    backend: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timedelta, timezone
    import threading
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from app.core.config import Settings
    from app.core.database import reset_database
    from app.factory import create_app
    from app.models import RuntimeEventRecord, RuntimeInstance
    from agenthub_worker.runtime import WorkerRuntime
    from conftest import bootstrap_owner, create_worker

    monkeypatch.setenv("AGENTHUB_OUTBOX_BACKEND", backend)
    t0 = datetime(2026, 12, 8, 2, 0, 0, tzinfo=timezone.utc)
    clock_ref = [t0]
    nov26_obs = datetime(2026, 11, 26, 0, 0, 0, tzinfo=timezone.utc).isoformat()

    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / f'g23-r5-{backend}.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        runtime_fabric_enabled=True,
        runtime_fabric_shadow_enabled=False,
        file_transfer_dir=str(tmp_path / f"transfers-r5-{backend}"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as api_tc:
            bootstrap_owner(api_tc)
            w_info = create_worker(api_tc, f"w-g23-r5-{backend}")
            worker_id = w_info["worker"]["worker_id"]
            w_headers = {"Authorization": f"Bearer {w_info['worker_token']}"}
            hb = api_tc.post(
                f"/api/workers/{worker_id}/heartbeat",
                headers=w_headers,
                json={"status": "online", "capabilities": {"runtime_events_v1": True}},
            )
            assert hb.status_code == 200
            adv = hb.json()["runtime_fabric"]
            api_lock = threading.Lock()

            def _seed_session(sid: str) -> None:
                with api_lock:
                    r = api_tc.post(
                        "/api/internal/sessions/discovered",
                        headers=w_headers,
                        json={
                            "worker_id": worker_id,
                            "sessions": [
                                {
                                    "worker_id": worker_id,
                                    "session_id": sid,
                                    "backend": "codex",
                                    "workspace_root": "/tmp/ws",
                                    "project_name": "ws",
                                    "runtime_session_ref": sid,
                                }
                            ],
                        },
                    )
                assert r.status_code == 200, r.text

            class R5Bridge:
                def __init__(self) -> None:
                    self.open_count = 0
                    self.drop_response_for_streams: list[str] = []
                    self.submitted_events: list[dict[str, object]] = []

                def heartbeat(self, _payload):
                    return {"runtime_fabric": adv}

                def open_runtime(self, payload, *, previous_lease_token=None):
                    self.open_count += 1
                    hdrs = dict(w_headers)
                    if previous_lease_token:
                        hdrs["X-AgentHub-Runtime-Lease"] = previous_lease_token
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/open", headers=hdrs, json=payload)
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/open"),
                        )
                        raise httpx.HTTPStatusError("open error", request=resp.request, response=resp)
                    return r.json()

                def publish_runtime_events(self, payload, *, lease_token):
                    self.submitted_events.append(payload)
                    hdrs = {**w_headers, "X-AgentHub-Runtime-Lease": lease_token}
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/events", headers=hdrs, json=payload)
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/events"),
                        )
                        raise httpx.HTTPStatusError("events error", request=resp.request, response=resp)
                    if self.drop_response_for_streams and self.drop_response_for_streams[0] == payload["stream_id"]:
                        self.drop_response_for_streams.pop(0)
                        resp = httpx.Response(503, request=httpx.Request("POST", "http://test/events"))
                        raise httpx.HTTPStatusError("dropped response", request=resp.request, response=resp)
                    return r.json()

            bridge = R5Bridge()

            # --- R4-1: Stream `zz` awaits duplicate ACK while `terminal_retiring=True`;
            # queuing new turn on `aa` MUST NOT send to Gen 2, MUST open Gen 3 at seq=1, and appear in ledger! ---
            _seed_session("sid-r5-f1")
            ident_f1 = RuntimeConversationIdentity(
                conversation_key="codex:r5-f1",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r5-f1",
                provider_runtime_ref="ref-r5-f1",
                compat_session_id="sid-r5-f1",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            f1_root = tmp_path / f"r5-f1-{backend}"
            wr_f1 = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=f1_root,
            )
            assert wr_f1.runtime_event_outbox is not None and wr_f1.runtime_event_publisher is not None
            wr_f1.runtime_event_publisher.clock = lambda: clock_ref[0]
            try:
                wr_f1.runtime_fabric_enabled = True
                wr_f1.runtime_fabric_settings = adv

                # Finish Gen 1 so active turn is Gen 2
                wr_f1.queue_runtime_event(
                    ident_f1,
                    "aa",
                    {**_event("r5-g1-done"), "payload": {"execution": "succeeded"}},
                )
                assert wr_f1.flush_pending_runtime_events() == 1

                # Commit Gen 2 `zz` with dropped response, then record committed `aa` terminal ACK (`terminal_retiring = True`)
                bridge.drop_response_for_streams.append("zz")
                wr_f1.queue_runtime_event(
                    ident_f1,
                    "zz",
                    {
                        **_event("r5-g2-zz"),
                        "provider_event_id": "prov-r5-g2-zz",
                        "payload": {"execution": "running"},
                    },
                )
                assert wr_f1.flush_pending_runtime_events() == 0
                cur_b_r5 = wr_f1.runtime_event_outbox.runtime_binding(ident_f1.conversation_key)
                assert cur_b_r5 is not None
                wr_f1.queue_runtime_event(
                    ident_f1,
                    "aa",
                    {
                        **_event("r5-g2-term"),
                        "provider_event_id": "prov-r5-g2-term",
                        "payload": {"execution": "succeeded"},
                    },
                )
                term_batch_r5 = wr_f1.runtime_event_outbox.prepare_batch(
                    ident_f1.conversation_key,
                    "aa",
                    max_events=1,
                    max_bytes=4096,
                )
                assert term_batch_r5 is not None
                bridge.publish_runtime_events(
                    {
                        **term_batch_r5,
                        "worker_id": worker_id,
                        "runtime_id": cur_b_r5["runtime_id"],
                        "generation": cur_b_r5["generation"],
                    },
                    lease_token=cur_b_r5["lease_token"],
                )
                assert wr_f1.runtime_event_outbox.acknowledge(
                    ident_f1.conversation_key,
                    "aa",
                    wr_f1.runtime_event_outbox.producer_epoch,
                    acked_through=1,
                    retire_generation=True,
                )
                b_retiring = wr_f1.runtime_event_outbox.runtime_binding(ident_f1.conversation_key)
                assert b_retiring is not None and b_retiring.get("terminal_retiring") is True
                assert wr_f1.runtime_event_outbox.pending_count == 1

                # Queue next turn on `aa` while `zz` still awaits duplicate ACK!
                wr_f1.queue_runtime_event(
                    ident_f1,
                    "aa",
                    {
                        **_event("r5-g3-aa"),
                        "provider_event_id": "prov-r5-g3-aa",
                        "observed_at": clock_ref[0].isoformat(),
                        "payload": {"execution": "running"},
                    },
                )
                assert wr_f1.runtime_event_outbox.pending_count == 2

                # Next tick: `zz` duplicate ACK retires Gen 2, and `aa` opens Gen 3 at seq=1 with 0 conflicts!
                assert wr_f1.flush_pending_runtime_events() == 2
                assert wr_f1.runtime_event_outbox.pending_count == 0
                assert not (f1_root / "quarantine-archive-v1.jsonl").exists()
                b_gen3 = wr_f1.runtime_event_outbox.runtime_binding(ident_f1.conversation_key)
                assert b_gen3 is not None and b_gen3["generation"] == 3
                last_sub = bridge.submitted_events[-1]
                assert last_sub["generation"] == 3
                assert last_sub["first_seq"] == 1
                assert last_sub["stream_id"] == "aa"
            finally:
                wr_f1.shutdown()

            with app.state.SessionLocal() as db:
                row_g3 = db.scalar(
                    select(RuntimeEventRecord).where(
                        RuntimeEventRecord.provider_event_id == "prov-r5-g3-aa"
                    )
                )
                assert row_g3 is not None
                assert row_g3.producer_seq == 1
                rtm_g3 = db.scalar(
                    select(RuntimeInstance).where(RuntimeInstance.runtime_id == row_g3.runtime_id)
                )
                assert rtm_g3 is not None and rtm_g3.generation == 3

            # --- R4-2: Enqueue of fresh 02:00Z event right after latest_pending_observed_at reads Nov 26
            # MUST retain both rows through 3,599s and expire at 3,600s! ---
            f2_root = tmp_path / f"r5-f2-{backend}"
            wr_f2 = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=f2_root,
            )
            assert wr_f2.runtime_event_outbox is not None and wr_f2.runtime_event_publisher is not None
            clock_ref[0] = t0
            wr_f2.runtime_event_publisher.clock = lambda: clock_ref[0]
            ident_f2 = RuntimeConversationIdentity(
                conversation_key="codex:r5-f2",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r5-f2-collision",
                provider_runtime_ref="ref-r5-f2-collision",
                compat_session_id="sid-r5-f1",  # Existing owner -> real open 409!
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            try:
                wr_f2.runtime_fabric_enabled = True
                wr_f2.runtime_fabric_settings = adv
                wr_f2.queue_runtime_event(
                    ident_f2,
                    "codex-app-server",
                    {**_event("r5-f2-old"), "observed_at": nov26_obs},
                )
                ob_f2 = wr_f2.runtime_event_outbox
                orig_latest_obs = ob_f2.latest_pending_observed_at
                obs_paused = threading.Event()
                obs_resume = threading.Event()
                obs_armed = True

                def _hooked_latest_obs(ckey: str):
                    nonlocal obs_armed
                    res = orig_latest_obs(ckey)
                    if obs_armed and ckey == ident_f2.conversation_key:
                        obs_armed = False
                        obs_paused.set()
                        assert obs_resume.wait(timeout=10.0)
                    return res

                ob_f2.latest_pending_observed_at = _hooked_latest_obs  # type: ignore[method-assign]
                f2_exc: list[BaseException] = []

                def _f2_flush() -> None:
                    try:
                        wr_f2.flush_pending_runtime_events()
                    except BaseException as exc:
                        f2_exc.append(exc)

                th_f2 = threading.Thread(target=_f2_flush)
                th_f2.start()
                assert obs_paused.wait(timeout=10.0)

                # Enqueue fresh event observed at current time (02:00:00Z, age 0s) while paused!
                wr_f2.queue_runtime_event(
                    ident_f2,
                    "codex-app-server",
                    {**_event("r5-f2-fresh"), "observed_at": t0.isoformat()},
                )
                obs_resume.set()
                th_f2.join(timeout=10.0)
                assert not f2_exc
                ob_f2.latest_pending_observed_at = orig_latest_obs  # type: ignore[method-assign]

                # Both events MUST still be retained (age 0s < 3600s)!
                assert ob_f2.pending_count == 2
                assert not (f2_root / "quarantine-archive-v1.jsonl").exists()
                b_f2_q = ob_f2.runtime_binding(ident_f2.conversation_key)
                assert b_f2_q is not None and b_f2_q["quarantined"] is True
                assert b_f2_q["quarantined_at"] == t0.isoformat()

                # Retained through 3,599 seconds!
                clock_ref[0] = t0 + timedelta(seconds=3599)
                assert wr_f2.flush_pending_runtime_events() == 0
                assert ob_f2.pending_count == 2
                assert not (f2_root / "quarantine-archive-v1.jsonl").exists()

                # Expires at 3,600 seconds!
                clock_ref[0] = t0 + timedelta(seconds=3600)
                assert wr_f2.flush_pending_runtime_events() == 0
                assert ob_f2.pending_count == 0
                assert ob_f2.health()["status"] == "healthy"
                recs_f2 = [
                    json.loads(ln)
                    for ln in (f2_root / "quarantine-archive-v1.jsonl").read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                assert len(recs_f2) == 1
                assert recs_f2[0]["dropped_event_count"] == 2
            finally:
                wr_f2.shutdown()

            # --- R4-3: WorkerRuntime.prepare_runtime on empty queue with permanent 409 open conflict
            # MUST issue exactly 1 open request, return the permanent error, keep queue & binding empty,
            # and release the publisher lock! ---
            f3_root = tmp_path / f"r5-f3-{backend}"
            wr_f3 = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=f3_root,
            )
            assert wr_f3.runtime_event_outbox is not None and wr_f3.runtime_event_publisher is not None
            ident_prep_conflict = RuntimeConversationIdentity(
                conversation_key="codex:r5-prep-conflict",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r5-prep-conflict",
                provider_runtime_ref="ref-r5-prep-conflict",
                compat_session_id="sid-r5-f1",  # Existing owner -> real 409 RUNTIME_CONVERSATION_IDENTITY_CONFLICT!
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            _seed_session("sid-r5-prep-ok")
            ident_prep_ok = RuntimeConversationIdentity(
                conversation_key="codex:r5-prep-ok",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r5-prep-ok",
                provider_runtime_ref="ref-r5-prep-ok",
                compat_session_id="sid-r5-prep-ok",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            try:
                wr_f3.runtime_fabric_enabled = True
                wr_f3.runtime_fabric_settings = adv
                opens_before = bridge.open_count
                with pytest.raises(httpx.HTTPStatusError) as exc_info:
                    wr_f3.prepare_runtime(ident_prep_conflict)
                assert exc_info.value.response.status_code == 409
                assert bridge.open_count - opens_before == 1
                assert wr_f3.runtime_event_outbox.pending_count == 0
                assert wr_f3.runtime_event_outbox.runtime_binding(ident_prep_conflict.conversation_key) is None

                # Verify publisher lock was released by running prepare_runtime from another thread!
                ok_rtm_ids: list[str] = []

                def _other_thread_prep() -> None:
                    ok_rtm_ids.append(wr_f3.prepare_runtime(ident_prep_ok))

                th_ok = threading.Thread(target=_other_thread_prep)
                th_ok.start()
                th_ok.join(timeout=5.0)
                assert not th_ok.is_alive()
                assert len(ok_rtm_ids) == 1 and ok_rtm_ids[0].startswith("rtm_")
            finally:
                wr_f3.shutdown()
    finally:
        app.state.db_engine.dispose()


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_g23_r6_lost_terminal_ack_sibling_turn_slice_grace_and_atomic_identity_enqueue(
    tmp_path: Path,
    backend: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timedelta, timezone
    import threading
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from app.core.config import Settings
    from app.core.database import reset_database
    from app.factory import create_app
    from app.models import RuntimeEventRecord, RuntimeInstance
    from agenthub_worker.runtime import WorkerRuntime
    from conftest import bootstrap_owner, create_worker

    monkeypatch.setenv("AGENTHUB_OUTBOX_BACKEND", backend)
    t0 = datetime(2026, 12, 8, 2, 0, 0, tzinfo=timezone.utc)
    clock_ref = [t0]

    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / f'g23-r6-{backend}.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        runtime_fabric_enabled=True,
        runtime_fabric_shadow_enabled=False,
        file_transfer_dir=str(tmp_path / f"transfers-r6-{backend}"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as api_tc:
            bootstrap_owner(api_tc)
            w_info = create_worker(api_tc, f"w-g23-r6-{backend}")
            worker_id = w_info["worker"]["worker_id"]
            w_headers = {"Authorization": f"Bearer {w_info['worker_token']}"}
            hb = api_tc.post(
                f"/api/workers/{worker_id}/heartbeat",
                headers=w_headers,
                json={"status": "online", "capabilities": {"runtime_events_v1": True}},
            )
            assert hb.status_code == 200
            adv = hb.json()["runtime_fabric"]
            api_lock = threading.Lock()

            def _seed_session(sid: str) -> None:
                with api_lock:
                    r = api_tc.post(
                        "/api/internal/sessions/discovered",
                        headers=w_headers,
                        json={
                            "worker_id": worker_id,
                            "sessions": [
                                {
                                    "worker_id": worker_id,
                                    "session_id": sid,
                                    "backend": "codex",
                                    "workspace_root": "/tmp/ws",
                                    "project_name": "ws",
                                    "runtime_session_ref": sid,
                                }
                            ],
                        },
                    )
                assert r.status_code == 200, r.text

            class R6Bridge:
                def __init__(self) -> None:
                    self.drop_next_event_ids: set[str] = set()
                    self.submitted_events: list[dict[str, object]] = []
                    self.events_statuses: list[int] = []

                def heartbeat(self, _payload):
                    return {"runtime_fabric": adv}

                def open_runtime(self, payload, *, previous_lease_token=None):
                    hdrs = dict(w_headers)
                    if previous_lease_token:
                        hdrs["X-AgentHub-Runtime-Lease"] = previous_lease_token
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/open", headers=hdrs, json=payload)
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/open"),
                        )
                        raise httpx.HTTPStatusError("open error", request=resp.request, response=resp)
                    return r.json()

                def publish_runtime_events(self, payload, *, lease_token):
                    self.submitted_events.append(payload)
                    hdrs = {**w_headers, "X-AgentHub-Runtime-Lease": lease_token}
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/events", headers=hdrs, json=payload)
                    self.events_statuses.append(r.status_code)
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/events"),
                        )
                        raise httpx.HTTPStatusError("events error", request=resp.request, response=resp)
                    ev0 = payload["events"][0]["event_id"]
                    if ev0 in self.drop_next_event_ids:
                        self.drop_next_event_ids.discard(ev0)
                        resp = httpx.Response(503, request=httpx.Request("POST", "http://test/events"))
                        raise httpx.HTTPStatusError("dropped terminal ack", request=resp.request, response=resp)
                    return r.json()

            bridge = R6Bridge()

            # --- R5-1: Lost terminal response on `aa` (Gen 2, seq 1) -> queue next turn on `zz`
            # (both in-process and across restart) -> MUST reach Gen 3, seq 1 with 0 drops and 0 409s! ---
            for sub_mode in ("in_process", "restart"):
                sid_1 = f"sid-r6-f1-{sub_mode}"
                _seed_session(sid_1)
                ident_1 = RuntimeConversationIdentity(
                    conversation_key=f"codex:r6-f1-{sub_mode}",
                    provider="codex",
                    provider_scope_ref="default",
                    provider_conversation_ref=f"ref-r6-f1-{sub_mode}",
                    provider_runtime_ref=f"ref-r6-f1-{sub_mode}",
                    compat_session_id=sid_1,
                    adapter_name="codex-app-server",
                    adapter_version="1",
                )
                r1_root = tmp_path / f"r6-f1-{sub_mode}-{backend}"
                wr_1 = WorkerRuntime(
                    client=bridge,
                    worker_id=worker_id,
                    workspace_roots=[tmp_path],
                    discover_capabilities=lambda: {"codex": True},
                    discover_sessions=lambda _roots: [],
                    runtime_event_state_dir=r1_root,
                )
                assert wr_1.runtime_event_outbox is not None and wr_1.runtime_event_publisher is not None
                wr_1.runtime_event_publisher.clock = lambda: clock_ref[0]
                try:
                    wr_1.runtime_fabric_enabled = True
                    wr_1.runtime_fabric_settings = adv

                    # Complete Gen 1 so active turn is Gen 2
                    wr_1.queue_runtime_event(
                        ident_1,
                        "aa",
                        {**_event(f"g1-done-{sub_mode}"), "payload": {"execution": "succeeded"}},
                    )
                    assert wr_1.flush_pending_runtime_events() == 1

                    # Queue terminal event on `aa` (Gen 2, seq 1) -> API commits, response lost!
                    term_id = f"audit-done-{sub_mode}"
                    bridge.drop_next_event_ids.add(term_id)
                    wr_1.queue_runtime_event(
                        ident_1,
                        "aa",
                        {
                            **_event(term_id),
                            "provider_event_id": f"prov-{term_id}",
                            "payload": {"execution": "succeeded"},
                        },
                    )
                    assert wr_1.flush_pending_runtime_events() == 0
                    assert wr_1.runtime_event_outbox.pending_count == 1

                    # Queue next turn on sibling stream `zz` BEFORE retry!
                    next_id = f"audit-next-{sub_mode}"
                    wr_1.queue_runtime_event(
                        ident_1,
                        "zz",
                        {
                            **_event(next_id),
                            "provider_event_id": f"prov-{next_id}",
                            "observed_at": clock_ref[0].isoformat(),
                            "payload": {"execution": "running"},
                        },
                    )
                    assert wr_1.runtime_event_outbox.pending_count == 2
                finally:
                    if sub_mode == "restart":
                        wr_1.shutdown()

                target_wr = wr_1
                if sub_mode == "restart":
                    target_wr = WorkerRuntime(
                        client=bridge,
                        worker_id=worker_id,
                        workspace_roots=[tmp_path],
                        discover_capabilities=lambda: {"codex": True},
                        discover_sessions=lambda _roots: [],
                        runtime_event_state_dir=r1_root,
                    )
                    assert target_wr.runtime_event_publisher is not None
                    target_wr.runtime_event_publisher.clock = lambda: clock_ref[0]
                    target_wr.runtime_fabric_enabled = True
                    target_wr.runtime_fabric_settings = adv

                try:
                    statuses_idx = len(bridge.events_statuses)
                    assert target_wr.flush_pending_runtime_events() == 2
                    assert bridge.events_statuses[statuses_idx:] == [200, 200]
                    assert target_wr.runtime_event_outbox is not None
                    assert target_wr.runtime_event_outbox.pending_count == 0
                    assert not (r1_root / "quarantine-archive-v1.jsonl").exists()
                    b_after = target_wr.runtime_event_outbox.runtime_binding(ident_1.conversation_key)
                    assert b_after is not None and b_after["generation"] == 3
                finally:
                    target_wr.shutdown()

                with app.state.SessionLocal() as db:
                    row_next = db.scalar(
                        select(RuntimeEventRecord).where(
                            RuntimeEventRecord.provider_event_id == f"prov-audit-next-{sub_mode}"
                        )
                    )
                    assert row_next is not None
                    assert row_next.producer_seq == 1
                    rtm_next = db.scalar(
                        select(RuntimeInstance).where(RuntimeInstance.runtime_id == row_next.runtime_id)
                    )
                    assert rtm_next is not None and rtm_next.generation == 3

            # --- R5-2: Quarantine E1 at 02:00:00 -> enqueue E2 at 02:59:59 ->
            # at 03:00:00 ONLY E1 expires (count 1, qat 02:00:00); E2 survives reopen & 03:59:58,
            # and expires at 03:59:59 (count 1, qat 02:59:59) -> total [1, 1]! ---
            r2_root = tmp_path / f"r6-f2-{backend}"
            clock_ref[0] = t0
            wr_2 = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=r2_root,
            )
            assert wr_2.runtime_event_outbox is not None and wr_2.runtime_event_publisher is not None
            wr_2.runtime_event_publisher.clock = lambda: clock_ref[0]
            ident_2 = RuntimeConversationIdentity(
                conversation_key="codex:r6-f2",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r6-f2-collision",
                provider_runtime_ref="ref-r6-f2-collision",
                compat_session_id="sid-r6-f1-in_process",  # Existing owner -> real open 409!
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            try:
                wr_2.runtime_fabric_enabled = True
                wr_2.runtime_fabric_settings = adv
                wr_2.queue_runtime_event(
                    ident_2,
                    "s-one",
                    {**_event("r6-f2-ev1"), "observed_at": t0.isoformat()},
                )
                assert wr_2.flush_pending_runtime_events() == 0
                assert wr_2.runtime_event_outbox.pending_count == 1

                # At 02:59:59 (3,599s into quarantine), enqueue E2 with current observation time!
                t_late = t0 + timedelta(seconds=3599)
                clock_ref[0] = t_late
                wr_2.queue_runtime_event(
                    ident_2,
                    "s-two",
                    {**_event("r6-f2-ev2"), "observed_at": t_late.isoformat()},
                )
                assert wr_2.flush_pending_runtime_events() == 0
                assert wr_2.runtime_event_outbox.pending_count == 2

                # At 03:00:00 (1s later): E1 expires (1 drop), E2 MUST SURVIVE!
                clock_ref[0] = t0 + timedelta(seconds=3600)
                assert wr_2.flush_pending_runtime_events() == 0
                assert wr_2.runtime_event_outbox.pending_count == 1
                recs_mid = [
                    json.loads(ln)
                    for ln in (r2_root / "quarantine-archive-v1.jsonl").read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                assert len(recs_mid) == 1
                assert recs_mid[0]["dropped_event_count"] == 1
                assert recs_mid[0]["quarantined_at"] == t0.isoformat()
            finally:
                wr_2.shutdown()

            # Reopen between ticks and verify E2 survives through 03:59:58 and expires at 03:59:59!
            wr_2_re = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=r2_root,
            )
            assert wr_2_re.runtime_event_outbox is not None and wr_2_re.runtime_event_publisher is not None
            wr_2_re.runtime_event_publisher.clock = lambda: clock_ref[0]
            try:
                wr_2_re.runtime_fabric_enabled = True
                wr_2_re.runtime_fabric_settings = adv
                assert wr_2_re.runtime_event_outbox.pending_count == 1

                clock_ref[0] = t_late + timedelta(seconds=3599)  # 03:59:58
                assert wr_2_re.flush_pending_runtime_events() == 0
                assert wr_2_re.runtime_event_outbox.pending_count == 1

                clock_ref[0] = t_late + timedelta(seconds=3600)  # 03:59:59
                assert wr_2_re.flush_pending_runtime_events() == 0
                assert wr_2_re.runtime_event_outbox.pending_count == 0
                assert wr_2_re.runtime_event_outbox.health()["status"] == "healthy"

                recs_end = [
                    json.loads(ln)
                    for ln in (r2_root / "quarantine-archive-v1.jsonl").read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                assert [r["dropped_event_count"] for r in recs_end] == [1, 1]
                assert [r["quarantined_at"] for r in recs_end] == [t0.isoformat(), t_late.isoformat()]
            finally:
                wr_2_re.shutdown()

            # --- R5-3: Pause worker enqueue between identity persistence and event insertion while
            # concurrent worker tick purges expired row + identity -> reopen -> new row MUST stay
            # discoverable (`pending_identities` non-empty, no `missing_conversation_identity`) and deliver! ---
            _seed_session("sid-r6-f3")
            ident_3 = RuntimeConversationIdentity(
                conversation_key="codex:r6-f3",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r6-f3",
                provider_runtime_ref="ref-r6-f3",
                compat_session_id="sid-r6-f3",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            r3_root = tmp_path / f"r6-f3-{backend}"
            clock_ref[0] = t0
            wr_3 = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=r3_root,
            )
            assert wr_3.runtime_event_outbox is not None and wr_3.runtime_event_publisher is not None
            wr_3.runtime_event_publisher.clock = lambda: clock_ref[0]
            try:
                wr_3.runtime_fabric_enabled = True
                wr_3.runtime_fabric_settings = adv
                ob_3 = wr_3.runtime_event_outbox

                # Seed 1 expired quarantined row on `ident_3`
                wr_3.queue_runtime_event(
                    ident_3,
                    "codex-app-server",
                    {**_event("r6-f3-expired"), "observed_at": (t0 - timedelta(hours=2)).isoformat()},
                )
                ob_3.set_runtime_binding(
                    ident_3.conversation_key,
                    {
                        "runtime_id": "rtm-old-f3",
                        "generation": 1,
                        "lease_token": "old-lease-f3",
                        "provider_runtime_ref": ident_3.provider_runtime_ref,
                        "quarantined": True,
                        "quarantine_reason": "generation_continuity_unproven",
                        "quarantined_at": (t0 - timedelta(hours=2)).isoformat(),
                        "quarantined_entry_count": 1,
                    },
                )

                orig_set_ident = ob_3.set_conversation_identity
                ident_paused = threading.Event()
                ident_resume = threading.Event()
                arm_ident_pause = True

                def _hooked_set_ident(ident_arg: RuntimeConversationIdentity) -> None:
                    nonlocal arm_ident_pause
                    orig_set_ident(ident_arg)
                    if arm_ident_pause and ident_arg.conversation_key == ident_3.conversation_key:
                        arm_ident_pause = False
                        ident_paused.set()
                        assert ident_resume.wait(timeout=10.0)

                ob_3.set_conversation_identity = _hooked_set_ident  # type: ignore[method-assign]
                enq_exc: list[BaseException] = []

                def _bg_enqueue() -> None:
                    try:
                        wr_3.queue_runtime_event(
                            ident_3,
                            "codex-app-server",
                            {
                                **_event("r6-f3-live"),
                                "provider_event_id": "prov-r6-f3-live",
                                "observed_at": t0.isoformat(),
                                "payload": {"execution": "running"},
                            },
                        )
                    except BaseException as exc:
                        enq_exc.append(exc)

                th_enq = threading.Thread(target=_bg_enqueue)
                th_enq.start()
                assert ident_paused.wait(timeout=10.0)

                # Concurrent worker tick purges the expired row AND deletes the identity while enqueue is paused!
                assert wr_3.flush_pending_runtime_events() == 0
                assert ob_3.pending_count == 0

                # Resume enqueue -> MUST commit identity + event atomically!
                ident_resume.set()
                th_enq.join(timeout=10.0)
                assert not enq_exc
                ob_3.set_conversation_identity = orig_set_ident  # type: ignore[method-assign]
            finally:
                wr_3.shutdown()

            # Reopen and verify the accepted row is discoverable and delivered to the server ledger!
            wr_3_re = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=r3_root,
            )
            assert wr_3_re.runtime_event_outbox is not None and wr_3_re.runtime_event_publisher is not None
            wr_3_re.runtime_event_publisher.clock = lambda: clock_ref[0]
            try:
                wr_3_re.runtime_fabric_enabled = True
                wr_3_re.runtime_fabric_settings = adv
                assert wr_3_re.runtime_event_outbox.pending_count == 1
                assert len(wr_3_re.runtime_event_outbox.pending_identities()) == 1
                assert wr_3_re.runtime_event_outbox.health()["reason"] != "missing_conversation_identity"
                assert wr_3_re.flush_pending_runtime_events() == 1
                assert wr_3_re.runtime_event_outbox.pending_count == 0
                assert wr_3_re.runtime_event_outbox.health()["status"] == "healthy"
            finally:
                wr_3_re.shutdown()

            with app.state.SessionLocal() as db:
                row_f3 = db.scalar(
                    select(RuntimeEventRecord).where(
                        RuntimeEventRecord.provider_event_id == "prov-r6-f3-live"
                    )
                )
                assert row_f3 is not None
    finally:
        app.state.db_engine.dispose()


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_g23_r7_sibling_ack_before_terminal_ack_near_full_withhold_and_missing_obs_reanchor(
    tmp_path: Path,
    backend: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timedelta, timezone
    import threading
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from app.core.config import Settings
    from app.core.database import reset_database
    from app.factory import create_app
    from app.models import RuntimeEventRecord, RuntimeInstance
    from agenthub_worker.runtime import WorkerRuntime
    from conftest import bootstrap_owner, create_worker

    monkeypatch.setenv("AGENTHUB_OUTBOX_BACKEND", backend)
    t0 = datetime(2026, 12, 8, 2, 0, 0, tzinfo=timezone.utc)
    clock_ref = [t0]

    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / f'g23-r7-{backend}.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        runtime_fabric_enabled=True,
        runtime_fabric_shadow_enabled=False,
        file_transfer_dir=str(tmp_path / f"transfers-r7-{backend}"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as api_tc:
            bootstrap_owner(api_tc)
            w_info = create_worker(api_tc, f"w-g23-r7-{backend}")
            worker_id = w_info["worker"]["worker_id"]
            w_headers = {"Authorization": f"Bearer {w_info['worker_token']}"}
            hb = api_tc.post(
                f"/api/workers/{worker_id}/heartbeat",
                headers=w_headers,
                json={"status": "online", "capabilities": {"runtime_events_v1": True}},
            )
            assert hb.status_code == 200
            adv = hb.json()["runtime_fabric"]
            api_lock = threading.Lock()

            def _seed_session(sid: str) -> None:
                with api_lock:
                    r = api_tc.post(
                        "/api/internal/sessions/discovered",
                        headers=w_headers,
                        json={
                            "worker_id": worker_id,
                            "sessions": [
                                {
                                    "worker_id": worker_id,
                                    "session_id": sid,
                                    "backend": "codex",
                                    "workspace_root": "/tmp/ws",
                                    "project_name": "ws",
                                    "runtime_session_ref": sid,
                                }
                            ],
                        },
                    )
                assert r.status_code == 200, r.text

            class R7Bridge:
                def __init__(self) -> None:
                    self.drop_next_event_ids: set[str] = set()
                    self.hold_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
                    self.events_statuses: list[int] = []
                    self.publish_calls: list[dict[str, object]] = []

                def heartbeat(self, _payload):
                    return {"runtime_fabric": adv}

                def open_runtime(self, payload, *, previous_lease_token=None):
                    hdrs = dict(w_headers)
                    if previous_lease_token:
                        hdrs["X-AgentHub-Runtime-Lease"] = previous_lease_token
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/open", headers=hdrs, json=payload)
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/open"),
                        )
                        raise httpx.HTTPStatusError("open error", request=resp.request, response=resp)
                    return r.json()

                def publish_runtime_events(self, payload, *, lease_token):
                    self.publish_calls.append(payload)
                    hdrs = {**w_headers, "X-AgentHub-Runtime-Lease": lease_token}
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/events", headers=hdrs, json=payload)
                    self.events_statuses.append(r.status_code)
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/events"),
                        )
                        raise httpx.HTTPStatusError("events error", request=resp.request, response=resp)
                    ev0 = str(payload["events"][0]["event_id"])
                    gate = self.hold_gates.get(ev0)
                    if gate is not None and not gate[1].is_set():
                        accepted_ev, release_ev = gate
                        accepted_ev.set()
                        assert release_ev.wait(timeout=10.0)
                    if ev0 in self.drop_next_event_ids:
                        self.drop_next_event_ids.discard(ev0)
                        resp = httpx.Response(503, request=httpx.Request("POST", "http://test/events"))
                        raise httpx.HTTPStatusError("dropped ack", request=resp.request, response=resp)
                    return r.json()

            bridge = R7Bridge()

            # --- R6-1: Sibling ACK (`zz` old) arrives AFTER terminal preparation (`aa`) and BEFORE terminal ACK ---
            _seed_session("sid-r7-f1")
            ident_1 = RuntimeConversationIdentity(
                conversation_key="codex:r7-f1",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r7-f1",
                provider_runtime_ref="ref-r7-f1",
                compat_session_id="sid-r7-f1",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            r1_root = tmp_path / f"r7-f1-{backend}"
            wr_1 = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=r1_root,
            )
            assert wr_1.runtime_event_outbox is not None and wr_1.runtime_event_publisher is not None
            wr_1.runtime_event_publisher.clock = lambda: clock_ref[0]
            try:
                wr_1.runtime_fabric_enabled = True
                wr_1.runtime_fabric_settings = adv

                # Complete Gen 1 so active turn is Gen 2
                wr_1.queue_runtime_event(
                    ident_1,
                    "aa",
                    {**_event("r7-f1-g1-done"), "payload": {"execution": "succeeded"}},
                )
                assert wr_1.flush_pending_runtime_events() == 1

                zz_acc, zz_rel = threading.Event(), threading.Event()
                aa_acc, aa_rel = threading.Event(), threading.Event()
                bridge.hold_gates["r7-f1-zz-old"] = (zz_acc, zz_rel)
                bridge.hold_gates["r7-f1-aa-term"] = (aa_acc, aa_rel)

                wr_1.queue_runtime_event(
                    ident_1,
                    "zz",
                    {
                        **_event("r7-f1-zz-old"),
                        "provider_event_id": "prov-r7-f1-zz-old",
                        "payload": {"execution": "running"},
                    },
                )
                f1_errs: list[BaseException] = []

                def _flush_worker_1() -> None:
                    try:
                        wr_1.flush_runtime_events(ident_1)
                    except BaseException as exc:
                        f1_errs.append(exc)

                th_zz = threading.Thread(target=_flush_worker_1)
                th_zz.start()
                assert zz_acc.wait(timeout=10.0)

                # Queue terminal event on `aa` while `zz` old response is held -> second flush withholds `aa`
                # until `zz` old is confirmed delivered!
                wr_1.queue_runtime_event(
                    ident_1,
                    "aa",
                    {
                        **_event("r7-f1-aa-term"),
                        "provider_event_id": "prov-r7-f1-aa-term",
                        "payload": {"execution": "succeeded"},
                    },
                )
                assert wr_1.flush_runtime_events(ident_1) == 0
                assert not aa_acc.is_set()

                # Also verify direct outbox decrement of frozen retiring_stream_counts on older sibling ACK
                ob_direct = RuntimeEventOutbox(tmp_path / f"r7-f1-direct-{backend}", backend=backend)
                ob_direct.enqueue("ck-dir", "zz", _event("dir-zz"))
                ob_direct.enqueue("ck-dir", "aa", {**_event("dir-aa"), "payload": {"execution": "succeeded"}})
                ob_direct.prepare_batch("ck-dir", "zz", max_events=1, max_bytes=4096)
                ob_direct.prepare_batch("ck-dir", "aa", max_events=1, max_bytes=4096)
                ob_direct.set_runtime_binding(
                    "ck-dir",
                    {
                        "runtime_id": "rtm-dir",
                        "generation": 2,
                        "lease_token": "lt-dir",
                        "provider_runtime_ref": "ref-dir",
                        "producer_epoch": ob_direct.producer_epoch,
                        "terminal_batch_prepared": True,
                        "inflight_stream_counts": {"zz": 1, "aa": 1},
                        "retiring_stream_counts": {"zz": 1, "aa": 1},
                    },
                )
                ob_direct.enqueue("ck-dir", "zz", _event("dir-zz-2"))
                assert ob_direct.acknowledge("ck-dir", "zz", ob_direct.producer_epoch, acked_through=1)
                b_dir = ob_direct.runtime_binding("ck-dir")
                assert b_dir is not None
                assert b_dir.get("inflight_stream_counts") == {"aa": 1}
                assert b_dir.get("retiring_stream_counts") == {"aa": 1}
                ob_direct.close()

                # Queue the NEW `zz` turn while `zz` old is still held, then release `zz` old and `aa`!
                wr_1.queue_runtime_event(
                    ident_1,
                    "zz",
                    {
                        **_event("r7-f1-zz-new"),
                        "provider_event_id": "prov-r7-f1-zz-new",
                        "payload": {"execution": "running"},
                    },
                )
                statuses_start = len(bridge.events_statuses)
                aa_rel.set()
                zz_rel.set()
                th_zz.join(timeout=10.0)
                assert not f1_errs
                if wr_1.runtime_event_outbox.pending_count > 0:
                    wr_1.flush_pending_runtime_events()

                assert wr_1.runtime_event_outbox.pending_count == 0
                assert wr_1.runtime_event_outbox.health()["status"] == "healthy"
                assert 409 not in bridge.events_statuses[statuses_start:]
                assert not (r1_root / "quarantine-archive-v1.jsonl").exists()
            finally:
                wr_1.shutdown()

            with app.state.SessionLocal() as db:
                r_old = db.scalar(
                    select(RuntimeEventRecord).where(
                        RuntimeEventRecord.provider_event_id == "prov-r7-f1-zz-old"
                    )
                )
                r_term = db.scalar(
                    select(RuntimeEventRecord).where(
                        RuntimeEventRecord.provider_event_id == "prov-r7-f1-aa-term"
                    )
                )
                r_new = db.scalar(
                    select(RuntimeEventRecord).where(
                        RuntimeEventRecord.provider_event_id == "prov-r7-f1-zz-new"
                    )
                )
                assert r_old is not None and r_term is not None and r_new is not None
                inst_old = db.get(RuntimeInstance, r_old.runtime_id)
                inst_term = db.get(RuntimeInstance, r_term.runtime_id)
                inst_new = db.get(RuntimeInstance, r_new.runtime_id)
                assert inst_old is not None and inst_old.generation == 2 and r_old.producer_seq == 1
                assert inst_term is not None and inst_term.generation == 2 and r_term.producer_seq == 1
                assert inst_new is not None and inst_new.generation == 3 and r_new.producer_seq == 1

            # --- R6-2: Near-full 4,096B outbox withholds terminal batch until assignments + generation boundary
            # commit together; pressure relief allows lost-terminal replay + next turn on `aa` in Generation 3 ---
            _seed_session("sid-r7-f2-a")
            _seed_session("sid-r7-f2-b")
            ident_2a = RuntimeConversationIdentity(
                conversation_key="codex:r7-f2-a",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r7-f2-a",
                provider_runtime_ref="ref-r7-f2-a",
                compat_session_id="sid-r7-f2-a",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            ident_2b = RuntimeConversationIdentity(
                conversation_key="codex:r7-f2-b",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r7-f2-b",
                provider_runtime_ref="ref-r7-f2-b",
                compat_session_id="sid-r7-f2-b",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            r2_root = tmp_path / f"r7-f2-{backend}"
            wr_2 = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=r2_root,
                runtime_outbox_bounds={
                    "max_events": 32,
                    "max_disk_bytes": 4096,
                    "max_event_bytes": 4096,
                },
            )
            assert wr_2.runtime_event_outbox is not None and wr_2.runtime_event_publisher is not None
            wr_2.runtime_event_publisher.clock = lambda: clock_ref[0]
            try:
                wr_2.runtime_fabric_enabled = True
                wr_2.runtime_fabric_settings = adv
                ob_2 = wr_2.runtime_event_outbox

                # Complete Gen 1 on ident_2a so active turn is Gen 2
                wr_2.queue_runtime_event(
                    ident_2a,
                    "aa",
                    {**_event("r7-f2-g1-done"), "payload": {"execution": "succeeded"}},
                )
                assert wr_2.flush_pending_runtime_events() == 1

                # Open Gen 2 on ident_2a, and put an already-accepted lost-ACK batch on ident_2b
                wr_2.prepare_runtime(ident_2a)
                bridge.drop_next_event_ids.add("r7-f2-b-hold")
                wr_2.queue_runtime_event(
                    ident_2b,
                    "main",
                    {
                        "event_id": "r7-f2-b-hold",
                        "provider_event_id": "prov-r7-f2-b-hold",
                        "event_type": "timeline.item",
                        "source": "provider_structured",
                        "payload_schema": "timeline.item.v1",
                        "observed_at": clock_ref[0].isoformat(),
                        "payload": {
                            "provider_item_id": "item-r7-f2-b",
                            "provider_revision": 0,
                            "text": "b" * 700,
                        },
                    },
                )
                with pytest.raises(httpx.HTTPStatusError):
                    wr_2.flush_runtime_events(ident_2b)
                assert "r7-f2-b-hold" not in bridge.drop_next_event_ids

                # Queue 2 events on `zz` of ident_2a (timeline item + terminal execution event) sized so
                # assignment-only would have been ~4,076B (`<= 4,096B`), while assignment + generation boundary > 4,096B!
                base_tl = {
                    "event_id": "r7-f2-zz-tl",
                    "provider_event_id": "prov-r7-f2-zz-tl",
                    "event_type": "timeline.item",
                    "source": "provider_structured",
                    "payload_schema": "timeline.item.v1",
                    "observed_at": clock_ref[0].isoformat(),
                    "payload": {
                        "provider_item_id": "item-r7-f2",
                        "provider_revision": 0,
                        "text": "",
                    },
                }
                base_term = {
                    **_event("r7-f2-zz-term"),
                    "provider_event_id": "prov-r7-f2-zz-term",
                    "payload": {"execution": "succeeded"},
                }
                cur_used = ob_2.health()["persisted_bytes"]
                target_after_enqueue = 4070 if backend == "sqlite" else 3968
                both_overhead = (
                    len(json.dumps(base_tl, sort_keys=True, separators=(",", ":")).encode("utf-8"))
                    + len(json.dumps(base_term, sort_keys=True, separators=(",", ":")).encode("utf-8"))
                    + 2 * (len(ident_2a.conversation_key.encode("utf-8")) + len(b"zz") + 62)
                )
                pad_len = max(1, target_after_enqueue - cur_used - both_overhead)
                base_tl["payload"]["text"] = "p" * pad_len
                wr_2.queue_runtime_event(ident_2a, "zz", base_tl)
                wr_2.queue_runtime_event(ident_2a, "zz", base_term)
                assert ob_2.health()["persisted_bytes"] <= 4096

                # Step 2a: Direct flush of ident_2a BEFORE pressure relief MUST withhold submission (RuntimeOutboxFull)
                # and send ZERO publish_runtime_events requests for ident_2a!
                bridge.drop_next_event_ids.add("r7-f2-zz-tl")
                pub_before = len(bridge.publish_calls)
                with pytest.raises(RuntimeOutboxFull):
                    wr_2.flush_runtime_events(ident_2a)
                assert len(bridge.publish_calls) == pub_before
                assert "r7-f2-zz-tl" in bridge.drop_next_event_ids
                assert ob_2.health()["status"] == "degraded"

                # Step 2b: Single `flush_pending_runtime_events()` relieves pressure via ident_2b's duplicate ACK
                # even though ident_2a sorts BEFORE ident_2b, then retries ident_2a in the same tick and commits
                # `terminal_batch_prepared` + `retiring_stream_counts` BEFORE hitting the lost terminal response!
                statuses_f2 = len(bridge.events_statuses)
                flushed_relief = wr_2.flush_pending_runtime_events()
                assert flushed_relief == 1  # ident_2b's duplicate ACK succeeded; ident_2a's response was lost
                assert "r7-f2-zz-tl" not in bridge.drop_next_event_ids
                b_after_loss = ob_2.runtime_binding(ident_2a.conversation_key)
                assert b_after_loss is not None
                assert b_after_loss.get("terminal_batch_prepared") is True
                assert b_after_loss.get("retiring_stream_counts") == {"zz": 2}

                # Step 2c: Queue next turn on `aa` (`aa` sorts before `zz`!) and flush -> Gen 3, seq 1!
                wr_2.queue_runtime_event(
                    ident_2a,
                    "aa",
                    {
                        **_event("r7-f2-aa-next"),
                        "provider_event_id": "prov-r7-f2-aa-next",
                        "payload": {"execution": "running"},
                    },
                )
                assert wr_2.flush_pending_runtime_events() == 3
                assert ob_2.pending_count == 0
                assert ob_2.health()["status"] == "healthy"
                assert ob_2.health()["reason"] is None
                assert 409 not in bridge.events_statuses[statuses_f2:]
                assert not (r2_root / "quarantine-archive-v1.jsonl").exists()
            finally:
                wr_2.shutdown()

            with app.state.SessionLocal() as db:
                r_tl = db.scalar(
                    select(RuntimeEventRecord).where(
                        RuntimeEventRecord.provider_event_id == "prov-r7-f2-zz-tl"
                    )
                )
                r_tm = db.scalar(
                    select(RuntimeEventRecord).where(
                        RuntimeEventRecord.provider_event_id == "prov-r7-f2-zz-term"
                    )
                )
                r_nx = db.scalar(
                    select(RuntimeEventRecord).where(
                        RuntimeEventRecord.provider_event_id == "prov-r7-f2-aa-next"
                    )
                )
                assert r_tl is not None and r_tm is not None and r_nx is not None
                i_tl = db.get(RuntimeInstance, r_tl.runtime_id)
                i_tm = db.get(RuntimeInstance, r_tm.runtime_id)
                i_nx = db.get(RuntimeInstance, r_nx.runtime_id)
                assert i_tl is not None and i_tl.generation == 2 and r_tl.producer_seq == 1
                assert i_tm is not None and i_tm.generation == 2 and r_tm.producer_seq == 2
                assert i_nx is not None and i_nx.generation == 3 and r_nx.producer_seq == 1

            # --- R6-3: Accepted row without `observed_at` re-anchors to effective UTC clock across reopen ---
            _seed_session("sid-r7-f3-other")
            seed_ident_3 = RuntimeConversationIdentity(
                conversation_key="codex:r7-f3-seed",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="existing-ref-r7-f3",
                provider_runtime_ref="existing-ref-r7-f3",
                compat_session_id="sid-r7-f3-other",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            ident_3 = RuntimeConversationIdentity(
                conversation_key="codex:r7-f3-conflict",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="conflicting-ref-r7-f3",
                provider_runtime_ref="conflicting-ref-r7-f3",
                compat_session_id="sid-r7-f3-other",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            r3_root = tmp_path / f"r7-f3-{backend}"
            clock_ref[0] = t0  # 02:00:00 UTC
            wr_3 = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=r3_root,
            )
            assert wr_3.runtime_event_outbox is not None and wr_3.runtime_event_publisher is not None
            wr_3.runtime_event_publisher.clock = lambda: clock_ref[0]
            try:
                wr_3.runtime_fabric_enabled = True
                wr_3.runtime_fabric_settings = adv
                wr_3.prepare_runtime(seed_ident_3)

                wr_3.queue_runtime_event(
                    ident_3,
                    "codex-app-server",
                    {**_event("r7-f3-e1"), "observed_at": t0.isoformat()},
                )
                assert wr_3.flush_pending_runtime_events() == 0
                b_q1 = wr_3.runtime_event_outbox.runtime_binding(ident_3.conversation_key)
                assert b_q1 is not None and b_q1.get("quarantined") is True
                assert b_q1.get("quarantined_at") == t0.isoformat()

                # At 02:59:59 UTC, accept a second event WITHOUT `observed_at`!
                clock_ref[0] = t0 + timedelta(seconds=3599)
                ev_no_obs = _event("r7-f3-e2-no-obs")
                ev_no_obs.pop("observed_at", None)
                assert "observed_at" not in ev_no_obs
                wr_3.queue_runtime_event(ident_3, "codex-app-server", ev_no_obs)
                assert wr_3.runtime_event_outbox.pending_count == 2

                # At 03:00:00 UTC, first row expires -> 1 drop archived, remaining row anchored to 03:00:00 UTC!
                anchor_t = t0 + timedelta(seconds=3600)
                clock_ref[0] = anchor_t
                assert wr_3.flush_pending_runtime_events() == 0
                assert wr_3.runtime_event_outbox.pending_count == 1
                b_q2 = wr_3.runtime_event_outbox.runtime_binding(ident_3.conversation_key)
                assert b_q2 is not None
                assert b_q2.get("quarantined_entry_count") == 1
                assert b_q2.get("quarantined_at") == anchor_t.isoformat()
            finally:
                wr_3.shutdown()

            # Reopen and verify retention at 3,599s (03:59:59 UTC) and expiry at 3,600s (04:00:00 UTC)!
            wr_3_re = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=r3_root,
            )
            assert wr_3_re.runtime_event_outbox is not None and wr_3_re.runtime_event_publisher is not None
            wr_3_re.runtime_event_publisher.clock = lambda: clock_ref[0]
            try:
                wr_3_re.runtime_fabric_enabled = True
                wr_3_re.runtime_fabric_settings = adv

                clock_ref[0] = anchor_t + timedelta(seconds=3599)
                assert wr_3_re.flush_pending_runtime_events() == 0
                assert wr_3_re.runtime_event_outbox.pending_count == 1
                assert wr_3_re.runtime_event_outbox.health()["status"] == "degraded"
                arch_3599 = [
                    json.loads(ln)
                    for ln in (r3_root / "quarantine-archive-v1.jsonl").read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                assert [rec["dropped_event_count"] for rec in arch_3599] == [1]

                clock_ref[0] = anchor_t + timedelta(seconds=3600)
                assert wr_3_re.flush_pending_runtime_events() == 0
                assert wr_3_re.runtime_event_outbox.pending_count == 0
                assert wr_3_re.runtime_event_outbox.runtime_binding(ident_3.conversation_key) is None
                assert wr_3_re.runtime_event_outbox.health()["status"] == "healthy"
                arch_3600 = [
                    json.loads(ln)
                    for ln in (r3_root / "quarantine-archive-v1.jsonl").read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                assert [rec["dropped_event_count"] for rec in arch_3600] == [1, 1]
            finally:
                wr_3_re.shutdown()
    finally:
        app.state.db_engine.dispose()


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_g23_r8_unresolved_sibling_timeout_bounded_same_tick_retry_and_sticky_enqueue_bound(
    tmp_path: Path,
    backend: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timedelta, timezone
    import threading
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from app.core.config import Settings
    from app.core.database import reset_database
    from app.factory import create_app
    from app.models import RuntimeEventRecord, RuntimeInstance
    from agenthub_worker.runtime import WorkerRuntime
    from conftest import bootstrap_owner, create_worker

    monkeypatch.setenv("AGENTHUB_OUTBOX_BACKEND", backend)
    t0 = datetime(2026, 12, 8, 5, 0, 0, tzinfo=timezone.utc)
    clock_ref = [t0]

    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / f'g23-r8-{backend}.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        runtime_fabric_enabled=True,
        runtime_fabric_shadow_enabled=False,
        file_transfer_dir=str(tmp_path / f"transfers-r8-{backend}"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as api_tc:
            bootstrap_owner(api_tc)
            w_info = create_worker(api_tc, f"w-g23-r8-{backend}")
            worker_id = w_info["worker"]["worker_id"]
            w_headers = {"Authorization": f"Bearer {w_info['worker_token']}"}
            hb = api_tc.post(
                f"/api/workers/{worker_id}/heartbeat",
                headers=w_headers,
                json={"status": "online", "capabilities": {"runtime_events_v1": True}},
            )
            assert hb.status_code == 200
            adv = hb.json()["runtime_fabric"]
            api_lock = threading.Lock()

            def _seed_session(sid: str) -> None:
                with api_lock:
                    r = api_tc.post(
                        "/api/internal/sessions/discovered",
                        headers=w_headers,
                        json={
                            "worker_id": worker_id,
                            "sessions": [
                                {
                                    "worker_id": worker_id,
                                    "session_id": sid,
                                    "backend": "codex",
                                    "workspace_root": "/tmp/ws",
                                    "project_name": "ws",
                                    "runtime_session_ref": sid,
                                }
                            ],
                        },
                    )
                assert r.status_code == 200, r.text

            class R8Bridge:
                def __init__(self) -> None:
                    self.timeout_before_commit_ids: set[str] = set()
                    self.timeout_after_commit_ids: set[str] = set()
                    self.hold_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
                    self.events_statuses: list[int] = []
                    self.on_ack_hooks: dict[str, Any] = {}

                def heartbeat(self, _payload):
                    return {"runtime_fabric": adv}

                def open_runtime(self, payload, *, previous_lease_token=None):
                    hdrs = dict(w_headers)
                    if previous_lease_token:
                        hdrs["X-AgentHub-Runtime-Lease"] = previous_lease_token
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/open", headers=hdrs, json=payload)
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/open"),
                        )
                        raise httpx.HTTPStatusError("open error", request=resp.request, response=resp)
                    return r.json()

                def publish_runtime_events(self, payload, *, lease_token):
                    ev0 = str(payload["events"][0]["event_id"])
                    if ev0 in self.timeout_before_commit_ids:
                        self.timeout_before_commit_ids.discard(ev0)
                        raise httpx.ReadTimeout("simulated pre-commit timeout")
                    hdrs = {**w_headers, "X-AgentHub-Runtime-Lease": lease_token}
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/events", headers=hdrs, json=payload)
                    self.events_statuses.append(r.status_code)
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/events"),
                        )
                        raise httpx.HTTPStatusError("events error", request=resp.request, response=resp)
                    gate = self.hold_gates.get(ev0)
                    if gate is not None and not gate[1].is_set():
                        accepted_ev, release_ev = gate
                        accepted_ev.set()
                        assert release_ev.wait(timeout=10.0)
                    if ev0 in self.timeout_after_commit_ids:
                        self.timeout_after_commit_ids.discard(ev0)
                        raise httpx.ReadTimeout("simulated post-commit timeout")
                    hook = self.on_ack_hooks.get(ev0)
                    if callable(hook):
                        hook()
                    return r.json()

            bridge = R8Bridge()

            # --- R7-1: Older prepared sibling timeouts on BOTH sides of server commit + dropped/inflight terminal ---
            for sub_case in (
                "pre_commit_drop_term",
                "pre_commit_inflight_term",
                "post_commit_drop_term",
            ):
                sid_1 = f"sid-r8-f1-{sub_case}"
                _seed_session(sid_1)
                ident_1 = RuntimeConversationIdentity(
                    conversation_key=f"codex:r8-f1-{sub_case}",
                    provider="codex",
                    provider_scope_ref="default",
                    provider_conversation_ref=f"ref-r8-f1-{sub_case}",
                    provider_runtime_ref=f"ref-r8-f1-{sub_case}",
                    compat_session_id=sid_1,
                    adapter_name="codex-app-server",
                    adapter_version="1",
                )
                r1_root = tmp_path / f"r8-f1-{sub_case}-{backend}"
                wr_1 = WorkerRuntime(
                    client=bridge,
                    worker_id=worker_id,
                    workspace_roots=[tmp_path],
                    discover_capabilities=lambda: {"codex": True},
                    discover_sessions=lambda _roots: [],
                    runtime_event_state_dir=r1_root,
                )
                assert wr_1.runtime_event_outbox is not None and wr_1.runtime_event_publisher is not None
                wr_1.runtime_event_publisher.clock = lambda: clock_ref[0]
                old_id = f"r8-zz-old-{sub_case}"
                term_id = f"r8-aa-term-{sub_case}"
                next_id = f"r8-zz-next-{sub_case}"
                try:
                    wr_1.runtime_fabric_enabled = True
                    wr_1.runtime_fabric_settings = adv

                    # Complete Gen 1 so active turn is Gen 2
                    wr_1.queue_runtime_event(
                        ident_1,
                        "aa",
                        {**_event(f"r8-g1-done-{sub_case}"), "payload": {"execution": "succeeded"}},
                    )
                    assert wr_1.flush_pending_runtime_events() == 1

                    # Step 1: Prepare & attempt older `zz` event; inject timeout before or after commit
                    if sub_case.startswith("pre_commit"):
                        bridge.timeout_before_commit_ids.add(old_id)
                    else:
                        bridge.timeout_after_commit_ids.add(old_id)

                    wr_1.queue_runtime_event(
                        ident_1,
                        "zz",
                        {
                            **_event(old_id),
                            "provider_event_id": f"prov-{old_id}",
                            "payload": {"execution": "running"},
                        },
                    )
                    statuses_idx = len(bridge.events_statuses)
                    assert wr_1.flush_pending_runtime_events() == 0
                    assert wr_1.runtime_event_outbox.pending_count == 1

                    # Step 2: Queue terminal event on `aa`!
                    wr_1.queue_runtime_event(
                        ident_1,
                        "aa",
                        {
                            **_event(term_id),
                            "provider_event_id": f"prov-{term_id}",
                            "payload": {"execution": "succeeded"},
                        },
                    )
                    if sub_case.endswith("drop_term"):
                        bridge.timeout_after_commit_ids.add(term_id)
                        # Resolves `zz` old FIRST (deleted from outbox), then commits `aa` terminal and drops its response!
                        assert wr_1.flush_pending_runtime_events() == 1
                        assert wr_1.runtime_event_outbox.pending_count == 1
                        assert wr_1.runtime_event_outbox.pending_streams() == [
                            (ident_1.conversation_key, "aa")
                        ]
                        wr_1.queue_runtime_event(
                            ident_1,
                            "zz",
                            {
                                **_event(next_id),
                                "provider_event_id": f"prov-{next_id}",
                                "payload": {"execution": "running"},
                            },
                        )
                        assert wr_1.flush_pending_runtime_events() == 2
                    else:
                        t_acc, t_rel = threading.Event(), threading.Event()
                        bridge.hold_gates[term_id] = (t_acc, t_rel)
                        th_errs: list[BaseException] = []

                        def _run_f1_tick() -> None:
                            try:
                                wr_1.flush_pending_runtime_events()
                            except BaseException as exc:
                                th_errs.append(exc)

                        th_f1 = threading.Thread(target=_run_f1_tick)
                        th_f1.start()
                        assert t_acc.wait(timeout=10.0)
                        wr_1.queue_runtime_event(
                            ident_1,
                            "zz",
                            {
                                **_event(next_id),
                                "provider_event_id": f"prov-{next_id}",
                                "payload": {"execution": "running"},
                            },
                        )
                        t_rel.set()
                        th_f1.join(timeout=10.0)
                        assert not th_errs
                        if wr_1.runtime_event_outbox.pending_count > 0:
                            wr_1.flush_pending_runtime_events()

                    assert wr_1.runtime_event_outbox.pending_count == 0
                    assert wr_1.runtime_event_outbox.health()["status"] == "healthy"
                    assert 409 not in bridge.events_statuses[statuses_idx:]
                    assert not (r1_root / "quarantine-archive-v1.jsonl").exists()
                finally:
                    wr_1.shutdown()

                # Verify reopen + server ledger: old & term in Gen 2 seq 1, next in Gen 3 seq 1!
                ob_re = RuntimeEventOutbox(r1_root, backend=backend)
                assert ob_re.pending_count == 0
                assert ob_re.health()["status"] == "healthy"
                ob_re.close()

                with app.state.SessionLocal() as db:
                    ro = db.scalar(
                        select(RuntimeEventRecord).where(
                            RuntimeEventRecord.provider_event_id == f"prov-{old_id}"
                        )
                    )
                    rt = db.scalar(
                        select(RuntimeEventRecord).where(
                            RuntimeEventRecord.provider_event_id == f"prov-{term_id}"
                        )
                    )
                    rn = db.scalar(
                        select(RuntimeEventRecord).where(
                            RuntimeEventRecord.provider_event_id == f"prov-{next_id}"
                        )
                    )
                    assert ro is not None and rt is not None and rn is not None
                    io = db.get(RuntimeInstance, ro.runtime_id)
                    it = db.get(RuntimeInstance, rt.runtime_id)
                    inext = db.get(RuntimeInstance, rn.runtime_id)
                    assert io is not None and io.generation == 2 and ro.producer_seq == 1
                    assert it is not None and it.generation == 2 and rt.producer_seq == 1
                    assert inext is not None and inext.generation == 3 and rn.producer_seq == 1

            # --- R7-2: Bounded per-tick relief retry under sustained arrivals on Conversation B ---
            _seed_session("sid-r8-f2-a")
            _seed_session("sid-r8-f2-b")
            ident_2a = RuntimeConversationIdentity(
                conversation_key="codex:r8-f2-a",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r8-f2-a",
                provider_runtime_ref="ref-r8-f2-a",
                compat_session_id="sid-r8-f2-a",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            ident_2b = RuntimeConversationIdentity(
                conversation_key="codex:r8-f2-b",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r8-f2-b",
                provider_runtime_ref="ref-r8-f2-b",
                compat_session_id="sid-r8-f2-b",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            r2_root = tmp_path / f"r8-f2-{backend}"
            wr_2 = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=r2_root,
                runtime_outbox_bounds={
                    "max_events": 32,
                    "max_disk_bytes": 4096,
                    "max_event_bytes": 4096,
                },
            )
            assert wr_2.runtime_event_outbox is not None and wr_2.runtime_event_publisher is not None
            wr_2.runtime_event_publisher.clock = lambda: clock_ref[0]
            try:
                wr_2.runtime_fabric_enabled = True
                wr_2.runtime_fabric_settings = adv
                ob_2 = wr_2.runtime_event_outbox

                wr_2.prepare_runtime(ident_2a)
                wr_2.prepare_runtime(ident_2b)

                def _make_b_ev(idx: int) -> dict[str, Any]:
                    return {
                        "event_id": f"r8-b-ev-{idx}",
                        "provider_event_id": f"prov-r8-b-ev-{idx}",
                        "event_type": "timeline.item",
                        "source": "provider_structured",
                        "payload_schema": "timeline.item.v1",
                        "observed_at": clock_ref[0].isoformat(),
                        "payload": {
                            "provider_item_id": f"item-r8-b-{idx}",
                            "provider_revision": 0,
                            "text": "b" * 200,
                        },
                    }

                wr_2.queue_runtime_event(ident_2b, "b-0", _make_b_ev(0))

                base_tl_a = {
                    "event_id": "r8-a-tl",
                    "provider_event_id": "prov-r8-a-tl",
                    "event_type": "timeline.item",
                    "source": "provider_structured",
                    "payload_schema": "timeline.item.v1",
                    "observed_at": clock_ref[0].isoformat(),
                    "payload": {"provider_item_id": "item-r8-a", "provider_revision": 0, "text": ""},
                }
                base_tm_a = {
                    **_event("r8-a-term"),
                    "provider_event_id": "prov-r8-a-term",
                    "payload": {"execution": "succeeded"},
                }
                cur_used = ob_2.health()["persisted_bytes"]
                target_after = 4030 if backend == "sqlite" else 3830
                both_ov = (
                    len(json.dumps(base_tl_a, sort_keys=True, separators=(",", ":")).encode("utf-8"))
                    + len(json.dumps(base_tm_a, sort_keys=True, separators=(",", ":")).encode("utf-8"))
                    + 2 * (len(ident_2a.conversation_key.encode("utf-8")) + len(b"zz") + 62)
                )
                pad_a = max(1, target_after - cur_used - both_ov)
                base_tl_a["payload"]["text"] = "a" * pad_a
                wr_2.queue_runtime_event(ident_2a, "zz", base_tl_a)
                wr_2.queue_runtime_event(ident_2a, "zz", base_tm_a)

                # After each real B ACK (up to 8), queue another B event on an alternating stream!
                b_seq = [0]

                def _replenish_b() -> None:
                    if b_seq[0] < 8:
                        b_seq[0] += 1
                        nxt_idx = b_seq[0]
                        bridge.on_ack_hooks[f"r8-b-ev-{nxt_idx}"] = _replenish_b

                        # Queue after ACK completes via post-hook? Wait: publish_runtime_events runs BEFORE
                        # outbox.acknowledge frees B's old row, so queue right after acknowledge!
                        pass

                orig_ack_2 = ob_2.acknowledge
                a_attempts = [0]
                orig_flush_2 = wr_2.runtime_event_publisher.flush

                def _counted_flush(ident_arg: RuntimeConversationIdentity, adv_arg: dict[str, Any]) -> int:
                    if ident_arg.conversation_key == ident_2a.conversation_key:
                        a_attempts[0] += 1
                    return orig_flush_2(ident_arg, adv_arg)

                def _hooked_ack_2(*args, **kwargs):
                    res = orig_ack_2(*args, **kwargs)
                    if res and len(args) >= 1 and args[0] == ident_2b.conversation_key and b_seq[0] < 8:
                        b_seq[0] += 1
                        nxt = b_seq[0]
                        wr_2.queue_runtime_event(ident_2b, f"b-{nxt % 2}", _make_b_ev(nxt))
                    return res

                wr_2.runtime_event_publisher.flush = _counted_flush  # type: ignore[method-assign]
                ob_2.acknowledge = _hooked_ack_2  # type: ignore[method-assign]

                # ONE call to flush_pending_runtime_events() MUST bound A to <= 2 attempts and return promptly!
                sent_tick = wr_2.flush_pending_runtime_events()
                assert sent_tick >= 1
                assert a_attempts[0] == 2
                assert ob_2.pending_count_for_conversation(ident_2a.conversation_key) == 2

                # Stop replenishing B -> next tick drains B and delivers A in the same tick!
                ob_2.acknowledge = orig_ack_2  # type: ignore[method-assign]
                wr_2.runtime_event_publisher.flush = orig_flush_2  # type: ignore[method-assign]
                assert wr_2.flush_pending_runtime_events() >= 2
                if ob_2.pending_count > 0:
                    wr_2.flush_pending_runtime_events()
                assert ob_2.pending_count == 0
                assert ob_2.health()["status"] == "healthy"
            finally:
                wr_2.shutdown()

            # --- R7-3: Preserve sticky rejected-enqueue warning across quarantine install, purge & reopen ---
            _seed_session("sid-r8-f3-seed")
            for ordering in ("quarantine_first", "enqueue_first"):
                for bound_kind in ("disk_bound", "event_count_bound"):
                    case_tag = f"{ordering}-{bound_kind}"
                    r3_root = tmp_path / f"r8-f3-{case_tag}-{backend}"
                    bounds_3 = (
                        {"max_events": 32, "max_disk_bytes": 4096, "max_event_bytes": 4096}
                        if bound_kind == "disk_bound"
                        else {"max_events": 1, "max_disk_bytes": 16384, "max_event_bytes": 4096}
                    )
                    clock_ref[0] = t0
                    wr_3 = WorkerRuntime(
                        client=bridge,
                        worker_id=worker_id,
                        workspace_roots=[tmp_path],
                        discover_capabilities=lambda: {"codex": True},
                        discover_sessions=lambda _roots: [],
                        runtime_event_state_dir=r3_root,
                        runtime_outbox_bounds=bounds_3,
                    )
                    assert wr_3.runtime_event_outbox is not None and wr_3.runtime_event_publisher is not None
                    wr_3.runtime_event_publisher.clock = lambda: clock_ref[0]
                    try:
                        wr_3.runtime_fabric_enabled = True
                        wr_3.runtime_fabric_settings = adv
                        ob_3 = wr_3.runtime_event_outbox

                        seed_id_3 = RuntimeConversationIdentity(
                            conversation_key=f"codex:r8-seed-{case_tag}",
                            provider="codex",
                            provider_scope_ref="default",
                            provider_conversation_ref="existing-r8-f3-seed",
                            provider_runtime_ref="existing-r8-f3-seed",
                            compat_session_id="sid-r8-f3-seed",
                            adapter_name="codex-app-server",
                            adapter_version="1",
                        )
                        wr_3.prepare_runtime(seed_id_3)

                        conf_ident = RuntimeConversationIdentity(
                            conversation_key=f"codex:r8-conf-{case_tag}",
                            provider="codex",
                            provider_scope_ref="default",
                            provider_conversation_ref=f"conflict-ref-{case_tag}",
                            provider_runtime_ref=f"conflict-ref-{case_tag}",
                            compat_session_id="sid-r8-f3-seed",
                            adapter_name="codex-app-server",
                            adapter_version="1",
                        )
                        other_ident = RuntimeConversationIdentity(
                            conversation_key=f"codex:r8-other-{case_tag}",
                            provider="codex",
                            provider_scope_ref="default",
                            provider_conversation_ref=f"other-ref-{case_tag}",
                            provider_runtime_ref=f"other-ref-{case_tag}",
                            compat_session_id="sid-r8-f3-seed",
                            adapter_name="codex-app-server",
                            adapter_version="1",
                        )

                        wr_3.queue_runtime_event(
                            conf_ident,
                            "codex-app-server",
                            {**_event(f"r8-conf-ev-{case_tag}"), "observed_at": t0.isoformat()},
                        )

                        def _trigger_reject() -> None:
                            big_ev = (
                                {
                                    "event_id": f"r8-rej-{case_tag}",
                                    "provider_event_id": f"prov-r8-rej-{case_tag}",
                                    "event_type": "timeline.item",
                                    "source": "provider_structured",
                                    "payload_schema": "timeline.item.v1",
                                    "observed_at": t0.isoformat(),
                                    "payload": {
                                        "provider_item_id": "item-rej",
                                        "provider_revision": 0,
                                        "text": "x" * 3400,
                                    },
                                }
                                if bound_kind == "disk_bound"
                                else _event(f"r8-rej-{case_tag}")
                            )
                            with pytest.raises(RuntimeOutboxFull):
                                wr_3.queue_runtime_event(other_ident, "codex-app-server", big_ev)

                        if ordering == "quarantine_first":
                            assert wr_3.flush_pending_runtime_events() == 0
                            assert ob_3.health()["reason"] == "runtime_conversation_identity_conflict"
                            _trigger_reject()
                            assert ob_3.health()["reason"] == bound_kind
                        else:
                            _trigger_reject()
                            assert ob_3.health()["reason"] == bound_kind
                            assert wr_3.flush_pending_runtime_events() == 0
                            assert ob_3.health()["status"] == "degraded"

                        # Sweep open conflict at 3,600s -> 1 drop archived, sticky bound warning retained!
                        clock_ref[0] = t0 + timedelta(seconds=3600)
                        assert ob_3.archive_expired_quarantined(now=clock_ref[0], grace_seconds=3600) == 1
                        assert ob_3.pending_count == 0
                        assert ob_3.health()["status"] == "degraded"
                        assert ob_3.health()["reason"] == bound_kind
                    finally:
                        wr_3.shutdown()

                    # Reopen and verify sticky warning STILL retained!
                    ob_3_re = RuntimeEventOutbox(r3_root, backend=backend)
                    try:
                        assert ob_3_re.pending_count == 0
                        assert ob_3_re.health()["status"] == "degraded"
                        assert ob_3_re.health()["reason"] == bound_kind
                        arch_lines = [
                            json.loads(ln)
                            for ln in (r3_root / "quarantine-archive-v1.jsonl")
                            .read_text(encoding="utf-8")
                            .splitlines()
                            if ln.strip()
                        ]
                        assert [rec["dropped_event_count"] for rec in arch_lines] == [1]
                    finally:
                        ob_3_re.close()
    finally:
        app.state.db_engine.dispose()


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_g23_r9_held_sibling_both_sides_same_stream_tick_bound_and_exact_4096_json_sticky_reopen(
    tmp_path: Path,
    backend: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timedelta, timezone
    import threading
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from app.core.config import Settings
    from app.core.database import reset_database
    from app.factory import create_app
    from app.models import RuntimeEventRecord, RuntimeInstance
    from agenthub_worker.runtime import WorkerRuntime
    from conftest import bootstrap_owner, create_worker

    monkeypatch.setenv("AGENTHUB_OUTBOX_BACKEND", backend)
    t0 = datetime(2026, 12, 8, 6, 0, 0, tzinfo=timezone.utc)
    clock_ref = [t0]

    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / f'g23-r9-{backend}.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        runtime_fabric_enabled=True,
        runtime_fabric_shadow_enabled=False,
        file_transfer_dir=str(tmp_path / f"transfers-r9-{backend}"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as api_tc:
            bootstrap_owner(api_tc)
            w_info = create_worker(api_tc, f"w-g23-r9-{backend}")
            worker_id = w_info["worker"]["worker_id"]
            w_headers = {"Authorization": f"Bearer {w_info['worker_token']}"}
            hb = api_tc.post(
                f"/api/workers/{worker_id}/heartbeat",
                headers=w_headers,
                json={"status": "online", "capabilities": {"runtime_events_v1": True}},
            )
            assert hb.status_code == 200
            adv = hb.json()["runtime_fabric"]
            api_lock = threading.Lock()

            def _seed_session(sid: str) -> None:
                with api_lock:
                    r = api_tc.post(
                        "/api/internal/sessions/discovered",
                        headers=w_headers,
                        json={
                            "worker_id": worker_id,
                            "sessions": [
                                {
                                    "worker_id": worker_id,
                                    "session_id": sid,
                                    "backend": "codex",
                                    "workspace_root": "/tmp/ws",
                                    "project_name": "ws",
                                    "runtime_session_ref": sid,
                                }
                            ],
                        },
                    )
                assert r.status_code == 200, r.text

            class R9Bridge:
                def __init__(self) -> None:
                    self.pre_commit_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
                    self.post_commit_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
                    self.events_statuses: list[int] = []

                def heartbeat(self, _payload):
                    return {"runtime_fabric": adv}

                def open_runtime(self, payload, *, previous_lease_token=None):
                    hdrs = dict(w_headers)
                    if previous_lease_token:
                        hdrs["X-AgentHub-Runtime-Lease"] = previous_lease_token
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/open", headers=hdrs, json=payload)
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/open"),
                        )
                        raise httpx.HTTPStatusError("open error", request=resp.request, response=resp)
                    return r.json()

                def publish_runtime_events(self, payload, *, lease_token):
                    ev0 = str(payload["events"][0]["event_id"])
                    pre_gate = self.pre_commit_gates.get(ev0)
                    if pre_gate is not None and not pre_gate[1].is_set():
                        pre_gate[0].set()
                        assert pre_gate[1].wait(timeout=10.0)
                    hdrs = {**w_headers, "X-AgentHub-Runtime-Lease": lease_token}
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/events", headers=hdrs, json=payload)
                    self.events_statuses.append(r.status_code)
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/events"),
                        )
                        raise httpx.HTTPStatusError("events error", request=resp.request, response=resp)
                    post_gate = self.post_commit_gates.get(ev0)
                    if post_gate is not None and not post_gate[1].is_set():
                        post_gate[0].set()
                        assert post_gate[1].wait(timeout=10.0)
                    return r.json()

            bridge = R9Bridge()

            # --- R8-1a: Older `zz` request paused BEFORE server receipt -> `aa` terminal withheld! ---
            _seed_session("sid-r9-f1-pre")
            ident_pre = RuntimeConversationIdentity(
                conversation_key="codex:r9-f1-pre",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r9-f1-pre",
                provider_runtime_ref="ref-r9-f1-pre",
                compat_session_id="sid-r9-f1-pre",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            r1a_root = tmp_path / f"r9-f1a-{backend}"
            wr_1a = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=r1a_root,
            )
            assert wr_1a.runtime_event_outbox is not None and wr_1a.runtime_event_publisher is not None
            wr_1a.runtime_event_publisher.clock = lambda: clock_ref[0]
            try:
                wr_1a.runtime_fabric_enabled = True
                wr_1a.runtime_fabric_settings = adv
                wr_1a.queue_runtime_event(
                    ident_pre, "aa", {**_event("r9-pre-g1"), "payload": {"execution": "succeeded"}}
                )
                assert wr_1a.flush_pending_runtime_events() == 1

                p_enter, p_rel = threading.Event(), threading.Event()
                bridge.pre_commit_gates["r9-pre-zz-old"] = (p_enter, p_rel)
                wr_1a.queue_runtime_event(
                    ident_pre,
                    "zz",
                    {
                        **_event("r9-pre-zz-old"),
                        "provider_event_id": "prov-r9-pre-zz-old",
                        "payload": {"execution": "running"},
                    },
                )
                errs_1a: list[BaseException] = []
                th_1a = threading.Thread(
                    target=lambda: (
                        wr_1a.flush_runtime_events(ident_pre)
                    )
                )
                th_1a.start()
                assert p_enter.wait(timeout=10.0)

                # Queue `aa` terminal while `zz` is paused BEFORE server receipt; second flush MUST withhold!
                wr_1a.queue_runtime_event(
                    ident_pre,
                    "aa",
                    {
                        **_event("r9-pre-aa-term"),
                        "provider_event_id": "prov-r9-pre-aa-term",
                        "payload": {"execution": "succeeded"},
                    },
                )
                st_idx_1a = len(bridge.events_statuses)
                assert wr_1a.flush_runtime_events(ident_pre) == 0

                # Queue next turn on `zz` and release `zz` old!
                wr_1a.queue_runtime_event(
                    ident_pre,
                    "zz",
                    {
                        **_event("r9-pre-zz-next"),
                        "provider_event_id": "prov-r9-pre-zz-next",
                        "payload": {"execution": "running"},
                    },
                )
                p_rel.set()
                th_1a.join(timeout=10.0)
                assert not errs_1a
                if wr_1a.runtime_event_outbox.pending_count > 0:
                    wr_1a.flush_pending_runtime_events()

                clock_ref[0] = t0 + timedelta(seconds=3600)
                wr_1a.flush_pending_runtime_events()
                assert wr_1a.runtime_event_outbox.pending_count == 0
                assert 409 not in bridge.events_statuses[st_idx_1a:]
                assert not (r1a_root / "quarantine-archive-v1.jsonl").exists()
            finally:
                wr_1a.shutdown()

            ob_1a_re = RuntimeEventOutbox(r1a_root, backend=backend)
            assert ob_1a_re.pending_count == 0 and ob_1a_re.health()["status"] == "healthy"
            ob_1a_re.close()

            with app.state.SessionLocal() as db:
                for pid, exp_gen, exp_seq in (
                    ("prov-r9-pre-zz-old", 2, 1),
                    ("prov-r9-pre-aa-term", 2, 1),
                    ("prov-r9-pre-zz-next", 3, 1),
                ):
                    rec = db.scalar(
                        select(RuntimeEventRecord).where(RuntimeEventRecord.provider_event_id == pid)
                    )
                    assert rec is not None and rec.producer_seq == exp_seq
                    inst = db.get(RuntimeInstance, rec.runtime_id)
                    assert inst is not None and inst.generation == exp_gen

            # --- R8-1b: Older `zz_1` committed with response paused + unsent `zz_2` behind it + `aa` terminal ---
            _seed_session("sid-r9-f1-post")
            ident_post = RuntimeConversationIdentity(
                conversation_key="codex:r9-f1-post",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r9-f1-post",
                provider_runtime_ref="ref-r9-f1-post",
                compat_session_id="sid-r9-f1-post",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            r1b_root = tmp_path / f"r9-f1b-{backend}"
            clock_ref[0] = t0
            wr_1b = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=r1b_root,
            )
            assert wr_1b.runtime_event_outbox is not None and wr_1b.runtime_event_publisher is not None
            wr_1b.runtime_event_publisher.clock = lambda: clock_ref[0]
            try:
                wr_1b.runtime_fabric_enabled = True
                wr_1b.runtime_fabric_settings = adv
                wr_1b.queue_runtime_event(
                    ident_post, "aa", {**_event("r9-post-g1"), "payload": {"execution": "succeeded"}}
                )
                assert wr_1b.flush_pending_runtime_events() == 1

                c_enter, c_rel = threading.Event(), threading.Event()
                bridge.post_commit_gates["r9-post-zz-1"] = (c_enter, c_rel)
                wr_1b.queue_runtime_event(
                    ident_post,
                    "zz",
                    {
                        **_event("r9-post-zz-1"),
                        "provider_event_id": "prov-r9-post-zz-1",
                        "payload": {"execution": "running"},
                    },
                )
                th_1b = threading.Thread(target=lambda: wr_1b.flush_runtime_events(ident_post))
                th_1b.start()
                assert c_enter.wait(timeout=10.0)

                # Queue pre-terminal `zz_2` behind active `zz_1`, then `aa` terminal!
                wr_1b.queue_runtime_event(
                    ident_post,
                    "zz",
                    {
                        **_event("r9-post-zz-2"),
                        "provider_event_id": "prov-r9-post-zz-2",
                        "payload": {"execution": "running"},
                    },
                )
                wr_1b.queue_runtime_event(
                    ident_post,
                    "aa",
                    {
                        **_event("r9-post-aa-term"),
                        "provider_event_id": "prov-r9-post-aa-term",
                        "payload": {"execution": "succeeded"},
                    },
                )
                st_idx_1b = len(bridge.events_statuses)
                # Second flush MUST withhold `aa` terminal because `zz_1` & `zz_2` are ahead of it!
                assert wr_1b.flush_runtime_events(ident_post) == 0

                # Queue next turn on `zz` and release `zz_1` response!
                wr_1b.queue_runtime_event(
                    ident_post,
                    "zz",
                    {
                        **_event("r9-post-zz-next"),
                        "provider_event_id": "prov-r9-post-zz-next",
                        "payload": {"execution": "running"},
                    },
                )
                c_rel.set()
                th_1b.join(timeout=10.0)
                if wr_1b.runtime_event_outbox.pending_count > 0:
                    wr_1b.flush_pending_runtime_events()

                clock_ref[0] = t0 + timedelta(seconds=3600)
                wr_1b.flush_pending_runtime_events()
                assert wr_1b.runtime_event_outbox.pending_count == 0
                assert 409 not in bridge.events_statuses[st_idx_1b:]
                assert not (r1b_root / "quarantine-archive-v1.jsonl").exists()
            finally:
                wr_1b.shutdown()

            ob_1b_re = RuntimeEventOutbox(r1b_root, backend=backend)
            assert ob_1b_re.pending_count == 0 and ob_1b_re.health()["status"] == "healthy"
            ob_1b_re.close()

            with app.state.SessionLocal() as db:
                for pid, exp_gen, exp_seq in (
                    ("prov-r9-post-zz-1", 2, 1),
                    ("prov-r9-post-zz-2", 2, 2),
                    ("prov-r9-post-aa-term", 2, 1),
                    ("prov-r9-post-zz-next", 3, 1),
                ):
                    rec = db.scalar(
                        select(RuntimeEventRecord).where(RuntimeEventRecord.provider_event_id == pid)
                    )
                    assert rec is not None and rec.producer_seq == exp_seq
                    inst = db.get(RuntimeInstance, rec.runtime_id)
                    assert inst is not None and inst.generation == exp_gen

            # --- R8-2: Same-stream & alternating-stream replenishment both bound one worker tick! ---
            for repl_mode in ("same_stream", "alternating_stream"):
                _seed_session(f"sid-r9-f2-a-{repl_mode}")
                _seed_session(f"sid-r9-f2-b-{repl_mode}")
                id_a = RuntimeConversationIdentity(
                    conversation_key=f"codex:r9-f2-a-{repl_mode}",
                    provider="codex",
                    provider_scope_ref="default",
                    provider_conversation_ref=f"ref-r9-a-{repl_mode}",
                    provider_runtime_ref=f"ref-r9-a-{repl_mode}",
                    compat_session_id=f"sid-r9-f2-a-{repl_mode}",
                    adapter_name="codex-app-server",
                    adapter_version="1",
                )
                id_b = RuntimeConversationIdentity(
                    conversation_key=f"codex:r9-f2-b-{repl_mode}",
                    provider="codex",
                    provider_scope_ref="default",
                    provider_conversation_ref=f"ref-r9-b-{repl_mode}",
                    provider_runtime_ref=f"ref-r9-b-{repl_mode}",
                    compat_session_id=f"sid-r9-f2-b-{repl_mode}",
                    adapter_name="codex-app-server",
                    adapter_version="1",
                )
                r2_root = tmp_path / f"r9-f2-{repl_mode}-{backend}"
                wr_2 = WorkerRuntime(
                    client=bridge,
                    worker_id=worker_id,
                    workspace_roots=[tmp_path],
                    discover_capabilities=lambda: {"codex": True},
                    discover_sessions=lambda _roots: [],
                    runtime_event_state_dir=r2_root,
                    runtime_outbox_bounds={
                        "max_events": 64,
                        "max_disk_bytes": 4096,
                        "max_event_bytes": 4096,
                    },
                )
                assert wr_2.runtime_event_outbox is not None and wr_2.runtime_event_publisher is not None
                try:
                    wr_2.runtime_fabric_enabled = True
                    wr_2.runtime_fabric_settings = adv
                    ob_2 = wr_2.runtime_event_outbox
                    wr_2.prepare_runtime(id_a)
                    wr_2.prepare_runtime(id_b)

                    def _mk_b(idx: int, mode_tag: str = repl_mode) -> dict[str, Any]:
                        return {
                            "event_id": f"r9-b-{mode_tag}-{idx}",
                            "provider_event_id": f"prov-r9-b-{mode_tag}-{idx}",
                            "event_type": "timeline.item",
                            "source": "provider_structured",
                            "payload_schema": "timeline.item.v1",
                            "observed_at": t0.isoformat(),
                            "payload": {
                                "provider_item_id": f"item-b-{idx}",
                                "provider_revision": 0,
                                "text": "b" * 200,
                            },
                        }

                    wr_2.queue_runtime_event(id_b, "b-0", _mk_b(0))
                    tl_a = {
                        "event_id": f"r9-a-tl-{repl_mode}",
                        "provider_event_id": f"prov-r9-a-tl-{repl_mode}",
                        "event_type": "timeline.item",
                        "source": "provider_structured",
                        "payload_schema": "timeline.item.v1",
                        "observed_at": t0.isoformat(),
                        "payload": {"provider_item_id": "item-a", "provider_revision": 0, "text": ""},
                    }
                    tm_a = {
                        **_event(f"r9-a-tm-{repl_mode}"),
                        "provider_event_id": f"prov-r9-a-tm-{repl_mode}",
                        "payload": {"execution": "succeeded"},
                    }
                    used_0 = ob_2.health()["persisted_bytes"]
                    tgt = 4030 if backend == "sqlite" else 3830
                    ov_a = (
                        len(json.dumps(tl_a, sort_keys=True, separators=(",", ":")).encode("utf-8"))
                        + len(json.dumps(tm_a, sort_keys=True, separators=(",", ":")).encode("utf-8"))
                        + 2 * (len(id_a.conversation_key.encode("utf-8")) + len(b"zz") + 62)
                    )
                    tl_a["payload"]["text"] = "a" * max(1, tgt - used_0 - ov_a)
                    wr_2.queue_runtime_event(id_a, "zz", tl_a)
                    wr_2.queue_runtime_event(id_a, "zz", tm_a)

                    b_cnt = [0]
                    orig_ack_r9 = ob_2.acknowledge
                    orig_flush_r9 = wr_2.runtime_event_publisher.flush
                    a_calls = [0]

                    def _cnt_flush(ident_arg: RuntimeConversationIdentity, adv_arg: dict[str, Any], **kw: Any) -> int:
                        if ident_arg.conversation_key == id_a.conversation_key:
                            a_calls[0] += 1
                        return orig_flush_r9(ident_arg, adv_arg, **kw)

                    def _repl_ack(*args: Any, **kwargs: Any) -> bool:
                        res = orig_ack_r9(*args, **kwargs)
                        if res and len(args) >= 1 and args[0] == id_b.conversation_key and b_cnt[0] < 16:
                            b_cnt[0] += 1
                            target_stream = "b-0" if repl_mode == "same_stream" else f"b-{b_cnt[0] % 2}"
                            wr_2.queue_runtime_event(id_b, target_stream, _mk_b(b_cnt[0]))
                        return res

                    wr_2.runtime_event_publisher.flush = _cnt_flush  # type: ignore[method-assign]
                    ob_2.acknowledge = _repl_ack  # type: ignore[method-assign]

                    # ONE tick MUST deliver ONLY the 1 initial B event (NOT all 16!), attempt A twice,
                    # and return with the newly arrived B work queued!
                    assert wr_2.flush_pending_runtime_events() == 1
                    assert a_calls[0] == 2
                    assert ob_2.pending_count_for_conversation(id_b.conversation_key) == 1
                    assert ob_2.pending_count_for_conversation(id_a.conversation_key) == 2

                    # Stop replenishment -> next tick resumes B delivery AND delivers A once space frees!
                    ob_2.acknowledge = orig_ack_r9  # type: ignore[method-assign]
                    wr_2.runtime_event_publisher.flush = orig_flush_r9  # type: ignore[method-assign]
                    assert wr_2.flush_pending_runtime_events() == 3
                    assert ob_2.pending_count == 0
                finally:
                    wr_2.shutdown()

            # --- R8-3: Exact 4,096-byte JSON/SQLite outbox preserves rejected-enqueue warning across reopen & conflict purge ---
            _seed_session("sid-r9-f3-seed")
            for with_conflict in (False, True):
                r3_root = tmp_path / f"r9-f3-exact-{with_conflict}-{backend}"
                bounds_4k = RuntimeOutboxBounds(max_events=32, max_disk_bytes=4096, max_event_bytes=4096)
                clock_ref[0] = t0
                wr_3 = WorkerRuntime(
                    client=bridge,
                    worker_id=worker_id,
                    workspace_roots=[tmp_path],
                    discover_capabilities=lambda: {"codex": True},
                    discover_sessions=lambda _roots: [],
                    runtime_event_state_dir=r3_root,
                    runtime_outbox_bounds={
                        "max_events": 32,
                        "max_disk_bytes": 4096,
                        "max_event_bytes": 4096,
                    },
                )
                assert wr_3.runtime_event_outbox is not None and wr_3.runtime_event_publisher is not None
                wr_3.runtime_event_publisher.clock = lambda: clock_ref[0]
                if with_conflict:
                    seed_3 = RuntimeConversationIdentity(
                        conversation_key="codex:r9-seed-3",
                        provider="codex",
                        provider_scope_ref="default",
                        provider_conversation_ref="existing-r9-seed-3",
                        provider_runtime_ref="existing-r9-seed-3",
                        compat_session_id="sid-r9-f3-seed",
                        adapter_name="codex-app-server",
                        adapter_version="1",
                    )
                    wr_3.runtime_fabric_enabled = True
                    wr_3.runtime_fabric_settings = adv
                    wr_3.prepare_runtime(seed_3)
                    wr_3.runtime_event_outbox.clear_runtime_binding(seed_3.conversation_key)
                wr_3.shutdown()

                # Fresh outbox filled to EXACTLY 4,096 bytes!
                fresh_root = tmp_path / f"r9-f3-fresh-{with_conflict}-{backend}"
                ob_exact = RuntimeEventOutbox(fresh_root, bounds=bounds_4k, backend=backend)
                ident_ex = RuntimeConversationIdentity(
                    conversation_key=f"codex:r9-ex-{with_conflict}",
                    provider="codex",
                    provider_scope_ref="default",
                    provider_conversation_ref=f"conflict-r9-ex-{with_conflict}",
                    provider_runtime_ref=f"conflict-r9-ex-{with_conflict}",
                    compat_session_id="sid-r9-f3-seed",
                    adapter_name="codex-app-server",
                    adapter_version="1",
                )
                ob_exact.set_conversation_identity(ident_ex)
                used_b0 = ob_exact.health()["persisted_bytes"]
                tl_ex = {
                    "event_id": "r9-exact-ev",
                    "provider_event_id": "prov-r9-exact-ev",
                    "event_type": "timeline.item",
                    "source": "provider_structured",
                    "payload_schema": "timeline.item.v1",
                    "observed_at": t0.isoformat(),
                    "payload": {"provider_item_id": "item-exact", "provider_revision": 0, "text": ""},
                }
                if backend == "sqlite":
                    ov_ex = (
                        len(json.dumps(tl_ex, sort_keys=True, separators=(",", ":")).encode("utf-8"))
                        + len(ident_ex.conversation_key.encode("utf-8"))
                        + len(b"main")
                        + 62
                    )
                    pad_ex = 4096 - used_b0 - ov_ex
                else:
                    # Exact serialized JSON sizeprobe on a copy
                    probe_state = json.loads((fresh_root / "outbox-v1.json").read_text(encoding="utf-8"))
                    probe_state["entries"].append(
                        {
                            "conversation_key": ident_ex.conversation_key,
                            "stream_id": "main",
                            "event": tl_ex,
                            "assignment": None,
                        }
                    )
                    empty_sz = len(
                        json.dumps(probe_state, sort_keys=True, separators=(",", ":")).encode("utf-8")
                    )
                    pad_ex = 4096 - empty_sz
                tl_ex["payload"]["text"] = "e" * pad_ex
                ob_exact.enqueue(ident_ex.conversation_key, "main", tl_ex)
                assert ob_exact.health()["persisted_bytes"] == 4096
                assert ob_exact.health()["status"] == "healthy"

                # Reject next enqueue at exact 4,096 bytes!
                with pytest.raises(RuntimeOutboxFull):
                    ob_exact.enqueue(ident_ex.conversation_key, "main", _event("r9-rejected-ev"))
                assert ob_exact.health()["status"] == "degraded"
                assert ob_exact.health()["reason"] == "disk_bound"
                assert ob_exact.health()["persisted_bytes"] == 4096
                ob_exact.close()

                # Immediate reopen MUST preserve accepted event, 4,096B bound, AND `disk_bound` warning!
                ob_re1 = RuntimeEventOutbox(fresh_root, bounds=bounds_4k, backend=backend)
                assert ob_re1.pending_count == 1
                assert ob_re1.health()["persisted_bytes"] <= 4096
                assert ob_re1.health()["status"] == "degraded"
                assert ob_re1.health()["reason"] == "disk_bound"
                ob_re1.close()

                if with_conflict:
                    wr_ex = WorkerRuntime(
                        client=bridge,
                        worker_id=worker_id,
                        workspace_roots=[tmp_path],
                        discover_capabilities=lambda: {"codex": True},
                        discover_sessions=lambda _roots: [],
                        runtime_event_state_dir=fresh_root,
                        runtime_outbox_bounds={
                            "max_events": 32,
                            "max_disk_bytes": 4096,
                            "max_event_bytes": 4096,
                        },
                    )
                    assert wr_ex.runtime_event_outbox is not None and wr_ex.runtime_event_publisher is not None
                    wr_ex.runtime_event_publisher.clock = lambda: clock_ref[0]
                    try:
                        wr_ex.runtime_fabric_enabled = True
                        wr_ex.runtime_fabric_settings = adv
                        assert wr_ex.flush_pending_runtime_events() == 0
                        clock_ref[0] = t0 + timedelta(seconds=3600)
                        wr_ex.flush_pending_runtime_events()
                        assert wr_ex.runtime_event_outbox.pending_count == 0
                        assert wr_ex.runtime_event_outbox.health()["status"] == "degraded"
                        assert wr_ex.runtime_event_outbox.health()["reason"] == "disk_bound"
                    finally:
                        wr_ex.shutdown()

                    ob_re2 = RuntimeEventOutbox(fresh_root, bounds=bounds_4k, backend=backend)
                    assert ob_re2.pending_count == 0
                    assert ob_re2.health()["status"] == "degraded"
                    assert ob_re2.health()["reason"] == "disk_bound"
                    arch_ex = [
                        json.loads(ln)
                        for ln in (fresh_root / "quarantine-archive-v1.jsonl")
                        .read_text(encoding="utf-8")
                        .splitlines()
                        if ln.strip()
                    ]
                    assert [rec["dropped_event_count"] for rec in arch_ex] == [1]
                    ob_re2.close()
    finally:
        app.state.db_engine.dispose()


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_g23_r10_overlapping_tick_scopes_entry_set_deferral_accounting_and_marker_retry(
    tmp_path: Path,
    backend: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timezone
    import os
    import threading
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from app.core.config import Settings
    from app.core.database import reset_database
    from app.factory import create_app
    from app.models import RuntimeEventRecord
    from agenthub_worker.runtime import WorkerRuntime
    from conftest import bootstrap_owner, create_worker

    monkeypatch.setenv("AGENTHUB_OUTBOX_BACKEND", backend)
    t0 = datetime(2026, 12, 8, 8, 0, 0, tzinfo=timezone.utc)

    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / f'g23-r10-{backend}.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        runtime_fabric_enabled=True,
        runtime_fabric_shadow_enabled=False,
        file_transfer_dir=str(tmp_path / f"transfers-r10-{backend}"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as api_tc:
            bootstrap_owner(api_tc)
            w_info = create_worker(api_tc, f"w-g23-r10-{backend}")
            worker_id = w_info["worker"]["worker_id"]
            w_headers = {"Authorization": f"Bearer {w_info['worker_token']}"}
            hb = api_tc.post(
                f"/api/workers/{worker_id}/heartbeat",
                headers=w_headers,
                json={"status": "online", "capabilities": {"runtime_events_v1": True}},
            )
            assert hb.status_code == 200
            adv = hb.json()["runtime_fabric"]
            api_lock = threading.Lock()

            def _seed_session(sid: str) -> None:
                with api_lock:
                    r = api_tc.post(
                        "/api/internal/sessions/discovered",
                        headers=w_headers,
                        json={
                            "worker_id": worker_id,
                            "sessions": [
                                {
                                    "worker_id": worker_id,
                                    "session_id": sid,
                                    "backend": "codex",
                                    "workspace_root": "/tmp/ws",
                                    "project_name": "ws",
                                    "runtime_session_ref": sid,
                                }
                            ],
                        },
                    )
                assert r.status_code == 200, r.text

            class R10Bridge:
                def __init__(self) -> None:
                    self.post_commit_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
                    self.timeout_after_commit_ids: set[str] = set()

                def heartbeat(self, _payload: Any) -> dict[str, Any]:
                    return {"runtime_fabric": adv}

                def open_runtime(self, payload: Any, *, previous_lease_token: str | None = None) -> dict[str, Any]:
                    hdrs = dict(w_headers)
                    if previous_lease_token:
                        hdrs["X-AgentHub-Runtime-Lease"] = previous_lease_token
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/open", headers=hdrs, json=payload)
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/open"),
                        )
                        raise httpx.HTTPStatusError("open error", request=resp.request, response=resp)
                    return r.json()

                def publish_runtime_events(self, payload: Any, *, lease_token: str) -> dict[str, Any]:
                    ev0 = str(payload["events"][0]["event_id"])
                    hdrs = {**w_headers, "X-AgentHub-Runtime-Lease": lease_token}
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/events", headers=hdrs, json=payload)
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/events"),
                        )
                        raise httpx.HTTPStatusError("events error", request=resp.request, response=resp)
                    gate = self.post_commit_gates.get(ev0)
                    if gate is not None and not gate[1].is_set():
                        gate[0].set()
                        assert gate[1].wait(timeout=10.0)
                    if ev0 in self.timeout_after_commit_ids:
                        self.timeout_after_commit_ids.discard(ev0)
                        raise httpx.ReadTimeout("simulated post-commit timeout")
                    return r.json()

            bridge = R10Bridge()

            # --- R9-1a: Overlapping worker ticks + finite producer (8 & 32) + direct flush of 3 rows ---
            for supply_cap in (8, 32):
                sid_ov = f"sid-r10-ov-{supply_cap}"
                _seed_session(sid_ov)
                ident_ov = RuntimeConversationIdentity(
                    conversation_key=f"codex:r10-ov-{supply_cap}",
                    provider="codex",
                    provider_scope_ref="default",
                    provider_conversation_ref=f"ref-r10-ov-{supply_cap}",
                    provider_runtime_ref=f"ref-r10-ov-{supply_cap}",
                    compat_session_id=sid_ov,
                    adapter_name="codex-app-server",
                    adapter_version="1",
                )
                ov_root = tmp_path / f"r10-ov-{supply_cap}-{backend}"
                wr_ov = WorkerRuntime(
                    client=bridge,
                    worker_id=worker_id,
                    workspace_roots=[tmp_path],
                    discover_capabilities=lambda: {"codex": True},
                    discover_sessions=lambda _roots: [],
                    runtime_event_state_dir=ov_root,
                )
                assert wr_ov.runtime_event_outbox is not None and wr_ov.runtime_event_publisher is not None
                try:
                    wr_ov.runtime_fabric_enabled = True
                    wr_ov.runtime_fabric_settings = adv
                    ob_ov = wr_ov.runtime_event_outbox

                    wr_ov.queue_runtime_event(
                        ident_ov,
                        "s1",
                        {
                            **_event(f"r10-ov-{supply_cap}-0"),
                            "provider_event_id": f"prov-r10-ov-{supply_cap}-0",
                            "payload": {"execution": "running"},
                        },
                    )
                    hold_1_enter, hold_1_rel = threading.Event(), threading.Event()
                    bridge.post_commit_gates[f"r10-ov-{supply_cap}-0"] = (hold_1_enter, hold_1_rel)

                    supplied = [0]
                    replenish_enabled = [True]
                    orig_ack_ov = ob_ov.acknowledge

                    def _ov_ack(*args: Any, **kwargs: Any) -> bool:
                        res = orig_ack_ov(*args, **kwargs)
                        if res and replenish_enabled[0] and supplied[0] < supply_cap:
                            supplied[0] += 1
                            idx = supplied[0]
                            wr_ov.queue_runtime_event(
                                ident_ov,
                                "s1",
                                {
                                    **_event(f"r10-ov-{supply_cap}-{idx}"),
                                    "provider_event_id": f"prov-r10-ov-{supply_cap}-{idx}",
                                    "payload": {"execution": "running"},
                                },
                            )
                        return res

                    ob_ov.acknowledge = _ov_ack  # type: ignore[method-assign]

                    res_t1: list[int] = []
                    res_t2: list[int] = []
                    th_t1 = threading.Thread(
                        target=lambda: res_t1.append(wr_ov.flush_pending_runtime_events())
                    )
                    th_t1.start()
                    assert hold_1_enter.wait(timeout=10.0)

                    # Pause second tick in its initial stream lookup AFTER scope installation!
                    t2_thread_id: list[int] = []
                    ps_enter, ps_rel = threading.Event(), threading.Event()
                    paused_once = [False]
                    orig_ps_ov = ob_ov.pending_streams

                    def _paused_ps() -> list[tuple[str, str]]:
                        if (
                            t2_thread_id
                            and threading.get_ident() == t2_thread_id[0]
                            and not paused_once[0]
                        ):
                            paused_once[0] = True
                            ps_enter.set()
                            assert ps_rel.wait(timeout=10.0)
                        return orig_ps_ov()

                    ob_ov.pending_streams = _paused_ps  # type: ignore[method-assign]

                    def _run_t2() -> None:
                        t2_thread_id.append(threading.get_ident())
                        res_t2.append(wr_ov.flush_pending_runtime_events())

                    th_t2 = threading.Thread(target=_run_t2)
                    th_t2.start()
                    assert ps_enter.wait(timeout=10.0)

                    # Release Tick 1 first, wait for it to finish, then resume Tick 2!
                    hold_1_rel.set()
                    th_t1.join(timeout=10.0)
                    assert res_t1 == [1]

                    ps_rel.set()
                    th_t2.join(timeout=10.0)
                    assert res_t2 == [0]
                    assert ob_ov.pending_count == 1

                    # Fresh tick snapshots the newly arrived row and respects its 1-row bound under replenishment!
                    ob_ov.pending_streams = orig_ps_ov  # type: ignore[method-assign]
                    assert wr_ov.flush_pending_runtime_events() == 1
                    assert ob_ov.pending_count == 1

                    # Stop replenishment, top up to 3 pending rows, and verify direct flush drains ALL 3!
                    replenish_enabled[0] = False
                    ob_ov.acknowledge = orig_ack_ov  # type: ignore[method-assign]
                    for extra_i in (101, 102):
                        wr_ov.queue_runtime_event(
                            ident_ov,
                            "s1",
                            {
                                **_event(f"r10-ov-direct-{supply_cap}-{extra_i}"),
                                "provider_event_id": f"prov-r10-ov-direct-{supply_cap}-{extra_i}",
                                "payload": {"execution": "running"},
                            },
                        )
                    assert ob_ov.pending_count == 3
                    assert wr_ov.flush_runtime_events(ident_ov) == 3
                    assert ob_ov.pending_count == 0
                finally:
                    wr_ov.shutdown()

            # --- R9-1b: Worker tick holding response on `s1` while direct flush drains 3 ready rows on `s2` ---
            _seed_session("sid-r10-ov-direct")
            ident_od = RuntimeConversationIdentity(
                conversation_key="codex:r10-ov-direct",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r10-ov-direct",
                provider_runtime_ref="ref-r10-ov-direct",
                compat_session_id="sid-r10-ov-direct",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            od_root = tmp_path / f"r10-ov-direct-{backend}"
            wr_od = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=od_root,
            )
            assert wr_od.runtime_event_outbox is not None
            try:
                wr_od.runtime_fabric_enabled = True
                wr_od.runtime_fabric_settings = adv
                wr_od.queue_runtime_event(
                    ident_od,
                    "s1",
                    {
                        **_event("r10-od-s1-0"),
                        "provider_event_id": "prov-r10-od-s1-0",
                        "payload": {"execution": "running"},
                    },
                )
                od_enter, od_rel = threading.Event(), threading.Event()
                bridge.post_commit_gates["r10-od-s1-0"] = (od_enter, od_rel)
                od_tick_res: list[int] = []
                th_od = threading.Thread(
                    target=lambda: od_tick_res.append(wr_od.flush_pending_runtime_events())
                )
                th_od.start()
                assert od_enter.wait(timeout=10.0)

                for j in range(3):
                    wr_od.queue_runtime_event(
                        ident_od,
                        "s2",
                        {
                            **_event(f"r10-od-s2-{j}"),
                            "provider_event_id": f"prov-r10-od-s2-{j}",
                            "payload": {"execution": "running"},
                        },
                    )
                assert wr_od.flush_runtime_events(ident_od) == 3
                od_rel.set()
                th_od.join(timeout=10.0)
                assert od_tick_res == [1]
                assert wr_od.runtime_event_outbox.pending_count == 0
            finally:
                wr_od.shutdown()

            # --- R9-2a: Two rows at entry on streams `a` and `z`; later `a` arrival cannot displace `z` ---
            _seed_session("sid-r10-az")
            ident_az = RuntimeConversationIdentity(
                conversation_key="codex:r10-az",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r10-az",
                provider_runtime_ref="ref-r10-az",
                compat_session_id="sid-r10-az",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            az_root = tmp_path / f"r10-az-{backend}"
            wr_az = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=az_root,
            )
            assert wr_az.runtime_event_outbox is not None
            try:
                wr_az.runtime_fabric_enabled = True
                wr_az.runtime_fabric_settings = adv
                ob_az = wr_az.runtime_event_outbox
                wr_az.queue_runtime_event(
                    ident_az,
                    "a",
                    {
                        **_event("r10-az-a-orig"),
                        "provider_event_id": "prov-r10-az-a-orig",
                        "payload": {"execution": "running"},
                    },
                )
                wr_az.queue_runtime_event(
                    ident_az,
                    "z",
                    {
                        **_event("r10-az-z-orig"),
                        "provider_event_id": "prov-r10-az-z-orig",
                        "payload": {"execution": "running"},
                    },
                )
                a_arrivals = [0]
                orig_ack_az = ob_az.acknowledge

                def _az_ack(*args: Any, **kwargs: Any) -> bool:
                    res = orig_ack_az(*args, **kwargs)
                    if res and len(args) >= 2 and args[1] == "a" and a_arrivals[0] < 4:
                        a_arrivals[0] += 1
                        wr_az.queue_runtime_event(
                            ident_az,
                            "a",
                            {
                                **_event(f"r10-az-a-new-{a_arrivals[0]}"),
                                "provider_event_id": f"prov-r10-az-a-new-{a_arrivals[0]}",
                                "payload": {"execution": "running"},
                            },
                        )
                    return res

                ob_az.acknowledge = _az_ack  # type: ignore[method-assign]
                assert wr_az.flush_pending_runtime_events() == 2
                assert ob_az.pending_count == 1
                assert ob_az.pending_streams() == [(ident_az.conversation_key, "a")]

                with app.state.SessionLocal() as db:
                    assert (
                        db.scalar(
                            select(RuntimeEventRecord).where(
                                RuntimeEventRecord.provider_event_id == "prov-r10-az-a-orig"
                            )
                        )
                        is not None
                    )
                    assert (
                        db.scalar(
                            select(RuntimeEventRecord).where(
                                RuntimeEventRecord.provider_event_id == "prov-r10-az-z-orig"
                            )
                        )
                        is not None
                    )
                    assert (
                        db.scalar(
                            select(RuntimeEventRecord).where(
                                RuntimeEventRecord.provider_event_id == "prov-r10-az-a-new-1"
                            )
                        )
                        is None
                    )
            finally:
                wr_az.shutdown()

            # --- R9-2b: A enters with 3 rows and B with 1 in 4,096B outbox; partial ACK + new arrival + deferral + relief ---
            for new_stream_target in ("s2", "s1"):
                _seed_session(f"sid-r10-def-a-{new_stream_target}")
                _seed_session(f"sid-r10-def-b-{new_stream_target}")
                id_da = RuntimeConversationIdentity(
                    conversation_key=f"codex:r10-def-a-{new_stream_target}",
                    provider="codex",
                    provider_scope_ref="default",
                    provider_conversation_ref=f"ref-r10-def-a-{new_stream_target}",
                    provider_runtime_ref=f"ref-r10-def-a-{new_stream_target}",
                    compat_session_id=f"sid-r10-def-a-{new_stream_target}",
                    adapter_name="codex-app-server",
                    adapter_version="1",
                )
                id_db = RuntimeConversationIdentity(
                    conversation_key=f"codex:r10-def-b-{new_stream_target}",
                    provider="codex",
                    provider_scope_ref="default",
                    provider_conversation_ref=f"ref-r10-def-b-{new_stream_target}",
                    provider_runtime_ref=f"ref-r10-def-b-{new_stream_target}",
                    compat_session_id=f"sid-r10-def-b-{new_stream_target}",
                    adapter_name="codex-app-server",
                    adapter_version="1",
                )
                def_root = tmp_path / f"r10-def-{new_stream_target}-{backend}"
                wr_def = WorkerRuntime(
                    client=bridge,
                    worker_id=worker_id,
                    workspace_roots=[tmp_path],
                    discover_capabilities=lambda: {"codex": True},
                    discover_sessions=lambda _roots: [],
                    runtime_event_state_dir=def_root,
                    runtime_outbox_bounds={
                        "max_events": 32,
                        "max_disk_bytes": 4096,
                        "max_event_bytes": 4096,
                    },
                )
                assert wr_def.runtime_event_outbox is not None and wr_def.runtime_event_publisher is not None
                try:
                    wr_def.runtime_fabric_enabled = True
                    wr_def.runtime_fabric_settings = adv
                    ob_def = wr_def.runtime_event_outbox

                    wr_def.prepare_runtime(id_da)
                    wr_def.prepare_runtime(id_db)

                    # Prepare & commit B's 1 row on server, dropping its response so next tick gets duplicate ACK!
                    b_ev_id = f"r10-def-b-0-{new_stream_target}"
                    bridge.timeout_after_commit_ids.add(b_ev_id)
                    wr_def.queue_runtime_event(
                        id_db,
                        "b-0",
                        {
                            "event_id": b_ev_id,
                            "provider_event_id": f"prov-{b_ev_id}",
                            "event_type": "timeline.item",
                            "source": "provider_structured",
                            "payload_schema": "timeline.item.v1",
                            "observed_at": t0.isoformat(),
                            "payload": {
                                "provider_item_id": "item-b",
                                "provider_revision": 0,
                                "text": "b" * 450,
                            },
                        },
                    )
                    with pytest.raises(httpx.ReadTimeout):
                        wr_def.flush_runtime_events(id_db)
                    assert ob_def.pending_count_for_conversation(id_db.conversation_key) == 1

                    # Queue A's 3 pre-existing rows: row1 on `s1`, [row2, row3_term] on `s2`
                    wr_def.queue_runtime_event(
                        id_da,
                        "s1",
                        {
                            **_event(f"r10-da-1-{new_stream_target}"),
                            "provider_event_id": f"prov-r10-da-1-{new_stream_target}",
                            "payload": {"execution": "running"},
                        },
                    )
                    wr_def.queue_runtime_event(
                        id_da,
                        "s2",
                        {
                            **_event(f"r10-da-2-{new_stream_target}"),
                            "provider_event_id": f"prov-r10-da-2-{new_stream_target}",
                            "payload": {"execution": "running"},
                        },
                    )
                    wr_def.queue_runtime_event(
                        id_da,
                        "s2",
                        {
                            **_event(f"r10-da-3-term-{new_stream_target}"),
                            "provider_event_id": f"prov-r10-da-3-term-{new_stream_target}",
                            "payload": {"execution": "succeeded"},
                        },
                    )
                    assert ob_def.pending_count == 4

                    # When A ACKs its 1st row (`s1`), enqueue A's new row sized so `s2` terminal prep hits real disk_bound!
                    new_ev_id = f"r10-da-new-{new_stream_target}"
                    injected_new = [False]
                    a_flush_calls = [0]
                    orig_ack_def = ob_def.acknowledge
                    orig_flush_def = wr_def.runtime_event_publisher.flush

                    def _counted_def_flush(ident_arg: RuntimeConversationIdentity, adv_arg: dict[str, Any]) -> int:
                        if ident_arg.conversation_key == id_da.conversation_key:
                            a_flush_calls[0] += 1
                        return orig_flush_def(ident_arg, adv_arg)

                    def _def_ack(*args: Any, **kwargs: Any) -> bool:
                        res = orig_ack_def(*args, **kwargs)
                        if (
                            res
                            and not injected_new[0]
                            and len(args) >= 2
                            and args[0] == id_da.conversation_key
                            and args[1] == "s1"
                        ):
                            injected_new[0] = True
                            base_new = {
                                "event_id": new_ev_id,
                                "provider_event_id": f"prov-{new_ev_id}",
                                "event_type": "timeline.item",
                                "source": "provider_structured",
                                "payload_schema": "timeline.item.v1",
                                "observed_at": t0.isoformat(),
                                "payload": {
                                    "provider_item_id": "item-a-new",
                                    "provider_revision": 0,
                                    "text": "",
                                },
                            }
                            target_bytes = 4084 if backend == "sqlite" else 3960
                            if backend == "sqlite":
                                cur_b = ob_def.health()["persisted_bytes"]
                                ov_n = (
                                    len(
                                        json.dumps(
                                            base_new, sort_keys=True, separators=(",", ":")
                                        ).encode("utf-8")
                                    )
                                    + len(id_da.conversation_key.encode("utf-8"))
                                    + len(new_stream_target.encode("utf-8"))
                                    + 62
                                )
                                pad_n = max(1, target_bytes - cur_b - ov_n)
                            else:
                                snap = json.loads((def_root / "outbox-v1.json").read_text(encoding="utf-8"))
                                snap["entries"].append(
                                    {
                                        "conversation_key": id_da.conversation_key,
                                        "stream_id": new_stream_target,
                                        "event": base_new,
                                        "assignment": None,
                                    }
                                )
                                empty_n = len(
                                    json.dumps(snap, sort_keys=True, separators=(",", ":")).encode("utf-8")
                                )
                                pad_n = max(1, target_bytes - empty_n)
                            base_new["payload"]["text"] = "n" * pad_n
                            wr_def.queue_runtime_event(id_da, new_stream_target, base_new)
                        return res

                    wr_def.runtime_event_publisher.flush = _counted_def_flush  # type: ignore[method-assign]
                    ob_def.acknowledge = _def_ack  # type: ignore[method-assign]

                    # Tick MUST return 4 (3 pre-existing on A + 1 on B), attempt A twice (initial + 1 relief),
                    # and leave A's newly arrived row in the queue for the next tick!
                    acked_total = wr_def.flush_pending_runtime_events()
                    assert injected_new[0] is True
                    assert a_flush_calls[0] == 2
                    assert acked_total == 4
                    assert ob_def.pending_count == 1
                    assert ob_def.pending_streams() == [(id_da.conversation_key, new_stream_target)]

                    with app.state.SessionLocal() as db:
                        assert (
                            db.scalar(
                                select(RuntimeEventRecord).where(
                                    RuntimeEventRecord.provider_event_id == f"prov-{new_ev_id}"
                                )
                            )
                            is None
                        )

                    # Next tick delivers A's new row cleanly!
                    ob_def.acknowledge = orig_ack_def  # type: ignore[method-assign]
                    wr_def.runtime_event_publisher.flush = orig_flush_def  # type: ignore[method-assign]
                    assert wr_def.flush_pending_runtime_events() == 1
                    assert ob_def.pending_count == 0
                    assert ob_def.health()["status"] == "healthy"
                finally:
                    wr_def.shutdown()

            # --- R9-3: Exact 4,096B recoverable single replacement failure + persistent failure observability ---
            bounds_4k = RuntimeOutboxBounds(max_events=32, max_disk_bytes=4096, max_event_bytes=4096)
            for failure_mode in ("single_permission_error", "persistent_os_error"):
                m_root = tmp_path / f"r10-marker-{failure_mode}-{backend}"
                ob_m = RuntimeEventOutbox(m_root, bounds=bounds_4k, backend=backend)
                ident_m = RuntimeConversationIdentity(
                    conversation_key=f"codex:r10-m-{failure_mode}",
                    provider="codex",
                    provider_scope_ref="default",
                    provider_conversation_ref=f"ref-r10-m-{failure_mode}",
                    provider_runtime_ref=f"ref-r10-m-{failure_mode}",
                    compat_session_id="sid-r10-az",
                    adapter_name="codex-app-server",
                    adapter_version="1",
                )
                ob_m.set_conversation_identity(ident_m)
                used_m0 = ob_m.health()["persisted_bytes"]
                tl_m = {
                    "event_id": f"r10-m-ev-{failure_mode}",
                    "provider_event_id": f"prov-r10-m-ev-{failure_mode}",
                    "event_type": "timeline.item",
                    "source": "provider_structured",
                    "payload_schema": "timeline.item.v1",
                    "observed_at": t0.isoformat(),
                    "payload": {"provider_item_id": "item-m", "provider_revision": 0, "text": ""},
                }
                if backend == "sqlite":
                    ov_m = (
                        len(json.dumps(tl_m, sort_keys=True, separators=(",", ":")).encode("utf-8"))
                        + len(ident_m.conversation_key.encode("utf-8"))
                        + len(b"main")
                        + 62
                    )
                    pad_m = 4096 - used_m0 - ov_m
                else:
                    p_state = json.loads((m_root / "outbox-v1.json").read_text(encoding="utf-8"))
                    p_state["entries"].append(
                        {
                            "conversation_key": ident_m.conversation_key,
                            "stream_id": "main",
                            "event": tl_m,
                            "assignment": None,
                        }
                    )
                    pad_m = 4096 - len(
                        json.dumps(p_state, sort_keys=True, separators=(",", ":")).encode("utf-8")
                    )
                tl_m["payload"]["text"] = "m" * pad_m
                ob_m.enqueue(ident_m.conversation_key, "main", tl_m)
                assert ob_m.health()["persisted_bytes"] == 4096

                real_replace = os.replace
                failed_replaces = [0]

                def _injected_replace(src: Any, dst: Any) -> None:
                    if Path(dst) == ob_m.sticky_degraded_path:
                        if failure_mode == "single_permission_error" and failed_replaces[0] == 0:
                            failed_replaces[0] += 1
                            raise PermissionError("simulated transient marker replace error")
                        if failure_mode == "persistent_os_error":
                            failed_replaces[0] += 1
                            raise PermissionError("simulated persistent marker replace error")
                    real_replace(src, dst)

                with monkeypatch.context() as mp_ctx:
                    mp_ctx.setattr(os, "replace", _injected_replace)
                    if failure_mode == "single_permission_error":
                        with pytest.raises(RuntimeOutboxFull):
                            ob_m.enqueue(ident_m.conversation_key, "main", _event("r10-m-rej-1"))
                        assert failed_replaces[0] == 1
                        assert ob_m.sticky_degraded_path.exists()
                        assert ob_m.health()["status"] == "degraded"
                        assert ob_m.health()["reason"] == "disk_bound"
                    else:
                        if backend == "sqlite":
                            mp_ctx.setattr(
                                ob_m,
                                "_upsert_sqlite_meta_key_locked",
                                lambda *_a, **_k: (_ for _ in ()).throw(OSError("simulated meta io failure")),
                            )
                        with pytest.raises(RuntimeOutboxError) as exc_info:
                            ob_m.enqueue(ident_m.conversation_key, "main", _event("r10-m-rej-2"))
                        assert not isinstance(exc_info.value, RuntimeOutboxFull)
                        assert failed_replaces[0] >= 3
                        assert ob_m.health()["status"] == "degraded"
                        assert ob_m.health()["reason"] == "persistence_failure"
                        assert ob_m.pending_count == 1
                        assert ob_m.health()["persisted_bytes"] == 4096
                ob_m.close()

                if failure_mode == "single_permission_error":
                    ob_m_re = RuntimeEventOutbox(m_root, bounds=bounds_4k, backend=backend)
                    try:
                        assert ob_m_re.pending_count == 1
                        assert ob_m_re.health()["persisted_bytes"] <= 4096
                        assert ob_m_re.health()["status"] == "degraded"
                        assert ob_m_re.health()["reason"] == "disk_bound"
                    finally:
                        ob_m_re.close()
    finally:
        app.state.db_engine.dispose()


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_g23_r11_stable_tick_entry_boundary_and_assigned_batch_replay_deferral(
    tmp_path: Path,
    backend: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from app.core.config import Settings
    from app.core.database import reset_database
    from app.factory import create_app
    from app.models import RuntimeEventRecord
    from agenthub_worker.runtime import WorkerRuntime
    from conftest import bootstrap_owner, create_worker

    monkeypatch.setenv("AGENTHUB_OUTBOX_BACKEND", backend)

    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / f'g23-r11-{backend}.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        runtime_fabric_enabled=True,
        runtime_fabric_shadow_enabled=False,
        file_transfer_dir=str(tmp_path / f"transfers-r11-{backend}"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as api_tc:
            bootstrap_owner(api_tc)
            w_info = create_worker(api_tc, f"w-g23-r11-{backend}")
            worker_id = w_info["worker"]["worker_id"]
            w_headers = {"Authorization": f"Bearer {w_info['worker_token']}"}
            hb = api_tc.post(
                f"/api/workers/{worker_id}/heartbeat",
                headers=w_headers,
                json={"status": "online", "capabilities": {"runtime_events_v1": True}},
            )
            assert hb.status_code == 200
            adv = hb.json()["runtime_fabric"]
            api_lock = threading.Lock()

            def _seed_session(sid: str) -> None:
                with api_lock:
                    r = api_tc.post(
                        "/api/internal/sessions/discovered",
                        headers=w_headers,
                        json={
                            "worker_id": worker_id,
                            "sessions": [
                                {
                                    "worker_id": worker_id,
                                    "session_id": sid,
                                    "backend": "codex",
                                    "workspace_root": "/tmp/ws",
                                    "project_name": "ws",
                                    "runtime_session_ref": sid,
                                }
                            ],
                        },
                    )
                assert r.status_code == 200, r.text

            class R11Bridge:
                def __init__(self) -> None:
                    self.open_requests = 0
                    self.outgoing_batches: list[tuple[int, str, list[str]]] = []
                    self.responses_log: list[tuple[int, dict[str, Any]]] = []
                    self.timeout_before_commit_first: set[str] = set()
                    self.timeout_after_commit_first: set[str] = set()
                    self.hold_after_commit_gates: dict[str, tuple[threading.Event, threading.Event]] = {}

                def heartbeat(self, _payload: Any) -> dict[str, Any]:
                    return {"runtime_fabric": adv}

                def open_runtime(self, payload: Any, *, previous_lease_token: str | None = None) -> dict[str, Any]:
                    self.open_requests += 1
                    hdrs = dict(w_headers)
                    if previous_lease_token:
                        hdrs["X-AgentHub-Runtime-Lease"] = previous_lease_token
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/open", headers=hdrs, json=payload)
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/open"),
                        )
                        raise httpx.HTTPStatusError("open error", request=resp.request, response=resp)
                    return r.json()

                def publish_runtime_events(self, payload: Any, *, lease_token: str) -> dict[str, Any]:
                    tid = threading.get_ident()
                    ev_ids = [str(ev["event_id"]) for ev in payload["events"]]
                    batch_id = str(payload["batch_id"])
                    self.outgoing_batches.append((tid, batch_id, ev_ids))
                    ev0 = ev_ids[0]
                    if ev0 in self.timeout_before_commit_first:
                        self.timeout_before_commit_first.discard(ev0)
                        raise httpx.ReadTimeout("simulated pre-commit timeout")
                    hdrs = {**w_headers, "X-AgentHub-Runtime-Lease": lease_token}
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/events", headers=hdrs, json=payload)
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/events"),
                        )
                        raise httpx.HTTPStatusError("events error", request=resp.request, response=resp)
                    body = r.json()
                    self.responses_log.append((tid, body))
                    gate = self.hold_after_commit_gates.get(ev0)
                    if gate is not None and not gate[1].is_set():
                        gate[0].set()
                        assert gate[1].wait(timeout=10.0)
                    if ev0 in self.timeout_after_commit_first:
                        self.timeout_after_commit_first.discard(ev0)
                        raise httpx.ReadTimeout("simulated post-commit timeout")
                    return body

            bridge = R11Bridge()

            def _pause_tick_after_snapshot(
                wr: WorkerRuntime,
            ) -> tuple[threading.Thread, threading.Event, threading.Event, list[int], list[int]]:
                ob = wr.runtime_event_outbox
                assert ob is not None
                orig_snap = ob.snapshot_pending_tick
                snap_done = threading.Event()
                snap_rel = threading.Event()
                tick_tid: list[int] = []
                tick_res: list[int] = []
                paused = [False]

                def _hooked_snap() -> tuple[list[RuntimeConversationIdentity], int]:
                    res = orig_snap()
                    if tick_tid and threading.get_ident() == tick_tid[0] and not paused[0]:
                        paused[0] = True
                        snap_done.set()
                        assert snap_rel.wait(timeout=10.0)
                    return res

                ob.snapshot_pending_tick = _hooked_snap  # type: ignore[method-assign]

                def _run_tick() -> None:
                    tick_tid.append(threading.get_ident())
                    try:
                        tick_res.append(wr.flush_pending_runtime_events())
                    finally:
                        ob.snapshot_pending_tick = orig_snap  # type: ignore[method-assign]

                th = threading.Thread(target=_run_tick)
                th.start()
                assert snap_done.wait(timeout=10.0)
                return th, snap_done, snap_rel, tick_tid, tick_res

            # --- Schedule 1 (Merge Blocker 1): Direct flush removes `entry`, `later-1` enqueued -> tick sends 0, returns 0 ---
            _seed_session("sid-r11-s1")
            ident_s1 = RuntimeConversationIdentity(
                conversation_key="codex:r11-s1",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r11-s1",
                provider_runtime_ref="ref-r11-s1",
                compat_session_id="sid-r11-s1",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            wr_s1 = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=tmp_path / f"r11-s1-{backend}",
            )
            assert wr_s1.runtime_event_outbox is not None
            try:
                wr_s1.runtime_fabric_enabled = True
                wr_s1.runtime_fabric_settings = adv
                wr_s1.queue_runtime_event(
                    ident_s1,
                    "s",
                    {
                        **_event("r11-s1-entry"),
                        "provider_event_id": "prov-r11-s1-entry",
                        "payload": {"execution": "running"},
                    },
                )
                th_1, _sd1, sr1, tid_1, res_1 = _pause_tick_after_snapshot(wr_s1)

                assert wr_s1.flush_runtime_events(ident_s1) == 1
                wr_s1.queue_runtime_event(
                    ident_s1,
                    "s",
                    {
                        **_event("r11-s1-later-1"),
                        "provider_event_id": "prov-r11-s1-later-1",
                        "payload": {"execution": "running"},
                    },
                )
                opens_before = bridge.open_requests
                batches_before = len(bridge.outgoing_batches)
                sr1.set()
                th_1.join(timeout=10.0)

                assert res_1 == [0]
                assert bridge.open_requests == opens_before
                assert bridge.outgoing_batches[batches_before:] == []
                assert wr_s1.runtime_event_outbox.pending_count == 1

                # Next tick delivers `later-1`!
                assert wr_s1.flush_pending_runtime_events() == 1
                assert bridge.outgoing_batches[-1][2] == ["r11-s1-later-1"]
                assert wr_s1.runtime_event_outbox.pending_count == 0
            finally:
                wr_s1.shutdown()

            # --- Schedules 2 & 3 (Merge Blocker 2, 7 later rows, pre-commit timeout & post-commit response loss) ---
            for loss_mode in ("timeout_before_commit", "response_lost_after_commit"):
                sid_2 = f"sid-r11-{loss_mode}"
                _seed_session(sid_2)
                ident_2 = RuntimeConversationIdentity(
                    conversation_key=f"codex:r11-{loss_mode}",
                    provider="codex",
                    provider_scope_ref="default",
                    provider_conversation_ref=f"ref-r11-{loss_mode}",
                    provider_runtime_ref=f"ref-r11-{loss_mode}",
                    compat_session_id=sid_2,
                    adapter_name="codex-app-server",
                    adapter_version="1",
                )
                wr_2 = WorkerRuntime(
                    client=bridge,
                    worker_id=worker_id,
                    workspace_roots=[tmp_path],
                    discover_capabilities=lambda: {"codex": True},
                    discover_sessions=lambda _roots: [],
                    runtime_event_state_dir=tmp_path / f"r11-{loss_mode}-{backend}",
                )
                assert wr_2.runtime_event_outbox is not None
                try:
                    wr_2.runtime_fabric_enabled = True
                    wr_2.runtime_fabric_settings = adv
                    entry_ev_id = f"r11-{loss_mode}-entry"
                    wr_2.queue_runtime_event(
                        ident_2,
                        "s",
                        {
                            **_event(entry_ev_id),
                            "provider_event_id": f"prov-{entry_ev_id}",
                            "payload": {"execution": "running"},
                        },
                    )
                    th_2, _sd2, sr2, _tid2, res_2 = _pause_tick_after_snapshot(wr_2)

                    expected_ids = [entry_ev_id]
                    for k in range(1, 8):
                        lid = f"r11-{loss_mode}-later-{k}"
                        expected_ids.append(lid)
                        wr_2.queue_runtime_event(
                            ident_2,
                            "s",
                            {
                                **_event(lid),
                                "provider_event_id": f"prov-{lid}",
                                "payload": {"execution": "running"},
                            },
                        )

                    if loss_mode == "timeout_before_commit":
                        bridge.timeout_before_commit_first.add(entry_ev_id)
                    else:
                        bridge.timeout_after_commit_first.add(entry_ev_id)

                    with pytest.raises(httpx.ReadTimeout):
                        wr_2.flush_runtime_events(ident_2)
                    _, direct_batch_id, direct_ev_ids = bridge.outgoing_batches[-1]
                    assert direct_ev_ids == expected_ids
                    assert wr_2.runtime_event_outbox.pending_count == 8

                    # Resume paused 1-row tick: MUST defer the 8-row assigned batch intact!
                    opens_b2 = bridge.open_requests
                    batches_b2 = len(bridge.outgoing_batches)
                    sr2.set()
                    th_2.join(timeout=10.0)

                    assert res_2 == [0]
                    assert bridge.open_requests == opens_b2
                    assert bridge.outgoing_batches[batches_b2:] == []
                    assert wr_2.runtime_event_outbox.pending_count == 8

                    # Next tick snapshots all 8 rows and replays the EXACT SAME batch_id and contents!
                    assert wr_2.flush_pending_runtime_events() == 8
                    _, replay_batch_id, replay_ev_ids = bridge.outgoing_batches[-1]
                    assert replay_batch_id == direct_batch_id
                    assert replay_ev_ids == expected_ids
                    expected_status = (
                        "accepted" if loss_mode == "timeout_before_commit" else "duplicate"
                    )
                    assert bridge.responses_log[-1][1]["status"] == expected_status
                    assert wr_2.runtime_event_outbox.pending_count == 0
                finally:
                    wr_2.shutdown()

            # --- Schedule 4 (Merge Blocker 2, 31 later rows, held successful response until tick finishes) ---
            _seed_session("sid-r11-held32")
            ident_32 = RuntimeConversationIdentity(
                conversation_key="codex:r11-held32",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r11-held32",
                provider_runtime_ref="ref-r11-held32",
                compat_session_id="sid-r11-held32",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            wr_32 = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=tmp_path / f"r11-held32-{backend}",
            )
            assert wr_32.runtime_event_outbox is not None
            try:
                wr_32.runtime_fabric_enabled = True
                wr_32.runtime_fabric_settings = adv
                e32_0 = "r11-held32-entry"
                wr_32.queue_runtime_event(
                    ident_32,
                    "s",
                    {
                        **_event(e32_0),
                        "provider_event_id": f"prov-{e32_0}",
                        "payload": {"execution": "running"},
                    },
                )
                th_32_tick, _sd32, sr32, tid_32_tick, res_32_tick = _pause_tick_after_snapshot(wr_32)

                expected_32_ids = [e32_0]
                for k in range(1, 32):
                    lid32 = f"r11-held32-later-{k}"
                    expected_32_ids.append(lid32)
                    wr_32.queue_runtime_event(
                        ident_32,
                        "s",
                        {
                            **_event(lid32),
                            "provider_event_id": f"prov-{lid32}",
                            "payload": {"execution": "running"},
                        },
                    )

                h32_enter, h32_rel = threading.Event(), threading.Event()
                bridge.hold_after_commit_gates[e32_0] = (h32_enter, h32_rel)
                direct_32_res: list[int] = []
                th_32_direct = threading.Thread(
                    target=lambda: direct_32_res.append(wr_32.flush_runtime_events(ident_32))
                )
                th_32_direct.start()
                assert h32_enter.wait(timeout=10.0)
                assert bridge.outgoing_batches[-1][2] == expected_32_ids

                # Resume 1-row tick WHILE direct flush holds the 32-row committed response!
                batches_b32 = len(bridge.outgoing_batches)
                sr32.set()
                th_32_tick.join(timeout=10.0)

                assert res_32_tick == [0]
                assert [b for b in bridge.outgoing_batches[batches_b32:] if b[0] == tid_32_tick[0]] == []
                assert wr_32.runtime_event_outbox.pending_count == 32

                # Release held direct caller -> acknowledges all 32 rows!
                h32_rel.set()
                th_32_direct.join(timeout=10.0)
                assert direct_32_res == [32]
                assert wr_32.runtime_event_outbox.pending_count == 0

                with app.state.SessionLocal() as db:
                    stored_32 = set(
                        db.scalars(
                            select(RuntimeEventRecord.provider_event_id).where(
                                RuntimeEventRecord.provider_event_id.in_(
                                    [f"prov-{eid}" for eid in expected_32_ids]
                                )
                            )
                        ).all()
                    )
                    assert len(stored_32) == 32
            finally:
                wr_32.shutdown()
    finally:
        app.state.db_engine.dispose()


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_g23_r12_stale_tick_cannot_reopen_retired_terminal_generation(
    tmp_path: Path,
    backend: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from app.core.config import Settings
    from app.core.database import reset_database
    from app.factory import create_app
    from app.models import (
        RuntimeConversation,
        RuntimeEventRecord,
        RuntimeInstance,
        RuntimeProjectionRecord,
    )
    from agenthub_worker.runtime import WorkerRuntime
    from conftest import bootstrap_owner, create_worker

    monkeypatch.setenv("AGENTHUB_OUTBOX_BACKEND", backend)

    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / f'g23-r12-{backend}.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        runtime_fabric_enabled=True,
        runtime_fabric_shadow_enabled=False,
        file_transfer_dir=str(tmp_path / f"transfers-r12-{backend}"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as api_tc:
            bootstrap_owner(api_tc)
            w_info = create_worker(api_tc, f"w-g23-r12-{backend}")
            worker_id = w_info["worker"]["worker_id"]
            w_headers = {"Authorization": f"Bearer {w_info['worker_token']}"}
            hb = api_tc.post(
                f"/api/workers/{worker_id}/heartbeat",
                headers=w_headers,
                json={"status": "online", "capabilities": {"runtime_events_v1": True}},
            )
            assert hb.status_code == 200
            adv = hb.json()["runtime_fabric"]
            api_lock = threading.Lock()

            def _seed_session(sid: str) -> None:
                with api_lock:
                    r = api_tc.post(
                        "/api/internal/sessions/discovered",
                        headers=w_headers,
                        json={
                            "worker_id": worker_id,
                            "sessions": [
                                {
                                    "worker_id": worker_id,
                                    "session_id": sid,
                                    "backend": "codex",
                                    "workspace_root": "/tmp/ws",
                                    "project_name": "ws",
                                    "runtime_session_ref": sid,
                                }
                            ],
                        },
                    )
                assert r.status_code == 200, r.text

            class R12Bridge:
                def __init__(self) -> None:
                    self.http_trace: list[tuple[str, int]] = []
                    self.hold_gates: dict[str, tuple[threading.Event, threading.Event]] = {}

                def heartbeat(self, _payload: Any) -> dict[str, Any]:
                    return {"runtime_fabric": adv}

                def open_runtime(self, payload: Any, *, previous_lease_token: str | None = None) -> dict[str, Any]:
                    hdrs = dict(w_headers)
                    if previous_lease_token:
                        hdrs["X-AgentHub-Runtime-Lease"] = previous_lease_token
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/open", headers=hdrs, json=payload)
                    self.http_trace.append(("open", r.status_code))
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/open"),
                        )
                        raise httpx.HTTPStatusError("open error", request=resp.request, response=resp)
                    return r.json()

                def publish_runtime_events(self, payload: Any, *, lease_token: str) -> dict[str, Any]:
                    ev0 = str(payload["events"][0]["event_id"])
                    hdrs = {**w_headers, "X-AgentHub-Runtime-Lease": lease_token}
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/events", headers=hdrs, json=payload)
                    self.http_trace.append(("events", r.status_code))
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/events"),
                        )
                        raise httpx.HTTPStatusError("events error", request=resp.request, response=resp)
                    body = r.json()
                    gate = self.hold_gates.get(ev0)
                    if gate is not None and not gate[1].is_set():
                        gate[0].set()
                        assert gate[1].wait(timeout=10.0)
                    return body

            bridge = R12Bridge()

            def _read_server_state(ref_str: str) -> tuple[int, str, str]:
                with app.state.SessionLocal() as db:
                    conv = db.scalar(
                        select(RuntimeConversation).where(
                            RuntimeConversation.provider_conversation_ref == ref_str
                        )
                    )
                    assert conv is not None
                    inst = db.scalar(
                        select(RuntimeInstance)
                        .where(
                            RuntimeInstance.conversation_id == conv.conversation_id,
                            RuntimeInstance.generation == conv.active_generation,
                        )
                    )
                    proj = db.get(RuntimeProjectionRecord, conv.conversation_id)
                    assert inst is not None and proj is not None
                    return int(conv.active_generation), str(inst.lifecycle_state), str(proj.execution_state)

            for pause_variant in ("before_ensure_open_with_next_turn", "inside_ensure_open_empty"):
                for repeat_idx in range(2):
                    tag = f"{pause_variant}-{repeat_idx}"
                    sid = f"sid-r12-{tag}"
                    ref = f"ref-r12-{tag}"
                    _seed_session(sid)
                    ident = RuntimeConversationIdentity(
                        conversation_key=f"codex:r12-{tag}",
                        provider="codex",
                        provider_scope_ref="default",
                        provider_conversation_ref=ref,
                        provider_runtime_ref=ref,
                        compat_session_id=sid,
                        adapter_name="codex-app-server",
                        adapter_version="1",
                    )
                    wr = WorkerRuntime(
                        client=bridge,
                        worker_id=worker_id,
                        workspace_roots=[tmp_path],
                        discover_capabilities=lambda: {"codex": True},
                        discover_sessions=lambda _roots: [],
                        runtime_event_state_dir=tmp_path / f"r12-{tag}-{backend}",
                    )
                    assert wr.runtime_event_outbox is not None and wr.runtime_event_publisher is not None
                    try:
                        wr.runtime_fabric_enabled = True
                        wr.runtime_fabric_settings = adv
                        ob = wr.runtime_event_outbox
                        pub = wr.runtime_event_publisher

                        # Complete generation 1 so the tested turn runs in generation 2!
                        wr.queue_runtime_event(
                            ident,
                            "s",
                            {
                                **_event(f"r12-g1-{tag}"),
                                "provider_event_id": f"prov-r12-g1-{tag}",
                                "payload": {"execution": "succeeded"},
                            },
                        )
                        assert wr.flush_runtime_events(ident) == 1
                        assert _read_server_state(ref) == (1, "terminal", "succeeded")

                        # Direct caller submits generation 2 terminal event; hold response after server commit!
                        g2_ev_id = f"r12-g2-term-{tag}"
                        hold_enter, hold_rel = threading.Event(), threading.Event()
                        bridge.hold_gates[g2_ev_id] = (hold_enter, hold_rel)
                        wr.queue_runtime_event(
                            ident,
                            "s",
                            {
                                **_event(g2_ev_id),
                                "provider_event_id": f"prov-{g2_ev_id}",
                                "payload": {"execution": "succeeded"},
                            },
                        )
                        direct_res: list[int] = []
                        th_direct = threading.Thread(
                            target=lambda: direct_res.append(wr.flush_runtime_events(ident))
                        )
                        th_direct.start()
                        assert hold_enter.wait(timeout=10.0)
                        assert _read_server_state(ref) == (2, "terminal", "succeeded")

                        tick_paused = threading.Event()
                        tick_rel = threading.Event()
                        tick_tid: list[int] = []
                        tick_res: list[int] = []
                        paused_flag = [False]

                        if pause_variant == "before_ensure_open_with_next_turn":
                            orig_ensure_open = pub._ensure_open

                            def _paused_ensure_open(*args: Any, **kwargs: Any) -> dict[str, Any]:
                                if (
                                    tick_tid
                                    and threading.get_ident() == tick_tid[0]
                                    and not paused_flag[0]
                                ):
                                    paused_flag[0] = True
                                    tick_paused.set()
                                    assert tick_rel.wait(timeout=10.0)
                                return orig_ensure_open(*args, **kwargs)

                            pub._ensure_open = _paused_ensure_open  # type: ignore[method-assign]
                        else:
                            orig_pcount = ob.pending_count_for_conversation

                            def _paused_pcount(ck: str) -> int:
                                cnt = orig_pcount(ck)
                                if (
                                    tick_tid
                                    and threading.get_ident() == tick_tid[0]
                                    and not paused_flag[0]
                                ):
                                    assert cnt == 1
                                    paused_flag[0] = True
                                    tick_paused.set()
                                    assert tick_rel.wait(timeout=10.0)
                                return cnt

                            ob.pending_count_for_conversation = _paused_pcount  # type: ignore[method-assign]

                        def _run_r12_tick() -> None:
                            tick_tid.append(threading.get_ident())
                            tick_res.append(wr.flush_pending_runtime_events())

                        th_tick = threading.Thread(target=_run_r12_tick)
                        th_tick.start()
                        assert tick_paused.wait(timeout=10.0)

                        # Release direct caller -> locally ACKs 1 and retires generation 2!
                        hold_rel.set()
                        th_direct.join(timeout=10.0)
                        assert direct_res == [1]
                        assert ob.runtime_binding(ident.conversation_key) is None

                        next_ev_id = f"r12-next-turn-{tag}"
                        if pause_variant == "before_ensure_open_with_next_turn":
                            wr.queue_runtime_event(
                                ident,
                                "s",
                                {
                                    **_event(next_ev_id),
                                    "provider_event_id": f"prov-{next_ev_id}",
                                    "payload": {"execution": "running"},
                                },
                            )

                        assert _read_server_state(ref) == (2, "terminal", "succeeded")
                        trace_idx = len(bridge.http_trace)

                        # Resume paused tick -> MUST issue ZERO HTTP requests and leave generation 2 terminal & succeeded!
                        tick_rel.set()
                        th_tick.join(timeout=10.0)

                        assert tick_res == [0]
                        assert bridge.http_trace[trace_idx:] == []
                        assert ob.runtime_binding(ident.conversation_key) is None
                        assert _read_server_state(ref) == (2, "terminal", "succeeded")

                        if pause_variant == "before_ensure_open_with_next_turn":
                            pub._ensure_open = orig_ensure_open  # type: ignore[method-assign]
                            assert ob.pending_count == 1
                            # Next eligible tick opens generation 3 and delivers `next-turn` at seq 1!
                            trace_next_idx = len(bridge.http_trace)
                            assert wr.flush_pending_runtime_events() == 1
                            assert bridge.http_trace[trace_next_idx:] == [("open", 200), ("events", 200)]
                            assert ob.pending_count == 0
                            assert _read_server_state(ref) == (3, "active", "running")
                            with app.state.SessionLocal() as db:
                                rec_nt = db.scalar(
                                    select(RuntimeEventRecord).where(
                                        RuntimeEventRecord.provider_event_id == f"prov-{next_ev_id}"
                                    )
                                )
                                assert rec_nt is not None and rec_nt.producer_seq == 1
                                inst_nt = db.get(RuntimeInstance, rec_nt.runtime_id)
                                assert inst_nt is not None and inst_nt.generation == 3
                        else:
                            ob.pending_count_for_conversation = orig_pcount  # type: ignore[method-assign]
                            assert ob.pending_count == 0
                    finally:
                        wr.shutdown()
    finally:
        app.state.db_engine.dispose()


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_g23_r13_due_renewal_coordinated_with_inflight_terminal_ack_and_lost_terminal_replay(
    tmp_path: Path,
    backend: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timezone
    import threading
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from app.core.config import Settings
    from app.core.database import reset_database
    from app.factory import create_app
    from app.models import (
        RuntimeConversation,
        RuntimeEventRecord,
        RuntimeInstance,
        RuntimeProjectionRecord,
        RuntimeWriterLease,
    )
    from agenthub_worker.runtime import WorkerRuntime
    from conftest import bootstrap_owner, create_worker

    monkeypatch.setenv("AGENTHUB_OUTBOX_BACKEND", backend)

    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / f'g23-r13-{backend}.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        runtime_fabric_enabled=True,
        runtime_fabric_shadow_enabled=False,
        file_transfer_dir=str(tmp_path / f"transfers-r13-{backend}"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as api_tc:
            bootstrap_owner(api_tc)
            w_info = create_worker(api_tc, f"w-g23-r13-{backend}")
            worker_id = w_info["worker"]["worker_id"]
            w_headers = {"Authorization": f"Bearer {w_info['worker_token']}"}
            hb = api_tc.post(
                f"/api/workers/{worker_id}/heartbeat",
                headers=w_headers,
                json={"status": "online", "capabilities": {"runtime_events_v1": True}},
            )
            assert hb.status_code == 200
            adv = hb.json()["runtime_fabric"]
            api_lock = threading.Lock()

            def _seed_session(sid: str) -> None:
                with api_lock:
                    r = api_tc.post(
                        "/api/internal/sessions/discovered",
                        headers=w_headers,
                        json={
                            "worker_id": worker_id,
                            "sessions": [
                                {
                                    "worker_id": worker_id,
                                    "session_id": sid,
                                    "backend": "codex",
                                    "workspace_root": "/tmp/ws",
                                    "project_name": "ws",
                                    "runtime_session_ref": sid,
                                }
                            ],
                        },
                    )
                assert r.status_code == 200, r.text

            class R13Bridge:
                def __init__(self) -> None:
                    self.http_trace: list[tuple[str, int]] = []
                    self.hold_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
                    self.timeout_after_commit_ids: set[str] = set()

                def heartbeat(self, _payload: Any) -> dict[str, Any]:
                    return {"runtime_fabric": adv}

                def open_runtime(self, payload: Any, *, previous_lease_token: str | None = None) -> dict[str, Any]:
                    hdrs = dict(w_headers)
                    if previous_lease_token:
                        hdrs["X-AgentHub-Runtime-Lease"] = previous_lease_token
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/open", headers=hdrs, json=payload)
                    self.http_trace.append(("open", r.status_code))
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/open"),
                        )
                        raise httpx.HTTPStatusError("open error", request=resp.request, response=resp)
                    return r.json()

                def publish_runtime_events(self, payload: Any, *, lease_token: str) -> dict[str, Any]:
                    ev0 = str(payload["events"][0]["event_id"])
                    hdrs = {**w_headers, "X-AgentHub-Runtime-Lease": lease_token}
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/events", headers=hdrs, json=payload)
                    self.http_trace.append(("events", r.status_code))
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/events"),
                        )
                        raise httpx.HTTPStatusError("events error", request=resp.request, response=resp)
                    body = r.json()
                    gate = self.hold_gates.get(ev0)
                    if gate is not None and not gate[1].is_set():
                        gate[0].set()
                        assert gate[1].wait(timeout=10.0)
                    if ev0 in self.timeout_after_commit_ids:
                        self.timeout_after_commit_ids.discard(ev0)
                        raise httpx.ReadTimeout("simulated lost terminal response")
                    return body

            bridge = R13Bridge()

            def _gen2_state_and_leases(ref_str: str) -> tuple[int, str, str, list[tuple[int, str | None]]]:
                with app.state.SessionLocal() as db:
                    conv = db.scalar(
                        select(RuntimeConversation).where(
                            RuntimeConversation.provider_conversation_ref == ref_str
                        )
                    )
                    assert conv is not None
                    inst2 = db.scalar(
                        select(RuntimeInstance).where(
                            RuntimeInstance.conversation_id == conv.conversation_id,
                            RuntimeInstance.generation == 2,
                        )
                    )
                    cur_inst = db.scalar(
                        select(RuntimeInstance).where(
                            RuntimeInstance.conversation_id == conv.conversation_id,
                            RuntimeInstance.generation == conv.active_generation,
                        )
                    )
                    proj = db.get(RuntimeProjectionRecord, conv.conversation_id)
                    assert inst2 is not None and cur_inst is not None and proj is not None
                    leases = db.scalars(
                        select(RuntimeWriterLease)
                        .where(RuntimeWriterLease.runtime_id == inst2.runtime_id)
                        .order_by(RuntimeWriterLease.lease_revision.asc())
                    ).all()
                    return (
                        int(conv.active_generation),
                        str(cur_inst.lifecycle_state),
                        str(proj.execution_state),
                        [(int(ls.lease_revision), ls.revocation_reason) for ls in leases],
                    )

            # --- Part 1: Due-renewal paused after 3rd `snapshot_open_decision` read (empty & next-turn, x2) ---
            for queue_mode in ("empty", "with_next_turn"):
                for rep in range(2):
                    tag = f"{queue_mode}-{rep}"
                    sid = f"sid-r13-{tag}"
                    ref = f"ref-r13-{tag}"
                    _seed_session(sid)
                    ident = RuntimeConversationIdentity(
                        conversation_key=f"codex:r13-{tag}",
                        provider="codex",
                        provider_scope_ref="default",
                        provider_conversation_ref=ref,
                        provider_runtime_ref=ref,
                        compat_session_id=sid,
                        adapter_name="codex-app-server",
                        adapter_version="1",
                    )
                    wr = WorkerRuntime(
                        client=bridge,
                        worker_id=worker_id,
                        workspace_roots=[tmp_path],
                        discover_capabilities=lambda: {"codex": True},
                        discover_sessions=lambda _roots: [],
                        runtime_event_state_dir=tmp_path / f"r13-{tag}-{backend}",
                    )
                    assert wr.runtime_event_outbox is not None and wr.runtime_event_publisher is not None
                    try:
                        wr.runtime_fabric_enabled = True
                        wr.runtime_fabric_settings = adv
                        ob = wr.runtime_event_outbox
                        pub = wr.runtime_event_publisher

                        # Complete generation 1 so active turn is generation 2
                        wr.queue_runtime_event(
                            ident,
                            "s",
                            {
                                **_event(f"r13-g1-{tag}"),
                                "provider_event_id": f"prov-r13-g1-{tag}",
                                "payload": {"execution": "succeeded"},
                            },
                        )
                        assert wr.flush_runtime_events(ident) == 1

                        # Direct caller submits generation 2 terminal event; hold response in flight!
                        g2_ev = f"r13-g2-term-{tag}"
                        h_enter, h_rel = threading.Event(), threading.Event()
                        bridge.hold_gates[g2_ev] = (h_enter, h_rel)
                        wr.queue_runtime_event(
                            ident,
                            "s",
                            {
                                **_event(g2_ev),
                                "provider_event_id": f"prov-{g2_ev}",
                                "payload": {"execution": "succeeded"},
                            },
                        )
                        d_res: list[int] = []
                        th_d = threading.Thread(
                            target=lambda: d_res.append(wr.flush_runtime_events(ident))
                        )
                        th_d.start()
                        assert h_enter.wait(timeout=10.0)

                        # Advance publisher clock to server-issued `lease_renew_by` so renewal is due!
                        b_gen2 = ob.runtime_binding(ident.conversation_key)
                        assert b_gen2 is not None and b_gen2["generation"] == 2
                        renew_dt = datetime.fromisoformat(
                            str(b_gen2["lease_renew_by"]).replace("Z", "+00:00")
                        )
                        pub.clock = lambda dt=renew_dt: dt
                        assert _gen2_state_and_leases(ref) == (
                            2,
                            "terminal",
                            "succeeded",
                            [(1, "runtime_terminal")],
                        )

                        # Also verify an unpaused tick while terminal response is still in flight sends 0 requests!
                        unpaused_idx = len(bridge.http_trace)
                        assert wr.flush_pending_runtime_events() == 0
                        assert bridge.http_trace[unpaused_idx:] == []
                        assert _gen2_state_and_leases(ref) == (
                            2,
                            "terminal",
                            "succeeded",
                            [(1, "runtime_terminal")],
                        )

                        # Now pause tick immediately after its 3rd real `snapshot_open_decision` read!
                        orig_snap_open = ob.snapshot_open_decision
                        snap_calls = [0]
                        t_tid: list[int] = []
                        t_res: list[int] = []
                        p3_enter, p3_rel = threading.Event(), threading.Event()

                        def _hooked_snap_open(*args: Any, **kwargs: Any) -> tuple[dict[str, Any] | None, bool]:
                            res = orig_snap_open(*args, **kwargs)
                            if t_tid and threading.get_ident() == t_tid[0]:
                                snap_calls[0] += 1
                                if snap_calls[0] == 3:
                                    p3_enter.set()
                                    assert p3_rel.wait(timeout=10.0)
                            return res

                        ob.snapshot_open_decision = _hooked_snap_open  # type: ignore[method-assign]

                        def _run_t() -> None:
                            t_tid.append(threading.get_ident())
                            t_res.append(wr.flush_pending_runtime_events())

                        th_t = threading.Thread(target=_run_t)
                        th_t.start()
                        assert p3_enter.wait(timeout=10.0)

                        # Direct caller applies ACK, empties outbox, and retires generation 2!
                        h_rel.set()
                        th_d.join(timeout=10.0)
                        assert d_res == [1]
                        assert ob.runtime_binding(ident.conversation_key) is None

                        nt_id = f"r13-nt-{tag}"
                        if queue_mode == "with_next_turn":
                            wr.queue_runtime_event(
                                ident,
                                "s",
                                {
                                    **_event(nt_id),
                                    "provider_event_id": f"prov-{nt_id}",
                                    "payload": {"execution": "running"},
                                },
                            )

                        trace_before_resume = len(bridge.http_trace)
                        p3_rel.set()
                        th_t.join(timeout=10.0)
                        ob.snapshot_open_decision = orig_snap_open  # type: ignore[method-assign]

                        # Stale tick MUST make ZERO HTTP requests and keep Gen 2 lease history at revision 1!
                        assert t_res == [0]
                        assert bridge.http_trace[trace_before_resume:] == []
                        assert ob.runtime_binding(ident.conversation_key) is None
                        assert _gen2_state_and_leases(ref) == (
                            2,
                            "terminal",
                            "succeeded",
                            [(1, "runtime_terminal")],
                        )

                        if queue_mode == "empty":
                            assert ob.pending_count == 0
                        else:
                            assert ob.pending_count == 1
                            pub.clock = lambda: datetime.now(timezone.utc)
                            nxt_idx = len(bridge.http_trace)
                            assert wr.flush_pending_runtime_events() == 1
                            assert bridge.http_trace[nxt_idx:] == [("open", 200), ("events", 200)]
                            assert ob.pending_count == 0
                            assert _gen2_state_and_leases(ref) == (
                                3,
                                "active",
                                "running",
                                [(1, "runtime_terminal")],
                            )
                            with app.state.SessionLocal() as db:
                                rec_nt = db.scalar(
                                    select(RuntimeEventRecord).where(
                                        RuntimeEventRecord.provider_event_id == f"prov-{nt_id}"
                                    )
                                )
                                assert rec_nt is not None and rec_nt.producer_seq == 1
                                inst_nt = db.get(RuntimeInstance, rec_nt.runtime_id)
                                assert inst_nt is not None and inst_nt.generation == 3
                    finally:
                        wr.shutdown()

            # --- Part 2: Preserve due-renewal terminal replay when terminal response is genuinely lost! ---
            _seed_session("sid-r13-lost-term")
            ident_lost = RuntimeConversationIdentity(
                conversation_key="codex:r13-lost-term",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r13-lost-term",
                provider_runtime_ref="ref-r13-lost-term",
                compat_session_id="sid-r13-lost-term",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            wr_lost = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=tmp_path / f"r13-lost-term-{backend}",
            )
            assert wr_lost.runtime_event_outbox is not None and wr_lost.runtime_event_publisher is not None
            try:
                wr_lost.runtime_fabric_enabled = True
                wr_lost.runtime_fabric_settings = adv
                wr_lost.queue_runtime_event(
                    ident_lost,
                    "s",
                    {
                        **_event("r13-lost-g1"),
                        "provider_event_id": "prov-r13-lost-g1",
                        "payload": {"execution": "succeeded"},
                    },
                )
                assert wr_lost.flush_runtime_events(ident_lost) == 1

                lost_ev = "r13-lost-g2-term"
                bridge.timeout_after_commit_ids.add(lost_ev)
                wr_lost.queue_runtime_event(
                    ident_lost,
                    "s",
                    {
                        **_event(lost_ev),
                        "provider_event_id": "prov-r13-lost-g2-term",
                        "payload": {"execution": "succeeded"},
                    },
                )
                with pytest.raises(httpx.ReadTimeout):
                    wr_lost.flush_runtime_events(ident_lost)
                assert wr_lost.runtime_event_outbox.pending_count == 1

                b_lost = wr_lost.runtime_event_outbox.runtime_binding(ident_lost.conversation_key)
                assert b_lost is not None and b_lost["generation"] == 2
                renew_lost_dt = datetime.fromisoformat(
                    str(b_lost["lease_renew_by"]).replace("Z", "+00:00")
                )
                wr_lost.runtime_event_publisher.clock = lambda dt=renew_lost_dt: dt

                replay_idx = len(bridge.http_trace)
                assert wr_lost.flush_pending_runtime_events() == 1
                assert bridge.http_trace[replay_idx:] == [("open", 200), ("events", 200)]
                assert wr_lost.runtime_event_outbox.pending_count == 0
                assert wr_lost.runtime_event_outbox.runtime_binding(ident_lost.conversation_key) is None
                assert _gen2_state_and_leases("ref-r13-lost-term") == (
                    2,
                    "terminal",
                    "succeeded",
                    [(1, "runtime_terminal"), (2, "terminal_replay")],
                )
            finally:
                wr_lost.shutdown()
    finally:
        app.state.db_engine.dispose()


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_g23_r14_send_renewal_ordering_nonterminal_ack_drain_and_workspace_prepare_settlement(
    tmp_path: Path,
    backend: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timezone
    import os
    import subprocess
    import threading
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from app.core.config import Settings
    from app.core.database import reset_database
    from app.core.json import dumps_json
    from app.core.resource_access import grant_worker_creator
    from app.factory import create_app
    from app.models import (
        AgentSession,
        Event,
        Job,
        RuntimeConversation,
        RuntimeEventRecord,
        RuntimeInstance,
        RuntimeProjectionRecord,
        RuntimeWriterLease,
        User,
        Worker,
        WorkspaceBinding,
        utcnow,
    )
    from agenthub_worker.codex_app_server import _runtime_identity
    from agenthub_worker.runtime import WorkerRuntime
    from agenthub_worker.runtime_events import RuntimePreparationDeferred
    from agenthub_worker.strict_process import strict_process_supported
    from conftest import auth_headers, bootstrap_owner, create_worker

    monkeypatch.setenv("AGENTHUB_OUTBOX_BACKEND", backend)

    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / f'g23-r14-{backend}.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        runtime_fabric_enabled=True,
        runtime_fabric_shadow_enabled=False,
        work_graph_v2_api_enabled=True,
        work_graph_v2_canonical_writes_enabled=True,
        orchestration_v1_api_enabled=True,
        orchestration_v1_writes_enabled=True,
        file_transfer_dir=str(tmp_path / f"transfers-r14-{backend}"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as api_tc:
            owner_info = bootstrap_owner(api_tc)
            u_headers = auth_headers(owner_info)
            w_info = create_worker(api_tc, f"w-g23-r14-{backend}")
            worker_id = w_info["worker"]["worker_id"]
            w_headers = {"Authorization": f"Bearer {w_info['worker_token']}"}
            hb = api_tc.post(
                f"/api/workers/{worker_id}/heartbeat",
                headers=w_headers,
                json={"status": "online", "capabilities": {"runtime_events_v1": True}},
            )
            assert hb.status_code == 200
            adv = hb.json()["runtime_fabric"]
            api_lock = threading.Lock()

            def _seed_session(sid: str, *, ws_root: str = "/tmp/ws", r_ref: str | None = None) -> None:
                with api_lock:
                    r = api_tc.post(
                        "/api/internal/sessions/discovered",
                        headers=w_headers,
                        json={
                            "worker_id": worker_id,
                            "sessions": [
                                {
                                    "worker_id": worker_id,
                                    "session_id": sid,
                                    "backend": "codex",
                                    "workspace_root": ws_root,
                                    "project_name": "ws",
                                    "runtime_session_ref": r_ref or sid,
                                }
                            ],
                        },
                    )
                assert r.status_code == 200, r.text

            class R14Bridge:
                def __init__(self) -> None:
                    self.http_trace: list[tuple[str, int]] = []
                    self.sent_lease_tokens: list[str] = []
                    self.hold_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
                    self.claimed_jobs_log: list[str] = []
                    self.completed_jobs_log: list[str] = []
                    self.failed_jobs_log: list[tuple[str, str]] = []

                def heartbeat(self, _payload: Any) -> dict[str, Any]:
                    return {"runtime_fabric": adv}

                def open_runtime(self, payload: Any, *, previous_lease_token: str | None = None) -> dict[str, Any]:
                    hdrs = dict(w_headers)
                    if previous_lease_token:
                        hdrs["X-AgentHub-Runtime-Lease"] = previous_lease_token
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/open", headers=hdrs, json=payload)
                    self.http_trace.append(("open", r.status_code))
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/open"),
                        )
                        raise httpx.HTTPStatusError("open error", request=resp.request, response=resp)
                    return r.json()

                def publish_runtime_events(self, payload: Any, *, lease_token: str) -> dict[str, Any]:
                    ev0 = str(payload["events"][0]["event_id"])
                    self.sent_lease_tokens.append(lease_token)
                    hdrs = {**w_headers, "X-AgentHub-Runtime-Lease": lease_token}
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/events", headers=hdrs, json=payload)
                    self.http_trace.append(("events", r.status_code))
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/events"),
                        )
                        raise httpx.HTTPStatusError("events error", request=resp.request, response=resp)
                    body = r.json()
                    gate = self.hold_gates.get(ev0)
                    if gate is not None and not gate[1].is_set():
                        gate[0].set()
                        assert gate[1].wait(timeout=10.0)
                    return body

                def claim_job(self) -> dict[str, Any] | None:
                    with api_lock:
                        r = api_tc.post(
                            "/api/internal/jobs/claim",
                            headers=w_headers,
                            json={"worker_id": worker_id},
                        )
                    if r.status_code == 204:
                        return None
                    assert r.status_code == 200, r.text
                    job = r.json()["job"]
                    self.claimed_jobs_log.append(str(job["job_id"]))
                    return job

                def complete_job(self, job_id: str, result_text: str) -> None:
                    with api_lock:
                        r = api_tc.post(
                            f"/api/internal/jobs/{job_id}/complete",
                            headers=w_headers,
                            json={"worker_id": worker_id, "result_text": result_text},
                        )
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", f"http://test/jobs/{job_id}/complete"),
                        )
                        raise httpx.HTTPStatusError("complete error", request=resp.request, response=resp)
                    self.completed_jobs_log.append(job_id)

                def fail_job(self, job_id: str, error_text: str) -> None:
                    self.failed_jobs_log.append((job_id, error_text))
                    with api_lock:
                        api_tc.post(
                            f"/api/internal/jobs/{job_id}/fail",
                            headers=w_headers,
                            json={"worker_id": worker_id, "error_text": error_text},
                        )

            bridge = R14Bridge()

            def _gen_and_leases(
                ref_str: str, *, gen_num: int
            ) -> tuple[int, str, str, list[tuple[int, str | None]]]:
                with app.state.SessionLocal() as db:
                    conv = db.scalar(
                        select(RuntimeConversation).where(
                            RuntimeConversation.provider_conversation_ref == ref_str
                        )
                    )
                    assert conv is not None
                    target_inst = db.scalar(
                        select(RuntimeInstance).where(
                            RuntimeInstance.conversation_id == conv.conversation_id,
                            RuntimeInstance.generation == gen_num,
                        )
                    )
                    cur_inst = db.scalar(
                        select(RuntimeInstance).where(
                            RuntimeInstance.conversation_id == conv.conversation_id,
                            RuntimeInstance.generation == conv.active_generation,
                        )
                    )
                    proj = db.get(RuntimeProjectionRecord, conv.conversation_id)
                    assert target_inst is not None and cur_inst is not None and proj is not None
                    leases = db.scalars(
                        select(RuntimeWriterLease)
                        .where(RuntimeWriterLease.runtime_id == target_inst.runtime_id)
                        .order_by(RuntimeWriterLease.lease_revision.asc())
                    ).all()
                    return (
                        int(conv.active_generation),
                        str(cur_inst.lifecycle_state),
                        str(proj.execution_state),
                        [(int(ls.lease_revision), ls.revocation_reason) for ls in leases],
                    )

            # --- R13-1: Terminal send starting AFTER renewal checks in-flight count (both pause points x empty/arrival) ---
            for pause_pt in ("after_verify_coherent", "after_inflight_before_verify"):
                for q_mode in ("empty", "with_next_turn"):
                    tag = f"f1-{pause_pt}-{q_mode}"
                    sid = f"sid-r14-{tag}"
                    ref = f"ref-r14-{tag}"
                    _seed_session(sid)
                    ident = RuntimeConversationIdentity(
                        conversation_key=f"codex:r14-{tag}",
                        provider="codex",
                        provider_scope_ref="default",
                        provider_conversation_ref=ref,
                        provider_runtime_ref=ref,
                        compat_session_id=sid,
                        adapter_name="codex-app-server",
                        adapter_version="1",
                    )
                    wr = WorkerRuntime(
                        client=bridge,
                        worker_id=worker_id,
                        workspace_roots=[tmp_path],
                        discover_capabilities=lambda: {"codex": True},
                        discover_sessions=lambda _roots: [],
                        runtime_event_state_dir=tmp_path / f"r14-{tag}-{backend}",
                    )
                    assert wr.runtime_event_outbox is not None and wr.runtime_event_publisher is not None
                    try:
                        wr.runtime_fabric_enabled = True
                        wr.runtime_fabric_settings = adv
                        ob = wr.runtime_event_outbox
                        pub = wr.runtime_event_publisher

                        # Complete Gen 1 -> open Gen 2
                        wr.queue_runtime_event(
                            ident,
                            "s",
                            {
                                **_event(f"r14-g1-{tag}"),
                                "provider_event_id": f"prov-r14-g1-{tag}",
                                "payload": {"execution": "succeeded"},
                            },
                        )
                        assert wr.flush_runtime_events(ident) == 1
                        wr.prepare_runtime(ident)
                        b_g2 = ob.runtime_binding(ident.conversation_key)
                        assert b_g2 is not None and b_g2["generation"] == 2

                        # Queue Gen 2 terminal event; pause direct caller right after prepare_batch (before send registration)!
                        g2_term = f"r14-g2-term-{tag}"
                        wr.queue_runtime_event(
                            ident,
                            "s",
                            {
                                **_event(g2_term),
                                "provider_event_id": f"prov-{g2_term}",
                                "payload": {"execution": "succeeded"},
                            },
                        )
                        d_prep_done, d_prep_rel = threading.Event(), threading.Event()
                        h_commit_enter, h_commit_rel = threading.Event(), threading.Event()
                        bridge.hold_gates[g2_term] = (h_commit_enter, h_commit_rel)
                        d_tid: list[int] = []
                        d_res: list[int] = []
                        d_paused_once = [False]
                        orig_prep = ob.prepare_batch

                        def _hooked_prep(*args: Any, **kwargs: Any) -> dict[str, Any] | None:
                            batch = orig_prep(*args, **kwargs)
                            if d_tid and threading.get_ident() == d_tid[0] and not d_paused_once[0]:
                                d_paused_once[0] = True
                                d_prep_done.set()
                                assert d_prep_rel.wait(timeout=10.0)
                            return batch

                        ob.prepare_batch = _hooked_prep  # type: ignore[method-assign]

                        def _run_d() -> None:
                            d_tid.append(threading.get_ident())
                            d_res.append(pub.flush(ident, adv, max_events_to_send=1))

                        th_d = threading.Thread(target=_run_d)
                        th_d.start()
                        assert d_prep_done.wait(timeout=10.0)
                        ob.prepare_batch = orig_prep  # type: ignore[method-assign]

                        # Advance clock to `lease_renew_by` and pause tick at the requested pause point!
                        renew_dt = datetime.fromisoformat(
                            str(b_g2["lease_renew_by"]).replace("Z", "+00:00")
                        )
                        pub.clock = lambda dt=renew_dt: dt
                        t_tid: list[int] = []
                        t_res: list[int] = []
                        t_paused, t_rel = threading.Event(), threading.Event()
                        t_flag = [False]

                        if pause_pt == "after_verify_coherent":
                            orig_ver = ob._verify_open_dispatch_coherent

                            def _hooked_ver(*args: Any, **kwargs: Any) -> bool:
                                ok = orig_ver(*args, **kwargs)
                                if t_tid and threading.get_ident() == t_tid[0] and not t_flag[0]:
                                    assert ok is True
                                    t_flag[0] = True
                                    t_paused.set()
                                    assert t_rel.wait(timeout=10.0)
                                return ok

                            ob._verify_open_dispatch_coherent = _hooked_ver  # type: ignore[method-assign]
                        else:
                            orig_inf = pub._is_terminal_send_in_flight

                            def _hooked_inf(ck: str) -> bool:
                                val = orig_inf(ck)
                                if t_tid and threading.get_ident() == t_tid[0] and not t_flag[0]:
                                    assert val is False
                                    t_flag[0] = True
                                    t_paused.set()
                                    assert t_rel.wait(timeout=10.0)
                                return val

                            pub._is_terminal_send_in_flight = _hooked_inf  # type: ignore[method-assign]

                        def _run_t() -> None:
                            t_tid.append(threading.get_ident())
                            t_res.append(wr.flush_pending_runtime_events())

                        th_t = threading.Thread(target=_run_t)
                        th_t.start()
                        assert t_paused.wait(timeout=10.0)

                        # Release direct caller so it registers terminal send and commits on server, holding response!
                        d_prep_rel.set()
                        assert h_commit_enter.wait(timeout=10.0)
                        assert pub._terminal_sends_in_flight.get(ident.conversation_key, 0) == 1

                        if q_mode == "with_next_turn":
                            wr.queue_runtime_event(
                                ident,
                                "s",
                                {
                                    **_event(f"r14-nt-{tag}"),
                                    "provider_event_id": f"prov-r14-nt-{tag}",
                                    "payload": {"execution": "running"},
                                },
                            )

                        # Resume tick while terminal response is in flight -> MUST send ZERO HTTP requests!
                        trace_idx = len(bridge.http_trace)
                        t_rel.set()
                        th_t.join(timeout=10.0)
                        if pause_pt == "after_verify_coherent":
                            ob._verify_open_dispatch_coherent = orig_ver  # type: ignore[method-assign]
                        else:
                            pub._is_terminal_send_in_flight = orig_inf  # type: ignore[method-assign]

                        assert t_res == [0]
                        assert bridge.http_trace[trace_idx:] == []
                        assert _gen_and_leases(ref, gen_num=2) == (
                            2,
                            "terminal",
                            "succeeded",
                            [(1, "runtime_terminal")],
                        )

                        # Release direct caller -> ACKs 1 and retires Gen 2!
                        h_commit_rel.set()
                        th_d.join(timeout=10.0)
                        assert d_res == [1]
                        assert ob.runtime_binding(ident.conversation_key) is None

                        if q_mode == "empty":
                            assert ob.pending_count == 0
                        else:
                            assert ob.pending_count == 1
                            pub.clock = lambda: datetime.now(timezone.utc)
                            assert wr.flush_pending_runtime_events() == 1
                            assert ob.pending_count == 0
                            assert _gen_and_leases(ref, gen_num=2)[3] == [(1, "runtime_terminal")]
                            with app.state.SessionLocal() as db:
                                rec_nt = db.scalar(
                                    select(RuntimeEventRecord).where(
                                        RuntimeEventRecord.provider_event_id == f"prov-r14-nt-{tag}"
                                    )
                                )
                                assert rec_nt is not None and rec_nt.producer_seq == 1
                                inst_nt = db.get(RuntimeInstance, rec_nt.runtime_id)
                                assert inst_nt is not None and inst_nt.generation == 3
                    finally:
                        wr.shutdown()

            # --- R13-1c: Prepared sender yielding to renewal revalidates its binding before sending ---
            _seed_session("sid-r14-reval")
            ident_rv = RuntimeConversationIdentity(
                conversation_key="codex:r14-reval",
                provider="codex",
                provider_scope_ref="default",
                provider_conversation_ref="ref-r14-reval",
                provider_runtime_ref="ref-r14-reval",
                compat_session_id="sid-r14-reval",
                adapter_name="codex-app-server",
                adapter_version="1",
            )
            wr_rv = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=tmp_path / f"r14-reval-{backend}",
            )
            assert wr_rv.runtime_event_outbox is not None and wr_rv.runtime_event_publisher is not None
            try:
                wr_rv.runtime_fabric_enabled = True
                wr_rv.runtime_fabric_settings = adv
                ob_rv = wr_rv.runtime_event_outbox
                pub_rv = wr_rv.runtime_event_publisher
                wr_rv.prepare_runtime(ident_rv)
                b_l1 = ob_rv.runtime_binding(ident_rv.conversation_key)
                assert b_l1 is not None
                token_l1 = str(b_l1["lease_token"])

                wr_rv.queue_runtime_event(
                    ident_rv,
                    "s",
                    {
                        **_event("r14-rv-ev"),
                        "provider_event_id": "prov-r14-rv-ev",
                        "payload": {"execution": "running"},
                    },
                )
                rv_prep_done, rv_prep_rel = threading.Event(), threading.Event()
                rv_tid: list[int] = []
                rv_res: list[int] = []
                rv_once = [False]
                orig_rv_prep = ob_rv.prepare_batch

                def _rv_prep(*args: Any, **kwargs: Any) -> dict[str, Any] | None:
                    b = orig_rv_prep(*args, **kwargs)
                    if rv_tid and threading.get_ident() == rv_tid[0] and not rv_once[0]:
                        rv_once[0] = True
                        rv_prep_done.set()
                        assert rv_prep_rel.wait(timeout=10.0)
                    return b

                ob_rv.prepare_batch = _rv_prep  # type: ignore[method-assign]
                th_rv = threading.Thread(
                    target=lambda: (
                        rv_tid.append(threading.get_ident()),
                        rv_res.append(wr_rv.flush_runtime_events(ident_rv)),
                    )
                )
                th_rv.start()
                assert rv_prep_done.wait(timeout=10.0)
                ob_rv.prepare_batch = orig_rv_prep  # type: ignore[method-assign]

                # Advance clock so renewal rotates lease from L1 -> L2 while sender is paused after prepare_batch!
                rv_renew_dt = datetime.fromisoformat(
                    str(b_l1["lease_renew_by"]).replace("Z", "+00:00")
                )
                pub_rv.clock = lambda dt=rv_renew_dt: dt
                wr_rv.prepare_runtime(ident_rv)
                b_l2 = ob_rv.runtime_binding(ident_rv.conversation_key)
                assert b_l2 is not None and str(b_l2["lease_token"]) != token_l1
                token_l2 = str(b_l2["lease_token"])
                pub_rv.clock = lambda: datetime.now(timezone.utc)

                tok_idx = len(bridge.sent_lease_tokens)
                rv_prep_rel.set()
                th_rv.join(timeout=10.0)
                assert rv_res == [1]
                assert bridge.sent_lease_tokens[tok_idx:] == [token_l2]
                assert ob_rv.pending_count == 0
            finally:
                wr_rv.shutdown()

            # --- R13-2: Nonterminal ACK draining last eligible row before renewal dispatch (empty & later row) ---
            for nt_mode in ("empty", "with_later_row"):
                tag2 = f"f2-{nt_mode}"
                sid2 = f"sid-r14-{tag2}"
                ref2 = f"ref-r14-{tag2}"
                _seed_session(sid2)
                ident2 = RuntimeConversationIdentity(
                    conversation_key=f"codex:r14-{tag2}",
                    provider="codex",
                    provider_scope_ref="default",
                    provider_conversation_ref=ref2,
                    provider_runtime_ref=ref2,
                    compat_session_id=sid2,
                    adapter_name="codex-app-server",
                    adapter_version="1",
                )
                wr2 = WorkerRuntime(
                    client=bridge,
                    worker_id=worker_id,
                    workspace_roots=[tmp_path],
                    discover_capabilities=lambda: {"codex": True},
                    discover_sessions=lambda _roots: [],
                    runtime_event_state_dir=tmp_path / f"r14-{tag2}-{backend}",
                )
                assert wr2.runtime_event_outbox is not None and wr2.runtime_event_publisher is not None
                try:
                    wr2.runtime_fabric_enabled = True
                    wr2.runtime_fabric_settings = adv
                    ob2 = wr2.runtime_event_outbox
                    pub2 = wr2.runtime_event_publisher

                    ev2_id = f"r14-nonterm-{tag2}"
                    h2_enter, h2_rel = threading.Event(), threading.Event()
                    bridge.hold_gates[ev2_id] = (h2_enter, h2_rel)
                    wr2.queue_runtime_event(
                        ident2,
                        "s",
                        {
                            **_event(ev2_id),
                            "provider_event_id": f"prov-{ev2_id}",
                            "payload": {"execution": "running"},
                        },
                    )
                    d2_res: list[int] = []
                    th_d2 = threading.Thread(
                        target=lambda: d2_res.append(wr2.flush_runtime_events(ident2))
                    )
                    th_d2.start()
                    assert h2_enter.wait(timeout=10.0)

                    b2 = ob2.runtime_binding(ident2.conversation_key)
                    assert b2 is not None and b2["generation"] == 1
                    renew2_dt = datetime.fromisoformat(
                        str(b2["lease_renew_by"]).replace("Z", "+00:00")
                    )
                    pub2.clock = lambda dt=renew2_dt: dt

                    t2_tid: list[int] = []
                    t2_res: list[int] = []
                    v2_enter, v2_rel = threading.Event(), threading.Event()
                    v2_once = [False]
                    orig_v2 = ob2._verify_open_dispatch_coherent

                    def _hooked_v2(*args: Any, **kwargs: Any) -> bool:
                        ok = orig_v2(*args, **kwargs)
                        if t2_tid and threading.get_ident() == t2_tid[0] and not v2_once[0]:
                            assert ok is True
                            v2_once[0] = True
                            v2_enter.set()
                            assert v2_rel.wait(timeout=10.0)
                        return ok

                    ob2._verify_open_dispatch_coherent = _hooked_v2  # type: ignore[method-assign]
                    th_t2 = threading.Thread(
                        target=lambda: (
                            t2_tid.append(threading.get_ident()),
                            t2_res.append(wr2.flush_pending_runtime_events()),
                        )
                    )
                    th_t2.start()
                    assert v2_enter.wait(timeout=10.0)

                    # Direct caller acknowledges the nonterminal row and empties the queue!
                    h2_rel.set()
                    th_d2.join(timeout=10.0)
                    assert d2_res == [1]

                    if nt_mode == "with_later_row":
                        wr2.queue_runtime_event(
                            ident2,
                            "s",
                            {
                                **_event(f"r14-later-{tag2}"),
                                "provider_event_id": f"prov-r14-later-{tag2}",
                                "payload": {"execution": "running"},
                            },
                        )

                    trace2_idx = len(bridge.http_trace)
                    v2_rel.set()
                    th_t2.join(timeout=10.0)
                    ob2._verify_open_dispatch_coherent = orig_v2  # type: ignore[method-assign]

                    # Tick MUST send ZERO `/open` and ZERO `/events` requests and leave lease rev 1 active!
                    assert t2_res == [0]
                    assert bridge.http_trace[trace2_idx:] == []
                    assert _gen_and_leases(ref2, gen_num=1) == (
                        1,
                        "active",
                        "running",
                        [(1, None)],
                    )
                    assert ob2.pending_count == (0 if nt_mode == "empty" else 1)
                finally:
                    wr2.shutdown()

            # --- R13-3: Workspace preparation defers safely while Gen 2 terminal response is in flight, then binds on Gen 3! ---
            if strict_process_supported():
                git_repo = tmp_path / f"prep-git-{backend}"
                git_repo.mkdir(parents=True)
                subprocess.run(["git", "init", str(git_repo)], check=True, capture_output=True)
                subprocess.run(
                    ["git", "-C", str(git_repo), "config", "user.email", "test@example.com"],
                    check=True,
                    capture_output=True,
                )
                subprocess.run(
                    ["git", "-C", str(git_repo), "config", "user.name", "Test"],
                    check=True,
                    capture_output=True,
                )
                subprocess.run(
                    [
                        "git",
                        "-C",
                        str(git_repo),
                        "remote",
                        "add",
                        "origin",
                        "https://example.com/org/repo.git",
                    ],
                    check=True,
                    capture_output=True,
                )
                (git_repo / "README.md").write_text("clean\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(git_repo), "add", "README.md"], check=True, capture_output=True)
                subprocess.run(
                    ["git", "-C", str(git_repo), "commit", "-m", "init"],
                    check=True,
                    capture_output=True,
                )

                prep_sid = f"sid-r14-prep-{backend}"
                prep_ref = str(git_repo.parent / f"prov-session-{backend}.jsonl")
                with app.state.SessionLocal() as db:
                    owner_row = db.query(User).filter(User.email == "owner@example.com").one()
                    w_row = db.query(Worker).filter(Worker.worker_id == worker_id).one()
                    w_row.os = "windows" if os.name == "nt" else "linux"
                    w_row.workspace_roots_json = dumps_json([str(git_repo.parent)])
                    w_row.status = "online"
                    w_row.last_heartbeat_at = utcnow()
                    w_row.capabilities_json = dumps_json(
                        {
                            "runtime_events_v1": True,
                            "work_execution_preparation_v1": True,
                            "work_execution_workspace_controls_v1": True,
                            "work_execution_cancellation_v1": True,
                            "work_execution_lease_watchdog_v1": True,
                            "work_execution_process_containment_v1": True,
                        }
                    )
                    grant_worker_creator(db, w_row, owner_row.id)
                    db.add(
                        AgentSession(
                            space_id=w_row.space_id,
                            session_id=prep_sid,
                            worker_id=worker_id,
                            backend="codex",
                            workspace_root=str(git_repo),
                            project_name="prep",
                            status="ready",
                            runtime_session_ref=prep_ref,
                        )
                    )
                    db.commit()

                proj_resp = api_tc.post(
                    "/api/work-graph/v2/projects",
                    headers=u_headers,
                    json={"mutation_id": f"proj-r14-{backend}", "name": f"Proj R14 {backend}"},
                )
                assert proj_resp.status_code == 200, proj_resp.text
                project_id = proj_resp.json()["project_id"]

                prep_state_dir = tmp_path / f"r14-prep-state-{backend}"
                wr_prep = WorkerRuntime(
                    client=bridge,
                    worker_id=worker_id,
                    workspace_roots=[git_repo.parent],
                    discover_capabilities=lambda: {"codex": True},
                    discover_sessions=lambda _roots: [],
                    runtime_event_state_dir=prep_state_dir,
                )
                assert wr_prep.runtime_event_outbox is not None and wr_prep.runtime_event_publisher is not None
                try:
                    wr_prep.runtime_fabric_enabled = True
                    wr_prep.runtime_fabric_settings = adv
                    ident_prep = _runtime_identity(
                        {
                            "target_session_id": prep_sid,
                            "backend": "codex",
                            "payload": {"runtime_session_ref": prep_ref},
                        },
                        state_root=prep_state_dir,
                    )

                    # Complete Gen 1 -> submit Gen 2 terminal and hold its successful response in flight!
                    wr_prep.queue_runtime_event(
                        ident_prep,
                        "s",
                        {
                            **_event(f"r14-prep-g1-{backend}"),
                            "provider_event_id": f"prov-r14-prep-g1-{backend}",
                            "payload": {"execution": "succeeded"},
                        },
                    )
                    assert wr_prep.flush_runtime_events(ident_prep) == 1

                    g2_prep_ev = f"r14-prep-g2-term-{backend}"
                    hp_enter, hp_rel = threading.Event(), threading.Event()
                    bridge.hold_gates[g2_prep_ev] = (hp_enter, hp_rel)
                    wr_prep.queue_runtime_event(
                        ident_prep,
                        "s",
                        {
                            **_event(g2_prep_ev),
                            "provider_event_id": f"prov-{g2_prep_ev}",
                            "payload": {"execution": "succeeded"},
                        },
                    )
                    dp_res: list[int] = []
                    th_dp = threading.Thread(
                        target=lambda: dp_res.append(wr_prep.flush_runtime_events(ident_prep))
                    )
                    th_dp.start()
                    assert hp_enter.wait(timeout=10.0)

                    # Make lease renewal due while Gen 2 terminal response is held!
                    bp2 = wr_prep.runtime_event_outbox.runtime_binding(ident_prep.conversation_key)
                    assert bp2 is not None and bp2["generation"] == 2
                    prep_renew_dt = datetime.fromisoformat(
                        str(bp2["lease_renew_by"]).replace("Z", "+00:00")
                    )
                    wr_prep.runtime_event_publisher.clock = lambda dt=prep_renew_dt: dt

                    # Request workspace preparation AFTER Gen 2 terminal committed!
                    req_prep = api_tc.post(
                        f"/api/work-graph/v2/projects/{project_id}/execution-environments/prepare",
                        headers=u_headers,
                        json={"mutation_id": f"prep-inflight-{backend}", "session_id": prep_sid},
                    )
                    assert req_prep.status_code == 200, req_prep.text
                    prep_job_id = req_prep.json()["job_id"]

                    # Direct `prepare_runtime` raises RuntimePreparationDeferred with ZERO `/open` calls!
                    p_trace_idx = len(bridge.http_trace)
                    with pytest.raises(RuntimePreparationDeferred):
                        wr_prep.prepare_runtime(ident_prep)
                    assert bridge.http_trace[p_trace_idx:] == []

                    # Normal worker job execution claims & defers safely WITHOUT marking the job `failed`!
                    wr_prep._drain_jobs()
                    assert bridge.http_trace[p_trace_idx:] == []
                    assert bridge.failed_jobs_log == []
                    assert _gen_and_leases(ident_prep.provider_conversation_ref, gen_num=2) == (
                        2,
                        "terminal",
                        "succeeded",
                        [(1, "runtime_terminal")],
                    )
                    with app.state.SessionLocal() as db:
                        j_row = db.query(Job).filter_by(job_id=prep_job_id).one()
                        assert j_row.status == "running"
                        assert (
                            db.query(Event)
                            .filter_by(source_id=prep_job_id, event_type="job.fail")
                            .count()
                            == 0
                        )

                    # Release original Gen 2 terminal response -> acknowledges 1 and retires Gen 2!
                    hp_rel.set()
                    th_dp.join(timeout=10.0)
                    assert dp_res == [1]

                    # Next normal worker drain (no DB edits!) retries the retained claim, opens Gen 3, and binds workspace!
                    wr_prep.runtime_event_publisher.clock = lambda: datetime.now(timezone.utc)
                    wr_prep._drain_jobs()
                    assert wr_prep._active_job_ids_snapshot() == []
                    with app.state.SessionLocal() as db:
                        j_done = db.query(Job).filter_by(job_id=prep_job_id).one()
                        assert j_done.status == "succeeded"
                        assert db.query(WorkspaceBinding).filter_by(project_id=project_id).count() == 1
                        assert _gen_and_leases(ident_prep.provider_conversation_ref, gen_num=2)[0] == 3
                finally:
                    hp_rel.set()
                    wr_prep.shutdown()
    finally:
        app.state.db_engine.dispose()


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_g23_r15_deferred_workspace_job_retention_cached_retirement_race_and_settlement_timeout_recovery(
    tmp_path: Path,
    backend: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timedelta, timezone
    import os
    import subprocess
    import threading
    import time
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from app.core.config import Settings
    from app.core.database import reset_database
    from app.core.json import dumps_json
    from app.core.resource_access import grant_worker_creator
    from app.factory import create_app
    from app.models import (
        AgentSession,
        Event,
        Job,
        RuntimeConversation,
        RuntimeInstance,
        RuntimeWriterLease,
        User,
        Worker,
        WorkspaceBinding,
        utcnow,
    )
    from agenthub_worker.codex_app_server import _runtime_identity
    from agenthub_worker.runtime import WorkerRuntime
    from agenthub_worker.strict_process import strict_process_supported
    from conftest import auth_headers, bootstrap_owner, create_worker

    if not strict_process_supported():
        pytest.skip("Actual preparation requires Windows Job Objects or a delegated cgroup v2 root")

    monkeypatch.setenv("AGENTHUB_OUTBOX_BACKEND", backend)

    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / f'g23-r15-{backend}.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        runtime_fabric_enabled=True,
        runtime_fabric_shadow_enabled=False,
        work_graph_v2_api_enabled=True,
        work_graph_v2_canonical_writes_enabled=True,
        orchestration_v1_api_enabled=True,
        orchestration_v1_writes_enabled=True,
        file_transfer_dir=str(tmp_path / f"transfers-r15-{backend}"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as api_tc:
            owner_info = bootstrap_owner(api_tc)
            u_headers = auth_headers(owner_info)
            w_info = create_worker(api_tc, f"w-g23-r15-{backend}")
            worker_id = w_info["worker"]["worker_id"]
            w_headers = {"Authorization": f"Bearer {w_info['worker_token']}"}
            hb0 = api_tc.post(
                f"/api/workers/{worker_id}/heartbeat",
                headers=w_headers,
                json={"status": "online", "capabilities": {"runtime_events_v1": True}},
            )
            assert hb0.status_code == 200
            adv = hb0.json()["runtime_fabric"]
            api_lock = threading.Lock()

            def _make_clean_git_repo(name: str) -> Path:
                repo = tmp_path / name
                repo.mkdir(parents=True)
                subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
                subprocess.run(
                    ["git", "-C", str(repo), "config", "user.email", "test@example.com"],
                    check=True,
                    capture_output=True,
                )
                subprocess.run(
                    ["git", "-C", str(repo), "config", "user.name", "Test"],
                    check=True,
                    capture_output=True,
                )
                subprocess.run(
                    [
                        "git",
                        "-C",
                        str(repo),
                        "remote",
                        "add",
                        "origin",
                        f"https://example.com/org/{name}.git",
                    ],
                    check=True,
                    capture_output=True,
                )
                (repo / "README.md").write_text("clean\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True)
                subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
                return repo

            with app.state.SessionLocal() as db:
                owner_row = db.query(User).filter(User.email == "owner@example.com").one()
                w_row = db.query(Worker).filter(Worker.worker_id == worker_id).one()
                w_row.os = "windows" if os.name == "nt" else "linux"
                w_row.workspace_roots_json = dumps_json([str(tmp_path)])
                w_row.status = "online"
                w_row.last_heartbeat_at = utcnow()
                w_row.capabilities_json = dumps_json(
                    {
                        "runtime_events_v1": True,
                        "work_execution_preparation_v1": True,
                        "work_execution_workspace_controls_v1": True,
                        "work_execution_cancellation_v1": True,
                        "work_execution_lease_watchdog_v1": True,
                        "work_execution_process_containment_v1": True,
                    }
                )
                grant_worker_creator(db, w_row, owner_row.id)
                db.commit()

            class R15Bridge:
                def __init__(self) -> None:
                    self.http_trace: list[tuple[str, int]] = []
                    self.hold_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
                    self.timeout_after_commit_ids: set[str] = set()
                    self.responses_by_ev: list[tuple[str, dict[str, Any]]] = []

                def heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
                    with api_lock:
                        r = api_tc.post(
                            f"/api/workers/{worker_id}/heartbeat",
                            headers=w_headers,
                            json=payload,
                        )
                    assert r.status_code == 200, r.text
                    return r.json()

                def open_runtime(self, payload: Any, *, previous_lease_token: str | None = None) -> dict[str, Any]:
                    hdrs = dict(w_headers)
                    if previous_lease_token:
                        hdrs["X-AgentHub-Runtime-Lease"] = previous_lease_token
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/open", headers=hdrs, json=payload)
                    self.http_trace.append(("open", r.status_code))
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/open"),
                        )
                        raise httpx.HTTPStatusError("open error", request=resp.request, response=resp)
                    return r.json()

                def publish_runtime_events(self, payload: Any, *, lease_token: str) -> dict[str, Any]:
                    ev0 = str(payload["events"][0]["event_id"])
                    hdrs = {**w_headers, "X-AgentHub-Runtime-Lease": lease_token}
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/events", headers=hdrs, json=payload)
                    self.http_trace.append(("events", r.status_code))
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/events"),
                        )
                        raise httpx.HTTPStatusError("events error", request=resp.request, response=resp)
                    body = r.json()
                    self.responses_by_ev.append((ev0, body))
                    gate = self.hold_gates.get(ev0)
                    if gate is not None and not gate[1].is_set():
                        gate[0].set()
                        assert gate[1].wait(timeout=10.0)
                    if ev0 in self.timeout_after_commit_ids:
                        self.timeout_after_commit_ids.discard(ev0)
                        raise httpx.ReadTimeout("simulated post-commit timeout")
                    return body

                def claim_job(self, *, deferred_job_ids: list[str] | None = None) -> dict[str, Any] | None:
                    body: dict[str, Any] = {"worker_id": worker_id}
                    if deferred_job_ids:
                        body["deferred_job_ids"] = list(deferred_job_ids)
                    with api_lock:
                        r = api_tc.post(
                            "/api/internal/jobs/claim",
                            headers=w_headers,
                            json=body,
                        )
                    if r.status_code == 204:
                        return None
                    assert r.status_code == 200, r.text
                    return r.json()["job"]

                def complete_job(self, job_id: str, result_text: str) -> None:
                    with api_lock:
                        r = api_tc.post(
                            f"/api/internal/jobs/{job_id}/complete",
                            headers=w_headers,
                            json={"worker_id": worker_id, "result_text": result_text},
                        )
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", f"http://test/jobs/{job_id}/complete"),
                        )
                        raise httpx.HTTPStatusError("complete error", request=resp.request, response=resp)

                def fail_job(self, job_id: str, error_text: str) -> None:
                    with api_lock:
                        api_tc.post(
                            f"/api/internal/jobs/{job_id}/fail",
                            headers=w_headers,
                            json={"worker_id": worker_id, "error_text": error_text},
                        )

            bridge = R15Bridge()

            def _wait_bg_idle(wr_inst: WorkerRuntime) -> None:
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    with wr_inst._active_jobs_lock:
                        wr_inst._collect_finished_jobs()
                        if not wr_inst._active_jobs:
                            return
                    time.sleep(0.02)
                raise AssertionError("background job executor did not settle in time")

            def _register_session_and_project(tag_name: str) -> tuple[Path, str, str, str]:
                repo = _make_clean_git_repo(f"repo-{tag_name}-{backend}")
                sid = f"sid-r15-{tag_name}"
                rref = str(tmp_path / f"prov-{tag_name}-{backend}.jsonl")
                with app.state.SessionLocal() as db:
                    w_row = db.query(Worker).filter(Worker.worker_id == worker_id).one()
                    db.add(
                        AgentSession(
                            space_id=w_row.space_id,
                            session_id=sid,
                            worker_id=worker_id,
                            backend="codex",
                            workspace_root=str(repo),
                            project_name=tag_name,
                            status="ready",
                            runtime_session_ref=rref,
                        )
                    )
                    db.commit()
                p_resp = api_tc.post(
                    "/api/work-graph/v2/projects",
                    headers=u_headers,
                    json={"mutation_id": f"proj-r15-{tag_name}-{backend}", "name": f"P {tag_name}"},
                )
                assert p_resp.status_code == 200, p_resp.text
                return repo, sid, rref, p_resp.json()["project_id"]

            # --- R14-1: Deferred job retains owner across heartbeat (121s) & completes on next normal drain (sync & bg) ---
            for bg_mode in (False, True):
                mode_tag = "bg" if bg_mode else "sync"
                _repo1, sid1, rref1, pid1 = _register_session_and_project(f"f1-{mode_tag}")
                sdir1 = tmp_path / f"r15-f1-{mode_tag}-{backend}"
                wr1 = WorkerRuntime(
                    client=bridge,
                    worker_id=worker_id,
                    workspace_roots=[tmp_path],
                    discover_capabilities=lambda: {"codex": True},
                    discover_sessions=lambda _roots: [],
                    background_jobs=bg_mode,
                    runtime_event_state_dir=sdir1,
                )
                assert wr1.runtime_event_outbox is not None and wr1.runtime_event_publisher is not None
                g2_rel1 = threading.Event()
                try:
                    wr1.runtime_fabric_enabled = True
                    wr1.runtime_fabric_settings = adv
                    ident1 = _runtime_identity(
                        {"target_session_id": sid1, "backend": "codex", "payload": {"runtime_session_ref": rref1}},
                        state_root=sdir1,
                    )
                    wr1.queue_runtime_event(
                        ident1,
                        "s",
                        {
                            **_event(f"r15-f1-g1-{mode_tag}"),
                            "provider_event_id": f"prov-r15-f1-g1-{mode_tag}",
                            "payload": {"execution": "succeeded"},
                        },
                    )
                    assert wr1.flush_runtime_events(ident1) == 1

                    g2_ev1 = f"r15-f1-g2-{mode_tag}"
                    g2_ent1 = threading.Event()
                    bridge.hold_gates[g2_ev1] = (g2_ent1, g2_rel1)
                    wr1.queue_runtime_event(
                        ident1,
                        "s",
                        {
                            **_event(g2_ev1),
                            "provider_event_id": f"prov-{g2_ev1}",
                            "payload": {"execution": "succeeded"},
                        },
                    )
                    d1_res: list[int] = []
                    th_d1 = threading.Thread(target=lambda: d1_res.append(wr1.flush_runtime_events(ident1)))
                    th_d1.start()
                    assert g2_ent1.wait(timeout=10.0)

                    req1 = api_tc.post(
                        f"/api/work-graph/v2/projects/{pid1}/execution-environments/prepare",
                        headers=u_headers,
                        json={"mutation_id": f"prep-r15-f1-{mode_tag}", "session_id": sid1},
                    )
                    assert req1.status_code == 200, req1.text
                    jid1 = req1.json()["job_id"]

                    t_idx1 = len(bridge.http_trace)
                    wr1._drain_jobs()
                    if bg_mode:
                        _wait_bg_idle(wr1)

                    # Deferred job MUST remain in worker's active_job_ids snapshot!
                    assert bridge.http_trace[t_idx1:] == []
                    assert wr1._active_job_ids_snapshot() == [jid1]

                    # Advance recovery clock by 121s while deferred: real heartbeat MUST NOT orphan-fail the job!
                    import app.core.job_recovery as jr_mod

                    t_plus_121 = utcnow() + timedelta(seconds=121)
                    with monkeypatch.context() as mp_clock:
                        mp_clock.setattr(jr_mod, "utcnow", lambda: t_plus_121)
                        wr1.heartbeat_once()
                    with app.state.SessionLocal() as db:
                        jr1 = db.query(Job).filter_by(job_id=jid1).one()
                        assert jr1.status == "running"
                        assert [
                            ev.event_type for ev in db.query(Event).filter_by(source_id=jid1).all()
                        ] == ["job.claim"]

                    # Release terminal response -> acknowledges 1 and retires Gen 2!
                    g2_rel1.set()
                    th_d1.join(timeout=10.0)
                    assert d1_res == [1]

                    # Next normal drain (ZERO DB edits!) completes the original job on active Generation 3,
                    # even if recovery clock has already advanced past +901s!
                    t_plus_901 = utcnow() + timedelta(seconds=901)
                    with monkeypatch.context() as mp_clock2:
                        mp_clock2.setattr(jr_mod, "utcnow", lambda: t_plus_901)
                        wr1._drain_jobs()
                        if bg_mode:
                            _wait_bg_idle(wr1)
                        assert wr1._active_job_ids_snapshot() == []
                        wr1.heartbeat_once()
                        assert bridge.claim_job() is None

                    with app.state.SessionLocal() as db:
                        j_ok1 = db.query(Job).filter_by(job_id=jid1).one()
                        assert j_ok1.status == "succeeded"
                        assert db.query(WorkspaceBinding).filter_by(project_id=pid1).count() == 1
                        conv1 = db.scalar(
                            select(RuntimeConversation).where(
                                RuntimeConversation.provider_conversation_ref
                                == ident1.provider_conversation_ref
                            )
                        )
                        assert conv1 is not None and conv1.active_generation == 3
                finally:
                    g2_rel1.set()
                    if "th_d1" in locals():
                        th_d1.join(timeout=5.0)
                    wr1.shutdown()

            # --- R14-2: Cached preparation fast-path race where Gen 2 retires after 2nd `snapshot_open_decision` ---
            _repo2, sid2, rref2, pid2 = _register_session_and_project("f2-cached")
            sdir2 = tmp_path / f"r15-f2-{backend}"
            wr2 = WorkerRuntime(
                client=bridge,
                worker_id=worker_id,
                workspace_roots=[tmp_path],
                discover_capabilities=lambda: {"codex": True},
                discover_sessions=lambda _roots: [],
                runtime_event_state_dir=sdir2,
            )
            assert wr2.runtime_event_outbox is not None and wr2.runtime_event_publisher is not None
            h2_rel = threading.Event()
            try:
                wr2.runtime_fabric_enabled = True
                wr2.runtime_fabric_settings = adv
                ob2 = wr2.runtime_event_outbox
                ident2 = _runtime_identity(
                    {"target_session_id": sid2, "backend": "codex", "payload": {"runtime_session_ref": rref2}},
                    state_root=sdir2,
                )
                wr2.queue_runtime_event(
                    ident2,
                    "s",
                    {
                        **_event("r15-f2-g1"),
                        "provider_event_id": "prov-r15-f2-g1",
                        "payload": {"execution": "succeeded"},
                    },
                )
                assert wr2.flush_runtime_events(ident2) == 1

                # Queue workspace job with NO pinned runtime ID right after Gen 1 completed!
                req2 = api_tc.post(
                    f"/api/work-graph/v2/projects/{pid2}/execution-environments/prepare",
                    headers=u_headers,
                    json={"mutation_id": f"prep-r15-f2-{backend}", "session_id": sid2},
                )
                assert req2.status_code == 200, req2.text
                jid2 = req2.json()["job_id"]

                # Direct flush opens Gen 2 and sends a nonterminal event, holding response!
                nt2_ev = "r15-f2-g2-nonterm"
                h2_ent = threading.Event()
                bridge.hold_gates[nt2_ev] = (h2_ent, h2_rel)
                wr2.queue_runtime_event(
                    ident2,
                    "s",
                    {
                        **_event(nt2_ev),
                        "provider_event_id": "prov-r15-f2-g2-nonterm",
                        "payload": {"execution": "running"},
                    },
                )
                d2_res: list[int] = []
                th_d2 = threading.Thread(target=lambda: d2_res.append(wr2.flush_runtime_events(ident2)))
                th_d2.start()
                assert h2_ent.wait(timeout=10.0)

                # Pause workspace preparation right after its 2nd real `snapshot_open_decision` returns Gen 2!
                orig_snap2 = ob2.snapshot_open_decision
                prep_tid: list[int] = []
                snap2_cnt = [0]
                p2_ent, p2_rel = threading.Event(), threading.Event()

                def _hooked_snap2(*args: Any, **kwargs: Any) -> tuple[dict[str, Any] | None, bool]:
                    res = orig_snap2(*args, **kwargs)
                    if prep_tid and threading.get_ident() == prep_tid[0]:
                        snap2_cnt[0] += 1
                        if snap2_cnt[0] == 2:
                            assert isinstance(res[0], dict) and res[0]["generation"] == 2
                            p2_ent.set()
                            assert p2_rel.wait(timeout=10.0)
                    return res

                ob2.snapshot_open_decision = _hooked_snap2  # type: ignore[method-assign]
                th_prep2 = threading.Thread(
                    target=lambda: (
                        prep_tid.append(threading.get_ident()),
                        wr2._drain_jobs(),
                    )
                )
                th_prep2.start()
                assert p2_ent.wait(timeout=10.0)

                # Enqueue terminal event and release sender -> ACKs both rows and retires Gen 2!
                wr2.queue_runtime_event(
                    ident2,
                    "s",
                    {
                        **_event("r15-f2-g2-term"),
                        "provider_event_id": "prov-r15-f2-g2-term",
                        "payload": {"execution": "succeeded"},
                    },
                )
                h2_rel.set()
                th_d2.join(timeout=10.0)
                assert d2_res == [2]
                assert ob2.runtime_binding(ident2.conversation_key) is None

                # Resume preparation -> MUST detect retired Gen 2, open active Gen 3, and bind workspace!
                p2_rel.set()
                th_prep2.join(timeout=10.0)
                ob2.snapshot_open_decision = orig_snap2  # type: ignore[method-assign]

                with app.state.SessionLocal() as db:
                    j_ok2 = db.query(Job).filter_by(job_id=jid2).one()
                    assert j_ok2.status == "succeeded"
                    assert db.query(WorkspaceBinding).filter_by(project_id=pid2).count() == 1
                    conv2 = db.scalar(
                        select(RuntimeConversation).where(
                            RuntimeConversation.provider_conversation_ref
                            == ident2.provider_conversation_ref
                        )
                    )
                    assert conv2 is not None and conv2.active_generation == 3
                    inst2_g2 = db.scalar(
                        select(RuntimeInstance).where(
                            RuntimeInstance.conversation_id == conv2.conversation_id,
                            RuntimeInstance.generation == 2,
                        )
                    )
                    assert inst2_g2 is not None
                    leases2 = db.scalars(
                        select(RuntimeWriterLease).where(
                            RuntimeWriterLease.runtime_id == inst2_g2.runtime_id
                        )
                    ).all()
                    assert [(int(ls.lease_revision), ls.revocation_reason) for ls in leases2] == [
                        (1, "runtime_terminal")
                    ]
            finally:
                h2_rel.set()
                if "p2_rel" in locals():
                    p2_rel.set()
                if "th_d2" in locals():
                    th_d2.join(timeout=5.0)
                if "th_prep2" in locals():
                    th_prep2.join(timeout=5.0)
                wr2.shutdown()

            # --- R14-3: Lost terminal response inside preparation's settlement flush recovers & completes (sync & bg) ---
            for bg3 in (False, True):
                m3 = "bg" if bg3 else "sync"
                _repo3, sid3, rref3, pid3 = _register_session_and_project(f"f3-{m3}")
                sdir3 = tmp_path / f"r15-f3-{m3}-{backend}"
                wr3 = WorkerRuntime(
                    client=bridge,
                    worker_id=worker_id,
                    workspace_roots=[tmp_path],
                    discover_capabilities=lambda: {"codex": True},
                    discover_sessions=lambda _roots: [],
                    background_jobs=bg3,
                    runtime_event_state_dir=sdir3,
                )
                assert wr3.runtime_event_outbox is not None and wr3.runtime_event_publisher is not None
                try:
                    wr3.runtime_fabric_enabled = True
                    wr3.runtime_fabric_settings = adv
                    ident3 = _runtime_identity(
                        {"target_session_id": sid3, "backend": "codex", "payload": {"runtime_session_ref": rref3}},
                        state_root=sdir3,
                    )
                    wr3.queue_runtime_event(
                        ident3,
                        "s",
                        {
                            **_event(f"r15-f3-g1-{m3}"),
                            "provider_event_id": f"prov-r15-f3-g1-{m3}",
                            "payload": {"execution": "succeeded"},
                        },
                    )
                    assert wr3.flush_runtime_events(ident3) == 1

                    # Queue Gen 2 terminal event and inject a single post-commit ReadTimeout!
                    lost3_ev = f"r15-f3-g2-term-{m3}"
                    bridge.timeout_after_commit_ids.add(lost3_ev)
                    wr3.queue_runtime_event(
                        ident3,
                        "s",
                        {
                            **_event(lost3_ev),
                            "provider_event_id": f"prov-{lost3_ev}",
                            "payload": {"execution": "succeeded"},
                        },
                    )
                    req3 = api_tc.post(
                        f"/api/work-graph/v2/projects/{pid3}/execution-environments/prepare",
                        headers=u_headers,
                        json={"mutation_id": f"prep-r15-f3-{m3}", "session_id": sid3},
                    )
                    assert req3.status_code == 200, req3.text
                    jid3 = req3.json()["job_id"]

                    # First drain hits ReadTimeout inside settlement flush -> defers job safely!
                    wr3._drain_jobs()
                    if bg3:
                        _wait_bg_idle(wr3)
                    assert wr3.runtime_event_outbox.pending_count == 1
                    assert wr3._active_job_ids_snapshot() == [jid3]
                    with app.state.SessionLocal() as db:
                        j_mid3 = db.query(Job).filter_by(job_id=jid3).one()
                        assert j_mid3.status == "running"
                        assert db.query(Event).filter_by(source_id=jid3, event_type="job.fail").count() == 0

                    # Next normal pass replays duplicate, empties queue, and completes the original job on Gen 3
                    # (test both flush_pending_runtime_events + _drain_jobs in sync and _drain_jobs alone in bg)!
                    if not bg3:
                        assert wr3.flush_pending_runtime_events() == 1
                        assert wr3.runtime_event_outbox.pending_count == 0
                    wr3._drain_jobs()
                    if bg3:
                        _wait_bg_idle(wr3)
                        assert wr3.runtime_event_outbox.pending_count == 0
                    assert wr3._active_job_ids_snapshot() == []

                    with app.state.SessionLocal() as db:
                        j_ok3 = db.query(Job).filter_by(job_id=jid3).one()
                        assert j_ok3.status == "succeeded"
                        assert db.query(WorkspaceBinding).filter_by(project_id=pid3).count() == 1
                        conv3 = db.scalar(
                            select(RuntimeConversation).where(
                                RuntimeConversation.provider_conversation_ref
                                == ident3.provider_conversation_ref
                            )
                        )
                        assert conv3 is not None and conv3.active_generation == 3
                finally:
                    wr3.shutdown()
    finally:
        app.state.db_engine.dispose()


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_g23_r16_deferred_ownership_recovery_orders_abandoned_stale_control_and_spare_slot_fairness(
    tmp_path: Path,
    backend: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import timedelta
    import os
    import subprocess
    import threading
    import time
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from app.core.config import Settings
    from app.core.database import reset_database
    from app.core.json import dumps_json
    from app.core.resource_access import grant_worker_creator
    from app.factory import create_app
    from app.models import (
        AgentSession,
        Event,
        Job,
        RuntimeConversation,
        User,
        Worker,
        WorkspaceBinding,
        utcnow,
    )
    import app.core.job_recovery as jr_mod
    from agenthub_worker.codex_app_server import _runtime_identity
    from agenthub_worker.runtime import WorkerRuntime
    from agenthub_worker.strict_process import strict_process_supported
    from agenthub_worker.work_preparation import preparation_identity
    from conftest import auth_headers, bootstrap_owner, create_worker

    if not strict_process_supported():
        pytest.skip("Actual preparation requires Windows Job Objects or a delegated cgroup v2 root")

    monkeypatch.setenv("AGENTHUB_OUTBOX_BACKEND", backend)

    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / f'g23-r16-{backend}.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        runtime_fabric_enabled=True,
        runtime_fabric_shadow_enabled=False,
        work_graph_v2_api_enabled=True,
        work_graph_v2_canonical_writes_enabled=True,
        orchestration_v1_api_enabled=True,
        orchestration_v1_writes_enabled=True,
        file_transfer_dir=str(tmp_path / f"transfers-r16-{backend}"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as api_tc:
            owner_info = bootstrap_owner(api_tc)
            u_headers = auth_headers(owner_info)
            w_info = create_worker(api_tc, f"w-g23-r16-{backend}")
            worker_id = w_info["worker"]["worker_id"]
            w_headers = {"Authorization": f"Bearer {w_info['worker_token']}"}
            hb0 = api_tc.post(
                f"/api/workers/{worker_id}/heartbeat",
                headers=w_headers,
                json={"status": "online", "capabilities": {"runtime_events_v1": True}},
            )
            assert hb0.status_code == 200
            adv = hb0.json()["runtime_fabric"]
            api_lock = threading.Lock()

            repo_template = tmp_path / f"repo-tpl-{backend}"
            repo_template.mkdir(parents=True)
            subprocess.run(["git", "init", str(repo_template)], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(repo_template), "config", "user.email", "test@example.com"],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "-C", str(repo_template), "config", "user.name", "Test"],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "-C", str(repo_template), "remote", "add", "origin", "https://example.com/org/tpl.git"],
                check=True,
                capture_output=True,
            )
            (repo_template / "README.md").write_text("clean\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo_template), "add", "README.md"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo_template), "commit", "-m", "init"], check=True, capture_output=True)

            def _make_clean_git_repo(name: str) -> Path:
                import shutil

                repo = tmp_path / name
                shutil.copytree(repo_template, repo)
                subprocess.run(
                    [
                        "git",
                        "-C",
                        str(repo),
                        "remote",
                        "set-url",
                        "origin",
                        f"https://example.com/org/{name}.git",
                    ],
                    check=True,
                    capture_output=True,
                )
                return repo

            with app.state.SessionLocal() as db:
                owner_row = db.query(User).filter(User.email == "owner@example.com").one()
                w_row = db.query(Worker).filter(Worker.worker_id == worker_id).one()
                w_row.os = "windows" if os.name == "nt" else "linux"
                w_row.workspace_roots_json = dumps_json([str(tmp_path)])
                w_row.status = "online"
                w_row.last_heartbeat_at = utcnow()
                w_row.capabilities_json = dumps_json(
                    {
                        "runtime_events_v1": True,
                        "work_execution_preparation_v1": True,
                        "work_execution_workspace_controls_v1": True,
                        "work_execution_cancellation_v1": True,
                        "work_execution_lease_watchdog_v1": True,
                        "work_execution_process_containment_v1": True,
                    }
                )
                grant_worker_creator(db, w_row, owner_row.id)
                db.commit()

            class R16Bridge:
                def __init__(self) -> None:
                    self.hold_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
                    self.open_503_refs: set[str] = set()
                    self.open_attempts_by_ref: dict[str, int] = {}
                    self.callback_trace: list[tuple[str, int, str | None]] = []

                def heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
                    with api_lock:
                        r = api_tc.post(
                            f"/api/workers/{worker_id}/heartbeat",
                            headers=w_headers,
                            json=payload,
                        )
                    assert r.status_code == 200, r.text
                    return r.json()

                def open_runtime(self, payload: Any, *, previous_lease_token: str | None = None) -> dict[str, Any]:
                    cref = str(payload.get("provider_conversation_ref") or "")
                    self.open_attempts_by_ref[cref] = self.open_attempts_by_ref.get(cref, 0) + 1
                    if cref in self.open_503_refs:
                        resp = httpx.Response(
                            503,
                            json={"detail": {"code": "SERVICE_UNAVAILABLE", "message": "transient 503"}},
                            request=httpx.Request("POST", "http://test/open"),
                        )
                        raise httpx.HTTPStatusError("503 open error", request=resp.request, response=resp)
                    hdrs = dict(w_headers)
                    if previous_lease_token:
                        hdrs["X-AgentHub-Runtime-Lease"] = previous_lease_token
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/open", headers=hdrs, json=payload)
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", "http://test/open"),
                        )
                        raise httpx.HTTPStatusError("open error", request=resp.request, response=resp)
                    return r.json()

                def publish_runtime_events(self, payload: Any, *, lease_token: str) -> dict[str, Any]:
                    ev0 = str(payload["events"][0]["event_id"])
                    hdrs = {**w_headers, "X-AgentHub-Runtime-Lease": lease_token}
                    with api_lock:
                        r = api_tc.post("/api/internal/runtime/v1/events", headers=hdrs, json=payload)
                    assert r.status_code == 200, r.text
                    body = r.json()
                    gate = self.hold_gates.get(ev0)
                    if gate is not None and not gate[1].is_set():
                        gate[0].set()
                        assert gate[1].wait(timeout=10.0)
                    return body

                def claim_job(self, *, deferred_job_ids: list[str] | None = None) -> dict[str, Any] | None:
                    body: dict[str, Any] = {"worker_id": worker_id}
                    if deferred_job_ids:
                        body["deferred_job_ids"] = list(deferred_job_ids)
                    with api_lock:
                        r = api_tc.post("/api/internal/jobs/claim", headers=w_headers, json=body)
                    if r.status_code == 204:
                        return None
                    assert r.status_code == 200, r.text
                    return r.json()["job"]

                def complete_job(self, job_id: str, result_text: str) -> None:
                    with api_lock:
                        r = api_tc.post(
                            f"/api/internal/jobs/{job_id}/complete",
                            headers=w_headers,
                            json={"worker_id": worker_id, "result_text": result_text},
                        )
                    code = r.json().get("detail", {}).get("code") if r.status_code >= 400 else None
                    self.callback_trace.append((job_id, r.status_code, code))
                    if r.status_code >= 400:
                        resp = httpx.Response(
                            r.status_code,
                            json=r.json(),
                            request=httpx.Request("POST", f"http://test/jobs/{job_id}/complete"),
                        )
                        raise httpx.HTTPStatusError("complete error", request=resp.request, response=resp)

                def fail_job(self, job_id: str, error_text: str) -> None:
                    with api_lock:
                        api_tc.post(
                            f"/api/internal/jobs/{job_id}/fail",
                            headers=w_headers,
                            json={"worker_id": worker_id, "error_text": error_text},
                        )

            bridge = R16Bridge()

            def _wait_bg_idle(wr_inst: WorkerRuntime) -> None:
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    with wr_inst._active_jobs_lock:
                        wr_inst._collect_finished_jobs()
                        if not wr_inst._active_jobs:
                            return
                    time.sleep(0.02)
                raise AssertionError("background job executor did not settle in time")

            def _register_session_and_project(tag_name: str) -> tuple[Path, str, str, str]:
                repo = _make_clean_git_repo(f"repo-r16-{tag_name}-{backend}")
                sid = f"sid-r16-{tag_name}"
                rref = str(tmp_path / f"prov-r16-{tag_name}-{backend}.jsonl")
                with app.state.SessionLocal() as db:
                    w_row = db.query(Worker).filter(Worker.worker_id == worker_id).one()
                    db.add(
                        AgentSession(
                            space_id=w_row.space_id,
                            session_id=sid,
                            worker_id=worker_id,
                            backend="codex",
                            workspace_root=str(repo),
                            project_name=tag_name,
                            status="ready",
                            runtime_session_ref=rref,
                        )
                    )
                    db.commit()
                p_resp = api_tc.post(
                    "/api/work-graph/v2/projects",
                    headers=u_headers,
                    json={"mutation_id": f"proj-r16-{tag_name}-{backend}", "name": f"P {tag_name}"},
                )
                assert p_resp.status_code == 200, p_resp.text
                return repo, sid, rref, p_resp.json()["project_id"]

            # --- 1. R15-1: All 6 per-backend combinations (sync/bg x drain_first/run_once/claim_first) at +901s ---
            for bg_mode in (False, True):
                for order in ("drain_first", "run_once", "claim_first"):
                    tag = f"ord-{'bg' if bg_mode else 'sync'}-{order}"
                    _repo, sid, rref, pid = _register_session_and_project(tag)
                    sdir = tmp_path / f"sdir-{tag}-{backend}"
                    wr = WorkerRuntime(
                        client=bridge,
                        worker_id=worker_id,
                        workspace_roots=[tmp_path],
                        discover_capabilities=lambda: {"codex": True},
                        discover_sessions=lambda _roots: [],
                        background_jobs=bg_mode,
                        runtime_event_state_dir=sdir,
                    )
                    g2_rel = threading.Event()
                    try:
                        wr.runtime_fabric_enabled = True
                        wr.runtime_fabric_settings = adv
                        ident = _runtime_identity(
                            {"target_session_id": sid, "backend": "codex", "payload": {"runtime_session_ref": rref}},
                            state_root=sdir,
                        )
                        wr.queue_runtime_event(
                            ident,
                            "s",
                            {
                                **_event(f"r16-g1-{tag}"),
                                "provider_event_id": f"prov-r16-g1-{tag}",
                                "payload": {"execution": "succeeded"},
                            },
                        )
                        assert wr.flush_runtime_events(ident) == 1

                        g2_ev = f"r16-g2-{tag}"
                        g2_ent = threading.Event()
                        bridge.hold_gates[g2_ev] = (g2_ent, g2_rel)
                        wr.queue_runtime_event(
                            ident,
                            "s",
                            {
                                **_event(g2_ev),
                                "provider_event_id": f"prov-{g2_ev}",
                                "payload": {"execution": "succeeded"},
                            },
                        )
                        d_res: list[int] = []
                        th_d = threading.Thread(target=lambda: d_res.append(wr.flush_runtime_events(ident)))
                        th_d.start()
                        assert g2_ent.wait(timeout=10.0)

                        req = api_tc.post(
                            f"/api/work-graph/v2/projects/{pid}/execution-environments/prepare",
                            headers=u_headers,
                            json={"mutation_id": f"prep-{tag}", "session_id": sid},
                        )
                        assert req.status_code == 200, req.text
                        jid = req.json()["job_id"]

                        wr._drain_jobs()
                        if bg_mode:
                            _wait_bg_idle(wr)
                        assert wr._active_job_ids_snapshot() == [jid]
                        assert wr._deferred_job_ids_snapshot() == [jid]

                        t_121 = utcnow() + timedelta(seconds=121)
                        with monkeypatch.context() as mp121:
                            mp121.setattr(jr_mod, "utcnow", lambda: t_121)
                            wr.heartbeat_once()

                        g2_rel.set()
                        th_d.join(timeout=10.0)
                        assert d_res == [1]

                        t_901 = utcnow() + timedelta(seconds=901)
                        with monkeypatch.context() as mp901:
                            mp901.setattr(jr_mod, "utcnow", lambda: t_901)
                            if order == "run_once":
                                wr.run_once()
                            else:
                                if order == "claim_first":
                                    assert bridge.claim_job() is None
                                wr._drain_jobs()
                            if bg_mode:
                                _wait_bg_idle(wr)

                        assert wr._active_job_ids_snapshot() == []
                        assert wr._deferred_job_ids_snapshot() == []
                        cbs = [c[1:] for c in bridge.callback_trace if c[0] == jid]
                        assert cbs == [(200, None)]
                        with app.state.SessionLocal() as db:
                            j_row = db.query(Job).filter_by(job_id=jid).one()
                            assert j_row.status == "succeeded"
                            assert db.query(WorkspaceBinding).filter_by(project_id=pid).count() == 1
                            evs = [e.event_type for e in db.query(Event).filter_by(source_id=jid).all()]
                            assert evs == ["job.claim", "job.complete"]
                            conv = db.scalar(
                                select(RuntimeConversation).where(
                                    RuntimeConversation.provider_conversation_ref
                                    == ident.provider_conversation_ref
                                )
                            )
                            assert conv is not None and conv.active_generation == 3
                    finally:
                        g2_rel.set()
                        if "th_d" in locals():
                            th_d.join(timeout=5.0)
                        wr.shutdown()

            # --- 2. Abandoned-work stale recovery control: non-deferred & abandoned deferred jobs STILL fail_stale ---
            _repo_ab, sid_ab, _rref_ab, pid_ab = _register_session_and_project("abandoned")
            req_ab = api_tc.post(
                f"/api/work-graph/v2/projects/{pid_ab}/execution-environments/prepare",
                headers=u_headers,
                json={"mutation_id": f"prep-abandoned-{backend}", "session_id": sid_ab},
            )
            assert req_ab.status_code == 200
            jid_ab = req_ab.json()["job_id"]
            claimed_ab = bridge.claim_job()
            assert claimed_ab is not None and claimed_ab["job_id"] == jid_ab
            # Heartbeat at +121s reporting active_job_ids WITHOUT deferred_job_ids (hung/non-deferred job)
            t_ab_121 = utcnow() + timedelta(seconds=121)
            with monkeypatch.context() as mp_ab1:
                mp_ab1.setattr(jr_mod, "utcnow", lambda: t_ab_121)
                bridge.heartbeat({"status": "online", "active_job_ids": [jid_ab]})
            # At +901s, stale recovery MUST still mark the hung/abandoned job `failed` with `job.fail_stale`!
            t_ab_901 = utcnow() + timedelta(seconds=901)
            with monkeypatch.context() as mp_ab2:
                mp_ab2.setattr(jr_mod, "utcnow", lambda: t_ab_901)
                bridge.heartbeat({"status": "online", "active_job_ids": [jid_ab]})
            with app.state.SessionLocal() as db:
                j_ab = db.query(Job).filter_by(job_id=jid_ab).one()
                assert j_ab.status == "failed"
                assert [e.event_type for e in db.query(Event).filter_by(source_id=jid_ab).all()] == [
                    "job.claim",
                    "job.fail_stale",
                ]

            # --- 3. R15-2: Two-slot background & sync spare-capacity fairness under repeated 503s (+901s sweep) ---
            for bg_fair in (False, True):
                ftag = f"fair-{'bg' if bg_fair else 'sync'}"
                _ra_p, sa, rra, pa = _register_session_and_project(f"{ftag}-a")
                _rb_p, sb, _rrb, pb = _register_session_and_project(f"{ftag}-b")
                sdir_f = tmp_path / f"sdir-{ftag}-{backend}"
                wf = WorkerRuntime(
                    client=bridge,
                    worker_id=worker_id,
                    workspace_roots=[tmp_path],
                    discover_capabilities=lambda: {"codex": True},
                    discover_sessions=lambda _roots: [],
                    background_jobs=bg_fair,
                    max_concurrent_jobs=2,
                    runtime_event_state_dir=sdir_f,
                )
                try:
                    wf.runtime_fabric_enabled = True
                    wf.runtime_fabric_settings = adv
                    ident_a = preparation_identity(
                        {
                            "target_session_id": sa,
                            "backend": "codex",
                            "payload": {"session_runtime_ref": rra},
                        },
                        sdir_f,
                    )
                    bridge.open_503_refs.add(ident_a.provider_conversation_ref)

                    req_a = api_tc.post(
                        f"/api/work-graph/v2/projects/{pa}/execution-environments/prepare",
                        headers=u_headers,
                        json={"mutation_id": f"prep-{ftag}-a", "session_id": sa},
                    )
                    assert req_a.status_code == 200
                    jid_a = req_a.json()["job_id"]

                    # First drain claims A and defers on 503 (#1)
                    wf._drain_jobs()
                    if bg_fair:
                        _wait_bg_idle(wf)
                    assert wf._deferred_job_ids_snapshot() == [jid_a]

                    # Queue independent job B, then run 3 drains during A's 503 outage (with 3rd drain at +901s!)
                    req_b = api_tc.post(
                        f"/api/work-graph/v2/projects/{pb}/execution-environments/prepare",
                        headers=u_headers,
                        json={"mutation_id": f"prep-{ftag}-b", "session_id": sb},
                    )
                    assert req_b.status_code == 200
                    jid_b = req_b.json()["job_id"]

                    for drain_idx in range(3):
                        if drain_idx == 2:
                            t_f901 = utcnow() + timedelta(seconds=901)
                            with monkeypatch.context() as mp_f901:
                                mp_f901.setattr(jr_mod, "utcnow", lambda: t_f901)
                                wf._drain_jobs()
                                if bg_fair:
                                    _wait_bg_idle(wf)
                        else:
                            wf._drain_jobs()
                            if bg_fair:
                                _wait_bg_idle(wf)

                    assert bridge.open_attempts_by_ref[ident_a.provider_conversation_ref] == 4
                    assert wf._deferred_job_ids_snapshot() == [jid_a]
                    with app.state.SessionLocal() as db:
                        ja_mid = db.query(Job).filter_by(job_id=jid_a).one()
                        jb_done = db.query(Job).filter_by(job_id=jid_b).one()
                        assert ja_mid.status == "running"
                        assert jb_done.status == "succeeded"
                        assert db.query(WorkspaceBinding).filter_by(project_id=pb).count() == 1
                        assert db.query(WorkspaceBinding).filter_by(project_id=pa).count() == 0

                    # Restore A's open route -> next drain completes A as well!
                    bridge.open_503_refs.discard(ident_a.provider_conversation_ref)
                    wf._drain_jobs()
                    if bg_fair:
                        _wait_bg_idle(wf)
                    assert wf._active_job_ids_snapshot() == []
                    with app.state.SessionLocal() as db:
                        ja_done = db.query(Job).filter_by(job_id=jid_a).one()
                        assert ja_done.status == "succeeded"
                        assert db.query(WorkspaceBinding).filter_by(project_id=pa).count() == 1
                finally:
                    bridge.open_503_refs.clear()
                    wf.shutdown()
    finally:
        app.state.db_engine.dispose()


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_g23_r17_atomic_stale_cutoff_guard_monotonic_concurrent_attestation_and_public_relay_empty_claim(
    tmp_path: Path,
    backend: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import timedelta
    import os
    import shutil
    import subprocess
    import threading
    import time
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from app.core.config import Settings
    from app.core.database import reset_database
    from app.core.json import dumps_json
    from app.core.resource_access import grant_worker_creator
    from app.factory import create_app
    from app.models import (
        AgentSession,
        Event,
        Job,
        RuntimeConversation,
        User,
        Worker,
        WorkspaceBinding,
        utcnow,
    )
    import app.core.job_recovery as jr_mod
    from agenthub_worker.codex_app_server import _runtime_identity
    from agenthub_worker.runtime import WorkerRuntime
    from agenthub_worker.strict_process import strict_process_supported
    from conftest import auth_headers, bootstrap_owner, create_worker

    if not strict_process_supported():
        pytest.skip("Actual preparation requires Windows Job Objects or a delegated cgroup v2 root")

    monkeypatch.setenv("AGENTHUB_OUTBOX_BACKEND", backend)

    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / f'g23-r17-{backend}.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        runtime_fabric_enabled=True,
        runtime_fabric_shadow_enabled=False,
        work_graph_v2_api_enabled=True,
        work_graph_v2_canonical_writes_enabled=True,
        orchestration_v1_api_enabled=True,
        orchestration_v1_writes_enabled=True,
        file_transfer_dir=str(tmp_path / f"transfers-r17-{backend}"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as api_tc:
            owner_info = bootstrap_owner(api_tc)
            u_headers = auth_headers(owner_info)
            w_info = create_worker(api_tc, f"w-g23-r17-{backend}")
            worker_id = w_info["worker"]["worker_id"]
            w_headers = {"Authorization": f"Bearer {w_info['worker_token']}"}
            hb0 = api_tc.post(
                f"/api/workers/{worker_id}/heartbeat",
                headers=w_headers,
                json={"status": "online", "capabilities": {"runtime_events_v1": True}},
            )
            assert hb0.status_code == 200
            adv = hb0.json()["runtime_fabric"]

            repo_tpl = tmp_path / f"repo-r17-tpl-{backend}"
            repo_tpl.mkdir(parents=True)
            subprocess.run(["git", "init", str(repo_tpl)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo_tpl), "config", "user.email", "t@example.com"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo_tpl), "config", "user.name", "T"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo_tpl), "remote", "add", "origin", "https://example.com/org/tpl.git"], check=True, capture_output=True)
            (repo_tpl / "README.md").write_text("clean\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo_tpl), "add", "README.md"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo_tpl), "commit", "-m", "init"], check=True, capture_output=True)

            def _make_repo(name: str) -> Path:
                repo = tmp_path / name
                shutil.copytree(repo_tpl, repo)
                subprocess.run(
                    ["git", "-C", str(repo), "remote", "set-url", "origin", f"https://example.com/org/{name}.git"],
                    check=True,
                    capture_output=True,
                )
                return repo

            with app.state.SessionLocal() as db:
                owner_row = db.query(User).filter(User.email == "owner@example.com").one()
                w_row = db.query(Worker).filter(Worker.worker_id == worker_id).one()
                w_row.os = "windows" if os.name == "nt" else "linux"
                w_row.workspace_roots_json = dumps_json([str(tmp_path)])
                w_row.status = "online"
                w_row.last_heartbeat_at = utcnow()
                w_row.capabilities_json = dumps_json(
                    {
                        "runtime_events_v1": True,
                        "work_execution_preparation_v1": True,
                        "work_execution_workspace_controls_v1": True,
                        "work_execution_cancellation_v1": True,
                        "work_execution_lease_watchdog_v1": True,
                        "work_execution_process_containment_v1": True,
                    }
                )
                grant_worker_creator(db, w_row, owner_row.id)
                db.commit()

            # --- 1. Round 16 Finding 3: Public relay accepts `{}`, empty body, & deferred_job_ids; rejects foreign worker_id ---
            _r_rel, sid_rel, _rref_rel, pid_rel = (
                _make_repo(f"rel-{backend}"),
                f"sid-r17-rel-{backend}",
                str(tmp_path / f"rel-{backend}.jsonl"),
                "",
            )
            with app.state.SessionLocal() as db:
                w_row = db.query(Worker).filter(Worker.worker_id == worker_id).one()
                db.add(
                    AgentSession(
                        space_id=w_row.space_id,
                        session_id=sid_rel,
                        worker_id=worker_id,
                        backend="codex",
                        workspace_root=str(_r_rel),
                        project_name="rel",
                        status="ready",
                        runtime_session_ref=_rref_rel,
                    )
                )
                db.commit()
            p_rel = api_tc.post(
                "/api/work-graph/v2/projects",
                headers=u_headers,
                json={"mutation_id": f"proj-r17-rel-{backend}", "name": "Relay P"},
            )
            assert p_rel.status_code == 200
            pid_rel = p_rel.json()["project_id"]
            assert api_tc.post("/api/worker/jobs/claim", headers=w_headers, json={}).status_code == 204
            assert api_tc.post("/api/worker/jobs/claim", headers=w_headers).status_code == 204
            assert (
                api_tc.post("/api/worker/jobs/claim", headers=w_headers, json={"worker_id": "foreign-worker"}).status_code
                == 403
            )
            prep_rel = api_tc.post(
                f"/api/work-graph/v2/projects/{pid_rel}/execution-environments/prepare",
                headers=u_headers,
                json={"mutation_id": f"prep-r17-rel-{backend}", "session_id": sid_rel},
            )
            assert prep_rel.status_code == 200
            rel_claim = api_tc.post("/api/worker/jobs/claim", headers=w_headers, json={})
            assert rel_claim.status_code == 200, rel_claim.text
            rel_jid = rel_claim.json()["job"]["job_id"]
            assert rel_jid == prep_rel.json()["job_id"]

            # --- 2. Round 16 Finding 2: Concurrent older attestation (+121s) MUST NOT overwrite newer (+122s) ---
            base_t0 = utcnow()
            with app.state.SessionLocal() as db:
                j_conc = db.query(Job).filter_by(job_id=rel_jid).one()
                j_conc.claimed_at = base_t0
                j_conc.updated_at = base_t0
                db.commit()

            orig_jr_utcnow = jr_mod.utcnow
            default_clock = [base_t0]
            tid_clock: dict[int, Any] = {}
            monkeypatch.setattr(
                jr_mod,
                "utcnow",
                lambda: tid_clock.get(threading.get_ident(), default_clock[0]),
            )

            t_120 = base_t0 + timedelta(seconds=120)
            t_121 = base_t0 + timedelta(seconds=121)
            t_122 = base_t0 + timedelta(seconds=122)

            # Order A: Older (+120s) commits first, newer (+121s) commits second -> advances to +121s, survives at +1020.5s!
            default_clock[0] = t_120
            assert (
                api_tc.post("/api/worker/jobs/claim", headers=w_headers, json={"deferred_job_ids": [rel_jid]}).status_code
                == 204
            )
            default_clock[0] = t_121
            assert (
                api_tc.post("/api/worker/jobs/claim", headers=w_headers, json={"deferred_job_ids": [rel_jid]}).status_code
                == 204
            )
            default_clock[0] = base_t0 + timedelta(seconds=1020, milliseconds=500)
            assert api_tc.post("/api/worker/jobs/claim", headers=w_headers, json={}).status_code == 204
            with app.state.SessionLocal() as db_ord_a:
                j_oa = db_ord_a.query(Job).filter_by(job_id=rel_jid).one()
                assert j_oa.status == "running" and j_oa.updated_at == t_121
                j_oa.updated_at = base_t0
                db_ord_a.commit()

            # Order B: Older (+121s) pauses after SELECT while newer (+122s) commits first -> preserves +122s!
            pause_121_ent, pause_121_rel = threading.Event(), threading.Event()
            orig_touch = jr_mod.touch_deferred_running_jobs
            orig_priv = jr_mod.is_job_privacy_erased

            def _hooked_touch(db_s: Any, wid: str, spid: str | None, dids: list[str] | None) -> int:
                my_tid = threading.get_ident()
                is_older = bool(dids and "marker-older-121" in dids)
                if is_older:
                    tid_clock[my_tid] = t_121
                try:
                    return orig_touch(db_s, wid, spid, dids)
                finally:
                    if is_older:
                        tid_clock.pop(my_tid, None)

            def _hooked_priv(db_s: Any, j_obj: Any, **kw: Any) -> bool:
                res = orig_priv(db_s, j_obj, **kw)
                if tid_clock.get(threading.get_ident()) == t_121 and not pause_121_ent.is_set():
                    pause_121_ent.set()
                    assert pause_121_rel.wait(timeout=10.0)
                return res

            import app.routers.internal as internal_mod

            monkeypatch.setattr(jr_mod, "touch_deferred_running_jobs", _hooked_touch)
            monkeypatch.setattr(internal_mod, "touch_deferred_running_jobs", _hooked_touch)
            monkeypatch.setattr(jr_mod, "is_job_privacy_erased", _hooked_priv)

            def _run_older_claim() -> None:
                r_o = TestClient(app).post(
                    "/api/worker/jobs/claim",
                    headers=w_headers,
                    json={"deferred_job_ids": [rel_jid, "marker-older-121"]},
                )
                assert r_o.status_code == 204

            th_old = threading.Thread(target=_run_older_claim)
            th_old.start()
            assert pause_121_ent.wait(timeout=10.0)

            # Newer +122s attestation commits first on a separate session!
            default_clock[0] = t_122
            r_new = api_tc.post(
                "/api/worker/jobs/claim",
                headers=w_headers,
                json={"deferred_job_ids": [rel_jid]},
            )
            assert r_new.status_code == 204
            with app.state.SessionLocal() as db_chk1:
                assert db_chk1.query(Job).filter_by(job_id=rel_jid).one().updated_at == t_122

            # Resume older +121s attestation -> MUST preserve +122s!
            pause_121_rel.set()
            th_old.join(timeout=10.0)
            monkeypatch.setattr(jr_mod, "touch_deferred_running_jobs", orig_touch)
            monkeypatch.setattr(internal_mod, "touch_deferred_running_jobs", orig_touch)
            monkeypatch.setattr(jr_mod, "is_job_privacy_erased", orig_priv)

            with app.state.SessionLocal() as db_chk2:
                assert db_chk2.query(Job).filter_by(job_id=rel_jid).one().updated_at == t_122

            # Ordinary claim at +1021.5s (0.5s BEFORE +122s's 900s deadline) MUST NOT stale-fail!
            default_clock[0] = base_t0 + timedelta(seconds=1021, milliseconds=500)
            assert api_tc.post("/api/worker/jobs/claim", headers=w_headers, json={}).status_code == 204
            with app.state.SessionLocal() as db_chk3:
                assert db_chk3.query(Job).filter_by(job_id=rel_jid).one().status == "running"

            # Unrenewed claim at +1022.5s (0.5s PAST +122s's 900s deadline) fails stale cleanly!
            default_clock[0] = base_t0 + timedelta(seconds=1022, milliseconds=500)
            assert api_tc.post("/api/worker/jobs/claim", headers=w_headers, json={}).status_code == 204
            with app.state.SessionLocal() as db_chk4:
                assert db_chk4.query(Job).filter_by(job_id=rel_jid).one().status == "failed"

            # --- 3. Round 16 Finding 1: Both stale-sweep overlap schedules (pause_after_select & pause_before_cas) ---
            class R17Bridge:
                def __init__(self) -> None:
                    self.hold_gates: dict[str, tuple[threading.Event, threading.Event]] = {}
                    self.lock = threading.Lock()

                def heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
                    r = TestClient(app).post(f"/api/workers/{worker_id}/heartbeat", headers=w_headers, json=payload)
                    assert r.status_code == 200, r.text
                    return r.json()

                def open_runtime(self, payload: Any, *, previous_lease_token: str | None = None) -> dict[str, Any]:
                    hdrs = dict(w_headers)
                    if previous_lease_token:
                        hdrs["X-AgentHub-Runtime-Lease"] = previous_lease_token
                    with self.lock:
                        r = api_tc.post("/api/internal/runtime/v1/open", headers=hdrs, json=payload)
                    assert r.status_code == 200, r.text
                    return r.json()

                def publish_runtime_events(self, payload: Any, *, lease_token: str) -> dict[str, Any]:
                    ev0 = str(payload["events"][0]["event_id"])
                    hdrs = {**w_headers, "X-AgentHub-Runtime-Lease": lease_token}
                    with self.lock:
                        r = api_tc.post("/api/internal/runtime/v1/events", headers=hdrs, json=payload)
                    assert r.status_code == 200, r.text
                    body = r.json()
                    gate = self.hold_gates.get(ev0)
                    if gate is not None and not gate[1].is_set():
                        gate[0].set()
                        assert gate[1].wait(timeout=10.0)
                    return body

                def claim_job(self, *, deferred_job_ids: list[str] | None = None) -> dict[str, Any] | None:
                    body: dict[str, Any] = {"worker_id": worker_id}
                    if deferred_job_ids:
                        body["deferred_job_ids"] = list(deferred_job_ids)
                    with self.lock:
                        r = api_tc.post("/api/internal/jobs/claim", headers=w_headers, json=body)
                    if r.status_code == 204:
                        return None
                    assert r.status_code == 200, r.text
                    return r.json()["job"]

                def complete_job(self, job_id: str, result_text: str) -> None:
                    with self.lock:
                        r = api_tc.post(
                            f"/api/internal/jobs/{job_id}/complete",
                            headers=w_headers,
                            json={"worker_id": worker_id, "result_text": result_text},
                        )
                    assert r.status_code == 200, r.text

                def fail_job(self, job_id: str, error_text: str) -> None:
                    with self.lock:
                        api_tc.post(
                            f"/api/internal/jobs/{job_id}/fail",
                            headers=w_headers,
                            json={"worker_id": worker_id, "error_text": error_text},
                        )

            bridge17 = R17Bridge()

            def _wait_bg17(wr_inst: WorkerRuntime) -> None:
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    with wr_inst._active_jobs_lock:
                        wr_inst._collect_finished_jobs()
                        if not wr_inst._active_jobs:
                            return
                    time.sleep(0.02)
                raise AssertionError("bg executor did not settle")

            for bg_ov in (False, True):
                for pause_mode in ("after_select", "before_cas"):
                    otag = f"ov-{'bg' if bg_ov else 'sync'}-{pause_mode}"
                    repo_o = _make_repo(f"repo-{otag}-{backend}")
                    sid_o = f"sid-r17-{otag}"
                    rref_o = str(tmp_path / f"prov-{otag}-{backend}.jsonl")
                    with app.state.SessionLocal() as db:
                        w_row = db.query(Worker).filter(Worker.worker_id == worker_id).one()
                        db.add(
                            AgentSession(
                                space_id=w_row.space_id,
                                session_id=sid_o,
                                worker_id=worker_id,
                                backend="codex",
                                workspace_root=str(repo_o),
                                project_name=otag,
                                status="ready",
                                runtime_session_ref=rref_o,
                            )
                        )
                        db.commit()
                    pr_o = api_tc.post(
                        "/api/work-graph/v2/projects",
                        headers=u_headers,
                        json={"mutation_id": f"proj-r17-{otag}-{backend}", "name": f"P {otag}"},
                    )
                    assert pr_o.status_code == 200
                    pid_o = pr_o.json()["project_id"]

                    sdir_o = tmp_path / f"sdir-{otag}-{backend}"
                    wro = WorkerRuntime(
                        client=bridge17,
                        worker_id=worker_id,
                        workspace_roots=[tmp_path],
                        discover_capabilities=lambda: {"codex": True},
                        discover_sessions=lambda _roots: [],
                        background_jobs=bg_ov,
                        runtime_event_state_dir=sdir_o,
                    )
                    g2_rel_o = threading.Event()
                    sw_ent, sw_rel = threading.Event(), threading.Event()
                    try:
                        wro.runtime_fabric_enabled = True
                        wro.runtime_fabric_settings = adv
                        ident_o = _runtime_identity(
                            {"target_session_id": sid_o, "backend": "codex", "payload": {"runtime_session_ref": rref_o}},
                            state_root=sdir_o,
                        )
                        wro.queue_runtime_event(
                            ident_o,
                            "s",
                            {
                                **_event(f"r17-g1-{otag}"),
                                "provider_event_id": f"prov-r17-g1-{otag}",
                                "payload": {"execution": "succeeded"},
                            },
                        )
                        assert wro.flush_runtime_events(ident_o) == 1

                        g2_ev_o = f"r17-g2-{otag}"
                        g2_ent_o = threading.Event()
                        bridge17.hold_gates[g2_ev_o] = (g2_ent_o, g2_rel_o)
                        wro.queue_runtime_event(
                            ident_o,
                            "s",
                            {
                                **_event(g2_ev_o),
                                "provider_event_id": f"prov-{g2_ev_o}",
                                "payload": {"execution": "succeeded"},
                            },
                        )
                        do_res: list[int] = []
                        th_do = threading.Thread(target=lambda: do_res.append(wro.flush_runtime_events(ident_o)))
                        th_do.start()
                        assert g2_ent_o.wait(timeout=10.0)

                        t_claim0 = orig_jr_utcnow()
                        default_clock[0] = t_claim0

                        req_o = api_tc.post(
                            f"/api/work-graph/v2/projects/{pid_o}/execution-environments/prepare",
                            headers=u_headers,
                            json={"mutation_id": f"prep-r17-{otag}-{backend}", "session_id": sid_o},
                        )
                        assert req_o.status_code == 200
                        jid_o = req_o.json()["job_id"]

                        wro._drain_jobs()
                        if bg_ov:
                            _wait_bg17(wro)
                        assert wro._deferred_job_ids_snapshot() == [jid_o]

                        # Attest at +121s (deadline = t_claim0 + 1021s)
                        default_clock[0] = t_claim0 + timedelta(seconds=121)
                        wro.heartbeat_once()

                        # Release Gen 2 terminal response
                        g2_rel_o.set()
                        th_do.join(timeout=10.0)
                        assert do_res == [1]

                        arm_sweep = [True]
                        orig_recover_rows = jr_mod._recover_job_rows
                        orig_cas_guard = jr_mod._cas_guard_running_job_for_recovery
                        default_clock[0] = (
                            t_claim0 + timedelta(seconds=1020)
                            if pause_mode == "after_select"
                            else t_claim0 + timedelta(seconds=1022)
                        )

                        def _hooked_recover_rows(db_s: Any, jobs_list: list[Job], **kw: Any) -> int:
                            my_tid = threading.get_ident()
                            paused_here = False
                            if (
                                pause_mode == "after_select"
                                and arm_sweep[0]
                                and any(j.job_id == jid_o for j in jobs_list)
                            ):
                                arm_sweep[0] = False
                                paused_here = True
                                sw_ent.set()
                                assert sw_rel.wait(timeout=10.0)
                                tid_clock[my_tid] = t_claim0 + timedelta(seconds=1022)
                            try:
                                return orig_recover_rows(db_s, jobs_list, **kw)
                            finally:
                                if paused_here:
                                    tid_clock.pop(my_tid, None)

                        def _hooked_cas(db_s: Any, j_obj: Job, **kw: Any) -> bool:
                            if pause_mode == "before_cas" and arm_sweep[0] and j_obj.job_id == jid_o:
                                arm_sweep[0] = False
                                sw_ent.set()
                                assert sw_rel.wait(timeout=10.0)
                            return orig_cas_guard(db_s, j_obj, **kw)

                        monkeypatch.setattr(jr_mod, "_recover_job_rows", _hooked_recover_rows)
                        monkeypatch.setattr(jr_mod, "_cas_guard_running_job_for_recovery", _hooked_cas)

                        def _run_sweep() -> None:
                            r_sw = TestClient(app).post("/api/worker/jobs/claim", headers=w_headers, json={})
                            assert r_sw.status_code == 204

                        th_sw = threading.Thread(target=_run_sweep)
                        th_sw.start()
                        assert sw_ent.wait(timeout=10.0)

                        # Separate worker heartbeat renews ownership BEFORE sweep executes DB guard!
                        t_renew = (
                            t_claim0 + timedelta(seconds=1020)
                            if pause_mode == "after_select"
                            else t_claim0 + timedelta(seconds=1022)
                        )
                        default_clock[0] = t_renew
                        wro.heartbeat_once()
                        with app.state.SessionLocal() as db_v:
                            jv = db_v.query(Job).filter_by(job_id=jid_o).one()
                            assert jv.status == "running" and jv.updated_at == t_renew

                        # Resume sweep 1 second past OLD deadline (+1022s) -> atomic DB guard MUST protect job!
                        sw_rel.set()
                        th_sw.join(timeout=10.0)
                        monkeypatch.setattr(jr_mod, "_recover_job_rows", orig_recover_rows)
                        monkeypatch.setattr(jr_mod, "_cas_guard_running_job_for_recovery", orig_cas_guard)

                        with app.state.SessionLocal() as db_v2:
                            assert db_v2.query(Job).filter_by(job_id=jid_o).one().status == "running"

                        # Normal drain completes the original job on active Gen 3 with 1 binding!
                        default_clock[0] = t_claim0 + timedelta(seconds=1023)
                        wro._drain_jobs()
                        if bg_ov:
                            _wait_bg17(wro)
                        assert wro._active_job_ids_snapshot() == []
                        with app.state.SessionLocal() as db_done:
                            j_ok = db_done.query(Job).filter_by(job_id=jid_o).one()
                            assert j_ok.status == "succeeded"
                            assert db_done.query(WorkspaceBinding).filter_by(project_id=pid_o).count() == 1
                            assert [
                                e.event_type for e in db_done.query(Event).filter_by(source_id=jid_o).all()
                            ] == ["job.claim", "job.complete"]
                            conv_o = db_done.scalar(
                                select(RuntimeConversation).where(
                                    RuntimeConversation.provider_conversation_ref
                                    == ident_o.provider_conversation_ref
                                )
                            )
                            assert conv_o is not None and conv_o.active_generation == 3
                    finally:
                        g2_rel_o.set()
                        sw_rel.set()
                        if "th_do" in locals():
                            th_do.join(timeout=5.0)
                        if "th_sw" in locals():
                            th_sw.join(timeout=5.0)
                        wro.shutdown()
    finally:
        app.state.db_engine.dispose()


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_g23_r18_progress_vs_heartbeat_monotonic_timestamp_with_production_relay_client(
    tmp_path: Path,
    backend: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import timedelta
    import os
    import shutil
    import subprocess
    import threading
    import time
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from app.core.config import Settings
    from app.core.database import reset_database
    from app.core.json import dumps_json
    from app.core.resource_access import grant_worker_creator
    from app.factory import create_app
    from app.models import (
        AgentSession,
        Event,
        Job,
        RuntimeConversation,
        User,
        Worker,
        WorkspaceBinding,
        utcnow,
    )
    import app.core.job_recovery as jr_mod
    import app.job_receipts as receipts_mod
    from agenthub_worker.client import AgentHubClient
    from agenthub_worker.codex_app_server import _runtime_identity
    from agenthub_worker.runtime import WorkerRuntime
    from agenthub_worker.strict_process import strict_process_supported
    from conftest import auth_headers, bootstrap_owner

    if not strict_process_supported():
        pytest.skip("Actual preparation requires Windows Job Objects or a delegated cgroup v2 root")

    monkeypatch.setenv("AGENTHUB_OUTBOX_BACKEND", backend)

    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / f'g23-r18-{backend}.db').as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        runtime_fabric_enabled=True,
        runtime_fabric_shadow_enabled=False,
        work_graph_v2_api_enabled=True,
        work_graph_v2_canonical_writes_enabled=True,
        orchestration_v1_api_enabled=True,
        orchestration_v1_writes_enabled=True,
        file_transfer_dir=str(tmp_path / f"transfers-r18-{backend}"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as api_tc:
            owner_info = bootstrap_owner(api_tc)
            u_headers = auth_headers(owner_info)
            enr = api_tc.post(
                "/api/worker-enrollments",
                headers=u_headers,
                json={"label": f"r18-{backend}", "expires_in_hours": 2},
            )
            assert enr.status_code == 200
            worker_id = f"w-g23-r18-{backend}"
            enrolled = api_tc.post(
                "/api/worker/enroll",
                json={
                    "enrollment_token": enr.json()["enrollment_token"],
                    "worker_id": worker_id,
                    "machine_name": "R18Worker",
                    "os": "windows" if os.name == "nt" else "linux",
                    "connection_mode": "public_relay",
                    "transport_state": "polling",
                    "reachable_backends": ["codex"],
                    "workspace_roots": [str(tmp_path)],
                    "capabilities": {
                        "codex": True,
                        "runtime_events_v1": True,
                        "work_execution_preparation_v1": True,
                        "work_execution_workspace_controls_v1": True,
                        "work_execution_cancellation_v1": True,
                        "work_execution_lease_watchdog_v1": True,
                        "work_execution_process_containment_v1": True,
                    },
                },
            )
            assert enrolled.status_code == 200, enrolled.text
            w_token = enrolled.json()["worker_token"]
            w_headers = {"Authorization": f"Bearer {w_token}"}
            hb0 = api_tc.post(
                "/api/worker/heartbeat",
                headers=w_headers,
                json={"status": "online", "capabilities": {"codex": True, "runtime_events_v1": True}},
            )
            assert hb0.status_code == 200
            adv = hb0.json()["runtime_fabric"]

            with app.state.SessionLocal() as db:
                owner_row = db.query(User).filter(User.email == "owner@example.com").one()
                w_row = db.query(Worker).filter(Worker.worker_id == worker_id).one()
                w_row.workspace_roots_json = dumps_json([str(tmp_path)])
                w_row.capabilities_json = dumps_json(
                    {
                        "codex": True,
                        "runtime_events_v1": True,
                        "work_execution_preparation_v1": True,
                        "work_execution_workspace_controls_v1": True,
                        "work_execution_cancellation_v1": True,
                        "work_execution_lease_watchdog_v1": True,
                        "work_execution_process_containment_v1": True,
                    }
                )
                grant_worker_creator(db, w_row, owner_row.id)
                db.commit()

            repo_tpl = tmp_path / f"repo-r18-tpl-{backend}"
            repo_tpl.mkdir(parents=True)
            subprocess.run(["git", "init", str(repo_tpl)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo_tpl), "config", "user.email", "t@example.com"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo_tpl), "config", "user.name", "T"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo_tpl), "remote", "add", "origin", "https://example.com/org/tpl.git"], check=True, capture_output=True)
            (repo_tpl / "README.md").write_text("clean\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo_tpl), "add", "README.md"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo_tpl), "commit", "-m", "init"], check=True, capture_output=True)

            def _make_repo(name: str) -> Path:
                repo = tmp_path / name
                shutil.copytree(repo_tpl, repo)
                subprocess.run(
                    ["git", "-C", str(repo), "remote", "set-url", "origin", f"https://example.com/org/{name}.git"],
                    check=True,
                    capture_output=True,
                )
                return repo

            orig_jr_utcnow = jr_mod.utcnow
            default_clock = [orig_jr_utcnow()]
            progress_clock = [default_clock[0]]
            monkeypatch.setattr(jr_mod, "utcnow", lambda: default_clock[0])
            monkeypatch.setattr(receipts_mod, "utcnow", lambda: progress_clock[0])

            def _wait_bg18(wr_inst: WorkerRuntime) -> None:
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    with wr_inst._active_jobs_lock:
                        wr_inst._collect_finished_jobs()
                        if not wr_inst._active_jobs:
                            return
                    time.sleep(0.02)
                raise AssertionError("bg executor did not settle")

            for bg_mode in (False, True):
                for commit_order in ("delayed_progress_after_heartbeat", "progress_before_heartbeat"):
                    tag = f"{'bg' if bg_mode else 'sync'}-{commit_order}"
                    repo = _make_repo(f"repo-r18-{tag}-{backend}")
                    sid = f"sid-r18-{tag}"
                    rref = str(tmp_path / f"prov-r18-{tag}-{backend}.jsonl")
                    with app.state.SessionLocal() as db:
                        w_row = db.query(Worker).filter(Worker.worker_id == worker_id).one()
                        db.add(
                            AgentSession(
                                space_id=w_row.space_id,
                                session_id=sid,
                                worker_id=worker_id,
                                backend="codex",
                                workspace_root=str(repo),
                                project_name=tag,
                                status="ready",
                                runtime_session_ref=rref,
                            )
                        )
                        db.commit()
                    pr = api_tc.post(
                        "/api/work-graph/v2/projects",
                        headers=u_headers,
                        json={"mutation_id": f"proj-r18-{tag}-{backend}", "name": f"P {tag}"},
                    )
                    assert pr.status_code == 200
                    pid = pr.json()["project_id"]

                    # Production AgentHubClient in public_relay mode backed by in-process TestClient(app)
                    prod_client = AgentHubClient("http://testserver", worker_id, w_token, mode="public_relay")
                    prod_client._client.close()
                    prod_client._client = TestClient(app)

                    hold_ev_ent, hold_ev_rel = threading.Event(), threading.Event()
                    hold_open_ent, hold_open_rel = threading.Event(), threading.Event()
                    arm_hold_open = [False]
                    g2_ev = f"r18-g2-{tag}"
                    orig_post = prod_client._post

                    def _wrapped_post(
                        path: str,
                        *,
                        json: dict[str, Any],
                        headers: dict[str, str] | None = None,
                        _orig: Any = orig_post,
                        _ev: str = g2_ev,
                        _he: threading.Event = hold_ev_ent,
                        _hr: threading.Event = hold_ev_rel,
                        _oe: threading.Event = hold_open_ent,
                        _or: threading.Event = hold_open_rel,
                        _arm: list[bool] = arm_hold_open,
                    ) -> httpx.Response:
                        if path.endswith("/runtime/v1/open") and _arm[0]:
                            _arm[0] = False
                            _oe.set()
                            assert _or.wait(timeout=10.0)
                        resp = _orig(path, json=json, headers=headers)
                        if path.endswith("/runtime/v1/events") and json.get("events", [{}])[0].get("event_id") == _ev:
                            _he.set()
                            assert _hr.wait(timeout=10.0)
                        return resp

                    prod_client._post = _wrapped_post  # type: ignore[method-assign]

                    sdir = tmp_path / f"sdir-r18-{tag}-{backend}"
                    wr = WorkerRuntime(
                        client=prod_client,
                        worker_id=worker_id,
                        workspace_roots=[tmp_path],
                        discover_capabilities=lambda: {"codex": True},
                        discover_sessions=lambda _roots: [],
                        background_jobs=bg_mode,
                        runtime_event_state_dir=sdir,
                    )
                    prog_ent, prog_rel = threading.Event(), threading.Event()
                    try:
                        wr.runtime_fabric_enabled = True
                        wr.runtime_fabric_settings = adv
                        ident = _runtime_identity(
                            {"target_session_id": sid, "backend": "codex", "payload": {"runtime_session_ref": rref}},
                            state_root=sdir,
                        )
                        wr.queue_runtime_event(
                            ident,
                            "s",
                            {
                                **_event(f"r18-g1-{tag}"),
                                "provider_event_id": f"prov-r18-g1-{tag}",
                                "payload": {"execution": "succeeded"},
                            },
                        )
                        assert wr.flush_runtime_events(ident) == 1

                        wr.queue_runtime_event(
                            ident,
                            "s",
                            {
                                **_event(g2_ev),
                                "provider_event_id": f"prov-{g2_ev}",
                                "payload": {"execution": "succeeded"},
                            },
                        )
                        d_res: list[int] = []
                        th_d = threading.Thread(target=lambda: d_res.append(wr.flush_runtime_events(ident)))
                        th_d.start()
                        assert hold_ev_ent.wait(timeout=10.0)

                        t0 = orig_jr_utcnow()
                        default_clock[0] = t0
                        progress_clock[0] = t0

                        req = api_tc.post(
                            f"/api/work-graph/v2/projects/{pid}/execution-environments/prepare",
                            headers=u_headers,
                            json={"mutation_id": f"prep-r18-{tag}-{backend}", "session_id": sid},
                        )
                        assert req.status_code == 200
                        jid = req.json()["job_id"]

                        # First drain claims job, emits initial progress at t0, and defers while Gen 2 settles
                        wr._drain_jobs()
                        if bg_mode:
                            _wait_bg18(wr)
                        assert wr._deferred_job_ids_snapshot() == [jid]

                        # Release Gen 2 terminal reply -> retires Gen 2!
                        hold_ev_rel.set()
                        th_d.join(timeout=10.0)
                        assert d_res == [1]

                        t_121 = t0 + timedelta(seconds=121)
                        t_122 = t0 + timedelta(seconds=122)
                        progress_clock[0] = t_121
                        arm_hold_open[0] = True

                        if commit_order == "delayed_progress_after_heartbeat":
                            # Pause inside receipts_mod.progress right after `utcnow()` sampled +121s, BEFORE SQL UPDATE!
                            arm_prog_pause = [True]

                            def _paused_prog_utcnow(
                                _arm: list[bool] = arm_prog_pause,
                                _pe: threading.Event = prog_ent,
                                _pr: threading.Event = prog_rel,
                                _t121: Any = t_121,
                            ) -> Any:
                                if _arm[0]:
                                    _arm[0] = False
                                    _pe.set()
                                    assert _pr.wait(timeout=10.0)
                                return _t121

                            monkeypatch.setattr(receipts_mod, "utcnow", _paused_prog_utcnow)
                            th_retry = threading.Thread(target=wr._drain_jobs)
                            th_retry.start()
                            assert prog_ent.wait(timeout=10.0)

                            # Heartbeat commits +122s first!
                            default_clock[0] = t_122
                            hb_client = AgentHubClient("http://testserver", worker_id, w_token, mode="public_relay")
                            hb_client._client.close()
                            hb_client._client = TestClient(app)
                            hb_client.heartbeat({"status": "online", "active_job_ids": [jid], "deferred_job_ids": [jid]})
                            with app.state.SessionLocal() as db_c1:
                                jc1 = db_c1.query(Job).filter_by(job_id=jid).one()
                                assert jc1.status == "running" and jc1.updated_at == t_122

                            # Resume older +121s progress update -> returns 200 AND preserves +122s!
                            prog_rel.set()
                            assert hold_open_ent.wait(timeout=10.0)
                            monkeypatch.setattr(receipts_mod, "utcnow", lambda: progress_clock[0])
                        else:
                            # Progress commits +121s first, then heartbeat commits +122s!
                            th_retry = threading.Thread(target=wr._drain_jobs)
                            th_retry.start()
                            assert hold_open_ent.wait(timeout=10.0)
                            with app.state.SessionLocal() as db_c0:
                                assert db_c0.query(Job).filter_by(job_id=jid).one().updated_at == t_121
                            default_clock[0] = t_122
                            hb_client2 = AgentHubClient("http://testserver", worker_id, w_token, mode="public_relay")
                            hb_client2._client.close()
                            hb_client2._client = TestClient(app)
                            hb_client2.heartbeat({"status": "online", "active_job_ids": [jid], "deferred_job_ids": [jid]})

                        with app.state.SessionLocal() as db_c2:
                            jc2 = db_c2.query(Job).filter_by(job_id=jid).one()
                            assert jc2.status == "running" and jc2.updated_at == t_122

                        # Ordinary claim sweep at +1021.5s (0.5s before +122s's 900s deadline) MUST keep job running!
                        default_clock[0] = t0 + timedelta(seconds=1021, milliseconds=500)
                        assert api_tc.post("/api/worker/jobs/claim", headers=w_headers, json={}).status_code == 204
                        with app.state.SessionLocal() as db_c3:
                            assert db_c3.query(Job).filter_by(job_id=jid).one().status == "running"

                        # Let retry continue -> opens Gen 3, completes with HTTP 200 and 1 WorkspaceBinding!
                        progress_clock[0] = t0 + timedelta(seconds=1021, milliseconds=600)
                        hold_open_rel.set()
                        th_retry.join(timeout=10.0)
                        if bg_mode:
                            _wait_bg18(wr)

                        assert wr._active_job_ids_snapshot() == []
                        with app.state.SessionLocal() as db_done:
                            j_ok = db_done.query(Job).filter_by(job_id=jid).one()
                            assert j_ok.status == "succeeded"
                            assert db_done.query(WorkspaceBinding).filter_by(project_id=pid).count() == 1
                            ev_types = [e.event_type for e in db_done.query(Event).filter_by(source_id=jid).all()]
                            assert "job.progress" in ev_types and ev_types[-1] == "job.complete"
                            conv = db_done.scalar(
                                select(RuntimeConversation).where(
                                    RuntimeConversation.provider_conversation_ref
                                    == ident.provider_conversation_ref
                                )
                            )
                            assert conv is not None and conv.active_generation == 3
                    finally:
                        hold_ev_rel.set()
                        hold_open_rel.set()
                        prog_rel.set()
                        if "th_d" in locals():
                            th_d.join(timeout=5.0)
                        if "th_retry" in locals():
                            th_retry.join(timeout=5.0)
                        wr.shutdown()

            # Post-expiry stale-failure control & stale-attempt 409 check after progress/heartbeat overlap!
            repo_exp = _make_repo(f"repo-r18-exp-{backend}")
            sid_exp = f"sid-r18-exp-{backend}"
            with app.state.SessionLocal() as db:
                w_row = db.query(Worker).filter(Worker.worker_id == worker_id).one()
                db.add(
                    AgentSession(
                        space_id=w_row.space_id,
                        session_id=sid_exp,
                        worker_id=worker_id,
                        backend="codex",
                        workspace_root=str(repo_exp),
                        project_name="exp",
                        status="ready",
                        runtime_session_ref=str(tmp_path / f"exp-{backend}.jsonl"),
                    )
                )
                db.commit()
            pr_exp = api_tc.post(
                "/api/work-graph/v2/projects",
                headers=u_headers,
                json={"mutation_id": f"proj-r18-exp-{backend}", "name": "P exp"},
            )
            pid_exp = pr_exp.json()["project_id"]
            t_e0 = orig_jr_utcnow()
            default_clock[0] = t_e0
            progress_clock[0] = t_e0 + timedelta(seconds=121)
            rq_exp = api_tc.post(
                f"/api/work-graph/v2/projects/{pid_exp}/execution-environments/prepare",
                headers=u_headers,
                json={"mutation_id": f"prep-r18-exp-{backend}", "session_id": sid_exp},
            )
            cl_exp = api_tc.post("/api/worker/jobs/claim", headers=w_headers, json={})
            assert cl_exp.status_code == 200
            j_exp = cl_exp.json()["job"]
            jid_exp = j_exp["job_id"]
            assert jid_exp == rq_exp.json()["job_id"]
            default_clock[0] = t_e0 + timedelta(seconds=122)
            api_tc.post(
                "/api/worker/heartbeat",
                headers=w_headers,
                json={"status": "online", "active_job_ids": [jid_exp], "deferred_job_ids": [jid_exp]},
            )
            # Older progress (+121s) returns 200, records job.progress, and keeps +122s; wrong attempt returns 409!
            with app.state.SessionLocal() as db_att:
                attempt_iso = receipts_mod.timestamp(
                    db_att.query(Job).filter_by(job_id=jid_exp).one().claimed_at
                )
            assert (
                api_tc.post(
                    f"/api/worker/jobs/{jid_exp}/progress",
                    headers=w_headers,
                    json={"worker_id": worker_id, "attempt": "1999-01-01T00:00:00.000000Z", "stage": "executing"},
                ).status_code
                == 409
            )
            assert (
                api_tc.post(
                    f"/api/worker/jobs/{jid_exp}/progress",
                    headers=w_headers,
                    json={"worker_id": worker_id, "attempt": attempt_iso, "stage": "executing"},
                ).status_code
                == 200
            )
            with app.state.SessionLocal() as db_ec:
                assert db_ec.query(Job).filter_by(job_id=jid_exp).one().updated_at == t_e0 + timedelta(seconds=122)
            default_clock[0] = t_e0 + timedelta(seconds=1022, milliseconds=500)
            assert api_tc.post("/api/worker/jobs/claim", headers=w_headers, json={}).status_code == 204
            with app.state.SessionLocal() as db_ef:
                assert db_ef.query(Job).filter_by(job_id=jid_exp).one().status == "failed"
    finally:
        app.state.db_engine.dispose()
