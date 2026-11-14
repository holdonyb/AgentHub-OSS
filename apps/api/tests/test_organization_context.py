"""Shared execution context must not present historical runs as current evidence."""

from datetime import timedelta
from hashlib import sha256
import json

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from app.core.json import dumps_json
from app.models import (
    AgentArtifact,
    WorkArtifactEvidence,
    WorkRun,
    WorkStep,
    WorkTaskHead,
    utcnow,
)
from app.organization_models import OrganizationWorkLink, OrganizationWorkDependency
from app.organization_runtime import execution_context, read_authorization
from app.core.resource_access import load_delegated_actor
from test_organization_runtime import runtime, dispatched, team  # noqa: F401


def old_run(db, head, suffix):
    source = db.get(WorkRun, head.current_run_id)
    values = {c.name: getattr(source, c.name) for c in WorkRun.__table__.columns}
    values.update(
        run_id="history-" + suffix, revision=source.revision + 10, state="superseded"
    )
    run = WorkRun(**values)
    db.add(run)
    db.flush()
    source_step = db.scalar(select(WorkStep).where(WorkStep.run_id == source.run_id))
    values = {c.name: getattr(source_step, c.name) for c in WorkStep.__table__.columns}
    values.update(step_id="history-step-" + suffix, run_id=run.run_id)
    db.add(WorkStep(**values))
    db.flush()
    return run


def evidence(db, head, run, body, offset=0):
    step = db.scalar(select(WorkStep).where(WorkStep.run_id == run.run_id))
    key = "artifact-" + sha256(body.encode()).hexdigest()[:20]
    db.add(
        AgentArtifact(
            artifact_id=key,
            space_id=head.space_id,
            task_id=head.task_id,
            title=body,
            kind="report",
            mime_type="text/markdown",
            content_markdown=body,
        )
    )
    db.flush()
    db.add(
        WorkArtifactEvidence(
            space_id=head.space_id,
            artifact_id=key,
            task_head_id=head.task_head_id,
            run_id=run.run_id,
            step_id=step.step_id,
            execution_id="captured-execution",
            content_kind="report",
            source_kind="inline",
            mime_type="text/markdown",
            byte_size=len(body.encode()),
            sha256=sha256(body.encode()).hexdigest(),
            captured_at=utcnow(),
            hash_verified_at_creation=True,
            criterion_snapshot_digest=run.criterion_snapshot_digest,
            criterion_keys_json="[]",
            created_at=utcnow() + timedelta(seconds=offset),
        )
    )
    db.flush()


def context(db, head):
    return json.loads(
        execution_context(db, head.space_id, head.task_head_id).split("\n")[-1]
    )


def test_old_runs_cannot_displace_current_evidence(runtime):
    people, _, _, _ = runtime
    work = dispatched(runtime)
    with people[0][0].app.state.SessionLocal() as db:
        head = db.get(WorkTaskHead, work["task_head_id"])
        evidence(db, head, db.get(WorkRun, head.current_run_id), "current source")
        old = old_run(db, head, "own")
        for index in range(7):
            evidence(db, head, old, f"stale source {index}", index + 10)
        db.commit()
        result = context(db, head)
        assert [e["content"] for e in result["evidence"]] == ["current source"]
        assert result["evidence"][0]["source"] == "current"
        assert result["evidence"][0]["history"] is False


def test_dependencies_use_bound_run_and_historical_repairs_are_labelled(runtime):
    people, _, _, _ = runtime
    predecessor = dispatched(runtime, "predecessor")
    work = dispatched(runtime, "current")
    upstream = dispatched(runtime, "upstream", "org-frontend")
    with people[0][0].app.state.SessionLocal() as db:
        head = db.get(WorkTaskHead, work["task_head_id"])
        previous = db.get(WorkTaskHead, predecessor["task_head_id"])
        previous_link = db.get(OrganizationWorkLink, predecessor["id"])
        previous_link.superseded_by = work["id"]
        original_run = db.get(WorkRun, previous_link.run_id)
        evidence(db, previous, original_run, "predecessor failure evidence")
        newer = old_run(db, previous, "predecessor-newer")
        previous.current_run_id = newer.run_id
        evidence(db, previous, newer, "unbound predecessor run", 20)
        parent = db.get(WorkTaskHead, upstream["task_head_id"])
        parent.review_state = "accepted"
        actor = load_delegated_actor(db, head.space_id, previous_link.created_by)
        db.add(
            OrganizationWorkDependency(
                space_id=head.space_id,
                upstream_id=parent.task_head_id,
                downstream_id=head.task_head_id,
                upstream_task_version=parent.version,
                upstream_revision_id=parent.current_task_revision_id,
                upstream_run_id=parent.current_run_id,
                authorization_json=dumps_json(
                    read_authorization(db, actor, [parent.project_id])
                ),
                created_by=actor.actor_id,
            )
        )
        evidence(
            db,
            parent,
            db.get(WorkRun, parent.current_run_id),
            "bound dependency evidence",
        )
        evidence(
            db,
            parent,
            old_run(db, parent, "dependency"),
            "unbound dependency evidence",
            30,
        )
        db.commit()
        result = context(db, head)
        assert {e["content"] for e in result["evidence"]} == {
            "bound dependency evidence",
            "predecessor failure evidence",
        }
        history = next(e for e in result["evidence"] if e["history"])
        assert (
            history["source"] == "repair_predecessor"
            and history["run_id"] == original_run.run_id
        )
        assert history["task_head_id"] == previous.task_head_id
        dependency = next(e for e in result["evidence"] if not e["history"])
        assert (
            dependency["source"] == "dependency"
            and dependency["run_id"] == parent.current_run_id
        )


def test_predecessor_evidence_still_requires_live_model_consent(runtime):
    people, _, _, _ = runtime
    previous = dispatched(runtime, "previous")
    current = dispatched(runtime, "new")
    with people[0][0].app.state.SessionLocal() as db:
        old = db.get(WorkTaskHead, previous["task_head_id"])
        db.get(OrganizationWorkLink, previous["id"]).superseded_by = current["id"]
        evidence(db, old, db.get(WorkRun, old.current_run_id), "private history")
        db.commit()
        head = db.get(WorkTaskHead, current["task_head_id"])
        # The existing guard validates current mandate; historical content must also
        # pass the explicit per-source authorization check before it is returned.
        import app.organization_runtime as mod

        original = mod.read_authorization
        calls = []

        def deny(db, actor, projects):
            calls.append(projects)
            if len(calls) == 1:
                return original(db, actor, projects)
            raise HTTPException(403, "source revoked")

        from unittest.mock import patch

        with patch.object(mod, "read_authorization", deny), patch.object(
            mod, "work_guard", lambda *args, **kwargs: None
        ):
            with pytest.raises(HTTPException):
                context(db, head)
        assert len(calls) == 2


def test_missing_current_head_returns_unavailable_instead_of_attribute_error(
    runtime, monkeypatch
):
    people, _, _, _ = runtime
    work = dispatched(runtime)
    with people[0][0].app.state.SessionLocal() as db:
        space_id = db.get(WorkTaskHead, work["task_head_id"]).space_id
        original_get = db.get

        def missing_head(model, identifier, **kwargs):
            if model is WorkTaskHead and identifier == work["task_head_id"]:
                return None
            return original_get(model, identifier, **kwargs)

        monkeypatch.setattr(db, "get", missing_head)
        with pytest.raises(HTTPException) as error:
            execution_context(db, space_id, work["task_head_id"])
        assert error.value.status_code == 404
        assert error.value.detail["code"] == "ORGANIZATION_WORK_UNAVAILABLE"
