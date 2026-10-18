from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from dataclasses import replace

import pytest

from agenthub_worker.codex_app_server import _runtime_identity
from agenthub_worker.work_preparation import execute_work_preparation
from agenthub_worker.runtime_events import RuntimeEventOutbox, RuntimeEventPublisher
from agenthub_worker.runtime_events import RuntimeOutboxError
from agenthub_worker.runtime import WorkerRuntime
from app.core.json import dumps_json
from app.core.resource_access import grant_worker_creator
from app.models import (
    AgentProfile, AgentSession, Event, Job, RepositoryRef, RuntimeConversation, RuntimeInstance,
    User, Worker, WorkerGrant, WorkProject, WorkspaceBinding, utcnow,
)
from tests.conftest import create_worker
from tests.test_work_graph_api import enabled_work_graph_client  # noqa: F401
from tests.test_work_graph_create import setup_contract


def _git(root, *args):
    result = subprocess.run(
        ["git", "-c", "core.hooksPath=", "-c", "commit.gpgsign=false", "-C", str(root), *args],
        capture_output=True, text=True, timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture()
def preparation_repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init")
    (root / "marker.txt").write_text("AgentHub preparation must preserve this marker\n", encoding="utf-8")
    _git(root, "add", "marker.txt")
    _git(root, "-c", "user.name=AgentHub Test", "-c", "user.email=agenthub@example.invalid", "commit", "-m", "Fixture")
    _git(root, "remote", "add", "origin", "https://example.invalid/agenthub/preparation.git")
    return root


class RuntimeClient:
    def __init__(self, client=None, headers=None, state_dir=None):
        self.client, self.headers = client, headers
        self.runtime_event_state_dir = state_dir
        self.opens = []
        self.outbox = None

    def open_runtime(self, payload, **kwargs):
        self.opens.append(payload)
        if self.client is None:
            return {"runtime_id": "rtm-preparation", "generation": 1,
                    "lease_token": "test-lease", "producer_epoch": payload["producer_epoch"]}
        response = self.client.post("/api/internal/runtime/v1/open", headers=self.headers, json=payload)
        assert response.status_code == 200, response.text
        return response.json()

    def prepare_runtime(self, identity):
        if self.outbox is None:
            self.outbox = RuntimeEventOutbox(self.runtime_event_state_dir)
        publisher = RuntimeEventPublisher(self, self.outbox, worker_id="worker-prepare")
        return publisher.prepare(identity)

    def close(self):
        if self.outbox is not None:
            self.outbox.close()
            self.outbox = None


def _worker_job(root, *, runtime_id=None):
    return {
        "job_id": "prep-fixture", "kind": "workspace_prepare", "worker_id": "worker-prepare",
        "target_session_id": "session-prepare", "backend": "codex", "workspace_root": str(root),
        "payload": {"schema": "work-graph.prepare-job.v1", "project_id": "project-prepare",
                    "mutation_id": "prepare-1", "session_runtime_ref": str(root.parent / "provider-session.jsonl"),
                    "runtime_id": runtime_id, "timeout_seconds": 120},
    }


def test_worker_preparation_preserves_real_git_and_canonical_runtime_identity(preparation_repo, tmp_path):
    from agenthub_worker.strict_process import strict_process_supported
    if not strict_process_supported():
        pytest.skip("Actual preparation requires Windows Job Objects or a delegated cgroup v2 root")
    root = preparation_repo
    before = (root / "marker.txt").read_bytes()
    client = RuntimeClient(state_dir=tmp_path / "runtime-state")
    job = _worker_job(root)
    observed = json.loads(execute_work_preparation(job, client, (root.parent,)))
    assert observed["base_commit"] == _git(root, "rev-parse", "HEAD")
    assert observed["dirty"] is False
    assert observed["runtime_id"] == "rtm-preparation"
    assert _git(root, "status", "--porcelain") == ""
    assert (root / "marker.txt").read_bytes() == before
    identity = _runtime_identity({**job, "payload": {"runtime_session_ref": job["payload"]["session_runtime_ref"]}}, state_root=client.runtime_event_state_dir)
    opened = client.opens[0]
    assert opened["provider_scope_ref"] == identity.provider_scope_ref
    assert opened["provider_conversation_ref"] == identity.provider_conversation_ref
    assert opened["provider_runtime_ref"] == identity.provider_runtime_ref
    assert str(root) not in json.dumps(opened)
    client.close()


def test_prepare_runtime_reuses_producer_and_preserves_pending_fences(tmp_path):
    client = RuntimeClient()
    runtime = WorkerRuntime(
        client, "worker-prepare", [tmp_path], lambda: {"codex": True}, lambda roots: [],
        runtime_event_state_dir=tmp_path / "outbox",
    )
    runtime.runtime_fabric_enabled = True
    identity = _runtime_identity(_worker_job(tmp_path), state_root=runtime.runtime_event_state_dir)
    outbox = runtime.runtime_event_outbox
    try:
        assert runtime.prepare_runtime(identity) == "rtm-preparation"
        outbox.enqueue(identity.conversation_key, "stdout", {
            "event_id": "pending-event", "event_type": "runtime.message", "source": "test",
            "payload_schema": "runtime.timeline.v1", "payload": {"text": "pending"},
        })
        assert runtime.prepare_runtime(identity) == "rtm-preparation"
        assert len(client.opens) == 1
        assert client.opens[0]["producer_epoch"] == outbox.producer_epoch
        assert outbox.pending_count == 1
        with pytest.raises(RuntimeOutboxError, match="replace"):
            runtime.prepare_runtime(replace(identity, provider_conversation_ref="different"))
        binding = outbox.runtime_binding(identity.conversation_key)
        binding["quarantined"] = True
        outbox.set_runtime_binding(identity.conversation_key, binding)
        with pytest.raises(RuntimeOutboxError, match="quarantined"):
            runtime.prepare_runtime(identity)
        assert outbox.pending_count == 1
        assert outbox.runtime_binding(identity.conversation_key)["quarantined"] is True
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("invalid", ["outside", "dirty", "subdirectory", "unregistered"])
def test_worker_preparation_fails_before_runtime_open(preparation_repo, tmp_path, invalid):
    from agenthub_worker.strict_process import strict_process_supported
    if invalid in {"dirty", "subdirectory"} and not strict_process_supported():
        pytest.skip("Actual Git observation requires Windows Job Objects or a delegated cgroup v2 root")
    root = preparation_repo
    client = RuntimeClient()
    roots = (root.parent,)
    if invalid == "outside":
        other = tmp_path / "other"
        other.mkdir()
        roots = (other,)
    elif invalid == "dirty":
        (root / "marker.txt").write_text("local changes", encoding="utf-8")
    elif invalid == "subdirectory":
        child = root / "nested"
        child.mkdir()
        root = child
    else:
        roots = ()
    with pytest.raises(ValueError):
        execute_work_preparation(_worker_job(root), client, roots)
    assert client.opens == []


@pytest.fixture()
def preparation_api(enabled_work_graph_client, preparation_repo):
    client = enabled_work_graph_client
    settings = client.app.state.settings
    settings.runtime_fabric_enabled = True
    settings.orchestration_v1_api_enabled = True
    settings.orchestration_v1_writes_enabled = True
    headers, contract = setup_contract(client)
    task_response = client.post("/api/work-graph/v2/tasks", headers=headers, json=contract)
    assert task_response.status_code == 200, task_response.text
    worker = create_worker(client, "worker-prepare")
    worker_headers = {"Authorization": f"Bearer {worker['worker_token']}"}
    root = preparation_repo
    with client.app.state.SessionLocal() as db:
        owner = db.query(User).filter(User.email == "owner@example.com").one()
        row = db.query(Worker).filter(Worker.worker_id == "worker-prepare").one()
        row.os = "windows" if os.name == "nt" else "linux"
        row.workspace_roots_json = dumps_json([str(root.parent)])
        row.status = "online"
        row.last_heartbeat_at = utcnow()
        row.capabilities_json = dumps_json({
            "work_execution_preparation_v1": True, "work_execution_workspace_controls_v1": True,
            "work_execution_cancellation_v1": True,
            "work_execution_lease_watchdog_v1": True,
            "work_execution_process_containment_v1": True,
        })
        grant_worker_creator(db, row, owner.id)
        db.add(AgentSession(space_id=row.space_id, session_id="session-prepare", worker_id=row.worker_id,
            backend="codex", workspace_root=str(root), project_name="preparation", status="ready",
            runtime_session_ref=str(root.parent / "provider-session.jsonl")))
        db.commit()
    return client, headers, worker_headers, root, contract["project_id"], task_response.json()


def _prepare(api):
    from agenthub_worker.strict_process import strict_process_supported
    if not strict_process_supported():
        pytest.skip("Actual preparation requires Windows Job Objects or a delegated cgroup v2 root")
    client, headers, worker_headers, root, project_id, task = api
    path = f"/api/work-graph/v2/projects/{project_id}/execution-environments/prepare"
    body = {"mutation_id": "prepare-1", "session_id": "session-prepare"}
    response = client.post(path, headers=headers, json=body)
    assert response.status_code == 200, response.text
    replay = client.post(path, headers=headers, json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json() == response.json()
    claimed = client.post("/api/internal/jobs/claim", headers=worker_headers, json={"worker_id": "worker-prepare"})
    assert claimed.status_code == 200, claimed.text
    job = claimed.json()["job"]
    assert job["job_id"] == response.json()["job_id"]
    runtime_client = RuntimeClient(client, worker_headers, root.parent / "runtime-state")
    try:
        report = execute_work_preparation(job, runtime_client, (root.parent,))
    finally:
        runtime_client.close()
    return job, report


@pytest.mark.parametrize("override", [{"workspace_root": "/forged"}, {"base_commit": "a" * 40}, {"worker_id": "other"}])
def test_preparation_api_accepts_only_selected_session(preparation_api, override):
    client, headers, _, _, project_id, _ = preparation_api
    response = client.post(f"/api/work-graph/v2/projects/{project_id}/execution-environments/prepare", headers=headers,
        json={"mutation_id": "prepare-1", "session_id": "session-prepare", **override})
    assert response.status_code == 422
    with client.app.state.SessionLocal() as db:
        assert db.query(Job).count() == 0


@pytest.mark.parametrize("phase", ["prepare", "claim"])
def test_preparation_rejects_worker_without_process_containment(preparation_api, phase):
    client, headers, worker_headers, root, project_id, task = preparation_api
    path = f"/api/work-graph/v2/projects/{project_id}/execution-environments"
    body = {"mutation_id": "containment-required", "session_id": "session-prepare"}
    job_id = None
    if phase == "claim":
        response = client.post(path + "/prepare", headers=headers, json=body)
        assert response.status_code == 200, response.text
        job_id = response.json()["job_id"]
    with client.app.state.SessionLocal() as db:
        worker = db.query(Worker).filter_by(worker_id="worker-prepare").one()
        capabilities = json.loads(worker.capabilities_json)
        capabilities.pop("work_execution_process_containment_v1")
        worker.capabilities_json = dumps_json(capabilities)
        db.commit()
    listed = client.get(path, headers=headers)
    assert listed.status_code == 200, listed.text
    selected = next(row for row in listed.json()["items"] if row["session_id"] == "session-prepare")
    assert selected["ready"] is False and selected["reason"] == "worker_upgrade_required"
    if phase == "prepare":
        response = client.post(path + "/prepare", headers=headers, json=body)
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "WORKER_UPGRADE_REQUIRED"
    else:
        response = client.post("/api/internal/jobs/claim", headers=worker_headers, json={"worker_id": "worker-prepare"})
        assert response.status_code == 204, response.text
    with client.app.state.SessionLocal() as db:
        if job_id:
            job = db.query(Job).filter_by(job_id=job_id).one()
            assert job.status == "failed"
            assert job.error_text == "STEP_LEASE_WORKER_CONTROLS_UNSUPPORTED"
            assert job.claimed_at is None
        else:
            assert db.query(Job).filter_by(kind="workspace_prepare").count() == 0
        assert db.query(WorkspaceBinding).filter_by(worker_id="worker-prepare").count() == 0


def test_preparation_completion_binds_once_then_dispatches_strict_work(preparation_api):
    client, headers, worker_headers, root, project_id, task = preparation_api
    job, report = _prepare(preparation_api)
    url = f"/api/internal/jobs/{job['job_id']}/complete"
    body = {"worker_id": "worker-prepare", "result_text": report}
    response = client.post(url, headers=worker_headers, json=body)
    assert response.status_code == 200, response.text
    assert client.post(url, headers=worker_headers, json=body).status_code == 409
    environments = client.get(f"/api/work-graph/v2/projects/{project_id}/execution-environments", headers=headers)
    assert environments.status_code == 200, environments.text
    assert environments.json()["items"][0]["ready"] is True
    with client.app.state.SessionLocal() as db:
        assert db.query(WorkspaceBinding).count() == db.query(RepositoryRef).count() == 1
        owner = db.query(User).filter(User.email == "owner@example.com").one()
        worker = db.query(Worker).filter(Worker.worker_id == "worker-prepare").one()
        db.add(AgentProfile(profile_id="profile-prepare", space_id=worker.space_id, display_name="Prepared builder",
            owner_type="space", provider="codex", worker_selector_json='{"worker_ids":["worker-prepare"]}',
            capabilities_json='["code"]', allowed_roles_json='["implementer"]', max_concurrency=1,
            cost_priority=1, status="ready", created_by=owner.id))
        db.commit()
    plan = client.post(f"/api/work-graph/v2/tasks/{task['task_head_id']}/execution-plan", headers=headers, json={
        "mutation_id": "plan-prepared", "expected_task_version": 1,
        "steps": [{"key": "implement", "kind": "implement", "title": "Implement", "objective_markdown": "Read marker",
                   "required_capabilities": ["code"], "authority_ceiling": "read_workspace", "depends_on": []}],
    })
    assert plan.status_code == 200, plan.text
    run = plan.json()
    started = client.post(f"/api/orchestration/v1/work-runs/{run['run_id']}/start", headers=headers, json={
        "mutation_id": "start-prepared", "expected_run_version": run["version"], "expected_version": 0,
        "max_attempts": 1, "max_cost_units": 10,
    })
    assert started.status_code == 200, started.text
    dispatch = client.post(f"/api/orchestration/v1/work-runs/{run['run_id']}/dispatch", headers=headers, json={
        "mutation_id": "dispatch-prepared", "expected_run_version": run["version"],
        "expected_control_version": started.json()["version"], "max_steps": 1, "lease_ttl_seconds": 300,
    })
    assert dispatch.status_code == 200, dispatch.text
    assert dispatch.json()["dispatched_count"] == 1, dispatch.json()
    with client.app.state.SessionLocal() as db:
        execution = db.query(Job).filter(Job.kind == "session_input").one()
        assert json.loads(execution.payload_json)["controls"]["sandbox_mode"] == "read-only"
        execution_job_id = execution.job_id
        assert "work_lease" not in json.loads(execution.payload_json)
    claim = client.post("/api/internal/jobs/claim", headers=worker_headers, json={"worker_id": "worker-prepare"})
    assert claim.status_code == 200, claim.text
    claimed = claim.json()["job"]
    assert claimed["job_id"] == execution_job_id
    assert claimed["work_lease"]["lease_id"] == claimed["payload"]["work_execution"]["lease_id"]
    assert claimed["work_lease"]["runtime_generation"] == claimed["payload"]["work_execution"]["runtime_generation"]
    assert claimed["work_lease"]["expires_at"] > claimed["work_lease"]["server_now"]
    assert _git(root, "status", "--porcelain") == ""


@pytest.mark.parametrize("fence", ["repository", "revoked", "runtime"])
def test_preparation_rejects_mismatch_or_revocation_before_binding(preparation_api, fence):
    client, _, worker_headers, _, project_id, _ = preparation_api
    job, report = _prepare(preparation_api)
    with client.app.state.SessionLocal() as db:
        owner = db.query(User).filter(User.email == "owner@example.com").one()
        worker = db.query(Worker).filter(Worker.worker_id == "worker-prepare").one()
        if fence == "repository":
            db.add(RepositoryRef(space_id=worker.space_id, project_id=project_id,
                remote_fingerprint="a" * 64, base_commit="b" * 40,
                created_by_actor_class="user", created_by_actor_id=owner.id))
        elif fence == "revoked":
            grant = db.query(WorkerGrant).filter(WorkerGrant.worker_id == worker.worker_id).one()
            grant.state = "revoked"
            grant.version += 1
        else:
            runtime = db.query(RuntimeInstance).one()
            db.get(RuntimeConversation, runtime.conversation_id).active_generation += 1
        db.commit()
    response = client.post(f"/api/internal/jobs/{job['job_id']}/complete", headers=worker_headers,
        json={"worker_id": "worker-prepare", "result_text": report})
    assert response.status_code in {403, 409}, response.text
    with client.app.state.SessionLocal() as db:
        assert db.query(WorkspaceBinding).count() == 0
        stored = db.query(Job).one()
        assert stored.status == ("running" if fence == "revoked" else "failed")
        if fence != "revoked":
            assert stored.result_text is None and stored.completed_at is not None
            assert response.json()["detail"]["job_terminal_status"] == "failed"
            assert response.json()["detail"]["job_id"] == job["job_id"]
            event = db.query(Event).filter_by(source_id=job["job_id"], event_type="job.fail").one()
            assert json.loads(event.payload_json) == {"kind": "workspace_prepare", "code": stored.error_text}
    repeated = client.post(f"/api/internal/jobs/{job['job_id']}/complete", headers=worker_headers,
        json={"worker_id": "worker-prepare", "result_text": report})
    assert repeated.status_code in {403, 409}
    with client.app.state.SessionLocal() as db:
        assert db.query(WorkspaceBinding).count() == 0
        assert db.query(Event).filter_by(source_id=job["job_id"], event_type="job.fail").count() == (0 if fence == "revoked" else 1)


def test_preparation_invalid_observation_has_durable_failed_receipt(preparation_api):
    client, _, worker_headers, _, _, _ = preparation_api
    job, _ = _prepare(preparation_api)
    response = client.post(f"/api/internal/jobs/{job['job_id']}/complete", headers=worker_headers,
        json={"worker_id": "worker-prepare", "result_text": "synthetic-private-invalid-observation"})
    assert response.status_code == 422
    assert response.json()["detail"]["job_terminal_status"] == "failed"
    with client.app.state.SessionLocal() as db:
        row = db.query(Job).one()
        assert row.status == "failed" and row.error_text == "WORK_PREPARATION_INVALID"
        assert row.result_text is None
        assert db.query(RepositoryRef).count() == db.query(WorkspaceBinding).count() == 0
        event = db.query(Event).filter_by(source_id=job["job_id"], event_type="job.fail").one()
        assert "synthetic-private" not in event.payload_json


def test_preparation_rejected_binding_rolls_back_provisional_repository(preparation_api, monkeypatch):
    from app.workspace_graph_service import WorkspaceGraphService, WorkspaceGraphServiceError
    client, _, worker_headers, _, project_id, _ = preparation_api
    job, report = _prepare(preparation_api)
    with client.app.state.SessionLocal() as db:
        before = db.get(WorkProject, project_id).graph_version
    def reject_binding(service, *args, **kwargs):
        assert service.db.query(RepositoryRef).count() == 1
        raise WorkspaceGraphServiceError("WORKSPACE_BASE_COMMIT_MISMATCH")
    monkeypatch.setattr(WorkspaceGraphService, "bind_workspace", reject_binding)
    response = client.post(f"/api/internal/jobs/{job['job_id']}/complete", headers=worker_headers,
        json={"worker_id": "worker-prepare", "result_text": report})
    assert response.status_code == 409, response.text
    with client.app.state.SessionLocal() as db:
        assert db.query(Job).one().status == "failed"
        assert db.query(RepositoryRef).count() == db.query(WorkspaceBinding).count() == 0
        assert db.get(WorkProject, project_id).graph_version == before


def test_cancelled_preparation_rejects_late_observation_without_terminal_overwrite(preparation_api):
    client, _, worker_headers, _, _, _ = preparation_api
    job, report = _prepare(preparation_api)
    with client.app.state.SessionLocal() as db:
        row = db.query(Job).one()
        row.status = "cancelled"
        row.completed_at = utcnow()
        db.commit()
    response = client.post(f"/api/internal/jobs/{job['job_id']}/complete", headers=worker_headers,
        json={"worker_id": "worker-prepare", "result_text": report})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "JOB_STATE_INVALID"
    with client.app.state.SessionLocal() as db:
        assert db.query(Job).one().status == "cancelled"
        assert db.query(RepositoryRef).count() == db.query(WorkspaceBinding).count() == 0
        assert db.query(Event).filter_by(source_id=job["job_id"], event_type="job.fail").count() == 0
