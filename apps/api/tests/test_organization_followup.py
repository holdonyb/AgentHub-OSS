from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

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
    # A correction between enabling the rule and dispatch must neither drop a
    # new task nor select work from before the operator opted in.
    previous = dispatched(runtime, key="old-review")
    with app.state.SessionLocal() as db:
        db.get(WorkTaskHead, previous["task_head_id"]).review_state = "accepted"
        db.commit()
    path = f'/mandates/{mandate["id"]}/followup'
    ahead = utcnow() + timedelta(minutes=1)
    monkeypatch.setattr("app.organization_followup.utcnow", lambda: ahead)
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
        assert signal.task_head_id == work["task_head_id"]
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

    # Re-enabling under an earlier clock cannot replay the first, still
    # accepted task, or revive the revoked model request.
    behind = utcnow() - timedelta(minutes=1)
    monkeypatch.setattr("app.organization_followup.utcnow", lambda: behind)
    assert call(people[0], "PUT", path, {"request_key": "followup-on-again", "expected_version": 2,
        "enabled": True, "worker_id": "review-cloud", "backend": "codex", "model": "test-model"}).status_code == 200
    app.state.organization_followup_cursor = ""
    assert tick(app) == 0
    with app.state.SessionLocal() as db:
        assert db.query(AssistantTurn).count() == 1
        with pytest.raises(HTTPException):
            validate_job(db, db.scalar(select(Job).where(Job.job_id == job_id)))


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


def test_durable_completion_inbox_bounded_replan_enforces_mode_tools_budget_and_restart(runtime, monkeypatch):
    import json
    from app import assistant_execution, assistant_service
    from app.assistant_execution_models import AssistantExecution
    from app.core.json import dumps_json
    from app.core.resource_access import load_delegated_actor
    from app.models import WorkStep
    from app.organization_models import OrganizationWorkLink

    people, goal, role, mandate = runtime
    client, _, owner = people[0]
    app = client.app
    app.state.settings.orchestration_v1_scheduler_enabled = True
    monkeypatch.setattr("app.assistant_work.get_settings", lambda: app.state.settings)
    with app.state.SessionLocal() as db:
        worker = Worker(worker_id="replan-cloud", space_id=owner["space"]["space_id"],
            machine_name="Replan compute", os="linux", token_hash="test-replan",
            reachable_backends_json='["codex"]', capabilities_json='{"assistant_inference_v1":true}',
            status="online", last_heartbeat_at=utcnow())
        db.add(worker)
        db.flush()
        grant_worker_creator(db, worker, owner["user"]["id"])
        db.commit()

    # Read-only mandate cannot enable write_workspace replan_authority.
    ro_mandate = call(people[0], "POST", f'/objectives/{goal["id"]}/mandates', {
        "request_key": "ro-replan-mandate", "expected_version": 1, "responsibility_id": role["id"],
        "project_ids": ["org-backend"], "profile_ids": ["org-team-agent", "org-team-reviewer"],
        "authority": "read_workspace"}).json()
    denied = call(people[0], "PUT", f'/mandates/{ro_mandate["id"]}/followup', {
        "request_key": "deny-write-replan", "expected_version": 0, "enabled": True,
        "worker_id": "replan-cloud", "backend": "codex", "mode": "bounded_replan",
        "replan_authority": "write_workspace"})
    assert denied.status_code == 403 and denied.json()["detail"]["code"] == "ORGANIZATION_AUTHORITY_CEILING", denied.text

    # Configure bounded_replan (read_workspace ceiling, max 2 auto turns, accepted + blocked events) on write mandate.
    path = f'/mandates/{mandate["id"]}/followup'
    saved = call(people[0], "PUT", path, {
        "request_key": "replan-on", "expected_version": 0, "enabled": True,
        "worker_id": "replan-cloud", "backend": "codex", "model": "replan-model",
        "mode": "bounded_replan", "replan_authority": "read_workspace",
        "max_auto_turns": 2, "events": ["accepted", "blocked"]})
    assert saved.status_code == 200, saved.text
    assert saved.json()["mode"] == "bounded_replan" and saved.json()["max_auto_turns"] == 2

    # 1. Accepted work triggers bounded_replan turn with strictly scoped tools.
    w1 = dispatched(runtime, key="inbox-w1", project="org-backend")
    with app.state.SessionLocal() as db:
        db.get(WorkTaskHead, w1["task_head_id"]).review_state = "accepted"
        db.commit()
    assert tick(app) == 1
    # Simulated coordinator restart (empty cursor) must not duplicate the event.
    app.state.organization_followup_cursor = ""
    assert tick(app) == 0

    with app.state.SessionLocal() as db:
        sig1 = db.scalar(select(OrganizationSignal).where(OrganizationSignal.state == "followup"))
        job1 = db.scalar(select(Job).where(Job.namespace == sig1.note))
        tool_names = {t["function"]["name"] for t in loads_json(job1.payload_json, {})["tools"]}
        assert tool_names == {"list_objective_work", "read_project_work", "list_projects", "create_project_work"}
        turn1 = db.get(AssistantTurn, sig1.note)
        actor = load_delegated_actor(db, owner["space"]["space_id"], owner["user"]["id"])
        # Disallowed tools rejected even if invoked directly; allowed read + bounded create succeed at read_workspace ceiling.
        bad = assistant_service._tool(db, actor, turn1.thread_id, turn1.turn_id, turn1.lease_token, "apply_remote_patch",
            {"project_id": "org-backend", "path": "README.md", "patch": "x"})
        assert bad["status"] == "not_sent"
        listed = assistant_service._tool(db, actor, turn1.thread_id, turn1.turn_id, turn1.lease_token, "list_objective_work", {})
        assert any(item["task_head_id"] == w1["task_head_id"] for item in listed["work"])
        created = assistant_service._tool(db, actor, turn1.thread_id, turn1.turn_id, turn1.lease_token, "create_project_work", {
            "project_id": "org-frontend", "title": "自动推进前端核对", "brief": "依据后端已验收结果核对前端", "acceptance": ["核对完成"]})
        assert created["status"] == "queued"
        w2_head_id = created["work"]["task_head_id"]
        w2_link = db.scalar(select(OrganizationWorkLink).where(OrganizationWorkLink.task_head_id == w2_head_id))
        w2_steps = list(db.scalars(select(WorkStep).where(WorkStep.run_id == w2_link.run_id).order_by(WorkStep.sequence_hint)))
        assert all(loads_json(s.authority_policy_json, {})["ceiling"] == "read_workspace" for s in w2_steps)
        # Complete turn1 cleanly and add an unresolved blocked attention signal on w2.
        turn1.status, turn1.answer = "completed", "已创建前端核对任务。"
        db.add(OrganizationSignal(space_id=owner["space"]["space_id"], objective_id=goal["id"],
            mandate_id=mandate["id"], source_key="blocked-test:" + w2_head_id, source_version=1,
            task_head_id=w2_head_id, state="attention", note="repair_limit", created_by=owner["user"]["id"]))
        db.commit()

    # 2. Blocked attention signal triggers turn #2 (event_kind="blocked"), deduped across restart.
    assert tick(app) == 1
    app.state.organization_followup_cursor = ""
    assert tick(app) == 0

    # 3. Third event (w2 accepted) hits max_auto_turns=2 -> stops and records one followup_limit attention signal.
    with app.state.SessionLocal() as db:
        db.get(WorkTaskHead, w2_head_id).review_state = "accepted"
        db.commit()
    assert tick(app) == 0
    assert tick(app) == 0

    inbox = call(people[0], "GET", f'/mandates/{mandate["id"]}/followup/inbox')
    assert inbox.status_code == 200, inbox.text
    body = inbox.json()
    assert body["auto_turns_used"] == 2 and body["remaining_auto_turns"] == 0 and body["limit_reached"] is True
    assert {item["event_kind"] for item in body["items"]} == {"accepted", "blocked"}
    with app.state.SessionLocal() as db:
        assert db.query(OrganizationSignal).filter_by(state="attention", note="followup_limit").count() == 1
    owner_notifs = client.get("/api/notifications", headers=people[0][1]).json()["items"]
    assert any(item["notification_type"] == "organization_attention" and item["source_id"] == goal["id"] for item in owner_notifs)


def test_followup_dependency_ready_cursor_recovery_and_tool_guards(runtime, monkeypatch):
    from app import assistant_execution, assistant_service
    from app.assistant_execution_models import AssistantExecution
    from app.assistant_models import AssistantThread
    from app.core.json import dumps_json
    from app.core.resource_access import load_delegated_actor
    from app.core.settings_store import get_setting
    from app.organization_followup import CURSOR_SCOPE_ID, SCOPE

    people, goal, role, mandate = runtime
    client, _, owner = people[0]
    app = client.app
    app.state.settings.orchestration_v1_scheduler_enabled = True
    monkeypatch.setattr("app.assistant_work.get_settings", lambda: app.state.settings)
    with app.state.SessionLocal() as db:
        worker = Worker(worker_id="dep-cloud", space_id=owner["space"]["space_id"],
            machine_name="Dep compute", os="linux", token_hash="test-dep",
            reachable_backends_json='["codex"]', capabilities_json='{"assistant_inference_v1":true}',
            status="online", last_heartbeat_at=utcnow())
        db.add(worker)
        db.flush()
        grant_worker_creator(db, worker, owner["user"]["id"])
        db.commit()

    # Enable bounded_replan for dependency_ready events only (plus accepted by default).
    path = f'/mandates/{mandate["id"]}/followup'
    assert call(people[0], "PUT", path, {
        "request_key": "dep-replan-on", "expected_version": 0, "enabled": True,
        "worker_id": "dep-cloud", "backend": "codex", "mode": "bounded_replan",
        "replan_authority": "read_workspace", "max_auto_turns": 3,
        "events": ["accepted", "dependency_ready"]}).status_code == 200

    upstream = dispatched(runtime, key="dep-up", project="org-backend")
    downstream = dispatched(runtime, key="dep-down", project="org-frontend")
    with app.state.SessionLocal() as db:
        up_head = db.get(WorkTaskHead, upstream["task_head_id"])
        up_ver, up_run = up_head.version, up_head.current_run_id
    dep = call(people[0], "POST", f'/objectives/{goal["id"]}/dependencies', {
        "request_key": "dep-link", "expected_version": 1,
        "upstream_id": upstream["task_head_id"], "upstream_version": up_ver,
        "upstream_run_id": up_run, "downstream_id": downstream["task_head_id"]})
    assert dep.status_code == 200, dep.text
    assert tick(app) == 0

    with app.state.SessionLocal() as db:
        up_head = db.get(WorkTaskHead, upstream["task_head_id"])
        up_head.review_state = "accepted"
        up_head.updated_at = utcnow()
        db.commit()

    # Both upstream accepted and downstream dependency_ready queue once.
    assert tick(app) == 2
    with app.state.SessionLocal() as db:
        saved_cursors = get_setting(db, scope_type=SCOPE, scope_id=CURSOR_SCOPE_ID, key="state", default={})
        assert saved_cursors["accepted"] and saved_cursors["dependency_ready"]
    # Simulated full coordinator restart (wipe in-memory app.state cursors) recovers persisted cursors and does not duplicate.
    for attr in ("organization_followup_cursor", "organization_followup_blocked_cursor", "organization_followup_dependency_cursor"):
        if hasattr(app.state, attr):
            delattr(app.state, attr)
    assert tick(app) == 0
    assert app.state.organization_followup_dependency_cursor == saved_cursors["dependency_ready"]

    # Compromised inference result invoking a disallowed tool during bounded_replan fails closed in consume_result.
    with app.state.SessionLocal() as db:
        dep_sig = db.scalar(select(OrganizationSignal).where(
            OrganizationSignal.state == "followup",
            OrganizationSignal.source_key.like("dependency_ready:%")))
        assert dep_sig is not None
        turn = db.get(AssistantTurn, dep_sig.note)
        run = db.get(AssistantExecution, turn.turn_id)
        job = db.scalar(select(Job).where(Job.job_id == run.job_id))
        job.status = "succeeded"
        job.result_text = dumps_json({"message": {"role": "assistant", "content": "", "tool_calls": [{
            "id": "evil-call", "type": "function",
            "function": {"name": "apply_remote_patch", "arguments": '{"project_id":"org-backend","path":"x","patch":"y"}'},
        }]}})
        db.commit()
        with pytest.raises(HTTPException) as caught:
            assistant_execution.consume_result(db, turn, run)
        assert caught.value.detail["code"] == "ASSISTANT_TOOL_LIMIT"

    # Advisory mode and file_read_only turns reject list_objective_work and read_project_work.
    monkeypatch.setattr("app.remote_projects.authorization", lambda db, actor, pid, write=False, model=False: {
        "version": 1, "connection": "test-conn", "project_id": pid})
    with app.state.SessionLocal() as db:
        from app.assistant_work_models import AssistantWorkScope
        from app.core.settings_store import set_setting
        actor = load_delegated_actor(db, owner["space"]["space_id"], owner["user"]["id"])
        thread = AssistantThread(space_id=owner["space"]["space_id"], actor_id=actor.actor_id, title="ro-guard")
        db.add(thread)
        db.flush()
        ro_turn_id, ro_token = assistant_service.begin_turn(db, actor, thread.thread_id, {
            "request_key": "ro-file-only", "text": "read only", "allow_dispatch": False,
            "work": {"project_ids": ["org-backend"], "authority": "read_workspace", "file_read_only": True},
        }, commit=False)
        db.flush()
        for blocked_tool in ("list_objective_work", "read_project_work"):
            res = assistant_service._tool(db, actor, thread.thread_id, ro_turn_id, ro_token, blocked_tool, {})
            assert res["status"] == "not_sent"

        adv_thread = AssistantThread(space_id=owner["space"]["space_id"], actor_id=actor.actor_id, title="adv-guard")
        db.add(adv_thread)
        db.flush()
        adv_turn_id, adv_token = assistant_service.begin_turn(db, actor, adv_thread.thread_id, {
            "request_key": "adv-only", "text": "advisory", "allow_dispatch": False,
            "work": {"project_ids": ["org-backend"], "authority": "read_workspace", "objective_id": goal["id"], "mandate_id": mandate["id"]},
        }, commit=False)
        db.flush()
        work_scope = db.get(AssistantWorkScope, adv_turn_id)
        ctx = loads_json(work_scope.context_json, {})
        rule = get_setting(db, scope_type=SCOPE, scope_id=mandate["id"], key="rule", default={})
        rule["mode"] = "advisory"
        set_setting(db, scope_type=SCOPE, scope_id=mandate["id"], key="rule", value=rule)
        up_head = db.get(WorkTaskHead, upstream["task_head_id"])
        ctx["followup"] = {
            "mode": "advisory",
            "event_kind": "accepted",
            "rule_version": rule["version"],
            "mandate_id": mandate["id"],
            "task_head_id": upstream["task_head_id"],
            "run_id": up_run,
            "task_revision_id": up_head.current_task_revision_id,
            "projection_revision": up_head.projection_revision,
        }
        work_scope.context_json = dumps_json(ctx)
        db.flush()
        for blocked_tool in ("list_objective_work", "read_project_work", "create_project_work"):
            res = assistant_service._tool(db, actor, adv_thread.thread_id, adv_turn_id, adv_token, blocked_tool, {})
            assert res["status"] == "not_sent"
        db.rollback()


def test_followup_audit_hardening_inbox_revocation_mandate_revoke_and_stale_evidence(runtime, monkeypatch):
    from app.assistant_work_models import AssistantWorkScope
    from app.core.resource_access import load_delegated_actor
    from app.models import NotificationRecord, ProjectGrant
    from app.organization_followup import validate_source

    people, goal, role, mandate = runtime
    client, _, owner = people[0]
    app = client.app
    app.state.settings.orchestration_v1_scheduler_enabled = True
    monkeypatch.setattr("app.assistant_work.get_settings", lambda: app.state.settings)
    with app.state.SessionLocal() as db:
        worker = Worker(worker_id="audit-cloud", space_id=owner["space"]["space_id"],
            machine_name="Audit compute", os="linux", token_hash="test-audit",
            reachable_backends_json='["codex"]', capabilities_json='{"assistant_inference_v1":true}',
            status="online", last_heartbeat_at=utcnow())
        db.add(worker)
        db.flush()
        grant_worker_creator(db, worker, owner["user"]["id"])
        db.commit()

    path = f'/mandates/{mandate["id"]}/followup'
    assert call(people[0], "PUT", path, {
        "request_key": "audit-on", "expected_version": 0, "enabled": True,
        "worker_id": "audit-cloud", "backend": "codex", "mode": "bounded_replan",
        "replan_authority": "read_workspace", "max_auto_turns": 3,
        "events": ["accepted", "blocked", "dependency_ready"]}).status_code == 200

    upstream = dispatched(runtime, key="audit-up", project="org-backend")
    downstream = dispatched(runtime, key="audit-down", project="org-frontend")
    with app.state.SessionLocal() as db:
        up_head = db.get(WorkTaskHead, upstream["task_head_id"])
        up_ver, up_run = up_head.version, up_head.current_run_id
    assert call(people[0], "POST", f'/objectives/{goal["id"]}/dependencies', {
        "request_key": "audit-dep", "expected_version": 1,
        "upstream_id": upstream["task_head_id"], "upstream_version": up_ver,
        "upstream_run_id": up_run, "downstream_id": downstream["task_head_id"]}).status_code == 200
    with app.state.SessionLocal() as db:
        up_head = db.get(WorkTaskHead, upstream["task_head_id"])
        up_head.review_state = "accepted"
        up_head.updated_at = utcnow()
        db.add(OrganizationSignal(
            space_id=owner["space"]["space_id"], objective_id=goal["id"], mandate_id=mandate["id"],
            source_key="audit-blocked:" + downstream["task_head_id"], source_version=1,
            task_head_id=downstream["task_head_id"], state="attention", note="repair_limit",
            created_by=owner["user"]["id"]))
        db.commit()

    # Mandate concurrency cap (default 2) queues 2 turns first; completing them lets the 3rd event queue.
    assert tick(app) == 2
    with app.state.SessionLocal() as db:
        for turn in db.scalars(select(AssistantTurn)):
            turn.status = "completed"
        db.commit()
    assert tick(app) == 1

    # Defect #3: stale evidence in dependency_ready and blocked turns invalidates validate_source.
    with app.state.SessionLocal() as db:
        actor = load_delegated_actor(db, owner["space"]["space_id"], owner["user"]["id"])
        dep_sig = db.scalar(select(OrganizationSignal).where(
            OrganizationSignal.state == "followup", OrganizationSignal.source_key.like("dependency_ready:%")))
        blk_sig = db.scalar(select(OrganizationSignal).where(
            OrganizationSignal.state == "followup", OrganizationSignal.source_key.like("blocked:%")))
        assert dep_sig is not None and blk_sig is not None
        dep_ctx = loads_json(db.get(AssistantWorkScope, dep_sig.note).context_json, {})["followup"]
        validate_source(db, actor, dep_ctx)
        up_head = db.get(WorkTaskHead, upstream["task_head_id"])
        up_head.projection_revision += 1
        db.flush()
        with pytest.raises(HTTPException) as caught:
            validate_source(db, actor, dep_ctx)
        assert caught.value.detail["code"] == "ORGANIZATION_FOLLOWUP_CHANGED"
        up_head.projection_revision -= 1
        db.flush()

        blk_ctx = loads_json(db.get(AssistantWorkScope, blk_sig.note).context_json, {})["followup"]
        validate_source(db, actor, blk_ctx)
        down_head = db.get(WorkTaskHead, downstream["task_head_id"])
        down_head.review_state = "accepted"
        down_head.projection_revision += 1
        db.flush()
        with pytest.raises(HTTPException) as caught:
            validate_source(db, actor, blk_ctx)
        assert caught.value.detail["code"] == "ORGANIZATION_FOLLOWUP_CHANGED"
        down_head.review_state = "pending"
        down_head.projection_revision -= 1
        db.flush()
        db.rollback()

    # Defect #2: Revoking the mandate BEFORE a third event prevents followup_limit signal & team notification.
    assert call(people[0], "POST", f'/mandates/{mandate["id"]}/revoke', {
        "request_key": "audit-revoke-mandate", "expected_version": 1}).status_code == 200
    with app.state.SessionLocal() as db:
        down_head = db.get(WorkTaskHead, downstream["task_head_id"])
        down_head.review_state = "accepted"
        db.commit()
    assert tick(app) == 0
    with app.state.SessionLocal() as db:
        assert db.query(OrganizationSignal).filter_by(state="attention", note="followup_limit").count() == 0
        assert db.query(NotificationRecord).filter(
            NotificationRecord.transition_key.like("org:attention:followup-limit:%")).count() == 0

    # Defect #1a: unavailable inbox items do not leak task_head_id / turn_id when mandate revoked (scope fails).
    inbox_revoked_mandate = call(people[0], "GET", f'/mandates/{mandate["id"]}/followup/inbox')
    assert inbox_revoked_mandate.status_code == 200, inbox_revoked_mandate.text
    for item in inbox_revoked_mandate.json()["items"]:
        assert item["state"] == "unavailable"
        assert "task_head_id" not in item and "turn_id" not in item

    # Defect #1b: revoking project.read on any project of the objective returns 404 on /followup/inbox.
    with app.state.SessionLocal() as db:
        grant = db.scalar(select(ProjectGrant).where(
            ProjectGrant.project_id == "org-backend",
            ProjectGrant.user_id == owner["user"]["id"]))
        grant.state = "revoked"
        db.commit()
    assert call(people[0], "GET", f'/mandates/{mandate["id"]}/followup/inbox').status_code == 404
