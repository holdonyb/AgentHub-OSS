from __future__ import annotations

import hashlib
import json
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import Settings
from app.core.resource_access import capture_job_authorization, load_delegated_actor
from app.factory import create_app
from app.models import (
    AgentArtifact,
    AgentTaskExecution,
    Job,
    RuntimeConversation,
    RuntimeInstance,
)
from tests.conftest import auth_headers, bootstrap_owner, create_worker, login


def _settings(db_path: Path, transfer_dir: Path, *, v2: bool) -> Settings:
    return Settings(
        database_url=f"sqlite+pysqlite:///{db_path.as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        file_transfer_dir=str(transfer_dir),
        work_graph_v2_api_enabled=v2,
        work_graph_v2_canonical_writes_enabled=v2,
    )


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def _add_execution_primitives(
    client: TestClient,
    *,
    space_id: str,
    task_id: str,
    worker_id: str,
    user_id: str,
    key: str,
    attempt: int = 1,
    generation: int = 1,
) -> tuple[str, str, str]:
    conversation_id = f"cnv-e2e-{key}"
    runtime_id = f"rtm-e2e-{key}-g{generation}"
    job_id = f"job-e2e-{key}-a{attempt}"
    execution_id = f"tex-e2e-{key}-a{attempt}"
    with client.app.state.SessionLocal() as db:
        if generation == 1:
            db.add(
                RuntimeConversation(
                    conversation_id=conversation_id,
                    space_id=space_id,
                    provider="codex",
                    provider_scope_ref=f"scope-{key}",
                    provider_conversation_ref=f"conversation-{key}",
                    compat_session_id=f"session-e2e-{key}",
                    active_generation=1,
                )
            )
        db.add(
            RuntimeInstance(
                runtime_id=runtime_id,
                space_id=space_id,
                conversation_id=conversation_id,
                generation=generation,
                owner_worker_id=worker_id,
                adapter_name="codex",
                adapter_version="1",
                protocol_version="runtime-events.v1",
            )
        )
        job = Job(
            space_id=space_id,
            job_id=job_id,
            kind="task_execute",
            worker_id=worker_id,
            workspace_root="E:/work",
            created_by=user_id,
            status="queued",
            payload_json=json.dumps({"task_id": task_id}),
        )
        db.add(job)
        db.add(
            AgentTaskExecution(
                space_id=space_id,
                execution_id=execution_id,
                task_id=task_id,
                job_id=job_id,
                attempt_number=attempt,
                status="queued",
            )
        )
        db.flush()
        capture_job_authorization(db, job, load_delegated_actor(db, space_id, user_id))
        db.commit()
    return runtime_id, job_id, execution_id


def test_multistep_graph_survives_restart_and_rolls_back_to_legacy_projection(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "work-graph-e2e.db"
    transfer_dir = tmp_path / "transfers"
    first_app = create_app(_settings(db_path, transfer_dir, v2=True))
    worker_token = ""
    before_restart_graph: dict[str, object]
    before_restart_detail: dict[str, object]

    with TestClient(first_app) as client:
        auth = bootstrap_owner(client)
        headers = auth_headers(auth)
        worker = create_worker(client, "worker-e2e")
        worker_token = worker["worker_token"]
        worker_headers = {"Authorization": f"Bearer {worker_token}"}
        primary = _ok(
            client.post(
                "/api/tasks",
                headers=headers,
                json={
                    "title": "Ship restart-safe Work",
                    "brief_markdown": "Prove Work survives its Sessions.",
                    "success_criteria_markdown": "Verified evidence is accepted.",
                    "submit": False,
                },
            )
        )["task"]
        related = _ok(
            client.post(
                "/api/tasks",
                headers=headers,
                json={
                    "title": "Document recovery",
                    "brief_markdown": "Keep the recovery contract visible.",
                    "success_criteria_markdown": "",
                    "submit": False,
                },
            )
        )["task"]
        adoption = _ok(
            client.post(
                "/api/work-graph/v2/adoptions",
                headers=headers,
                json={
                    "mutation_id": "mut-e2e-adopt",
                    "source_task_ids": sorted(
                        [primary["task_id"], related["task_id"]]
                    ),
                },
            )
        )
        _ok(
            client.post(
                f"/api/work-graph/v2/adoptions/{adoption['adoption_run_id']}/batches",
                headers=headers,
                json={
                    "mutation_id": "mut-e2e-adopt-batch",
                    "expected_version": 1,
                    "batch_size": 2,
                },
            )
        )
        adoption_detail = _ok(
            client.get(
                f"/api/work-graph/v2/adoptions/{adoption['adoption_run_id']}",
                headers=headers,
            )
        )
        heads = {
            item["source_task_id"]: item["task_head_id"]
            for item in adoption_detail["items"]
        }
        task_head_id = heads[primary["task_id"]]
        related_head_id = heads[related["task_id"]]
        project_id = adoption_detail["project_id"]

        first_page = _ok(
            client.get(
                f"/api/work-graph/v2/projects/{project_id}/graph?limit=1",
                headers=headers,
            )
        )
        assert first_page["next_cursor"] is not None
        relation_payload = {
            "mutation_id": "mut-e2e-related",
            "expected_graph_version": first_page["graph_version"],
            "kind": "related",
            "source_task_head_id": task_head_id,
            "target_task_head_id": related_head_id,
        }
        relation = _ok(
            client.post(
                f"/api/work-graph/v2/projects/{project_id}/relations",
                headers=headers,
                json=relation_payload,
            )
        )
        replayed_relation = _ok(
            client.post(
                f"/api/work-graph/v2/projects/{project_id}/relations",
                headers=headers,
                json=relation_payload,
            )
        )
        assert replayed_relation == relation
        changed_page = client.get(
            f"/api/work-graph/v2/projects/{project_id}/graph"
            f"?limit=1&graph_version={first_page['graph_version']}"
            f"&cursor={first_page['next_cursor']}",
            headers=headers,
        )
        assert changed_page.status_code == 409
        assert changed_page.json()["detail"]["code"] == "WORK_GRAPH_VERSION_CONFLICT"

        run = _ok(
            client.post(
                "/api/work-graph/v2/runs",
                headers=headers,
                json={
                    "mutation_id": "mut-e2e-run",
                    "task_head_id": task_head_id,
                    "expected_task_version": 1,
                },
            )
        )
        steps: dict[str, dict[str, object]] = {}
        run_version = run["version"]
        for sequence, (key, kind) in enumerate(
            (("plan", "plan"), ("implement", "implement"), ("test", "test"), ("review", "review"))
        ):
            result = _ok(
                client.post(
                    f"/api/work-graph/v2/runs/{run['run_id']}/steps",
                    headers=headers,
                    json={
                        "mutation_id": f"mut-e2e-step-{key}",
                        "expected_run_version": run_version,
                        "key": key,
                        "kind": kind,
                        "title": key.title(),
                        "objective_markdown": f"Complete the {key} stage.",
                        "sequence_hint": sequence,
                        "required_capabilities": [key],
                        "authority_policy": {"mode": "workspace_write"},
                    },
                )
            )
            run_version = result["version"]
            steps[key] = {"step_id": result["step_id"]}
        for prerequisite, dependent in (
            ("plan", "implement"),
            ("plan", "test"),
            ("implement", "review"),
            ("test", "review"),
        ):
            result = _ok(
                client.post(
                    f"/api/work-graph/v2/runs/{run['run_id']}/dependencies",
                    headers=headers,
                    json={
                        "mutation_id": f"mut-e2e-dep-{prerequisite}-{dependent}",
                        "expected_run_version": run_version,
                        "prerequisite_step_id": steps[prerequisite]["step_id"],
                        "dependent_step_id": steps[dependent]["step_id"],
                    },
                )
            )
            run_version = result["version"]
        activated = _ok(
            client.post(
                f"/api/work-graph/v2/runs/{run['run_id']}/activate",
                headers=headers,
                json={
                    "mutation_id": "mut-e2e-activate",
                    "expected_version": run_version,
                },
            )
        )

        space_id = auth["space"]["space_id"]
        for execution_attempt, key in enumerate(steps, start=1):
            runtime_id, job_id, execution_id = _add_execution_primitives(
                client,
                space_id=space_id,
                task_id=primary["task_id"],
                worker_id="worker-e2e",
                user_id=auth["user"]["id"],
                key=key,
                attempt=execution_attempt,
            )
            bound = _ok(
                client.post(
                    "/api/work-graph/v2/executions/bind",
                    headers=headers,
                    json={
                        "mutation_id": f"mut-e2e-bind-{key}",
                        "run_id": run["run_id"],
                        "step_id": steps[key]["step_id"],
                        "expected_step_version": 1,
                        "attempt_number": 1,
                        "execution_id": execution_id,
                        "job_id": job_id,
                        "runtime_id": runtime_id,
                        "runtime_generation": 1,
                        "link_reason": "operator_assignment",
                    },
                )
            )
            steps[key] |= {
                "runtime_id": runtime_id,
                "execution_id": execution_id,
                "execution_link_id": bound["execution_link_id"],
                "version": bound["step_version"],
            }

        plan_done = _ok(
            client.post(
                "/api/worker/work-graph/v2/steps/transition",
                headers=worker_headers,
                json={
                    "mutation_id": "mut-e2e-plan-done",
                    "execution_id": steps["plan"]["execution_id"],
                    "expected_step_version": steps["plan"]["version"],
                    "state": "succeeded",
                    "runtime_id": steps["plan"]["runtime_id"],
                    "runtime_generation": 1,
                },
            )
        )
        steps["plan"]["version"] = plan_done["step_version"]

        evidence_ids: list[str] = []
        for key in ("implement", "test"):
            running = _ok(
                client.post(
                    "/api/internal/work-graph/v2/steps/transition",
                    headers=worker_headers,
                    json={
                        "mutation_id": f"mut-e2e-{key}-running",
                        "execution_id": steps[key]["execution_id"],
                        "expected_step_version": steps[key]["version"],
                        "state": "running",
                        "runtime_id": steps[key]["runtime_id"],
                        "runtime_generation": 1,
                    },
                )
            )
            checkpoint = _ok(
                client.post(
                    "/api/worker/work-graph/v2/checkpoints",
                    headers=worker_headers,
                    json={
                        "mutation_id": f"mut-e2e-{key}-checkpoint",
                        "run_id": run["run_id"],
                        "step_id": steps[key]["step_id"],
                        "expected_task_version": 1,
                        "expected_run_version": activated["version"],
                        "expected_step_version": running["step_version"],
                        "predecessor_checkpoint_id": None,
                        "execution_link_id": steps[key]["execution_link_id"],
                        "runtime_id": steps[key]["runtime_id"],
                        "runtime_generation": 1,
                        "summary_markdown": f"{key.title()} checkpoint is durable.",
                        "state": {"stage": key, "status": "passed"},
                        "payload_schema": "work-checkpoint.v1",
                    },
                )
            )
            content = f"{key.title()} evidence passed."
            artifact_id = f"artifact-e2e-{key}"
            with client.app.state.SessionLocal() as db:
                db.add(
                    AgentArtifact(
                        artifact_id=artifact_id,
                        space_id=space_id,
                        task_id=primary["task_id"],
                        kind="test_result" if key == "test" else "report",
                        title=f"{key.title()} evidence",
                        content_markdown=content,
                        mime_type="text/markdown",
                        created_by="agent",
                    )
                )
                db.commit()
            evidence = _ok(
                client.post(
                    "/api/worker/work-graph/v2/evidence",
                    headers=worker_headers,
                    json={
                        "mutation_id": f"mut-e2e-{key}-evidence",
                        "artifact_id": artifact_id,
                        "run_id": run["run_id"],
                        "step_id": steps[key]["step_id"],
                        "checkpoint_id": checkpoint["checkpoint_id"],
                        "execution_link_id": steps[key]["execution_link_id"],
                        "runtime_id": steps[key]["runtime_id"],
                        "runtime_generation": 1,
                        "content_kind": "test_result" if key == "test" else "report",
                        "source_kind": "inline",
                        "mime_type": "text/markdown",
                        "byte_size": len(content.encode("utf-8")),
                        "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                        "criterion_keys": (
                            ["legacy-success-criteria"] if key == "test" else []
                        ),
                    },
                )
            )
            evidence_ids.append(evidence["artifact_evidence_id"])
            succeeded = _ok(
                client.post(
                    "/api/worker/work-graph/v2/steps/transition",
                    headers=worker_headers,
                    json={
                        "mutation_id": f"mut-e2e-{key}-done",
                        "execution_id": steps[key]["execution_id"],
                        "expected_step_version": checkpoint["step_version"],
                        "state": "succeeded",
                        "runtime_id": steps[key]["runtime_id"],
                        "runtime_generation": 1,
                    },
                )
            )
            steps[key]["version"] = succeeded["step_version"]

        before_restart_graph = _ok(
            client.get(
                f"/api/work-graph/v2/projects/{project_id}/graph", headers=headers
            )
        )
        before_restart_detail = _ok(
            client.get(
                f"/api/work-graph/v2/tasks/{task_head_id}", headers=headers
            )
        )
    first_app.state.db_engine.dispose()

    second_app = create_app(_settings(db_path, transfer_dir, v2=True))
    with TestClient(second_app) as client:
        auth = login(client)
        headers = auth_headers(auth)
        worker_headers = {"Authorization": f"Bearer {worker_token}"}
        assert _ok(
            client.get(
                f"/api/work-graph/v2/projects/{project_id}/graph", headers=headers
            )
        ) == before_restart_graph
        assert _ok(
            client.get(
                f"/api/work-graph/v2/tasks/{task_head_id}", headers=headers
            )
        ) == before_restart_detail

        stale_step = client.post(
            "/api/worker/work-graph/v2/steps/transition",
            headers=worker_headers,
            json={
                "mutation_id": "mut-e2e-review-stale-version",
                "execution_id": steps["review"]["execution_id"],
                "expected_step_version": 1,
                "state": "succeeded",
                "runtime_id": steps["review"]["runtime_id"],
                "runtime_generation": 1,
            },
        )
        assert stale_step.status_code == 409
        assert stale_step.json()["detail"]["code"] == "WORK_GRAPH_STEP_VERSION_CONFLICT"
        assert _ok(
            client.get(f"/api/work-graph/v2/tasks/{task_head_id}", headers=headers)
        ) == before_restart_detail

        with client.app.state.SessionLocal() as db:
            conversation = db.scalar(
                select(RuntimeConversation).where(
                    RuntimeConversation.conversation_id == "cnv-e2e-review"
                )
            )
            old_runtime = db.scalar(
                select(RuntimeInstance).where(
                    RuntimeInstance.runtime_id == steps["review"]["runtime_id"]
                )
            )
            assert conversation is not None and old_runtime is not None
            conversation.active_generation = 2
            old_runtime.lifecycle_state = "fenced"
            db.commit()
        stale_generation = client.post(
            "/api/worker/work-graph/v2/steps/transition",
            headers=worker_headers,
            json={
                "mutation_id": "mut-e2e-review-stale-generation",
                "execution_id": steps["review"]["execution_id"],
                "expected_step_version": steps["review"]["version"],
                "state": "succeeded",
                "runtime_id": steps["review"]["runtime_id"],
                "runtime_generation": 1,
            },
        )
        assert stale_generation.status_code == 409
        assert stale_generation.json()["detail"]["code"] == "WORK_GRAPH_RUNTIME_GENERATION_STALE"

        runtime2, job2, execution2 = _add_execution_primitives(
            client,
            space_id=auth["space"]["space_id"],
            task_id=primary["task_id"],
            worker_id="worker-e2e",
            user_id=auth["user"]["id"],
            key="review",
            attempt=5,
            generation=2,
        )
        rebound = _ok(
            client.post(
                "/api/work-graph/v2/executions/bind",
                headers=headers,
                json={
                    "mutation_id": "mut-e2e-bind-review-restart",
                    "run_id": run["run_id"],
                    "step_id": steps["review"]["step_id"],
                    "expected_step_version": steps["review"]["version"],
                    "attempt_number": 2,
                    "execution_id": execution2,
                    "job_id": job2,
                    "runtime_id": runtime2,
                    "runtime_generation": 2,
                    "link_reason": "worker_restart",
                },
            )
        )
        _ok(
            client.post(
                "/api/worker/work-graph/v2/steps/transition",
                headers=worker_headers,
                json={
                    "mutation_id": "mut-e2e-review-done",
                    "execution_id": execution2,
                    "expected_step_version": rebound["step_version"],
                    "state": "succeeded",
                    "runtime_id": runtime2,
                    "runtime_generation": 2,
                },
            )
        )

        test_evidence = next(
            item for item in _ok(
                client.get(f"/api/work-graph/v2/tasks/{task_head_id}", headers=headers)
            )["evidence"]
            if item["criterion_keys"] == ["legacy-success-criteria"]
        )
        _ok(
            client.post(
                f"/api/work-graph/v2/evidence/{test_evidence['artifact_evidence_id']}/verify",
                headers=headers,
                json={
                    "mutation_id": "mut-e2e-verify",
                    "criterion_key": "legacy-success-criteria",
                    "predecessor_artifact_verification_id": None,
                    "sequence": 1,
                    "decision": "criterion_verified",
                    "reason_classification": "manual_review",
                },
            )
        )
        proposal = _ok(
            client.post(
                "/api/worker/work-graph/v2/completion-proposals",
                headers=worker_headers,
                json={
                    "mutation_id": "mut-e2e-proposal",
                    "run_id": run["run_id"],
                    "expected_task_version": 1,
                    "expected_run_revision": 1,
                    "artifact_evidence_ids": sorted(evidence_ids),
                    "note_markdown": "All DAG steps and evidence are complete.",
                },
            )
        )
        stale_accept = client.post(
            f"/api/work-graph/v2/reviews/{proposal['review_decision_id']}/decision",
            headers=headers,
            json={
                "mutation_id": "mut-e2e-accept-stale",
                "expected_task_version": proposal["task_version"] - 1,
                "expected_run_revision": 1,
                "decision": "accept",
                "note_markdown": "Stale review must fail.",
            },
        )
        assert stale_accept.status_code == 409
        assert stale_accept.json()["detail"]["code"] == "WORK_GRAPH_REVIEW_TARGET_STALE"
        pending = _ok(
            client.get(f"/api/work-graph/v2/tasks/{task_head_id}", headers=headers)
        )
        assert pending["task"]["review_state"] == "pending"
        accept_payload = {
            "mutation_id": "mut-e2e-accept",
            "expected_task_version": proposal["task_version"],
            "expected_run_revision": 1,
            "decision": "accept",
            "note_markdown": "Evidence accepted by the owner.",
        }
        accepted = _ok(
            client.post(
                f"/api/work-graph/v2/reviews/{proposal['review_decision_id']}/decision",
                headers=headers,
                json=accept_payload,
            )
        )
        replayed_accept = _ok(
            client.post(
                f"/api/work-graph/v2/reviews/{proposal['review_decision_id']}/decision",
                headers=headers,
                json=accept_payload,
            )
        )
        assert replayed_accept == accepted
        assert accepted["review_state"] == "accepted"
    second_app.state.db_engine.dispose()

    rollback_app = create_app(_settings(db_path, transfer_dir, v2=False))
    with TestClient(rollback_app) as client:
        auth = login(client)
        headers = auth_headers(auth)
        disabled = client.get(
            f"/api/work-graph/v2/tasks/{task_head_id}", headers=headers
        )
        assert disabled.status_code == 404
        assert disabled.json()["detail"]["code"] == "WORK_GRAPH_DISABLED"
        legacy = _ok(client.get(f"/api/tasks/{primary['task_id']}", headers=headers))
        assert legacy["task"]["status"] == "accepted"
        assert legacy["task"]["title"] == "Ship restart-safe Work"
    rollback_app.state.db_engine.dispose()
