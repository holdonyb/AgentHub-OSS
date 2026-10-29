import json

from fastapi import HTTPException
import pytest
from sqlalchemy import select

from app.companion_models import AssistantContextSnapshot
from app.core.json import loads_json
from app.models import Job, ProjectGrant, SpaceMembership, User
from test_assistant import setup, send, read
from test_assistant_execution import native, finish
from test_voice_actions import voice_setup


def profile(setup, **changes):
    client, headers, _, thread_id = setup
    payload = {"expected_version": 0, "name": "工程伙伴", "instructions": "先说进度和卡点", "memory": "我主要负责产品交互", "project_ids": ["voice-project"], **changes}
    response = client.post("/api/assistant/companions", headers=headers, json=payload)
    assert response.status_code == 200, response.text
    companion = response.json()
    response = client.put(f"/api/assistant/threads/{thread_id}/companion", headers=headers, json={"companion_id": companion["companion_id"]})
    assert response.status_code == 200, response.text
    return companion, payload


def test_companion_context_is_pinned_to_turn_and_updates_only_future_requests(setup):
    route = native(setup)
    companion, payload = profile(setup, runtime=route)
    assert read(setup).json()["companion"]["name"] == "工程伙伴"
    assert send(setup, runtime=route).status_code == 200
    client, headers, _, thread_id = setup
    updated = client.put(f'/api/assistant/companions/{companion["companion_id"]}', headers=headers,
        json={**payload, "expected_version": 1, "memory": "更新后的背景"})
    assert updated.status_code == 200, updated.text
    assert client.put(f"/api/assistant/threads/{thread_id}/companion", headers=headers, json={"companion_id": None}).status_code == 409
    with client.app.state.SessionLocal() as db:
        snapshot = db.scalar(select(AssistantContextSnapshot))
        assert snapshot.version == 1 and loads_json(snapshot.context_json, {})["memory"] == "我主要负责产品交互"
        assert "我主要负责产品交互" in db.scalar(select(Job)).payload_json
    finish(setup, {"content": "第一轮完成"})
    assert send(setup, runtime=route, request_key="second").status_code == 200
    with client.app.state.SessionLocal() as db:
        snapshots = list(db.scalars(select(AssistantContextSnapshot).order_by(AssistantContextSnapshot.version)))
        assert [row.version for row in snapshots] == [1, 2]
        assert loads_json(snapshots[-1].context_json, {})["memory"] == "更新后的背景"


def test_companion_version_conflict_and_project_revocation(setup):
    companion, payload = profile(setup)
    client, headers, _, _ = setup
    assert send(setup).status_code == 200
    stale = client.put(f'/api/assistant/companions/{companion["companion_id"]}', headers=headers, json=payload)
    assert stale.status_code == 409
    with client.app.state.SessionLocal() as db:
        db.scalar(select(ProjectGrant)).state = "revoked"
        db.commit()
    assert read(setup).json()["turns"][0]["context_available"] is False
    assert send(setup, request_key="second").json()["detail"]["code"] == "COMPANION_PROJECT_UNAVAILABLE"
    catalog = client.get('/api/assistant/companions', headers=headers).json()
    assert catalog["items"][0]["project_ids"] == []
    assert catalog["items"][0]["unavailable_project_count"] == 1


def test_companion_is_private_even_to_another_space_member(setup):
    from app.companions import owned, list_companions
    from app.core.resource_access import load_delegated_actor
    from fastapi import Response
    companion, _ = profile(setup)
    with setup[0].app.state.SessionLocal() as db:
        space_id = setup[2]["space"]["space_id"]
        db.add(User(id="peer", email="peer@example.test", password_hash="unused", role="operator"))
        db.flush()
        db.add(SpaceMembership(space_id=space_id, user_id="peer", role="operator")); db.commit()
        actor = load_delegated_actor(db, space_id, "peer")
        with pytest.raises(HTTPException) as error:
            owned(db, actor, companion["companion_id"])
        assert error.value.status_code == 404
        assert list_companions(Response(), db, actor)["items"] == []
