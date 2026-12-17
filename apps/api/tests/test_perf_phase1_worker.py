from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest
import zstandard

import agenthub_worker.discovery as discovery
import agenthub_worker.providers as providers
import agenthub_worker.runtime as runtime_module
from agenthub_worker.adapters import scanners
from agenthub_worker.providers import AgentProvider, invalidate_provider_diagnostics_cache
from agenthub_worker.runtime import WorkerRuntime
import agenthub_windows_worker.discovery as win_discovery


class _ControlledClock:
    def __init__(self, wall: float = 1_765_000_000.0, mono: float = 1_000.0) -> None:
        self._wall = wall
        self._mono = mono

    def advance(self, seconds: float) -> None:
        self._wall += seconds
        self._mono += seconds

    def time(self) -> float:
        return self._wall

    def monotonic(self) -> float:
        return self._mono

    def shim(self) -> SimpleNamespace:
        return SimpleNamespace(
            time=self.time,
            monotonic=self.monotonic,
            perf_counter=time.perf_counter,
            sleep=time.sleep,
        )


class _RecordingTransportClient:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.bg_tick_event = threading.Event()
        self.fail_publish_sessions_once: Exception | None = None
        self.fail_publish_timeline_for: set[str] = set()
        self.jobs: list[dict[str, Any]] = []
        self.completed_jobs: list[tuple[str, str]] = []
        self.reset_counters()

    def reset_counters(self) -> None:
        with self._lock:
            self.fg_heartbeats = 0
            self.bg_heartbeats = 0
            self.published_sessions: list[dict[str, Any]] = []
            self.published_timelines: list[tuple[str, list[dict[str, Any]], bool]] = []
            self.published_providers: list[list[dict[str, Any]]] = []

    def heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
        is_bg = threading.current_thread().name == "agenthub-heartbeat-poller"
        with self._lock:
            if is_bg:
                self.bg_heartbeats += 1
            else:
                self.fg_heartbeats += 1
        if is_bg:
            return {
                "worker": {"worker_id": "w-test"},
                "runtime_settings": {"job_poll_interval_seconds": 2.25},
            }
        return {"worker": {"worker_id": "w-test"}}

    def publish_sessions(self, sessions: list[dict[str, Any]]) -> None:
        with self._lock:
            if self.fail_publish_sessions_once is not None:
                err = self.fail_publish_sessions_once
                self.fail_publish_sessions_once = None
                raise err
            self.published_sessions.extend(sessions)

    def publish_provider_snapshots(self, providers_payload: list[dict[str, Any]]) -> None:
        with self._lock:
            self.published_providers.append(providers_payload)

    def publish_timeline(self, session_id: str, items: list[dict[str, Any]], *, replace: bool = False) -> None:
        with self._lock:
            if session_id in self.fail_publish_timeline_for:
                self.fail_publish_timeline_for.discard(session_id)
                raise RuntimeError(f"transient timeline error for {session_id}")
            self.published_timelines.append((session_id, items, replace))

    def claim_job(self) -> dict[str, Any] | None:
        with self._lock:
            if not self.jobs:
                return None
            return self.jobs.pop(0)

    def complete_job(self, job_id: str, result_text: str) -> None:
        with self._lock:
            self.completed_jobs.append((job_id, result_text))

    def fail_job(self, job_id: str, error_text: str) -> None:
        raise AssertionError(f"unexpected job failure {job_id}: {error_text}")


def _zstd_compress_frames(rows: list[dict[str, Any]], *, include_content_size: bool = True) -> bytes:
    cctx = zstandard.ZstdCompressor(write_content_size=include_content_size)
    chunks: list[bytes] = []
    for row in rows:
        raw = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
        if include_content_size:
            chunks.append(cctx.compress(raw))
        else:
            buf = io.BytesIO()
            with cctx.stream_writer(buf, closefd=False) as writer:
                writer.write(raw)
            chunks.append(buf.getvalue())
    return b"".join(chunks)


def test_snapshot_cache_thread_local_connections_and_clean_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_path = tmp_path / "runtime" / "discovery-cache.sqlite3"
    monkeypatch.setattr(discovery, "WINDOWS_ACL_REQUIRED", False)
    cache = discovery._SnapshotCache(cache_path)

    opened_connections: list[int] = []
    open_lock = threading.Lock()
    orig_open = cache._open_connection

    def tracked_open(db_path: Path) -> sqlite3.Connection:
        conn = orig_open(db_path)
        with open_lock:
            opened_connections.append(id(conn))
        return conn

    monkeypatch.setattr(cache, "_open_connection", tracked_open)

    fixtures: list[Path] = []
    for idx in range(8):
        p = tmp_path / f"codex-{idx}.jsonl"
        p.write_text(
            json.dumps({"type": "session", "id": f"ses-{idx}", "cwd": str(tmp_path)}) + "\n",
            encoding="utf-8",
        )
        fixtures.append(p)

    barrier = threading.Barrier(8)
    errors: list[BaseException] = []
    thread_conn_ids: dict[int, set[int]] = {}

    def worker(worker_idx: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            target = fixtures[worker_idx]
            st = target.stat()
            snap = discovery._parse_codex_jsonl_uncached(target, st)
            seen_local: set[int] = set()
            for round_idx in range(6):
                conn = cache._connect()
                seen_local.add(id(conn))
                cache.store(target, "codex", st, snap)
                loaded = cache.load(target, "codex", st)
                assert loaded is not None and loaded.session_id == f"ses-{worker_idx}"
                cache.set_meta(f"k-{worker_idx}", f"v-{round_idx}")
                assert cache.get_meta(f"k-{worker_idx}") == f"v-{round_idx}"
            with open_lock:
                thread_conn_ids[worker_idx] = seen_local
        except BaseException as exc:  # noqa: BLE001
            with open_lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert errors == []
    assert len(thread_conn_ids) == 8
    # Every thread reused its own single connection across all 6 rounds (0 per-op churn)
    assert all(len(cids) == 1 for cids in thread_conn_ids.values())
    # No two threads ever shared a sqlite3.Connection
    all_distinct = {next(iter(cids)) for cids in thread_conn_ids.values()}
    assert len(all_distinct) == 8
    assert len(opened_connections) == 8

    cache.close()
    assert len(cache._slots) == 0


def test_snapshot_cache_acl_failure_forces_miss_and_writes_zero_private_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = tmp_path / "secret-session.jsonl"
    fixture.write_text(
        json.dumps({"type": "session", "id": "secret-1", "cwd": str(tmp_path)}) + "\n"
        + json.dumps({"type": "message", "role": "user", "content": "ULTRA_PRIVATE_SECRET_TOKEN"}) + "\n",
        encoding="utf-8",
    )
    stat = fixture.stat()
    snap = discovery._parse_codex_jsonl_uncached(fixture, stat)

    # Case 1: _secure_cache_files raises PermissionError
    cache_path_exc = tmp_path / "rt-exc" / "discovery-cache.sqlite3"
    cache_exc = discovery._SnapshotCache(cache_path_exc)
    monkeypatch.setattr(
        cache_exc,
        "_secure_cache_files",
        lambda: (_ for _ in ()).throw(PermissionError("ACL denied")),
    )
    cache_exc.store(fixture, "codex", stat, snap)
    assert cache_exc.load(fixture, "codex", stat) is None
    assert not cache_path_exc.exists()

    # Case 2: _secure_cache_files returns explicit False
    cache_path_false = tmp_path / "rt-false" / "discovery-cache.sqlite3"
    cache_false = discovery._SnapshotCache(cache_path_false)
    monkeypatch.setattr(cache_false, "_secure_cache_files", lambda: False)
    cache_false.store(fixture, "codex", stat, snap)
    assert cache_false.load(fixture, "codex", stat) is None
    assert not cache_path_false.exists()

    # Case 3: Post-open ACL failure purges newly created DB and leaves 0 bytes/rows on disk
    cache_path_post = tmp_path / "rt-post" / "discovery-cache.sqlite3"
    cache_post = discovery._SnapshotCache(cache_path_post)
    calls = 0

    def fail_on_post_open() -> bool:
        nonlocal calls
        calls += 1
        return calls == 1

    monkeypatch.setattr(cache_post, "_secure_cache_files", fail_on_post_open)
    cache_post.store(fixture, "codex", stat, snap)
    assert cache_post.load(fixture, "codex", stat) is None
    assert not cache_path_post.exists()
    assert not Path(f"{cache_path_post}-wal").exists()


def test_snapshot_cache_recreated_wal_or_db_reverifies_windows_acl_with_zero_warm_spawns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_path = tmp_path / "runtime" / "discovery-cache.sqlite3"
    fixture = tmp_path / "session.jsonl"
    fixture.write_text(json.dumps({"type": "session", "id": "s1", "cwd": str(tmp_path)}) + "\n", encoding="utf-8")
    stat = fixture.stat()
    snap = discovery._parse_codex_jsonl_uncached(fixture, stat)

    acl_targets: list[str] = []

    def fake_subprocess_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "whoami":
            return subprocess.CompletedProcess(cmd, 0, stdout="TESTPC\\tester\n", stderr="")
        env = kwargs.get("env") or {}
        acl_targets.append(str(env.get("AGENTHUB_DISCOVERY_ACL_PATH") or ""))
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(discovery, "WINDOWS_ACL_REQUIRED", True)
    monkeypatch.setattr(discovery.subprocess, "run", fake_subprocess_run)

    cache = discovery._SnapshotCache(cache_path)
    try:
        cache.store(fixture, "codex", stat, snap)
        assert str(cache_path) in acl_targets

        # Warm hits MUST spawn 0 ACL subprocesses
        acl_targets.clear()
        for _ in range(5):
            assert cache.load(fixture, "codex", stat) is not None
            cache.store(fixture, "codex", stat, snap)
        assert acl_targets == []

        # Close connection (causing SQLite WAL cleanup) and reopen -> recreated WAL/SHM re-verified
        cache.close()
        wal_path = Path(f"{cache_path}-wal")
        wal_path.unlink(missing_ok=True)
        wal_path.write_bytes(b"")
        acl_targets.clear()
        assert cache.load(fixture, "codex", stat) is not None
        assert str(wal_path) in acl_targets
    finally:
        cache.close()


def test_disable_discovery_cache_env_var_bypasses_sqlite_completely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_path = tmp_path / "disabled-cache" / "discovery-cache.sqlite3"
    monkeypatch.setenv("AGENTHUB_DISCOVERY_SNAPSHOT_DB", str(cache_path))
    monkeypatch.setenv("AGENTHUB_DISCOVERY_PUBLICATION_SCOPE", "private|http://local|w1")
    monkeypatch.setenv("AGENTHUB_DISABLE_DISCOVERY_CACHE", "1")
    discovery.reset_discovery_snapshot_cache()

    codex_file = tmp_path / ".codex" / "sessions" / "rollout-2026-12-05T10-00-00-c1.jsonl"
    codex_file.parent.mkdir(parents=True)
    codex_file.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "c1", "cwd": str(tmp_path)}}) + "\n",
        encoding="utf-8",
    )

    first = win_discovery.discover_sessions([codex_file.parent], workspace_roots=[tmp_path])
    assert [s["session_id"] for s in first] == ["c1"]
    discovery.mark_session_publications(first)
    assert not cache_path.exists()

    # With cache disabled, second poll still discovers directly without suppressing via cache
    second = win_discovery.discover_sessions([codex_file.parent], workspace_roots=[tmp_path])
    assert [s["session_id"] for s in second] == ["c1"]
    assert not cache_path.exists()


def test_native_zstandard_multi_frame_and_streaming_decompression_spawns_zero_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        {"type": "session", "id": "dsh-z1", "cwd": "E:/Work"},
        {"type": "user/message", "data": {"content": "Hello Zstd"}},
        {"type": "assistant/message", "data": {"content": "Fast native reply"}},
    ]
    known_size_blob = _zstd_compress_frames(rows, include_content_size=True)
    streaming_blob = _zstd_compress_frames(rows, include_content_size=False)

    monkeypatch.setattr(
        scanners.subprocess,
        "run",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("subprocess.run must not be called when zstandard is installed")),
    )

    for blob in (known_size_blob, streaming_blob):
        decoded = scanners.decompress_concatenated_zstd(blob).decode("utf-8")
        parsed_rows = [json.loads(line) for line in decoded.splitlines() if line.strip()]
        assert parsed_rows == rows


def test_extended_scanners_and_opencode_wal_per_session_incremental_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    ws_in = tmp_path / "ws-in"
    ws_out = tmp_path / "ws-out"
    cache_db = tmp_path / "runtime" / "discovery-cache.sqlite3"
    agy_dir = tmp_path / "agy-data"
    for d in (home, ws_in, ws_out, cache_db.parent, agy_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(discovery, "WINDOWS_ACL_REQUIRED", False)
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGENTHUB_AGY_DATA_DIR", str(agy_dir))
    monkeypatch.setenv("AGENTHUB_DISCOVERY_SNAPSHOT_DB", str(cache_db))
    monkeypatch.setenv("AGENTHUB_DISCOVERY_PUBLICATION_SCOPE", "private|http://127.0.0.1:8000|w1")
    discovery.reset_discovery_snapshot_cache()
    discovery.reset_recent_session_index()

    # 1. OpenCode SQLite WAL with 3 in-scope + 1 out-of-scope sessions
    oc_db = ws_in / ".local" / "share" / "opencode" / "opencode.db"
    oc_db.parent.mkdir(parents=True)
    oc_conn = sqlite3.connect(oc_db)
    assert str(oc_conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]).lower() == "wal"
    oc_conn.execute(
        "CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT, directory TEXT, title TEXT, summary TEXT, agent TEXT, time_created INTEGER, time_updated INTEGER)"
    )
    oc_conn.execute(
        "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, time_created INTEGER)"
    )
    for idx in range(3):
        sid = f"oc-{idx}"
        oc_conn.execute(
            "INSERT INTO session VALUES (?, NULL, ?, ?, ?, 'build', 1765000000000, 1765000000000)",
            (sid, str(ws_in), f"OC {idx}", f"Summary {idx}"),
        )
        oc_conn.execute(
            "INSERT INTO message VALUES (?, ?, 'assistant', ?, 1765000000500)",
            (f"m-{idx}", sid, f"Summary {idx}"),
        )
    oc_conn.execute(
        "INSERT INTO session VALUES ('oc-out', NULL, ?, 'Out', 'Out', 'build', 1765000000000, 1765000000000)",
        (str(ws_out),),
    )
    oc_conn.commit()
    oc_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    oc_conn.close()
    wal_writer = sqlite3.connect(oc_db)
    wal_writer.execute("PRAGMA wal_autocheckpoint=0")

    # 2. AGY multi-conversation DB + transcripts
    agy_db = agy_dir / "conversation_summaries.db"
    ac = sqlite3.connect(agy_db)
    ac.execute(
        "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, last_modified_time TEXT, workspace_uris TEXT, status TEXT)"
    )
    for idx in range(2):
        cid = f"agy-{idx}"
        ac.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, '2026-12-05T10:00:00Z', ?, 'IDLE')",
            (cid, f"AGY {idx}", f"Prev {idx}", json.dumps([ws_in.as_uri()])),
        )
        tp = agy_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
        tp.parent.mkdir(parents=True)
        tp.write_text(
            json.dumps({"type": "PLANNER_RESPONSE", "created_at": "2026-12-05T10:00:00Z", "content": f"AGY reply {idx}"}) + "\n",
            encoding="utf-8",
        )
    ac.commit()
    ac.close()

    # 3. DSH .zstd, Grok, Gemini, Qwen, Pi, CodeBuddy, WorkBuddy, plus out-of-scope Gemini
    dsh_file = home / ".dsh" / "sessions" / "p" / "dsh-0" / "session.jsonl.zstd"
    dsh_file.parent.mkdir(parents=True)
    dsh_file.write_bytes(
        _zstd_compress_frames(
            [
                {"type": "session", "id": "dsh-0", "cwd": str(ws_in)},
                {"type": "assistant/message", "data": {"content": "DSH hello"}},
            ]
        )
    )

    grok_dir = home / ".grok" / "sessions" / "proj" / "grok-0"
    grok_dir.mkdir(parents=True)
    (grok_dir / "summary.json").write_text(json.dumps({"id": "grok-0", "cwd": str(ws_in), "title": "Grok 0"}), encoding="utf-8")
    (grok_dir / "chat_history.jsonl").write_text(json.dumps({"role": "assistant", "content": "Grok reply"}) + "\n", encoding="utf-8")

    for bname, sid_prefix in (("gemini", "gem"), ("qwen", "qwen")):
        bhome = home / f".{bname}"
        bchats = bhome / "tmp" / "in-slug" / "chats"
        bchats.mkdir(parents=True)
        (bhome / "projects.json").write_text(
            json.dumps({"projects": {str(ws_in): "in-slug", str(ws_out): "out-slug"}}),
            encoding="utf-8",
        )
        (bchats / "session-0.jsonl").write_text(
            json.dumps({"sessionId": f"{sid_prefix}-0", "messages": [{"type": "assistant", "content": f"{bname} reply"}]}) + "\n",
            encoding="utf-8",
        )
    gem_out = home / ".gemini" / "tmp" / "out-slug" / "chats"
    gem_out.mkdir(parents=True)
    (gem_out / "session-out.jsonl").write_text(
        json.dumps({"sessionId": "gem-out", "messages": [{"type": "user", "content": "out"}]}) + "\n",
        encoding="utf-8",
    )

    pi_file = home / ".pi" / "agent" / "sessions" / "pi-0.jsonl"
    pi_file.parent.mkdir(parents=True)
    pi_file.write_text(
        json.dumps({"type": "session", "id": "pi-0", "cwd": str(ws_in)}) + "\n"
        + json.dumps({"type": "message", "message": {"role": "assistant", "content": "Pi reply"}}) + "\n",
        encoding="utf-8",
    )

    for bname in ("codebuddy", "workbuddy"):
        bf = home / f".{bname}" / "sessions" / f"{bname}-0.jsonl"
        bf.parent.mkdir(parents=True)
        bf.write_text(
            json.dumps({"sessionId": f"{bname}-0", "cwd": str(ws_in), "role": "assistant", "content": f"{bname} ok"}) + "\n",
            encoding="utf-8",
        )

    # Forbid ANY subprocess spawn during discovery!
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError(f"unexpected subprocess spawn: {a}")),
    )

    try:
        # Round 1: discovers all in-scope sessions across all 9 backends, 0 out-of-scope
        r1 = win_discovery.discover_sessions([home], workspace_roots=[ws_in], opencode_roots=[ws_in])
        r1_ids = {s["session_id"] for s in r1}
        assert r1_ids == {
            "oc-0",
            "oc-1",
            "oc-2",
            "agy-0",
            "agy-1",
            "dsh-0",
            "grok-0",
            "gem-0",
            "qwen-0",
            "pi-0",
            "codebuddy-0",
            "workbuddy-0",
        }
        discovery.mark_session_publications(r1)

        # Round 2: idle -> 0 sessions republished!
        r2 = win_discovery.discover_sessions([home], workspace_roots=[ws_in], opencode_roots=[ws_in])
        assert r2 == []

        # Round 3: WAL-only update on oc-0 (even message-only!) + transcript update on agy-0 -> ONLY those 2 publish!
        main_mtime_before = oc_db.stat().st_mtime_ns
        wal_writer.execute(
            "INSERT INTO message VALUES ('m-wal-new', 'oc-0', 'assistant', 'Fresh WAL reply', 1765000099000)"
        )
        wal_writer.commit()
        assert oc_db.stat().st_mtime_ns == main_mtime_before

        agy0_tp = agy_dir / "brain" / "agy-0" / ".system_generated" / "logs" / "transcript.jsonl"
        prev_st = agy0_tp.stat()
        with agy0_tp.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "PLANNER_RESPONSE", "created_at": "2026-12-05T10:05:00Z", "content": "AGY incremental"}) + "\n")
        os.utime(agy0_tp, ns=(prev_st.st_atime_ns, prev_st.st_mtime_ns + 5_000_000_000))

        r3 = win_discovery.discover_sessions([home], workspace_roots=[ws_in], opencode_roots=[ws_in])
        assert {s["session_id"] for s in r3} == {"oc-0", "agy-0"}
        by_sid = {s["session_id"]: s for s in r3}
        assert "Fresh WAL reply" in by_sid["oc-0"]["activity_summary"]
        assert "AGY incremental" in by_sid["agy-0"]["last_message"]
        discovery.mark_session_publications(r3)

        # Round 4: Expanding workspace_roots to include ws_out immediately publishes previously out-of-scope sessions!
        r4_expanded = win_discovery.discover_sessions(
            [home], workspace_roots=[ws_in, ws_out], opencode_roots=[ws_in, ws_out]
        )
        assert {s["session_id"] for s in r4_expanded} == {"oc-out", "gem-out"}
        discovery.mark_session_publications(r4_expanded)

        # Round 5: Bumping DISCOVERY_CACHE_VERSION invalidates cache & triggers republication
        monkeypatch.setattr(discovery, "DISCOVERY_CACHE_VERSION", discovery.DISCOVERY_CACHE_VERSION + 1)
        r5_version = win_discovery.discover_sessions([home], workspace_roots=[ws_in], opencode_roots=[ws_in])
        assert {s["session_id"] for s in r5_version} == r1_ids
    finally:
        wal_writer.close()


def test_worker_runtime_poller_readiness_gate_and_publish_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws_root = tmp_path / "ws"
    home = tmp_path / "home"
    cache_db = tmp_path / "rt" / "cache.sqlite3"
    for d in (ws_root, home, cache_db.parent):
        d.mkdir(parents=True)

    monkeypatch.setattr(discovery, "WINDOWS_ACL_REQUIRED", False)
    monkeypatch.setattr(runtime_module, "strict_process_supported", lambda: True)
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGENTHUB_DISCOVERY_SNAPSHOT_DB", str(cache_db))
    monkeypatch.setenv("AGENTHUB_DISCOVERY_PUBLICATION_SCOPE", "private|http://127.0.0.1:8000|w-test")
    discovery.reset_discovery_snapshot_cache()
    discovery.reset_recent_session_index()

    gem_chats = home / ".gemini" / "tmp" / "ws" / "chats"
    gem_chats.mkdir(parents=True)
    (home / ".gemini" / "projects.json").write_text(json.dumps({"projects": {str(ws_root): "ws"}}), encoding="utf-8")
    gem_file = gem_chats / "session-1.jsonl"
    gem_file.write_text(
        json.dumps({"sessionId": "gem-retry-1", "messages": [{"type": "assistant", "content": "v1"}]}) + "\n",
        encoding="utf-8",
    )

    clock = _ControlledClock()
    monkeypatch.setattr(runtime_module, "time", clock.shim())

    client = _RecordingTransportClient()
    rt = WorkerRuntime(
        client=client,
        worker_id="w-test",
        workspace_roots=[ws_root],
        session_roots=[home],
        discover_capabilities=lambda: {"gemini": True},
        discover_sessions=lambda roots: win_discovery.discover_sessions(roots, workspace_roots=[ws_root]),
        mark_sessions_published=discovery.mark_session_publications,
        heartbeat_interval_seconds=60.0,
    )
    monkeypatch.setattr(
        runtime_module,
        "provider_snapshots_from_capabilities",
        lambda caps: [{"backend": "gemini", "status": "ready"}],
    )

    try:
        # 1. Standalone run_once (poller not running) -> fg_heartbeats == 1
        rt.run_once()
        assert client.fg_heartbeats == 1
        assert [s["session_id"] for s in client.published_sessions] == ["gem-retry-1"]

        # 2. round2a: start poller (alive, 0 bg ticks yet) -> fg_heartbeats MUST still be 1!
        clock.advance(2.0)
        client.reset_counters()
        rt.start_heartbeat_poller()
        assert rt._heartbeat_poller_thread is not None and rt._heartbeat_poller_thread.is_alive()
        assert client.bg_heartbeats == 0
        rt.run_once()
        assert client.fg_heartbeats == 1
        assert client.published_sessions == []
        rt.stop_heartbeat_poller()

        # 3. round2b: poller completes 1 background heartbeat & applies settings -> fg_heartbeats == 0!
        orig_hb = rt.heartbeat_once

        def signaled_hb() -> dict[str, bool]:
            res = orig_hb()
            if threading.current_thread().name == "agenthub-heartbeat-poller":
                client.bg_tick_event.set()
            return res

        rt.heartbeat_once = signaled_hb  # type: ignore[method-assign]
        try:
            client.bg_tick_event.clear()
            rt.job_poll_interval_seconds = 5.0
            rt.heartbeat_interval_seconds = 0.05
            rt.start_heartbeat_poller()
            assert client.bg_tick_event.wait(timeout=5.0)
            rt.heartbeat_interval_seconds = 60.0
            time.sleep(0.06)
            assert rt.job_poll_interval_seconds == 2.25

            client.reset_counters()
            rt.run_once()
            assert client.fg_heartbeats == 0

            # If poller heartbeat goes stale (> max(60 * 2.5, 60) == 150s), foreground resumes!
            clock.advance(160.0)
            client.reset_counters()
            rt.run_once()
            assert client.fg_heartbeats == 1
        finally:
            rt.heartbeat_once = orig_hb  # type: ignore[method-assign]
            rt.stop_heartbeat_poller()

        # 4. Retry on publish_sessions failure AND retry on publish_timeline failure
        st = gem_file.stat()
        gem_file.write_text(
            json.dumps({"sessionId": "gem-retry-1", "messages": [{"type": "assistant", "content": "v2"}]}) + "\n",
            encoding="utf-8",
        )
        os.utime(gem_file, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000_000))

        client.reset_counters()
        client.fail_publish_sessions_once = RuntimeError("502 bad gateway")
        with pytest.raises(RuntimeError, match="502 bad gateway"):
            rt.run_once()

        # Next tick retries session publish; now fail timeline publish -> still not marked complete!
        client.reset_counters()
        client.fail_publish_timeline_for.add("gem-retry-1")
        rt.run_once()
        assert [s["session_id"] for s in client.published_sessions] == ["gem-retry-1"]
        assert client.published_timelines == []

        # Recovery tick succeeds for both session and timeline -> finally marked complete!
        client.reset_counters()
        rt.run_once()
        assert [s["session_id"] for s in client.published_sessions] == ["gem-retry-1"]
        assert [sid for sid, _items, _rep in client.published_timelines] == ["gem-retry-1"]

        # Subsequent idle tick publishes 0
        client.reset_counters()
        rt.run_once()
        assert client.published_sessions == []
        assert client.published_timelines == []
    finally:
        rt.shutdown(wait=True)


def test_provider_split_ttl_and_login_logout_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _ControlledClock()
    monkeypatch.setattr(providers, "time", clock.shim())
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    codex_home = tmp_path / ".codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    codex_home.mkdir(parents=True)
    auth_file = codex_home / "auth.json"
    auth_file.write_text('{"token":"t1"}', encoding="utf-8")

    monkeypatch.setattr(providers.shutil, "which", lambda exe: f"C:/bin/{exe}.exe")
    spawned_cmds: list[list[str]] = []
    auth_state = ["Logged in"]

    def fake_run(args: list[str], *_rest: Any, **_kw: Any) -> subprocess.CompletedProcess[str]:
        spawned_cmds.append(list(args))
        if args[:2] == ["codex", "--version"]:
            return subprocess.CompletedProcess(args, 0, stdout="codex 1.0.0", stderr="")
        if args[:3] == ["codex", "features", "list"]:
            return subprocess.CompletedProcess(args, 0, stdout="goals stable true\n", stderr="")
        if args[:3] == ["codex", "login", "status"]:
            return subprocess.CompletedProcess(args, 0, stdout=auth_state[0], stderr="")
        if args[:3] == ["codex", "debug", "models"]:
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"models": ["gpt-5.4"]}), stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(providers.subprocess, "run", fake_run)

    prov = AgentProvider(backend="codex", executable="codex")
    monkeypatch.setitem(providers.PROVIDERS, "codex", prov)

    # t=0s cold probe: runs static (--version, features list) + dynamic (login status, debug models)
    diag0 = prov.get_diagnostic()
    assert diag0["auth_status"] == "ready"
    assert ["codex", "--version"] in spawned_cmds
    assert ["codex", "login", "status"] in spawned_cmds

    # t=+35s & t=+599s (< 600s): 0 subprocess spawns!
    spawned_cmds.clear()
    clock.advance(35.0)
    assert prov.get_diagnostic()["auth_status"] == "ready"
    clock.advance(564.0)
    assert prov.get_diagnostic()["auth_status"] == "ready"
    assert spawned_cmds == []

    # t=+601s (600s <= elapsed < 1800s): ONLY dynamic auth/models refresh; 0 --version / features spawns!
    auth_state[0] = "Not logged in"
    clock.advance(2.0)
    diag601 = prov.get_diagnostic()
    assert diag601["auth_status"] == "auth_required"
    assert ["codex", "login", "status"] in spawned_cmds
    assert ["codex", "debug", "models"] in spawned_cmds
    assert ["codex", "--version"] not in spawned_cmds
    assert ["codex", "features", "list"] not in spawned_cmds

    # Auth file mtime/size change within 600s -> immediate refresh!
    spawned_cmds.clear()
    auth_state[0] = "Logged in"
    st = auth_file.stat()
    auth_file.write_text('{"token":"refreshed-token"}', encoding="utf-8")
    os.utime(auth_file, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    clock.advance(5.0)
    assert prov.get_diagnostic()["auth_status"] == "ready"
    assert ["codex", "login", "status"] in spawned_cmds
    assert ["codex", "--version"] not in spawned_cmds

    # t > 1800s: static --version & features list ALSO expire and re-probe!
    spawned_cmds.clear()
    clock.advance(1805.0)
    assert prov.get_diagnostic()["auth_status"] == "ready"
    assert ["codex", "--version"] in spawned_cmds
    assert ["codex", "features", "list"] in spawned_cmds
    assert ["codex", "login", "status"] in spawned_cmds

    # provider_logout job through WorkerRuntime -> immediate invalidation (both static & auth)
    spawned_cmds.clear()
    auth_state[0] = "Not logged in"
    monkeypatch.setattr(runtime_module, "execute_job", lambda *a, **kw: "logged out")
    client = _RecordingTransportClient()
    client.jobs.append({"job_id": "job-logout", "kind": "provider_logout", "backend": "codex", "payload": {}})
    rt = WorkerRuntime(
        client=client,
        worker_id="w-test",
        workspace_roots=[tmp_path],
        discover_capabilities=lambda: {"codex": True},
        discover_sessions=lambda _roots: [],
    )
    try:
        rt._drain_jobs()
        assert client.completed_jobs == [("job-logout", "logged out")]
        diag_after_logout = prov.get_diagnostic()
        assert diag_after_logout["auth_status"] == "auth_required"
        assert ["codex", "--version"] in spawned_cmds
        assert ["codex", "login", "status"] in spawned_cmds
    finally:
        rt.shutdown(wait=True)

    # Explicit invalidate_provider_diagnostics_cache() helper also clears immediately
    spawned_cmds.clear()
    invalidate_provider_diagnostics_cache("codex")
    prov.get_diagnostic()
    assert ["codex", "--version"] in spawned_cmds


def test_extended_scanner_stale_running_status_reconciliation_and_corrupt_db_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)

    class ControlledDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return current.astimezone(tz) if tz is not None else current.replace(tzinfo=None)

    monkeypatch.setattr(discovery, "WINDOWS_ACL_REQUIRED", False)
    monkeypatch.setattr(discovery, "datetime", ControlledDatetime)
    cache_db = tmp_path / "rt" / "cache.sqlite3"
    agy_dir = tmp_path / "agy-data"
    ws_root = tmp_path / "ws"
    for d in (cache_db.parent, agy_dir, ws_root):
        d.mkdir(parents=True)

    # Pre-seed corrupt bytes in cache_db to verify automatic recovery
    cache_db.write_bytes(b"CORRUPT_HEADER_BYTES_NOT_SQLITE")

    monkeypatch.setenv("AGENTHUB_AGY_DATA_DIR", str(agy_dir))
    monkeypatch.setenv("AGENTHUB_DISCOVERY_SNAPSHOT_DB", str(cache_db))
    monkeypatch.setenv("AGENTHUB_DISCOVERY_PUBLICATION_SCOPE", "private|http://127.0.0.1:8000|w1")
    monkeypatch.setenv("AGENTHUB_DISCOVERY_RUNNING_STALE_SECONDS", "60")
    discovery._snapshot_cache = None
    scanners._clear_extended_scanner_caches()

    agy_db = agy_dir / "conversation_summaries.db"
    conn = sqlite3.connect(agy_db)
    conn.execute(
        "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, last_modified_time TEXT, workspace_uris TEXT, status TEXT)"
    )
    conn.execute(
        "INSERT INTO conversation_summaries VALUES ('agy-run-1', 'Running AGY', 'Working', '2026-12-05T09:59:30Z', ?, 'CASCADE_RUN_STATUS_RUNNING')",
        (json.dumps([ws_root.as_uri()]),),
    )
    conn.commit()
    conn.close()
    initial_epoch = (current - timedelta(seconds=30)).timestamp()
    os.utime(agy_db, (initial_epoch, initial_epoch))

    # Initial poll recovers corrupt cache DB and publishes running AGY session
    first = win_discovery.discover_sessions([ws_root], workspace_roots=[ws_root])
    assert len(first) == 1
    assert first[0]["session_id"] == "agy-run-1"
    assert first[0]["status"] == "running"
    discovery.mark_session_publications(first)

    # While still fresh (+10s < 60s), unchanged running session is not republished
    current = current + timedelta(seconds=10)
    assert win_discovery.discover_sessions([ws_root], workspace_roots=[ws_root]) == []

    # Once stale (+120s > 60s), running status reconciles to needs_reply and republishes once, then settles!
    current = current + timedelta(seconds=120)
    reconciled = win_discovery.discover_sessions([ws_root], workspace_roots=[ws_root])
    assert len(reconciled) == 1
    assert reconciled[0]["session_id"] == "agy-run-1"
    assert reconciled[0]["status"] != "running"
    discovery.mark_session_publications(reconciled)

    current = current + timedelta(seconds=10)
    assert win_discovery.discover_sessions([ws_root], workspace_roots=[ws_root]) == []


def test_posix_chmod_permission_error_fails_closed_with_uncached_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(discovery, "_is_windows", lambda: False)

    ws_root = tmp_path / "ws"
    codex_root = tmp_path / ".codex" / "sessions"
    cache_root = tmp_path / "posix-rt-perm"
    ws_root.mkdir(parents=True)
    codex_root.mkdir(parents=True)

    fixture = codex_root / "rollout-2026-12-06T12-00-00-posix-ses-1.jsonl"
    fixture.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "posix-ses-1", "cwd": str(ws_root)}}) + "\n"
        + json.dumps(
            {
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "POSIX_SECRET_PROMPT_ALPHA"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    cache_db = cache_root / "discovery-cache.sqlite3"
    # Pre-seed unprotected residual artifacts to verify fail-closed unlinks them too
    cache_root.mkdir(parents=True, exist_ok=True)
    cache_db.write_bytes(b"residual-unprotected-bytes")
    Path(f"{cache_db}-wal").write_bytes(b"residual-wal")
    Path(f"{cache_db}-shm").write_bytes(b"residual-shm")

    def deny_chmod(_path: str | os.PathLike[str], _mode: int) -> None:
        raise PermissionError("Operation not permitted")

    monkeypatch.setattr(discovery.os, "chmod", deny_chmod)
    monkeypatch.setenv("AGENTHUB_DISCOVERY_SNAPSHOT_DB", str(cache_db))
    monkeypatch.setenv("AGENTHUB_DISCOVERY_PUBLICATION_SCOPE", "private|http://127.0.0.1:8000|w-posix-1")
    monkeypatch.setenv("AGENTHUB_AGY_DATA_DIR", str(tmp_path / "empty-agy"))
    monkeypatch.setenv("AGENTHUB_OPENCODE_DATA_DIR", str(tmp_path / "empty-oc"))
    discovery._snapshot_cache = None
    discovery.reset_recent_session_index()
    scanners._clear_extended_scanner_caches()

    assert discovery._SnapshotCache._chmod_private(cache_db, 0o600) is False

    sessions = win_discovery.discover_sessions([codex_root], workspace_roots=[ws_root])
    matched = [s for s in sessions if s["session_id"] == "posix-ses-1"]
    assert len(matched) == 1

    cache = discovery._get_snapshot_cache()
    st = fixture.stat()
    snap = discovery._parse_codex_jsonl_uncached(fixture, st)
    cache.store(fixture, "codex", st, snap)
    assert cache.load(fixture, "codex", st) is None
    assert cache._secure_cache_files() is False
    assert cache._acl_secured_paths == set()
    assert len(cache._slots) == 0

    for candidate in (cache_db, Path(f"{cache_db}-wal"), Path(f"{cache_db}-shm")):
        assert not candidate.exists(), f"unprotected cache file left on disk: {candidate}"


def test_posix_permissive_mode_bits_after_chmod_fails_closed_with_zero_private_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(discovery, "_is_windows", lambda: False)
    # Simulate a filesystem where os.chmod returns without raising OSError,
    # yet stat() still reports group/other read bits (e.g. 0o644 / 0o755).
    monkeypatch.setattr(discovery.os, "chmod", lambda _path, _mode: None)

    ws_root = tmp_path / "ws"
    codex_root = tmp_path / ".codex" / "sessions"
    ws_root.mkdir(parents=True)
    codex_root.mkdir(parents=True)

    fixture = codex_root / "rollout-2026-12-06T12-05-00-posix-ses-2.jsonl"
    fixture.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "posix-ses-2", "cwd": str(ws_root)}}) + "\n"
        + json.dumps(
            {
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "POSIX_SECRET_PROMPT_BETA"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    cache_root_all = tmp_path / "posix-permissive-all"
    cache_db_all = cache_root_all / "discovery-cache.sqlite3"
    cache_root_wal = tmp_path / "posix-permissive-wal"
    cache_db_wal = cache_root_wal / "discovery-cache.sqlite3"
    probe_file = tmp_path / "probe-644.txt"
    probe_file.write_text("probe", encoding="utf-8")

    orig_path_stat = Path.stat

    def _with_mode(st: os.stat_result, mode_bits: int) -> os.stat_result:
        seq = list(st)
        seq[0] = (int(st.st_mode) & ~0o777) | mode_bits
        return os.stat_result(seq)

    def simulated_posix_stat(self: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        st = orig_path_stat(self, *args, **kwargs)
        p_str = str(self)
        if self == probe_file:
            return _with_mode(st, 0o644)
        if p_str.startswith(str(cache_root_all)):
            return _with_mode(st, 0o755 if self == cache_root_all else 0o644)
        if p_str.startswith(str(cache_root_wal)):
            if self == cache_root_wal:
                return _with_mode(st, 0o700)
            if p_str.endswith("-wal"):
                return _with_mode(st, 0o644)
            return _with_mode(st, 0o600)
        return st

    monkeypatch.setattr(Path, "stat", simulated_posix_stat)

    assert discovery._SnapshotCache._chmod_private(probe_file, 0o600) is False

    # Case A: Parent/DB report 0o755 / 0o644 -> discovery falls back uncached and writes 0 bytes
    monkeypatch.setenv("AGENTHUB_DISCOVERY_SNAPSHOT_DB", str(cache_db_all))
    monkeypatch.setenv("AGENTHUB_DISCOVERY_PUBLICATION_SCOPE", "private|http://127.0.0.1:8000|w-posix-2")
    monkeypatch.setenv("AGENTHUB_AGY_DATA_DIR", str(tmp_path / "empty-agy"))
    monkeypatch.setenv("AGENTHUB_OPENCODE_DATA_DIR", str(tmp_path / "empty-oc"))
    discovery._snapshot_cache = None
    discovery.reset_recent_session_index()
    scanners._clear_extended_scanner_caches()

    sessions = win_discovery.discover_sessions([codex_root], workspace_roots=[ws_root])
    assert [s["session_id"] for s in sessions if s["session_id"] == "posix-ses-2"] == ["posix-ses-2"]

    cache_all = discovery._get_snapshot_cache()
    st_fix = fixture.stat()
    snap = discovery._parse_codex_jsonl_uncached(fixture, st_fix)
    cache_all.store(fixture, "codex", st_fix, snap)
    assert cache_all.load(fixture, "codex", st_fix) is None
    assert cache_all._secure_cache_files() is False
    assert cache_all._acl_secured_paths == set()
    assert len(cache_all._slots) == 0
    for candidate in (cache_db_all, Path(f"{cache_db_all}-wal"), Path(f"{cache_db_all}-shm")):
        assert not candidate.exists()

    # Case B: Parent (0o700) & DB (0o600) pass open, but -wal sidecar has 0o644 -> immediately closed & unlinked!
    cache_wal = discovery._SnapshotCache(cache_db_wal)
    cache_wal.store(fixture, "codex", st_fix, snap)
    assert cache_wal.load(fixture, "codex", st_fix) is None
    assert len(cache_wal._slots) == 0
    for candidate in (cache_db_wal, Path(f"{cache_db_wal}-wal"), Path(f"{cache_db_wal}-shm")):
        assert not candidate.exists(), f"unprotected WAL/DB file left on disk: {candidate}"


