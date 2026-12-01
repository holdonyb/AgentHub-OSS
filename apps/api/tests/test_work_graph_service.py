from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import Base, create_db_engine, create_session_local
from app.models import (
    AgentTask,
    Event,
    Space,
    WorkAdoptionItem,
    WorkAdoptionRun,
    WorkMutationReceipt,
    WorkProject,
    WorkTaskHead,
    WorkTaskRevision,
)
from app.work_graph_service import (
    ArchiveWorkProjectCommand,
    AdoptWorkAdoptionBatchCommand,
    RestoreWorkProjectCommand,
    CreateWorkProjectCommand,
    StartWorkAdoptionCommand,
    UpdateWorkProjectCommand,
    WorkGraphActor,
    WorkGraphServiceError,
    WorkGraphService,
)


@pytest.fixture()
def work_graph_session_factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(
        f"sqlite+pysqlite:///{(tmp_path / 'work-graph-service.db').as_posix()}"
    )
    Base.metadata.create_all(engine)
    session_local = create_session_local(engine)
    with session_local() as db:
        db.add(Space(space_id="spc-work", name="Work", slug="work"))
        db.commit()
    try:
        yield session_local
    finally:
        engine.dispose()


def test_create_project_commits_actor_bound_safe_receipt(
    work_graph_session_factory: sessionmaker[Session],
) -> None:
    actor = WorkGraphActor(space_id="spc-work", actor_class="user", actor_id="usr-1")
    command = CreateWorkProjectCommand(
        mutation_id="mut-create-1",
        name="Private project title",
        description_markdown="Private project description",
    )

    with work_graph_session_factory() as db:
        result = WorkGraphService(db).create_project(actor, command)
        db.commit()

    with work_graph_session_factory() as db:
        project = db.scalar(select(WorkProject).where(WorkProject.project_id == result.project_id))
        receipt = db.scalar(
            select(WorkMutationReceipt).where(
                WorkMutationReceipt.space_id == actor.space_id,
                WorkMutationReceipt.mutation_id == command.mutation_id,
            )
        )

    assert project is not None
    assert (project.version, project.graph_version) == (1, 1)
    assert receipt is not None
    assert receipt.actor_class == "user"
    assert receipt.actor_id == "usr-1"
    assert "Private project" not in receipt.response_json
    assert receipt.response_bytes <= 64 * 1024


def test_project_content_cas_is_independent_of_graph_version(
    work_graph_session_factory: sessionmaker[Session],
) -> None:
    actor = WorkGraphActor(space_id="spc-work", actor_class="user", actor_id="usr-1")
    with work_graph_session_factory() as db:
        service = WorkGraphService(db)
        project = service.create_project(
            actor,
            CreateWorkProjectCommand(mutation_id="mut-create-2", name="Initial"),
        )
        db.commit()

    with work_graph_session_factory() as db:
        result = WorkGraphService(db).update_project(
            actor,
            UpdateWorkProjectCommand(
                mutation_id="mut-update-1",
                project_id=project.project_id,
                expected_version=1,
                name="Renamed",
                description_markdown="Updated",
            ),
        )
        db.commit()

    assert (result.version, result.graph_version) == (2, 1)

    with work_graph_session_factory() as db:
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_VERSION_CONFLICT"):
            WorkGraphService(db).update_project(
                actor,
                UpdateWorkProjectCommand(
                    mutation_id="mut-update-stale",
                    project_id=project.project_id,
                    expected_version=1,
                    name="Stale",
                    description_markdown="Updated",
                ),
            )


def test_archive_project_requires_content_cas_and_prevents_future_content_mutation(
    work_graph_session_factory: sessionmaker[Session],
) -> None:
    actor = WorkGraphActor(space_id="spc-work", actor_class="user", actor_id="usr-1")
    with work_graph_session_factory() as db:
        service = WorkGraphService(db)
        project = service.create_project(
            actor,
            CreateWorkProjectCommand(mutation_id="mut-create-archive", name="Initial"),
        )
        db.commit()

    with work_graph_session_factory() as db:
        result = WorkGraphService(db).archive_project(
            actor,
            ArchiveWorkProjectCommand(
                mutation_id="mut-archive-1",
                project_id=project.project_id,
                expected_version=1,
            ),
        )
        db.commit()

    assert (result.version, result.graph_version) == (2, 1)
    with work_graph_session_factory() as db:
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_PROJECT_ARCHIVED"):
            WorkGraphService(db).update_project(
                actor,
                UpdateWorkProjectCommand(
                    mutation_id="mut-update-archived",
                    project_id=project.project_id,
                    expected_version=2,
                    name="Nope",
                    description_markdown="Nope",
                ),
            )


def test_restore_project_requires_content_cas_and_reenables_updates(
    work_graph_session_factory: sessionmaker[Session],
) -> None:
    actor = WorkGraphActor(space_id="spc-work", actor_class="user", actor_id="usr-1")
    with work_graph_session_factory() as db:
        service = WorkGraphService(db)
        project = service.create_project(actor, CreateWorkProjectCommand(mutation_id="mut-restore-create", name="Initial"))
        archived = service.archive_project(actor, ArchiveWorkProjectCommand(mutation_id="mut-restore-archive", project_id=project.project_id, expected_version=1))
        db.commit()

    with work_graph_session_factory() as db:
        restored = WorkGraphService(db).restore_project(
            actor,
            RestoreWorkProjectCommand(mutation_id="mut-restore-1", project_id=project.project_id, expected_version=archived.version),
        )
        db.commit()

    assert (restored.version, restored.graph_version) == (3, 1)


def test_adoption_uses_frozen_selection_and_leaves_legacy_task_unchanged(
    work_graph_session_factory: sessionmaker[Session],
) -> None:
    actor = WorkGraphActor(space_id="spc-work", actor_class="user", actor_id="usr-1")
    with work_graph_session_factory() as db:
        legacy = AgentTask(
            space_id="spc-work",
            task_id="tsk-legacy-1",
            title="Legacy title",
            brief_markdown="Legacy brief",
            success_criteria_markdown="Legacy criterion",
            status="draft",
        )
        db.add(legacy)
        db.commit()
        legacy_updated_at = legacy.updated_at

    with work_graph_session_factory() as db:
        service = WorkGraphService(db)
        started = service.start_adoption(
            actor,
            StartWorkAdoptionCommand(
                mutation_id="mut-adoption-start-1",
                source_task_ids=("tsk-legacy-1",),
            ),
        )
        service.adopt_next_batch(
            actor,
            AdoptWorkAdoptionBatchCommand(
                mutation_id="mut-adoption-batch-1", adoption_run_id=started.adoption_run_id,
                expected_version=1, batch_size=1,
            ),
        )
        db.commit()

    with work_graph_session_factory() as db:
        legacy = db.scalar(select(AgentTask).where(AgentTask.task_id == "tsk-legacy-1"))
        head = db.scalar(select(WorkTaskHead).where(WorkTaskHead.task_id == "tsk-legacy-1"))
        revision = db.scalar(select(WorkTaskRevision).where(WorkTaskRevision.task_id == "tsk-legacy-1"))
        item = db.scalar(select(WorkAdoptionItem).where(WorkAdoptionItem.source_task_id == "tsk-legacy-1"))

    assert legacy is not None and legacy.updated_at == legacy_updated_at and legacy.status == "draft"
    assert head is not None and head.lifecycle_state == "active"
    assert revision is not None
    assert revision.acceptance_criteria_json == '[{"key":"legacy-success-criteria","text":"Legacy criterion","verification_contract":"manual_review"}]'
    assert item is not None and item.outcome == "adopted"


def test_adoption_quarantines_source_changed_after_selection_freeze(
    work_graph_session_factory: sessionmaker[Session],
) -> None:
    actor = WorkGraphActor(space_id="spc-work", actor_class="user", actor_id="usr-1")
    with work_graph_session_factory() as db:
        db.add(AgentTask(space_id="spc-work", task_id="tsk-changed-1", title="Before", status="draft"))
        db.commit()
        started = WorkGraphService(db).start_adoption(
            actor,
            StartWorkAdoptionCommand(mutation_id="mut-adoption-changed", source_task_ids=("tsk-changed-1",)),
        )
        source = db.scalar(select(AgentTask).where(AgentTask.task_id == "tsk-changed-1"))
        assert source is not None
        source.title = "After"
        db.commit()

    with work_graph_session_factory() as db:
        WorkGraphService(db).adopt_next_batch(
            actor,
            AdoptWorkAdoptionBatchCommand(
                mutation_id="mut-adoption-changed-batch", adoption_run_id=started.adoption_run_id,
                expected_version=1, batch_size=1,
            ),
        )
        db.commit()
        item = db.scalar(select(WorkAdoptionItem).where(WorkAdoptionItem.adoption_run_id == started.adoption_run_id))
        head = db.scalar(select(WorkTaskHead).where(WorkTaskHead.task_id == "tsk-changed-1"))

    assert item is not None and item.outcome == "quarantined"
    assert item.classification_code == "source_changed"
    assert head is None


def test_re_adoption_of_the_same_source_and_digest_is_a_no_op(
    work_graph_session_factory: sessionmaker[Session],
) -> None:
    actor = WorkGraphActor(space_id="spc-work", actor_class="user", actor_id="usr-1")
    task_id = "tsk-re-adopt-no-op"
    with work_graph_session_factory() as db:
        db.add(AgentTask(space_id="spc-work", task_id=task_id, title="Stable", status="draft"))
        first = WorkGraphService(db).start_adoption(
            actor,
            StartWorkAdoptionCommand(mutation_id="mut-re-adopt-first", source_task_ids=(task_id,)),
        )
        WorkGraphService(db).adopt_next_batch(
            actor,
            AdoptWorkAdoptionBatchCommand(
                mutation_id="mut-re-adopt-first-batch", adoption_run_id=first.adoption_run_id,
                expected_version=1, batch_size=1,
            ),
        )
        db.commit()

    with work_graph_session_factory() as db:
        second = WorkGraphService(db).start_adoption(
            actor,
            StartWorkAdoptionCommand(mutation_id="mut-re-adopt-second", source_task_ids=(task_id,)),
        )
        WorkGraphService(db).adopt_next_batch(
            actor,
            AdoptWorkAdoptionBatchCommand(
                mutation_id="mut-re-adopt-second-batch", adoption_run_id=second.adoption_run_id,
                expected_version=1, batch_size=1,
            ),
        )
        db.commit()
        second_item = db.scalar(
            select(WorkAdoptionItem).where(
                WorkAdoptionItem.adoption_run_id == second.adoption_run_id,
                WorkAdoptionItem.source_task_id == task_id,
            )
        )
        heads = list(db.scalars(select(WorkTaskHead).where(WorkTaskHead.task_id == task_id)))

    assert second_item is not None
    assert (second_item.outcome, second_item.classification_code) == ("no_op", "source_already_adopted")
    assert len(heads) == 1


def test_commands_reject_invalid_utf8_and_overlong_strings_by_utf8_bytes() -> None:
    with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_INVALID_ACTOR"):
        WorkGraphActor(space_id="spc-work", actor_class="user", actor_id=chr(0xD800))
    with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_INVALID_MUTATION"):
        CreateWorkProjectCommand(mutation_id="m" * 129, name="Valid")
    with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_INVALID_PROJECT"):
        CreateWorkProjectCommand(mutation_id="mut-bounded", name="é" * 121)
    with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_INVALID_PROJECT"):
        CreateWorkProjectCommand(
            mutation_id="mut-description-bounded",
            name="Valid",
            description_markdown="é" * ((64 * 1024 // 2) + 1),
        )
    with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_INVALID_PROJECT"):
        UpdateWorkProjectCommand(
            mutation_id="mut-update-bounded",
            project_id=chr(0xD800),
            expected_version=1,
            name="Valid",
            description_markdown="",
        )
    with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_INVALID_ADOPTION_SELECTION"):
        StartWorkAdoptionCommand(mutation_id="mut-source-bounded", source_task_ids=(chr(0xD800),))


def test_adoption_selection_uses_utf8_bytewise_task_id_order(
    work_graph_session_factory: sessionmaker[Session],
) -> None:
    actor = WorkGraphActor(space_id="spc-work", actor_class="user", actor_id="usr-1")
    task_ids = ("a", "é", "𐀀")
    with work_graph_session_factory() as db:
        for task_id in task_ids:
            db.add(AgentTask(space_id="spc-work", task_id=task_id, title=task_id, status="draft"))
        started = WorkGraphService(db).start_adoption(
            actor,
            StartWorkAdoptionCommand(mutation_id="mut-bytewise-order", source_task_ids=task_ids),
        )
        run = db.get(WorkAdoptionRun, started.adoption_run_id)

    assert run is not None
    assert json.loads(run.selection_json)["task_ids"] == sorted(task_ids, key=lambda value: value.encode("utf-8"))


def test_adoption_batch_uses_run_cas_and_commits_receipt_with_success_audit(
    work_graph_session_factory: sessionmaker[Session],
) -> None:
    actor = WorkGraphActor(space_id="spc-work", actor_class="user", actor_id="usr-1")
    with work_graph_session_factory() as db:
        db.add(AgentTask(space_id="spc-work", task_id="tsk-batch", title="Batch", status="draft"))
        started = WorkGraphService(db).start_adoption(
            actor,
            StartWorkAdoptionCommand(mutation_id="mut-batch-start", source_task_ids=("tsk-batch",)),
        )
        db.commit()

    command = AdoptWorkAdoptionBatchCommand(
        mutation_id="mut-batch-next",
        adoption_run_id=started.adoption_run_id,
        expected_version=1,
        batch_size=1,
    )
    with work_graph_session_factory() as db:
        result = WorkGraphService(db).adopt_next_batch(actor, command)
        db.commit()
        receipt = db.scalar(select(WorkMutationReceipt).where(WorkMutationReceipt.mutation_id == command.mutation_id))
        event = db.scalar(select(Event).where(Event.event_type == "work_graph.adoption.batch_completed"))
        run = db.get(WorkAdoptionRun, started.adoption_run_id)

    assert result.run_version == 2
    assert receipt is not None and receipt.target_version == 2
    assert event is not None
    assert run is not None and (run.version, run.state, run.processed_count) == (2, "completed", 1)

    with work_graph_session_factory() as db:
        assert WorkGraphService(db).adopt_next_batch(actor, command) == result
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_VERSION_CONFLICT"):
            WorkGraphService(db).adopt_next_batch(
                actor,
                AdoptWorkAdoptionBatchCommand(
                    mutation_id="mut-batch-stale",
                    adoption_run_id=started.adoption_run_id,
                    expected_version=1,
                    batch_size=1,
                ),
            )


def test_receipt_replay_requires_exact_actor_and_request(
    work_graph_session_factory: sessionmaker[Session],
) -> None:
    owner = WorkGraphActor(space_id="spc-work", actor_class="user", actor_id="usr-1")
    other_actor = WorkGraphActor(space_id="spc-work", actor_class="user", actor_id="usr-2")
    command = CreateWorkProjectCommand(mutation_id="mut-bound-1", name="Private")
    with work_graph_session_factory() as db:
        first = WorkGraphService(db).create_project(owner, command)
        db.commit()

    with work_graph_session_factory() as db:
        replay = WorkGraphService(db).create_project(owner, command)
        assert replay == first
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_MUTATION_ID_REUSED"):
            WorkGraphService(db).create_project(other_actor, command)
        with pytest.raises(WorkGraphServiceError, match="WORK_GRAPH_MUTATION_ID_REUSED"):
            WorkGraphService(db).create_project(
                owner,
                CreateWorkProjectCommand(mutation_id="mut-bound-1", name="Other request"),
            )


def test_failed_mutation_rolls_back_domain_writes_and_receipt(
    work_graph_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = WorkGraphActor(space_id="spc-work", actor_class="user", actor_id="usr-1")
    with work_graph_session_factory() as db:
        service = WorkGraphService(db)
        monkeypatch.setattr("app.work_graph_service.write_event", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("audit failed")))
        with pytest.raises(RuntimeError, match="audit failed"):
            service.create_project(actor, CreateWorkProjectCommand(mutation_id="mut-rollback-1", name="Rollback"))
        db.rollback()
        assert db.scalar(select(WorkProject).where(WorkProject.name == "Rollback")) is None
        assert db.scalar(select(WorkMutationReceipt).where(WorkMutationReceipt.mutation_id == "mut-rollback-1")) is None


@pytest.mark.parametrize(
    ("legacy_status", "execution", "review", "attention"),
    [
        ("draft", "not_started", "not_requested", "none"),
        ("queued", "queued", "not_requested", "none"),
        ("working", "running", "not_requested", "none"),
        ("blocked", "blocked", "not_requested", "blocked"),
        ("ready_to_review", "succeeded", "pending", "review_required"),
        ("accepted", "succeeded", "accepted", "none"),
        ("rejected", "succeeded", "rejected", "none"),
        ("failed", "failed", "not_requested", "blocked"),
        ("cancelled", "cancelled", "not_requested", "none"),
        ("needs_approval", "not_started", "not_requested", "approval_required"),
    ],
)
def test_adoption_maps_supported_legacy_statuses(
    work_graph_session_factory: sessionmaker[Session],
    legacy_status: str,
    execution: str,
    review: str,
    attention: str,
) -> None:
    actor = WorkGraphActor(space_id="spc-work", actor_class="user", actor_id="usr-1")
    task_id = f"tsk-status-{legacy_status}"
    with work_graph_session_factory() as db:
        db.add(AgentTask(space_id="spc-work", task_id=task_id, title="Legacy", status=legacy_status))
        started = WorkGraphService(db).start_adoption(actor, StartWorkAdoptionCommand(mutation_id=f"mut-{legacy_status}", source_task_ids=(task_id,)))
        WorkGraphService(db).adopt_next_batch(
            actor,
            AdoptWorkAdoptionBatchCommand(
                mutation_id=f"mut-{legacy_status}-batch", adoption_run_id=started.adoption_run_id,
                expected_version=1, batch_size=1,
            ),
        )
        db.commit()
        head = db.scalar(select(WorkTaskHead).where(WorkTaskHead.task_id == task_id))
    assert head is not None
    assert (head.execution_state, head.review_state, head.attention_state) == (execution, review, attention)
