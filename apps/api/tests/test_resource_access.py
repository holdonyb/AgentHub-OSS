from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from datetime import timedelta
from threading import Barrier

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import event, select

from app.core.deps import CSRF_COOKIE, SESSION_COOKIE
from app.core.json import dumps_json
from app.core.resource_access import (
    PROJECT_CAPABILITIES, WORKER_CAPABILITIES, capture_job_authorization,
    grant_project_creator, initialize_space_access, load_delegated_actor,
    require_project_access, require_worker_access, revalidate_job_authorization,
)
from app.core.security import hash_token
from app.models import (
    AgentSession, Job, ProjectGrant, ResourceAccessBootstrap, ResourceAccessDelegation,
    SessionToken, Space, SpaceMembership, User, WorkerGrant, WorkMutationReceipt,
    WorkProject, RepositoryRef, WorkspaceBinding, utcnow,
)
from app.routers.resource_access import ResourceGrantMutationIn, _mutate
from tests.conftest import auth_headers, bootstrap_owner, create_worker


@pytest.fixture
def resource_clients(client):
    owner = bootstrap_owner(client)
    headers = auth_headers(owner)
    worker = create_worker(client)
    space_id = owner["space"]["space_id"]
    with client.app.state.SessionLocal() as db:
        member = User(id="acl-member", email="acl-member@example.com", password_hash="unused", role="operator")
        db.add(member)
        db.flush()
        db.add(SpaceMembership(space_id=space_id, user_id=member.id, role="operator"))
        db.add(SessionToken(user_id=member.id, token_hash=hash_token("acl-session"), csrf_hash=hash_token("acl-csrf")))
        project = WorkProject(project_id="acl-project", space_id=space_id, name="Private project",
                              description_markdown="private-project-content", created_by=owner["user"]["id"])
        db.add(project)
        db.flush()
        grant_project_creator(db, project, owner["user"]["id"])
        db.add(AgentSession(space_id=space_id, session_id="acl-session-id", worker_id="win-main",
            workspace_root="E:/work", project_name="private-project-content", backend="codex",
            runtime_session_ref="acl-runtime", title="private-session-title", last_message="private-message"))
        db.commit()
    other = TestClient(client.app)
    other.cookies.set(SESSION_COOKIE, "acl-session")
    other.cookies.set(CSRF_COOKIE, "acl-csrf")
    member_headers = {"X-CSRF-Token": "acl-csrf", "X-AgentHub-Space": space_id}
    yield client, headers, owner, other, member_headers, worker
    other.close()


def _grant(client, headers, *, kind="workers", resource="win-main", user="acl-member", version=0,
           state="active", mutation="grant", caps=None, expires=None):
    return client.post(f"/api/resource-access/v1/{kind}/{resource}/grants", headers=headers,
        json={"mutation_id": mutation, "expected_version": version, "user_id": user, "state": state,
              "capabilities": caps or sorted(WORKER_CAPABILITIES if kind == "workers" else PROJECT_CAPABILITIES),
              "expires_at": expires})


def test_space_membership_does_not_expose_other_machine_or_project(resource_clients):
    client, headers, owner, other, member_headers, _ = resource_clients
    client.app.state.settings.work_graph_v2_api_enabled = True
    for path in ("/api/workers", "/api/sessions", "/api/jobs", "/api/permissions", "/api/events", "/api/work-graph/v2/projects"):
        response = other.get(path, headers=member_headers)
        assert response.status_code == 200, response.text
        assert response.json()["items"] == []
        assert "private-" not in response.text
    for path in ("/api/sessions/acl-session-id", "/api/sessions/acl-session-id/timeline",
                 "/api/sync/session/acl-session-id", "/api/work-graph/v2/projects/acl-project"):
        assert other.get(path, headers=member_headers).status_code in {403, 404}
    assert other.get("/api/resource-access/v1/catalog", headers=member_headers).status_code == 403
    catalog = client.get("/api/resource-access/v1/catalog", headers=headers)
    assert catalog.status_code == 200
    assert catalog.json()["workers"][0]["worker_id"] == "win-main"
    assert "workspace_root" not in catalog.text and "private-project-content" not in catalog.text


def test_session_listing_bounds_repeated_root_queries_and_rechecks_revocation(resource_clients):
    client, headers, owner, other, member_headers, _ = resource_clients
    assert _grant(client, headers).status_code == 200
    space_id = owner["space"]["space_id"]
    with client.app.state.SessionLocal() as db:
        repository = RepositoryRef(repository_ref_id="list-repository", space_id=space_id, project_id="acl-project",
            remote_fingerprint="a" * 64, base_commit="b" * 40, created_by_actor_class="user",
            created_by_actor_id=owner["user"]["id"])
        db.add(repository)
        db.flush()
        db.add(WorkspaceBinding(space_id=space_id, project_id="acl-project", repository_ref_id=repository.repository_ref_id,
            worker_id="win-main", workspace_root="E:/private", workspace_root_key="d" * 64,
            remote_fingerprint="a" * 64, observed_base_commit="b" * 40,
            created_by_actor_class="worker", created_by_actor_id="win-main"))
        for number in range(120):
            db.add(AgentSession(space_id=space_id, session_id=f"list-{number}", worker_id="win-main",
                workspace_root="E:/work" if number % 2 == 0 else "E:/private", backend="codex", project_name="Synthetic list",
                runtime_session_ref=f"list-runtime-{number}"))
        db.commit()
    statements = []
    def count_sql(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.split(None, 1)[0])
    engine = client.app.state.db_engine
    event.listen(engine, "before_cursor_execute", count_sql)
    try:
        response = other.get("/api/sessions", headers=member_headers)
    finally:
        event.remove(engine, "before_cursor_execute", count_sql)
    assert response.status_code == 200
    assert {row["session_id"] for row in response.json()["items"]} == {"acl-session-id"} | {f"list-{i}" for i in range(0, 120, 2)}
    # Two distinct roots must not require a SQL round trip per historical session.
    assert len(statements) < 50
    assert _grant(client, headers, version=1, state="revoked", mutation="list-revoke").status_code == 200
    assert other.get("/api/sessions", headers=member_headers).json()["items"] == []


def test_explicit_grants_enable_only_confirmed_actions_and_roles_remain_a_ceiling(resource_clients):
    client, headers, owner, other, member_headers, _ = resource_clients
    assert _grant(client, headers, caps=["session.read"]).status_code == 200
    assert len(other.get("/api/sessions", headers=member_headers).json()["items"]) == 1
    assert other.post("/api/sessions/acl-session-id/input", headers=member_headers,
                      json={"prompt": "hello"}).status_code == 403
    assert _grant(client, headers, version=1, mutation="grant-execute").status_code == 200
    with client.app.state.SessionLocal() as db:
        membership = db.scalar(select(SpaceMembership).where(SpaceMembership.space_id == owner["space"]["space_id"],
                                                              SpaceMembership.user_id == "acl-member"))
        membership.role = "viewer"
        db.commit()
    assert other.get("/api/sessions/acl-session-id", headers=member_headers).status_code == 200
    assert other.post("/api/sessions/acl-session-id/input", headers=member_headers,
                      json={"prompt": "hello"}).status_code == 403


def test_inbox_scope_converges_after_revoke_without_a_session_delta(resource_clients):
    client, headers, owner, other, member_headers, _ = resource_clients
    initial = other.get("/api/sync/inbox", headers=member_headers)
    assert initial.status_code == 200
    assert initial.json()["authorized_session_ids"] == []
    assert "private-session-title" not in initial.text
    assert initial.headers["Cache-Control"] == "no-store"
    assert _grant(client, headers).status_code == 200
    with client.app.state.SessionLocal() as db:
        db.add(AgentSession(space_id=owner["space"]["space_id"], session_id="acl-archived-session",
            worker_id="win-main", workspace_root="E:/work", project_name="private-project-content",
            backend="codex", runtime_session_ref="acl-archived-runtime", archived_at=utcnow()))
        db.commit()
    first = other.get("/api/sync/inbox", params={"limit": 1}, headers=member_headers).json()
    expected_ids = ["acl-archived-session", "acl-session-id"]
    assert first["authorized_session_ids"] == expected_ids
    # The complete authorization scope includes archived and unpaged sessions.
    archived = other.get("/api/sync/inbox", params={"archived": "true", "limit": 1}, headers=member_headers).json()
    assert archived["authorized_session_ids"] == expected_ids
    assert _grant(client, headers, version=1, state="revoked", mutation="inbox-revoke").status_code == 200
    revoked = other.get("/api/sync/inbox", params={"cursor": first["cursor"]}, headers=member_headers).json()
    assert revoked["items"] == []
    assert revoked["removed_session_ids"] == []
    assert revoked["authorized_session_ids"] == []
    assert _grant(client, headers, version=2, mutation="inbox-reauthorize").status_code == 200
    restored = other.get("/api/sync/inbox", params={"cursor": first["cursor"]}, headers=member_headers).json()
    assert restored["authorized_session_ids"] == expected_ids


def test_revoke_reauthorize_never_revives_queued_job_or_old_mutation(resource_clients):
    client, headers, owner, other, member_headers, worker = resource_clients
    initial = _grant(client, headers)
    assert initial.status_code == 200, initial.text
    queued = other.post("/api/sessions/acl-session-id/input", headers=member_headers, json={"prompt": "hello"})
    assert queued.status_code == 200, queued.text
    job_id = queued.json()["job"]["job_id"]
    assert _grant(client, headers, version=1, state="revoked", mutation="revoke").status_code == 200
    assert _grant(client, headers).json() == initial.json()
    assert other.get("/api/sessions", headers=member_headers).json()["items"] == []
    assert _grant(client, headers, version=2, mutation="explicit-reauthorize").status_code == 200
    with client.app.state.SessionLocal() as db:
        job = db.scalar(select(Job).where(Job.job_id == job_id))
        with pytest.raises(HTTPException):
            revalidate_job_authorization(db, job)
    claim = client.post("/api/internal/jobs/claim", headers={"Authorization": f"Bearer {worker['worker_token']}"},
                        json={"worker_id": "win-main"})
    assert claim.status_code == 204, claim.text
    with client.app.state.SessionLocal() as db:
        assert db.scalar(select(Job).where(Job.job_id == job_id)).status == "failed"


@pytest.mark.parametrize("change", ["role", "inactive", "membership", "space_archive", "expiry"])
def test_claim_rechecks_live_principal_and_grant(resource_clients, change):
    client, headers, owner, other, member_headers, _ = resource_clients
    assert _grant(client, headers).status_code == 200
    result = other.post("/api/sessions/acl-session-id/input", headers=member_headers, json={"prompt": "hello"})
    assert result.status_code == 200, result.text
    with client.app.state.SessionLocal() as db:
        space_id = owner["space"]["space_id"]
        member = db.scalar(select(SpaceMembership).where(SpaceMembership.space_id == space_id, SpaceMembership.user_id == "acl-member"))
        if change == "role": member.role = "viewer"
        elif change == "inactive": db.get(User, "acl-member").is_active = False
        elif change == "membership": db.delete(member)
        elif change == "space_archive": db.get(Space, space_id).archived_at = utcnow()
        else:
            db.scalar(select(WorkerGrant).where(WorkerGrant.user_id == "acl-member")).expires_at = utcnow() - timedelta(seconds=1)
        db.commit()
        with pytest.raises(HTTPException):
            revalidate_job_authorization(db, db.scalar(select(Job).where(Job.job_id == result.json()["job"]["job_id"])))


def test_project_binding_requires_both_machine_and_project_grants(resource_clients):
    client, headers, owner, other, member_headers, _ = resource_clients
    assert _grant(client, headers).status_code == 200
    with client.app.state.SessionLocal() as db:
        space_id = owner["space"]["space_id"]
        repository = RepositoryRef(repository_ref_id="acl-repository", space_id=space_id, project_id="acl-project",
            remote_fingerprint="a" * 64, base_commit="b" * 40, created_by_actor_class="user",
            created_by_actor_id=owner["user"]["id"])
        db.add(repository)
        db.flush()
        db.add(WorkspaceBinding(space_id=space_id, project_id="acl-project", repository_ref_id=repository.repository_ref_id,
            worker_id="win-main", workspace_root="E:/work", workspace_root_key="c" * 64,
            remote_fingerprint="a" * 64, observed_base_commit="b" * 40,
            created_by_actor_class="worker", created_by_actor_id="win-main"))
        db.commit()
    assert other.get("/api/sessions", headers=member_headers).json()["items"] == []
    assert _grant(client, headers, kind="projects", resource="acl-project", mutation="grant-project").status_code == 200
    assert other.get("/api/sessions/acl-session-id", headers=member_headers).status_code == 200
    assert other.get("/api/sync/inbox", headers=member_headers).json()["authorized_session_ids"] == ["acl-session-id"]
    assert _grant(client, headers, kind="projects", resource="acl-project", version=1, state="revoked", mutation="revoke-project").status_code == 200
    assert other.get("/api/sessions/acl-session-id", headers=member_headers).status_code == 404
    assert other.get("/api/sync/inbox", headers=member_headers).json()["authorized_session_ids"] == []


def test_mutation_is_exact_and_abandoned_mutation_cannot_create_access(resource_clients):
    client, headers, owner, _, _, _ = resource_clients
    assert _grant(client, headers).status_code == 200
    assert _grant(client, headers, caps=["worker.read"]).status_code == 409
    with client.app.state.SessionLocal() as db:
        db.add(WorkMutationReceipt(space_id=owner["space"]["space_id"], mutation_id="abandoned",
            actor_class="user", actor_id=owner["user"]["id"], operation="abandon_mutation", request_sha256="0" * 64,
            response_json="{}", response_bytes=2, http_status=409, target_type="mutation", target_id="abandoned"))
        db.commit()
    result = _grant(client, headers, version=1, state="revoked", mutation="abandoned")
    assert result.status_code == 409 and result.json()["detail"]["code"] == "MUTATION_ABANDONED"
    with client.app.state.SessionLocal() as db:
        assert db.scalar(select(WorkerGrant).where(WorkerGrant.user_id == "acl-member")).state == "active"


def test_concurrent_identical_grants_have_one_result(resource_clients):
    client, _, owner, _, _, _ = resource_clients
    barrier = Barrier(2)
    body = ResourceGrantMutationIn(mutation_id="concurrent", expected_version=0, user_id="acl-member",
                                  state="active", capabilities=sorted(WORKER_CAPABILITIES))
    def mutate():
        with client.app.state.SessionLocal() as db:
            actor = load_delegated_actor(db, owner["space"]["space_id"], owner["user"]["id"])
            barrier.wait()
            return _mutate(db, actor, "worker", "win-main", body)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: mutate(), range(2)))
    assert results[0] == results[1]
    with client.app.state.SessionLocal() as db:
        assert db.query(WorkerGrant).filter(WorkerGrant.user_id == "acl-member").count() == 1
        assert db.query(WorkMutationReceipt).filter(WorkMutationReceipt.mutation_id == "concurrent").count() == 1


def test_single_owner_compatibility_is_persistent_and_does_not_recalculate(resource_clients):
    client, _, owner, _, _, _ = resource_clients
    with client.app.state.SessionLocal() as db:
        space_id = owner["space"]["space_id"]
        marker = db.get(ResourceAccessBootstrap, space_id)
        assert marker.legacy_owner_id == owner["user"]["id"]
        grant = db.scalar(select(WorkerGrant).where(WorkerGrant.user_id == owner["user"]["id"]))
        grant.state = "revoked"
        grant.version += 1
        db.delete(db.scalar(select(SpaceMembership).where(SpaceMembership.space_id == space_id,
                                                         SpaceMembership.user_id == "acl-member")))
        db.commit()
        initialize_space_access(db, space_id)
        assert grant.state == "revoked"
        assert db.query(WorkerGrant).count() == 1


def test_voice_tool_read_rechecks_authorization(resource_clients):
    from app.routers.voice import _execute_voice_tool
    client, _, owner, _, _, _ = resource_clients
    with client.app.state.SessionLocal() as db:
        actor = load_delegated_actor(db, owner["space"]["space_id"], "acl-member")
        with pytest.raises(HTTPException):
            _execute_voice_tool(name="read_session_state", arguments={}, selected_session_id="acl-session-id", db=db, actor=actor)


@pytest.mark.parametrize("kind,payload", [("workspace_prepare", {}), ("workspace_snapshot_prepare", {}),
    ("workspace_snapshot_apply", {}), ("session_input", {"work_execution": {"run_id": "fake"}})])
def test_ordinary_job_and_schedule_cannot_forge_server_owned_work(resource_clients, kind, payload):
    client, headers, _, _, _, _ = resource_clients
    job = client.post("/api/jobs", headers=headers, json={"kind": kind, "worker_id": "win-main", "payload": payload})
    schedule = client.post("/api/schedules", headers=headers, json={"name": "forged", "job_kind": kind,
        "target_worker_id": "win-main", "interval_seconds": 60, "payload": payload})
    assert job.status_code in {400, 403}
    assert schedule.status_code in {400, 403}


@pytest.mark.parametrize("endpoint,expected_count", [("/api/events", 200), ("/api/events/slo-source?days=7&limit=51", 51)])
def test_events_limit_in_database_without_scanning_history_and_recheck_revocation(resource_clients, endpoint, expected_count):
    from app.models import Event
    client, headers, owner, other, member_headers, _ = resource_clients
    assert _grant(client, headers, caps=["session.read"]).status_code == 200
    space_id = owner["space"]["space_id"]
    now = utcnow()
    with client.app.state.SessionLocal() as db:
        # More denied recent rows than the response limit must not hide older
        # authorized rows. Repeated history must not expand ACL work or SQL binds.
        db.query(Event).delete()
        rows = []
        for n in range(3000):
            rows.append(dict(id=f"history-{n}", event_id=f"history-{n}", space_id=space_id,
                actor_type="user", actor_id="acl-member", source_type="session",
                source_id="acl-session-id" if n < 1000 else "missing-private-session",
                event_type="synthetic.history", payload_json="{}", created_at=now - timedelta(seconds=4000-n)))
        rows.append(dict(id="outside-window", event_id="outside-window", space_id=space_id,
            actor_type="user", actor_id="acl-member", source_type="session", source_id="acl-session-id",
            event_type="synthetic.history", payload_json="{}", created_at=now - timedelta(days=8)))
        db.execute(Event.__table__.insert(), rows)
        db.commit()
    statements = []
    loaded = []
    def sql(connection, cursor, statement, parameters, context, executemany):
        statements.append((statement, parameters))
    def load(session, instance):
        if isinstance(instance, Event):loaded.append(instance.event_id)
    engine = client.app.state.db_engine
    session_class = client.app.state.SessionLocal.class_
    event.listen(engine, "before_cursor_execute", sql)
    event.listen(session_class, "loaded_as_persistent", load)
    try:
        response = other.get(endpoint, headers=member_headers)
    finally:
        event.remove(engine, "before_cursor_execute", sql)
        event.remove(session_class, "loaded_as_persistent", load)
    assert response.status_code == 200, response.text
    items = response.json()["events" if "slo-source" in endpoint else "items"]
    expected = [f"history-{n}" for n in (range(51) if "slo-source" in endpoint else range(999, 799, -1))]
    assert [item["event_id"] for item in items] == expected
    assert len(loaded) == expected_count
    history_queries = [(s, p) for s, p in statements if "FROM events" in s]
    assert len(history_queries) == 1
    assert "LIMIT" in history_queries[0][0]
    assert len(history_queries[0][1]) < 150
    assert len(statements) < 80
    assert _grant(client, headers, version=1, state="revoked", mutation="event-revoke").status_code == 200
    revoked = other.get(endpoint, headers=member_headers)
    assert revoked.status_code == 200
    assert revoked.json()["events" if "slo-source" in endpoint else "items"] == []


def test_event_sql_visibility_matches_source_authorization_and_tombstones(resource_clients):
    from app.models import Event
    from app.core.resource_access import filter_events_query, require_source_access
    from app.privacy_deletion_models import SessionPrivacyTombstone
    client, headers, owner, other, member_headers, _ = resource_clients
    assert _grant(client, headers, caps=["session.read"]).status_code == 200
    space_id = owner["space"]["space_id"]
    sources = [("session", "acl-session-id"), ("session", "missing"), ("worker", "win-main"),
        ("project", "acl-project"), ("work_project", "acl-project"), ("work_run", "missing"),
        ("work_step", "missing"), ("work_task", "missing"), ("work_review", "missing"),
        ("work_evidence", "missing"), ("permission", "missing"), ("job", "missing"),
        ("task", "missing"), ("schedule", "missing"), ("file_transfer", "missing")]
    with client.app.state.SessionLocal() as db:
        actor = load_delegated_actor(db, space_id, "acl-member")
        db.query(Event).delete()
        expected = set()
        for n, (kind, key) in enumerate(sources):
            db.add(Event(event_id=f"source-{n}", space_id=space_id, actor_type="user", actor_id=actor.actor_id,
                source_type=kind, source_id=key, event_type="synthetic.authorization"))
            try:
                require_source_access(db, actor, kind, key)
                expected.add(f"source-{n}")
            except HTTPException:pass
        for creator in [actor.actor_id, owner["user"]["id"]]:
            db.add(Event(event_id=f"unknown-{creator}", space_id=space_id, actor_type="user", actor_id=creator,
                source_type="synthetic", source_id="unknown", event_type="synthetic.authorization"))
        expected.add(f"unknown-{actor.actor_id}")
        db.commit()
        actual = {e.event_id for e in filter_events_query(db, actor, db.query(Event)).all()}
        assert actual == expected
        db.add(SessionPrivacyTombstone(space_id=space_id, session_id="acl-session-id", worker_id="win-main",
            deleted_by=owner["user"]["id"], deleted_at=utcnow(), mutation_id="event-tombstone"))
        db.commit()
        actual = {e.event_id for e in filter_events_query(db, actor, db.query(Event)).all()}
        assert actual == expected - {"source-0"}


def test_job_listing_bounds_authorization_queries_excludes_results_and_rechecks_grants(resource_clients):
    from app.core.resource_access import filter_jobs_query, require_job_access
    client, headers, owner, other, member_headers, _ = resource_clients
    assert _grant(client, headers, caps=["session.read", "file.read"]).status_code == 200
    space_id = owner["space"]["space_id"]
    with client.app.state.SessionLocal() as db:
        for n in range(240):
            db.add(Job(job_id=f"history-job-{n}", space_id=space_id, worker_id="win-main",
                target_session_id="acl-session-id", workspace_root="E:/work",
                kind=["session_input", "file_read", "provider_probe"][n % 3], status="succeeded",
                payload_json="{}", result_text="synthetic-result-" * 2048))
        db.commit()
    statements = []
    def sql(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)
    with client.app.state.SessionLocal() as db:
        actor = load_delegated_actor(db, space_id, "acl-member")
        engine = client.app.state.db_engine
        event.listen(engine, "before_cursor_execute", sql)
        try:
            actual = {row[0] for row in filter_jobs_query(db, actor, db.query(Job.job_id)).all()}
        finally:
            event.remove(engine, "before_cursor_execute", sql)
        assert actual == {f"history-job-{n}" for n in range(240) if n % 3 != 2}
        assert len(statements) < 60
        assert not any("jobs.result_text" in s or "jobs.error_text" in s for s in statements)
        # The cached listing must agree with the uncached resource guard.
        for job in db.scalars(select(Job).where(Job.job_id.in_([f"history-job-{n}" for n in range(6)]))):
            try:
                require_job_access(db, actor, job)
                assert job.job_id in actual
            except HTTPException:
                assert job.job_id not in actual
    assert _grant(client, headers, version=1, state="revoked", mutation="history-job-revoke").status_code == 200
    with client.app.state.SessionLocal() as db:
        actor = load_delegated_actor(db, space_id, "acl-member")
        assert filter_jobs_query(db, actor, db.query(Job.job_id)).all() == []
