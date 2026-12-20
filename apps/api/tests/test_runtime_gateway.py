"""A hosted first turn on an elastic machine that holds no model credential.

Everything runs against local SQLite with a synthetic account, the in-memory
cloud and a fake OpenAI-compatible provider. The Worker side is the real
``agenthub_worker`` code talking to the application under test.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
import threading

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import select

from agenthub_worker import assistant_inference as inference
from agenthub_worker.client import AgentHubClient
from app import assistant_execution, assistant_provider, cloud_runtime, hosted_gateway
from app.cloud_runtime_gcp import BOOT_SCRIPT
from app.cloud_runtime_local import LocalCloudProvider
from app.core.json import dumps_json
from app.models import CloudRuntimeLease, Event, Worker
from conftest import auth_headers, bootstrap_owner, create_worker

PROVIDER_KEY = "sk-synthetic-provider-key"
PROVIDER_URL = "https://models.example.test/v1"
MODEL = "synthetic-manager-model"
PUBLIC_URL = "https://agenthub.example.test"
MACHINE_TOKEN = "ahw_synthetic_machine_token"
GATEWAY = "/api/worker/jobs/{job_id}/assistant-gateway"
QUESTION = "帮我看看现在有哪些项目"


def answer(content: str, **message) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": content, **message}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 24, "total_tokens": 144}}


def tool_call(name: str, **arguments) -> dict:
    return answer("", tool_calls=[{"id": "call_1", "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)}}])


class FakeProvider:
    """An OpenAI-compatible chat completion endpoint that records what it is sent."""

    def __init__(self) -> None:
        self.replies: list[dict | httpx.Response] = []
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies.pop(0) if self.replies else answer("好的。")
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)

    def bodies(self) -> list[dict]:
        return [json.loads(request.content) for request in self.requests]


@dataclass
class Hosted:
    client: TestClient
    headers: dict[str, str]
    provider: FakeProvider

    @property
    def app(self):
        return self.client.app

    @property
    def settings(self):
        return self.client.app.state.settings


@pytest.fixture
def hosted(client, monkeypatch) -> Hosted:
    """A control plane with elastic machines, a server-side provider and one signed-in member."""
    app, settings = client.app, client.app.state.settings
    settings.cloud_runtime_enabled = True
    settings.cloud_runtime_project_id = "synthetic-project"
    settings.cloud_runtime_public_base_url = PUBLIC_URL
    settings.voice_agent_api_key = PROVIDER_KEY
    settings.voice_agent_base_url = PROVIDER_URL
    settings.voice_agent_model = MODEL
    provider = FakeProvider()
    app.state.cloud_runtime_provider = LocalCloudProvider()
    app.state.hosted_gateway_transport = httpx.MockTransport(provider)
    monkeypatch.setattr(hosted_gateway, "POLL_SECONDS", 0.05)
    monkeypatch.delenv(inference.HOSTED_GATEWAY_ENV, raising=False)
    return Hosted(client, auth_headers(bootstrap_owner(client)), provider)


def new_thread(hosted: Hosted) -> str:
    response = hosted.client.post("/api/assistant/threads", headers=hosted.headers, json={})
    assert response.status_code == 200, response.text
    return response.json()["thread_id"]


def send_turn(hosted: Hosted, thread_id: str):
    return hosted.client.post(f"/api/assistant/threads/{thread_id}/turns", headers=hosted.headers,
        json={"request_key": "first-turn", "text": QUESTION, "cloud_runtime": {}})


def first_turn(hosted: Hosted, thread_id: str) -> dict:
    response = hosted.client.get(f"/api/assistant/threads/{thread_id}", headers=hosted.headers)
    assert response.status_code == 200, response.text
    return response.json()["turns"][0]


def boot_machine(hosted: Hosted) -> tuple[AgentHubClient, dict[str, str]]:
    """Play a new machine's first boot: prove its identity, enroll its Worker and report in."""
    app = hosted.app
    cloud = app.state.cloud_runtime_provider
    cloud_runtime.reconcile_due_leases(app.state.SessionLocal, settings=hosted.settings, provider=cloud)
    with app.state.SessionLocal() as db:
        lease = db.scalar(select(CloudRuntimeLease))
        assert lease.lifecycle_state == "provisioning"
        instance, worker_id = lease.provider_instance_name, lease.worker_id
    secret = "5" * 64
    cloud.publish(instance, cloud_runtime.BOOT_PROOF_ATTRIBUTE, hashlib.sha256(secret.encode()).hexdigest())
    enrolled = hosted.client.post("/api/assistant/cloud-runtime/boot/enroll",
        json={"instance": instance, "worker_id": worker_id, "proof": secret})
    assert enrolled.status_code == 200, enrolled.text
    assert PROVIDER_KEY not in enrolled.text
    machine = AgentHubClient(PUBLIC_URL, worker_id, MACHINE_TOKEN, mode="public_relay")
    machine._client.close()
    machine._client = hosted.client
    capabilities = {"codex": True, "assistant_inference_v1": True}
    machine.enroll({"worker_id": worker_id, "machine_name": instance, "os": "linux", "connection_mode": "public_relay",
        "reachable_backends": ["codex"], "workspace_roots": ["/workspace"], "capabilities": capabilities,
        "worker_token": MACHINE_TOKEN, "enrollment_token": enrolled.json()["enrollment_token"]})
    machine.heartbeat({"status": "online", "reachable_backends": ["codex"], "workspace_roots": ["/workspace"],
        "capabilities": capabilities})
    return machine, enrolled.json()["runtime_env"]


def claim_round(hosted: Hosted, machine: AgentHubClient) -> dict:
    """Let the control plane queue the waiting round, then claim it as the machine's Worker."""
    assistant_execution.resume_pending_cloud_turns(hosted.app)
    job = machine.claim_job()
    assert job is not None and job["kind"] == "assistant_inference"
    return job


def running_round(hosted: Hosted) -> tuple[AgentHubClient, dict, str]:
    """A hosted turn whose first round was claimed by the member's own machine."""
    thread_id = new_thread(hosted)
    assert send_turn(hosted, thread_id).status_code == 200
    machine, _ = boot_machine(hosted)
    return machine, claim_round(hosted, machine), thread_id


def post_round(hosted: Hosted, token: str, job: dict, **changes):
    body = {"worker_id": job["worker_id"], "attempt": inference._job_attempt(job), **changes}
    return hosted.client.post(GATEWAY.format(job_id=job["job_id"]), json=body,
        headers={"Authorization": f"Bearer {token}"})


def gateway_events(hosted: Hosted) -> list[Event]:
    with hosted.app.state.SessionLocal() as db:
        return list(db.scalars(select(Event).where(Event.event_type.like("assistant.gateway.%"))))


def use_gateway_flag(monkeypatch) -> None:
    monkeypatch.setenv(hosted_gateway.RUNTIME_ENV_FLAG, hosted_gateway.RUNTIME_ENV_MODE)


def test_first_hosted_turn_completes_through_the_gateway_without_a_machine_credential(hosted, monkeypatch):
    hosted.provider.replies += [tool_call("list_projects"), answer("目前还没有项目，可以先创建一个。")]
    thread_id = new_thread(hosted)
    sent = send_turn(hosted, thread_id)
    assert sent.status_code == 200, sent.text
    assert sent.json()["turns"][0]["status"] == "processing"

    machine, runtime_env = boot_machine(hosted)
    assert runtime_env == {hosted_gateway.RUNTIME_ENV_FLAG: hosted_gateway.RUNTIME_ENV_MODE}
    for name, value in runtime_env.items():
        monkeypatch.setenv(name, value)

    def no_cli(*args, **kwargs):
        raise AssertionError("an elastic machine must not start a model CLI")
    monkeypatch.setattr(inference.subprocess, "Popen", no_cli)

    for _ in range(2):
        job = claim_round(hosted, machine)
        result = inference.execute(job, machine)
        assert PROVIDER_KEY not in result and PROVIDER_KEY not in json.dumps(job)
        machine.complete_job(job["job_id"], result)
        assistant_execution.tick(hosted.app)

    turn = first_turn(hosted, thread_id)
    assert turn["status"] == "completed", turn
    assert turn["answer"] == "目前还没有项目，可以先创建一个。"

    assert [str(request.url) for request in hosted.provider.requests] == [PROVIDER_URL + "/chat/completions"] * 2
    assert all(request.headers["authorization"] == "Bearer " + PROVIDER_KEY for request in hosted.provider.requests)
    opening, followup = hosted.provider.bodies()
    assert opening["model"] == followup["model"] == MODEL
    assert opening["max_tokens"] == hosted_gateway.MAX_OUTPUT_TOKENS
    assert [tool["function"]["name"] for tool in opening["tools"]] == [
        tool["function"]["name"] for tool in assistant_provider.TOOLS]
    assert QUESTION in opening["messages"][-1]["content"]
    assert followup["messages"][-1]["role"] == "tool"

    events = gateway_events(hosted)
    assert Counter(event.event_type for event in events) == {
        hosted_gateway.CALL_EVENT: 2, hosted_gateway.COMPLETED_EVENT: 2}
    completed = [json.loads(event.payload_json) for event in events if event.event_type == hosted_gateway.COMPLETED_EVENT]
    assert all(item["usage"] == {"input": 120, "output": 24, "total": 144} for item in completed)
    assert PROVIDER_KEY not in "".join(event.payload_json for event in events)


def test_round_is_single_use_and_bound_to_the_machine_that_claimed_it(hosted):
    machine, job, _ = running_round(hosted)
    stranger = create_worker(hosted.client, "win-main")["worker_token"]

    assert post_round(hosted, stranger, job).json()["detail"]["code"] == "WORKER_ID_MISMATCH"
    assert post_round(hosted, stranger, job, worker_id="win-main").status_code == 404
    assert post_round(hosted, "ahw_unknown_token", job).status_code == 403
    stale = post_round(hosted, MACHINE_TOKEN, job, attempt="2020-01-01T00:00:00.000000Z")
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "JOB_ATTEMPT_STALE"
    for extra in ({"model": "another-model"}, {"messages": [{"role": "user", "content": "anything"}]},
                  {"url": "https://elsewhere.example.test/v1"}):
        assert post_round(hosted, MACHINE_TOKEN, job, **extra).status_code == 422
    assert hosted.provider.requests == []

    served = post_round(hosted, MACHINE_TOKEN, job)
    assert served.status_code == 200, served.text
    assert served.headers["cache-control"] == "no-store"
    assert served.json()["message"] == {"role": "assistant", "content": "好的。"}
    assert served.json()["model"] == MODEL
    assert PROVIDER_KEY not in served.text

    replay = post_round(hosted, MACHINE_TOKEN, job)
    assert replay.status_code == 409 and replay.json()["detail"]["code"] == "HOSTED_GATEWAY_REPLAYED"
    assert len(hosted.provider.requests) == 1


def test_self_hosted_worker_cannot_spend_the_server_side_provider(hosted):
    client = hosted.client
    bearer = {"Authorization": f"Bearer {create_worker(client, 'win-main')['worker_token']}"}
    with hosted.app.state.SessionLocal() as db:
        worker = db.scalar(select(Worker).where(Worker.worker_id == "win-main"))
        worker.capabilities_json = dumps_json({"assistant_inference_v1": True})
        db.commit()
    sent = client.post(f"/api/assistant/threads/{new_thread(hosted)}/turns", headers=hosted.headers,
        json={"request_key": "own-computer", "text": QUESTION, "runtime": {"worker_id": "win-main", "backend": "codex"}})
    assert sent.status_code == 200, sent.text
    claimed = client.post("/api/internal/jobs/claim", headers=bearer, json={"worker_id": "win-main"})
    assert claimed.status_code == 200, claimed.text
    job = claimed.json()["job"]

    refused = client.post(f"/api/internal/jobs/{job['job_id']}/assistant-gateway", headers=bearer,
        json={"worker_id": "win-main", "attempt": inference._job_attempt(job)})
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "HOSTED_GATEWAY_FORBIDDEN"
    assert hosted.provider.requests == []
    assert gateway_events(hosted) == []


@pytest.mark.parametrize("change", [
    {"voice_agent_api_key": "", "openai_api_key": ""},
    {"voice_agent_provider": "disabled"},
    {"voice_agent_model": "  "},
    {"cloud_runtime_enabled": False},
])
def test_flag_is_issued_only_while_cloud_runtime_and_a_provider_are_both_configured(hosted, change):
    lease = CloudRuntimeLease(space_id="synthetic-space", worker_id="cloud-synthetic")
    with hosted.app.state.SessionLocal() as db:
        issued = hosted_gateway.issue_runtime_environment(db, lease, hosted.settings)
        assert issued == {hosted_gateway.RUNTIME_ENV_FLAG: hosted_gateway.RUNTIME_ENV_MODE}
        for name, value in change.items():
            setattr(hosted.settings, name, value)
        assert hosted_gateway.issue_runtime_environment(db, lease, hosted.settings) == {}


def test_machine_enrolled_without_a_server_side_provider_receives_no_environment(hosted):
    hosted.settings.voice_agent_api_key = hosted.settings.openai_api_key = ""
    assert send_turn(hosted, new_thread(hosted)).status_code == 200
    _, runtime_env = boot_machine(hosted)
    assert runtime_env == {}


def test_gateway_fails_closed_without_a_provider_and_leaves_the_round_unspent(hosted):
    machine, job, _ = running_round(hosted)
    hosted.settings.voice_agent_api_key = hosted.settings.openai_api_key = ""
    refused = post_round(hosted, MACHINE_TOKEN, job)
    assert refused.status_code == 503
    assert refused.json()["detail"]["code"] == "HOSTED_GATEWAY_UNAVAILABLE"
    assert hosted.provider.requests == [] and gateway_events(hosted) == []

    hosted.settings.voice_agent_api_key = PROVIDER_KEY
    assert post_round(hosted, MACHINE_TOKEN, job).status_code == 200
    assert len(hosted.provider.requests) == 1


def test_revocation_closes_the_gateway_for_that_machine_generation(hosted):
    machine, job, _ = running_round(hosted)
    with hosted.app.state.SessionLocal() as db:
        lease = db.scalar(select(CloudRuntimeLease))
        hosted_gateway.revoke_runtime_environment(db, lease, hosted.settings)
        hosted_gateway.revoke_runtime_environment(db, lease, hosted.settings)
        db.commit()
    revoked = [event for event in gateway_events(hosted) if event.event_type == hosted_gateway.REVOKED_EVENT]
    assert len(revoked) == 1 and revoked[0].source_id == job["worker_id"]

    refused = post_round(hosted, MACHINE_TOKEN, job)
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "HOSTED_GATEWAY_FORBIDDEN"
    assert hosted.provider.requests == []


def test_stopped_turn_aborts_the_provider_call_and_withholds_the_reply(hosted):
    machine, job, thread_id = running_round(hosted)
    entered, aborted = threading.Event(), threading.Event()

    async def slow_provider(request: httpx.Request) -> httpx.Response:
        entered.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            aborted.set()
            raise
        return httpx.Response(200, json=answer("这段回答不应返回"))

    hosted.app.state.hosted_gateway_transport = httpx.MockTransport(slow_provider)
    turn_id = first_turn(hosted, thread_id)["turn_id"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(post_round, hosted, MACHINE_TOKEN, job)
        assert entered.wait(10)
        stopped = hosted.client.post(f"/api/assistant/threads/{thread_id}/turns/{turn_id}/cancel", headers=hosted.headers)
        assert stopped.status_code == 200, stopped.text
        response = pending.result(timeout=20)

    assert response.status_code == 409
    assert response.json() == {"detail": {"code": "HOSTED_GATEWAY_WITHDRAWN", "message": hosted_gateway.WITHDRAWN[2]}}
    assert aborted.wait(10)
    failed = [event for event in gateway_events(hosted) if event.event_type == hosted_gateway.FAILED_EVENT]
    assert [json.loads(event.payload_json) for event in failed] == [{"code": "HOSTED_GATEWAY_WITHDRAWN"}]


@pytest.mark.parametrize("status,body,expected_status,expected_code", [
    (429, {"error": {"message": "provider-detail"}}, 429, "HOSTED_GATEWAY_PROVIDER_LIMITED"),
    (500, {"error": {"message": "provider-detail " + PROVIDER_KEY}}, 502, "HOSTED_GATEWAY_PROVIDER_FAILED"),
    (401, {"error": {"message": "provider-detail"}}, 502, "HOSTED_GATEWAY_PROVIDER_FAILED"),
    (200, {"choices": []}, 502, "HOSTED_GATEWAY_PROVIDER_FAILED"),
    (200, tool_call("run_shell", command="id"), 502, "HOSTED_GATEWAY_PROVIDER_FAILED"),
])
def test_provider_failure_spends_the_round_and_never_exposes_provider_detail(
        hosted, status, body, expected_status, expected_code):
    machine, job, _ = running_round(hosted)
    hosted.provider.replies.append(httpx.Response(status, json=body))

    failed = post_round(hosted, MACHINE_TOKEN, job)
    assert failed.status_code == expected_status
    assert failed.json()["detail"]["code"] == expected_code
    assert "provider-detail" not in failed.text and PROVIDER_KEY not in failed.text
    assert "message" not in failed.json()

    assert post_round(hosted, MACHINE_TOKEN, job).json()["detail"]["code"] == "HOSTED_GATEWAY_REPLAYED"
    assert len(hosted.provider.requests) == 1
    assert Counter(event.event_type for event in gateway_events(hosted)) == {
        hosted_gateway.CALL_EVENT: 1, hosted_gateway.FAILED_EVENT: 1}


def test_provider_redirect_is_not_followed(hosted):
    machine, job, _ = running_round(hosted)
    hosted.provider.replies.append(httpx.Response(307, headers={"location": "https://elsewhere.example.test/v1/chat/completions"}))
    assert post_round(hosted, MACHINE_TOKEN, job).json()["detail"]["code"] == "HOSTED_GATEWAY_PROVIDER_FAILED"
    assert [request.url.host for request in hosted.provider.requests] == ["models.example.test"]


def test_turn_budget_stops_further_provider_calls(hosted, monkeypatch):
    monkeypatch.setattr(hosted_gateway, "MAX_CALLS_PER_TURN", 1)
    use_gateway_flag(monkeypatch)
    hosted.provider.replies.append(tool_call("list_projects"))
    machine, job, thread_id = running_round(hosted)
    machine.complete_job(job["job_id"], inference.execute(job, machine))
    assistant_execution.tick(hosted.app)

    second = claim_round(hosted, machine)
    with pytest.raises(RuntimeError, match="^ASSISTANT_QUOTA_EXHAUSTED:") as refused:
        inference.execute(second, machine)
    assert len(hosted.provider.requests) == 1

    machine.fail_job(second["job_id"], str(refused.value))
    assistant_execution.tick(hosted.app)
    assert first_turn(hosted, thread_id)["status"] == "failed"


def test_worker_and_control_plane_agree_on_the_flag_and_where_the_boot_script_stores_it():
    assert inference.HOSTED_GATEWAY_ENV == hosted_gateway.RUNTIME_ENV_FLAG
    assert inference.HOSTED_GATEWAY_MODE == hosted_gateway.RUNTIME_ENV_MODE
    assert f"readonly RUNTIME_ENV={inference.HOSTED_RUNTIME_ENV_PATH}\n" in BOOT_SCRIPT


def test_application_mounts_the_gateway_route(client):
    assert GATEWAY in client.app.openapi()["paths"]


def test_vertex_continuation_is_metered_and_kept_in_the_control_plane(hosted, monkeypatch):
    from app.hosted_models import HostedUsageLedger

    hosted.settings.hosted_enabled = True
    hosted.settings.hosted_gateway_provider = "vertex"
    assert not assistant_provider.provider_ready(hosted.settings)
    first = tool_call("list_projects")
    opaque = "opaque-provider-continuation"
    first["choices"][0]["message"]["tool_calls"][0]["extra_content"] = {"google": {"thought_signature": opaque}}
    hosted.provider.replies += [first, answer("No projects yet.")]
    def transport(request):
        if request.url.host == "metadata.google.internal":
            assert request.method == "GET" and request.headers["metadata-flavor"] == "Google"
            assert "authorization" not in request.headers
            return httpx.Response(200, headers={"Metadata-Flavor": "Google"}, json={"access_token":"ephemeral-test"})
        assert str(request.url) == ("https://aiplatform.googleapis.com/v1/projects/synthetic-project/"
                                    "locations/global/endpoints/openapi/chat/completions")
        assert request.headers["authorization"] == "Bearer ephemeral-test"
        return hosted.provider(request)
    hosted.app.state.hosted_gateway_transport = httpx.MockTransport(transport)
    thread = new_thread(hosted)
    response = send_turn(hosted, thread)
    assert response.status_code == 200, response.text
    machine, runtime_env = boot_machine(hosted)
    assert runtime_env == {hosted_gateway.RUNTIME_ENV_FLAG: hosted_gateway.RUNTIME_ENV_MODE}
    use_gateway_flag(monkeypatch)
    for step in range(2):
        job = claim_round(hosted, machine)
        result = inference.execute(job, machine)
        assert opaque not in result + json.dumps(job)
        assert "ephemeral-test" not in result + json.dumps(job)
        with hosted.app.state.SessionLocal() as db:
            row = db.query(HostedUsageLedger).one()
            assert bool(row.continuation_encrypted) == (step == 0)
            assert opaque not in (row.continuation_encrypted or "")
        machine.complete_job(job["job_id"], result)
        assistant_execution.tick(hosted.app)
    turn = first_turn(hosted, thread)
    assert turn["status"] == "completed" and turn["answer"] == "No projects yet."
    assert turn["inference"]["billing_source"] == "team_cloud_runtime"
    assert opaque not in json.dumps(turn) + "".join(event.payload_json for event in gateway_events(hosted))
    opening, followup = hosted.provider.bodies()
    assert opening["model"] == followup["model"] == hosted.settings.hosted_vertex_model
    assert opaque in json.dumps(followup["messages"]) and opaque not in json.dumps(opening)


def test_dedicated_local_model_is_metered_and_never_exposes_its_key(hosted, monkeypatch):
    from pydantic import SecretStr
    from app.hosted_models import HostedUsageLedger

    key = "8321" * 16
    hosted.settings.hosted_enabled = True
    hosted.settings.hosted_gateway_provider = "local"
    hosted.settings.hosted_local_key = SecretStr(key)
    hosted.provider.replies += [tool_call("list_projects"), answer("项目数为 0。")]
    assert key not in repr(hosted.settings) + hosted.settings.model_dump_json()
    assert not assistant_provider.provider_ready(hosted.settings)
    listing = hosted.client.get("/api/assistant/runtimes", headers=hosted.headers).json()
    runtime = next(item for item in listing["items"] if item["billing_source"] == "team_cloud_runtime")
    assert runtime["model"] == "Qwen3-8B" and runtime["backend"] == "codex"
    assert key not in json.dumps(listing)
    thread = new_thread(hosted)
    assert send_turn(hosted, thread).status_code == 200
    machine, runtime_env = boot_machine(hosted)
    assert runtime_env == {hosted_gateway.RUNTIME_ENV_FLAG: hosted_gateway.RUNTIME_ENV_MODE}
    use_gateway_flag(monkeypatch)
    for _ in range(2):
        job = claim_round(hosted, machine)
        result = inference.execute(job, machine)
        assert key not in result + json.dumps(job)
        machine.complete_job(job["job_id"], result)
        assistant_execution.tick(hosted.app)
    turn = first_turn(hosted, thread)
    assert turn["status"] == "completed" and turn["answer"] == "项目数为 0。"
    assert turn["inference"]["source"]["model"] == "Qwen3-8B"
    assert turn["inference"]["billing_source"] == "team_cloud_runtime"
    assert key not in json.dumps(turn) + "".join(event.payload_json for event in gateway_events(hosted))
    assert len(hosted.provider.requests) == 2
    for request in hosted.provider.requests:
        assert str(request.url) == PUBLIC_URL + "/_agenthub/inference/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer " + key
        body = json.loads(request.content)
        assert body["model"] == "Qwen3-8B" and body["cache_prompt"] is False
    with hosted.app.state.SessionLocal() as db:
        assert db.query(HostedUsageLedger).one().units == 1


def test_local_gateway_does_not_fall_back_to_a_configured_api_key(hosted):
    hosted.settings.hosted_enabled = True
    hosted.settings.hosted_gateway_provider = "local"
    assert hosted.settings.voice_agent_api_key
    assert not hosted_gateway.gateway_available(hosted.settings)
    refused = send_turn(hosted, new_thread(hosted))
    assert refused.status_code == 503
    with hosted.app.state.SessionLocal() as db:
        assert db.query(CloudRuntimeLease).count() == 0
    assert not hosted.provider.requests


def test_missing_gateway_refuses_hosted_turn_before_any_machine_is_requested(hosted):
    hosted.settings.hosted_enabled = True
    hosted.settings.voice_agent_api_key = ""
    hosted.settings.openai_api_key = ""
    refused = send_turn(hosted, new_thread(hosted))
    assert refused.status_code == 503 and refused.json()["detail"]["code"] == "HOSTED_GATEWAY_UNAVAILABLE"
    with hosted.app.state.SessionLocal() as db:
        assert db.query(CloudRuntimeLease).count() == 0
    assert hosted.provider.requests == []
