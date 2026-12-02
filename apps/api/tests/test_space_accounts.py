from fastapi.testclient import TestClient

from conftest import auth_headers, bootstrap_owner, create_worker, login

PASSWORD = "Correct Horse Battery Staple 42"


def create_space(client, auth, name="Team", mode="team"):
    response = client.post("/api/spaces", headers=auth_headers(auth), json={"name": name, "mode": mode})
    assert response.status_code == 200, response.text
    return response.json()["space"]


def invite(client, auth, email, role="operator"):
    response = client.post("/api/invites", headers=auth_headers(auth), json={"email": email, "role": role})
    assert response.status_code == 200, response.text
    return response.json()["invite_token"]


def accept(client, token, email, password=PASSWORD):
    return client.post("/api/invites/accept", json={"invite_token": token, "email": email, "password": password})


def test_multiple_spaces_login_and_explicit_selection(client):
    owner = bootstrap_owner(client)
    team = create_space(client, owner)
    signed_in = login(client)
    assert signed_in["space"]["space_id"] == owner["space"]["space_id"]
    spaces = client.get("/api/spaces").json()["items"]
    assert {s["space_id"] for s in spaces} == {team["space_id"], owner["space"]["space_id"]}
    selected = client.get("/api/auth/me", headers={"X-AgentHub-Space": team["space_id"]})
    assert selected.json()["space"] == team


def test_same_backend_different_spaces_route_only_their_own_workers(client):
    owner = bootstrap_owner(client)
    create_worker(client, "personal-machine")
    team = create_space(client, owner)
    team_headers = {**auth_headers(owner), "X-AgentHub-Space": team["space_id"]}
    enrollment = client.post("/api/worker-enrollments", headers=team_headers, json={"label": "Team machine"}).json()
    enrolled = client.post("/api/worker/enroll", json={
        "enrollment_token": enrollment["enrollment_token"], "worker_id": "team-machine",
        "machine_name": "Team", "os": "linux", "reachable_backends": ["codex"],
        "workspace_roots": ["/srv/team"], "capabilities": {}, "connection_mode": "public_relay",
    })
    assert enrolled.status_code == 200, enrolled.text
    assert [w["worker_id"] for w in client.get("/api/workers", headers=team_headers).json()["items"]] == ["team-machine"]
    assert [w["worker_id"] for w in client.get("/api/workers", headers=auth_headers(owner)).json()["items"]] == ["personal-machine"]
    denied = client.post("/api/workspaces/files/list", headers=team_headers,
                         json={"worker_id": "personal-machine", "workspace_root": "E:/work", "path": "."})
    assert denied.status_code == 404


def test_existing_account_joins_team_without_password_or_role_replacement(client):
    owner = bootstrap_owner(client)
    token = invite(client, owner, "member@example.com", "viewer")
    with TestClient(client.app) as member:
        initial = accept(member, token, "member@example.com").json()
        team = create_space(client, owner)
        team_auth = {**owner, "space": team}
        token2 = invite(client, team_auth, "member@example.com", "operator")
        wrong = accept(member, token2, "member@example.com", "incorrect-password")
        assert wrong.status_code == 401
        joined = accept(member, token2, "member@example.com")
        assert joined.status_code == 200, joined.text
        assert joined.json()["user"]["id"] == initial["user"]["id"]
        assert joined.json()["user"]["role"] == "viewer"
        assert joined.json()["space"]["space_id"] == team["space_id"]
        assert joined.json()["space"]["role"] == "operator"
        relogin = login(member, "member@example.com")
        # The integrated Work OS remembers the explicitly selected/joined Space.
        # Account role and the first Space's membership are still unchanged.
        assert relogin["user"]["role"] == "viewer"
        assert relogin["space"]["space_id"] == team["space_id"]
        assert relogin["space"]["role"] == "operator"
        team_headers = auth_headers(team_auth)
        enrollment = client.post("/api/worker-enrollments", headers=team_headers,
                                 json={"label": "Team machine"})
        assert enrollment.status_code == 200, enrollment.text
        enrolled = client.post("/api/worker/enroll", json={
            "enrollment_token": enrollment.json()["enrollment_token"], "worker_id": "team-machine",
            "machine_name": "Team", "os": "linux", "reachable_backends": ["codex"],
            "workspace_roots": ["/srv/team"], "capabilities": {}, "connection_mode": "public_relay",
        })
        assert enrolled.status_code == 200, enrolled.text
        job = {"kind": "health_check", "worker_id": "team-machine"}
        # The team role permits execution only after this machine is granted.
        ungranted = member.post("/api/jobs", headers=auth_headers(relogin), json=job)
        assert ungranted.status_code == 403
        grant = client.post("/api/resource-access/v1/workers/team-machine/grants", headers=team_headers,
                            json={"mutation_id": "grant-team-operator", "expected_version": 0,
                                  "user_id": initial["user"]["id"], "state": "active",
                                  "capabilities": ["worker.execute"]})
        assert grant.status_code == 200, grant.text
        allowed = member.post("/api/jobs", headers={**auth_headers(relogin), "X-AgentHub-Space": team["space_id"]},
                              json=job)
        assert allowed.status_code == 200, allowed.text
        denied = member.post("/api/jobs", headers={**auth_headers(relogin), "X-AgentHub-Space": initial["space"]["space_id"]}, json=job)
        assert denied.status_code == 403


def test_accept_existing_membership_does_not_promote_or_demote(client):
    owner = bootstrap_owner(client)
    token = invite(client, owner, "owner@example.com", "viewer")
    response = accept(client, token, "owner@example.com")
    assert response.status_code == 200
    assert response.json()["space"]["role"] == "owner"


def test_unknown_and_archived_spaces_fail_closed_even_for_auth_me(client):
    owner = bootstrap_owner(client)
    assert client.get("/api/auth/me", headers={"X-AgentHub-Space": "someone-elses-space"}).status_code == 403
    team = create_space(client, owner)
    from app.models import Space, utcnow
    with client.app.state.SessionLocal() as db:
        db.get(Space, team["space_id"]).archived_at = utcnow()
        db.commit()
    assert client.get("/api/auth/me", headers={"X-AgentHub-Space": team["space_id"]}).status_code == 403
    assert [s["space_id"] for s in client.get("/api/spaces").json()["items"]] == [owner["space"]["space_id"]]


def test_nonmember_cannot_discover_another_space_name(client):
    owner = bootstrap_owner(client)
    token = invite(client, owner, "member@example.com", "viewer")
    team = create_space(client, owner, "Private project name")
    with TestClient(client.app) as member:
        assert accept(member, token, "member@example.com").status_code == 200
        response = member.get("/api/auth/me", headers={"X-AgentHub-Space": team["space_id"]})
        assert response.status_code == 403
        assert "Private project name" not in response.text
        assert team["space_id"] not in member.get("/api/spaces").text


def test_space_bound_token_cannot_enumerate_or_create_other_spaces(client):
    owner = bootstrap_owner(client)
    team = create_space(client, owner)
    token = client.post("/api/tokens", headers=auth_headers(owner), json={"name": "personal"}).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    assert [s["space_id"] for s in client.get("/api/spaces", headers=headers).json()["items"]] == [owner["space"]["space_id"]]
    assert client.get("/api/spaces", headers={**headers, "X-AgentHub-Space": team["space_id"]}).status_code == 403
    assert client.post("/api/spaces", headers=headers, json={"name": "escape"}).status_code == 403


def test_admin_cannot_invite_owner(client):
    owner = bootstrap_owner(client)
    token = invite(client, owner, "admin@example.com", "admin")
    with TestClient(client.app) as admin:
        auth = accept(admin, token, "admin@example.com").json()
        response = admin.post("/api/invites", headers=auth_headers(auth), json={"email": "other@example.com", "role": "owner"})
        assert response.status_code == 403


def test_space_creation_requires_csrf_and_nonblank_name(client):
    owner = bootstrap_owner(client)
    assert client.post("/api/spaces", json={"name": "new"}).status_code == 403
    assert client.post("/api/spaces", headers=auth_headers(owner), json={"name": "   "}).status_code == 422


def test_invite_password_attempts_are_rate_limited(client):
    owner = bootstrap_owner(client)
    token = invite(client, owner, "owner@example.com")
    for _ in range(3):
        assert accept(client, token, "owner@example.com", "incorrect-password").status_code == 401
    assert accept(client, token, "owner@example.com", "incorrect-password").status_code == 429


def test_forged_forwarding_headers_do_not_bypass_password_rate_limits(client):
    client.app.state.settings.trusted_proxy_ips = []
    owner = bootstrap_owner(client)
    token = invite(client, owner, "owner@example.com")
    for attempt in range(4):
        response = client.post("/api/invites/accept", headers={"X-Forwarded-For": f"203.0.113.{attempt}"},
                               json={"invite_token": token, "email": "owner@example.com", "password": "incorrect-password"})
        assert response.status_code == (401 if attempt < 3 else 429)


def test_restart_preserves_team_isolation_and_membership_revocation(client):
    owner = bootstrap_owner(client)
    team = create_space(client, owner)
    token = invite(client, {**owner, "space": team}, "team-only@example.com")
    with TestClient(client.app) as member:
        auth = accept(member, token, "team-only@example.com").json()
        from app.core.database import init_database
        from app.models import SpaceMembership
        init_database(client.app.state.db_engine)
        listed = member.get("/api/spaces").json()["items"]
        assert [s["space_id"] for s in listed] == [team["space_id"]]
        with client.app.state.SessionLocal() as db:
            db.query(SpaceMembership).filter(SpaceMembership.user_id == auth["user"]["id"]).delete()
            db.commit()
        init_database(client.app.state.db_engine)
        assert member.get("/api/spaces").json()["items"] == []
        assert member.get("/api/workers", headers=auth_headers(auth)).status_code == 403


def test_legacy_user_adoption_still_runs_once(client):
    from app.core.database import init_database
    from app.models import SpaceMembership, User
    from app.core.security import hash_password
    with client.app.state.SessionLocal() as db:
        db.add(User(email="legacy@example.com", password_hash=hash_password(PASSWORD), role="owner"))
        db.commit()
    init_database(client.app.state.db_engine)
    with client.app.state.SessionLocal() as db:
        membership = db.query(SpaceMembership).one()
        assert membership.role == "owner"
        db.delete(membership)
        db.commit()
    init_database(client.app.state.db_engine)
    with client.app.state.SessionLocal() as db:
        assert db.query(SpaceMembership).count() == 0


def test_media_space_query_is_limited_to_transfers_and_cannot_override_header(client):
    owner = bootstrap_owner(client)
    team = create_space(client, owner)
    from fastapi import HTTPException
    from starlette.requests import Request
    from app.core.deps import Actor
    from app.core.spaces import resolve_actor_space
    from app.models import User
    import pytest
    with client.app.state.SessionLocal() as db:
        user = db.get(User, owner["user"]["id"])
        def resolve(path, headers=()):
            request = Request({"type": "http", "method": "GET", "path": path,
                               "query_string": f"space_id={team['space_id']}".encode(), "headers": headers})
            return resolve_actor_space(request, db, Actor("user", user.id, "cookie", user=user), required=True)
        assert resolve("/api/workspaces/files/transfers/x/content").space_id == team["space_id"]
        assert resolve("/api/workers").space_id == owner["space"]["space_id"]
        with pytest.raises(HTTPException) as exc:
            resolve("/api/workspaces/files/transfers/x/content", [(b"x-agenthub-space", owner["space"]["space_id"].encode())])
        assert exc.value.status_code == 403


def test_expired_cookie_cannot_be_replayed_after_browser_max_age(client):
    bootstrap_owner(client)
    from app.models import SessionToken, utcnow
    from datetime import timedelta
    with client.app.state.SessionLocal() as db:
        db.query(SessionToken).update({"created_at": utcnow() - timedelta(days=15)})
        db.commit()
    assert client.get("/api/auth/me").status_code == 401


def test_unsupported_pat_scope_cannot_silently_get_full_role(client):
    owner = bootstrap_owner(client)
    rejected = client.post("/api/tokens", headers=auth_headers(owner), json={"name": "reader", "scopes": ["read"]})
    assert rejected.status_code == 422
    token = client.post("/api/tokens", headers=auth_headers(owner), json={"name": "legacy"}).json()["token"]
    from app.models import AccessToken
    with client.app.state.SessionLocal() as db:
        db.query(AccessToken).update({"scopes_json": '["read"]'})
        db.commit()
    response = client.get("/api/workers", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "TOKEN_SCOPE_UNSUPPORTED"


def test_user_can_logout_after_space_membership_revocation(client):
    owner = bootstrap_owner(client)
    cookie = client.cookies.get("agenthub_session")
    from app.models import SpaceMembership
    with client.app.state.SessionLocal() as db:
        db.query(SpaceMembership).filter(SpaceMembership.user_id == owner["user"]["id"]).delete()
        db.commit()
    response = client.post("/api/auth/logout", headers=auth_headers(owner), json={})
    assert response.status_code == 200
    client.cookies.set("agenthub_session", cookie)
    assert client.get("/api/auth/me").status_code == 401
