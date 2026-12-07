from __future__ import annotations

import os
import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import MetaData, engine_from_config, inspect, pool

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "apps" / "api"))

from app.core.database import Base  # noqa: E402
from app import models  # noqa: F401,E402

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

database_url = os.getenv("AGENTHUB_DATABASE_URL")
if database_url:
    config.set_main_option("sqlalchemy.url", database_url)

target_metadata = Base.metadata


def _commit_sqlite_after_version_apply(*, ctx, step, heads, run_args) -> None:
    commits_maintenance_boundary = (
        ctx.connection.dialect.name == "sqlite"
        and not step.is_upgrade
        and (
            (
                step.up_revision_id == "0013_workspace_snapshots_v1"
                and step.down_revision_ids == ("0012_workspace_graph_v1",)
            )
            or (
                step.up_revision_id == "0012_workspace_graph_v1"
                and step.down_revision_ids == ("0011_work_graph_v2_compat",)
            )
            or (
                step.up_revision_id == "0011_work_graph_v2_compat"
                and step.down_revision_ids == ("0010_work_graph_v2",)
            )
        )
    )
    probe = config.attributes.get("work_graph_version_apply_probe")
    if probe is not None:
        probe((step.up_revision_id, step.down_revision_ids, step.is_upgrade, commits_maintenance_boundary))
    if commits_maintenance_boundary and ctx.connection.in_transaction():
        ctx.connection.commit()


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(url=url, target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def _ensure_postgres_alembic_version_width(connection) -> None:
    if connection.dialect.name != "postgresql":
        return
    has_ver = connection.exec_driver_sql(
        "SELECT 1 FROM pg_class cls JOIN pg_namespace ns ON ns.oid = cls.relnamespace "
        "WHERE ns.nspname = current_schema() AND cls.relname = 'alembic_version' AND cls.relkind = 'r'"
    ).first()
    if has_ver is None:
        connection.exec_driver_sql(
            "CREATE TABLE alembic_version (version_num VARCHAR(64) NOT NULL, "
            "CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num))"
        )
    else:
        connection.exec_driver_sql(
            "ALTER TABLE alembic_version ALTER COLUMN version_num TYPE VARCHAR(64)"
        )


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        if not inspect(connection).get_table_names():
            # PostgreSQL ALTER-based FK DDL mutates Constraint._create_rule.
            # Bootstrap on a disposable copy so a later SQLite bootstrap in the
            # same process still emits all of the ORM's inline foreign keys.
            bootstrap_metadata = MetaData()
            for table in target_metadata.tables.values():
                table.to_metadata(bootstrap_metadata)
            bootstrap_metadata.create_all(bind=connection)
            from app.core.phase2_ddl import ensure_sync_system_settings, install_phase2_triggers
            install_phase2_triggers(connection)
            ensure_sync_system_settings(connection)
            _ensure_postgres_alembic_version_width(connection)
            MigrationContext.configure(connection).stamp(ScriptDirectory.from_config(config), "head")
            connection.commit()
            return
        _ensure_postgres_alembic_version_width(connection)
        context.configure(
            connection=connection, target_metadata=target_metadata,
            on_version_apply=[_commit_sqlite_after_version_apply],
        )
        with context.begin_transaction():
            context.run_migrations()
        connection.commit()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

