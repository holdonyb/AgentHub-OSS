from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import CheckConstraint, inspect, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateIndex, CreateTable

from app.core.database import Base, create_db_engine
from app.models import (
    RuntimeCapability,
    RuntimeConversation,
    RuntimeEventRecord,
    RuntimeInstance,
    RuntimeProjectionRecord,
    RuntimeStreamCursor,
    RuntimeWriterLease,
    Space,
)


ROOT = Path(__file__).resolve().parents[3]
API_ROOT = ROOT / "apps" / "api"
RUNTIME_TABLES = {
    "runtime_capabilities",
    "runtime_conversations",
    "runtime_events",
    "runtime_instances",
    "runtime_projections",
    "runtime_stream_cursors",
    "runtime_writer_leases",
}
RUNTIME_INDEXES = {
    "runtime_conversations": {
        "ix_runtime_conversations_space_id",
        "uq_runtime_conversations_compat_session",
        "uq_runtime_conversations_provider_identity",
    },
    "runtime_instances": {
        "ix_runtime_instances_owner_lifecycle",
        "ix_runtime_instances_space_id",
        "uq_runtime_instances_active_conversation",
        "uq_runtime_instances_generation",
    },
    "runtime_writer_leases": {
        "ix_runtime_writer_leases_space_runtime_generation",
        "ix_runtime_writer_leases_space_id",
        "uq_runtime_writer_leases_active_runtime",
        "uq_runtime_writer_leases_token_hash",
    },
    "runtime_events": {
        "ix_runtime_events_conversation_received",
        "ix_runtime_events_space_id",
        "ix_runtime_events_stream_fold",
        "ix_runtime_events_type_received",
        "uq_runtime_events_producer_event",
        "uq_runtime_events_provider_event",
        "uq_runtime_events_stream_sequence",
    },
    "runtime_stream_cursors": {
        "ix_runtime_stream_cursors_space_id",
        "ix_runtime_stream_cursors_space_runtime",
        "uq_runtime_stream_cursors_stream",
    },
    "runtime_projections": {
        "ix_runtime_projections_attention",
        "ix_runtime_projections_connectivity",
        "ix_runtime_projections_execution",
        "ix_runtime_projections_next_expiry",
        "ix_runtime_projections_space_id",
    },
    "runtime_capabilities": {
        "ix_runtime_capabilities_key_availability_expiry",
        "ix_runtime_capabilities_runtime",
        "ix_runtime_capabilities_space_id",
    },
}


def _alembic_config(database_url: str, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", database_url)
    return Config(str(API_ROOT / "alembic.ini"))


def _sqlite_url(path: Path) -> str:
    return f"sqlite+pysqlite:///{path.as_posix()}"


def _seed_space_and_conversation(session: Session) -> RuntimeConversation:
    session.add(Space(space_id="spc-runtime", name="Runtime", slug="runtime"))
    session.commit()
    conversation = RuntimeConversation(
        conversation_id="cnv-runtime",
        space_id="spc-runtime",
        provider="codex",
        provider_scope_ref="default",
        provider_conversation_ref="provider-conversation",
        compat_session_id="legacy-session",
    )
    session.add(conversation)
    session.commit()
    return conversation


def _runtime(*, runtime_id: str, generation: int, lifecycle_state: str = "active") -> RuntimeInstance:
    now = datetime(2026, 8, 12, 0, 0, 0)
    return RuntimeInstance(
        runtime_id=runtime_id,
        space_id="spc-runtime",
        conversation_id="cnv-runtime",
        generation=generation,
        owner_worker_id="worker-1",
        provider_runtime_ref=f"provider-{generation}",
        adapter_name="codex-app-server",
        adapter_version="1",
        protocol_version="1",
        lifecycle_state=lifecycle_state,
        started_at=now,
        last_seen_at=now,
    )


def test_runtime_models_register_exact_additive_tables_and_tenant_foreign_keys() -> None:
    assert RUNTIME_TABLES.issubset(Base.metadata.tables)
    for table_name in RUNTIME_TABLES:
        table = Base.metadata.tables[table_name]
        assert table.c.space_id.nullable is False
        assert {foreign_key.target_fullname for foreign_key in table.c.space_id.foreign_keys} == {
            "spaces.space_id"
        }

    conversation = RuntimeConversation.__table__
    assert conversation.c.provider_scope_ref.nullable is False
    assert conversation.c.compat_session_id.foreign_keys == set()
    instance = RuntimeInstance.__table__
    assert instance.c.owner_worker_id.foreign_keys == set()


def test_runtime_models_expose_stable_constraint_and_index_names() -> None:
    for table_name, names in RUNTIME_INDEXES.items():
        assert {index.name for index in Base.metadata.tables[table_name].indexes} == names


def test_runtime_projection_has_provenance_columns_for_every_hot_field() -> None:
    table = RuntimeProjectionRecord.__table__
    for field in (
        "control",
        "execution",
        "attention_kind",
        "attention_ack",
        "connectivity",
        "health",
    ):
        assert {
            f"{field}_state",
            f"{field}_event_id",
            f"{field}_source",
            f"{field}_observed_at",
            f"{field}_valid_until",
        }.issubset(table.c.keys())


def test_sqlite_constraints_enforce_identity_generation_and_active_runtime(tmp_path: Path) -> None:
    engine = create_db_engine(_sqlite_url(tmp_path / "constraints.db"))
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            _seed_space_and_conversation(session)
            session.add(
                RuntimeConversation(
                    conversation_id="cnv-duplicate-provider",
                    space_id="spc-runtime",
                    provider="codex",
                    provider_scope_ref="default",
                    provider_conversation_ref="provider-conversation",
                    compat_session_id="different-session",
                )
            )
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

            session.add(_runtime(runtime_id="rtm-1", generation=1))
            session.commit()
            session.add(_runtime(runtime_id="rtm-2", generation=2))
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

            first = session.get(RuntimeInstance, "rtm-1")
            assert first is not None
            first.lifecycle_state = "terminal"
            first.ended_at = datetime(2026, 8, 12, 0, 1, 0)
            session.commit()
            session.add(_runtime(runtime_id="rtm-2", generation=2))
            session.commit()

            session.add(_runtime(runtime_id="rtm-invalid", generation=0, lifecycle_state="terminal"))
            with pytest.raises(IntegrityError):
                session.commit()
    finally:
        engine.dispose()


def test_sqlite_constraints_reject_null_scope_and_duplicate_compat_session(tmp_path: Path) -> None:
    engine = create_db_engine(_sqlite_url(tmp_path / "conversation-identity.db"))
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            _seed_space_and_conversation(session)
            session.add(
                RuntimeConversation(
                    conversation_id="cnv-duplicate-compat",
                    space_id="spc-runtime",
                    provider="claude",
                    provider_scope_ref="default",
                    provider_conversation_ref="different-provider-conversation",
                    compat_session_id="legacy-session",
                )
            )
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

            session.add(
                RuntimeConversation(
                    conversation_id="cnv-null-scope",
                    space_id="spc-runtime",
                    provider="claude",
                    provider_scope_ref=None,  # type: ignore[arg-type]
                    provider_conversation_ref="provider-null-scope",
                    compat_session_id="null-scope-session",
                )
            )
            with pytest.raises(IntegrityError):
                session.commit()
    finally:
        engine.dispose()


def test_sqlite_constraints_enforce_lease_event_and_cursor_bounds(tmp_path: Path) -> None:
    engine = create_db_engine(_sqlite_url(tmp_path / "ledger-constraints.db"))
    Base.metadata.create_all(engine)
    now = datetime(2026, 8, 12, 0, 0, 0)
    try:
        with Session(engine) as session:
            _seed_space_and_conversation(session)
            session.add(_runtime(runtime_id="rtm-1", generation=1))
            session.commit()
            lease = RuntimeWriterLease(
                lease_id="rwl-1",
                space_id="spc-runtime",
                conversation_id="cnv-runtime",
                runtime_id="rtm-1",
                generation=1,
                owner_worker_id="worker-1",
                owner_producer_epoch="epoch-1",
                lease_revision=1,
                open_idempotency_key_hash="1" * 64,
                token_hash="a" * 64,
                issued_at=now,
                renew_by=now + timedelta(minutes=1),
                expires_at=now + timedelta(minutes=2),
            )
            session.add(lease)
            session.commit()
            session.add(
                RuntimeWriterLease(
                    lease_id="rwl-2",
                    space_id="spc-runtime",
                    conversation_id="cnv-runtime",
                    runtime_id="rtm-1",
                    generation=1,
                    owner_worker_id="worker-1",
                    owner_producer_epoch="epoch-1",
                    lease_revision=2,
                    open_idempotency_key_hash="2" * 64,
                    token_hash="b" * 64,
                    issued_at=now,
                    renew_by=now + timedelta(minutes=1),
                    expires_at=now + timedelta(minutes=2),
                )
            )
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

            first_lease = session.get(RuntimeWriterLease, "rwl-1")
            assert first_lease is not None
            first_lease.revoked_at = now + timedelta(seconds=10)
            first_lease.revocation_reason = "rotated"
            session.commit()
            second_lease = RuntimeWriterLease(
                lease_id="rwl-2",
                space_id="spc-runtime",
                conversation_id="cnv-runtime",
                runtime_id="rtm-1",
                generation=1,
                owner_worker_id="worker-1",
                owner_producer_epoch="epoch-1",
                lease_revision=2,
                open_idempotency_key_hash="2" * 64,
                token_hash="b" * 64,
                issued_at=now,
                renew_by=now + timedelta(minutes=1),
                expires_at=now + timedelta(minutes=2),
            )
            session.add(second_lease)
            session.commit()
            second_lease.revoked_at = now + timedelta(seconds=20)
            second_lease.revocation_reason = "rotated"
            session.commit()
            session.add(
                RuntimeWriterLease(
                    lease_id="rwl-reused-token",
                    space_id="spc-runtime",
                    conversation_id="cnv-runtime",
                    runtime_id="rtm-1",
                    generation=1,
                    owner_worker_id="worker-1",
                    owner_producer_epoch="epoch-1",
                    lease_revision=3,
                    open_idempotency_key_hash="3" * 64,
                    token_hash="a" * 64,
                    issued_at=now,
                    renew_by=now + timedelta(minutes=1),
                    expires_at=now + timedelta(minutes=2),
                )
            )
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

            session.add(
                RuntimeEventRecord(
                    runtime_event_id="rte-1",
                    producer_event_id="producer-1",
                    space_id="spc-runtime",
                    conversation_id="cnv-runtime",
                    runtime_id="rtm-1",
                    generation=1,
                    producer_epoch="epoch-1",
                    stream_id="provider-events",
                    producer_seq=1,
                    event_type="execution.changed",
                    source="provider_structured",
                    payload_schema="execution.changed.v1",
                    received_at=now,
                    payload_json='{"execution":"running"}',
                    payload_sha256="c" * 64,
                    payload_bytes=23,
                    fold_status="folded",
                )
            )
            session.commit()
            session.add(
                RuntimeEventRecord(
                    runtime_event_id="rte-2",
                    producer_event_id="producer-2",
                    space_id="spc-runtime",
                    conversation_id="cnv-runtime",
                    runtime_id="rtm-1",
                    generation=1,
                    producer_epoch="epoch-1",
                    stream_id="provider-events",
                    producer_seq=1,
                    event_type="execution.changed",
                    source="provider_structured",
                    payload_schema="execution.changed.v1",
                    received_at=now,
                    payload_json='{"execution":"waiting_input"}',
                    payload_sha256="d" * 64,
                    payload_bytes=29,
                    fold_status="folded",
                )
            )
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

            session.add(
                RuntimeStreamCursor(
                    cursor_id="rsc-invalid",
                    space_id="spc-runtime",
                    runtime_id="rtm-1",
                    producer_epoch="epoch-1",
                    stream_id="provider-events",
                    acked_through=2,
                    highest_seen=1,
                    pending_count=0,
                    pending_bytes=0,
                    cursor_revision=0,
                )
            )
            with pytest.raises(IntegrityError):
                session.commit()
    finally:
        engine.dispose()


def test_sqlite_constraints_enforce_event_idempotency_keys(tmp_path: Path) -> None:
    engine = create_db_engine(_sqlite_url(tmp_path / "event-idempotency.db"))
    Base.metadata.create_all(engine)
    now = datetime(2026, 8, 12, 0, 0, 0)
    try:
        with Session(engine) as session:
            _seed_space_and_conversation(session)
            session.add(_runtime(runtime_id="rtm-1", generation=1))
            session.commit()
            first = RuntimeEventRecord(
                runtime_event_id="rte-1",
                producer_event_id="producer-1",
                provider_event_id="provider-1",
                space_id="spc-runtime",
                conversation_id="cnv-runtime",
                runtime_id="rtm-1",
                generation=1,
                producer_epoch="epoch-1",
                stream_id="provider-events",
                producer_seq=1,
                event_type="execution.changed",
                source="provider_structured",
                payload_schema="execution.changed.v1",
                received_at=now,
                payload_json='{"execution":"running"}',
                payload_sha256="a" * 64,
                payload_bytes=23,
                fold_status="folded",
            )
            session.add(first)
            session.commit()

            for runtime_event_id, producer_event_id, provider_event_id in (
                ("rte-duplicate-producer", "producer-1", None),
                ("rte-duplicate-provider", "producer-2", "provider-1"),
            ):
                session.add(
                    RuntimeEventRecord(
                        runtime_event_id=runtime_event_id,
                        producer_event_id=producer_event_id,
                        provider_event_id=provider_event_id,
                        space_id="spc-runtime",
                        conversation_id="cnv-runtime",
                        runtime_id="rtm-1",
                        generation=1,
                        producer_epoch="epoch-1",
                        stream_id="provider-events",
                        producer_seq=2,
                        event_type="execution.changed",
                        source="provider_structured",
                        payload_schema="execution.changed.v1",
                        received_at=now,
                        payload_json='{"execution":"running"}',
                        payload_sha256="b" * 64,
                        payload_bytes=23,
                        fold_status="folded",
                    )
                )
                with pytest.raises(IntegrityError):
                    session.commit()
                session.rollback()
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("acked_through", "highest_seen", "pending_count", "pending_bytes", "cursor_revision"),
    [
        (-1, 0, 0, 0, 0),
        (0, 0, 257, 0, 0),
        (0, 0, 0, 1_048_577, 0),
        (0, 0, 0, 0, -1),
    ],
)
def test_sqlite_cursor_checks_enforce_all_bounds(
    tmp_path: Path,
    acked_through: int,
    highest_seen: int,
    pending_count: int,
    pending_bytes: int,
    cursor_revision: int,
) -> None:
    engine = create_db_engine(
        _sqlite_url(tmp_path / f"cursor-{acked_through}-{pending_count}-{pending_bytes}-{cursor_revision}.db")
    )
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            _seed_space_and_conversation(session)
            session.add(_runtime(runtime_id="rtm-1", generation=1))
            session.commit()
            session.add(
                RuntimeStreamCursor(
                    cursor_id="rsc-invalid",
                    space_id="spc-runtime",
                    runtime_id="rtm-1",
                    producer_epoch="epoch-1",
                    stream_id="provider-events",
                    acked_through=acked_through,
                    highest_seen=highest_seen,
                    pending_count=pending_count,
                    pending_bytes=pending_bytes,
                    cursor_revision=cursor_revision,
                )
            )
            with pytest.raises(IntegrityError):
                session.commit()
    finally:
        engine.dispose()


def test_postgresql_ddl_compiles_partial_unique_indexes() -> None:
    dialect = postgresql.dialect()
    for table_name in RUNTIME_TABLES:
        ddl = str(CreateTable(Base.metadata.tables[table_name]).compile(dialect=dialect))
        assert "CREATE TABLE" in ddl

    index_ddl = {
        index.name: str(CreateIndex(index).compile(dialect=dialect))
        for table_name in RUNTIME_TABLES
        for index in Base.metadata.tables[table_name].indexes
    }
    assert "WHERE lifecycle_state = 'active'" in index_ddl[
        "uq_runtime_instances_active_conversation"
    ]
    assert "WHERE revoked_at IS NULL" in index_ddl["uq_runtime_writer_leases_active_runtime"]
    assert "WHERE provider_event_id IS NOT NULL" in index_ddl[
        "uq_runtime_events_provider_event"
    ]


def test_sqlite_ddl_uses_only_322_compatible_constructs(tmp_path: Path) -> None:
    engine = create_db_engine(_sqlite_url(tmp_path / "sqlite-322-shape.db"))
    emitted: list[str] = []
    from sqlalchemy import event

    event.listen(engine, "before_cursor_execute", lambda _c, _u, statement, _p, _x, _m: emitted.append(statement))
    try:
        Base.metadata.create_all(engine)
    finally:
        engine.dispose()

    runtime_ddl = "\n".join(statement for statement in emitted if "runtime_" in statement.lower()).upper()
    assert "CREATE TABLE" in runtime_ddl
    for unsupported in (" RETURNING ", " GENERATED ", " NULLS NOT DISTINCT ", " STRICT "):
        assert unsupported not in runtime_ddl


def test_migration_upgrades_from_0008_is_repeatable_and_downgrades_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = _sqlite_url(tmp_path / "versioned.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    command.downgrade(config, "0008_file_transfers")
    command.upgrade(config, "head")
    command.upgrade(config, "head")

    engine = create_db_engine(database_url)
    try:
        inspector = inspect(engine)
        assert RUNTIME_TABLES.issubset(inspector.get_table_names())
        for table_name, expected_indexes in RUNTIME_INDEXES.items():
            migrated_indexes = {
                index["name"]: index for index in inspector.get_indexes(table_name)
            }
            assert set(migrated_indexes) == expected_indexes
            assert {column["name"] for column in inspector.get_columns(table_name)} == set(
                Base.metadata.tables[table_name].c.keys()
            )
            model_table = Base.metadata.tables[table_name]
            assert inspector.get_pk_constraint(table_name)["constrained_columns"] == [
                column.name for column in model_table.primary_key.columns
            ]
            assert {
                constraint["name"] for constraint in inspector.get_check_constraints(table_name)
            } == {
                constraint.name
                for constraint in model_table.constraints
                if isinstance(constraint, CheckConstraint)
            }
            assert {
                (
                    tuple(foreign_key["constrained_columns"]),
                    foreign_key["referred_table"],
                    tuple(foreign_key["referred_columns"]),
                )
                for foreign_key in inspector.get_foreign_keys(table_name)
            } == {
                ((column.name,), foreign_key.column.table.name, (foreign_key.column.name,))
                for column in model_table.columns
                for foreign_key in column.foreign_keys
            }
        instance_indexes = {
            index["name"]: index for index in inspector.get_indexes("runtime_instances")
        }
        lease_indexes = {
            index["name"]: index for index in inspector.get_indexes("runtime_writer_leases")
        }
        event_indexes = {
            index["name"]: index for index in inspector.get_indexes("runtime_events")
        }
        assert str(
            instance_indexes["uq_runtime_instances_active_conversation"]["dialect_options"][
                "sqlite_where"
            ]
        ) == "lifecycle_state = 'active'"
        assert str(
            lease_indexes["uq_runtime_writer_leases_active_runtime"]["dialect_options"][
                "sqlite_where"
            ]
        ) == "revoked_at IS NULL"
        assert str(
            event_indexes["uq_runtime_events_provider_event"]["dialect_options"][
                "sqlite_where"
            ]
        ) == "provider_event_id IS NOT NULL"
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == (
                "0031_phase2_changelog_and_job_blobs"
            )
    finally:
        engine.dispose()

    command.downgrade(config, "0008_file_transfers")
    engine = create_db_engine(database_url)
    try:
        tables = set(inspect(engine).get_table_names())
        assert not (RUNTIME_TABLES & tables)
        assert {"agent_sessions", "file_transfers", "spaces"}.issubset(tables)
    finally:
        engine.dispose()


def test_migration_rejects_partial_compatibility_bootstrap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = _sqlite_url(tmp_path / "partial-bootstrap.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    for table_name in (
        "runtime_capabilities",
        "runtime_projections",
        "runtime_stream_cursors",
        "runtime_events",
        "runtime_writer_leases",
        "runtime_instances",
    ):
        Base.metadata.tables[table_name].drop(engine)
    with engine.begin() as connection:
        connection.execute(
            text("UPDATE alembic_version SET version_num = '0008_file_transfers'")
        )
    engine.dispose()

    with pytest.raises(RuntimeError, match="partial Runtime Fabric schema"):
        command.upgrade(config, "head")


def test_migration_rejects_complete_but_incompatible_compatibility_bootstrap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = _sqlite_url(tmp_path / "incompatible-bootstrap.db")
    engine = create_db_engine(database_url)
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text("DROP INDEX uq_runtime_events_stream_sequence"))
    engine.dispose()
    config = _alembic_config(database_url, monkeypatch)
    command.stamp(config, "0008_file_transfers")

    with pytest.raises(RuntimeError, match="incompatible Runtime Fabric schema"):
        command.upgrade(config, "head")


def test_migration_rejects_named_index_with_wrong_shape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = _sqlite_url(tmp_path / "wrong-index-bootstrap.db")
    engine = create_db_engine(database_url)
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text("DROP INDEX uq_runtime_events_stream_sequence"))
        connection.execute(
            text(
                "CREATE INDEX uq_runtime_events_stream_sequence "
                "ON runtime_events (space_id, runtime_id)"
            )
        )
    engine.dispose()
    config = _alembic_config(database_url, monkeypatch)
    command.stamp(config, "0008_file_transfers")

    with pytest.raises(RuntimeError, match="incompatible Runtime Fabric schema shape"):
        command.upgrade(config, "head")


def test_migration_adopts_complete_compatibility_bootstrap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = _sqlite_url(tmp_path / "bootstrap.db")
    engine = create_db_engine(database_url)
    Base.metadata.create_all(engine)
    engine.dispose()
    config = _alembic_config(database_url, monkeypatch)
    command.stamp(config, "0008_file_transfers")

    command.upgrade(config, "head")

    engine = create_db_engine(database_url)
    try:
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == (
                "0031_phase2_changelog_and_job_blobs"
            )
    finally:
        engine.dispose()
