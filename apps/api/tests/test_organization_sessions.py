from datetime import timedelta

from sqlalchemy import select

from app import organization_sessions
from app.assistant_models import AssistantReference, AssistantThread, AssistantTurn
from app.assistant_work_models import AssistantWorkScope
from app.core.json import dumps_json
from app.models import ProjectGrant, utcnow
from app.organization_models import OrganizationRevision
from test_organization import call, objective, team  # noqa: F401
from test_organization_runtime import runtime, dispatched  # noqa: F401


def conversation(team, goal, count=1, identifier="shared-thread", private=False, *, person=0, authority="read_workspace"):
    browser, _, owner = team[person]
    with browser.app.state.SessionLocal() as db:
        db.add(AssistantThread(thread_id=identifier, space_id=owner["space"]["space_id"], actor_id=owner["user"]["id"], title="任务讨论"))
        db.flush()
        if not private:
            db.add(OrganizationRevision(space_id=owner["space"]["space_id"], entity_kind="manager_thread", entity_id=identifier,
                version=1, content_json=dumps_json({"objective_id": goal["id"]}), created_by=owner["user"]["id"]))
        for index in range(count):
            turn = AssistantTurn(thread_id=identifier, request_key=str(index), request_sha256="a" * 64,
                text="完整内容" * 2500, answer="answer-" + str(index), status="completed", lease_token="test",
                lease_until=utcnow() + timedelta(minutes=5), created_at=utcnow() + timedelta(seconds=index))
            db.add(turn); db.flush()
            if not private:
                db.add(AssistantWorkScope(turn_id=turn.turn_id, context_json=dumps_json({"projects": {"org-backend": []},
                    "organization": {"objective_id": goal["id"]}, "authority": authority})))
        db.commit()
    return identifier


def enable(team, goal):
    base = f'/objectives/{goal["id"]}/sessions'
    response = call(team[0], "PUT", base + "/mode", {"request_key": "mode", "expected_version": 0, "enabled": True})
    assert response.status_code == 200, response.text
    return base


def test_full_conversation_pagination_private_exclusion_and_revocation(team):
    goal = call(team[0], "POST", "/objectives", objective()).json()
    session = conversation(team, goal, 53)
    conversation(team, goal, identifier="personal", private=True)
    base = enable(team, goal)
    assert call(team[1], "GET", base).json()["sessions"] == []
    shared = call(team[0], "PUT", base + f"/assistant/{session}/sharing", {"request_key": "share", "expected_version": 0, "shared": True})
    assert shared.status_code == 200, shared.text
    assert len(call(team[1], "GET", base).json()["sessions"]) == 1
    first = call(team[1], "GET", base + f"/assistant/{session}?limit=50")
    assert first.status_code == 200, first.text
    assert first.headers["cache-control"] == "no-store"
    assert len(first.json()["items"]) == 50 and first.json()["has_more"]
    assert len(first.json()["items"][0]["text"]) == 10000
    last = call(team[1], "GET", base + f'/assistant/{session}?after={first.json()["next_after"]}').json()
    assert len(last["items"]) == 3 and not last["has_more"] and last["items"][-1]["answer"] == "answer-52"
    assert call(team[1], "PUT", base + f"/assistant/{session}/sharing", {"request_key": "steal", "expected_version": 1, "shared": True}).status_code == 403
    assert call(team[1], "GET", base + "/assistant/personal").status_code == 404
    revoked = call(team[0], "PUT", base + f"/assistant/{session}/sharing", {"request_key": "revoke", "expected_version": 1, "shared": False})
    assert revoked.status_code == 200, revoked.text
    assert call(team[1], "GET", base + f"/assistant/{session}").status_code == 404


def test_regrant_cannot_resurrect_old_publication_and_scope_change_hides_goal(team):
    goal = call(team[0], "POST", "/objectives", objective()).json()
    session = conversation(team, goal)
    base = enable(team, goal)
    assert call(team[0], "PUT", base + f"/assistant/{session}/sharing", {"request_key": "share", "expected_version": 0, "shared": True}).status_code == 200
    with team[0][0].app.state.SessionLocal() as db:
        grant = db.scalar(select(ProjectGrant).where(ProjectGrant.project_id == "org-backend", ProjectGrant.user_id == team[0][2]["user"]["id"]))
        grant.version += 2; db.commit()
    assert call(team[1], "GET", base + f"/assistant/{session}").status_code == 403
    assert call(team[0], "PUT", base + f"/assistant/{session}/sharing", {"request_key": "reshare", "expected_version": 1, "shared": True}).status_code == 200
    with team[0][0].app.state.SessionLocal() as db:
        grant = db.scalar(select(ProjectGrant).where(ProjectGrant.project_id == "org-backend", ProjectGrant.user_id == team[1][2]["user"]["id"]))
        grant.state = "revoked"; db.commit()
    assert call(team[1], "GET", base).status_code == 404


def test_auto_share_only_includes_own_new_read_only_goal_sessions(team):
    goal = call(team[0], "POST", "/objectives", objective()).json()
    base = enable(team, goal)
    old = conversation(team, goal, identifier="before-consent")
    def set_auto(version, enabled):
        return call(team[0], "PUT", base + "/auto-share", {"request_key": f"auto-{version}",
            "expected_version": version, "enabled": enabled})
    assert set_auto(0, True).status_code == 200
    new = conversation(team, goal, identifier="after-consent")
    keep = conversation(team, goal, identifier="individual-exception")
    conversation(team, goal, identifier="private", private=True)
    conversation(team, goal, identifier="not-my-consent", person=2)
    conversation(team, goal, identifier="write-scope", authority="write_workspace")
    assert {item["id"]: item["automatic"] for item in call(team[1], "GET", base).json()["sessions"]} == {
        new: True, keep: True}
    assert call(team[1], "GET", base + f"/assistant/{new}").json()["items"][0]["text"] == "完整内容" * 2500
    assert call(team[0], "PUT", base + f"/assistant/{keep}/sharing",
        {"request_key": "stop-one", "expected_version": 0, "shared": False}).status_code == 200
    assert call(team[0], "PUT", base + f"/assistant/{old}/sharing",
        {"request_key": "publish-history", "expected_version": 0, "shared": True}).status_code == 200
    assert set_auto(1, False).status_code == 200
    assert call(team[1], "GET", base + f"/assistant/{new}").status_code == 404
    assert set_auto(2, True).status_code == 200
    fresh = conversation(team, goal, identifier="new-after-reenable")
    listed = {item["id"]: item["automatic"] for item in call(team[1], "GET", base).json()["sessions"]}
    assert listed == {old: False, fresh: True}
    with team[0][0].app.state.SessionLocal() as db:
        grant = db.scalar(select(ProjectGrant).where(ProjectGrant.project_id == "org-backend",
            ProjectGrant.user_id == team[0][2]["user"]["id"]))
        grant.version += 1
        db.commit()
    assert call(team[1], "GET", base + f"/assistant/{fresh}").status_code == 403
    assert call(team[0], "GET", base).json()["auto_share"]["needs_confirmation"] is True


def test_auto_share_rechecks_sources_after_reading_the_page(team, monkeypatch):
    goal = call(team[0], "POST", "/objectives", objective()).json()
    base = enable(team, goal)
    assert call(team[0], "PUT", base + "/auto-share", {"request_key": "auto", "expected_version": 0, "enabled": True}).status_code == 200
    session = conversation(team, goal)

    def restricted_source(db, actor, source, turn):
        db.add(AssistantReference(turn_id=turn.turn_id, resource_type="remote_project",
            resource_id="org-backend", authorization_json="{}"))
        db.flush()
        return [{"result": "PRIVATE REMOTE CONTENT"}]

    monkeypatch.setattr(organization_sessions, "tool_records", restricted_source)
    result = call(team[1], "GET", base + f"/assistant/{session}")
    assert result.status_code == 403
    assert "PRIVATE REMOTE CONTENT" not in result.text


def test_metadata_preserves_execution_content_version_but_acceptance_changes_it(team):
    goal = call(team[0], "POST", "/objectives", objective(state="paused")).json()
    edited = call(team[0], "PUT", "/objectives/" + goal["id"], objective("metadata", expected_version=1, title="新名称", priority=90)).json()
    assert edited["version"] == 2 and edited["content_version"] == 1
    assert edited["state"] == "paused"
    semantic = call(team[0], "PUT", "/objectives/" + goal["id"], objective("criteria", expected_version=2, criteria=["必须在断网恢复后通过"])).json()
    assert semantic["content_version"] == 2


def test_native_tools_are_complete_without_granting_machine_control(runtime):
    from app.core.resource_access import grant_worker_creator
    from app.models import AgentSession, AgentTimeline, RepositoryRef, Worker, WorkspaceBinding, WorkExecutionLink, WorkStep, WorkTaskHead
    team, goal, _, _ = runtime
    work = dispatched(runtime)
    browser, _, owner = team[0]
    space, user = owner["space"]["space_id"], owner["user"]["id"]
    with browser.app.state.SessionLocal() as db:
        worker = Worker(space_id=space, worker_id="private-pc", machine_name="PC", os="windows", token_hash="test")
        db.add(worker); db.flush(); grant_worker_creator(db, worker, user)
        db.add(RepositoryRef(repository_ref_id="repo", space_id=space, project_id="org-backend", remote_fingerprint="a" * 64,
            base_commit="b" * 40, created_by_actor_class="user", created_by_actor_id=user)); db.flush()
        db.add(WorkspaceBinding(space_id=space, workspace_binding_id="binding", project_id="org-backend", repository_ref_id="repo",
            worker_id="private-pc", workspace_root="E:/project", workspace_root_key="c" * 64, remote_fingerprint="a" * 64,
            observed_base_commit="b" * 40, created_by_actor_class="user", created_by_actor_id=user))
        session = AgentSession(space_id=space, session_id="native-shared", worker_id="private-pc", backend="codex",
            workspace_root="E:/project", project_name="Backend", runtime_session_ref="native-session", title="执行会话", status="ready")
        db.add(session)
        head = db.get(WorkTaskHead, work["task_head_id"])
        step = db.scalar(select(WorkStep).where(WorkStep.run_id == head.current_run_id).order_by(WorkStep.step_id))
        db.add(WorkExecutionLink(space_id=space, run_id=head.current_run_id, step_id=step.step_id, attempt_number=1,
            job_id="native-job", session_id=session.session_id, link_reason="execution"))
        db.add(AgentTimeline(space_id=space, session_id=session.session_id, seq=1, item_type="tool_result", tool_name="read_file",
            text="tool-output" * 1000, payload_json=dumps_json({"path": "source.py", "output": "complete output"})))
        db.commit()
    base = enable(team, goal)
    published = call(team[0], "PUT", base + "/native/native-shared/sharing", {"request_key": "native-share", "expected_version": 0, "shared": True})
    assert published.status_code == 200, published.text
    seen = call(team[1], "GET", base + "/native/native-shared")
    assert seen.status_code == 200, seen.text
    assert seen.json()["items"][0]["text"] == "tool-output" * 1000
    assert seen.json()["items"][0]["payload"]["output"] == "complete output"
    assert team[1][0].get('/api/sessions/native-shared/timeline', headers=team[1][1]).status_code == 404
