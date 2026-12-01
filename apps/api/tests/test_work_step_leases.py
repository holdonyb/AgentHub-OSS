from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import Base, create_db_engine, create_session_local
from app.core.work_graph import canonical_sha256
from app.models import (
    AgentGrant,
    AgentProfile,
    AgentSession,
    AgentTask,
    AgentTaskExecution,
    Event,
    Job,
    RepositoryRef,
    RuntimeConversation,
    RuntimeInstance,
    Space,
    SpaceMembership,
    User,
    WorkCheckpoint,
    WorkExecutionLink,
    WorkHandoff,
    WorkHandoffReceipt,
    WorkMutationReceipt,
    WorkProject,
    WorkRun,
    WorkRunControl,
    WorkStep,
    WorkStepDependency,
    WorkStepLease,
    WorkTaskHead,
    WorkTaskRevision,
    Worker,
    WorkspaceBinding,
    utcnow,
)
from app.orchestration_service import (
    AcquireWorkStepLeaseCommand,
    DispatchWorkRunCommand,
    OrchestrationServiceError,
    ReassignWorkStepLeaseCommand,
    RevokeWorkStepLeaseCommand,
    StartWorkRunControlCommand,
    UpdateWorkRunBudgetCommand,
    UpdateWorkRunControlCommand,
    WorkStepLeaseService,
)


@pytest.fixture()
def lease_session_factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(
        f"sqlite+pysqlite:///{(tmp_path / 'step-leases.db').as_posix()}"
    )
    Base.metadata.create_all(engine)
    session_local = create_session_local(engine)
    criteria = [
        {"key": "tests", "text": "Tests pass", "verification_contract": "automated_test"}
    ]
    with session_local() as db:
        db.add_all(
            [
                User(
                    id="usr-owner",
                    email="owner@lease.test",
                    password_hash="not-used",
                    role="admin",
                ),
                User(
                    id="usr-private",
                    email="private@lease.test",
                    password_hash="not-used",
                    role="member",
                ),
            ]
        )
        db.flush()
        db.add(Space(space_id="spc-lease", name="Lease", slug="lease"))
        db.flush()
        db.add(
            Worker(
                space_id="spc-lease",
                worker_id="worker-a",
                machine_name="Worker A",
                os="linux",
                token_hash="worker-token-hash",
                reachable_backends_json='["codex"]',
                workspace_roots_json='["/work"]',
                capabilities_json="{}",
                status="online",
            )
        )
        db.add(
            AgentSession(
                space_id="spc-lease",
                session_id="session-lease",
                backend="codex",
                worker_id="worker-a",
                workspace_root="/work/agenthub",
                project_name="agenthub",
                runtime_session_ref="codex-conversation",
                status="ready",
            )
        )
        db.add(
            WorkProject(
                project_id="wpr-lease",
                space_id="spc-lease",
                name="Lease project",
                created_by="usr-owner",
            )
        )
        db.add(
            RuntimeConversation(
                conversation_id="cnv-lease",
                space_id="spc-lease",
                provider="codex",
                provider_scope_ref="worker-a",
                provider_conversation_ref="codex-conversation",
                compat_session_id="session-lease",
                active_generation=2,
            )
        )
        db.flush()
        db.add_all(
            [
                AgentTask(
                    space_id="spc-lease",
                    task_id="tsk-lease",
                    title="Implement lease",
                    brief_markdown="Fence every attempt",
                    success_criteria_markdown="Tests pass",
                    status="running",
                    created_by="usr-owner",
                ),
                RepositoryRef(
                    repository_ref_id="rrf-lease",
                    space_id="spc-lease",
                    project_id="wpr-lease",
                    remote_fingerprint="c" * 64,
                    base_commit="d" * 40,
                    created_by_actor_class="user",
                    created_by_actor_id="usr-owner",
                ),
            ]
        )
        db.flush()
        db.add(
            WorkspaceBinding(
                workspace_binding_id="wbd-lease",
                space_id="spc-lease",
                project_id="wpr-lease",
                repository_ref_id="rrf-lease",
                worker_id="worker-a",
                workspace_root="/work/agenthub",
                workspace_root_key="e" * 64,
                remote_fingerprint="c" * 64,
                observed_base_commit="d" * 40,
                state="active",
                created_by_actor_class="worker",
                created_by_actor_id="worker-a",
            )
        )
        db.add(
            RuntimeInstance(
                runtime_id="rtm-lease",
                space_id="spc-lease",
                conversation_id="cnv-lease",
                generation=2,
                owner_worker_id="worker-a",
                adapter_name="codex",
                adapter_version="1",
                protocol_version="1",
                lifecycle_state="active",
            )
        )
        db.add_all(
            [
                WorkTaskHead(
                    task_head_id="wth-lease",
                    space_id="spc-lease",
                    project_id="wpr-lease",
                    task_id="tsk-lease",
                    current_task_revision_id="wtr-lease",
                    current_run_id=None,
                ),
                WorkTaskRevision(
                    task_revision_id="wtr-lease",
                    space_id="spc-lease",
                    task_head_id="wth-lease",
                    project_id="wpr-lease",
                    task_id="tsk-lease",
                    revision_number=1,
                    canonical_title="Implement lease",
                    canonical_brief_markdown="Fence every attempt",
                    acceptance_criteria_json='[{"key":"tests","text":"Tests pass","verification_contract":"automated_test"}]',
                    criterion_schema_version=1,
                    criterion_digest=canonical_sha256(criteria),
                    envelope_sha256=canonical_sha256({"task": "lease"}),
                    source_classification="created",
                    created_by_actor_class="user",
                    created_by_actor_id="usr-owner",
                ),
            ]
        )
        db.flush()
        db.add(
            WorkRun(
                run_id="wrn-lease",
                space_id="spc-lease",
                project_id="wpr-lease",
                task_head_id="wth-lease",
                task_id="tsk-lease",
                based_on_task_version=1,
                task_revision_id="wtr-lease",
                task_revision_digest=canonical_sha256({"task": "lease"}),
                criterion_snapshot_digest=canonical_sha256(criteria),
                revision=1,
                version=1,
                state="active",
            )
        )
        db.flush()
        head = db.get(WorkTaskHead, "wth-lease")
        assert head is not None
        head.current_run_id = "wrn-lease"
        db.flush()
        db.add(
            WorkStep(
                step_id="wst-lease",
                space_id="spc-lease",
                run_id="wrn-lease",
                key="implement",
                kind="implement",
                title="Implement",
                objective_markdown="Implement safely",
                required_capabilities_json='["code","git"]',
                authority_policy_json='{"ceiling":"write_workspace"}',
                execution_state="not_started",
            )
        )
        db.add(
            AgentProfile(
                profile_id="apf-space-codex",
                space_id="spc-lease",
                display_name="Codex Builder",
                owner_type="space",
                provider="codex",
                worker_selector_json='{"worker_ids":["worker-a"]}',
                capabilities_json='["code","git"]',
                allowed_roles_json='["implementer"]',
                max_concurrency=1,
                cost_priority=10,
                status="ready",
                created_by="usr-owner",
            )
        )
        db.flush()
        db.add(SpaceMembership(space_id="spc-lease", user_id="usr-owner", role="owner"))
        db.flush()
        from app.core.resource_access import grant_worker_creator, grant_project_creator
        grant_worker_creator(db, db.query(Worker).filter(Worker.worker_id == "worker-a").one(), "usr-owner")
        grant_project_creator(db, db.get(WorkProject, "wpr-lease"), "usr-owner")
        db.commit()
    try:
        yield session_local
    finally:
        engine.dispose()


def _command(mutation_id: str = "mut-lease", **overrides: object) -> AcquireWorkStepLeaseCommand:
    values: dict[str, object] = {
        "mutation_id": mutation_id,
        "step_id": "wst-lease",
        "expected_step_version": 1,
        "attempt_number": 1,
        "profile_id": "apf-space-codex",
        "worker_id": "worker-a",
        "runtime_id": "rtm-lease",
        "runtime_generation": 2,
        "role": "implementer",
        "lease_ttl_seconds": 300,
        "handoff_id": None,
        "observed_handoff_sha256": None,
    }
    values.update(overrides)
    return AcquireWorkStepLeaseCommand(**values)  # type: ignore[arg-type]


def _seed_accepted_handoff(
    db: Session, *, handoff_digest: str = "a" * 64, step_version: int = 1
) -> None:
    link = (
        db.query(WorkExecutionLink)
        .filter(
            WorkExecutionLink.space_id == "spc-lease",
            WorkExecutionLink.step_id == "wst-lease",
            WorkExecutionLink.attempt_number == 1,
        )
        .one_or_none()
    )
    if link is None:
        link = WorkExecutionLink(
            execution_link_id="wel-reassign-source",
            space_id="spc-lease",
            run_id="wrn-lease",
            step_id="wst-lease",
            attempt_number=1,
            execution_id="execution-reassign-source",
            runtime_id="rtm-lease",
            runtime_generation=2,
            link_reason="reassignment-source",
        )
        db.add(link)
        db.flush()
    db.add(
        WorkCheckpoint(
            checkpoint_id="wcp-reassign-source",
            space_id="spc-lease",
            task_head_id="wth-lease",
            run_id="wrn-lease",
            step_id="wst-lease",
            task_version=1,
            run_version=1,
            step_version=step_version,
            execution_link_id=link.execution_link_id,
            runtime_id="rtm-lease",
            runtime_generation=2,
            summary_markdown="Continue",
            state_json="{}",
            payload_schema="checkpoint.v1",
            envelope_sha256="b" * 64,
        )
    )
    db.flush()
    db.add(
        WorkHandoff(
            handoff_id="who-reassign-source",
            space_id="spc-lease",
            task_head_id="wth-lease",
            run_id="wrn-lease",
            step_id="wst-lease",
            task_version=1,
            run_version=1,
            step_version=step_version,
            source_checkpoint_id="wcp-reassign-source",
            execution_link_id=link.execution_link_id,
            runtime_id="rtm-lease",
            runtime_generation=2,
            objective_markdown="Continue implementation",
            constraints_json="[]",
            acceptance_criteria_json='[{"key":"tests","text":"Tests pass"}]',
            unresolved_risks_json="[]",
            artifact_refs_json="[]",
            checkpoint_refs_json='["wcp-reassign-source"]',
            workspace_context_json="{}",
            requested_role="implementer",
            authority_policy_json='{"ceiling":"write_workspace"}',
            required_capabilities_json='["code","git"]',
            envelope_schema="handoff.v1",
            envelope_sha256=handoff_digest,
        )
    )
    db.flush()
    db.add(
        WorkHandoffReceipt(
            handoff_receipt_id="whr-reassign-source",
            space_id="spc-lease",
            handoff_id="who-reassign-source",
            receiver_worker_id="worker-a",
            receiver_provider="codex",
            receiver_runtime_id="rtm-lease",
            receiver_runtime_generation=2,
            mutation_id="mut-reassign-handoff-ack",
            observed_envelope_sha256=handoff_digest,
            decision="accepted",
            reason_classification="accepted",
        )
    )
    db.commit()


def test_acquire_is_fenced_idempotent_and_one_lease_per_attempt(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        service = WorkStepLeaseService(db)
        created = service.acquire(
            space_id="spc-lease", actor_id="usr-owner", command=_command()
        )
        replay = service.acquire(
            space_id="spc-lease", actor_id="usr-owner", command=_command()
        )
    assert replay == created
    assert created.state == "active"
    assert created.lease_epoch == 1
    assert created.runtime_generation == 2
    assert created.job_id is not None
    assert created.execution_id is not None
    assert created.execution_link_id is not None

    with lease_session_factory() as db:
        job = db.query(Job).filter(Job.job_id == created.job_id).one()
        execution = (
            db.query(AgentTaskExecution)
            .filter(AgentTaskExecution.execution_id == created.execution_id)
            .one()
        )
        link = (
            db.query(WorkExecutionLink)
            .filter(
                WorkExecutionLink.execution_link_id == created.execution_link_id
            )
            .one()
        )
        payload = job.payload_json
        assert job.kind == "session_input"
        assert job.target_session_id == "session-lease"
        assert execution.job_id == job.job_id
        assert link.job_id == job.job_id
        assert link.execution_id == execution.execution_id
        assert '"lease_epoch":1' in payload
        assert "credential" not in payload.lower()
        assert "secret" not in payload.lower()

    with lease_session_factory() as db:
        with pytest.raises(OrchestrationServiceError, match="STEP_LEASE_ATTEMPT_EXISTS"):
            WorkStepLeaseService(db).acquire(
                space_id="spc-lease",
                actor_id="usr-owner",
                command=_command("mut-lease-duplicate", expected_step_version=1),
            )


def test_acquire_replays_pre_dispatch_receipt_with_nullable_execution_identity(
    lease_session_factory: sessionmaker[Session],
) -> None:
    command = _command("mut-pre-dispatch-receipt")
    response = {
        "schema": "orchestration.work-step-lease.v1",
        "lease_id": "wsl-pre-dispatch",
        "run_id": "wrn-lease",
        "step_id": "wst-lease",
        "attempt_number": 1,
        "profile_id": "apf-space-codex",
        "worker_id": "worker-a",
        "runtime_id": "rtm-lease",
        "runtime_generation": 2,
        "role": "implementer",
        "lease_epoch": 1,
        "acquired_step_version": 1,
        "resulting_step_version": 2,
        "handoff_id": None,
        "state": "active",
        "terminal_reason": None,
        "version": 1,
        "issued_at": utcnow().isoformat(),
        "expires_at": (utcnow() + timedelta(minutes=5)).isoformat(),
    }
    response_json = json.dumps(response, sort_keys=True, separators=(",", ":"))
    with lease_session_factory() as db:
        db.add(
            WorkMutationReceipt(
                receipt_id="wmr-pre-dispatch",
                space_id="spc-lease",
                mutation_id=command.mutation_id,
                actor_class="user",
                actor_id="usr-owner",
                operation="acquire_work_step_lease",
                request_sha256=canonical_sha256(command.canonical_request()),
                response_json=response_json,
                response_bytes=len(response_json.encode("utf-8")),
                http_status=200,
                target_type="work_step_lease",
                target_id="wsl-pre-dispatch",
                target_version=1,
            )
        )
        db.commit()
        replay = WorkStepLeaseService(db).acquire(
            space_id="spc-lease", actor_id="usr-owner", command=command
        )
    assert replay.lease_id == "wsl-pre-dispatch"
    assert replay.job_id is None
    assert replay.execution_id is None
    assert replay.execution_link_id is None
    assert replay.session_id is None


def test_run_readiness_gates_lease_acquisition_on_succeeded_dependencies(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        db.add_all(
            [
                WorkStep(
                    step_id="wst-plan",
                    space_id="spc-lease",
                    run_id="wrn-lease",
                    key="plan",
                    kind="plan",
                    title="Plan",
                    objective_markdown="Freeze the plan",
                    required_capabilities_json='["code","git"]',
                    authority_policy_json='{"ceiling":"write_workspace"}',
                    execution_state="running",
                    sequence_hint=10,
                ),
                WorkStep(
                    step_id="wst-dependent",
                    space_id="spc-lease",
                    run_id="wrn-lease",
                    key="dependent",
                    kind="implement",
                    title="Implement after plan",
                    objective_markdown="Wait for the frozen plan",
                    required_capabilities_json='["code","git"]',
                    authority_policy_json='{"ceiling":"write_workspace"}',
                    execution_state="not_started",
                    sequence_hint=20,
                ),
            ]
        )
        db.flush()
        db.add(
            WorkStepDependency(
                step_dependency_id="wsd-plan-dependent",
                space_id="spc-lease",
                run_id="wrn-lease",
                prerequisite_step_id="wst-plan",
                dependent_step_id="wst-dependent",
            )
        )
        db.commit()

        service = WorkStepLeaseService(db)
        readiness = service.get_run_readiness(
            space_id="spc-lease", run_id="wrn-lease"
        )
        assert readiness.ready_step_ids == ("wst-lease",)
        dependent = next(
            item for item in readiness.steps if item.step_id == "wst-dependent"
        )
        assert dependent.status == "waiting"
        assert dependent.blocking_step_ids == ("wst-plan",)
        with pytest.raises(
            OrchestrationServiceError, match="STEP_LEASE_DEPENDENCIES_NOT_READY"
        ):
            service.acquire(
                space_id="spc-lease",
                actor_id="usr-owner",
                command=_command(
                    "mut-dependent-too-early",
                    step_id="wst-dependent",
                    expected_step_version=1,
                ),
            )

        plan = db.get(WorkStep, "wst-plan")
        assert plan is not None
        plan.execution_state = "succeeded"
        plan.version += 1
        db.commit()
        acquired = service.acquire(
            space_id="spc-lease",
            actor_id="usr-owner",
            command=_command(
                "mut-dependent-ready",
                step_id="wst-dependent",
                expected_step_version=1,
            ),
        )
        assert acquired.step_id == "wst-dependent"


def test_run_readiness_recovers_a_queued_step_only_without_live_execution(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        step = db.get(WorkStep, "wst-lease")
        assert step is not None
        step.execution_state = "queued"
        db.commit()

        service = WorkStepLeaseService(db)
        readiness = service.get_run_readiness(
            space_id="spc-lease", run_id="wrn-lease"
        )
        assert readiness.ready_step_ids == ("wst-lease",)
        assert readiness.steps[0].execution_state == "queued"
        assert readiness.steps[0].reason_codes == ("orphaned_queue_recovery",)

        acquired = service.acquire(
            space_id="spc-lease",
            actor_id="usr-owner",
            command=_command("mut-orphaned-queue-recovery"),
        )
        after = service.get_run_readiness(
            space_id="spc-lease", run_id="wrn-lease"
        )
        assert acquired.step_id == "wst-lease"
        assert after.ready_step_ids == ()
        assert after.steps[0].status == "in_progress"


def test_run_readiness_materializes_expired_attempt_once_and_blocks_work(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        service = WorkStepLeaseService(db)
        acquired = service.acquire(
            space_id="spc-lease",
            actor_id="usr-owner",
            command=_command("mut-expiring-attempt"),
        )
        lease = db.get(WorkStepLease, acquired.lease_id)
        assert lease is not None
        lease.expires_at = utcnow() - timedelta(seconds=1)
        db.commit()

        readiness = service.get_run_readiness(
            space_id="spc-lease", run_id="wrn-lease"
        )
        expired_step = next(
            item for item in readiness.steps if item.step_id == "wst-lease"
        )
        assert expired_step.execution_state == "blocked"
        assert expired_step.status == "ready"

        stored_lease = db.get(WorkStepLease, acquired.lease_id)
        job = db.query(Job).filter(Job.job_id == acquired.job_id).one()
        execution = (
            db.query(AgentTaskExecution)
            .filter(AgentTaskExecution.execution_id == acquired.execution_id)
            .one()
        )
        step = db.get(WorkStep, "wst-lease")
        head = db.get(WorkTaskHead, "wth-lease")
        task = db.query(AgentTask).filter(AgentTask.task_id == "tsk-lease").one()
        session = (
            db.query(AgentSession)
            .filter(AgentSession.session_id == "session-lease")
            .one()
        )
        assert stored_lease is not None and step is not None and head is not None
        assert (stored_lease.state, stored_lease.terminal_reason, stored_lease.version) == (
            "expired",
            "lease_expired",
            2,
        )
        assert (job.status, execution.status) == ("failed", "failed")
        assert job.error_text == "Work Step lease expired before completion"
        assert (step.execution_state, step.terminal_reason, step.version) == (
            "blocked",
            "lease_expired",
            3,
        )
        assert (head.execution_state, head.attention_state, head.projection_revision) == (
            "blocked",
            "blocked",
            2,
        )
        assert task.status == "blocked"
        assert session.status == "failed"
        events = (
            db.query(Event)
            .filter(Event.event_type == "orchestration.step_lease.expired")
            .all()
        )
        assert len(events) == 1
        first_snapshot = (
            stored_lease.version,
            step.version,
            head.projection_revision,
            job.updated_at,
        )

        repeated = service.get_run_readiness(
            space_id="spc-lease", run_id="wrn-lease"
        )
        db.refresh(stored_lease)
        db.refresh(step)
        db.refresh(head)
        db.refresh(job)
        assert next(
            item for item in repeated.steps if item.step_id == "wst-lease"
        ).status == "ready"
        assert (
            stored_lease.version,
            step.version,
            head.projection_revision,
            job.updated_at,
        ) == first_snapshot
        assert (
            db.query(Event)
            .filter(Event.event_type == "orchestration.step_lease.expired")
            .count()
        ) == 1


def test_run_control_start_pause_resume_is_idempotent_and_fenced(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        service = WorkStepLeaseService(db)
        start = StartWorkRunControlCommand(
            mutation_id="mut-run-start",
            expected_run_version=1,
            expected_version=0,
        )
        started = service.start_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=start,
        )
        assert service.start_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=start,
        ) == started
        assert (started.state, started.version) == ("running", 1)
        assert (
            started.max_attempts,
            started.max_cost_units,
            started.reserved_attempts,
            started.reserved_cost_units,
            started.budget_revision,
        ) == (8, 8000, 0, 0, 0)
        active_attempt = service.acquire(
            space_id="spc-lease",
            actor_id="usr-owner",
            command=_command("mut-run-active-at-pause"),
        )

        paused = service.update_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=UpdateWorkRunControlCommand(
                mutation_id="mut-run-pause",
                expected_version=1,
                action="pause",
                reason="operator_pause",
            ),
        )
        assert (paused.state, paused.version) == ("paused", 2)
        stored_lease = db.get(WorkStepLease, active_attempt.lease_id)
        active_job = (
            db.query(Job).filter(Job.job_id == active_attempt.job_id).one_or_none()
        )
        active_execution = (
            db.query(AgentTaskExecution)
            .filter(
                AgentTaskExecution.execution_id == active_attempt.execution_id
            )
            .one_or_none()
        )
        assert stored_lease is not None
        assert active_job is not None and active_execution is not None
        assert (
            stored_lease.state,
            active_job.status,
            active_execution.status,
        ) == ("active", "queued", "queued")
        with pytest.raises(OrchestrationServiceError, match="ORCHESTRATION_RUN_PAUSED"):
            service.acquire(
                space_id="spc-lease",
                actor_id="usr-owner",
                command=_command(
                    "mut-acquire-while-paused",
                    expected_step_version=2,
                    attempt_number=2,
                ),
            )

        resumed = service.update_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=UpdateWorkRunControlCommand(
                mutation_id="mut-run-resume",
                expected_version=2,
                action="resume",
                reason="operator_resume",
            ),
        )
        assert (resumed.state, resumed.version) == ("running", 3)


def test_run_budget_blocks_retry_until_human_raises_the_frozen_limits(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        service = WorkStepLeaseService(db)
        started = service.start_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=StartWorkRunControlCommand(
                mutation_id="mut-budget-start",
                expected_run_version=1,
                expected_version=0,
                max_attempts=1,
                max_cost_units=10,
            ),
        )
        first_dispatch = service.dispatch_run(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=DispatchWorkRunCommand(
                mutation_id="mut-budget-first-dispatch",
                expected_run_version=1,
                expected_control_version=started.version,
                max_steps=8,
                lease_ttl_seconds=300,
            ),
        )
        first_lease = db.get(
            WorkStepLease, first_dispatch.decisions[0].lease_id
        )
        assert first_lease is not None
        assert first_lease.budget_cost_units == 10
        after_first = service.get_run_control(
            space_id="spc-lease", run_id="wrn-lease"
        )
        assert (
            after_first.version,
            after_first.reserved_attempts,
            after_first.reserved_cost_units,
            after_first.budget_revision,
        ) == (1, 1, 10, 1)

        _seed_accepted_handoff(db, step_version=first_lease.resulting_step_version)
        first_lease.expires_at = utcnow() - timedelta(seconds=1)
        db.commit()
        blocked = service.dispatch_run(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=DispatchWorkRunCommand(
                mutation_id="mut-budget-blocked-dispatch",
                expected_run_version=1,
                expected_control_version=1,
                max_steps=8,
                lease_ttl_seconds=300,
            ),
        )
        assert blocked.state == "blocked"
        assert blocked.decisions[0].reason_codes == ("budget_exhausted",)
        assert db.query(WorkStepLease).count() == 1
        assert db.query(Job).count() == 1

        update = UpdateWorkRunBudgetCommand(
            mutation_id="mut-budget-raise",
            expected_version=1,
            max_attempts=2,
            max_cost_units=20,
            reason="owner_approved_one_retry",
        )
        raised = service.update_run_budget(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=update,
        )
        assert service.update_run_budget(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=update,
        ) == raised
        assert (
            raised.version,
            raised.max_attempts,
            raised.max_cost_units,
            raised.reserved_attempts,
            raised.reserved_cost_units,
            raised.budget_revision,
        ) == (2, 2, 20, 1, 10, 2)

        replacement = service.dispatch_run(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=DispatchWorkRunCommand(
                mutation_id="mut-budget-retry-dispatch",
                expected_run_version=1,
                expected_control_version=raised.version,
                max_steps=8,
                lease_ttl_seconds=300,
            ),
        )
        assert replacement.state == "dispatched"
        assert db.query(WorkStepLease).count() == 2
        final = service.get_run_control(space_id="spc-lease", run_id="wrn-lease")
        assert (
            final.reserved_attempts,
            final.reserved_cost_units,
            final.budget_revision,
        ) == (2, 20, 3)
        assert (
            db.query(Event)
            .filter(Event.event_type == "orchestration.run.budget_updated")
            .count()
        ) == 1


def test_direct_acquire_fails_closed_without_consuming_budget_or_creating_execution(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        service = WorkStepLeaseService(db)
        service.start_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=StartWorkRunControlCommand(
                mutation_id="mut-budget-direct-start",
                expected_run_version=1,
                expected_version=0,
                max_attempts=1,
                max_cost_units=9,
            ),
        )
        with pytest.raises(
            OrchestrationServiceError, match="STEP_LEASE_BUDGET_EXCEEDED"
        ):
            service.acquire(
                space_id="spc-lease",
                actor_id="usr-owner",
                command=_command("mut-budget-direct-acquire"),
            )
        control = service.get_run_control(space_id="spc-lease", run_id="wrn-lease")
        assert (
            control.reserved_attempts,
            control.reserved_cost_units,
            control.budget_revision,
        ) == (0, 0, 0)
        assert db.query(WorkStepLease).count() == 0
        assert db.query(Job).count() == 0


def test_concurrent_step_acquisitions_cannot_oversubscribe_one_attempt_budget(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        profile = db.get(AgentProfile, "apf-space-codex")
        assert profile is not None
        profile.max_concurrency = 2
        db.add(
            WorkStep(
                step_id="wst-budget-parallel",
                space_id="spc-lease",
                run_id="wrn-lease",
                key="parallel",
                kind="implement",
                title="Parallel implementation",
                objective_markdown="Compete for the same budget",
                required_capabilities_json='["code","git"]',
                authority_policy_json='{"ceiling":"write_workspace"}',
                execution_state="not_started",
                sequence_hint=2,
            )
        )
        db.commit()
        WorkStepLeaseService(db).start_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=StartWorkRunControlCommand(
                mutation_id="mut-budget-concurrent-start",
                expected_run_version=1,
                expected_version=0,
                max_attempts=1,
                max_cost_units=10,
            ),
        )

    barrier = Barrier(2)

    def acquire_once(step_id: str) -> str:
        with lease_session_factory() as db:
            barrier.wait()
            try:
                WorkStepLeaseService(db).acquire(
                    space_id="spc-lease",
                    actor_id="usr-owner",
                    command=_command(
                        f"mut-budget-concurrent-{step_id}",
                        step_id=step_id,
                    ),
                )
                return "acquired"
            except OrchestrationServiceError as error:
                return str(error)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(
            pool.map(acquire_once, ("wst-lease", "wst-budget-parallel"))
        )
    assert sorted(outcomes) == ["STEP_LEASE_BUDGET_EXCEEDED", "acquired"]
    with lease_session_factory() as db:
        control = db.query(WorkRunControl).one()
        assert (
            control.reserved_attempts,
            control.reserved_cost_units,
            control.budget_revision,
        ) == (1, 10, 1)
        assert db.query(WorkStepLease).count() == 1
        assert db.query(Job).count() == 1


def test_run_control_rejects_stale_versions_and_invalid_transitions(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        service = WorkStepLeaseService(db)
        with pytest.raises(
            OrchestrationServiceError, match="ORCHESTRATION_RUN_STALE_VERSION"
        ):
            service.start_run_control(
                space_id="spc-lease",
                actor_id="usr-owner",
                run_id="wrn-lease",
                command=StartWorkRunControlCommand(
                    mutation_id="mut-run-stale-start",
                    expected_run_version=2,
                    expected_version=0,
                ),
            )
        started = service.start_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=StartWorkRunControlCommand(
                mutation_id="mut-run-valid-start",
                expected_run_version=1,
                expected_version=0,
            ),
        )
        with pytest.raises(
            OrchestrationServiceError,
            match="ORCHESTRATION_RUN_CONTROL_STALE_VERSION",
        ):
            service.update_run_control(
                space_id="spc-lease",
                actor_id="usr-owner",
                run_id="wrn-lease",
                command=UpdateWorkRunControlCommand(
                    mutation_id="mut-run-stale-pause",
                    expected_version=started.version + 1,
                    action="pause",
                    reason="stale_operator_view",
                ),
            )
        with pytest.raises(
            OrchestrationServiceError,
            match="ORCHESTRATION_RUN_CONTROL_STATE_INVALID",
        ):
            service.update_run_control(
                space_id="spc-lease",
                actor_id="usr-owner",
                run_id="wrn-lease",
                command=UpdateWorkRunControlCommand(
                    mutation_id="mut-run-resume-running",
                    expected_version=started.version,
                    action="resume",
                    reason="already_running",
                ),
            )
        paused = service.update_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=UpdateWorkRunControlCommand(
                mutation_id="mut-run-valid-pause",
                expected_version=started.version,
                action="pause",
                reason="operator_pause",
            ),
        )
        with pytest.raises(
            OrchestrationServiceError,
            match="ORCHESTRATION_RUN_CONTROL_STATE_INVALID",
        ):
            service.update_run_control(
                space_id="spc-lease",
                actor_id="usr-owner",
                run_id="wrn-lease",
                command=UpdateWorkRunControlCommand(
                    mutation_id="mut-run-pause-paused",
                    expected_version=paused.version,
                    action="pause",
                    reason="already_paused",
                ),
            )


def test_run_control_is_tenant_scoped(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        service = WorkStepLeaseService(db)
        service.start_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=StartWorkRunControlCommand(
                mutation_id="mut-run-tenant-start",
                expected_run_version=1,
                expected_version=0,
            ),
        )
        with pytest.raises(
            OrchestrationServiceError, match="ORCHESTRATION_RUN_CONTROL_NOT_FOUND"
        ):
            service.get_run_control(space_id="spc-other", run_id="wrn-lease")
        with pytest.raises(
            OrchestrationServiceError, match="ORCHESTRATION_RUN_CONTROL_NOT_FOUND"
        ):
            service.update_run_control(
                space_id="spc-other",
                actor_id="usr-owner",
                run_id="wrn-lease",
                command=UpdateWorkRunControlCommand(
                    mutation_id="mut-run-tenant-pause",
                    expected_version=1,
                    action="pause",
                    reason="foreign_space",
                ),
            )


def test_run_dispatch_selects_runtime_and_is_idempotent(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        service = WorkStepLeaseService(db)
        service.start_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=StartWorkRunControlCommand(
                mutation_id="mut-dispatch-start",
                expected_run_version=1,
                expected_version=0,
            ),
        )
        command = DispatchWorkRunCommand(
            mutation_id="mut-dispatch-ready",
            expected_run_version=1,
            expected_control_version=1,
            max_steps=8,
            lease_ttl_seconds=300,
        )
        dispatched = service.dispatch_run(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=command,
        )
        assert service.dispatch_run(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=command,
        ) == dispatched
        assert (
            dispatched.state,
            dispatched.ready_step_count,
            dispatched.evaluated_step_count,
            dispatched.dispatched_count,
        ) == ("dispatched", 1, 1, 1)
        decision = dispatched.decisions[0]
        assert (
            decision.step_id,
            decision.step_version,
            decision.role,
            decision.state,
            decision.selected_profile_id,
            decision.selected_worker_id,
            decision.selected_runtime_id,
            decision.selected_runtime_generation,
        ) == (
            "wst-lease",
            2,
            "implementer",
            "dispatched",
            "apf-space-codex",
            "worker-a",
            "rtm-lease",
            2,
        )
        assert decision.lease_id is not None
        link = (
            db.query(WorkExecutionLink)
            .filter(WorkExecutionLink.step_id == "wst-lease")
            .one()
        )
        assert link.link_reason == "automatic_dispatch"
        assert db.query(WorkStepLease).count() == 1
        assert db.query(Job).count() == 1


def test_run_dispatch_reports_unavailable_agents_without_partial_rows(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        profile = db.get(AgentProfile, "apf-space-codex")
        assert profile is not None
        profile.status = "paused"
        db.commit()
        service = WorkStepLeaseService(db)
        service.start_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=StartWorkRunControlCommand(
                mutation_id="mut-blocked-dispatch-start",
                expected_run_version=1,
                expected_version=0,
            ),
        )
        result = service.dispatch_run(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=DispatchWorkRunCommand(
                mutation_id="mut-blocked-dispatch",
                expected_run_version=1,
                expected_control_version=1,
                max_steps=8,
                lease_ttl_seconds=300,
            ),
        )
        assert (
            result.state,
            result.ready_step_count,
            result.evaluated_step_count,
            result.dispatched_count,
        ) == (
            "blocked",
            1,
            1,
            0,
        )
        assert result.decisions[0].reason_codes == (
            "no_eligible_agent",
            "profile_status:paused",
        )
        assert db.query(WorkStepLease).count() == 0
        assert db.query(Job).count() == 0


def test_run_dispatch_falls_back_when_higher_scored_profile_has_no_runtime(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        db.add(
            AgentProfile(
                profile_id="apf-space-claude",
                space_id="spc-lease",
                display_name="Claude without runtime",
                owner_type="space",
                provider="claude",
                worker_selector_json='{"worker_ids":["worker-a"]}',
                capabilities_json='["code","git"]',
                allowed_roles_json='["implementer"]',
                max_concurrency=1,
                cost_priority=0,
                status="ready",
                created_by="usr-owner",
            )
        )
        db.commit()
        service = WorkStepLeaseService(db)
        service.start_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=StartWorkRunControlCommand(
                mutation_id="mut-runtime-fallback-start",
                expected_run_version=1,
                expected_version=0,
            ),
        )
        result = service.dispatch_run(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=DispatchWorkRunCommand(
                mutation_id="mut-runtime-fallback",
                expected_run_version=1,
                expected_control_version=1,
                max_steps=1,
                lease_ttl_seconds=300,
            ),
        )
        assert result.state == "dispatched"
        assert result.decisions[0].selected_profile_id == "apf-space-codex"
        assert result.decisions[0].selected_runtime_id == "rtm-lease"


def test_run_dispatch_does_not_select_grant_beyond_authority_ceiling(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        db.add(
            AgentProfile(
                profile_id="apf-private-low-authority",
                space_id="spc-lease",
                display_name="Private read-only Codex",
                owner_type="user",
                owner_user_id="usr-private",
                provider="codex",
                worker_selector_json='{"worker_ids":["worker-a"]}',
                capabilities_json='["code","git"]',
                allowed_roles_json='["implementer"]',
                max_concurrency=1,
                cost_priority=0,
                status="ready",
                created_by="usr-private",
            )
        )
        db.flush()
        db.add(
            AgentGrant(
                grant_id="agr-private-low-authority",
                space_id="spc-lease",
                profile_id="apf-private-low-authority",
                project_id="wpr-lease",
                scope_type="work",
                scope_key="work:wth-lease",
                task_head_id="wth-lease",
                allowed_roles_json='["implementer"]',
                authority_ceiling="read_workspace",
                state="active",
                created_by="usr-owner",
            )
        )
        db.commit()
        service = WorkStepLeaseService(db)
        service.start_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=StartWorkRunControlCommand(
                mutation_id="mut-authority-fallback-start",
                expected_run_version=1,
                expected_version=0,
            ),
        )
        result = service.dispatch_run(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=DispatchWorkRunCommand(
                mutation_id="mut-authority-fallback",
                expected_run_version=1,
                expected_control_version=1,
                max_steps=1,
                lease_ttl_seconds=300,
            ),
        )
        assert result.state == "dispatched"
        assert result.decisions[0].selected_profile_id == "apf-space-codex"


@pytest.mark.parametrize(
    ("step_kind", "expected_role"),
    (("plan", "planner"), ("test", "verifier"), ("review", "reviewer")),
)
def test_run_dispatch_uses_default_role_chain(
    lease_session_factory: sessionmaker[Session],
    step_kind: str,
    expected_role: str,
) -> None:
    with lease_session_factory() as db:
        step = db.get(WorkStep, "wst-lease")
        profile = db.get(AgentProfile, "apf-space-codex")
        assert step is not None and profile is not None
        step.kind = step_kind
        profile.allowed_roles_json = json.dumps([expected_role])
        db.commit()
        service = WorkStepLeaseService(db)
        service.start_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=StartWorkRunControlCommand(
                mutation_id=f"mut-role-{step_kind}-start",
                expected_run_version=1,
                expected_version=0,
            ),
        )
        result = service.dispatch_run(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=DispatchWorkRunCommand(
                mutation_id=f"mut-role-{step_kind}",
                expected_run_version=1,
                expected_control_version=1,
                max_steps=1,
                lease_ttl_seconds=300,
            ),
        )
        assert result.decisions[0].role == expected_role
        assert result.decisions[0].state == "dispatched"


def test_run_dispatch_respects_stable_step_order_and_batch_limit(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        db.add(
            WorkStep(
                step_id="wst-lease-later",
                space_id="spc-lease",
                run_id="wrn-lease",
                key="implement-later",
                kind="implement",
                title="Implement later",
                objective_markdown="Implement the second independent branch",
                sequence_hint=10,
                required_capabilities_json='["code","git"]',
                authority_policy_json='{"ceiling":"write_workspace"}',
                execution_state="not_started",
            )
        )
        db.commit()
        service = WorkStepLeaseService(db)
        service.start_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=StartWorkRunControlCommand(
                mutation_id="mut-limited-dispatch-start",
                expected_run_version=1,
                expected_version=0,
            ),
        )
        result = service.dispatch_run(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=DispatchWorkRunCommand(
                mutation_id="mut-limited-dispatch",
                expected_run_version=1,
                expected_control_version=1,
                max_steps=1,
                lease_ttl_seconds=300,
            ),
        )
        assert (
            result.state,
            result.ready_step_count,
            result.evaluated_step_count,
            result.dispatched_count,
        ) == ("partial", 2, 1, 1)
        assert [item.step_id for item in result.decisions] == ["wst-lease"]
        readiness = service.get_run_readiness(
            space_id="spc-lease", run_id="wrn-lease"
        )
        assert readiness.ready_step_ids == ("wst-lease-later",)


def test_run_dispatch_respects_pause_and_control_version(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        service = WorkStepLeaseService(db)
        service.start_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=StartWorkRunControlCommand(
                mutation_id="mut-paused-dispatch-start",
                expected_run_version=1,
                expected_version=0,
            ),
        )
        paused = service.update_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=UpdateWorkRunControlCommand(
                mutation_id="mut-paused-dispatch-pause",
                expected_version=1,
                action="pause",
                reason="operator_pause",
            ),
        )
        with pytest.raises(
            OrchestrationServiceError, match="ORCHESTRATION_RUN_PAUSED"
        ):
            service.dispatch_run(
                space_id="spc-lease",
                actor_id="usr-owner",
                run_id="wrn-lease",
                command=DispatchWorkRunCommand(
                    mutation_id="mut-paused-dispatch",
                    expected_run_version=1,
                    expected_control_version=paused.version,
                    max_steps=8,
                    lease_ttl_seconds=300,
                ),
            )
        with pytest.raises(
            OrchestrationServiceError,
            match="ORCHESTRATION_RUN_CONTROL_STALE_VERSION",
        ):
            service.dispatch_run(
                space_id="spc-lease",
                actor_id="usr-owner",
                run_id="wrn-lease",
                command=DispatchWorkRunCommand(
                    mutation_id="mut-stale-dispatch-control",
                    expected_run_version=1,
                    expected_control_version=1,
                    max_steps=8,
                    lease_ttl_seconds=300,
                ),
            )


def test_run_dispatch_materializes_expired_attempt_before_retry_decision(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        service = WorkStepLeaseService(db)
        service.start_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=StartWorkRunControlCommand(
                mutation_id="mut-timeout-dispatch-start",
                expected_run_version=1,
                expected_version=0,
            ),
        )
        acquired = service.acquire(
            space_id="spc-lease",
            actor_id="usr-owner",
            command=_command("mut-timeout-dispatch-attempt"),
        )
        lease = db.get(WorkStepLease, acquired.lease_id)
        assert lease is not None
        lease.expires_at = utcnow() - timedelta(seconds=1)
        db.commit()

        result = service.dispatch_run(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=DispatchWorkRunCommand(
                mutation_id="mut-timeout-dispatch",
                expected_run_version=1,
                expected_control_version=1,
                max_steps=8,
                lease_ttl_seconds=300,
            ),
        )
        assert (result.state, result.ready_step_count, result.dispatched_count) == (
            "blocked",
            1,
            0,
        )
        assert result.decisions[0].reason_codes == ("retry_requires_handoff",)
        db.refresh(lease)
        assert (lease.state, lease.terminal_reason) == ("expired", "lease_expired")


def test_run_dispatch_retries_from_exact_acknowledged_handoff(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        service = WorkStepLeaseService(db)
        service.start_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=StartWorkRunControlCommand(
                mutation_id="mut-handoff-retry-start",
                expected_run_version=1,
                expected_version=0,
            ),
        )
        first = service.acquire(
            space_id="spc-lease",
            actor_id="usr-owner",
            command=_command("mut-handoff-retry-first"),
        )
        _seed_accepted_handoff(db, step_version=first.resulting_step_version)
        source = db.get(WorkStepLease, first.lease_id)
        assert source is not None
        source.expires_at = utcnow() - timedelta(seconds=1)
        db.commit()

        command = DispatchWorkRunCommand(
            mutation_id="mut-handoff-retry-dispatch",
            expected_run_version=1,
            expected_control_version=1,
            max_steps=8,
            lease_ttl_seconds=300,
        )
        result = service.dispatch_run(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=command,
        )
        assert service.dispatch_run(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=command,
        ) == result
        assert (result.state, result.ready_step_count, result.dispatched_count) == (
            "dispatched",
            1,
            1,
        )
        decision = result.decisions[0]
        assert decision.state == "dispatched"
        assert decision.selected_profile_id == "apf-space-codex"
        assert decision.lease_id is not None

        replacement = db.get(WorkStepLease, decision.lease_id)
        replacement_link = (
            db.query(WorkExecutionLink)
            .filter(WorkExecutionLink.step_id == "wst-lease")
            .filter(WorkExecutionLink.attempt_number == 2)
            .one()
        )
        source_link = (
            db.query(WorkExecutionLink)
            .filter(WorkExecutionLink.step_id == "wst-lease")
            .filter(WorkExecutionLink.attempt_number == 1)
            .one()
        )
        assert replacement is not None
        assert (
            replacement.attempt_number,
            replacement.lease_epoch,
            replacement.handoff_id,
            replacement.handoff_sha256,
        ) == (2, 2, "who-reassign-source", "a" * 64)
        assert replacement_link.link_reason == "automatic_retry"
        assert (
            replacement_link.predecessor_execution_link_id
            == source_link.execution_link_id
        )
        db.refresh(source)
        assert source.state == "expired"
        assert db.query(WorkStepLease).count() == 2


def test_run_dispatch_rejects_handoff_acknowledged_by_stale_runtime_generation(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        service = WorkStepLeaseService(db)
        service.start_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=StartWorkRunControlCommand(
                mutation_id="mut-stale-handoff-start",
                expected_run_version=1,
                expected_version=0,
            ),
        )
        first = service.acquire(
            space_id="spc-lease",
            actor_id="usr-owner",
            command=_command("mut-stale-handoff-first"),
        )
        _seed_accepted_handoff(db, step_version=first.resulting_step_version)
        receipt = db.get(WorkHandoffReceipt, "whr-reassign-source")
        source = db.get(WorkStepLease, first.lease_id)
        assert receipt is not None and source is not None
        receipt.receiver_runtime_generation = 1
        source.expires_at = utcnow() - timedelta(seconds=1)
        db.commit()

        result = service.dispatch_run(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=DispatchWorkRunCommand(
                mutation_id="mut-stale-handoff-dispatch",
                expected_run_version=1,
                expected_control_version=1,
                max_steps=8,
                lease_ttl_seconds=300,
            ),
        )
        assert result.state == "blocked"
        assert result.decisions[0].reason_codes == ("retry_requires_handoff",)
        assert db.query(WorkStepLease).count() == 1


def test_concurrent_run_dispatch_replay_converges_to_one_attempt(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        WorkStepLeaseService(db).start_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=StartWorkRunControlCommand(
                mutation_id="mut-concurrent-dispatch-start",
                expected_run_version=1,
                expected_version=0,
            ),
        )
    command = DispatchWorkRunCommand(
        mutation_id="mut-concurrent-dispatch",
        expected_run_version=1,
        expected_control_version=1,
        max_steps=1,
        lease_ttl_seconds=300,
    )
    start = Barrier(2)

    def dispatch_once() -> str:
        with lease_session_factory() as db:
            start.wait()
            result = WorkStepLeaseService(db).dispatch_run(
                space_id="spc-lease",
                actor_id="usr-owner",
                run_id="wrn-lease",
                command=command,
            )
            assert result.decisions[0].lease_id is not None
            return result.decisions[0].lease_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        lease_ids = list(pool.map(lambda _index: dispatch_once(), range(2)))

    assert len(set(lease_ids)) == 1
    with lease_session_factory() as db:
        assert db.query(WorkStepLease).count() == 1
        assert db.query(WorkExecutionLink).count() == 1
        assert db.query(Job).count() == 1


def test_run_control_cancel_atomically_fences_active_execution(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        service = WorkStepLeaseService(db)
        service.start_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=StartWorkRunControlCommand(
                mutation_id="mut-run-cancel-start",
                expected_run_version=1,
                expected_version=0,
            ),
        )
        lease = service.acquire(
            space_id="spc-lease",
            actor_id="usr-owner",
            command=_command("mut-run-cancel-lease"),
        )
        cancel_command = UpdateWorkRunControlCommand(
            mutation_id="mut-run-cancel",
            expected_version=1,
            action="cancel",
            reason="operator_cancelled",
        )
        cancelled = service.update_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=cancel_command,
        )
        assert (cancelled.state, cancelled.version) == ("cancelled", 2)
        assert service.update_run_control(
            space_id="spc-lease",
            actor_id="usr-owner",
            run_id="wrn-lease",
            command=cancel_command,
        ) == cancelled

        control = db.get(WorkRunControl, cancelled.control_id)
        run = db.get(WorkRun, "wrn-lease")
        step = db.get(WorkStep, "wst-lease")
        stored_lease = db.get(WorkStepLease, lease.lease_id)
        job = db.query(Job).filter(Job.job_id == lease.job_id).one_or_none()
        execution = (
            db.query(AgentTaskExecution)
            .filter(AgentTaskExecution.execution_id == lease.execution_id)
            .one_or_none()
        )
        head = db.get(WorkTaskHead, "wth-lease")
        task = (
            db.query(AgentTask)
            .filter(AgentTask.task_id == "tsk-lease")
            .one_or_none()
        )
        assert control is not None and run is not None and step is not None
        assert stored_lease is not None and job is not None and execution is not None
        assert head is not None and task is not None
        assert (run.state, step.execution_state) == ("cancelled", "cancelled")
        assert (stored_lease.state, job.status, execution.status) == (
            "revoked",
            "cancelled",
            "cancelled",
        )
        assert (head.execution_state, task.status) == ("cancelled", "cancelled")
        assert (control.version, run.version, step.version, head.projection_revision) == (
            2,
            2,
            3,
            2,
        )


def test_acquire_rolls_back_lease_and_dispatch_when_workspace_is_unavailable(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        db.query(WorkspaceBinding).filter(
            WorkspaceBinding.workspace_binding_id == "wbd-lease"
        ).delete()
        db.commit()
        with pytest.raises(
            OrchestrationServiceError, match="STEP_LEASE_WORKSPACE_UNAVAILABLE"
        ):
            WorkStepLeaseService(db).acquire(
                space_id="spc-lease",
                actor_id="usr-owner",
                command=_command("mut-workspace-unavailable"),
            )
        db.rollback()

    with lease_session_factory() as db:
        step = db.get(WorkStep, "wst-lease")
        assert step is not None and step.version == 1
        assert db.query(WorkStepLease).count() == 0
        assert db.query(WorkExecutionLink).count() == 0
        assert db.query(AgentTaskExecution).count() == 0
        assert db.query(Job).count() == 0


def test_revoke_is_idempotent_versioned_and_tenant_scoped(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        service = WorkStepLeaseService(db)
        lease = service.acquire(
            space_id="spc-lease", actor_id="usr-owner", command=_command()
        )
        command = RevokeWorkStepLeaseCommand(
            mutation_id="mut-revoke-lease",
            expected_version=1,
            reason="manual_reassignment",
        )
        revoked = service.revoke(
            space_id="spc-lease",
            actor_id="usr-owner",
            lease_id=lease.lease_id,
            command=command,
        )
        replay = service.revoke(
            space_id="spc-lease",
            actor_id="usr-owner",
            lease_id=lease.lease_id,
            command=command,
        )
        assert replay == revoked
        assert revoked.state == "revoked"
        assert revoked.version == 2
        assert revoked.terminal_reason == "manual_reassignment"

        with pytest.raises(OrchestrationServiceError, match="STEP_LEASE_NOT_FOUND"):
            service.revoke(
                space_id="spc-other",
                actor_id="usr-owner",
                lease_id=lease.lease_id,
                command=RevokeWorkStepLeaseCommand(
                    mutation_id="mut-cross-space-revoke",
                    expected_version=2,
                    reason="cross_space",
                ),
            )


def test_reassign_atomically_revokes_source_and_acquires_next_attempt(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        service = WorkStepLeaseService(db)
        source = service.acquire(
            space_id="spc-lease", actor_id="usr-owner", command=_command()
        )
        _seed_accepted_handoff(db, step_version=2)
        command = ReassignWorkStepLeaseCommand(
            mutation_id="mut-reassign-lease",
            expected_version=1,
            expected_step_version=2,
            profile_id="apf-space-codex",
            worker_id="worker-a",
            runtime_id="rtm-lease",
            runtime_generation=2,
            role="implementer",
            lease_ttl_seconds=300,
            handoff_id="who-reassign-source",
            observed_handoff_sha256="a" * 64,
            reason="operator_override",
        )
        replacement = service.reassign(
            space_id="spc-lease",
            actor_id="usr-owner",
            lease_id=source.lease_id,
            command=command,
        )
        replay = service.reassign(
            space_id="spc-lease",
            actor_id="usr-owner",
            lease_id=source.lease_id,
            command=command,
        )
        assert replay == replacement
        assert replacement.attempt_number == 2
        assert replacement.lease_epoch == 2
        assert replacement.resulting_step_version == 3
        leases = service.list_leases(space_id="spc-lease", step_id="wst-lease")
        assert [(item.attempt_number, item.state) for item in leases] == [
            (1, "revoked"),
            (2, "active"),
        ]


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"expected_step_version": 2}, "STEP_LEASE_STALE_VERSION"),
        ({"worker_id": "worker-b"}, "STEP_LEASE_WORKER_MISMATCH"),
        ({"runtime_generation": 1}, "STEP_LEASE_RUNTIME_FENCED"),
    ],
)
def test_acquire_rejects_stale_or_wrong_execution_identity(
    lease_session_factory: sessionmaker[Session],
    overrides: dict[str, object],
    code: str,
) -> None:
    with lease_session_factory() as db:
        with pytest.raises(OrchestrationServiceError, match=code):
            WorkStepLeaseService(db).acquire(
                space_id="spc-lease",
                actor_id="usr-owner",
                command=_command(f"mut-{code}", **overrides),
            )


def test_revoked_personal_grant_fails_closed(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        db.add(
            AgentProfile(
                profile_id="apf-private",
                space_id="spc-lease",
                display_name="Private",
                owner_type="user",
                owner_user_id="usr-private",
                provider="codex",
                worker_selector_json='{"worker_ids":["worker-a"]}',
                capabilities_json='["code","git"]',
                allowed_roles_json='["implementer"]',
                max_concurrency=1,
                cost_priority=10,
                status="ready",
                created_by="usr-private",
            )
        )
        db.flush()
        db.add(
            AgentGrant(
                grant_id="agr-revoked",
                space_id="spc-lease",
                profile_id="apf-private",
                scope_type="project",
                scope_key="project:wpr-lease",
                project_id="wpr-lease",
                allowed_roles_json='["implementer"]',
                authority_ceiling="write_workspace",
                state="revoked",
                created_by="usr-private",
                revoked_at=utcnow(),
            )
        )
        db.commit()
        with pytest.raises(
            OrchestrationServiceError, match="STEP_LEASE_AGENT_NOT_AUTHORIZED"
        ):
            WorkStepLeaseService(db).acquire(
                space_id="spc-lease",
                actor_id="usr-owner",
                command=_command("mut-revoked", profile_id="apf-private"),
            )


def test_expired_personal_grant_fails_closed(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        db.add(
            AgentProfile(
                profile_id="apf-expired",
                space_id="spc-lease",
                display_name="Expired private profile",
                owner_type="user",
                owner_user_id="usr-private",
                provider="codex",
                worker_selector_json='{"worker_ids":["worker-a"]}',
                capabilities_json='["code","git"]',
                allowed_roles_json='["implementer"]',
                max_concurrency=1,
                cost_priority=10,
                status="ready",
                created_by="usr-private",
            )
        )
        db.flush()
        db.add(
            AgentGrant(
                grant_id="agr-expired",
                space_id="spc-lease",
                profile_id="apf-expired",
                scope_type="project",
                scope_key="project:wpr-lease",
                project_id="wpr-lease",
                allowed_roles_json='["implementer"]',
                authority_ceiling="write_workspace",
                state="active",
                created_by="usr-private",
                expires_at=utcnow() - timedelta(seconds=1),
            )
        )
        db.commit()
        with pytest.raises(
            OrchestrationServiceError, match="STEP_LEASE_AGENT_NOT_AUTHORIZED"
        ):
            WorkStepLeaseService(db).acquire(
                space_id="spc-lease",
                actor_id="usr-owner",
                command=_command("mut-expired", profile_id="apf-expired"),
            )


def test_profile_capacity_and_worker_availability_fail_closed(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        service = WorkStepLeaseService(db)
        service.acquire(
            space_id="spc-lease", actor_id="usr-owner", command=_command()
        )
        db.add(
            WorkStep(
                step_id="wst-capacity",
                space_id="spc-lease",
                run_id="wrn-lease",
                key="capacity",
                kind="test",
                title="Capacity",
                objective_markdown="Prove the concurrency ceiling",
                required_capabilities_json='["code","git"]',
                authority_policy_json='{"ceiling":"write_workspace"}',
                execution_state="not_started",
            )
        )
        db.commit()
        with pytest.raises(
            OrchestrationServiceError, match="STEP_LEASE_CAPACITY_EXHAUSTED"
        ):
            service.acquire(
                space_id="spc-lease",
                actor_id="usr-owner",
                command=_command(
                    "mut-capacity", step_id="wst-capacity", expected_step_version=1
                ),
            )

    with lease_session_factory() as db:
        worker = (
            db.query(Worker)
            .filter(Worker.space_id == "spc-lease", Worker.worker_id == "worker-a")
            .one()
        )
        worker.status = "offline"
        db.commit()
        with pytest.raises(
            OrchestrationServiceError, match="STEP_LEASE_WORKER_UNAVAILABLE"
        ):
            WorkStepLeaseService(db).acquire(
                space_id="spc-lease",
                actor_id="usr-owner",
                command=_command(
                    "mut-offline-worker",
                    step_id="wst-capacity",
                    expected_step_version=1,
                ),
            )


def test_handoff_digest_must_be_acknowledged_by_exact_receiver(
    lease_session_factory: sessionmaker[Session],
) -> None:
    handoff_digest = "a" * 64
    with lease_session_factory() as db:
        db.add(
            WorkExecutionLink(
                execution_link_id="wel-source",
                space_id="spc-lease",
                run_id="wrn-lease",
                step_id="wst-lease",
                attempt_number=1,
                execution_id="execution-source",
                runtime_id="rtm-lease",
                runtime_generation=2,
                link_reason="source",
            )
        )
        db.flush()
        db.add(
            WorkCheckpoint(
                checkpoint_id="wcp-source",
                space_id="spc-lease",
                task_head_id="wth-lease",
                run_id="wrn-lease",
                step_id="wst-lease",
                task_version=1,
                run_version=1,
                step_version=1,
                execution_link_id="wel-source",
                runtime_id="rtm-lease",
                runtime_generation=2,
                summary_markdown="Continue",
                state_json="{}",
                payload_schema="checkpoint.v1",
                envelope_sha256="b" * 64,
            )
        )
        db.flush()
        db.add(
            WorkHandoff(
                handoff_id="who-source",
                space_id="spc-lease",
                task_head_id="wth-lease",
                run_id="wrn-lease",
                step_id="wst-lease",
                task_version=1,
                run_version=1,
                step_version=1,
                source_checkpoint_id="wcp-source",
                execution_link_id="wel-source",
                runtime_id="rtm-lease",
                runtime_generation=2,
                objective_markdown="Continue implementation",
                constraints_json="[]",
                acceptance_criteria_json='[{"key":"tests","text":"Tests pass"}]',
                unresolved_risks_json="[]",
                artifact_refs_json="[]",
                checkpoint_refs_json='["wcp-source"]',
                workspace_context_json="{}",
                requested_role="implementer",
                authority_policy_json='{"ceiling":"write_workspace"}',
                required_capabilities_json='["code","git"]',
                envelope_schema="handoff.v1",
                envelope_sha256=handoff_digest,
            )
        )
        db.commit()
        with pytest.raises(
            OrchestrationServiceError, match="STEP_LEASE_HANDOFF_NOT_ACKNOWLEDGED"
        ):
            WorkStepLeaseService(db).acquire(
                space_id="spc-lease",
                actor_id="usr-owner",
                command=_command(
                    "mut-handoff-unacked",
                    attempt_number=2,
                    handoff_id="who-source",
                    observed_handoff_sha256=handoff_digest,
                ),
            )

        db.add(
            WorkHandoffReceipt(
                handoff_receipt_id="whr-source",
                space_id="spc-lease",
                handoff_id="who-source",
                receiver_worker_id="worker-a",
                receiver_provider="codex",
                receiver_runtime_id="rtm-lease",
                receiver_runtime_generation=2,
                mutation_id="mut-handoff-ack",
                observed_envelope_sha256=handoff_digest,
                decision="accepted",
                reason_classification="accepted",
            )
        )
        db.commit()
        lease = WorkStepLeaseService(db).acquire(
            space_id="spc-lease",
            actor_id="usr-owner",
            command=_command(
                "mut-handoff-accepted",
                attempt_number=2,
                handoff_id="who-source",
                observed_handoff_sha256=handoff_digest,
            ),
        )
        assert lease.handoff_id == "who-source"
