from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import os

import pytest
from sqlalchemy import func, select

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
    assert len(successes) == 1
    assert len(conflicts) == 1
    assert conflicts[0].code == "RUNTIME_OPEN_CONFLICT"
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
