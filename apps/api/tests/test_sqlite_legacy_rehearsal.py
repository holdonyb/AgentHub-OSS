"""Synthetic rows in the exact inspected legacy DDL; never a production copy."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sqlite3
import tarfile

import pytest

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location("sqlite_legacy_rehearsal", ROOT / "scripts/sqlite_legacy_rehearsal.py")
rehearsal = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rehearsal)


def _insert(connection, table, **values):
    for _, name, kind, required, default, _ in connection.execute("PRAGMA table_info(" + rehearsal.quote(table) + ")"):
        if name in values or not required:
            continue
        if default is not None:
            values[name] = connection.execute("SELECT " + default).fetchone()[0]
        elif kind.upper() in {"INTEGER", "BOOLEAN"}:
            values[name] = 1
        elif kind.upper() == "DATETIME":
            values[name] = "2026-10-18 00:00:00.000000"
        elif name.endswith("_json"):
            values[name] = "{}"
        else:
            values[name] = "synthetic"
    columns = ",".join(rehearsal.quote(name) for name in values)
    connection.execute(f"INSERT INTO {rehearsal.quote(table)} ({columns}) VALUES ({','.join('?' for _ in values)})", tuple(values.values()))


@pytest.fixture
def legacy_snapshot(tmp_path):
    path = tmp_path / "synthetic-snapshot.db"
    manifest = json.loads(rehearsal.MANIFEST.read_text(encoding="utf-8"))
    with sqlite3.connect(path) as connection:
        for item in sorted(manifest["schema"], key=lambda item: item["type"] != "table"):
            connection.execute(item["sql"])
        _insert(connection, "users", id="synthetic-owner", email="synthetic@example.invalid", role="owner", is_active=1)
        _insert(connection, "spaces", space_id="synthetic-space", slug="synthetic-space", mode="private", created_by="synthetic-owner")
        _insert(connection, "space_memberships", id="synthetic-member", space_id="synthetic-space", user_id="synthetic-owner", role="owner")
        _insert(connection, "workers", id="synthetic-worker-row", worker_id="synthetic-worker", space_id="synthetic-space",
                workspace_roots_json='["/synthetic"]', reachable_backends_json="[]", capabilities_json="{}")
        _insert(connection, "agent_sessions", id="synthetic-session-row", session_id="synthetic-session", space_id="synthetic-space",
                worker_id="synthetic-worker", workspace_root="/synthetic", backend="codex", status="ready")
        _insert(connection, "agent_timeline", id="synthetic-timeline", session_id="synthetic-session", space_id="synthetic-space",
                text="synthetic-private-body-never-exported", seq=1)
        _insert(connection, "events", id="synthetic-event-row", event_id="synthetic-event", space_id="synthetic-space",
                payload_json='{"message":"synthetic-private-body-never-exported"}')
    return path


def test_exact_legacy_snapshot_rehearses_twice_preserves_rows_and_restores(legacy_snapshot, tmp_path):
    original_hash = rehearsal.sha256(legacy_snapshot)
    report = rehearsal.rehearse(legacy_snapshot, original_hash, tmp_path / "rehearsal")
    assert report["status"] == "schema_rehearsal_passed_pending_isolated_api_and_old_binary_rollback"
    assert report["target_revision"] == "0026_assistant_work"
    assert len(report["rounds"]) == 2
    assert rehearsal.sha256(legacy_snapshot) == original_hash
    assert report["rollback_copy"]["sha256"] == original_hash
    assert "synthetic-private-body-never-exported" not in json.dumps(report)
    for result in report["rounds"]:
        assert result["after"]["table_counts"]["worker_grants"] == 1
        assert result["after"]["foreign_key_errors"] == 0
        assert all(value == {"changed_or_removed_rows": 0, "added_rows": 0}
                   for value in result["legacy_row_comparison"].values())
    with sqlite3.connect(tmp_path / "rehearsal/round-1.db") as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == rehearsal.TARGET
        assert connection.execute("SELECT COUNT(*) FROM assistant_threads").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM assistant_turns").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM assistant_references").fetchone()[0] == 0
        for name in rehearsal.PARENT_INDEXES:
            assert connection.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (name,)).fetchone()


def test_unknown_shape_and_unscoped_rows_refuse_before_adoption(legacy_snapshot):
    with sqlite3.connect(legacy_snapshot) as connection:
        connection.execute("UPDATE workers SET space_id=NULL")
    with pytest.raises(rehearsal.RehearsalRefused, match="tenant references"):
        rehearsal.adopt_verified_copy(legacy_snapshot)
    with sqlite3.connect(legacy_snapshot) as connection:
        assert connection.execute("SELECT count(*) FROM sqlite_master WHERE name='alembic_version'").fetchone()[0] == 0
        connection.execute("UPDATE workers SET space_id='synthetic-space'")
        connection.execute("ALTER TABLE workers ADD COLUMN unexpected TEXT")
    with pytest.raises(rehearsal.RehearsalRefused, match="Unknown"):
        rehearsal.adopt_verified_copy(legacy_snapshot)


def test_failed_adoption_rolls_back_parent_indexes_and_version(legacy_snapshot, monkeypatch):
    before = rehearsal.sha256(legacy_snapshot)
    monkeypatch.setattr(rehearsal, "PARENT_INDEXES", {
        "uq_workers_space_worker_id": ("workers", ("space_id", "worker_id")),
        "broken_index": ("missing_table", ("space_id", "worker_id")),
    })
    # Preserve validation against the known manifest, inject failure only after
    # its aggregate checks, when the second CREATE INDEX would execute.
    original_inventory = rehearsal.inventory
    def inventory(connection, **kwargs):
        monkeypatch.setattr(rehearsal, "PARENT_INDEXES", {"uq_workers_space_worker_id": ("workers", ("space_id", "worker_id"))})
        result = original_inventory(connection, **kwargs)
        monkeypatch.setattr(rehearsal, "PARENT_INDEXES", {"uq_workers_space_worker_id": ("workers", ("space_id", "worker_id")),
                                                         "broken_index": ("missing_table", ("space_id", "worker_id"))})
        return result
    monkeypatch.setattr(rehearsal, "inventory", inventory)
    with pytest.raises(sqlite3.OperationalError):
        rehearsal.adopt_verified_copy(legacy_snapshot)
    assert rehearsal.sha256(legacy_snapshot) == before


def test_snapshot_hash_open_wal_and_existing_output_fail_closed(legacy_snapshot, tmp_path):
    expected = rehearsal.sha256(legacy_snapshot)
    with pytest.raises(rehearsal.RehearsalRefused, match="SHA256"):
        rehearsal.rehearse(legacy_snapshot, "0" * 64, tmp_path / "wrong-hash")
    assert not (tmp_path / "wrong-hash").exists()
    Path(str(legacy_snapshot) + "-wal").touch()
    with pytest.raises(rehearsal.RehearsalRefused, match="sealed"):
        rehearsal.rehearse(legacy_snapshot, expected, tmp_path / "live-input")
    assert not (tmp_path / "live-input").exists()
    with pytest.raises(rehearsal.RehearsalRefused, match="must be new"):
        rehearsal.new_directory(tmp_path)


def test_online_backup_pins_read_view_while_wal_writer_can_commit(legacy_snapshot, tmp_path, monkeypatch):
    writer = sqlite3.connect(legacy_snapshot, timeout=1)
    writer.execute("PRAGMA journal_mode=WAL")
    original_disk_usage = rehearsal.shutil.disk_usage
    writes = []

    def write_during_backup_preparation(path):
        if not writes:
            writer.execute("UPDATE agent_timeline SET text='newer-synthetic-write'")
            writer.commit()
            writes.append(True)
        return original_disk_usage(path)

    monkeypatch.setattr(rehearsal.shutil, "disk_usage", write_during_backup_preparation)
    destination = tmp_path / "sealed-online.db"
    try:
        result = rehearsal.seal_snapshot(legacy_snapshot, destination)
        assert writes == [True]
        assert result["snapshot_sha256"] == rehearsal.sha256(destination)
        with sqlite3.connect(destination) as snapshot:
            assert snapshot.execute("SELECT text FROM agent_timeline").fetchone()[0] == "synthetic-private-body-never-exported"
        assert writer.execute("SELECT text FROM agent_timeline").fetchone()[0] == "newer-synthetic-write"
        assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    finally:
        writer.close()


def test_old_sqlite_runtime_is_rejected(monkeypatch):
    monkeypatch.setattr(rehearsal.sqlite3, "sqlite_version_info", (3, 22, 0))
    with pytest.raises(rehearsal.RehearsalRefused, match="separate Python"):
        rehearsal.runtime_check()


def test_post_migration_fingerprint_ignores_only_independent_constraint_order():
    first = "CREATE TABLE sample (id TEXT, value TEXT DEFAULT 'comma,(quote)''value', PRIMARY KEY (id), CONSTRAINT ck CHECK (length(value) > 0), CONSTRAINT fk FOREIGN KEY(id) REFERENCES parent(id) ON DELETE RESTRICT)"
    reordered = "CREATE TABLE sample (id TEXT, value TEXT DEFAULT 'comma,(quote)''value', PRIMARY KEY (id), CONSTRAINT fk FOREIGN KEY(id) REFERENCES parent(id) ON DELETE RESTRICT, CONSTRAINT ck CHECK (length(value) > 0))"
    expected = rehearsal.canonical_table_ddl(first)
    assert rehearsal.canonical_table_ddl(reordered) == expected
    for changed in (
        first.replace("length(value) > 0", "length(value) > 1"),
        first.replace("ON DELETE RESTRICT", "ON DELETE CASCADE"),
        first.replace("CONSTRAINT ck", "CONSTRAINT renamed"),
        first.replace("id TEXT, value TEXT", "value TEXT, id TEXT"),
        first.replace("PRIMARY KEY (id)", "PRIMARY KEY (value)"),
        first.replace("PRIMARY KEY (id)", "PRIMARY KEY (id), CONSTRAINT ck CHECK (length(value) > 0)"),
        first + " WITHOUT ROWID",
    ):
        assert rehearsal.canonical_table_ddl(changed) != expected
    conflict_a = "CREATE TABLE sample (id TEXT, CHECK(id != '') ON CONFLICT FAIL, CHECK(id != 'x') ON CONFLICT ABORT)"
    conflict_b = "CREATE TABLE sample (id TEXT, CHECK(id != 'x') ON CONFLICT ABORT, CHECK(id != '') ON CONFLICT FAIL)"
    assert rehearsal.canonical_table_ddl(conflict_a) != rehearsal.canonical_table_ddl(conflict_b)


def test_extracted_candidate_requires_verified_file_manifest(tmp_path, monkeypatch):
    candidate = tmp_path / "candidate"
    module = candidate / "apps/api/app/synthetic.py"
    module.parent.mkdir(parents=True)
    module.write_text("value = 'synthetic'\n")
    archive = tmp_path / "candidate.tar"
    with tarfile.open(archive, "w") as output:
        output.add(module, arcname="apps/api/app/synthetic.py")
    value = rehearsal.source_manifest(archive, rehearsal.sha256(archive), "a" * 40, dirty=True)
    manifest = tmp_path / "source.json"
    manifest.write_text(json.dumps(value))
    monkeypatch.setattr(rehearsal, "ROOT", candidate)
    identity = rehearsal.candidate_identity(manifest)
    assert identity["kind"] == "verified_archive_manifest"
    assert identity["worktree_dirty"] is True
    module.write_text("value = 'changed'\n")
    with pytest.raises(rehearsal.RehearsalRefused, match="differs"):
        rehearsal.candidate_identity(manifest)
    module.write_text("value = 'synthetic'\n")
    (module.parent / "unlisted.py").write_text("value = 'unexpected'\n")
    with pytest.raises(rehearsal.RehearsalRefused, match="unlisted"):
        rehearsal.candidate_identity(manifest)
