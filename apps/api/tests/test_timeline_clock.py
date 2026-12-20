"""Regressions for wall clock corrections between separate Worker requests."""
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import services
from app.routers import internal
from conftest import auth_headers, bootstrap_owner, create_worker


@pytest.fixture()
def session(client: TestClient):
    owner = auth_headers(bootstrap_owner(client))
    worker = create_worker(client)
    worker_id = worker["worker"]["worker_id"]
    auth = {"Authorization": f"Bearer {worker['worker_token']}"}
    response = client.post("/api/sessions", headers=owner, json={
        "session_id": "clock", "worker_id": worker_id, "backend": "codex",
        "workspace_root": "E:/work/AgentHub", "project_name": "AgentHub",
        "runtime_session_ref": "codex/clock.jsonl", "status": "running",
    })
    assert response.status_code == 200

    def publish(items, replace=False):
        response = client.post("/api/internal/sessions/clock/timeline", headers=auth,
                               json={"worker_id": worker_id, "replace": replace, "items": items})
        assert response.status_code == 200, response.text
        return response.json()["items"]

    return owner, auth, worker_id, publish


def test_clock_rollback_keeps_sidecar_reply_visible_and_job_times_ordered(client, session, monkeypatch):
    owner, auth, worker_id, publish = session
    publish([
        {"seq": 1, "item_type": "user_message", "text": "Main task"},
        {"seq": 2, "item_type": "assistant_message", "text": "In progress"},
    ], replace=True)
    before = client.get("/api/sync/session/clock", headers=owner).json()
    queued = client.post("/api/sessions/clock/btw", headers=owner, json={"prompt": "Side question"})
    assert queued.status_code == 200
    job = queued.json()["job"]
    earlier = datetime.fromisoformat(job["created_at"]).replace(tzinfo=None) - timedelta(seconds=5)
    monkeypatch.setattr(services, "utcnow", lambda: earlier)
    monkeypatch.setattr(internal, "utcnow", lambda: earlier)
    claim = client.post("/api/internal/jobs/claim", headers=auth, json={"worker_id": worker_id})
    assert claim.json()["job"]["job_id"] == job["job_id"]
    earlier -= timedelta(seconds=1)
    result = client.post(f"/api/internal/jobs/{job['job_id']}/complete", headers=auth,
                         json={"worker_id": worker_id, "result_text": "Side answer"})
    assert result.status_code == 200
    page = client.get("/api/sessions/clock/timeline", headers=owner).json()
    assert [row["seq"] for row in page["items"]] == [1, 2, 3]
    assert page["items"][-1]["payload"]["source"] == "btw"
    delta = client.get("/api/sync/session/clock", headers=owner,
                       params={"cursor": before["next_after_cursor"]}).json()
    assert [(row["seq"], row["text"]) for row in delta["items"]] == [(3, "Side answer")]
    current = client.get("/api/sessions/clock", headers=owner).json()["session"]
    assert current["status"] == "running"
    assert current["last_message"] == "Side answer"
    done = result.json()["job"]
    assert done["created_at"] <= done["claimed_at"] <= done["completed_at"] == done["updated_at"]


@pytest.mark.parametrize("replace", [False, True])
def test_same_sequence_edit_after_clock_correction_preserves_history_and_advances_cursor(
    client, session, monkeypatch, replace,
):
    owner, _, _, publish = session
    original = {"seq": 1, "item_type": "assistant_message", "text": "Draft",
                "created_at": "2025-01-03T15:00:00+08:00"}
    publish([original])
    previous = client.get("/api/sync/session/clock", headers=owner).json()
    timestamp = datetime.fromisoformat(previous["items"][0]["updated_at"]).replace(tzinfo=None)
    monkeypatch.setattr(services, "utcnow", lambda: timestamp - timedelta(seconds=3))
    correction = dict(original, text="Edited")
    if not replace:
        correction.pop("created_at")
    publish([correction], replace=replace)
    delta = client.get("/api/sync/session/clock", headers=owner,
                       params={"cursor": previous["next_after_cursor"]}).json()
    assert [(row["seq"], row["text"]) for row in delta["items"]] == [(1, "Edited")]
    assert delta["items"][0]["created_at"] == previous["items"][0]["created_at"]
    assert delta["items"][0]["updated_at"] > previous["items"][0]["updated_at"]
    assert delta["next_after_cursor"] != previous["next_after_cursor"]
