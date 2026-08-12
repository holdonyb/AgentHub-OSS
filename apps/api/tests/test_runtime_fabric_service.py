from __future__ import annotations

from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest
from sqlalchemy import event as sqlalchemy_event, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import Base, create_db_engine, create_session_local
from app.core.security import hash_token
from app.models import (
    AgentSession,
    Event,
    RuntimeConversation,
    RuntimeCapability,
    RuntimeEventRecord,
    RuntimeInstance,
    RuntimeProjectionRecord,
    RuntimeStreamCursor,
    RuntimeWriterLease,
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


NOW = datetime(2026, 8, 12, 1, 0, 0)
EPOCH_1 = "11111111-1111-4111-8111-111111111111"
EPOCH_2 = "22222222-2222-4222-8222-222222222222"


@pytest.fixture()
def runtime_session_factory(tmp_path: Path) -> sessionmaker[Session]:
    database_url = f"sqlite+pysqlite:///{(tmp_path / 'runtime-service.db').as_posix()}"
    engine = create_db_engine(database_url)
    Base.metadata.create_all(engine)
    SessionLocal = create_session_local(engine)
    with SessionLocal() as db:
        db.add(Space(space_id="spc-runtime", name="Runtime", slug="runtime"))
        db.commit()
        db.add(
            Worker(
                id="wrk-runtime",
                space_id="spc-runtime",
                worker_id="worker-1",
                machine_name="devbox",
                os="windows",
                token_hash=hash_token("worker-token"),
            )
        )
        db.add(
            AgentSession(
                id="ses-runtime",
                space_id="spc-runtime",
                session_id="legacy-session",
                backend="codex",
                worker_id="worker-1",
                workspace_root="E:/Work/project",
                project_name="project",
                namespace="default",
                mode="workbench",
                runtime_session_ref="provider-conversation",
            )
        )
        db.commit()
    try:
        yield SessionLocal
    finally:
        engine.dispose()


def _command(
    *,
    producer_epoch: str = EPOCH_1,
    provider_runtime_ref: str = "provider-runtime-1",
    worker_id: str = "worker-1",
    open_idempotency_key: str = "open-1",
    previous_runtime_id: str | None = None,
    previous_generation: int | None = None,
) -> RuntimeOpenCommand:
    return RuntimeOpenCommand(
        space_id="spc-runtime",
        worker_id=worker_id,
        producer_epoch=producer_epoch,
        provider="Codex",
        provider_scope_ref="default",
        provider_conversation_ref="provider-conversation",
        provider_runtime_ref=provider_runtime_ref,
        compat_session_id="legacy-session",
        adapter_name="codex-app-server",
        adapter_version="1",
        protocol_version="1",
        mode="attach",
        open_idempotency_key=open_idempotency_key,
        previous_runtime_id=previous_runtime_id,
        previous_generation=previous_generation,
    )


def _service(db: Session) -> RuntimeFabricService:
    tokens = iter(("rwl_first-token", "rwl_second-token", "rwl_third-token"))
    return RuntimeFabricService(
        db,
        clock=lambda: NOW,
        token_factory=lambda _prefix: next(tokens),
    )


def _event(
    seq: int,
    execution: str,
    *,
    event_id: str | None = None,
    source: str = "provider_structured",
    payload_schema: str = "execution.changed.v1",
    provider_event_id: str | None = None,
) -> RuntimeEventInput:
    return RuntimeEventInput(
        seq=seq,
        event_id=event_id or f"producer-event-{seq}",
        provider_event_id=provider_event_id,
        event_type="execution.changed",
        source=source,
        payload_schema=payload_schema,
        provider_at=NOW - timedelta(seconds=1),
        observed_at=NOW,
        payload={"execution": execution},
    )


def _schema_event(
    seq: int,
    *,
    event_type: str,
    source: str,
    payload_schema: str,
    payload: dict[str, object],
    event_id: str | None = None,
) -> RuntimeEventInput:
    return RuntimeEventInput(
        seq=seq,
        event_id=event_id or f"producer-event-{seq}-{payload_schema}",
        provider_event_id=None,
        event_type=event_type,
        source=source,
        payload_schema=payload_schema,
        provider_at=NOW - timedelta(seconds=1),
        observed_at=NOW,
        payload=payload,
    )


def _batch(
    opened,
    *events: RuntimeEventInput,
    producer_epoch: str = EPOCH_1,
    generation: int | None = None,
    worker_id: str = "worker-1",
) -> RuntimeEventBatch:
    return RuntimeEventBatch(
        batch_id=f"batch-{events[0].seq}-{events[-1].seq}",
        space_id="spc-runtime",
        worker_id=worker_id,
        runtime_id=opened.runtime_id,
        generation=generation if generation is not None else opened.generation,
        producer_epoch=producer_epoch,
        stream_id="provider-events",
        first_seq=events[0].seq,
        last_seq=events[-1].seq,
        events=events,
    )


def test_open_creates_generation_projection_and_hashed_writer_lease(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        result = _service(db).open(_command())

    assert result.generation == 1
    assert result.producer_epoch == EPOCH_1
    assert result.lease_token == "rwl_first-token"
    assert result.lease_revision == 1
    assert result.projection_revision == 0
    assert result.reattached is False

    with runtime_session_factory() as db:
        conversation = db.get(RuntimeConversation, result.conversation_id)
        runtime = db.get(RuntimeInstance, result.runtime_id)
        projection = db.get(RuntimeProjectionRecord, result.conversation_id)
        lease = db.scalar(
            select(RuntimeWriterLease).where(RuntimeWriterLease.runtime_id == result.runtime_id)
        )
        assert conversation is not None
        assert conversation.provider == "codex"
        assert conversation.active_generation == 1
        assert runtime is not None
        assert runtime.lifecycle_state == "active"
        assert projection is not None
        assert projection.runtime_id == result.runtime_id
        assert projection.execution_state == "unknown"
        assert lease is not None
        assert lease.token_hash == hash_token(result.lease_token)
        assert result.lease_token not in repr(lease.__dict__)
        assert lease.expires_at == NOW + timedelta(minutes=5)


def test_same_epoch_open_with_current_token_renews_the_lease(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        first = service.open(_command())
        retry = service.open(_command(), previous_lease_token=first.lease_token)

        leases = db.scalars(
            select(RuntimeWriterLease)
            .where(RuntimeWriterLease.runtime_id == first.runtime_id)
            .order_by(RuntimeWriterLease.lease_revision)
        ).all()

    assert retry.runtime_id == first.runtime_id
    assert retry.generation == first.generation
    assert retry.reattached is True
    assert retry.lease_token == "rwl_second-token"
    assert [lease.lease_revision for lease in leases] == [1, 2]
    assert leases[0].revoked_at == NOW
    assert leases[0].revocation_reason == "lease_renewal"
    assert leases[1].revoked_at is None


def test_same_open_idempotency_key_replay_does_not_rotate_the_live_lease(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = RuntimeFabricService(
            db,
            clock=lambda: NOW,
            token_deriver=lambda material: hashlib.sha256(
                f"test-secret:{material}".encode("utf-8")
            ).hexdigest(),
        )
        first = service.open(_command())
        replay = service.open(_command())

        leases = db.scalars(
            select(RuntimeWriterLease)
            .where(RuntimeWriterLease.runtime_id == first.runtime_id)
            .order_by(RuntimeWriterLease.lease_revision)
        ).all()

    assert replay.runtime_id == first.runtime_id
    assert replay.generation == first.generation
    assert replay.reattached is True
    assert replay.lease_token == first.lease_token
    assert replay.lease_revision == first.lease_revision
    assert len(leases) == 1
    assert leases[0].revoked_at is None


def test_lost_renewal_response_replays_the_current_lease_from_the_same_open_key(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = RuntimeFabricService(
            db,
            clock=lambda: NOW,
            token_deriver=lambda material: hashlib.sha256(
                f"test-secret:{material}".encode("utf-8")
            ).hexdigest(),
        )
        first = service.open(_command())
        renewed = service.open(_command(), previous_lease_token=first.lease_token)

        replay = service.open(_command(), previous_lease_token=first.lease_token)

        leases = db.scalars(
            select(RuntimeWriterLease)
            .where(RuntimeWriterLease.runtime_id == first.runtime_id)
            .order_by(RuntimeWriterLease.lease_revision)
        ).all()

    assert replay.runtime_id == renewed.runtime_id
    assert replay.lease_token == renewed.lease_token
    assert replay.lease_revision == renewed.lease_revision
    assert len(leases) == 2


def test_new_producer_epoch_reattaches_only_with_the_current_lease(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        first = service.open(_command())
        reattached = service.open(
            _command(
                producer_epoch=EPOCH_2,
                previous_runtime_id=first.runtime_id,
                previous_generation=first.generation,
            ),
            previous_lease_token=first.lease_token,
        )

        active_lease = db.scalar(
            select(RuntimeWriterLease).where(
                RuntimeWriterLease.runtime_id == first.runtime_id,
                RuntimeWriterLease.revoked_at.is_(None),
            )
        )

    assert reattached.runtime_id == first.runtime_id
    assert reattached.generation == 1
    assert reattached.producer_epoch == EPOCH_2
    assert reattached.reattached is True
    assert active_lease is not None
    assert active_lease.owner_producer_epoch == EPOCH_2
    assert active_lease.token_hash == hash_token("rwl_second-token")


def test_new_epoch_can_replay_unacknowledged_event_by_stable_producer_event_id(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        first = service.open(_command())
        event = _event(1, "running", event_id="durable-event-1", provider_event_id=None)
        service.accept_events(_batch(first, event), lease_token=first.lease_token)
        reattached = service.open(
            _command(
                producer_epoch=EPOCH_2,
                previous_runtime_id=first.runtime_id,
                previous_generation=first.generation,
            ),
            previous_lease_token=first.lease_token,
        )

        replay = service.accept_events(
            _batch(reattached, event, producer_epoch=EPOCH_2),
            lease_token=reattached.lease_token,
        )
        rows = db.scalars(select(RuntimeEventRecord)).all()

    assert replay.status == "duplicate"
    assert replay.acked_through == 1
    assert replay.duplicate_sequences == (1,)
    assert len(rows) == 1


def test_unproven_new_epoch_fences_old_runtime_and_issues_new_generation(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        first = service.open(_command())
        second = service.open(_command(producer_epoch=EPOCH_2))

        first_runtime = db.get(RuntimeInstance, first.runtime_id)
        first_lease = db.scalar(
            select(RuntimeWriterLease).where(RuntimeWriterLease.runtime_id == first.runtime_id)
        )
        projection = db.get(RuntimeProjectionRecord, first.conversation_id)

    assert second.runtime_id != first.runtime_id
    assert second.generation == 2
    assert first_runtime is not None
    assert first_runtime.lifecycle_state == "fenced"
    assert first_runtime.fence_reason == "continuity_unproven"
    assert first_lease is not None
    assert first_lease.revocation_reason == "generation_fenced"
    assert projection is not None
    assert projection.runtime_id == second.runtime_id
    assert projection.generation == 2
    assert projection.revision == 1


def test_open_rejects_cross_tenant_or_missing_compat_mapping_with_payload_free_audit(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        command = _command()
        command = RuntimeOpenCommand(**{**command.__dict__, "compat_session_id": "unknown-session"})
        with pytest.raises(RuntimeFabricError) as exc_info:
            _service(db).open(command)

        assert exc_info.value.code == "RUNTIME_COMPAT_SESSION_NOT_FOUND"
        assert db.scalar(select(RuntimeConversation)) is None
        audit = db.scalar(select(Event).where(Event.event_type == "runtime.open.rejected"))
        assert audit is not None
        assert "unknown-session" not in audit.payload_json
        assert "worker-token" not in audit.payload_json


def test_open_commit_failure_rolls_back_conversation_runtime_projection_and_lease(
    runtime_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with runtime_session_factory() as db:
        real_commit = db.commit

        def fail_commit() -> None:
            raise RuntimeError("injected commit failure")

        monkeypatch.setattr(db, "commit", fail_commit)
        with pytest.raises(RuntimeError, match="injected commit failure"):
            _service(db).open(_command())
        monkeypatch.setattr(db, "commit", real_commit)

    with runtime_session_factory() as db:
        assert db.scalar(select(RuntimeConversation)) is None
        assert db.scalar(select(RuntimeInstance)) is None
        assert db.scalar(select(RuntimeProjectionRecord)) is None
        assert db.scalar(select(RuntimeWriterLease)) is None


def test_contiguous_event_batch_commits_ledger_cursor_and_projection_atomically(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        result = service.accept_events(
            _batch(opened, _event(1, "running"), _event(2, "waiting_input")),
            lease_token=opened.lease_token,
        )

        rows = db.scalars(
            select(RuntimeEventRecord).order_by(RuntimeEventRecord.producer_seq)
        ).all()
        cursor = db.scalar(select(RuntimeStreamCursor))
        projection = db.get(RuntimeProjectionRecord, opened.conversation_id)

    assert result.status == "accepted"
    assert result.acked_through == 2
    assert result.duplicate_sequences == ()
    assert result.pending_sequences == ()
    assert result.missing_sequences == ()
    assert result.projection_revision == 2
    assert [row.fold_status for row in rows] == ["folded", "folded"]
    assert [row.projection_revision_applied for row in rows] == [1, 2]
    assert cursor is not None
    assert (cursor.acked_through, cursor.highest_seen, cursor.pending_count) == (2, 2, 0)
    assert projection is not None
    assert projection.execution_state == "waiting_input"
    assert projection.execution_event_id == rows[-1].runtime_event_id
    assert projection.execution_source == "provider_structured"


def test_duplicate_batch_retry_does_not_add_rows_or_revise_projection(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        batch = _batch(opened, _event(1, "running"))
        first = service.accept_events(batch, lease_token=opened.lease_token)
        retry = service.accept_events(batch, lease_token=opened.lease_token)

        count = len(db.scalars(select(RuntimeEventRecord)).all())
        projection = db.get(RuntimeProjectionRecord, opened.conversation_id)

    assert first.projection_revision == 1
    assert retry.status == "duplicate"
    assert retry.duplicate_sequences == (1,)
    assert retry.acked_through == 1
    assert retry.projection_revision == 1
    assert count == 1
    assert projection is not None and projection.revision == 1


def test_gap_is_pending_until_missing_event_arrives_then_folds_contiguously(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        gap = service.accept_events(
            _batch(opened, _event(2, "waiting_input")),
            lease_token=opened.lease_token,
        )
        projection_before = db.get(RuntimeProjectionRecord, opened.conversation_id)
        assert projection_before is not None
        revision_before = projection_before.revision
        filled = service.accept_events(
            _batch(opened, _event(1, "running")),
            lease_token=opened.lease_token,
        )

        rows = db.scalars(
            select(RuntimeEventRecord).order_by(RuntimeEventRecord.producer_seq)
        ).all()
        cursor = db.scalar(select(RuntimeStreamCursor))
        projection = db.get(RuntimeProjectionRecord, opened.conversation_id)

    assert gap.status == "pending_gap"
    assert gap.acked_through == 0
    assert gap.pending_sequences == (2,)
    assert gap.missing_sequences == (1,)
    assert revision_before == 0
    assert filled.acked_through == 2
    assert [row.fold_status for row in rows] == ["folded", "folded"]
    assert cursor is not None and cursor.pending_count == 0
    assert projection is not None
    assert projection.execution_state == "waiting_input"
    assert projection.revision == 2


@pytest.mark.parametrize(
    ("mutation", "code"),
    [
        ({"generation": 2}, "RUNTIME_GENERATION_FENCED"),
        ({"producer_epoch": EPOCH_2}, "RUNTIME_PRODUCER_EPOCH_FENCED"),
        ({"worker_id": "worker-2"}, "RUNTIME_LEASE_OWNER_MISMATCH"),
    ],
)
def test_event_fences_reject_before_canonical_insertion_and_audit_without_payload(
    runtime_session_factory: sessionmaker[Session],
    mutation: dict[str, object],
    code: str,
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        event = _event(1, "running")
        batch = _batch(opened, event, **mutation)

        with pytest.raises(RuntimeFabricError) as exc_info:
            service.accept_events(batch, lease_token=opened.lease_token)

        assert exc_info.value.code == code
        assert db.scalar(select(RuntimeEventRecord)) is None
        audit = db.scalar(select(Event).where(Event.event_type == "runtime.events.rejected"))
        assert audit is not None
        assert "running" not in audit.payload_json
        assert opened.lease_token not in audit.payload_json


def test_repeated_rejections_are_aggregated_by_bounded_fingerprint(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        batch = _batch(opened, _event(1, "running"), generation=2)

        for _ in range(2):
            with pytest.raises(RuntimeFabricError) as exc_info:
                service.accept_events(batch, lease_token=opened.lease_token)
            assert exc_info.value.code == "RUNTIME_GENERATION_FENCED"

        audits = db.scalars(
            select(Event).where(Event.event_type == "runtime.events.rejected")
        ).all()

    assert len(audits) == 1
    payload = json.loads(audits[0].payload_json)
    assert payload["reason"] == "RUNTIME_GENERATION_FENCED"
    assert payload["rejection_count"] == 2


@pytest.mark.parametrize(
    ("source", "payload_schema", "code"),
    [
        ("transcript_tail", "execution.changed.v1", "RUNTIME_SOURCE_NOT_GRANTED"),
        ("provider_structured", "unknown.v1", "RUNTIME_SCHEMA_UNSUPPORTED"),
    ],
)
def test_event_schema_registry_rejects_source_spoof_and_unknown_schema(
    runtime_session_factory: sessionmaker[Session],
    source: str,
    payload_schema: str,
    code: str,
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        with pytest.raises(RuntimeFabricError) as exc_info:
            service.accept_events(
                _batch(opened, _event(1, "running", source=source, payload_schema=payload_schema)),
                lease_token=opened.lease_token,
            )

        assert exc_info.value.code == code
        assert db.scalar(select(RuntimeEventRecord)) is None


def test_event_commit_failure_rolls_back_ledger_cursor_and_projection(
    runtime_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        real_commit = db.commit

        def fail_commit() -> None:
            raise RuntimeError("injected event commit failure")

        monkeypatch.setattr(db, "commit", fail_commit)
        with pytest.raises(RuntimeError, match="injected event commit failure"):
            service.accept_events(
                _batch(opened, _event(1, "running")),
                lease_token=opened.lease_token,
            )
        monkeypatch.setattr(db, "commit", real_commit)

    with runtime_session_factory() as db:
        assert db.scalar(select(RuntimeEventRecord)) is None
        assert db.scalar(select(RuntimeStreamCursor)) is None
        projection = db.scalar(select(RuntimeProjectionRecord))
        assert projection is not None
        assert projection.revision == 0
        assert projection.execution_state == "unknown"


def test_provider_event_duplicate_across_sequence_is_idempotent(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        service.accept_events(
            _batch(opened, _event(1, "running", provider_event_id="provider-event-1")),
            lease_token=opened.lease_token,
        )
        duplicate = service.accept_events(
            _batch(
                opened,
                _event(
                    2,
                    "running",
                    event_id="producer-replay-2",
                    provider_event_id="provider-event-1",
                ),
            ),
            lease_token=opened.lease_token,
        )

        rows = db.scalars(select(RuntimeEventRecord)).all()
        projection = db.get(RuntimeProjectionRecord, opened.conversation_id)

    assert duplicate.status == "duplicate"
    assert duplicate.duplicate_sequences == (2,)
    assert duplicate.acked_through == 2
    assert len(rows) == 1
    assert projection is not None and projection.revision == 1


def test_structured_timeline_revision_cannot_be_downgraded_by_transcript_backfill(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        structured = _schema_event(
            1,
            event_type="timeline.item",
            source="provider_structured",
            payload_schema="timeline.item.v1",
            payload={
                "provider_item_id": "item-1",
                "provider_revision": 3,
                "text": "structured revision 3",
            },
        )
        transcript = _schema_event(
            2,
            event_type="timeline.item",
            source="transcript_backfill",
            payload_schema="timeline.item.v1",
            payload={
                "provider_item_id": "item-1",
                "provider_revision": None,
                "text": "older transcript",
            },
        )
        newer = _schema_event(
            3,
            event_type="timeline.item",
            source="provider_structured",
            payload_schema="timeline.item.v1",
            payload={
                "provider_item_id": "item-1",
                "provider_revision": 4,
                "text": "structured revision 4",
            },
        )

        first = service.accept_events(_batch(opened, structured), lease_token=opened.lease_token)
        second = service.accept_events(_batch(opened, transcript), lease_token=opened.lease_token)
        third = service.accept_events(_batch(opened, newer), lease_token=opened.lease_token)
        rows = db.scalars(
            select(RuntimeEventRecord).order_by(RuntimeEventRecord.producer_seq)
        ).all()

    assert first.projection_revision == 1
    assert second.projection_revision == 1
    assert third.projection_revision == 2
    assert [row.fold_status for row in rows] == ["folded", "no_projection_change", "folded"]


def test_timeline_batch_loads_all_historical_winners_once(
    runtime_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        calls: list[frozenset[str]] = []
        original = service._load_timeline_winners

        def tracked(runtime: RuntimeInstance, provider_item_ids: set[str]):
            calls.append(frozenset(provider_item_ids))
            return original(runtime, provider_item_ids)

        monkeypatch.setattr(service, "_load_timeline_winners", tracked)
        first = _schema_event(
            1,
            event_type="timeline.item",
            source="provider_structured",
            payload_schema="timeline.item.v1",
            payload={"provider_item_id": "item-1", "provider_revision": 1, "text": "one"},
        )
        second = _schema_event(
            2,
            event_type="timeline.item",
            source="provider_structured",
            payload_schema="timeline.item.v1",
            payload={"provider_item_id": "item-2", "provider_revision": 1, "text": "two"},
        )

        accepted = service.accept_events(
            _batch(opened, first, second),
            lease_token=opened.lease_token,
        )

    assert accepted.projection_revision == 2
    assert calls == [frozenset({"item-1", "item-2"})]


def test_structured_timeline_winner_survives_proven_producer_epoch_reattach(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        first = service.open(_command())
        structured = _schema_event(
            1,
            event_type="timeline.item",
            source="provider_structured",
            payload_schema="timeline.item.v1",
            payload={
                "provider_item_id": "item-cross-epoch",
                "provider_revision": 8,
                "text": "structured winner",
            },
        )
        service.accept_events(_batch(first, structured), lease_token=first.lease_token)
        reattached = service.open(
            _command(
                producer_epoch=EPOCH_2,
                previous_runtime_id=first.runtime_id,
                previous_generation=first.generation,
            ),
            previous_lease_token=first.lease_token,
        )
        transcript = _schema_event(
            1,
            event_type="timeline.item",
            source="transcript_backfill",
            payload_schema="timeline.item.v1",
            event_id="producer-event-epoch-2-transcript",
            payload={
                "provider_item_id": "item-cross-epoch",
                "provider_revision": None,
                "text": "lower authority after restart",
            },
        )

        result = service.accept_events(
            _batch(reattached, transcript, producer_epoch=EPOCH_2),
            lease_token=reattached.lease_token,
        )
        rows = db.scalars(
            select(RuntimeEventRecord).order_by(RuntimeEventRecord.received_at, RuntimeEventRecord.runtime_event_id)
        ).all()

    assert result.projection_revision == 1
    assert sorted(row.fold_status for row in rows) == ["folded", "no_projection_change"]


def test_sequence_key_reuse_with_different_content_is_rejected_without_new_ledger_row(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        service.accept_events(
            _batch(opened, _event(1, "running")),
            lease_token=opened.lease_token,
        )

        with pytest.raises(RuntimeFabricError) as exc_info:
            service.accept_events(
                _batch(opened, _event(1, "failed", event_id="producer-conflict")),
                lease_token=opened.lease_token,
            )

        rows = db.scalars(select(RuntimeEventRecord)).all()

    assert exc_info.value.code == "RUNTIME_IDEMPOTENCY_CONFLICT"
    assert len(rows) == 1


def test_projection_cas_conflict_retries_the_whole_transaction_once(
    runtime_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        real_execute = db.execute
        injected = False

        class LostCas:
            rowcount = 0

        def conflict_once(statement, *args, **kwargs):
            nonlocal injected
            if not injected and getattr(getattr(statement, "table", None), "name", None) == "runtime_projections":
                injected = True
                return LostCas()
            return real_execute(statement, *args, **kwargs)

        monkeypatch.setattr(db, "execute", conflict_once)
        result = service.accept_events(
            _batch(opened, _event(1, "running")),
            lease_token=opened.lease_token,
        )

        rows = db.scalars(select(RuntimeEventRecord)).all()
        projection = db.get(RuntimeProjectionRecord, opened.conversation_id)

    assert injected is True
    assert result.acked_through == 1
    assert len(rows) == 1
    assert projection is not None and projection.revision == 1


def test_expiry_materializes_unknown_once_with_a_new_projection_revision(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        accepted = service.accept_events(
            _batch(opened, _event(1, "running")),
            lease_token=opened.lease_token,
        )
        first_expiry = service.expire_due(now=NOW + timedelta(seconds=91))
        second_expiry = service.expire_due(now=NOW + timedelta(seconds=92))

        projection = db.get(RuntimeProjectionRecord, opened.conversation_id)
        ledger_rows = db.scalars(select(RuntimeEventRecord)).all()
        audits = db.scalars(
            select(Event).where(Event.event_type == "runtime.projection.expired")
        ).all()

    assert accepted.projection_revision == 1
    assert first_expiry == 1
    assert second_expiry == 0
    assert projection is not None
    assert projection.execution_state == "unknown"
    assert projection.revision == 2
    assert projection.execution_event_id is not None
    assert projection.execution_event_id.startswith("expiry:")
    assert len(projection.execution_event_id) <= 64
    assert len(ledger_rows) == 1
    assert len(audits) == 1
    assert "running" not in audits[0].payload_json


def test_expiry_retries_projection_cas_conflict_without_split_revision(
    runtime_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        service.accept_events(
            _batch(opened, _event(1, "running")),
            lease_token=opened.lease_token,
        )
        real_execute = db.execute
        conflicted = False

        def conflict_once(statement, *args, **kwargs):
            nonlocal conflicted
            if not conflicted and getattr(getattr(statement, "table", None), "name", None) == "runtime_projections":
                conflicted = True
                return SimpleNamespace(rowcount=0)
            return real_execute(statement, *args, **kwargs)

        monkeypatch.setattr(db, "execute", conflict_once)
        expired = service.expire_due(now=NOW + timedelta(seconds=91))
        projection = db.get(RuntimeProjectionRecord, opened.conversation_id)
        conversation = db.get(RuntimeConversation, opened.conversation_id)

    assert conflicted is True
    assert expired == 1
    assert projection is not None and projection.revision == 2
    assert conversation is not None and conversation.projection_revision == 2


def test_terminal_execution_is_not_expired(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        service.accept_events(
            _batch(opened, _event(1, "succeeded")),
            lease_token=opened.lease_token,
        )

        expired = service.expire_due(now=NOW + timedelta(days=1))
        projection = db.get(RuntimeProjectionRecord, opened.conversation_id)

    assert expired == 0
    assert projection is not None
    assert projection.execution_state == "succeeded"
    assert projection.revision == 1


@pytest.mark.parametrize(
    ("lease_token", "advance", "code"),
    [
        ("wrong-token", timedelta(), "RUNTIME_LEASE_INVALID"),
        ("rwl_first-token", timedelta(minutes=6), "RUNTIME_LEASE_EXPIRED"),
    ],
)
def test_invalid_or_expired_lease_cannot_accept_events(
    runtime_session_factory: sessionmaker[Session],
    lease_token: str,
    advance: timedelta,
    code: str,
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        service.clock = lambda: NOW + advance

        with pytest.raises(RuntimeFabricError) as exc_info:
            service.accept_events(
                _batch(opened, _event(1, "running")),
                lease_token=lease_token,
            )

        assert exc_info.value.code == code
        assert db.scalar(select(RuntimeEventRecord)) is None


def test_batch_sequence_envelope_and_count_bounds_fail_closed(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        invalid_envelope = RuntimeEventBatch(
            **{
                **_batch(opened, _event(1, "running"), _event(2, "waiting_input")).__dict__,
                "last_seq": 3,
            }
        )
        with pytest.raises(RuntimeFabricError) as envelope_error:
            service.accept_events(invalid_envelope, lease_token=opened.lease_token)
        assert envelope_error.value.code == "RUNTIME_BATCH_SEQUENCE_INVALID"

        oversized_events = tuple(_event(seq, "running") for seq in range(1, 102))
        with pytest.raises(RuntimeFabricError) as count_error:
            service.accept_events(
                _batch(opened, *oversized_events),
                lease_token=opened.lease_token,
            )
        assert count_error.value.code == "RUNTIME_BATCH_COUNT_INVALID"
        assert db.scalar(select(RuntimeEventRecord)) is None


def test_concurrent_open_has_one_generation_winner_and_one_stable_conflict(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    barrier = Barrier(2)

    def synchronize_conversation_flush(session: Session, *_args) -> None:
        if any(isinstance(item, RuntimeConversation) for item in session.new):
            barrier.wait(timeout=10)

    sqlalchemy_event.listen(Session, "before_flush", synchronize_conversation_flush)
    try:
        def attempt(token: str):
            with runtime_session_factory() as db:
                service = RuntimeFabricService(
                    db,
                    clock=lambda: NOW,
                    token_factory=lambda _prefix: token,
                )
                try:
                    return service.open(_command())
                except RuntimeFabricError as exc:
                    return exc

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(attempt, ("rwl_race-one", "rwl_race-two")))
    finally:
        sqlalchemy_event.remove(Session, "before_flush", synchronize_conversation_flush)

    winners = [outcome for outcome in outcomes if not isinstance(outcome, RuntimeFabricError)]
    conflicts = [outcome for outcome in outcomes if isinstance(outcome, RuntimeFabricError)]
    assert len(winners) == 1
    assert len(conflicts) == 1
    assert conflicts[0].code == "RUNTIME_OPEN_CONFLICT"
    with runtime_session_factory() as db:
        assert len(db.scalars(select(RuntimeConversation)).all()) == 1
        assert len(db.scalars(select(RuntimeInstance)).all()) == 1
        assert len(db.scalars(select(RuntimeProjectionRecord)).all()) == 1
        active_leases = db.scalars(
            select(RuntimeWriterLease).where(RuntimeWriterLease.revoked_at.is_(None))
        ).all()
        assert len(active_leases) == 1
        assert active_leases[0].token_hash == hash_token(winners[0].lease_token)


def test_concurrent_duplicate_batch_converges_to_one_ledger_row(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        opened = _service(db).open(_command())
    barrier = Barrier(2)

    def synchronize_cursor_flush(session: Session, *_args) -> None:
        if any(isinstance(item, RuntimeStreamCursor) for item in session.new):
            barrier.wait(timeout=10)

    sqlalchemy_event.listen(Session, "before_flush", synchronize_cursor_flush)
    try:
        def attempt(_attempt_number: int):
            with runtime_session_factory() as db:
                return RuntimeFabricService(db, clock=lambda: NOW).accept_events(
                    _batch(opened, _event(1, "running")),
                    lease_token=opened.lease_token,
                )

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(attempt, (1, 2)))
    finally:
        sqlalchemy_event.remove(Session, "before_flush", synchronize_cursor_flush)

    assert sorted(outcome.status for outcome in outcomes) == ["accepted", "duplicate"]
    assert {outcome.acked_through for outcome in outcomes} == {1}
    with runtime_session_factory() as db:
        assert len(db.scalars(select(RuntimeEventRecord)).all()) == 1
        assert len(db.scalars(select(RuntimeStreamCursor)).all()) == 1
        projection = db.get(RuntimeProjectionRecord, opened.conversation_id)
        assert projection is not None and projection.revision == 1


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("provider_scope_ref", ""),
        ("provider_conversation_ref", ""),
        ("open_idempotency_key", ""),
        ("producer_epoch", "not-a-uuid"),
        ("mode", "schedule"),
    ],
)
def test_open_validation_fails_closed_without_runtime_rows(
    runtime_session_factory: sessionmaker[Session],
    field: str,
    value: str,
) -> None:
    with runtime_session_factory() as db:
        command = _command()
        command = RuntimeOpenCommand(**{**command.__dict__, field: value})

        with pytest.raises(RuntimeFabricError):
            _service(db).open(command)

        assert db.scalar(select(RuntimeConversation)) is None
        assert db.scalar(select(RuntimeInstance)) is None
        assert db.scalar(select(RuntimeProjectionRecord)) is None
        assert db.scalar(select(RuntimeWriterLease)) is None


def test_expired_lease_is_revoked_before_new_generation_lease_is_issued(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        service.open(_command())
        service.clock = lambda: NOW + timedelta(minutes=6)
        second = service.open(_command(producer_epoch=EPOCH_2))
        leases = db.scalars(
            select(RuntimeWriterLease).order_by(RuntimeWriterLease.generation)
        ).all()

    assert second.generation == 2
    assert len(leases) == 2
    assert leases[0].revoked_at == NOW + timedelta(minutes=6)
    assert leases[0].revocation_reason == "generation_fenced"
    assert leases[1].revoked_at is None


def test_expired_same_epoch_cannot_reattach_without_a_new_generation(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        first = service.open(_command())
        service.clock = lambda: NOW + timedelta(minutes=6)
        second = service.open(_command())

    assert second.runtime_id != first.runtime_id
    assert second.generation == 2
    assert second.reattached is False


def test_provider_terminal_event_closes_runtime_and_revokes_writer_lease(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        service.accept_events(
            _batch(opened, _event(1, "succeeded")),
            lease_token=opened.lease_token,
        )
        runtime = db.get(RuntimeInstance, opened.runtime_id)
        lease = db.scalar(
            select(RuntimeWriterLease).where(RuntimeWriterLease.runtime_id == opened.runtime_id)
        )

    assert runtime is not None
    assert runtime.lifecycle_state == "terminal"
    assert runtime.ended_at == NOW
    assert runtime.terminal_reason == "provider_succeeded"
    assert lease is not None
    assert lease.revoked_at == NOW
    assert lease.revocation_reason == "runtime_terminal"


def test_terminal_runtime_open_proof_issues_only_a_revoked_replay_lease(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    next_epoch = "22222222-2222-4222-8222-222222222222"
    with runtime_session_factory() as db:
        service = RuntimeFabricService(
            db,
            clock=lambda: NOW,
            token_deriver=lambda material: hashlib.sha256(
                f"test-secret:{material}".encode("utf-8")
            ).hexdigest(),
        )
        opened = service.open(_command())
        terminal_batch = _batch(opened, _event(1, "succeeded"))
        service.accept_events(terminal_batch, lease_token=opened.lease_token)

        replay_open = service.open(
            _command(
                producer_epoch=next_epoch,
                previous_runtime_id=opened.runtime_id,
                previous_generation=opened.generation,
            ),
            previous_lease_token=opened.lease_token,
        )
        assert replay_open.runtime_id == opened.runtime_id
        assert replay_open.generation == opened.generation
        assert replay_open.reattached is True
        committed = db.scalar(
            select(RuntimeEventRecord).where(
                RuntimeEventRecord.runtime_id == opened.runtime_id,
                RuntimeEventRecord.producer_event_id == "producer-event-1",
            )
        )
        assert committed is not None
        assert committed.fold_status == "folded"
        replay_event = _event(1, "succeeded")
        replay_payload = json.dumps(
            replay_event.payload,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        assert service._same_event(
            committed,
            replay_event,
            hashlib.sha256(replay_payload.encode("utf-8")).hexdigest(),
            require_producer_id=True,
        )
        replay = service.accept_events(
            _batch(
                replay_open,
                replay_event,
                producer_epoch=next_epoch,
            ),
            lease_token=replay_open.lease_token,
        )
        replay_lease = db.scalar(
            select(RuntimeWriterLease).where(
                RuntimeWriterLease.token_hash == hash_token(replay_open.lease_token)
            )
        )
        runtimes = db.scalars(select(RuntimeInstance)).all()

    assert replay_open.runtime_id == opened.runtime_id
    assert replay_open.generation == opened.generation
    assert replay_open.reattached is True
    assert replay.status == "duplicate"
    assert replay.acked_through == 1
    assert replay_lease is not None
    assert replay_lease.revoked_at == NOW
    assert replay_lease.revocation_reason == "terminal_replay"
    assert len(runtimes) == 1


def test_historical_terminal_replay_does_not_fence_a_newer_active_generation(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    replay_epoch = "33333333-3333-4333-8333-333333333333"
    with runtime_session_factory() as db:
        service = RuntimeFabricService(
            db,
            clock=lambda: NOW,
            token_deriver=lambda material: hashlib.sha256(
                f"test-secret:{material}".encode("utf-8")
            ).hexdigest(),
        )
        first = service.open(_command())
        service.accept_events(
            _batch(first, _event(1, "succeeded")),
            lease_token=first.lease_token,
        )
        second = service.open(
            _command(
                provider_runtime_ref="provider-runtime-2",
                open_idempotency_key="open-2",
            )
        )
        assert second.generation == 2

        replay_open = service.open(
            _command(
                producer_epoch=replay_epoch,
                previous_runtime_id=first.runtime_id,
                previous_generation=first.generation,
            ),
            previous_lease_token=first.lease_token,
        )
        replay = service.accept_events(
            _batch(
                replay_open,
                _event(1, "succeeded"),
                producer_epoch=replay_epoch,
            ),
            lease_token=replay_open.lease_token,
        )
        conversation = db.get(RuntimeConversation, first.conversation_id)
        first_runtime = db.get(RuntimeInstance, first.runtime_id)
        second_runtime = db.get(RuntimeInstance, second.runtime_id)
        runtimes = db.scalars(
            select(RuntimeInstance).order_by(RuntimeInstance.generation)
        ).all()

    assert replay_open.runtime_id == first.runtime_id
    assert replay_open.generation == 1
    assert replay_open.reattached is True
    assert replay.status == "duplicate"
    assert conversation is not None and conversation.active_generation == 2
    assert first_runtime is not None and first_runtime.lifecycle_state == "terminal"
    assert second_runtime is not None and second_runtime.lifecycle_state == "active"
    assert len(runtimes) == 2


def test_terminal_batch_replay_after_ack_loss_returns_the_committed_ack(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        terminal_batch = _batch(opened, _event(1, "succeeded"))
        accepted = service.accept_events(terminal_batch, lease_token=opened.lease_token)

        replay = service.accept_events(terminal_batch, lease_token=opened.lease_token)

        rows = db.scalars(select(RuntimeEventRecord)).all()
        runtime = db.get(RuntimeInstance, opened.runtime_id)

    assert accepted.status == "accepted"
    assert replay.status == "duplicate"
    assert replay.acked_through == 1
    assert replay.duplicate_sequences == (1,)
    assert len(rows) == 1
    assert runtime is not None and runtime.lifecycle_state == "terminal"


def test_second_batch_cannot_resume_a_terminal_generation(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        service.accept_events(
            _batch(opened, _event(1, "succeeded")),
            lease_token=opened.lease_token,
        )

        with pytest.raises(RuntimeFabricError) as exc_info:
            service.accept_events(
                _batch(opened, _event(2, "running")),
                lease_token=opened.lease_token,
            )

    assert exc_info.value.code == "RUNTIME_GENERATION_FENCED"


@pytest.mark.parametrize("clock_skew", [timedelta(days=-1), timedelta(days=1)])
def test_worker_clock_skew_is_provenance_only_and_cannot_extend_server_ttl(
    runtime_session_factory: sessionmaker[Session],
    clock_skew: timedelta,
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        event = RuntimeEventInput(
            **{
                **_event(1, "running").__dict__,
                "provider_at": NOW + clock_skew,
                "observed_at": NOW + clock_skew,
            }
        )
        service.accept_events(
            _batch(opened, event),
            lease_token=opened.lease_token,
        )
        row = db.scalar(select(RuntimeEventRecord))
        projection = db.get(RuntimeProjectionRecord, opened.conversation_id)

    assert row is not None
    assert row.provider_at == NOW + clock_skew
    assert row.observed_at == NOW + clock_skew
    assert row.received_at == NOW
    assert row.expires_at == NOW + timedelta(seconds=90)
    assert row.clock_skewed is False
    assert projection is not None
    assert projection.execution_valid_until == NOW + timedelta(seconds=90)


@pytest.mark.parametrize("clock_skew", [timedelta(days=-2), timedelta(days=2)])
def test_unreasonable_worker_clock_skew_is_retained_with_a_diagnostic(
    runtime_session_factory: sessionmaker[Session],
    clock_skew: timedelta,
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        event = RuntimeEventInput(
            **{
                **_event(1, "running").__dict__,
                "provider_at": NOW + clock_skew,
                "observed_at": NOW + clock_skew,
            }
        )
        service.accept_events(_batch(opened, event), lease_token=opened.lease_token)
        row = db.scalar(select(RuntimeEventRecord))
        projection = db.get(RuntimeProjectionRecord, opened.conversation_id)

    assert row is not None and row.clock_skewed is True
    assert row.provider_at == NOW + clock_skew
    assert row.observed_at == NOW + clock_skew
    assert row.expires_at == NOW + timedelta(seconds=90)
    assert projection is not None
    assert projection.execution_valid_until == NOW + timedelta(seconds=90)


def test_sparse_gap_window_is_bounded_before_insertion(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())

        result = service.accept_events(
            _batch(opened, _event(257, "running")),
            lease_token=opened.lease_token,
        )

        assert result.status == "resync_required"
        assert result.acked_through == 0
        assert db.scalar(select(RuntimeEventRecord)) is None
        assert db.scalar(select(RuntimeStreamCursor)) is None


@pytest.mark.parametrize(
    ("event", "column", "value"),
    [
        (
            _schema_event(
                1,
                event_type="attention.changed",
                source="provider_structured",
                payload_schema="attention.changed.v1",
                payload={"attention_kind": "permission", "request_id": "request-1"},
            ),
            "attention_kind_state",
            "permission",
        ),
        (
            _schema_event(
                1,
                event_type="connectivity.changed",
                source="runtime_heartbeat",
                payload_schema="connectivity.changed.v1",
                payload={"connectivity": "online"},
            ),
            "connectivity_state",
            "online",
        ),
        (
            _schema_event(
                1,
                event_type="health.changed",
                source="adapter_diagnostic",
                payload_schema="health.changed.v1",
                payload={"health": "healthy"},
            ),
            "health_state",
            "healthy",
        ),
    ],
)
def test_registered_state_schemas_fold_through_the_same_transaction(
    runtime_session_factory: sessionmaker[Session],
    event: RuntimeEventInput,
    column: str,
    value: str,
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        result = service.accept_events(
            _batch(opened, event),
            lease_token=opened.lease_token,
        )
        projection = db.get(RuntimeProjectionRecord, opened.conversation_id)
        row = db.scalar(select(RuntimeEventRecord))

    assert result.projection_revision == 1
    assert projection is not None
    assert getattr(projection, column) == value
    assert getattr(projection, column.replace("_state", "_event_id")) == row.runtime_event_id
    if column == "attention_kind_state":
        assert projection.attention_ack_state == "unseen"
        assert projection.attention_request_id == "request-1"


def test_concurrent_server_attention_ack_converges_idempotently(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        service.accept_events(
            _batch(
                opened,
                _schema_event(
                    1,
                    event_type="attention.changed",
                    source="provider_structured",
                    payload_schema="attention.changed.v1",
                    payload={"attention_kind": "permission", "request_id": "request-1"},
                ),
            ),
            lease_token=opened.lease_token,
        )

    start = Barrier(2)

    def acknowledge(actor_id: str) -> bool:
        with runtime_session_factory() as db:
            start.wait()
            changed = RuntimeFabricService(db, clock=lambda: NOW).record_server_state(
                space_id="spc-runtime",
                compat_session_id="legacy-session",
                actor_id=actor_id,
                field="attention_ack",
                value="seen",
                source="human_ack",
                request_id="request-1",
            )
            db.commit()
            return changed

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(acknowledge, ("user-1", "user-2")))

    with runtime_session_factory() as db:
        projection = db.get(RuntimeProjectionRecord, opened.conversation_id)
        server_rows = db.scalars(
            select(RuntimeEventRecord).where(
                RuntimeEventRecord.payload_schema == "server.attention_ack.v1"
            )
        ).all()

    assert len(outcomes) == 2
    assert projection is not None
    assert projection.attention_ack_state == "seen"
    assert projection.revision == 2
    assert len(server_rows) == 1


def test_matching_attention_resolution_changes_only_the_active_request(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        service.accept_events(
            _batch(
                opened,
                _schema_event(
                    1,
                    event_type="attention.changed",
                    source="provider_structured",
                    payload_schema="attention.changed.v1",
                    payload={"attention_kind": "permission", "request_id": "request-1"},
                ),
            ),
            lease_token=opened.lease_token,
        )
        service.accept_events(
            _batch(
                opened,
                _schema_event(
                    2,
                    event_type="attention.changed",
                    source="provider_structured",
                    payload_schema="attention.changed.v1",
                    payload={"attention_kind": "none", "request_id": "request-1"},
                ),
            ),
            lease_token=opened.lease_token,
        )
        projection = db.get(RuntimeProjectionRecord, opened.conversation_id)

    assert projection is not None
    assert projection.attention_kind_state == "none"
    assert projection.attention_ack_state == "resolved"
    assert projection.attention_request_id == "request-1"
    assert projection.revision == 2


def test_registered_capability_schema_persists_typed_winner_and_expires_to_unknown(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        accepted = service.accept_events(
            _batch(
                opened,
                _schema_event(
                    1,
                    event_type="capability.changed",
                    source="provider_structured",
                    payload_schema="capability.changed.v1",
                    payload={
                        "capability_key": "permission_events",
                        "availability": "known",
                        "value": True,
                    },
                ),
            ),
            lease_token=opened.lease_token,
        )
        capability = db.get(
            RuntimeCapability,
            ("spc-runtime", opened.runtime_id, opened.generation, "permission_events"),
        )
        assert capability is not None
        accepted_value_json = capability.value_json
        accepted_value_type = capability.value_type
        accepted_availability = capability.availability
        accepted_valid_until = capability.valid_until
        expired = service.expire_due(now=NOW + timedelta(minutes=6))
        db.expire_all()
        capability_after = db.get(
            RuntimeCapability,
            ("spc-runtime", opened.runtime_id, opened.generation, "permission_events"),
        )
        projection = db.get(RuntimeProjectionRecord, opened.conversation_id)

    assert accepted.projection_revision == 1
    assert accepted_value_json == "true"
    assert accepted_value_type == "boolean"
    assert accepted_availability == "known"
    assert accepted_valid_until == NOW + timedelta(minutes=5)
    assert expired == 1
    assert capability_after is not None
    assert capability_after.value_json == "null"
    assert capability_after.availability == "unknown"
    assert projection is not None and projection.revision == 2


def test_unregistered_capability_key_is_rejected_before_ledger_insertion(
    runtime_session_factory: sessionmaker[Session],
) -> None:
    with runtime_session_factory() as db:
        service = _service(db)
        opened = service.open(_command())
        with pytest.raises(RuntimeFabricError) as exc_info:
            service.accept_events(
                _batch(
                    opened,
                    _schema_event(
                        1,
                        event_type="capability.changed",
                        source="provider_structured",
                        payload_schema="capability.changed.v1",
                        payload={
                            "capability_key": "arbitrary_ui_string",
                            "availability": "known",
                            "value": True,
                        },
                    ),
                ),
                lease_token=opened.lease_token,
            )

        assert exc_info.value.code == "RUNTIME_CAPABILITY_UNREGISTERED"
        assert db.scalar(select(RuntimeEventRecord)) is None
        assert db.scalar(select(RuntimeCapability)) is None
