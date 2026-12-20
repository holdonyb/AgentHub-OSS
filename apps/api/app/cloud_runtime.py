"""Elastic cloud execution leases.

One lease owns at most one machine for one member, Space and profile. HTTP
requests only record durable demand and intent in the database. Every provider
call runs in the background reconciler, which holds a single-flight claim on
the lease, re-reads the demand under a row lock and writes its intent before
it touches the provider. A machine is created or started only while an
accepted assistant turn is still waiting for it, so a lease that rests in
``stopped`` or ``deleted`` stays there until a member sends real work.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import hashlib
import hmac
import logging
import re
import threading
import time
from typing import Any, Protocol
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.assistant_execution_models import AssistantExecution
from app.assistant_models import AssistantThread, AssistantTurn
from app.core.audit import write_event
from app.core.config import Settings
from app.core.json import loads_json
from app.core.security import generate_token, hash_token
from app.models import CloudRuntimeLease, Job, Worker, WorkerEnrollment, utcnow

logger = logging.getLogger("agenthub.cloud_runtime")

ABSENT = "DELETED"
UNOWNED = "UNOWNED"
RUNNING_STATES = frozenset({"PROVISIONING", "STAGING", "RUNNING", "REPAIRING"})
HALTING_STATES = frozenset({"STOPPING", "SUSPENDING"})
HALTED_STATES = frozenset({"TERMINATED", "SUSPENDED"})

STARTUP_STATES = frozenset({"requested", "provisioning", "starting"})
SERVING_STATES = frozenset({"ready", "idle"})
ROUTABLE_STATES = STARTUP_STATES | SERVING_STATES
CONVERGING_STATES = ("requested", "provisioning", "starting", "stopping", "deleting")

SUPPORTED_BACKENDS = ("codex", "claude")
DEFAULT_PROFILES = ("default",)
BOOT_PROOF_ATTRIBUTE = "enroll-proof"
RETIRED_TRANSPORT = "retired"
CREATE_GRACE_SECONDS = 180
ENROLLMENT_TTL_SECONDS = 900
ENROLLMENT_ATTEMPTS = 12
ENROLLMENT_WINDOW_SECONDS = 60
CLAIM_PREFIX = "rc:"

MESSAGE_STARTUP_FAILED = "云端执行环境启动失败，本轮已停止。请稍后重试。"
MESSAGE_STARTUP_TIMEOUT = "云端执行环境启动超时，本轮已停止。请稍后重试。"
MESSAGE_RUNTIME_LOST = "云端执行环境已被回收，本轮已停止。请重新发送。"
MESSAGE_STOPPED_BY_MEMBER = "云端执行环境已按你的要求停止，本轮已取消。"
LEASE_ERROR_CREATE = "云机未能创建，下次使用时会重新尝试。"
LEASE_ERROR_TIMEOUT = "云机启动超时，已回收，下次使用时会重新创建。"
LEASE_ERROR_START = "云机暂时无法启动，磁盘已保留，请稍后重试。"
LEASE_ERROR_LOST = "云机已被移除，下次使用时会重新创建。"
LEASE_ERROR_UNOWNED = "同名云资源不属于这份租约，已暂停自动处理，请联系管理员。"
LEASE_ERROR_PROVIDER = "云平台暂时没有完成操作，系统会自动重试。"

_RUNTIME_ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{1,63}")
_RUNTIME_ENV_VALUE = re.compile(r"[A-Za-z0-9._~:/@%+=,-]{1,4096}")


@dataclass(frozen=True)
class ProviderInstance:
    name: str
    state: str
    address: str | None = None
    operation_id: str | None = None
    instance_id: str | None = None
    labels: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class InstanceSpec:
    name: str
    zone: str
    machine_type: str
    worker_id: str
    backend: str
    labels: Mapping[str, str]


class CloudProviderError(RuntimeError):
    """A provider call failed. ``reason`` is a stable code that is safe to audit."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(detail or reason)
        self.reason = reason


class CloudRuntimeProvider(Protocol):
    def create(self, *, spec: InstanceSpec, settings: Settings) -> ProviderInstance: ...
    def inspect(self, *, name: str, zone: str, settings: Settings) -> ProviderInstance: ...
    def start(self, *, name: str, zone: str, settings: Settings) -> ProviderInstance: ...
    def stop(self, *, name: str, zone: str, settings: Settings) -> ProviderInstance: ...
    def delete(self, *, name: str, zone: str, settings: Settings) -> ProviderInstance: ...
    def boot_attributes(self, *, name: str, zone: str, settings: Settings) -> Mapping[str, str]: ...


def _reject(code: str, message: str, status: int = 409):
    raise HTTPException(status, detail={"code": code, "message": message})


def hosted_enabled(settings: Settings) -> bool:
    return bool(getattr(settings, "hosted_enabled", False))


def allowed_profiles(settings: Settings) -> tuple[str, ...]:
    configured = settings.hosted_cloud_profiles if settings.hosted_enabled else getattr(settings, "cloud_runtime_profiles", None)
    values = tuple(str(item) for item in configured) if configured else ()
    return values or DEFAULT_PROFILES


def route_profile(cloud_route: Mapping[str, Any]) -> str:
    return str(cloud_route.get("profile") or "default")


def lease_summary(lease: CloudRuntimeLease) -> dict[str, Any]:
    return {
        "lease_id": lease.id,
        "profile": lease.profile,
        "provider": lease.provider,
        "provider_instance_name": lease.provider_instance_name,
        "worker_id": lease.worker_id,
        "backend": lease.backend,
        "lifecycle_state": lease.lifecycle_state,
        "provider_state": lease.provider_state,
        "idle_deadline": lease.idle_deadline,
        "retention_deadline": lease.retention_deadline,
        "last_activity_at": lease.last_activity_at,
        "provisioned_at": lease.provisioned_at,
        "stopped_at": lease.stopped_at,
        "deleted_at": lease.deleted_at,
        "last_error": lease.last_error,
    }


def _provider(settings: Settings, override: CloudRuntimeProvider | None = None) -> CloudRuntimeProvider:
    if override is not None:
        return override
    if settings.cloud_runtime_provider != "gcp":
        raise CloudProviderError("config_invalid", f"Unsupported cloud runtime provider: {settings.cloud_runtime_provider}")
    from app.cloud_runtime_gcp import shared_provider

    return shared_provider()


def request_reconcile(app) -> None:
    """Nudge the background reconciler. Durable lease state stays the source of truth."""
    waker = getattr(app.state, "cloud_runtime_wakeup", None)
    if not waker:
        return
    loop, event = waker
    try:
        loop.call_soon_threadsafe(event.set)
    except RuntimeError:
        pass


def _label(value: str) -> str:
    return re.sub(r"[^a-z0-9_-]", "-", value.lower())[:63]


def instance_labels(lease: CloudRuntimeLease) -> dict[str, str]:
    return {
        "managed-by": "agenthub",
        "agenthub-runtime": "elastic",
        "agenthub-lease": _label(lease.id),
        "agenthub-worker": _label(lease.worker_id),
    }


def _instance_ref(lease: CloudRuntimeLease, instance: ProviderInstance) -> str:
    return f"{lease.provider}://{lease.zone}/{lease.provider_instance_name}#{instance.instance_id}"


def _recorded_instance_id(lease: CloudRuntimeLease) -> str | None:
    reference = lease.provider_instance_url or ""
    return reference.rsplit("#", 1)[1] if "#" in reference else None


def _ownership(lease: CloudRuntimeLease, instance: ProviderInstance) -> str:
    """Classify a provider instance as this lease's ``current`` or ``stale`` machine, or ``foreign``."""
    labels = instance.labels or {}
    if labels.get("managed-by") != "agenthub":
        return "foreign"
    worker = _label(lease.worker_id)
    bound = labels.get("agenthub-lease")
    if bound is None:
        return "current" if labels.get("worker-id") == worker else "foreign"
    if bound != _label(lease.id):
        return "foreign"
    if labels.get("agenthub-worker") != worker:
        return "stale"
    recorded = _recorded_instance_id(lease)
    if recorded and instance.instance_id and recorded != instance.instance_id:
        return "foreign"
    return "current"


def _observe(lease: CloudRuntimeLease, instance: ProviderInstance) -> None:
    lease.provider_state = instance.state
    if instance.instance_id and instance.state != ABSENT:
        lease.provider_instance_url = _instance_ref(lease, instance)


def _event(db: Session, lease: CloudRuntimeLease, event_type: str, *, level: str = "info", **payload: Any) -> None:
    write_event(
        db,
        space_id=lease.space_id,
        actor_type="system",
        actor_id="cloud-runtime",
        source_type="cloud_runtime",
        source_id=lease.id,
        event_type=event_type,
        level=level,
        payload={"state": lease.lifecycle_state, "worker_id": lease.worker_id, **payload},
    )


def _touch(lease: CloudRuntimeLease, settings: Settings, now: datetime) -> None:
    lease.last_activity_at = now
    lease.idle_deadline = now + timedelta(seconds=settings.cloud_runtime_idle_seconds)
    lease.retention_deadline = now + timedelta(seconds=settings.cloud_runtime_retention_seconds)
    lease.updated_at = now


def _new_worker_id() -> str:
    return f"cloud-{uuid4().hex[:20]}"


def _enrollment_label(worker_id: str) -> str:
    return f"cloud:{worker_id}"


def _worker(db: Session, lease: CloudRuntimeLease) -> Worker | None:
    return db.scalar(select(Worker).where(Worker.space_id == lease.space_id, Worker.worker_id == lease.worker_id))


def worker_ready(db: Session, lease: CloudRuntimeLease, settings: Settings, now: datetime) -> bool:
    worker = _worker(db, lease)
    if worker is None or worker.status == "offline" or worker.last_heartbeat_at is None:
        return False
    floor = now - timedelta(seconds=settings.heartbeat_offline_seconds)
    if lease.lifecycle_state in STARTUP_STATES and lease.last_activity_at > floor:
        floor = lease.last_activity_at
    return worker.last_heartbeat_at >= floor


def _owned_by(space_id: str, user_id: str, profile: str):
    return (
        CloudRuntimeLease.space_id == space_id,
        CloudRuntimeLease.user_id == user_id,
        CloudRuntimeLease.profile == profile,
    )


def lease_for(db: Session, space_id: str, user_id: str, profile: str) -> CloudRuntimeLease | None:
    return db.scalar(select(CloudRuntimeLease).where(*_owned_by(space_id, user_id, profile)))


def lock_lease(db: Session, space_id: str, user_id: str, profile: str) -> CloudRuntimeLease | None:
    """Serialize with the reconciler and other requests, then read the lease state fresh."""
    db.flush()
    owner = _owned_by(space_id, user_id, profile)
    db.execute(update(CloudRuntimeLease).where(*owner).values(updated_at=CloudRuntimeLease.updated_at))
    return db.scalar(select(CloudRuntimeLease).where(*owner).execution_options(populate_existing=True))


def managed_worker_ids(db: Session, space_id: str) -> set[str]:
    return set(db.scalars(select(CloudRuntimeLease.worker_id).where(CloudRuntimeLease.space_id == space_id)))


def managed_worker(db: Session, space_id: str, worker_id: str) -> bool:
    return db.scalar(
        select(CloudRuntimeLease.id)
        .where(CloudRuntimeLease.space_id == space_id, CloudRuntimeLease.worker_id == worker_id)
        .limit(1)
    ) is not None


def _cloud_turns(db: Session, lease: CloudRuntimeLease, *, alive_at: datetime | None = None):
    query = (
        select(AssistantTurn, AssistantExecution)
        .join(AssistantExecution, AssistantExecution.turn_id == AssistantTurn.turn_id)
        .join(AssistantThread, AssistantThread.thread_id == AssistantTurn.thread_id)
        .where(
            AssistantThread.space_id == lease.space_id,
            AssistantThread.actor_id == lease.user_id,
            AssistantTurn.status == "processing",
            AssistantExecution.route_json.contains('"cloud_runtime"'),
        )
    )
    if alive_at is not None:
        query = query.where(AssistantTurn.lease_until > alive_at)
    rows = []
    for turn, run in db.execute(query).all():
        cloud_route = loads_json(run.route_json, {}).get("cloud_runtime")
        if isinstance(cloud_route, dict) and route_profile(cloud_route) == lease.profile:
            rows.append((turn, run))
    return rows


def has_demand(db: Session, lease: CloudRuntimeLease, now: datetime) -> bool:
    """True while an accepted assistant turn is still waiting for or using this machine."""
    return bool(_cloud_turns(db, lease, alive_at=now))


def _has_active_jobs(db: Session, lease: CloudRuntimeLease, settings: Settings, now: datetime) -> bool:
    horizon = now - timedelta(seconds=max(settings.default_session_job_timeout_seconds, settings.claimed_job_stale_seconds))
    return db.scalar(
        select(Job.id)
        .where(
            Job.space_id == lease.space_id,
            Job.worker_id == lease.worker_id,
            Job.status.in_(("queued", "running")),
            Job.updated_at >= horizon,
        )
        .limit(1)
    ) is not None


def _fail_turns(db: Session, lease: CloudRuntimeLease, message: str, now: datetime, *, status: str = "failed") -> int:
    count = 0
    for turn, run in _cloud_turns(db, lease):
        changed = db.execute(
            update(AssistantTurn)
            .where(AssistantTurn.turn_id == turn.turn_id, AssistantTurn.status == "processing")
            .values(status=status, error=message, updated_at=now)
        )
        if not changed.rowcount:
            continue
        count += 1
        if run.job_id:
            db.execute(
                update(Job)
                .where(Job.job_id == run.job_id, Job.space_id == lease.space_id, Job.status.in_(("queued", "running")))
                .values(status="cancelled", completed_at=now, updated_at=now)
            )
    return count


def _revoke_runtime_environment(db: Session, lease: CloudRuntimeLease, settings: Settings) -> None:
    try:
        from app import hosted_gateway
    except ImportError:
        return
    revoke = getattr(hosted_gateway, "revoke_runtime_environment", None)
    if revoke is None:
        return
    try:
        revoke(db, lease, settings)
    except Exception:
        logger.exception("Could not revoke runtime credentials for lease %s", lease.id)


def _runtime_environment(db: Session, lease: CloudRuntimeLease, settings: Settings) -> dict[str, str]:
    try:
        from app import hosted_gateway
    except ImportError:
        return {}
    issue = getattr(hosted_gateway, "issue_runtime_environment", None)
    if issue is None:
        return {}
    values = issue(db, lease, settings) or {}
    result: dict[str, str] = {}
    for name, value in list(values.items())[:16]:
        if (isinstance(name, str) and _RUNTIME_ENV_NAME.fullmatch(name)
                and isinstance(value, str) and _RUNTIME_ENV_VALUE.fullmatch(value)):
            result[name] = value
    return result


def _retire_generation(db: Session, lease: CloudRuntimeLease, settings: Settings, now: datetime) -> None:
    """Make the machine generation that is going away unusable.

    Its Worker credential stops working and its queued work is cancelled. The
    member's grant stays, so sessions recorded on that machine remain readable.
    """
    _revoke_runtime_environment(db, lease, settings)
    worker = _worker(db, lease)
    if worker is not None:
        worker.token_hash = hash_token(generate_token("retired"))
        worker.status = "offline"
        worker.transport_state = RETIRED_TRANSPORT
        worker.updated_at = now
    db.execute(
        update(Job)
        .where(Job.space_id == lease.space_id, Job.worker_id == lease.worker_id, Job.status.in_(("queued", "running")))
        .values(status="cancelled", completed_at=now, updated_at=now)
    )
    db.execute(
        update(WorkerEnrollment)
        .where(
            WorkerEnrollment.space_id == lease.space_id,
            WorkerEnrollment.label == _enrollment_label(lease.worker_id),
            WorkerEnrollment.used_at.is_(None),
            WorkerEnrollment.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )


def _begin_generation(db: Session, lease: CloudRuntimeLease, settings: Settings, *, backend: str, now: datetime) -> None:
    """Start a fresh machine generation for real demand. The previous Worker identity is never reused."""
    _retire_generation(db, lease, settings, now)
    if lease.lifecycle_state == "deleted":
        lease.provider = settings.cloud_runtime_provider
        lease.zone = settings.cloud_runtime_zone
    lease.machine_type = settings.cloud_runtime_machine_type
    lease.worker_id = _new_worker_id()
    lease.backend = backend
    lease.lifecycle_state = "requested"
    lease.provider_state = None
    lease.provider_instance_url = None
    lease.provisioned_at = None
    lease.stopped_at = None
    lease.deleted_at = None
    lease.last_error = None
    _touch(lease, settings, now)


def _mark_ready(db: Session, lease: CloudRuntimeLease, settings: Settings, now: datetime) -> None:
    lease.lifecycle_state = "ready"
    lease.provisioned_at = lease.provisioned_at or now
    lease.stopped_at = None
    lease.last_error = None
    _touch(lease, settings, now)
    _event(db, lease, "cloud_runtime.ready")


def _mark_deleted(db: Session, lease: CloudRuntimeLease, settings: Settings, now: datetime) -> None:
    _retire_generation(db, lease, settings, now)
    lease.lifecycle_state = "deleted"
    lease.provider_state = ABSENT
    lease.provider_instance_url = None
    lease.deleted_at = now
    lease.idle_deadline = None
    lease.retention_deadline = None
    lease.updated_at = now
    _event(db, lease, "cloud_runtime.deleted")


def _fail(
    db: Session,
    lease: CloudRuntimeLease,
    settings: Settings,
    now: datetime,
    *,
    reason: str,
    lease_error: str,
    turn_error: str,
    unowned: bool = False,
) -> None:
    _fail_turns(db, lease, turn_error, now)
    _retire_generation(db, lease, settings, now)
    lease.lifecycle_state = "failed"
    lease.last_error = lease_error
    if unowned:
        lease.provider_state = UNOWNED
    lease.updated_at = now
    _event(db, lease, "cloud_runtime.failed", level="warning", reason=reason)


def resolve_request(settings: Settings, *, profile: str, backend: str) -> dict[str, str]:
    """Validate a turn's cloud route without touching the database or the provider."""
    if not settings.cloud_runtime_enabled:
        _reject("CLOUD_RUNTIME_DISABLED", "云端执行环境尚未启用，请联系空间管理员。", 503)
    if settings.hosted_enabled:
        from app.hosted_gateway import gateway_available
        if not gateway_available(settings):
            _reject("HOSTED_GATEWAY_UNAVAILABLE", "云端模型服务尚未配置，请联系管理员。", 503)
    if profile not in allowed_profiles(settings):
        _reject("CLOUD_RUNTIME_PROFILE_UNSUPPORTED", "当前空间只提供默认的云端执行环境。", 422)
    resolved = backend or settings.cloud_runtime_backend
    if resolved not in SUPPORTED_BACKENDS:
        _reject("CLOUD_RUNTIME_BACKEND_UNSUPPORTED", "云端执行环境暂不支持所选执行端。", 422)
    return {"profile": profile, "backend": resolved}


def _hosted_quota():
    try:
        from app import hosted_quota
    except ImportError:
        logger.error("Hosted mode is enabled but app.hosted_quota cannot be imported")
        _reject("CLOUD_RUNTIME_QUOTA_UNAVAILABLE", "托管额度服务暂时不可用，请稍后重试。", 503)
    return hosted_quota


def _create_lease(
    db: Session, *, space_id: str, user_id: str, profile: str, backend: str, settings: Settings, now: datetime
) -> CloudRuntimeLease | None:
    stable = hashlib.sha256(f"{space_id}:{user_id}:{profile}".encode()).hexdigest()[:18]
    lease = CloudRuntimeLease(
        space_id=space_id,
        user_id=user_id,
        profile=profile,
        provider=settings.cloud_runtime_provider,
        provider_instance_name=f"ah-{stable}",
        zone=settings.cloud_runtime_zone,
        machine_type=settings.cloud_runtime_machine_type,
        worker_id=_new_worker_id(),
        backend=backend,
        lifecycle_state="requested",
        last_activity_at=now,
        idle_deadline=now + timedelta(seconds=settings.cloud_runtime_idle_seconds),
        retention_deadline=now + timedelta(seconds=settings.cloud_runtime_retention_seconds),
        created_at=now,
        updated_at=now,
    )
    try:
        with db.begin_nested():
            db.add(lease)
            db.flush()
    except IntegrityError:
        return None
    return lease


def _record_demand(db: Session, lease: CloudRuntimeLease, settings: Settings, *, backend: str, now: datetime) -> None:
    state = lease.lifecycle_state
    if state == "deleted" or (state == "failed" and lease.provider_state == UNOWNED):
        _begin_generation(db, lease, settings, backend=backend, now=now)
        _event(db, lease, "cloud_runtime.requested")
        return
    if state == "failed":
        lease.backend = backend
        lease.updated_at = now
        return
    if lease.backend != backend:
        _reject("CLOUD_RUNTIME_BACKEND_MISMATCH", "这台云端执行环境使用的是另一种执行端，需要等它回收后才能更换。")
    if state == "stopped":
        lease.lifecycle_state = "starting"
        lease.last_error = None
        _touch(lease, settings, now)
        _event(db, lease, "cloud_runtime.wake_requested")
    elif state in SERVING_STATES:
        lease.lifecycle_state = "ready"
        _touch(lease, settings, now)
    else:
        lease.updated_at = now


def admit_turn(db: Session, actor, settings: Settings, *, turn_id: str, profile: str, backend: str) -> CloudRuntimeLease:
    """Admit one accepted, unique turn and record its demand. Database only, no commit."""
    space_id, user_id = str(actor.space_id), actor.actor_id
    now = utcnow()
    lease = lock_lease(db, space_id, user_id, profile)
    needs_capacity = lease is None or lease.lifecycle_state in {"deleted", "failed"}
    if lease is not None and not needs_capacity and lease.backend != backend:
        _reject("CLOUD_RUNTIME_BACKEND_MISMATCH", "这台云端执行环境使用的是另一种执行端，需要等它回收后才能更换。")
    if hosted_enabled(settings):
        quota = _hosted_quota()
        if needs_capacity:
            quota.check_cloud_capacity(db, actor, settings, profile=profile, backend=backend)
        quota.reserve_cloud_turn(db, actor, settings, turn_id=turn_id, profile=profile, backend=backend)
    if lease is None:
        lease = _create_lease(db, space_id=space_id, user_id=user_id, profile=profile, backend=backend, settings=settings, now=now)
        if lease is not None:
            _event(db, lease, "cloud_runtime.requested")
            return lease
        lease = lock_lease(db, space_id, user_id, profile)
        if lease is None:
            _reject("CLOUD_RUNTIME_UNAVAILABLE", "云端执行环境暂时无法使用，请稍后重试。", 503)
    _record_demand(db, lease, settings, backend=backend, now=now)
    return lease


def await_runtime(db: Session, lease: CloudRuntimeLease | None, settings: Settings, now: datetime) -> str:
    """Tell a waiting turn whether its machine is ``ready``, still on its way (``wait``) or ``failed``."""
    if lease is None:
        return "failed"
    if lease.lifecycle_state in {"provisioning", "starting"} and worker_ready(db, lease, settings, now):
        _mark_ready(db, lease, settings, now)
    state = lease.lifecycle_state
    if state in SERVING_STATES:
        if not worker_ready(db, lease, settings, now):
            return "wait"
        lease.lifecycle_state = "ready"
        _touch(lease, settings, now)
        return "ready"
    if state == "stopped":
        lease.lifecycle_state = "starting"
        lease.last_error = None
        _touch(lease, settings, now)
        _event(db, lease, "cloud_runtime.wake_requested")
        return "wait"
    if state == "deleted" or (state == "failed" and lease.provider_state == UNOWNED):
        return "failed"
    return "wait"


def ready_lease(
    db: Session, space_id: str, user_id: str, profile: str, settings: Settings, now: datetime
) -> CloudRuntimeLease | None:
    """Lock the lease and return it only when its machine can take a job right now."""
    lease = lock_lease(db, space_id, user_id, profile)
    return lease if await_runtime(db, lease, settings, now) == "ready" else None


def note_activity(db: Session, space_id: str, user_id: str, profile: str, settings: Settings) -> None:
    lease = lock_lease(db, space_id, user_id, profile)
    if lease is not None and lease.lifecycle_state in SERVING_STATES:
        _touch(lease, settings, utcnow())


def request_stop(db: Session, *, space_id: str, user_id: str, profile: str) -> CloudRuntimeLease | None:
    """Record a member's stop request. The reconciler performs and confirms it."""
    lease = lock_lease(db, space_id, user_id, profile)
    if lease is None:
        return None
    state = lease.lifecycle_state
    if state not in ROUTABLE_STATES:
        return lease
    now = utcnow()
    _fail_turns(db, lease, MESSAGE_STOPPED_BY_MEMBER, now, status="cancelled")
    if state == "provisioning":
        lease.lifecycle_state = "deleting"
    elif state != "requested":
        lease.lifecycle_state = "stopping"
    lease.updated_at = now
    _event(db, lease, "cloud_runtime.stop_requested")
    return lease


class _AttemptLimiter:
    def __init__(self, limit: int, window_seconds: float, capacity: int = 4096) -> None:
        self._limit = limit
        self._window = window_seconds
        self._capacity = capacity
        self._attempts: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            if len(self._attempts) >= self._capacity:
                for stale in [name for name, seen in self._attempts.items() if not seen or now - seen[-1] > self._window]:
                    self._attempts.pop(stale, None)
            attempts = self._attempts.setdefault(key, deque())
            while attempts and now - attempts[0] > self._window:
                attempts.popleft()
            if len(attempts) >= self._limit:
                return False
            attempts.append(now)
            return True


_ENROLLMENT_LIMITER = _AttemptLimiter(ENROLLMENT_ATTEMPTS, ENROLLMENT_WINDOW_SECONDS)


def _reject_enrollment():
    _reject("CLOUD_RUNTIME_ENROLLMENT_REJECTED", "云机身份校验未通过。", 403)


def issue_boot_enrollment(
    db: Session,
    *,
    settings: Settings,
    provider: CloudRuntimeProvider | None = None,
    instance: str,
    worker_id: str,
    proof: str,
) -> dict[str, Any]:
    """Exchange a machine's boot proof for a one-time Worker enrollment token.

    The machine publishes the SHA-256 of a secret it generated to its own
    guest attributes. Only that machine can write them, so reading the digest
    through the provider API and comparing it with the presented secret proves
    which machine is calling without placing any credential in its metadata.
    """
    lease = db.scalar(
        select(CloudRuntimeLease).where(
            CloudRuntimeLease.provider_instance_name == instance,
            CloudRuntimeLease.worker_id == worker_id,
        )
    )
    if not settings.cloud_runtime_enabled or lease is None or lease.lifecycle_state != "provisioning":
        _reject_enrollment()
    if not _ENROLLMENT_LIMITER.allow(lease.id):
        _reject("CLOUD_RUNTIME_ENROLLMENT_THROTTLED", "注册请求过于频繁，请稍后再试。", 429)
    lease_id, name, zone = lease.id, lease.provider_instance_name, lease.zone
    db.rollback()
    try:
        cloud = _provider(settings, provider)
        observed = cloud.inspect(name=name, zone=zone, settings=settings)
        attributes = cloud.boot_attributes(name=name, zone=zone, settings=settings) if observed.state != ABSENT else {}
    except Exception as exc:
        logger.warning("Could not verify boot proof for lease %s: %s", lease_id, exc)
        _reject("CLOUD_RUNTIME_ENROLLMENT_UNAVAILABLE", "暂时无法核对云机身份，请稍后重试。", 503)
    published = str(attributes.get(BOOT_PROOF_ATTRIBUTE) or "").strip().encode("utf-8", "ignore")
    presented = hashlib.sha256(proof.encode("utf-8")).hexdigest().encode()
    now = utcnow()
    held = db.execute(
        update(CloudRuntimeLease)
        .where(
            CloudRuntimeLease.id == lease_id,
            CloudRuntimeLease.worker_id == worker_id,
            CloudRuntimeLease.lifecycle_state == "provisioning",
        )
        .values(updated_at=CloudRuntimeLease.updated_at)
    )
    lease = db.get(CloudRuntimeLease, lease_id, populate_existing=True) if held.rowcount == 1 else None
    if (
        lease is None
        or observed.state not in RUNNING_STATES
        or _ownership(lease, observed) != "current"
        or not published
        or not hmac.compare_digest(presented, published)
        or _worker(db, lease) is not None
    ):
        db.rollback()
        _reject_enrollment()
    label = _enrollment_label(lease.worker_id)
    db.execute(
        update(WorkerEnrollment)
        .where(
            WorkerEnrollment.space_id == lease.space_id,
            WorkerEnrollment.label == label,
            WorkerEnrollment.used_at.is_(None),
            WorkerEnrollment.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )
    token = generate_token("ahe")
    db.add(WorkerEnrollment(
        space_id=lease.space_id,
        label=label,
        token_hash=hash_token(token),
        created_by=lease.user_id,
        expires_at=now + timedelta(seconds=ENROLLMENT_TTL_SECONDS),
    ))
    try:
        environment = _runtime_environment(db, lease, settings)
    except Exception:
        db.rollback()
        logger.exception("Could not issue runtime credentials for lease %s", lease_id)
        _reject("CLOUD_RUNTIME_ENROLLMENT_UNAVAILABLE", "暂时无法核对云机身份，请稍后重试。", 503)
    _observe(lease, observed)
    _event(db, lease, "cloud_runtime.enrollment_issued")
    db.commit()
    return {"enrollment_token": token, "worker_id": lease.worker_id, "runtime_env": environment}


def _claim_ttl(settings: Settings) -> int:
    return int(settings.cloud_runtime_request_timeout_seconds * 4) + 60


def _claim_live(value: str | None, now_epoch: int) -> bool:
    if not value or not value.startswith(CLAIM_PREFIX):
        return False
    try:
        return int(value.rsplit(":", 1)[1]) > now_epoch
    except (IndexError, ValueError):
        return False


def _claim(session_factory, lease_id: str, settings: Settings) -> str | None:
    """Take the single-flight claim for one lease, or return None while another flight holds it."""
    now_epoch = int(time.time())
    with session_factory() as db:
        current = db.scalar(select(CloudRuntimeLease.operation_id).where(CloudRuntimeLease.id == lease_id))
        if _claim_live(current, now_epoch):
            return None
        token = f"{CLAIM_PREFIX}{uuid4().hex}:{now_epoch + _claim_ttl(settings)}"
        unclaimed = CloudRuntimeLease.operation_id.is_(None) if current is None else CloudRuntimeLease.operation_id == current
        changed = db.execute(
            update(CloudRuntimeLease).where(CloudRuntimeLease.id == lease_id, unclaimed).values(operation_id=token)
        )
        db.commit()
        return token if changed.rowcount == 1 else None


def _release(session_factory, lease_id: str, token: str) -> None:
    try:
        with session_factory() as db:
            db.execute(
                update(CloudRuntimeLease)
                .where(CloudRuntimeLease.id == lease_id, CloudRuntimeLease.operation_id == token)
                .values(operation_id=None)
            )
            db.commit()
    except Exception:
        logger.exception("Could not release the reconcile claim for lease %s", lease_id)


def _locked(db: Session, lease_id: str, token: str) -> CloudRuntimeLease | None:
    held = db.execute(
        update(CloudRuntimeLease)
        .where(CloudRuntimeLease.id == lease_id, CloudRuntimeLease.operation_id == token)
        .values(updated_at=CloudRuntimeLease.updated_at)
    )
    if held.rowcount != 1:
        db.rollback()
        return None
    return db.get(CloudRuntimeLease, lease_id, populate_existing=True)


def _settle_without_provider(db: Session, lease: CloudRuntimeLease, settings: Settings, now: datetime) -> bool:
    """Apply the transitions that need no provider call. True when nothing else is due."""
    state = lease.lifecycle_state
    if state == "deleted" or (state == "failed" and lease.provider_state == UNOWNED):
        return True
    if state in {"provisioning", "starting"} and worker_ready(db, lease, settings, now):
        _mark_ready(db, lease, settings, now)
        return True
    if state in SERVING_STATES:
        online = worker_ready(db, lease, settings, now)
        demand = has_demand(db, lease, now)
        if online and (demand or _has_active_jobs(db, lease, settings, now)):
            _touch(lease, settings, now)
            return True
        idle = lease.idle_deadline is not None and lease.idle_deadline <= now
        return not (idle or (demand and not online))
    if state == "stopped":
        if has_demand(db, lease, now):
            lease.lifecycle_state = "starting"
            lease.last_error = None
            _touch(lease, settings, now)
            return False
        return not (lease.retention_deadline is not None and lease.retention_deadline <= now)
    return False


def _rebuild_for_demand(db: Session, lease: CloudRuntimeLease, settings: Settings, now: datetime, demand: bool) -> None:
    _mark_deleted(db, lease, settings, now)
    if demand:
        _begin_generation(db, lease, settings, backend=lease.backend, now=now)
        _event(db, lease, "cloud_runtime.requested", reason="rebuild")


def _decide_requested(db, lease, observed, settings, now, demand) -> str | None:
    if observed.state == ABSENT:
        if not demand:
            _mark_deleted(db, lease, settings, now)
            return None
        lease.lifecycle_state = "provisioning"
        lease.last_activity_at = now
        lease.last_error = None
        lease.updated_at = now
        return "create"
    if _ownership(lease, observed) == "stale":
        return None if observed.state in HALTING_STATES else "delete"
    lease.lifecycle_state = "provisioning"
    lease.updated_at = now
    _observe(lease, observed)
    _event(db, lease, "cloud_runtime.adopted")
    return None


def _decide_startup(db, lease, observed, settings, now, demand) -> str | None:
    state = lease.lifecycle_state
    absent = observed.state == ABSENT
    if not absent and worker_ready(db, lease, settings, now):
        _observe(lease, observed)
        _mark_ready(db, lease, settings, now)
        return None
    if now - lease.last_activity_at >= timedelta(seconds=settings.cloud_runtime_provision_timeout_seconds):
        if state == "starting" and not absent and observed.state in HALTED_STATES | HALTING_STATES:
            _fail_turns(db, lease, MESSAGE_STARTUP_TIMEOUT, now)
            lease.lifecycle_state = "stopped"
            lease.stopped_at = lease.stopped_at or now
            lease.last_error = LEASE_ERROR_START
            lease.updated_at = now
            _event(db, lease, "cloud_runtime.start_timeout", level="warning", reason="start_timeout")
            return None
        _fail(db, lease, settings, now, reason="startup_timeout", lease_error=LEASE_ERROR_TIMEOUT,
              turn_error=MESSAGE_STARTUP_TIMEOUT)
        return None
    if absent:
        if state == "starting":
            _rebuild_for_demand(db, lease, settings, now, demand)
        elif now - lease.last_activity_at >= timedelta(seconds=CREATE_GRACE_SECONDS):
            _fail(db, lease, settings, now, reason="instance_missing", lease_error=LEASE_ERROR_CREATE,
                  turn_error=MESSAGE_STARTUP_FAILED)
        return None
    _observe(lease, observed)
    if observed.state not in HALTED_STATES:
        return None
    if demand:
        return "start"
    lease.updated_at = now
    if lease.provisioned_at is None:
        lease.lifecycle_state = "deleting"
        return "delete"
    lease.lifecycle_state = "stopped"
    lease.stopped_at = now
    return None


def _decide_serving(db, lease, observed, settings, now, demand) -> str | None:
    if observed.state == ABSENT:
        _fail_turns(db, lease, MESSAGE_RUNTIME_LOST, now)
        lease.last_error = LEASE_ERROR_LOST
        _mark_deleted(db, lease, settings, now)
        return None
    _observe(lease, observed)
    if observed.state in HALTED_STATES:
        lease.updated_at = now
        if demand:
            lease.lifecycle_state = "starting"
            lease.last_activity_at = now
            return "start"
        lease.lifecycle_state = "stopped"
        lease.stopped_at = now
        _event(db, lease, "cloud_runtime.stopped", reason="observed")
        return None
    if demand and observed.state not in HALTING_STATES and not worker_ready(db, lease, settings, now):
        lease.lifecycle_state = "starting"
        lease.last_activity_at = now
        lease.updated_at = now
        return None
    if demand or _has_active_jobs(db, lease, settings, now):
        _touch(lease, settings, now)
        return None
    if lease.idle_deadline is not None and lease.idle_deadline <= now:
        lease.lifecycle_state = "stopping"
        lease.updated_at = now
        _event(db, lease, "cloud_runtime.stopping", reason="idle")
        return None if observed.state in HALTING_STATES else "stop"
    return None


def _decide_stopping(db, lease, observed, settings, now, demand) -> str | None:
    if observed.state == ABSENT:
        _rebuild_for_demand(db, lease, settings, now, demand)
        return None
    _observe(lease, observed)
    if observed.state in HALTED_STATES:
        lease.lifecycle_state = "stopped"
        lease.stopped_at = now
        lease.updated_at = now
        _event(db, lease, "cloud_runtime.stopped")
        if demand:
            lease.lifecycle_state = "starting"
            lease.last_activity_at = now
            return "start"
        return None
    return None if observed.state in HALTING_STATES else "stop"


def _decide_stopped(db, lease, observed, settings, now, demand) -> str | None:
    if observed.state == ABSENT:
        _rebuild_for_demand(db, lease, settings, now, demand)
        return None
    _observe(lease, observed)
    if demand:
        lease.lifecycle_state = "starting"
        lease.last_activity_at = now
        lease.updated_at = now
        return "start" if observed.state in HALTED_STATES else None
    if lease.retention_deadline is not None and lease.retention_deadline <= now:
        lease.lifecycle_state = "deleting"
        lease.updated_at = now
        _event(db, lease, "cloud_runtime.deleting", reason="retention")
        return None if observed.state in HALTING_STATES else "delete"
    return None


def _decide_cleanup(db, lease, observed, settings, now, demand) -> str | None:
    if observed.state == ABSENT:
        _rebuild_for_demand(db, lease, settings, now, demand)
        return None
    _observe(lease, observed)
    return None if observed.state in HALTING_STATES else "delete"


def _decide(db: Session, lease: CloudRuntimeLease, observed: ProviderInstance, settings: Settings, now: datetime) -> str | None:
    """Advance one lease from a fresh provider observation and return the provider action to run, if any."""
    state = lease.lifecycle_state
    if state == "deleted" or (state == "failed" and lease.provider_state == UNOWNED):
        return None
    if observed.state != ABSENT and _ownership(lease, observed) == "foreign":
        _fail(db, lease, settings, now, reason="ownership_mismatch", lease_error=LEASE_ERROR_UNOWNED,
              turn_error=MESSAGE_STARTUP_FAILED, unowned=True)
        return None
    demand = has_demand(db, lease, now)
    if state == "requested":
        return _decide_requested(db, lease, observed, settings, now, demand)
    if state in {"provisioning", "starting"}:
        return _decide_startup(db, lease, observed, settings, now, demand)
    if state in SERVING_STATES:
        return _decide_serving(db, lease, observed, settings, now, demand)
    if state == "stopping":
        return _decide_stopping(db, lease, observed, settings, now, demand)
    if state == "stopped":
        return _decide_stopped(db, lease, observed, settings, now, demand)
    if state in {"deleting", "failed"}:
        return _decide_cleanup(db, lease, observed, settings, now, demand)
    return None


def _execute(cloud: CloudRuntimeProvider, action: str, *, spec: InstanceSpec, settings: Settings) -> ProviderInstance:
    if action == "create":
        return cloud.create(spec=spec, settings=settings)
    if action == "start":
        return cloud.start(name=spec.name, zone=spec.zone, settings=settings)
    if action == "stop":
        return cloud.stop(name=spec.name, zone=spec.zone, settings=settings)
    if action == "delete":
        return cloud.delete(name=spec.name, zone=spec.zone, settings=settings)
    raise ValueError(f"Unknown cloud runtime action: {action}")


def _record_result(session_factory, lease_id, token, spec: InstanceSpec, action: str, result: ProviderInstance, settings) -> None:
    with session_factory() as db:
        lease = _locked(db, lease_id, token)
        if lease is None:
            return
        now = utcnow()
        if lease.worker_id == spec.worker_id:
            if action != "create":
                lease.provider_state = result.state
            elif result.state == ABSENT or _ownership(lease, result) != "current":
                unowned = result.state != ABSENT and _ownership(lease, result) == "foreign"
                _fail(db, lease, settings, now, reason="ownership_mismatch" if unowned else "create_failed",
                      lease_error=LEASE_ERROR_UNOWNED if unowned else LEASE_ERROR_CREATE,
                      turn_error=MESSAGE_STARTUP_FAILED, unowned=unowned)
            else:
                _observe(lease, result)
                _event(db, lease, "cloud_runtime.provisioning")
        lease.updated_at = now
        db.commit()


def _record_failure(session_factory, lease_id, token, spec: InstanceSpec, action: str, error: Exception, settings) -> None:
    reason = getattr(error, "reason", "provider_error")
    logger.warning("Cloud runtime %s failed for lease %s (%s): %s", action, lease_id, reason, error)
    with session_factory() as db:
        lease = _locked(db, lease_id, token)
        if lease is None:
            return
        now = utcnow()
        if lease.worker_id == spec.worker_id:
            if action == "create" and lease.lifecycle_state == "provisioning":
                _fail(db, lease, settings, now, reason=reason, lease_error=LEASE_ERROR_CREATE,
                      turn_error=MESSAGE_STARTUP_FAILED)
            else:
                lease.last_error = LEASE_ERROR_PROVIDER
                _event(db, lease, "cloud_runtime.provider_error", level="warning", reason=reason, kind=action)
        lease.updated_at = now
        db.commit()


def _reconcile_claimed(session_factory, lease_id: str, token: str, *, settings: Settings, provider) -> str:
    with session_factory() as db:
        lease = _locked(db, lease_id, token)
        if lease is None:
            return "lost"
        settled = _settle_without_provider(db, lease, settings, utcnow())
        state, name, zone = lease.lifecycle_state, lease.provider_instance_name, lease.zone
        db.commit()
    if settled:
        return state
    try:
        cloud = _provider(settings, provider)
        observed = cloud.inspect(name=name, zone=zone, settings=settings)
    except Exception as exc:
        logger.warning("Cloud runtime inspect failed for lease %s (%s): %s", lease_id,
                       getattr(exc, "reason", "provider_error"), exc)
        return "error"
    with session_factory() as db:
        lease = _locked(db, lease_id, token)
        if lease is None:
            return "lost"
        action = _decide(db, lease, observed, settings, utcnow())
        state = lease.lifecycle_state
        spec = InstanceSpec(
            name=lease.provider_instance_name,
            zone=lease.zone,
            machine_type=lease.machine_type,
            worker_id=lease.worker_id,
            backend=lease.backend,
            labels=instance_labels(lease),
        )
        db.commit()
    if action is None:
        return state
    try:
        result = _execute(cloud, action, spec=spec, settings=settings)
    except Exception as exc:
        _record_failure(session_factory, lease_id, token, spec, action, exc, settings)
        return "error"
    _record_result(session_factory, lease_id, token, spec, action, result, settings)
    return state


def reconcile_lease(session_factory, lease_id: str, *, settings: Settings, provider: CloudRuntimeProvider | None = None) -> str:
    """Advance one lease by at most one provider mutation. Safe to call from several processes."""
    token = _claim(session_factory, lease_id, settings)
    if token is None:
        return "busy"
    try:
        return _reconcile_claimed(session_factory, lease_id, token, settings=settings, provider=provider)
    finally:
        _release(session_factory, lease_id, token)


def _due_lease_ids(db: Session, settings: Settings, now: datetime, limit: int) -> list[str]:
    due = db.scalars(
        select(CloudRuntimeLease.id)
        .where(or_(
            CloudRuntimeLease.lifecycle_state.in_(CONVERGING_STATES),
            and_(
                CloudRuntimeLease.lifecycle_state == "failed",
                or_(CloudRuntimeLease.provider_state.is_(None), CloudRuntimeLease.provider_state != UNOWNED),
            ),
            and_(CloudRuntimeLease.lifecycle_state == "stopped", CloudRuntimeLease.retention_deadline <= now),
            and_(CloudRuntimeLease.lifecycle_state.in_(tuple(SERVING_STATES)), CloudRuntimeLease.idle_deadline <= now),
        ))
        .order_by(CloudRuntimeLease.updated_at)
        .limit(limit)
    ).all()
    silent_before = now - timedelta(seconds=settings.heartbeat_offline_seconds)
    silent = db.scalars(
        select(CloudRuntimeLease.id)
        .outerjoin(Worker, and_(
            Worker.space_id == CloudRuntimeLease.space_id,
            Worker.worker_id == CloudRuntimeLease.worker_id,
        ))
        .where(
            CloudRuntimeLease.lifecycle_state.in_(tuple(SERVING_STATES)),
            or_(
                Worker.id.is_(None),
                Worker.status == "offline",
                Worker.last_heartbeat_at.is_(None),
                Worker.last_heartbeat_at < silent_before,
            ),
        )
        .order_by(CloudRuntimeLease.updated_at)
        .limit(limit)
    ).all()
    return list(dict.fromkeys([*due, *silent]))


def converging_count(db: Session) -> int:
    return db.scalar(
        select(func.count())
        .select_from(CloudRuntimeLease)
        .where(or_(
            CloudRuntimeLease.lifecycle_state.in_(CONVERGING_STATES),
            and_(
                CloudRuntimeLease.lifecycle_state == "failed",
                or_(CloudRuntimeLease.provider_state.is_(None), CloudRuntimeLease.provider_state != UNOWNED),
            ),
        ))
    ) or 0


def reconcile_due_leases(
    session_factory, *, settings: Settings, provider: CloudRuntimeProvider | None = None, limit: int = 64
) -> int:
    """Run one reconciliation pass and return how many leases are still converging."""
    if not settings.cloud_runtime_enabled:
        return 0
    with session_factory() as db:
        lease_ids = _due_lease_ids(db, settings, utcnow(), limit)
    for lease_id in lease_ids:
        try:
            reconcile_lease(session_factory, lease_id, settings=settings, provider=provider)
        except Exception:
            logger.exception("Cloud runtime reconciliation failed for lease %s", lease_id)
    with session_factory() as db:
        return converging_count(db)


def drain_leases(
    session_factory,
    *,
    settings: Settings,
    provider: CloudRuntimeProvider | None = None,
    deadline_seconds: float = 900.0,
    poll_seconds: float = 5.0,
) -> list[str]:
    """Reclaim every machine before the feature is switched off. Returns the leases that still hold one."""
    with session_factory() as db:
        lease_ids = db.scalars(select(CloudRuntimeLease.id).where(CloudRuntimeLease.lifecycle_state != "deleted")).all()
        for lease_id in lease_ids:
            db.execute(
                update(CloudRuntimeLease)
                .where(CloudRuntimeLease.id == lease_id)
                .values(updated_at=CloudRuntimeLease.updated_at)
            )
            lease = db.get(CloudRuntimeLease, lease_id, populate_existing=True)
            if lease is None or lease.lifecycle_state == "deleted" or lease.provider_state == UNOWNED:
                continue
            now = utcnow()
            _fail_turns(db, lease, MESSAGE_RUNTIME_LOST, now)
            if lease.lifecycle_state != "failed":
                lease.lifecycle_state = "deleting"
            lease.updated_at = now
            _event(db, lease, "cloud_runtime.deleting", reason="drain")
        db.commit()
    give_up = time.monotonic() + deadline_seconds
    while True:
        with session_factory() as db:
            remaining = db.scalars(
                select(CloudRuntimeLease.id).where(
                    CloudRuntimeLease.id.in_(lease_ids),
                    CloudRuntimeLease.lifecycle_state != "deleted",
                )
            ).all() if lease_ids else []
            pending = db.scalars(
                select(CloudRuntimeLease.id).where(
                    CloudRuntimeLease.id.in_(remaining),
                    or_(CloudRuntimeLease.provider_state.is_(None), CloudRuntimeLease.provider_state != UNOWNED),
                )
            ).all() if remaining else []
        if not pending or time.monotonic() >= give_up:
            return list(remaining)
        for lease_id in pending:
            try:
                reconcile_lease(session_factory, lease_id, settings=settings, provider=provider)
            except Exception:
                logger.exception("Cloud runtime drain failed for lease %s", lease_id)
        time.sleep(poll_seconds)
