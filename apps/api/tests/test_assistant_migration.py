from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from app.core.database import create_db_engine

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def migration(tmp_path, monkeypatch):
    url = f"sqlite+pysqlite:///{(tmp_path / 'assistant-migration.db').as_posix()}"
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", url)
    config = Config(str(ROOT / "apps/api/alembic.ini"))
    engine = create_db_engine(url)
    command.upgrade(config, "head")
    try:
        yield config, engine
    finally:
        engine.dispose()


def test_assistant_real_migration_and_bootstrap_adoption(migration):
    config, engine = migration
    command.downgrade(config, "0022_session_privacy")
    assert "assistant_threads" not in inspect(engine).get_table_names()
    command.upgrade(config, "head")
    assert {"assistant_threads", "assistant_turns", "assistant_references"} <= set(inspect(engine).get_table_names())
    command.stamp(config, "0022_session_privacy")
    command.upgrade(config, "head")
    keys = inspect(engine).get_unique_constraints("assistant_turns")
    assert any(k["column_names"] == ["thread_id", "request_key"] for k in keys)
    with engine.connect() as db:
        assert db.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0023_assistant"


def test_assistant_migration_refuses_partial_bootstrap(migration):
    config, engine = migration
    with engine.begin() as db:
        db.execute(text("DROP TABLE assistant_references"))
    command.stamp(config, "0022_session_privacy")
    with pytest.raises(RuntimeError, match="partial assistant"):
        command.upgrade(config, "head")


def test_assistant_downgrade_refuses_durable_conversations(migration):
    config, engine = migration
    with engine.begin() as db:
        db.execute(text("INSERT INTO spaces(space_id,name,slug,mode,created_at) VALUES ('spc-manager','Manager','manager','private',CURRENT_TIMESTAMP)"))
        db.execute(text("INSERT INTO users(id,email,password_hash,role,is_active,created_at) VALUES ('usr-manager','manager@example.test','unused','owner',1,CURRENT_TIMESTAMP)"))
        db.execute(text("INSERT INTO assistant_threads(thread_id,space_id,actor_id,title,created_at,updated_at) VALUES ('ast-manager','spc-manager','usr-manager','Test',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
    with pytest.raises(RuntimeError, match="manager conversations"):
        command.downgrade(config, "0022_session_privacy")
    with engine.connect() as db:
        assert db.execute(text("SELECT COUNT(*) FROM assistant_threads")).scalar_one() == 1
