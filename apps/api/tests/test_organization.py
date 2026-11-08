"""Three independent accounts exercise organization truth and access boundaries."""
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from conftest import auth_headers, bootstrap_owner
from app.core.json import dumps_json
from app.core.resource_access import grant_project_creator
from app.models import ProjectGrant, SpaceMembership, WorkProject
from app.organization_models import OrganizationAssignment, OrganizationObjective, OrganizationRevision

PASSWORD = "Correct Horse Battery Staple 42"


@pytest.fixture
def team(client):
    client.app.state.settings.organization_enabled = True
    client.app.state.settings.rate_limit_enabled = False
    owner = bootstrap_owner(client)
    with ExitStack() as stack:
        people = [(client, auth_headers(owner), owner)]
        for label in ("backend", "frontend"):
            invite = client.post("/api/invites", headers=people[0][1], json={"email": label + "@example.com", "role": "operator"})
            assert invite.status_code == 200, invite.text
            browser = stack.enter_context(TestClient(client.app))
            joined = browser.post("/api/invites/accept", json={"invite_token": invite.json()["invite_token"],
                "email": label + "@example.com", "password": PASSWORD})
            assert joined.status_code == 200, joined.text
            people.append((browser, auth_headers(joined.json()), joined.json()))
        with client.app.state.SessionLocal() as db:
            for project_id in ("org-backend", "org-frontend"):
                project = WorkProject(project_id=project_id, space_id=owner["space"]["space_id"], name=project_id,
                    created_by=owner["user"]["id"])
                db.add(project); db.flush()
                for _, _, person in people:
                    grant_project_creator(db, project, person["user"]["id"])
            db.commit()
        yield people


def call(person, method, path="", payload=None):
    browser, headers, _ = person
    return browser.request(method, "/api/organization" + path, headers=headers, json=payload)


def objective(key="goal", **extra):
    return {"request_key": key, "expected_version": 0, "title": "手机可靠交付", "description": "跨项目交办",
        "criteria": ["两个项目集成通过"], "project_ids": ["org-backend", "org-frontend"], **extra}


def responsibility(team):
    result = call(team[0], "POST", "/responsibilities", {"request_key": "role", "expected_version": 0,
        "title": "工程交付", "description": "负责跨项目结果", "project_ids": ["org-backend", "org-frontend"]})
    assert result.status_code == 200, result.text
    return result.json()


def test_feature_disabled_and_old_spaces_stay_usable(client):
    owner = bootstrap_owner(client)
    assert client.get("/api/organization", headers=auth_headers(owner)).status_code == 404
    assert client.get("/api/spaces", headers=auth_headers(owner)).status_code == 200


def test_three_separate_logins_share_goal_and_actor_scoped_receipts(team):
    created = call(team[0], "POST", "/objectives", objective())
    assert created.status_code == 200, created.text
    for person in team:
        overview = call(person, "GET").json()
        assert overview["objectives"][0]["id"] == created.json()["id"]
        assert len(overview["members"]) == 3
    assert call(team[0], "POST", "/objectives", objective()).json() == created.json()
    second = call(team[1], "POST", "/objectives", objective())
    assert second.status_code == 200 and second.json()["id"] != created.json()["id"]


def test_concurrent_edit_rejects_lost_update_and_keeps_revisions(team):
    row = call(team[0], "POST", "/objectives", objective()).json()
    def revise(index):
        return call(team[index], "PUT", "/objectives/" + row["id"], objective("edit-" + str(index),
            expected_version=1, title="成员 " + str(index) + " 的建议"))
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(revise, [1, 2]))
    assert sorted(r.status_code for r in responses) == [200, 409], [r.text for r in responses]
    with team[0][0].app.state.SessionLocal() as db:
        assert db.get(OrganizationObjective, row["id"]).version == 2
        assert db.query(OrganizationRevision).filter_by(entity_id=row["id"]).count() == 2


def test_cross_person_handoff_requires_receiver_and_preserves_old_owner(team):
    role = responsibility(team)
    proposed = call(team[0], "POST", f'/responsibilities/{role["id"]}/assignments', {
        "request_key": "first", "expected_version": 1, "user_id": team[1][2]["user"]["id"], "checkpoint": "接口已整理"})
    assert proposed.status_code == 200, proposed.text
    first = proposed.json()
    assert call(team[2], "POST", f'/assignments/{first["id"]}/accept', {"request_key": "wrong", "expected_version": 2}).status_code == 404
    accepted = call(team[1], "POST", f'/assignments/{first["id"]}/accept', {"request_key": "accept", "expected_version": 2})
    assert accepted.status_code == 200, accepted.text
    retry = call(team[1], "POST", f'/assignments/{first["id"]}/accept', {"request_key": "accept", "expected_version": 2})
    assert retry.json() == accepted.json()
    next_one = call(team[0], "POST", f'/responsibilities/{role["id"]}/assignments', {
        "request_key": "transfer", "expected_version": 3, "user_id": team[2][2]["user"]["id"], "checkpoint": "继续验收接口"}).json()
    with team[0][0].app.state.SessionLocal() as db:
        assert db.get(OrganizationAssignment, first["id"]).state == "active"
    result = call(team[2], "POST", f'/assignments/{next_one["id"]}/accept', {"request_key": "accept", "expected_version": 4})
    assert result.status_code == 200, result.text
    with team[0][0].app.state.SessionLocal() as db:
        assert db.get(OrganizationAssignment, first["id"]).state == "ended"
        assert db.get(OrganizationAssignment, next_one["id"]).state == "active"


def test_project_revocation_hides_goal_and_pending_handoff(team):
    row = call(team[0], "POST", "/objectives", objective()).json()
    role = responsibility(team)
    assigned = call(team[0], "POST", f'/responsibilities/{role["id"]}/assignments', {
        "request_key": "assign", "expected_version": 1, "user_id": team[1][2]["user"]["id"]}).json()
    with team[0][0].app.state.SessionLocal() as db:
        grant = db.scalar(select(ProjectGrant).where(ProjectGrant.project_id == "org-backend",
            ProjectGrant.user_id == team[1][2]["user"]["id"]))
        grant.state = "revoked"; db.commit()
    assert call(team[1], "GET").json()["objectives"] == []
    assert call(team[1], "GET", "/objectives/" + row["id"]).status_code == 404
    assert call(team[1], "POST", f'/assignments/{assigned["id"]}/accept', {"request_key": "accept", "expected_version": 2}).status_code == 404


def test_viewer_and_operator_cannot_manage_responsibilities_or_settings(team):
    assert call(team[1], "POST", "/responsibilities", {"request_key": "forbidden", "expected_version": 0,
        "title": "管理员", "project_ids": ["org-backend"]}).status_code == 403
    assert call(team[1], "PUT", "", {"request_key": "configure", "expected_version": 0}).status_code == 403
    with team[0][0].app.state.SessionLocal() as db:
        member = db.scalar(select(SpaceMembership).where(SpaceMembership.user_id == team[1][2]["user"]["id"]))
        member.role = "viewer"; db.commit()
    assert call(team[1], "GET").status_code == 200
    assert call(team[1], "POST", "/objectives", objective()).status_code == 403


def test_other_space_cannot_read_known_ids_or_change_scope_to_drop_sources(team):
    row = call(team[0], "POST", "/objectives", objective()).json()
    person = team[1]
    made = person[0].post("/api/spaces", headers=person[1], json={"name": "个人空间", "mode": "private"})
    assert made.status_code == 200, made.text
    foreign_headers = {**person[1], "X-AgentHub-Space": made.json()["space"]["space_id"]}
    assert person[0].get("/api/organization/objectives/" + row["id"], headers=foreign_headers).status_code == 404
    response = call(team[0], "PUT", "/objectives/" + row["id"], objective("drop", expected_version=1,
        project_ids=["org-frontend"]))
    assert response.status_code == 409


def test_conflicting_member_decisions_are_bound_to_same_version(team):
    row = call(team[0], "POST", "/objectives", objective()).json()
    first = call(team[1], "POST", f'/objectives/{row["id"]}/decisions', {
        "request_key": "decision", "expected_version": 1, "kind": "principle", "note": "保留登录能力"})
    assert first.status_code == 200, first.text
    stale = call(team[2], "POST", f'/objectives/{row["id"]}/decisions', {
        "request_key": "decision", "expected_version": 1, "kind": "rework", "note": "补充验收"})
    assert stale.status_code == 409
    detail = call(team[0], "GET", "/objectives/" + row["id"]).json()
    assert len(detail["decisions"]) == 2 and detail["state"] == "active"
    conflict = next(item for item in detail["decisions"] if item["kind"] == "conflict")
    assert conflict["note"] == "补充验收" and conflict["created_by"] == team[2][2]["user"]["id"]
    repeated = call(team[2], "POST", f'/objectives/{row["id"]}/decisions', {
        "request_key": "decision", "expected_version": 1, "kind": "rework", "note": "补充验收"})
    assert repeated.status_code == 409 and repeated.json() == stale.json()
    assert len(call(team[0], "GET", "/objectives/" + row["id"]).json()["decisions"]) == 2
    assert detail["content_version"] == 1


def test_no_acceptance_without_work_evidence_and_no_private_context(team):
    row = call(team[0], "POST", "/objectives", objective()).json()
    result = call(team[0], "POST", f'/objectives/{row["id"]}/decisions', {
        "request_key": "accept", "expected_version": 1, "kind": "accept", "note": "完成"})
    assert result.status_code == 409
    assert "companion" not in dumps_json(call(team[1], "GET").json()).lower()


def test_reused_request_cannot_change_content(team):
    row = call(team[0], "POST", "/objectives", objective()).json()
    assert call(team[0], "POST", "/objectives", objective(title="不同内容")).status_code == 409
    assert call(team[0], "GET", "/objectives/" + row["id"]).json()["title"] == "手机可靠交付"


def test_private_companion_content_never_enters_shared_organization(team):
    from app.companion_models import AssistantCompanion
    with team[0][0].app.state.SessionLocal() as db:
        db.add(AssistantCompanion(space_id=team[0][2]["space"]["space_id"], actor_id=team[1][2]["user"]["id"],
            name="Private", memory="PRIVATE_BACKEND_MEMORY_93821", instructions="PRIVATE_PREFERENCE_93821"))
        db.commit()
    call(team[0], "POST", "/objectives", objective())
    for person in team:
        serialized = call(person, "GET").text
        assert "PRIVATE_BACKEND" not in serialized and "PRIVATE_PREFERENCE" not in serialized


def test_regrant_does_not_revive_pending_assignment(team):
    role = responsibility(team)
    item = call(team[0], "POST", f'/responsibilities/{role["id"]}/assignments', {
        "request_key": "assign-regrant", "expected_version": 1, "user_id": team[1][2]["user"]["id"]}).json()
    with team[0][0].app.state.SessionLocal() as db:
        grant = db.scalar(select(ProjectGrant).where(ProjectGrant.project_id == "org-backend", ProjectGrant.user_id == team[1][2]["user"]["id"]))
        grant.version += 2; db.commit()
    result = call(team[1], "POST", f'/assignments/{item["id"]}/accept', {"request_key": "accept-regrant", "expected_version": 2})
    assert result.status_code == 403
