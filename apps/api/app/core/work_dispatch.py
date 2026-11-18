from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import HTTPException

from app.models import WorkRun, WorkRunControl, WorkTaskHead, new_id
from app.orchestration_service import DispatchWorkRunCommand, OrchestrationServiceError, WorkStepLeaseService


logger = logging.getLogger("agenthub.work-dispatch")


def run_work_dispatch_tick(app: Any) -> int:
    """Advance a bounded page of explicitly started Runs; never start a Run."""
    settings = app.state.settings
    if not (
        settings.orchestration_v1_scheduler_enabled
        and settings.orchestration_v1_api_enabled
        and settings.orchestration_v1_writes_enabled
    ):
        return 0
    # Import at use time: disabling the scheduler has no ACL/runtime side effects.
    from app.core.resource_access import require_project_access, revalidate_run_control_authorization

    cursor = getattr(app.state, "work_dispatch_cursor", "")
    with app.state.SessionLocal() as db:
        query = db.query(WorkRunControl.control_id).join(WorkRun, (
            (WorkRun.space_id == WorkRunControl.space_id) & (WorkRun.run_id == WorkRunControl.run_id)
        )).join(WorkTaskHead, (
            (WorkTaskHead.space_id == WorkRun.space_id)
            & (WorkTaskHead.task_head_id == WorkRun.task_head_id)
            & (WorkTaskHead.current_run_id == WorkRun.run_id)
        )).filter(WorkRunControl.state == "running", WorkRun.state == "active")
        page = query.filter(WorkRunControl.control_id > cursor).order_by(WorkRunControl.control_id).limit(32).all()
        if not page and cursor:
            page = query.order_by(WorkRunControl.control_id).limit(32).all()

    dispatched = 0
    for (control_id,) in page:
        app.state.work_dispatch_cursor = control_id
        with app.state.SessionLocal() as db:
            try:
                control = db.get(WorkRunControl, control_id)
                if control is None or control.state != "running":
                    continue
                actor = revalidate_run_control_authorization(db, control)
                run = db.get(WorkRun, control.run_id)
                if run is None or run.space_id != control.space_id or run.state != "active":
                    continue
                head = db.get(WorkTaskHead, run.task_head_id)
                if head is None or head.space_id != run.space_id or head.current_run_id != run.run_id:
                    continue
                require_project_access(db, actor, run.project_id, "work.dispatch")
                result = WorkStepLeaseService(db).dispatch_run(
                    space_id=run.space_id, actor_id=actor.actor_id, run_id=run.run_id,
                    command=DispatchWorkRunCommand(
                        mutation_id=new_id("continuous"), expected_run_version=run.version,
                        expected_control_version=control.version, max_steps=4, lease_ttl_seconds=300,
                    ),
                    record_idle=False, continuous=True,
                )
                dispatched += result.dispatched_count
            except (HTTPException, OrchestrationServiceError):
                # Authorization loss, pause, budgets and concurrent claims are
                # expected fences. A future tick re-evaluates current state.
                db.rollback()
            except Exception:
                db.rollback()
                logger.exception("Continuous Work dispatch failed for control %s", control_id)
    return dispatched


async def work_dispatch_loop(app: Any, stop_event: asyncio.Event) -> None:
    """Factory lifespan owns the stop event and task; DB work stays off the loop."""
    interval = app.state.settings.orchestration_v1_scheduler_interval_seconds
    while not stop_event.is_set():
        try:
            if app.state.settings.organization_enabled:
                from app.organization_runtime import run_organization_tick
                from app.organization_followup import tick as run_organization_followup
                await asyncio.to_thread(run_organization_tick, app)
                await asyncio.to_thread(run_organization_followup, app)
            await asyncio.to_thread(run_work_dispatch_tick, app)
        except Exception:
            logger.exception("Continuous Work dispatch tick failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except TimeoutError:
            pass
