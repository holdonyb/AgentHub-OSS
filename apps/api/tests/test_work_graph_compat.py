from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.database import reset_database
from app.core.work_graph import canonical_sha256
from app.factory import create_app
from app.models import (
    AgentTask,
    WorkExecutionLink,
    WorkReviewDecision,
    WorkRun,
    WorkStep,
    WorkTaskHead,
)
from tests.conftest import auth_headers, bootstrap_owner, create_worker


@pytest.fixture()
def canonical_compat_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    db_path = tmp_path / "agenthub-work-graph-compat.db"
    monkeypatch.setenv(
        "AGENTHUB_DATABASE_URL", f"sqlite+pysqlite:///{db_path.as_posix()}"
    )
    monkeypatch.setenv("AGENTHUB_BOOTSTRAP_TOKEN", "bootstrap-test-token")
    monkeypatch.setenv("AGENTHUB_WORKER_REGISTRATION_TOKEN", "worker-register-test-token")
    monkeypatch.setenv("AGENTHUB_COOKIE_SECURE", "false")
    monkeypatch.setenv("AGENTHUB_RATE_LIMIT_ENABLED", "false")
    monkeypatch.setenv("AGENTHUB_WORK_GRAPH_V2_API_ENABLED", "true")
    monkeypatch.setenv("AGENTHUB_WORK_GRAPH_V2_CANONICAL_WRITES_ENABLED", "true")
    app = create_app()
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.state.db_engine.dispose()


def _legacy_task_payload(title: str = "Legacy-compatible Work") -> dict[str, object]:
    return {
        "title": title,
        "brief_markdown": "Keep the 1.0 contract stable.",
        "success_criteria_markdown": "Evidence can be reviewed.",
        "submit": False,
    }


def test_flags_off_keep_legacy_task_json_free_of_graph_fields(client: TestClient) -> None:
    auth = bootstrap_owner(client)
    response = client.post(
        "/api/tasks", headers=auth_headers(auth), json=_legacy_task_payload()
    )
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"task"}
    assert "task_head_id" not in response.text
    assert "projection_revision" not in response.text
    assert response.json()["task"]["status"] == "draft"


def test_enabled_unadopted_task_still_uses_exact_legacy_path(
    canonical_compat_client: TestClient,
) -> None:
    auth = bootstrap_owner(canonical_compat_client)
    headers = auth_headers(auth)
    created = canonical_compat_client.post(
        "/api/tasks", headers=headers, json=_legacy_task_payload("Unadopted")
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["task"]["task_id"]
    with canonical_compat_client.app.state.SessionLocal() as db:
        task = db.scalar(select(AgentTask).where(AgentTask.task_id == task_id))
        assert task is not None
        task.status = "ready_to_review"
        db.commit()

    accepted = canonical_compat_client.post(
        f"/api/tasks/{task_id}/review",
        headers=headers,
        json={"action": "accept", "note_markdown": "Legacy accept."},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["task"]["status"] == "accepted"
    with canonical_compat_client.app.state.SessionLocal() as db:
        assert db.scalar(
            select(WorkTaskHead).where(WorkTaskHead.task_id == task_id)
        ) is None


@pytest.mark.parametrize(
    ("action", "expected_review_state"),
    (("accept", "accepted"), ("request_changes", "changes_requested")),
)
def test_adopted_legacy_review_creates_immutable_graph_decision(
    canonical_compat_client: TestClient,
    action: str,
    expected_review_state: str,
) -> None:
    auth = bootstrap_owner(canonical_compat_client)
    headers = auth_headers(auth)
    create_worker(canonical_compat_client, "worker-compat-review")
    created = canonical_compat_client.post(
        "/api/tasks",
        headers=headers,
        json={
            **_legacy_task_payload("Adopted"),
            "success_criteria_markdown": "",
            "target_worker_id": "worker-compat-review",
            "backend": "codex",
            "workspace_root": "E:/work",
        },
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["task"]["task_id"]
    space_id = auth["space"]["space_id"]
    adoption = canonical_compat_client.post(
        "/api/work-graph/v2/adoptions",
        headers=headers,
        json={"mutation_id": "mut-compat-adopt", "source_task_ids": [task_id]},
    )
    assert adoption.status_code == 200, adoption.text
    batch = canonical_compat_client.post(
        f"/api/work-graph/v2/adoptions/{adoption.json()['adoption_run_id']}/batches",
        headers=headers,
        json={
            "mutation_id": "mut-compat-adopt-batch",
            "expected_version": 1,
            "batch_size": 1,
        },
    )
    assert batch.status_code == 200, batch.text
    adoption_detail = canonical_compat_client.get(
        f"/api/work-graph/v2/adoptions/{adoption.json()['adoption_run_id']}",
        headers=headers,
    ).json()
    task_head_id = adoption_detail["items"][0]["task_head_id"]
    run_created = canonical_compat_client.post(
        "/api/work-graph/v2/runs",
        headers=headers,
        json={
            "mutation_id": "mut-compat-run", "task_head_id": task_head_id,
            "expected_task_version": 1,
        },
    )
    assert run_created.status_code == 200, run_created.text
    step_created = canonical_compat_client.post(
        f"/api/work-graph/v2/runs/{run_created.json()['run_id']}/steps",
        headers=headers,
        json={
            "mutation_id": "mut-compat-step",
            "expected_run_version": run_created.json()["version"],
            "key": "implement", "kind": "implement", "title": "Implement",
            "objective_markdown": "Produce the accepted result.",
            "sequence_hint": 0, "required_capabilities": [],
            "authority_policy": {},
        },
    )
    assert step_created.status_code == 200, step_created.text
    activated = canonical_compat_client.post(
        f"/api/work-graph/v2/runs/{run_created.json()['run_id']}/activate",
        headers=headers,
        json={
            "mutation_id": "mut-compat-activate",
            "expected_version": step_created.json()["version"],
        },
    )
    assert activated.status_code == 200, activated.text
    empty_artifact_digest = canonical_sha256([])
    with canonical_compat_client.app.state.SessionLocal() as db:
        task = db.scalar(select(AgentTask).where(AgentTask.task_id == task_id))
        assert task is not None
        task.status = "ready_to_review"
        head = db.scalar(select(WorkTaskHead).where(WorkTaskHead.task_id == task_id))
        run = db.scalar(
            select(WorkRun).where(WorkRun.run_id == run_created.json()["run_id"])
        )
        step = db.scalar(
            select(WorkStep).where(WorkStep.step_id == step_created.json()["step_id"])
        )
        assert head is not None and run is not None and step is not None
        head.execution_state = "succeeded"
        head.review_state = "pending"
        head.attention_state = "review_required"
        head.latest_review_decision_id = "wrd-proposal"
        step.execution_state = "succeeded"
        proposal = WorkReviewDecision(
            review_decision_id="wrd-proposal", space_id=space_id,
            task_head_id=head.task_head_id, run_id=run.run_id,
            proposal_id=None, predecessor_review_decision_id=None,
            decision="propose_completion", task_version=1, run_revision=1,
            task_revision_id=run.task_revision_id,
            task_revision_digest=run.task_revision_digest,
            criterion_snapshot_digest=run.criterion_snapshot_digest,
            artifact_evidence_ids_json="[]", artifact_set_digest=empty_artifact_digest,
            note_markdown="Ready.", reviewer_actor_class="worker",
            reviewer_actor_id="worker-compat",
        )
        db.add(proposal)
        db.commit()

    accepted = canonical_compat_client.post(
        f"/api/tasks/{task_id}/review",
        headers=headers,
        json={"action": action, "note_markdown": "Reviewed from Workbench."},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["task"]["status"] == (
        "accepted" if action == "accept" else "queued"
    )
    assert set(accepted.json()) == (
        {"task"} if action == "accept" else {"task", "job"}
    )
    with canonical_compat_client.app.state.SessionLocal() as db:
        head = db.scalar(select(WorkTaskHead).where(WorkTaskHead.task_id == task_id))
        run = db.scalar(
            select(WorkRun).where(WorkRun.run_id == run_created.json()["run_id"])
        )
        decisions = list(
            db.scalars(
                select(WorkReviewDecision)
                .where(WorkReviewDecision.task_head_id == task_head_id)
                .order_by(WorkReviewDecision.created_at.asc())
            )
        )
        assert head is not None and head.review_state == expected_review_state
        assert head.version == 2
        assert run is not None and run.state == (
            "succeeded" if action == "accept" else "superseded"
        )
        assert [decision.decision for decision in decisions] == [
            "propose_completion", action
        ]
        assert decisions[-1].note_markdown == "Reviewed from Workbench."
        if action == "request_changes":
            successor = db.scalar(
                select(WorkRun).where(WorkRun.run_id == head.current_run_id)
            )
            link = db.scalar(
                select(WorkExecutionLink).where(
                    WorkExecutionLink.job_id == accepted.json()["job"]["job_id"]
                )
            )
            assert successor is not None and successor.state == "active"
            assert successor.predecessor_run_id == run.run_id
            assert link is not None and link.run_id == successor.run_id
