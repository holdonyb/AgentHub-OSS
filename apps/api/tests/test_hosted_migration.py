from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from app import models  # noqa: F401
from app.core.database import Base, create_db_engine


ROOT = Path(__file__).resolve().parents[3]
API_ROOT = ROOT / "apps" / "api"
HEAD = "0034_hosted_identity_and_quota"
PREVIOUS = "0033_cloud_runtime_leases"
HOSTED_TABLES = {"hosted_accounts", "hosted_email_challenges", "hosted_usage_ledger"}
SELF_HOSTED_ROWS = (
    "INSERT INTO users(id,email,password_hash,role,is_active,created_at) "
    "VALUES ('usr-owner','owner@example.com','unused','owner',1,CURRENT_TIMESTAMP)",
    "INSERT INTO spaces(space_id,name,slug,mode,created_by,created_at) "
    "VALUES ('spc-owner','owner space','owner-space','private','usr-owner',CURRENT_TIMESTAMP)",
    "INSERT INTO space_memberships(id,space_id,user_id,role,created_at) "
    "VALUES ('spm-owner','spc-owner','usr-owner','owner',CURRENT_TIMESTAMP)",
)


@pytest.fixture
def migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    database_url = f"sqlite+pysqlite:///{(tmp_path / 'hosted-migration.db').as_posix()}"
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", database_url)
    engine = create_db_engine(database_url)
    try:
        yield Config(str(API_ROOT / "alembic.ini")), engine
    finally:
        engine.dispose()


def revision(engine) -> str:
    with engine.connect() as connection:
        return connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def tables(engine) -> set[str]:
    return set(inspect(engine).get_table_names())


def test_fresh_database_reaches_the_hosted_head(migration) -> None:
    config, engine = migration
    command.upgrade(config, "head")
    assert HOSTED_TABLES <= tables(engine)
    assert revision(engine) == HEAD


def test_upgrade_from_the_previous_release_adds_hosted_tables_and_keeps_existing_rows(migration) -> None:
    config, engine = migration
    command.upgrade(config, "head")
    command.downgrade(config, PREVIOUS)
    assert not HOSTED_TABLES & tables(engine)
    assert revision(engine) == PREVIOUS
    with engine.begin() as connection:
        for statement in SELF_HOSTED_ROWS:
            connection.execute(text(statement))

    command.upgrade(config, "head")
    command.upgrade(config, "head")

    assert revision(engine) == HEAD
    inspector = inspect(engine)
    assert HOSTED_TABLES <= set(inspector.get_table_names())
    ledger_unique = {tuple(item["column_names"]) for item in inspector.get_unique_constraints("hosted_usage_ledger")}
    assert ("turn_id",) in ledger_unique
    account_unique = {tuple(item["column_names"]) for item in inspector.get_unique_constraints("hosted_accounts")}
    assert {("space_id",), ("email_key",)} <= account_unique
    assert {
        "ix_hosted_usage_ledger_member",
        "ix_hosted_usage_ledger_account",
        "ix_hosted_usage_ledger_claim",
        "ix_hosted_usage_ledger_space_created",
    } <= {index["name"] for index in inspector.get_indexes("hosted_usage_ledger")}
    assert {
        "ix_hosted_email_challenges_email_created",
        "ix_hosted_email_challenges_requester_created",
        "ix_hosted_email_challenges_created_at",
    } <= {index["name"] for index in inspector.get_indexes("hosted_email_challenges")}
    with engine.connect() as connection:
        owner = connection.execute(text("SELECT email, role FROM users WHERE id = 'usr-owner'")).one()
        assert tuple(owner) == ("owner@example.com", "owner")
        membership = connection.execute(
            text("SELECT role FROM space_memberships WHERE space_id = 'spc-owner' AND user_id = 'usr-owner'")
        ).scalar_one()
        assert membership == "owner"
        for name in HOSTED_TABLES:
            assert connection.execute(text(f"SELECT COUNT(*) FROM {name}")).scalar_one() == 0


def test_migrated_schema_matches_the_application_models(migration) -> None:
    config, engine = migration
    command.upgrade(config, "head")
    command.downgrade(config, PREVIOUS)
    command.upgrade(config, "head")
    inspector = inspect(engine)
    for name in HOSTED_TABLES:
        model = Base.metadata.tables[name]
        migrated = {column["name"]: column for column in inspector.get_columns(name)}
        assert set(migrated) == set(model.columns.keys())
        for column in model.columns:
            assert migrated[column.name]["nullable"] == column.nullable, (name, column.name)
            assert getattr(migrated[column.name]["type"], "length", None) == getattr(column.type, "length", None)
        assert inspector.get_pk_constraint(name)["constrained_columns"] == [key.name for key in model.primary_key]
        expected_indexes = {index.name for index in model.indexes}
        assert expected_indexes <= {index["name"] for index in inspector.get_indexes(name)}


def test_migration_adopts_tables_created_by_the_application_bootstrap(migration) -> None:
    config, engine = migration
    Base.metadata.create_all(engine)
    command.stamp(config, PREVIOUS)
    command.upgrade(config, "head")
    assert revision(engine) == HEAD
    assert HOSTED_TABLES <= tables(engine)


def test_migration_refuses_a_partial_hosted_table(migration) -> None:
    config, engine = migration
    command.upgrade(config, "head")
    command.downgrade(config, PREVIOUS)
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE hosted_usage_ledger (id VARCHAR(64) PRIMARY KEY, turn_id VARCHAR(128) NOT NULL)"))
    with pytest.raises(RuntimeError, match="incomplete hosted schema"):
        command.upgrade(config, "head")
    assert revision(engine) == PREVIOUS


def test_downgrade_drops_empty_tables_but_refuses_to_discard_accounts(migration) -> None:
    config, engine = migration
    command.upgrade(config, "head")
    with engine.begin() as connection:
        for statement in SELF_HOSTED_ROWS:
            connection.execute(text(statement))
        connection.execute(text(
            "INSERT INTO hosted_accounts(user_id,space_id,email_key,email_verified_at,created_at) "
            "VALUES ('usr-owner','spc-owner','owner@example.com',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))

    with pytest.raises(RuntimeError, match="refuses to downgrade"):
        command.downgrade(config, PREVIOUS)
    assert revision(engine) == HEAD
    with engine.connect() as connection:
        assert connection.execute(text("SELECT COUNT(*) FROM hosted_accounts")).scalar_one() == 1

    with engine.begin() as connection:
        connection.execute(text("DELETE FROM hosted_accounts"))
    command.downgrade(config, PREVIOUS)
    assert not HOSTED_TABLES & tables(engine)
    assert revision(engine) == PREVIOUS
    with engine.connect() as connection:
        assert connection.execute(text("SELECT COUNT(*) FROM users")).scalar_one() == 1


LEASE_ROW = (
    "INSERT INTO cloud_runtime_leases(id,space_id,user_id,profile,provider,provider_instance_name,zone,machine_type,"
    "worker_id,backend,lifecycle_state,last_activity_at,created_at,updated_at) VALUES "
    "('lease-fixture','spc-owner','usr-owner','default','gcp','test-vm','test-zone','test-type','wrk-test','codex',"
    "'stopped',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
)
BEFORE_LEASES = "0032_verification_and_model_policy"


def test_downgrade_never_loses_a_stopped_machine(migration) -> None:
    config, engine = migration
    command.upgrade(config, "head")
    command.downgrade(config, PREVIOUS)
    with engine.begin() as connection:
        for statement in SELF_HOSTED_ROWS:
            connection.execute(text(statement))
        connection.execute(text(LEASE_ROW))
    with pytest.raises(RuntimeError, match="while cloud runtime leases exist"):
        command.downgrade(config, BEFORE_LEASES)
    assert revision(engine) == PREVIOUS
    with engine.connect() as connection:
        row = connection.execute(text("SELECT provider_instance_name, lifecycle_state FROM cloud_runtime_leases")).one()
        assert tuple(row) == ("test-vm", "stopped")


@pytest.mark.parametrize("target", [PREVIOUS, BEFORE_LEASES])
def test_downgrade_fences_late_writers_and_restores_dropped_tables_on_failure(migration, target) -> None:
    config, engine = migration
    command.upgrade(config, "head")
    if target == BEFORE_LEASES:
        command.downgrade(config, PREVIOUS)
    before = revision(engine)
    original_tables = tables(engine)
    with engine.begin() as connection:
        for statement in SELF_HOSTED_ROWS:
            connection.execute(text(statement))
    writer = create_engine(engine.url, connect_args={"timeout": 0.05})
    inserted = LEASE_ROW if target == BEFORE_LEASES else (
        "INSERT INTO hosted_accounts(user_id,space_id,email_key,email_verified_at,created_at) "
        "VALUES ('usr-owner','spc-owner','owner@example.com',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
    )
    drop = "cloud_runtime_leases" if target == BEFORE_LEASES else "hosted_accounts"
    attempts = []

    def try_write(_connection, _cursor, statement, _parameters, _context, _executemany):
        if statement.strip().lower() != f"drop table {drop}":
            return
        with pytest.raises(OperationalError, match="database is locked"):
            with writer.begin() as other:
                other.execute(text(inserted))
        attempts.append(drop)
        raise RuntimeError("injected final drop failure")

    event.listen(Engine, "before_cursor_execute", try_write)
    try:
        with pytest.raises(RuntimeError, match="injected final drop failure"):
            command.downgrade(config, target)
    finally:
        event.remove(Engine, "before_cursor_execute", try_write)
        writer.dispose()
    assert attempts == [drop]
    assert revision(engine) == before
    assert tables(engine) == original_tables
    command.downgrade(config, target)
    assert revision(engine) == target
    assert drop not in tables(engine)
