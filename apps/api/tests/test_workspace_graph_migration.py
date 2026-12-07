from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from app.core.database import Base, create_db_engine


ROOT = Path(__file__).resolve().parents[3]
API_ROOT = ROOT / "apps" / "api"
WORKSPACE_TABLES = {"repository_refs", "workspace_bindings", "file_refs"}


def _config(database_url: str, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", database_url)
    return Config(str(API_ROOT / "alembic.ini"))


def _url(path: Path) -> str:
    return f"sqlite+pysqlite:///{path.as_posix()}"


def test_workspace_graph_migration_round_trips_additive_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _url(tmp_path / "round-trip.db")
    config = _config(database_url, monkeypatch)

    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    try:
        inspector = inspect(engine)
        assert WORKSPACE_TABLES.issubset(inspector.get_table_names())
        assert {column["name"] for column in inspector.get_columns("file_refs")} == {
            "file_ref_id", "space_id", "project_id", "repository_ref_id",
            "workspace_binding_id", "worker_id", "relative_path",
            "relative_path_sha256", "captured_base_commit", "sha256", "byte_size",
            "producer_kind", "producer_id", "version", "captured_at",
        }
    finally:
        engine.dispose()

    command.downgrade(config, "0011_work_graph_v2_compat")
    engine = create_db_engine(database_url)
    try:
        assert not (WORKSPACE_TABLES & set(inspect(engine).get_table_names()))
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0011_work_graph_v2_compat"
    finally:
        engine.dispose()

    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    try:
        assert WORKSPACE_TABLES.issubset(inspect(engine).get_table_names())
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0031_phase2_changelog_and_job_blobs"
    finally:
        engine.dispose()


def test_workspace_graph_migration_adopts_exact_orm_bootstrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _url(tmp_path / "adopt.db")
    engine = create_db_engine(database_url)
    Base.metadata.create_all(engine)
    engine.dispose()
    config = _config(database_url, monkeypatch)
    command.stamp(config, "0011_work_graph_v2_compat")

    command.upgrade(config, "head")

    engine = create_db_engine(database_url)
    try:
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0031_phase2_changelog_and_job_blobs"
    finally:
        engine.dispose()


def test_workspace_graph_migration_rejects_existing_schema_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _url(tmp_path / "drift.db")
    engine = create_db_engine(database_url)
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text("DROP INDEX ix_file_refs_project_path"))
    engine.dispose()
    config = _config(database_url, monkeypatch)
    command.stamp(config, "0011_work_graph_v2_compat")

    with pytest.raises(RuntimeError, match="refused schema drift in file_refs"):
        command.upgrade(config, "head")

    engine = create_db_engine(database_url)
    try:
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0011_work_graph_v2_compat"
    finally:
        engine.dispose()


def test_workspace_graph_migration_refuses_populated_downgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _url(tmp_path / "populated.db")
    config = _config(database_url, monkeypatch)
    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    now = datetime(2026, 9, 1)
    try:
        with engine.begin() as connection:
            connection.execute(
                Base.metadata.tables["spaces"].insert().values(
                    space_id="spc-migration", name="Migration", slug="migration"
                )
            )
            connection.execute(
                Base.metadata.tables["work_projects"].insert().values(
                    project_id="wpr-migration", space_id="spc-migration",
                    name="Migration", description_markdown="", version=1,
                    graph_version=1, created_by="usr-migration",
                    created_at=now, updated_at=now,
                )
            )
            connection.execute(
                Base.metadata.tables["repository_refs"].insert().values(
                    repository_ref_id="rrf-migration", space_id="spc-migration",
                    project_id="wpr-migration", vcs_kind="git",
                    remote_fingerprint="a" * 64, base_commit="b" * 40,
                    version=1, created_by_actor_class="user",
                    created_by_actor_id="usr-migration", created_at=now,
                )
            )

        with pytest.raises(
            RuntimeError, match="refuses to downgrade non-empty Workspace Graph schema"
        ):
            command.downgrade(config, "0011_work_graph_v2_compat")
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0012_workspace_graph_v1"
            assert connection.execute(text("SELECT count(*) FROM repository_refs")).scalar_one() == 1
    finally:
        engine.dispose()
