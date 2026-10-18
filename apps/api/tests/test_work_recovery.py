from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest
from sqlalchemy import select

from app.models import AgentArtifact, Event, WorkArtifactEvidence, WorkArtifactVerification, WorkProject, WorkReviewDecision, WorkRun, WorkTaskHead, utcnow
from app.work_graph_service import DecideWorkReviewCommand, ReplaceWorkCompletionCommand, VerifyArtifactEvidenceCommand, WorkGraphActor, WorkGraphService, WorkGraphServiceError
from tests.test_work_graph_evidence import OPERATOR, WORKER, _pending_delivery, evidence_session_factory  # noqa: F401
from tests.conftest import auth_headers, bootstrap_owner


def _replacement(db, *, stale=True):
    service, run, evidence, proposal = _pending_delivery(db)
    if stale:
        previous = db.scalar(select(WorkArtifactVerification).where(
            WorkArtifactVerification.artifact_evidence_id == evidence.artifact_evidence_id,
        ))
        service.verify_artifact_evidence(OPERATOR, VerifyArtifactEvidenceCommand(
            "recheck-evidence", evidence.artifact_evidence_id, "tests-pass",
            previous.artifact_verification_id, 2, "criterion_verified", "manual_recheck",
        ))
    command = ReplaceWorkCompletionCommand(
        "replace-delivery", run.run_id, proposal.task_version, run.revision,
        (evidence.artifact_evidence_id,), "Replace the stale evidence snapshot.", proposal.review_decision_id,
    )
    db.commit()
    return service, command


def test_replacement_preserves_history_and_requires_a_new_human_decision(evidence_session_factory):
    with evidence_session_factory() as db:
        service, command = _replacement(db)
        old = db.get(WorkReviewDecision, command.proposal_id)
        old_digest = old.artifact_set_digest
        result = service.replace_completion_proposal(OPERATOR, command)
        db.commit()
        assert result.review_state == "pending"
        assert result.task_version == command.expected_task_version + 1
        assert result.artifact_set_digest != old_digest
        current = db.get(WorkReviewDecision, result.review_decision_id)
        assert current.predecessor_review_decision_id == old.review_decision_id
        assert current.proposal_id == old.review_decision_id
        assert old.artifact_set_digest == old_digest
        assert old.task_version == command.expected_task_version
        assert db.get(WorkRun, command.run_id).state == "active"
        head = db.get(WorkTaskHead, "wth-evidence")
        assert head.latest_review_decision_id == result.review_decision_id
        assert service.review_proposal_is_current(head, db.get(WorkRun, command.run_id), current,
                                                   list(db.scalars(select(WorkArtifactEvidence))))
        with pytest.raises(WorkGraphServiceError, match="REVIEW_TARGET_STALE"):
            service.decide_review(OPERATOR, DecideWorkReviewCommand(
                "old-accept", old.review_decision_id, old.task_version, command.expected_run_revision, "accept", "",
            ))
        accepted = service.decide_review(OPERATOR, DecideWorkReviewCommand(
            "new-accept", result.review_decision_id, result.task_version, command.expected_run_revision, "accept", "",
        ))
        db.commit()
        assert accepted.review_state == "accepted"
        assert service.replace_completion_proposal(OPERATOR, command) == result
        assert db.get(WorkTaskHead, "wth-evidence").review_state == "accepted"
        assert db.scalar(select(Event).where(Event.event_type == "work_graph.review.replaced")) is not None


def test_replacement_exact_replay_rejects_changed_request(evidence_session_factory):
    with evidence_session_factory() as db:
        service, command = _replacement(db)
        result = service.replace_completion_proposal(OPERATOR, command)
        db.commit()
        assert service.replace_completion_proposal(OPERATOR, command) == result
        with pytest.raises(WorkGraphServiceError, match="MUTATION_ID_REUSED"):
            service.replace_completion_proposal(OPERATOR, replace(command, note_markdown="different"))
        assert db.query(WorkReviewDecision).count() == 2


@pytest.mark.parametrize("invalid", ["current", "content", "rejected", "task_version", "run_revision", "project_archived", "task_archived", "run_cancelled", "proposal_id", "evidence_set"])
def test_invalid_replacement_leaves_no_partial_decision(evidence_session_factory, invalid):
    with evidence_session_factory() as db:
        service, command = _replacement(db, stale=invalid != "current")
        if invalid == "content":
            db.scalar(select(AgentArtifact)).content_markdown = "Changed bytes"
        elif invalid == "rejected":
            verification = db.scalar(select(WorkArtifactVerification).order_by(WorkArtifactVerification.sequence.desc()))
            verification.decision = "rejected"
        elif invalid == "task_version":
            command = replace(command, expected_task_version=99)
        elif invalid == "run_revision":
            command = replace(command, expected_run_revision=99)
        elif invalid == "project_archived":
            db.get(WorkProject, "prj-evidence").archived_at = utcnow()
        elif invalid == "task_archived":
            db.get(WorkTaskHead, "wth-evidence").lifecycle_state = "archived"
        elif invalid == "run_cancelled":
            db.get(WorkRun, command.run_id).state = "cancelled"
        elif invalid == "proposal_id":
            command = replace(command, proposal_id="wrong-proposal")
        elif invalid == "evidence_set":
            command = replace(command, artifact_evidence_ids=("wrong-evidence",))
        db.commit()
        with pytest.raises(WorkGraphServiceError):
            service.replace_completion_proposal(OPERATOR, command)
        db.rollback()
        assert db.query(WorkReviewDecision).count() == 1
        assert db.get(WorkTaskHead, "wth-evidence").version == 2


def test_only_human_in_the_same_space_can_replace(evidence_session_factory):
    with evidence_session_factory() as db:
        service, command = _replacement(db)
        for method in (service.replace_completion_proposal, service.propose_completion):
            with pytest.raises(WorkGraphServiceError, match="REVIEW_FORBIDDEN"):
                method(WORKER, command)
        with pytest.raises(WorkGraphServiceError):
            service.replace_completion_proposal(WorkGraphActor("foreign-space", "user", OPERATOR.actor_id), command)
        assert db.query(WorkReviewDecision).count() == 1


def test_identical_concurrent_replacements_return_one_decision(evidence_session_factory):
    with evidence_session_factory() as db:
        _, command = _replacement(db)
    barrier = Barrier(2)

    def replace_once():
        with evidence_session_factory() as db:
            barrier.wait()
            result = WorkGraphService(db).replace_completion_proposal(OPERATOR, command)
            db.commit()
            return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: replace_once(), range(2)))
    assert results[0] == results[1]
    with evidence_session_factory() as db:
        assert db.query(WorkReviewDecision).count() == 2


def test_replacement_route_preserves_feature_and_role_gates(client):
    from app.models import SpaceMembership

    auth = bootstrap_owner(client)
    headers = auth_headers(auth)
    path = "/api/work-graph/v2/reviews/missing/replace"
    body = {"mutation_id": "replace", "run_id": "missing-run", "expected_task_version": 1,
            "expected_run_revision": 1, "artifact_evidence_ids": ["missing-evidence"], "note_markdown": ""}
    response = client.post(path, headers=headers, json=body)
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "WORK_GRAPH_DISABLED"
    client.app.state.settings.work_graph_v2_api_enabled = True
    client.app.state.settings.work_graph_v2_canonical_writes_enabled = True
    headers["X-AgentHub-Space"] = auth["space"]["space_id"]
    with client.app.state.SessionLocal() as db:
        membership = db.scalar(select(SpaceMembership).where(
            SpaceMembership.space_id == auth["space"]["space_id"], SpaceMembership.user_id == auth["user"]["id"],
        ))
        membership.role = "viewer"
        db.commit()
    assert client.post(path, headers=headers, json=body).status_code == 403
