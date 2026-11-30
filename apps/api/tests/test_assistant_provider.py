import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from app import assistant_provider as provider


def settings():
    return SimpleNamespace(voice_agent_provider="agenthub", voice_agent_api_key="synthetic-test-key",
        openai_api_key="", voice_agent_model="configured-model", voice_agent_base_url="https://example.invalid/v1/",
        voice_agent_timeout_seconds=30)


def transport(monkeypatch, respond):
    original = httpx.AsyncClient
    monkeypatch.setattr(provider.httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs))


def test_provider_sends_standard_tool_protocol_and_reuses_config(monkeypatch):
    seen = []
    def respond(request):
        payload = json.loads(request.content)
        seen.append(payload)
        assert str(request.url) == "https://example.invalid/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer synthetic-test-key"
        assert payload["model"] == "configured-model"
        assert "response_format" not in payload
        assert {tool['function']['name'] for tool in payload['tools']} == {
            'read_remote_file', 'apply_remote_patch',
            'find_sessions', 'list_projects', 'list_workers', 'read_session', 'send_session_input',
            'read_dispatch', 'create_project_work', 'list_objective_work', 'read_project_work'}
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": None,
            "tool_calls": [{"id": "query-1", "type": "function", "function": {"name": "find_sessions", "arguments": '{"query":"Website"}'}}]}}]})
    transport(monkeypatch, respond)
    result = asyncio.run(provider.complete(settings(), [{"role": "user", "content": "Find website task"}]))
    assert result["tool_calls"][0]["function"]["name"] == "find_sessions"
    assert seen


@pytest.mark.parametrize("message", [{"content": "", "tool_calls": [{"id": "x", "function": {"name": "run_shell", "arguments": "{}"}}]},
    {"content": "", "tool_calls": [{"id": "x", "function": {"name": "find_sessions", "arguments": "[]"}}]},
    {"content": "", "tool_calls": []}, {"content": ["unexpected"]}])
def test_provider_rejects_unknown_or_malformed_responses(monkeypatch, message):
    transport(monkeypatch, lambda request: httpx.Response(200, json={"choices": [{"message": message}]}))
    with pytest.raises(provider.AssistantProviderError):
        asyncio.run(provider.complete(settings(), []))
