"""Model gateway for elastic runtime machines.

A machine created by ``app.cloud_runtime`` never receives a model credential.
At enrollment it is handed one non-secret flag. With that flag its Worker asks
this gateway to run each ``assistant_inference`` round instead of starting a
logged-in CLI. The request names a job and nothing else: the control plane
loads the round it queued itself and sends it to the OpenAI-compatible provider
in the ``voice_agent_*`` settings. A caller cannot supply a prompt, a model or
a URL, and each job buys at most one provider call.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import logging
import re
from typing import Any, NoReturn

from fastapi import HTTPException
from fastapi.concurrency import run_in_threadpool
import httpx
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import assistant_provider, cloud_runtime
from app.assistant_execution_models import AssistantExecution
from app.assistant_models import AssistantTurn
from app.core.audit import write_event
from app.core.config import Settings
from app.core.job_blobs import resolve_job_payload_json
from app.core.json import dumps_json, loads_json
from app.core.resource_access import revalidate_job_authorization
from app.core.secrets import decrypt_secret_value, encrypt_secret_value
from app.hosted_models import HostedUsageLedger
from app.job_receipts import timestamp
from app.models import CloudRuntimeLease, Event, Job

logger = logging.getLogger("agenthub.hosted_gateway")

RUNTIME_ENV_FLAG = "AGENTHUB_ASSISTANT_GATEWAY"
RUNTIME_ENV_MODE = "hosted-v1"

MAX_CONTEXT_BYTES = 256_000
MAX_OUTPUT_TOKENS = 1800
MAX_REPLY_BYTES = 1_000_000
MAX_CALLS_PER_TURN = 10
PROVIDER_TIMEOUT_SECONDS = 90.0
POLL_SECONDS = 2.0

CALL_EVENT = "assistant.gateway.call"
COMPLETED_EVENT = "assistant.gateway.completed"
FAILED_EVENT = "assistant.gateway.failed"
REVOKED_EVENT = "assistant.gateway.revoked"

WITHDRAWN = (409, "HOSTED_GATEWAY_WITHDRAWN", "这一轮推理已停止，结果不会返回。")
PROVIDER_LIMITED = (429, "HOSTED_GATEWAY_PROVIDER_LIMITED", "云端模型服务当前请求过多，请稍后重试。")
PROVIDER_FAILED = (502, "HOSTED_GATEWAY_PROVIDER_FAILED", "云端模型服务暂时没有完成这一轮，请稍后重试。")


class _RoundFailed(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(code)
        self.status, self.code, self.message = status, code, message


@dataclass(frozen=True)
class _Round:
    """One authorized inference round, detached from the database session that admitted it."""

    space_id: str
    worker_id: str
    job_id: str
    attempt: str
    turn_id: str
    number: int
    model: str
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]]

    @property
    def caller(self) -> dict[str, str]:
        return {"space_id": self.space_id, "worker_id": self.worker_id, "job_id": self.job_id, "attempt": self.attempt}


def _reject(status: int, code: str, message: str) -> NoReturn:
    raise HTTPException(status, detail={"code": code, "message": message})


def gateway_available(settings: Settings) -> bool:
    """True when elastic machines can be served by the server-side provider."""
    if settings.hosted_gateway_provider == "local":
        return bool(
            settings.hosted_enabled and settings.cloud_runtime_enabled
            and re.fullmatch(r"[a-f0-9]{64}", settings.hosted_local_key.get_secret_value())
            and re.fullmatch(r"https://[a-z0-9.-]+(?::[0-9]{1,5})?", settings.cloud_runtime_public_base_url)
        )
    if settings.hosted_gateway_provider == "vertex":
        return bool(
            settings.hosted_enabled and settings.cloud_runtime_enabled
            and re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", settings.cloud_runtime_project_id)
        )
    return bool(settings.cloud_runtime_enabled and assistant_provider.provider_configured(settings))


def _marker(kind: str, *parts: str) -> str:
    digest = hashlib.sha256("\x00".join(parts).encode()).hexdigest()
    return f"evt_{kind}_{digest[:48]}"


def _record_once(db: Session, event_id: str, **event: Any) -> bool:
    """Write an audit event that can exist only once. False when it is already there."""
    db.flush()
    try:
        with db.begin_nested():
            write_event(db, **event).event_id = event_id
            db.flush()
    except IntegrityError:
        return False
    return True


def issue_runtime_environment(db: Session, lease: CloudRuntimeLease, settings: Settings) -> dict[str, str]:
    """Environment for the Worker on a newly enrolled machine. It never contains a credential.

    With a server-side provider configured the machine receives one flag that
    routes its inference rounds to this gateway. Without one it receives
    nothing and its Worker keeps its native behaviour.
    """
    return {RUNTIME_ENV_FLAG: RUNTIME_ENV_MODE} if gateway_available(settings) else {}


def revoke_runtime_environment(db: Session, lease: CloudRuntimeLease, settings: Settings) -> None:
    """Close the gateway for the machine generation that is going away.

    The machine holds nothing that could be rotated. The marker makes the
    gateway refuse this Worker identity from now on, including a round that is
    in flight. It is written once per generation and stays in the audit trail.
    """
    _record_once(
        db,
        _marker("gwr", lease.space_id, lease.worker_id),
        space_id=lease.space_id,
        actor_type="system",
        actor_id="assistant-gateway",
        source_type="assistant_gateway",
        source_id=lease.worker_id,
        event_type=REVOKED_EVENT,
        payload={"lease_id": lease.id},
    )


def _revoked(db: Session, space_id: str, worker_id: str) -> bool:
    return db.scalar(select(Event.id).where(Event.event_id == _marker("gwr", space_id, worker_id))) is not None


def _authorize(
    db: Session, *, space_id: str, worker_id: str, job_id: str, attempt: str
) -> tuple[Job, AssistantExecution]:
    """Return the caller's running inference job and its run, or refuse.

    The job must be the attempt this Worker claimed, still be authorized for
    the member who started the turn, and belong to that member's own elastic
    machine. A self-hosted Worker never qualifies.
    """
    job = db.scalar(
        select(Job).where(
            Job.space_id == space_id,
            Job.job_id == job_id,
            Job.worker_id == worker_id,
            Job.kind == "assistant_inference",
            Job.status == "running",
        )
    )
    if job is None:
        _reject(404, "JOB_NOT_FOUND", "推理任务不存在或已结束。")
    if timestamp(job.claimed_at) != attempt:
        _reject(409, "JOB_ATTEMPT_STALE", "这次领取已失效。")
    revalidate_job_authorization(db, job)
    run = db.scalar(select(AssistantExecution).where(AssistantExecution.job_id == job.job_id))
    cloud_route = loads_json(run.route_json, {}).get("cloud_runtime") if run is not None else None
    lease = (
        cloud_runtime.lease_for(db, space_id, job.created_by, cloud_runtime.route_profile(cloud_route))
        if isinstance(cloud_route, dict)
        else None
    )
    if (
        lease is None
        or lease.worker_id != worker_id
        or lease.lifecycle_state not in cloud_runtime.ROUTABLE_STATES
        or _revoked(db, space_id, worker_id)
    ):
        _reject(403, "HOSTED_GATEWAY_FORBIDDEN", "这台执行机不能使用云端模型服务。")
    return job, run


def _provider_request(settings: Settings, payload: Any) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """Build the provider request from the round the control plane queued. Nothing comes from the caller."""
    known = {tool["function"]["name"]: tool for tool in assistant_provider.TOOLS}
    try:
        if payload["schema"] != "assistant-inference.v1":
            raise ValueError
        messages = payload["messages"]
        tools = [known[tool["function"]["name"]] for tool in payload.get("tools") or []]
        if (
            not isinstance(messages, list)
            or not messages
            or not all(isinstance(item, dict) for item in messages)
            or len(dumps_json(messages).encode()) > MAX_CONTEXT_BYTES
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        _reject(409, "HOSTED_GATEWAY_REQUEST_INVALID", "这一轮推理的内容不可用，请重新发送消息。")
    model = settings.hosted_gateway_model
    if str(payload.get("model") or model) != model:
        _reject(403, "HOSTED_GATEWAY_MODEL_NOT_ALLOWED", "云端模型服务不提供所选模型。")
    return model, messages, tools


def _calls_for_turn(db: Session, space_id: str, turn_id: str) -> int:
    jobs = select(Job.job_id).where(Job.space_id == space_id, Job.kind == "assistant_inference", Job.namespace == turn_id)
    return db.scalar(
        select(func.count())
        .select_from(Event)
        .where(
            Event.space_id == space_id,
            Event.source_type == "job",
            Event.event_type == CALL_EVENT,
            Event.source_id.in_(jobs),
        )
    ) or 0


def _usage_row(db: Session, space_id: str, turn_id: str) -> HostedUsageLedger:
    row = db.scalar(select(HostedUsageLedger).where(
        HostedUsageLedger.space_id == space_id, HostedUsageLedger.turn_id == turn_id,
    ))
    if row is None:
        _reject(403, "HOSTED_GATEWAY_UNMETERED", "本轮没有可用的云端额度记录。")
    return row


def _continuations(row: HostedUsageLedger, settings: Settings) -> dict[str, str]:
    if not row.continuation_encrypted:
        return {}
    return loads_json(decrypt_secret_value(row.continuation_encrypted, settings), {})


def _restore_signatures(messages: list[dict], signatures: dict[str, str]) -> None:
    # Only restore provider-issued metadata within its original turn. Never
    # forward an extra_content field received from a Worker or a client.
    for message in messages:
        for call in message.get("tool_calls") or []:
            call.pop("extra_content", None)
            signature = signatures.get(call.get("id"))
            if signature:
                call["extra_content"] = {"google": {"thought_signature": signature}}


def _begin(sessions, settings: Settings, **caller: str) -> _Round:
    """Authorize the caller and spend this job's single provider call."""
    if not gateway_available(settings):
        _reject(503, "HOSTED_GATEWAY_UNAVAILABLE", "云端模型服务尚未配置，请联系管理员。")
    with sessions() as db:
        turn_id = db.scalar(
            select(AssistantExecution.turn_id)
            .join(Job, Job.job_id == AssistantExecution.job_id)
            .where(
                Job.space_id == caller["space_id"],
                Job.job_id == caller["job_id"],
                Job.worker_id == caller["worker_id"],
            )
        )
        # One writer per turn, so the budget and the single-use marker are judged in order.
        held = turn_id is not None and db.execute(
            update(AssistantTurn)
            .where(AssistantTurn.turn_id == turn_id, AssistantTurn.status == "processing")
            .values(updated_at=AssistantTurn.updated_at)
        ).rowcount == 1
        if not held:
            _reject(404, "JOB_NOT_FOUND", "推理任务不存在或已结束。")
        job, run = _authorize(db, **caller)
        model, messages, tools = _provider_request(settings, loads_json(resolve_job_payload_json(db, job), {}))
        if settings.hosted_enabled:
            row = _usage_row(db, job.space_id, run.turn_id)
            if settings.hosted_gateway_provider == "vertex":
                _restore_signatures(messages, _continuations(row, settings))
        if _calls_for_turn(db, job.space_id, run.turn_id) >= MAX_CALLS_PER_TURN:
            _reject(429, "HOSTED_GATEWAY_BUDGET_EXHAUSTED", "这条消息的模型调用次数已达上限，请发送一条新消息。")
        round_ = _Round(**caller, turn_id=run.turn_id, number=run.round_number, model=model, messages=messages, tools=tools)
        claimed = _record_once(
            db,
            _marker("gwc", job.space_id, job.job_id),
            space_id=job.space_id,
            actor_type="worker",
            actor_id=round_.worker_id,
            source_type="job",
            source_id=job.job_id,
            event_type=CALL_EVENT,
            payload={"turn_id": round_.turn_id, "round": round_.number, "model": model},
        )
        if not claimed:
            _reject(409, "HOSTED_GATEWAY_REPLAYED", "这一轮推理已经提交过，不能重复调用。")
        db.commit()
        return round_


def _still_authorized(db: Session, round_: _Round) -> bool:
    try:
        _authorize(db, **round_.caller)
    except HTTPException:
        db.rollback()
        return False
    return True


def _active(sessions, round_: _Round) -> bool:
    with sessions() as db:
        return _still_authorized(db, round_)


def _settle(sessions, round_: _Round, failed: str | None, usage: dict[str, int],
            settings: Settings, signatures: dict[str, str], has_tools: bool) -> bool:
    """Record how the round ended. True while its reply may still be handed to the machine."""
    with sessions() as db:
        active = _still_authorized(db, round_)
        code = failed or (None if active else WITHDRAWN[1])
        if settings.hosted_enabled and settings.hosted_gateway_provider == "vertex":
            row = _usage_row(db, round_.space_id, round_.turn_id)
            if code or not has_tools:
                row.continuation_encrypted = None
            elif signatures:
                previous = _continuations(row, settings)
                row.continuation_encrypted = encrypt_secret_value(dumps_json(previous | signatures), settings)
        if code:
            logger.warning("Hosted gateway round for job %s ended with %s", round_.job_id, code)
            payload: dict[str, Any] = {"code": code}
        else:
            spent = (("input", "prompt_tokens"), ("output", "completion_tokens"), ("total", "total_tokens"))
            payload = {
                "turn_id": round_.turn_id,
                "round": round_.number,
                "model": round_.model,
                "usage": {name: usage[key] for name, key in spent if key in usage},
            }
        write_event(
            db,
            space_id=round_.space_id,
            actor_type="worker",
            actor_id=round_.worker_id,
            source_type="job",
            source_id=round_.job_id,
            event_type=FAILED_EVENT if code else COMPLETED_EVENT,
            level="warning" if code else "info",
            payload=payload,
        )
        db.commit()
    return active


def _usage(data: Any) -> dict[str, int]:
    raw = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {
        key: raw[key]
        for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        if type(raw.get(key)) is int and 0 <= raw[key] <= 100_000_000
    }


async def _vertex_auth(client: httpx.AsyncClient, project: str) -> tuple[str, str]:
    from app.cloud_runtime_gcp import METADATA_TOKEN_URL

    # Fixed endpoints, no environment proxy, redirects or caller-provided URL.
    if not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project):
        raise _RoundFailed(*PROVIDER_FAILED)
    response = await client.get(METADATA_TOKEN_URL, headers={"Metadata-Flavor": "Google"}, timeout=5)
    if response.status_code != 200 or response.headers.get("Metadata-Flavor") != "Google":
        raise _RoundFailed(*PROVIDER_FAILED)
    token = response.json()["access_token"]
    if not isinstance(token, str) or not token.isascii() or not token.isprintable() or not token.strip():
        raise _RoundFailed(*PROVIDER_FAILED)
    return (f"https://aiplatform.googleapis.com/v1/projects/{project}/locations/global/"
            "endpoints/openapi/chat/completions", token)


async def _complete(
    settings: Settings, round_: _Round, transport: httpx.AsyncBaseTransport | None
) -> tuple[dict[str, Any], dict[str, int], dict[str, str]]:
    """Send the queued round to the configured provider and validate its reply."""
    body: dict[str, Any] = {"model": round_.model, "messages": round_.messages, "max_tokens": MAX_OUTPUT_TOKENS}
    if round_.tools:
        body.update(tools=round_.tools, tool_choice="auto", parallel_tool_calls=False)
    url = (settings.voice_agent_base_url or "https://api.openai.com/v1").strip().rstrip("/") + "/chat/completions"
    key = (settings.voice_agent_api_key or settings.openai_api_key).strip()
    if settings.hosted_gateway_provider == "local":
        # Only the control plane can reach this authenticated edge route. Do not
        # reuse a voice key, a member's provider, or a destination from the job.
        if not gateway_available(settings):
            raise _RoundFailed(*PROVIDER_FAILED)
        url = settings.cloud_runtime_public_base_url + "/_agenthub/inference/v1/chat/completions"
        key = settings.hosted_local_key.get_secret_value()
        body.update(temperature=0.2, cache_prompt=False)
    budget = min(float(settings.voice_agent_timeout_seconds), PROVIDER_TIMEOUT_SECONDS)
    try:
        async with asyncio.timeout(budget):
            async with httpx.AsyncClient(timeout=budget, transport=transport, trust_env=False) as client:
                if settings.hosted_gateway_provider == "vertex":
                    url, key = await _vertex_auth(client, settings.cloud_runtime_project_id)
                response = await client.post(url, headers={"Authorization": "Bearer " + key}, json=body)
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError, KeyError, TypeError):
        raise _RoundFailed(*PROVIDER_FAILED) from None
    if response.status_code == 429:
        raise _RoundFailed(*PROVIDER_LIMITED)
    offered = {tool["function"]["name"] for tool in round_.tools}
    try:
        if response.status_code != 200 or len(response.content) > MAX_REPLY_BYTES:
            raise ValueError
        data = response.json()
        raw = data["choices"][0]["message"]
        message = assistant_provider.normalize_message(raw)
        signatures: dict[str, str] = {}
        if settings.hosted_gateway_provider == "vertex":
            for original, clean in zip(raw.get("tool_calls") or [], message.get("tool_calls", []), strict=True):
                signature = ((original.get("extra_content") or {}).get("google") or {}).get("thought_signature")
                if signature is not None:
                    if not isinstance(signature, str) or len(signature) > 64_000:
                        raise ValueError
                    signatures[clean["id"]] = signature
        if any(call["function"]["name"] not in offered for call in message.get("tool_calls", [])):
            raise ValueError
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, assistant_provider.AssistantProviderError):
        raise _RoundFailed(*PROVIDER_FAILED) from None
    return message, _usage(data), signatures


async def run_inference(app, *, space_id: str, worker_id: str, job_id: str, attempt: str) -> dict[str, Any]:
    """Run one queued inference round for the machine that claimed it and return the model's reply.

    No database connection is held while the provider works. The round is
    rechecked while it is in flight and once more before the reply is released,
    so a stopped turn or a reclaimed machine never receives it.
    """
    settings, sessions = app.state.settings, app.state.SessionLocal
    round_ = await run_in_threadpool(
        _begin, sessions, settings, space_id=space_id, worker_id=worker_id, job_id=job_id, attempt=attempt
    )
    request = asyncio.create_task(_complete(settings, round_, getattr(app.state, "hosted_gateway_transport", None)))
    failure: _RoundFailed | None = None
    message: dict[str, Any] = {}
    usage: dict[str, int] = {}
    signatures: dict[str, str] = {}
    try:
        while not request.done():
            await asyncio.wait({request}, timeout=POLL_SECONDS)
            if not request.done() and not await run_in_threadpool(_active, sessions, round_):
                raise _RoundFailed(*WITHDRAWN)
        message, usage, signatures = request.result()
    except _RoundFailed as error:
        failure = error
    finally:
        if not request.done():
            request.cancel()
        await asyncio.gather(request, return_exceptions=True)
    released = await run_in_threadpool(
        _settle, sessions, round_, failure.code if failure else None, usage, settings, signatures, bool(message.get("tool_calls"))
    )
    if failure is None and not released:
        failure = _RoundFailed(*WITHDRAWN)
    if failure is not None:
        _reject(failure.status, failure.code, failure.message)
    return {"message": message, "model": round_.model, "usage": usage}
