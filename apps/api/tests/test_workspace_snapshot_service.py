from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from agenthub_protocol.workspace_snapshot import SnapshotObject, SnapshotObjectObservation
from app.core.database import Base, create_db_engine, create_session_local
from app.core.file_transfer_cleanup import cleanup_expired_file_transfers
from app.core.work_graph import canonical_sha256
from app.models import (
    AgentTask,
    AgentTaskExecution,
    FileRef,
    FileTransfer,
    Job,
    RuntimeConversation,
    RuntimeInstance,
    Space,
    WorkProject,
    WorkHandoff,
    WorkTaskHead,
    WorkTaskRevision,
    Worker,
    WorkspaceSnapshot,
    WorkspaceSnapshotReceipt,
    utcnow,
)
from app.work_graph_service import (
    AcknowledgeWorkHandoffCommand,
    ActivateWorkRunCommand,
    AddWorkStepCommand,
    BindExistingExecutionCommand,
    CreateWorkCheckpointCommand,
    CreateWorkHandoffCommand,
    CreateWorkRunCommand,
    WorkGraphActor,
    WorkGraphService,
    WorkGraphServiceError,
)
from app.workspace_graph_service import (
    AcknowledgeWorkspaceSnapshotCommand,
    AllocateWorkspaceSnapshotTransfersCommand,
    BindWorkspaceCommand,
    CreateRepositoryRefCommand,
    RegisterWorkspaceSnapshotCommand,
    WorkspaceSnapshotTransferSpec,
    WorkspaceGraphActor,
    WorkspaceGraphService,
    WorkspaceGraphServiceError,
)


SPACE_ID = "spc-snapshot"
PROJECT_ID = "wpr-snapshot"
BASE_COMMIT = "a" * 40
HEAD_COMMIT = "b" * 40
SOURCE = WorkspaceGraphActor(SPACE_ID, "worker", "worker-source")
RECEIVER = WorkspaceGraphActor(SPACE_ID, "worker", "worker-receiver")
OPERATOR = WorkGraphActor(SPACE_ID, "user", "usr-operator")
SOURCE_WORK = WorkGraphActor(SPACE_ID, "worker", "worker-source")
RECEIVER_WORK = WorkGraphActor(SPACE_ID, "worker", "worker-receiver")


@pytest.fixture()
def snapshot_session_factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(
        f"sqlite+pysqlite:///{(tmp_path / 'workspace-snapshot.db').as_posix()}"
    )
    Base.metadata.create_all(engine)
    session_local = create_session_local(engine)
    criteria = [
        {
            "key": "review",
            "text": "Independent review",
            "verification_contract": "manual_review",
        }
    ]
    with session_local() as db:
        db.add(Space(space_id=SPACE_ID, name="Snapshot", slug="snapshot"))
        db.commit()
        db.add_all(
            (
                WorkProject(
                    project_id=PROJECT_ID,
                    space_id=SPACE_ID,
                    name="Snapshot",
                    created_by="usr-operator",
                ),
                AgentTask(
                    space_id=SPACE_ID,
                    task_id="tsk-snapshot",
                    title="Snapshot",
                    status="draft",
                ),
                RuntimeConversation(
                    conversation_id="cnv-source",
                    space_id=SPACE_ID,
                    provider="codex",
                    provider_scope_ref="scope",
                    provider_conversation_ref="source",
                    compat_session_id="ses-source",
                    active_generation=1,
                ),
                Worker(
                    id="wrk-source-row",
                    space_id=SPACE_ID,
                    worker_id="worker-source",
                    machine_name="Source",
                    os="linux",
                    token_hash="source-hash",
                    workspace_roots_json='["/srv/source"]',
                    capabilities_json=(
                        '{"file_transfer_v2":true,"workspace_snapshot_v1":true}'
                    ),
                ),
                Worker(
                    id="wrk-receiver-row",
                    space_id=SPACE_ID,
                    worker_id="worker-receiver",
                    machine_name="Receiver",
                    os="linux",
                    token_hash="receiver-hash",
                    workspace_roots_json='["/srv/receiver"]',
                    capabilities_json=(
                        '{"file_transfer_v2":true,"workspace_snapshot_v1":true}'
                    ),
                ),
            )
        )
        db.commit()
        db.add_all(
            (
                WorkTaskHead(
                    task_head_id="wth-snapshot",
                    space_id=SPACE_ID,
                    project_id=PROJECT_ID,
                    task_id="tsk-snapshot",
                    current_task_revision_id="wtr-snapshot",
                ),
                WorkTaskRevision(
                    task_revision_id="wtr-snapshot",
                    space_id=SPACE_ID,
                    task_head_id="wth-snapshot",
                    project_id=PROJECT_ID,
                    task_id="tsk-snapshot",
                    revision_number=1,
                    canonical_title="Snapshot",
                    canonical_brief_markdown="",
                    acceptance_criteria_json=json.dumps(criteria),
                    criterion_schema_version=1,
                    criterion_digest=canonical_sha256(criteria),
                    envelope_sha256=canonical_sha256(
                        {"title": "Snapshot", "brief": "", "criteria": criteria}
                    ),
                    source_classification="created",
                    created_by_actor_class="user",
                    created_by_actor_id="usr-operator",
                ),
                RuntimeInstance(
                    runtime_id="rtm-source",
                    space_id=SPACE_ID,
                    conversation_id="cnv-source",
                    generation=1,
                    owner_worker_id="worker-source",
                    adapter_name="codex",
                    adapter_version="1",
                    protocol_version="runtime-events.v1",
                ),
            )
        )
        db.commit()
    try:
        yield session_local
    finally:
        engine.dispose()


def _prepare_graph(
    db: Session,
    *,
    handoff_workspace_context: dict[str, object] | None = None,
    handoff_receiver_worker: str | None = RECEIVER.actor_id,
):
    workspace = WorkspaceGraphService(db)
    repository = workspace.create_repository_ref(
        WorkspaceGraphActor(SPACE_ID, "user", "usr-operator"),
        CreateRepositoryRefCommand(
            "snapshot-repo",
            PROJECT_ID,
            1,
            "https://github.com/agenthub/agenthub-oss.git",
            BASE_COMMIT,
        ),
    )
    source_binding = workspace.bind_workspace(
        SOURCE,
        BindWorkspaceCommand(
            "snapshot-source-binding",
            PROJECT_ID,
            repository.repository_ref_id,
            1,
            SOURCE.actor_id,
            "/srv/source/agenthub",
            BASE_COMMIT,
            False,
        ),
    )
    receiver_binding = workspace.bind_workspace(
        RECEIVER,
        BindWorkspaceCommand(
            "snapshot-receiver-binding",
            PROJECT_ID,
            repository.repository_ref_id,
            1,
            RECEIVER.actor_id,
            "/srv/receiver/agenthub",
            BASE_COMMIT,
            False,
        ),
    )

    work = WorkGraphService(db)
    run = work.create_run(
        OPERATOR, CreateWorkRunCommand("snapshot-run", "wth-snapshot", 1)
    )
    step = work.add_step(
        OPERATOR,
        AddWorkStepCommand(
            "snapshot-step",
            run.run_id,
            run.version,
            "implement",
            "implement",
            "Implement",
            "Create a transferable result",
            0,
            "[]",
            "{}",
        ),
    )
    run = work.activate_run(
        OPERATOR,
        ActivateWorkRunCommand("snapshot-activate", run.run_id, step.version),
    )
    job = Job(
        space_id=SPACE_ID,
        job_id="job-snapshot",
        kind="task_execute",
        worker_id=SOURCE.actor_id,
        status="running",
        payload_json=json.dumps({"task_id": "tsk-snapshot"}),
    )
    execution = AgentTaskExecution(
        space_id=SPACE_ID,
        execution_id="tex-snapshot",
        task_id="tsk-snapshot",
        job_id=job.job_id,
        attempt_number=1,
        status="running",
    )
    db.add_all((job, execution))
    db.flush()
    link = work.bind_existing_execution(
        OPERATOR,
        BindExistingExecutionCommand(
            "snapshot-link",
            run.run_id,
            step.step_id,
            1,
            1,
            execution.execution_id,
            job.job_id,
            "rtm-source",
            1,
            "operator_assignment",
        ),
    )
    checkpoint = work.create_checkpoint(
        SOURCE_WORK,
        CreateWorkCheckpointCommand(
            "snapshot-checkpoint",
            run.run_id,
            step.step_id,
            1,
            run.version,
            link.step_version,
            None,
            link.execution_link_id,
            "rtm-source",
            1,
            "Ready to transfer",
            {"head_commit": HEAD_COMMIT},
            "work-checkpoint.v1",
        ),
    )
    handoff = work.create_handoff(
        SOURCE_WORK,
        CreateWorkHandoffCommand(
            "snapshot-handoff",
            run.run_id,
            step.step_id,
            1,
            run.version,
            checkpoint.step_version,
            checkpoint.checkpoint_id,
            link.execution_link_id,
            "rtm-source",
            1,
            "Review independently",
            {},
            ["review"],
            [],
            [],
            [checkpoint.checkpoint_id],
            handoff_workspace_context
            if handoff_workspace_context is not None
            else {
                "repository_ref_id": repository.repository_ref_id,
                "source_workspace_binding_id": source_binding.workspace_binding_id,
                "receiver_workspace_binding_id": receiver_binding.workspace_binding_id,
                "workspace_snapshot_required": True,
            },
            "reviewer",
            {"mode": "read_only"},
            ["review"],
            handoff_receiver_worker,
            None,
            None,
            "work-handoff.v1",
        ),
    )
    return repository, source_binding, receiver_binding, link, handoff


def test_cross_worker_handoff_queues_snapshot_producer_on_source_binding(
    snapshot_session_factory: sessionmaker[Session],
) -> None:
    with snapshot_session_factory() as db:
        repository, source_binding, _receiver_binding, link, handoff = _prepare_graph(db)
        job = db.scalar(
            select(Job).where(Job.kind == "workspace_snapshot_prepare")
        )

        assert job is not None
        assert job.worker_id == SOURCE.actor_id
        assert job.workspace_root == "/srv/source/agenthub"
        assert json.loads(job.payload_json) == {
            "project_id": PROJECT_ID,
            "repository_ref_id": repository.repository_ref_id,
            "source_workspace_binding_id": source_binding.workspace_binding_id,
            "receiver_workspace_binding_id": _receiver_binding.workspace_binding_id,
            "handoff_id": handoff.handoff_id,
            "source_execution_link_id": link.execution_link_id,
            "expected_version": source_binding.version,
            "base_commit": BASE_COMMIT,
        }


def test_cross_worker_handoff_fails_closed_for_legacy_receiver(
    snapshot_session_factory: sessionmaker[Session],
) -> None:
    with snapshot_session_factory() as db:
        receiver = db.scalar(
            select(Worker).where(Worker.worker_id == RECEIVER.actor_id)
        )
        assert receiver is not None
        receiver.capabilities_json = '{"file_transfer_v2":true}'
        db.flush()

        with pytest.raises(
            WorkGraphServiceError,
            match="WORK_GRAPH_WORKSPACE_SNAPSHOT_UNSUPPORTED",
        ):
            _prepare_graph(db)


@pytest.mark.parametrize(
    ("workspace_context", "receiver_worker"),
    [
        ({}, RECEIVER.actor_id),
        ({"workspace_snapshot_required": True}, None),
    ],
)
def test_unroutable_cross_worker_handoff_is_rejected_before_persistence(
    snapshot_session_factory: sessionmaker[Session],
    workspace_context: dict[str, object],
    receiver_worker: str | None,
) -> None:
    with snapshot_session_factory() as db:
        with pytest.raises(
            WorkGraphServiceError,
            match="WORK_GRAPH_WORKSPACE_ROUTE_REQUIRED",
        ):
            _prepare_graph(
                db,
                handoff_workspace_context=workspace_context,
                handoff_receiver_worker=receiver_worker,
            )

        assert db.scalar(select(WorkHandoff)) is None
        assert db.scalar(
            select(Job).where(Job.kind == "workspace_snapshot_prepare")
        ) is None


def _ready_transfer(
    db: Session, tmp_path: Path, *, status: str = "ready"
) -> tuple[FileTransfer, bytes]:
    content = b"git bundle content"
    path = tmp_path / "commit.bundle"
    path.write_bytes(content)
    transfer = FileTransfer(
        transfer_id="xfr-commit-bundle",
        space_id=SPACE_ID,
        worker_id=SOURCE.actor_id,
        workspace_root="/srv/source/agenthub",
        relative_path=".agenthub/snapshots/commit.bundle",
        direction="download",
        status=status,
        created_by="usr-operator",
        filename="commit.bundle",
        size_bytes=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        temp_path=str(path),
        expires_at=utcnow() + timedelta(hours=1),
        completed_at=utcnow() if status == "ready" else None,
    )
    db.add(transfer)
    db.flush()
    return transfer, content


def _register_command(repository, source_binding, link, handoff, transfer: FileTransfer):
    return RegisterWorkspaceSnapshotCommand(
        mutation_id="snapshot-register",
        project_id=PROJECT_ID,
        repository_ref_id=repository.repository_ref_id,
        source_workspace_binding_id=source_binding.workspace_binding_id,
        handoff_id=handoff.handoff_id,
        source_execution_link_id=link.execution_link_id,
        expected_version=source_binding.version,
        base_commit=BASE_COMMIT,
        head_commit=HEAD_COMMIT,
        objects=(
            SnapshotObject(
                object_id=transfer.transfer_id,
                kind="commit_bundle",
                sha256=transfer.sha256,
                size_bytes=transfer.size_bytes,
            ),
        ),
    )


def test_allocate_snapshot_transfers_is_worker_bound_and_exactly_replayable(
    snapshot_session_factory: sessionmaker[Session],
) -> None:
    with snapshot_session_factory() as db:
        repository, source_binding, _receiver_binding, link, handoff = _prepare_graph(db)
        command = AllocateWorkspaceSnapshotTransfersCommand(
            mutation_id="snapshot-transfer-allocation",
            project_id=PROJECT_ID,
            repository_ref_id=repository.repository_ref_id,
            source_workspace_binding_id=source_binding.workspace_binding_id,
            handoff_id=handoff.handoff_id,
            source_execution_link_id=link.execution_link_id,
            expected_version=source_binding.version,
            objects=(
                WorkspaceSnapshotTransferSpec(
                    capture_id="commit-bundle",
                    kind="commit_bundle",
                    sha256="c" * 64,
                    size_bytes=128,
                ),
            ),
        )

        result = WorkspaceGraphService(db).allocate_workspace_snapshot_transfers(
            SOURCE, command
        )
        replay = WorkspaceGraphService(db).allocate_workspace_snapshot_transfers(
            SOURCE, command
        )
        db.commit()

        assert replay == result
        assert result.handoff_id == handoff.handoff_id
        assert len(result.objects) == 1
        allocated = result.objects[0]
        assert allocated.capture_id == "commit-bundle"
        assert allocated.status == "queued"
        assert allocated.sha256 == ""
        assert allocated.size_bytes is None
        transfer = db.scalar(
            select(FileTransfer).where(
                FileTransfer.transfer_id == allocated.transfer_id
            )
        )
        assert transfer is not None
        assert transfer.worker_id == SOURCE.actor_id
        assert transfer.workspace_root == "/srv/source/agenthub"
        assert transfer.direction == "download"
        assert transfer.status == "queued"
        transfer.expires_at = utcnow() - timedelta(seconds=1)
        renewed = WorkspaceGraphService(
            db, transfer_ttl_seconds=120
        ).allocate_workspace_snapshot_transfers(SOURCE, command)
        assert renewed.objects[0].status == "queued"
        assert transfer.expires_at > utcnow() + timedelta(seconds=100)
        transfer.status = "ready"
        transfer.sha256 = "c" * 64
        transfer.size_bytes = 128
        db.flush()
        ready_replay = WorkspaceGraphService(
            db
        ).allocate_workspace_snapshot_transfers(SOURCE, command)
        assert ready_replay.objects[0].status == "ready"
        assert ready_replay.objects[0].sha256 == "c" * 64
        assert ready_replay.objects[0].size_bytes == 128

        changed = AllocateWorkspaceSnapshotTransfersCommand(
            **{
                **command.__dict__,
                "objects": (
                    WorkspaceSnapshotTransferSpec(
                        capture_id="commit-bundle",
                        kind="commit_bundle",
                        sha256="d" * 64,
                        size_bytes=128,
                    ),
                ),
            }
        )
        with pytest.raises(
            WorkspaceGraphServiceError, match="WORKSPACE_MUTATION_ID_REUSED"
        ):
            WorkspaceGraphService(db).allocate_workspace_snapshot_transfers(
                SOURCE, changed
            )


def test_allocate_snapshot_transfers_rejects_the_wrong_source_worker(
    snapshot_session_factory: sessionmaker[Session],
) -> None:
    with snapshot_session_factory() as db:
        repository, source_binding, _receiver_binding, link, handoff = _prepare_graph(db)
        command = AllocateWorkspaceSnapshotTransfersCommand(
            "snapshot-transfer-wrong-worker",
            PROJECT_ID,
            repository.repository_ref_id,
            source_binding.workspace_binding_id,
            handoff.handoff_id,
            link.execution_link_id,
            source_binding.version,
            (
                WorkspaceSnapshotTransferSpec(
                    "commit-bundle", "commit_bundle", "c" * 64, 128
                ),
            ),
        )

        with pytest.raises(WorkspaceGraphServiceError, match="WORKSPACE_WRONG_WORKER"):
            WorkspaceGraphService(db).allocate_workspace_snapshot_transfers(
                RECEIVER, command
            )


def test_register_snapshot_requires_ready_hash_verified_source_transfer(
    snapshot_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    with snapshot_session_factory() as db:
        repository, source_binding, receiver_binding, link, handoff = _prepare_graph(db)
        transfer, _content = _ready_transfer(db, tmp_path)
        command = _register_command(repository, source_binding, link, handoff, transfer)

        result = WorkspaceGraphService(db).register_workspace_snapshot(SOURCE, command)
        replay = WorkspaceGraphService(db).register_workspace_snapshot(SOURCE, command)
        receiver_job = db.scalar(
            select(Job).where(Job.kind == "workspace_snapshot_apply")
        )
        db.commit()

    assert replay == result
    assert result.manifest_sha256 == hashlib.sha256(
        result.canonical_manifest_json.encode("utf-8")
    ).hexdigest()
    assert "/srv/source" not in result.canonical_manifest_json
    assert receiver_job is not None
    assert receiver_job.worker_id == RECEIVER.actor_id
    assert receiver_job.workspace_root == "/srv/receiver/agenthub"
    assert json.loads(receiver_job.payload_json) == {
        "project_id": PROJECT_ID,
        "snapshot_id": result.snapshot_id,
        "snapshot_version": result.version,
        "handoff_id": handoff.handoff_id,
        "handoff_envelope_sha256": handoff.envelope_sha256,
        "receiver_workspace_binding_id": receiver_binding.workspace_binding_id,
        "base_commit": BASE_COMMIT,
        "acknowledge_handoff": True,
    }

    with snapshot_session_factory() as db:
        stored = db.scalar(
            select(WorkspaceSnapshot).where(
                WorkspaceSnapshot.snapshot_id == result.snapshot_id
            )
        )
        assert stored is not None
        assert stored.object_count == 1
        assert stored.total_size_bytes == len(b"git bundle content")
        stored.manifest_json = "{}"
        with pytest.raises(
            WorkspaceGraphServiceError, match="WORKSPACE_IMMUTABLE_RECORD"
        ):
            db.flush()


@pytest.mark.parametrize(
    ("mutation", "expected_error"),
    [
        ("unready", "WORKSPACE_SNAPSHOT_TRANSFER_NOT_READY"),
        ("tampered", "WORKSPACE_SNAPSHOT_TRANSFER_MISMATCH"),
        ("wrong_worker", "WORKSPACE_WRONG_WORKER"),
    ],
)
def test_register_snapshot_fails_closed_for_invalid_source_transfer(
    snapshot_session_factory: sessionmaker[Session],
    tmp_path: Path,
    mutation: str,
    expected_error: str,
) -> None:
    with snapshot_session_factory() as db:
        repository, source_binding, _receiver_binding, link, handoff = _prepare_graph(db)
        transfer, _content = _ready_transfer(
            db, tmp_path, status="queued" if mutation == "unready" else "ready"
        )
        if mutation == "tampered":
            Path(transfer.temp_path).write_bytes(b"tampered")
        elif mutation == "wrong_worker":
            transfer.worker_id = RECEIVER.actor_id
        command = _register_command(repository, source_binding, link, handoff, transfer)

        with pytest.raises(WorkspaceGraphServiceError, match=expected_error):
            WorkspaceGraphService(db).register_workspace_snapshot(SOURCE, command)


def test_snapshot_source_must_own_the_handoff_execution(
    snapshot_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    with snapshot_session_factory() as db:
        repository, _source_binding, receiver_binding, link, handoff = _prepare_graph(db)
        transfer, _content = _ready_transfer(db, tmp_path)
        transfer.worker_id = RECEIVER.actor_id
        command = _register_command(
            repository, receiver_binding, link, handoff, transfer
        )

        with pytest.raises(
            WorkspaceGraphServiceError,
            match="WORKSPACE_SNAPSHOT_SOURCE_MISMATCH",
        ):
            WorkspaceGraphService(db).register_workspace_snapshot(RECEIVER, command)


def test_snapshot_project_must_own_the_handoff_run(
    snapshot_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    with snapshot_session_factory() as db:
        _repository, _source_binding, _receiver_binding, link, handoff = _prepare_graph(db)
        db.add(
            WorkProject(
                project_id="wpr-other",
                space_id=SPACE_ID,
                name="Other",
                created_by="usr-operator",
            )
        )
        db.flush()
        workspace = WorkspaceGraphService(db)
        other_repository = workspace.create_repository_ref(
            WorkspaceGraphActor(SPACE_ID, "user", "usr-operator"),
            CreateRepositoryRefCommand(
                "snapshot-other-repo",
                "wpr-other",
                1,
                "https://github.com/agenthub/other.git",
                BASE_COMMIT,
            ),
        )
        other_binding = workspace.bind_workspace(
            SOURCE,
            BindWorkspaceCommand(
                "snapshot-other-binding",
                "wpr-other",
                other_repository.repository_ref_id,
                1,
                SOURCE.actor_id,
                "/srv/source/other",
                BASE_COMMIT,
                False,
            ),
        )
        transfer, _content = _ready_transfer(db, tmp_path)
        command = _register_command(
            other_repository, other_binding, link, handoff, transfer
        )
        command = RegisterWorkspaceSnapshotCommand(
            **{**command.__dict__, "project_id": "wpr-other"}
        )

        with pytest.raises(
            WorkspaceGraphServiceError,
            match="WORKSPACE_SNAPSHOT_HANDOFF_MISMATCH",
        ):
            workspace.register_workspace_snapshot(SOURCE, command)


def test_untracked_snapshot_object_requires_matching_immutable_file_ref(
    snapshot_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    with snapshot_session_factory() as db:
        repository, source_binding, _receiver_binding, link, handoff = _prepare_graph(db)
        commit_transfer, _content = _ready_transfer(db, tmp_path)
        untracked_content = b"untracked report"
        untracked_path = tmp_path / "result.txt"
        untracked_path.write_bytes(untracked_content)
        untracked_transfer = FileTransfer(
            transfer_id="xfr-untracked-report",
            space_id=SPACE_ID,
            worker_id=SOURCE.actor_id,
            workspace_root="/srv/source/agenthub",
            relative_path="reports/result.txt",
            direction="download",
            status="ready",
            created_by="usr-operator",
            filename="result.txt",
            size_bytes=len(untracked_content),
            sha256=hashlib.sha256(untracked_content).hexdigest(),
            temp_path=str(untracked_path),
            expires_at=utcnow() + timedelta(hours=1),
            completed_at=utcnow(),
        )
        db.add(untracked_transfer)
        db.flush()
        command = _register_command(
            repository, source_binding, link, handoff, commit_transfer
        )
        command = RegisterWorkspaceSnapshotCommand(
            **{
                **command.__dict__,
                "objects": (
                    *command.objects,
                    SnapshotObject(
                        object_id=untracked_transfer.transfer_id,
                        kind="untracked_file",
                        relative_path="reports/result.txt",
                        file_ref_id="frf-missing",
                        sha256=untracked_transfer.sha256,
                        size_bytes=untracked_transfer.size_bytes,
                    ),
                ),
            }
        )

        with pytest.raises(
            WorkspaceGraphServiceError, match="WORKSPACE_SNAPSHOT_FILE_REF_MISMATCH"
        ):
            WorkspaceGraphService(db).register_workspace_snapshot(SOURCE, command)


def test_untracked_file_ref_must_be_captured_at_the_snapshot_base(
    snapshot_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    with snapshot_session_factory() as db:
        repository, source_binding, _receiver_binding, link, handoff = _prepare_graph(db)
        commit_transfer, _content = _ready_transfer(db, tmp_path)
        content = b"old-base report"
        path = tmp_path / "old-base.txt"
        path.write_bytes(content)
        digest = hashlib.sha256(content).hexdigest()
        transfer = FileTransfer(
            transfer_id="xfr-old-base-report",
            space_id=SPACE_ID,
            worker_id=SOURCE.actor_id,
            workspace_root="/srv/source/agenthub",
            relative_path="reports/old-base.txt",
            direction="download",
            status="ready",
            created_by="usr-operator",
            filename="old-base.txt",
            size_bytes=len(content),
            sha256=digest,
            temp_path=str(path),
            expires_at=utcnow() + timedelta(hours=1),
            completed_at=utcnow(),
        )
        file_ref = FileRef(
            file_ref_id="frf-old-base",
            space_id=SPACE_ID,
            project_id=PROJECT_ID,
            repository_ref_id=repository.repository_ref_id,
            workspace_binding_id=source_binding.workspace_binding_id,
            worker_id=SOURCE.actor_id,
            relative_path="reports/old-base.txt",
            relative_path_sha256=hashlib.sha256(
                b"reports/old-base.txt"
            ).hexdigest(),
            captured_base_commit="c" * 40,
            sha256=digest,
            byte_size=len(content),
            producer_kind="worker_capture",
            producer_id=SOURCE.actor_id,
        )
        db.add_all((transfer, file_ref))
        db.flush()
        command = _register_command(
            repository, source_binding, link, handoff, commit_transfer
        )
        command = RegisterWorkspaceSnapshotCommand(
            **{
                **command.__dict__,
                "objects": (
                    *command.objects,
                    SnapshotObject(
                        object_id=transfer.transfer_id,
                        kind="untracked_file",
                        relative_path=file_ref.relative_path,
                        file_ref_id=file_ref.file_ref_id,
                        sha256=digest,
                        size_bytes=len(content),
                    ),
                ),
            }
        )

        with pytest.raises(
            WorkspaceGraphServiceError,
            match="WORKSPACE_SNAPSHOT_FILE_REF_MISMATCH",
        ):
            WorkspaceGraphService(db).register_workspace_snapshot(SOURCE, command)


def test_handoff_acceptance_requires_exact_receiver_snapshot_receipt(
    snapshot_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    with snapshot_session_factory() as db:
        repository, source_binding, receiver_binding, link, handoff = _prepare_graph(db)
        with pytest.raises(
            WorkGraphServiceError,
            match="WORK_GRAPH_WORKSPACE_SNAPSHOT_UNCONFIRMED",
        ):
            WorkGraphService(db).acknowledge_handoff(
                RECEIVER_WORK,
                AcknowledgeWorkHandoffCommand(
                    "snapshot-handoff-ack-before-snapshot",
                    handoff.handoff_id,
                    handoff.envelope_sha256,
                    "accepted",
                    "ready",
                    None,
                    None,
                ),
            )
        transfer, _content = _ready_transfer(db, tmp_path)
        snapshot = WorkspaceGraphService(db).register_workspace_snapshot(
            SOURCE,
            _register_command(repository, source_binding, link, handoff, transfer),
        )

        with pytest.raises(
            WorkGraphServiceError,
            match="WORK_GRAPH_WORKSPACE_SNAPSHOT_UNCONFIRMED",
        ):
            WorkGraphService(db).acknowledge_handoff(
                RECEIVER_WORK,
                AcknowledgeWorkHandoffCommand(
                    "snapshot-handoff-ack-before-receipt",
                    handoff.handoff_id,
                    handoff.envelope_sha256,
                    "accepted",
                    "ready",
                    None,
                    None,
                ),
            )

        observation = SnapshotObjectObservation(
            object_id=transfer.transfer_id,
            sha256=transfer.sha256,
            size_bytes=transfer.size_bytes,
            complete=True,
        )
        receipt = WorkspaceGraphService(db).acknowledge_workspace_snapshot(
            RECEIVER,
            AcknowledgeWorkspaceSnapshotCommand(
                "snapshot-receipt",
                PROJECT_ID,
                snapshot.snapshot_id,
                handoff.handoff_id,
                receiver_binding.workspace_binding_id,
                snapshot.version,
                snapshot.manifest_sha256,
                BASE_COMMIT,
                (observation,),
            ),
        )
        accepted = WorkGraphService(db).acknowledge_handoff(
            RECEIVER_WORK,
            AcknowledgeWorkHandoffCommand(
                "snapshot-handoff-ack",
                handoff.handoff_id,
                handoff.envelope_sha256,
                "accepted",
                "ready",
                None,
                None,
            ),
        )
        db.commit()

    assert receipt.decision == "accepted"
    assert receipt.manifest_sha256 == snapshot.manifest_sha256
    assert accepted.decision == "accepted"
    with snapshot_session_factory() as db:
        stored = db.scalar(
            select(WorkspaceSnapshotReceipt).where(
                WorkspaceSnapshotReceipt.workspace_snapshot_receipt_id
                == receipt.workspace_snapshot_receipt_id
            )
        )
        assert stored is not None
        assert stored.receiver_worker_id == RECEIVER.actor_id


def test_receiver_can_pull_only_the_objects_of_its_bound_handoff(
    snapshot_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    with snapshot_session_factory() as db:
        repository, source_binding, receiver_binding, link, handoff = _prepare_graph(db)
        transfer, _content = _ready_transfer(db, tmp_path)
        snapshot = WorkspaceGraphService(db).register_workspace_snapshot(
            SOURCE,
            _register_command(repository, source_binding, link, handoff, transfer),
        )

        plan = WorkspaceGraphService(db).get_workspace_snapshot_pull_objects(
            RECEIVER,
            snapshot.snapshot_id,
            receiver_binding.workspace_binding_id,
            snapshot.version,
        )
        assert plan.manifest_sha256 == snapshot.manifest_sha256
        assert json.loads(plan.canonical_manifest_json)["head_commit"] == HEAD_COMMIT
        assert [(item.transfer_id, item.sha256, item.size_bytes) for item in plan.objects] == [
            (transfer.transfer_id, transfer.sha256, transfer.size_bytes)
        ]
        with pytest.raises(WorkspaceGraphServiceError, match="WORKSPACE_WRONG_WORKER"):
            WorkspaceGraphService(db).get_workspace_snapshot_pull_objects(
                SOURCE,
                snapshot.snapshot_id,
                receiver_binding.workspace_binding_id,
                snapshot.version,
            )


def test_pending_snapshot_protects_and_refreshes_expired_transfer(
    snapshot_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    with snapshot_session_factory() as db:
        repository, source_binding, receiver_binding, link, handoff = _prepare_graph(db)
        transfer, _content = _ready_transfer(db, tmp_path)
        snapshot = WorkspaceGraphService(db).register_workspace_snapshot(
            SOURCE,
            _register_command(repository, source_binding, link, handoff, transfer),
        )
        transfer.expires_at = utcnow() - timedelta(seconds=1)
        db.flush()

        assert cleanup_expired_file_transfers(db, storage_dir=tmp_path) == 0
        assert transfer.status == "ready"
        assert Path(transfer.temp_path).is_file()

        before_pull = utcnow()
        plan = WorkspaceGraphService(
            db, transfer_ttl_seconds=120
        ).get_workspace_snapshot_pull_objects(
            RECEIVER,
            snapshot.snapshot_id,
            receiver_binding.workspace_binding_id,
            snapshot.version,
        )
        assert [item.transfer_id for item in plan.objects] == [transfer.transfer_id]
        assert transfer.expires_at > before_pull + timedelta(seconds=100)

        WorkspaceGraphService(db).acknowledge_workspace_snapshot(
            RECEIVER,
            AcknowledgeWorkspaceSnapshotCommand(
                "snapshot-retention-receipt",
                PROJECT_ID,
                snapshot.snapshot_id,
                handoff.handoff_id,
                receiver_binding.workspace_binding_id,
                snapshot.version,
                snapshot.manifest_sha256,
                BASE_COMMIT,
                (
                    SnapshotObjectObservation(
                        object_id=transfer.transfer_id,
                        sha256=transfer.sha256,
                        size_bytes=transfer.size_bytes,
                        complete=True,
                    ),
                ),
            ),
        )
        transfer.expires_at = utcnow() - timedelta(seconds=1)
        db.flush()

        assert cleanup_expired_file_transfers(db, storage_dir=tmp_path) == 0
        apply_job = db.scalar(
            select(Job).where(
                Job.kind == "workspace_snapshot_apply",
                Job.status == "queued",
            )
        )
        assert apply_job is not None
        apply_payload = json.loads(apply_job.payload_json)
        apply_payload["_snapshot_retry_attempt"] = 5
        apply_job.payload_json = json.dumps(apply_payload)
        apply_job.status = "failed"
        apply_job.completed_at = utcnow()
        db.flush()

        assert cleanup_expired_file_transfers(db, storage_dir=tmp_path) == 1
        assert transfer.status == "expired"
        assert not Path(transfer.temp_path).is_file()


def test_concurrent_snapshot_mutation_replay_converges_to_one_record(
    snapshot_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    with snapshot_session_factory() as db:
        repository, source_binding, receiver_binding, link, handoff = _prepare_graph(db)
        transfer, _content = _ready_transfer(db, tmp_path)
        command = _register_command(repository, source_binding, link, handoff, transfer)
        db.commit()

    def register_once() -> str:
        with snapshot_session_factory() as db:
            result = WorkspaceGraphService(db).register_workspace_snapshot(
                SOURCE, command
            )
            db.commit()
            return result.snapshot_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        snapshot_ids = list(pool.map(lambda _index: register_once(), range(2)))

    assert len(set(snapshot_ids)) == 1
    with snapshot_session_factory() as db:
        stored_snapshot = db.scalar(
            select(WorkspaceSnapshot).where(
                WorkspaceSnapshot.snapshot_id == snapshot_ids[0]
            )
        )
        assert stored_snapshot is not None
        manifest_sha256 = stored_snapshot.manifest_sha256
    receipt_command = AcknowledgeWorkspaceSnapshotCommand(
        "snapshot-concurrent-receipt",
        PROJECT_ID,
        snapshot_ids[0],
        handoff.handoff_id,
        receiver_binding.workspace_binding_id,
        1,
        manifest_sha256,
        BASE_COMMIT,
        (
            SnapshotObjectObservation(
                object_id=transfer.transfer_id,
                sha256=transfer.sha256,
                size_bytes=transfer.size_bytes,
                complete=True,
            ),
        ),
    )

    def acknowledge_once() -> str:
        with snapshot_session_factory() as db:
            result = WorkspaceGraphService(db).acknowledge_workspace_snapshot(
                RECEIVER, receipt_command
            )
            db.commit()
            return result.workspace_snapshot_receipt_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        receipt_ids = list(pool.map(lambda _index: acknowledge_once(), range(2)))

    assert len(set(receipt_ids)) == 1
    with snapshot_session_factory() as db:
        assert len(db.scalars(select(WorkspaceSnapshot)).all()) == 1
        assert len(db.scalars(select(WorkspaceSnapshotReceipt)).all()) == 1


def test_receiver_rejects_incompatible_base_and_wrong_worker(
    snapshot_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    with snapshot_session_factory() as db:
        repository, source_binding, receiver_binding, link, handoff = _prepare_graph(db)
        transfer, _content = _ready_transfer(db, tmp_path)
        snapshot = WorkspaceGraphService(db).register_workspace_snapshot(
            SOURCE,
            _register_command(repository, source_binding, link, handoff, transfer),
        )
        observation = SnapshotObjectObservation(
            object_id=transfer.transfer_id,
            sha256=transfer.sha256,
            size_bytes=transfer.size_bytes,
            complete=True,
        )

        with pytest.raises(WorkspaceGraphServiceError, match="WORKSPACE_WRONG_WORKER"):
            WorkspaceGraphService(db).acknowledge_workspace_snapshot(
                SOURCE,
                AcknowledgeWorkspaceSnapshotCommand(
                    "snapshot-unselected-receiver",
                    PROJECT_ID,
                    snapshot.snapshot_id,
                    handoff.handoff_id,
                    source_binding.workspace_binding_id,
                    snapshot.version,
                    snapshot.manifest_sha256,
                    BASE_COMMIT,
                    (observation,),
                ),
            )

        with pytest.raises(
            WorkspaceGraphServiceError, match="WORKSPACE_SNAPSHOT_BASE_MISMATCH"
        ):
            WorkspaceGraphService(db).acknowledge_workspace_snapshot(
                RECEIVER,
                AcknowledgeWorkspaceSnapshotCommand(
                    "snapshot-bad-base",
                    PROJECT_ID,
                    snapshot.snapshot_id,
                    handoff.handoff_id,
                    receiver_binding.workspace_binding_id,
                    snapshot.version,
                    snapshot.manifest_sha256,
                    "c" * 40,
                    (observation,),
                ),
            )
        with pytest.raises(WorkspaceGraphServiceError, match="WORKSPACE_WRONG_WORKER"):
            WorkspaceGraphService(db).acknowledge_workspace_snapshot(
                SOURCE,
                AcknowledgeWorkspaceSnapshotCommand(
                    "snapshot-wrong-receiver",
                    PROJECT_ID,
                    snapshot.snapshot_id,
                    handoff.handoff_id,
                    receiver_binding.workspace_binding_id,
                    snapshot.version,
                    snapshot.manifest_sha256,
                    BASE_COMMIT,
                    (observation,),
                ),
            )
