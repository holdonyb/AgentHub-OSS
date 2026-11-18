"""Optional WebCodex bridge: server-owned destinations, live user grants, durable receipts."""
import json
import re
from hashlib import sha256
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import Field
from sqlalchemy import select, update

from app.core.config import get_settings
from app.core.deps import Actor, DbSession, require_min_role
from app.core.json import dumps_json, loads_json
from app.core.privacy_controls import policy
from app.core.resource_access import _epoch, load_delegated_actor, require_project_access
from app.core.settings_store import get_setting, set_setting
from app.models import Space, WorkMutationReceipt
from app.organization import Mutation, fail, mutation

router = APIRouter(prefix="/api/remote-projects", tags=["remote-projects"])


class BindingIn(Mutation):
    connection: str = Field(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    enabled: bool = False
    allow_write: bool = False
    user_ids: list[str] = Field(max_length=100)


def connections(settings=None):
    path = (settings or get_settings()).webcodex_connections_file
    if not path:
        return {}
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError()
        for item in value.values():
            url = urlsplit(item["url"])
            if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
                raise ValueError()
            if not all(isinstance(item.get(key), str) and item[key] for key in ("project", "space_id", "project_id")) or not Path(item["token_file"]).is_absolute():
                raise ValueError()
        return value
    except (OSError, ValueError, KeyError, TypeError):
        fail("REMOTE_CONFIGURATION_INVALID", "远程连接配置不可用，请联系管理员。", 503)


def binding(db, actor, project_id):
    return get_setting(db, scope_type="remote_project", scope_id=str(actor.space_id) + ":" + project_id,
        key="webcodex.v1", default={"version": 0, "enabled": False, "allow_write": False, "connection": "", "user_ids": []})


def authorization(db, actor, project_id, *, write=False, model=False):
    actor = load_delegated_actor(db, str(actor.space_id), actor.actor_id)
    config = binding(db, actor, project_id)
    action = "file.write" if write else "file.read"
    grant = require_project_access(db, actor, project_id, action)
    connection = connections().get(config["connection"])
    if not config["enabled"] or actor.actor_id not in config["user_ids"] or connection is None or connection["space_id"] != str(actor.space_id) or connection["project_id"] != project_id:
        fail("REMOTE_ACCESS_DENIED", "此项目尚未向你开放远程访问。", 403)
    if write and not (config["allow_write"] and connection.get("allow_write") is True):
        fail("REMOTE_READ_ONLY", "此远程项目仅允许读取。", 403)
    privacy = [policy(db, actor, "user", actor.actor_id), policy(db, actor, "project", project_id)]
    if model and not all(p["allow_model_send"] for p in privacy):
        fail("REMOTE_MODEL_CONSENT_REQUIRED", "请先允许模型读取此项目内容。", 403)
    # Pin configuration identity, never persist a credential or send one to the browser/model.
    fingerprint = sha256(dumps_json(connection).encode()).hexdigest()
    return {"version": config["version"], "connection": fingerprint, "grant": _epoch(grant, action),
        "membership": actor.space_membership.id, "role": actor.space_role, "privacy": privacy}


def relative_path(value):
    if not isinstance(value, str) or not value or len(value) > 500 or "\\" in value or ":" in value or "\x00" in value:
        fail("REMOTE_PATH_INVALID", "请选择项目内的相对文件路径。", 422)
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"..", "."} for part in value.split("/")):
        fail("REMOTE_PATH_INVALID", "请选择项目内的相对文件路径。", 422)
    return str(path)


def call_webcodex(connection, tool, arguments, request_id):
    """No automatic transport retries. A lost mutation response has an unknown outcome."""
    token = Path(connection["token_file"]).read_text(encoding="utf-8").strip()
    if not token:
        raise ValueError("credential unavailable")
    with httpx.Client(timeout=20, follow_redirects=False, trust_env=False) as client:
        with client.stream("POST", connection["url"], headers={"Authorization": "Bearer " + token,
                "Accept": "application/json, text/event-stream"}, json={"jsonrpc": "2.0", "id": request_id,
                "method": "tools/call", "params": {"name": tool, "arguments": {**arguments, "project": connection["project"]}}}) as response:
            response.raise_for_status()
            chunks, size = [], 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > 1048576:
                    raise ValueError("response too large")
                chunks.append(chunk)
            body = b"".join(chunks).decode("utf-8")
            if "text/event-stream" in response.headers.get("content-type", ""):
                messages = [json.loads(line[5:].strip()) for line in body.splitlines() if line.startswith("data:")]
                envelope = next((item for item in messages if item.get("id") == request_id), {})
            else:
                envelope = json.loads(body)
    if envelope.get("id") != request_id or "error" in envelope:
        raise ValueError("invalid receipt")
    result = envelope.get("result", {})
    structured = result.get("structuredContent")
    if result.get("isError") or not isinstance(structured, dict) or structured.get("success") is not True:
        raise ValueError("remote result not confirmed")
    return structured.get("output")


@router.get("/{project_id}")
def overview(project_id: str, response: Response, db: DbSession, actor: Actor = Depends(require_min_role("viewer"))):
    response.headers["Cache-Control"] = "no-store"
    require_project_access(db, actor, project_id, "project.read")
    config = binding(db, actor, project_id)
    can_manage = False
    try:
        require_project_access(db, actor, project_id, "project.manage")
        can_manage = True
    except HTTPException:
        pass
    authorized = actor.actor_id in config["user_ids"]
    read_status = "disabled" if not config["enabled"] else "no_access"
    if config["enabled"] and authorized:
        try:
            authorization(db, actor, project_id, model=True)
            read_status = "ready"
        except HTTPException as error:
            code = error.detail.get("code") if isinstance(error.detail, dict) else None
            read_status = {
                "REMOTE_MODEL_CONSENT_REQUIRED": "model_consent_required",
                "REMOTE_CONFIGURATION_INVALID": "connection_unavailable",
                "REMOTE_ACCESS_DENIED": "connection_unavailable",
            }.get(code, "no_project_file_access")
    result = {"version": config["version"], "enabled": config["enabled"], "allow_write": config["allow_write"],
        "authorized": authorized, "can_manage": can_manage, "read_status": read_status}
    if can_manage:
        try:
            choices = [name for name, item in connections().items()
                if item["space_id"] == str(actor.space_id) and item["project_id"] == project_id]
        except HTTPException:
            choices = []
        result.update(connection=config["connection"], user_ids=config["user_ids"], connections=choices)
    return result


@router.put("/{project_id}")
def configure(project_id: str, payload: BindingIn, response: Response, db: DbSession,
              actor: Actor = Depends(require_min_role("operator"))):
    response.headers["Cache-Control"] = "no-store"
    require_project_access(db, actor, project_id, "project.manage")
    # Revocation must remain possible even if the bridge or its private config is unavailable.
    target = connections().get(payload.connection) if payload.enabled else None
    if payload.enabled and (not target or target["space_id"] != str(actor.space_id) or target["project_id"] != project_id):
        fail("REMOTE_CONNECTION_MISSING", "请选择已配置的远程连接。", 422)
    if payload.enabled and payload.allow_write and target.get("allow_write") is not True:
        fail("REMOTE_READ_ONLY", "此连接尚未开放文件修改。", 422)
    for user_id in payload.user_ids if payload.enabled else []:
        person = load_delegated_actor(db, str(actor.space_id), user_id)
        require_project_access(db, person, project_id, "file.read")
        if payload.allow_write:
            require_project_access(db, person, project_id, "file.write")
    def execute():
        previous = binding(db, actor, project_id)
        if previous["version"] != payload.expected_version:
            fail("REMOTE_VERSION_CONFLICT", "远程授权已变化，请刷新。")
        value = {"version": previous["version"] + 1, "connection": payload.connection,
            "enabled": payload.enabled, "allow_write": payload.allow_write, "user_ids": sorted(set(payload.user_ids))}
        set_setting(db, scope_type="remote_project", scope_id=str(actor.space_id) + ":" + project_id, key="webcodex.v1", value=value)
        return {"version": value["version"], "enabled": value["enabled"]}
    return mutation(db, actor, payload, "remote.configure:" + project_id, execute)


def assistant_tool(db, actor, turn, selected, name, args):
    from app import assistant_service as assistant
    thread_id, turn_id, token = turn.thread_id, turn.turn_id, turn.lease_token
    project_id = str(args.get("project_id") or "")
    if not selected or project_id not in selected["projects"]:
        fail("REMOTE_SCOPE_REQUIRED", "请先选择本轮允许访问的项目。", 403)
    if name not in {"read_remote_file", "apply_remote_patch"}:
        fail("REMOTE_TOOL_UNSUPPORTED", "此远程工具不受支持。", 422)
    write = name == "apply_remote_patch"
    if write and selected["authority"] != "write_workspace":
        fail("REMOTE_WRITE_SCOPE_REQUIRED", "本轮仅允许读取项目。", 403)
    auth = authorization(db, actor, project_id, write=write, model=True)
    assistant.add_reference(db, actor, turn.turn_id, "remote_project", project_id)
    path = relative_path(args.get("path"))
    params = {"path": path}
    if name == "apply_remote_patch":
        patch = args.get("patch")
        if not isinstance(patch, str) or "\x00" in patch or len(patch.encode()) > 100000:
            fail("REMOTE_PATCH_INVALID", "补丁内容过长或格式不受支持。", 422)
        headers = re.findall(r"^\*\*\* (Add File|Update File): (.+)$", patch, re.MULTILINE)
        if len(headers) != 1 or relative_path(headers[0][1].rstrip("\r")) != path or re.search(r"^\*\*\* (Delete File|Move to):", patch, re.MULTILINE):
            fail("REMOTE_PATCH_SCOPE", "每次补丁只能新增或修改所选项目中的一个文件。", 422)
        if not patch.startswith("*** Begin Patch\n") or patch.rstrip().splitlines()[-1] != "*** End Patch":
            fail("REMOTE_PATCH_INVALID", "请提供完整的文件补丁。", 422)
        params = {"patch": patch, "matching_mode": "exact_unique"}
    else:
        start, limit = args.get("start_line", 1), args.get("limit", 100)
        if type(start) is not int or start < 1 or type(limit) is not int or not 1 <= limit <= 500:
            fail("REMOTE_RANGE_INVALID", "请选择有效的文件行数范围。", 422)
        params.update(start_line=start, limit=limit)
    # A write to the same path in one turn is one operation, even with a new model tool-call id.
    identity = {"turn": turn.turn_id, "project": project_id, "name": name, "path": path,
        **({} if write else {"start": params["start_line"], "limit": params["limit"]})}
    key = "remote:" + sha256(dumps_json(identity).encode()).hexdigest()
    digest = sha256(dumps_json(params).encode()).hexdigest()
    db.execute(update(Space).where(Space.space_id == actor.space_id).values(name=Space.name))
    receipt = db.scalar(select(WorkMutationReceipt).where(WorkMutationReceipt.space_id == actor.space_id,
        WorkMutationReceipt.mutation_id == key))
    if receipt:
        if receipt.actor_id != actor.actor_id or receipt.request_sha256 != digest:
            fail("REMOTE_REQUEST_CONFLICT", "此轮已对此文件发起另一项操作，请先查看原结果。")
        saved = loads_json(receipt.response_json, {})
        if saved.get("authorization") != auth:
            fail("REMOTE_AUTHORIZATION_CHANGED", "原操作授权已变化，结果不再可读取。", 403)
        return {k: v for k, v in saved.items() if k != "authorization"}
    receipt = WorkMutationReceipt(space_id=actor.space_id, mutation_id=key, actor_class="user", actor_id=actor.actor_id,
        operation="remote." + name, request_sha256=digest, response_json=dumps_json({"status": "unknown", "operation_id": key,
            "message": "操作结果待核实。请先读取文件确认状态，再决定下一步。", "authorization": auth}), response_bytes=0,
        http_status=200, target_type="remote_project", target_id=project_id, target_version=auth["version"])
    connection = connections()[binding(db, actor, project_id)["connection"]]
    db.add(receipt)
    log = loads_json(turn.tool_log_json, [])
    log.append({"name": name, "status": "unknown", "operation_id": key, "project_id": project_id, "path": path, "arguments": params})
    turn.tool_log_json = dumps_json(log)
    db.commit()  # Persist before network I/O; crashes and timeouts cannot silently re-dispatch.
    db.expire_all()
    if authorization(db, actor, project_id, write=write, model=True) != auth:
        fail("REMOTE_AUTHORIZATION_CHANGED", "发送前授权已变化，本次操作未发送。", 403)
    try:
        result = call_webcodex(connection, "apply_patch" if write else "read_file", params, key)
        outcome = "succeeded"
        if write:
            outcome = "unknown"
            if isinstance(result, dict) and result.get("execution_state") == "completed" and type(result.get("state_changed")) is bool and not result.get("error_kind"):
                outcome = "succeeded"
            elif isinstance(result, dict) and result.get("execution_state") == "not_started" and result.get("state_changed") is False:
                outcome = "not_sent"
        status = {"status": outcome, "operation_id": key, "result": result}
    except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError):
        status = {"status": "unknown" if write else "unavailable", "operation_id": key,
            "message": "远程操作未返回可确认的结果。请先核对文件状态；本轮不会重复发送。"}
    # A revocation while the request was in flight also withholds its result.
    db.expire_all()
    if authorization(db, actor, project_id, write=write, model=True) != auth:
        fail("REMOTE_AUTHORIZATION_CHANGED", "远程操作期间授权已变化，结果已隐藏。", 403)
    turn = assistant._lock_turn(db, actor, thread_id, turn_id, token)
    log = loads_json(turn.tool_log_json, [])
    for entry in log:
        if entry.get("operation_id") == key:
            entry["status"] = status["status"]
    turn.tool_log_json = dumps_json(log)
    receipt.response_json = dumps_json({**status, "authorization": auth})
    receipt.response_bytes = len(receipt.response_json.encode())
    db.commit()
    return status
