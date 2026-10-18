from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location("rehearsal_reclamation", ROOT / "scripts/reclaim-rehearsal-copy.py")
reclaim = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reclaim)


@pytest.fixture
def successful_rehearsal(tmp_path, monkeypatch):
    monkeypatch.setattr(reclaim, "OWNED", tmp_path)
    source = tmp_path / "snapshot.db"
    source.write_bytes(b"synthetic sealed snapshot")
    directory = tmp_path / "migration"
    directory.mkdir()
    (directory / "REHEARSAL_ONLY").write_text("Synthetic fixture")
    (directory / "rollback-restored.db").write_bytes(source.read_bytes())
    rounds = []
    for number in (1, 2):
        path = directory / f"round-{number}.db"
        path.write_bytes(f"synthetic migrated copy {number}".encode())
        rounds.append({"number": number, "database_sha256": reclaim.digest(path),
                       "after": {"schema_semantic_sha256": "same-synthetic-shape"}})
    report = {"status": "schema_rehearsal_passed_pending_isolated_api_and_old_binary_rollback",
              "snapshot_sha256": reclaim.digest(source), "rounds": rounds}
    (directory / "result.json").write_text(json.dumps(report))
    return directory, source


def test_reclaim_only_verified_round_two_keeps_all_sources_and_reports(successful_rehearsal):
    directory, source = successful_rehearsal
    value = reclaim.plan("round2", directory, source)
    assert (directory / "round-2.db").exists()  # Planning is read-only.
    reclaim.execute_verified_plan(value)
    assert not (directory / "round-2.db").exists()
    for path in (source, directory / "round-1.db", directory / "rollback-restored.db",
                 directory / "result.json", directory / "round-2.db.reclaimed.json"):
        assert path.exists()


@pytest.mark.parametrize("damage", ["retained_source", "target_hash", "open_wal", "failed_report"])
def test_reclamation_refuses_missing_evidence_or_changed_open_database(successful_rehearsal, damage):
    directory, source = successful_rehearsal
    if damage == "retained_source":
        source.write_bytes(b"changed")
    elif damage == "target_hash":
        (directory / "round-2.db").write_bytes(b"changed")
    elif damage == "open_wal":
        (directory / "round-2.db-wal").touch()
    else:
        report_path = directory / "result.json"
        report = json.loads(report_path.read_text())
        report["status"] = "failed"
        report_path.write_text(json.dumps(report))
    with pytest.raises(RuntimeError):
        reclaim.plan("round2", directory, source)
    assert (directory / "round-2.db").exists()


def test_reclamation_rejects_paths_outside_owned_root(successful_rehearsal, tmp_path):
    _, source = successful_rehearsal
    with pytest.raises(RuntimeError):
        reclaim.plan("round2", tmp_path.parent, source)
