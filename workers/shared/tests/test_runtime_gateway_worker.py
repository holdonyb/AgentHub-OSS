"""The Worker's hosted gateway route against a fake control plane. No CLI, provider or network."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from types import SimpleNamespace

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[3]
for extra in (ROOT / "workers" / "shared", ROOT / "packages" / "protocol"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from agenthub_worker import assistant_inference as inference  # noqa: E402
from agenthub_worker.client import AgentHubClient  # noqa: E402

CONTROL_PLANE = "https://agenthub.example.test"
TOKEN = "ahw_synthetic_machine_token"
PROMPT = "PRIVATE member prompt"
boot_file_for_platform = inference._hosted_runtime_env_file


class ControlPlane:
    """Stands in for the control plane's API and records every request it receives."""

    def __init__(self, status: int = 200, **reply) -> None:
        self.status = status
        self.reply = reply or {"json": {"message": {"role": "assistant", "content": "已完成"},
            "model": "synthetic-model", "usage": {"total_tokens": 7}}}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, **self.reply)


def machine(control, *, base_url: str = CONTROL_PLANE, mode: str = "public_relay", token: str = TOKEN) -> AgentHubClient:
    client = AgentHubClient(base_url, "cloud-synthetic", token, mode=mode)
    client._client.close()
    client._client = httpx.Client(transport=httpx.MockTransport(control))
    return client


def job() -> dict:
    return {"job_id": "job_synthetic", "kind": "assistant_inference", "worker_id": "cloud-synthetic", "backend": "codex",
        "claimed_at": "2026-12-20T08:00:00.250000",
        "payload": {"schema": "assistant-inference.v1", "messages": [{"role": "user", "content": PROMPT}],
            "tools": [], "model": "", "timeout_seconds": 180}}


@pytest.fixture(autouse=True)
def machine_without_native_runtime(monkeypatch):
    """Start from a clean environment and make any use of the native CLI path fail loudly."""
    def native_path(*args, **kwargs):
        raise AssertionError("native inference path")
    monkeypatch.delenv(inference.HOSTED_GATEWAY_ENV, raising=False)
    monkeypatch.setattr(inference, "_hosted_runtime_env_file", lambda: None)
    monkeypatch.setattr(inference, "resolve_codex_executable", native_path)
    monkeypatch.setattr(inference, "check_subscription", native_path)
    monkeypatch.setattr(inference.subprocess, "Popen", native_path)


@pytest.fixture
def enrolled(monkeypatch):
    monkeypatch.setenv(inference.HOSTED_GATEWAY_ENV, inference.HOSTED_GATEWAY_MODE)


def test_enrolled_machine_sends_only_the_job_identity_and_returns_the_gateway_reply(enrolled):
    control = ControlPlane(json={"model": "synthetic-model", "usage": {"prompt_tokens": 5, "total_tokens": 7},
        "message": {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "list_projects", "arguments": "{}"}}]}})

    result = json.loads(inference.execute(job(), machine(control)))

    [request] = control.requests
    assert request.method == "POST"
    assert str(request.url) == CONTROL_PLANE + "/api/worker/jobs/job_synthetic/assistant-gateway"
    assert request.headers["authorization"] == "Bearer " + TOKEN
    assert json.loads(request.content) == {"worker_id": "cloud-synthetic", "attempt": "2026-12-20T08:00:00.250000Z"}
    assert PROMPT.encode() not in request.content
    assert result == {
        "message": {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "list_projects", "arguments": "{}"}}]},
        "source": {"kind": "hosted_gateway", "backend": "codex", "worker_id": "cloud-synthetic",
            "model": "synthetic-model", "cost": None},
        "usage": {"prompt_tokens": 5, "total_tokens": 7},
    }


def test_private_connection_uses_the_internal_route(enrolled):
    control = ControlPlane()
    result = json.loads(inference.execute(job(), machine(control, base_url="http://127.0.0.1:43080", mode="private")))
    assert control.requests[0].url.path == "/api/internal/jobs/job_synthetic/assistant-gateway"
    assert result["message"] == {"role": "assistant", "content": "已完成", "tool_calls": []}


def test_worker_without_the_flag_keeps_native_inference_and_never_calls_the_gateway():
    control = ControlPlane()
    with pytest.raises(AssertionError, match="native inference path"):
        inference.execute(job(), machine(control))
    assert control.requests == []


def test_flag_is_read_from_the_boot_file_until_the_service_environment_exists(monkeypatch, tmp_path):
    boot_file = tmp_path / "runtime.env"
    monkeypatch.setattr(inference, "_hosted_runtime_env_file", lambda: boot_file)
    assert inference.hosted_gateway_enabled() is False

    boot_file.write_text(f"OTHER_SETTING=1\n{inference.HOSTED_GATEWAY_ENV}={inference.HOSTED_GATEWAY_MODE}\n", encoding="utf-8")
    assert inference.hosted_gateway_enabled() is True
    control = ControlPlane()
    assert json.loads(inference.execute(job(), machine(control)))["source"]["kind"] == "hosted_gateway"

    monkeypatch.setenv(inference.HOSTED_GATEWAY_ENV, "")
    assert inference.hosted_gateway_enabled() is False
    boot_file.write_text(f"{inference.HOSTED_GATEWAY_ENV}=another-mode\n", encoding="utf-8")
    monkeypatch.delenv(inference.HOSTED_GATEWAY_ENV)
    assert inference.hosted_gateway_enabled() is False


@pytest.mark.parametrize("platform,expected", [("linux", Path(inference.HOSTED_RUNTIME_ENV_PATH)), ("win32", None), ("darwin", None)])
def test_boot_file_is_only_consulted_on_linux(monkeypatch, platform, expected):
    monkeypatch.setattr(inference.sys, "platform", platform)
    assert boot_file_for_platform() == expected


@pytest.mark.parametrize("status,reply,prefix", [
    (404, {"json": {"detail": {"code": "JOB_NOT_FOUND"}}}, "ASSISTANT_CANCELLED"),
    (409, {"json": {"detail": {"code": "HOSTED_GATEWAY_REPLAYED"}}}, "ASSISTANT_CANCELLED"),
    (403, {"json": {"detail": {"code": "HOSTED_GATEWAY_FORBIDDEN"}}}, "ASSISTANT_CANCELLED"),
    (429, {"json": {"detail": {"code": "HOSTED_GATEWAY_BUDGET_EXHAUSTED"}}}, "ASSISTANT_QUOTA_EXHAUSTED"),
    (503, {"json": {"detail": {"code": "HOSTED_GATEWAY_UNAVAILABLE"}}}, "ASSISTANT_GATEWAY_UNAVAILABLE"),
    (502, {"json": {"detail": {"code": "HOSTED_GATEWAY_PROVIDER_FAILED", "message": "internal-detail"}}}, "ASSISTANT_GATEWAY_UNAVAILABLE"),
    (404, {"json": {"detail": "Not Found"}}, "ASSISTANT_GATEWAY_UNAVAILABLE"),
    (403, {"text": "<html>internal-detail</html>"}, "ASSISTANT_GATEWAY_UNAVAILABLE"),
    (200, {"text": "internal-detail"}, "ASSISTANT_GATEWAY_UNAVAILABLE"),
    (200, {"json": {"message": {"role": "assistant", "content": 7}}}, "ASSISTANT_GATEWAY_UNAVAILABLE"),
    (200, {"json": {"message": {"role": "assistant", "content": "", "tool_calls": [{}] * 5}}}, "ASSISTANT_GATEWAY_UNAVAILABLE"),
])
def test_refused_or_broken_round_fails_without_falling_back_or_leaking_detail(enrolled, status, reply, prefix):
    control = ControlPlane(status, **reply)
    with pytest.raises(RuntimeError) as failure:
        inference.execute(job(), machine(control))
    assert str(failure.value).startswith(prefix + ": ")
    assert "internal-detail" not in str(failure.value)
    assert len(control.requests) == 1


def test_unreachable_control_plane_fails_the_round(enrolled):
    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("synthetic outage", request=request)
    with pytest.raises(RuntimeError, match="^ASSISTANT_GATEWAY_UNAVAILABLE: "):
        inference.execute(job(), machine(unreachable))


@pytest.mark.parametrize("changes", [{"base_url": "http://agenthub.example.test"}, {"token": ""}])
def test_gateway_requires_an_authenticated_https_control_plane(enrolled, changes):
    control = ControlPlane()
    with pytest.raises(RuntimeError, match="^ASSISTANT_GATEWAY_UNAVAILABLE: "):
        inference.execute(job(), machine(control, **changes))
    assert control.requests == []


def test_client_without_a_control_plane_connection_fails_closed(enrolled):
    with pytest.raises(RuntimeError, match="^ASSISTANT_GATEWAY_UNAVAILABLE: "):
        inference.execute(job(), SimpleNamespace(assistant_lease=lambda *args: True))
