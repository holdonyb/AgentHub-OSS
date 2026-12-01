from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import Base, create_db_engine, create_session_local
from app.core.work_graph import canonical_sha256
from app.models import (
    AgentArtifact,
    AgentTask,
    AgentTaskExecution,
    Job,
    RuntimeConversation,
    RuntimeInstance,
    Space,
    WorkProject,
    WorkCheckpoint,
    WorkArtifactEvidence,
    WorkRun,
    WorkReviewDecision,
    WorkTaskHead,
    WorkTaskRevision,
)
from app.work_graph_service import (
    AcknowledgeWorkHandoffCommand,
    ActivateWorkRunCommand,
    AddWorkStepCommand,
    AttachArtifactEvidenceCommand,
    BindExistingExecutionCommand,
    CreateWorkCheckpointCommand,
    CreateWorkHandoffCommand,
    CreateWorkRunCommand,
    DecideWorkReviewCommand,
    ProposeWorkCompletionCommand,
    RequestWorkReviewChangesCommand,
    TransitionLinkedStepCommand,
    VerifyArtifactEvidenceCommand,
    WorkGraphActor,
    WorkGraphService,
    WorkGraphServiceError,
)


OPERATOR = WorkGraphActor("spc-evidence", "user", "usr-operator")
WORKER = WorkGraphActor("spc-evidence", "worker", "worker-one")


@pytest.fixture()
def evidence_session_factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(
        f"sqlite+pysqlite:///{(tmp_path / 'work-graph-evidence.db').as_posix()}"
    )
    Base.metadata.create_all(engine)
    session_local = create_session_local(engine)
    criteria = [
        {
            "key": "tests-pass",
            "text": "The focused tests pass",
            "verification_contract": "manual_review",
        }
    ]
    with session_local() as db:
        db.add(Space(space_id="spc-evidence", name="Evidence", slug="evidence"))
        db.commit()
        db.add_all(
            (
                WorkProject(
                    project_id="prj-evidence", space_id="spc-evidence",
                    name="Evidence", created_by="usr-operator",
                ),
                AgentTask(
                    space_id="spc-evidence", task_id="tsk-evidence",
                    title="Evidence", status="draft",
                ),
                RuntimeConversation(
                    conversation_id="cnv-evidence", space_id="spc-evidence",
                    provider="codex", provider_scope_ref="scope",
                    provider_conversation_ref="conversation",
                    compat_session_id="ses-evidence", active_generation=1,
                ),
            )
        )
        db.commit()
        db.add_all(
            (
                WorkTaskHead(
                    task_head_id="wth-evidence", space_id="spc-evidence",
                    project_id="prj-evidence", task_id="tsk-evidence",
                    current_task_revision_id="wtr-evidence",
                ),
                WorkTaskRevision(
                    task_revision_id="wtr-evidence", space_id="spc-evidence",
                    task_head_id="wth-evidence", project_id="prj-evidence",
                    task_id="tsk-evidence", revision_number=1,
                    canonical_title="Evidence", canonical_brief_markdown="",
                    acceptance_criteria_json=json.dumps(criteria),
                    criterion_schema_version=1,
                    criterion_digest=canonical_sha256(criteria),
                    envelope_sha256=canonical_sha256(
                        {"title": "Evidence", "brief": "", "criteria": criteria}
                    ),
                    source_classification="created", created_by_actor_class="user",
                    created_by_actor_id="usr-operator",
                ),
                RuntimeInstance(
                    runtime_id="rtm-evidence", space_id="spc-evidence",
                    conversation_id="cnv-evidence", generation=1,
                    owner_worker_id="worker-one", adapter_name="codex",
                    adapter_version="1", protocol_version="runtime-events.v1",
                ),
            )
        )
        db.commit()
    try:
        yield session_local
    finally:
        engine.dispose()


def _active_execution(db: Session) -> tuple[object, str, object]:
    service = WorkGraphService(db)
    run = service.create_run(
        OPERATOR, CreateWorkRunCommand("mut-run", "wth-evidence", 1)
    )
    step = service.add_step(
        OPERATOR,
        AddWorkStepCommand(
            "mut-step", run.run_id, run.version, "implement", "implement",
            "Implement", "Produce evidence", 0, "[]", "{}",
        ),
    )
    run = service.activate_run(
        OPERATOR, ActivateWorkRunCommand("mut-activate", run.run_id, step.version)
    )
    job = Job(
        space_id="spc-evidence", job_id="job-evidence", kind="task_execute",
        worker_id="worker-one", status="running",
        payload_json=json.dumps({"task_id": "tsk-evidence"}),
    )
    execution = AgentTaskExecution(
        space_id="spc-evidence", execution_id="tex-evidence",
        task_id="tsk-evidence", job_id=job.job_id, attempt_number=1,
        status="running",
    )
    db.add_all((job, execution))
    db.flush()
    link = service.bind_existing_execution(
        OPERATOR,
        BindExistingExecutionCommand(
            "mut-bind", run.run_id, step.step_id, 1, 1,
            execution.execution_id, job.job_id, "rtm-evidence", 1,
            "operator_assignment",
        ),
    )
    return run, step.step_id, link


def _checkpoint(db: Session, run: object, step_id: str, link: object):
    return WorkGraphService(db).create_checkpoint(
        WORKER,
        CreateWorkCheckpointCommand(
            mutation_id="mut-checkpoint", run_id=run.run_id, step_id=step_id,
            expected_task_version=1, expected_run_version=run.version,
            expected_step_version=link.step_version,
            predecessor_checkpoint_id=None,
            execution_link_id=link.execution_link_id,
            runtime_id="rtm-evidence", runtime_generation=1,
            summary_markdown="Implementation is ready for review.",
            state={"files": ["src/example.ts"], "tests": "passed"},
            payload_schema="work-checkpoint.v1",
        ),
    )


def test_handoff_receipt_requires_exact_envelope_digest(
    evidence_session_factory: sessionmaker[Session],
) -> None:
    with evidence_session_factory() as db:
        run, step_id, link = _active_execution(db)
        checkpoint = _checkpoint(db, run, step_id, link)
        handoff = WorkGraphService(db).create_handoff(
            WORKER,
            CreateWorkHandoffCommand(
                mutation_id="mut-handoff", run_id=run.run_id, step_id=step_id,
                expected_task_version=1, expected_run_version=run.version,
                expected_step_version=checkpoint.step_version,
                source_checkpoint_id=checkpoint.checkpoint_id,
                execution_link_id=link.execution_link_id,
                runtime_id="rtm-evidence", runtime_generation=1,
                objective_markdown="Independently review the implementation.",
                constraints={"network": "disabled"},
                acceptance_criteria=["tests-pass"], unresolved_risks=[],
                artifact_refs=[], checkpoint_refs=[checkpoint.checkpoint_id],
                workspace_context={"repository": "repo-fingerprint"},
                requested_role="reviewer", authority_policy={"mode": "read_only"},
                required_capabilities=["review"],
                receiver_worker_selector=None, receiver_provider_selector="codex",
                receiver_runtime_selector=None, envelope_schema="work-handoff.v1",
            ),
        )
        with pytest.raises(
            WorkGraphServiceError, match="WORK_GRAPH_HANDOFF_DIGEST_MISMATCH"
        ):
            WorkGraphService(db).acknowledge_handoff(
                WORKER,
                AcknowledgeWorkHandoffCommand(
                    "mut-ack-bad", handoff.handoff_id, "0" * 64, "accepted", "ready",
                    "rtm-evidence", 1,
                ),
            )
        accepted = WorkGraphService(db).acknowledge_handoff(
            WORKER,
            AcknowledgeWorkHandoffCommand(
                "mut-ack", handoff.handoff_id, handoff.envelope_sha256,
                "accepted", "ready", "rtm-evidence", 1,
            ),
        )
        replay = WorkGraphService(db).acknowledge_handoff(
            WORKER,
            AcknowledgeWorkHandoffCommand(
                "mut-ack", handoff.handoff_id, handoff.envelope_sha256,
                "accepted", "ready", "rtm-evidence", 1,
            ),
        )
        db.commit()

    assert replay == accepted


def test_artifact_set_digest_batches_verification_reads(
    evidence_session_factory: sessionmaker[Session],
) -> None:
    with evidence_session_factory() as db:
        run, step_id, link = _active_execution(db)
        checkpoint = _checkpoint(db, run, step_id, link)
        service = WorkGraphService(db)
        _attach_evidence(
            db, service, run, step_id, link, checkpoint.checkpoint_id,
            "artifact-batch-one", "First evidence.", "mut-batch-one",
        )
        _attach_evidence(
            db, service, run, step_id, link, checkpoint.checkpoint_id,
            "artifact-batch-two", "Second evidence.", "mut-batch-two",
        )
        evidence = list(
            db.scalars(
                select(WorkArtifactEvidence).where(
                    WorkArtifactEvidence.run_id == run.run_id
                )
            )
        )
        statements: list[str] = []

        def capture_statement(*args: object) -> None:
            statements.append(str(args[2]))

        assert db.bind is not None
        event.listen(db.bind, "before_cursor_execute", capture_statement)
        try:
            service._artifact_set_digest(evidence)
        finally:
            event.remove(db.bind, "before_cursor_execute", capture_statement)

    verification_reads = [
        statement for statement in statements
        if "FROM work_artifact_verifications" in statement
    ]
    assert len(verification_reads) == 1


def test_stale_review_cannot_accept_new_artifact_set(
    evidence_session_factory: sessionmaker[Session],
) -> None:
    with evidence_session_factory() as db:
        run, step_id, link = _active_execution(db)
        checkpoint = _checkpoint(db, run, step_id, link)
        service = WorkGraphService(db)
        first = _attach_evidence(
            db, service, run, step_id, link, checkpoint.checkpoint_id,
            "artifact-one", "Focused tests passed.", "mut-evidence-one",
        )
        service.verify_artifact_evidence(
            OPERATOR,
            VerifyArtifactEvidenceCommand(
                "mut-verify-one", first.artifact_evidence_id, "tests-pass",
                None, 1, "criterion_verified", "manual_review",
            ),
        )
        service.transition_linked_step(
            WORKER,
            TransitionLinkedStepCommand(
                "mut-step-succeeded", "tex-evidence", checkpoint.step_version,
                "succeeded", "rtm-evidence", 1,
            ),
        )
        proposal = service.propose_completion(
            WORKER,
            ProposeWorkCompletionCommand(
                "mut-propose", run.run_id, 1, run.revision,
                (first.artifact_evidence_id,), "Ready for review",
            ),
        )
        _attach_evidence(
            db, service, run, step_id, link, checkpoint.checkpoint_id,
            "artifact-two", "Additional evidence.", "mut-evidence-two",
        )
        with pytest.raises(
            WorkGraphServiceError, match="WORK_GRAPH_REVIEW_TARGET_STALE"
        ):
            service.decide_review(
                OPERATOR,
                DecideWorkReviewCommand(
                    "mut-accept", proposal.review_decision_id, proposal.task_version,
                    run.revision, "accept", "Evidence accepted.",
                ),
            )


def test_stale_review_cannot_accept_changed_verification_set(
    evidence_session_factory: sessionmaker[Session],
) -> None:
    with evidence_session_factory() as db:
        run, step_id, link = _active_execution(db)
        checkpoint = _checkpoint(db, run, step_id, link)
        service = WorkGraphService(db)
        evidence = _attach_evidence(
            db, service, run, step_id, link, checkpoint.checkpoint_id,
            "artifact-verification-change", "Initial proof.",
            "mut-evidence-verification-change",
        )
        verified = service.verify_artifact_evidence(
            OPERATOR,
            VerifyArtifactEvidenceCommand(
                "mut-verify-before-proposal", evidence.artifact_evidence_id,
                "tests-pass", None, 1, "criterion_verified", "manual_review",
            ),
        )
        service.transition_linked_step(
            WORKER,
            TransitionLinkedStepCommand(
                "mut-finish-verification-change", "tex-evidence",
                checkpoint.step_version, "succeeded", "rtm-evidence", 1,
            ),
        )
        proposal = service.propose_completion(
            WORKER,
            ProposeWorkCompletionCommand(
                "mut-propose-verification-change", run.run_id, 1, run.revision,
                (evidence.artifact_evidence_id,), "Ready",
            ),
        )
        service.verify_artifact_evidence(
            OPERATOR,
            VerifyArtifactEvidenceCommand(
                "mut-reject-after-proposal", evidence.artifact_evidence_id,
                "tests-pass", verified.artifact_verification_id, 2,
                "rejected", "new_conflict",
            ),
        )
        with pytest.raises(
            WorkGraphServiceError, match="WORK_GRAPH_REVIEW_TARGET_STALE"
        ):
            service.decide_review(
                OPERATOR,
                DecideWorkReviewCommand(
                    "mut-accept-stale-verification", proposal.review_decision_id,
                    proposal.task_version, run.revision, "accept", "Accept",
                ),
            )


def _attach_evidence(
    db: Session,
    service: WorkGraphService,
    run: object,
    step_id: str,
    link: object,
    checkpoint_id: str,
    artifact_id: str,
    body: str,
    mutation_id: str,
):
    encoded = body.encode("utf-8")
    db.add(
        AgentArtifact(
            artifact_id=artifact_id, space_id="spc-evidence", task_id="tsk-evidence",
            kind="report", title=artifact_id, content_markdown=body,
            mime_type="text/markdown", created_by="agent",
        )
    )
    db.flush()
    return service.attach_artifact_evidence(
        WORKER,
        AttachArtifactEvidenceCommand(
            mutation_id, artifact_id, run.run_id, step_id, checkpoint_id,
            link.execution_link_id, "rtm-evidence", 1,
            "report", "inline", "text/markdown", len(encoded),
            hashlib.sha256(encoded).hexdigest(), ("tests-pass",),
        ),
    )


def test_legacy_path_artifact_is_visible_but_not_verified(
    evidence_session_factory: sessionmaker[Session],
) -> None:
    with evidence_session_factory() as db:
        db.add(
            AgentArtifact(
                artifact_id="artifact-path", space_id="spc-evidence",
                task_id="tsk-evidence", kind="file", title="Legacy path",
                path="C:/mutable/report.txt", content_markdown=None,
                mime_type="text/plain", created_by="agent",
            )
        )
        db.commit()
        summary = WorkGraphService(db).artifact_summary(
            OPERATOR, "artifact-path"
        )

    assert summary.artifact_id == "artifact-path"
    assert summary.verification_state == "unverified"
    assert summary.sha256 is None


def test_checkpoint_fences_wrong_worker_and_stale_predecessor(
    evidence_session_factory: sessionmaker[Session],
) -> None:
    with evidence_session_factory() as db:
        run, step_id, link = _active_execution(db)
        command = CreateWorkCheckpointCommand(
            "mut-wrong-worker", run.run_id, step_id, 1, run.version,
            link.step_version, None, link.execution_link_id,
            "rtm-evidence", 1, "state", {}, "work-checkpoint.v1",
        )
        with pytest.raises(
            WorkGraphServiceError, match="WORK_GRAPH_RUNTIME_WORKER_MISMATCH"
        ):
            WorkGraphService(db).create_checkpoint(
                WorkGraphActor("spc-evidence", "worker", "worker-two"), command
            )
        checkpoint = _checkpoint(db, run, step_id, link)
        with pytest.raises(
            WorkGraphServiceError, match="WORK_GRAPH_CHECKPOINT_PREDECESSOR_STALE"
        ):
            WorkGraphService(db).create_checkpoint(
                WORKER,
                CreateWorkCheckpointCommand(
                    "mut-stale-checkpoint", run.run_id, step_id, 1, run.version,
                    checkpoint.step_version, None, link.execution_link_id,
                    "rtm-evidence", 1, "stale", {}, "work-checkpoint.v1",
                ),
            )


def test_checkpoint_payload_limit_fails_before_writing() -> None:
    with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_LIMIT_EXCEEDED"):
        CreateWorkCheckpointCommand(
            "mut-large", "run", "step", 1, 1, 1, None, "link", None, None,
            "", {"body": "x" * (64 * 1024)}, "work-checkpoint.v1",
        )


def test_concurrent_checkpoints_cannot_fork_one_predecessor(
    evidence_session_factory: sessionmaker[Session],
) -> None:
    with evidence_session_factory() as db:
        run, step_id, link = _active_execution(db)
        db.commit()

    def create(index: int) -> str:
        with evidence_session_factory() as db:
            try:
                WorkGraphService(db).create_checkpoint(
                    WORKER,
                    CreateWorkCheckpointCommand(
                        f"mut-checkpoint-race-{index}", run.run_id, step_id, 1,
                        run.version, link.step_version, None,
                        link.execution_link_id, "rtm-evidence", 1,
                        f"checkpoint {index}", {"index": index},
                        "work-checkpoint.v1",
                    ),
                )
                db.commit()
                return "OK"
            except WorkGraphServiceError as exc:
                db.rollback()
                return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = sorted(pool.map(create, (1, 2)))

    assert outcomes[0] == "OK"
    assert outcomes[1] in {
        "WORK_GRAPH_CHECKPOINT_PREDECESSOR_STALE",
        "WORK_GRAPH_STEP_VERSION_CONFLICT",
        "WORK_GRAPH_VERSION_CONFLICT",
    }
    with evidence_session_factory() as db:
        assert db.scalar(select(func.count()).select_from(WorkCheckpoint)) == 1


def test_verified_evidence_reaches_explicit_human_acceptance(
    evidence_session_factory: sessionmaker[Session],
) -> None:
    with evidence_session_factory() as db:
        run, step_id, link = _active_execution(db)
        checkpoint = _checkpoint(db, run, step_id, link)
        service = WorkGraphService(db)
        evidence = _attach_evidence(
            db, service, run, step_id, link, checkpoint.checkpoint_id,
            "artifact-accepted", "All focused tests passed.", "mut-evidence-accepted",
        )
        service.verify_artifact_evidence(
            OPERATOR,
            VerifyArtifactEvidenceCommand(
                "mut-verify-accepted", evidence.artifact_evidence_id, "tests-pass",
                None, 1, "criterion_verified", "manual_review",
            ),
        )
        service.transition_linked_step(
            WORKER,
            TransitionLinkedStepCommand(
                "mut-finish-accepted", "tex-evidence", checkpoint.step_version,
                "succeeded", "rtm-evidence", 1,
            ),
        )
        proposal = service.propose_completion(
            WORKER,
            ProposeWorkCompletionCommand(
                "mut-propose-accepted", run.run_id, 1, run.revision,
                (evidence.artifact_evidence_id,), "Ready",
            ),
        )
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_REVIEW_FORBIDDEN"):
            service.decide_review(
                WORKER,
                DecideWorkReviewCommand(
                    "mut-agent-accept", proposal.review_decision_id,
                    proposal.task_version, run.revision, "accept", "Accepted",
                ),
            )
        accepted = service.decide_review(
            OPERATOR,
            DecideWorkReviewCommand(
                "mut-human-accept", proposal.review_decision_id,
                proposal.task_version, run.revision, "accept", "Accepted",
            ),
        )
        db.commit()

    assert accepted.review_state == "accepted"
    with evidence_session_factory() as db:
        head = db.get(WorkTaskHead, "wth-evidence")
        task = db.scalar(select(AgentTask).where(AgentTask.task_id == "tsk-evidence"))
        completed_run = db.scalar(select(WorkRun).where(WorkRun.run_id == run.run_id))
        decisions = list(db.scalars(select(WorkReviewDecision)))
        assert head is not None and head.review_state == "accepted"
        assert task is not None and task.status == "accepted"
        assert completed_run is not None and completed_run.state == "succeeded"
        assert [decision.decision for decision in decisions] == [
            "propose_completion", "accept"
        ]


def test_request_changes_creates_successor_without_rewriting_reviewed_run(
    evidence_session_factory: sessionmaker[Session],
) -> None:
    with evidence_session_factory() as db:
        run, step_id, link = _active_execution(db)
        checkpoint = _checkpoint(db, run, step_id, link)
        service = WorkGraphService(db)
        evidence = _attach_evidence(
            db, service, run, step_id, link, checkpoint.checkpoint_id,
            "artifact-rework", "Tests passed before review.", "mut-evidence-rework",
        )
        service.verify_artifact_evidence(
            OPERATOR,
            VerifyArtifactEvidenceCommand(
                "mut-verify-rework", evidence.artifact_evidence_id, "tests-pass",
                None, 1, "criterion_verified", "manual_review",
            ),
        )
        service.transition_linked_step(
            WORKER,
            TransitionLinkedStepCommand(
                "mut-finish-rework", "tex-evidence", checkpoint.step_version,
                "succeeded", "rtm-evidence", 1,
            ),
        )
        proposal = service.propose_completion(
            WORKER,
            ProposeWorkCompletionCommand(
                "mut-propose-rework", run.run_id, 1, run.revision,
                (evidence.artifact_evidence_id,), "Please review",
            ),
        )
        changes = service.request_review_changes(
            OPERATOR,
            RequestWorkReviewChangesCommand(
                "mut-request-rework", proposal.review_decision_id,
                proposal.task_version, run.revision,
                "Add a regression test for the recovery path.",
            ),
        )
        db.commit()

    assert changes.review_state == "changes_requested"
    assert changes.successor_run_id is not None
    with evidence_session_factory() as db:
        predecessor = db.scalar(select(WorkRun).where(WorkRun.run_id == run.run_id))
        successor = db.scalar(
            select(WorkRun).where(WorkRun.run_id == changes.successor_run_id)
        )
        head = db.get(WorkTaskHead, "wth-evidence")
        decisions = list(db.scalars(select(WorkReviewDecision)))
        assert predecessor is not None and predecessor.state == "superseded"
        assert successor is not None and successor.state == "draft"
        assert successor.predecessor_run_id == predecessor.run_id
        assert head is not None and head.current_run_id == successor.run_id
        assert head.review_state == "changes_requested"
        assert [decision.decision for decision in decisions] == [
            "propose_completion", "request_changes"
        ]
        activated = WorkGraphService(db).activate_run(
            OPERATOR,
            ActivateWorkRunCommand(
                "mut-activate-rework-successor", successor.run_id, successor.version
            ),
        )
        db.commit()
        assert activated.state == "active"


def test_artifact_verification_requires_exact_predecessor_sequence(
    evidence_session_factory: sessionmaker[Session],
) -> None:
    with evidence_session_factory() as db:
        run, step_id, link = _active_execution(db)
        checkpoint = _checkpoint(db, run, step_id, link)
        service = WorkGraphService(db)
        evidence = _attach_evidence(
            db, service, run, step_id, link, checkpoint.checkpoint_id,
            "artifact-sequence", "Sequence evidence.", "mut-evidence-sequence",
        )
        service.verify_artifact_evidence(
            OPERATOR,
            VerifyArtifactEvidenceCommand(
                "mut-verify-sequence-one", evidence.artifact_evidence_id,
                "tests-pass", None, 1, "criterion_verified", "manual_review",
            ),
        )
        with pytest.raises(
            WorkGraphServiceError,
            match="WORK_GRAPH_VERIFICATION_PREDECESSOR_STALE",
        ):
            service.verify_artifact_evidence(
                OPERATOR,
                VerifyArtifactEvidenceCommand(
                    "mut-verify-sequence-stale", evidence.artifact_evidence_id,
                    "tests-pass", None, 2, "rejected", "manual_review",
                ),
            )


def _pending_delivery(db: Session):
    run, step_id, link = _active_execution(db)
    checkpoint = _checkpoint(db, run, step_id, link)
    service = WorkGraphService(db)
    evidence = _attach_evidence(
        db, service, run, step_id, link, checkpoint.checkpoint_id,
        "artifact-delivery", "Delivery evidence.", "mut-delivery-evidence",
    )
    service.verify_artifact_evidence(
        OPERATOR, VerifyArtifactEvidenceCommand(
            "mut-delivery-verify", evidence.artifact_evidence_id, "tests-pass",
            None, 1, "criterion_verified", "manual_review",
        ),
    )
    service.transition_linked_step(
        WORKER, TransitionLinkedStepCommand(
            "mut-delivery-finish", "tex-evidence", checkpoint.step_version,
            "succeeded", "rtm-evidence", 1,
        ),
    )
    proposal = service.propose_completion(
        WORKER, ProposeWorkCompletionCommand(
            "mut-delivery-propose", run.run_id, 1, run.revision,
            (evidence.artifact_evidence_id,), "Please review the delivery.",
        ),
    )
    return service, run, evidence, proposal


@pytest.mark.parametrize("action", ["accept", "reject", "request_changes"])
@pytest.mark.parametrize("change", ["content", "task_revision", "criterion_digest"])
def test_delivery_decisions_fence_changed_content_and_contract(
    evidence_session_factory: sessionmaker[Session], action: str, change: str,
) -> None:
    with evidence_session_factory() as db:
        service, run, evidence, proposal = _pending_delivery(db)
        if change == "content":
            artifact = db.scalar(select(AgentArtifact).where(
                AgentArtifact.artifact_id == "artifact-delivery"
            ))
            artifact.content_markdown = "A different unreviewed delivery."
        elif change == "task_revision":
            revision = db.get(WorkTaskRevision, "wtr-evidence")
            revision.envelope_sha256 = "b" * 64
        else:
            db.get(WorkRun, run.run_id).criterion_snapshot_digest = "c" * 64
        db.flush()
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_REVIEW_TARGET_STALE"):
            if action == "request_changes":
                service.request_review_changes(OPERATOR, RequestWorkReviewChangesCommand(
                    "mut-delivery-decision", proposal.review_decision_id,
                    proposal.task_version, run.revision, "Please add a regression.",
                ))
            else:
                service.decide_review(OPERATOR, DecideWorkReviewCommand(
                    "mut-delivery-decision", proposal.review_decision_id,
                    proposal.task_version, run.revision, action, "Human review note.",
                ))
        assert db.get(WorkTaskHead, "wth-evidence").review_state == "pending"
        assert db.scalar(select(func.count()).select_from(WorkRun)) == 1


@pytest.mark.parametrize("action", ["accept", "reject", "request_changes"])
def test_delivery_decisions_replay_exactly_and_preserve_notes(
    evidence_session_factory: sessionmaker[Session], action: str,
) -> None:
    with evidence_session_factory() as db:
        service, run, evidence, proposal = _pending_delivery(db)
        note = "Please check the recovery path.\nKeep this exact note."
        if action == "request_changes":
            command = RequestWorkReviewChangesCommand(
                "mut-delivery-decision", proposal.review_decision_id,
                proposal.task_version, run.revision, note,
            )
            invoke = service.request_review_changes
        else:
            command = DecideWorkReviewCommand(
                "mut-delivery-decision", proposal.review_decision_id,
                proposal.task_version, run.revision, action, note,
            )
            invoke = service.decide_review
        result = invoke(OPERATOR, command)
        db.commit()
        assert invoke(OPERATOR, command) == result
        changed_command = replace(command, **{
            "reason" if action == "request_changes" else "note_markdown": "Changed note.",
        })
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_MUTATION_ID_REUSED"):
            invoke(OPERATOR, changed_command)
        assert db.scalar(select(func.count()).select_from(WorkReviewDecision)) == 2
        assert db.get(WorkReviewDecision, result.review_decision_id).note_markdown == note
        assert db.scalar(select(func.count()).select_from(WorkRun)) == (
            2 if action == "request_changes" else 1
        )


def test_evidence_content_is_bound_to_task_space_and_immutable_bytes(
    evidence_session_factory: sessionmaker[Session],
) -> None:
    with evidence_session_factory() as db:
        service, run, evidence, proposal = _pending_delivery(db)
        content = service.evidence_content(
            OPERATOR, "wth-evidence", evidence.artifact_evidence_id,
        )
        assert content["content_markdown"] == "Delivery evidence."
        assert content["sha256"] == evidence.sha256
        assert content["run_id"] == run.run_id
        for actor, task_id in [
            (OPERATOR, "wrong-task"),
            (WorkGraphActor("spc-foreign", "user", "usr-operator"), "wth-evidence"),
        ]:
            with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_ARTIFACT_NOT_FOUND"):
                service.evidence_content(actor, task_id, evidence.artifact_evidence_id)
        artifact = db.scalar(select(AgentArtifact).where(
            AgentArtifact.artifact_id == "artifact-delivery"
        ))
        artifact.content_markdown = "Replaced after verification."
        db.flush()
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_ARTIFACT_CONTENT_STALE"):
            service.evidence_content(OPERATOR, "wth-evidence", evidence.artifact_evidence_id)


def test_evidence_content_never_reads_legacy_paths(
    evidence_session_factory: sessionmaker[Session], tmp_path: Path,
) -> None:
    with evidence_session_factory() as db:
        service, run, evidence, proposal = _pending_delivery(db)
        secret = tmp_path / "private.txt"
        secret.write_text("private local body", encoding="utf-8")
        artifact = db.scalar(select(AgentArtifact).where(
            AgentArtifact.artifact_id == "artifact-delivery"
        ))
        artifact.content_markdown = None
        artifact.path = str(secret)
        db.flush()
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_ARTIFACT_CONTENT_STALE"):
            service.evidence_content(OPERATOR, "wth-evidence", evidence.artifact_evidence_id)


@pytest.mark.parametrize("change,error", [
    ("oversize", "WORK_GRAPH_LIMIT_EXCEEDED"),
    ("utf8_oversize", "WORK_GRAPH_LIMIT_EXCEEDED"),
    ("non_utf8", "WORK_GRAPH_ARTIFACT_CONTENT_STALE"),
    ("mime", "WORK_GRAPH_ARTIFACT_PREVIEW_UNSUPPORTED"),
    ("task_binding", "WORK_GRAPH_ARTIFACT_CONTENT_STALE"),
])
def test_evidence_preview_enforces_content_bounds_and_binding(
    evidence_session_factory: sessionmaker[Session], change: str, error: str,
) -> None:
    with evidence_session_factory() as db:
        service, run, evidence, proposal = _pending_delivery(db)
        artifact = db.scalar(select(AgentArtifact).where(
            AgentArtifact.artifact_id == "artifact-delivery"
        ))
        if change == "oversize":
            artifact.content_markdown = "x" * (1024 * 1024 + 1)
        elif change == "utf8_oversize":
            artifact.content_markdown = "中" * (400 * 1024)
        elif change == "non_utf8":
            # SQL text is ordinarily Unicode. Exercise corrupted in-memory data
            # too, without asking SQLite to encode an invalid surrogate.
            artifact.content_markdown = "\ud800"
        elif change == "mime":
            db.get(WorkArtifactEvidence, evidence.artifact_evidence_id).mime_type = "text/html"
        else:
            artifact.task_id = "different-task"
            db.flush()
        with pytest.raises(WorkGraphServiceError, match=error):
            service.evidence_content(OPERATOR, "wth-evidence", evidence.artifact_evidence_id)


def test_request_changes_requires_meaningful_feedback() -> None:
    with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_INVALID_REVIEW"):
        RequestWorkReviewChangesCommand("mut-blank", "proposal", 1, 1, " \n\t ")
