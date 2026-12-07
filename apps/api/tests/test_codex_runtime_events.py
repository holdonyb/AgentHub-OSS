from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agenthub_worker.codex_app_server import (
    CodexRuntimeEventAdapter,
    read_codex_transcript_backfill,
)


def _job(tmp_path: Path) -> dict[str, Any]:
    return {
        "job_id": "job-runtime-1",
        "target_session_id": "compat-session-1",
        "workspace_root": str(tmp_path),
        "payload": {
            "prompt": "continue",
            "runtime_session_ref": str(tmp_path / "rollout.jsonl"),
            "controls": {},
        },
    }


class RecordingRuntimeClient:
    runtime_fabric_enabled = True

    def __init__(self, state_dir: Path) -> None:
        self.runtime_event_state_dir = state_dir
        self.events: list[tuple[object, str, dict[str, Any]]] = []
        self.flushes = 0

    def queue_runtime_event(self, identity: object, stream_id: str, event: dict[str, Any]) -> None:
        self.events.append((identity, stream_id, event))

    def flush_runtime_events(self, identity: object) -> int:
        self.flushes += 1
        return len(self.events)


def test_codex_adapter_emits_versioned_lifecycle_and_preserves_provider_ids(tmp_path: Path) -> None:
    client = RecordingRuntimeClient(tmp_path / "runtime-state")
    adapter = CodexRuntimeEventAdapter(_job(tmp_path), client=client)

    adapter.started()
    adapter.observe(
        {
            "method": "item/completed",
            "params": {
                "eventId": "provider-event-9",
                "threadId": "codex-thread-1",
                "turnId": "turn-3",
                "item": {
                    "id": "item-7",
                    "revision": 4,
                    "type": "agentMessage",
                    "text": "structured answer",
                },
            },
        }
    )
    adapter.observe(
        {
            "method": "turn/completed",
            "params": {
                "eventId": "provider-event-10",
                "threadId": "codex-thread-1",
                "turnId": "turn-3",
                "turn": {"status": "completed"},
            },
        }
    )

    events = [event for _, _, event in client.events]
    assert [(event["payload_schema"], event["payload"]) for event in events[:4]] == [
        ("connectivity.changed.v1", {"connectivity": "online"}),
        (
            "capability.changed.v1",
            {"capability_key": "permission_events", "availability": "known", "value": True},
        ),
        (
            "capability.changed.v1",
            {"capability_key": "timeline_revisions", "availability": "known", "value": True},
        ),
        ("execution.changed.v1", {"execution": "running"}),
    ]
    timeline = next(event for event in events if event["payload_schema"] == "timeline.item.v1")
    assert timeline["provider_event_id"] == "provider-event-9"
    assert timeline["payload"] == {
        "provider_item_id": "item-7",
        "provider_revision": 4,
        "text": "structured answer",
    }
    terminal = events[-1]
    assert terminal["provider_event_id"] == "provider-event-10"
    assert terminal["payload"] == {"execution": "succeeded"}
    assert all(event["source"] == "provider_structured" for event in events if event["payload_schema"] != "connectivity.changed.v1")
    assert client.events[0][1] == "codex-app-server"

    identity = client.events[0][0]
    assert getattr(identity, "provider") == "codex"
    assert getattr(identity, "provider_scope_ref") == "default"
    assert getattr(identity, "provider_conversation_ref").startswith("codex_ref_")
    assert getattr(identity, "provider_runtime_ref") == getattr(identity, "provider_conversation_ref")
    assert getattr(identity, "compat_session_id") == "compat-session-1"
    assert "continue" not in getattr(identity, "conversation_key")
    assert str(tmp_path) not in json.dumps(identity.to_dict())

    same_worker = CodexRuntimeEventAdapter(_job(tmp_path), client=client)
    other_worker = CodexRuntimeEventAdapter(
        _job(tmp_path),
        client=RecordingRuntimeClient(tmp_path / "other-runtime-state"),
    )
    assert same_worker.identity.provider_conversation_ref == identity.provider_conversation_ref
    assert other_worker.identity.provider_conversation_ref != identity.provider_conversation_ref


def test_codex_adapter_permission_resolution_only_closes_matching_request(tmp_path: Path) -> None:
    client = RecordingRuntimeClient(tmp_path / "runtime-state")
    adapter = CodexRuntimeEventAdapter(_job(tmp_path), client=client)

    adapter.permission_requested("request-7", kind="permission", provider_event_id="approval-7")
    adapter.permission_resolved("request-7", provider_event_id="approval-7-resolved")

    attention = [
        event
        for _, _, event in client.events
        if event["payload_schema"] == "attention.changed.v1"
    ]
    assert [event["payload"] for event in attention] == [
        {"attention_kind": "permission", "request_id": "request-7"},
        {"attention_kind": "none", "request_id": "request-7"},
    ]
    assert client.flushes == 2


def test_codex_adapter_ignores_unversioned_timeline_as_structured_evidence(tmp_path: Path) -> None:
    client = RecordingRuntimeClient(tmp_path / "runtime-state")
    adapter = CodexRuntimeEventAdapter(_job(tmp_path), client=client)

    adapter.observe(
        {
            "method": "item/completed",
            "params": {"eventId": "provider-event", "item": {"id": "item-1", "text": "no revision"}},
        }
    )

    assert not client.events


def test_codex_adapter_does_not_enqueue_a_schema_the_server_did_not_negotiate(tmp_path: Path) -> None:
    client = RecordingRuntimeClient(tmp_path / "runtime-state")
    client.runtime_fabric_supported_schemas = frozenset({"execution.changed.v1"})
    adapter = CodexRuntimeEventAdapter(_job(tmp_path), client=client)

    adapter.started()

    assert [event[2]["payload_schema"] for event in client.events] == ["execution.changed.v1"]


def test_codex_adapter_retains_durable_events_when_flush_fails(tmp_path: Path) -> None:
    class OfflineClient(RecordingRuntimeClient):
        def flush_runtime_events(self, identity: object) -> int:
            raise OSError("network unavailable")

    client = OfflineClient(tmp_path / "runtime-state")
    adapter = CodexRuntimeEventAdapter(_job(tmp_path), client=client)

    adapter.permission_requested("request-offline", kind="user_input")

    assert len(client.events) == 1
    assert client.events[0][2]["payload"] == {
        "attention_kind": "user_input",
        "request_id": "request-offline",
    }


def test_transcript_backfill_persists_identity_offset_and_hash_with_bounded_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transcript = tmp_path / "large-rollout.jsonl"
    with transcript.open("wb") as stream:
        stream.seek((2 * 1024 * 1024 * 1024) - 1)
        stream.write(b"\n")
        stream.write(json.dumps({"id": "item-tail", "text": "tail"}).encode("utf-8") + b"\n")

    real_open = Path.open
    read_sizes: list[int] = []

    class CountingReader:
        def __init__(self, wrapped: Any) -> None:
            self.wrapped = wrapped

        def __enter__(self) -> "CountingReader":
            self.wrapped.__enter__()
            return self

        def __exit__(self, *args: object) -> object:
            return self.wrapped.__exit__(*args)

        def __getattr__(self, name: str) -> Any:
            return getattr(self.wrapped, name)

        def read(self, size: int = -1) -> bytes:
            read_sizes.append(size)
            return self.wrapped.read(size)

    def counting_open(path: Path, *args: Any, **kwargs: Any) -> Any:
        opened = real_open(path, *args, **kwargs)
        return CountingReader(opened) if path == transcript else opened

    monkeypatch.setattr(Path, "open", counting_open)
    cursor_root = tmp_path / "runtime-cursors"
    rows = read_codex_transcript_backfill(transcript, cursor_root, max_bytes=4096)

    assert rows == [{"provider_item_id": "item-tail", "text": "tail"}]
    assert read_sizes and all(0 <= size <= 4096 for size in read_sizes)
    assert sum(read_sizes) <= 4096
    cursor = json.loads(next(cursor_root.glob("codex-transcript-*.json")).read_text(encoding="utf-8"))
    assert cursor["file_identity"]["path_sha256"]
    assert cursor["offset"] == transcript.stat().st_size
    assert cursor["last_record_sha256"]

    with real_open(transcript, "ab") as stream:
        stream.write(json.dumps({"id": "item-new", "text": "new"}).encode("utf-8") + b"\n")
    read_sizes.clear()
    assert read_codex_transcript_backfill(transcript, cursor_root, max_bytes=4096) == [
        {"provider_item_id": "item-new", "text": "new"}
    ]
    assert sum(read_sizes) < 4096


@pytest.mark.parametrize("reopen_backend", ["sqlite", "json"])
def test_runtime_outbox_v1_state_without_identity_map_is_adopted(
    tmp_path: Path,
    reopen_backend: str,
) -> None:
    from agenthub_worker.runtime_events import RuntimeEventOutbox

    state_root = tmp_path / f"outbox-{reopen_backend}"
    first = RuntimeEventOutbox(state_root, backend="json")
    first.close()
    state_path = state_root / "outbox-v1.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state.pop("identities")
    state_path.write_text(json.dumps(state), encoding="utf-8")

    reopened = RuntimeEventOutbox(state_root, backend=reopen_backend)
    try:
        assert reopened.health()["status"] == "healthy"
    finally:
        reopened.close()
