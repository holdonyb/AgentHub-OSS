from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import os
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select, text

from app.core.database import Base, create_db_engine, create_session_local
from app.core.security import hash_token
from app.models import (
    AgentSession,
    RuntimeConversation,
    RuntimeEventRecord,
    RuntimeInstance,
    RuntimeProjectionRecord,
    Space,
    Worker,
)
from app.runtime_fabric_service import (
    RuntimeEventBatch,
    RuntimeEventInput,
    RuntimeFabricError,
    RuntimeFabricService,
    RuntimeOpenCommand,
)


POSTGRES_URL = os.getenv("AGENTHUB_TEST_POSTGRES_URL", "").strip()
pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="AGENTHUB_TEST_POSTGRES_URL is required for disposable PostgreSQL concurrency tests",
)
NOW = datetime(2026, 8, 12, 1, 0, 0)
EPOCH = "77777777-7777-4777-8777-777777777777"
API_ROOT = Path(__file__).resolve().parents[1]


def test_postgres_adopts_exact_orm_bootstrap_with_immutable_0009_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_db_engine(POSTGRES_URL)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    # The test stamps a pre-Workspace-Graph revision, so keep the bootstrap
    # schema internally consistent before exercising the forward migration.
    with engine.begin() as connection:
        for table_name in (
            "workspace_snapshot_receipts",
            "workspace_snapshots",
            "file_refs",
            "workspace_bindings",
            "repository_refs",
        ):
            connection.execute(text(f'DROP TABLE IF EXISTS "{table_name}"'))
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", POSTGRES_URL)
    config = Config(str(API_ROOT / "alembic.ini"))
    try:
        command.stamp(config, "0008_file_transfers")
        command.upgrade(config, "head")
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == (
                "0013_workspace_snapshots_v1"
            )
    finally:
        Base.metadata.drop_all(engine)
        with engine.begin() as connection:
            connection.execute(text("DROP TABLE IF EXISTS alembic_version"))
        engine.dispose()


@pytest.fixture()
def postgres_sessions():
    engine = create_db_engine(POSTGRES_URL)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    SessionLocal = create_session_local(engine)
    with SessionLocal() as db:
        db.add(Space(space_id="spc-postgres", name="Postgres", slug="postgres"))
        db.commit()
        db.add(
            Worker(
                id="wrk-postgres",
                space_id="spc-postgres",
                worker_id="worker-postgres",
                machine_name="postgres-test",
                os="linux",
                token_hash=hash_token("worker-token"),
            )
        )
        db.add(
            AgentSession(
                id="ses-postgres",
                space_id="spc-postgres",
                session_id="session-postgres",
                backend="codex",
                worker_id="worker-postgres",
                workspace_root="/workspace",
                project_name="postgres",
                namespace="default",
                mode="workbench",
                runtime_session_ref="provider-conversation-postgres",
            )
        )
        db.commit()
    try:
        yield SessionLocal
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()


def _command() -> RuntimeOpenCommand:
    return RuntimeOpenCommand(
        space_id="spc-postgres",
        worker_id="worker-postgres",
        producer_epoch=EPOCH,
        provider="codex",
        provider_scope_ref="default",
        provider_conversation_ref="provider-conversation-postgres",
        provider_runtime_ref="provider-runtime-postgres",
        compat_session_id="session-postgres",
        adapter_name="codex-app-server",
        adapter_version="1",
        protocol_version="1",
        mode="attach",
        open_idempotency_key="postgres-open-1",
    )


def _event_batch(opened) -> RuntimeEventBatch:
    return RuntimeEventBatch(
        batch_id="postgres-batch-1",
        space_id="spc-postgres",
        worker_id="worker-postgres",
        runtime_id=opened.runtime_id,
        generation=opened.generation,
        producer_epoch=EPOCH,
        stream_id="provider-events",
        first_seq=1,
        last_seq=1,
        events=(
            RuntimeEventInput(
                seq=1,
                event_id="postgres-event-1",
                provider_event_id="postgres-provider-event-1",
                event_type="execution.changed",
                source="provider_structured",
                payload_schema="execution.changed.v1",
                provider_at=NOW - timedelta(seconds=1),
                observed_at=NOW,
                payload={"execution": "running"},
            ),
        ),
    )


def _attention_batch(opened) -> RuntimeEventBatch:
    return RuntimeEventBatch(
        batch_id="postgres-attention-batch-1",
        space_id="spc-postgres",
        worker_id="worker-postgres",
        runtime_id=opened.runtime_id,
        generation=opened.generation,
        producer_epoch=EPOCH,
        stream_id="provider-events",
        first_seq=1,
        last_seq=1,
        events=(
            RuntimeEventInput(
                seq=1,
                event_id="postgres-attention-event-1",
                provider_event_id="postgres-provider-attention-1",
                event_type="attention.changed",
                source="provider_structured",
                payload_schema="attention.changed.v1",
                provider_at=NOW - timedelta(seconds=1),
                observed_at=NOW,
                payload={"attention_kind": "permission", "request_id": "request-postgres"},
            ),
        ),
    )


def test_postgres_concurrent_open_has_one_generation_and_one_active_runtime(
    postgres_sessions,
) -> None:
    def attempt(_number: int):
        with postgres_sessions() as db:
            try:
                return RuntimeFabricService(
                    db,
                    clock=lambda: NOW,
                    token_deriver=lambda material: hash_token(f"postgres:{material}"),
                ).open(_command())
            except RuntimeFabricError as error:
                return error

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(attempt, (1, 2)))

    successes = [item for item in outcomes if not isinstance(item, RuntimeFabricError)]
    conflicts = [item for item in outcomes if isinstance(item, RuntimeFabricError)]
    assert successes
    assert len(successes) + len(conflicts) == 2
    assert {item.code for item in conflicts} <= {"RUNTIME_OPEN_CONFLICT"}
    assert {item.runtime_id for item in successes} == {successes[0].runtime_id}
    assert {item.lease_token for item in successes} == {successes[0].lease_token}
    with postgres_sessions() as db:
        conversation = db.scalar(select(RuntimeConversation))
        assert conversation is not None and conversation.active_generation == 1
        assert db.scalar(
            select(func.count()).select_from(RuntimeInstance).where(
                RuntimeInstance.lifecycle_state == "active"
            )
        ) == 1
        projection = db.scalar(select(RuntimeProjectionRecord))
        assert projection is not None and projection.generation == 1


def test_postgres_concurrent_duplicate_batch_converges_without_split_brain(
    postgres_sessions,
) -> None:
    with postgres_sessions() as db:
        opened = RuntimeFabricService(
            db,
            clock=lambda: NOW,
            token_deriver=lambda material: hash_token(f"postgres:{material}"),
        ).open(_command())

    def attempt(_number: int):
        with postgres_sessions() as db:
            return RuntimeFabricService(db, clock=lambda: NOW).accept_events(
                _event_batch(opened),
                lease_token=opened.lease_token,
            )

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(attempt, (1, 2)))

    assert {outcome.status for outcome in outcomes} == {"accepted", "duplicate"}
    assert {outcome.acked_through for outcome in outcomes} == {1}
    with postgres_sessions() as db:
        assert db.scalar(select(func.count()).select_from(RuntimeEventRecord)) == 1
        projection = db.scalar(select(RuntimeProjectionRecord))
        assert projection is not None
        assert projection.execution_state == "running"
        assert projection.revision == 1


def test_postgres_concurrent_server_ack_converges_without_500_or_extra_revision(
    postgres_sessions,
) -> None:
    with postgres_sessions() as db:
        opened = RuntimeFabricService(
            db,
            clock=lambda: NOW,
            token_deriver=lambda material: hash_token(f"postgres:{material}"),
        ).open(_command())
        RuntimeFabricService(db, clock=lambda: NOW).accept_events(
            _attention_batch(opened),
            lease_token=opened.lease_token,
        )

    def acknowledge(actor_id: str) -> bool:
        with postgres_sessions() as db:
            changed = RuntimeFabricService(db, clock=lambda: NOW).record_server_state(
                space_id="spc-postgres",
                compat_session_id="session-postgres",
                actor_id=actor_id,
                field="attention_ack",
                value="seen",
                source="human_ack",
                request_id="request-postgres",
            )
            db.commit()
            return changed

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(acknowledge, ("user-1", "user-2")))

    assert len(outcomes) == 2
    with postgres_sessions() as db:
        projection = db.scalar(select(RuntimeProjectionRecord))
        assert projection is not None
        assert projection.attention_ack_state == "seen"
        assert projection.revision == 2
        assert db.scalar(
            select(func.count()).select_from(RuntimeEventRecord).where(
                RuntimeEventRecord.payload_schema == "server.attention_ack.v1"
            )
        ) == 1
