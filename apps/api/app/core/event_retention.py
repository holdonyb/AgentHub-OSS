from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timedelta, timezone
import hashlib
import sqlite3
from threading import Lock
from typing import Any
import weakref

from sqlalchemy import bindparam, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session

from app.models import Event, utcnow

TELEMETRY_EVENT_TYPES = ("worker.heartbeat", "session.discovery")
DEFAULT_TELEMETRY_RETENTION_DAYS = 7
DEFAULT_TELEMETRY_BATCH_LIMIT = 5000
DEFAULT_TELEMETRY_SAMPLE_INTERVAL_SECONDS = 3600
_MAX_SAMPLE_CACHE_PER_ENGINE = 4096

_SAMPLE_CACHE_LOCK = Lock()
_SAMPLE_CACHE_BY_BIND: weakref.WeakKeyDictionary[
    Any, OrderedDict[tuple[str, str, str], datetime]
] = weakref.WeakKeyDictionary()
_FALLBACK_SAMPLE_CACHE: OrderedDict[tuple[str, str, str], datetime] = OrderedDict()


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _sqlite_dt_str(value: datetime) -> str:
    return _naive_utc(value).strftime("%Y-%m-%d %H:%M:%S.%f")


def _parse_db_datetime(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return _naive_utc(raw)
    if isinstance(raw, str) and raw.strip():
        cleaned = raw.strip().replace("Z", "+00:00")
        try:
            return _naive_utc(datetime.fromisoformat(cleaned))
        except ValueError:
            return None
    return None


def clear_telemetry_sample_cache() -> None:
    with _SAMPLE_CACHE_LOCK:
        _SAMPLE_CACHE_BY_BIND.clear()
        _FALLBACK_SAMPLE_CACHE.clear()


def _cache_for_session(db: Session) -> OrderedDict[tuple[str, str, str], datetime]:
    bind = db.get_bind()
    if bind is None:
        return _FALLBACK_SAMPLE_CACHE
    cache = _SAMPLE_CACHE_BY_BIND.get(bind)
    if cache is None:
        cache = OrderedDict()
        _SAMPLE_CACHE_BY_BIND[bind] = cache
    return cache


def _put_sample_cache(
    cache: OrderedDict[tuple[str, str, str], datetime],
    key: tuple[str, str, str],
    emitted_at: datetime,
) -> None:
    cache[key] = emitted_at
    cache.move_to_end(key)
    while len(cache) > _MAX_SAMPLE_CACHE_PER_ENGINE:
        cache.popitem(last=False)


def should_emit_sampled_telemetry_event(
    db: Session,
    *,
    space_id: str | None,
    source_id: str,
    event_type: str,
    force: bool = False,
    now: datetime | None = None,
    sample_interval_seconds: int = DEFAULT_TELEMETRY_SAMPLE_INTERVAL_SECONDS,
) -> bool:
    """Return True when state changed (`force=True`) or >= sample_interval_seconds elapsed since last emit."""
    current_now = _naive_utc(now or utcnow())
    key = (str(space_id or ""), str(source_id), str(event_type))
    interval = max(1, int(sample_interval_seconds))

    if force:
        with _SAMPLE_CACHE_LOCK:
            _put_sample_cache(_cache_for_session(db), key, current_now)
        return True

    with _SAMPLE_CACHE_LOCK:
        cache = _cache_for_session(db)
        cached_at = cache.get(key)

    if cached_at is not None:
        if (current_now - cached_at).total_seconds() < interval:
            return False
        with _SAMPLE_CACHE_LOCK:
            _put_sample_cache(_cache_for_session(db), key, current_now)
        return True

    # Seed from indexed events window on first miss per (Engine, space_id, source_id, event_type)
    since = current_now - timedelta(seconds=interval)
    space_filter = Event.space_id.is_(None) if space_id is None else (Event.space_id == space_id)
    row = (
        db.query(Event.created_at)
        .filter(
            space_filter,
            Event.created_at >= since,
            Event.event_type == event_type,
            Event.source_id == source_id,
        )
        .order_by(Event.created_at.desc(), Event.id.desc())
        .first()
    )
    if row is not None:
        seeded_at = _parse_db_datetime(row[0])
        if seeded_at is not None:
            with _SAMPLE_CACHE_LOCK:
                _put_sample_cache(_cache_for_session(db), key, seeded_at)
            if (current_now - seeded_at).total_seconds() < interval:
                return False

    with _SAMPLE_CACHE_LOCK:
        _put_sample_cache(_cache_for_session(db), key, current_now)
    return True


def _execute_rows(db_or_conn: Session | Connection | sqlite3.Connection, sql: str, params: dict[str, Any] | None = None):
    if isinstance(db_or_conn, sqlite3.Connection):
        cur = db_or_conn.execute(sql, params or {})
        return cur
    return db_or_conn.execute(text(sql), params or {})


def compute_protected_event_digests(
    db_or_conn: Session | Connection | sqlite3.Connection,
) -> dict[str, Any]:
    """Compute counts and SHA-256 digests of all protected event_id sets.

    Protected sets:
    1) 100% of events outside ('worker.heartbeat', 'session.discovery')
    2) Chronological worker.heartbeat transitions (first observation per (space_id, source_id)
       plus every status or transport_state transition ordered by created_at ASC, id ASC).
    """
    non_telemetry_sql = (
        "SELECT event_id FROM events "
        "WHERE event_type NOT IN ('worker.heartbeat', 'session.discovery') "
        "ORDER BY event_id ASC"
    )
    non_telemetry_hasher = hashlib.sha256()
    non_telemetry_count = 0
    for row in _execute_rows(db_or_conn, non_telemetry_sql):
        eid = str(row[0])
        non_telemetry_hasher.update(f"{eid}\n".encode("utf-8"))
        non_telemetry_count += 1

    hb_transitions_sql = (
        "WITH hb AS ("
        "  SELECT "
        "    id, "
        "    event_id, "
        "    LAG(id) OVER ("
        "      PARTITION BY space_id, source_id "
        "      ORDER BY created_at ASC, id ASC"
        "    ) AS prev_id, "
        "    json_extract(payload_json, '$.status') AS cur_status, "
        "    LAG(json_extract(payload_json, '$.status')) OVER ("
        "      PARTITION BY space_id, source_id "
        "      ORDER BY created_at ASC, id ASC"
        "    ) AS prev_status, "
        "    json_extract(payload_json, '$.transport_state') AS cur_transport, "
        "    LAG(json_extract(payload_json, '$.transport_state')) OVER ("
        "      PARTITION BY space_id, source_id "
        "      ORDER BY created_at ASC, id ASC"
        "    ) AS prev_transport "
        "  FROM events "
        "  WHERE event_type = 'worker.heartbeat'"
        ") "
        "SELECT event_id FROM hb "
        "WHERE prev_id IS NULL "
        "   OR NOT (cur_status IS prev_status AND cur_transport IS prev_transport) "
        "ORDER BY event_id ASC"
    )
    hb_hasher = hashlib.sha256()
    hb_count = 0
    for row in _execute_rows(db_or_conn, hb_transitions_sql):
        eid = str(row[0])
        hb_hasher.update(f"{eid}\n".encode("utf-8"))
        hb_count += 1

    return {
        "non_telemetry_count": non_telemetry_count,
        "non_telemetry_sha256": non_telemetry_hasher.hexdigest(),
        "heartbeat_transitions_count": hb_count,
        "heartbeat_transitions_sha256": hb_hasher.hexdigest(),
    }


def _delete_event_ids_in_chunks(db: Session, ids: list[str], *, chunk_size: int = 500) -> int:
    if not ids:
        return 0
    del_stmt = text("DELETE FROM events WHERE id IN :ids").bindparams(bindparam("ids", expanding=True))
    deleted_total = 0
    for start in range(0, len(ids), chunk_size):
        chunk = ids[start : start + chunk_size]
        res = db.execute(del_stmt, {"ids": chunk})
        deleted_total += int(res.rowcount if res.rowcount is not None and res.rowcount >= 0 else len(chunk))
    return deleted_total


def prune_expired_worker_heartbeats_batch(
    db: Session,
    *,
    cutoff: datetime,
    batch_limit: int = DEFAULT_TELEMETRY_BATCH_LIMIT,
) -> int:
    """Delete up to batch_limit unchanged repeat worker.heartbeat rows older than cutoff."""
    limit = max(1, int(batch_limit))
    cutoff_str = _sqlite_dt_str(cutoff)
    scan_window = max(limit * 4, 10000)

    windowed_select_sql = text(
        "WITH prefix AS ("
        "  SELECT id, space_id, source_id, created_at, payload_json "
        "  FROM events "
        "  WHERE event_type = 'worker.heartbeat' AND created_at < :cutoff "
        "  ORDER BY created_at ASC, id ASC "
        "  LIMIT :scan_window"
        "), "
        "ranked AS ("
        "  SELECT "
        "    id, "
        "    LAG(id) OVER ("
        "      PARTITION BY space_id, source_id "
        "      ORDER BY created_at ASC, id ASC"
        "    ) AS prev_id, "
        "    json_extract(payload_json, '$.status') AS cur_status, "
        "    LAG(json_extract(payload_json, '$.status')) OVER ("
        "      PARTITION BY space_id, source_id "
        "      ORDER BY created_at ASC, id ASC"
        "    ) AS prev_status, "
        "    json_extract(payload_json, '$.transport_state') AS cur_transport, "
        "    LAG(json_extract(payload_json, '$.transport_state')) OVER ("
        "      PARTITION BY space_id, source_id "
        "      ORDER BY created_at ASC, id ASC"
        "    ) AS prev_transport "
        "  FROM prefix"
        ") "
        "SELECT id FROM ranked "
        "WHERE prev_id IS NOT NULL "
        "  AND (cur_status IS prev_status) "
        "  AND (cur_transport IS prev_transport) "
        "LIMIT :batch_limit"
    )
    ids = [
        str(row[0])
        for row in db.execute(
            windowed_select_sql,
            {"cutoff": cutoff_str, "scan_window": scan_window, "batch_limit": limit},
        ).all()
    ]
    if ids:
        return _delete_event_ids_in_chunks(db, ids)

    # Only fall back to full < cutoff window if prefix had at least scan_window rows
    has_full_prefix = db.execute(
        text(
            "SELECT 1 FROM events "
            "WHERE event_type = 'worker.heartbeat' AND created_at < :cutoff "
            "LIMIT 1 OFFSET :scan_offset"
        ),
        {"cutoff": cutoff_str, "scan_offset": scan_window - 1},
    ).first()
    if has_full_prefix is None:
        return 0

    full_select_sql = text(
        "WITH ranked AS ("
        "  SELECT "
        "    id, "
        "    LAG(id) OVER ("
        "      PARTITION BY space_id, source_id "
        "      ORDER BY created_at ASC, id ASC"
        "    ) AS prev_id, "
        "    json_extract(payload_json, '$.status') AS cur_status, "
        "    LAG(json_extract(payload_json, '$.status')) OVER ("
        "      PARTITION BY space_id, source_id "
        "      ORDER BY created_at ASC, id ASC"
        "    ) AS prev_status, "
        "    json_extract(payload_json, '$.transport_state') AS cur_transport, "
        "    LAG(json_extract(payload_json, '$.transport_state')) OVER ("
        "      PARTITION BY space_id, source_id "
        "      ORDER BY created_at ASC, id ASC"
        "    ) AS prev_transport "
        "  FROM events "
        "  WHERE event_type = 'worker.heartbeat' AND created_at < :cutoff"
        ") "
        "SELECT id FROM ranked "
        "WHERE prev_id IS NOT NULL "
        "  AND (cur_status IS prev_status) "
        "  AND (cur_transport IS prev_transport) "
        "LIMIT :batch_limit"
    )
    full_ids = [
        str(row[0])
        for row in db.execute(full_select_sql, {"cutoff": cutoff_str, "batch_limit": limit}).all()
    ]
    return _delete_event_ids_in_chunks(db, full_ids)


def prune_expired_session_discoveries_batch(
    db: Session,
    *,
    cutoff: datetime,
    batch_limit: int = DEFAULT_TELEMETRY_BATCH_LIMIT,
) -> int:
    """Delete up to batch_limit repeat session.discovery rows older than cutoff, keeping daily earliest anchors."""
    limit = max(1, int(batch_limit))
    cutoff_str = _sqlite_dt_str(cutoff)
    scan_window = max(limit * 4, 10000)

    windowed_select_sql = text(
        "WITH prefix AS ("
        "  SELECT id, space_id, source_id, created_at "
        "  FROM events "
        "  WHERE event_type = 'session.discovery' AND created_at < :cutoff "
        "  ORDER BY created_at ASC, id ASC "
        "  LIMIT :scan_window"
        "), "
        "ranked AS ("
        "  SELECT "
        "    id, "
        "    ROW_NUMBER() OVER ("
        "      PARTITION BY space_id, source_id, substr(created_at, 1, 10) "
        "      ORDER BY created_at ASC, id ASC"
        "    ) AS rn "
        "  FROM prefix"
        ") "
        "SELECT id FROM ranked WHERE rn > 1 LIMIT :batch_limit"
    )
    ids = [
        str(row[0])
        for row in db.execute(
            windowed_select_sql,
            {"cutoff": cutoff_str, "scan_window": scan_window, "batch_limit": limit},
        ).all()
    ]
    if ids:
        return _delete_event_ids_in_chunks(db, ids)

    has_full_prefix = db.execute(
        text(
            "SELECT 1 FROM events "
            "WHERE event_type = 'session.discovery' AND created_at < :cutoff "
            "LIMIT 1 OFFSET :scan_offset"
        ),
        {"cutoff": cutoff_str, "scan_offset": scan_window - 1},
    ).first()
    if has_full_prefix is None:
        return 0

    full_select_sql = text(
        "WITH ranked AS ("
        "  SELECT "
        "    id, "
        "    ROW_NUMBER() OVER ("
        "      PARTITION BY space_id, source_id, substr(created_at, 1, 10) "
        "      ORDER BY created_at ASC, id ASC"
        "    ) AS rn "
        "  FROM events "
        "  WHERE event_type = 'session.discovery' AND created_at < :cutoff"
        ") "
        "SELECT id FROM ranked WHERE rn > 1 LIMIT :batch_limit"
    )
    full_ids = [
        str(row[0])
        for row in db.execute(full_select_sql, {"cutoff": cutoff_str, "batch_limit": limit}).all()
    ]
    return _delete_event_ids_in_chunks(db, full_ids)


def prune_expired_telemetry_events(
    db: Session,
    *,
    retention_days: int = DEFAULT_TELEMETRY_RETENTION_DAYS,
    batch_limit: int = DEFAULT_TELEMETRY_BATCH_LIMIT,
    now: datetime | None = None,
) -> int:
    """Prune up to batch_limit expired repeat telemetry events across worker.heartbeat and session.discovery."""
    bind: Engine | Connection | None = db.get_bind()
    if bind is not None and bind.dialect.name != "sqlite":
        return 0
    limit = max(1, int(batch_limit))
    cutoff = _naive_utc(now or utcnow()) - timedelta(days=max(1, int(retention_days)))
    deleted_hb = prune_expired_worker_heartbeats_batch(
        db,
        cutoff=cutoff,
        batch_limit=limit,
    )
    remaining = limit - deleted_hb
    deleted_disc = 0
    if remaining > 0:
        deleted_disc = prune_expired_session_discoveries_batch(
            db,
            cutoff=cutoff,
            batch_limit=remaining,
        )
    return deleted_hb + deleted_disc
