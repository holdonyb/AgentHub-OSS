from __future__ import annotations

from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import hosted_identity, hosted_quota
from app.core.audit import write_event
from app.core.deps import CSRF_COOKIE, SESSION_COOKIE, SESSION_MAX_AGE_SECONDS, Actor, DbSession, require_account_user, require_min_role, require_space_user, require_user
from app.core.json import dumps_json, loads_json
from app.core.push_devices import disable_push_device
from app.core.rate_limit import client_ip
from app.core.security import constant_time_equal, dummy_verify_password, generate_token, hash_password, hash_token, verify_password
from app.core.spaces import (
    actor_space_payload,
    ensure_default_space,
    ensure_space_membership,
    preferred_space_id,
    set_preferred_space,
)
from app.hosted_identity import RegisterIn, RegisterRequestIn, UsernameLoginIn, UsernameRegisterIn
from app.models import AccessToken, Invite, PushDevice, SessionToken, SettingEntry, Space, SpaceMembership, User, utcnow
from app.schemas import BootstrapIn, InviteAcceptIn, InviteCreateIn, LoginIn, LogoutIn, TokenCreateIn
from app.services import user_out

router = APIRouter()


def _space_payload(db: Session, user: User, space_id: str | None = None) -> dict[str, str] | None:
    query = (
        db.query(SpaceMembership)
        .join(Space, Space.space_id == SpaceMembership.space_id)
        .filter(SpaceMembership.user_id == user.id, Space.archived_at.is_(None))
    )
    target = space_id or preferred_space_id(db, user.id)
    membership = (
        query.filter(SpaceMembership.space_id == target).one_or_none() if target else None
    )
    if membership is None:
        membership = query.order_by(SpaceMembership.created_at.asc()).first()
    if membership is None:
        return None
    actor = Actor("user", user.id, "cookie", user=user, space_id=membership.space_id, space_role=membership.role)
    actor.space = membership.space
    return actor_space_payload(actor)


def _issue_session(request: Request, response: Response, db: Session, user: User) -> str:
    session_token = generate_token("ahs")
    csrf_token = generate_token("csrf")
    db.add(
        SessionToken(
            user_id=user.id,
            token_hash=hash_token(session_token),
            csrf_hash=hash_token(csrf_token),
        )
    )
    space = _space_payload(db, user)
    write_event(
        db,
        space_id=space["space_id"] if space else None,
        actor_type="user",
        actor_id=user.id,
        source_type="auth",
        source_id=user.id,
        event_type="auth.login",
    )
    db.commit()
    settings = request.app.state.settings
    response.set_cookie(
        SESSION_COOKIE,
        session_token,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        max_age=SESSION_MAX_AGE_SECONDS,
        path="/",
    )
    response.set_cookie(
        CSRF_COOKIE,
        csrf_token,
        httponly=False,
        secure=settings.cookie_secure,
        samesite="lax",
        max_age=SESSION_MAX_AGE_SECONDS,
        path="/",
    )
    return csrf_token


def _normalize_email(value: object) -> str:
    return str(value).strip().lower()


@router.post("/api/auth/bootstrap")
def bootstrap_owner(payload: BootstrapIn, request: Request, response: Response, db: DbSession):
    response.headers["Cache-Control"] = "no-store"
    normalized_email = _normalize_email(payload.email)
    settings = request.app.state.settings
    if settings.hosted_enabled and not (settings.bootstrap_token or "").strip():
        # A public hosted deployment never accepts the per-process token that
        # is only written to the service log.
        raise HTTPException(status_code=403, detail={"message": "托管模式下需要先配置 AGENTHUB_BOOTSTRAP_TOKEN，才能初始化管理员。", "code": "BOOTSTRAP_TOKEN_REQUIRED"})
    if db.query(User).count() > 0:
        raise HTTPException(status_code=409, detail={"message": "Owner already exists", "code": "BOOTSTRAP_USED"})
    bootstrap_token = request.app.state.bootstrap_token
    if not constant_time_equal(hash_token(payload.bootstrap_token), hash_token(bootstrap_token)):
        write_event(
            db,
            actor_type="anonymous",
            actor_id="anonymous",
            source_type="auth",
            source_id=normalized_email,
            event_type="auth.bootstrap_failed",
            level="warning",
        )
        db.commit()
        raise HTTPException(status_code=403, detail={"message": "Invalid bootstrap token", "code": "BOOTSTRAP_INVALID"})
    try:
        db.add(
            SettingEntry(
                scope_type="system",
                scope_id="global",
                key="auth.bootstrap_lock",
                value_json="true",
            )
        )
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail={"message": "Owner already exists", "code": "BOOTSTRAP_USED"}) from None
    if db.query(User).count() > 0:
        db.rollback()
        raise HTTPException(status_code=409, detail={"message": "Owner already exists", "code": "BOOTSTRAP_USED"})
    user = User(email=normalized_email, password_hash=hash_password(payload.password), role="owner")
    db.add(user)
    db.flush()
    space = ensure_default_space(db, owner_user=user)
    from app.core.resource_access import initialize_space_access
    initialize_space_access(db, space.space_id)
    write_event(
        db,
        space_id=space.space_id,
        actor_type="user",
        actor_id=user.id,
        source_type="auth",
        source_id=user.id,
        event_type="auth.bootstrap_owner",
    )
    csrf_token = _issue_session(request, response, db, user)
    return {"user": user_out(user), "csrf_token": csrf_token, "space": _space_payload(db, user)}


@router.post("/api/auth/login")
def login(payload: LoginIn | UsernameLoginIn, request: Request, response: Response, db: DbSession):
    response.headers["Cache-Control"] = "no-store"
    if isinstance(payload, UsernameLoginIn):
        if not request.app.state.settings.hosted_enabled:
            raise HTTPException(status_code=422, detail={"message": "Email required", "code": "EMAIL_REQUIRED"})
        normalized_email = hosted_identity.username_id(payload.username)
    else:
        normalized_email = _normalize_email(payload.email)
    user = db.query(User).filter(User.email == normalized_email).one_or_none()
    if user is None:
        user = (
            db.query(User)
            .filter(func.lower(User.email) == normalized_email)
            .order_by(User.created_at.asc())
            .first()
        )
    if user is None or not user.is_active:
        dummy_verify_password(payload.password)
        password_ok = False
    else:
        password_ok = verify_password(payload.password, user.password_hash)
    if not password_ok:
        write_event(
            db,
            actor_type="anonymous",
            actor_id="anonymous",
            source_type="auth",
            source_id=normalized_email,
            event_type="auth.login_failed",
            level="warning",
        )
        db.commit()
        raise HTTPException(status_code=401, detail={"message": "Invalid credentials", "code": "BAD_CREDENTIALS"})
    csrf_token = _issue_session(request, response, db, user)
    return {"user": user_out(user), "csrf_token": csrf_token, "space": _space_payload(db, user)}


@router.get("/api/auth/hosted")
def hosted_status(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return hosted_identity.public_status(
        request.app.state.settings, getattr(request.app.state, "hosted_mailer", None)
    )


@router.post("/api/auth/register/request")
def request_registration_code(
    payload: RegisterRequestIn,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    db: DbSession,
):
    response.headers["Cache-Control"] = "no-store"
    settings = request.app.state.settings
    mailer = getattr(request.app.state, "hosted_mailer", None)
    pending = hosted_identity.request_verification(
        db,
        settings,
        email=payload.email,
        client_ip=client_ip(request, settings.trusted_proxy_ips),
        mailer=mailer,
    )
    if pending is not None:
        background_tasks.add_task(
            hosted_identity.deliver_verification, request.app.state.SessionLocal, mailer, settings, pending
        )
    return hosted_identity.verification_receipt(settings)


@router.post("/api/auth/register")
def register(payload: RegisterIn | UsernameRegisterIn, request: Request, response: Response, db: DbSession):
    response.headers["Cache-Control"] = "no-store"
    settings = request.app.state.settings
    if isinstance(payload, UsernameRegisterIn):
        user = hosted_identity.register_username(db, settings, payload, client_ip(request, settings.trusted_proxy_ips))
    else:
        user = hosted_identity.register_account(
            db,
            settings,
            email=payload.email,
            password=payload.password,
            code=payload.code,
            mailer=getattr(request.app.state, "hosted_mailer", None),
        )
    csrf_token = _issue_session(request, response, db, user)
    return {"user": user_out(user), "csrf_token": csrf_token, "space": _space_payload(db, user)}


@router.get("/api/auth/usage")
def usage(request: Request, response: Response, db: DbSession, actor: Actor = Depends(require_space_user)):
    response.headers["Cache-Control"] = "no-store"
    return hosted_quota.usage_summary(db, actor, request.app.state.settings)


@router.get("/api/auth/usage/ledger")
def usage_ledger(
    request: Request,
    response: Response,
    db: DbSession,
    scope: Literal["member", "space"] = "member",
    limit: int = Query(default=50, ge=1, le=200),
    actor: Actor = Depends(require_space_user),
):
    response.headers["Cache-Control"] = "no-store"
    return hosted_quota.usage_ledger(db, actor, request.app.state.settings, scope=scope, limit=limit)


@router.post("/api/auth/logout")
def logout(
    request: Request,
    response: Response,
    db: DbSession,
    payload: LogoutIn | None = None,
    actor: Actor = Depends(require_account_user),
):
    response.headers["Cache-Control"] = "no-store"
    assert actor.user is not None
    changed = False
    if payload and payload.device_id:
        devices = (
            db.query(PushDevice)
            .filter(
                PushDevice.device_id == payload.device_id,
                PushDevice.user_id == actor.user.id,
            )
            .all()
        )
        for device in devices:
            disable_push_device(db, device, "Push device revoked during logout")
            changed = True
    if actor.session_token:
        actor.session_token.revoked_at = utcnow()
        write_event(
            db,
            space_id=actor.space_id,
            actor_type="user",
            actor_id=actor.actor_id,
            source_type="auth",
            source_id=actor.actor_id,
            event_type="auth.logout",
        )
        changed = True
    if changed:
        db.commit()
    settings = request.app.state.settings
    response.delete_cookie(SESSION_COOKIE, path="/", secure=settings.cookie_secure, samesite="lax")
    response.delete_cookie(CSRF_COOKIE, path="/", secure=settings.cookie_secure, samesite="lax")
    return {"ok": True}


@router.get("/api/auth/me")
def me(request: Request, response: Response, actor: Actor = Depends(require_user)):
    response.headers["Cache-Control"] = "no-store"
    assert actor.user is not None
    csrf_token = request.cookies.get(CSRF_COOKIE, "")
    return {"user": user_out(actor.user), "csrf_token": csrf_token, "space": actor_space_payload(actor)}


@router.post("/api/invites")
def create_invite(
    payload: InviteCreateIn,
    response: Response,
    db: DbSession,
    actor: Actor = Depends(require_min_role("admin")),
):
    response.headers["Cache-Control"] = "no-store"
    assert actor.user is not None
    if payload.role == "owner" and actor.space_role != "owner":
        raise HTTPException(status_code=403, detail={"message": "Only a space owner can invite an owner", "code": "FORBIDDEN"})
    normalized_email = _normalize_email(payload.email)
    invite_token = generate_token("ahi")
    invite = Invite(
        space_id=actor.space_id,
        email=normalized_email,
        role=payload.role,
        token_hash=hash_token(invite_token),
        expires_at=utcnow() + timedelta(hours=payload.expires_in_hours),
        created_by=actor.user.id,
    )
    db.add(invite)
    db.flush()
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.user.id,
        source_type="invite",
        source_id=invite.id,
        event_type="invite.create",
        payload={"email": invite.email, "role": invite.role},
    )
    db.commit()
    return {
        "invite_id": invite.id,
        "invite_token": invite_token,
        "email": invite.email,
        "role": invite.role,
        "expires_at": invite.expires_at,
    }


@router.post("/api/invites/accept")
def accept_invite(payload: InviteAcceptIn, request: Request, response: Response, db: DbSession):
    response.headers["Cache-Control"] = "no-store"
    normalized_email = _normalize_email(payload.email)
    invite = db.query(Invite).filter(Invite.token_hash == hash_token(payload.invite_token)).one_or_none()
    if invite is None or invite.used_at is not None or invite.expires_at <= utcnow():
        raise HTTPException(status_code=400, detail={"message": "Invite is invalid or expired", "code": "INVITE_INVALID"})
    if _normalize_email(invite.email) != normalized_email:
        raise HTTPException(status_code=400, detail={"message": "Invite email mismatch", "code": "INVITE_EMAIL_MISMATCH"})
    user = (
        db.query(User)
        .filter(func.lower(User.email) == normalized_email)
        .order_by(User.created_at.asc())
        .first()
    )
    if user is not None:
        if not user.is_active:
            dummy_verify_password(payload.password)
            raise HTTPException(status_code=401, detail={"message": "Sign in with the existing account password", "code": "BAD_CREDENTIALS"})
        if not verify_password(payload.password, user.password_hash):
            raise HTTPException(status_code=401, detail={"message": "Sign in with the existing account password", "code": "BAD_CREDENTIALS"})
    elif request.app.state.settings.hosted_enabled:
        # Hosted accounts exist only with a verified mailbox. An invitation
        # adds a verified account to a Space; it never mints a new account.
        raise HTTPException(status_code=403, detail={"message": "请先注册并验证邮箱，再接受邀请。", "code": "HOSTED_VERIFIED_ACCOUNT_REQUIRED"})
    event_space_id = invite.space_id or ensure_default_space(db).space_id
    space = db.get(Space, event_space_id)
    if space is None or space.archived_at is not None:
        raise HTTPException(status_code=400, detail={"message": "Invite is invalid or expired", "code": "INVITE_INVALID"})
    # Claim the invitation atomically before creating membership/session state.
    claimed = db.execute(
        update(Invite).where(Invite.id == invite.id, Invite.used_at.is_(None), Invite.expires_at > utcnow())
        .values(used_at=utcnow()).execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        raise HTTPException(status_code=400, detail={"message": "Invite is invalid or expired", "code": "INVITE_INVALID"})
    if user is None:
        user = User(email=normalized_email, password_hash=hash_password(payload.password), role=invite.role)
        db.add(user)
        db.flush()
    membership = db.query(SpaceMembership).filter(
        SpaceMembership.space_id == event_space_id, SpaceMembership.user_id == user.id,
    ).one_or_none()
    # Accepting an invitation must never change an existing member's role.
    if membership is None:
        ensure_space_membership(db, event_space_id, user, role=invite.role)
    set_preferred_space(db, user.id, event_space_id)
    write_event(
        db,
        space_id=event_space_id,
        actor_type="user",
        actor_id=user.id,
        source_type="invite",
        source_id=invite.id,
        event_type="invite.accept",
    )
    csrf_token = _issue_session(request, response, db, user)
    return {"user": user_out(user), "csrf_token": csrf_token, "space": _space_payload(db, user, event_space_id)}


@router.post("/api/spaces/{space_id}/activate")
def activate_space(
    space_id: str,
    db: DbSession,
    actor: Actor = Depends(require_user),
):
    assert actor.user is not None
    membership = (
        db.query(SpaceMembership)
        .filter(
            SpaceMembership.space_id == space_id,
            SpaceMembership.user_id == actor.user.id,
        )
        .one_or_none()
    )
    if membership is None or membership.space.archived_at is not None:
        raise HTTPException(
            status_code=404,
            detail={"message": "Space not found", "code": "SPACE_NOT_FOUND"},
        )
    set_preferred_space(db, actor.user.id, membership.space_id)
    write_event(
        db,
        space_id=membership.space_id,
        actor_type="user",
        actor_id=actor.user.id,
        source_type="space",
        source_id=membership.space_id,
        event_type="space.activated",
    )
    db.commit()
    selected = Actor(
        "user",
        actor.user.id,
        actor.auth_mode,
        user=actor.user,
        space_id=membership.space_id,
        space_role=membership.role,
        space=membership.space,
        space_membership=membership,
    )
    return {"space": actor_space_payload(selected)}


@router.get("/api/tokens")
def list_tokens(response: Response, db: DbSession, actor: Actor = Depends(require_space_user)):
    response.headers["Cache-Control"] = "no-store"
    assert actor.user is not None
    tokens = (
        db.query(AccessToken)
        .filter(AccessToken.user_id == actor.user.id, AccessToken.space_id == actor.space_id)
        .order_by(AccessToken.created_at.desc())
        .all()
    )
    return {
        "items": [
            {
                "token_id": token.id,
                "space_id": token.space_id,
                "name": token.name,
                "scopes": loads_json(token.scopes_json, []),
                "created_at": token.created_at,
                "expires_at": token.expires_at,
                "revoked_at": token.revoked_at,
                "last_used_at": token.last_used_at,
            }
            for token in tokens
        ]
    }


@router.post("/api/tokens")
def create_token(
    payload: TokenCreateIn,
    response: Response,
    db: DbSession,
    actor: Actor = Depends(require_space_user),
):
    response.headers["Cache-Control"] = "no-store"
    assert actor.user is not None
    supported_scopes = {"sessions:write", "*"}
    if any(scope not in supported_scopes for scope in payload.scopes):
        raise HTTPException(status_code=422, detail={"message": "Token scopes are not supported", "code": "TOKEN_SCOPE_UNSUPPORTED"})
    now = utcnow()
    expires_at = (
        now + timedelta(days=payload.expires_in_days)
        if payload.expires_in_days is not None
        else None
    )
    token_value = generate_token("ahp")
    token = AccessToken(
        user_id=actor.user.id,
        space_id=actor.space_id,
        name=payload.name,
        token_hash=hash_token(token_value),
        scopes_json=dumps_json(payload.scopes),
        created_at=now,
        expires_at=expires_at,
    )
    db.add(token)
    db.flush()
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.user.id,
        source_type="token",
        source_id=token.id,
        event_type="token.create",
        payload={
            "name": token.name,
            **({"expires_in_days": payload.expires_in_days} if payload.expires_in_days is not None else {}),
        },
    )
    db.commit()
    return {
        "token_id": token.id,
        "token": token_value,
        "space_id": token.space_id,
        "expires_at": token.expires_at,
    }


@router.delete("/api/tokens/{token_id}")
def revoke_token(
    token_id: str,
    response: Response,
    db: DbSession,
    actor: Actor = Depends(require_space_user),
):
    response.headers["Cache-Control"] = "no-store"
    assert actor.user is not None
    token = (
        db.query(AccessToken)
        .filter(AccessToken.id == token_id, AccessToken.user_id == actor.user.id, AccessToken.space_id == actor.space_id)
        .one_or_none()
    )
    if token is None:
        raise HTTPException(status_code=404, detail={"message": "Token not found", "code": "TOKEN_NOT_FOUND"})
    token.revoked_at = utcnow()
    write_event(
        db,
        space_id=actor.space_id,
        actor_type="user",
        actor_id=actor.user.id,
        source_type="token",
        source_id=token.id,
        event_type="token.revoke",
    )
    db.commit()
    return {"ok": True}
