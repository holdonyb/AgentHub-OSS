from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from app.core.database import Base, create_db_engine

ROOT = Path(__file__).resolve().parents[3]


def _setup(tmp_path, monkeypatch):
    url = f"sqlite+pysqlite:///{(tmp_path / 'privacy-migration.db').as_posix()}"
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", url)
    return Config(str(ROOT / "apps/api/alembic.ini")), create_db_engine(url)


def test_privacy_migration_runs_upgrade_after_real_old_schema_and_adopts_bootstrap(tmp_path, monkeypatch):
    config, engine = _setup(tmp_path, monkeypatch)
    try:
        command.upgrade(config, "head")
        command.downgrade(config, "0021_external_mcp")
        assert "session_privacy_tombstones" not in inspect(engine).get_table_names()
        command.upgrade(config, "0022_session_privacy")
        assert inspect(engine).get_pk_constraint("session_privacy_tombstones")["constrained_columns"] == ["space_id", "session_id"]
        command.stamp(config, "0021_external_mcp")
        command.upgrade(config, "head")
        with engine.connect() as db:
            assert db.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0031_phase2_changelog_and_job_blobs"
    finally:
        engine.dispose()


def test_privacy_migration_refuses_to_discard_existing_deletion_fences(tmp_path, monkeypatch):
    config, engine = _setup(tmp_path, monkeypatch)
    try:
        command.upgrade(config, "head")
        with engine.begin() as db:
            db.execute(text("INSERT INTO spaces(space_id,name,slug,mode,created_at) VALUES ('spc-private','Private','private','private',CURRENT_TIMESTAMP)"))
            db.execute(text("INSERT INTO users(id,email,password_hash,role,is_active,created_at) VALUES ('usr-private','private@example.com','unused','owner',1,CURRENT_TIMESTAMP)"))
            db.execute(text("INSERT INTO session_privacy_tombstones(space_id,session_id,worker_id,deleted_by,deleted_at,mutation_id) VALUES ('spc-private','deleted-session','worker-private','usr-private',CURRENT_TIMESTAMP,'delete-test')"))
        with pytest.raises(RuntimeError, match="durable privacy"):
            command.downgrade(config, "0021_external_mcp")
        with engine.connect() as db:
            assert db.execute(text("SELECT COUNT(*) FROM session_privacy_tombstones")).scalar_one() == 1
    finally:
        engine.dispose()


def test_privacy_migration_rejects_incompatible_bootstrap(tmp_path, monkeypatch):
    config, engine = _setup(tmp_path, monkeypatch)
    try:
        Base.metadata.create_all(engine)
        command.stamp(config, "0021_external_mcp")
        with engine.begin() as db:
            db.execute(text("DROP TABLE session_privacy_tombstones"))
            db.execute(text("CREATE TABLE session_privacy_tombstones (space_id TEXT, session_id TEXT)"))
        with pytest.raises(RuntimeError, match="incompatible privacy"):
            command.upgrade(config, "head")
    finally:
        engine.dispose()
