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
HEAD = "0031_phase2_changelog_and_job_blobs"
PREVIOUS = "0016_work_run_controls_v1"


def _config(database_url: str, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", database_url)
    return Config(str(API_ROOT / "alembic.ini"))


def test_run_budget_migration_round_trips_empty_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = f"sqlite+pysqlite:///{(tmp_path / 'run-budget.db').as_posix()}"
    config = _config(database_url, monkeypatch)
    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    try:
        inspector = inspect(engine)
        assert {
            "max_attempts",
            "max_cost_units",
            "reserved_attempts",
            "reserved_cost_units",
            "budget_revision",
        } <= {
            item["name"] for item in inspector.get_columns("work_run_controls")
        }
        assert "budget_cost_units" in {
            item["name"] for item in inspector.get_columns("work_step_leases")
        }
    finally:
        engine.dispose()

    command.downgrade(config, PREVIOUS)
    engine = create_db_engine(database_url)
    try:
        assert "max_attempts" not in {
            item["name"]
            for item in inspect(engine).get_columns("work_run_controls")
        }
        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one() == PREVIOUS
    finally:
        engine.dispose()


def test_run_budget_migration_adopts_complete_bootstrap_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = f"sqlite+pysqlite:///{(tmp_path / 'run-budget-adopt.db').as_posix()}"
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


def test_run_budget_migration_backfills_existing_attempt_costs_and_refuses_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = f"sqlite+pysqlite:///{(tmp_path / 'run-budget-backfill.db').as_posix()}"
    config = _config(database_url, monkeypatch)
    command.upgrade(config, "head")
    command.downgrade(config, PREVIOUS)
    engine = create_db_engine(database_url)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
            connection.execute(
                text(
                    """
                    INSERT INTO agent_profiles (
                        profile_id, space_id, display_name, owner_type, owner_user_id,
                        provider, worker_selector_json, capabilities_json,
                        allowed_roles_json, max_concurrency, cost_priority, status,
                        version, created_by, created_at, updated_at
                    ) VALUES (
                        'apf-budget', 'spc-budget', 'Budget Agent', 'space', NULL,
                        'codex', '{}', '[]', '["implementer"]', 1, 17, 'ready',
                        1, 'usr-budget', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO work_run_controls (
                        control_id, space_id, run_id, state, version,
                        last_transition_reason, started_at, created_by_actor_id,
                        updated_by_actor_id, created_at, updated_at
                    ) VALUES (
                        'wrc-budget', 'spc-budget', 'wrn-budget', 'running', 1,
                        'operator_started', CURRENT_TIMESTAMP, 'usr-budget',
                        'usr-budget', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO work_step_leases (
                        lease_id, space_id, run_id, step_id, attempt_number,
                        profile_id, worker_id, runtime_id, runtime_generation, role,
                        lease_epoch, acquired_step_version, resulting_step_version,
                        state, version, issued_at, expires_at, updated_at
                    ) VALUES (
                        'wsl-budget', 'spc-budget', 'wrn-budget', 'wst-budget', 1,
                        'apf-budget', 'worker-budget', 'rtm-budget', 1, 'implementer',
                        1, 1, 2, 'released', 1, CURRENT_TIMESTAMP,
                        CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                    )
                    """
                )
            )
    finally:
        engine.dispose()

    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    try:
        with engine.connect() as connection:
            control = connection.execute(
                text(
                    """
                    SELECT max_attempts, max_cost_units, reserved_attempts,
                           reserved_cost_units, budget_revision
                    FROM work_run_controls WHERE control_id = 'wrc-budget'
                    """
                )
            ).one()
            assert tuple(control) == (None, None, 1, 17, 1)
            assert connection.execute(
                text(
                    "SELECT budget_cost_units FROM work_step_leases "
                    "WHERE lease_id = 'wsl-budget'"
                )
            ).scalar_one() == 17
    finally:
        engine.dispose()

    with pytest.raises(
        RuntimeError, match="refuses to downgrade materialized Run budget data"
    ):
        command.downgrade(config, PREVIOUS)


def test_run_budget_migration_rejects_partial_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = f"sqlite+pysqlite:///{(tmp_path / 'run-budget-partial.db').as_posix()}"
    config = _config(database_url, monkeypatch)
    command.upgrade(config, "head")
    command.downgrade(config, PREVIOUS)
    engine = create_db_engine(database_url)
    try:
        with engine.begin() as connection:
            connection.execute(
                text("ALTER TABLE work_run_controls ADD COLUMN max_attempts INTEGER")
            )
    finally:
        engine.dispose()

    with pytest.raises(RuntimeError, match="incompatible Run budget schema"):
        command.upgrade(config, "head")
