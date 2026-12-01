"""OAuth authorization is separate from AgentHub user/worker credentials."""
from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import timedelta
import hashlib
import hmac
import json
import re
import secrets
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.deps import Actor
from app.core.resource_access import load_delegated_actor, require_project_access, visible_project_ids
from app.core.security import hash_token
from app.models import WorkProject, WorkspaceBinding, utcnow
from app.external.models import (
    ExternalAccessToken, ExternalAuthorizationRequest, ExternalClient, ExternalGrant,
    ExternalRefreshToken, ExternalTokenFamily,
)
from app.external.schemas import ACTIONS, ConsentInput


SCOPES = frozenset({"agenthub:connect", "offline_access"})
ACCESS_TTL = 600
GRANT_TTL_DAYS = 30


class OAuthError(ValueError):
    def __init__(self, code="invalid_request", *, status=400, persist=False):
        self.code, self.status, self.persist = code, status, persist
        super().__init__(code)


def canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def issuer_from_settings(settings) -> str:
    value = str(getattr(settings, "external_public_base_url", "") or "").rstrip("/")
    parsed = urlsplit(value)
    if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
        or parsed.path not in {"", "/"} or not (parsed.scheme == "https" or (
            parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}))):
        raise ValueError("External MCP requires an explicit HTTPS origin (loopback HTTP is allowed for local testing)")
    return value


def binding_digest(db: Session, space_id: str, project_id: str) -> str:
    rows = db.scalars(select(WorkspaceBinding).where(
        WorkspaceBinding.space_id == space_id, WorkspaceBinding.project_id == project_id,
    ).order_by(WorkspaceBinding.workspace_binding_id).execution_options(populate_existing=True)).all()
    return digest([{
        "id": row.workspace_binding_id, "version": row.version, "state": row.state,
        "worker": row.worker_id, "root": row.workspace_root_key,
        "repository": row.repository_ref_id, "fingerprint": row.remote_fingerprint,
    } for row in rows])


def _client(db: Session, client_id: str, resource: str) -> ExternalClient:
    client = db.get(ExternalClient, client_id, populate_existing=True)
    if client is None or client.revoked_at is not None or client.resource != resource:
        raise OAuthError("invalid_client", status=401)
    return client


def _grant(db: Session, grant_id: str, resource: str) -> tuple[ExternalGrant, ExternalClient, Actor]:
    grant = db.get(ExternalGrant, grant_id, populate_existing=True)
    if grant is None or grant.revoked_at is not None or grant.expires_at <= utcnow() or grant.resource != resource:
        raise OAuthError("invalid_grant")
    client = _client(db, grant.client_id, resource)
    if client.space_id != grant.space_id:
        raise OAuthError("invalid_grant")
    try:
        actor = load_delegated_actor(db, grant.space_id, grant.user_id)
    except HTTPException as exc:
        raise OAuthError("invalid_grant") from exc
    return grant, client, actor


@dataclass(frozen=True)
class ExternalPrincipal:
    grant: ExternalGrant
    client: ExternalClient
    family: ExternalTokenFamily
    actor: Actor


def authenticate(db: Session, plaintext: str, resource: str) -> ExternalPrincipal:
    if not plaintext.startswith("xat_") or len(plaintext) > 256:
        raise OAuthError("invalid_token", status=401)
    access = db.get(ExternalAccessToken, hash_token(plaintext), populate_existing=True)
    if access is None or access.expires_at <= utcnow():
        raise OAuthError("invalid_token", status=401)
    family = db.get(ExternalTokenFamily, access.family_id, populate_existing=True)
    if family is None or family.revoked_at is not None or family.expires_at <= utcnow():
        raise OAuthError("invalid_token", status=401)
    try:
        grant, client, actor = _grant(db, family.grant_id, resource)
    except OAuthError as exc:
        raise OAuthError("invalid_token", status=401) from exc
    return ExternalPrincipal(grant, client, family, actor)


def require_project(db: Session, principal: ExternalPrincipal, project_id: str, action: str) -> dict:
    permission = json.loads(principal.grant.project_permissions_json).get(project_id)
    if (action not in ACTIONS or not isinstance(permission, dict)
        or action not in permission.get("actions", [])
        or action not in json.loads(principal.client.allowed_actions_json)):
        raise HTTPException(403, detail={"code": "EXTERNAL_PROJECT_ACCESS_DENIED"})
    required = "work.create" if action == "task:submit_read" else "project.read"
    current = require_project_access(db, principal.actor, project_id, required)
    if action == "task:submit_read":
        require_project_access(db, principal.actor, project_id, "work.dispatch")
    if (permission.get("project_grant_id") != current.project_grant_id
        or permission.get("project_grant_version") != current.version
        or permission.get("binding_digest") != binding_digest(db, principal.grant.space_id, project_id)):
        raise HTTPException(403, detail={"code": "EXTERNAL_PROJECT_AUTHORIZATION_CHANGED"})
    return permission


def consent_choices(db: Session, client: ExternalClient, user_id: str) -> dict:
    actor = load_delegated_actor(db, client.space_id, user_id)
    allowed = set(json.loads(client.allowed_actions_json)) & ACTIONS
    choices = {}
    for project_id in visible_project_ids(db, actor)[:50]:
        grant = require_project_access(db, actor, project_id, "project.read")
        project = db.get(WorkProject, project_id)
        actions = allowed & {"project:read", "task:read"}
        if "task:submit_read" in allowed:
            try:
                require_project_access(db, actor, project_id, "work.create")
                require_project_access(db, actor, project_id, "work.dispatch")
                if project is not None and project.archived_at is None:
                    actions.add("task:submit_read")
            except HTTPException:
                pass
        if actions and project is not None:
            choices[project_id] = {"name": project.name, "actions": sorted(actions),
                "project_grant_id": grant.project_grant_id, "project_grant_version": grant.version,
                "binding_digest": binding_digest(db, client.space_id, project_id)}
    return choices


def begin_authorization(db: Session, actor: Actor, params: dict[str, str], resource: str) -> ExternalAuthorizationRequest:
    if actor.auth_mode != "cookie" or actor.session_token is None:
        raise OAuthError("login_required", status=401)
    client = _client(db, params.get("client_id", ""), resource)
    redirect_uri = params.get("redirect_uri", "")
    challenge = params.get("code_challenge", "")
    scopes = set(params.get("scope", "agenthub:connect").split())
    if (params.get("response_type") != "code" or redirect_uri not in json.loads(client.redirect_uris_json)
        or params.get("resource") != resource or params.get("code_challenge_method") != "S256"
        or re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge) is None
        or not scopes <= SCOPES or "agenthub:connect" not in scopes
        or not 1 <= len(params.get("state", "")) <= 2048):
        raise OAuthError()
    request = ExternalAuthorizationRequest(
        client_id=client.client_id, user_id=actor.actor_id, session_token_id=actor.session_token.id,
        redirect_uri=redirect_uri, resource=resource, state=params["state"], code_challenge=challenge,
        scopes_json=canonical(sorted(scopes)), choices_json=canonical(consent_choices(db, client, actor.actor_id)),
        expires_at=utcnow() + timedelta(minutes=10),
    )
    db.add(request)
    db.flush()
    return request


def finish_consent(db: Session, actor: Actor, payload: ConsentInput, resource: str) -> str:
    request = db.get(ExternalAuthorizationRequest, payload.request_id)
    if (request is None or request.user_id != actor.actor_id or actor.auth_mode != "cookie"
        or actor.session_token is None or request.session_token_id != actor.session_token.id
        or request.expires_at <= utcnow() or request.consented_at is not None):
        raise OAuthError()
    client = _client(db, request.client_id, resource)
    current_choices = consent_choices(db, client, actor.actor_id)
    stored_choices = json.loads(request.choices_json)
    permissions = {}
    if payload.allow:
        if not payload.projects:
            raise OAuthError()
        for project_id, selected in payload.projects.items():
            choice = stored_choices.get(project_id)
            actions = set(selected)
            if (not choice or choice != current_choices.get(project_id) or not actions
                or not actions <= set(choice["actions"]) or "project:read" not in actions
                or ("task:submit_read" in actions and "task:read" not in actions)):
                raise OAuthError()
            permissions[project_id] = {**choice, "actions": sorted(actions)}
    now = utcnow()
    changed = db.execute(update(ExternalAuthorizationRequest).where(
        ExternalAuthorizationRequest.request_id == request.request_id,
        ExternalAuthorizationRequest.consented_at.is_(None), ExternalAuthorizationRequest.expires_at > now,
    ).values(consented_at=now))
    if changed.rowcount != 1:
        raise OAuthError()
    redirect_values = {"state": request.state}
    if payload.allow:
        grant = ExternalGrant(client_id=client.client_id, space_id=client.space_id, user_id=actor.actor_id,
            resource=resource, scopes_json=request.scopes_json, project_permissions_json=canonical(permissions),
            expires_at=now + timedelta(days=GRANT_TTL_DAYS))
        db.add(grant)
        db.flush()
        code = "xac_" + secrets.token_urlsafe(32)
        request.grant_id = grant.grant_id
        request.code_hash = hash_token(code)
        request.code_expires_at = now + timedelta(minutes=2)
        redirect_values["code"] = code
    else:
        redirect_values["error"] = "access_denied"
    url = urlsplit(request.redirect_uri)
    return urlunsplit((url.scheme, url.netloc, url.path, urlencode(parse_qsl(url.query) + list(redirect_values.items())), ""))


def _issue(db: Session, grant: ExternalGrant, family: ExternalTokenFamily, *, parent_hash: str | None = None) -> dict:
    now = utcnow()
    access = "xat_" + secrets.token_urlsafe(32)
    expires = min(now + timedelta(seconds=ACCESS_TTL), family.expires_at)
    db.add(ExternalAccessToken(token_hash=hash_token(access), family_id=family.family_id, expires_at=expires))
    result = {"access_token": access, "token_type": "Bearer", "expires_in": max(0, int((expires - now).total_seconds())),
              "scope": " ".join(json.loads(grant.scopes_json))}
    if "offline_access" in json.loads(grant.scopes_json):
        refresh = "xrt_" + secrets.token_urlsafe(32)
        db.add(ExternalRefreshToken(token_hash=hash_token(refresh), family_id=family.family_id,
            parent_hash=parent_hash, expires_at=family.expires_at))
        result["refresh_token"] = refresh
    db.flush()
    return result


def exchange(db: Session, values: dict[str, str], resource: str) -> dict:
    client = _client(db, values.get("client_id", ""), resource)
    if values.get("resource") != resource:
        raise OAuthError("invalid_target")
    if values.get("grant_type") == "authorization_code":
        code = values.get("code", "")
        verifier = values.get("code_verifier", "")
        request = db.scalar(select(ExternalAuthorizationRequest).where(ExternalAuthorizationRequest.code_hash == hash_token(code)))
        if (request is None or request.client_id != client.client_id or request.resource != resource
            or request.redirect_uri != values.get("redirect_uri") or request.consumed_at is not None
            or request.code_expires_at is None or request.code_expires_at <= utcnow()
            or re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier) is None):
            raise OAuthError("invalid_grant")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        if not hmac.compare_digest(challenge, request.code_challenge):
            raise OAuthError("invalid_grant")
        grant, _, _ = _grant(db, str(request.grant_id), resource)
        consumed = db.execute(update(ExternalAuthorizationRequest).where(
            ExternalAuthorizationRequest.request_id == request.request_id,
            ExternalAuthorizationRequest.consumed_at.is_(None), ExternalAuthorizationRequest.code_expires_at > utcnow(),
        ).values(consumed_at=utcnow()))
        if consumed.rowcount != 1:
            raise OAuthError("invalid_grant")
        family = ExternalTokenFamily(grant_id=grant.grant_id, expires_at=grant.expires_at)
        db.add(family)
        db.flush()
        return _issue(db, grant, family)
    if values.get("grant_type") == "refresh_token":
        old_hash = hash_token(values.get("refresh_token", ""))
        old = db.get(ExternalRefreshToken, old_hash)
        if old is None:
            raise OAuthError("invalid_grant")
        # Write-lock the family before checking consumed state (also on SQLite).
        db.execute(update(ExternalTokenFamily).where(ExternalTokenFamily.family_id == old.family_id)
            .values(family_id=ExternalTokenFamily.family_id))
        family = db.get(ExternalTokenFamily, old.family_id, populate_existing=True)
        if family is None or family.revoked_at is not None or family.expires_at <= utcnow():
            raise OAuthError("invalid_grant")
        grant, _, _ = _grant(db, family.grant_id, resource)
        if grant.client_id != client.client_id:
            raise OAuthError("invalid_grant")
        db.refresh(old)
        if old.consumed_at is not None:
            family.revoked_at = utcnow()
            db.flush()
            raise OAuthError("invalid_grant", persist=True)
        if old.expires_at <= utcnow():
            raise OAuthError("invalid_grant")
        consumed = db.execute(update(ExternalRefreshToken).where(
            ExternalRefreshToken.token_hash == old_hash, ExternalRefreshToken.consumed_at.is_(None),
        ).values(consumed_at=utcnow()))
        if consumed.rowcount != 1:
            family.revoked_at = utcnow()
            db.flush()
            raise OAuthError("invalid_grant", persist=True)
        return _issue(db, grant, family, parent_hash=old_hash)
    raise OAuthError("unsupported_grant_type")


def revoke_token(db: Session, values: dict[str, str], resource: str) -> None:
    client = _client(db, values.get("client_id", ""), resource)
    token_hash = hash_token(values.get("token", ""))
    token = db.get(ExternalAccessToken, token_hash) or db.get(ExternalRefreshToken, token_hash)
    family = db.get(ExternalTokenFamily, token.family_id) if token is not None else None
    grant = db.get(ExternalGrant, family.grant_id) if family is not None else None
    if family is not None and grant is not None and grant.client_id == client.client_id:
        family.revoked_at = utcnow()
