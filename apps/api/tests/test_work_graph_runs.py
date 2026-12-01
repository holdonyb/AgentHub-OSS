from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import Base, create_db_engine, create_session_local
from app.core.work_graph import WorkGraphLimits, canonical_sha256
from app.models import (
    Space,
    WorkProject,
    WorkRun,
    WorkStep,
    WorkStepDependency,
    WorkTaskHead,
    WorkTaskRevision,
)
from app.work_graph_service import (
    ActivateWorkRunCommand,
    AddWorkStepCommand,
    AddWorkStepDependencyCommand,
    CreateWorkRunCommand,
    RequestWorkRunChangesCommand,
    WorkGraphActor,
    WorkGraphService,
    WorkGraphServiceError,
)


ACTOR = WorkGraphActor("spc-run", "user", "usr-run")


@pytest.fixture()
def run_session_factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(
        f"sqlite+pysqlite:///{(tmp_path / 'work-graph-runs.db').as_posix()}"
    )
    Base.metadata.create_all(engine)
    session_local = create_session_local(engine)
    with session_local() as db:
        revision_id = "wtr-run-task"
        head_id = "wth-run-task"
        criteria = [
            {
                "key": "tests-pass",
                "text": "Tests pass",
                "verification_contract": "automated_test",
            }
        ]
        db.add(Space(space_id="spc-run", name="Run", slug="run"))
        db.add(
            WorkProject(
                project_id="prj-run",
                space_id="spc-run",
                name="Run project",
                created_by="usr-run",
            )
        )
        db.add_all(
            (
                WorkTaskHead(
                    task_head_id=head_id,
                    space_id="spc-run",
                    project_id="prj-run",
                    task_id="tsk-run",
                    current_task_revision_id=revision_id,
                ),
                WorkTaskRevision(
                    task_revision_id=revision_id,
                    space_id="spc-run",
                    task_head_id=head_id,
                    project_id="prj-run",
                    task_id="tsk-run",
                    revision_number=1,
                    canonical_title="Ship Work OS",
                    canonical_brief_markdown="Build the golden loop",
                    acceptance_criteria_json=(
                        '[{"key":"tests-pass","text":"Tests pass",'
                        '"verification_contract":"automated_test"}]'
                    ),
                    criterion_schema_version=1,
                    criterion_digest=canonical_sha256(criteria),
                    envelope_sha256=canonical_sha256(
                        {
                            "title": "Ship Work OS",
                            "brief": "Build the golden loop",
                            "criteria": criteria,
                        }
                    ),
                    source_classification="created",
                    created_by_actor_class="user",
                    created_by_actor_id="usr-run",
                ),
            )
        )
        db.commit()
    try:
        yield session_local
    finally:
        engine.dispose()


def _draft(db: Session, mutation_id: str = "mut-run"):
    return WorkGraphService(db).create_run(
        ACTOR,
        CreateWorkRunCommand(mutation_id, "wth-run-task", 1),
    )


def _step(
    db: Session,
    run_id: str,
    expected: int,
    key: str,
    kind: str,
    *,
    limits: WorkGraphLimits | None = None,
    mutation_id: str | None = None,
):
    return WorkGraphService(db, limits=limits).add_step(
        ACTOR,
        AddWorkStepCommand(
            mutation_id=mutation_id or f"mut-step-{run_id}-{key}",
            run_id=run_id,
            expected_run_version=expected,
            key=key,
            kind=kind,
            title=key.title(),
            objective_markdown=f"Complete {key}",
            sequence_hint=expected,
            required_capabilities_json="[]",
            authority_policy_json="{}",
        ),
    )


def test_run_freezes_exact_task_revision_and_activation_freezes_topology(
    run_session_factory: sessionmaker[Session],
) -> None:
    with run_session_factory() as db:
        run = _draft(db)
        first = _step(db, run.run_id, 1, "plan", "plan")
        second = _step(db, run.run_id, first.version, "implement", "implement")
        dependency = WorkGraphService(db).add_step_dependency(
            ACTOR,
            AddWorkStepDependencyCommand(
                "mut-dependency",
                run.run_id,
                second.version,
                first.step_id,
                second.step_id,
            ),
        )
        activated = WorkGraphService(db).activate_run(
            ACTOR,
            ActivateWorkRunCommand(
                "mut-activate", run.run_id, dependency.version
            ),
        )
        db.commit()

    assert activated.state == "active"
    assert activated.topology_revision == 3
    with run_session_factory() as db:
        stored = db.get(WorkRun, run.run_id)
        revision = db.get(WorkTaskRevision, "wtr-run-task")
        assert stored is not None and revision is not None
        assert stored.task_revision_id == revision.task_revision_id
        assert stored.task_revision_digest == revision.envelope_sha256
        assert stored.criterion_snapshot_digest == revision.criterion_digest
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_RUN_FROZEN"):
            _step(db, run.run_id, activated.version, "review", "review")


def test_dependency_cycle_duplicate_key_and_limits_fail_atomically(
    run_session_factory: sessionmaker[Session],
) -> None:
    with run_session_factory() as db:
        run = _draft(db, "mut-bounds-run")
        a = _step(db, run.run_id, 1, "a", "plan")
        b = _step(db, run.run_id, a.version, "b", "test")
        edge = WorkGraphService(db).add_step_dependency(
            ACTOR,
            AddWorkStepDependencyCommand(
                "mut-edge-ab", run.run_id, b.version, a.step_id, b.step_id
            ),
        )
        db.commit()

    attempts = (
        (
            "WORK_GRAPH_DEPENDENCY_CYCLE",
            lambda db: WorkGraphService(db).add_step_dependency(
                ACTOR,
                AddWorkStepDependencyCommand(
                    "mut-edge-ba",
                    run.run_id,
                    edge.version,
                    b.step_id,
                    a.step_id,
                ),
            ),
        ),
        (
            "WORK_GRAPH_STEP_KEY_EXISTS",
            lambda db: _step(
                db,
                run.run_id,
                edge.version,
                "a",
                "plan",
                mutation_id="mut-duplicate-a",
            ),
        ),
        (
            "WORK_GRAPH_STEP_LIMIT",
            lambda db: _step(
                db,
                run.run_id,
                edge.version,
                "c",
                "review",
                limits=WorkGraphLimits(max_steps_per_run=2),
            ),
        ),
    )
    for code, action in attempts:
        with run_session_factory() as db:
            with pytest.raises(WorkGraphServiceError, match=code):
                action(db)
            db.rollback()

    with run_session_factory() as db:
        stored = db.get(WorkRun, run.run_id)
        assert stored is not None and stored.version == edge.version
        assert len(list(db.scalars(select(WorkStep).where(WorkStep.run_id == run.run_id)))) == 2
        assert len(list(db.scalars(select(WorkStepDependency).where(WorkStepDependency.run_id == run.run_id)))) == 1


def test_activation_rejects_stale_task_revision(
    run_session_factory: sessionmaker[Session],
) -> None:
    with run_session_factory() as db:
        run = _draft(db, "mut-stale-run")
        step = _step(db, run.run_id, 1, "plan", "plan")
        head = db.get(WorkTaskHead, "wth-run-task")
        assert head is not None
        head.version += 1
        db.commit()

    with run_session_factory() as db:
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_TASK_VERSION_CONFLICT"):
            WorkGraphService(db).activate_run(
                ACTOR,
                ActivateWorkRunCommand(
                    "mut-stale-activate", run.run_id, step.version
                ),
            )


def test_only_one_concurrent_draft_can_become_active(
    run_session_factory: sessionmaker[Session],
) -> None:
    with run_session_factory() as db:
        first = _draft(db, "mut-concurrent-first")
        second = _draft(db, "mut-concurrent-second")
        first_step = _step(db, first.run_id, 1, "first", "implement")
        second_step = _step(db, second.run_id, 1, "second", "test")
        db.commit()

    def activate(mutation_id: str, run_id: str, version: int) -> str:
        with run_session_factory() as db:
            try:
                WorkGraphService(db).activate_run(
                    ACTOR,
                    ActivateWorkRunCommand(mutation_id, run_id, version),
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
                    ("mut-active-first", first.run_id, first_step.version),
                    ("mut-active-second", second.run_id, second_step.version),
                ),
            )
        )
    assert sorted(outcomes) == ["OK", "WORK_GRAPH_ACTIVE_RUN_EXISTS"]


def test_request_changes_copies_topology_into_successor(
    run_session_factory: sessionmaker[Session],
) -> None:
    with run_session_factory() as db:
        run = _draft(db, "mut-rework-run")
        first = _step(db, run.run_id, 1, "implement", "implement")
        second = _step(db, run.run_id, first.version, "test", "test")
        edge = WorkGraphService(db).add_step_dependency(
            ACTOR,
            AddWorkStepDependencyCommand(
                "mut-rework-edge",
                run.run_id,
                second.version,
                first.step_id,
                second.step_id,
            ),
        )
        active = WorkGraphService(db).activate_run(
            ACTOR,
            ActivateWorkRunCommand("mut-rework-active", run.run_id, edge.version),
        )
        successor = WorkGraphService(db).request_run_changes(
            ACTOR,
            RequestWorkRunChangesCommand(
                "mut-rework", active.run_id, active.version, "Add Windows proof"
            ),
        )
        db.commit()

    assert successor.predecessor_run_id == run.run_id
    assert successor.revision == run.revision + 1
    assert successor.state == "draft"
    with run_session_factory() as db:
        predecessor = db.get(WorkRun, run.run_id)
        assert predecessor is not None and predecessor.state == "superseded"
        copied_steps = list(
            db.scalars(select(WorkStep).where(WorkStep.run_id == successor.run_id))
        )
        copied_dependencies = list(
            db.scalars(
                select(WorkStepDependency).where(
                    WorkStepDependency.run_id == successor.run_id
                )
            )
        )
        assert {step.key for step in copied_steps} == {"implement", "test"}
        assert len(copied_dependencies) == 1
