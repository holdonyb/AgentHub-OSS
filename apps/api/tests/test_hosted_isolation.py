from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from conftest import auth_headers, bootstrap_owner
from test_hosted_identity import PASSWORD, WORKER, hosted, hosted_app, register  # noqa: F401


def two_tenants(client: TestClient, mailer) -> tuple[dict[str, Any], TestClient, dict[str, Any]]:
    ada = register(client, mailer, "ada@example.com")
    guest = TestClient(client.app)
    grace = register(guest, mailer, "grace@example.com")
    return ada, guest, grace


def enroll_worker(client: TestClient, auth: dict[str, Any], worker_id: str) -> None:
    enrollment = client.post("/api/worker-enrollments", headers=auth_headers(auth), json={"label": worker_id})
    assert enrollment.status_code == 200, enrollment.text
    enrolled = client.post("/api/worker/enroll", json={
        "enrollment_token": enrollment.json()["enrollment_token"], "worker_id": worker_id,
        "machine_name": worker_id, "os": "linux", "reachable_backends": ["codex"],
        "workspace_roots": ["/srv/work"], "capabilities": {}, "connection_mode": "public_relay",
    })
    assert enrolled.status_code == 200, enrolled.text


def test_tenants_cannot_select_or_discover_each_others_spaces(hosted) -> None:
    client, mailer = hosted
    ada, guest, grace = two_tenants(client, mailer)
    ada_space = ada["space"]["space_id"]

    assert [item["space_id"] for item in guest.get("/api/spaces").json()["items"]] == [grace["space"]["space_id"]]
    selected = guest.get("/api/auth/me", headers={"X-AgentHub-Space": ada_space})
    assert selected.status_code == 403
    assert selected.json()["detail"]["code"] == "SPACE_FORBIDDEN"
    activated = guest.post(f"/api/spaces/{ada_space}/activate", headers=auth_headers(grace))
    assert activated.status_code == 404
    assert guest.get("/api/auth/me").json()["space"]["space_id"] == grace["space"]["space_id"]


def test_workers_and_jobs_stay_inside_their_tenant(hosted) -> None:
    client, mailer = hosted
    ada, guest, grace = two_tenants(client, mailer)
    enroll_worker(client, ada, "ada-machine")

    listed = client.get("/api/workers", headers=auth_headers(ada)).json()["items"]
    assert [worker["worker_id"] for worker in listed] == ["ada-machine"]
    assert guest.get("/api/workers", headers=auth_headers(grace)).json() == {"items": []}
    assert guest.get("/api/workers", headers={"X-AgentHub-Space": ada["space"]["space_id"]}).status_code == 403

    job = guest.post(
        "/api/jobs", headers=auth_headers(grace), json={"kind": "health_check", "worker_id": "ada-machine"})
    assert job.status_code in {403, 404}
    forged = guest.post(
        "/api/jobs",
        headers={**auth_headers(grace), "X-AgentHub-Space": ada["space"]["space_id"]},
        json={"kind": "health_check", "worker_id": "ada-machine"},
    )
    assert forged.status_code == 403

    from app.models import Job

    with client.app.state.SessionLocal() as db:
        assert db.query(Job).count() == 0


def test_conversations_tokens_and_audit_rows_are_private_to_a_tenant(hosted) -> None:
    client, mailer = hosted
    ada, guest, grace = two_tenants(client, mailer)

    thread = client.post("/api/assistant/threads", headers=auth_headers(ada), json={})
    assert thread.status_code == 200, thread.text
    thread_id = thread.json()["thread_id"]
    assert guest.get(f"/api/assistant/threads/{thread_id}", headers=auth_headers(grace)).status_code == 404
    assert guest.get("/api/assistant/threads", headers=auth_headers(grace)).json()["threads"] == []

    token = client.post("/api/tokens", headers=auth_headers(ada), json={"name": "cli"})
    assert token.status_code == 200, token.text
    bearer = {"Authorization": f"Bearer {token.json()['token']}"}
    anonymous = TestClient(client.app)
    assert anonymous.get("/api/auth/me", headers=bearer).json()["space"]["space_id"] == ada["space"]["space_id"]
    crossed = anonymous.get("/api/auth/me", headers={**bearer, "X-AgentHub-Space": grace["space"]["space_id"]})
    assert crossed.status_code == 403
    assert guest.get("/api/tokens", headers=auth_headers(grace)).json() == {"items": []}

    events = guest.get("/api/events", headers=auth_headers(grace))
    assert events.status_code == 200, events.text
    assert events.json()["items"]
    assert all(item["space_id"] == grace["space"]["space_id"] for item in events.json()["items"])
    assert all(item["actor_id"] == grace["user"]["id"] for item in events.json()["items"])
    assert ada["user"]["id"] not in events.text


def test_anonymous_audit_rows_never_land_in_a_tenant_space(hosted) -> None:
    client, mailer = hosted
    ada = register(client, mailer, "ada@example.com")
    failed = TestClient(client.app).post(
        "/api/auth/login", json={"email": "grace@example.com", "password": "not-the-right-password"})
    assert failed.status_code == 401

    from app.core.database import init_database
    from app.models import Event

    init_database(client.app.state.db_engine)
    with client.app.state.SessionLocal() as db:
        failures = db.query(Event).filter(Event.event_type == "auth.login_failed").all()
        assert [row.space_id for row in failures] == ["spc_default"]
        foreign = db.query(Event).filter(
            Event.space_id == ada["space"]["space_id"], Event.actor_id != ada["user"]["id"])
        assert foreign.count() == 0

    listed = client.get("/api/events", headers=auth_headers(ada))
    assert listed.status_code == 200, listed.text
    assert "grace@example.com" not in listed.text
    assert "auth.login_failed" not in listed.text


def test_space_owner_has_no_authority_outside_the_space(tmp_path: Path) -> None:
    with hosted_app(tmp_path, worker_registration_token="worker-register-test-token") as (client, mailer):
        operator = bootstrap_owner(client, "operator@example.com")
        tenant = TestClient(client.app)
        ada = register(tenant, mailer, "ada@example.com")
        assert (ada["space"]["role"], ada["user"]["role"]) == ("owner", "viewer")
        operator_space = {**auth_headers(ada), "X-AgentHub-Space": operator["space"]["space_id"]}

        assert tenant.post("/api/workers/register", json=WORKER).status_code == 403
        takeover = tenant.post("/api/auth/bootstrap", json={
            "bootstrap_token": "bootstrap-test-token", "email": "ada@example.com", "password": PASSWORD})
        assert takeover.status_code == 409
        assert tenant.get("/api/workers", headers=operator_space).status_code == 403
        assert tenant.get("/api/secrets", headers=operator_space).status_code == 403
        assert tenant.get("/api/events", headers=operator_space).status_code == 403
        invite = tenant.post(
            "/api/invites", headers=operator_space, json={"email": "grace@example.com", "role": "owner"})
        assert invite.status_code == 403

        registered = client.post(
            "/api/workers/register", headers={"Authorization": "Bearer worker-register-test-token"}, json=WORKER)
        assert registered.status_code == 200, registered.text
        assert registered.json()["worker"]["space_id"] == operator["space"]["space_id"]
        assert tenant.get("/api/workers", headers=auth_headers(ada)).json() == {"items": []}

        from app.models import SpaceMembership, User

        with client.app.state.SessionLocal() as db:
            assert db.get(User, ada["user"]["id"]).role == "viewer"
            memberships = db.query(SpaceMembership).filter(SpaceMembership.user_id == ada["user"]["id"]).all()
            assert [(row.space_id, row.role) for row in memberships] == [(ada["space"]["space_id"], "owner")]


def test_hosted_mode_rate_limits_space_and_invitation_creation(tmp_path: Path) -> None:
    limits = {"rate_limit_enabled": True, "mutation_rate_limit_count": 2, "mutation_rate_limit_window_seconds": 60}
    with hosted_app(tmp_path, **limits) as (client, mailer):
        ada = register(client, mailer, "ada@example.com")
        for name in ("One", "Two"):
            created = client.post("/api/spaces", headers=auth_headers(ada), json={"name": name, "mode": "team"})
            assert created.status_code == 200, created.text
        assert client.post(
            "/api/spaces", headers=auth_headers(ada), json={"name": "Three", "mode": "team"}).status_code == 429
        for index in range(2):
            invite = client.post(
                "/api/invites", headers=auth_headers(ada),
                json={"email": f"guest{index}@example.com", "role": "viewer"})
            assert invite.status_code == 200, invite.text
        assert client.post(
            "/api/invites", headers=auth_headers(ada),
            json={"email": "guest2@example.com", "role": "viewer"}).status_code == 429
