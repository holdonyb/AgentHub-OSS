from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from app import models  # noqa: F401
from app.core.database import Base, create_db_engine


ROOT = Path(__file__).resolve().parents[3]
API_ROOT = ROOT / "apps" / "api"
HEAD = "0031_phase2_changelog_and_job_blobs"
RUN_CONTROL_REVISION = "0016_work_run_controls_v1"
PREVIOUS = "0015_work_step_leases_v1"


def _config(database_url: str, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", database_url)
    return Config(str(API_ROOT / "alembic.ini"))


def test_work_run_control_migration_round_trips_empty_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = f"sqlite+pysqlite:///{(tmp_path / 'run-controls.db').as_posix()}"
    config = _config(database_url, monkeypatch)
    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    try:
        inspector = inspect(engine)
        assert "work_run_controls" in inspector.get_table_names()
        assert {
            "ck_work_run_controls_version",
            "ck_work_run_controls_state",
        } <= {
            item["name"]
            for item in inspector.get_check_constraints("work_run_controls")
        }
        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one() == HEAD
    finally:
        engine.dispose()

    command.downgrade(config, PREVIOUS)
    engine = create_db_engine(database_url)
    try:
        assert "work_run_controls" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()


def test_work_run_control_migration_adopts_complete_bootstrap_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = f"sqlite+pysqlite:///{(tmp_path / 'run-controls-adopt.db').as_posix()}"
    engine = create_db_engine(database_url)
    Base.metadata.create_all(engine)
    engine.dispose()
    config = _config(database_url, monkeypatch)
    command.stamp(config, PREVIOUS)

    command.upgrade(config, "head")

    engine = create_db_engine(database_url)
    try:
        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one() == HEAD
    finally:
        engine.dispose()


def test_work_run_control_migration_rejects_incompatible_bootstrap_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = f"sqlite+pysqlite:///{(tmp_path / 'run-controls-drift.db').as_posix()}"
    engine = create_db_engine(database_url)
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE work_run_controls ADD COLUMN drift TEXT"))
    engine.dispose()
    config = _config(database_url, monkeypatch)
    command.stamp(config, PREVIOUS)

    with pytest.raises(RuntimeError, match="incompatible Work Run Control schema"):
        command.upgrade(config, "head")


def test_work_run_control_migration_refuses_populated_downgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = f"sqlite+pysqlite:///{(tmp_path / 'run-controls-populated.db').as_posix()}"
    config = _config(database_url, monkeypatch)
    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    now = datetime(2026, 9, 3)
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
            connection.execute(
                Base.metadata.tables["work_run_controls"].insert().values(
                    control_id="wrc-populated",
                    space_id="spc-populated",
                    run_id="wrn-populated",
                    state="running",
                    version=1,
                    last_transition_reason="operator_started",
                    started_at=now,
                    created_by_actor_id="usr-owner",
                    updated_by_actor_id="usr-owner",
                    created_at=now,
                    updated_at=now,
                )
            )
            connection.commit()
    finally:
        engine.dispose()

    with pytest.raises(
        RuntimeError, match="refuses to downgrade non-empty Work Run Control schema"
    ):
        command.downgrade(config, PREVIOUS)

    engine = create_db_engine(database_url)
    try:
        assert "work_run_controls" in inspect(engine).get_table_names()
        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one() == RUN_CONTROL_REVISION
    finally:
        engine.dispose()
