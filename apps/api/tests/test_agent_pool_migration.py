from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from app import models  # noqa: F401
from app.core.database import Base, create_db_engine


ROOT = Path(__file__).resolve().parents[3]
API_ROOT = ROOT / "apps" / "api"
AGENT_POOL_TABLES = {"agent_profiles", "agent_grants", "project_grants"}


def _config(database_url: str, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", database_url)
    return Config(str(API_ROOT / "alembic.ini"))


def test_agent_pool_migration_round_trips_empty_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = f"sqlite+pysqlite:///{(tmp_path / 'agent-pool.db').as_posix()}"
    config = _config(database_url, monkeypatch)
    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    try:
        assert AGENT_POOL_TABLES.issubset(inspect(engine).get_table_names())
        with engine.connect() as connection:
            assert (
                connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                == "0032_verification_and_model_policy"
            )
    finally:
        engine.dispose()

    command.downgrade(config, "0013_workspace_snapshots_v1")
    engine = create_db_engine(database_url)
    try:
        assert not (AGENT_POOL_TABLES & set(inspect(engine).get_table_names()))
    finally:
        engine.dispose()
    command.upgrade(config, "head")


def test_agent_pool_migration_adopts_complete_bootstrap_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = f"sqlite+pysqlite:///{(tmp_path / 'agent-pool-adopt.db').as_posix()}"
    engine = create_db_engine(database_url)
    Base.metadata.create_all(engine)
    engine.dispose()
    config = _config(database_url, monkeypatch)
    command.stamp(config, "0013_workspace_snapshots_v1")

    command.upgrade(config, "head")

    engine = create_db_engine(database_url)
    try:
        with engine.connect() as connection:
            assert (
                connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                == "0032_verification_and_model_policy"
            )
    finally:
        engine.dispose()


def test_agent_pool_migration_rejects_partial_bootstrap_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = f"sqlite+pysqlite:///{(tmp_path / 'agent-pool-partial.db').as_posix()}"
    engine = create_db_engine(database_url)
    Base.metadata.tables["agent_profiles"].create(engine)
    engine.dispose()
    config = _config(database_url, monkeypatch)
    command.stamp(config, "0013_workspace_snapshots_v1")

    with pytest.raises(RuntimeError, match="partial Agent Pool schema"):
        command.upgrade(config, "head")


def test_invalid_model_policy_column_blocks_migration(tmp_path, monkeypatch):
    database_url = f"sqlite+pysqlite:///{(tmp_path / 'agent-pool-drift.db').as_posix()}"
    config = _config(database_url, monkeypatch)
    engine = create_db_engine(database_url)
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE agent_profiles (model_policy_json INTEGER)"))
    finally:
        engine.dispose()
    command.stamp(config, "0031_phase2_changelog_and_job_blobs")
    with pytest.raises(RuntimeError, match="non-null text"):
        command.upgrade(config, "head")
