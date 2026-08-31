from __future__ import annotations

import hashlib

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import Base, create_db_engine, create_session_local
from app.models import FileRef, RepositoryRef, Space, WorkProject, Worker, WorkspaceBinding
from app.workspace_graph_service import (
    BindWorkspaceCommand,
    CaptureFileRefCommand,
    CreateRepositoryRefCommand,
    WorkspaceGraphActor,
    WorkspaceGraphService,
    WorkspaceGraphServiceError,
    normalize_remote_fingerprint,
)


@pytest.fixture()
def workspace_graph_session_factory(tmp_path) -> sessionmaker[Session]:
    engine = create_db_engine(
        f"sqlite+pysqlite:///{(tmp_path / 'workspace-graph.db').as_posix()}"
    )
    Base.metadata.create_all(engine)
    session_local = create_session_local(engine)
    with session_local() as db:
        db.add_all(
            [
                Space(space_id="spc-one", name="One", slug="one"),
                Space(space_id="spc-two", name="Two", slug="two"),
                WorkProject(
                    project_id="wpr-one",
                    space_id="spc-one",
                    name="One",
                    created_by="usr-one",
                ),
                WorkProject(
                    project_id="wpr-two",
                    space_id="spc-two",
                    name="Two",
                    created_by="usr-two",
                ),
                Worker(
                    id="wrk-row-one",
                    space_id="spc-one",
                    worker_id="worker-one",
                    machine_name="One",
                    os="windows",
                    token_hash="hash-one",
                    workspace_roots_json='["E:/Work"]',
                ),
                Worker(
                    id="wrk-row-two",
                    space_id="spc-two",
                    worker_id="worker-two",
                    machine_name="Two",
                    os="linux",
                    token_hash="hash-two",
                    workspace_roots_json='["/srv/work"]',
                ),
            ]
        )
        db.commit()
    try:
        yield session_local
    finally:
        engine.dispose()


def _user(space_id: str = "spc-one") -> WorkspaceGraphActor:
    return WorkspaceGraphActor(space_id=space_id, actor_class="user", actor_id="usr-one")


def _worker(space_id: str = "spc-one", worker_id: str = "worker-one") -> WorkspaceGraphActor:
    return WorkspaceGraphActor(space_id=space_id, actor_class="worker", actor_id=worker_id)


def _create_repository(session_factory: sessionmaker[Session]):
    with session_factory() as db:
        result = WorkspaceGraphService(db).create_repository_ref(
            _user(),
            CreateRepositoryRefCommand(
                mutation_id="repo-create",
                project_id="wpr-one",
                expected_version=1,
                remote_url="https://GitHub.com/AgentHub/AgentHub-OSS.git",
                base_commit="a" * 40,
            ),
        )
        db.commit()
        return result


def _bind_workspace(session_factory: sessionmaker[Session], repository_ref_id: str):
    with session_factory() as db:
        result = WorkspaceGraphService(db).bind_workspace(
            _worker(),
            BindWorkspaceCommand(
                mutation_id="workspace-bind",
                project_id="wpr-one",
                repository_ref_id=repository_ref_id,
                expected_version=1,
                worker_id="worker-one",
                workspace_root="e:\\Work\\AgentHub-OSS",
                observed_base_commit="a" * 40,
                dirty=False,
            ),
        )
        db.commit()
        return result


def test_remote_fingerprint_is_stable_without_persisting_machine_paths() -> None:
    https = normalize_remote_fingerprint(
        "https://GitHub.com/AgentHub/AgentHub-OSS.git"
    )
    scp = normalize_remote_fingerprint("git@github.com:AgentHub/AgentHub-OSS.git")

    assert https == scp
    assert len(https) == 64
    assert "github" not in https

    with pytest.raises(WorkspaceGraphServiceError, match="WORKSPACE_REMOTE_UNSUPPORTED"):
        normalize_remote_fingerprint("E:/Work/AgentHub-OSS")
    with pytest.raises(WorkspaceGraphServiceError, match="WORKSPACE_REMOTE_UNSUPPORTED"):
        normalize_remote_fingerprint("https://secret@github.com/AgentHub/AgentHub-OSS.git")


def test_repository_ref_is_project_scoped_versioned_and_exactly_replayable(
    workspace_graph_session_factory: sessionmaker[Session],
) -> None:
    command = CreateRepositoryRefCommand(
        mutation_id="repo-versioned",
        project_id="wpr-one",
        expected_version=1,
        remote_url="https://github.com/AgentHub/AgentHub-OSS.git",
        base_commit="A" * 40,
    )
    with workspace_graph_session_factory() as db:
        service = WorkspaceGraphService(db)
        first = service.create_repository_ref(_user(), command)
        replay = service.create_repository_ref(_user(), command)
        db.commit()

    assert first == replay
    assert first.base_commit == "a" * 40
    assert first.project_graph_version == 2

    with workspace_graph_session_factory() as db:
        stored = db.scalar(
            select(RepositoryRef).where(
                RepositoryRef.repository_ref_id == first.repository_ref_id
            )
        )
        project = db.get(WorkProject, "wpr-one")
    assert stored is not None and stored.remote_fingerprint == first.remote_fingerprint
    assert project is not None and project.graph_version == 2

    with workspace_graph_session_factory() as db:
        with pytest.raises(WorkspaceGraphServiceError, match="WORKSPACE_VERSION_CONFLICT"):
            WorkspaceGraphService(db).create_repository_ref(
                _user(),
                CreateRepositoryRefCommand(
                    mutation_id="repo-stale",
                    project_id="wpr-one",
                    expected_version=1,
                    remote_url="https://github.com/AgentHub/other.git",
                    base_commit="b" * 40,
                ),
            )


def test_repository_natural_identity_is_idempotent_across_mutation_ids(
    workspace_graph_session_factory: sessionmaker[Session],
) -> None:
    first = _create_repository(workspace_graph_session_factory)
    with workspace_graph_session_factory() as db:
        second = WorkspaceGraphService(db).create_repository_ref(
            _user(),
            CreateRepositoryRefCommand(
                mutation_id="repo-create-same-identity",
                project_id="wpr-one",
                expected_version=2,
                remote_url="git@github.com:AgentHub/AgentHub-OSS.git",
                base_commit="a" * 40,
            ),
        )
        db.commit()

    assert second.repository_ref_id == first.repository_ref_id
    assert second.project_graph_version == 2


@pytest.mark.parametrize(
    ("workspace_root", "observed_base_commit", "dirty", "error"),
    [
        ("D:/Outside/AgentHub", "a" * 40, False, "WORKSPACE_ROOT_UNREGISTERED"),
        ("E:/Work/AgentHub-OSS", "b" * 40, False, "WORKSPACE_BASE_MISMATCH"),
        ("E:/Work/AgentHub-OSS", "a" * 40, True, "WORKSPACE_DIRTY_CONFLICT"),
    ],
)
def test_workspace_binding_fails_closed_for_unsafe_worker_state(
    workspace_graph_session_factory: sessionmaker[Session],
    workspace_root: str,
    observed_base_commit: str,
    dirty: bool,
    error: str,
) -> None:
    repository = _create_repository(workspace_graph_session_factory)
    with workspace_graph_session_factory() as db:
        with pytest.raises(WorkspaceGraphServiceError, match=error):
            WorkspaceGraphService(db).bind_workspace(
                _worker(),
                BindWorkspaceCommand(
                    mutation_id=f"bind-{error}",
                    project_id="wpr-one",
                    repository_ref_id=repository.repository_ref_id,
                    expected_version=1,
                    worker_id="worker-one",
                    workspace_root=workspace_root,
                    observed_base_commit=observed_base_commit,
                    dirty=dirty,
                ),
            )


def test_workspace_binding_rejects_wrong_worker_and_cross_space_reference(
    workspace_graph_session_factory: sessionmaker[Session],
) -> None:
    repository = _create_repository(workspace_graph_session_factory)
    command = BindWorkspaceCommand(
        mutation_id="bind-wrong-worker",
        project_id="wpr-one",
        repository_ref_id=repository.repository_ref_id,
        expected_version=1,
        worker_id="worker-one",
        workspace_root="E:/Work/AgentHub-OSS",
        observed_base_commit="a" * 40,
        dirty=False,
    )
    with workspace_graph_session_factory() as db:
        with pytest.raises(WorkspaceGraphServiceError, match="WORKSPACE_WRONG_WORKER"):
            WorkspaceGraphService(db).bind_workspace(
                _worker(worker_id="another-worker"), command
            )
    with workspace_graph_session_factory() as db:
        with pytest.raises(WorkspaceGraphServiceError, match="WORKSPACE_NOT_FOUND"):
            WorkspaceGraphService(db).bind_workspace(
                _worker("spc-two", "worker-two"),
                BindWorkspaceCommand(
                    **{
                        **command.__dict__,
                        "mutation_id": "bind-cross-space",
                        "worker_id": "worker-two",
                        "workspace_root": "/srv/work/AgentHub-OSS",
                    }
                ),
            )


def test_windows_workspace_binding_identity_is_case_insensitive(
    workspace_graph_session_factory: sessionmaker[Session],
) -> None:
    repository = _create_repository(workspace_graph_session_factory)
    first = _bind_workspace(
        workspace_graph_session_factory, repository.repository_ref_id
    )
    with workspace_graph_session_factory() as db:
        second = WorkspaceGraphService(db).bind_workspace(
            _worker(),
            BindWorkspaceCommand(
                mutation_id="workspace-bind-case-replay",
                project_id="wpr-one",
                repository_ref_id=repository.repository_ref_id,
                expected_version=1,
                worker_id="worker-one",
                workspace_root="E:/WORK/agenthub-oss",
                observed_base_commit="a" * 40,
                dirty=False,
            ),
        )
        db.commit()

    assert second.workspace_binding_id == first.workspace_binding_id

def test_file_ref_is_immutable_normalized_and_bound_to_worker_observation(
    workspace_graph_session_factory: sessionmaker[Session],
) -> None:
    repository = _create_repository(workspace_graph_session_factory)
    binding = _bind_workspace(
        workspace_graph_session_factory, repository.repository_ref_id
    )
    digest = hashlib.sha256(b"verified content").hexdigest()
    command = CaptureFileRefCommand(
        mutation_id="file-capture",
        project_id="wpr-one",
        repository_ref_id=repository.repository_ref_id,
        workspace_binding_id=binding.workspace_binding_id,
        expected_version=1,
        worker_id="worker-one",
        relative_path="reports\\result.txt",
        captured_base_commit="a" * 40,
        expected_sha256=digest,
        observed_sha256=digest,
        byte_size=len(b"verified content"),
        producer_kind="worker_capture",
        producer_id="worker-one",
    )
    with workspace_graph_session_factory() as db:
        service = WorkspaceGraphService(db)
        first = service.capture_file_ref(_worker(), command)
        replay = service.capture_file_ref(_worker(), command)
        db.commit()

    assert first == replay
    assert first.relative_path == "reports/result.txt"

    with workspace_graph_session_factory() as db:
        stored = db.get(FileRef, first.file_ref_id)
        assert stored is not None
        stored.relative_path = "tampered.txt"
        with pytest.raises(WorkspaceGraphServiceError, match="WORKSPACE_IMMUTABLE_RECORD"):
            db.flush()


@pytest.mark.parametrize(
    ("relative_path", "expected_sha256", "observed_sha256", "worker_id", "error"),
    [
        ("../secret.env", "c" * 64, "c" * 64, "worker-one", "WORKSPACE_PATH_INVALID"),
        ("/absolute.txt", "c" * 64, "c" * 64, "worker-one", "WORKSPACE_PATH_INVALID"),
        ("src/main.py", "c" * 64, "d" * 64, "worker-one", "WORKSPACE_STALE_DIGEST"),
        ("src/main.py", "c" * 64, "c" * 64, "worker-two", "WORKSPACE_WRONG_WORKER"),
    ],
)
def test_file_ref_capture_rejects_unsafe_identity_or_stale_content(
    workspace_graph_session_factory: sessionmaker[Session],
    relative_path: str,
    expected_sha256: str,
    observed_sha256: str,
    worker_id: str,
    error: str,
) -> None:
    repository = _create_repository(workspace_graph_session_factory)
    binding = _bind_workspace(
        workspace_graph_session_factory, repository.repository_ref_id
    )
    with workspace_graph_session_factory() as db:
        with pytest.raises(WorkspaceGraphServiceError, match=error):
            WorkspaceGraphService(db).capture_file_ref(
                _worker(worker_id=worker_id),
                CaptureFileRefCommand(
                    mutation_id=f"capture-{error}",
                    project_id="wpr-one",
                    repository_ref_id=repository.repository_ref_id,
                    workspace_binding_id=binding.workspace_binding_id,
                    expected_version=1,
                    worker_id=worker_id,
                    relative_path=relative_path,
                    captured_base_commit="a" * 40,
                    expected_sha256=expected_sha256,
                    observed_sha256=observed_sha256,
                    byte_size=1,
                    producer_kind="worker_capture",
                    producer_id=worker_id,
                ),
            )


def test_cross_space_file_ref_capture_is_indistinguishable_from_missing(
    workspace_graph_session_factory: sessionmaker[Session],
) -> None:
    repository = _create_repository(workspace_graph_session_factory)
    binding = _bind_workspace(
        workspace_graph_session_factory, repository.repository_ref_id
    )
    with workspace_graph_session_factory() as db:
        with pytest.raises(WorkspaceGraphServiceError, match="WORKSPACE_NOT_FOUND"):
            WorkspaceGraphService(db).capture_file_ref(
                _worker("spc-two", "worker-two"),
                CaptureFileRefCommand(
                    mutation_id="capture-cross-space",
                    project_id="wpr-one",
                    repository_ref_id=repository.repository_ref_id,
                    workspace_binding_id=binding.workspace_binding_id,
                    expected_version=1,
                    worker_id="worker-two",
                    relative_path="README.md",
                    captured_base_commit="a" * 40,
                    expected_sha256="e" * 64,
                    observed_sha256="e" * 64,
                    byte_size=1,
                    producer_kind="worker_capture",
                    producer_id="worker-two",
                ),
            )


def test_worker_capture_cannot_claim_another_producer(
    workspace_graph_session_factory: sessionmaker[Session],
) -> None:
    repository = _create_repository(workspace_graph_session_factory)
    binding = _bind_workspace(
        workspace_graph_session_factory, repository.repository_ref_id
    )
    with workspace_graph_session_factory() as db:
        with pytest.raises(
            WorkspaceGraphServiceError, match="WORKSPACE_PRODUCER_MISMATCH"
        ):
            WorkspaceGraphService(db).capture_file_ref(
                _worker(),
                CaptureFileRefCommand(
                    mutation_id="capture-false-producer",
                    project_id="wpr-one",
                    repository_ref_id=repository.repository_ref_id,
                    workspace_binding_id=binding.workspace_binding_id,
                    expected_version=1,
                    worker_id="worker-one",
                    relative_path="README.md",
                    captured_base_commit="a" * 40,
                    expected_sha256="e" * 64,
                    observed_sha256="e" * 64,
                    byte_size=1,
                    producer_kind="worker_capture",
                    producer_id="another-worker",
                ),
            )


def test_repository_and_file_ref_rows_are_immutable(
    workspace_graph_session_factory: sessionmaker[Session],
) -> None:
    repository = _create_repository(workspace_graph_session_factory)
    with workspace_graph_session_factory() as db:
        stored = db.get(RepositoryRef, repository.repository_ref_id)
        assert stored is not None
        stored.base_commit = "f" * 40
        with pytest.raises(WorkspaceGraphServiceError, match="WORKSPACE_IMMUTABLE_RECORD"):
            db.flush()


def test_binding_row_uses_local_path_only_as_worker_mapping(
    workspace_graph_session_factory: sessionmaker[Session],
) -> None:
    repository = _create_repository(workspace_graph_session_factory)
    binding = _bind_workspace(
        workspace_graph_session_factory, repository.repository_ref_id
    )
    with workspace_graph_session_factory() as db:
        stored = db.get(WorkspaceBinding, binding.workspace_binding_id)
    assert stored is not None
    assert stored.workspace_root == "E:/Work/AgentHub-OSS"
    assert stored.repository_ref_id == repository.repository_ref_id
    assert stored.remote_fingerprint == repository.remote_fingerprint
