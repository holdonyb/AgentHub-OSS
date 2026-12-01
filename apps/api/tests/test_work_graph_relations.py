from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import Base, create_db_engine, create_session_local
from app.core.work_graph import WorkGraphLimits, canonical_sha256
from app.models import Space, WorkProject, WorkTaskHead, WorkTaskRelation, WorkTaskRevision
from app.work_graph_service import (
    CreateWorkTaskRelationCommand,
    DeleteWorkTaskRelationCommand,
    WorkGraphActor,
    WorkGraphService,
    WorkGraphServiceError,
)


@pytest.fixture()
def relation_session_factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(
        f"sqlite+pysqlite:///{(tmp_path / 'work-graph-relations.db').as_posix()}"
    )
    Base.metadata.create_all(engine)
    session_local = create_session_local(engine)
    with session_local() as db:
        db.add_all(
            (
                Space(space_id="spc-one", name="One", slug="one"),
                Space(space_id="spc-two", name="Two", slug="two"),
            )
        )
        _seed_project(db, "spc-one", "prj-one", ("a", "b", "c", "d"))
        _seed_project(db, "spc-one", "prj-other", ("other",))
        _seed_project(db, "spc-two", "prj-two", ("foreign",))
        db.commit()
    try:
        yield session_local
    finally:
        engine.dispose()


def _seed_project(
    db: Session, space_id: str, project_id: str, task_names: tuple[str, ...]
) -> None:
    db.add(
        WorkProject(
            project_id=project_id,
            space_id=space_id,
            name=project_id,
            created_by="usr-seed",
            version=1,
            graph_version=1,
        )
    )
    for task_name in task_names:
        task_head_id = f"wth-{space_id}-{project_id}-{task_name}"
        revision_id = f"wtr-{space_id}-{project_id}-{task_name}"
        criteria: list[object] = []
        db.add_all(
            (
                WorkTaskHead(
                    task_head_id=task_head_id,
                    space_id=space_id,
                    project_id=project_id,
                    task_id=f"tsk-{space_id}-{project_id}-{task_name}",
                    current_task_revision_id=revision_id,
                ),
                WorkTaskRevision(
                    task_revision_id=revision_id,
                    space_id=space_id,
                    task_head_id=task_head_id,
                    project_id=project_id,
                    task_id=f"tsk-{space_id}-{project_id}-{task_name}",
                    revision_number=1,
                    canonical_title=task_name,
                    canonical_brief_markdown="",
                    acceptance_criteria_json="[]",
                    criterion_schema_version=1,
                    criterion_digest=canonical_sha256(criteria),
                    envelope_sha256=canonical_sha256(
                        {"title": task_name, "brief": "", "criteria": criteria}
                    ),
                    source_classification="created",
                    created_by_actor_class="user",
                    created_by_actor_id="usr-seed",
                ),
            )
        )


def _head(project_id: str, name: str, *, space_id: str = "spc-one") -> str:
    return f"wth-{space_id}-{project_id}-{name}"


def _create(
    db: Session,
    *,
    mutation_id: str,
    kind: str,
    source: str,
    target: str,
    expected: int,
    project_id: str = "prj-one",
    actor: WorkGraphActor | None = None,
    limits: WorkGraphLimits | None = None,
):
    return WorkGraphService(db, limits=limits).create_task_relation(
        actor or WorkGraphActor("spc-one", "user", "usr-one"),
        CreateWorkTaskRelationCommand(
            mutation_id=mutation_id,
            project_id=project_id,
            expected_graph_version=expected,
            kind=kind,
            source_task_head_id=source,
            target_task_head_id=target,
        ),
    )


def test_related_relation_is_canonical_and_exact_replay_is_stable(
    relation_session_factory: sessionmaker[Session],
) -> None:
    with relation_session_factory() as db:
        result = _create(
            db,
            mutation_id="mut-related",
            kind="related",
            source=_head("prj-one", "b"),
            target=_head("prj-one", "a"),
            expected=1,
        )
        db.commit()

    assert result.graph_version == 2
    with relation_session_factory() as db:
        relation = db.get(WorkTaskRelation, result.relation_id)
        assert relation is not None
        assert (relation.source_task_head_id, relation.target_task_head_id) == (
            _head("prj-one", "a"),
            _head("prj-one", "b"),
        )
        replay = _create(
            db,
            mutation_id="mut-related",
            kind="related",
            source=_head("prj-one", "b"),
            target=_head("prj-one", "a"),
            expected=1,
        )
        assert replay == result


def test_parent_and_blocks_are_separate_dags_and_parent_is_unique(
    relation_session_factory: sessionmaker[Session],
) -> None:
    with relation_session_factory() as db:
        _create(db, mutation_id="m-pa", kind="parent", source=_head("prj-one", "a"), target=_head("prj-one", "b"), expected=1)
        _create(db, mutation_id="m-bb", kind="blocks", source=_head("prj-one", "b"), target=_head("prj-one", "a"), expected=2)
        db.commit()

    with relation_session_factory() as db:
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_PARENT_EXISTS"):
            _create(db, mutation_id="m-parent-two", kind="parent", source=_head("prj-one", "c"), target=_head("prj-one", "b"), expected=3)
        db.rollback()
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_CYCLE_DETECTED"):
            _create(db, mutation_id="m-parent-cycle", kind="parent", source=_head("prj-one", "b"), target=_head("prj-one", "a"), expected=3)


def test_stale_version_duplicate_self_cross_project_and_cross_tenant_fail_closed(
    relation_session_factory: sessionmaker[Session],
) -> None:
    with relation_session_factory() as db:
        _create(db, mutation_id="m-first", kind="blocks", source=_head("prj-one", "a"), target=_head("prj-one", "b"), expected=1)
        db.commit()

    attempts = (
        ("WORK_GRAPH_VERSION_CONFLICT", dict(mutation_id="m-stale", kind="blocks", source=_head("prj-one", "b"), target=_head("prj-one", "c"), expected=1)),
        ("WORK_GRAPH_RELATION_EXISTS", dict(mutation_id="m-dupe", kind="blocks", source=_head("prj-one", "a"), target=_head("prj-one", "b"), expected=2)),
        ("WORK_GRAPH_INVALID_RELATION", dict(mutation_id="m-self", kind="related", source=_head("prj-one", "a"), target=_head("prj-one", "a"), expected=2)),
        ("WORK_GRAPH_TASK_NOT_FOUND", dict(mutation_id="m-project", kind="related", source=_head("prj-one", "a"), target=_head("prj-other", "other"), expected=2)),
        ("WORK_GRAPH_TASK_NOT_FOUND", dict(mutation_id="m-tenant", kind="related", source=_head("prj-one", "a"), target=_head("prj-two", "foreign", space_id="spc-two"), expected=2)),
    )
    for code, kwargs in attempts:
        with relation_session_factory() as db:
            with pytest.raises(WorkGraphServiceError, match=code):
                _create(db, **kwargs)
            db.rollback()

    with relation_session_factory() as db:
        project = db.get(WorkProject, "prj-one")
        assert project is not None and project.graph_version == 2
        relations = list(
            db.scalars(
                select(WorkTaskRelation).where(
                    WorkTaskRelation.project_id == "prj-one"
                )
            )
        )
        assert len(relations) == 1


def test_relation_limit_is_enforced_before_insert(
    relation_session_factory: sessionmaker[Session],
) -> None:
    limits = WorkGraphLimits(max_relations_per_project=1)
    with relation_session_factory() as db:
        _create(db, mutation_id="m-limit-1", kind="related", source=_head("prj-one", "a"), target=_head("prj-one", "b"), expected=1, limits=limits)
        db.commit()
    with relation_session_factory() as db:
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_RELATION_LIMIT"):
            _create(db, mutation_id="m-limit-2", kind="related", source=_head("prj-one", "c"), target=_head("prj-one", "d"), expected=2, limits=limits)


def test_delete_is_versioned_and_exactly_replayable(
    relation_session_factory: sessionmaker[Session],
) -> None:
    actor = WorkGraphActor("spc-one", "user", "usr-one")
    with relation_session_factory() as db:
        created = _create(db, mutation_id="m-delete-create", kind="related", source=_head("prj-one", "a"), target=_head("prj-one", "b"), expected=1, actor=actor)
        deleted = WorkGraphService(db).delete_task_relation(
            actor,
            DeleteWorkTaskRelationCommand(
                mutation_id="m-delete",
                project_id="prj-one",
                relation_id=created.relation_id,
                expected_graph_version=2,
            ),
        )
        db.commit()

    assert deleted.deleted is True and deleted.graph_version == 3
    with relation_session_factory() as db:
        replay = WorkGraphService(db).delete_task_relation(
            actor,
            DeleteWorkTaskRelationCommand("m-delete", "prj-one", created.relation_id, 2),
        )
        assert replay == deleted
        assert db.get(WorkTaskRelation, created.relation_id) is None


def test_two_concurrent_edges_cannot_create_a_cycle(
    relation_session_factory: sessionmaker[Session],
) -> None:
    with relation_session_factory() as db:
        _create(db, mutation_id="m-ab", kind="blocks", source=_head("prj-one", "a"), target=_head("prj-one", "b"), expected=1)
        db.commit()

    def attempt(mutation_id: str, source: str, target: str) -> str:
        with relation_session_factory() as db:
            try:
                _create(db, mutation_id=mutation_id, kind="blocks", source=source, target=target, expected=2)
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
                    ("m-bc", _head("prj-one", "b"), _head("prj-one", "c")),
                    ("m-ca", _head("prj-one", "c"), _head("prj-one", "a")),
                ),
            )
        )

    assert sorted(outcomes) in (
        ["OK", "WORK_GRAPH_CYCLE_DETECTED"],
        ["OK", "WORK_GRAPH_VERSION_CONFLICT"],
    )
    with relation_session_factory() as db:
        edges = list(
            db.execute(
                select(
                    WorkTaskRelation.source_task_head_id,
                    WorkTaskRelation.target_task_head_id,
                ).where(
                    WorkTaskRelation.project_id == "prj-one",
                    WorkTaskRelation.kind == "blocks",
                )
            )
        )
    assert not (
        (_head("prj-one", "b"), _head("prj-one", "c")) in edges
        and (_head("prj-one", "c"), _head("prj-one", "a")) in edges
    )
