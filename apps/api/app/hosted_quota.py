"""Server-enforced quotas and the usage ledger for hosted cloud execution.

Contract for the cloud runtime:

* ``check_cloud_capacity`` runs before a machine lease is created or revived,
  in the transaction that creates it.
* ``reserve_cloud_turn`` runs once a turn has been accepted and before any
  provider side effect, in the transaction that accepts the turn. It is
  idempotent per ``turn_id``: a replay never spends a second unit.

Both are synchronous, raise ``HTTPException``, never commit and return at once
when hosted mode is off, so a self-hosted installation is unaffected. Limits
apply to every caller alike; no Space role lifts them.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, NoReturn

from fastapi import HTTPException
from sqlalchemy import and_, exists, func, select
from sqlalchemy.orm import Session

from app.assistant_models import AssistantTurn
from app.core.config import Settings
from app.core.spaces import ROLE_RANK
from app.hosted_gate import lock_gate
from app.hosted_models import HostedUsageLedger
from app.models import CloudRuntimeLease, Space, SpaceMembership, User, utcnow

if TYPE_CHECKING:
    from app.core.deps import Actor

CLOUD_GATE = "hosted.cloud_gate"
RELEASED_LEASE_STATE = "deleted"
MACHINE_CLAIM_SECONDS = 600
MAX_TURN_ID_LENGTH = 128

_TURN_MESSAGES = {
    "member": "你在这个空间{period}的云端任务额度已用完。",
    "account": "你的账号{period}的云端任务额度已用完。",
    "space": "这个空间{period}的云端任务额度已用完。",
    "global": "云端任务额度暂时用完，请稍后再试。",
}
_MACHINE_MESSAGES = {
    "member": "你在这个空间的云端执行环境已达数量上限。",
    "account": "你的账号可用的云端执行环境已达数量上限，其他空间的执行环境回收后可以再试。",
    "space": "这个空间的云端执行环境已达数量上限。",
    "global": "云端执行环境暂时没有空余名额，请稍后再试。",
}
_CONCURRENCY_MESSAGES = {
    "member": "你已有云端任务正在执行，请等它完成后再发送。",
    "space": "这个空间同时执行的云端任务已达上限，请稍后再试。",
}


def _fail(status: int, code: str, message: str, **extra: Any) -> NoReturn:
    raise HTTPException(status_code=status, detail={"message": message, "code": code, **extra})


def _limit_reached(code: str, scope: str, message: str, *, limit: int, used: int) -> NoReturn:
    if scope == "global":
        # Platform-wide totals describe other tenants and are never disclosed.
        _fail(429, code, message, scope=scope)
    _fail(429, code, message, scope=scope, limit=limit, used=used)


def cloud_available(settings: Settings) -> bool:
    from app.hosted_gateway import gateway_available

    return bool(
        settings.hosted_enabled
        and gateway_available(settings)
        and settings.hosted_global_turn_limit > 0
        and settings.hosted_global_machine_limit > 0
    )


def usage_period(settings: Settings, now: datetime) -> str:
    return now.strftime("%Y-%m-%d" if settings.hosted_usage_period == "day" else "%Y-%m")


def _period_label(settings: Settings) -> str:
    return "今日" if settings.hosted_usage_period == "day" else "本月"


def _require_not_paused(settings: Settings) -> None:
    if settings.hosted_global_turn_limit <= 0 or settings.hosted_global_machine_limit <= 0:
        _fail(503, "HOSTED_CLOUD_PAUSED", "云端执行暂时停用，请稍后再试。")


def _require_member(db: Session, actor: Actor) -> tuple[str, str]:
    """Recheck live membership; the caller's Actor may be delegated or stale."""
    space_id = getattr(actor, "space_id", None)
    if getattr(actor, "actor_type", None) != "user" or not space_id:
        _fail(403, "HOSTED_CLOUD_FORBIDDEN", "当前账号不能在这个空间使用云端执行环境。")
    role = db.scalar(
        select(SpaceMembership.role)
        .join(User, User.id == SpaceMembership.user_id)
        .join(Space, Space.space_id == SpaceMembership.space_id)
        .where(
            SpaceMembership.space_id == space_id,
            SpaceMembership.user_id == actor.actor_id,
            User.is_active.is_(True),
            Space.archived_at.is_(None),
        )
    )
    if ROLE_RANK.get(role or "", 0) < ROLE_RANK["operator"]:
        _fail(403, "HOSTED_CLOUD_FORBIDDEN", "当前账号不能在这个空间使用云端执行环境。")
    return str(space_id), str(actor.actor_id)


def _require_allowed(settings: Settings, *, profile: str, backend: str) -> None:
    if profile not in settings.hosted_cloud_profiles:
        _fail(403, "HOSTED_PROFILE_NOT_ALLOWED", "所选的云端配置暂未开放。")
    if backend not in settings.hosted_cloud_backends:
        _fail(403, "HOSTED_BACKEND_NOT_ALLOWED", "所选的执行端暂未在云端开放。")


def _turns_used(
    db: Session, period: str, *, space_id: str | None = None, user_id: str | None = None
) -> int:
    query = select(func.coalesce(func.sum(HostedUsageLedger.units), 0)).where(
        HostedUsageLedger.period == period
    )
    if space_id is not None:
        query = query.where(HostedUsageLedger.space_id == space_id)
    if user_id is not None:
        query = query.where(HostedUsageLedger.user_id == user_id)
    return int(db.scalar(query) or 0)


def _require_turn_budget(
    db: Session, settings: Settings, space_id: str, user_id: str, period: str
) -> None:
    for scope, limit, filters in (
        ("member", settings.hosted_member_turn_limit, {"space_id": space_id, "user_id": user_id}),
        ("account", settings.hosted_account_turn_limit, {"user_id": user_id}),
        ("space", settings.hosted_space_turn_limit, {"space_id": space_id}),
        ("global", settings.hosted_global_turn_limit, {}),
    ):
        used = _turns_used(db, period, **filters)
        if used >= limit:
            message = _TURN_MESSAGES[scope].format(period=_period_label(settings))
            _limit_reached("HOSTED_TURN_LIMIT_REACHED", scope, message, limit=limit, used=used)


def _holds_machine(db: Session, space_id: str, user_id: str, profile: str) -> bool:
    held = select(CloudRuntimeLease.id).where(
        CloudRuntimeLease.space_id == space_id,
        CloudRuntimeLease.user_id == user_id,
        CloudRuntimeLease.profile == profile,
        CloudRuntimeLease.lifecycle_state != RELEASED_LEASE_STATE,
    )
    return db.scalar(held.limit(1)) is not None


def _other_machine_slots(
    db: Session,
    now: datetime,
    own: tuple[str, str, str],
    *,
    space_id: str | None = None,
    user_id: str | None = None,
) -> int:
    """Slots held by anyone but ``own``: machines that exist, plus admitted turns waiting for one.

    A lease counts until the runtime marks it deleted. An admitted turn whose
    lease is missing or deleted keeps its slot for a short claim window, so two
    members reviving deleted machines cannot both pass the same ceiling.
    """

    def scoped(model: Any) -> list[Any]:
        conditions = [
            ~and_(model.space_id == own[0], model.user_id == own[1], model.profile == own[2])
        ]
        if space_id is not None:
            conditions.append(model.space_id == space_id)
        if user_id is not None:
            conditions.append(model.user_id == user_id)
        return conditions

    machines = db.scalar(
        select(func.count())
        .select_from(CloudRuntimeLease)
        .where(CloudRuntimeLease.lifecycle_state != RELEASED_LEASE_STATE, *scoped(CloudRuntimeLease))
    )
    has_machine = exists().where(
        CloudRuntimeLease.space_id == HostedUsageLedger.space_id,
        CloudRuntimeLease.user_id == HostedUsageLedger.user_id,
        CloudRuntimeLease.profile == HostedUsageLedger.profile,
        CloudRuntimeLease.lifecycle_state != RELEASED_LEASE_STATE,
    )
    waiting = (
        select(HostedUsageLedger.space_id, HostedUsageLedger.user_id, HostedUsageLedger.profile)
        .where(
            HostedUsageLedger.machine_claimed_at > now - timedelta(seconds=MACHINE_CLAIM_SECONDS),
            ~has_machine,
            *scoped(HostedUsageLedger),
        )
        .distinct()
        .subquery()
    )
    claims = db.scalar(select(func.count()).select_from(waiting))
    return int(machines or 0) + int(claims or 0)


def _require_machine_slot(
    db: Session, settings: Settings, space_id: str, user_id: str, profile: str, now: datetime
) -> None:
    if _holds_machine(db, space_id, user_id, profile):
        return
    own = (space_id, user_id, profile)
    for scope, limit, filters in (
        ("member", settings.hosted_member_machine_limit, {"space_id": space_id, "user_id": user_id}),
        ("account", settings.hosted_account_machine_limit, {"user_id": user_id}),
        ("space", settings.hosted_space_machine_limit, {"space_id": space_id}),
        ("global", settings.hosted_global_machine_limit, {}),
    ):
        used = _other_machine_slots(db, now, own, **filters)
        if used >= limit:
            _limit_reached(
                "HOSTED_MACHINE_LIMIT_REACHED", scope, _MACHINE_MESSAGES[scope], limit=limit, used=used
            )


def _require_concurrency(
    db: Session, settings: Settings, space_id: str, user_id: str, now: datetime
) -> None:
    running = (
        select(func.count())
        .select_from(HostedUsageLedger)
        .join(AssistantTurn, AssistantTurn.turn_id == HostedUsageLedger.turn_id)
        .where(
            HostedUsageLedger.space_id == space_id,
            AssistantTurn.status == "processing",
            AssistantTurn.lease_until > now,
        )
    )
    for scope, limit, query in (
        ("member", settings.hosted_member_concurrent_turns, running.where(HostedUsageLedger.user_id == user_id)),
        ("space", settings.hosted_space_concurrent_turns, running),
    ):
        used = int(db.scalar(query) or 0)
        if used >= limit:
            _limit_reached(
                "HOSTED_CONCURRENCY_LIMIT_REACHED", scope, _CONCURRENCY_MESSAGES[scope], limit=limit, used=used
            )


def check_cloud_capacity(
    db: Session, actor: Actor, settings: Settings, *, profile: str, backend: str
) -> None:
    """Refuse a machine lease that the member, account, Space or platform cannot hold."""
    if not settings.hosted_enabled:
        return
    _require_not_paused(settings)
    space_id, user_id = _require_member(db, actor)
    _require_allowed(settings, profile=profile, backend=backend)
    lock_gate(db, CLOUD_GATE)
    now = utcnow()
    if not _holds_machine(db, space_id, user_id, profile):
        # A new machine is only worth creating while a turn can still be paid for.
        _require_turn_budget(db, settings, space_id, user_id, usage_period(settings, now))
    _require_machine_slot(db, settings, space_id, user_id, profile, now)


def reserve_cloud_turn(
    db: Session, actor: Actor, settings: Settings, *, turn_id: str, profile: str, backend: str
) -> None:
    """Record one accepted turn against every budget, exactly once per ``turn_id``."""
    if not settings.hosted_enabled:
        return
    if not isinstance(turn_id, str) or not turn_id or len(turn_id) > MAX_TURN_ID_LENGTH:
        _fail(422, "HOSTED_TURN_INVALID", "任务编号无效，无法记录用量。")
    _require_not_paused(settings)
    space_id, user_id = _require_member(db, actor)
    _require_allowed(settings, profile=profile, backend=backend)
    lock_gate(db, CLOUD_GATE)
    now = utcnow()
    entry = db.scalar(select(HostedUsageLedger).where(HostedUsageLedger.turn_id == turn_id))
    if entry is not None:
        if (entry.space_id, entry.user_id, entry.profile, entry.backend) != (
            space_id,
            user_id,
            profile,
            backend,
        ):
            _fail(409, "HOSTED_TURN_CONFLICT", "这条任务的用量记录与当前请求不一致。")
        _require_machine_slot(db, settings, space_id, user_id, profile, now)
        entry.machine_claimed_at = now
        db.flush()
        return
    _require_concurrency(db, settings, space_id, user_id, now)
    _require_turn_budget(db, settings, space_id, user_id, usage_period(settings, now))
    _require_machine_slot(db, settings, space_id, user_id, profile, now)
    db.add(
        HostedUsageLedger(
            turn_id=turn_id,
            space_id=space_id,
            user_id=user_id,
            profile=profile,
            backend=backend,
            period=usage_period(settings, now),
            machine_claimed_at=now,
            created_at=now,
        )
    )
    db.flush()


def _require_hosted(settings: Settings) -> None:
    if not settings.hosted_enabled:
        _fail(404, "HOSTED_DISABLED", "当前服务未启用托管模式。")


def usage_summary(db: Session, actor: Actor, settings: Settings) -> dict[str, int]:
    """The calling member's own usage in the active Space for the current period."""
    _require_hosted(settings)
    space_id, user_id = str(actor.space_id), str(actor.actor_id)
    machines = db.scalar(
        select(func.count())
        .select_from(CloudRuntimeLease)
        .where(
            CloudRuntimeLease.space_id == space_id,
            CloudRuntimeLease.user_id == user_id,
            CloudRuntimeLease.lifecycle_state != RELEASED_LEASE_STATE,
        )
    )
    return {
        "active_machines": int(machines or 0),
        "machine_limit": settings.hosted_member_machine_limit,
        "turns_used": _turns_used(
            db, usage_period(settings, utcnow()), space_id=space_id, user_id=user_id
        ),
        "turn_limit": settings.hosted_member_turn_limit,
    }


def usage_ledger(
    db: Session, actor: Actor, settings: Settings, *, scope: str, limit: int
) -> dict[str, Any]:
    """Audit rows for the active Space: the caller's own, or every member's for its admins."""
    _require_hosted(settings)
    query = select(HostedUsageLedger).where(HostedUsageLedger.space_id == actor.space_id)
    if scope == "space":
        if ROLE_RANK.get(actor.space_role or "", 0) < ROLE_RANK["admin"]:
            _fail(403, "FORBIDDEN", "只有空间管理员可以查看全部成员的用量记录。")
    else:
        query = query.where(HostedUsageLedger.user_id == actor.actor_id)
    rows = db.scalars(
        query.order_by(HostedUsageLedger.created_at.desc(), HostedUsageLedger.id.desc()).limit(limit)
    ).all()
    return {
        "period": usage_period(settings, utcnow()),
        "items": [
            {
                "turn_id": row.turn_id,
                "user_id": row.user_id,
                "profile": row.profile,
                "backend": row.backend,
                "units": row.units,
                "period": row.period,
                "created_at": row.created_at,
            }
            for row in rows
        ],
    }
