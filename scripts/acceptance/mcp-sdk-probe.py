"""Independent official MCP SDK probe over real HTTP, controlled by stdin only.

stdin JSON: {"url": "https://host/mcp", "access_token": "...",
"expected_project_ids": ["..."], "expect": "authorized" | "revoked",
"deny_submit_project_id": "..." (optional, authorized mode only)}.

The parent must send JSON through subprocess input, never argv or a file. This
script emits only fixed check names, counts and protocol/version metadata. It
does not print URLs, tokens, project contents, SDK exception text or tracebacks.
Run with the integration Python environment. This is MCP protocol acceptance,
not an assertion that a ChatGPT product connection has been configured.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from importlib.metadata import version
import ipaddress
import json
import logging
from pathlib import Path
import site
import sys
from urllib.parse import urlsplit
import uuid
import warnings


ROOT = Path(__file__).resolve().parents[2]
MAX_INPUT = 65536
EXPECTED_TOOLS = {
    "agenthub_list_projects", "agenthub_submit_task", "agenthub_get_operation",
}


class ProbeFailure(Exception):
    """Only fixed, non-sensitive codes are allowed in these exceptions."""


def require(condition, code):
    if not condition:
        raise ProbeFailure(code)


def read_input():
    require(len(sys.argv) == 1, "STDIN_ONLY")
    raw = sys.stdin.buffer.read(MAX_INPUT + 1)
    require(len(raw) <= MAX_INPUT, "INPUT_TOO_LARGE")
    try:
        request = json.loads(raw)
    except (ValueError, UnicodeError):
        raise ProbeFailure("INVALID_INPUT") from None
    require(isinstance(request, dict), "INVALID_INPUT")
    require(set(request) <= {"url", "access_token", "expected_project_ids", "expect", "deny_submit_project_id"}, "INVALID_INPUT")
    url = request.get("url")
    token = request.get("access_token")
    require(isinstance(url, str) and len(url) <= 2048, "INVALID_ENDPOINT")
    require(isinstance(token, str) and 1 <= len(token) <= 4096
            and all(33 <= ord(character) <= 126 for character in token), "INVALID_TOKEN_INPUT")
    try:
        endpoint = urlsplit(url)
        _ = endpoint.port
        loopback = endpoint.hostname == "localhost" or ipaddress.ip_address(endpoint.hostname or "").is_loopback
    except ValueError:
        # Ordinary DNS hosts are valid for HTTPS; malformed ports remain invalid.
        try:
            endpoint = urlsplit(url)
            _ = endpoint.port
            loopback = False
        except ValueError:
            raise ProbeFailure("INVALID_ENDPOINT") from None
    require(endpoint.hostname and not endpoint.username and not endpoint.password
            and endpoint.path == "/mcp" and not endpoint.query and not endpoint.fragment
            and (endpoint.scheme == "https" or endpoint.scheme == "http" and loopback), "INVALID_ENDPOINT")
    expected = request.get("expected_project_ids", [])
    require(isinstance(expected, list) and len(expected) <= 50
            and all(isinstance(item, str) and 1 <= len(item) <= 64 for item in expected), "INVALID_EXPECTATIONS")
    require(len(set(expected)) == len(expected), "INVALID_EXPECTATIONS")
    mode = request.get("expect", "authorized")
    require(mode in ("authorized", "revoked"), "INVALID_EXPECTATIONS")
    deny_project = request.get("deny_submit_project_id")
    require(deny_project is None or mode == "authorized" and deny_project in expected, "INVALID_EXPECTATIONS")
    return request | {"expected_project_ids": expected, "expect": mode}


async def probe(request):
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    sdk_version = version("mcp")
    require(sdk_version == "1.30.0", "SDK_VERSION_MISMATCH")
    rejected_requests = 0
    phase = "initialize"

    async def observe_response(response):
        nonlocal rejected_requests
        # A real HTTP authentication rejection, not a timeout or connection error.
        if response.status_code == 401 and response.headers.get("www-authenticate", "").lower().startswith("bearer "):
            rejected_requests += 1

    try:
        async with asyncio.timeout(45):
            async with httpx.AsyncClient(
                headers={"Authorization": "Bearer " + request["access_token"]},
                timeout=httpx.Timeout(15, read=20), follow_redirects=False, trust_env=False,
                event_hooks={"response": [observe_response]},
            ) as http:
                async with streamable_http_client(request["url"], http_client=http, terminate_on_close=False) as (read, write, _):
                    async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=20)) as session:
                        initialized = await session.initialize()
                        require(request["expect"] != "revoked", "REVOKED_TOKEN_ACCEPTED")
                        phase = "list_tools"
                        tools = await session.list_tools()
                        require({tool.name for tool in tools.tools} == EXPECTED_TOOLS, "TOOL_SET_MISMATCH")
                        phase = "list_projects"
                        projects_result = await session.call_tool("agenthub_list_projects", {})
                        require(not projects_result.isError and isinstance(projects_result.structuredContent, dict), "PROJECT_TOOL_FAILED")
                        projects = projects_result.structuredContent.get("projects")
                        require(isinstance(projects, list) and all(isinstance(item, dict) for item in projects), "PROJECT_RESULT_INVALID")
                        ids = [item.get("project_id") for item in projects]
                        require(all(isinstance(item, str) for item in ids) and len(set(ids)) == len(ids)
                                and set(ids) == set(request["expected_project_ids"]), "PROJECT_SCOPE_MISMATCH")
                        denied = False
                        if request.get("deny_submit_project_id"):
                            project = next(item for item in projects if item["project_id"] == request["deny_submit_project_id"])
                            require(isinstance(project.get("actions"), list) and "task:submit_read" not in project["actions"], "SUBMIT_PERMISSION_UNEXPECTED")
                            phase = "deny_submit"
                            response = await session.call_tool("agenthub_submit_task", {
                                "project_id": project["project_id"], "request_key": "sdk-denied-" + uuid.uuid4().hex,
                                "title": "Synthetic denied SDK delegation", "brief": "This read-only connection must not create a task.",
                                "success_criteria": ["The server rejects task submission without the selected permission."],
                                "authority_preset": "read_only",
                            })
                            codes = [item.text for item in response.content if getattr(item, "type", None) == "text"]
                            require(response.isError and codes == ["EXTERNAL_PROJECT_ACCESS_DENIED"], "SUBMIT_NOT_PERMISSION_DENIED")
                            denied = True
                        return {"schema": "agenthub.mcp-sdk-probe.v1", "status": "passed", "mode": "authorized",
                                "sdk_version": sdk_version, "protocol_version": initialized.protocolVersion,
                                "checks": {"initialize": True, "list_tools": True, "call_list_projects": True,
                                           "exact_project_scope": True, "project_count": len(projects),
                                           "submit_without_consent_denied": denied}}
    except Exception:
        # SDK task groups wrap transport exceptions. Require the observed real
        # 401 challenge; never treat a generic SDK/network failure as revocation.
        if request["expect"] == "revoked" and rejected_requests > 0 and phase == "initialize":
            return {"schema": "agenthub.mcp-sdk-probe.v1", "status": "passed", "mode": "revoked",
                    "sdk_version": sdk_version, "checks": {"sdk_initialize_rejected": True,
                    "http_status": 401, "bearer_challenge": True, "tool_execution_reached": False}}
        raise


def main():
    logging.disable(logging.CRITICAL)
    warnings.filterwarnings("ignore")
    try:
        request = read_input()
        if (ROOT / ".deps").is_dir():
            site.addsitedir(str(ROOT / ".deps"))
        result = asyncio.run(probe(request))
    except ProbeFailure as error:
        result = {"schema": "agenthub.mcp-sdk-probe.v1", "status": "failed", "code": str(error)}
    except Exception:
        # Never serialize SDK errors: they may embed headers, URLs or payloads.
        result = {"schema": "agenthub.mcp-sdk-probe.v1", "status": "failed", "code": "SDK_PROBE_FAILED"}
    print(json.dumps(result, ensure_ascii=True), flush=True)
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
