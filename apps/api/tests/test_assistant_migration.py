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
        assert db.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0031_phase2_changelog_and_job_blobs"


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


def test_execution_adoption_repairs_index_and_refuses_incompatible_columns(migration):
    config, engine = migration
    with engine.begin() as db:
        db.execute(text("DROP INDEX ix_assistant_executions_job_id"))
    command.stamp(config, "0023_assistant")
    command.upgrade(config, "head")
    assert any(index["column_names"] == ["job_id"] for index in inspect(engine).get_indexes("assistant_executions"))
    with engine.begin() as db:
        db.execute(text("ALTER TABLE assistant_executions ADD COLUMN incompatible INTEGER"))
    command.stamp(config, "0023_assistant")
    with pytest.raises(RuntimeError, match="incompatible assistant execution schema"):
        command.upgrade(config, "head")


def test_execution_downgrade_preserves_pending_round(migration):
    from sqlalchemy.orm import Session
    from app.models import Space, User, utcnow
    from app.assistant_models import AssistantThread, AssistantTurn
    from app.assistant_execution_models import AssistantExecution
    config, engine = migration
    with Session(engine) as db:
        space = Space(name="Test", slug="test", mode="private")
        user = User(email="test@example.test", password_hash="unused", role="owner")
        db.add_all([space, user]); db.flush()
        thread = AssistantThread(space_id=space.space_id, actor_id=user.id, title="Test")
        db.add(thread); db.flush()
        turn = AssistantTurn(thread_id=thread.thread_id, request_key="key", request_sha256="0" * 64,
            text="Question", lease_token="token", lease_until=utcnow())
        db.add(turn); db.flush()
        db.add(AssistantExecution(turn_id=turn.turn_id, route_json="{}", messages_json="[]", deadline=utcnow()))
        db.commit()
    with pytest.raises(RuntimeError, match="persistent manager inference"):
        command.downgrade(config, "0023_assistant")
    with engine.connect() as db:
        assert db.execute(text("SELECT COUNT(*) FROM assistant_executions")).scalar_one() == 1


def test_work_link_adoption_preserves_composite_identity_and_refuses_partial_schema(migration):
    config, engine = migration
    command.stamp(config, '0025_companions')
    command.upgrade(config, 'head')
    assert inspect(engine).get_pk_constraint('assistant_work_links')['constrained_columns'] == ['turn_id', 'project_id']
    with engine.begin() as db:
        db.execute(text('DROP TABLE assistant_work_links'))
    command.stamp(config, '0025_companions')
    with pytest.raises(RuntimeError, match='partial assistant work'):
        command.upgrade(config, 'head')
