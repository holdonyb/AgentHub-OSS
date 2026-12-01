"""Shared execution context must not present historical runs as current evidence."""

from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from app.core.json import dumps_json
from app.models import (
    AgentArtifact,
    ProjectGrant,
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
from test_organization import call, objective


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


def test_handoff_projects_current_decision_owner_and_authorized_run_evidence(runtime):
    people, goal, role, _ = runtime
    work = dispatched(runtime)
    path = f'/objectives/{goal["id"]}'
    head_id = work["task_head_id"]
    with people[0][0].app.state.SessionLocal() as db:
        head = db.get(WorkTaskHead, head_id)
        evidence(db, head, db.get(WorkRun, head.current_run_id), "支付回归有一项失败")
        evidence(db, head, old_run(db, head, "handoff"), "历史运行全部通过", 10)
        db.commit()

    for key, note in (("old", "争取周五发布"), ("current", "支付回归通过后再定发布日期")):
        version = call(people[0], "GET", path).json()["version"]
        recorded = call(people[0], "POST", path + "/decisions", {"request_key": key, "expected_version": version,
            "kind": "principle", "note": note, "task_head_ids": [head_id]})
        assert recorded.status_code == 200, recorded.text
    current_decision = recorded.json()
    version = call(people[0], "GET").json()["responsibilities"][0]["version"]
    proposal = call(people[0], "POST", f'/responsibilities/{role["id"]}/assignments', {"request_key": "pass-payment",
        "expected_version": version, "user_id": people[1][2]["user"]["id"], "checkpoint": "复验支付失败项"})
    assert proposal.status_code == 200, proposal.text
    assignment = proposal.json()

    detail = call(people[1], "GET", path).json()
    assert detail["handoff"]["decision"]["id"] == current_decision["id"]
    assert detail["handoff"]["decision"]["note"] == "支付回归通过后再定发布日期"
    responsible = detail["handoff"]["responsibilities"][0]
    assert {item["state"]: item["user_id"] for item in responsible["assignments"]} == {
        "active": people[0][2]["user"]["id"], "pending": people[1][2]["user"]["id"]}
    assert any(item["checkpoint"] == "复验支付失败项" for item in responsible["assignments"])
    sources = detail["work"][0]["evidence"]
    assert len(sources) == 1
    reader, headers, _ = people[1]
    evidence_path = f'/api/work-graph/v2/tasks/{head_id}/evidence/{sources[0]["id"]}/content'
    assert reader.get(evidence_path, headers=headers).json()["content_markdown"] == "支付回归有一项失败"

    accept_path = f'/assignments/{assignment["id"]}/accept'
    def accept(key):
        return call(people[1], "POST", accept_path, {"request_key": key, "expected_version": assignment["version"]})
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(accept, ["accept-in-one-tab", "accept-in-other-tab"]))
    assert sorted(response.status_code for response in replies) == [200, 409]
    observed = call(people[0], "GET", path).json()["handoff"]["responsibilities"][0]["assignments"]
    assert [(item["id"], item["state"]) for item in observed] == [(assignment["id"], "active")]

    with people[0][0].app.state.SessionLocal() as db:
        grants = db.scalars(select(ProjectGrant).where(ProjectGrant.user_id == people[1][2]["user"]["id"]))
        for grant in grants:
            grant.state = "revoked"
        db.commit()
    assert call(people[1], "GET", path).status_code == 404
    assert reader.get(evidence_path, headers=headers).status_code == 404

    changed = call(people[0], "PUT", path, objective("change-criteria", expected_version=current_decision["version"],
        criteria=["以新验收条件为准"]))
    assert changed.status_code == 200, changed.text
    result = call(people[0], "GET", path).json()
    assert result["handoff"] == {"decision": None, "responsibilities": []}
    assert len(result["decisions"]) == 2
    assert not result["work"][0].get("evidence")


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
