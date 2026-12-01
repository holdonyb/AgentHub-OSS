from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from conftest import isolated_schema_metadata

from app.core.database import Base, create_db_engine, create_session_local
from app.core.work_graph import canonical_sha256
from app.models import (
    AgentTask,
    AgentTaskExecution,
    Job,
    Space,
    WorkProject,
    WorkTaskHead,
    WorkTaskRelation,
    WorkTaskRevision,
)
from app.work_graph_service import (
    ActivateWorkRunCommand,
    AddWorkStepCommand,
    BindExistingExecutionCommand,
    CreateWorkTaskRelationCommand,
    CreateWorkRunCommand,
    TransitionLinkedStepCommand,
    WorkGraphActor,
    WorkGraphService,
    WorkGraphServiceError,
)


POSTGRES_URL = os.getenv("AGENTHUB_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="AGENTHUB_TEST_POSTGRES_URL is required for PostgreSQL concurrency tests",
)


@pytest.fixture()
def postgres_session_factory() -> sessionmaker[Session]:
    assert POSTGRES_URL is not None
    engine = create_db_engine(POSTGRES_URL)
    metadata = isolated_schema_metadata()
    metadata.drop_all(engine)
    metadata.create_all(engine)
    session_local = create_session_local(engine)
    with session_local() as db:
        db.add(Space(space_id="spc-pg", name="Postgres", slug="postgres-relations"))
        db.add(
            WorkProject(
                project_id="prj-pg",
                space_id="spc-pg",
                name="Postgres",
                created_by="usr-pg",
            )
        )
        for name in ("a", "b", "c"):
            head_id, revision_id = f"wth-pg-{name}", f"wtr-pg-{name}"
            db.add_all(
                (
                    WorkTaskHead(
                        task_head_id=head_id,
                        space_id="spc-pg",
                        project_id="prj-pg",
                        task_id=f"tsk-pg-{name}",
                        current_task_revision_id=revision_id,
                    ),
                    WorkTaskRevision(
                        task_revision_id=revision_id,
                        space_id="spc-pg",
                        task_head_id=head_id,
                        project_id="prj-pg",
                        task_id=f"tsk-pg-{name}",
                        revision_number=1,
                        canonical_title=name,
                        canonical_brief_markdown="",
                        acceptance_criteria_json="[]",
                        criterion_schema_version=1,
                        criterion_digest=canonical_sha256([]),
                        envelope_sha256=canonical_sha256(
                            {"title": name, "brief": "", "criteria": []}
                        ),
                        source_classification="created",
                        created_by_actor_class="user",
                        created_by_actor_id="usr-pg",
                    ),
                )
            )
        db.commit()
    try:
        yield session_local
    finally:
        metadata.drop_all(engine)
        engine.dispose()


def test_two_postgres_writers_cannot_commit_a_split_brain_cycle(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    actor = WorkGraphActor("spc-pg", "user", "usr-pg")
    with postgres_session_factory() as db:
        WorkGraphService(db).create_task_relation(
            actor,
            CreateWorkTaskRelationCommand(
                "mut-pg-ab", "prj-pg", 1, "blocks", "wth-pg-a", "wth-pg-b"
            ),
        )
        db.commit()

    def attempt(mutation_id: str, source: str, target: str) -> str:
        with postgres_session_factory() as db:
            try:
                WorkGraphService(db).create_task_relation(
                    actor,
                    CreateWorkTaskRelationCommand(
                        mutation_id, "prj-pg", 2, "blocks", source, target
                    ),
                )
                db.commit()
                return "OK"
            except WorkGraphServiceError as exc:
                db.rollback()
                return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(
            pool.map(
                lambda args: attempt(*args),
                (
                    ("mut-pg-bc", "wth-pg-b", "wth-pg-c"),
                    ("mut-pg-ca", "wth-pg-c", "wth-pg-a"),
                ),
            )
        )

    assert sorted(outcomes) in (
        ["OK", "WORK_GRAPH_CYCLE_DETECTED"],
        ["OK", "WORK_GRAPH_VERSION_CONFLICT"],
    )
    with postgres_session_factory() as db:
        edges = set(
            db.execute(
                select(
                    WorkTaskRelation.source_task_head_id,
                    WorkTaskRelation.target_task_head_id,
                ).where(
                    WorkTaskRelation.space_id == "spc-pg",
                    WorkTaskRelation.project_id == "prj-pg",
                    WorkTaskRelation.kind == "blocks",
                )
            )
        )
    assert not ({("wth-pg-b", "wth-pg-c"), ("wth-pg-c", "wth-pg-a")} <= edges)


def test_two_postgres_drafts_cannot_both_become_active(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    actor = WorkGraphActor("spc-pg", "user", "usr-pg")
    with postgres_session_factory() as db:
        service = WorkGraphService(db)
        first = service.create_run(
            actor, CreateWorkRunCommand("mut-pg-run-first", "wth-pg-a", 1)
        )
        second = service.create_run(
            actor, CreateWorkRunCommand("mut-pg-run-second", "wth-pg-a", 1)
        )
        first_step = service.add_step(
            actor,
            AddWorkStepCommand(
                "mut-pg-step-first", first.run_id, 1, "first", "implement",
                "First", "Implement", 0, "[]", "{}",
            ),
        )
        second_step = service.add_step(
            actor,
            AddWorkStepCommand(
                "mut-pg-step-second", second.run_id, 1, "second", "test",
                "Second", "Test", 0, "[]", "{}",
            ),
        )
        db.commit()

    def activate(mutation_id: str, run_id: str, version: int) -> str:
        with postgres_session_factory() as db:
            try:
                WorkGraphService(db).activate_run(
                    actor, ActivateWorkRunCommand(mutation_id, run_id, version)
                )
                db.commit()
                return "OK"
            except WorkGraphServiceError as exc:
                db.rollback()
                return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(
            pool.map(
                lambda args: activate(*args),
                (
                    ("mut-pg-activate-first", first.run_id, first_step.version),
                    ("mut-pg-activate-second", second.run_id, second_step.version),
                ),
            )
        )
    assert sorted(outcomes) == ["OK", "WORK_GRAPH_ACTIVE_RUN_EXISTS"]


def test_parallel_postgres_steps_converge_one_task_projection(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    actor = WorkGraphActor("spc-pg", "user", "usr-pg")
    server = WorkGraphActor("spc-pg", "server", "projection-worker")
    with postgres_session_factory() as db:
        db.add(
            AgentTask(
                space_id="spc-pg", task_id="tsk-pg-a",
                title="Parallel projection", status="draft",
            )
        )
        db.flush()
        service = WorkGraphService(db)
        run = service.create_run(
            actor, CreateWorkRunCommand("mut-pg-projection-run", "wth-pg-a", 1)
        )
        first = service.add_step(
            actor,
            AddWorkStepCommand(
                "mut-pg-projection-first", run.run_id, run.version,
                "implement", "implement", "Implement", "Implement", 0, "[]", "{}",
            ),
        )
        second = service.add_step(
            actor,
            AddWorkStepCommand(
                "mut-pg-projection-second", run.run_id, first.version,
                "test", "test", "Test", "Test", 1, "[]", "{}",
            ),
        )
        run = service.activate_run(
            actor, ActivateWorkRunCommand("mut-pg-projection-activate", run.run_id, second.version)
        )
        jobs = (
            Job(
                space_id="spc-pg", job_id="job-pg-projection-first",
                kind="task_execute", worker_id="worker-pg", status="queued",
                payload_json='{"task_id":"tsk-pg-a"}',
            ),
            Job(
                space_id="spc-pg", job_id="job-pg-projection-second",
                kind="task_execute", worker_id="worker-pg", status="queued",
                payload_json='{"task_id":"tsk-pg-a"}',
            ),
        )
        executions = (
            AgentTaskExecution(
                space_id="spc-pg", execution_id="tex-pg-projection-first",
                task_id="tsk-pg-a", job_id=jobs[0].job_id,
                attempt_number=1, status="queued",
            ),
            AgentTaskExecution(
                space_id="spc-pg", execution_id="tex-pg-projection-second",
                task_id="tsk-pg-a", job_id=jobs[1].job_id,
                attempt_number=2, status="queued",
            ),
        )
        db.add_all((*jobs, *executions))
        db.flush()
        first_link = service.bind_existing_execution(
            actor,
            BindExistingExecutionCommand(
                "mut-pg-projection-bind-first", run.run_id, first.step_id,
                1, 1, executions[0].execution_id, jobs[0].job_id,
                None, None, "operator_assignment",
            ),
        )
        second_link = service.bind_existing_execution(
            actor,
            BindExistingExecutionCommand(
                "mut-pg-projection-bind-second", run.run_id, second.step_id,
                1, 1, executions[1].execution_id, jobs[1].job_id,
                None, None, "operator_assignment",
            ),
        )
        db.commit()

    def finish(mutation_id: str, execution_id: str, step_version: int) -> str:
        with postgres_session_factory() as db:
            try:
                WorkGraphService(db).transition_linked_step(
                    server,
                    TransitionLinkedStepCommand(
                        mutation_id, execution_id, step_version,
                        "succeeded", None, None,
                    ),
                )
                db.commit()
                return "OK"
            except WorkGraphServiceError as exc:
                db.rollback()
                return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(
            pool.map(
                lambda args: finish(*args),
                (
                    (
                        "mut-pg-projection-finish-first",
                        executions[0].execution_id,
                        first_link.step_version,
                    ),
                    (
                        "mut-pg-projection-finish-second",
                        executions[1].execution_id,
                        second_link.step_version,
                    ),
                ),
            )
        )
    assert outcomes == ["OK", "OK"]
    with postgres_session_factory() as db:
        head = db.scalar(
            select(WorkTaskHead).where(WorkTaskHead.task_head_id == "wth-pg-a")
        )
        assert head is not None
        assert head.execution_state == "succeeded"
        assert head.projection_revision == 3
