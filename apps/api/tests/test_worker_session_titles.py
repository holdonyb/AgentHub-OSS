from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agenthub_worker import discovery, session_titles
from conftest import auth_headers, bootstrap_owner, create_worker, login


@pytest.fixture(autouse=True)
def isolated_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENTHUB_DISCOVERY_SNAPSHOT_DB", str(tmp_path / "cache" / "snapshots.sqlite3"))
    monkeypatch.setenv("AGENTHUB_DISCOVERY_PUBLICATION_SCOPE", "title-fixture")
    # ACL behavior has its own discovery tests; these fixtures exercise naming.
    monkeypatch.setattr(discovery, "WINDOWS_ACL_REQUIRED", False)
    discovery.reset_discovery_snapshot_cache()
    session_titles.reset_session_title_cache()
    yield
    discovery.reset_discovery_snapshot_cache()
    session_titles.reset_session_title_cache()


def codex_log(root: Path, session_id: str = "named-codex") -> Path:
    path = root / "sessions" / "2026" / "10" / f"rollout-2026-10-19T03-00-00-{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": session_id, "cwd": "E:/Synthetic"}}) + "\n"
        + json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "First command is not the saved name"}}) + "\n",
        encoding="utf-8",
    )
    return path


def write_codex_index(root: Path, *entries: dict) -> None:
    (root / "session_index.jsonl").write_text(
        "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8"
    )


def claude_log(root: Path, *records: dict) -> Path:
    path = root / "projects" / "E--Synthetic" / "named-claude.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"type": "user", "sessionId": "named-claude", "cwd": "E:/Synthetic", "message": {"role": "user", "content": "First command is not the saved name"}}, *records]
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    return path


def test_codex_uses_saved_index_name_and_latest_rename(tmp_path: Path) -> None:
    root = tmp_path / "custom-codex-home"
    path = codex_log(root)
    write_codex_index(root,
        {"id": "named-codex", "thread_name": "旧名称", "updated_at": "2026-10-18T10:00:00Z"},
        {"id": "other-session", "thread_name": "另一个会话"},
        {"id": "named-codex", "thread_name": "原工具已有的名称", "updated_at": "2026-10-19T10:00:00Z"},
    )
    snapshot = discovery.parse_codex_jsonl(path)
    assert snapshot.title == snapshot.display_title == "原工具已有的名称"
    assert snapshot.last_message == "First command is not the saved name"


def test_codex_database_name_wins_over_prompt_title_and_old_index(tmp_path: Path) -> None:
    root = tmp_path / ".codex"
    path = codex_log(root)
    write_codex_index(root, {"id": "named-codex", "thread_name": "Old index name"})
    db = root / "state_5.sqlite"
    with sqlite3.connect(db) as connection:
        connection.execute("create table threads(id text primary key, name text, title text)")
        connection.execute("insert into threads values(?, ?, ?)", ("named-codex", "Desktop saved name", "First command is not the saved name"))
    before = db.read_bytes()
    assert discovery.parse_codex_jsonl(path).title == "Desktop saved name"
    assert db.read_bytes() == before


def test_codex_legacy_database_title_without_name_column(tmp_path: Path) -> None:
    root = tmp_path / ".codex"
    path = codex_log(root)
    with sqlite3.connect(root / "state_5.sqlite") as connection:
        connection.execute("create table threads(id text primary key, title text)")
        connection.execute("insert into threads values(?, ?)", ("named-codex", "Legacy native title"))
    assert discovery.parse_codex_jsonl(path).title == "Legacy native title"


def test_codex_sidecar_rename_invalidates_cached_snapshot_and_publication(tmp_path: Path) -> None:
    root = tmp_path / ".codex"
    path = codex_log(root)
    write_codex_index(root, {"id": "named-codex", "thread_name": "Before"})
    original_stat = path.stat()
    payload = discovery.parse_codex_jsonl(path).model_dump(mode="json")
    discovery.attach_session_publication_marker(payload, "codex", path)
    discovery.mark_session_publications([payload])
    assert not discovery.session_file_needs_publication("codex", path)
    write_codex_index(root, {"id": "named-codex", "thread_name": "After rename"})
    assert (path.stat().st_size, path.stat().st_mtime_ns) == (original_stat.st_size, original_stat.st_mtime_ns)
    assert discovery.session_file_needs_publication("codex", path)
    assert discovery.parse_codex_jsonl(path).title == "After rename"


def test_unrelated_codex_database_write_does_not_republish_every_session(tmp_path: Path) -> None:
    root = tmp_path / ".codex"
    path = codex_log(root)
    db = root / "state_5.sqlite"
    with sqlite3.connect(db) as connection:
        connection.execute("create table threads(id text primary key, name text, title text)")
        connection.execute("insert into threads values(?, ?, ?)", ("named-codex", "Stable name", "Initial"))
    marker = discovery.session_publication_marker("codex", path)
    with sqlite3.connect(db) as connection:
        connection.execute("insert into threads values(?, ?, ?)", ("unrelated", "Other session", "Other"))
    assert discovery.session_publication_marker("codex", path) == marker


def test_codex_wal_only_rename_is_visible(tmp_path: Path) -> None:
    root = tmp_path / ".codex"
    path = codex_log(root)
    with sqlite3.connect(root / "state_5.sqlite") as connection:
        connection.execute("pragma journal_mode=wal")
        connection.execute("pragma wal_autocheckpoint=0")
        connection.execute("create table threads(id text primary key, name text, title text)")
        connection.execute("insert into threads values(?, ?, ?)", ("named-codex", "Before", "Initial"))
        connection.commit()
        assert discovery.parse_codex_jsonl(path).title == "Before"
        connection.execute("update threads set name=? where id=?", ("Renamed through WAL", "named-codex"))
        connection.commit()
        assert discovery.parse_codex_jsonl(path).title == "Renamed through WAL"


def test_codex_missing_or_broken_metadata_keeps_transcript_fallback(tmp_path: Path) -> None:
    root = tmp_path / ".codex"
    path = codex_log(root)
    (root / "session_index.jsonl").write_text('not json\n{"id":\n', encoding="utf-8")
    (root / "state_5.sqlite").write_bytes(b"not a database")
    assert discovery.parse_codex_jsonl(path).title == "First command is not the saved name"


def test_codex_names_are_scoped_to_the_rollout_home(tmp_path: Path) -> None:
    first = tmp_path / "first-home"
    second = tmp_path / "second-home"
    first_log, second_log = codex_log(first), codex_log(second)
    write_codex_index(first, {"id": "named-codex", "thread_name": "First home name"})
    write_codex_index(second, {"id": "named-codex", "thread_name": "Second home name"})
    assert discovery.parse_codex_jsonl(first_log).title == "First home name"
    assert discovery.parse_codex_jsonl(second_log).title == "Second home name"


def test_claude_uses_ai_title_instead_of_first_message(tmp_path: Path) -> None:
    path = claude_log(tmp_path / ".claude", {"type": "ai-title", "sessionId": "named-claude", "aiTitle": "Claude 原有名称"})
    assert discovery.parse_claude_jsonl(path).title == "Claude 原有名称"


def test_claude_custom_title_wins_over_newer_ai_title_and_summary(tmp_path: Path) -> None:
    path = claude_log(tmp_path / ".claude",
        {"type": "custom-title", "sessionId": "named-claude", "customTitle": "自己在 Claude 改过的名字"},
        {"type": "ai-title", "sessionId": "named-claude", "aiTitle": "New automatic title"},
        {"type": "summary", "summary": "Compaction summary"},
    )
    assert discovery.parse_claude_jsonl(path).title == "自己在 Claude 改过的名字"


def test_claude_foreign_title_does_not_change_session_identity(tmp_path: Path) -> None:
    path = claude_log(tmp_path / ".claude",
        {"type": "ai-title", "sessionId": "named-claude", "aiTitle": "Own title"},
        {"type": "custom-title", "sessionId": "foreign-session", "customTitle": "Foreign title"},
    )
    snapshot = discovery.parse_claude_jsonl(path)
    assert snapshot.session_id == "named-claude"
    assert snapshot.title == "Own title"


def test_claude_index_rename_invalidates_cached_title_without_log_change(tmp_path: Path) -> None:
    path = claude_log(tmp_path / ".claude")
    index = path.parent / "sessions-index.json"
    index.write_text(json.dumps({"entries": [{"sessionId": "named-claude", "summary": "Index name", "firstPrompt": "Must not become the title"}]}), encoding="utf-8")
    assert discovery.parse_claude_jsonl(path).title == "Index name"
    original = path.stat()
    before_marker = discovery.session_publication_marker("claude", path)
    index.write_text(json.dumps({"entries": [{"sessionId": "named-claude", "customTitle": "Renamed index name"}]}), encoding="utf-8")
    assert discovery.parse_claude_jsonl(path).title == "Renamed index name"
    assert discovery.session_publication_marker("claude", path) != before_marker
    assert (path.stat().st_size, path.stat().st_mtime_ns) == (original.st_size, original.st_mtime_ns)


def test_claude_index_custom_name_wins_over_log_ai_title(tmp_path: Path) -> None:
    path = claude_log(tmp_path / ".claude", {"type": "ai-title", "sessionId": "named-claude", "aiTitle": "Generated title"})
    (path.parent / "sessions-index.json").write_text(json.dumps({"entries": [{"sessionId": "named-claude", "customTitle": "Saved custom name"}]}), encoding="utf-8")
    assert discovery.parse_claude_jsonl(path).title == "Saved custom name"


def test_claude_legacy_summary_still_works(tmp_path: Path) -> None:
    path = claude_log(tmp_path / ".claude", {"type": "summary", "summary": "Legacy Claude title"})
    assert discovery.parse_claude_jsonl(path).title == "Legacy Claude title"


def test_codex_explicit_log_name_beats_legacy_prompt_column(tmp_path: Path) -> None:
    root = tmp_path / ".codex"
    path = codex_log(root)
    content = path.read_text(encoding="utf-8")
    path.write_text(content.replace('"cwd": "E:/Synthetic"', '"cwd": "E:/Synthetic", "title": "Native log name"'), encoding="utf-8")
    with sqlite3.connect(root / "state_5.sqlite") as connection:
        connection.execute("create table threads(id text primary key, title text)")
        connection.execute("insert into threads values(?, ?)", ("named-codex", "First command"))
    assert discovery.parse_codex_jsonl(path).title == "Native log name"


def test_real_names_with_hex_words_are_not_mistaken_for_ids(tmp_path: Path) -> None:
    root = tmp_path / ".codex"
    path = codex_log(root)
    write_codex_index(root, {"id": "named-codex", "thread_name": "deadbeef feed cafe"})
    assert discovery.parse_codex_jsonl(path).title == "deadbeef feed cafe"


@pytest.mark.parametrize("name", ["原工具的名称", "Database refresh", "deadbeef feed cafe"])
def test_native_name_survives_api_list_detail_rename_and_custom_override(client: TestClient, tmp_path: Path, name: str) -> None:
    bootstrap_owner(client)
    create_worker(client)
    headers = auth_headers(login(client))
    root = tmp_path / ".codex"
    path = codex_log(root)
    write_codex_index(root, {"id": "named-codex", "thread_name": name})

    def publish():
        payload = discovery.parse_codex_jsonl(path).model_dump(mode="json")
        payload.update(worker_id="win-main", workspace_root="E:/work", project_name="work")
        response = client.post("/api/sessions", json=payload, headers=headers)
        assert response.status_code == 200, response.text
        return response.json()["session"]

    def visible_titles():
        listing = client.get("/api/sessions", headers=headers)
        detail = client.get("/api/sessions/named-codex", headers=headers)
        assert listing.status_code == detail.status_code == 200
        return listing.json()["items"][0]["display_title"], detail.json()["session"]["display_title"]

    assert publish()["display_title"] == name
    assert visible_titles() == (name, name)
    write_codex_index(root, {"id": "named-codex", "thread_name": "Renamed in source"})
    assert publish()["display_title"] == "Renamed in source"
    assert visible_titles() == ("Renamed in source", "Renamed in source")
    response = client.post("/api/sessions/named-codex/rename", json={"custom_title": "我在 AgentHub 手动改的名字"}, headers=headers)
    assert response.status_code == 200
    write_codex_index(root, {"id": "named-codex", "thread_name": "Another source rename"})
    assert publish()["display_title"] == "我在 AgentHub 手动改的名字"
    assert visible_titles() == ("我在 AgentHub 手动改的名字", "我在 AgentHub 手动改的名字")


def test_codex_10k_threads_wal_churn_80_session_lookups_under_50ms_and_wal_rename_instant(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / ".codex"
    sessions_dir = root / "sessions" / "2026" / "12" / "07"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    # Seed `session_index.jsonl` with 2,000 entries and spy on `_codex_index` parses
    index_entries = [
        {"id": f"sid-{i:05d}", "thread_name": f"Index title {i}", "updated_at": "2026-12-07T00:00:00Z"}
        for i in range(2000)
    ]
    write_codex_index(root, *index_entries)

    index_parse_count = 0
    real_codex_index = session_titles._codex_index

    def counting_codex_index(path: Path) -> dict[str, str]:
        nonlocal index_parse_count
        index_parse_count += 1
        return real_codex_index(path)

    monkeypatch.setattr(session_titles, "_codex_index", counting_codex_index)

    # Seed `state_5.sqlite` in WAL mode (`wal_autocheckpoint=0`) with 10,000 `threads` rows
    db_path = root / "state_5.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, name TEXT, title TEXT, cwd TEXT)")
        rows = []
        for i in range(10_000):
            sid = f"sid-{i:05d}"
            # Mix of `name` set, `name` empty (falls back to index or legacy title), and UUID noise
            if i % 3 == 0:
                name_val = f"DB Name {i}"
            elif i % 3 == 1:
                name_val = "019b1234-5678-7abc-8def-0123456789ab"
            else:
                name_val = None
            rows.append((sid, name_val, f"Original prompt {i}", "E:/Synthetic"))
        conn.executemany("INSERT INTO threads VALUES (?, ?, ?, ?)", rows)
        conn.commit()

        active_targets = [
            (f"sid-{idx * 100:05d}", sessions_dir / f"rollout-2026-12-07T01-00-00-sid-{idx * 100:05d}.jsonl")
            for idx in range(80)
        ]

        # Initial warmup/prime pass across all 80 active sessions
        initial_results = {
            sid: session_titles.native_session_title(rollout_path, "codex", sid)
            for sid, rollout_path in active_targets
        }
        assert initial_results["sid-00000"] == ("DB Name 0", "codex_db_name")
        # sid-00100: i=100 -> 100 % 3 == 1 (UUID in `name`), 100 < 2000 -> falls back to `session_index.jsonl`
        assert initial_results["sid-00100"] == ("Index title 100", "codex_session_index")
        # sid-02200: i=2200 -> 2200 % 3 == 1 (UUID in `name`), >= 2000 (not in index) -> falls back to `codex_db_title`
        assert initial_results["sid-02200"] == ("Original prompt 2200", "codex_db_title")
        assert index_parse_count == 1

        # Simulate WAL churn (`codex.exe` writing unrelated activity to `state_5.sqlite-wal`)
        conn.execute(
            "INSERT INTO threads VALUES (?, ?, ?, ?)",
            ("sid-churn-1", "Churn session", "Churn prompt", "E:/Synthetic"),
        )
        conn.commit()

        t0 = time.perf_counter()
        churn_results = {
            sid: session_titles.native_session_title(rollout_path, "codex", sid)
            for sid, rollout_path in active_targets
        }
        churn_elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert churn_results == initial_results
        assert churn_elapsed_ms < 50.0, f"Expected 80-session lookup on 10k-row WAL churn < 50ms, got {churn_elapsed_ms:.2f}ms"
        # `state_5.sqlite-wal` writes MUST NOT re-parse `session_index.jsonl`
        assert index_parse_count == 1

        # Perform a WAL-only rename on `sid-00100` and verify instantaneous visibility + `< 50 ms` pass
        conn.execute("UPDATE threads SET name = ? WHERE id = ?", ("Instant WAL Rename 100", "sid-00100"))
        conn.commit()

        t1 = time.perf_counter()
        renamed_results = {
            sid: session_titles.native_session_title(rollout_path, "codex", sid)
            for sid, rollout_path in active_targets
        }
        rename_elapsed_ms = (time.perf_counter() - t1) * 1000.0
        assert renamed_results["sid-00100"] == ("Instant WAL Rename 100", "codex_db_name")
        assert rename_elapsed_ms < 50.0, f"Expected 80-session lookup after WAL rename < 50ms, got {rename_elapsed_ms:.2f}ms"
        assert index_parse_count == 1
    finally:
        conn.close()


def test_codex_highest_state_db_and_36_char_non_uuid_title_preserved(tmp_path: Path) -> None:
    # 36-char non-UUID title (even with `-` at index 8!) must NOT be stripped, while real UUIDs are stripped
    assert session_titles.native_title_text("019b1234-5678-7abc-8def-0123456789ab", "other") == ""
    non_uuid_36 = "12345678-real-title-with-36-chars!!!"
    assert len(non_uuid_36) == 36 and non_uuid_36[8] == "-"
    assert session_titles.native_title_text(non_uuid_36, "other") == non_uuid_36

    root = tmp_path / ".codex"
    path = codex_log(root)
    with sqlite3.connect(root / "state_5.sqlite") as c5:
        c5.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, name TEXT, title TEXT)")
        c5.execute("INSERT INTO threads VALUES (?, ?, ?)", ("named-codex", "From state_5", "Initial"))
    assert discovery.parse_codex_jsonl(path).title == "From state_5"

    with sqlite3.connect(root / "state_12.sqlite") as c12:
        c12.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, name TEXT, title TEXT)")
        c12.execute("INSERT INTO threads VALUES (?, ?, ?)", ("named-codex", "From state_12", "Initial"))
    assert discovery.parse_codex_jsonl(path).title == "From state_12"
