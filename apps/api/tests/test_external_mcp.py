from __future__ import annotations

import base64
from datetime import timedelta
import hashlib
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import anyio
from fastapi import HTTPException
from fastapi.testclient import TestClient
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import pytest

from app.core.config import Settings
from app.core.resource_access import revalidate_job_authorization
from app.core.security import hash_token
from app.core.work_dispatch import run_work_dispatch_tick
from app.external import oauth, service
from app.external.models import (
    ExternalAuthorizationRequest, ExternalClient, ExternalGrant, ExternalOperation, ExternalRefreshToken,
    ExternalTokenFamily,
)
from app.external.schemas import GetOperationInput, SubmitTaskInput
from app.factory import create_app
from app.models import (
    AgentProfile, Job, ProjectGrant, ResourceAccessDelegation, SessionToken, SpaceMembership,
    WorkRunControl, WorkTaskHead, Worker, WorkspaceBinding, utcnow,
)
from app.orchestration_service import OrchestrationServiceError, WorkStepLeaseService
from app.routers.internal import claim_job, complete_job
from app.schemas import ClaimJobIn, CompleteJobIn
from starlette.responses import Response
from test_work_execution_delivery import _actor, _request
from test_work_step_leases import lease_session_factory  # noqa: F401


RESOURCE = "http://localhost/mcp"
VERIFIER = "a" * 43
HEADERS = {"X-AgentHub-Space": "spc-lease", "X-CSRF-Token": "external-csrf"}
CLIENT_BODY = {"request_key": "client-create-once-1", "name": "Review connector", "redirect_uris": ["http://127.0.0.1:8765/callback"],
               "allowed_actions": ["project:read", "task:submit_read", "task:read"]}


@pytest.fixture
def external_app(lease_session_factory):
    with lease_session_factory() as db:
        db.add(SessionToken(id="st-external", user_id="usr-owner", token_hash=hash_token("external-session"), csrf_hash=hash_token("external-csrf")))
        worker = db.query(Worker).one()
        worker.last_heartbeat_at = utcnow()
        worker.capabilities_json = json.dumps({key: True for key in (
            "work_execution_workspace_controls_v1", "work_execution_cancellation_v1", "work_execution_lease_watchdog_v1",
            "work_execution_process_containment_v1",
        )})
        db.get(AgentProfile, "apf-space-codex").allowed_roles_json = '["reviewer"]'
        db.commit()
    settings = Settings(_env_file=None, database_url=str(lease_session_factory.kw["bind"].url),
        bootstrap_token="unused-bootstrap", cookie_secure=False, rate_limit_enabled=False,
        external_mcp_enabled=True, external_public_base_url="http://localhost",
        work_graph_v2_api_enabled=True, work_graph_v2_canonical_writes_enabled=True,
        orchestration_v1_api_enabled=True, orchestration_v1_writes_enabled=True)
    app = create_app(settings)
    try:
        yield app
    finally:
        app.state.db_engine.dispose()


@pytest.fixture
def external_client(external_app):
    with TestClient(external_app, base_url="http://localhost") as client:
        client.cookies.set("agenthub_session", "external-session")
        client.cookies.set("agenthub_csrf", "external-csrf")
        yield client


def register(client, **overrides):
    response = client.post("/api/external/clients", headers=HEADERS, json={**CLIENT_BODY, **overrides})
    assert response.status_code == 200, response.text
    return response.json()["client_id"]


def authorize(client, client_id, *, actions=None):
    challenge = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
    params = {"client_id": client_id, "redirect_uri": CLIENT_BODY["redirect_uris"][0], "response_type": "code",
              "resource": RESOURCE, "state": "opaque-client-state", "scope": "agenthub:connect offline_access",
              "code_challenge_method": "S256", "code_challenge": challenge}
    response = client.get("/oauth/authorize", params=params, headers=HEADERS)
    assert response.status_code == 200, response.text
    assert "type=\"checkbox\"" in response.text and " checked" not in response.text
    with client.app.state.SessionLocal() as db:
        row = db.query(ExternalAuthorizationRequest).filter_by(client_id=client_id).order_by(ExternalAuthorizationRequest.expires_at.desc()).first()
        request_id = row.request_id
    consent = client.post("/oauth/consent", headers=HEADERS, json={"request_id": request_id, "allow": True,
        "projects": {"wpr-lease": actions or CLIENT_BODY["allowed_actions"]}})
    assert consent.status_code == 200, consent.text
    query = parse_qs(urlsplit(consent.json()["redirect_uri"]).query)
    assert query["state"] == [params["state"]]
    return query["code"][0]


def exchange(client, client_id, code, **overrides):
    return client.post("/oauth/token", data={"client_id": client_id, "grant_type": "authorization_code", "code": code,
        "code_verifier": VERIFIER, "redirect_uri": CLIENT_BODY["redirect_uris"][0], "resource": RESOURCE, **overrides})


def connection(client, **client_overrides):
    client_id = register(client, **client_overrides)
    code = authorize(client, client_id)
    response = exchange(client, client_id, code)
    assert response.status_code == 200, response.text
    return client_id, response.json()


def submit(db, access_token, *, key="external-review-request-1"):
    principal = oauth.authenticate(db, access_token, RESOURCE)
    result = service.submit_task(db, principal, SubmitTaskInput(project_id="wpr-lease", request_key=key,
        title="Read-only review", brief="Inspect the existing project and report findings; do not edit files.",
        success_criteria=["Give a report supported by the project files"]))
    db.commit()
    return result


def test_oauth_metadata_and_explicit_consent_code_once(external_client):
    client = external_client
    assert client.get("/.well-known/oauth-protected-resource").json()["resource"] == RESOURCE
    metadata = client.get("/.well-known/oauth-authorization-server").json()
    assert metadata["code_challenge_methods_supported"] == ["S256"]
    assert "registration_endpoint" not in metadata
    client_id = register(client)
    code = authorize(client, client_id)
    assert exchange(client, client_id, code, code_verifier="b" * 43).status_code == 400
    assert exchange(client, client_id, code, resource="https://another.example/mcp").status_code == 400
    response = exchange(client, client_id, code)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert exchange(client, client_id, code).status_code == 400
    with client.app.state.SessionLocal() as db:
        assert db.query(ExternalGrant).count() == 1
        assert db.query(ExternalRefreshToken).one().token_hash != response.json()["refresh_token"]
        assert db.query(Job).count() == 0  # Consent itself never runs a task.


def test_client_registration_exact_replay_conflict_and_revoke(external_client):
    client = external_client
    client_id = register(client)
    assert register(client) == client_id
    response = client.post("/api/external/clients", headers=HEADERS, json={**CLIENT_BODY, "name": "Changed"})
    assert response.status_code == 409
    assert client.post(f"/api/external/clients/{client_id}/revoke", headers=HEADERS).status_code == 200
    response = client.post("/api/external/clients", headers=HEADERS, json=CLIENT_BODY)
    assert response.json()["revoked"] is True


def test_login_resume_and_consent_csrf_are_required(external_client):
    client = external_client
    client_id = register(client)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
    params = {"client_id": client_id, "redirect_uri": CLIENT_BODY["redirect_uris"][0], "response_type": "code",
        "resource": RESOURCE, "state": "state", "scope": "agenthub:connect", "code_challenge_method": "S256", "code_challenge": challenge}
    client.get("/oauth/authorize", params=params)
    with client.app.state.SessionLocal() as db:
        request_id = db.query(ExternalAuthorizationRequest).one().request_id
    assert client.post("/oauth/consent", json={"request_id": request_id, "allow": True, "projects": {"wpr-lease": ["project:read"]}}).status_code == 403
    client.cookies.clear()
    response = client.get("/oauth/authorize", params=params, follow_redirects=False)
    assert response.status_code == 303
    assert parse_qs(urlsplit(response.headers["location"]).query)["oauth_authorize"][0].startswith("/oauth/authorize?")


def test_refresh_rotation_reuse_revokes_new_access(external_client):
    client = external_client
    client_id, tokens = connection(client)
    body = {"client_id": client_id, "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "resource": RESOURCE}
    rotated = client.post("/oauth/token", data=body)
    assert rotated.status_code == 200, rotated.text
    assert rotated.json()["refresh_token"] != tokens["refresh_token"]
    assert client.post("/oauth/token", data=body).status_code == 400
    with client.app.state.SessionLocal() as db:
        with pytest.raises(oauth.OAuthError):
            oauth.authenticate(db, rotated.json()["access_token"], RESOURCE)


def test_submit_is_atomic_bounded_real_work_and_idempotent(external_client):
    client = external_client
    _, tokens = connection(client)
    with client.app.state.SessionLocal() as db:
        result = submit(db, tokens["access_token"])
        assert submit(db, tokens["access_token"])["operation_id"] == result["operation_id"]
        assert db.query(ExternalOperation).count() == db.query(Job).count() == 1
        job = db.query(Job).one()
        assert job.status == "queued"
        assert json.loads(job.payload_json)["controls"]["sandbox_mode"] == "read-only"
        control = db.query(WorkRunControl).one()
        assert control.max_attempts == 1 and control.max_cost_units == 1000
        delegated = db.query(ResourceAccessDelegation).filter_by(resource_type="job", resource_id=job.job_id).one()
        assert json.loads(delegated.context_json)["external"]["operation_id"] == result["operation_id"]


@pytest.mark.parametrize("running", [False, True])
@pytest.mark.parametrize("fence", ["grant", "client", "family", "binding", "membership", "project_grant"])
def test_oauth_revoke_fences_claim_results_and_existing_lease(external_client, fence, running):
    client = external_client
    _, tokens = connection(client)
    with client.app.state.SessionLocal() as db:
        result = submit(db, tokens["access_token"])
        job = db.query(Job).one()
        if running:
            claimed = claim_job(ClaimJobIn(worker_id="worker-a"), Response(), request=_request(), db=db, actor=_actor(db))
            assert claimed["job"]["job_id"] == job.job_id
        if fence == "grant": db.query(ExternalGrant).one().revoked_at = utcnow()
        elif fence == "client": db.query(ExternalClient).one().revoked_at = utcnow()
        elif fence == "family": db.query(ExternalTokenFamily).one().revoked_at = utcnow()
        elif fence == "binding": db.query(WorkspaceBinding).one().version += 1
        elif fence == "membership": db.query(SpaceMembership).filter_by(user_id="usr-owner").delete()
        elif fence == "project_grant": db.query(ProjectGrant).one().version += 1
        db.commit()
        with pytest.raises(HTTPException): revalidate_job_authorization(db, job)
        with pytest.raises((HTTPException, oauth.OAuthError)):
            principal = oauth.authenticate(db, tokens["access_token"], RESOURCE)
            service.get_operation(db, principal, GetOperationInput(operation_id=result["operation_id"]))
        if running:
            leases = WorkStepLeaseService(db)
            assert leases.renew_active_job_leases(space_id="spc-lease", worker_id="worker-a", active_job_ids=[job.job_id]) == 0
            assert leases.cancelled_active_work_job_ids(space_id="spc-lease", worker_id="worker-a", active_job_ids=[job.job_id]) == [job.job_id]
            with pytest.raises(HTTPException):
                complete_job(job.job_id, CompleteJobIn(worker_id="worker-a", result_text="Late report"), request=_request(), db=db, actor=_actor(db))
            db.rollback()
        else:
            response = Response()
            assert claim_job(ClaimJobIn(worker_id="worker-a"), response, request=_request(), db=db, actor=_actor(db)) is None
            assert response.status_code == 204
    scheduler = SimpleNamespace(state=SimpleNamespace(SessionLocal=client.app.state.SessionLocal,
        settings=client.app.state.settings.model_copy(update={"orchestration_v1_scheduler_enabled": True})))
    assert run_work_dispatch_tick(scheduler) == 0


def test_failed_environment_rolls_back_whole_delegation(external_client):
    client = external_client
    _, tokens = connection(client)
    with client.app.state.SessionLocal() as db:
        # Binding remains consented, but no allowed reviewer can be assigned.
        db.get(AgentProfile, "apf-space-codex").status = "disabled"
        db.commit()
        before = db.query(WorkTaskHead).count()
        with pytest.raises(HTTPException, match="EXTERNAL_ENVIRONMENT_NOT_READY"):
            submit(db, tokens["access_token"])
        db.rollback()
        assert db.query(WorkTaskHead).count() == before
        assert db.query(ExternalOperation).count() == db.query(Job).count() == db.query(WorkRunControl).count() == 0


def test_operation_is_private_to_original_oauth_client(external_client):
    client = external_client
    _, first = connection(client)
    _, second = connection(client, request_key="client-create-another-1", name="Other connector")
    with client.app.state.SessionLocal() as db:
        result = submit(db, first["access_token"])
        principal = oauth.authenticate(db, second["access_token"], RESOURCE)
        with pytest.raises(HTTPException) as denied:
            service.get_operation(db, principal, GetOperationInput(operation_id=result["operation_id"]))
        assert denied.value.status_code == 404


def test_mcp_rejects_pat_unknown_origin_and_absolute_root(external_client):
    client = external_client
    _, tokens = connection(client)
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "agenthub_submit_task", "arguments": {
        "project_id": "wpr-lease", "request_key": "bad-root-1", "title": "Review", "brief": "Read", "success_criteria": ["Report"], "workspace_root": "/etc"}}}  # gitleaks:allow
    headers = {"Authorization": "Bearer " + tokens["access_token"], "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"}
    assert client.post("/mcp", headers={**headers, "Authorization": "Bearer ordinary-pat"}, json=body).status_code == 401
    assert client.post("/mcp", headers={**headers, "Origin": "https://attacker.example"}, json=body).status_code == 403
    response = client.post("/mcp", headers=headers, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["result"]["isError"] is True
    with client.app.state.SessionLocal() as db:
        assert db.query(Job).count() == 0


def test_official_sdk_client_initializes_lists_and_calls_tools(external_app):
    app = external_app
    # Obtain credentials through the real OAuth HTTP endpoints without starting
    # a second SDK lifespan; then run client/server on the same AnyIO loop.
    with TestClient(app, base_url="http://localhost") as setup:
        setup.cookies.set("agenthub_session", "external-session")
        _, tokens = connection(setup)
    # A StreamableHTTPSessionManager cannot be restarted, so use a fresh app.
    second_app = create_app(app.state.settings)
    async def exercise():
        async with second_app.router.lifespan_context(second_app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=second_app), base_url="http://localhost",
                headers={"Authorization": "Bearer " + tokens["access_token"]}) as http:
                async with streamable_http_client(RESOURCE, http_client=http) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        tools = await session.list_tools()
                        assert {tool.name for tool in tools.tools} == {"agenthub_list_projects", "agenthub_submit_task", "agenthub_get_operation"}
                        result = await session.call_tool("agenthub_list_projects", {})
                        assert not result.isError
                        assert result.structuredContent["projects"][0]["project_id"] == "wpr-lease"
    try:
        anyio.run(exercise)
    finally:
        second_app.state.db_engine.dispose()
