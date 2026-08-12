from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from typing import Any, Callable, Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.audit import write_event
from app.core.json import loads_json
from app.core.runtime_fabric import (
    CapabilityEvent,
    RuntimeEvent,
    TimelineItemEvent,
    TimelineItemState,
    reduce_capability,
    reduce_event,
    reduce_timeline_item,
)
from app.models import (
    AgentSession,
    AgentTimeline,
    Event,
    RuntimeConversation,
    RuntimeEventRecord,
    RuntimeInstance,
    RuntimeProjectionRecord,
    RuntimeStreamCursor,
    RuntimeWriterLease,
    Worker,
    new_id,
    utcnow,
)
from app.runtime_fabric_service import (
    CAPABILITY_REGISTRY,
    CAPABILITY_SCHEMA,
    RuntimeFabricLimits,
    RuntimeFabricService,
)


TIMELINE_SCHEMA = "timeline.item.v1"
LEGACY_ADAPTER = "legacy-compat"
LEGACY_PROTOCOL = "compat-shadow-v1"
LEGACY_TIMELINE_TEXT_BYTES = 16 * 1024


class RuntimeCompatibilityError(RuntimeError):
    pass


@dataclass(frozen=True)
class CompatibilityTarget:
    conversation: RuntimeConversation
    runtime: RuntimeInstance
    projection: RuntimeProjectionRecord
    producer_epoch: str
    writer_producer_epoch: str


def _utc_naive(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _bounded_text(value: str, max_bytes: int = LEGACY_TIMELINE_TEXT_BYTES) -> str:
    encoded = value.encode("utf-8")
    if len(encoded) <= max_bytes:
        return value
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def run_shadow_operation(
    db: Session,
    *,
    enabled: bool,
    space_id: str | None,
    worker_id: str,
    operation: str,
    callback: Callable[[], None],
) -> None:
    if not enabled or space_id is None:
        return
    try:
        with db.begin_nested():
            callback()
    except Exception as exc:
        try:
            with db.begin_nested():
                db.add(
                    Event(
                        space_id=space_id,
                        actor_type="system",
                        actor_id="runtime-shadow",
                        source_type="runtime",
                        source_id=worker_id[:180],
                        event_type="runtime.shadow.failed",
                        level="warning",
                        payload_json=json.dumps(
                            {
                                "operation": operation[:64],
                                "error_type": type(exc).__name__[:64],
                            },
                            separators=(",", ":"),
                            sort_keys=True,
                        ),
                    )
                )
        except Exception:
            # Shadow diagnostics are best-effort and never own the legacy transaction.
            pass


class RuntimeCompatibilityService:
    def __init__(
        self,
        db: Session,
        *,
        clock: Callable[[], datetime] = utcnow,
        limits: RuntimeFabricLimits = RuntimeFabricLimits(),
    ) -> None:
        self.db = db
        self.clock = clock
        self.limits = limits
        self.fabric = RuntimeFabricService(db, clock=clock, limits=limits)

    def observe_session(self, session: AgentSession) -> None:
        target = self._ensure_target(session)
        now = self.clock()
        execution = session.execution_status or "unknown"
        self._append_state(
            target,
            field="execution",
            value=execution,
            observed_at=session.execution_status_observed_at or session.last_activity_at,
            now=now,
        )
        self._append_state(
            target,
            field="connectivity",
            value="online",
            observed_at=session.last_activity_at,
            now=now,
        )
        if session.attention_status in {"unseen", "seen"}:
            attention_kind = {
                "approval": "permission",
                "failure": "failure",
                "completion": "completion",
            }.get(session.attention_reason or "", "user_input")
            self._append_state(
                target,
                field="attention_kind",
                value=attention_kind,
                observed_at=session.attention_changed_at,
                now=now,
                request_id=f"legacy:{session.session_id}:{attention_kind}"[:160],
            )

    def observe_timeline(
        self,
        session: AgentSession,
        items: Iterable[AgentTimeline],
        *,
        replace: bool,
    ) -> None:
        target = self._ensure_target(session)
        now = self.clock()
        for item in items:
            detail = loads_json(item.payload_json, {})
            provider_item_id = str(detail.get("provider_item_id") or f"legacy-seq:{item.seq}")[:320]
            raw_revision = detail.get("provider_revision")
            provider_revision = raw_revision if isinstance(raw_revision, int) and raw_revision >= 0 else None
            self._append_timeline(
                target,
                provider_item_id=provider_item_id,
                provider_revision=provider_revision,
                text=_bounded_text(item.text or ""),
                observed_at=item.created_at,
                now=now,
                source="legacy_replace",
            )

    def observe_provider_snapshots(self, worker: Worker, snapshots: Iterable[Any]) -> None:
        if worker.space_id is None:
            return
        for snapshot in snapshots:
            backend = str(snapshot.backend).strip().lower()
            targets = self._targets_for_worker_provider(worker, backend)
            if not targets:
                continue
            observed_at = _utc_naive(snapshot.fetched_at)
            features = snapshot.features if isinstance(snapshot.features, dict) else {}
            for capability_key in sorted(CAPABILITY_REGISTRY):
                value = features.get(capability_key)
                if not isinstance(value, bool):
                    continue
                for target in targets:
                    self._append_capability(
                        target,
                        capability_key=capability_key,
                        value=value,
                        observed_at=observed_at,
                        now=self.clock(),
                    )

    def _ensure_target(self, session: AgentSession) -> CompatibilityTarget:
        if session.space_id is None:
            raise RuntimeCompatibilityError("legacy session has no tenant binding")
        provider = session.backend.strip().lower()
        scope = f"legacy-worker:{session.worker_id}"
        provider_ref = session.runtime_session_ref
        by_compat = self.db.scalar(
            select(RuntimeConversation).where(
                RuntimeConversation.space_id == session.space_id,
                RuntimeConversation.compat_session_id == session.session_id,
            )
        )
        by_provider = self.db.scalar(
            select(RuntimeConversation).where(
                RuntimeConversation.space_id == session.space_id,
                RuntimeConversation.provider == provider,
                RuntimeConversation.provider_scope_ref == scope,
                RuntimeConversation.provider_conversation_ref == provider_ref,
            )
        )
        if by_compat is not None and by_provider is not None and by_compat.conversation_id != by_provider.conversation_id:
            raise RuntimeCompatibilityError("legacy compatibility identity conflict")
        conversation = by_compat or by_provider
        if conversation is not None and (
            conversation.provider != provider
            or conversation.compat_session_id != session.session_id
        ):
            raise RuntimeCompatibilityError("legacy compatibility identity conflict")
        now = self.clock()
        if conversation is None:
            conversation = RuntimeConversation(
                conversation_id=new_id("cnv"),
                space_id=session.space_id,
                provider=provider,
                provider_scope_ref=scope,
                provider_conversation_ref=provider_ref,
                compat_session_id=session.session_id,
                active_generation=1,
                projection_revision=0,
                created_at=now,
                updated_at=now,
            )
            self.db.add(conversation)
            runtime = RuntimeInstance(
                runtime_id=new_id("rtm"),
                space_id=session.space_id,
                conversation_id=conversation.conversation_id,
                generation=1,
                owner_worker_id=session.worker_id,
                provider_runtime_ref=provider_ref,
                adapter_name=LEGACY_ADAPTER,
                adapter_version="1",
                protocol_version=LEGACY_PROTOCOL,
                lifecycle_state="active",
                started_at=now,
                last_seen_at=now,
            )
            projection = RuntimeProjectionRecord(
                conversation_id=conversation.conversation_id,
                space_id=session.space_id,
                runtime_id=runtime.runtime_id,
                generation=1,
                revision=0,
                created_at=now,
                updated_at=now,
            )
            self.db.add_all([runtime, projection])
            self.db.flush()
            return CompatibilityTarget(conversation, runtime, projection, scope, scope)

        runtime = self.db.scalar(
            select(RuntimeInstance).where(
                RuntimeInstance.space_id == session.space_id,
                RuntimeInstance.conversation_id == conversation.conversation_id,
                RuntimeInstance.lifecycle_state == "active",
            )
        )
        if runtime is None:
            raise RuntimeCompatibilityError("legacy observation cannot reopen a closed generation")
        if (
            runtime.adapter_name == LEGACY_ADAPTER
            and conversation.provider_conversation_ref != provider_ref
        ):
            raise RuntimeCompatibilityError("legacy compatibility identity conflict")
        if runtime.owner_worker_id != session.worker_id:
            raise RuntimeCompatibilityError("legacy observation worker does not own the active generation")
        projection = self.db.get(RuntimeProjectionRecord, conversation.conversation_id)
        if projection is None or projection.runtime_id != runtime.runtime_id:
            raise RuntimeCompatibilityError("legacy observation projection is not active")
        runtime.last_seen_at = now
        lease = self.db.scalar(
            select(RuntimeWriterLease).where(
                RuntimeWriterLease.space_id == session.space_id,
                RuntimeWriterLease.runtime_id == runtime.runtime_id,
                RuntimeWriterLease.revoked_at.is_(None),
            )
        )
        writer_producer_epoch = lease.owner_producer_epoch if lease is not None else scope
        return CompatibilityTarget(conversation, runtime, projection, scope, writer_producer_epoch)

    def _targets_for_worker_provider(self, worker: Worker, provider: str) -> list[CompatibilityTarget]:
        conversations = self.db.scalars(
            select(RuntimeConversation).where(
                RuntimeConversation.space_id == worker.space_id,
                RuntimeConversation.provider == provider,
            )
        ).all()
        targets: list[CompatibilityTarget] = []
        for conversation in conversations:
            session = self.db.scalar(
                select(AgentSession).where(
                    AgentSession.space_id == worker.space_id,
                    AgentSession.session_id == conversation.compat_session_id,
                    AgentSession.worker_id == worker.worker_id,
                )
            )
            if session is not None:
                targets.append(self._ensure_target(session))
        return targets

    def _append_state(
        self,
        target: CompatibilityTarget,
        *,
        field: str,
        value: str,
        observed_at: datetime | None,
        now: datetime,
        request_id: str | None = None,
    ) -> None:
        schemas = {
            "execution": ("execution.changed", "execution.changed.v1", "execution"),
            "attention_kind": ("attention.changed", "attention.changed.v1", "attention_kind"),
            "connectivity": ("connectivity.changed", "connectivity.changed.v1", "connectivity"),
        }
        event_type, payload_schema, payload_key = schemas[field]
        payload: dict[str, Any] = {payload_key: value}
        if request_id is not None:
            payload["request_id"] = request_id
        stream_id = f"legacy-{field}"
        row, sequence = self._new_event(
            target,
            stream_id=stream_id,
            event_type=event_type,
            source="legacy_discovery",
            payload_schema=payload_schema,
            payload=payload,
            observed_at=observed_at,
            expires_at=now + timedelta(seconds=self.limits.state_ttl_seconds),
            received_at=now,
        )
        current = self.fabric._load_domain_projection(
            target.projection,
            target.writer_producer_epoch,
        )
        current_field = getattr(current, field)
        self._record_mismatch(
            target,
            field=field,
            canonical_source=current_field.source,
            canonical_value=current_field.value,
            legacy_value=value,
            legacy_source="legacy_discovery",
        )
        reduction = reduce_event(
            current,
            RuntimeEvent(
                event_id=row.runtime_event_id,
                generation=target.runtime.generation,
                producer_epoch=target.producer_epoch,
                stream_id=stream_id,
                producer_seq=sequence,
                field=field,
                value=value,
                source="legacy_discovery",
                received_at=now,
                observed_at=_utc_naive(observed_at),
                valid_until=row.expires_at,
                request_id=request_id,
            ),
            now=now,
        )
        self._finish_reduction(target, row, reduction.projection, reduction.decision, now)

    def _append_capability(
        self,
        target: CompatibilityTarget,
        *,
        capability_key: str,
        value: bool,
        observed_at: datetime | None,
        now: datetime,
    ) -> None:
        payload = {"capability_key": capability_key, "availability": "known", "value": value}
        stream_id = "legacy-capabilities"
        row, sequence = self._new_event(
            target,
            stream_id=stream_id,
            event_type="capability.changed",
            source="configured_fallback",
            payload_schema=CAPABILITY_SCHEMA,
            payload=payload,
            observed_at=observed_at,
            expires_at=now + timedelta(seconds=self.limits.capability_ttl_seconds),
            received_at=now,
        )
        current = self.fabric._load_domain_projection(
            target.projection,
            target.writer_producer_epoch,
        )
        existing = next(
            (item for item in current.capabilities if item.capability_key == capability_key),
            None,
        )
        self._record_mismatch(
            target,
            field=f"capability:{capability_key}",
            canonical_source=existing.source if existing is not None else None,
            canonical_value=(existing.availability, existing.value) if existing is not None else None,
            legacy_value=("known", value),
            legacy_source="configured_fallback",
        )
        reduction = reduce_capability(
            current,
            CapabilityEvent(
                event_id=row.runtime_event_id,
                generation=target.runtime.generation,
                producer_epoch=target.producer_epoch,
                stream_id=stream_id,
                producer_seq=sequence,
                capability_key=capability_key,
                value=value,
                availability="known",
                source="configured_fallback",
                received_at=now,
                observed_at=_utc_naive(observed_at),
                valid_until=row.expires_at,
            ),
            now=now,
        )
        self._finish_reduction(target, row, reduction.projection, reduction.decision, now)

    def _append_timeline(
        self,
        target: CompatibilityTarget,
        *,
        provider_item_id: str,
        provider_revision: int | None,
        text: str,
        observed_at: datetime | None,
        now: datetime,
        source: str,
    ) -> None:
        payload = {
            "provider_item_id": provider_item_id,
            "provider_revision": provider_revision,
            "text": text,
        }
        stream_id = "legacy-timeline"
        current = self._timeline_winner(target, provider_item_id)
        row, sequence = self._new_event(
            target,
            stream_id=stream_id,
            event_type="timeline.item",
            source=source,
            payload_schema=TIMELINE_SCHEMA,
            payload=payload,
            observed_at=observed_at,
            expires_at=None,
            received_at=now,
        )
        event = TimelineItemEvent(
            event_id=row.runtime_event_id,
            generation=target.runtime.generation,
            producer_epoch=target.producer_epoch,
            stream_id=stream_id,
            producer_seq=sequence,
            provider_item_id=provider_item_id,
            provider_revision=provider_revision,
            text=text,
            source=source,
            received_at=now,
            observed_at=_utc_naive(observed_at),
        )
        self._record_mismatch(
            target,
            field="timeline",
            canonical_source=current.source if current is not None else None,
            canonical_value=current.text if current is not None else None,
            legacy_value=text,
            legacy_source="legacy_replace",
        )
        reduction = reduce_timeline_item(
            current,
            event,
            generation=target.runtime.generation,
            writer_producer_epoch=target.writer_producer_epoch,
        )
        if reduction.decision == "applied":
            target.projection.revision += 1
            target.projection.updated_at = now
            target.conversation.projection_revision = target.projection.revision
            target.conversation.updated_at = now
            row.fold_status = "folded"
            row.projection_revision_applied = target.projection.revision
        else:
            row.fold_status = "no_projection_change"

    def _timeline_winner(
        self,
        target: CompatibilityTarget,
        provider_item_id: str,
    ) -> TimelineItemState | None:
        current: TimelineItemState | None = None
        rows = self.db.scalars(
            select(RuntimeEventRecord)
            .where(
                RuntimeEventRecord.space_id == target.runtime.space_id,
                RuntimeEventRecord.runtime_id == target.runtime.runtime_id,
                RuntimeEventRecord.generation == target.runtime.generation,
                RuntimeEventRecord.payload_schema == TIMELINE_SCHEMA,
            )
            .order_by(RuntimeEventRecord.received_at, RuntimeEventRecord.runtime_event_id)
        ).all()
        for row in rows:
            payload = json.loads(row.payload_json)
            if payload.get("provider_item_id") != provider_item_id:
                continue
            result = reduce_timeline_item(
                current,
                TimelineItemEvent(
                    event_id=row.runtime_event_id,
                    generation=row.generation,
                    producer_epoch=row.producer_epoch,
                    stream_id=row.stream_id,
                    producer_seq=row.producer_seq,
                    provider_item_id=provider_item_id,
                    provider_revision=payload.get("provider_revision"),
                    text=str(payload.get("text") or ""),
                    source=row.source,
                    received_at=row.received_at,
                    observed_at=row.observed_at,
                ),
                generation=target.runtime.generation,
                # Historical rows were accepted while their own producer epoch
                # held the lease. A proven restart must not erase that authority
                # when compatibility observations replay the ledger later.
                writer_producer_epoch=row.producer_epoch,
            )
            current = result.item
        return current

    def _new_event(
        self,
        target: CompatibilityTarget,
        *,
        stream_id: str,
        event_type: str,
        source: str,
        payload_schema: str,
        payload: dict[str, Any],
        observed_at: datetime | None,
        expires_at: datetime | None,
        received_at: datetime,
    ) -> tuple[RuntimeEventRecord, int]:
        cursor = self.db.scalar(
            select(RuntimeStreamCursor).where(
                RuntimeStreamCursor.space_id == target.runtime.space_id,
                RuntimeStreamCursor.runtime_id == target.runtime.runtime_id,
                RuntimeStreamCursor.producer_epoch == target.producer_epoch,
                RuntimeStreamCursor.stream_id == stream_id,
            )
        )
        if cursor is None:
            cursor = RuntimeStreamCursor(
                cursor_id=new_id("rsc"),
                space_id=target.runtime.space_id,
                runtime_id=target.runtime.runtime_id,
                producer_epoch=target.producer_epoch,
                stream_id=stream_id,
                acked_through=0,
                highest_seen=0,
                pending_count=0,
                pending_bytes=0,
                cursor_revision=0,
                created_at=received_at,
                updated_at=received_at,
            )
            self.db.add(cursor)
            self.db.flush()
        sequence = cursor.highest_seen + 1
        payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        payload_bytes = len(payload_json.encode("utf-8"))
        if payload_bytes > self.limits.max_event_bytes:
            raise RuntimeCompatibilityError("legacy observation exceeds the event bound")
        digest = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
        identity = hashlib.sha256(
            f"{target.runtime.runtime_id}|{target.producer_epoch}|{stream_id}|{sequence}|{digest}".encode("utf-8")
        ).hexdigest()
        row = RuntimeEventRecord(
            runtime_event_id=new_id("rte"),
            producer_event_id=f"legacy-{identity}",
            space_id=target.runtime.space_id,
            conversation_id=target.conversation.conversation_id,
            runtime_id=target.runtime.runtime_id,
            generation=target.runtime.generation,
            producer_epoch=target.producer_epoch,
            stream_id=stream_id,
            producer_seq=sequence,
            provider_event_id=None,
            event_type=event_type,
            source=source,
            payload_schema=payload_schema,
            provider_at=None,
            observed_at=_utc_naive(observed_at),
            received_at=received_at,
            expires_at=expires_at,
            payload_json=payload_json,
            payload_sha256=digest,
            payload_bytes=payload_bytes,
            fold_status="pending_gap",
            projection_revision_applied=None,
        )
        self.db.add(row)
        cursor.acked_through = sequence
        cursor.highest_seen = sequence
        cursor.cursor_revision += 1
        cursor.updated_at = received_at
        self.db.flush()
        return row, sequence

    def _finish_reduction(
        self,
        target: CompatibilityTarget,
        row: RuntimeEventRecord,
        domain_projection: Any,
        decision: str,
        now: datetime,
    ) -> None:
        if decision != "applied":
            row.fold_status = "no_projection_change"
            return
        for key, value in self.fabric._projection_values(domain_projection, now).items():
            setattr(target.projection, key, value)
        self.fabric._sync_capabilities(
            domain_projection,
            space_id=target.runtime.space_id,
            runtime_id=target.runtime.runtime_id,
            generation=target.runtime.generation,
            updated_at=now,
        )
        target.conversation.projection_revision = domain_projection.revision
        target.conversation.updated_at = now
        row.fold_status = "folded"
        row.projection_revision_applied = domain_projection.revision

    def _record_mismatch(
        self,
        target: CompatibilityTarget,
        *,
        field: str,
        canonical_source: str | None,
        canonical_value: Any,
        legacy_value: Any,
        legacy_source: str,
    ) -> None:
        if canonical_source in {None, "legacy_discovery", "legacy_replace", "configured_fallback"}:
            return
        if canonical_value == legacy_value:
            return
        write_event(
            self.db,
            space_id=target.runtime.space_id,
            actor_type="system",
            actor_id="runtime-shadow",
            source_type="runtime",
            source_id=target.conversation.conversation_id,
            event_type="runtime.shadow.mismatch",
            level="warning",
            payload={
                "classification": "field_value",
                "field": field[:120],
                "canonical_source": canonical_source[:64],
                "legacy_source": legacy_source[:64],
                "generation": target.runtime.generation,
                "projection_revision": target.projection.revision,
            },
        )
