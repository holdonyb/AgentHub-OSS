from __future__ import annotations

from app.core.resource_access import (
    _ListingAccessSnapshot,
    _authorized_session_scope,
    filter_jobs_query,
    filter_schedules_query,
    require_session_access,
    visible_session_ids,
    visible_worker_ids,
)

import asyncio
import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import DateTime, and_, case, func, or_, tuple_, type_coerce
from sqlalchemy.orm import load_only

from app.core.config import Settings
from app.core.deps import Actor, DbSession, get_db, require_min_role, verify_viewer_in_snapshot
from app.core.job_blobs import has_job_blobs_schema, resolve_job_bodies_batch
from app.core.json import dumps_json, loads_json
from app.core.space_changelog import (
    BoundedEventStreamResponse,
    DEFAULT_SSE_HEARTBEAT_INTERVAL_SECONDS,
    DEFAULT_SSE_POLL_INTERVAL_SECONDS,
    DEFAULT_SSE_SEND_TIMEOUT_SECONDS,
    StreamStepEvaluation,
    evaluate_stream_cursor_step,
    format_sse_frame,
    get_space_changelog_hub,
    load_sync_snapshot_meta,
    load_sync_snapshot_meta_and_acl_state,
    open_readonly_snapshot_session,
    resolve_inbox_scope_and_cursor,
)
from app.models import (
    AgentPermission,
    AgentSession,
    AgentTimeline,
    Job,
    ProviderSnapshot,
    Schedule,
    Worker,
    utcnow,
)
from app.schemas import InboxSyncOut, PermissionSyncOut, SessionSyncOut, SyncStatusOut
from app.services import (
    job_out,
    permission_out,
    sanitize_text,
    session_out,
    session_summary_out,
    strip_ansi,
    timeline_item_out,
)

router = APIRouter()
EPOCH_UTC = datetime.fromtimestamp(0, tz=timezone.utc)
SESSION_SYNC_LOAD_ONLY = (
    AgentSession.space_id,
    AgentSession.session_id,
    AgentSession.backend,
    AgentSession.worker_id,
    AgentSession.workspace_root,
    AgentSession.project_name,
    AgentSession.namespace,
    AgentSession.mode,
    AgentSession.runtime_session_ref,
    AgentSession.status,
    AgentSession.session_role,
    AgentSession.parent_session_id,
    AgentSession.subagent_role,
    AgentSession.execution_status,
    AgentSession.execution_status_source,
    AgentSession.execution_status_seq,
    AgentSession.execution_status_observed_at,
    AgentSession.attention_status,
    AgentSession.attention_reason,
    AgentSession.attention_revision,
    AgentSession.attention_changed_at,
    AgentSession.title,
    AgentSession.display_title,
    AgentSession.custom_title,
    AgentSession.heuristic_title,
    AgentSession.llm_title,
    AgentSession.activity_summary,
    AgentSession.last_message,
    AgentSession.last_activity_at,
    AgentSession.last_role,
    AgentSession.controls_json,
    AgentSession.archived_at,
    AgentSession.updated_at,
)
_SESSION_SYNC_OPTIONS = load_only(*SESSION_SYNC_LOAD_ONLY)
TIMELINE_SYNC_COLUMNS = (
    AgentTimeline.id,
    AgentTimeline.space_id,
    AgentTimeline.session_id,
    AgentTimeline.seq,
    AgentTimeline.item_type,
    AgentTimeline.role,
    AgentTimeline.text,
    AgentTimeline.tool_call_id,
    AgentTimeline.tool_name,
    AgentTimeline.status,
    AgentTimeline.payload_json,
    AgentTimeline.created_at,
    AgentTimeline.updated_at,
)
JOB_SYNC_COLUMNS = (
    Job.space_id,
    Job.job_id,
    Job.kind,
    Job.target_session_id,
    Job.worker_id,
    Job.backend,
    Job.workspace_root,
    Job.namespace,
    Job.priority,
    Job.status,
    Job.payload_json,
    Job.result_text,
    Job.error_text,
    Job.created_by,
    Job.claimed_at,
    Job.completed_at,
    Job.created_at,
    Job.updated_at,
)


def _iso(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "tzinfo"):
        return value.astimezone(timezone.utc).isoformat() if value.tzinfo else value.isoformat()
    return str(value)


def _digest_rows(rows: list[tuple[Any, ...]]) -> str:
    payload = [[_iso(value) for value in row] for row in rows]
    return hashlib.sha256(dumps_json(payload).encode("utf-8")).hexdigest()


def _latest_timestamp(*rows: tuple[Any, ...]) -> datetime:
    latest: datetime | None = None
    for row in rows:
        for value in row:
            if not isinstance(value, datetime):
                continue
            candidate = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
            if latest is None or candidate > latest:
                latest = candidate
    return latest or EPOCH_UTC


def _session_rows(db: DbSession, space_id: str | None, archived: bool) -> list[tuple[Any, ...]]:
    return (
        db.query(
            AgentSession.session_id,
            AgentSession.status,
            AgentSession.worker_id,
            AgentSession.session_role,
            AgentSession.parent_session_id,
            AgentSession.subagent_role,
            AgentSession.last_activity_at,
            AgentSession.updated_at,
            AgentSession.archived_at,
        )
        .filter(AgentSession.space_id == space_id)
        .filter(AgentSession.archived_at.is_not(None) if archived else AgentSession.archived_at.is_(None))
        .order_by(AgentSession.session_id.asc())
        .all()
    )


def _worker_rows(db: DbSession, space_id: str | None) -> list[tuple[Any, ...]]:
    return (
        db.query(
            Worker.worker_id,
            Worker.status,
            Worker.transport_state,
            Worker.last_heartbeat_at,
            Worker.updated_at,
        )
        .filter(Worker.space_id == space_id)
        .order_by(Worker.worker_id.asc())
        .all()
    )


def _job_rows(db: DbSession, space_id: str | None) -> list[tuple[Any, ...]]:
    return (
        db.query(
            Job.job_id,
            Job.kind,
            Job.status,
            Job.target_session_id,
            Job.updated_at,
            Job.completed_at,
        )
        .filter(Job.space_id == space_id)
        .order_by(Job.job_id.asc())
        .all()
    )


def _schedule_rows(db: DbSession, space_id: str | None) -> list[tuple[Any, ...]]:
    return (
        db.query(
            Schedule.schedule_id,
            Schedule.enabled,
            Schedule.interval_seconds,
            Schedule.last_run_at,
            Schedule.next_run_at,
            Schedule.updated_at,
        )
        .filter(Schedule.space_id == space_id)
        .order_by(Schedule.schedule_id.asc())
        .all()
    )


def _provider_rows(db: DbSession, space_id: str | None) -> list[tuple[Any, ...]]:
    return (
        db.query(
            ProviderSnapshot.worker_id,
            ProviderSnapshot.backend,
            ProviderSnapshot.status,
            ProviderSnapshot.updated_at,
            ProviderSnapshot.fetched_at,
        )
        .filter(ProviderSnapshot.space_id == space_id)
        .order_by(ProviderSnapshot.worker_id.asc(), ProviderSnapshot.backend.asc())
        .all()
    )


def _permission_rows(db: DbSession, space_id: str | None) -> list[tuple[Any, ...]]:
    return (
        db.query(
            AgentPermission.permission_id,
            AgentPermission.session_id,
            AgentPermission.kind,
            AgentPermission.status,
            AgentPermission.created_at,
            AgentPermission.resolved_at,
        )
        .filter(AgentPermission.space_id == space_id)
        .order_by(AgentPermission.permission_id.asc())
        .all()
    )


def _timeline_rows(db: DbSession, space_id: str | None, session_id: str | None) -> list[tuple[Any, ...]]:
    if not session_id:
        return []
    return (
        db.query(
            AgentTimeline.session_id,
            AgentTimeline.seq,
            AgentTimeline.item_type,
            AgentTimeline.role,
            AgentTimeline.status,
            AgentTimeline.tool_call_id,
            AgentTimeline.tool_name,
            AgentTimeline.text,
            AgentTimeline.payload_json,
            AgentTimeline.created_at,
            AgentTimeline.updated_at,
        )
        .filter(AgentTimeline.space_id == space_id, AgentTimeline.session_id == session_id)
        .order_by(AgentTimeline.seq.asc())
        .all()
    )


def _canonical_timeline_digest_from_rows(timeline_rows: list[tuple[Any, ...]]) -> str:
    canonical_rows = [
        [
            row[0],
            int(row[1]),
            row[2],
            row[3],
            row[4],
            row[5],
            row[6],
            strip_ansi(row[7] or ""),
            {} if (not row[8] or row[8] == "{}") else sanitize_text(loads_json(row[8], {})),
            _iso(row[9]),
            _iso(row[10]),
        ]
        for row in timeline_rows
    ]
    serialized = json.dumps(
        canonical_rows,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return "td2_" + hashlib.sha256(serialized.encode("utf-8", "surrogatepass")).hexdigest()


def _timeline_digest_for_session(db: DbSession, space_id: str | None, session_id: str | None) -> str:
    return _canonical_timeline_digest_from_rows(_timeline_rows(db, space_id, session_id))


def _cursor_datetime(value: datetime | None) -> datetime:
    if value is None:
        return EPOCH_UTC
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _encode_cursor(value: datetime | None, item_id: str | None) -> str:
    item = item_id or ""
    return f"{_cursor_datetime(value).isoformat()}|{item}"


def _decode_cursor(cursor: str | None) -> tuple[datetime, str]:
    if not cursor:
        return EPOCH_UTC, ""
    raw_value, _, raw_item = cursor.partition("|")
    try:
        parsed = datetime.fromisoformat(raw_value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"message": "Invalid sync cursor", "code": "SYNC_CURSOR_INVALID"}) from exc
    return _cursor_datetime(parsed), raw_item


def _encode_timeline_cursor(value: datetime | None, seq: int | None) -> str:
    return f"{_cursor_datetime(value).isoformat()}|{int(seq or 0)}"


def _decode_timeline_cursor(cursor: str | None) -> tuple[datetime, int]:
    changed_after, raw_seq = _decode_cursor(cursor)
    try:
        seq_after = int(raw_seq.strip() or "0")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"message": "Invalid timeline sync cursor", "code": "SYNC_CURSOR_INVALID"}) from exc
    return changed_after, max(0, seq_after)


def _timeline_delta_query(
    db: DbSession,
    space_id: str | None,
    session_id: str,
    *,
    cursor: str | None,
    after_seq: int,
    legacy_updated_since: datetime | None = None,
):
    query = db.query(*TIMELINE_SYNC_COLUMNS).filter(
        AgentTimeline.space_id == space_id,
        AgentTimeline.session_id == session_id,
    )
    if cursor:
        updated_after, seq_after = _decode_timeline_cursor(cursor)
        query = query.filter(
            or_(
                AgentTimeline.updated_at > updated_after,
                and_(AgentTimeline.updated_at == updated_after, AgentTimeline.seq > seq_after),
            )
        )
        return query.order_by(AgentTimeline.updated_at.asc(), AgentTimeline.seq.asc())
    if after_seq > 0:
        legacy_filters = [AgentTimeline.seq >= after_seq]
        if legacy_updated_since is not None:
            legacy_filters.append(
                and_(
                    AgentTimeline.seq < after_seq,
                    AgentTimeline.created_at >= legacy_updated_since,
                )
            )
        query = query.filter(or_(*legacy_filters))
        unseen_seq_bucket = case((AgentTimeline.seq > after_seq, 0), else_=1)
        unseen_seq_order = case((AgentTimeline.seq > after_seq, AgentTimeline.seq), else_=0)
        return query.order_by(
            unseen_seq_bucket.asc(),
            unseen_seq_order.asc(),
            AgentTimeline.updated_at.asc(),
            AgentTimeline.seq.asc(),
        )
    return query.order_by(AgentTimeline.seq.asc())


def _include_legacy_after_seq_row(row: AgentTimeline, *, after_seq: int, legacy_updated_since: datetime | None) -> bool:
    if after_seq <= 0:
        return True
    if row.seq > after_seq:
        return True
    if row.seq == after_seq:
        if row.item_type == "user_message":
            return False
        return _cursor_datetime(row.updated_at) > _cursor_datetime(row.created_at)
    if legacy_updated_since is None:
        return False
    changed_after = _cursor_datetime(legacy_updated_since)
    row_created_at = _cursor_datetime(row.created_at)
    row_updated_at = _cursor_datetime(row.updated_at)
    return row_created_at > changed_after or (row_created_at >= changed_after and row_updated_at > row_created_at)


def _timeline_reflects_session_last_message(session: AgentSession, rows: list[AgentTimeline]) -> bool:
    last_message = (session.last_message or "").strip()
    if not last_message:
        return True
    return any((row.text or "").strip() == last_message for row in rows)


def _timeline_type_for_summary_role(role: str) -> str:
    if role == "system":
        return "error"
    return "assistant_message"


def _latest_summary_timeline_rows(db: DbSession, session: AgentSession, last_message: str) -> list[Any]:
    return (
        db.query(*TIMELINE_SYNC_COLUMNS)
        .filter(
            AgentTimeline.space_id == session.space_id,
            AgentTimeline.session_id == session.session_id,
            AgentTimeline.item_type != "user_message",
            AgentTimeline.text == last_message,
        )
        .order_by(AgentTimeline.updated_at.desc(), AgentTimeline.created_at.desc(), AgentTimeline.seq.desc())
        .limit(3)
        .all()
    )


def _merge_summary_rows_after(rows: list[AgentTimeline], summary_rows: list[AgentTimeline]) -> list[AgentTimeline]:
    merged: list[AgentTimeline] = []
    seen: set[str] = set()
    for row in [*rows, *summary_rows]:
        if row.id in seen:
            continue
        seen.add(row.id)
        merged.append(row)
    return merged


def _summary_updated_after_cursor(session: AgentSession, cursor: str | None) -> bool:
    if not cursor:
        return True
    cursor_updated_at, _ = _decode_timeline_cursor(cursor)
    summary_updated_at = session.updated_at or session.last_activity_at
    return _cursor_datetime(summary_updated_at) > cursor_updated_at


def _summary_rows_after_cursor(rows: list[AgentTimeline], cursor: str | None) -> list[AgentTimeline]:
    if not cursor:
        return rows
    cursor_updated_at, _ = _decode_timeline_cursor(cursor)
    return [row for row in rows if _cursor_datetime(row.updated_at) > cursor_updated_at]


def _append_persisted_reordered_summary_rows(
    db: DbSession,
    session: AgentSession,
    rows: list[AgentTimeline],
    *,
    after_seq: int,
    cursor: str | None,
    has_more: bool,
) -> list[AgentTimeline]:
    """Read-only check for already-persisted lower-seq summary rows after a replace publish.

    Never synthesizes virtual seq numbers, never writes to SQLite, and never prepends
    ahead of unexhausted higher-seq pages (`has_more=True`).
    """
    if has_more or cursor or after_seq <= 0:
        return rows
    if _timeline_reflects_session_last_message(session, rows):
        return rows
    if session.last_role == "user":
        return rows
    last_message = (session.last_message or "").strip()
    if not last_message:
        return rows
    persisted_candidates = _latest_summary_timeline_rows(db, session, last_message)
    session_ref_ts = _cursor_datetime(session.updated_at or session.last_activity_at)
    matched = [
        row
        for row in persisted_candidates
        if row.seq < after_seq
        and (
            _cursor_datetime(row.updated_at) > _cursor_datetime(row.created_at)
            or _cursor_datetime(row.updated_at) >= session_ref_ts - timedelta(seconds=5)
        )
    ]
    if not matched:
        return rows
    return _merge_summary_rows_after(rows, matched[:1])


def _max_session_timeline_cursor(
    db: DbSession,
    space_id: str | None,
    session_id: str,
    page_rows: list[AgentTimeline],
) -> str:
    top_row = (
        db.query(AgentTimeline.updated_at, AgentTimeline.seq)
        .filter(AgentTimeline.space_id == space_id, AgentTimeline.session_id == session_id)
        .order_by(AgentTimeline.updated_at.desc(), AgentTimeline.seq.desc())
        .first()
    )
    if top_row is not None:
        return _encode_timeline_cursor(top_row[0], top_row[1])
    if page_rows:
        tail = max(page_rows, key=lambda row: (_cursor_datetime(row.updated_at), row.seq))
        return _encode_timeline_cursor(tail.updated_at, tail.seq)
    return ""


def _session_delta_query(
    db: DbSession,
    space_id: str | None,
    cursor: str | None,
    *,
    updated_after: str = "",
    session_after: str = "",
):
    query = (
        db.query(AgentSession)
        .options(_SESSION_SYNC_OPTIONS)
        .filter(AgentSession.space_id == space_id)
    )
    if cursor:
        ua_dt, cursor_sa = _decode_cursor(cursor)
        eff_sa = session_after if session_after else cursor_sa
        ua_naive = ua_dt.astimezone(timezone.utc).replace(tzinfo=None) if ua_dt.tzinfo else ua_dt
        query = query.filter(
            tuple_(AgentSession.updated_at, AgentSession.session_id)
            > tuple_(type_coerce(ua_naive, DateTime()), eff_sa)
        )
    elif updated_after:
        ua_dt, ua_sa = _decode_cursor(updated_after)
        eff_sa = session_after if session_after else ua_sa
        ua_naive = ua_dt.astimezone(timezone.utc).replace(tzinfo=None) if ua_dt.tzinfo else ua_dt
        query = query.filter(
            tuple_(AgentSession.updated_at, AgentSession.session_id)
            > tuple_(type_coerce(ua_naive, DateTime()), eff_sa)
        )
    elif session_after:
        query = query.filter(AgentSession.session_id > session_after)
    return query.order_by(AgentSession.updated_at.asc(), AgentSession.session_id.asc())


def _permission_changed_at():
    return case(
        (AgentPermission.resolved_at.is_not(None), AgentPermission.resolved_at),
        else_=AgentPermission.created_at,
    )


def _permission_delta_query(db: DbSession, space_id: str | None, cursor: str | None):
    changed_after, permission_after = _decode_cursor(cursor)
    changed_at = _permission_changed_at()
    query = db.query(AgentPermission, changed_at.label("changed_at")).filter(AgentPermission.space_id == space_id)
    if cursor:
        query = query.filter(
            or_(
                changed_at > changed_after,
                and_(changed_at == changed_after, AgentPermission.permission_id > permission_after),
            )
        )
    return query.order_by(changed_at.asc(), AgentPermission.permission_id.asc())


@router.get("/api/sync/status", response_model=SyncStatusOut)
def get_sync_status(
    db: DbSession,
    response: Response,
    archived: bool = Query(default=False),
    selected_session_id: str | None = Query(default=None),
    actor: Actor = Depends(require_min_role("viewer")),
) -> SyncStatusOut:
    response.headers["Cache-Control"] = "no-store"
    snapshot = _ListingAccessSnapshot(db, actor, "worker.read")
    session_ids = set(visible_session_ids(db, actor, _snapshot=snapshot))
    worker_ids = set(snapshot.visible_worker_ids("worker.read"))
    job_ids = {row[0] for row in filter_jobs_query(db, actor, db.query(Job.job_id), _session_ids=session_ids, _snapshot=snapshot)}
    schedule_ids = {row[0] for row in filter_schedules_query(db, actor, db.query(Schedule.schedule_id))}
    if selected_session_id and selected_session_id not in session_ids:
        require_session_access(db, actor, selected_session_id)
    session_rows = [row for row in _session_rows(db, actor.space_id, archived) if row[0] in session_ids]
    worker_rows = [row for row in _worker_rows(db, actor.space_id) if row[0] in worker_ids]
    job_rows = [row for row in _job_rows(db, actor.space_id) if row[0] in job_ids]
    schedule_rows = [row for row in _schedule_rows(db, actor.space_id) if row[0] in schedule_ids]
    provider_rows = [row for row in _provider_rows(db, actor.space_id) if row[0] in worker_ids]
    permission_rows = [row for row in _permission_rows(db, actor.space_id) if row[1] in session_ids]
    timeline_rows = _timeline_rows(db, actor.space_id, selected_session_id)
    return SyncStatusOut(
        archived=archived,
        selected_session_id=selected_session_id,
        sessions_digest=_digest_rows(session_rows),
        workers_digest=_digest_rows(worker_rows),
        jobs_digest=_digest_rows(job_rows),
        schedules_digest=_digest_rows(schedule_rows),
        providers_digest=_digest_rows(provider_rows),
        permissions_digest=_digest_rows(permission_rows),
        selected_timeline_digest=_canonical_timeline_digest_from_rows(timeline_rows),
        generated_at=_latest_timestamp(
            *session_rows,
            *worker_rows,
            *job_rows,
            *schedule_rows,
            *provider_rows,
            *permission_rows,
            *timeline_rows,
        ),
    )


@router.get("/api/sync/inbox", response_model=InboxSyncOut)
def get_inbox_sync(
    request: Request,
    response: Response,
    archived: bool = Query(default=False),
    cursor: str = Query(default=""),
    updated_after: str = Query(default=""),
    session_after: str = Query(default=""),
    known_acl_token: str = Query(default=""),
    limit: int = Query(default=200, ge=1, le=1000),
) -> InboxSyncOut:
    response.headers["Cache-Control"] = "no-store"
    settings: Settings = request.app.state.settings
    session_factory = request.app.state.SessionLocal
    get_db_override = request.app.dependency_overrides.get(get_db)

    with open_readonly_snapshot_session(
        session_factory=session_factory,
        get_db_override=get_db_override,
    ) as db:
        now_utc = utcnow()
        actor = verify_viewer_in_snapshot(request, db, now=now_utc)
        if cursor:
            _decode_cursor(cursor)
        elif updated_after:
            _decode_cursor(updated_after)

        meta, acl_state = load_sync_snapshot_meta_and_acl_state(
            db,
            str(actor.space_id),
            settings,
        )
        is_cold_unfiltered = not cursor and not updated_after and not session_after
        (
            authorized_ids,
            all_authorized,
            acl_token,
            stream_cursor,
            preloaded_sessions,
        ) = resolve_inbox_scope_and_cursor(
            db,
            actor,
            meta=meta,
            acl_state=acl_state,
            now_utc=now_utc,
            settings=settings,
            known_acl_token=known_acl_token,
            preload_full_sessions_on_miss=is_cold_unfiltered,
        )

        fetch_target = limit + 1
        if not authorized_ids:
            raw_rows: list[AgentSession] = []
        elif is_cold_unfiltered and preloaded_sessions is not None:
            authorized_set = set(authorized_ids)
            vis_preloaded = [
                s for s in preloaded_sessions if s.session_id in authorized_set
            ]
            vis_preloaded.sort(
                key=lambda s: (_cursor_datetime(s.updated_at), s.session_id)
            )
            raw_rows = vis_preloaded[:fetch_target]
        elif all_authorized:
            raw_rows = (
                _session_delta_query(
                    db,
                    actor.space_id,
                    cursor,
                    updated_after=updated_after,
                    session_after=session_after,
                )
                .limit(fetch_target)
                .all()
            )
        elif is_cold_unfiltered and len(authorized_ids) <= 900:
            raw_rows = (
                _session_delta_query(db, actor.space_id, "")
                .filter(AgentSession.session_id.in_(authorized_ids))
                .limit(fetch_target)
                .all()
            )
        else:
            authorized_set = set(authorized_ids)
            raw_rows = []
            chunk_size = max(fetch_target * 2, 250)
            cur_cursor = cursor
            cur_ua = updated_after
            cur_sa = session_after
            while len(raw_rows) < fetch_target:
                batch = (
                    _session_delta_query(
                        db,
                        actor.space_id,
                        cur_cursor,
                        updated_after=cur_ua,
                        session_after=cur_sa,
                    )
                    .limit(chunk_size)
                    .all()
                )
                if not batch:
                    break
                for sess in batch:
                    if sess.session_id in authorized_set:
                        raw_rows.append(sess)
                        if len(raw_rows) >= fetch_target:
                            break
                if len(batch) < chunk_size or len(raw_rows) >= fetch_target:
                    break
                tail_b = batch[-1]
                cur_cursor = _encode_cursor(tail_b.updated_at, tail_b.session_id)
                cur_ua = ""
                cur_sa = ""

        has_more = len(raw_rows) > limit
        page_rows = raw_rows[:limit]
        items = [
            session_summary_out(session)
            for session in page_rows
            if (session.archived_at is not None) == archived
        ]
        removed_session_ids = [
            session.session_id
            for session in page_rows
            if (session.archived_at is not None) != archived
        ]
        if page_rows:
            tail = page_rows[-1]
            next_cursor = _encode_cursor(tail.updated_at, tail.session_id)
            next_session_after: str | None = tail.session_id
        else:
            if cursor:
                next_cursor = cursor
                _, cur_sa_decoded = _decode_cursor(cursor)
                eff_prev_sa = session_after if session_after else cur_sa_decoded
                next_session_after = eff_prev_sa or None
            elif updated_after:
                ua_dt, ua_sa = _decode_cursor(updated_after)
                eff_prev_sa = session_after if session_after else ua_sa
                next_cursor = _encode_cursor(ua_dt, eff_prev_sa)
                next_session_after = eff_prev_sa or None
            else:
                next_cursor = ""
                next_session_after = session_after or None

        omitted = bool(
            meta.has_phase2_schema
            and settings.inbox_acl_omission_enabled
            and acl_token
            and known_acl_token
            and hmac.compare_digest(known_acl_token, acl_token)
            and not has_more
        )

    if omitted and not items and not removed_session_ids:
        return JSONResponse(
            content={
                "archived": archived,
                "cursor": next_cursor,
                "has_more": False,
                "items": [],
                "removed_session_ids": [],
                "authorized_session_ids": None,
                "acl_token": acl_token,
                "authorized_session_ids_omitted": True,
                "stream_cursor": stream_cursor,
                "next_session_after": next_session_after,
            },
            headers={"Cache-Control": "no-store"},
        )  # type: ignore[return-value]

    return InboxSyncOut(
        archived=archived,
        cursor=next_cursor,
        has_more=has_more,
        items=items,
        removed_session_ids=removed_session_ids,
        authorized_session_ids=None if omitted else authorized_ids,
        acl_token=acl_token,
        authorized_session_ids_omitted=omitted,
        stream_cursor=stream_cursor,
        next_session_after=next_session_after,
    )


@router.get("/api/sync/session/{session_id}", response_model=SessionSyncOut)
def get_session_sync(
    session_id: str,
    request: Request,
    response: Response,
    cursor: str = Query(default=""),
    after_seq: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=1000),
) -> SessionSyncOut:
    response.headers["Cache-Control"] = "no-store"
    session_factory = request.app.state.SessionLocal
    get_db_override = request.app.dependency_overrides.get(get_db)

    with open_readonly_snapshot_session(
        session_factory=session_factory,
        get_db_override=get_db_override,
    ) as db:
        now_utc = utcnow()
        actor = verify_viewer_in_snapshot(request, db, now=now_utc)
        session = require_session_access(db, actor, session_id)
        legacy_updated_since = session.last_activity_at or session.updated_at
        base_tl_query = _timeline_delta_query(
            db,
            actor.space_id,
            session_id,
            cursor=cursor,
            after_seq=after_seq,
            legacy_updated_since=legacy_updated_since,
        )
        if after_seq > 0 and not cursor:
            timeline_rows: list[AgentTimeline] = []
            chunk_size = max(limit + 8, 32)
            offset = 0
            while len(timeline_rows) < limit + 1:
                batch = base_tl_query.offset(offset).limit(chunk_size).all()
                if not batch:
                    break
                for row in batch:
                    if _include_legacy_after_seq_row(
                        row,
                        after_seq=after_seq,
                        legacy_updated_since=legacy_updated_since,
                    ):
                        timeline_rows.append(row)
                        if len(timeline_rows) >= limit + 1:
                            break
                if len(batch) < chunk_size:
                    break
                offset += chunk_size
        else:
            timeline_rows = base_tl_query.limit(limit + 1).all()

        has_more = len(timeline_rows) > limit
        timeline_rows = _append_persisted_reordered_summary_rows(
            db,
            session,
            timeline_rows,
            after_seq=after_seq,
            cursor=cursor,
            has_more=has_more,
        )
        has_more = len(timeline_rows) > limit
        page_rows = timeline_rows[:limit]
        has_session_jobs = (
            db.query(Job.id)
            .filter(Job.space_id == actor.space_id, Job.target_session_id == session_id)
            .limit(1)
            .first()
            is not None
        )
        if has_session_jobs:
            authorized_job_ids = [
                row[0]
                for row in filter_jobs_query(
                    db,
                    actor,
                    db.query(Job.job_id),
                    _session_ids={session_id},
                    target_session_id=session_id,
                    limit=20,
                    order_by=(Job.updated_at.desc(), Job.created_at.desc()),
                ).all()
            ]
            if authorized_job_ids:
                if has_job_blobs_schema(db):
                    job_rows = (
                        db.query(*JOB_SYNC_COLUMNS, Job.body_pruned_at, Job.cold_mask)
                        .filter(Job.space_id == actor.space_id, Job.job_id.in_(authorized_job_ids))
                        .order_by(Job.updated_at.desc(), Job.created_at.desc())
                        .limit(20)
                        .all()
                    )
                    hydrated_job_bodies = resolve_job_bodies_batch(db, list(job_rows))
                else:
                    job_rows = (
                        db.query(*JOB_SYNC_COLUMNS)
                        .filter(Job.space_id == actor.space_id, Job.job_id.in_(authorized_job_ids))
                        .order_by(Job.updated_at.desc(), Job.created_at.desc())
                        .limit(20)
                        .all()
                    )
                    hydrated_job_bodies = {}
            else:
                job_rows = []
                hydrated_job_bodies = {}
        else:
            job_rows = []
            hydrated_job_bodies = {}
        next_after_seq = after_seq
        if page_rows:
            next_after_seq = max([after_seq, *(row.seq for row in page_rows)])
        next_after_cursor = cursor
        if cursor:
            if page_rows:
                cursor_tail = page_rows[-1]
                next_after_cursor = _encode_timeline_cursor(cursor_tail.updated_at, cursor_tail.seq)
        elif page_rows:
            if not has_more:
                next_after_cursor = _max_session_timeline_cursor(
                    db,
                    actor.space_id,
                    session_id,
                    page_rows,
                )
            else:
                cursor_tail = max(page_rows, key=lambda row: (_cursor_datetime(row.updated_at), row.seq))
                tail_key = (_cursor_datetime(cursor_tail.updated_at), cursor_tail.seq)
                lookahead = timeline_rows[limit]
                lookahead_key = (_cursor_datetime(lookahead.updated_at), lookahead.seq)
                safe_to_switch = lookahead_key > tail_key
                if safe_to_switch and lookahead.seq > next_after_seq:
                    earliest_remaining = (
                        db.query(AgentTimeline.updated_at, AgentTimeline.seq)
                        .filter(
                            AgentTimeline.space_id == actor.space_id,
                            AgentTimeline.session_id == session_id,
                            AgentTimeline.seq > next_after_seq,
                        )
                        .order_by(AgentTimeline.updated_at.asc(), AgentTimeline.seq.asc())
                        .first()
                    )
                    if earliest_remaining is not None:
                        rem_key = (_cursor_datetime(earliest_remaining[0]), int(earliest_remaining[1]))
                        if rem_key <= tail_key:
                            safe_to_switch = False
                next_after_cursor = (
                    _encode_timeline_cursor(cursor_tail.updated_at, cursor_tail.seq)
                    if safe_to_switch
                    else ""
                )
        result = SessionSyncOut(
            session=session_out(session),
            items=[timeline_item_out(item) for item in page_rows],
            jobs=[
                job_out(
                    job,
                    reader_id=actor.actor_id,
                    resolved_body=hydrated_job_bodies.get(job.job_id),
                )
                for job in job_rows
            ],
            next_after_seq=next_after_seq,
            next_after_cursor=next_after_cursor,
            has_more=has_more,
            timeline_digest=_timeline_digest_for_session(db, actor.space_id, session_id),
        )
    return result


@router.get("/api/sync/permissions", response_model=PermissionSyncOut)
def get_permission_sync(
    db: DbSession,
    response: Response,
    cursor: str = Query(default=""),
    limit: int = Query(default=200, ge=1, le=1000),
    actor: Actor = Depends(require_min_role("viewer")),
) -> PermissionSyncOut:
    response.headers["Cache-Control"] = "no-store"
    rows = _permission_delta_query(db, actor.space_id, cursor).filter(AgentPermission.session_id.in_(visible_session_ids(db, actor))).limit(limit).all()
    next_cursor = cursor
    if rows:
        _, changed_at = rows[-1]
        next_cursor = _encode_cursor(changed_at, rows[-1][0].permission_id)
    return PermissionSyncOut(
        cursor=next_cursor,
        items=[permission_out(permission) for permission, _changed_at in rows],
    )


@router.get("/api/sync/stream")
async def get_sync_stream(
    request: Request,
    space_id: str = Query(default=""),
    cursor: str = Query(default=""),
    max_events: int = Query(default=100, ge=1, le=500),
) -> Response:
    settings: Settings = request.app.state.settings
    if not settings.sync_stream_enabled:
        return JSONResponse(
            status_code=503,
            content={
                "detail": {
                    "message": "Sync event stream is disabled",
                    "code": "STREAM_DISABLED",
                }
            },
            headers={"Cache-Control": "no-store"},
        )

    last_event_id = (request.headers.get("last-event-id") or "").strip()
    effective_cursor = last_event_id if last_event_id else cursor.strip()
    explicit_space_id = space_id.strip() or None

    session_factory = request.app.state.SessionLocal
    get_db_override = request.app.dependency_overrides.get(get_db)
    hub = getattr(request.app.state, "space_changelog_hub", None) or get_space_changelog_hub()
    loop = asyncio.get_running_loop()

    poll_interval = float(
        getattr(
            request.app.state,
            "sync_stream_poll_interval_seconds",
            DEFAULT_SSE_POLL_INTERVAL_SECONDS,
        )
    )
    poll_interval = max(0.02, min(poll_interval, 1.0))

    heartbeat_interval = float(
        getattr(
            request.app.state,
            "sync_stream_heartbeat_interval_seconds",
            DEFAULT_SSE_HEARTBEAT_INTERVAL_SECONDS,
        )
    )
    heartbeat_interval = max(0.05, min(heartbeat_interval, 15.0))

    send_timeout = float(
        getattr(
            request.app.state,
            "sync_stream_send_timeout_seconds",
            DEFAULT_SSE_SEND_TIMEOUT_SECONDS,
        )
    )

    # Register waiter BEFORE the handshake snapshot so commits concurrent with handshake are never missed!
    waiter = hub.register(loop)
    stream_handed_off = False
    try:
        def _handshake_snapshot() -> tuple[str, bool, StreamStepEvaluation | None]:
            with open_readonly_snapshot_session(
                session_factory=session_factory,
                get_db_override=get_db_override,
            ) as db:
                now_utc = utcnow()
                actor = verify_viewer_in_snapshot(
                    request,
                    db,
                    now=now_utc,
                    explicit_space_id=explicit_space_id,
                )
                resolved_sp = str(actor.space_id)
                meta = load_sync_snapshot_meta(db, settings)
                if not meta.has_phase2_schema:
                    return resolved_sp, False, None
                step = evaluate_stream_cursor_step(
                    db,
                    actor,
                    cursor_token=effective_cursor,
                    meta=meta,
                    now_utc=now_utc,
                    org_enabled=bool(settings.organization_enabled),
                    max_events=max_events,
                )
                return resolved_sp, True, step

        actual_space_id, schema_ready, initial_step = await anyio.to_thread.run_sync(
            _handshake_snapshot
        )

        if not schema_ready or initial_step is None:
            return JSONResponse(
                status_code=503,
                content={
                    "detail": {
                        "message": "Phase 2 changelog schema is unavailable",
                        "code": "STREAM_UNAVAILABLE",
                    }
                },
                headers={"Cache-Control": "no-store"},
            )

        def _wakeup_snapshot(cur_cursor: str) -> tuple[str, int, StreamStepEvaluation | None]:
            with open_readonly_snapshot_session(
                session_factory=session_factory,
                get_db_override=get_db_override,
            ) as db:
                now_utc = utcnow()
                try:
                    actor = verify_viewer_in_snapshot(
                        request,
                        db,
                        now=now_utc,
                        explicit_space_id=actual_space_id,
                    )
                except HTTPException as exc:
                    if exc.status_code in (401, 403, 409):
                        return "auth_revoked", exc.status_code, None
                    raise
                meta = load_sync_snapshot_meta(db, settings)
                if not meta.has_phase2_schema:
                    return (
                        "resync_required",
                        0,
                        StreamStepEvaluation(kind="resync_required", reason="schema_unavailable"),
                    )
                step = evaluate_stream_cursor_step(
                    db,
                    actor,
                    cursor_token=cur_cursor,
                    meta=meta,
                    now_utc=now_utc,
                    org_enabled=bool(settings.organization_enabled),
                    max_events=max_events,
                )
                return step.kind, 200, step

        async def _event_stream() -> Any:
            try:
                if initial_step.kind == "resync_required":
                    yield format_sse_frame(
                        event="resync_required",
                        event_id=None,
                        data={"space_id": actual_space_id, "reason": initial_step.reason},
                    )
                    return

                if initial_step.kind == "ready_fresh":
                    current_cursor = initial_step.internal_cursor
                    yield format_sse_frame(
                        event="ready",
                        event_id=initial_step.cursor_to_emit,
                        data={"space_id": actual_space_id},
                    )
                elif initial_step.kind == "changes":
                    current_cursor = initial_step.internal_cursor
                    yield format_sse_frame(
                        event="ready",
                        event_id=effective_cursor,
                        data={"space_id": actual_space_id},
                    )
                    yield format_sse_frame(
                        event="change",
                        event_id=initial_step.cursor_to_emit,
                        data={
                            "space_id": actual_space_id,
                            "changes": initial_step.changes or [],
                        },
                    )
                    if initial_step.has_more_batches:
                        waiter.event.set()
                else:
                    current_cursor = initial_step.internal_cursor
                    yield format_sse_frame(
                        event="ready",
                        event_id=effective_cursor,
                        data={"space_id": actual_space_id},
                    )
                    if initial_step.has_more_batches:
                        waiter.event.set()

                heartbeat_deadline = time.monotonic() + heartbeat_interval

                while True:
                    if not settings.sync_stream_enabled:
                        return
                    now_mono = time.monotonic()
                    wait_seconds = max(0.01, min(poll_interval, heartbeat_deadline - now_mono))
                    try:
                        await asyncio.wait_for(waiter.event.wait(), timeout=wait_seconds)
                    except (TimeoutError, asyncio.TimeoutError):
                        pass

                    # Clear event BEFORE snapshot so any commit racing with snapshot sets it again!
                    waiter.event.clear()

                    outcome, status_code, step = await anyio.to_thread.run_sync(
                        _wakeup_snapshot,
                        current_cursor,
                    )

                    if outcome == "auth_revoked":
                        yield format_sse_frame(
                            event="auth_revoked",
                            event_id=None,
                            data={"space_id": actual_space_id, "status": status_code},
                        )
                        return

                    assert step is not None
                    if outcome == "resync_required" or step.kind == "resync_required":
                        yield format_sse_frame(
                            event="resync_required",
                            event_id=None,
                            data={"space_id": actual_space_id, "reason": step.reason},
                        )
                        return

                    if step.kind == "changes":
                        current_cursor = step.internal_cursor
                        heartbeat_deadline = time.monotonic() + heartbeat_interval
                        yield format_sse_frame(
                            event="change",
                            event_id=step.cursor_to_emit,
                            data={
                                "space_id": actual_space_id,
                                "changes": step.changes or [],
                            },
                        )
                        if step.has_more_batches:
                            waiter.event.set()
                        continue

                    current_cursor = step.internal_cursor
                    if step.has_more_batches:
                        waiter.event.set()

                    if time.monotonic() >= heartbeat_deadline:
                        heartbeat_deadline = time.monotonic() + heartbeat_interval
                        yield format_sse_frame(
                            event="heartbeat",
                            event_id=None,
                            data={"space_id": actual_space_id},
                        )
            finally:
                hub.unregister(waiter)

        stream_resp = BoundedEventStreamResponse(
            _event_stream(),
            send_timeout_seconds=send_timeout,
            on_cleanup=lambda: hub.unregister(waiter),
        )
        stream_handed_off = True
        return stream_resp
    finally:
        if not stream_handed_off:
            hub.unregister(waiter)
