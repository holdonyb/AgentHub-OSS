from __future__ import annotations

import html
import json
import secrets
from urllib.parse import parse_qsl, urlencode, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import IntegrityError
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.core.deps import Actor, DbSession, authenticate_actor, require_account_user, require_min_role
from app.core.resource_access import load_delegated_actor
from app.external import oauth
from app.external.models import ExternalClient, ExternalGrant
from app.external.schemas import ClientCreate, ConsentInput
from app.models import Space, utcnow


router = APIRouter(tags=["external-mcp"])
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"}


def _issuer(request: Request) -> str:
    if not request.app.state.settings.external_mcp_enabled:
        raise HTTPException(404, detail={"code": "EXTERNAL_DISABLED"})
    return oauth.issuer_from_settings(request.app.state.settings)


def _oauth_error(error: oauth.OAuthError) -> JSONResponse:
    return JSONResponse({"error": error.code}, status_code=error.status, headers=NO_STORE)


@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/mcp")
def protected_resource(request: Request):
    issuer = _issuer(request)
    return {"resource": issuer + "/mcp", "authorization_servers": [issuer],
            "scopes_supported": ["agenthub:connect", "offline_access"], "bearer_methods_supported": ["header"]}


@router.get("/.well-known/oauth-authorization-server")
def authorization_server(request: Request):
    issuer = _issuer(request)
    return {"issuer": issuer, "authorization_endpoint": issuer + "/oauth/authorize",
            "token_endpoint": issuer + "/oauth/token", "revocation_endpoint": issuer + "/oauth/revoke",
            "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"],
            "revocation_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": ["agenthub:connect", "offline_access"]}


@router.post("/api/external/clients")
def create_client(payload: ClientCreate, request: Request, db: DbSession, actor: Actor = Depends(require_min_role("admin"))):
    issuer = _issuer(request)
    client_id = "xcl_" + oauth.digest([actor.space_id, actor.actor_id, payload.request_key])[:56]
    expected = {"space_id": actor.space_id, "name": payload.name,
        "redirect_uris_json": oauth.canonical(payload.redirect_uris),
        "allowed_actions_json": oauth.canonical(sorted(set(payload.allowed_actions))),
        "resource": issuer + "/mcp", "created_by": actor.actor_id}
    client = db.get(ExternalClient, client_id)
    if client is None:
        client = ExternalClient(client_id=client_id, **expected)
        db.add(client)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            client = db.get(ExternalClient, client_id)
    if client is None or any(getattr(client, key) != value for key, value in expected.items()):
        raise HTTPException(409, detail={"code": "EXTERNAL_IDEMPOTENCY_CONFLICT"})
    return {"client_id": client.client_id, "name": client.name, "resource": client.resource,
            "redirect_uris": payload.redirect_uris, "token_endpoint_auth_method": "none",
            "allowed_actions": payload.allowed_actions, "revoked": client.revoked_at is not None}


@router.get("/api/external/clients")
def list_clients(request: Request, db: DbSession, actor: Actor = Depends(require_min_role("admin"))):
    _issuer(request)
    rows = db.query(ExternalClient).filter(ExternalClient.space_id == actor.space_id).order_by(ExternalClient.created_at.desc()).limit(100).all()
    return {"items": [{"client_id": row.client_id, "name": row.name, "resource": row.resource,
            "redirect_uris": json.loads(row.redirect_uris_json), "allowed_actions": json.loads(row.allowed_actions_json),
            "revoked": row.revoked_at is not None} for row in rows]}


@router.post("/api/external/clients/{client_id}/revoke")
def revoke_client(client_id: str, request: Request, db: DbSession, actor: Actor = Depends(require_min_role("admin"))):
    _issuer(request)
    client = db.get(ExternalClient, client_id)
    if client is None or client.space_id != actor.space_id:
        raise HTTPException(404)
    client.revoked_at = client.revoked_at or utcnow()
    db.commit()
    return {"revoked": True}


@router.get("/api/external/grants")
def list_grants(request: Request, db: DbSession, actor: Actor = Depends(require_account_user)):
    _issuer(request)
    rows = db.query(ExternalGrant).filter(ExternalGrant.user_id == actor.actor_id).order_by(ExternalGrant.created_at.desc()).limit(100).all()
    items = []
    for row in rows:
        try:
            load_delegated_actor(db, row.space_id, actor.actor_id)
        except HTTPException:
            continue
        client = db.get(ExternalClient, row.client_id)
        space = db.get(Space, row.space_id)
        items.append({"grant_id": row.grant_id, "client_id": row.client_id, "space_id": row.space_id,
            "client_name": client.name if client else "连接", "space_name": space.name if space else "空间",
            "projects": {key: {"name": val["name"], "actions": val["actions"]} for key, val in json.loads(row.project_permissions_json).items()},
            "revoked": row.revoked_at is not None, "expires_at": row.expires_at.isoformat() + "Z"})
    return {"items": items}


@router.post("/api/external/grants/{grant_id}/revoke")
def revoke_grant(grant_id: str, request: Request, db: DbSession, actor: Actor = Depends(require_account_user)):
    _issuer(request)
    grant = db.get(ExternalGrant, grant_id)
    if grant is None or grant.user_id != actor.actor_id:
        raise HTTPException(404)
    # A user may always revoke their own connection, including after leaving a space.
    grant.revoked_at = grant.revoked_at or utcnow()
    db.commit()
    return {"revoked": True}


def _consent_page(row, client: ExternalClient, space_name: str) -> HTMLResponse:
    nonce = secrets.token_urlsafe(24)
    labels = {"project:read": "查看项目", "task:read": "读取本连接委派的任务和报告",
              "task:submit_read": "在已准备的机器上启动只读任务（每次最多 1 次执行，预算 1000）"}
    sections = []
    for project_id, choice in json.loads(row.choices_json).items():
        controls = "".join(f'<label><input type="checkbox" data-project="{html.escape(project_id, quote=True)}" value="{action}"> {labels[action]}</label><br>' for action in choice["actions"])
        sections.append(f'<fieldset><legend>{html.escape(choice["name"])}</legend>{controls}</fieldset>')
    request_id = json.dumps(row.request_id).replace("<", "\\u003c")
    document = """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>授权连接 · AgentHub</title><style nonce="NONCE">
:root{color-scheme:light dark;font-family:system-ui,-apple-system,sans-serif;background:#10151c;color:#e8edf3}
body{margin:0;padding:24px}main{max-width:680px;margin:32px auto;padding:32px;background:#1b2430;border:1px solid #364453;border-radius:16px}
h1{margin-top:0;font-size:28px}p{line-height:1.7;color:#c8d3df}fieldset{margin:20px 0;padding:18px;border:1px solid #53687d;border-radius:10px}
legend{padding:0 8px;font-weight:650}label{display:inline-block;padding:8px 0;line-height:1.6}input{width:18px;height:18px;vertical-align:middle;margin-right:8px;accent-color:#8ecbff}
button{font:inherit;padding:11px 18px;border:1px solid #7c94ac;border-radius:8px;background:#d6ecff;color:#102337;cursor:pointer;margin:4px 8px 4px 0}button:disabled{opacity:.5;cursor:wait}button:focus-visible,input:focus-visible{outline:3px solid #8ecbff;outline-offset:3px}
#deny{background:transparent;color:#e8edf3}#error{color:#ffd19d;min-height:1.5em}small{overflow-wrap:anywhere}@media(max-width:500px){body{padding:12px}main{margin:12px auto;padding:20px}}
</style><body><main><h1>授权连接</h1>
<p>应用 <strong>CLIENT_NAME</strong> 请求访问你选择的项目。未勾选的项目和操作不会开放。</p>
<p>空间：<strong>SPACE_NAME</strong><br><small>授权完成后返回：CALLBACK_HOST</small></p>
<p>只读委派会立即在项目已准备的机器上启动一个任务。结果仍需人工核验和验收。连接有效期最多 30 天，你可以随时撤销。</p>
<form id="consent">PROJECT_CHOICES<p id="error" role="status"></p><button type="button" id="allow">允许所选操作</button> <button type="button" id="deny">拒绝</button></form></main>
<script nonce="NONCE">
async function consent(allow) {
 const projects = {};
 document.querySelectorAll('input:checked').forEach(item => (projects[item.dataset.project] ||= []).push(item.value));
 if (allow && (!Object.keys(projects).length || Object.values(projects).some(actions => !actions.includes('project:read') || (actions.includes('task:submit_read') && !actions.includes('task:read'))))) {
  document.getElementById('error').textContent = '请选择项目的“查看项目”权限。要委派只读任务，还需同时选择“读取本连接委派的任务和报告”。';return;
 }
 const cookie = document.cookie.split('; ').find(value => value.startsWith('agenthub_csrf='));
 document.querySelectorAll('button').forEach(item => item.disabled = true);
 try {
  const response = await fetch('/oauth/consent', {method:'POST', credentials:'same-origin', headers:{'Content-Type':'application/json','x-csrf-token':cookie ? decodeURIComponent(cookie.slice(14)) : ''},body:JSON.stringify({request_id:REQUEST_ID,allow,projects})});
  const result = await response.json();
  if (!response.ok) throw new Error('授权未完成。请刷新页面，重新选择项目与操作。');
  window.location.assign(result.redirect_uri);
 } catch(error) {document.getElementById('error').textContent = error.message;document.querySelectorAll('button').forEach(item => item.disabled = false);}
}
document.getElementById('allow').onclick = () => consent(true);
document.getElementById('deny').onclick = () => consent(false);
</script></body></html>"""
    document = document.replace("CLIENT_NAME", html.escape(client.name)).replace("SPACE_NAME", html.escape(space_name)).replace("CALLBACK_HOST", html.escape(urlsplit(row.redirect_uri).netloc)).replace("PROJECT_CHOICES", "".join(sections) or "<p>当前没有可授权的项目。</p>")
    document = document.replace("NONCE", nonce).replace("REQUEST_ID", request_id)
    return HTMLResponse(document, headers={**NO_STORE, "Content-Security-Policy": f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"})


@router.get("/oauth/authorize")
def authorize(request: Request, db: DbSession):
    issuer = _issuer(request)
    if request.headers.get("authorization"):
        return _oauth_error(oauth.OAuthError("login_required", status=401))
    actor = authenticate_actor(request, db)
    if actor is None or actor.auth_mode != "cookie":
        relative = "/oauth/authorize?" + str(request.url.query)
        return RedirectResponse("/?" + urlencode({"oauth_authorize": relative}), status_code=303, headers=NO_STORE)
    pairs = list(request.query_params.multi_items())
    allowed = {"client_id", "response_type", "redirect_uri", "state", "scope", "resource", "code_challenge", "code_challenge_method"}
    if len(dict(pairs)) != len(pairs) or set(dict(pairs)) - allowed or len(str(request.url.query)) > 8192:
        return _oauth_error(oauth.OAuthError())
    try:
        row = oauth.begin_authorization(db, actor, dict(pairs), issuer + "/mcp")
        client = db.get(ExternalClient, row.client_id)
        db.commit()
        space = db.get(Space, client.space_id)
        return _consent_page(row, client, space.name if space else "空间")
    except oauth.OAuthError as exc:
        db.rollback()
        return _oauth_error(exc)


@router.post("/oauth/consent")
def consent(payload: ConsentInput, request: Request, db: DbSession, actor: Actor = Depends(require_account_user)):
    issuer = _issuer(request)
    try:
        redirect = oauth.finish_consent(db, actor, payload, issuer + "/mcp")
        db.commit()
        return JSONResponse({"redirect_uri": redirect}, headers=NO_STORE)
    except oauth.OAuthError as exc:
        db.rollback()
        return _oauth_error(exc)


async def _form(request: Request) -> dict[str, str]:
    if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/x-www-form-urlencoded":
        raise oauth.OAuthError()
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 16384:
            raise oauth.OAuthError()
    try:
        pairs = parse_qsl(body.decode("utf-8"), keep_blank_values=True, max_num_fields=12)
    except (UnicodeDecodeError, ValueError) as exc:
        raise oauth.OAuthError() from exc
    if len(dict(pairs)) != len(pairs):
        raise oauth.OAuthError()
    return dict(pairs)


@router.post("/oauth/token")
async def token(request: Request, db: DbSession):
    issuer = _issuer(request)
    try:
        values = await _form(request)
        if set(values) - {"client_id", "grant_type", "code", "code_verifier", "redirect_uri", "resource", "refresh_token"}:
            raise oauth.OAuthError()
        result = oauth.exchange(db, values, issuer + "/mcp")
        db.commit()
        return JSONResponse(result, headers=NO_STORE)
    except oauth.OAuthError as exc:
        db.commit() if exc.persist else db.rollback()
        return _oauth_error(exc)


@router.post("/oauth/revoke")
async def revoke(request: Request, db: DbSession):
    issuer = _issuer(request)
    try:
        values = await _form(request)
        if set(values) - {"client_id", "token", "token_type_hint"}:
            raise oauth.OAuthError()
        oauth.revoke_token(db, values, issuer + "/mcp")
        db.commit()
        return JSONResponse({}, headers=NO_STORE)
    except oauth.OAuthError as exc:
        db.rollback()
        return _oauth_error(exc)
