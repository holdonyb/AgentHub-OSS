from __future__ import annotations

import asyncio
import logging

from app.cloud_runtime import reap_expired_leases, reconcile_pending_leases

logger = logging.getLogger("agenthub.cloud_runtime")


async def loop(app, stop: asyncio.Event) -> None:
    settings = app.state.settings
    while not stop.is_set():
        try:
            with app.state.SessionLocal() as db:
                reconcile_pending_leases(db, settings=settings)
                reap_expired_leases(db, settings=settings)
        except Exception:
            logger.exception("Cloud runtime reaper tick failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.cloud_runtime_reaper_interval_seconds)
        except TimeoutError:
            pass
