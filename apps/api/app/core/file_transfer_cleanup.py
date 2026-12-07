from __future__ import annotations

from datetime import datetime
import logging
import json
from pathlib import Path
from threading import Event as ThreadEvent, Thread

from sqlalchemy import or_
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.event_retention import DEFAULT_TELEMETRY_BATCH_LIMIT, prune_expired_telemetry_events
from app.core.file_job_retention import prune_expired_file_job_bodies
from app.core.job_blobs import (
    backfill_cold_job_blobs,
    prune_expired_space_changelog,
    resolve_job_bodies_batch,
)
from app.core.job_recovery import recover_stale_running_jobs_all_spaces
from app.models import (
    FileTransfer,
    Job,
    WorkspaceSnapshot,
    utcnow,
)


logger = logging.getLogger("agenthub.file-transfers")


def expire_file_transfer(transfer: FileTransfer, *, storage_dir: str | Path | None = None) -> None:
    paths: set[Path] = set()
    if transfer.temp_path:
        paths.add(Path(transfer.temp_path))
    if storage_dir is not None:
        root = Path(storage_dir).resolve()
        paths.add(root / transfer.transfer_id)
        paths.update(root.glob(f".{transfer.transfer_id}.*.part"))
    temp_removed = not transfer.temp_path
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Unable to remove expired transfer content %s: %s", transfer.transfer_id, path)
        if transfer.temp_path and path == Path(transfer.temp_path) and not path.exists():
            temp_removed = True
    if temp_removed:
        transfer.temp_path = ""
    transfer.status = "expired"
    transfer.updated_at = utcnow()


def cleanup_expired_file_transfers(
    db: Session,
    *,
    space_id: str | None = None,
    storage_dir: str | Path | None = None,
    limit: int = 500,
) -> int:
    query = db.query(FileTransfer).filter(
        FileTransfer.expires_at <= utcnow(),
        or_(FileTransfer.status != "expired", FileTransfer.temp_path != ""),
    )
    if space_id is not None:
        query = query.filter(FileTransfer.space_id == space_id)
    expired = query.order_by(FileTransfer.expires_at).limit(max(1, limit)).all()
    protected_transfer_ids: set[str] = set()
    spaces = {item.space_id for item in expired if item.space_id is not None}
    if spaces:
        completed_snapshot_ids: set[str] = set()
        completed_apply_jobs = db.query(Job).filter(
            Job.space_id.in_(spaces),
            Job.kind == "workspace_snapshot_apply",
            Job.status.in_(("succeeded", "failed", "cancelled")),
        ).all()
        resolved_apply = resolve_job_bodies_batch(db, completed_apply_jobs)
        for apply_job in completed_apply_jobs:
            payload_json = resolved_apply.get(apply_job.job_id, (apply_job.payload_json, None, None))[0]
            try:
                payload = json.loads(payload_json)
                snapshot_id = payload.get("snapshot_id")
            except (AttributeError, TypeError, ValueError):
                continue
            if isinstance(snapshot_id, str) and snapshot_id:
                completed_snapshot_ids.add(snapshot_id)
        snapshots = db.query(WorkspaceSnapshot).filter(
            WorkspaceSnapshot.space_id.in_(spaces)
        ).all()
        candidate_ids = {item.transfer_id for item in expired}
        for snapshot in snapshots:
            if snapshot.snapshot_id in completed_snapshot_ids:
                continue
            try:
                manifest = json.loads(snapshot.manifest_json)
                objects = manifest.get("objects", [])
            except (AttributeError, TypeError, ValueError):
                logger.warning(
                    "Unable to inspect snapshot manifest %s during transfer cleanup",
                    snapshot.snapshot_id,
                )
                continue
            for item in objects if isinstance(objects, list) else ():
                object_id = item.get("object_id") if isinstance(item, dict) else None
                if object_id in candidate_ids:
                    protected_transfer_ids.add(object_id)
    removed = 0
    for transfer in expired:
        if transfer.transfer_id in protected_transfer_ids:
            continue
        expire_file_transfer(transfer, storage_dir=storage_dir)
        removed += 1
    return removed


def run_control_plane_maintenance_once(
    target,
    *,
    storage_dir: str | Path | None = None,
    legacy_body_ttl_seconds: int | None = None,
    event_batch_limit: int = DEFAULT_TELEMETRY_BATCH_LIMIT,
    now: datetime | None = None,
    commit: bool = True,
) -> int:
    """Deterministic single-pass control-plane maintenance across all spaces."""
    from sqlalchemy import text
    from app.core.privacy_controls import cleanup_expired_voice_content
    from app.services import (
        reconcile_missing_summary_timeline_rows,
        reconcile_stale_plan_exit_permissions,
    )

    if not isinstance(target, Session):
        app = getattr(target, "app", target)
        state = getattr(app, "state", None)
        if state is not None and hasattr(state, "SessionLocal"):
            settings = getattr(state, "settings", None)
            eff_dir = storage_dir if storage_dir is not None else (
                settings.file_transfer_dir if settings is not None else None
            )
            eff_ttl = legacy_body_ttl_seconds if legacy_body_ttl_seconds is not None else (
                settings.legacy_file_job_body_ttl_seconds if settings is not None else None
            )
            with state.SessionLocal() as db:
                return run_control_plane_maintenance_once(
                    db,
                    storage_dir=eff_dir,
                    legacy_body_ttl_seconds=eff_ttl,
                    event_batch_limit=event_batch_limit,
                    now=now,
                    commit=commit,
                )
        if callable(target):
            with target() as db:
                return run_control_plane_maintenance_once(
                    db,
                    storage_dir=storage_dir,
                    legacy_body_ttl_seconds=legacy_body_ttl_seconds,
                    event_batch_limit=event_batch_limit,
                    now=now,
                    commit=commit,
                )

    db: Session = target
    bind = db.get_bind()
    if bind is not None and bind.dialect.name == "sqlite":
        qo_row = db.execute(text("PRAGMA query_only")).first()
        if qo_row is not None and int(qo_row[0] or 0) == 1:
            return 0

    settings = get_settings()
    ttl = (
        int(legacy_body_ttl_seconds)
        if legacy_body_ttl_seconds is not None
        else int(settings.legacy_file_job_body_ttl_seconds)
    )
    eff_storage_dir = storage_dir if storage_dir is not None else settings.file_transfer_dir

    count = 0
    count += recover_stale_running_jobs_all_spaces(db)
    count += prune_expired_file_job_bodies(db, ttl_seconds=ttl, now=now)
    count += cleanup_expired_file_transfers(db, storage_dir=eff_storage_dir)
    count += cleanup_expired_voice_content(db)
    from app.routers.remote_assist import expire_stale_remote_assist_sessions
    count += expire_stale_remote_assist_sessions(db)
    if settings.runtime_fabric_enabled:
        from app.runtime_fabric_service import RuntimeFabricService
        count += RuntimeFabricService(db).expire_due(limit=200, now=now)
    count += reconcile_missing_summary_timeline_rows(db, limit=500)
    count += reconcile_stale_plan_exit_permissions(db, space_id=None, limit=200)
    if event_batch_limit > 0:
        count += prune_expired_telemetry_events(
            db,
            batch_limit=event_batch_limit,
            now=now,
        )
    if commit and (count > 0 or db.new or db.dirty or db.deleted):
        db.commit()
    if commit:
        if settings.job_blobs_split_enabled:
            backfill_cold_job_blobs(db)
        cl_res = prune_expired_space_changelog(db, now=now)
        count += int(cl_res.get("pruned_rows", 0))
    return count


class FileTransferCleanupWorker:
    def __init__(
        self,
        session_factory,
        *,
        interval_seconds: float = 30.0,
        storage_dir: str | Path = ".runtime/file-transfers",
        legacy_body_ttl_seconds: int = 86400,
    ):
        self._session_factory = session_factory
        self._interval_seconds = min(float(interval_seconds), 30.0) if interval_seconds > 0 else 30.0
        self._storage_dir = storage_dir
        self._legacy_body_ttl_seconds = legacy_body_ttl_seconds
        self._stop_event = ThreadEvent()
        self._thread: Thread | None = None

    @property
    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def interval_seconds(self) -> float:
        return self._interval_seconds

    def run_once(self) -> int:
        try:
            with self._session_factory() as db:
                return run_control_plane_maintenance_once(
                    db,
                    storage_dir=self._storage_dir,
                    legacy_body_ttl_seconds=self._legacy_body_ttl_seconds,
                )
        except OperationalError as exc:
            logger.debug("Control-plane background maintenance skipped due to OperationalError: %s", exc)
            return 0

    def _run(self) -> None:
        while not self._stop_event.wait(self._interval_seconds):
            try:
                self.run_once()
            except Exception:
                logger.exception("Background control-plane maintenance pass failed")

    def start(self) -> None:
        if self.is_alive:
            return
        self._stop_event.clear()
        self._thread = Thread(target=self._run, name="agenthub-file-transfer-cleanup", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=max(2.0, self._interval_seconds + 1.0))
