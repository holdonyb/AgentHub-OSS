"""Background reconciliation of elastic runtime leases.

Provider calls run in a worker thread so the event loop never waits on the
cloud. A request that records new demand wakes the loop at once; while any
lease is still converging the loop polls quickly, otherwise it sleeps for the
configured interval. ``python -m app.cloud_runtime_reaper drain`` reclaims every
machine before the feature is switched off.
"""

from __future__ import annotations

import asyncio
import logging
import sys

from app.cloud_runtime import drain_leases, reconcile_due_leases

logger = logging.getLogger("agenthub.cloud_runtime")

FAST_POLL_SECONDS = 5.0


def run_once(app) -> int:
    return reconcile_due_leases(
        app.state.SessionLocal,
        settings=app.state.settings,
        provider=getattr(app.state, "cloud_runtime_provider", None),
    )


async def _sleep(stop: asyncio.Event, wake: asyncio.Event, timeout: float) -> None:
    waiters = [asyncio.ensure_future(stop.wait()), asyncio.ensure_future(wake.wait())]
    try:
        await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for waiter in waiters:
            waiter.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)


async def loop(app, stop: asyncio.Event) -> None:
    settings = app.state.settings
    interval = float(settings.cloud_runtime_reaper_interval_seconds)
    wake = asyncio.Event()
    app.state.cloud_runtime_wakeup = (asyncio.get_running_loop(), wake)
    try:
        while not stop.is_set():
            wake.clear()
            converging = 0
            try:
                converging = await asyncio.to_thread(run_once, app)
            except Exception:
                logger.exception("Cloud runtime reconciliation pass failed")
            fast = float(getattr(app.state, "cloud_runtime_poll_seconds", FAST_POLL_SECONDS))
            await _sleep(stop, wake, min(interval, fast) if converging else interval)
    finally:
        app.state.cloud_runtime_wakeup = None


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments != ["drain"]:
        print("usage: python -m app.cloud_runtime_reaper drain", file=sys.stderr)
        return 2
    from app.core.config import Settings
    from app.core.database import create_db_engine, create_session_local

    settings = Settings()
    engine = create_db_engine(settings.database_url)
    session_factory = create_session_local(engine)
    session_factory.configure(info={"agenthub_settings": settings})
    try:
        remaining = drain_leases(session_factory, settings=settings)
    finally:
        engine.dispose()
    for lease_id in remaining:
        print(lease_id)
    return 1 if remaining else 0


if __name__ == "__main__":
    raise SystemExit(main())
