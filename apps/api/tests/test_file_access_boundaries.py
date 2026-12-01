from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest
from fastapi.testclient import TestClient

from app.models import AgentSession, Event, FileTransfer, Job, Space, SpaceMembership, User, WorkerGrant, utcnow
from app.core.file_transfer_cleanup import FileTransferCleanupWorker
from app.core.resource_access import capture_transfer_authorization, load_delegated_actor
from conftest import auth_headers, bootstrap_owner, create_worker
from agenthub_worker.runtime import WorkerRuntime


@pytest.mark.parametrize("kind", ["file_read", "file_write", "file_list", "file_upload", "file_rename"])
def test_generic_file_jobs_cannot_bypass_registered_roots(client: TestClient, kind: str) -> None:
    owner = bootstrap_owner(client)
    create_worker(client)
    response = client.post("/api/jobs", headers=auth_headers(owner), json={
        "kind": kind, "worker_id": "win-main", "workspace_root": "C:/private",
        "payload": {"path": "synthetic.txt", "text": "synthetic content"},
    })
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "WORKSPACE_ROOT_NOT_ALLOWED"


def test_generic_file_jobs_require_explicit_worker_and_root(client: TestClient) -> None:
    owner = bootstrap_owner(client)
    response = client.post("/api/jobs", headers=auth_headers(owner), json={"kind": "file_read"})
    assert response.status_code == 400


def test_generic_file_jobs_accept_normalized_registered_root(client: TestClient) -> None:
    owner = bootstrap_owner(client)
    create_worker(client)
    response = client.post("/api/jobs", headers=auth_headers(owner), json={
        "kind": "file_read", "worker_id": "win-main", "workspace_root": "e:\\work\\",
        "payload": {"path": "README.md"},
    })
    assert response.status_code == 200
    assert response.json()["job"]["workspace_root"] == "E:/work"


@pytest.mark.parametrize("kind", ["file_transfer_prepare", "file_transfer_apply"])
def test_generic_jobs_cannot_forge_managed_transfers(client: TestClient, kind: str) -> None:
    owner = bootstrap_owner(client)
    create_worker(client)
    response = client.post("/api/jobs", headers=auth_headers(owner), json={
        "kind": kind, "worker_id": "win-main", "workspace_root": "E:/work",
        "payload": {"transfer_id": "someone-elses-transfer"},
    })
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "FILE_TRANSFER_ENDPOINT_REQUIRED"
    scheduled = client.post("/api/schedules", headers=auth_headers(owner), json={
        "name": "forged transfer", "job_kind": kind, "interval_seconds": 60,
        "target_worker_id": "win-main", "payload": {"transfer_id": "someone-elses-transfer"},
    })
    assert scheduled.status_code == 400
    assert scheduled.json()["detail"]["code"] == "FILE_TRANSFER_ENDPOINT_REQUIRED"


def test_file_bodies_are_creator_only_and_never_in_summaries(client: TestClient) -> None:
    owner = bootstrap_owner(client)
    headers = auth_headers(owner)
    create_worker(client)
    queued = client.post("/api/workspaces/files/write", headers=headers, json={
        "worker_id": "win-main", "workspace_root": "E:/work", "path": "synthetic.txt",
        "text": "synthetic-private-body",
    })
    job_id = queued.json()["job"]["job_id"]
    with client.app.state.SessionLocal() as db:
        job = db.query(Job).filter(Job.job_id == job_id).one()
        job.status = "succeeded"
        job.result_text = json.dumps({"path": "synthetic.txt", "text": "synthetic-private-result"})
        job.completed_at = utcnow()
        db.commit()
    own_detail = client.get(f"/api/jobs/{job_id}", headers=headers).json()["job"]
    assert "synthetic-private-result" in own_detail["result_text"]
    for endpoint in ("/api/jobs", "/api/events/slo-source"):
        assert "synthetic-private-body" not in client.get(endpoint, headers=headers).text

    invite = client.post("/api/invites", headers=headers, json={
        "email": "other@example.com", "role": "operator",
    }).json()
    other = client.post("/api/invites/accept", json={
        "invite_token": invite["invite_token"], "email": "other@example.com",
        "password": "Correct Horse Battery Staple 42",
    }).json()
    detail = client.get(f"/api/jobs/{job_id}", headers=auth_headers(other))
    assert detail.status_code == 404
    # Resource visibility is explicit; granting it still does not expose the
    # creator's transient file bodies to another operator.
    with client.app.state.SessionLocal() as db:
        db.add(WorkerGrant(space_id=owner["space"]["space_id"], worker_id="win-main",
                           user_id=other["user"]["id"], created_by=owner["user"]["id"],
                           capabilities_json=json.dumps(["worker.read", "file.read"])))
        db.commit()
    detail = client.get(f"/api/jobs/{job_id}", headers=auth_headers(other))
    assert detail.status_code == 200
    assert "synthetic-private" not in detail.text
    assert detail.json()["job"]["payload"]["path"] == "synthetic.txt"
    assert detail.json()["job"]["result_text"] is None


@pytest.mark.parametrize("background", [False, True])
def test_worker_enforces_local_file_roots_before_execution(tmp_path: Path, background: bool) -> None:
    permitted = tmp_path / "permitted"
    permitted.mkdir()
    private = tmp_path / "permitted-private"
    private.mkdir()
    target = private / "synthetic.txt"
    target.write_text("unchanged", encoding="utf-8")
    from test_worker_runtime import FakeClient

    job = {"job_id": "outside-root", "kind": "file_write", "worker_id": "test-worker",
           "workspace_root": str(private), "payload": {"path": "synthetic.txt", "text": "replaced"}}
    client = FakeClient(jobs=[job])
    runtime = WorkerRuntime(client=client, worker_id="test-worker", workspace_roots=[permitted],
                            discover_capabilities=lambda: {}, discover_sessions=lambda roots: [])
    if background:
        runtime._run_job_and_report(job)
    else:
        runtime._drain_jobs()
    assert target.read_text(encoding="utf-8") == "unchanged"
    assert client.completed == []
    assert client.failed and "registered" in client.failed[0][1].lower()


@pytest.mark.parametrize("background", [False, True])
def test_worker_still_executes_bound_registered_file_job(tmp_path: Path, background: bool) -> None:
    from test_worker_runtime import FakeClient
    project = tmp_path / "project"
    project.mkdir()
    (project / "README.md").write_text("synthetic allowed content", encoding="utf-8")
    job = {"job_id": "allowed", "kind": "file_read", "worker_id": "test-worker",
           "workspace_root": str(project), "payload": {"path": "README.md"}}
    client = FakeClient(jobs=[job])
    runtime = WorkerRuntime(client=client, worker_id="test-worker", workspace_roots=[tmp_path],
                            discover_capabilities=lambda: {}, discover_sessions=lambda roots: [])
    if background:
        runtime._run_job_and_report(job)
    else:
        runtime._drain_jobs()
    assert not client.failed
    assert json.loads(client.completed[0][1])["text"] == "synthetic allowed content"


@pytest.mark.parametrize("os_name,registered,requested,allowed", [
    ("windows", "E:/work", "e:/WORK/project", True),
    ("windows", "E:/work", "E:/work-private", False),
    ("windows", "E:/work", "E:/work/../private", False),
    ("windows", "E:/work", "F:/work/project", False),
    ("windows", "E:/work", "E:work/project", False),
    ("linux", "/srv/work", "/srv/work/project", True),
    ("linux", "/srv/work", "/srv/Work/project", False),
    ("linux", "/srv/work", "/srv/work-private", False),
    ("linux", "/srv/work", "/srv/work/../private", False),
])
def test_session_file_roots_use_os_path_containment(client: TestClient, os_name: str, registered: str,
                                                   requested: str, allowed: bool) -> None:
    owner = bootstrap_owner(client)
    worker = client.post("/api/workers/register", headers={"Authorization": "Bearer worker-register-test-token"},
                         json={"worker_id": "scoped", "machine_name": "synthetic", "os": os_name,
                               "reachable_backends": ["codex"], "workspace_roots": [registered], "capabilities": {}}).json()
    headers = auth_headers(owner)
    created = client.post("/api/sessions", headers=headers, json={
        "session_id": "project-session", "backend": "codex", "worker_id": "scoped",
        "workspace_root": requested, "project_name": "project", "runtime_session_ref": "project-session",
    })
    path = PureWindowsPath(requested) if os_name == "windows" else PurePosixPath(requested)
    if not path.is_absolute() or ".." in path.parts:
        assert created.status_code == 403
        assert created.json()["detail"]["code"] == "RESOURCE_ACCESS_DENIED"
        # Upgraded databases can contain legacy roots. File access must reject
        # these too, even though new session creation now rejects them earlier.
        with client.app.state.SessionLocal() as db:
            db.add(AgentSession(space_id=owner["space"]["space_id"], session_id="project-session",
                                backend="codex", worker_id="scoped", workspace_root=requested,
                                project_name="project", runtime_session_ref="project-session"))
            db.commit()
    else:
        assert created.status_code == 200, created.text
    queued = client.post("/api/sessions/project-session/files/list", headers=headers, json={"path": "."})
    assert queued.status_code == (200 if allowed else 403)
    if allowed:
        claimed = client.post("/api/internal/jobs/claim", json={"worker_id": "scoped"},
                              headers={"Authorization": f"Bearer {worker['worker_token']}"})
        assert claimed.status_code == 200
        assert claimed.json()["job"]["job_id"] == queued.json()["job"]["job_id"]


def test_server_does_not_dispatch_old_unscoped_jobs_to_legacy_workers(client: TestClient) -> None:
    owner = bootstrap_owner(client)
    worker = create_worker(client)
    with client.app.state.SessionLocal() as db:
        job = Job(space_id=owner["space"]["space_id"], kind="file_read", worker_id="win-main",
                  workspace_root="C:/private", payload_json='{"path":"synthetic.txt"}',
                  created_by=owner["user"]["id"])
        db.add(job)
        db.commit()
        job_id = job.job_id
    response = client.post("/api/internal/jobs/claim", json={"worker_id": "win-main"},
                           headers={"Authorization": f"Bearer {worker['worker_token']}"})
    assert response.status_code == 204
    with client.app.state.SessionLocal() as db:
        assert db.query(Job).filter(Job.job_id == job_id).one().status == "failed"


@pytest.mark.parametrize("revocation", ["membership", "user", "role", "space", "creator"])
def test_queued_file_jobs_recheck_creator_authority(client: TestClient, revocation: str) -> None:
    owner = bootstrap_owner(client)
    worker = create_worker(client)
    queued = client.post("/api/workspaces/files/write", headers=auth_headers(owner), json={
        "worker_id": "win-main", "workspace_root": "E:/work", "path": "synthetic.txt", "text": "write",
    })
    assert queued.status_code == 200
    job_id = queued.json()["job"]["job_id"]
    with client.app.state.SessionLocal() as db:
        membership = db.query(SpaceMembership).filter(SpaceMembership.user_id == owner["user"]["id"]).one()
        if revocation == "membership":
            db.delete(membership)
        elif revocation == "user":
            db.get(User, owner["user"]["id"]).is_active = False
        elif revocation == "role":
            membership.role = "viewer"
        elif revocation == "creator":
            db.query(Job).filter(Job.job_id == job_id).one().created_by = None
        else:
            db.get(Space, owner["space"]["space_id"]).archived_at = utcnow()
        db.commit()
    response = client.post("/api/internal/jobs/claim", json={"worker_id": "win-main"},
                           headers={"Authorization": f"Bearer {worker['worker_token']}"})
    assert response.status_code == 204
    with client.app.state.SessionLocal() as db:
        assert db.query(Job).filter(Job.job_id == job_id).one().status == "failed"
        event = db.query(Event).filter(Event.source_id == job_id, Event.event_type == "job.fail").one()
        # The shared immutable delegation fence runs before file-specific checks.
        assert json.loads(event.payload_json)["code"] == "RESOURCE_ACCESS_REVOKED"


def test_historic_file_error_events_are_metadata_only(client: TestClient) -> None:
    owner = bootstrap_owner(client)
    create_worker(client)
    with client.app.state.SessionLocal() as db:
        job = Job(space_id=owner["space"]["space_id"], kind="file_read", worker_id="win-main",
                  created_by=owner["user"]["id"])
        db.add(job)
        db.flush()
        db.add(Event(space_id=job.space_id, actor_type="worker", actor_id="win-main",
                     source_type="job", source_id=job.job_id, event_type="job.fail", level="warning",
                     payload_json='{"error":"synthetic-private-error","kind":"file_read"}'))
        db.commit()
    for endpoint in ("/api/events", "/api/events/slo-source"):
        response = client.get(endpoint, headers=auth_headers(owner))
        assert response.status_code == 200
        assert '"job.fail"' in response.text
        assert "synthetic-private-error" not in response.text


@pytest.mark.parametrize("structured", [True, False])
def test_idle_cleanup_prunes_legacy_file_bodies(client: TestClient, structured: bool) -> None:
    owner = bootstrap_owner(client)
    with client.app.state.SessionLocal() as db:
        job = Job(space_id=owner["space"]["space_id"], kind="file_read", worker_id="win-main",
                  status="succeeded", created_by=owner["user"]["id"],
                  payload_json='{"path":"synthetic.txt","nested":{"text":"synthetic-private-body"}}',
                  result_text='{"path":"synthetic.txt","text":"synthetic-private-result"}' if structured else "synthetic-private-raw-result",
                  error_text="synthetic-private-error",
                  completed_at=utcnow() - timedelta(hours=2))
        db.add(job)
        db.commit()
        job_id = job.job_id
    cleanup = FileTransferCleanupWorker(client.app.state.SessionLocal, interval_seconds=60,
                                        storage_dir=client.app.state.settings.file_transfer_dir,
                                        legacy_body_ttl_seconds=60)
    assert cleanup.run_once() == 1
    with client.app.state.SessionLocal() as db:
        job = db.query(Job).filter(Job.job_id == job_id).one()
        assert "synthetic-private" not in job.payload_json
        assert "synthetic-private" not in (job.result_text or "")
        assert "synthetic-private" not in (job.error_text or "")
        if structured:
            assert json.loads(job.result_text)["path"] == "synthetic.txt"
        else:
            assert job.result_text is None


@pytest.mark.parametrize("revocation", ["membership", "user", "role", "space"])
def test_download_tickets_recheck_current_authority(client: TestClient, tmp_path: Path, revocation: str) -> None:
    owner = bootstrap_owner(client)
    create_worker(client)
    content = tmp_path / "ticket-body"
    content.write_bytes(b"synthetic file")
    with client.app.state.SessionLocal() as db:
        transfer = FileTransfer(space_id=owner["space"]["space_id"], worker_id="win-main",
                                workspace_root="E:/work", relative_path="synthetic.txt", status="ready",
                                created_by=owner["user"]["id"], temp_path=str(content), size_bytes=14,
                                expires_at=utcnow() + timedelta(minutes=5))
        db.add(transfer)
        db.flush()
        capture_transfer_authorization(
            db, transfer, load_delegated_actor(db, owner["space"]["space_id"], owner["user"]["id"]),
        )
        db.commit()
        transfer_id = transfer.transfer_id
    ticket = client.post(f"/api/workspaces/files/transfers/{transfer_id}/download-ticket",
                         headers=auth_headers(owner))
    assert ticket.status_code == 200
    url = ticket.json()["download_url"]
    client.cookies.clear()
    valid = client.get(url)
    assert valid.status_code == 200
    assert valid.content == b"synthetic file"
    with client.app.state.SessionLocal() as db:
        membership = db.query(SpaceMembership).filter(SpaceMembership.user_id == owner["user"]["id"]).one()
        if revocation == "membership":
            db.delete(membership)
        elif revocation == "role":
            membership.role = "viewer"
        elif revocation == "user":
            db.get(User, owner["user"]["id"]).is_active = False
        else:
            db.get(Space, owner["space"]["space_id"]).archived_at = utcnow()
        db.commit()
    denied = client.get(url)
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "TRANSFER_TICKET_INVALID"
