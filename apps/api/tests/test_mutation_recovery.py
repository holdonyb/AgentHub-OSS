from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select, func

from app.models import WorkProject, WorkMutationReceipt, SpaceMembership, User
from app.core.security import hash_password
from tests.conftest import auth_headers, bootstrap_owner, login
from tests.test_work_graph_api import enabled_work_graph_client  # noqa: F401

BASE = "/api/work-graph/v2/mutations"


def test_abandon_fences_a_late_request_without_creating_work(enabled_work_graph_client):
    client = enabled_work_graph_client
    headers = auth_headers(bootstrap_owner(client))
    path = BASE + "/lost-create"
    assert client.get(path + "/status", headers=headers).json()["status"] == "unconfirmed"
    stopped = client.post(path + "/abandon", headers=headers)
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["status"] == "abandoned"
    assert stopped.headers["cache-control"] == "no-store"
    for _ in range(2):
        late = client.post("/api/work-graph/v2/projects", headers=headers,
            json={"mutation_id": "lost-create", "name": "Must not exist"})
        assert late.status_code == 409, late.text
    assert client.post(path + "/abandon", headers=headers).json() == stopped.json()
    with client.app.state.SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(WorkProject)) == 0
        assert db.scalar(select(func.count()).select_from(WorkMutationReceipt)) == 1


def test_abandon_preserves_committed_work_and_returns_only_metadata(enabled_work_graph_client):
    client = enabled_work_graph_client
    headers = auth_headers(bootstrap_owner(client))
    created = client.post("/api/work-graph/v2/projects", headers=headers,
        json={"mutation_id": "finished-create", "name": "Private project name"})
    assert created.status_code == 200
    for method, suffix in ((client.get, "/status"), (client.post, "/abandon")):
        result = method(BASE + "/finished-create" + suffix, headers=headers)
        assert result.json() == {"schema": "work-graph.mutation-status.v1",
            "mutation_id": "finished-create", "status": "committed"}
        assert "Private project name" not in result.text
    with client.app.state.SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(WorkProject)) == 1


def test_recovery_never_confirms_or_cancels_another_members_request(enabled_work_graph_client):
    client = enabled_work_graph_client
    owner = bootstrap_owner(client)
    headers = auth_headers(owner)
    assert client.post("/api/work-graph/v2/projects", headers=headers,
        json={"mutation_id": "owners-create", "name": "Owner only"}).status_code == 200
    with client.app.state.SessionLocal() as db:
        second = User(email="second@example.com", role="operator",
            password_hash=hash_password("Correct Horse Battery Staple 42"))
        db.add(second)
        db.flush()
        db.add(SpaceMembership(space_id=owner["space"]["space_id"], user_id=second.id, role="operator"))
        db.commit()
    second_headers = auth_headers(login(client, "second@example.com"))
    result = client.get(BASE + "/owners-create/status", headers=second_headers)
    assert result.json()["status"] == "unconfirmed"
    assert client.post(BASE + "/owners-create/abandon", headers=second_headers).status_code == 409
    with client.app.state.SessionLocal() as db:
        assert db.scalar(select(WorkMutationReceipt.operation)) == "create_project"


def test_racing_commit_and_abandon_have_only_one_durable_outcome(enabled_work_graph_client):
    client = enabled_work_graph_client
    headers = auth_headers(bootstrap_owner(client))
    with ThreadPoolExecutor(max_workers=2) as pool:
        create = pool.submit(client.post, "/api/work-graph/v2/projects", headers=headers,
            json={"mutation_id": "racing-create", "name": "Race"})
        stop = pool.submit(client.post, BASE + "/racing-create/abandon", headers=headers)
        creation, stopping = create.result(), stop.result()
    assert stopping.status_code == 200, stopping.text
    with client.app.state.SessionLocal() as db:
        receipt = db.scalar(select(WorkMutationReceipt))
        count = db.scalar(select(func.count()).select_from(WorkProject))
        if receipt.operation == "abandon_mutation":
            assert count == 0
            assert creation.status_code == 409, creation.text
            assert stopping.json()["status"] == "abandoned"
        else:
            assert count == 1
            assert creation.status_code == 200, creation.text
            assert stopping.json()["status"] == "committed"
