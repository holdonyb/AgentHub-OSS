"""Hosted sign-up: one-use emailed codes, verified accounts and private Spaces.

Nothing here runs for a self-hosted installation, where owner bootstrap and
invitations remain the only ways to create an account.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
import secrets
from typing import NoReturn

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.audit import write_event
from app.core.config import Settings
from app.core.secrets import purpose_hmac
from app.core.security import constant_time_equal, hash_password
from app.core.spaces import ensure_space_membership, set_preferred_space
from app.hosted_gate import lock_gate
from app.hosted_mail import HostedMailer
from app.hosted_models import HostedAccount, HostedEmailChallenge
from app.hosted_quota import cloud_available
from app.models import Space, User, new_id, utcnow

logger = logging.getLogger("agenthub.hosted")

REGISTRATION_GATE = "hosted.registration_gate"
# Internal IDs use a reserved, non-deliverable namespace. No user can claim an external mailbox.
USERNAME_DOMAIN = "id.agenthub.example"
CODE_DIGITS = 6
HOSTED_ACCOUNT_ROLE = "viewer"
PERSONAL_SPACE_NAME = "个人空间"
PLATFORM_SPACE_ID = "spc_default"
CHALLENGE_RETENTION = timedelta(hours=48)


class RegisterRequestIn(BaseModel):
    email: EmailStr


class UsernameLoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{3,31}$")
    password: str = Field(max_length=256)


class UsernameRegisterIn(UsernameLoginIn):
    password: str = Field(min_length=12, max_length=256)


class RegisterIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: EmailStr
    password: str = Field(min_length=12, max_length=256)
    code: str = Field(min_length=1, max_length=32)


@dataclass(frozen=True)
class PendingDelivery:
    challenge_id: str
    email: str
    code: str


def _fail(status: int, code: str, message: str, *, retry_after: int | None = None) -> NoReturn:
    headers = {"Retry-After": str(retry_after)} if retry_after else None
    raise HTTPException(status_code=status, detail={"message": message, "code": code}, headers=headers)


def _invalid_code() -> NoReturn:
    _fail(400, "HOSTED_VERIFICATION_INVALID", "验证码不正确或已失效，请重新获取。")


def registration_open(settings: Settings, mailer: HostedMailer | None) -> bool:
    return bool(
        settings.hosted_enabled and settings.hosted_registration_enabled
        and (settings.hosted_registration_method == "username" or mailer is not None)
    )


def public_status(settings: Settings, mailer: HostedMailer | None) -> dict[str, bool]:
    enabled = bool(settings.hosted_enabled)
    return {
        "enabled": enabled,
        "registration_enabled": registration_open(settings, mailer),
        "cloud_enabled": cloud_available(settings),
        "verification_required": enabled and settings.hosted_registration_method == "email_code",
        **({"username_registration": True} if enabled and settings.hosted_registration_method == "username" else {}),
    }


def verification_receipt(settings: Settings) -> dict[str, object]:
    return {
        "ok": True,
        "message": "如果这个邮箱可以注册，验证码已经发送，请查收邮件。",
        "expires_in_seconds": settings.hosted_verification_code_ttl_seconds,
        "resend_after_seconds": settings.hosted_verification_resend_seconds,
    }


def normalize_email(value: object) -> str:
    return str(value).strip().lower()


def email_key(email: str) -> str:
    """Fold sub-addresses that reach the same inbox, so one mailbox holds one hosted account."""
    local, _, domain = email.rpartition("@")
    local = local.split("+", 1)[0] or local
    if domain in {"gmail.com", "googlemail.com"}:
        local, domain = local.replace(".", "") or local, "gmail.com"
    return f"{local}@{domain}"


def _require_registration_open(settings: Settings, mailer: HostedMailer | None) -> None:
    if not registration_open(settings, mailer):
        _fail(
            404,
            "HOSTED_REGISTRATION_DISABLED",
            "当前服务未开放自助注册。已有账号可以直接登录，也可以通过邀请加入空间。",
        )


def _require_allowed_domain(settings: Settings, email: str) -> None:
    allowed = settings.hosted_allowed_email_domains
    if allowed and email.rpartition("@")[2] not in allowed:
        _fail(403, "HOSTED_EMAIL_DOMAIN_NOT_ALLOWED", "暂不支持使用这个邮箱注册，请换一个受支持的邮箱。")


def _code_hash(settings: Settings, email: str, code: str) -> str:
    return purpose_hmac("hosted-signup-code:v1", f"{email}\n{code}", settings)


def _issued(db: Session, since: datetime, *conditions) -> int:
    query = select(func.count()).select_from(HostedEmailChallenge).where(
        HostedEmailChallenge.created_at > since, *conditions
    )
    return int(db.scalar(query) or 0)


def _account_count(db: Session) -> int:
    return int(db.scalar(select(func.count()).select_from(HostedAccount)) or 0)


def _email_registered(db: Session, email: str) -> bool:
    if db.scalar(select(User.id).where(func.lower(User.email) == email).limit(1)) is not None:
        return True
    taken = select(HostedAccount.user_id).where(HostedAccount.email_key == email_key(email)).limit(1)
    return db.scalar(taken) is not None


def request_verification(
    db: Session,
    settings: Settings,
    *,
    email: object,
    client_ip: str,
    mailer: HostedMailer | None,
) -> PendingDelivery | None:
    """Issue a sign-up code and return the mail to deliver, or None when none is sent.

    The caller answers every accepted request identically. A registered address
    is recorded exactly like a new one and only the delivery is skipped, so
    neither the response nor the throttles reveal which addresses have accounts.
    """
    _require_registration_open(settings, mailer)
    normalized = normalize_email(email)
    if settings.hosted_registration_method != "email_code" or normalized.endswith("@" + USERNAME_DOMAIN):
        _fail(403, "HOSTED_EMAIL_NOT_ALLOWED", "此账号无法通过邮箱注册。")
    _require_allowed_domain(settings, normalized)
    lock_gate(db, REGISTRATION_GATE)
    now = utcnow()
    db.execute(
        delete(HostedEmailChallenge)
        .where(HostedEmailChallenge.created_at < now - CHALLENGE_RETENTION)
        .execution_options(synchronize_session=False)
    )
    requester = purpose_hmac("hosted-signup-requester:v1", client_ip, settings)
    hour_ago = now - timedelta(hours=1)
    if (
        _issued(db, hour_ago, HostedEmailChallenge.requester_hash == requester)
        >= settings.hosted_verification_ip_hourly_limit
    ):
        _fail(429, "HOSTED_VERIFICATION_RATE_LIMITED", "请求过于频繁，请稍后再试。", retry_after=3600)
    if _issued(db, now - timedelta(days=1)) >= settings.hosted_verification_daily_limit:
        _fail(503, "HOSTED_VERIFICATION_UNAVAILABLE", "今天的验证邮件已达发送上限，请明天再试。")
    if _account_count(db) >= settings.hosted_max_accounts:
        _fail(503, "HOSTED_REGISTRATION_FULL", "注册名额已满，暂时无法创建新账号。")
    latest = db.scalar(
        select(HostedEmailChallenge.created_at)
        .where(HostedEmailChallenge.email == normalized)
        .order_by(HostedEmailChallenge.created_at.desc())
        .limit(1)
    )
    cooling_down = latest is not None and latest > now - timedelta(
        seconds=settings.hosted_verification_resend_seconds
    )
    if cooling_down or (
        _issued(db, hour_ago, HostedEmailChallenge.email == normalized)
        >= settings.hosted_verification_email_hourly_limit
    ):
        db.commit()
        return None
    code = f"{secrets.randbelow(10 ** CODE_DIGITS):0{CODE_DIGITS}d}"
    registered = _email_registered(db, normalized)
    db.execute(
        update(HostedEmailChallenge)
        .where(
            HostedEmailChallenge.email == normalized,
            HostedEmailChallenge.consumed_at.is_(None),
            HostedEmailChallenge.expires_at > now,
        )
        .values(expires_at=now)
        .execution_options(synchronize_session=False)
    )
    challenge = HostedEmailChallenge(
        email=normalized,
        code_hash=_code_hash(settings, normalized, code),
        requester_hash=requester,
        delivery="suppressed" if registered else "pending",
        expires_at=now + timedelta(seconds=settings.hosted_verification_code_ttl_seconds),
        created_at=now,
    )
    db.add(challenge)
    db.commit()
    return None if registered else PendingDelivery(challenge.id, normalized, code)


def deliver_verification(
    session_factory: sessionmaker[Session],
    mailer: HostedMailer,
    settings: Settings,
    pending: PendingDelivery,
) -> None:
    """Send the code after the response is written, so timing never depends on the mail relay."""
    delivery = "sent"
    try:
        mailer.send_verification_code(
            email=pending.email,
            code=pending.code,
            ttl_minutes=max(1, settings.hosted_verification_code_ttl_seconds // 60),
        )
    except Exception as error:
        delivery = "failed"
        logger.warning("Hosted sign-up mail was not delivered: %s", type(error).__name__)
    try:
        with session_factory() as db:
            db.execute(
                update(HostedEmailChallenge)
                .where(HostedEmailChallenge.id == pending.challenge_id)
                .values(delivery=delivery)
                .execution_options(synchronize_session=False)
            )
            db.commit()
    except Exception:
        logger.exception("Hosted sign-up delivery state was not recorded")


def _spend_attempt(db: Session, settings: Settings, email: str) -> HostedEmailChallenge | None:
    """Count the guess before comparing it, so parallel guesses cannot outrun the attempt limit."""
    now = utcnow()
    active = (
        HostedEmailChallenge.email == email,
        HostedEmailChallenge.consumed_at.is_(None),
        HostedEmailChallenge.expires_at > now,
    )
    spent = db.execute(
        update(HostedEmailChallenge)
        .where(*active, HostedEmailChallenge.attempts < settings.hosted_verification_max_attempts)
        .values(attempts=HostedEmailChallenge.attempts + 1)
        .execution_options(synchronize_session=False)
    )
    challenge = None
    if spent.rowcount:
        challenge = db.scalar(
            select(HostedEmailChallenge)
            .where(*active)
            .order_by(HostedEmailChallenge.created_at.desc())
            .limit(1)
        )
    db.commit()
    return challenge


def _reserve_platform_space(db: Session, now: datetime) -> None:
    """Keep the deployment's default Space older than every personal Space.

    Startup maintenance and legacy flows treat the oldest Space as the
    deployment default. On an empty database that would be the first
    registrant's personal Space, so a memberless platform Space is created
    first. Only an operator-bootstrapped owner can ever join it.
    """
    if db.scalar(select(Space.space_id).limit(1)) is not None:
        return
    db.add(
        Space(
            space_id=PLATFORM_SPACE_ID,
            name="default space",
            slug="default",
            mode="private",
            created_at=now - timedelta(seconds=1),
        )
    )
    db.flush()


def _create_account(
    db: Session, email: str, password_hash: str, now: datetime, *, requester_hash: str | None = None,
) -> User:
    from app.core.resource_access import initialize_space_access

    _reserve_platform_space(db, now)
    user = User(email=email, password_hash=password_hash, role=HOSTED_ACCOUNT_ROLE)
    db.add(user)
    db.flush()
    space_id = new_id("spc")
    db.add(
        Space(
            space_id=space_id,
            name=PERSONAL_SPACE_NAME,
            slug=f"personal-{space_id[4:]}",
            mode="private",
            created_by=user.id,
            created_at=now,
        )
    )
    db.flush()
    ensure_space_membership(db, space_id, user, role="owner")
    db.add(
        HostedAccount(
            user_id=user.id, space_id=space_id, email_key=email_key(email),
            email_verified_at=now if requester_hash is None else None, requester_hash=requester_hash, created_at=now,
        )
    )
    db.flush()
    initialize_space_access(db, space_id)
    set_preferred_space(db, user.id, space_id)
    write_event(
        db,
        space_id=space_id,
        actor_type="user",
        actor_id=user.id,
        source_type="auth",
        source_id=user.id,
        event_type="auth.register",
        payload={"method": "email_code" if requester_hash is None else "username"},
    )
    return user


def username_id(username: str) -> str:
    return f"{username.lower()}@{USERNAME_DOMAIN}"


def register_username(db: Session, settings: Settings, payload: UsernameRegisterIn, client_ip: str) -> User:
    """Admit a local ID under the same transactional account cap as verified mail."""
    _require_registration_open(settings, None)
    if settings.hosted_registration_method != "username" or settings.hosted_allowed_email_domains:
        _fail(403, "HOSTED_USERNAME_DISABLED", "当前服务未开放用户名注册。")
    email = username_id(payload.username)
    requester = purpose_hmac("hosted-signup-requester:v1", client_ip, settings)
    password_hash = hash_password(payload.password)
    lock_gate(db, REGISTRATION_GATE)
    now = utcnow()
    hour_ago = now - timedelta(hours=1)
    db.execute(update(HostedAccount).where(
        HostedAccount.requester_hash.is_not(None), HostedAccount.created_at <= hour_ago
    ).values(requester_hash=None))
    count = select(func.count()).select_from(HostedAccount)
    recent = db.scalar(count.where(HostedAccount.requester_hash == requester))
    if recent >= settings.hosted_verification_ip_hourly_limit:
        _fail(429, "HOSTED_SIGNUP_RATE_LIMITED", "注册过于频繁，请稍后再试。", retry_after=3600)
    daily = db.scalar(count.where(HostedAccount.created_at > now - timedelta(days=1)))
    if daily >= settings.hosted_verification_daily_limit or _account_count(db) >= settings.hosted_max_accounts:
        _fail(503, "HOSTED_REGISTRATION_FULL", "当前注册名额已满，请稍后再试。")
    if _email_registered(db, email):
        _fail(409, "HOSTED_USERNAME_TAKEN", "这个用户名已被使用，请换一个或直接登录。")
    try:
        return _create_account(db, email, password_hash, now, requester_hash=requester)
    except IntegrityError:
        db.rollback()
        _fail(409, "HOSTED_USERNAME_TAKEN", "这个用户名已被使用，请换一个或直接登录。")


def register_account(
    db: Session,
    settings: Settings,
    *,
    email: object,
    password: str,
    code: str,
    mailer: HostedMailer | None,
) -> User:
    """Verify a one-use code and create the account with its private Space.

    Nothing is committed here once the code has been accepted: the caller
    commits the account, Space, membership and first session together.
    """
    _require_registration_open(settings, mailer)
    normalized = normalize_email(email)
    if settings.hosted_registration_method != "email_code" or normalized.endswith("@" + USERNAME_DOMAIN):
        _fail(403, "HOSTED_EMAIL_NOT_ALLOWED", "此账号无法通过邮箱注册。")
    _require_allowed_domain(settings, normalized)
    submitted = "".join(code.split())
    if len(submitted) != CODE_DIGITS or not (submitted.isascii() and submitted.isdigit()):
        _invalid_code()
    challenge = _spend_attempt(db, settings, normalized)
    if challenge is None or not constant_time_equal(
        challenge.code_hash, _code_hash(settings, normalized, submitted)
    ):
        _invalid_code()
    # The password is hashed only for a correct code and before the gate is
    # taken, so guesses cost no hashing work and sign-ups do not queue behind it.
    password_hash = hash_password(password)
    lock_gate(db, REGISTRATION_GATE)
    now = utcnow()
    consumed = db.execute(
        update(HostedEmailChallenge)
        .where(
            HostedEmailChallenge.id == challenge.id,
            HostedEmailChallenge.consumed_at.is_(None),
            HostedEmailChallenge.expires_at > now,
        )
        .values(consumed_at=now)
        .execution_options(synchronize_session=False)
    )
    if consumed.rowcount != 1:
        _invalid_code()
    if _email_registered(db, normalized):
        db.commit()
        _invalid_code()
    if _account_count(db) >= settings.hosted_max_accounts:
        db.rollback()
        _fail(503, "HOSTED_REGISTRATION_FULL", "注册名额已满，暂时无法创建新账号。")
    try:
        return _create_account(db, normalized, password_hash, now)
    except IntegrityError:
        db.rollback()
        _invalid_code()
