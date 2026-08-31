from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import Base, create_db_engine, create_session_local
from app.core.work_graph import canonical_sha256
from app.models import Space, WorkProject, WorkTaskHead, WorkTaskRelation, WorkTaskRevision
from app.work_graph_service import (
    ActivateWorkRunCommand,
    AddWorkStepCommand,
    CreateWorkTaskRelationCommand,
    CreateWorkRunCommand,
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
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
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
        Base.metadata.drop_all(engine)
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
