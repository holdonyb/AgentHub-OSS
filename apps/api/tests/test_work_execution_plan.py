from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from threading import Barrier

import pytest
from sqlalchemy import func, select

from app.models import (
    Job, Space, SpaceMembership, WorkExecutionLink, WorkMutationReceipt,
    WorkProject, WorkRun, WorkRunControl, WorkStep, WorkStepDependency,
    WorkStepLease, WorkTaskHead, WorkTaskRevision, utcnow,
)
from app.work_graph_service import (
    CreateWorkExecutionPlanCommand, WorkExecutionPlanStep, WorkGraphActor,
    WorkGraphService, WorkGraphServiceError,
)
from tests.test_work_graph_api import enabled_work_graph_client  # noqa: F401
from tests.test_work_graph_create import setup_contract
from tests.test_work_graph_runs import ACTOR, run_session_factory  # noqa: F401


def _plan_body():
    return {
        "mutation_id": "execution-plan-1", "expected_task_version": 1,
        "steps": [
            {"key": "implement", "kind": "implement", "title": "修复通知",
             "objective_markdown": "按工作目标完成修复，保存可核对的变更。",
             "required_capabilities": ["code"], "authority_ceiling": "write_workspace",
             "depends_on": []},
            {"key": "verify", "kind": "test", "title": "验证修复",
             "objective_markdown": "运行回归测试并记录结果。",
             "required_capabilities": [], "authority_ceiling": "read_workspace",
             "depends_on": ["implement"]},
        ],
    }


def _setup(client):
    headers, contract_body = setup_contract(client)
    response = client.post("/api/work-graph/v2/tasks", headers=headers, json=contract_body)
    assert response.status_code == 200, response.text
    task = response.json()
    return headers, task, f"/api/work-graph/v2/tasks/{task['task_head_id']}/execution-plan"


def _assert_no_plan(client):
    with client.app.state.SessionLocal() as db:
        for model in (WorkRun, WorkStep, WorkStepDependency, WorkRunControl,
                      WorkStepLease, Job, WorkExecutionLink):
            assert db.scalar(select(func.count()).select_from(model)) == 0
        assert db.scalar(select(WorkTaskHead.current_run_id)) is None
        assert db.scalar(select(WorkTaskHead.version)) == 1
        assert db.scalar(select(WorkProject.graph_version)) == 2
        assert db.scalar(select(func.count()).select_from(WorkMutationReceipt)) == 2


def test_save_plan_activates_graph_without_dispatch_and_replays(enabled_work_graph_client):
    client = enabled_work_graph_client
    headers, task, path = _setup(client)
    body = _plan_body()
    with client.app.state.SessionLocal() as db:
        contract_digest = db.scalar(select(WorkTaskRevision.envelope_sha256))
    response = client.post(path, headers=headers, json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["schema"] == "work-graph.run.v2"
    assert result["state"] == "active"
    assert result["version"] == 5
    assert result["topology_revision"] == 3
    assert result["revision"] == 1
    assert result["step_id"] is None
    assert result["dependency_id"] is None
    replay = client.post(path, headers=headers, json=body)
    assert replay.status_code == 200
    assert replay.json() == result
    detail = client.get(path.removesuffix("/execution-plan"), headers=headers).json()
    assert detail["task"]["current_run_id"] == result["run_id"]
    assert detail["task"]["version"] == task["version"]
    assert [step["key"] for step in detail["steps"]] == ["implement", "verify"]
    assert len(detail["dependencies"]) == 1
    assert detail["executions"] == []
    with client.app.state.SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(WorkRun)) == 1
        assert db.scalar(select(WorkProject.graph_version)) == 2
        assert db.scalar(select(WorkTaskRevision.envelope_sha256)) == contract_digest
        steps = db.scalars(select(WorkStep).order_by(WorkStep.sequence_hint)).all()
        assert json.loads(steps[0].required_capabilities_json) == ["code"]
        assert json.loads(steps[0].authority_policy_json) == {
            "ceiling": "write_workspace", "enforce_workspace_controls": True,
        }
        for model in (Job, WorkRunControl, WorkStepLease, WorkExecutionLink):
            assert db.scalar(select(func.count()).select_from(model)) == 0


def test_changed_replay_and_existing_current_run_cannot_create_another_plan(enabled_work_graph_client):
    client = enabled_work_graph_client
    headers, _, path = _setup(client)
    body = _plan_body()
    assert client.post(path, headers=headers, json=body).status_code == 200
    changed = deepcopy(body)
    changed["steps"][0]["title"] = "Different plan"
    response = client.post(path, headers=headers, json=changed)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "WORK_GRAPH_MUTATION_ID_REUSED"
    response = client.post(path, headers=headers, json=body | {"mutation_id": "plan-2"})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "WORK_GRAPH_ACTIVE_RUN_EXISTS"
    with client.app.state.SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(WorkRun)) == 1
        assert db.scalar(select(func.count()).select_from(WorkStep)) == 2


@pytest.mark.parametrize("change", [
    {"key": " "}, {"key": "界" * 41}, {"title": "\n"}, {"title": "界" * 81},
    {"objective_markdown": " "}, {"objective_markdown": "界" * 22_000},
    {"kind": "release"}, {"kind": "custom"}, {"authority_ceiling": "external_publish"},
    {"required_capabilities": [" "]}, {"required_capabilities": ["a", "a"]},
    {"required_capabilities": ["界" * 41]}, {"depends_on": ["missing"]},
    {"depends_on": ["implement"]}, {"unknown": True},
])
def test_invalid_step_does_not_leave_plan_rows(enabled_work_graph_client, change):
    client = enabled_work_graph_client
    headers, _, path = _setup(client)
    body = _plan_body()
    body["steps"][0].update(change)
    response = client.post(path, headers=headers, json=body)
    assert response.status_code == 422, response.text
    _assert_no_plan(client)


@pytest.mark.parametrize("variant", ["empty", "too_many", "duplicate", "cycle", "aggregate", "extra"])
def test_invalid_graph_is_prevalidated_without_writes(enabled_work_graph_client, variant):
    client = enabled_work_graph_client
    headers, _, path = _setup(client)
    body = _plan_body()
    if variant == "empty":
        body["steps"] = []
    elif variant == "too_many":
        body["steps"] = [body["steps"][0] | {"key": f"step-{index}"} for index in range(33)]
    elif variant == "duplicate":
        body["steps"][1]["key"] = "implement"
    elif variant == "cycle":
        body["steps"][0]["depends_on"] = ["verify"]
    elif variant == "aggregate":
        for step in body["steps"]:
            step["objective_markdown"] = "a" * 33_000
    else:
        body["dispatch"] = True
    response = client.post(path, headers=headers, json=body)
    assert response.status_code == (413 if variant == "aggregate" else 422), response.text
    _assert_no_plan(client)


def test_late_activation_failure_rolls_back_all_composed_operations(enabled_work_graph_client, monkeypatch):
    client = enabled_work_graph_client
    headers, _, path = _setup(client)

    def reject_activation(*_args, **_kwargs):
        raise WorkGraphServiceError("WORK_GRAPH_TASK_VERSION_CONFLICT")

    monkeypatch.setattr(WorkGraphService, "activate_run", reject_activation)
    response = client.post(path, headers=headers, json=_plan_body())
    assert response.status_code == 409
    _assert_no_plan(client)


@pytest.mark.parametrize("archived_target", ["project", "task"])
def test_archived_contract_or_project_rejects_plan(enabled_work_graph_client, archived_target):
    client = enabled_work_graph_client
    headers, _, path = _setup(client)
    with client.app.state.SessionLocal() as db:
        if archived_target == "project":
            db.scalar(select(WorkProject)).archived_at = utcnow()
        else:
            db.scalar(select(WorkTaskHead)).lifecycle_state = "archived"
        db.commit()
    response = client.post(path, headers=headers, json=_plan_body())
    assert response.status_code == (403 if archived_target == "project" else 422)
    assert response.json()["detail"]["code"] == (
        "RESOURCE_ACCESS_DENIED" if archived_target == "project" else "WORK_GRAPH_TASK_ARCHIVED")
    _assert_no_plan(client)


def test_stale_contract_rejects_plan_without_rows(enabled_work_graph_client):
    client = enabled_work_graph_client
    headers, _, path = _setup(client)
    response = client.post(path, headers=headers, json=_plan_body() | {"expected_task_version": 2})
    assert response.status_code == 409
    _assert_no_plan(client)


@pytest.mark.parametrize("flag", ["work_graph_v2_api_enabled", "work_graph_v2_canonical_writes_enabled"])
def test_plan_feature_flags_fail_closed(enabled_work_graph_client, flag):
    client = enabled_work_graph_client
    headers, _, path = _setup(client)
    setattr(client.app.state.settings, flag, False)
    assert client.post(path, headers=headers, json=_plan_body()).status_code == 404
    _assert_no_plan(client)


def test_viewer_and_foreign_space_cannot_create_plan(enabled_work_graph_client):
    client = enabled_work_graph_client
    headers, _, path = _setup(client)
    with client.app.state.SessionLocal() as db:
        membership = db.scalar(select(SpaceMembership))
        membership.role = "viewer"
        db.add(Space(space_id="spc-other-plan", slug="other-plan", name="Other"))
        db.add(SpaceMembership(space_id="spc-other-plan", user_id=membership.user_id, role="owner"))
        db.commit()
    assert client.post(path, headers=headers, json=_plan_body()).status_code == 403
    foreign = client.post(path, headers=headers | {"X-AgentHub-Space": "spc-other-plan"}, json=_plan_body())
    assert foreign.status_code == 404
    assert foreign.json()["detail"]["code"] == "RESOURCE_ACCESS_DENIED"
    _assert_no_plan(client)


def _command(mutation_id="concurrent-plan"):
    return CreateWorkExecutionPlanCommand(mutation_id, "wth-run-task", 1, (
        WorkExecutionPlanStep("implement", "implement", "Implement", "Complete the goal.", (), "write_workspace", ()),
        WorkExecutionPlanStep("test", "test", "Test", "Verify the result.", (), "read_workspace", ("implement",)),
    ))


def test_worker_actor_cannot_save_execution_plan(run_session_factory):
    with run_session_factory() as db:
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_EXECUTION_PLAN_FORBIDDEN"):
            WorkGraphService(db).create_execution_plan(WorkGraphActor(ACTOR.space_id, "worker", "wrk"), _command())
        db.rollback()
        assert db.scalar(select(func.count()).select_from(WorkRun)) == 0


@pytest.mark.parametrize("same_mutation", [True, False])
def test_concurrent_plan_requests_have_one_committed_graph(run_session_factory, same_mutation):
    barrier = Barrier(2)

    def save(index):
        with run_session_factory() as db:
            barrier.wait(timeout=10)
            try:
                result = WorkGraphService(db).create_execution_plan(
                    ACTOR, _command("same-plan" if same_mutation else f"plan-{index}"),
                )
                db.commit()
                return result.to_receipt_response()
            except WorkGraphServiceError as error:
                db.rollback()
                return str(error)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, range(2)))
    if same_mutation:
        assert isinstance(results[0], dict)
        assert results[0] == results[1]
    else:
        assert sum(isinstance(result, dict) for result in results) == 1
        assert "WORK_GRAPH_ACTIVE_RUN_EXISTS" in results
    with run_session_factory() as db:
        assert db.scalar(select(func.count()).select_from(WorkRun)) == 1
        assert db.scalar(select(func.count()).select_from(WorkStep)) == 2
        assert db.scalar(select(func.count()).select_from(WorkStepDependency)) == 1
        assert db.scalar(select(WorkTaskHead.current_run_id)) == db.scalar(select(WorkRun.run_id))


def test_current_draft_is_preserved_and_not_appended_to(run_session_factory):
    from app.work_graph_service import CreateWorkRunCommand

    with run_session_factory() as db:
        draft = WorkGraphService(db).create_run(ACTOR, CreateWorkRunCommand("draft", "wth-run-task", 1))
        db.scalar(select(WorkTaskHead)).current_run_id = draft.run_id
        db.commit()
    with run_session_factory() as db:
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_ACTIVE_RUN_EXISTS"):
            WorkGraphService(db).create_execution_plan(ACTOR, _command())
        db.rollback()
        assert db.scalar(select(func.count()).select_from(WorkRun)) == 1
        assert db.scalar(select(func.count()).select_from(WorkStep)) == 0
        assert db.scalar(select(WorkRun.state)) == "draft"
