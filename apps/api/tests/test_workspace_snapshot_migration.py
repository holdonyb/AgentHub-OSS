from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from app.core.database import Base, create_db_engine
from app import models  # noqa: F401 - register every ORM table on Base metadata


ROOT = Path(__file__).resolve().parents[3]
API_ROOT = ROOT / "apps" / "api"
SNAPSHOT_TABLES = {"workspace_snapshots", "workspace_snapshot_receipts"}


def _config(database_url: str, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", database_url)
    return Config(str(API_ROOT / "alembic.ini"))


def test_workspace_snapshot_migration_round_trips_empty_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = f"sqlite+pysqlite:///{(tmp_path / 'snapshot-migration.db').as_posix()}"
    config = _config(database_url, monkeypatch)

    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    try:
        assert SNAPSHOT_TABLES.issubset(inspect(engine).get_table_names())
        with engine.connect() as connection:
            assert (
                connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                == "0031_phase2_changelog_and_job_blobs"
            )
    finally:
        engine.dispose()

    command.downgrade(config, "0012_workspace_graph_v1")
    engine = create_db_engine(database_url)
    try:
        assert not (SNAPSHOT_TABLES & set(inspect(engine).get_table_names()))
    finally:
        engine.dispose()

    command.upgrade(config, "head")


@pytest.mark.parametrize("drift", ["foreign_key", "check", "index"])
def test_workspace_snapshot_adoption_rejects_structural_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drift: str
) -> None:
    database_url = f"sqlite+pysqlite:///{(tmp_path / 'snapshot-drift.db').as_posix()}"
    engine = create_db_engine(database_url)
    Base.metadata.create_all(engine)
    real_inspector = inspect(engine)
    migration_path = API_ROOT / "alembic" / "versions" / "0013_workspace_snapshots_v1.py"
    spec = importlib.util.spec_from_file_location("snapshot_migration_0013", migration_path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    class MissingForeignKeyInspector:
        def __getattr__(self, name: str):
            return getattr(real_inspector, name)

        def get_foreign_keys(self, table_name: str):
            foreign_keys = real_inspector.get_foreign_keys(table_name)
            if drift == "foreign_key" and table_name == "workspace_snapshots":
                return [
                    item
                    for item in foreign_keys
                    if item.get("referred_table") != "work_handoffs"
                ]
            return foreign_keys

        def get_check_constraints(self, table_name: str):
            checks = real_inspector.get_check_constraints(table_name)
            if drift == "check" and table_name == "workspace_snapshots":
                return [{**item, "sqltext": "1 = 1"} for item in checks]
            return checks

        def get_indexes(self, table_name: str):
            indexes = real_inspector.get_indexes(table_name)
            if drift == "index" and table_name == "workspace_snapshots":
                return [
                    {
                        **item,
                        "column_names": ["snapshot_id"],
                        "unique": False,
                    }
                    if item["name"] == "uq_workspace_snapshots_handoff"
                    else item
                    for item in indexes
                ]
            return indexes

    monkeypatch.setattr(migration.sa, "inspect", lambda _bind: MissingForeignKeyInspector())
    monkeypatch.setattr(migration.op, "get_bind", lambda: engine)
    try:
        with pytest.raises(RuntimeError, match="refused schema drift"):
            migration._adopt_existing_schema()
    finally:
        engine.dispose()
