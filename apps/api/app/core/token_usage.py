from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime, timedelta
import logging
from threading import Event as ThreadEvent, Lock, Thread
from typing import Any
import weakref

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.models import utcnow

logger = logging.getLogger("agenthub.token-usage")

DEFAULT_TOKEN_USAGE_WINDOW_SECONDS = 295.0
DEFAULT_TOKEN_USAGE_MAX_ENTRIES = 16384
DEFAULT_TOKEN_USAGE_POLL_SECONDS = 0.5
DEFAULT_TOKEN_USAGE_COALESCE_DELAY_SECONDS = 0.05

_ACTIVE_RECORDERS_LOCK = Lock()
_ACTIVE_RECORDERS: weakref.WeakSet["TokenUsageRecorder"] = weakref.WeakSet()

_UPDATE_LAST_USED_SQL = text(
    "UPDATE access_tokens "
    "SET last_used_at = :seen_at "
    "WHERE id = :id "
    "AND revoked_at IS NULL "
    "AND (last_used_at IS NULL OR last_used_at < :seen_at)"
)


class TokenUsageRecorder:
    """Bounded in-memory coalescer that persists PAT last_used_at off the request path."""

    def __init__(
        self,
        session_factory: Callable[[], Session] | sessionmaker[Session],
        *,
        engine: Engine | None = None,
        window_seconds: float = DEFAULT_TOKEN_USAGE_WINDOW_SECONDS,
        max_entries: int = DEFAULT_TOKEN_USAGE_MAX_ENTRIES,
        poll_interval_seconds: float = DEFAULT_TOKEN_USAGE_POLL_SECONDS,
        coalesce_delay_seconds: float = DEFAULT_TOKEN_USAGE_COALESCE_DELAY_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self._engine = engine
        self._window_seconds = max(1.0, float(window_seconds))
        self._max_entries = max(64, int(max_entries))
        self._poll_interval_seconds = max(0.05, float(poll_interval_seconds))
        self._coalesce_delay_seconds = max(0.0, float(coalesce_delay_seconds))
        self._lock = Lock()
        # token_id -> (max_seen_at, due_at)
        self._pending: OrderedDict[str, tuple[datetime, datetime]] = OrderedDict()
        # token_id -> last_flushed_seen_at
        self._last_flushed: OrderedDict[str, datetime] = OrderedDict()
        self._wake_event = ThreadEvent()
        self._stop_event = ThreadEvent()
        self._thread: Thread | None = None
        self.flush_attempts = 0
        self.flush_errors = 0
        self.rows_updated = 0
        with _ACTIVE_RECORDERS_LOCK:
            _ACTIVE_RECORDERS.add(self)

    @property
    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def matches_target(self, target: Any) -> bool:
        if target is self:
            return True
        if self._engine is not None and target is self._engine:
            return True
        if target is self._session_factory:
            return True
        bound_engine = getattr(self._session_factory, "kw", {}).get("bind")
        if bound_engine is not None and target is bound_engine:
            return True
        return False

    def record(self, token_id: str, seen_at: datetime | None = None) -> None:
        if not token_id:
            return
        observed = seen_at or utcnow()
        should_wake = False
        window = timedelta(seconds=self._window_seconds)
        with self._lock:
            last_flushed = self._last_flushed.get(token_id)
            if last_flushed is not None and observed <= last_flushed:
                return
            existing = self._pending.get(token_id)
            if existing is not None:
                prev_seen, prev_due = existing
                next_seen = observed if observed > prev_seen else prev_seen
                next_due = prev_due
                if last_flushed is None or next_seen >= last_flushed + window:
                    if observed < next_due:
                        next_due = observed
                    should_wake = True
                self._pending[token_id] = (next_seen, next_due)
                self._pending.move_to_end(token_id)
            else:
                if len(self._pending) >= self._max_entries:
                    self._pending.popitem(last=False)
                if last_flushed is None or observed >= last_flushed + window:
                    due_at = observed
                    should_wake = True
                else:
                    due_at = last_flushed + window
                    if not self._pending or all(due_at < cur_due for _s, cur_due in self._pending.values()):
                        should_wake = True
                self._pending[token_id] = (observed, due_at)
        if should_wake:
            self._wake_event.set()

    def flush_due(self, *, now: datetime | None = None) -> int:
        return self.flush(force=False, now=now)

    def flush(self, *, force: bool = True, now: datetime | None = None) -> int:
        effective_now = now or utcnow()
        due_batch: list[tuple[str, datetime, datetime]] = []
        with self._lock:
            if not self._pending:
                return 0
            remaining: OrderedDict[str, tuple[datetime, datetime]] = OrderedDict()
            for token_id, (seen_at, due_at) in self._pending.items():
                if force or due_at <= effective_now:
                    due_batch.append((token_id, seen_at, due_at))
                else:
                    remaining[token_id] = (seen_at, due_at)
            if not due_batch:
                return 0
            self._pending = remaining

        updated_rows = 0
        try:
            with self._session_factory() as db:
                bind = db.get_bind()
                if bind is not None and bind.dialect.name == "sqlite":
                    qo_row = db.execute(text("PRAGMA query_only")).first()
                    if qo_row is not None and int(qo_row[0] or 0) == 1:
                        return 0
                self.flush_attempts += 1
                for token_id, seen_at, _due_at in due_batch:
                    res = db.execute(
                        _UPDATE_LAST_USED_SQL,
                        {"id": token_id, "seen_at": seen_at},
                    )
                    updated_rows += int(res.rowcount or 0)
                db.commit()
        except OperationalError as exc:
            self.flush_errors += 1
            logger.debug("Deferred token last_used_at flush after OperationalError: %s", exc)
            retry_due = effective_now + timedelta(seconds=min(5.0, self._window_seconds))
            with self._lock:
                for token_id, seen_at, orig_due in due_batch:
                    current = self._pending.get(token_id)
                    if current is not None:
                        cur_seen, cur_due = current
                        merged_seen = seen_at if seen_at > cur_seen else cur_seen
                        merged_due = min(cur_due, max(orig_due, retry_due))
                        self._pending[token_id] = (merged_seen, merged_due)
                    else:
                        if len(self._pending) >= self._max_entries:
                            self._pending.popitem(last=False)
                        self._pending[token_id] = (seen_at, max(orig_due, retry_due))
            return 0
        except Exception:
            self.flush_errors += 1
            logger.warning("Unexpected error flushing token last_used_at", exc_info=True)
            return 0

        with self._lock:
            self.rows_updated += updated_rows
            for token_id, seen_at, _due_at in due_batch:
                prev_flushed = self._last_flushed.get(token_id)
                if prev_flushed is None or seen_at > prev_flushed:
                    self._last_flushed[token_id] = seen_at
                    self._last_flushed.move_to_end(token_id)
                    while len(self._last_flushed) > self._max_entries:
                        self._last_flushed.popitem(last=False)
                # If a newer seen_at arrived while we were flushing, ensure its due_at respects the new window
                concurrent = self._pending.get(token_id)
                if concurrent is not None:
                    conc_seen, _conc_due = concurrent
                    if conc_seen <= seen_at:
                        self._pending.pop(token_id, None)
                    else:
                        self._pending[token_id] = (
                            conc_seen,
                            seen_at + timedelta(seconds=self._window_seconds),
                        )
        return updated_rows

    def _next_wait_timeout(self) -> float:
        with self._lock:
            if not self._pending:
                return self._poll_interval_seconds
            earliest_due = min(due_at for _seen, due_at in self._pending.values())
        remaining = (earliest_due - utcnow()).total_seconds()
        if remaining <= 0.0:
            return 0.0
        return min(self._poll_interval_seconds, max(0.01, remaining))

    def _run(self) -> None:
        while not self._stop_event.is_set():
            wait_seconds = self._next_wait_timeout()
            woken = (
                True
                if wait_seconds <= 0.0
                else self._wake_event.wait(timeout=wait_seconds)
            )
            if self._stop_event.is_set():
                break
            if woken:
                self._wake_event.clear()
                if wait_seconds > 0.0 and self._coalesce_delay_seconds > 0:
                    if self._stop_event.wait(timeout=self._coalesce_delay_seconds):
                        break
            try:
                self.flush_due()
            except Exception:
                logger.debug("TokenUsageRecorder background tick failed", exc_info=True)

    def start(self) -> None:
        if self.is_alive:
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._thread = Thread(
            target=self._run,
            name="agenthub-token-usage-recorder",
            daemon=True,
        )
        self._thread.start()

    def stop(self, *, flush: bool = True) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=max(2.0, self._poll_interval_seconds + 1.0))
        self._thread = None
        if flush:
            self.flush(force=True)


def record_request_token_usage(request: Any, token_id: str, seen_at: datetime | None = None) -> None:
    app = getattr(request, "app", None)
    state = getattr(app, "state", None) if app is not None else None
    recorder: TokenUsageRecorder | None = getattr(state, "token_usage_recorder", None)
    if recorder is not None:
        recorder.record(token_id, seen_at)


def flush_token_usage(
    app_or_engine: Any = None,
    *,
    force: bool = True,
    now: datetime | None = None,
) -> int:
    """Deterministic flush helper for lifespan shutdown and tests."""
    if isinstance(app_or_engine, TokenUsageRecorder):
        return app_or_engine.flush(force=force, now=now)
    app = getattr(app_or_engine, "app", app_or_engine)
    state = getattr(app, "state", None) if app is not None else None
    recorder = getattr(state, "token_usage_recorder", None)
    if isinstance(recorder, TokenUsageRecorder):
        return recorder.flush(force=force, now=now)
    with _ACTIVE_RECORDERS_LOCK:
        recorders = list(_ACTIVE_RECORDERS)
    total = 0
    for candidate in recorders:
        if app_or_engine is None or candidate.matches_target(app_or_engine):
            total += candidate.flush(force=force, now=now)
    return total
