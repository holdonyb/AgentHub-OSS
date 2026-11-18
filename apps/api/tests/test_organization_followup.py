from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.assistant_execution import validate_job
from app.assistant_models import AssistantTurn
from app.core.json import loads_json
from app.core.resource_access import grant_worker_creator
from app.models import AgentGrant, AgentProfile, Job, Worker, WorkTaskHead, utcnow
from app.organization_followup import tick
from app.organization_models import OrganizationSignal
from app.organization_runtime import work_guard
from test_organization import call, team  # noqa: F401
from test_organization_runtime import dispatched, runtime  # noqa: F401


def test_followup_claim_is_atomic_and_revocation_stops_queued_model(runtime, monkeypatch):
    people, _, _, mandate = runtime
    client, _, owner = people[0]
    app = client.app
    app.state.settings.orchestration_v1_scheduler_enabled = True
    monkeypatch.setattr("app.assistant_work.get_settings", lambda: app.state.settings)
    with app.state.SessionLocal() as db:
        worker = Worker(worker_id="review-cloud", space_id=owner["space"]["space_id"],
            machine_name="Review compute", os="linux", token_hash="test",
            reachable_backends_json='["codex"]', capabilities_json='{"assistant_inference_v1":true}',
            status="online", last_heartbeat_at=utcnow())
        db.add(worker)
        db.flush()
        grant_worker_creator(db, worker, owner["user"]["id"])
        db.commit()
    path = f'/mandates/{mandate["id"]}/followup'
    assert call(people[0], "PUT", path, {"request_key": "followup-on", "expected_version": 0, "enabled": True,
        "worker_id": "review-cloud", "backend": "codex", "model": "test-model"}).status_code == 200
    work = dispatched(runtime)
    assert tick(app) == 0
    with app.state.SessionLocal() as db:
        head = db.get(WorkTaskHead, work["task_head_id"])
        head.review_state = "accepted"
        db.commit()
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(tick, [app, app])) == 1
    app.state.organization_followup_cursor = ""
    assert tick(app) == 0
    with app.state.SessionLocal() as db:
        assert db.query(AssistantTurn).count() == 1
        signal = db.scalar(select(OrganizationSignal).where(OrganizationSignal.state == "followup"))
        job = db.scalar(select(Job).where(Job.namespace == signal.note))
        assert loads_json(job.payload_json, {})["tools"] == []
        assert loads_json(job.payload_json, {})["model"] == "test-model"
        validate_job(db, job)
        job_id = job.job_id
    assert call(people[0], "PUT", path, {"request_key": "followup-off", "expected_version": 1, "enabled": False}).status_code == 200
    assert tick(app) == 0
    with app.state.SessionLocal() as db:
        with pytest.raises(HTTPException) as caught:
            validate_job(db, db.scalar(select(Job).where(Job.job_id == job_id)))
        assert caught.value.detail["code"] in {"ORGANIZATION_FOLLOWUP_CHANGED", "ASSISTANT_INFERENCE_STALE"}


def test_review_profile_route_and_skill_source_are_pinned(runtime):
    people, goal, role, _ = runtime
    client, headers, owner = people[0]
    with client.app.state.SessionLocal() as db:
        profile = AgentProfile(profile_id="independent-reviewer", space_id=owner["space"]["space_id"],
            display_name="Reviewer", owner_type="space", provider="claude", worker_selector_json="{}",
            capabilities_json="[]", allowed_roles_json='["reviewer"]', max_concurrency=1, status="ready",
            created_by=owner["user"]["id"])
        db.add(profile)
        db.flush()
        db.add(AgentGrant(space_id=profile.space_id, profile_id=profile.profile_id, scope_type="project",
            scope_key="project:org-backend", project_id="org-backend", allowed_roles_json='["reviewer"]',
            authority_ceiling="read_workspace", created_by=owner["user"]["id"]))
        db.commit()
    auth = call(people[0], "POST", f'/objectives/{goal["id"]}/mandates', {
        "request_key": "different-models", "expected_version": 1, "responsibility_id": role["id"],
        "project_ids": ["org-backend"], "profile_ids": ["org-team-agent", "independent-reviewer"],
        "review_profile_ids": ["independent-reviewer"]})
    assert auth.status_code == 200, auth.text
    work = dispatched((people, goal, role, auth.json()))
    with client.app.state.SessionLocal() as db:
        head = db.get(WorkTaskHead, work["task_head_id"])
        for profile, granted, rejected in (("org-team-agent", "researcher", "reviewer"),
                                            ("independent-reviewer", "reviewer", "researcher")):
            assert work_guard(db, head.space_id, head.task_head_id, profile_id=profile, role=granted)
            with pytest.raises(HTTPException):
                work_guard(db, head.space_id, head.task_head_id, profile_id=profile, role=rejected)
        head.review_state = "accepted"
        observation = {"task_head_id": head.task_head_id, "version": head.version,
            "projection_revision": head.projection_revision, "run_id": head.current_run_id}
        db.commit()
    payload = {"expected_version": 0, "request_key": "skill-from-work", "name": "接口回归",
        "content": "检查旧接口与新接口的同一输入。", "project_id": "org-backend", "accepted_work": observation}
    assert client.post("/api/team/skills", headers=headers, json={**payload,
        "accepted_work": {**observation, "projection_revision": observation["projection_revision"] + 1}}).status_code == 409
    created = client.post("/api/team/skills", headers=headers, json=payload)
    assert created.status_code == 200, created.text
    detail = client.get("/api/team/skills/" + created.json()["skill_id"], headers=headers).json()
    assert detail["project_id"] == "org-backend" and work["run_id"] in detail["content"]
