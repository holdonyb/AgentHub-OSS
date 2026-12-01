from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import inspect, text

from app.core.database import Base, create_db_engine
from app import models  # noqa: F401 - adoption must register metadata in an isolated test run


ROOT = Path(__file__).resolve().parents[3]


def configure(tmp_path, monkeypatch, *, baseline=True):
    url = f"sqlite+pysqlite:///{(tmp_path / 'external-migration.db').as_posix()}"
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", url)
    config, engine = Config(str(ROOT / "apps/api/alembic.ini")), create_db_engine(url)
    if baseline:
        # Empty-database bootstrap adopts current metadata at head regardless
        # of an older requested target. Downgrade explicitly so 0021's upgrade
        # really executes from its immediate predecessor.
        command.upgrade(config, "head")
        command.downgrade(config, "0020_voice_actions")
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0020_voice_actions"
        assert "external_operations" not in inspect(engine).get_table_names()
    return config, engine


def test_external_migration_upgrades_and_roundtrips_empty_schema(tmp_path, monkeypatch):
    config, engine = configure(tmp_path, monkeypatch)
    try:
        command.upgrade(config, "0021_external_mcp")
        assert "external_operations" in inspect(engine).get_table_names()
        command.downgrade(config, "0020_voice_actions")
        assert "external_operations" not in inspect(engine).get_table_names()
        command.upgrade(config, "0021_external_mcp")
    finally:
        engine.dispose()


def test_external_migration_adopts_bootstrap_and_rejects_partial_schema(tmp_path, monkeypatch):
    config, engine = configure(tmp_path, monkeypatch, baseline=False)
    try:
        Base.metadata.create_all(engine)
        command.stamp(config, "0020_voice_actions")
        command.upgrade(config, "0021_external_mcp")
        command.stamp(config, "0020_voice_actions")
        with engine.begin() as connection:
            connection.execute(text("DROP TABLE external_operations"))
        with pytest.raises(RuntimeError, match="partial"):
            command.upgrade(config, "0021_external_mcp")
    finally:
        engine.dispose()


def test_external_migration_retains_credentials_on_downgrade(tmp_path, monkeypatch):
    config, engine = configure(tmp_path, monkeypatch)
    try:
        command.upgrade(config, "0021_external_mcp")
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO spaces(space_id,name,slug,mode,created_at) VALUES ('s','Space','s','private',CURRENT_TIMESTAMP)"))
            connection.execute(text("INSERT INTO users(id,email,password_hash,role,is_active,created_at) VALUES ('u','u@example.test','unused','admin',1,CURRENT_TIMESTAMP)"))
            connection.execute(text("INSERT INTO external_oauth_clients(client_id,space_id,name,redirect_uris_json,allowed_actions_json,resource,created_by,created_at) VALUES ('c','s','Client','[]','[]','https://example.test/mcp','u',CURRENT_TIMESTAMP)"))
        with pytest.raises(RuntimeError, match="discard"):
            command.downgrade(config, "0020_voice_actions")
        with engine.connect() as connection:
            assert connection.execute(text("SELECT COUNT(*) FROM external_oauth_clients")).scalar_one() == 1
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0021_external_mcp"
    finally:
        engine.dispose()
