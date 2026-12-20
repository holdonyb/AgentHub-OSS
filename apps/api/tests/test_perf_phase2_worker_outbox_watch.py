from __future__ import annotations

from collections import Counter
import ctypes
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
import gc
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import threading
import time
from typing import Any
from uuid import UUID

import httpx
import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _extra_rel in (
    "packages/protocol",
    "workers/shared",
    "workers/local-windows",
    "workers/local-linux",
    "workers/local-macos",
):
    _pkg_str = str(_REPO_ROOT / _extra_rel)
    if _pkg_str not in sys.path:
        sys.path.insert(0, _pkg_str)

import agenthub_linux_worker.discovery as linux_discovery
import agenthub_linux_worker.main as linux_main
import agenthub_macos_worker.discovery as macos_discovery
import agenthub_macos_worker.main as macos_main
import agenthub_windows_worker.discovery as windows_discovery
import agenthub_windows_worker.main as windows_main
import agenthub_worker.discovery as shared_discovery
import agenthub_worker.runtime as runtime_module
from agenthub_worker.adapters.scanners import reset_discovery_snapshot_cache
from agenthub_worker.codex_warm_pool import CodexWarmProcessPool
from agenthub_worker.fs_watcher import (
    DEFAULT_FULL_RECONCILE_INTERVAL_SECONDS,
    DEFAULT_MIN_RESCAN_INTERVAL_SECONDS,
    ProviderSessionFsWatcher,
    _needs_polling_watch,
    infer_providers_for_path,
    is_ignored_watch_path,
)
from agenthub_worker.runtime import WorkerRuntime
from agenthub_worker.runtime_events import (
    MAX_QUARANTINE_ARCHIVE_BYTES,
    QUARANTINE_RING_MAX_KEYS,
    RuntimeConversationIdentity,
    RuntimeEventOutbox,
    RuntimeEventPublisher,
    RuntimeOutboxBounds,
    RuntimeOutboxError,
    RuntimeOutboxFull,
)


def _make_event(event_id: str, *, pad_bytes: int = 0, execution: str = "running") -> dict[str, Any]:
    payload: dict[str, Any] = {"execution": execution}
    if pad_bytes > 0:
        payload["padding"] = "p" * pad_bytes
    return {
        "event_id": event_id,
        "provider_event_id": f"prov-{event_id}",
        "event_type": "execution.changed",
        "source": "provider_structured",
        "payload_schema": "execution.changed.v1",
        "provider_at": None,
        "observed_at": "2026-12-07T00:00:00Z",
        "payload": payload,
    }


def _make_identity(key: str = "conv-1", compat_sid: str = "sid-1") -> RuntimeConversationIdentity:
    return RuntimeConversationIdentity(
        conversation_key=key,
        provider="codex",
        provider_scope_ref="default",
        provider_conversation_ref=f"ref-{key}",
        provider_runtime_ref=f"rtref-{key}",
        compat_session_id=compat_sid,
        adapter_name="codex-app-server",
        adapter_version="1",
    )


def _advertisement(*, max_events_per_batch: int = 100) -> dict[str, Any]:
    return {
        "enabled": True,
        "protocol_version": "1",
        "supported_payload_schemas": ["execution.changed.v1"],
        "limits": {
            "max_events_per_batch": max_events_per_batch,
            "max_event_bytes": 65_536,
            "max_batch_bytes": 262_144,
            "max_pending_events": 4096,
            "max_pending_bytes": 16 * 1024 * 1024,
        },
    }


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


def _process_io_write_bytes() -> int | None:
    if os.name == "nt":
        counters = _IO_COUNTERS()
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetCurrentProcess()
        if kernel32.GetProcessIoCounters(wintypes.HANDLE(handle), ctypes.byref(counters)):
            return int(counters.WriteTransferCount)
        return None
    proc_io = Path("/proc/self/io")
    if proc_io.is_file():
        for line in proc_io.read_text(encoding="utf-8").splitlines():
            if line.startswith("wchar:"):
                return int(line.split(":", 1)[1].strip())
    return None


# ---------------------------------------------------------------------------
# 1. SQLite Outbox Schema, FIFO No-Dedupe, Exact `acknowledge` & Publisher ACK Matrix
# ---------------------------------------------------------------------------


def test_sqlite_outbox_default_wal_schema_fifo_no_dedupe_and_acknowledge_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENTHUB_OUTBOX_BACKEND", raising=False)
    root = tmp_path / "outbox-sqlite"
    outbox = RuntimeEventOutbox(root)
    assert outbox.backend == "sqlite"
    assert (root / "outbox-v1.sqlite3").is_file()
    assert outbox.previous_producer_epoch is None
    assert UUID(outbox.producer_epoch).version == 4

    # Verify WAL + synchronous=NORMAL (1) + exact 5 tables
    uri = (root / "outbox-v1.sqlite3").resolve().as_uri() + "?mode=ro"
    ro_conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        journal_mode = str(ro_conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        assert journal_mode == "wal"
        tables = {
            str(r[0])
            for r in ro_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        assert tables == {
            "outbox_meta",
            "outbox_entries",
            "outbox_bindings",
            "outbox_identities",
            "outbox_streams",
        }
    finally:
        ro_conn.close()
    assert int(outbox._conn.execute("PRAGMA synchronous").fetchone()[0]) == 1  # NORMAL

    # Strict FIFO: duplicate `event_id` MUST NOT be deduplicated!
    outbox.enqueue("conv-fifo", "stream-a", _make_event("dup-event-id", execution="running"))
    outbox.enqueue("conv-fifo", "stream-a", _make_event("dup-event-id", execution="succeeded"))
    outbox.enqueue("conv-fifo", "stream-a", _make_event("third-event-id", execution="failed"))
    assert outbox.pending_count == 3

    batch = outbox.prepare_batch("conv-fifo", "stream-a", max_events=10, max_bytes=65_536)
    assert batch is not None
    assert [(ev["event_id"], ev["seq"], ev["payload"]["execution"]) for ev in batch["events"]] == [
        ("dup-event-id", 1, "running"),
        ("dup-event-id", 2, "succeeded"),
        ("third-event-id", 3, "failed"),
    ]

    # Stale producer_epoch and negative acked_through on writable outbox are safe no-ops
    outbox.acknowledge("conv-fifo", "stream-a", "stale-epoch", acked_through=3)
    outbox.acknowledge("conv-fifo", "stream-a", outbox.producer_epoch, acked_through=-1)
    assert outbox.pending_count == 3

    # Partial ACK deletes <= 2 and preserves seq 3
    outbox.acknowledge("conv-fifo", "stream-a", outbox.producer_epoch, acked_through=2)
    assert outbox.pending_count == 1
    rem_batch = outbox.prepare_batch("conv-fifo", "stream-a", max_events=10, max_bytes=65_536)
    assert rem_batch is not None
    assert [(ev["event_id"], ev["seq"]) for ev in rem_batch["events"]] == [("third-event-id", 3)]

    # Step 1 of `acknowledge`: closed outbox MUST raise RuntimeOutboxError immediately (never swallow!)
    epoch_before_close = outbox.producer_epoch
    outbox.close()
    with pytest.raises(RuntimeOutboxError, match="closed"):
        outbox.acknowledge("conv-fifo", "stream-a", "stale-epoch", acked_through=-1)
    with pytest.raises(RuntimeOutboxError, match="closed"):
        outbox.acknowledge("conv-fifo", "stream-a", epoch_before_close, acked_through=3)

    # Read-only (`state_corrupt`) outbox MUST raise RuntimeOutboxFull (RuntimeOutboxError) on Step 1!
    corrupt_root = tmp_path / "outbox-corrupt"
    corrupt_root.mkdir()
    (corrupt_root / "outbox-v1.sqlite3").write_bytes(b"not-a-valid-sqlite-db")
    corrupt_outbox = RuntimeEventOutbox(corrupt_root)
    try:
        assert corrupt_outbox.health()["status"] == "degraded"
        assert corrupt_outbox.health()["reason"] == "state_corrupt"
        with pytest.raises(RuntimeOutboxFull):
            corrupt_outbox.acknowledge("conv-fifo", "stream-a", "stale-epoch", acked_through=-1)
    finally:
        corrupt_outbox.close()


def test_real_publisher_lost_ack_partial_ack_stale_ack_and_restart_epoch_rotation(
    tmp_path: Path,
) -> None:
    root = tmp_path / "publisher-outbox"
    ident = _make_identity("conv-pub-1")

    class ScriptedClient:
        def __init__(self) -> None:
            self.opens: list[tuple[dict[str, Any], str | None]] = []
            self.published: list[dict[str, Any]] = []
            self.mode = "lose_ack_once"

        def open_runtime(self, payload: dict[str, Any], *, previous_lease_token: str | None = None) -> dict[str, Any]:
            self.opens.append((payload, previous_lease_token))
            return {
                "runtime_id": "rtm-pub-1",
                "generation": 1,
                "producer_epoch": payload["producer_epoch"],
                "lease_token": f"lease-{len(self.opens)}",
                "reattached": previous_lease_token is not None,
            }

        def publish_runtime_events(self, payload: dict[str, Any], *, lease_token: str) -> dict[str, Any]:
            self.published.append(payload)
            if self.mode == "lose_ack_once":
                self.mode = "partial_then_fail"
                resp = httpx.Response(503, request=httpx.Request("POST", "https://agenthub.local/runtime"))
                raise httpx.HTTPStatusError("lost ack", request=resp.request, response=resp)
            if self.mode == "partial_then_fail":
                # Acknowledge only first 2 of 4 events, then fail on remaining [3, 4] so restart recovers them!
                if payload["first_seq"] == 1:
                    return {"status": "accepted", "acked_through": 2}
                resp = httpx.Response(502, request=httpx.Request("POST", "https://agenthub.local/runtime"))
                raise httpx.HTTPStatusError("mid-stream disconnect", request=resp.request, response=resp)
            return {"status": "accepted", "acked_through": payload["last_seq"]}

    client = ScriptedClient()
    outbox1 = RuntimeEventOutbox(root)
    epoch1 = outbox1.producer_epoch
    pub1 = RuntimeEventPublisher(client, outbox1, worker_id="win-worker-1")
    for idx in range(1, 5):
        pub1.enqueue(ident, "codex-app-server", _make_event(f"ev-{idx}"))

    # 1) Lost ACK: batch [1..4] prepared & sent, 503 raised -> pending_count remains 4
    with pytest.raises(httpx.HTTPStatusError):
        pub1.flush(ident, _advertisement())
    assert outbox1.pending_count == 4

    # 2) Retry in same process: reuses exact same batch [1..4] (identical batch_id & seqs!),
    # receives partial ACK `acked_through=2`, deletes ev-1 & ev-2, then sends [ev-3(seq=3), ev-4(seq=4)] and hits 502!
    with pytest.raises(httpx.HTTPStatusError):
        pub1.flush(ident, _advertisement())
    assert client.published[0] == client.published[1]
    assert [(e["event_id"], e["seq"]) for e in client.published[2]["events"]] == [
        ("ev-3", 3),
        ("ev-4", 4),
    ]
    assert outbox1.pending_count == 2
    outbox1.close()

    # 3) Restart Outbox: unconditionally rotates epoch2 != epoch1, records previous_producer_epoch == epoch1,
    # clears streams, resets unacked ev-3 & ev-4 to seq 1 & 2 under epoch2!
    client.mode = "accept_all"
    outbox2 = RuntimeEventOutbox(root)
    epoch2 = outbox2.producer_epoch
    assert epoch2 != epoch1
    assert outbox2.previous_producer_epoch == epoch1

    # Stale epoch1 ACK on outbox2 is a safe no-op
    outbox2.acknowledge(ident.conversation_key, "codex-app-server", epoch1, acked_through=99)
    assert outbox2.pending_count == 2

    pub2 = RuntimeEventPublisher(client, outbox2, worker_id="win-worker-1")
    flushed = pub2.flush(ident, _advertisement())
    assert flushed == 2
    assert outbox2.pending_count == 0
    assert client.opens[-1][1] == "lease-1"
    assert client.published[-1]["producer_epoch"] == epoch2
    assert [(e["event_id"], e["seq"]) for e in client.published[-1]["events"]] == [
        ("ev-3", 1),
        ("ev-4", 2),
    ]
    outbox2.close()


# ---------------------------------------------------------------------------
# 2. Dual Migration (`SQLite <-> Legacy JSON`), Rollback Ack A / Enqueue B, Crash Points & Windows Handles
# ---------------------------------------------------------------------------


def test_sqlite_to_legacy_json_ack_a_enqueue_b_back_to_sqlite_and_crash_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "dual-migration"
    ident = _make_identity("conv-mig")

    # Step 1: Start in SQLite, enqueue A, set binding & identity
    s1 = RuntimeEventOutbox(root, backend="sqlite")
    epoch_s1 = s1.producer_epoch
    assert s1.previous_producer_epoch is None
    s1.set_conversation_identity(ident)
    s1.set_runtime_binding(
        ident.conversation_key,
        {
            "runtime_id": "rtm-mig-1",
            "generation": 5,
            "lease_token": "lease-mig-1",
            "provider_runtime_ref": ident.provider_runtime_ref,
        },
    )
    s1.enqueue(ident.conversation_key, "stream-1", _make_event("event-A"))
    assert s1.pending_count == 1

    # Step 2: Clean downgrade via `export_legacy_json()` -> closes SQLite handles, writes `outbox-v1.json`, retires `.sqlite3`
    exported_json_path = s1.export_legacy_json()
    assert exported_json_path == root / "outbox-v1.json"
    assert exported_json_path.is_file()
    assert not (root / "outbox-v1.sqlite3").exists()
    assert (root / "outbox-v1.sqlite3.retired").is_file()
    assert not (root / "outbox-v1.sqlite3-wal").exists()
    assert not (root / "outbox-v1.sqlite3-shm").exists()

    # Step 3: Open in legacy JSON mode, acknowledge A, enqueue B1 & B2, mark degraded reason
    j1 = RuntimeEventOutbox(root, backend="json")
    epoch_j1 = j1.producer_epoch
    assert epoch_j1 != epoch_s1
    assert j1.previous_producer_epoch == epoch_s1
    batch_a = j1.prepare_batch(ident.conversation_key, "stream-1", max_events=10, max_bytes=65_536)
    assert batch_a is not None
    assert [e["event_id"] for e in batch_a["events"]] == ["event-A"]
    j1.acknowledge(ident.conversation_key, "stream-1", epoch_j1, acked_through=batch_a["last_seq"])
    assert j1.pending_count == 0
    j1.enqueue(ident.conversation_key, "stream-1", _make_event("event-B1"))
    j1.enqueue(ident.conversation_key, "stream-1", _make_event("event-B2"))
    j1.mark_degraded("legacy_degraded_marker")
    j1.close()

    # Step 4a: Inject crash BEFORE SQLite COMMIT during JSON -> SQLite import
    real_write_meta = RuntimeEventOutbox._write_sqlite_meta_locked

    def crash_before_commit(self_outbox: RuntimeEventOutbox, conn: sqlite3.Connection) -> None:
        real_write_meta(self_outbox, conn)
        raise RuntimeError("simulated crash before SQLite COMMIT")

    monkeypatch.setattr(RuntimeEventOutbox, "_write_sqlite_meta_locked", crash_before_commit)
    with pytest.raises(RuntimeError, match="before SQLite COMMIT"):
        RuntimeEventOutbox(root, backend="sqlite")
    monkeypatch.setattr(RuntimeEventOutbox, "_write_sqlite_meta_locked", real_write_meta)
    # `outbox-v1.json` MUST still exist because SQLite did NOT commit!
    assert (root / "outbox-v1.json").is_file()
    assert not (root / "outbox-v1.json.migrated").exists()

    # Step 4b: Inject crash STRICTLY AFTER SQLite COMMIT and BEFORE `os.replace("outbox-v1.json", "outbox-v1.json.migrated")`
    real_os_replace = os.replace
    crashed_epochs: list[str] = []

    def crash_before_migrated_rename(src: Any, dst: Any) -> None:
        if Path(dst).name == "outbox-v1.json.migrated":
            raise RuntimeError("simulated crash after SQLite COMMIT before .migrated rename")
        real_os_replace(src, dst)

    monkeypatch.setattr("agenthub_worker.runtime_events.os.replace", crash_before_migrated_rename)
    with pytest.raises(RuntimeError, match="before .migrated rename"):
        RuntimeEventOutbox(root, backend="sqlite")
    monkeypatch.setattr("agenthub_worker.runtime_events.os.replace", real_os_replace)

    # Verify SQLite ALREADY committed `last_imported_json_sha256` & `[event-B1, event-B2]` with epoch_j1 as previous_producer_epoch!
    ro_check = sqlite3.connect((root / "outbox-v1.sqlite3").resolve().as_uri() + "?mode=ro", uri=True)
    try:
        meta_rows = {
            str(r[0]): json.loads(str(r[1]))
            for r in ro_check.execute("SELECT key, value_json FROM outbox_meta").fetchall()
        }
        assert meta_rows["previous_producer_epoch"] == epoch_j1
        assert meta_rows["degraded_reason"] == "legacy_degraded_marker"
        crashed_epochs.append(str(meta_rows["producer_epoch"]))
    finally:
        ro_check.close()
    assert (root / "outbox-v1.json").is_file()

    # Step 4c: Reopen in SQLite -> sees `last_imported_json_sha256 == json_sha256`, completes `.migrated` rename
    # without duplicating B1/B2, and rotates to a fresh `producer_epoch`!
    s2 = RuntimeEventOutbox(root, backend="sqlite")
    assert not (root / "outbox-v1.json").exists()
    assert (root / "outbox-v1.json.migrated").is_file()
    assert s2.producer_epoch != epoch_j1
    assert s2.producer_epoch != crashed_epochs[0]
    assert s2.previous_producer_epoch == crashed_epochs[0]
    assert s2.health()["reason"] == "legacy_degraded_marker"
    assert s2.pending_count == 2
    batch_b = s2.prepare_batch(ident.conversation_key, "stream-1", max_events=10, max_bytes=65_536)
    assert batch_b is not None
    assert [e["event_id"] for e in batch_b["events"]] == ["event-B1", "event-B2"]
    assert s2.runtime_binding(ident.conversation_key)["runtime_id"] == "rtm-mig-1"
    assert [i.conversation_key for i in s2.pending_identities()] == ["conv-mig"]

    # Also verify direct clean `JSON -> SQLite` (when no crash) inherits `previous_producer_epoch == json_epoch` directly:
    s2.export_legacy_json()
    j2 = RuntimeEventOutbox(root, backend="json")
    epoch_j2 = j2.producer_epoch
    j2.acknowledge(ident.conversation_key, "stream-1", epoch_j2, acked_through=1)  # ack B1, keep B2? Wait: prepare first!
    b_j2 = j2.prepare_batch(ident.conversation_key, "stream-1", max_events=10, max_bytes=65_536)
    assert b_j2 is not None
    j2.acknowledge(ident.conversation_key, "stream-1", epoch_j2, acked_through=1)  # acks B1, leaves B2
    j2.close()

    s3 = RuntimeEventOutbox(root, backend="sqlite")
    assert s3.previous_producer_epoch == epoch_j2
    assert s3.producer_epoch != epoch_j2
    b_s3 = s3.prepare_batch(ident.conversation_key, "stream-1", max_events=10, max_bytes=65_536)
    assert b_s3 is not None
    assert [e["event_id"] for e in b_s3["events"]] == ["event-B2"]
    s3.close()

    # Windows handle safety: directory rename & rmtree succeed with zero WinError 32!
    renamed_root = tmp_path / "dual-migration-renamed"
    os.replace(root, renamed_root)
    outbox_gc = RuntimeEventOutbox(renamed_root, backend="sqlite")
    outbox_gc.enqueue("conv-mig", "stream-1", _make_event("event-gc"))
    del outbox_gc
    gc.collect()
    shutil.rmtree(renamed_root)
    assert not renamed_root.exists()


# ---------------------------------------------------------------------------
# 3. 262,144B Wrap-Around Crash Between `os.replace` and Single-Key SQLite `COMMIT`
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("crash_target_index", [0, 1])
def test_quarantine_archive_262144b_wraparound_crash_between_replace_and_sqlite_commit_preserves_live_sessions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    crash_target_index: int,
) -> None:
    t0 = datetime(2026, 12, 7, 0, 0, 0, tzinfo=timezone.utc)
    now_sweep = t0 + timedelta(seconds=7200)
    root = tmp_path / f"quarantine-wrap-crash-{crash_target_index}"
    outbox = RuntimeEventOutbox(root, backend="sqlite")

    # Pre-seed `quarantine-archive-v1.jsonl` right at the 262,144B ceiling so appending A & B wraps old lines!
    archive_path = root / "quarantine-archive-v1.jsonl"
    seed_lines: list[bytes] = []
    seed_bytes = 0
    idx = 0
    while seed_bytes < MAX_QUARANTINE_ARCHIVE_BYTES - 120:
        rec = {
            "archive_key": f"seed-conv-{idx:04d}|rtm-seed|2026-11-01T00:00:00+00:00",
            "archived_at": "2026-11-01T02:00:00+00:00",
            "conversation_key": f"seed-conv-{idx:04d}-" + ("s" * 80),
            "dropped_event_count": 1,
            "generation": 1,
            "quarantine_reason": "generation_continuity_unproven",
            "quarantined_at": "2026-11-01T00:00:00+00:00",
            "runtime_id": "rtm-seed",
        }
        line = (json.dumps(rec, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
        if seed_bytes + len(line) > MAX_QUARANTINE_ARCHIVE_BYTES:
            break
        seed_lines.append(line)
        seed_bytes += len(line)
        idx += 1
    archive_path.write_bytes(b"".join(seed_lines))
    assert MAX_QUARANTINE_ARCHIVE_BYTES - 512 <= archive_path.stat().st_size <= MAX_QUARANTINE_ARCHIVE_BYTES

    # Seed two EXPIRED quarantined conversations (`conv-exp-A`, `conv-exp-B`)
    for suffix, dropped_n in (("A", 2), ("B", 3)):
        conv_name = f"conv-exp-{suffix}"
        ident = _make_identity(conv_name, compat_sid=f"sid-exp-{suffix}")  # gitleaks:allow
        outbox.set_conversation_identity(ident)
        for ev_i in range(dropped_n):
            outbox.enqueue(conv_name, "stream-q", _make_event(f"exp-{suffix}-{ev_i}"))
        outbox.set_runtime_binding(
            conv_name,
            {
                "runtime_id": f"rtm-exp-{suffix}",
                "generation": 2,
                "lease_token": f"secret-lease-{suffix}",
                "provider_runtime_ref": ident.provider_runtime_ref,
                "quarantined": True,
                "quarantine_reason": "generation_continuity_unproven",
                "quarantined_at": t0.isoformat(),
            },
        )

    # Seed an ACTIVE non-expired live session (`conv-active-live`) AND a young non-expired quarantined session (`conv-young-q`)
    live_ident = _make_identity("conv-active-live", compat_sid="sid-live")
    live_binding = {
        "runtime_id": "rtm-live-active",
        "generation": 9,
        "lease_token": "live-secret-lease-token",
        "provider_runtime_ref": live_ident.provider_runtime_ref,
        "producer_epoch": outbox.producer_epoch,
    }
    live_events = [
        _make_event("live-ev-1", pad_bytes=64, execution="running"),
        _make_event("live-ev-2", pad_bytes=96, execution="succeeded"),
    ]
    outbox.set_conversation_identity(live_ident)
    outbox.set_runtime_binding(live_ident.conversation_key, live_binding)
    for ev in live_events:
        outbox.enqueue(live_ident.conversation_key, "stream-live", ev)

    young_ident = _make_identity("conv-young-q", compat_sid="sid-young")
    young_qat = (now_sweep - timedelta(seconds=300)).isoformat()  # 300s < 3600s grace -> NOT expired!
    young_binding = {
        "runtime_id": "rtm-young-q",
        "generation": 4,
        "lease_token": "young-secret-lease",
        "provider_runtime_ref": young_ident.provider_runtime_ref,
        "quarantined": True,
        "quarantine_reason": "generation_continuity_unproven",
        "quarantined_at": young_qat,
    }
    outbox.set_conversation_identity(young_ident)
    outbox.set_runtime_binding(young_ident.conversation_key, young_binding)
    outbox.enqueue(young_ident.conversation_key, "stream-young", _make_event("young-ev-1"))
    outbox.mark_degraded("generation_changed_with_pending_events")

    # Inject crash strictly AFTER `os.replace` of `quarantine-archive-v1.jsonl` and BEFORE single-key SQLite COMMIT
    real_replace = os.replace
    archive_replaces = 0

    def crash_after_archive_replace(src: Any, dst: Any) -> None:
        nonlocal archive_replaces
        real_replace(src, dst)
        if Path(dst).name == "quarantine-archive-v1.jsonl":
            current_idx = archive_replaces
            archive_replaces += 1
            if current_idx == crash_target_index:
                raise RuntimeError(f"simulated crash after archive os.replace #{current_idx} before SQLite COMMIT")

    monkeypatch.setattr("agenthub_worker.runtime_events.os.replace", crash_after_archive_replace)
    with pytest.raises(RuntimeError, match="after archive os.replace"):
        outbox.archive_expired_quarantined(now=now_sweep, grace_seconds=3600)
    monkeypatch.setattr("agenthub_worker.runtime_events.os.replace", real_replace)
    outbox.close()

    # Restart 1: recovers cleanly, finishes archiving [A, B] without duplicating the crashed key!
    restart1 = RuntimeEventOutbox(root, backend="sqlite")
    swept1 = restart1.archive_expired_quarantined(now=now_sweep + timedelta(seconds=5), grace_seconds=3600)
    assert swept1 == (2 if crash_target_index == 0 else 1)
    bytes_after_restart1 = archive_path.read_bytes()
    assert len(bytes_after_restart1) <= MAX_QUARANTINE_ARCHIVE_BYTES
    restart1.close()

    # Restart 2: archive is 100% byte-stable, [A, B] appear once each, and active live + young sessions are 100% intact!
    restart2 = RuntimeEventOutbox(root, backend="sqlite")
    swept2 = restart2.archive_expired_quarantined(now=now_sweep + timedelta(seconds=10), grace_seconds=3600)
    assert swept2 == 0
    bytes_after_restart2 = archive_path.read_bytes()
    assert bytes_after_restart2 == bytes_after_restart1

    parsed_lines = [json.loads(line) for line in bytes_after_restart2.decode("utf-8").splitlines() if line.strip()]
    key_a = f"conv-exp-A|rtm-exp-A|{t0.isoformat()}"
    key_b = f"conv-exp-B|rtm-exp-B|{t0.isoformat()}"
    assert [r["archive_key"] for r in parsed_lines].count(key_a) == 1
    assert [r["archive_key"] for r in parsed_lines].count(key_b) == 1
    assert [r["conversation_key"] for r in parsed_lines[-2:]] == ["conv-exp-A", "conv-exp-B"]
    assert parsed_lines[-2]["dropped_event_count"] == 2
    assert parsed_lines[-1]["dropped_event_count"] == 3
    assert parsed_lines[-2]["quarantined_at"] == t0.isoformat()
    assert parsed_lines[-1]["quarantined_at"] == t0.isoformat()

    meta_snap = restart2.meta_snapshot()
    assert key_a in meta_snap["archived_quarantine_keys_ring"]
    assert key_b in meta_snap["archived_quarantine_keys_ring"]

    # Verify active live session AND young quarantined session queue, bindings, and identities are 100% byte-intact!
    assert restart2.runtime_binding("conv-exp-A") is None
    assert restart2.runtime_binding("conv-exp-B") is None
    assert restart2.runtime_binding("conv-active-live") == live_binding
    assert restart2.runtime_binding("conv-young-q") == young_binding
    ident_by_key = {i.conversation_key: i for i in restart2.pending_identities()}
    assert ident_by_key["conv-active-live"] == live_ident
    assert ident_by_key["conv-young-q"] == young_ident

    live_batch = restart2.prepare_batch("conv-active-live", "stream-live", max_events=10, max_bytes=65_536)
    assert live_batch is not None
    stripped_live = [{k: v for k, v in ev.items() if k != "seq"} for ev in live_batch["events"]]
    assert stripped_live == live_events
    assert restart2.pending_count == 3  # 2 live + 1 young quarantined
    restart2.close()


def test_quarantine_ring_buffer_caps_at_512_keys(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 7, 0, 0, 0, tzinfo=timezone.utc)
    outbox = RuntimeEventOutbox(tmp_path / "ring-512", backend="sqlite")
    for idx in range(530):
        ckey = f"conv-ring-{idx:04d}"
        outbox.set_runtime_binding(
            ckey,
            {
                "runtime_id": f"rtm-{idx}",
                "generation": 1,
                "lease_token": "lease",
                "provider_runtime_ref": "ref",
                "quarantined": True,
                "quarantined_at": t0.isoformat(),
            },
        )
    swept = outbox.archive_expired_quarantined(now=t0 + timedelta(seconds=4000), grace_seconds=3600)
    assert swept == 530
    ring = outbox.meta_snapshot()["archived_quarantine_keys_ring"]
    assert len(ring) == QUARANTINE_RING_MAX_KEYS == 512
    assert ring[0].startswith("conv-ring-0018|")
    assert ring[-1].startswith("conv-ring-0529|")
    outbox.close()


# ---------------------------------------------------------------------------
# 4. Deep & Shallow Backlog Write-Amplification Reduction (`>= 85%`)
# ---------------------------------------------------------------------------


def _run_outbox_workload(root: Path, *, backend: str, backlog_depth: int, active_ops: int) -> int:
    backlog_ident = _make_identity("conv-stalled-backlog", compat_sid="sid-backlog")
    active_ident = _make_identity("conv-active-turn", compat_sid="sid-active")

    outbox = RuntimeEventOutbox(root, backend=backend)
    try:
        outbox.set_conversation_identity(backlog_ident)
        for i in range(backlog_depth):
            outbox.enqueue(
                backlog_ident.conversation_key,
                "codex-app-server",
                _make_event(f"backlog-{i}", pad_bytes=700),
            )

        io_before = _process_io_write_bytes()
        outbox.set_conversation_identity(active_ident)
        for i in range(active_ops):
            outbox.enqueue(
                active_ident.conversation_key,
                "codex-app-server",
                _make_event(f"active-{i}", pad_bytes=512),
            )
            batch = outbox.prepare_batch(
                active_ident.conversation_key,
                "codex-app-server",
                max_events=10,
                max_bytes=65_536,
            )
            assert batch is not None
            outbox.acknowledge(
                active_ident.conversation_key,
                "codex-app-server",
                outbox.producer_epoch,
                acked_through=batch["last_seq"],
            )
        io_after = _process_io_write_bytes()
    finally:
        outbox.close()

    assert io_before is not None and io_after is not None
    return max(1, io_after - io_before)


def test_sqlite_outbox_reduces_deep_and_shallow_backlog_write_amplification_by_at_least_85_percent(
    tmp_path: Path,
) -> None:
    deep_json_bytes = _run_outbox_workload(
        tmp_path / "bench-deep-json",
        backend="json",
        backlog_depth=350,
        active_ops=80,
    )
    deep_sqlite_bytes = _run_outbox_workload(
        tmp_path / "bench-deep-sqlite",
        backend="sqlite",
        backlog_depth=350,
        active_ops=80,
    )
    deep_reduction = 1.0 - (deep_sqlite_bytes / deep_json_bytes)
    assert deep_reduction >= 0.85, (
        f"Expected >= 85% deep-backlog write reduction, got {deep_reduction:.2%} "
        f"(sqlite={deep_sqlite_bytes}, json={deep_json_bytes})"
    )

    shallow_json_bytes = _run_outbox_workload(
        tmp_path / "bench-shallow-json",
        backend="json",
        backlog_depth=25,
        active_ops=80,
    )
    shallow_sqlite_bytes = _run_outbox_workload(
        tmp_path / "bench-shallow-sqlite",
        backend="sqlite",
        backlog_depth=25,
        active_ops=80,
    )
    shallow_reduction = 1.0 - (shallow_sqlite_bytes / shallow_json_bytes)
    assert shallow_reduction >= 0.85, (
        f"Expected >= 85% shallow-backlog write reduction, got {shallow_reduction:.2%} "
        f"(sqlite={shallow_sqlite_bytes}, json={shallow_json_bytes})"
    )


def test_sqlite_outbox_autoincrement_entry_seq_never_reuses_deleted_id_across_empty_reopen(
    tmp_path: Path,
) -> None:
    root = tmp_path / "autoincrement-reopen"
    first = RuntimeEventOutbox(root, backend="sqlite")
    try:
        ddl_row = first._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='outbox_entries'"
        ).fetchone()
        assert ddl_row is not None
        assert "AUTOINCREMENT" in str(ddl_row[0]).upper()

        first.enqueue("conv-ai", "stream-1", _make_event("ev-1"))
        row1 = first._conn.execute("SELECT entry_seq FROM outbox_entries").fetchall()
        assert [int(r[0]) for r in row1] == [1]

        batch1 = first.prepare_batch("conv-ai", "stream-1", max_events=10, max_bytes=65_536)
        assert batch1 is not None
        first.acknowledge("conv-ai", "stream-1", first.producer_epoch, acked_through=batch1["last_seq"])
        assert first.pending_count == 0
    finally:
        first.close()

    second = RuntimeEventOutbox(root, backend="sqlite")
    try:
        second.enqueue("conv-ai", "stream-1", _make_event("ev-2"))
        row2 = second._conn.execute("SELECT entry_seq FROM outbox_entries").fetchall()
        assert [int(r[0]) for r in row2] == [2]
    finally:
        second.close()


@pytest.mark.parametrize("backend", ["sqlite", "json"])
def test_quarantine_sweep_purges_all_stream_counters_including_zero_pending_acked_streams(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    t0 = datetime(2026, 12, 7, 0, 0, 0, tzinfo=timezone.utc)
    outbox = RuntimeEventOutbox(tmp_path / f"purge-acked-stream-{backend}", backend=backend)
    try:
        ident = _make_identity("conv-reopen", compat_sid="sid-reopen")
        outbox.set_conversation_identity(ident)
        outbox.set_runtime_binding(
            ident.conversation_key,
            {
                "runtime_id": "rtm-gen1",
                "generation": 1,
                "lease_token": "lease-gen1",
                "provider_runtime_ref": ident.provider_runtime_ref,
                "producer_epoch": outbox.producer_epoch,
            },
        )

        # Stream A (`stream-acked`): enqueue, prepare (`seq=1`), and fully ACK -> 0 pending entries!
        outbox.enqueue(ident.conversation_key, "stream-acked", _make_event("ev-acked-1"))
        b_acked = outbox.prepare_batch(ident.conversation_key, "stream-acked", max_events=10, max_bytes=65_536)
        assert b_acked is not None and b_acked["first_seq"] == 1
        outbox.acknowledge(
            ident.conversation_key,
            "stream-acked",
            outbox.producer_epoch,
            acked_through=b_acked["last_seq"],
        )

        # Stream B (`stream-pending`): enqueue 1 unacked event
        outbox.enqueue(ident.conversation_key, "stream-pending", _make_event("ev-pending-1"))
        assert outbox.pending_count == 1

        # Quarantine conversation and sweep after expiry in the SAME Outbox instance (same producer_epoch)
        outbox.set_runtime_binding(
            ident.conversation_key,
            {
                "runtime_id": "rtm-gen2",
                "generation": 2,
                "lease_token": "lease-gen2",
                "provider_runtime_ref": ident.provider_runtime_ref,
                "quarantined": True,
                "quarantine_reason": "generation_continuity_unproven",
                "quarantined_at": t0.isoformat(),
            },
        )
        assert outbox.archive_expired_quarantined(now=t0 + timedelta(seconds=3601), grace_seconds=3600) == 1
        assert outbox.pending_count == 0
        assert outbox.runtime_binding(ident.conversation_key) is None

        # Install fresh identity + generation-3 binding and enqueue on previously ACKed stream in SAME epoch
        outbox.set_conversation_identity(ident)
        outbox.set_runtime_binding(
            ident.conversation_key,
            {
                "runtime_id": "rtm-gen3",
                "generation": 3,
                "lease_token": "lease-gen3",
                "provider_runtime_ref": ident.provider_runtime_ref,
                "producer_epoch": outbox.producer_epoch,
            },
        )
        outbox.enqueue(ident.conversation_key, "stream-acked", _make_event("ev-gen3-first"))
        b_gen3 = outbox.prepare_batch(ident.conversation_key, "stream-acked", max_events=10, max_bytes=65_536)
        assert b_gen3 is not None
        assert b_gen3["first_seq"] == 1
        assert [ev["seq"] for ev in b_gen3["events"]] == [1]
    finally:
        outbox.close()

    if backend != "json":
        return

    def _prime_two_stream_quarantine(target: RuntimeEventOutbox, conv_name: str) -> RuntimeConversationIdentity:
        conv_ident = _make_identity(conv_name, compat_sid="sid-1")
        target.set_conversation_identity(conv_ident)
        target.set_runtime_binding(
            conv_ident.conversation_key,
            {
                "runtime_id": "rtm-gen1",
                "generation": 1,
                "lease_token": "lease-gen1",
                "provider_runtime_ref": conv_ident.provider_runtime_ref,
                "producer_epoch": target.producer_epoch,
            },
        )
        target.enqueue(conv_ident.conversation_key, "stream-acked", _make_event("ev-acked-1"))
        batch_a = target.prepare_batch(conv_ident.conversation_key, "stream-acked", max_events=10, max_bytes=65_536)
        assert batch_a is not None and batch_a["first_seq"] == 1
        target.acknowledge(
            conv_ident.conversation_key,
            "stream-acked",
            target.producer_epoch,
            acked_through=batch_a["last_seq"],
        )
        target.enqueue(conv_ident.conversation_key, "stream-pending", _make_event("ev-pending-1"))
        assert target.pending_count == 1
        target.set_runtime_binding(
            conv_ident.conversation_key,
            {
                "runtime_id": "rtm-gen2",
                "generation": 2,
                "lease_token": "lease-gen2",
                "provider_runtime_ref": conv_ident.provider_runtime_ref,
                "quarantined": True,
                "quarantine_reason": "generation_continuity_unproven",
                "quarantined_at": t0.isoformat(),
            },
        )
        return conv_ident

    # (a) Cross-platform one-shot transient state replacement failure (`outbox-v1.json`) + same-process retry
    outbox_inject = RuntimeEventOutbox(tmp_path / "purge-acked-stream-json-inject-retry", backend="json")
    try:
        ident_inject = _prime_two_stream_quarantine(outbox_inject, "conv-reopen-inject")
        real_replace = os.replace
        state_replace_failures_remaining = 1
        archive_replaced = False

        def flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            nonlocal state_replace_failures_remaining, archive_replaced
            dst_name = Path(dst).name
            if dst_name == "quarantine-archive-v1.jsonl":
                real_replace(src, dst)
                archive_replaced = True
                return
            if dst_name == "outbox-v1.json" and state_replace_failures_remaining > 0:
                state_replace_failures_remaining -= 1
                raise PermissionError(13, "simulated transient state replace failure", str(src), str(dst))
            real_replace(src, dst)

        with monkeypatch.context() as mp:
            mp.setattr("agenthub_worker.runtime_events.os.replace", flaky_replace)
            with pytest.raises(RuntimeOutboxError):
                outbox_inject.archive_expired_quarantined(
                    now=t0 + timedelta(seconds=3601),
                    grace_seconds=3600,
                )

        assert archive_replaced is True
        assert outbox_inject.pending_count == 1
        assert outbox_inject.runtime_binding(ident_inject.conversation_key) is not None
        assert (
            outbox_inject.archive_expired_quarantined(
                now=t0 + timedelta(seconds=3602),
                grace_seconds=3600,
            )
            == 1
        )
        assert outbox_inject.pending_count == 0
        assert outbox_inject.runtime_binding(ident_inject.conversation_key) is None
        assert len(outbox_inject.quarantine_archive_path.read_text(encoding="utf-8").splitlines()) == 1

        outbox_inject.set_conversation_identity(ident_inject)
        outbox_inject.set_runtime_binding(
            ident_inject.conversation_key,
            {
                "runtime_id": "rtm-gen3",
                "generation": 3,
                "lease_token": "lease-gen3",
                "provider_runtime_ref": ident_inject.provider_runtime_ref,
                "producer_epoch": outbox_inject.producer_epoch,
            },
        )
        outbox_inject.enqueue(ident_inject.conversation_key, "stream-acked", _make_event("ev-gen3-inject"))
        b_inject = outbox_inject.prepare_batch(
            ident_inject.conversation_key,
            "stream-acked",
            max_events=10,
            max_bytes=65_536,
        )
        assert b_inject is not None
        assert b_inject["first_seq"] == 1
        assert [ev["seq"] for ev in b_inject["events"]] == [1]
    finally:
        outbox_inject.close()

    # (b) Real Windows file-sharing violation without delete sharing (`WinError 5` on `outbox-v1.json`) + retry
    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_file_w = kernel32.CreateFileW
        create_file_w.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        create_file_w.restype = wintypes.HANDLE
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL
        invalid_handle_value = wintypes.HANDLE(-1).value

        outbox_win = RuntimeEventOutbox(tmp_path / "purge-acked-stream-json-winshare-retry", backend="json")
        try:
            ident_win = _prime_two_stream_quarantine(outbox_win, "conv-reopen-winshare")
            # GENERIC_READ=0x80000000, FILE_SHARE_READ|FILE_SHARE_WRITE=0x3 (no FILE_SHARE_DELETE), OPEN_EXISTING=3
            lock_handle = create_file_w(
                str(outbox_win.state_path),
                0x80000000,
                0x00000001 | 0x00000002,
                None,
                3,
                0x00000080,
                None,
            )
            assert lock_handle != invalid_handle_value, f"CreateFileW failed: {ctypes.get_last_error()}"
            try:
                with pytest.raises(RuntimeOutboxError) as exc_info:
                    outbox_win.archive_expired_quarantined(
                        now=t0 + timedelta(seconds=3601),
                        grace_seconds=3600,
                    )
                assert isinstance(exc_info.value.__cause__, PermissionError)
                assert outbox_win.pending_count == 1
                assert outbox_win.health()["status"] == "degraded"
            finally:
                close_handle(lock_handle)

            assert (
                outbox_win.archive_expired_quarantined(
                    now=t0 + timedelta(seconds=3602),
                    grace_seconds=3600,
                )
                == 1
            )
            assert outbox_win.pending_count == 0
            assert outbox_win.runtime_binding(ident_win.conversation_key) is None
            assert len(outbox_win.quarantine_archive_path.read_text(encoding="utf-8").splitlines()) == 1

            outbox_win.set_conversation_identity(ident_win)
            outbox_win.set_runtime_binding(
                ident_win.conversation_key,
                {
                    "runtime_id": "rtm-gen3",
                    "generation": 3,
                    "lease_token": "lease-gen3",
                    "provider_runtime_ref": ident_win.provider_runtime_ref,
                    "producer_epoch": outbox_win.producer_epoch,
                },
            )
            outbox_win.enqueue(ident_win.conversation_key, "stream-acked", _make_event("ev-gen3-winshare"))
            b_win = outbox_win.prepare_batch(
                ident_win.conversation_key,
                "stream-acked",
                max_events=10,
                max_bytes=65_536,
            )
            assert b_win is not None
            assert b_win["first_seq"] == 1
            assert [ev["seq"] for ev in b_win["events"]] == [1]
        finally:
            outbox_win.close()


def test_fs_watcher_needs_polling_watch_only_on_wsl_or_virtualized_mounts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agenthub_worker.fs_watcher as fs_watcher_mod

    monkeypatch.delenv("AGENTHUB_FS_WATCHER_FORCE_POLLING", raising=False)
    fake_mounts = tmp_path / "proc_mounts"
    fake_mounts.write_text(
        "\n".join(
            [
                "/dev/sdc / ext4 rw,relatime,discard 0 0",
                "tmpfs /tmp tmpfs rw,nosuid,nodev 0 0",
                r"E:\ /mnt/e 9p rw,dirsync,noatime,aname=drvfs;path=E:\ 0 0",
                "drvfs /mnt/d virtiofs rw,relatime 0 0",
                "//nas/share /mnt/smb cifs rw,relatime 0 0",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # Native Windows & macOS never force polling by default
    assert _needs_polling_watch([tmp_path], platform="win32", proc_mounts_path=fake_mounts) is False
    assert _needs_polling_watch([tmp_path], platform="darwin", proc_mounts_path=fake_mounts) is False

    # Native Linux ext4 / tmpfs stay False (`0` steady-state walks)
    assert _needs_polling_watch([Path("/home/user/.codex")], platform="linux", proc_mounts_path=fake_mounts) is False
    assert _needs_polling_watch([Path("/tmp/pytest-1/.codex")], platform="linux", proc_mounts_path=fake_mounts) is False

    # WSL 9p / drvfs / virtiofs / CIFS return True so host NTFS mutations wake reliably
    assert _needs_polling_watch([Path("/mnt/e/TEMP/sess")], platform="linux", proc_mounts_path=fake_mounts) is True
    assert _needs_polling_watch([Path("/mnt/d/work/sess")], platform="linux", proc_mounts_path=fake_mounts) is True
    assert _needs_polling_watch([Path("/mnt/smb/sess")], platform="linux", proc_mounts_path=fake_mounts) is True

    # Verify `_watch_loop` ALWAYS passes explicit `force_polling` bool (`False` on native FS, `True` on 9p)
    watch_dir = tmp_path / ".codex"
    watch_dir.mkdir(parents=True, exist_ok=True)
    observed_kwargs: list[dict[str, Any]] = []

    def fake_watch(*_paths: Any, stop_event: Any = None, **kwargs: Any):
        observed_kwargs.append(dict(kwargs))
        if stop_event is not None:
            stop_event.is_set()
        return iter(())

    monkeypatch.setattr(fs_watcher_mod, "_needs_polling_watch", lambda _dirs: False)
    w_native = ProviderSessionFsWatcher([watch_dir], watch_fn=fake_watch)
    w_native.start()
    w_native.stop()
    assert observed_kwargs[-1]["force_polling"] is False
    assert "poll_delay_ms" not in observed_kwargs[-1]

    monkeypatch.setattr(fs_watcher_mod, "_needs_polling_watch", lambda _dirs: True)
    w_9p = ProviderSessionFsWatcher([watch_dir], watch_fn=fake_watch)
    w_9p.start()
    w_9p.stop()
    assert observed_kwargs[-1]["force_polling"] is True
    assert observed_kwargs[-1]["poll_delay_ms"] == 40


# ---------------------------------------------------------------------------
# 5. 3-OS Launcher `only_providers` Push-Down, Steady-State 0 Walks & `watchfiles` Wakeup `p95 <= 2.0s`
# ---------------------------------------------------------------------------


@pytest.fixture
def _isolated_discovery_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    runtime_dir = tmp_path / "discovery-runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGENTHUB_DISCOVERY_RUNTIME_DIR", str(runtime_dir))
    monkeypatch.setenv("AGENTHUB_DISCOVERY_SNAPSHOT_DB", str(runtime_dir / "discovery-cache.sqlite3"))
    monkeypatch.setenv("AGENTHUB_DISCOVERY_PUBLICATION_SCOPE", "private|http://127.0.0.1:43080|win-test")
    monkeypatch.setattr(shared_discovery, "WINDOWS_ACL_REQUIRED", False)
    reset_discovery_snapshot_cache()
    shared_discovery.reset_recent_session_index()
    yield runtime_dir
    reset_discovery_snapshot_cache()
    shared_discovery.reset_recent_session_index()


def _seed_multi_provider_home(base: Path, workspace: Path, *, day: str) -> list[Path]:
    workspace.mkdir(parents=True, exist_ok=True)
    ws_norm = str(workspace).replace("\\", "/")

    # Core: codex, claude, kimi
    # Provider-limited discovery inspects only the last 14 local calendar days.
    codex_dir = base / ".codex" / "sessions" / day.replace("-", "/")
    codex_dir.mkdir(parents=True, exist_ok=True)
    (codex_dir / f"rollout-{day}T01-00-00-codex-sid-1.jsonl").write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "codex-sid-1", "cwd": ws_norm}}) + "\n"
        + json.dumps(
            {
                "timestamp": f"{day}T01:00:01Z",
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hello codex"}]},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    claude_dir = base / ".claude" / "projects" / "proj-bucket"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "claude-sid-1.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "sessionId": "claude-sid-1",
                "cwd": ws_norm,
                "timestamp": "2026-12-07T01:00:02Z",
                "message": {"role": "user", "content": "hello claude"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    kimi_dir = base / ".kimi" / "sessions" / "whash" / "kimi-sid-1"
    kimi_dir.mkdir(parents=True, exist_ok=True)
    (base / ".kimi" / "kimi.json").write_text(
        json.dumps({"work_dirs": [{"path": ws_norm, "last_session_id": "kimi-sid-1"}]}),
        encoding="utf-8",
    )
    (kimi_dir / "wire.jsonl").write_text(
        json.dumps({"timestamp": 1765069200, "message": {"type": "TurnBegin", "payload": {"user_input": "hello kimi"}}})
        + "\n",
        encoding="utf-8",
    )

    # OpenCode SQLite DB
    opencode_dir = base / ".local" / "share" / "opencode"
    opencode_dir.mkdir(parents=True, exist_ok=True)
    oc_db = opencode_dir / "opencode.db"
    conn = sqlite3.connect(str(oc_db))
    try:
        conn.execute("CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT, title TEXT, time_updated INTEGER)")
        conn.execute(
            "INSERT INTO session(id, directory, title, time_updated) VALUES (?, ?, ?, ?)",
            ("opencode-sid-1", ws_norm, "OpenCode task", 1765069205),
        )
        conn.commit()
    finally:
        conn.close()

    # Extended: agy, gemini, qwen, dsh, grok, pi, codebuddy, workbuddy, aoap
    agy_dir = base / ".gemini" / "antigravity-cli"
    agy_dir.mkdir(parents=True, exist_ok=True)
    agy_db = agy_dir / "conversation_summaries.db"
    conn = sqlite3.connect(str(agy_db))
    try:
        conn.execute(
            "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, last_modified_time TEXT, workspace_uris TEXT)"
        )
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
            ("agy-sid-1", "AGY task", "done", "2026-12-07T01:00:05Z", json.dumps([ws_norm])),
        )
        conn.commit()
    finally:
        conn.close()

    gemini_chats = base / ".gemini" / "tmp" / "slug1" / "chats"
    gemini_chats.mkdir(parents=True, exist_ok=True)
    (gemini_chats / "session-gem-1.json").write_text(
        json.dumps(
            {
                "sessionId": "gemini-sid-1",
                "cwd": ws_norm,
                "lastUpdated": "2026-12-07T01:00:06Z",
                "messages": [{"type": "user", "text": "hello gemini"}],
            }
        ),
        encoding="utf-8",
    )

    qwen_chats = base / ".qwen" / "tmp" / "slug1" / "chats"
    qwen_chats.mkdir(parents=True, exist_ok=True)
    (qwen_chats / "session-qwen-1.json").write_text(
        json.dumps(
            {
                "sessionId": "qwen-sid-1",
                "cwd": ws_norm,
                "lastUpdated": "2026-12-07T01:00:07Z",
                "messages": [{"type": "user", "text": "hello qwen"}],
            }
        ),
        encoding="utf-8",
    )

    dsh_sess = base / ".dsh" / "sessions" / "proj" / "dsh-sid-1"
    dsh_sess.mkdir(parents=True, exist_ok=True)
    (dsh_sess / "session.jsonl").write_text(
        json.dumps({"type": "session", "id": "dsh-sid-1", "cwd": ws_norm}) + "\n"
        + json.dumps({"type": "user", "content": "hello dsh"}) + "\n",
        encoding="utf-8",
    )

    grok_sess = base / ".grok" / "sessions" / "proj" / "grok-sid-1"
    grok_sess.mkdir(parents=True, exist_ok=True)
    (grok_sess / "summary.json").write_text(
        json.dumps({"id": "grok-sid-1", "cwd": ws_norm, "title": "Grok task"}),
        encoding="utf-8",
    )

    pi_dir = base / ".pi" / "agent" / "sessions"
    pi_dir.mkdir(parents=True, exist_ok=True)
    (pi_dir / "pi-sid-1.jsonl").write_text(
        json.dumps({"type": "session", "id": "pi-sid-1", "cwd": ws_norm}) + "\n"
        + json.dumps({"type": "message", "message": {"role": "user", "content": "hello pi"}}) + "\n",
        encoding="utf-8",
    )

    cb_dir = base / ".codebuddy" / "projects"
    cb_dir.mkdir(parents=True, exist_ok=True)
    (cb_dir / "cb-sid-1.jsonl").write_text(
        json.dumps({"sessionId": "cb-sid-1", "cwd": ws_norm, "role": "user", "content": "hello cb"}) + "\n",
        encoding="utf-8",
    )

    wb_dir = base / ".workbuddy" / "projects"
    wb_dir.mkdir(parents=True, exist_ok=True)
    (wb_dir / "wb-sid-1.jsonl").write_text(
        json.dumps({"sessionId": "wb-sid-1", "cwd": ws_norm, "role": "user", "content": "hello wb"}) + "\n",
        encoding="utf-8",
    )

    aoap_dir = base / ".agenthub" / "aoap_sessions" / "custom_aoap"
    aoap_dir.mkdir(parents=True, exist_ok=True)
    (aoap_dir / "aoap-sid-1.jsonl").write_text(
        json.dumps({"type": "session", "session_id": "aoap-sid-1", "backend": "custom_aoap", "workspace_root": ws_norm})
        + "\n"
        + json.dumps({"type": "message", "role": "user", "text": "hello aoap"})
        + "\n",
        encoding="utf-8",
    )

    return [
        base / ".codex" / "sessions",
        base / ".claude" / "projects",
        base / ".kimi" / "sessions",
        opencode_dir,
        agy_dir,
        base / ".gemini",
        base / ".qwen",
        base / ".dsh",
        base / ".grok" / "sessions",
        pi_dir,
        cb_dir,
        wb_dir,
        base / ".agenthub" / "aoap_sessions",
    ]


class _WalkTracker:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, watched_base: Path) -> None:
        self.base_resolved = str(watched_base.resolve()).replace("\\", "/").lower()
        self.walked_paths: list[str] = []
        real_scandir = os.scandir
        real_walk = os.walk
        real_glob = Path.glob
        real_rglob = Path.rglob

        def record(raw: Any) -> None:
            try:
                norm = str(Path(raw).resolve()).replace("\\", "/").lower()
            except OSError:
                norm = str(raw).replace("\\", "/").lower()
            if norm.startswith(self.base_resolved):
                self.walked_paths.append(norm)

        def tracked_scandir(path: Any = "."):
            record(path)
            return real_scandir(path)

        def tracked_walk(top: Any, *args: Any, **kwargs: Any):
            record(top)
            return real_walk(top, *args, **kwargs)

        def tracked_glob(self_path: Path, pattern: str):
            record(self_path)
            return real_glob(self_path, pattern)

        def tracked_rglob(self_path: Path, pattern: str):
            record(self_path)
            return real_rglob(self_path, pattern)

        monkeypatch.setattr(os, "scandir", tracked_scandir)
        monkeypatch.setattr(os, "walk", tracked_walk)
        monkeypatch.setattr(Path, "glob", tracked_glob)
        monkeypatch.setattr(Path, "rglob", tracked_rglob)

    def clear(self) -> None:
        self.walked_paths.clear()

    def touched_providers(self) -> set[str]:
        providers: set[str] = set()
        for p in self.walked_paths:
            inferred = infer_providers_for_path(p)
            if inferred:
                providers.update(inferred)
        return providers


@pytest.mark.parametrize(
    "launcher_name,discovery_mod,main_mod",
    [
        ("windows", windows_discovery, windows_main),
        ("linux", linux_discovery, linux_main),
        ("macos", macos_discovery, macos_main),
    ],
)
def test_three_os_launchers_push_down_only_providers_without_touching_other_provider_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _isolated_discovery_env: Path,
    launcher_name: str,
    discovery_mod: Any,
    main_mod: Any,
) -> None:
    home_base = tmp_path / f"home-{launcher_name}"
    workspace = tmp_path / f"work-{launcher_name}"
    day = datetime.now().date().isoformat()
    roots = _seed_multi_provider_home(home_base, workspace, day=day)
    tracker = _WalkTracker(monkeypatch, home_base)

    # 1) Direct OS discovery module push-down for core (`codex`), OpenCode (`opencode`), and extended (`agy`, `dsh`)
    tracker.clear()
    codex_only = discovery_mod.discover_sessions(
        roots,
        workspace_roots=[workspace],
        opencode_roots=[workspace],
        only_providers={"codex"},
    )
    assert [s["backend"] for s in codex_only] == ["codex"]
    assert tracker.touched_providers() <= {"codex"}

    tracker.clear()
    opencode_only = discovery_mod.discover_sessions(
        roots,
        workspace_roots=[workspace],
        opencode_roots=[workspace],
        only_providers={"opencode"},
    )
    assert [s["backend"] for s in opencode_only] == ["opencode"]
    assert tracker.walked_paths == []

    tracker.clear()
    dsh_only = discovery_mod.discover_sessions(
        roots,
        workspace_roots=[workspace],
        opencode_roots=[workspace],
        only_providers={"dsh"},
    )
    assert [s["backend"] for s in dsh_only] == ["dsh"]
    assert tracker.touched_providers() <= {"dsh"}

    # 2) Real OS `main.main()` launcher wiring into `WorkerRuntime.discover_sessions(..., only_providers=...)`
    captured_runtimes: list[WorkerRuntime] = []
    real_runtime_cls = WorkerRuntime

    class _FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.published: list[list[dict[str, Any]]] = []

        def heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
            return {"worker": {"worker_id": f"{launcher_name}-w1"}}

        def publish_sessions(self, sessions: list[dict[str, Any]]) -> None:
            self.published.append(sessions)

        def publish_provider_snapshots(self, providers: list[dict[str, Any]]) -> None:
            pass

        def publish_timeline(self, session_id: str, items: list[dict[str, Any]], *, replace: bool = False) -> None:
            pass

        def claim_job(self) -> None:
            return None

    def capture_runtime(**kwargs: Any) -> Any:
        rt = real_runtime_cls(**kwargs)
        captured_runtimes.append(rt)

        class _NoopRunner:
            def run_once(self) -> None:
                pass

            def shutdown(self, wait: bool = True) -> None:
                rt.shutdown(wait=wait)

        return _NoopRunner()

    token_file = tmp_path / f"{launcher_name}.worker-token"
    token_file.write_text("ahw_launcher_test_token\n", encoding="utf-8")
    monkeypatch.setattr(main_mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(main_mod, "AgentHubClient", _FakeClient)
    monkeypatch.setattr(main_mod, "WorkerRuntime", capture_runtime)
    monkeypatch.setattr(main_mod, "discover_capabilities", lambda: {"codex": True})
    monkeypatch.setattr(main_mod, "_session_roots", lambda: roots)
    if hasattr(main_mod, "_apply_windows_private_acl"):
        monkeypatch.setattr(main_mod, "_apply_windows_private_acl", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "worker",
            "--api-url",
            "http://127.0.0.1:43080",
            "--worker-id",
            f"{launcher_name}-w1",
            "--worker-token-path",
            str(token_file),
            "--workspace-root",
            str(workspace),
            "--once",
        ],
    )

    main_mod.main()
    assert len(captured_runtimes) == 1
    launched_rt = captured_runtimes[0]
    try:
        reset_discovery_snapshot_cache()
        shared_discovery.reset_recent_session_index()
        tracker.clear()
        pi_sessions = launched_rt._invoke_discover_sessions(roots, frozenset({"pi"}))
        assert [s["backend"] for s in pi_sessions] == ["pi"]
        assert tracker.touched_providers() <= {"pi"}
    finally:
        launched_rt.shutdown(wait=True)


def test_fs_watcher_steady_state_zero_walks_10min_reconcile_and_watchfiles_p95_under_2s(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _isolated_discovery_env: Path,
) -> None:
    home_base = tmp_path / "watch-home"
    workspace = tmp_path / "watch-work"
    day = datetime.now().date().isoformat()
    roots = _seed_multi_provider_home(home_base, workspace, day=day)

    clock_now = [1000.0]
    watcher = ProviderSessionFsWatcher(
        roots,
        full_reconcile_interval_seconds=DEFAULT_FULL_RECONCILE_INTERVAL_SECONDS,
        debounce_ms=80,
        step_ms=25,
        clock=lambda: clock_now[0],
    )
    assert watcher.full_reconcile_interval_seconds == 600.0

    published_events: list[tuple[float, list[dict[str, Any]]]] = []
    publish_signal = threading.Event()

    class _TrackingClient:
        def heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
            return {"worker": {"worker_id": "watch-worker"}}

        def publish_sessions(self, sessions: list[dict[str, Any]]) -> None:
            published_events.append((time.perf_counter(), sessions))
            publish_signal.set()

        def publish_provider_snapshots(self, providers: list[dict[str, Any]]) -> None:
            pass

        def publish_timeline(self, session_id: str, items: list[dict[str, Any]], *, replace: bool = False) -> None:
            pass

        def claim_job(self) -> None:
            return None

    runtime = WorkerRuntime(
        client=_TrackingClient(),
        worker_id="watch-worker",
        workspace_roots=[workspace],
        session_roots=roots,
        discover_capabilities=lambda: {"codex": True, "claude": True},
        discover_sessions=lambda r, *, only_providers=None: windows_discovery.discover_sessions(
            r,
            workspace_roots=[workspace],
            opencode_roots=[workspace],
            only_providers=only_providers,
        ),
        mark_sessions_published=shared_discovery.mark_session_publications,
        fs_watcher=watcher,
    )

    tracker = _WalkTracker(monkeypatch, home_base)
    try:
        # 1) Initial startup tick performs full consistency scan (`only_providers=None`)
        runtime.run_once()
        assert len(published_events) >= 1

        # 2) Steady-state ticks with NO dirty providers and `< 600s` elapsed -> ZERO directory walks!
        tracker.clear()
        for step in range(1, 6):
            clock_now[0] = 1000.0 + step * 30.0  # up to +150s < 600s
            runtime.run_once()
        assert tracker.walked_paths == [], f"Expected 0 steady-state walks, got {tracker.walked_paths}"

        # 3) At `>= 600s` (10-min reconciliation), full scan runs automatically even without watcher events!
        clock_now[0] = 1000.0 + 600.0
        runtime.run_once()
        assert len(tracker.walked_paths) > 0

        # 4) Real `watchfiles.watch` background loop wakeup latency p95 <= 2.0s!
        watcher.start()
        stop_loop = threading.Event()

        def worker_loop() -> None:
            while not stop_loop.is_set():
                watcher.wait_for_wakeup(30.0)
                if stop_loop.is_set():
                    break
                clock_now[0] += 1.0
                runtime.run_once()

        loop_thread = threading.Thread(target=worker_loop, daemon=True)
        loop_thread.start()
        try:
            ws_norm = str(workspace).replace("\\", "/")
            codex_day_dir = home_base / ".codex" / "sessions" / day.replace("-", "/")
            latencies: list[float] = []
            for idx in range(10):
                publish_signal.clear()
                before_len = len(published_events)
                tracker.clear()
                t_write = time.perf_counter()
                sid = f"codex-live-{idx}"
                (codex_day_dir / f"rollout-{day}T02-00-{idx:02d}-{sid}.jsonl").write_text(
                    json.dumps({"type": "session_meta", "payload": {"id": sid, "cwd": ws_norm}}) + "\n"
                    + json.dumps(
                        {
                            "timestamp": f"{day}T02:00:{idx:02d}Z",
                            "type": "response_item",
                            "payload": {
                                "type": "message",
                                "role": "user",
                                "content": [{"type": "input_text", "text": f"ping {idx}"}],
                            },
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                assert publish_signal.wait(timeout=3.0), f"watchfiles wakeup timed out on iteration {idx}"
                t_pub = max(ts for ts, _ in published_events[before_len:])
                latencies.append(t_pub - t_write)
                assert tracker.touched_providers() <= {"codex"}

            sorted_lat = sorted(latencies)
            p95_idx = max(0, math.ceil(0.95 * len(sorted_lat)) - 1)
            p95_seconds = sorted_lat[p95_idx]
            assert p95_seconds <= 2.0, f"Expected watchfiles wakeup p95 <= 2.0s, got {p95_seconds:.3f}s ({sorted_lat})"
        finally:
            stop_loop.set()
            watcher.wake_event.set()
            loop_thread.join(timeout=3.0)
    finally:
        runtime.shutdown(wait=True)


# ---------------------------------------------------------------------------
# 6. WorkerRuntime Warm Pool Isolation, Signature Fallback & Shutdown Order (`C5.1 & C5.3`)
# ---------------------------------------------------------------------------


def test_worker_runtime_warm_pool_isolation_signature_fallback_and_shutdown_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _StubClient:
        def heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
            return {"worker": {"worker_id": "w"}}

        def claim_job(self) -> None:
            return None

        def complete_job(self, job_id: str, result_text: str) -> None:
            pass

        def fail_job(self, job_id: str, error_text: str) -> None:
            pass

    monkeypatch.delenv("AGENTHUB_CODEX_WARM_POOL_ENABLED", raising=False)
    rt_a = WorkerRuntime(_StubClient(), "w-a", [tmp_path], lambda: {}, lambda _r: [])
    monkeypatch.setenv("AGENTHUB_CODEX_WARM_POOL_ENABLED", "1")
    rt_b = WorkerRuntime(_StubClient(), "w-b", [tmp_path], lambda: {}, lambda _r: [])

    assert isinstance(rt_a.codex_warm_pool, CodexWarmProcessPool)
    assert isinstance(rt_b.codex_warm_pool, CodexWarmProcessPool)
    assert rt_a.codex_warm_pool is not rt_b.codex_warm_pool
    assert rt_a.codex_warm_pool.enabled is False
    assert rt_b.codex_warm_pool.enabled is True

    # 1) Legacy signature WITHOUT `warm_pool` -> works without TypeError
    called_legacy: list[str] = []

    def legacy_execute_job(
        job: dict[str, Any],
        *,
        client: Any,
        worker_id: str,
        registered_workspace_roots: tuple[Path, ...],
        progress_callback: Any = None,
    ) -> str:
        called_legacy.append(str(job["job_id"]))
        return "legacy-ok"

    monkeypatch.setattr(runtime_module, "execute_job", legacy_execute_job)
    assert (
        rt_b._execute_scoped_job(
            {"job_id": "j-legacy", "kind": "session_input", "worker_id": "w-b", "workspace_root": str(tmp_path)}
        )
        == "legacy-ok"
    )
    assert called_legacy == ["j-legacy"]

    # 2) Phase 2 signature WITH `warm_pool` -> receives exact `rt_b.codex_warm_pool`
    received_pools: list[Any] = []

    def phase2_execute_job(
        job: dict[str, Any],
        *,
        client: Any,
        worker_id: str,
        registered_workspace_roots: tuple[Path, ...],
        progress_callback: Any = None,
        warm_pool: Any = None,
    ) -> str:
        received_pools.append(warm_pool)
        return "phase2-ok"

    monkeypatch.setattr(runtime_module, "execute_job", phase2_execute_job)
    assert (
        rt_b._execute_scoped_job(
            {"job_id": "j-phase2", "kind": "session_input", "worker_id": "w-b", "workspace_root": str(tmp_path)}
        )
        == "phase2-ok"
    )
    assert received_pools == [rt_b.codex_warm_pool]

    # 3) Shutdown order: `codex_warm_pool.close()` and `fs_watcher.stop()` MUST run BEFORE `executor.shutdown()`!
    events_order: list[str] = []
    job_started = threading.Event()
    pool_cancel = threading.Event()

    rt_order = WorkerRuntime(
        _StubClient(),
        "w-order",
        [tmp_path],
        lambda: {},
        lambda _r: [],
        background_jobs=True,
        fs_watcher=ProviderSessionFsWatcher([tmp_path]),
    )
    assert rt_order.codex_warm_pool is not None
    rt_order.codex_warm_pool.register_cancel_event(pool_cancel)

    orig_pool_close = rt_order.codex_warm_pool.close
    orig_watcher_stop = rt_order.fs_watcher.stop
    orig_exec_shutdown = rt_order._executor.shutdown

    def tracked_pool_close() -> None:
        events_order.append("warm_pool.close")
        orig_pool_close()

    def tracked_watcher_stop(*args: Any, **kwargs: Any) -> None:
        events_order.append("fs_watcher.stop")
        orig_watcher_stop(*args, **kwargs)

    def tracked_exec_shutdown(*args: Any, **kwargs: Any) -> None:
        events_order.append("executor.shutdown")
        orig_exec_shutdown(*args, **kwargs)

    monkeypatch.setattr(rt_order.codex_warm_pool, "close", tracked_pool_close)
    monkeypatch.setattr(rt_order.fs_watcher, "stop", tracked_watcher_stop)
    monkeypatch.setattr(rt_order._executor, "shutdown", tracked_exec_shutdown)

    def blocking_job() -> None:
        job_started.set()
        assert pool_cancel.wait(timeout=3.0), "warm_pool.close() did not fire before executor join!"
        events_order.append("job_thread.unblocked")

    fut = rt_order._executor.submit(blocking_job)
    assert job_started.wait(timeout=2.0)
    rt_order.shutdown(wait=True)
    fut.result(timeout=1.0)

    assert events_order.index("warm_pool.close") < events_order.index("executor.shutdown")
    assert events_order.index("fs_watcher.stop") < events_order.index("executor.shutdown")
    assert "job_thread.unblocked" in events_order

    rt_a.shutdown(wait=True)
    rt_b.shutdown(wait=True)


def test_fs_watcher_ignores_shm_and_cli_logs_while_waking_on_wal_and_jsonl(
    tmp_path: Path,
) -> None:
    codex_home = tmp_path / ".codex"
    codex_log_dir = codex_home / "log"
    codex_tmp_dir = codex_home / "tmp"
    codex_day_dir = codex_home / "sessions" / "2026" / "12" / "07"
    codex_log_dir.mkdir(parents=True, exist_ok=True)
    codex_tmp_dir.mkdir(parents=True, exist_ok=True)
    codex_day_dir.mkdir(parents=True, exist_ok=True)

    # 1) Path classification: `-shm`, `.log`, `.tmp`, `.part`, and CLI `log`/`tmp` subdirs MUST be ignored (`frozenset()`)
    for noisy_path in (
        codex_home / "state_5.sqlite-shm",
        codex_log_dir / "codex-tui.log",
        codex_log_dir / "trace.json",
        codex_tmp_dir / "staging.json",
        tmp_path / ".local" / "share" / "opencode" / "opencode.db-shm",
        tmp_path / ".gemini" / "antigravity-cli" / "conversation_summaries.db-shm",
        tmp_path / ".claude" / "logs" / "claude.json",
        tmp_path / ".claude" / "debug" / "session.json",
        tmp_path / "workspace" / "app.log",
        tmp_path / "workspace" / "upload.part",
        tmp_path / "workspace" / "atomic.tmp",
    ):
        assert is_ignored_watch_path(noisy_path) is True, f"Expected ignored path: {noisy_path}"
        assert infer_providers_for_path(noisy_path) == frozenset(), f"Expected frozenset() for {noisy_path}"

    # 2) Valid session & WAL paths (including `.gemini/tmp/.../chats` and user workspace `log/`) MUST wake discovery!
    assert infer_providers_for_path(codex_home / "state_5.sqlite-wal") == frozenset({"codex"})
    assert infer_providers_for_path(
        codex_day_dir / "rollout-2026-12-07T03-00-00-codex-live.jsonl"
    ) == frozenset({"codex"})
    assert infer_providers_for_path(
        tmp_path / ".local" / "share" / "opencode" / "opencode.db-wal"
    ) == frozenset({"opencode"})
    assert infer_providers_for_path(
        tmp_path / ".gemini" / "tmp" / "slug1" / "chats" / "session-1.json"
    ) == frozenset({"gemini"})
    assert infer_providers_for_path(
        tmp_path / "user-project" / "log" / "rollout-2026-12-07T03-00-00-sid.jsonl"
    ) == frozenset({"codex"})

    # 3) Live `watchfiles.watch` daemon verification: `-shm` & `.log` do NOT wake, `-wal` & `.jsonl` DO wake!
    watcher = ProviderSessionFsWatcher(
        [codex_home / "sessions"],
        min_rescan_interval_seconds=0.0,
        debounce_ms=50,
        step_ms=20,
    )
    assert watcher.plan_discovery_pass() == (True, None)
    watcher.start()
    try:
        (codex_home / "state_5.sqlite-shm").write_bytes(b"\x00" * 32768)
        (codex_log_dir / "codex-tui.log").write_text("2026-12-07 INFO streaming token\n", encoding="utf-8")
        (codex_tmp_dir / "scratch.tmp").write_text("temp", encoding="utf-8")
        assert watcher.wait_for_wakeup(0.30) is False
        assert watcher.dirty_providers_snapshot == frozenset()
        assert watcher.plan_discovery_pass() == (False, frozenset())

        (codex_home / "state_5.sqlite-wal").write_bytes(b"wal-frame-1")
        assert watcher.wait_for_wakeup(2.0) is True
        assert watcher.plan_discovery_pass() == (True, frozenset({"codex"}))

        (codex_day_dir / "rollout-2026-12-07T03-05-00-live-sid.jsonl").write_text(
            '{"type":"session_meta","payload":{"id":"live-sid"}}\n',
            encoding="utf-8",
        )
        assert watcher.wait_for_wakeup(2.0) is True
        assert watcher.plan_discovery_pass() == (True, frozenset({"codex"}))
    finally:
        watcher.stop()


def test_fs_watcher_min_rescan_interval_defaults_and_streaming_coalesce(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENTHUB_FS_WATCHER_MIN_RESCAN_SECONDS", raising=False)

    # Real daemon defaults (`watchfiles.watch` + `time.monotonic`) -> 1.5s
    default_watcher = ProviderSessionFsWatcher([tmp_path])
    assert default_watcher.min_rescan_interval_seconds == DEFAULT_MIN_RESCAN_INTERVAL_SECONDS == 1.5

    # Env override on real daemon defaults
    monkeypatch.setenv("AGENTHUB_FS_WATCHER_MIN_RESCAN_SECONDS", "2.25")
    env_watcher = ProviderSessionFsWatcher([tmp_path])
    assert env_watcher.min_rescan_interval_seconds == 2.25

    # Custom `clock` or `watch_fn` in unit tests defaults to `0.0` unless explicitly set
    custom_clock_watcher = ProviderSessionFsWatcher([tmp_path], clock=lambda: 10.0)
    assert custom_clock_watcher.min_rescan_interval_seconds == 0.0
    explicit_watcher = ProviderSessionFsWatcher([tmp_path], clock=lambda: 10.0, min_rescan_interval_seconds=0.4)
    assert explicit_watcher.min_rescan_interval_seconds == 0.4
    monkeypatch.delenv("AGENTHUB_FS_WATCHER_MIN_RESCAN_SECONDS", raising=False)

    # Coalesce behavior: instant wakeup after quiet >= interval, coalesced sleep during rapid 50 Hz burst
    coalesce_watcher = ProviderSessionFsWatcher([tmp_path], min_rescan_interval_seconds=0.30)
    assert coalesce_watcher.plan_discovery_pass() == (True, None)

    # Wait >= 0.30s quiet -> next dirty event wakes immediately (< 50ms)
    time.sleep(0.33)
    coalesce_watcher.record_changed_paths([tmp_path / ".codex" / "state_5.sqlite-wal"])
    t_quiet_start = time.perf_counter()
    assert coalesce_watcher.wait_for_wakeup(2.0) is True
    quiet_wakeup_s = time.perf_counter() - t_quiet_start
    assert quiet_wakeup_s < 0.08, f"Expected immediate wakeup after quiet period, got {quiet_wakeup_s:.3f}s"
    assert coalesce_watcher.plan_discovery_pass() == (True, frozenset({"codex"}))

    # Immediate rapid burst right after scan -> coalesces until `min_rescan_interval_seconds` (~0.30s)
    burst_done = threading.Event()

    def writer_burst() -> None:
        for _ in range(10):
            coalesce_watcher.record_changed_paths([tmp_path / ".codex" / "sessions" / "rollout-2026-12-07T01-00-00-s.jsonl"])
            time.sleep(0.015)
        burst_done.set()

    burst_thread = threading.Thread(target=writer_burst, daemon=True)
    t_burst_start = time.perf_counter()
    burst_thread.start()
    assert coalesce_watcher.wait_for_wakeup(2.0) is True
    burst_wakeup_s = time.perf_counter() - t_burst_start
    burst_thread.join(timeout=1.0)
    assert burst_done.is_set()
    assert 0.24 <= burst_wakeup_s <= 0.80, f"Expected coalesced wakeup around 0.30s, got {burst_wakeup_s:.3f}s"
    assert coalesce_watcher.plan_discovery_pass() == (True, frozenset({"codex"}))

    # `stop()` interrupts coalesce sleep immediately without blocking shutdown
    long_coalesce = ProviderSessionFsWatcher([tmp_path], min_rescan_interval_seconds=5.0)
    assert long_coalesce.plan_discovery_pass() == (True, None)
    long_coalesce.record_changed_paths([tmp_path / ".codex" / "state_5.sqlite-wal"])
    stopper = threading.Timer(0.05, long_coalesce.stop)
    stopper.start()
    t_stop_start = time.perf_counter()
    assert long_coalesce.wait_for_wakeup(5.0) is True
    assert (time.perf_counter() - t_stop_start) < 0.50
    stopper.cancel()


def test_fs_watcher_short_budget_loop_enforces_hard_min_rescan_admission_and_retains_dirty_set(
    tmp_path: Path,
) -> None:
    watcher = ProviderSessionFsWatcher([tmp_path], min_rescan_interval_seconds=0.20)

    # Initial startup reconcile scan sets `_last_scan_at`
    t0 = time.monotonic()
    assert watcher.plan_discovery_pass() == (True, None)

    # Immediately dirty `codex` right after initial scan
    watcher.record_changed_paths([tmp_path / ".codex" / "state_5.sqlite-wal"])
    assert watcher.dirty_providers_snapshot == frozenset({"codex"})

    premature_admissions: list[tuple[float, frozenset[str] | None]] = []
    admitted_at_elapsed: float | None = None
    admitted_providers: frozenset[str] | None = None
    added_second_provider = False

    # Caller polls with a short 25 ms budget (`< 200 ms` minimum rescan interval)
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        woke = watcher.wait_for_wakeup(0.025)
        now = time.monotonic()
        elapsed = now - t0
        should_scan, only_providers = watcher.plan_discovery_pass(now_monotonic=now)
        if should_scan:
            if elapsed < 0.20 - 1e-6:
                premature_admissions.append((elapsed, only_providers))
            else:
                assert woke is True
                admitted_at_elapsed = elapsed
                admitted_providers = only_providers
                break
        else:
            # Before 200 ms: `wait_for_wakeup(0.025)` must return False AND dirty set must be retained!
            assert woke is False
            expected_dirty = {"codex", "claude"} if added_second_provider else {"codex"}
            assert watcher.dirty_providers_snapshot == frozenset(expected_dirty)
            if not added_second_provider and elapsed >= 0.05:
                watcher.record_changed_paths([tmp_path / ".claude" / "projects" / "p" / "s.jsonl"])
                added_second_provider = True

    assert premature_admissions == [], f"Admitted scan before 200ms hard minimum: {premature_admissions}"
    assert admitted_at_elapsed is not None and admitted_at_elapsed >= 0.20
    assert admitted_providers == frozenset({"codex", "claude"})
    assert watcher.dirty_providers_snapshot == frozenset()
    assert watcher.plan_discovery_pass() == (False, frozenset())


def test_fs_watcher_periodic_reconcile_near_prior_incremental_scan_respects_hard_min_rescan(
    tmp_path: Path,
) -> None:
    clock_now = [0.0]
    watcher = ProviderSessionFsWatcher(
        [tmp_path],
        full_reconcile_interval_seconds=600.0,
        min_rescan_interval_seconds=0.20,
        clock=lambda: clock_now[0],
    )

    # Initial startup scan at `t = 0.000s` (only `_initial_reconcile_pending` bypasses min_rescan)
    assert watcher.plan_discovery_pass() == (True, None)

    # Codex incremental pass runs at `t = 599.975s` (`25 ms` before the `600s` periodic deadline)
    clock_now[0] = 599.975
    watcher.record_changed_paths([tmp_path / ".codex" / "state_5.sqlite-wal"])
    assert watcher.plan_discovery_pass() == (True, frozenset({"codex"}))
    assert watcher.dirty_providers_snapshot == frozenset()

    # Claude becomes dirty immediately afterward at `t = 599.980s`
    clock_now[0] = 599.980
    watcher.record_changed_paths([tmp_path / ".claude" / "projects" / "p" / "s.jsonl"])
    assert watcher.dirty_providers_snapshot == frozenset({"claude"})

    # At `t = 600.000s` (`25 ms` after Codex scan): periodic deadline reached, MUST still defer for remaining 175 ms!
    for probe_t in (600.000, 600.050, 600.150, 600.174):
        clock_now[0] = probe_t
        assert watcher.wait_for_wakeup(0.025) is False
        assert watcher.plan_discovery_pass() == (False, frozenset())
        assert watcher.dirty_providers_snapshot == frozenset({"claude"})

    # Once `t >= 600.175s` (`200 ms` after `599.975s`), full reconciliation is admitted and clears dirty set
    clock_now[0] = 600.175
    assert watcher.wait_for_wakeup(0.025) is True
    assert watcher.plan_discovery_pass() == (True, None)
    assert watcher.dirty_providers_snapshot == frozenset()
    assert watcher.plan_discovery_pass() == (False, frozenset())
