from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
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
AUTH_PROVENANCE_HEADERS = (
    "X-AgentHub-Credential-Selected",
    "X-AgentHub-Authenticated-Actor-Mode",
    "X-AgentHub-Inbound-Cookie-Tag",
)
VALID_AUTHENTICATED_ACTOR_MODES = frozenset({"cookie", "pat", "worker", "unauthenticated"})


def compute_session_cookie_tag(raw_cookie: str | None) -> str:
    if not raw_cookie:
        return "none"
    return hashlib.sha256(
        f"agenthub-session-tag-v1|{raw_cookie}".encode("utf-8", "surrogatepass")
    ).hexdigest()


def _record_authenticated_actor_mode(request: Request, actor: Actor | None) -> Actor | None:
    mode = actor.auth_mode if actor is not None and actor.auth_mode in VALID_AUTHENTICATED_ACTOR_MODES else "unauthenticated"
    request.scope.setdefault("state", {})["_authenticated_actor_mode"] = mode
    setattr(request.state, "_authenticated_actor_mode", mode)
    return actor


def compute_auth_provenance_headers(request: Request) -> dict[str, str]:
    raw_pairs = compute_auth_provenance_raw_headers(request.scope)
    return {
        AUTH_PROVENANCE_HEADERS[idx]: val.decode("latin-1")
        for idx, (_, val) in enumerate(raw_pairs)
    }


def compute_auth_provenance_raw_headers(scope: dict[str, Any]) -> tuple[tuple[bytes, bytes], tuple[bytes, bytes], tuple[bytes, bytes]]:
    from starlette.requests import cookie_parser

    auth_val = ""
    cookie_headers: list[str] = []
    for raw_k, raw_v in scope.get("headers") or ():
        k_low = raw_k.lower()
        if k_low == b"authorization" and not auth_val:
            auth_val = raw_v.decode("latin-1")
        elif k_low == b"cookie" and raw_v:
            cookie_headers.append(raw_v.decode("latin-1"))

    has_bearer = False
    if auth_val and auth_val[:7].lower() == "bearer ":
        if auth_val[7:].strip():
            has_bearer = True

    raw_cookie = ""
    if cookie_headers:
        parsed_cookies: dict[str, str] = {}
        for ch in cookie_headers:
            parsed_cookies.update(cookie_parser(ch))
        raw_cookie = parsed_cookies.get(SESSION_COOKIE) or ""

    if has_bearer:
        cred_bytes = b"bearer"
    elif raw_cookie:
        cred_bytes = b"cookie"
    else:
        cred_bytes = b"none"

    tag_bytes = compute_session_cookie_tag(raw_cookie).encode("latin-1") if raw_cookie else b"none"
    state = scope.get("state")
    raw_mode = state.get("_authenticated_actor_mode") if isinstance(state, dict) else None
    mode_str = raw_mode if raw_mode in VALID_AUTHENTICATED_ACTOR_MODES else "unauthenticated"
    return (
        (b"x-agenthub-credential-selected", cred_bytes),
        (b"x-agenthub-authenticated-actor-mode", mode_str.encode("latin-1")),
        (b"x-agenthub-inbound-cookie-tag", tag_bytes),
    )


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
    token = authorization.split(" ", 1)[1].strip()
    return token or None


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
                return _record_authenticated_actor_mode(
                    request,
                    Actor("user", user.id, "pat", user=user, access_token=access_token),
                )
        worker = db.query(Worker).filter(Worker.token_hash == token_hash).one_or_none()
        if worker:
            return _record_authenticated_actor_mode(
                request,
                Actor("worker", worker.worker_id, "worker", worker=worker, space_id=worker.space_id),
            )
        return _record_authenticated_actor_mode(request, None)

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
                return _record_authenticated_actor_mode(
                    request,
                    Actor("user", user.id, "cookie", user=user, session_token=session_token),
                )
    return _record_authenticated_actor_mode(request, None)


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
        return _record_authenticated_actor_mode(request, fn(request, db, now=now))
    spec = _EXPLICIT_AUTH_OVERRIDE
    if spec is not None and spec[0] is fn:
        actor = fn(request, db, now=now) if spec[1] else fn(request, db)
        return _record_authenticated_actor_mode(request, actor)
    attr_flag = getattr(fn, "accepts_now_kwarg", None)
    if isinstance(attr_flag, bool):
        actor = fn(request, db, now=now) if attr_flag else fn(request, db)
        return _record_authenticated_actor_mode(request, actor)
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return _record_authenticated_actor_mode(request, fn(request, db))
    try:
        sig.bind(request, db, now=now)
    except TypeError:
        return _record_authenticated_actor_mode(request, fn(request, db))
    return _record_authenticated_actor_mode(request, fn(request, db, now=now))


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
    if (
        authenticate_actor is _DEFAULT_AUTHENTICATE_ACTOR
        and request.method == "GET"
        and not _bearer_token(request)
        and request.url.path not in ("/api/sync/stream",)
        and not request.url.path.startswith("/api/workspaces/files/transfers/")
    ):
        cookie_token = request.cookies.get(SESSION_COOKIE)
        hdr_space = request.headers.get("x-space-id", "").strip()
        exp_space = explicit_space_id.strip()
        if cookie_token and (hdr_space or exp_space) and (not hdr_space or not exp_space or hdr_space == exp_space):
            target_space = hdr_space or exp_space
            joined = (
                db.query(SessionToken, User, SpaceMembership, Space)
                .join(User, User.id == SessionToken.user_id)
                .join(SpaceMembership, SpaceMembership.user_id == User.id)
                .join(Space, Space.space_id == SpaceMembership.space_id)
                .filter(
                    SessionToken.token_hash == hash_token(cookie_token),
                    SessionToken.revoked_at.is_(None),
                    SessionToken.created_at > eff_now - timedelta(seconds=SESSION_MAX_AGE_SECONDS),
                    User.is_active.is_(True),
                    SpaceMembership.space_id == target_space,
                    Space.archived_at.is_(None),
                )
                .one_or_none()
            )
            if joined is not None:
                sess_tok, usr, memb, spc = joined
                fast_actor = _record_authenticated_actor_mode(
                    request,
                    Actor(
                        "user",
                        usr.id,
                        "cookie",
                        user=usr,
                        session_token=sess_tok,
                        space_id=spc.space_id,
                        space_role=memb.role,
                        space=spc,
                        space_membership=memb,
                    ),
                )
                assert fast_actor is not None
                return require_space_role(fast_actor, "viewer")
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
    actor = _record_authenticated_actor_mode(request, authenticate_actor(request, db))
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
    actor = _record_authenticated_actor_mode(request, require_account_user(request, db))
    _clear_staged_pat_usage(request)
    resolved = resolve_actor_space(request, db, actor, required=False)
    _stage_authorized_pat_usage(request, resolved)
    return resolved


def require_space_user(request: Request, db: DbSession) -> Actor:
    actor = _record_authenticated_actor_mode(request, require_user(request, db))
    _clear_staged_pat_usage(request)
    resolved = resolve_actor_space(request, db, actor, required=True)
    _stage_authorized_pat_usage(request, resolved)
    return resolved


def require_min_role(min_role: str):
    def dependency(request: Request, actor: Annotated[Actor, Depends(require_space_user)]) -> Actor:
        _record_authenticated_actor_mode(request, actor)
        _clear_staged_pat_usage(request)
        checked = require_space_role(actor, min_role)
        _stage_authorized_pat_usage(request, checked)
        return checked

    return dependency


def require_worker(request: Request, db: DbSession) -> Actor:
    actor = _record_authenticated_actor_mode(request, authenticate_actor(request, db))
    if actor is None:
        if _bearer_token(request):
            raise HTTPException(status_code=403, detail={"message": "Invalid worker token", "code": "WORKER_TOKEN_INVALID"})
        raise HTTPException(status_code=401, detail={"message": "Worker authentication required", "code": "AUTH_REQUIRED"})
    if actor.actor_type != "worker" or actor.worker is None:
        raise HTTPException(status_code=403, detail={"message": "Worker token required", "code": "WORKER_REQUIRED"})
    return actor
