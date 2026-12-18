from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.work_graph import canonical_sha256
from app.core.database import reset_database
from app.core.deps import Actor
from app.core.resource_access import capture_job_authorization, grant_project_creator, load_delegated_actor, require_worker_work_access
from app.factory import create_app
from app.models import (
    AgentTask,
    AgentTaskExecution,
    AgentArtifact,
    Job,
    RuntimeConversation,
    RuntimeInstance,
    ResourceAccessDelegation,
    ProjectGrant,
    Space,
    WorkProject,
    WorkShadowComparison,
    WorkTaskHead,
    WorkTaskRevision,
)
from app.work_graph_service import (
    ActivateWorkRunCommand,
    AddWorkStepCommand,
    CreateWorkRunCommand,
    WorkGraphActor,
    WorkGraphService,
)
from tests.conftest import auth_headers, bootstrap_owner, create_worker, login


@pytest.fixture()
def enabled_work_graph_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    db_path = tmp_path / "agenthub-work-graph-api.db"
    monkeypatch.setenv(
        "AGENTHUB_DATABASE_URL", f"sqlite+pysqlite:///{db_path.as_posix()}"
    )
    monkeypatch.setenv("AGENTHUB_BOOTSTRAP_TOKEN", "bootstrap-test-token")
    monkeypatch.setenv("AGENTHUB_WORKER_REGISTRATION_TOKEN", "worker-register-test-token")
    monkeypatch.setenv("AGENTHUB_COOKIE_SECURE", "false")
    monkeypatch.setenv("AGENTHUB_RATE_LIMIT_ENABLED", "false")
    monkeypatch.setenv("AGENTHUB_WORK_GRAPH_V2_API_ENABLED", "true")
    monkeypatch.setenv("AGENTHUB_WORK_GRAPH_V2_CANONICAL_WRITES_ENABLED", "true")
    monkeypatch.setenv("AGENTHUB_FILE_TRANSFER_DIR", str(tmp_path / "transfers"))
    app = create_app()
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.state.db_engine.dispose()


def test_v2_is_disabled_by_default(client: TestClient) -> None:
    auth = bootstrap_owner(client)
    response = client.get("/api/work-graph/v2/projects", headers=auth_headers(auth))
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "WORK_GRAPH_DISABLED"


def _seed_inbox_work(
    client: TestClient,
    *,
    space_id: str,
    project_id: str,
    task_head_id: str,
    task_id: str,
    title: str,
    created_by: str,
    execution_state: str,
    review_state: str,
    attention_state: str,
) -> None:
    criteria = [
        {
            "key": "criterion-1",
            "text": f"{title} is verified",
            "verification_contract": "manual_review",
        }
    ]
    with client.app.state.SessionLocal() as db:
        revision_id = f"wtr-{task_id}"
        db.add_all(
            (
                WorkTaskHead(
                    task_head_id=task_head_id,
                    space_id=space_id,
                    project_id=project_id,
                    task_id=task_id,
                    current_task_revision_id=revision_id,
                    execution_state=execution_state,
                    review_state=review_state,
                    attention_state=attention_state,
                ),
                WorkTaskRevision(
                    task_revision_id=revision_id,
                    space_id=space_id,
                    task_head_id=task_head_id,
                    project_id=project_id,
                    task_id=task_id,
                    revision_number=1,
                    canonical_title=title,
                    canonical_brief_markdown=f"Brief for {title}",
                    acceptance_criteria_json=json.dumps(criteria),
                    criterion_schema_version=1,
                    criterion_digest=canonical_sha256(criteria),
                    envelope_sha256=canonical_sha256(
                        {"title": title, "brief": f"Brief for {title}", "criteria": criteria}
                    ),
                    source_classification="created",
                    created_by_actor_class="user",
                    created_by_actor_id=created_by,
                ),
            )
        )
        db.commit()


def test_work_inbox_is_bounded_prioritized_and_tenant_scoped(
    enabled_work_graph_client: TestClient,
) -> None:
    auth = bootstrap_owner(enabled_work_graph_client)
    headers = auth_headers(auth)
    space_id = auth["space"]["space_id"]
    user_id = auth["user"]["id"]
    with enabled_work_graph_client.app.state.SessionLocal() as db:
        db.add(
            WorkProject(
                project_id="wpr-inbox",
                space_id=space_id,
                name="Mission Control",
                created_by=user_id,
            )
        )
        db.add(Space(space_id="spc-inbox-other", name="Other", slug="inbox-other"))
        db.flush()
        grant_project_creator(db, db.get(WorkProject, "wpr-inbox"), user_id)
        db.commit()
        db.add(
            WorkProject(
                project_id="wpr-inbox-other",
                space_id="spc-inbox-other",
                name="Private Other Space",
                created_by="usr-other",
            )
        )
        db.commit()

    _seed_inbox_work(
        enabled_work_graph_client,
        space_id=space_id,
        project_id="wpr-inbox",
        task_head_id="wth-inbox-blocked",
        task_id="tsk-inbox-blocked",
        title="Resolve signed handoff",
        created_by=user_id,
        execution_state="blocked",
        review_state="not_requested",
        attention_state="blocked",
    )
    _seed_inbox_work(
        enabled_work_graph_client,
        space_id=space_id,
        project_id="wpr-inbox",
        task_head_id="wth-inbox-review",
        task_id="tsk-inbox-review",
        title="Review evidence pack",
        created_by=user_id,
        execution_state="succeeded",
        review_state="pending",
        attention_state="review_required",
    )
    _seed_inbox_work(
        enabled_work_graph_client,
        space_id=space_id,
        project_id="wpr-inbox",
        task_head_id="wth-inbox-running",
        task_id="tsk-inbox-running",
        title="Implement Work Canvas",
        created_by=user_id,
        execution_state="running",
        review_state="not_requested",
        attention_state="none",
    )
    _seed_inbox_work(
        enabled_work_graph_client,
        space_id="spc-inbox-other",
        project_id="wpr-inbox-other",
        task_head_id="wth-inbox-private",
        task_id="tsk-inbox-private",
        title="Private other-space Work",
        created_by="usr-other",
        execution_state="blocked",
        review_state="pending",
        attention_state="blocked",
    )

    response = enabled_work_graph_client.get(
        "/api/work-graph/v2/inbox?lens=needs_attention&limit=50",
        headers=headers,
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["schema"] == "work-graph.inbox.v2"
    assert payload["lens"] == "needs_attention"
    assert payload["counts"] == {
        "my_work": 3,
        "needs_attention": 2,
        "needs_review": 1,
        "team_queue": 3,
    }
    assert [item["task_head_id"] for item in payload["items"]] == [
        "wth-inbox-blocked",
        "wth-inbox-review",
    ]
    assert payload["items"][0]["project_name"] == "Mission Control"
    assert payload["items"][0]["brief_markdown"] == "Brief for Resolve signed handoff"
    assert "wth-inbox-private" not in response.text
    assert payload["truncated"] is False

    bounded = enabled_work_graph_client.get(
        "/api/work-graph/v2/inbox?lens=team_queue&limit=2",
        headers=headers,
    )
    assert bounded.status_code == 200, bounded.text
    assert len(bounded.json()["items"]) == 2
    assert bounded.json()["truncated"] is True
    assert enabled_work_graph_client.get(
        "/api/work-graph/v2/inbox?limit=501", headers=headers
    ).status_code == 422


def test_work_inbox_supports_team_search_project_and_state_filters(
    enabled_work_graph_client: TestClient,
) -> None:
    auth = bootstrap_owner(enabled_work_graph_client)
    headers = auth_headers(auth)
    space_id = auth["space"]["space_id"]
    user_id = auth["user"]["id"]
    with enabled_work_graph_client.app.state.SessionLocal() as db:
        db.add(WorkProject(
            project_id="wpr-filter-a", space_id=space_id, name="Payments", created_by=user_id,
        ))
        db.add(WorkProject(
            project_id="wpr-filter-b", space_id=space_id, name="Mobile", created_by=user_id,
        ))
        db.flush()
        grant_project_creator(db, db.get(WorkProject, "wpr-filter-a"), user_id)
        grant_project_creator(db, db.get(WorkProject, "wpr-filter-b"), user_id)
        db.commit()

    _seed_inbox_work(
        enabled_work_graph_client, space_id=space_id, project_id="wpr-filter-a",
        task_head_id="wth-filter-payments", task_id="tsk-filter-payments", title="Payment retry",
        created_by=user_id, execution_state="running", review_state="not_requested", attention_state="none",
    )
    _seed_inbox_work(
        enabled_work_graph_client, space_id=space_id, project_id="wpr-filter-b",
        task_head_id="wth-filter-mobile", task_id="tsk-filter-mobile", title="Mobile review",
        created_by=user_id, execution_state="succeeded", review_state="pending", attention_state="review_required",
    )
    _seed_inbox_work(
        enabled_work_graph_client, space_id=space_id, project_id="wpr-filter-a",
        task_head_id="wth-filter-failed", task_id="tsk-filter-failed", title="Failed deployment",
        created_by=user_id, execution_state="failed", review_state="not_requested", attention_state="none",
    )

    response = enabled_work_graph_client.get(
        "/api/work-graph/v2/inbox?lens=team_queue&q=Payment&project_id=wpr-filter-a&state=running",
        headers=headers,
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["filters"] == {"q": "Payment", "project_id": "wpr-filter-a", "state": "running"}
    assert payload["unfiltered_counts"] == {"my_work": 3, "needs_attention": 2, "needs_review": 1, "team_queue": 3}
    assert payload["projects"] == [
        {"project_id": "wpr-filter-b", "name": "Mobile"},
        {"project_id": "wpr-filter-a", "name": "Payments"},
    ]
    assert [item["task_head_id"] for item in payload["items"]] == ["wth-filter-payments"]
    assert payload["counts"] == {"my_work": 1, "needs_attention": 0, "needs_review": 0, "team_queue": 1}

    failed = enabled_work_graph_client.get(
        "/api/work-graph/v2/inbox?lens=team_queue&state=attention", headers=headers,
    )
    assert failed.status_code == 200, failed.text
    assert [item["task_head_id"] for item in failed.json()["items"]] == ["wth-filter-mobile", "wth-filter-failed"]
    assert failed.json()["counts"]["needs_attention"] == 2

    hidden_project = enabled_work_graph_client.get(
        "/api/work-graph/v2/inbox?lens=team_queue&project_id=does-not-exist", headers=headers,
    )
    assert hidden_project.status_code == 200
    assert hidden_project.json()["items"] == []
    assert hidden_project.json()["projects"] == [
        {"project_id": "wpr-filter-b", "name": "Mobile"},
        {"project_id": "wpr-filter-a", "name": "Payments"},
    ]

    escaped = enabled_work_graph_client.get(
        "/api/work-graph/v2/inbox?lens=team_queue&q=%25_%5C&state=all", headers=headers,
    )
    assert escaped.status_code == 200
    assert escaped.json()["items"] == []


def test_owner_can_create_and_exactly_replay_project_mutation(
    enabled_work_graph_client: TestClient,
) -> None:
    auth = bootstrap_owner(enabled_work_graph_client)
    headers = auth_headers(auth)
    payload = {
        "mutation_id": "mut-api-project",
        "name": "AgentHub Work OS",
        "description_markdown": "Evidence-first team work.",
    }
    created = enabled_work_graph_client.post(
        "/api/work-graph/v2/projects", headers=headers, json=payload
    )
    assert created.status_code == 200, created.text
    replay = enabled_work_graph_client.post(
        "/api/work-graph/v2/projects", headers=headers, json=payload
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == created.json()

    listed = enabled_work_graph_client.get(
        "/api/work-graph/v2/projects", headers=headers
    )
    assert listed.status_code == 200
    assert listed.json()["items"] == [
        {
            "project_id": created.json()["project_id"],
            "name": "AgentHub Work OS",
            "description_markdown": "Evidence-first team work.",
            "version": 1,
            "graph_version": 1,
            "archived": False,
        }
    ]


def test_mutation_id_reuse_returns_stable_conflict(
    enabled_work_graph_client: TestClient,
) -> None:
    auth = bootstrap_owner(enabled_work_graph_client)
    headers = auth_headers(auth)
    first = {
        "mutation_id": "mut-api-reused",
        "name": "First",
        "description_markdown": "",
    }
    assert enabled_work_graph_client.post(
        "/api/work-graph/v2/projects", headers=headers, json=first
    ).status_code == 200
    conflict = enabled_work_graph_client.post(
        "/api/work-graph/v2/projects",
        headers=headers,
        json={**first, "name": "Second"},
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "WORK_GRAPH_MUTATION_ID_REUSED"


def test_project_versions_fence_stale_updates_and_archive_restore(
    enabled_work_graph_client: TestClient,
) -> None:
    auth = bootstrap_owner(enabled_work_graph_client)
    headers = auth_headers(auth)
    created = enabled_work_graph_client.post(
        "/api/work-graph/v2/projects",
        headers=headers,
        json={"mutation_id": "mut-version-create", "name": "Versioned"},
    ).json()
    project_id = created["project_id"]
    updated = enabled_work_graph_client.patch(
        f"/api/work-graph/v2/projects/{project_id}",
        headers=headers,
        json={
            "mutation_id": "mut-version-update", "expected_version": 1,
            "name": "Updated", "description_markdown": "v2",
        },
    )
    assert updated.status_code == 200
    stale = enabled_work_graph_client.patch(
        f"/api/work-graph/v2/projects/{project_id}",
        headers=headers,
        json={
            "mutation_id": "mut-version-stale", "expected_version": 1,
            "name": "Stale", "description_markdown": "",
        },
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "WORK_GRAPH_VERSION_CONFLICT"
    archived = enabled_work_graph_client.post(
        f"/api/work-graph/v2/projects/{project_id}/archive",
        headers=headers,
        json={"mutation_id": "mut-version-archive", "expected_version": 2},
    )
    assert archived.status_code == 200 and archived.json()["version"] == 3
    restored = enabled_work_graph_client.post(
        f"/api/work-graph/v2/projects/{project_id}/restore",
        headers=headers,
        json={"mutation_id": "mut-version-restore", "expected_version": 3},
    )
    assert restored.status_code == 200 and restored.json()["version"] == 4


@pytest.mark.parametrize("proposal_actor", ["worker", "user"])
def test_operator_bind_route_links_existing_execution_without_dispatch(
    enabled_work_graph_client: TestClient, proposal_actor: str,
) -> None:
    auth = bootstrap_owner(enabled_work_graph_client)
    headers = auth_headers(auth)
    worker = create_worker(enabled_work_graph_client, "worker-api-bind")
    worker_headers = {"Authorization": f"Bearer {worker['worker_token']}"}
    project_id = enabled_work_graph_client.post(
        "/api/work-graph/v2/projects",
        headers=headers,
        json={"mutation_id": "mut-bind-project", "name": "Bind"},
    ).json()["project_id"]
    space_id = auth["space"]["space_id"]
    actor = WorkGraphActor(space_id, "user", auth["user"]["id"])
    session_local = enabled_work_graph_client.app.state.SessionLocal
    criteria: list[object] = [
        {
            "key": "tests-pass", "text": "Focused tests pass",
            "verification_contract": "manual_review",
        },
        {
            "key": "review-clear", "text": "Review evidence is clear",
            "verification_contract": "manual_review",
        },
    ]
    with session_local() as db:
        db.add_all(
            (
                AgentTask(
                    space_id=space_id, task_id="tsk-api-bind", title="Bind",
                    status="draft",
                ),
                RuntimeConversation(
                    conversation_id="cnv-api-bind", space_id=space_id,
                    provider="codex", provider_scope_ref="scope",
                    provider_conversation_ref="conversation",
                    compat_session_id="ses-api-bind", active_generation=1,
                ),
            )
        )
        db.commit()
        db.add_all(
            (
                WorkTaskHead(
                    task_head_id="wth-api-bind", space_id=space_id,
                    project_id=project_id, task_id="tsk-api-bind",
                    current_task_revision_id="wtr-api-bind",
                ),
                WorkTaskRevision(
                    task_revision_id="wtr-api-bind", space_id=space_id,
                    task_head_id="wth-api-bind", project_id=project_id,
                    task_id="tsk-api-bind", revision_number=1,
                    canonical_title="Bind", canonical_brief_markdown="",
                    acceptance_criteria_json=json.dumps(criteria), criterion_schema_version=1,
                    criterion_digest=canonical_sha256(criteria),
                    envelope_sha256=canonical_sha256(
                        {"title": "Bind", "brief": "", "criteria": criteria}
                    ),
                    source_classification="created",
                    created_by_actor_class="user",
                    created_by_actor_id=auth["user"]["id"],
                ),
                RuntimeInstance(
                    runtime_id="rtm-api-bind", space_id=space_id,
                    conversation_id="cnv-api-bind", generation=1,
                    owner_worker_id="worker-api-bind", adapter_name="codex",
                    adapter_version="1", protocol_version="runtime-events.v1",
                ),
            )
        )
        db.commit()
        service = WorkGraphService(db)
        run = service.create_run(
            actor, CreateWorkRunCommand("mut-api-run", "wth-api-bind", 1)
        )
        step = service.add_step(
            actor,
            AddWorkStepCommand(
                "mut-api-step", run.run_id, run.version, "implement", "implement",
                "Implement", "Implement", 0, "[]", "{}",
            ),
        )
        run = service.activate_run(
            actor, ActivateWorkRunCommand("mut-api-activate", run.run_id, step.version)
        )
        job = Job(
            space_id=space_id, job_id="job-api-bind", kind="task_execute",
            worker_id="worker-api-bind", status="queued", workspace_root="E:/work", created_by=auth["user"]["id"],
            payload_json=json.dumps({"task_id": "tsk-api-bind"}),
        )
        execution = AgentTaskExecution(
            space_id=space_id, execution_id="tex-api-bind",
            task_id="tsk-api-bind", job_id=job.job_id, attempt_number=1,
            status="queued",
        )
        db.add_all((job, execution))
        db.flush()
        capture_job_authorization(db, job, load_delegated_actor(db, space_id, auth["user"]["id"]))
        db.commit()
        jobs_before = db.scalar(select(func.count()).select_from(Job))

    response = enabled_work_graph_client.post(
        "/api/work-graph/v2/executions/bind",
        headers=headers,
        json={
            "mutation_id": "mut-api-bind", "run_id": run.run_id,
            "step_id": step.step_id, "expected_step_version": 1,
            "attempt_number": 1, "execution_id": "tex-api-bind",
            "job_id": "job-api-bind", "runtime_id": "rtm-api-bind",
            "runtime_generation": 1, "link_reason": "operator_assignment",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["attempt_number"] == 1
    with session_local() as db:
        bound_job = db.scalar(select(Job).where(Job.job_id == "job-api-bind"))
        assert bound_job is not None and bound_job.status == "queued"
        machine = Actor("worker", "worker-api-bind", "worker", space_id=space_id)
        assert require_worker_work_access(db, machine, run_id=run.run_id).actor_id == auth["user"]["id"]
        assert require_worker_work_access(db, machine, project_id=project_id).actor_id == auth["user"]["id"]
        for scope in ({"run_id": "other-run"}, {"project_id": "other-project"},
                      {"run_id": run.run_id, "workspace_root": "E:/other"}):
            with pytest.raises(HTTPException) as denied:
                require_worker_work_access(db, machine, **scope)
            assert denied.value.status_code == 403
        delegation = db.scalar(select(ResourceAccessDelegation).where(
            ResourceAccessDelegation.resource_type == "execution_link",
            ResourceAccessDelegation.resource_id == response.json()["execution_link_id"]))
        db.delete(delegation)
        db.flush()
        with pytest.raises(HTTPException):
            require_worker_work_access(db, machine, run_id=run.run_id)
        db.rollback()
        grant = db.scalar(select(ProjectGrant).where(ProjectGrant.space_id == space_id,
            ProjectGrant.project_id == project_id, ProjectGrant.user_id == auth["user"]["id"]))
        grant.version += 1
        db.flush()
        with pytest.raises(HTTPException):
            require_worker_work_access(db, machine, project_id=project_id)
        db.rollback()
    other_worker = create_worker(enabled_work_graph_client, "worker-api-other")
    wrong_worker = enabled_work_graph_client.post(
        "/api/worker/work-graph/v2/steps/transition",
        headers={"Authorization": f"Bearer {other_worker['worker_token']}"},
        json={
            "mutation_id": "mut-api-transition-wrong-worker",
            "execution_id": "tex-api-bind",
            "expected_step_version": response.json()["step_version"],
            "state": "running", "runtime_id": "rtm-api-bind",
            "runtime_generation": 1,
        },
    )
    assert wrong_worker.status_code == 403
    assert wrong_worker.json()["detail"]["code"] == "RESOURCE_ACCESS_DENIED"
    public_transition = enabled_work_graph_client.post(
        "/api/worker/work-graph/v2/steps/transition",
        headers=worker_headers,
        json={
            "mutation_id": "mut-api-transition-public",
            "execution_id": "tex-api-bind",
            "expected_step_version": response.json()["step_version"],
            "state": "running", "runtime_id": "rtm-api-bind",
            "runtime_generation": 1,
        },
    )
    assert public_transition.status_code == 200, public_transition.text
    private_transition = enabled_work_graph_client.post(
        "/api/internal/work-graph/v2/steps/transition",
        headers=worker_headers,
        json={
            "mutation_id": "mut-api-transition-private",
            "execution_id": "tex-api-bind",
            "expected_step_version": public_transition.json()["step_version"],
            "state": "succeeded", "runtime_id": "rtm-api-bind",
            "runtime_generation": 1,
        },
    )
    assert private_transition.status_code == 200, private_transition.text
    checkpoint = enabled_work_graph_client.post(
        "/api/worker/work-graph/v2/checkpoints",
        headers=worker_headers,
        json={
            "mutation_id": "mut-api-checkpoint", "run_id": run.run_id,
            "step_id": step.step_id, "expected_task_version": 1,
            "expected_run_version": run.version,
            "expected_step_version": private_transition.json()["step_version"],
            "predecessor_checkpoint_id": None,
            "execution_link_id": response.json()["execution_link_id"],
            "runtime_id": "rtm-api-bind", "runtime_generation": 1,
            "summary_markdown": "Implementation complete.",
            "state": {"tests": "passed"},
            "payload_schema": "work-checkpoint.v1",
        },
    )
    assert checkpoint.status_code == 200, checkpoint.text
    handoff = enabled_work_graph_client.post(
        "/api/internal/work-graph/v2/handoffs",
        headers=worker_headers,
        json={
            "mutation_id": "mut-api-handoff", "run_id": run.run_id,
            "step_id": step.step_id, "expected_task_version": 1,
            "expected_run_version": run.version,
            "expected_step_version": checkpoint.json()["step_version"],
            "source_checkpoint_id": checkpoint.json()["checkpoint_id"],
            "execution_link_id": response.json()["execution_link_id"],
            "runtime_id": "rtm-api-bind", "runtime_generation": 1,
            "objective_markdown": "Review the completed implementation.",
            "constraints": {}, "acceptance_criteria": [],
            "unresolved_risks": [], "artifact_refs": [],
            "checkpoint_refs": [checkpoint.json()["checkpoint_id"]],
            "workspace_context": {}, "requested_role": "reviewer",
            "authority_policy": {"mode": "read_only"},
            "required_capabilities": ["review"],
            "receiver_worker_selector": "worker-api-bind",
            "receiver_provider_selector": "codex",
            "receiver_runtime_selector": "rtm-api-bind",
            "envelope_schema": "work-handoff.v1",
        },
    )
    assert handoff.status_code == 200, handoff.text
    acknowledged = enabled_work_graph_client.post(
        f"/api/worker/work-graph/v2/handoffs/{handoff.json()['handoff_id']}/ack",
        headers=worker_headers,
        json={
            "mutation_id": "mut-api-handoff-ack",
            "observed_envelope_sha256": handoff.json()["envelope_sha256"],
            "decision": "accepted", "reason_classification": "ready",
            "receiver_runtime_id": "rtm-api-bind",
            "receiver_runtime_generation": 1,
        },
    )
    assert acknowledged.status_code == 200, acknowledged.text
    evidence_body = "All focused tests passed."
    with session_local() as db:
        db.add(
            AgentArtifact(
                artifact_id="artifact-api-bind", space_id=space_id,
                task_id="tsk-api-bind", kind="report", title="Test evidence",
                content_markdown=evidence_body, mime_type="text/markdown",
                created_by="agent",
            )
        )
        db.commit()
    evidence = enabled_work_graph_client.post(
        "/api/worker/work-graph/v2/evidence",
        headers=worker_headers,
        json={
            "mutation_id": "mut-api-evidence", "artifact_id": "artifact-api-bind",
            "run_id": run.run_id, "step_id": step.step_id,
            "checkpoint_id": checkpoint.json()["checkpoint_id"],
            "execution_link_id": response.json()["execution_link_id"],
            "runtime_id": "rtm-api-bind", "runtime_generation": 1,
            "content_kind": "report", "source_kind": "inline",
            "mime_type": "text/markdown",
            "byte_size": len(evidence_body.encode("utf-8")),
            "sha256": hashlib.sha256(evidence_body.encode("utf-8")).hexdigest(),
            "criterion_keys": ["review-clear", "tests-pass"],
        },
    )
    assert evidence.status_code == 200, evidence.text
    if proposal_actor == "user":
        unverified = enabled_work_graph_client.post(
            "/api/work-graph/v2/completion-proposals", headers=headers,
            json={
                "mutation_id": "mut-api-unverified-proposal", "run_id": run.run_id,
                "expected_task_version": 1, "expected_run_revision": run.revision,
                "artifact_evidence_ids": [evidence.json()["artifact_evidence_id"]],
            },
        )
        assert unverified.status_code == 422, unverified.text
        assert unverified.json()["detail"]["code"] == "WORK_GRAPH_ARTIFACT_UNVERIFIED"
    verification = enabled_work_graph_client.post(
        f"/api/work-graph/v2/evidence/{evidence.json()['artifact_evidence_id']}/verify",
        headers=headers,
        json={
            "mutation_id": "mut-api-verify", "criterion_key": "tests-pass",
            "predecessor_artifact_verification_id": None, "sequence": 1,
            "decision": "criterion_verified",
            "reason_classification": "manual_review",
        },
    )
    assert verification.status_code == 200, verification.text
    second_verification = enabled_work_graph_client.post(
        f"/api/work-graph/v2/evidence/{evidence.json()['artifact_evidence_id']}/verify",
        headers=headers,
        json={
            "mutation_id": "mut-api-verify-review-clear",
            "criterion_key": "review-clear",
            "predecessor_artifact_verification_id": None, "sequence": 1,
            "decision": "criterion_verified",
            "reason_classification": "manual_review",
        },
    )
    assert second_verification.status_code == 200, second_verification.text
    proposal = enabled_work_graph_client.post(
        "/api/internal/work-graph/v2/completion-proposals" if proposal_actor == "worker"
        else "/api/work-graph/v2/completion-proposals",
        headers=worker_headers if proposal_actor == "worker" else headers,
        json={
            "mutation_id": "mut-api-proposal", "run_id": run.run_id,
            "expected_task_version": 1, "expected_run_revision": run.revision,
            "artifact_evidence_ids": [evidence.json()["artifact_evidence_id"]],
            "note_markdown": "Ready for human review.",
        },
    )
    assert proposal.status_code == 200, proposal.text
    pending_detail = enabled_work_graph_client.get(
        "/api/work-graph/v2/tasks/wth-api-bind", headers=headers,
    ).json()
    assert pending_detail["task"]["latest_review_decision_id"] == proposal.json()["review_decision_id"]
    assert pending_detail["current_proposal"] == {
        "proposal_id": proposal.json()["review_decision_id"],
        "run_id": run.run_id,
        "task_version": proposal.json()["task_version"],
        "run_revision": run.revision,
        "artifact_set_digest": proposal.json()["artifact_set_digest"],
        "artifact_evidence_ids": [evidence.json()["artifact_evidence_id"]],
        "note_markdown": "Ready for human review.",
        "is_current": True,
    }
    content_url = (
        "/api/work-graph/v2/tasks/wth-api-bind/evidence/"
        f"{evidence.json()['artifact_evidence_id']}/content"
    )
    content = enabled_work_graph_client.get(content_url, headers=headers)
    assert content.status_code == 200, content.text
    assert content.headers["cache-control"] == "no-store"
    assert content.headers["x-content-type-options"] == "nosniff"
    assert content.headers["content-type"] == "application/json"
    assert content.json() == {
        "schema": "work-graph.evidence-content.v2",
        "task_head_id": "wth-api-bind", "run_id": run.run_id,
        "artifact_evidence_id": evidence.json()["artifact_evidence_id"],
        "artifact_id": "artifact-api-bind", "content_kind": "report",
        "mime_type": "text/markdown", "byte_size": len(evidence_body.encode("utf-8")),
        "sha256": hashlib.sha256(evidence_body.encode("utf-8")).hexdigest(),
        "content_markdown": evidence_body,
    }
    assert enabled_work_graph_client.get(
        content_url.replace("wth-api-bind", "wrong-task"), headers=headers,
    ).status_code == 404
    with session_local() as db:
        artifact = db.scalar(select(AgentArtifact).where(
            AgentArtifact.artifact_id == "artifact-api-bind"
        ))
        artifact.content_markdown = "Changed after the proposal."
        db.commit()
    changed_content = enabled_work_graph_client.get(content_url, headers=headers)
    assert changed_content.status_code == 409
    assert changed_content.json()["detail"]["code"] == "WORK_GRAPH_ARTIFACT_CONTENT_STALE"
    assert enabled_work_graph_client.get(
        "/api/work-graph/v2/tasks/wth-api-bind", headers=headers,
    ).json()["current_proposal"]["is_current"] is False
    with session_local() as db:
        artifact = db.scalar(select(AgentArtifact).where(
            AgentArtifact.artifact_id == "artifact-api-bind"
        ))
        artifact.content_markdown = evidence_body
        db.commit()
    accepted = enabled_work_graph_client.post(
        f"/api/work-graph/v2/reviews/{proposal.json()['review_decision_id']}/decision",
        headers=headers,
        json={
            "mutation_id": "mut-api-accept",
            "expected_task_version": proposal.json()["task_version"],
            "expected_run_revision": run.revision,
            "decision": "accept", "note_markdown": "Accepted.",
        },
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["review_state"] == "accepted"
    detail = enabled_work_graph_client.get(
        "/api/work-graph/v2/tasks/wth-api-bind", headers=headers
    )
    assert detail.status_code == 200, detail.text
    detail_text = detail.text
    assert '"path"' not in detail_text
    assert '"state_json"' not in detail_text
    assert "lease" not in detail_text.lower()
    assert detail.json()["steps"][0]["execution_state"] == "succeeded"
    assert detail.json()["executions"] == [
        {
            "execution_link_id": response.json()["execution_link_id"],
            "step_id": step.step_id,
            "attempt_number": 1,
            "execution_id": "tex-api-bind",
            "job_id": "job-api-bind",
            "session_id": None,
            "runtime_id": "rtm-api-bind",
            "runtime_generation": 1,
            "linked_at": detail.json()["executions"][0]["linked_at"],
            "link_reason": "operator_assignment",
        }
    ]
    assert detail.json()["checkpoints"][0]["envelope_sha256"]
    assert detail.json()["handoffs"][0]["receipt_decision"] == "accepted"
    assert detail.json()["evidence"][0]["verification_state"] == "criterion_verified"
    assert detail.json()["evidence"][0]["criterion_verifications"] == [
        {"artifact_verification_id": second_verification.json()["artifact_verification_id"],
         "criterion_key": "review-clear", "decision": "criterion_verified", "sequence": 1,
         "reason_classification": "manual_review"},
        {"artifact_verification_id": verification.json()["artifact_verification_id"],
         "criterion_key": "tests-pass", "decision": "criterion_verified", "sequence": 1,
         "reason_classification": "manual_review"},
    ]
    assert detail.json()["task"]["review_state"] == "accepted"
    assert detail.json()["current_proposal"] is None
    with session_local() as db:
        job = db.scalar(select(Job).where(Job.job_id == "job-api-bind"))
        assert db.scalar(select(func.count()).select_from(Job)) == jobs_before
        assert job is not None and job.status == "succeeded"


def test_shadow_comparison_read_is_tenant_scoped_and_payload_free(
    enabled_work_graph_client: TestClient,
) -> None:
    auth = bootstrap_owner(enabled_work_graph_client)
    headers = auth_headers(auth)
    space_id = auth["space"]["space_id"]
    with enabled_work_graph_client.app.state.SessionLocal() as db:
        db.add(AgentTask(space_id=space_id, task_id="tsk-shadow-source", title="Visible source",
                         created_by=auth["user"]["id"]))
        db.add(
            WorkShadowComparison(
                shadow_comparison_id="wsc-api-visible",
                space_id=space_id,
                source_mutation_id="mut-shadow-source",
                task_id="tsk-shadow-source",
                classifier_name="legacy_task_projection",
                classifier_version=1,
                source_status="working",
                canonical_status="running",
                source_sha256="a" * 64,
                canonical_sha256="b" * 64,
                classification="expected_divergence",
            )
        )
        other_space = Space(name="Other shadow space", slug="other-shadow-space")
        db.add(other_space)
        db.flush()
        db.add(
            WorkShadowComparison(
                shadow_comparison_id="wsc-api-hidden",
                space_id=other_space.space_id,
                source_mutation_id="mut-shadow-hidden",
                task_id="tsk-shadow-hidden",
                classifier_name="legacy_task_projection",
                classifier_version=1,
                source_status="working",
                canonical_status="failed",
                source_sha256="c" * 64,
                canonical_sha256="d" * 64,
                classification="contradiction",
            )
        )
        db.commit()

    response = enabled_work_graph_client.get(
        "/api/work-graph/v2/shadow-comparisons?limit=10", headers=headers
    )
    assert response.status_code == 200, response.text
    assert [item["shadow_comparison_id"] for item in response.json()["items"]] == [
        "wsc-api-visible"
    ]
    assert "source_body" not in response.text
    assert "canonical_body" not in response.text


def test_graph_snapshot_rejects_changed_graph_version(
    enabled_work_graph_client: TestClient,
) -> None:
    auth = bootstrap_owner(enabled_work_graph_client)
    headers = auth_headers(auth)
    project_id = enabled_work_graph_client.post(
        "/api/work-graph/v2/projects",
        headers=headers,
        json={"mutation_id": "mut-snapshot-project", "name": "Snapshot"},
    ).json()["project_id"]
    first = enabled_work_graph_client.get(
        f"/api/work-graph/v2/projects/{project_id}/graph?limit=1",
        headers=headers,
    )
    assert first.status_code == 200
    snapshot_version = first.json()["graph_version"]
    with enabled_work_graph_client.app.state.SessionLocal() as db:
        project = db.scalar(
            select(WorkProject).where(WorkProject.project_id == project_id)
        )
        assert project is not None
        project.graph_version += 1
        db.commit()
    stale = enabled_work_graph_client.get(
        f"/api/work-graph/v2/projects/{project_id}/graph"
        f"?limit=1&graph_version={snapshot_version}",
        headers=headers,
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "WORK_GRAPH_VERSION_CONFLICT"


def test_bounded_adoption_is_resumable_and_visible_in_graph_snapshot(
    enabled_work_graph_client: TestClient,
) -> None:
    auth = bootstrap_owner(enabled_work_graph_client)
    headers = auth_headers(auth)
    legacy = enabled_work_graph_client.post(
        "/api/tasks",
        headers=headers,
        json={
            "title": "Adopt me", "brief_markdown": "A real Work contract.",
            "success_criteria_markdown": "Evidence is attached.", "submit": False,
        },
    )
    assert legacy.status_code == 200, legacy.text
    task_id = legacy.json()["task"]["task_id"]
    started = enabled_work_graph_client.post(
        "/api/work-graph/v2/adoptions",
        headers=headers,
        json={"mutation_id": "mut-api-adopt", "source_task_ids": [task_id]},
    )
    assert started.status_code == 200, started.text
    adoption = started.json()
    batch = enabled_work_graph_client.post(
        f"/api/work-graph/v2/adoptions/{adoption['adoption_run_id']}/batches",
        headers=headers,
        json={
            "mutation_id": "mut-api-adopt-batch",
            "expected_version": 1,
            "batch_size": 1,
        },
    )
    assert batch.status_code == 200, batch.text
    assert batch.json()["state"] == "completed"
    detail = enabled_work_graph_client.get(
        f"/api/work-graph/v2/adoptions/{adoption['adoption_run_id']}",
        headers=headers,
    )
    assert detail.status_code == 200
    assert detail.json()["items"][0]["outcome"] == "adopted"
    task_head_id = detail.json()["items"][0]["task_head_id"]
    graph = enabled_work_graph_client.get(
        f"/api/work-graph/v2/projects/{adoption['project_id']}/graph",
        headers=headers,
    )
    assert graph.status_code == 200
    assert graph.json()["items"][0]["task_id"] == task_id
    run = enabled_work_graph_client.post(
        "/api/work-graph/v2/runs",
        headers=headers,
        json={
            "mutation_id": "mut-api-adopted-run",
            "task_head_id": task_head_id, "expected_task_version": 1,
        },
    )
    assert run.status_code == 200, run.text
    step = enabled_work_graph_client.post(
        f"/api/work-graph/v2/runs/{run.json()['run_id']}/steps",
        headers=headers,
        json={
            "mutation_id": "mut-api-adopted-step",
            "expected_run_version": run.json()["version"],
            "key": "implement", "kind": "implement",
            "title": "Implement", "objective_markdown": "Complete the Work.",
            "sequence_hint": 0, "required_capabilities": ["code"],
            "authority_policy": {"mode": "workspace_write"},
        },
    )
    assert step.status_code == 200, step.text
    activated = enabled_work_graph_client.post(
        f"/api/work-graph/v2/runs/{run.json()['run_id']}/activate",
        headers=headers,
        json={
            "mutation_id": "mut-api-adopted-activate",
            "expected_version": step.json()["version"],
        },
    )
    assert activated.status_code == 200 and activated.json()["state"] == "active"


def test_viewer_can_read_but_cannot_mutate_work_graph(
    enabled_work_graph_client: TestClient,
) -> None:
    bootstrap_owner(enabled_work_graph_client)
    owner = login(enabled_work_graph_client)
    invite = enabled_work_graph_client.post(
        "/api/invites",
        headers=auth_headers(owner),
        json={
            "email": "work-viewer@example.com", "role": "viewer",
            "expires_in_hours": 1,
        },
    )
    assert invite.status_code == 200, invite.text
    accepted = enabled_work_graph_client.post(
        "/api/invites/accept",
        json={
            "invite_token": invite.json()["invite_token"],
            "email": "work-viewer@example.com",
            "password": "Correct Horse Battery Staple 42",
        },
    )
    assert accepted.status_code == 200, accepted.text
    with TestClient(enabled_work_graph_client.app) as viewer_browser:
        viewer = login(viewer_browser, "work-viewer@example.com")
        readable = viewer_browser.get(
            "/api/work-graph/v2/projects", headers=auth_headers(viewer)
        )
        assert readable.status_code == 200
        forbidden = viewer_browser.post(
            "/api/work-graph/v2/projects",
            headers=auth_headers(viewer),
            json={"mutation_id": "mut-viewer-project", "name": "Forbidden"},
        )
        assert forbidden.status_code == 403


def test_cross_tenant_project_id_is_not_disclosed(
    enabled_work_graph_client: TestClient,
) -> None:
    auth = bootstrap_owner(enabled_work_graph_client)
    with enabled_work_graph_client.app.state.SessionLocal() as db:
        db.add(Space(space_id="spc-api-other", name="Other", slug="api-other"))
        db.commit()
        db.add(
            WorkProject(
                project_id="prj-api-other", space_id="spc-api-other",
                name="Other private project", created_by="usr-other",
            )
        )
        db.commit()
    response = enabled_work_graph_client.get(
        "/api/work-graph/v2/projects/prj-api-other",
        headers=auth_headers(auth),
    )
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "RESOURCE_ACCESS_DENIED"


def test_cookie_mutation_requires_csrf(
    enabled_work_graph_client: TestClient,
) -> None:
    bootstrap_owner(enabled_work_graph_client)
    response = enabled_work_graph_client.post(
        "/api/work-graph/v2/projects",
        json={"mutation_id": "mut-no-csrf", "name": "No CSRF"},
    )
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "CSRF_REQUIRED"


def test_v2_rejects_compressed_and_declared_oversized_bodies(
    enabled_work_graph_client: TestClient,
) -> None:
    auth = bootstrap_owner(enabled_work_graph_client)
    headers = auth_headers(auth)
    compressed = enabled_work_graph_client.post(
        "/api/work-graph/v2/projects",
        headers={**headers, "Content-Encoding": "gzip", "Content-Type": "application/json"},
        content=b"not-a-gzip-body",
    )
    assert compressed.status_code == 415
    assert compressed.json()["detail"]["code"] == "WORK_GRAPH_CONTENT_ENCODING_UNSUPPORTED"
    oversized = enabled_work_graph_client.post(
        "/api/work-graph/v2/projects",
        headers={**headers, "Content-Length": str(3 * 1024 * 1024)},
        json={"mutation_id": "mut-too-large", "name": "Too large"},
    )
    assert oversized.status_code == 413
    assert oversized.json()["detail"]["code"] == "WORK_GRAPH_REQUEST_TOO_LARGE"
