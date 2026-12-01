from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import Base, create_db_engine, create_session_local
from app.core.work_graph import canonical_sha256
from app.models import (
    AgentTask,
    AgentTaskExecution,
    Job,
    RuntimeConversation,
    RuntimeInstance,
    Space,
    WorkExecutionLink,
    WorkProject,
    WorkStep,
    WorkShadowComparison,
    WorkTaskHead,
    WorkTaskRevision,
)
from app.work_graph_service import (
    ActivateWorkRunCommand,
    AddWorkStepCommand,
    BindExistingExecutionCommand,
    CreateWorkRunCommand,
    TransitionLinkedStepCommand,
    WorkGraphActor,
    WorkGraphService,
    WorkGraphServiceError,
)
from app.task_lifecycle import project_task_job_lifecycle


OPERATOR = WorkGraphActor("spc-projection", "user", "usr-operator")
WORKER = WorkGraphActor("spc-projection", "worker", "worker-one")


@pytest.fixture()
def projection_session_factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(
        f"sqlite+pysqlite:///{(tmp_path / 'work-graph-projection.db').as_posix()}"
    )
    Base.metadata.create_all(engine)
    session_local = create_session_local(engine)
    criteria: list[object] = []
    with session_local() as db:
        db.add(Space(space_id="spc-projection", name="Projection", slug="projection"))
        db.commit()
        db.add(
            WorkProject(
                project_id="prj-projection", space_id="spc-projection",
                name="Projection", created_by="usr-operator",
            )
        )
        db.add(
            AgentTask(
                space_id="spc-projection", task_id="tsk-projection",
                title="Projection", status="draft",
            )
        )
        db.add(
            RuntimeConversation(
                conversation_id="cnv-projection", space_id="spc-projection",
                provider="codex", provider_scope_ref="scope",
                provider_conversation_ref="conversation", compat_session_id="ses-projection",
                active_generation=1,
            )
        )
        db.commit()
        db.add_all(
            (
                WorkTaskHead(
                    task_head_id="wth-projection", space_id="spc-projection",
                    project_id="prj-projection", task_id="tsk-projection",
                    current_task_revision_id="wtr-projection",
                ),
                WorkTaskRevision(
                    task_revision_id="wtr-projection", space_id="spc-projection",
                    task_head_id="wth-projection", project_id="prj-projection",
                    task_id="tsk-projection", revision_number=1,
                    canonical_title="Projection", canonical_brief_markdown="",
                    acceptance_criteria_json="[]", criterion_schema_version=1,
                    criterion_digest=canonical_sha256(criteria),
                    envelope_sha256=canonical_sha256(
                        {"title": "Projection", "brief": "", "criteria": criteria}
                    ),
                    source_classification="created", created_by_actor_class="user",
                    created_by_actor_id="usr-operator",
                ),
                RuntimeInstance(
                    runtime_id="rtm-projection", space_id="spc-projection",
                    conversation_id="cnv-projection", generation=1,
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


def _active_run(db: Session, keys: tuple[str, ...] = ("implement",)):
    service = WorkGraphService(db)
    run = service.create_run(
        OPERATOR, CreateWorkRunCommand("mut-run-" + "-".join(keys), "wth-projection", 1)
    )
    steps = []
    version = run.version
    for index, key in enumerate(keys):
        result = service.add_step(
            OPERATOR,
            AddWorkStepCommand(
                f"mut-step-{key}", run.run_id, version, key,
                "implement" if key != "test" else "test", key.title(), key,
                index, "[]", "{}",
            ),
        )
        version = result.version
        steps.append(result.step_id)
    activated = service.activate_run(
        OPERATOR, ActivateWorkRunCommand("mut-activate-" + "-".join(keys), run.run_id, version)
    )
    return activated, tuple(steps)


def _execution(db: Session, suffix: str, attempt: int, *, worker_id: str = "worker-one"):
    job = Job(
        space_id="spc-projection", job_id=f"job-{suffix}", kind="task_execute",
        worker_id=worker_id, status="queued",
        payload_json=json.dumps({"task_id": "tsk-projection"}),
    )
    execution = AgentTaskExecution(
        space_id="spc-projection", execution_id=f"tex-{suffix}",
        task_id="tsk-projection", job_id=job.job_id, attempt_number=attempt,
        status="queued",
    )
    db.add_all((job, execution))
    task = db.scalar(select(AgentTask).where(AgentTask.task_id == "tsk-projection"))
    assert task is not None
    task.latest_job_id = job.job_id
    db.flush()
    return job, execution


def _bind(db: Session, run_id: str, step_id: str, step_version: int, suffix: str, attempt: int):
    return WorkGraphService(db).bind_existing_execution(
        OPERATOR,
        BindExistingExecutionCommand(
            mutation_id=f"mut-bind-{suffix}", run_id=run_id, step_id=step_id,
            expected_step_version=step_version, attempt_number=attempt,
            execution_id=f"tex-{suffix}", job_id=f"job-{suffix}",
            runtime_id="rtm-projection", runtime_generation=1,
            link_reason="operator_assignment",
        ),
    )


def test_operator_binding_uses_existing_execution_without_dispatching(
    projection_session_factory: sessionmaker[Session],
) -> None:
    with projection_session_factory() as db:
        run, (step_id,) = _active_run(db)
        job, execution = _execution(db, "one", 1)
        before_jobs = db.scalar(select(func.count()).select_from(Job))
        result = _bind(db, run.run_id, step_id, 1, "one", 1)
        db.commit()

    assert result.attempt_number == 1
    with projection_session_factory() as db:
        assert db.scalar(select(func.count()).select_from(Job)) == before_jobs
        assert db.get(Job, job.id).status == "queued"
        assert db.get(AgentTaskExecution, execution.id).status == "queued"
        link = db.get(WorkExecutionLink, result.execution_link_id)
        assert link is not None and link.runtime_generation == 1


def test_worker_cannot_bind_and_wrong_worker_or_generation_fail_closed(
    projection_session_factory: sessionmaker[Session],
) -> None:
    with projection_session_factory() as db:
        run, (step_id,) = _active_run(db)
        _execution(db, "wrong", 1, worker_id="worker-two")
        command = BindExistingExecutionCommand(
            "mut-worker-bind", run.run_id, step_id, 1, 1,
            "tex-wrong", "job-wrong", "rtm-projection", 1, "worker_claim",
        )
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_BIND_FORBIDDEN"):
            WorkGraphService(db).bind_existing_execution(WORKER, command)
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_BIND_FORBIDDEN"):
            WorkGraphService(db).bind_existing_execution(
                WorkGraphActor("spc-projection", "unknown", "actor-one"), command
            )
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_RUNTIME_WORKER_MISMATCH"):
            WorkGraphService(db).bind_existing_execution(OPERATOR, command)
        stale = BindExistingExecutionCommand(
            "mut-stale-runtime", run.run_id, step_id, 1, 1,
            "tex-wrong", "job-wrong", "rtm-projection", 2, "operator_assignment",
        )
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_RUNTIME_GENERATION_STALE"):
            WorkGraphService(db).bind_existing_execution(OPERATOR, stale)


def test_parallel_step_updates_converge_to_one_task_projection(
    projection_session_factory: sessionmaker[Session],
) -> None:
    with projection_session_factory() as db:
        run, step_ids = _active_run(db, ("implement", "test"))
        versions: list[int] = []
        for index, step_id in enumerate(step_ids, 1):
            suffix = str(index)
            _execution(db, suffix, index)
            versions.append(_bind(db, run.run_id, step_id, 1, suffix, 1).step_version)
        db.commit()

    def transition(index: int, state: str) -> str:
        with projection_session_factory() as db:
            try:
                WorkGraphService(db).transition_linked_step(
                    WORKER,
                    TransitionLinkedStepCommand(
                        mutation_id=f"mut-transition-{index}", execution_id=f"tex-{index}",
                        expected_step_version=versions[index - 1], state=state,
                        runtime_id="rtm-projection", runtime_generation=1,
                    ),
                )
                db.commit()
                return "OK"
            except WorkGraphServiceError as exc:
                db.rollback()
                return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda args: transition(*args), ((1, "succeeded"), (2, "running"))))
    assert outcomes == ["OK", "OK"]
    with projection_session_factory() as db:
        head = db.get(WorkTaskHead, "wth-projection")
        legacy = db.scalar(select(AgentTask).where(AgentTask.task_id == "tsk-projection"))
        assert head is not None and legacy is not None
        assert (head.execution_state, legacy.status) == ("running", "working")


def test_old_attempt_completion_cannot_overwrite_new_attempt(
    projection_session_factory: sessionmaker[Session],
) -> None:
    with projection_session_factory() as db:
        run, (step_id,) = _active_run(db)
        _execution(db, "old", 1)
        first = _bind(db, run.run_id, step_id, 1, "old", 1)
        _execution(db, "new", 2)
        second = _bind(db, run.run_id, step_id, first.step_version, "new", 2)
        db.commit()
    with projection_session_factory() as db:
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_ATTEMPT_STALE"):
            WorkGraphService(db).transition_linked_step(
                WORKER,
                TransitionLinkedStepCommand(
                    "mut-old-complete", "tex-old", second.step_version,
                    "succeeded", "rtm-projection", 1,
                ),
            )


def test_late_job_completion_cannot_overwrite_accepted_task(
    projection_session_factory: sessionmaker[Session],
) -> None:
    with projection_session_factory() as db:
        run, (step_id,) = _active_run(db)
        job, _execution_row = _execution(db, "accepted", 1)
        _bind(db, run.run_id, step_id, 1, "accepted", 1)
        head = db.get(WorkTaskHead, "wth-projection")
        legacy = db.scalar(select(AgentTask).where(AgentTask.task_id == "tsk-projection"))
        assert head is not None and legacy is not None
        head.review_state = "accepted"
        legacy.status = "accepted"
        observed_at = job.updated_at
        db.commit()

    with projection_session_factory() as db:
        job = db.scalar(select(Job).where(Job.job_id == "job-accepted"))
        assert job is not None
        assert project_task_job_lifecycle(
            db, job, state="succeeded", at=observed_at,
            work_graph_enabled=True,
        )
        db.commit()

    with projection_session_factory() as db:
        legacy = db.scalar(select(AgentTask).where(AgentTask.task_id == "tsk-projection"))
        assert legacy is not None and legacy.status == "accepted"


def test_graph_enabled_legacy_job_update_routes_through_execution_link(
    projection_session_factory: sessionmaker[Session],
) -> None:
    with projection_session_factory() as db:
        run, (step_id,) = _active_run(db)
        job, _execution_row = _execution(db, "compat", 1)
        _bind(db, run.run_id, step_id, 1, "compat", 1)
        observed_at = job.updated_at
        db.commit()
    with projection_session_factory() as db:
        job = db.scalar(select(Job).where(Job.job_id == "job-compat"))
        assert job is not None
        assert project_task_job_lifecycle(
            db, job, state="running", at=observed_at,
            work_graph_enabled=True,
        )
        db.commit()
    with projection_session_factory() as db:
        step = db.get(WorkStep, step_id)
        head = db.get(WorkTaskHead, "wth-projection")
        legacy = db.scalar(select(AgentTask).where(AgentTask.task_id == "tsk-projection"))
        assert step is not None and step.execution_state == "running"
        assert head is not None and head.execution_state == "running"
        assert legacy is not None and legacy.status == "working"


def test_shadow_only_records_payload_free_match_without_writing_graph(
    projection_session_factory: sessionmaker[Session],
) -> None:
    with projection_session_factory() as db:
        run, (step_id,) = _active_run(db)
        job, _execution_row = _execution(db, "shadow", 1)
        _bind(db, run.run_id, step_id, 1, "shadow", 1)
        observed_at = job.updated_at
        db.commit()
    with projection_session_factory() as db:
        job = db.scalar(select(Job).where(Job.job_id == "job-shadow"))
        assert job is not None
        project_task_job_lifecycle(
            db, job, state="running", at=observed_at,
            work_graph_shadow_enabled=True,
        )
        db.commit()
    with projection_session_factory() as db:
        head = db.get(WorkTaskHead, "wth-projection")
        comparison = db.scalar(select(WorkShadowComparison))
        legacy = db.scalar(select(AgentTask).where(AgentTask.task_id == "tsk-projection"))
        assert head is not None and head.execution_state == "not_started"
        assert legacy is not None and legacy.status == "working"
        assert comparison is not None
        assert comparison.classification == "match"
        assert comparison.source_status == comparison.canonical_status == "working"
        assert len(comparison.source_sha256) == len(comparison.canonical_sha256) == 64


def test_terminal_step_cannot_regress_and_failure_projects_blocked_attention(
    projection_session_factory: sessionmaker[Session],
) -> None:
    with projection_session_factory() as db:
        run, (step_id,) = _active_run(db)
        _execution(db, "terminal", 1)
        bound = _bind(db, run.run_id, step_id, 1, "terminal", 1)
        failed = WorkGraphService(db).transition_linked_step(
            WORKER,
            TransitionLinkedStepCommand(
                "mut-terminal-failed", "tex-terminal", bound.step_version,
                "failed", "rtm-projection", 1,
            ),
        )
        db.commit()
    with projection_session_factory() as db:
        head = db.get(WorkTaskHead, "wth-projection")
        legacy = db.scalar(select(AgentTask).where(AgentTask.task_id == "tsk-projection"))
        assert head is not None and (head.execution_state, head.attention_state) == ("failed", "blocked")
        assert legacy is not None and legacy.status == "blocked"
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_STEP_TRANSITION_INVALID"):
            WorkGraphService(db).transition_linked_step(
                WORKER,
                TransitionLinkedStepCommand(
                    "mut-terminal-regress", "tex-terminal", failed.step_version,
                    "running", "rtm-projection", 1,
                ),
            )
