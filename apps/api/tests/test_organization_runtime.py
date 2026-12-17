from datetime import timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.core.deps import Actor
from app.core.json import dumps_json, loads_json
from app.core.resource_access import load_delegated_actor
from app.models import AgentGrant, AgentProfile, ProjectGrant, WorkProject, WorkRunControl, WorkTaskHead, WorkStepLease, utcnow
from app.organization_models import OrganizationObjective, OrganizationWorkLink
from app.organization_runtime import work_guard
from app.work_graph_service import CreateWorkTaskCommand, WorkGraphActor, WorkGraphLimits, WorkGraphService
from test_organization import call, objective, responsibility, team  # noqa: F401


def graph_task(team, project_id="org-backend", key="task"):
    browser, _, owner = team[0]
    with browser.app.state.SessionLocal() as db:
        project = db.get(WorkProject, project_id)
        result = WorkGraphService(db, limits=WorkGraphLimits()).create_task(WorkGraphActor(owner["space"]["space_id"], "user", owner["user"]["id"]),
            CreateWorkTaskCommand(key, project_id, project.graph_version, "实现接口", "实现并保留证据", ("检查接口",)))
        db.commit()
        return result.task_head_id


def link(team, goal, role, head, version, person=0):
    result = call(team[person], "POST", f'/objectives/{goal["id"]}/work', {"request_key": "link-" + head,
        "expected_version": version, "responsibility_id": role["id"], "task_head_id": head})
    assert result.status_code == 200, result.text
    return result.json()


def observed(team, goal):
    detail = call(team[0], "GET", "/objectives/" + goal["id"]).json()
    return [{"task_head_id": w["task_head_id"], "version": w["task_version"], "projection_revision": w["projection_revision"],
        "run_id": w["current_run_id"]} for w in detail["work"]]


def test_mixed_project_grants_allow_each_member_to_link_own_work(team):
    goal = call(team[0], "POST", "/objectives", objective()).json()
    role = responsibility(team)
    backend, frontend = graph_task(team), graph_task(team, "org-frontend", "frontend")
    with team[0][0].app.state.SessionLocal() as db:
        for index, other_project in ((1, "org-frontend"), (2, "org-backend")):
            grant = db.scalar(select(ProjectGrant).where(ProjectGrant.project_id == other_project,
                ProjectGrant.user_id == team[index][2]["user"]["id"]))
            grant.capabilities_json = dumps_json(["project.read", "work.review"])
        db.commit()
    link(team, goal, role, backend, 1, person=1)
    link(team, goal, role, frontend, 2, person=2)
    assert len(call(team[0], "GET", "/objectives/" + goal["id"]).json()["work"]) == 2


def test_goal_change_requires_explicit_revalidation_of_accepted_work(team):
    goal = call(team[0], "POST", "/objectives", objective()).json()
    role = responsibility(team)
    heads = [graph_task(team), graph_task(team, "org-frontend", "frontend")]
    for index, head in enumerate(heads):
        link(team, goal, role, head, index + 1)
    with team[0][0].app.state.SessionLocal() as db:
        for head in heads:
            row = db.get(WorkTaskHead, head); row.review_state = "accepted"; row.version += 1
        db.commit()
    updated = call(team[0], "PUT", "/objectives/" + goal["id"], objective("revise", expected_version=3, criteria=["检查兼容性"])).json()
    evidence = observed(team, goal)
    payload = {"request_key": "accept", "expected_version": updated["version"], "kind": "accept", "note": "接受结果",
        "task_head_ids": heads, "observed_work": sorted(evidence, key=lambda r: r["task_head_id"])}
    assert call(team[0], "POST", f'/objectives/{goal["id"]}/decisions', payload).status_code == 409
    adopted = call(team[0], "POST", f'/objectives/{goal["id"]}/decisions', {**payload, "request_key": "adopt", "kind": "adopt"})
    assert adopted.status_code == 200, adopted.text
    result = call(team[0], "POST", f'/objectives/{goal["id"]}/decisions', {**payload, "request_key": "accept-new", "expected_version": adopted.json()["version"]})
    assert result.status_code == 200 and result.json()["state"] == "achieved", result.text


def test_stale_evidence_rejected_even_if_goal_unchanged(team):
    goal = call(team[0], "POST", "/objectives", objective()).json()
    role = responsibility(team); head_id = graph_task(team)
    link(team, goal, role, head_id, 1)
    with team[0][0].app.state.SessionLocal() as db:
        head = db.get(WorkTaskHead, head_id); head.review_state = "accepted"; db.commit()
    evidence = observed(team, goal)
    with team[0][0].app.state.SessionLocal() as db:
        head = db.get(WorkTaskHead, head_id); head.version += 1; db.commit()
    result = call(team[0], "POST", f'/objectives/{goal["id"]}/decisions', {"request_key": "stale", "expected_version": 2,
        "kind": "accept", "note": "旧页面", "task_head_ids": [head_id], "observed_work": evidence})
    assert result.status_code == 409 and result.json()["detail"]["code"] == "ORGANIZATION_EVIDENCE_CHANGED"


@pytest.fixture
def runtime(team, monkeypatch):
    browser, headers, owner = team[0]
    settings = browser.app.state.settings
    monkeypatch.setattr("app.organization_runtime.get_settings", lambda: settings)
    for flag in ("work_graph_v2_api_enabled", "work_graph_v2_canonical_writes_enabled", "orchestration_v1_api_enabled", "orchestration_v1_writes_enabled"):
        setattr(settings, flag, True)
    # The fixture leaves the background scheduler off: tests explicitly control claims.
    for path in ("user", "projects/org-backend", "projects/org-frontend"):
        result = browser.put("/api/privacy/v1/model-context/" + path, headers=headers, json={"expected_version": 0, "allow_model_send": True})
        assert result.status_code == 200, result.text
    goal = call(team[0], "POST", "/objectives", objective()).json()
    role = responsibility(team)
    space_id = owner["space"]["space_id"]
    assigned = call(team[0], "POST", f'/responsibilities/{role["id"]}/assignments', {"request_key": "own-role", "expected_version": 1,
        "user_id": owner["user"]["id"]}).json()
    accepted = call(team[0], "POST", f'/assignments/{assigned["id"]}/accept', {"request_key": "accept-own-role", "expected_version": 2})
    assert accepted.status_code == 200, accepted.text
    with browser.app.state.SessionLocal() as db:
        for pid_name, display_name, provider, roles, ceiling in (
            ("org-team-agent", "Team agent", "codex", '["implementer","reviewer","researcher","planner","verifier"]', "write_workspace"),
            ("org-team-reviewer", "Team reviewer", "claude", '["reviewer"]', "read_workspace"),
        ):
            profile = AgentProfile(profile_id=pid_name, space_id=space_id, display_name=display_name, owner_type="space",
                provider=provider, worker_selector_json='{"worker_ids":[]}', capabilities_json='[]',
                allowed_roles_json=roles, max_concurrency=2, status="ready", created_by=owner["user"]["id"])
            db.add(profile); db.flush()
            for pid in ("org-backend", "org-frontend"):
                db.add(AgentGrant(space_id=space_id, profile_id=profile.profile_id, scope_type="project", scope_key="project:" + pid,
                    project_id=pid, allowed_roles_json=roles, authority_ceiling=ceiling,
                    created_by=owner["user"]["id"]))
        db.commit()
    configured = call(team[0], "PUT", "", {"request_key": "enable", "expected_version": 0, "state": "running"})
    assert configured.status_code == 200, configured.text
    result = call(team[0], "POST", f'/objectives/{goal["id"]}/mandates', {"request_key": "mandate", "expected_version": 1,
        "responsibility_id": role["id"], "project_ids": ["org-backend", "org-frontend"],
        "profile_ids": ["org-team-agent", "org-team-reviewer"], "authority": "write_workspace"})
    assert result.status_code == 200, result.text
    return team, goal, role, result.json()


def dispatched(runtime, key="backend", project="org-backend"):
    team, goal, _, mandate = runtime
    response = call(team[0], "POST", f'/objectives/{goal["id"]}/dispatch', {"request_key": key, "expected_version": 1,
        "mandate_id": mandate["id"], "project_id": project, "title": "实现接口", "brief": "实现并验证接口兼容",
        "acceptance": ["兼容性检查通过"], "source_key": key})
    assert response.status_code == 200, response.text
    return response.json()


def test_mandated_checks_are_frozen_read_only_and_retained_on_repair(runtime):
    from app.models import WorkStep, WorkTaskRevision
    from app.organization_runtime import run_organization_tick
    team, goal, _, mandate = runtime
    app = team[0][0].app
    body = {"request_key": "auto", "expected_version": 1, "mandate_id": mandate["id"],
            "project_id": "org-backend", "title": "Git", "brief": "Format", "source_key": "auto",
            "acceptance": ["Formatting"], "verification_contract": {"criterion-1": "git_diff"}}
    path = f'/objectives/{goal["id"]}/dispatch'
    invalid = call(team[0], "POST", path, {**body, "verification_contract": {"criterion-1": "shell"}})
    assert invalid.status_code == 422
    response = call(team[0], "POST", path, body)
    assert response.status_code == 200, response.text
    assert call(team[0], "POST", path, body).json() == response.json()
    with app.state.SessionLocal() as db:
        head = db.get(WorkTaskHead, response.json()["task_head_id"])
        head.execution_state, head.review_state = "failed", "rejected"
        db.commit()
    assert run_organization_tick(app) == 1
    with app.state.SessionLocal() as db:
        links = db.query(OrganizationWorkLink).all()
        assert len(links) == 2
        for link in links:
            head = db.get(WorkTaskHead, link.task_head_id)
            revision = db.get(WorkTaskRevision, head.current_task_revision_id)
            assert loads_json(revision.acceptance_criteria_json, [])[0]["check"] == "git_diff"
            verify = db.query(WorkStep).filter_by(run_id=head.current_run_id, kind="test").one()
            assert loads_json(verify.authority_policy_json, {})["ceiling"] == "read_workspace"


def test_mandated_work_uses_existing_run_and_deduplicates(runtime):
    team, goal, _, _ = runtime
    first = dispatched(runtime)
    assert dispatched(runtime) == first
    with team[0][0].app.state.SessionLocal() as db:
        assert db.query(WorkRunControl).count() == 1
        head = db.get(WorkTaskHead, first["task_head_id"])
        assert head.current_run_id == first["run_id"]
        assert work_guard(db, head.space_id, head.task_head_id, profile_id="org-team-agent") is not None
        with pytest.raises(HTTPException):
            work_guard(db, head.space_id, head.task_head_id, profile_id="unselected-agent")


@pytest.mark.parametrize("change", ["revoke", "expire", "project-regrant", "pause"])
def test_authority_changes_stop_existing_work_and_do_not_revive(runtime, change):
    team, goal, _, authorization = runtime
    first = dispatched(runtime)
    from app.organization_models import OrganizationMandate, OrganizationSettings
    with team[0][0].app.state.SessionLocal() as db:
        head = db.get(WorkTaskHead, first["task_head_id"])
        if change == "revoke":
            db.get(OrganizationMandate, authorization["id"]).version += 1
        elif change == "expire":
            db.get(OrganizationMandate, authorization["id"]).expires_at = utcnow() - timedelta(seconds=1)
        elif change == "pause":
            db.get(OrganizationSettings, head.space_id).state = "paused"
        else:
            grant = db.scalar(select(ProjectGrant).where(ProjectGrant.project_id == "org-backend",
                ProjectGrant.user_id == team[0][2]["user"]["id"]))
            grant.version += 2
        db.commit()
        with pytest.raises(HTTPException):
            work_guard(db, head.space_id, head.task_head_id)


def test_cross_project_dependency_waits_for_bound_content_and_prevents_cycles(runtime):
    team, goal, _, _ = runtime
    upstream = dispatched(runtime)
    downstream = dispatched(runtime, "frontend", "org-frontend")
    with team[0][0].app.state.SessionLocal() as db:
        head = db.get(WorkTaskHead, upstream["task_head_id"])
        version, run_id = head.version, head.current_run_id
    dep = call(team[0], "POST", f'/objectives/{goal["id"]}/dependencies', {"request_key": "dependency", "expected_version": 1,
        "upstream_id": upstream["task_head_id"], "downstream_id": downstream["task_head_id"], "upstream_version": version, "upstream_run_id": run_id})
    assert dep.status_code == 200, dep.text
    with team[0][0].app.state.SessionLocal() as db:
        head = db.get(WorkTaskHead, downstream["task_head_id"])
        with pytest.raises(HTTPException):
            work_guard(db, head.space_id, head.task_head_id)
        source = db.get(WorkTaskHead, upstream["task_head_id"]); source.review_state = "accepted"; source.version += 1
        db.commit()
        assert work_guard(db, head.space_id, head.task_head_id) is not None
    reverse = call(team[0], "POST", f'/objectives/{goal["id"]}/dependencies', {"request_key": "reverse", "expected_version": 1,
        "upstream_id": downstream["task_head_id"], "downstream_id": upstream["task_head_id"], "upstream_version": 2,
        "upstream_run_id": downstream["run_id"]})
    assert reverse.status_code == 409


def test_rejected_work_replay_creates_one_bounded_repair_and_keeps_original(runtime):
    team, goal, _, _ = runtime
    from app.organization_runtime import run_organization_tick
    from app.organization_models import OrganizationSignal
    first = dispatched(runtime)
    app = team[0][0].app
    with app.state.SessionLocal() as db:
        head = db.get(WorkTaskHead, first["task_head_id"]); head.execution_state = "failed"; head.review_state = "rejected"; db.commit()
    assert run_organization_tick(app) == 1
    assert run_organization_tick(app) == 0
    with app.state.SessionLocal() as db:
        original = db.get(OrganizationWorkLink, first["id"])
        assert original.superseded_by
        assert db.get(WorkTaskHead, first["task_head_id"]).execution_state == "failed"
        replacement = db.get(OrganizationWorkLink, original.superseded_by)
        assert replacement.objective_id == goal["id"]
        assert db.query(OrganizationSignal).count() == 1
        db.get(OrganizationObjective, goal["id"]).max_repairs = 1
        db.get(WorkTaskHead, replacement.task_head_id).execution_state = "failed"
        db.get(WorkTaskHead, replacement.task_head_id).review_state = "rejected"; db.commit()
    assert run_organization_tick(app) == 0
    with app.state.SessionLocal() as db:
        assert db.query(OrganizationWorkLink).count() == 2
        assert db.query(OrganizationSignal).filter_by(state="attention").count() == 1


def test_changed_source_payload_is_rejected_instead_of_returning_old_work(runtime):
    team, goal, _, authorization = runtime
    dispatched(runtime)
    response = call(team[0], "POST", f'/objectives/{goal["id"]}/dispatch', {"request_key": "different-request", "expected_version": 1,
        "mandate_id": authorization["id"], "project_id": "org-backend", "title": "不同工作", "brief": "新的目标",
        "acceptance": ["不同验收"], "source_key": "backend"})
    assert response.status_code == 409 and response.json()["detail"]["code"] == "ORGANIZATION_SOURCE_CONFLICT"


def test_confirmed_responsibility_transfer_revokes_outgoing_mandate(runtime):
    team, goal, role, _ = runtime
    first = dispatched(runtime)
    proposed = call(team[0], "POST", f'/responsibilities/{role["id"]}/assignments', {"request_key": "transfer", "expected_version": 3,
        "user_id": team[1][2]["user"]["id"]})
    assert proposed.status_code == 200, proposed.text
    with team[0][0].app.state.SessionLocal() as db:
        assert work_guard(db, team[0][2]["space"]["space_id"], first["task_head_id"]) is not None
    accepted = call(team[1], "POST", f'/assignments/{proposed.json()["id"]}/accept', {"request_key": "take-over", "expected_version": 4})
    assert accepted.status_code == 200, accepted.text
    with team[0][0].app.state.SessionLocal() as db:
        with pytest.raises(HTTPException):
            work_guard(db, team[0][2]["space"]["space_id"], first["task_head_id"])


def test_recovered_work_after_scan_does_not_create_repair(runtime, monkeypatch):
    team, _, _, _ = runtime
    from app.organization_runtime import run_organization_tick
    from contextlib import contextmanager
    first = dispatched(runtime)
    app = team[0][0].app
    factory = app.state.SessionLocal
    with factory() as db:
        db.get(WorkTaskHead, first["task_head_id"]).execution_state = "failed"; db.commit()
    calls = 0
    @contextmanager
    def changed_factory():
        nonlocal calls
        calls += 1
        if calls == 2:
            with factory() as db:
                head = db.get(WorkTaskHead, first["task_head_id"])
                head.execution_state, head.review_state = "succeeded", "accepted"; head.version += 1; db.commit()
        with factory() as db:
            yield db
    monkeypatch.setattr(app.state, "SessionLocal", changed_factory)
    assert run_organization_tick(app) == 0
    with factory() as db:
        assert db.query(OrganizationWorkLink).count() == 1


def test_member_rework_feedback_enters_existing_bounded_repair_loop(runtime):
    team, goal, _, _ = runtime
    from app.organization_runtime import run_organization_tick
    from app.organization_models import OrganizationSignal
    first = dispatched(runtime)
    with team[0][0].app.state.SessionLocal() as db:
        head = db.get(WorkTaskHead, first["task_head_id"]); head.execution_state = "succeeded"; head.review_state = "accepted"; db.commit()
    result = call(team[1], "POST", f'/objectives/{goal["id"]}/decisions', {"request_key": "member-feedback", "expected_version": 1,
        "kind": "rework", "note": "需要补充手机上的错误状态", "task_head_ids": [first["task_head_id"]], "observed_work": observed(team, goal)})
    assert result.status_code == 200, result.text
    assert run_organization_tick(team[0][0].app) == 1
    assert run_organization_tick(team[0][0].app) == 0
    with team[0][0].app.state.SessionLocal() as db:
        feedback = db.query(OrganizationSignal).filter_by(created_by=team[1][2]["user"]["id"]).one()
        assert feedback.state == "queued" and feedback.result_link_id


def test_target_read_context_reauthorization_cannot_revive_old_mandate(runtime):
    team, goal, _, _ = runtime
    first = dispatched(runtime)
    browser, headers, _ = team[0]
    # This project is shared goal context even when a work item executes elsewhere.
    disabled = browser.put('/api/privacy/v1/model-context/projects/org-frontend', headers=headers,
        json={'expected_version': 1, 'allow_model_send': False})
    assert disabled.status_code == 200
    restored = browser.put('/api/privacy/v1/model-context/projects/org-frontend', headers=headers,
        json={'expected_version': 2, 'allow_model_send': True})
    assert restored.status_code == 200
    with browser.app.state.SessionLocal() as db:
        with pytest.raises(HTTPException):
            work_guard(db, team[0][2]['space']['space_id'], first['task_head_id'])


@pytest.mark.parametrize("stale", [False, True])
def test_dependency_is_bound_atomically_when_work_is_created(runtime, stale):
    team, goal, _, authorization = runtime
    upstream = dispatched(runtime)
    evidence = observed(team, goal)
    with team[0][0].app.state.SessionLocal() as db:
        if stale:
            db.get(WorkTaskHead, upstream["task_head_id"]).version += 1
            db.commit()
    response = call(team[0], "POST", f'/objectives/{goal["id"]}/dispatch', {"request_key": "dependent-create",
        "expected_version": 1, "mandate_id": authorization["id"], "project_id": "org-frontend", "title": "集成接口",
        "brief": "在后端接口通过验收后集成", "acceptance": ["接口兼容"], "source_key": "dependent-create", "depends_on": evidence})
    with team[0][0].app.state.SessionLocal() as db:
        if stale:
            assert response.status_code == 409, response.text
            assert db.query(OrganizationWorkLink).count() == db.query(WorkTaskHead).count() == 1
        else:
            assert response.status_code == 200, response.text
            with pytest.raises(HTTPException, match="DEPENDENCY"):
                work_guard(db, goal["space_id"], response.json()["task_head_id"])


def test_conflicted_adoption_does_not_commit_link_mutations(runtime, monkeypatch):
    team, goal, _, _ = runtime
    work = dispatched(runtime)
    with team[0][0].app.state.SessionLocal() as db:
        db.get(WorkTaskHead, work["task_head_id"]).review_state = "accepted"
        db.commit()
    revised = call(team[0], "PUT", "/objectives/" + goal["id"], objective("revise", expected_version=1,
        criteria=["补充集成验证"])).json()
    def fail_cas(*args):
        raise HTTPException(409, detail={"code": "ORGANIZATION_VERSION_CONFLICT", "message": "concurrent write"})
    monkeypatch.setattr("app.organization.cas", fail_cas)
    response = call(team[0], "POST", f'/objectives/{goal["id"]}/decisions', {"request_key": "adopt-conflict",
        "expected_version": revised["version"], "kind": "adopt", "note": "采用旧成果", "task_head_ids": [work["task_head_id"]],
        "observed_work": observed(team, goal)})
    assert response.status_code == 409 and response.json()["detail"].get("conflict_id"), response.text
    with team[0][0].app.state.SessionLocal() as db:
        assert db.query(OrganizationWorkLink).one().objective_version == 1
        assert db.get(OrganizationObjective, goal["id"]).content_version == 2


def test_mandate_and_dispatch_require_independent_reviewer_availability(runtime):
    team, goal, role, _ = runtime
    browser, _, owner = team[0]
    space_id = owner["space"]["space_id"]
    with browser.app.state.SessionLocal() as db:
        specs = [
            ("impl-only-a", '["implementer","planner","verifier"]', '["implementer","planner","verifier"]', "write_workspace", "ready"),
            ("impl-only-b", '["implementer","planner","verifier"]', '["implementer","planner","verifier"]', "write_workspace", "ready"),
            ("impl-no-planner", '["implementer","verifier"]', '["implementer","verifier"]', "write_workspace", "ready"),
            ("impl-no-verifier", '["implementer","planner"]', '["implementer","planner"]', "write_workspace", "ready"),
            ("rev-only-a", '["reviewer"]', '["reviewer"]', "read_workspace", "ready"),
            ("rev-only-b", '["reviewer"]', '["reviewer"]', "read_workspace", "ready"),
            ("rev-offline", '["reviewer"]', '["reviewer"]', "read_workspace", "offline"),
            ("rev-narrow-grant", '["implementer","reviewer","verifier"]', '["implementer","verifier"]', "write_workspace", "ready"),
        ]
        for pid_name, profile_roles, grant_roles, ceiling, status in specs:
            db.add(AgentProfile(profile_id=pid_name, space_id=space_id, display_name=pid_name, owner_type="space",
                provider="claude", worker_selector_json='{"worker_ids":[]}', capabilities_json='[]',
                allowed_roles_json=profile_roles, max_concurrency=1, status=status, created_by=owner["user"]["id"]))
            db.flush()
            db.add(AgentGrant(space_id=space_id, profile_id=pid_name, scope_type="project",
                scope_key="project:org-backend", project_id="org-backend", allowed_roles_json=grant_roles,
                authority_ceiling=ceiling, created_by=owner["user"]["id"]))
        db.commit()

    def make_mandate(key, profile_ids, authority="write_workspace", extra=None):
        body = {"request_key": key, "expected_version": 1, "responsibility_id": role["id"],
            "project_ids": ["org-backend"], "profile_ids": profile_ids, "authority": authority, **(extra or {})}
        return call(team[0], "POST", f'/objectives/{goal["id"]}/mandates', body)

    # 1. Single profile cannot satisfy independent review.
    r1 = make_mandate("single-profile", ["org-team-agent"])
    assert r1.status_code == 422 and r1.json()["detail"]["code"] == "ORGANIZATION_REVIEWER_UNAVAILABLE", r1.text

    # 2. Two implementer-only profiles have no reviewer.
    r2 = make_mandate("no-reviewer", ["impl-only-a", "impl-only-b"])
    assert r2.status_code == 422 and r2.json()["detail"]["code"] == "ORGANIZATION_REVIEWER_UNAVAILABLE", r2.text

    # 3. Two reviewer-only profiles have no executor.
    r3 = make_mandate("no-executor", ["rev-only-a", "rev-only-b"], authority="read_workspace")
    assert r3.status_code == 422 and r3.json()["detail"]["code"] == "ORGANIZATION_REVIEWER_UNAVAILABLE", r3.text

    # 4. Reviewer role narrowed out by project AgentGrant must be rejected.
    r4 = make_mandate("grant-narrowed", ["impl-only-a", "rev-narrow-grant"])
    assert r4.status_code == 422 and r4.json()["detail"]["code"] == "ORGANIZATION_REVIEWER_UNAVAILABLE", r4.text

    # 4b. read_workspace requires planner (not implementer-only); write_workspace requires verifier; offline reviewer is unschedulable.
    r4b = make_mandate("read-no-planner", ["impl-no-planner", "rev-only-a"], authority="read_workspace")
    assert r4b.status_code == 422 and r4b.json()["detail"]["code"] == "ORGANIZATION_REVIEWER_UNAVAILABLE", r4b.text
    r4c = make_mandate("write-no-verifier", ["impl-no-verifier", "rev-only-a"], authority="write_workspace")
    assert r4c.status_code == 422 and r4c.json()["detail"]["code"] == "ORGANIZATION_REVIEWER_UNAVAILABLE", r4c.text
    r4d = make_mandate("offline-reviewer", ["impl-only-a", "rev-offline"], authority="write_workspace")
    assert r4d.status_code == 422 and r4d.json()["detail"]["code"] == "ORGANIZATION_REVIEWER_UNAVAILABLE", r4d.text

    # 5. Valid executor + independent reviewer pair succeeds, and sole READY reviewer is reserved even if an offline reviewer exists.
    ok = make_mandate("valid-pair", ["org-team-agent", "impl-only-a", "rev-offline"])
    assert ok.status_code == 200, ok.text
    work = dispatched((team, goal, role, ok.json()), key="sole-reviewer-pair")
    with browser.app.state.SessionLocal() as db:
        head = db.get(WorkTaskHead, work["task_head_id"])
        # impl-only-a can execute; org-team-agent (the sole ready reviewer) is reserved for reviewer.
        assert work_guard(db, space_id, head.task_head_id, profile_id="impl-only-a", role="implementer") is not None
        assert work_guard(db, space_id, head.task_head_id, profile_id="org-team-agent", role="reviewer") is not None
        with pytest.raises(HTTPException) as exc:
            work_guard(db, space_id, head.task_head_id, profile_id="org-team-agent", role="implementer")
        assert exc.value.detail["code"] == "ORGANIZATION_PROFILE_ROLES"

    # 6. Pre-existing single-profile mandate in DB is still blocked at dispatch before creating work.
    from app.organization_models import OrganizationMandate
    with browser.app.state.SessionLocal() as db:
        legacy = db.get(OrganizationMandate, ok.json()["id"])
        legacy.profile_ids_json = dumps_json(["org-team-agent"])
        saved_auth = loads_json(legacy.authorization_json, {})
        saved_auth["resources"]["profiles"] = [p for p in saved_auth["resources"]["profiles"] if p["id"] == "org-team-agent"]
        # Recompute exact authorization_json so mandate() passes while reviewer pre-check catches the 1-profile pool.
        from app.organization_runtime import mandate_authorization
        from app.organization_models import OrganizationObjective as Obj, OrganizationResponsibility as Resp
        actor = load_delegated_actor(db, space_id, owner["user"]["id"])
        legacy.authorization_json = dumps_json(mandate_authorization(
            db, actor, db.get(Obj, goal["id"]), db.get(Resp, role["id"]), ["org-backend"], ["org-team-agent"]
        ))
        db.commit()
    before_links = None
    with browser.app.state.SessionLocal() as db:
        before_links = db.query(OrganizationWorkLink).count()
    blocked = call(team[0], "POST", f'/objectives/{goal["id"]}/dispatch', {"request_key": "legacy-single",
        "expected_version": 1, "mandate_id": ok.json()["id"], "project_id": "org-backend",
        "title": "旧单配置派工", "brief": "不应卡在等待审查", "acceptance": ["检查"], "source_key": "legacy-single"})
    assert blocked.status_code == 422 and blocked.json()["detail"]["code"] == "ORGANIZATION_REVIEWER_UNAVAILABLE", blocked.text
    with browser.app.state.SessionLocal() as db:
        assert db.query(OrganizationWorkLink).count() == before_links
