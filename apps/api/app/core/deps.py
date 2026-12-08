from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
import inspect
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.spaces import resolve_actor_space, require_space_role
from app.core.json import loads_json
from app.core.security import constant_time_equal, hash_token
from app.core.token_usage import record_request_token_usage
from app.models import AccessToken, SessionToken, Space, SpaceMembership, User, Worker, utcnow


ROLE_RANK = {"viewer": 10, "operator": 20, "admin": 30, "owner": 40}
SESSION_COOKIE = "agenthub_session"
CSRF_COOKIE = "agenthub_csrf"
SESSION_MAX_AGE_SECONDS = 60 * 60 * 24 * 14


@dataclass
class Actor:
    actor_type: str
    actor_id: str
    auth_mode: str
    user: User | None = None
    worker: Worker | None = None
    session_token: SessionToken | None = None
    access_token: AccessToken | None = None
    space_id: str | None = None
    space_role: str | None = None
    space: Space | None = None
    space_membership: SpaceMembership | None = None

    @property
    def auth_method(self) -> str:
        return self.auth_mode


def get_db(request: Request):
    db = request.app.state.SessionLocal()
    try:
        yield db
    finally:
        db.close()


DbSession = Annotated[Session, Depends(get_db)]


def _bearer_token(request: Request) -> str | None:
    authorization = request.headers.get("authorization", "")
    if not authorization.lower().startswith("bearer "):
        return None
    return authorization.split(" ", 1)[1].strip()


def authenticate_actor(
    request: Request,
    db: Session,
    *,
    now: datetime | None = None,
) -> Actor | None:
    eff_now = now or utcnow()
    bearer = _bearer_token(request)
    if bearer:
        token_hash = hash_token(bearer)
        tok_row = (
            db.query(AccessToken, User)
            .join(User, User.id == AccessToken.user_id)
            .filter(
                AccessToken.token_hash == token_hash,
                AccessToken.revoked_at.is_(None),
                or_(AccessToken.expires_at.is_(None), AccessToken.expires_at > eff_now),
            )
            .one_or_none()
        )
        if tok_row is not None:
            access_token, user = tok_row
            if user and user.is_active:
                return Actor("user", user.id, "pat", user=user, access_token=access_token)
        worker = db.query(Worker).filter(Worker.token_hash == token_hash).one_or_none()
        if worker:
            return Actor("worker", worker.worker_id, "worker", worker=worker, space_id=worker.space_id)
        return None

    cookie_token = request.cookies.get(SESSION_COOKIE)
    if cookie_token:
        token_hash = hash_token(cookie_token)
        sess_row = (
            db.query(SessionToken, User)
            .join(User, User.id == SessionToken.user_id)
            .filter(
                SessionToken.token_hash == token_hash,
                SessionToken.revoked_at.is_(None),
                SessionToken.created_at > eff_now - timedelta(seconds=SESSION_MAX_AGE_SECONDS),
            )
            .one_or_none()
        )
        if sess_row is not None:
            session_token, user = sess_row
            if user and user.is_active:
                return Actor("user", user.id, "cookie", user=user, session_token=session_token)
    return None


_DEFAULT_AUTHENTICATE_ACTOR = authenticate_actor
_EXPLICIT_AUTH_OVERRIDE: tuple[Callable[..., Actor | None], bool] | None = None


def set_authenticate_actor_override(
    fn: Callable[..., Actor | None],
    *,
    accepts_now_kwarg: bool,
) -> Callable[..., Actor | None]:
    """Install an authenticate_actor override with an explicit call-form declaration (supports opaque callables)."""
    global authenticate_actor, _EXPLICIT_AUTH_OVERRIDE
    if not isinstance(accepts_now_kwarg, bool):
        raise TypeError("accepts_now_kwarg must be a bool")
    authenticate_actor = fn
    _EXPLICIT_AUTH_OVERRIDE = (fn, accepts_now_kwarg)
    return fn


def reset_authenticate_actor() -> None:
    """Restore the default production authenticate_actor implementation and clear override metadata."""
    global authenticate_actor, _EXPLICIT_AUTH_OVERRIDE
    authenticate_actor = _DEFAULT_AUTHENTICATE_ACTOR
    _EXPLICIT_AUTH_OVERRIDE = None


def _call_authenticate_actor(
    request: Request,
    db: Session,
    *,
    now: datetime,
) -> Actor | None:
    fn: Any = authenticate_actor
    if fn is _DEFAULT_AUTHENTICATE_ACTOR:
        return fn(request, db, now=now)
    spec = _EXPLICIT_AUTH_OVERRIDE
    if spec is not None and spec[0] is fn:
        return fn(request, db, now=now) if spec[1] else fn(request, db)
    attr_flag = getattr(fn, "accepts_now_kwarg", None)
    if isinstance(attr_flag, bool):
        return fn(request, db, now=now) if attr_flag else fn(request, db)
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(request, db)
    try:
        sig.bind(request, db, now=now)
    except TypeError:
        return fn(request, db)
    return fn(request, db, now=now)


def _require_csrf(request: Request, actor: Actor) -> None:
    if actor.auth_mode != "cookie":
        return
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return
    token = request.headers.get("x-csrf-token")
    if not token:
        raise HTTPException(status_code=403, detail={"message": "Missing CSRF token", "code": "CSRF_REQUIRED"})
    if not actor.session_token or not constant_time_equal(hash_token(token), actor.session_token.csrf_hash):
        raise HTTPException(status_code=403, detail={"message": "Invalid CSRF token", "code": "CSRF_INVALID"})


def _clear_staged_pat_usage(request: Request) -> None:
    setattr(request.state, "_authorized_pat_usage", None)


def _stage_authorized_pat_usage(
    request: Request,
    actor: Actor,
    *,
    now: datetime | None = None,
) -> None:
    if actor.auth_mode == "pat" and actor.access_token is not None:
        setattr(request.state, "_authorized_pat_usage", (actor.access_token.id, now or utcnow()))


def verify_viewer_in_snapshot(
    request: Request,
    db: Session,
    *,
    now: datetime | None = None,
    explicit_space_id: str = "",
) -> Actor:
    """Authenticate and verify viewer role inside an already-opened read-only snapshot (`0` DML)."""
    eff_now = now or utcnow()
    _clear_staged_pat_usage(request)
    actor = _call_authenticate_actor(request, db, now=eff_now)
    if actor is None:
        raise HTTPException(
            status_code=401,
            detail={"message": "Authentication required", "code": "AUTH_REQUIRED"},
        )
    if actor.actor_type != "user" or actor.user is None:
        raise HTTPException(
            status_code=403,
            detail={"message": "User token required", "code": "USER_REQUIRED"},
        )
    if actor.access_token is not None and loads_json(actor.access_token.scopes_json, None) != []:
        raise HTTPException(
            status_code=403,
            detail={
                "message": "Token scopes are not supported; sign in to manage access",
                "code": "TOKEN_SCOPE_UNSUPPORTED",
            },
        )
    _require_csrf(request, actor)
    resolved = resolve_actor_space(
        request,
        db,
        actor,
        required=True,
        explicit_space_id=explicit_space_id,
    )
    checked = require_space_role(resolved, "viewer")
    _stage_authorized_pat_usage(request, checked, now=eff_now)
    return checked


def require_account_user(request: Request, db: DbSession) -> Actor:
    _clear_staged_pat_usage(request)
    actor = authenticate_actor(request, db)
    if actor is None:
        raise HTTPException(status_code=401, detail={"message": "Authentication required", "code": "AUTH_REQUIRED"})
    if actor.actor_type != "user" or actor.user is None:
        raise HTTPException(status_code=403, detail={"message": "User token required", "code": "USER_REQUIRED"})
    if actor.access_token is not None and loads_json(actor.access_token.scopes_json, None) != []:
        raise HTTPException(status_code=403, detail={"message": "Token scopes are not supported; sign in to manage access", "code": "TOKEN_SCOPE_UNSUPPORTED"})
    _require_csrf(request, actor)
    _stage_authorized_pat_usage(request, actor)
    return actor


def require_user(request: Request, db: DbSession) -> Actor:
    actor = require_account_user(request, db)
    _clear_staged_pat_usage(request)
    resolved = resolve_actor_space(request, db, actor, required=False)
    _stage_authorized_pat_usage(request, resolved)
    return resolved


def require_space_user(request: Request, db: DbSession) -> Actor:
    actor = require_user(request, db)
    _clear_staged_pat_usage(request)
    resolved = resolve_actor_space(request, db, actor, required=True)
    _stage_authorized_pat_usage(request, resolved)
    return resolved


def require_min_role(min_role: str):
    def dependency(request: Request, actor: Annotated[Actor, Depends(require_space_user)]) -> Actor:
        _clear_staged_pat_usage(request)
        checked = require_space_role(actor, min_role)
        _stage_authorized_pat_usage(request, checked)
        return checked

    return dependency


def require_worker(request: Request, db: DbSession) -> Actor:
    actor = authenticate_actor(request, db)
    if actor is None:
        if _bearer_token(request):
            raise HTTPException(status_code=403, detail={"message": "Invalid worker token", "code": "WORKER_TOKEN_INVALID"})
        raise HTTPException(status_code=401, detail={"message": "Worker authentication required", "code": "AUTH_REQUIRED"})
    if actor.actor_type != "worker" or actor.worker is None:
        raise HTTPException(status_code=403, detail={"message": "Worker token required", "code": "WORKER_REQUIRED"})
    return actor
