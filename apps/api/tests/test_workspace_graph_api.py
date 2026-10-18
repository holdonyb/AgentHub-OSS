from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.database import reset_database
from app.core.resource_access import capture_job_authorization, load_delegated_actor
from app.factory import create_app
from app.models import AgentSession, Job
from tests.conftest import auth_headers, bootstrap_owner, create_worker


@pytest.fixture()
def workspace_api_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    database_url = f"sqlite+pysqlite:///{(tmp_path / 'workspace-api.db').as_posix()}"
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", database_url)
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
        with TestClient(app) as client:
            yield client
    finally:
        app.state.db_engine.dispose()


def _create_project_and_repository(
    client: TestClient, headers: dict[str, str]
) -> tuple[str, dict[str, object]]:
    project = client.post(
        "/api/work-graph/v2/projects",
        headers=headers,
        json={"mutation_id": "workspace-project", "name": "Workspace project"},
    )
    assert project.status_code == 200, project.text
    project_id = project.json()["project_id"]
    repository = client.post(
        f"/api/work-graph/v2/projects/{project_id}/repositories",
        headers=headers,
        json={
            "mutation_id": "workspace-repository",
            "expected_version": 1,
            "remote_url": "git@github.com:AgentHub/AgentHub-OSS.git",
            "base_commit": "a" * 40,
        },
    )
    assert repository.status_code == 200, repository.text
    return project_id, repository.json()


def _authorize_workspace_worker(client, auth, project_id, worker_id):
    """A Worker binding is backed by an explicit, durable human preparation."""
    with client.app.state.SessionLocal() as db:
        session_id = "prepare-" + worker_id
        db.add(AgentSession(space_id=auth["space"]["space_id"], session_id=session_id, worker_id=worker_id,
            backend="codex", workspace_root="E:/work/AgentHub-OSS", project_name="Synthetic workspace",
            runtime_session_ref=session_id))
        job = Job(space_id=auth["space"]["space_id"], kind="workspace_prepare", worker_id=worker_id,
            target_session_id=session_id, workspace_root="E:/work/AgentHub-OSS", created_by=auth["user"]["id"],
            payload_json=json.dumps({"project_id": project_id, "session_id": session_id}), status="running")
        db.add(job)
        db.flush()
        actor = load_delegated_actor(db, auth["space"]["space_id"], auth["user"]["id"])
        capture_job_authorization(db, job, actor, project_id=project_id)
        db.commit()


def test_workspace_api_closes_text_to_hash_bound_file_ref_loop(
    workspace_api_client: TestClient,
) -> None:
    auth = bootstrap_owner(workspace_api_client)
    user_headers = auth_headers(auth)
    project_id, repository = _create_project_and_repository(
        workspace_api_client, user_headers
    )
    worker = create_worker(workspace_api_client, "workspace-worker")
    _authorize_workspace_worker(workspace_api_client, auth, project_id, "workspace-worker")
    worker_headers = {"Authorization": f"Bearer {worker['worker_token']}"}

    binding_payload = {
        "mutation_id": "workspace-binding",
        "repository_ref_id": repository["repository_ref_id"],
        "expected_version": 1,
        "workspace_root": "E:/work/AgentHub-OSS",
        "observed_base_commit": "a" * 40,
        "dirty": False,
    }
    binding = workspace_api_client.post(
        f"/api/worker/work-graph/v2/projects/{project_id}/workspace-bindings",
        headers=worker_headers,
        json=binding_payload,
    )
    assert binding.status_code == 200, binding.text
    replay = workspace_api_client.post(
        f"/api/internal/work-graph/v2/projects/{project_id}/workspace-bindings",
        headers=worker_headers,
        json=binding_payload,
    )
    assert replay.status_code == 200 and replay.json() == binding.json()

    content = b"hash-bound evidence"
    digest = hashlib.sha256(content).hexdigest()
    file_ref = workspace_api_client.post(
        f"/api/worker/work-graph/v2/projects/{project_id}/file-refs",
        headers=worker_headers,
        json={
            "mutation_id": "workspace-file-ref",
            "repository_ref_id": repository["repository_ref_id"],
            "workspace_binding_id": binding.json()["workspace_binding_id"],
            "expected_version": 1,
            "relative_path": "reports\\result.txt",
            "captured_base_commit": "a" * 40,
            "expected_sha256": digest,
            "observed_sha256": digest,
            "byte_size": len(content),
            "producer_kind": "worker_capture",
            "producer_id": "workspace-worker",
        },
    )
    assert file_ref.status_code == 200, file_ref.text
    assert file_ref.json()["relative_path"] == "reports/result.txt"

    workspace = workspace_api_client.get(
        f"/api/work-graph/v2/projects/{project_id}/workspace",
        headers=user_headers,
    )
    assert workspace.status_code == 200, workspace.text
    body = workspace.json()
    assert body["repositories"][0]["remote_fingerprint"] == repository["remote_fingerprint"]
    assert body["bindings"][0]["worker_id"] == "workspace-worker"
    assert body["file_refs"][0]["sha256"] == digest
    assert body["snapshots"] == []
    assert body["snapshot_receipts"] == []
    assert "workspace_root" not in workspace.text
    assert "E:/work" not in workspace.text


def test_workspace_api_rejects_stale_digest_without_creating_file_ref(
    workspace_api_client: TestClient,
) -> None:
    auth = bootstrap_owner(workspace_api_client)
    user_headers = auth_headers(auth)
    project_id, repository = _create_project_and_repository(
        workspace_api_client, user_headers
    )
    worker = create_worker(workspace_api_client, "workspace-stale-worker")
    _authorize_workspace_worker(workspace_api_client, auth, project_id, "workspace-stale-worker")
    worker_headers = {"Authorization": f"Bearer {worker['worker_token']}"}
    binding = workspace_api_client.post(
        f"/api/worker/work-graph/v2/projects/{project_id}/workspace-bindings",
        headers=worker_headers,
        json={
            "mutation_id": "workspace-stale-binding",
            "repository_ref_id": repository["repository_ref_id"],
            "expected_version": 1,
            "workspace_root": "E:/work/AgentHub-OSS",
            "observed_base_commit": "a" * 40,
            "dirty": False,
        },
    )
    assert binding.status_code == 200, binding.text

    stale = workspace_api_client.post(
        f"/api/worker/work-graph/v2/projects/{project_id}/file-refs",
        headers=worker_headers,
        json={
            "mutation_id": "workspace-stale-file",
            "repository_ref_id": repository["repository_ref_id"],
            "workspace_binding_id": binding.json()["workspace_binding_id"],
            "expected_version": 1,
            "relative_path": "src/main.py",
            "captured_base_commit": "a" * 40,
            "expected_sha256": "b" * 64,
            "observed_sha256": "c" * 64,
            "byte_size": 10,
            "producer_kind": "worker_capture",
            "producer_id": "workspace-stale-worker",
        },
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "WORKSPACE_STALE_DIGEST"

    workspace = workspace_api_client.get(
        f"/api/work-graph/v2/projects/{project_id}/workspace",
        headers=user_headers,
    )
    assert workspace.status_code == 200
    assert workspace.json()["file_refs"] == []


@pytest.mark.parametrize(
    "path",
    [
        "/api/worker/work-graph/v2/projects/project/snapshot-transfer-allocations",
        "/api/worker/work-graph/v2/projects/project/snapshots",
        "/api/internal/work-graph/v2/projects/project/snapshot-receipts",
    ],
)
def test_workspace_snapshot_routes_require_worker_authentication(
    workspace_api_client: TestClient, path: str
) -> None:
    response = workspace_api_client.post(path, json={})

    assert response.status_code == 401


def test_workspace_snapshot_pull_ticket_route_requires_worker_authentication(
    workspace_api_client: TestClient,
) -> None:
    response = workspace_api_client.get(
        "/api/worker/work-graph/v2/snapshots/snapshot/pull-tickets",
        params={"receiver_workspace_binding_id": "binding", "expected_version": 1},
    )

    assert response.status_code == 401


def test_workspace_snapshot_route_denies_undelegated_worker_before_contract_details(
    workspace_api_client: TestClient,
) -> None:
    worker = create_worker(workspace_api_client, "workspace-invalid-snapshot-worker")
    response = workspace_api_client.post(
        "/api/worker/work-graph/v2/projects/project/snapshots",
        headers={"Authorization": f"Bearer {worker['worker_token']}"},
        json={
            "mutation_id": "invalid-snapshot",
            "repository_ref_id": "repository",
            "source_workspace_binding_id": "binding",
            "handoff_id": "handoff",
            "source_execution_link_id": "execution-link",
            "expected_version": 1,
            "base_commit": "a" * 40,
            "head_commit": "b" * 40,
            "objects": [
                {
                    "object_id": "_invalid",
                    "kind": "commit_bundle",
                    "sha256": "c" * 64,
                    "size_bytes": 1,
                }
            ],
        },
    )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "RESOURCE_ACCESS_DENIED"
