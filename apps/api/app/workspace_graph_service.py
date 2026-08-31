from __future__ import annotations

import hashlib
import json
import ntpath
import posixpath
import re
from dataclasses import asdict, dataclass
from urllib.parse import urlsplit

from sqlalchemy import event, select, update
from sqlalchemy.orm import Session

from app.core.work_graph import WorkGraphContractError, canonical_sha256
from app.models import (
    FileRef,
    RepositoryRef,
    WorkMutationReceipt,
    WorkProject,
    Worker,
    WorkspaceBinding,
    new_id,
    utcnow,
)


_COMMIT_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SCP_REMOTE_RE = re.compile(r"^(?:[^@/:]+@)?(?P<host>[^/:]+):(?P<path>[^\\].+)$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[/\\]")


class WorkspaceGraphServiceError(ValueError):
    """A stable, non-disclosing Workspace Graph domain failure."""


def _reject_immutable(_mapper, _connection, _target) -> None:
    raise WorkspaceGraphServiceError("WORKSPACE_IMMUTABLE_RECORD")


event.listen(RepositoryRef, "before_update", _reject_immutable, propagate=True)
event.listen(FileRef, "before_update", _reject_immutable, propagate=True)


def _bounded(value: object, maximum_bytes: int, *, allow_empty: bool = False) -> bool:
    if not isinstance(value, str) or (not allow_empty and not value):
        return False
    try:
        return len(value.encode("utf-8")) <= maximum_bytes
    except UnicodeEncodeError:
        return False


def _normalize_commit(value: str) -> str:
    normalized = value.strip().lower()
    if not _COMMIT_RE.fullmatch(normalized):
        raise WorkspaceGraphServiceError("WORKSPACE_COMMIT_INVALID")
    return normalized


def _canonical_remote(remote_url: str) -> str:
    candidate = remote_url.strip()
    if not _bounded(candidate, 2048):
        raise WorkspaceGraphServiceError("WORKSPACE_REMOTE_UNSUPPORTED")
    if _WINDOWS_DRIVE_RE.match(candidate) or candidate.startswith(('/', '\\', '.')):
        raise WorkspaceGraphServiceError("WORKSPACE_REMOTE_UNSUPPORTED")

    scp_match = _SCP_REMOTE_RE.fullmatch(candidate)
    if scp_match and "://" not in candidate:
        host = scp_match.group("host").lower()
        path = scp_match.group("path")
        port = None
    else:
        parsed = urlsplit(candidate)
        if parsed.scheme.lower() not in {"https", "ssh", "git"}:
            raise WorkspaceGraphServiceError("WORKSPACE_REMOTE_UNSUPPORTED")
        if (
            parsed.query
            or parsed.fragment
            or not parsed.hostname
            or parsed.password is not None
            or (parsed.scheme.lower() == "https" and parsed.username is not None)
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_REMOTE_UNSUPPORTED")
        host = parsed.hostname.lower()
        path = parsed.path
        try:
            port = parsed.port
        except ValueError as exc:
            raise WorkspaceGraphServiceError("WORKSPACE_REMOTE_UNSUPPORTED") from exc
        if (parsed.scheme.lower(), port) in {("https", 443), ("ssh", 22), ("git", 9418)}:
            port = None

    normalized_path = posixpath.normpath(path.replace("\\", "/")).strip("/")
    if normalized_path in {"", ".", ".."} or normalized_path.startswith("../"):
        raise WorkspaceGraphServiceError("WORKSPACE_REMOTE_UNSUPPORTED")
    if normalized_path.endswith(".git"):
        normalized_path = normalized_path[:-4]
    if not normalized_path:
        raise WorkspaceGraphServiceError("WORKSPACE_REMOTE_UNSUPPORTED")
    authority = host if port is None else f"{host}:{port}"
    return f"git://{authority}/{normalized_path}"


def normalize_remote_fingerprint(remote_url: str) -> str:
    """Return the opaque cross-Worker identity for a network Git remote."""

    return hashlib.sha256(_canonical_remote(remote_url).encode("utf-8")).hexdigest()


def normalize_relative_path(relative_path: str) -> str:
    if not _bounded(relative_path, 4096) or "\x00" in relative_path:
        raise WorkspaceGraphServiceError("WORKSPACE_PATH_INVALID")
    candidate = relative_path.replace("\\", "/")
    if candidate.startswith("/") or _WINDOWS_DRIVE_RE.match(candidate):
        raise WorkspaceGraphServiceError("WORKSPACE_PATH_INVALID")
    parts = candidate.split("/")
    if any(part == ".." for part in parts):
        raise WorkspaceGraphServiceError("WORKSPACE_PATH_INVALID")
    normalized = posixpath.normpath(candidate)
    if normalized in {"", ".", ".."} or normalized.startswith("../"):
        raise WorkspaceGraphServiceError("WORKSPACE_PATH_INVALID")
    return normalized


def _normalize_workspace_root(value: str, *, worker_os: str) -> str:
    if not _bounded(value, 4096) or "\x00" in value:
        raise WorkspaceGraphServiceError("WORKSPACE_ROOT_INVALID")
    if worker_os.lower().startswith("win"):
        candidate = ntpath.normpath(value.replace("/", "\\"))
        drive, _tail = ntpath.splitdrive(candidate)
        if not drive or not ntpath.isabs(candidate):
            raise WorkspaceGraphServiceError("WORKSPACE_ROOT_INVALID")
        candidate = drive.upper() + candidate[len(drive):]
        return candidate.replace("\\", "/")
    candidate = posixpath.normpath(value.replace("\\", "/"))
    if not candidate.startswith("/"):
        raise WorkspaceGraphServiceError("WORKSPACE_ROOT_INVALID")
    return candidate


def _root_contains(registered: str, requested: str, *, worker_os: str) -> bool:
    if worker_os.lower().startswith("win"):
        left = registered.casefold().rstrip("/")
        right = requested.casefold().rstrip("/")
    else:
        left = registered.rstrip("/")
        right = requested.rstrip("/")
    return right == left or right.startswith(left + "/")


@dataclass(frozen=True)
class WorkspaceGraphActor:
    space_id: str
    actor_class: str
    actor_id: str

    def __post_init__(self) -> None:
        if (
            not _bounded(self.space_id, 64)
            or self.actor_class not in {"user", "worker", "server"}
            or not _bounded(self.actor_id, 160)
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_ACTOR_INVALID")


@dataclass(frozen=True)
class CreateRepositoryRefCommand:
    mutation_id: str
    project_id: str
    expected_version: int
    remote_url: str
    base_commit: str

    def __post_init__(self) -> None:
        if (
            not _bounded(self.mutation_id, 128)
            or not _bounded(self.project_id, 64)
            or type(self.expected_version) is not int
            or self.expected_version < 1
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_INVALID_COMMAND")

    def canonical_request(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class BindWorkspaceCommand:
    mutation_id: str
    project_id: str
    repository_ref_id: str
    expected_version: int
    worker_id: str
    workspace_root: str
    observed_base_commit: str
    dirty: bool

    def __post_init__(self) -> None:
        if (
            not _bounded(self.mutation_id, 128)
            or not _bounded(self.project_id, 64)
            or not _bounded(self.repository_ref_id, 64)
            or not _bounded(self.worker_id, 160)
            or type(self.expected_version) is not int
            or self.expected_version < 1
            or type(self.dirty) is not bool
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_INVALID_COMMAND")

    def canonical_request(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class CaptureFileRefCommand:
    mutation_id: str
    project_id: str
    repository_ref_id: str
    workspace_binding_id: str
    expected_version: int
    worker_id: str
    relative_path: str
    captured_base_commit: str
    expected_sha256: str
    observed_sha256: str
    byte_size: int
    producer_kind: str
    producer_id: str

    def __post_init__(self) -> None:
        if (
            not _bounded(self.mutation_id, 128)
            or not _bounded(self.project_id, 64)
            or not _bounded(self.repository_ref_id, 64)
            or not _bounded(self.workspace_binding_id, 64)
            or not _bounded(self.worker_id, 160)
            or not _bounded(self.producer_id, 160)
            or self.producer_kind not in {"worker_capture", "attempt", "transfer"}
            or type(self.expected_version) is not int
            or self.expected_version < 1
            or type(self.byte_size) is not int
            or self.byte_size < 0
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_INVALID_COMMAND")

    def canonical_request(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class RepositoryRefResult:
    repository_ref_id: str
    project_id: str
    remote_fingerprint: str
    base_commit: str
    version: int
    project_graph_version: int


@dataclass(frozen=True)
class WorkspaceBindingResult:
    workspace_binding_id: str
    project_id: str
    repository_ref_id: str
    worker_id: str
    remote_fingerprint: str
    observed_base_commit: str
    state: str
    version: int


@dataclass(frozen=True)
class FileRefResult:
    file_ref_id: str
    project_id: str
    repository_ref_id: str
    workspace_binding_id: str
    worker_id: str
    relative_path: str
    captured_base_commit: str
    sha256: str
    byte_size: int
    producer_kind: str
    producer_id: str
    version: int


class WorkspaceGraphService:
    def __init__(self, db: Session, *, max_receipt_bytes: int = 64 * 1024) -> None:
        self.db = db
        self.max_receipt_bytes = max_receipt_bytes

    def create_repository_ref(
        self, actor: WorkspaceGraphActor, command: CreateRepositoryRefCommand
    ) -> RepositoryRefResult:
        request_sha256 = self._request_sha256(command.canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay, actor, "create_repository_ref", request_sha256
            )
            return self._repository_result(actor.space_id, replay.target_id)

        project = self.db.scalar(
            select(WorkProject).where(
                WorkProject.space_id == actor.space_id,
                WorkProject.project_id == command.project_id,
            )
        )
        if project is None:
            raise WorkspaceGraphServiceError("WORKSPACE_NOT_FOUND")
        if project.archived_at is not None:
            raise WorkspaceGraphServiceError("WORKSPACE_PROJECT_ARCHIVED")
        if project.graph_version != command.expected_version:
            raise WorkspaceGraphServiceError("WORKSPACE_VERSION_CONFLICT")

        fingerprint = normalize_remote_fingerprint(command.remote_url)
        base_commit = _normalize_commit(command.base_commit)
        existing = self.db.scalar(
            select(RepositoryRef).where(
                RepositoryRef.space_id == actor.space_id,
                RepositoryRef.project_id == project.project_id,
                RepositoryRef.remote_fingerprint == fingerprint,
                RepositoryRef.base_commit == base_commit,
            )
        )
        if existing is not None:
            result = self._repository_result(
                actor.space_id,
                existing.repository_ref_id,
                project_graph_version=project.graph_version,
            )
            self._store_receipt(
                actor,
                command.mutation_id,
                "create_repository_ref",
                request_sha256,
                existing.repository_ref_id,
                existing.version,
            )
            return result
        updated = self.db.execute(
            update(WorkProject)
            .where(
                WorkProject.space_id == actor.space_id,
                WorkProject.project_id == project.project_id,
                WorkProject.graph_version == command.expected_version,
                WorkProject.archived_at.is_(None),
            )
            .values(
                graph_version=command.expected_version + 1,
                updated_at=utcnow(),
            )
            .execution_options(synchronize_session=False)
        )
        if updated.rowcount != 1:
            raise WorkspaceGraphServiceError("WORKSPACE_VERSION_CONFLICT")
        repository = RepositoryRef(
            repository_ref_id=new_id("rrf"),
            space_id=actor.space_id,
            project_id=project.project_id,
            remote_fingerprint=fingerprint,
            base_commit=base_commit,
            version=1,
            created_by_actor_class=actor.actor_class,
            created_by_actor_id=actor.actor_id,
        )
        self.db.add(repository)
        self.db.flush()
        result = self._repository_result(
            actor.space_id, repository.repository_ref_id,
            project_graph_version=command.expected_version + 1,
        )
        self._store_receipt(
            actor,
            command.mutation_id,
            "create_repository_ref",
            request_sha256,
            repository.repository_ref_id,
            command.expected_version + 1,
        )
        return result

    def bind_workspace(
        self, actor: WorkspaceGraphActor, command: BindWorkspaceCommand
    ) -> WorkspaceBindingResult:
        request_sha256 = self._request_sha256(command.canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(replay, actor, "bind_workspace", request_sha256)
            return self._binding_result(actor.space_id, replay.target_id)
        self._require_worker_actor(actor, command.worker_id)

        repository = self.db.scalar(
            select(RepositoryRef).where(
                RepositoryRef.space_id == actor.space_id,
                RepositoryRef.project_id == command.project_id,
                RepositoryRef.repository_ref_id == command.repository_ref_id,
            )
        )
        if repository is None:
            raise WorkspaceGraphServiceError("WORKSPACE_NOT_FOUND")
        if repository.version != command.expected_version:
            raise WorkspaceGraphServiceError("WORKSPACE_VERSION_CONFLICT")
        worker = self._require_worker(actor.space_id, command.worker_id)
        root = _normalize_workspace_root(command.workspace_root, worker_os=worker.os)
        try:
            registered_values = json.loads(worker.workspace_roots_json)
        except (TypeError, ValueError):
            registered_values = []
        registered_roots = [
            _normalize_workspace_root(value, worker_os=worker.os)
            for value in registered_values
            if isinstance(value, str)
        ]
        if not any(
            _root_contains(value, root, worker_os=worker.os)
            for value in registered_roots
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_ROOT_UNREGISTERED")
        observed_base_commit = _normalize_commit(command.observed_base_commit)
        if observed_base_commit != repository.base_commit:
            raise WorkspaceGraphServiceError("WORKSPACE_BASE_MISMATCH")
        if command.dirty:
            raise WorkspaceGraphServiceError("WORKSPACE_DIRTY_CONFLICT")

        root_identity = root.casefold() if worker.os.lower().startswith("win") else root
        root_key = hashlib.sha256(root_identity.encode("utf-8")).hexdigest()
        existing = self.db.scalar(
            select(WorkspaceBinding).where(
                WorkspaceBinding.space_id == actor.space_id,
                WorkspaceBinding.worker_id == worker.worker_id,
                WorkspaceBinding.workspace_root_key == root_key,
            )
        )
        if existing is not None:
            if (
                existing.project_id != repository.project_id
                or existing.repository_ref_id != repository.repository_ref_id
                or existing.observed_base_commit != observed_base_commit
                or existing.state != "active"
            ):
                raise WorkspaceGraphServiceError("WORKSPACE_ROOT_CONFLICT")
            result = self._binding_result(actor.space_id, existing.workspace_binding_id)
            self._store_receipt(
                actor,
                command.mutation_id,
                "bind_workspace",
                request_sha256,
                existing.workspace_binding_id,
                existing.version,
            )
            return result
        binding = WorkspaceBinding(
            workspace_binding_id=new_id("wbd"),
            space_id=actor.space_id,
            project_id=repository.project_id,
            repository_ref_id=repository.repository_ref_id,
            worker_id=worker.worker_id,
            workspace_root=root,
            workspace_root_key=root_key,
            remote_fingerprint=repository.remote_fingerprint,
            observed_base_commit=observed_base_commit,
            state="active",
            version=1,
            created_by_actor_class=actor.actor_class,
            created_by_actor_id=actor.actor_id,
        )
        self.db.add(binding)
        self.db.flush()
        result = self._binding_result(actor.space_id, binding.workspace_binding_id)
        self._store_receipt(
            actor,
            command.mutation_id,
            "bind_workspace",
            request_sha256,
            binding.workspace_binding_id,
            binding.version,
        )
        return result

    def capture_file_ref(
        self, actor: WorkspaceGraphActor, command: CaptureFileRefCommand
    ) -> FileRefResult:
        request_sha256 = self._request_sha256(command.canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(replay, actor, "capture_file_ref", request_sha256)
            return self._file_result(actor.space_id, replay.target_id)
        self._require_worker_actor(actor, command.worker_id)

        binding = self.db.scalar(
            select(WorkspaceBinding).where(
                WorkspaceBinding.space_id == actor.space_id,
                WorkspaceBinding.project_id == command.project_id,
                WorkspaceBinding.repository_ref_id == command.repository_ref_id,
                WorkspaceBinding.workspace_binding_id == command.workspace_binding_id,
            )
        )
        if binding is None:
            raise WorkspaceGraphServiceError("WORKSPACE_NOT_FOUND")
        if binding.worker_id != command.worker_id:
            raise WorkspaceGraphServiceError("WORKSPACE_WRONG_WORKER")
        if binding.state != "active":
            raise WorkspaceGraphServiceError("WORKSPACE_BINDING_INACTIVE")
        if binding.version != command.expected_version:
            raise WorkspaceGraphServiceError("WORKSPACE_VERSION_CONFLICT")
        if (
            command.producer_kind == "worker_capture"
            and command.producer_id != actor.actor_id
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_PRODUCER_MISMATCH")
        relative_path = normalize_relative_path(command.relative_path)
        captured_base_commit = _normalize_commit(command.captured_base_commit)
        if captured_base_commit != binding.observed_base_commit:
            raise WorkspaceGraphServiceError("WORKSPACE_BASE_MISMATCH")
        if not _SHA256_RE.fullmatch(command.expected_sha256) or not _SHA256_RE.fullmatch(
            command.observed_sha256
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_DIGEST_INVALID")
        if command.expected_sha256 != command.observed_sha256:
            raise WorkspaceGraphServiceError("WORKSPACE_STALE_DIGEST")

        file_ref = FileRef(
            file_ref_id=new_id("frf"),
            space_id=actor.space_id,
            project_id=binding.project_id,
            repository_ref_id=binding.repository_ref_id,
            workspace_binding_id=binding.workspace_binding_id,
            worker_id=binding.worker_id,
            relative_path=relative_path,
            relative_path_sha256=hashlib.sha256(
                relative_path.encode("utf-8")
            ).hexdigest(),
            captured_base_commit=captured_base_commit,
            sha256=command.observed_sha256,
            byte_size=command.byte_size,
            producer_kind=command.producer_kind,
            producer_id=command.producer_id,
            version=1,
        )
        self.db.add(file_ref)
        self.db.flush()
        result = self._file_result(actor.space_id, file_ref.file_ref_id)
        self._store_receipt(
            actor,
            command.mutation_id,
            "capture_file_ref",
            request_sha256,
            file_ref.file_ref_id,
            file_ref.version,
        )
        return result

    @staticmethod
    def _require_worker_actor(actor: WorkspaceGraphActor, worker_id: str) -> None:
        if actor.actor_class != "worker" or actor.actor_id != worker_id:
            raise WorkspaceGraphServiceError("WORKSPACE_WRONG_WORKER")

    def _require_worker(self, space_id: str, worker_id: str) -> Worker:
        worker = self.db.scalar(
            select(Worker).where(
                Worker.space_id == space_id,
                Worker.worker_id == worker_id,
            )
        )
        if worker is None:
            raise WorkspaceGraphServiceError("WORKSPACE_WRONG_WORKER")
        return worker

    def _repository_result(
        self,
        space_id: str,
        repository_ref_id: str,
        *,
        project_graph_version: int | None = None,
    ) -> RepositoryRefResult:
        row = self.db.scalar(
            select(RepositoryRef).where(
                RepositoryRef.space_id == space_id,
                RepositoryRef.repository_ref_id == repository_ref_id,
            )
        )
        if row is None:
            raise WorkspaceGraphServiceError("WORKSPACE_REPLAY_TARGET_MISSING")
        if project_graph_version is None:
            project = self.db.scalar(
                select(WorkProject).where(
                    WorkProject.space_id == space_id,
                    WorkProject.project_id == row.project_id,
                )
            )
            if project is None:
                raise WorkspaceGraphServiceError("WORKSPACE_REPLAY_TARGET_MISSING")
            project_graph_version = project.graph_version
        return RepositoryRefResult(
            row.repository_ref_id,
            row.project_id,
            row.remote_fingerprint,
            row.base_commit,
            row.version,
            project_graph_version,
        )

    def _binding_result(
        self, space_id: str, workspace_binding_id: str
    ) -> WorkspaceBindingResult:
        row = self.db.scalar(
            select(WorkspaceBinding).where(
                WorkspaceBinding.space_id == space_id,
                WorkspaceBinding.workspace_binding_id == workspace_binding_id,
            )
        )
        if row is None:
            raise WorkspaceGraphServiceError("WORKSPACE_REPLAY_TARGET_MISSING")
        return WorkspaceBindingResult(
            row.workspace_binding_id,
            row.project_id,
            row.repository_ref_id,
            row.worker_id,
            row.remote_fingerprint,
            row.observed_base_commit,
            row.state,
            row.version,
        )

    def _file_result(self, space_id: str, file_ref_id: str) -> FileRefResult:
        row = self.db.scalar(
            select(FileRef).where(
                FileRef.space_id == space_id,
                FileRef.file_ref_id == file_ref_id,
            )
        )
        if row is None:
            raise WorkspaceGraphServiceError("WORKSPACE_REPLAY_TARGET_MISSING")
        return FileRefResult(
            row.file_ref_id,
            row.project_id,
            row.repository_ref_id,
            row.workspace_binding_id,
            row.worker_id,
            row.relative_path,
            row.captured_base_commit,
            row.sha256,
            row.byte_size,
            row.producer_kind,
            row.producer_id,
            row.version,
        )

    def _load_receipt(
        self, actor: WorkspaceGraphActor, mutation_id: str
    ) -> WorkMutationReceipt | None:
        return self.db.scalar(
            select(WorkMutationReceipt).where(
                WorkMutationReceipt.space_id == actor.space_id,
                WorkMutationReceipt.mutation_id == mutation_id,
            )
        )

    @staticmethod
    def _request_sha256(request: dict[str, object]) -> str:
        try:
            return canonical_sha256(request)
        except WorkGraphContractError as exc:
            raise WorkspaceGraphServiceError("WORKSPACE_INVALID_COMMAND") from exc

    @staticmethod
    def _require_exact_replay(
        receipt: WorkMutationReceipt,
        actor: WorkspaceGraphActor,
        operation: str,
        request_sha256: str,
    ) -> None:
        if (
            receipt.actor_class != actor.actor_class
            or receipt.actor_id != actor.actor_id
            or receipt.operation != operation
            or receipt.request_sha256 != request_sha256
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_MUTATION_ID_REUSED")

    def _store_receipt(
        self,
        actor: WorkspaceGraphActor,
        mutation_id: str,
        operation: str,
        request_sha256: str,
        target_id: str,
        target_version: int,
    ) -> None:
        response_json = json.dumps(
            {"schema": "workspace-graph.mutation.v1", "target_id": target_id},
            separators=(",", ":"),
            sort_keys=True,
        )
        response_bytes = len(response_json.encode("utf-8"))
        if response_bytes > self.max_receipt_bytes:
            raise WorkspaceGraphServiceError("WORKSPACE_RECEIPT_TOO_LARGE")
        self.db.add(
            WorkMutationReceipt(
                receipt_id=new_id("wmr"),
                space_id=actor.space_id,
                mutation_id=mutation_id,
                actor_class=actor.actor_class,
                actor_id=actor.actor_id,
                operation=operation,
                request_sha256=request_sha256,
                response_json=response_json,
                response_bytes=response_bytes,
                http_status=200,
                target_type=operation.removeprefix("create_").removeprefix("capture_"),
                target_id=target_id,
                target_version=target_version,
            )
        )
        self.db.flush()


__all__ = [
    "BindWorkspaceCommand",
    "CaptureFileRefCommand",
    "CreateRepositoryRefCommand",
    "FileRefResult",
    "RepositoryRefResult",
    "WorkspaceBindingResult",
    "WorkspaceGraphActor",
    "WorkspaceGraphService",
    "WorkspaceGraphServiceError",
    "normalize_relative_path",
    "normalize_remote_fingerprint",
]
