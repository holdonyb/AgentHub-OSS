from __future__ import annotations

from app.core.resource_access import filter_events_query, filter_jobs_query

from datetime import timedelta

from fastapi import APIRouter, Depends
from fastapi import Query
from sqlalchemy.orm import defer, undefer

from app.core.deps import Actor, DbSession, require_min_role
from app.core.job_blobs import has_job_blobs_schema
from app.models import Event, Job, utcnow
from app.services import event_out, job_summary_out

router = APIRouter()


def _events_out(db: DbSession, events: list[Event]) -> list[dict]:
    # Old workers may have persisted arbitrary file error text in audit events.
    # Apply this on reads too so an upgrade protects existing records.
    ids = {event.source_id for event in events if event.source_type == "job"}
    file_ids = {row.job_id for row in db.query(Job.job_id).filter(
        Job.job_id.in_(ids), Job.kind.startswith("file_", autoescape=True),
        Job.space_id.in_({event.space_id for event in events if event.space_id}),
    ).all()} if ids else set()
    results = []
    for event in events:
        result = event_out(event)
        if event.source_type == "job" and event.source_id in file_ids:
            payload = result["payload"] if isinstance(result["payload"], dict) else {}
            result["payload"] = {key: value for key, value in payload.items()
                                 if key in {"kind", "code", "worker_id", "workspace_root", "reveal_sensitive"}}
        results.append(result)
    return results


@router.get("/api/events/slo-source")
def reliability_slo_source(
    db: DbSession,
    actor: Actor = Depends(require_min_role("viewer")),
    days: int = Query(7, ge=1, le=30),
    limit: int = Query(5000, ge=1, le=20000),
):
    cutoff = utcnow() - timedelta(days=days)
    events = (
        filter_events_query(db, actor, db.query(Event))
        .filter(Event.space_id == actor.space_id)
        .filter(Event.created_at >= cutoff)
        .order_by(Event.created_at.asc(), Event.id.asc())
        .limit(limit)
        .all()
    )
    jobs_query = (
        filter_jobs_query(db, actor, db.query(Job))
        .options(defer(Job.result_text, raiseload=True))
        .filter(Job.space_id == actor.space_id)
        .filter(Job.created_at >= cutoff)
        .order_by(Job.created_at.asc(), Job.id.asc())
        .limit(limit)
    )
    if has_job_blobs_schema(db):
        jobs_query = jobs_query.options(undefer(Job.cold_mask), undefer(Job.body_pruned_at))
    jobs = jobs_query.all()
    return {
        "window_days": days,
        "window_start": cutoff,
        "generated_at": utcnow(),
        "event_count": len(events),
        "job_count": len(jobs),
        "events": _events_out(db, events),
        "jobs": [job_summary_out(job) for job in jobs],
    }


@router.get("/api/events")
def list_events(db: DbSession, actor: Actor = Depends(require_min_role("viewer"))):
    events = filter_events_query(db, actor, db.query(Event)).order_by(Event.created_at.desc(), Event.id.desc()).limit(200).all()
    return {"items": _events_out(db, events)}

