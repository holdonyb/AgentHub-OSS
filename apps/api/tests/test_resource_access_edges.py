from __future__ import annotations

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.core.json import dumps_json
from app.core.resource_access import initialize_space_access, revalidate_transfer_authorization
from app.models import AgentSession, FileTransfer, Job, ResourceAccessBootstrap, ResourceAccessDelegation, Space, SpaceMembership, Worker, WorkerGrant
from tests.test_resource_access import resource_clients, _grant  # noqa: F401
from tests.test_agent_pool_api import agent_pool_client, _seed_leasable_step, _lease_payload  # noqa: F401
from tests.conftest import auth_headers, bootstrap_owner


def test_session_input_persists_authorization_before_claim_and_rechecks_revoke(resource_clients):
    client, headers, _, other, member_headers, worker = resource_clients
    assert _grant(client, headers).status_code == 200
    response = other.post("/api/sessions/acl-session-id/input", headers=member_headers, json={"prompt": "first turn"})
    assert response.status_code == 200, response.text
    job_id = response.json()["job"]["job_id"]
    with client.app.state.SessionLocal() as db:
        delegation = db.scalar(select(ResourceAccessDelegation).where(
            ResourceAccessDelegation.resource_type == "job", ResourceAccessDelegation.resource_id == job_id))
        assert delegation is not None and delegation.actor_id == "acl-member"
    worker_headers = {"Authorization": f"Bearer {worker['worker_token']}"}
    claimed = client.post("/api/internal/jobs/claim", headers=worker_headers, json={"worker_id": "win-main"})
    assert claimed.status_code == 200, claimed.text
    assert claimed.json()["job"]["job_id"] == job_id
    assert _grant(client, headers, version=1, state="revoked", mutation="revoke-input").status_code == 200
    completed = client.post(f"/api/internal/jobs/{job_id}/complete", headers=worker_headers,
                            json={"worker_id": "win-main", "result_text": "late private result"})
    assert completed.status_code == 403
    with client.app.state.SessionLocal() as db:
        assert db.scalar(select(Job).where(Job.job_id == job_id)).status == "running"


def test_snapshot_job_keeps_the_original_human_delegation_and_source_fence(agent_pool_client):
    from app.core.resource_access import capture_snapshot_job_authorization, load_delegated_actor, revalidate_job_authorization
    from app.models import WorkExecutionLink
    client = agent_pool_client
    owner = bootstrap_owner(client)
    space_id, user_id = owner["space"]["space_id"], owner["user"]["id"]
    _seed_leasable_step(client, space_id, user_id)
    acquired = client.post("/api/orchestration/v1/work-steps/wst-lease-api/leases",
                           headers=auth_headers(owner), json=_lease_payload())
    assert acquired.status_code == 200, acquired.text
    with client.app.state.SessionLocal() as db:
        link = db.scalar(select(WorkExecutionLink).where(WorkExecutionLink.run_id == "wrn-lease-api"))
        job = Job(job_id="acl-snapshot-job", space_id=space_id, worker_id="worker-lease-api",
                  workspace_root="/work/agenthub", kind="workspace_snapshot_prepare", created_by="worker-lease-api",
                  payload_json=dumps_json({"project_id": "wpr-lease-api", "source_execution_link_id": link.execution_link_id}))
        db.add(job)
        db.flush()
        capture_snapshot_job_authorization(db, load_delegated_actor(db, space_id, user_id), job.job_id)
        db.commit()
        assert job.created_by == user_id
        assert revalidate_job_authorization(db, job).actor_id == user_id
        # Losing the source execution's authorization fences derived snapshot work too.
        source = db.scalar(select(Job).where(Job.job_id == link.job_id))
        source.created_by = "changed-source-principal"
        db.flush()
        with pytest.raises(HTTPException):
            revalidate_job_authorization(db, job)


def test_session_upsert_cannot_rebind_a_private_session_to_an_authorized_worker(resource_clients):
    client, headers, owner, other, member_headers, _ = resource_clients
    with client.app.state.SessionLocal() as db:
        db.add(Worker(space_id=owner["space"]["space_id"], worker_id="other-machine", machine_name="Other",
                      os="windows", token_hash="not-a-real-token", workspace_roots_json='["E:/other"]'))
        db.commit()
    assert _grant(client, headers, resource="other-machine").status_code == 200
    response = other.post("/api/sessions", headers=member_headers, json={
        "session_id": "acl-session-id", "worker_id": "other-machine", "backend": "codex",
        "workspace_root": "E:/other", "project_name": "Visible", "runtime_session_ref": "new-reference",
    })
    assert response.status_code in {403, 404}
    with client.app.state.SessionLocal() as db:
        session = db.scalar(select(AgentSession).where(AgentSession.session_id == "acl-session-id"))
        assert session.worker_id == "win-main" and session.last_message == "private-message"


def test_reading_machine_metadata_does_not_grant_job_prompts(resource_clients):
    client, headers, _, other, member_headers, _ = resource_clients
    queued = client.post("/api/sessions/start", headers=headers, json={
        "worker_id": "win-main", "backend": "codex", "workspace_root": "E:/work", "prompt": "private-instruction",
    })
    assert queued.status_code == 200, queued.text
    assert _grant(client, headers, caps=["worker.read"]).status_code == 200
    assert len(other.get("/api/workers", headers=member_headers).json()["items"]) == 1
    assert other.get("/api/jobs", headers=member_headers).json()["items"] == []
    detail = other.get(f"/api/jobs/{queued.json()['job']['job_id']}", headers=member_headers)
    assert detail.status_code == 404
    assert "private-instruction" not in detail.text


def test_legacy_multi_member_migration_never_assigns_resources_by_member_removal(resource_clients):
    client, _, owner, _, _, _ = resource_clients
    with client.app.state.SessionLocal() as db:
        space = Space(space_id="acl-shared", name="Shared", slug="acl-shared", created_by=owner["user"]["id"])
        db.add(space)
        db.flush()
        db.add_all([SpaceMembership(space_id=space.space_id, user_id=owner["user"]["id"], role="owner"),
                    SpaceMembership(space_id=space.space_id, user_id="acl-member", role="operator")])
        db.add(Worker(space_id=space.space_id, worker_id="shared-worker", machine_name="Shared", os="linux", token_hash="unused"))
        db.flush()
        marker = initialize_space_access(db, space.space_id)
        assert marker.legacy_owner_id is None
        db.commit()
        db.delete(db.scalar(select(SpaceMembership).where(SpaceMembership.space_id == space.space_id,
                                                         SpaceMembership.user_id == "acl-member")))
        db.commit()
        assert initialize_space_access(db, space.space_id).legacy_owner_id is None
        assert db.query(WorkerGrant).filter(WorkerGrant.space_id == space.space_id).count() == 0


def test_file_transfer_remains_revoked_after_new_grant_epoch(resource_clients):
    client, headers, _, other, member_headers, _ = resource_clients
    with client.app.state.SessionLocal() as db:
        worker = db.scalar(select(Worker).where(Worker.worker_id == "win-main"))
        worker.capabilities_json = dumps_json({"file_transfer_v2": True})
        db.commit()
    assert _grant(client, headers).status_code == 200
    response = other.post("/api/workspaces/files/upload-transfers", headers=member_headers,
        json={"worker_id": "win-main", "workspace_root": "E:/work", "path": ".", "filename": "safe.txt"})
    assert response.status_code == 200, response.text
    transfer_id = response.json()["transfer"]["transfer_id"]
    assert _grant(client, headers, version=1, state="revoked", mutation="revoke-transfer").status_code == 200
    assert _grant(client, headers, version=2, mutation="restore-transfer").status_code == 200
    with client.app.state.SessionLocal() as db:
        transfer = db.scalar(select(FileTransfer).where(FileTransfer.transfer_id == transfer_id))
        with pytest.raises(HTTPException):
            revalidate_transfer_authorization(db, transfer)
    assert other.get(f"/api/workspaces/files/transfers/{transfer_id}", headers=member_headers).status_code == 403


def test_resource_mutation_replay_rechecks_current_admin_authority(resource_clients):
    client, headers, owner, _, _, _ = resource_clients
    assert _grant(client, headers).status_code == 200
    with client.app.state.SessionLocal() as db:
        membership = db.scalar(select(SpaceMembership).where(SpaceMembership.space_id == owner["space"]["space_id"],
                                                             SpaceMembership.user_id == owner["user"]["id"]))
        membership.role = "viewer"
        db.commit()
    assert _grant(client, headers).status_code == 403


def test_worker_project_mutation_requires_human_delegation(resource_clients):
    client, _, _, _, _, worker = resource_clients
    client.app.state.settings.work_graph_v2_api_enabled = True
    client.app.state.settings.work_graph_v2_canonical_writes_enabled = True
    response = client.post("/api/internal/work-graph/v2/completion-proposals",
        headers={"Authorization": f"Bearer {worker['worker_token']}"},
        json={"mutation_id": "forged-proposal", "run_id": "guessed-run", "expected_task_version": 1,
              "expected_run_revision": 1, "artifact_evidence_ids": ["guessed-evidence"], "note_markdown": ""})
    assert response.status_code == 403
