from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from app.core.database import Base, create_db_engine

ROOT = Path(__file__).resolve().parents[3]


def configure(tmp_path, monkeypatch):
    url = f"sqlite+pysqlite:///{(tmp_path / 'resource-migration.db').as_posix()}"
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", url)
    return Config(str(ROOT / "apps/api/alembic.ini")), create_db_engine(url)


def test_access_migration_upgrades_old_schema_and_roundtrips_empty_state(tmp_path, monkeypatch):
    config, engine = configure(tmp_path, monkeypatch)
    try:
        command.upgrade(config, "0018_timeline_space_scope")
        command.upgrade(config, "head")
        assert {"worker_grants", "resource_access_delegations"} <= set(inspect(engine).get_table_names())
        command.downgrade(config, "0018_timeline_space_scope")
        assert "worker_grants" not in inspect(engine).get_table_names()
        command.upgrade(config, "head")
    finally:
        engine.dispose()


def test_access_migration_adopts_complete_bootstrap_and_refuses_partial_schema(tmp_path, monkeypatch):
    config, engine = configure(tmp_path, monkeypatch)
    try:
        Base.metadata.create_all(engine)
        command.stamp(config, "0018_timeline_space_scope")
        command.upgrade(config, "head")
        command.stamp(config, "0018_timeline_space_scope")
        with engine.begin() as connection:
            connection.execute(text("DROP TABLE resource_access_receipts"))
        with pytest.raises(RuntimeError, match="partial"):
            command.upgrade(config, "head")
    finally:
        engine.dispose()


def test_access_migration_preserves_persisted_ownership_on_downgrade(tmp_path, monkeypatch):
    config, engine = configure(tmp_path, monkeypatch)
    try:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO spaces(space_id,name,slug,mode,created_at) VALUES ('spc-test','Test','test','private',CURRENT_TIMESTAMP)"))
            connection.execute(text("INSERT INTO resource_access_bootstraps(space_id,created_at) VALUES ('spc-test',CURRENT_TIMESTAMP)"))
        with pytest.raises(RuntimeError, match="discard"):
            command.downgrade(config, "0018_timeline_space_scope")
        with engine.connect() as connection:
            assert connection.execute(text("SELECT COUNT(*) FROM resource_access_bootstraps")).scalar_one() == 1
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0031_phase2_changelog_and_job_blobs"
    finally:
        engine.dispose()
