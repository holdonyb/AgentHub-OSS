from __future__ import annotations

from datetime import datetime, timedelta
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
LEASE_REVISION = "0015_work_step_leases_v1"
PREVIOUS = "0014_agent_pool_v1"


def _config(database_url: str, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", database_url)
    return Config(str(API_ROOT / "alembic.ini"))


def test_work_step_lease_migration_round_trips_empty_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = f"sqlite+pysqlite:///{(tmp_path / 'leases.db').as_posix()}"
    config = _config(database_url, monkeypatch)
    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    try:
        assert "work_step_leases" in inspect(engine).get_table_names()
        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one() == HEAD
    finally:
        engine.dispose()

    command.downgrade(config, PREVIOUS)
    engine = create_db_engine(database_url)
    try:
        assert "work_step_leases" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()


def test_work_step_lease_migration_adopts_complete_bootstrap_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = f"sqlite+pysqlite:///{(tmp_path / 'leases-adopt.db').as_posix()}"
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


def test_work_step_lease_migration_rejects_incompatible_bootstrap_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = f"sqlite+pysqlite:///{(tmp_path / 'leases-drift.db').as_posix()}"
    engine = create_db_engine(database_url)
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE work_step_leases ADD COLUMN drift TEXT"))
    engine.dispose()
    config = _config(database_url, monkeypatch)
    command.stamp(config, PREVIOUS)

    with pytest.raises(RuntimeError, match="incompatible Work Step Lease schema"):
        command.upgrade(config, "head")


def test_work_step_lease_migration_refuses_populated_downgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = f"sqlite+pysqlite:///{(tmp_path / 'leases-populated.db').as_posix()}"
    config = _config(database_url, monkeypatch)
    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    now = datetime(2026, 9, 3)
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
            connection.execute(
                Base.metadata.tables["work_step_leases"].insert().values(
                    lease_id="wsl-populated",
                    space_id="spc-populated",
                    run_id="wrn-populated",
                    step_id="wst-populated",
                    attempt_number=1,
                    profile_id="apf-populated",
                    worker_id="worker-populated",
                    runtime_id="rtm-populated",
                    runtime_generation=1,
                    role="implementer",
                    lease_epoch=1,
                    acquired_step_version=1,
                    resulting_step_version=2,
                    state="active",
                    version=1,
                    issued_at=now,
                    expires_at=now + timedelta(minutes=5),
                    updated_at=now,
                )
            )
            connection.commit()
    finally:
        engine.dispose()

    with pytest.raises(
        RuntimeError, match="refuses to downgrade non-empty Work Step Lease schema"
    ):
        command.downgrade(config, PREVIOUS)

    engine = create_db_engine(database_url)
    try:
        assert "work_step_leases" in inspect(engine).get_table_names()
        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one() == LEASE_REVISION
    finally:
        engine.dispose()
