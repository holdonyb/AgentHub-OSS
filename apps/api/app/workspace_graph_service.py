from __future__ import annotations

import hashlib
import json
import ntpath
import posixpath
import re
from dataclasses import asdict, dataclass
from datetime import timedelta
from pathlib import Path

from agenthub_protocol.workspace_snapshot import (
    SnapshotObject,
    SnapshotObjectObservation,
    WorkspaceSnapshotEnvelope,
    WorkspaceSnapshotError,
    build_workspace_snapshot_manifest,
    normalize_git_remote_fingerprint,
    parse_workspace_snapshot_manifest,
    verify_workspace_snapshot,
)
from sqlalchemy import event, select, update
from sqlalchemy.orm import Session

from app.core.job_blobs import set_job_bodies
from app.core.work_graph import WorkGraphContractError, canonical_sha256
from app.models import (
    FileRef,
    FileTransfer,
    Job,
    RepositoryRef,
    WorkExecutionLink,
    WorkHandoff,
    WorkMutationReceipt,
    WorkProject,
    WorkRun,
    Worker,
    WorkspaceBinding,
    WorkspaceSnapshot,
    WorkspaceSnapshotReceipt,
    new_id,
    utcnow,
)


_COMMIT_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[/\\]")
_CAPTURE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class WorkspaceGraphServiceError(ValueError):
    """A stable, non-disclosing Workspace Graph domain failure."""


def _reject_immutable(_mapper, _connection, _target) -> None:
    raise WorkspaceGraphServiceError("WORKSPACE_IMMUTABLE_RECORD")


event.listen(RepositoryRef, "before_update", _reject_immutable, propagate=True)
event.listen(FileRef, "before_update", _reject_immutable, propagate=True)
event.listen(WorkspaceSnapshot, "before_update", _reject_immutable, propagate=True)
event.listen(WorkspaceSnapshotReceipt, "before_update", _reject_immutable, propagate=True)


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


def normalize_remote_fingerprint(remote_url: str) -> str:
    """Return the opaque cross-Worker identity for a network Git remote."""
    try:
        return normalize_git_remote_fingerprint(remote_url)
    except WorkspaceSnapshotError as error:
        raise WorkspaceGraphServiceError(str(error)) from error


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
class WorkspaceSnapshotTransferSpec:
    capture_id: str
    kind: str
    sha256: str
    size_bytes: int
    relative_path: str | None = None
    file_ref_id: str | None = None

    def __post_init__(self) -> None:
        if not _CAPTURE_ID_RE.fullmatch(self.capture_id):
            raise WorkspaceGraphServiceError("WORKSPACE_INVALID_COMMAND")
        try:
            validated = SnapshotObject(
                object_id=self.capture_id,
                kind=self.kind,
                sha256=self.sha256,
                size_bytes=self.size_bytes,
                relative_path=self.relative_path,
                file_ref_id=self.file_ref_id,
            )
        except WorkspaceSnapshotError as error:
            raise WorkspaceGraphServiceError("WORKSPACE_INVALID_COMMAND") from error
        object.__setattr__(self, "relative_path", validated.relative_path)

    def canonical_payload(self) -> dict[str, object]:
        return SnapshotObject(
            object_id=self.capture_id,
            kind=self.kind,
            sha256=self.sha256,
            size_bytes=self.size_bytes,
            relative_path=self.relative_path,
            file_ref_id=self.file_ref_id,
        ).canonical_payload()


@dataclass(frozen=True)
class AllocateWorkspaceSnapshotTransfersCommand:
    mutation_id: str
    project_id: str
    repository_ref_id: str
    source_workspace_binding_id: str
    handoff_id: str
    source_execution_link_id: str
    expected_version: int
    objects: tuple[WorkspaceSnapshotTransferSpec, ...]

    def __post_init__(self) -> None:
        if (
            not _bounded(self.mutation_id, 128)
            or any(
                not _bounded(value, 64)
                for value in (
                    self.project_id,
                    self.repository_ref_id,
                    self.source_workspace_binding_id,
                    self.handoff_id,
                    self.source_execution_link_id,
                )
            )
            or type(self.expected_version) is not int
            or self.expected_version < 1
            or not isinstance(self.objects, tuple)
            or not self.objects
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_INVALID_COMMAND")

    def canonical_request(self) -> dict[str, object]:
        return {
            "schema": "workspace-graph.allocate-snapshot-transfers.v1",
            "project_id": self.project_id,
            "repository_ref_id": self.repository_ref_id,
            "source_workspace_binding_id": self.source_workspace_binding_id,
            "handoff_id": self.handoff_id,
            "source_execution_link_id": self.source_execution_link_id,
            "expected_version": self.expected_version,
            "objects": [item.canonical_payload() for item in self.objects],
        }


@dataclass(frozen=True)
class RegisterWorkspaceSnapshotCommand:
    mutation_id: str
    project_id: str
    repository_ref_id: str
    source_workspace_binding_id: str
    handoff_id: str
    source_execution_link_id: str
    expected_version: int
    base_commit: str
    head_commit: str
    objects: tuple[SnapshotObject, ...]

    def __post_init__(self) -> None:
        if (
            not _bounded(self.mutation_id, 128)
            or any(
                not _bounded(value, 64)
                for value in (
                    self.project_id,
                    self.repository_ref_id,
                    self.source_workspace_binding_id,
                    self.handoff_id,
                    self.source_execution_link_id,
                )
            )
            or type(self.expected_version) is not int
            or self.expected_version < 1
            or not isinstance(self.objects, tuple)
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_INVALID_COMMAND")

    def canonical_request(self) -> dict[str, object]:
        return {
            "schema": "workspace-graph.register-snapshot.v1",
            "project_id": self.project_id,
            "repository_ref_id": self.repository_ref_id,
            "source_workspace_binding_id": self.source_workspace_binding_id,
            "handoff_id": self.handoff_id,
            "source_execution_link_id": self.source_execution_link_id,
            "expected_version": self.expected_version,
            "base_commit": self.base_commit,
            "head_commit": self.head_commit,
            "objects": [item.canonical_payload() for item in self.objects],
        }


@dataclass(frozen=True)
class AcknowledgeWorkspaceSnapshotCommand:
    mutation_id: str
    project_id: str
    snapshot_id: str
    handoff_id: str
    receiver_workspace_binding_id: str
    expected_version: int
    observed_manifest_sha256: str
    receiver_base_commit: str
    observations: tuple[SnapshotObjectObservation, ...]

    def __post_init__(self) -> None:
        if (
            not _bounded(self.mutation_id, 128)
            or any(
                not _bounded(value, 64)
                for value in (
                    self.project_id,
                    self.snapshot_id,
                    self.handoff_id,
                    self.receiver_workspace_binding_id,
                )
            )
            or type(self.expected_version) is not int
            or self.expected_version < 1
            or not isinstance(self.observations, tuple)
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_INVALID_COMMAND")

    def canonical_request(self) -> dict[str, object]:
        return {
            "schema": "workspace-graph.acknowledge-snapshot.v1",
            "project_id": self.project_id,
            "snapshot_id": self.snapshot_id,
            "handoff_id": self.handoff_id,
            "receiver_workspace_binding_id": self.receiver_workspace_binding_id,
            "expected_version": self.expected_version,
            "observed_manifest_sha256": self.observed_manifest_sha256,
            "receiver_base_commit": self.receiver_base_commit,
            "observations": [asdict(item) for item in self.observations],
        }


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


@dataclass(frozen=True)
class WorkspaceSnapshotTransferAllocation:
    capture_id: str
    transfer_id: str
    status: str
    sha256: str
    size_bytes: int | None


@dataclass(frozen=True)
class WorkspaceSnapshotTransferAllocationResult:
    handoff_id: str
    objects: tuple[WorkspaceSnapshotTransferAllocation, ...]


@dataclass(frozen=True)
class WorkspaceSnapshotResult:
    snapshot_id: str
    project_id: str
    repository_ref_id: str
    handoff_id: str
    manifest_sha256: str
    canonical_manifest_json: str
    object_count: int
    total_size_bytes: int
    version: int


@dataclass(frozen=True)
class WorkspaceSnapshotReceiptResult:
    workspace_snapshot_receipt_id: str
    snapshot_id: str
    handoff_id: str
    manifest_sha256: str
    decision: str


@dataclass(frozen=True)
class WorkspaceSnapshotPullObject:
    transfer_id: str
    sha256: str
    size_bytes: int


@dataclass(frozen=True)
class WorkspaceSnapshotPullPlan:
    snapshot_id: str
    manifest_version: int
    canonical_manifest_json: str
    manifest_sha256: str
    objects: tuple[WorkspaceSnapshotPullObject, ...]


class WorkspaceGraphService:
    def __init__(
        self,
        db: Session,
        *,
        max_receipt_bytes: int = 64 * 1024,
        transfer_ttl_seconds: int = 900,
        max_transfer_bytes: int = 64 * 1024 * 1024,
    ) -> None:
        self.db = db
        self.max_receipt_bytes = max_receipt_bytes
        self.transfer_ttl_seconds = transfer_ttl_seconds
        self.max_transfer_bytes = max_transfer_bytes

    def allocate_workspace_snapshot_transfers(
        self,
        actor: WorkspaceGraphActor,
        command: AllocateWorkspaceSnapshotTransfersCommand,
    ) -> WorkspaceSnapshotTransferAllocationResult:
        request_sha256 = self._request_sha256(command.canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay,
                actor,
                "allocate_workspace_snapshot_transfers",
                request_sha256,
            )
            return self._snapshot_transfer_allocation_result(actor, command)
        self._require_worker_actor(actor, actor.actor_id)

        binding = self.db.scalar(
            select(WorkspaceBinding).where(
                WorkspaceBinding.space_id == actor.space_id,
                WorkspaceBinding.project_id == command.project_id,
                WorkspaceBinding.repository_ref_id == command.repository_ref_id,
                WorkspaceBinding.workspace_binding_id
                == command.source_workspace_binding_id,
            )
        )
        if binding is None:
            raise WorkspaceGraphServiceError("WORKSPACE_NOT_FOUND")
        if binding.worker_id != actor.actor_id:
            raise WorkspaceGraphServiceError("WORKSPACE_WRONG_WORKER")
        if binding.state != "active":
            raise WorkspaceGraphServiceError("WORKSPACE_BINDING_INACTIVE")
        if binding.version != command.expected_version:
            raise WorkspaceGraphServiceError("WORKSPACE_VERSION_CONFLICT")
        locked = self.db.execute(
            update(WorkspaceBinding)
            .where(
                WorkspaceBinding.space_id == actor.space_id,
                WorkspaceBinding.workspace_binding_id == binding.workspace_binding_id,
                WorkspaceBinding.version == command.expected_version,
            )
            .values(version=WorkspaceBinding.version)
        )
        if locked.rowcount != 1:
            raise WorkspaceGraphServiceError("WORKSPACE_VERSION_CONFLICT")
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay,
                actor,
                "allocate_workspace_snapshot_transfers",
                request_sha256,
            )
            return self._snapshot_transfer_allocation_result(actor, command)

        repository = self.db.scalar(
            select(RepositoryRef).where(
                RepositoryRef.space_id == actor.space_id,
                RepositoryRef.project_id == command.project_id,
                RepositoryRef.repository_ref_id == command.repository_ref_id,
            )
        )
        handoff = self.db.scalar(
            select(WorkHandoff).where(
                WorkHandoff.space_id == actor.space_id,
                WorkHandoff.handoff_id == command.handoff_id,
            ).with_for_update()
        )
        link = self.db.scalar(
            select(WorkExecutionLink).where(
                WorkExecutionLink.space_id == actor.space_id,
                WorkExecutionLink.execution_link_id
                == command.source_execution_link_id,
            )
        )
        handoff_source = self.db.scalar(
            select(WorkMutationReceipt).where(
                WorkMutationReceipt.space_id == actor.space_id,
                WorkMutationReceipt.operation == "create_handoff",
                WorkMutationReceipt.target_type == "handoff",
                WorkMutationReceipt.target_id == command.handoff_id,
                WorkMutationReceipt.actor_class == "worker",
                WorkMutationReceipt.actor_id == actor.actor_id,
            )
        )
        run = None if link is None else self.db.scalar(
            select(WorkRun).where(
                WorkRun.space_id == actor.space_id,
                WorkRun.run_id == link.run_id,
            )
        )
        if repository is None or handoff is None or link is None or run is None:
            raise WorkspaceGraphServiceError("WORKSPACE_NOT_FOUND")
        if (
            handoff.execution_link_id != link.execution_link_id
            or handoff.run_id != link.run_id
            or handoff.step_id != link.step_id
            or run.project_id != command.project_id
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_SNAPSHOT_HANDOFF_MISMATCH")
        if handoff_source is None:
            raise WorkspaceGraphServiceError("WORKSPACE_SNAPSHOT_SOURCE_MISMATCH")
        try:
            workspace_context = json.loads(handoff.workspace_context_json)
        except (TypeError, ValueError) as error:
            raise WorkspaceGraphServiceError(
                "WORKSPACE_SNAPSHOT_HANDOFF_MISMATCH"
            ) from error
        if (
            not isinstance(workspace_context, dict)
            or workspace_context.get("repository_ref_id")
            != command.repository_ref_id
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_SNAPSHOT_HANDOFF_MISMATCH")
        if any(item.size_bytes > self.max_transfer_bytes for item in command.objects):
            raise WorkspaceGraphServiceError("WORKSPACE_SNAPSHOT_LIMIT_EXCEEDED")
        try:
            envelope = build_workspace_snapshot_manifest(
                repository_ref_id=repository.repository_ref_id,
                remote_fingerprint=repository.remote_fingerprint,
                base_commit=repository.base_commit,
                head_commit=repository.base_commit,
                source_execution_link_id=link.execution_link_id,
                objects=tuple(
                    SnapshotObject(
                        object_id=item.capture_id,
                        kind=item.kind,
                        sha256=item.sha256,
                        size_bytes=item.size_bytes,
                        relative_path=item.relative_path,
                        file_ref_id=item.file_ref_id,
                    )
                    for item in command.objects
                ),
            )
        except WorkspaceSnapshotError as error:
            raise WorkspaceGraphServiceError(str(error)) from error
        for item in envelope.objects:
            if item.kind != "untracked_file":
                continue
            file_ref = self.db.scalar(
                select(FileRef).where(
                    FileRef.space_id == actor.space_id,
                    FileRef.file_ref_id == item.file_ref_id,
                )
            )
            if (
                file_ref is None
                or file_ref.project_id != command.project_id
                or file_ref.repository_ref_id != command.repository_ref_id
                or file_ref.workspace_binding_id != binding.workspace_binding_id
                or file_ref.worker_id != actor.actor_id
                or file_ref.relative_path != item.relative_path
                or file_ref.sha256 != item.sha256
                or file_ref.byte_size != item.size_bytes
            ):
                raise WorkspaceGraphServiceError(
                    "WORKSPACE_SNAPSHOT_FILE_REF_MISMATCH"
                )

        now = utcnow()
        for item in command.objects:
            transfer_id = self._snapshot_transfer_id(actor, command, item.capture_id)
            suffix = {
                "commit_bundle": "bundle",
                "patch_bundle": "patch",
                "untracked_file": "blob",
            }[item.kind]
            self.db.add(
                FileTransfer(
                    transfer_id=transfer_id,
                    space_id=actor.space_id,
                    worker_id=actor.actor_id,
                    workspace_root=binding.workspace_root,
                    relative_path=(
                        f".agenthub/snapshots/{handoff.handoff_id}/{item.capture_id}"
                    ),
                    direction="download",
                    status="queued",
                    created_by=actor.actor_id,
                    filename=f"{item.capture_id}.{suffix}",
                    content_type="application/octet-stream",
                    expires_at=now + timedelta(seconds=self.transfer_ttl_seconds),
                    created_at=now,
                    updated_at=now,
                )
            )
        self.db.flush()
        self._store_receipt(
            actor,
            command.mutation_id,
            "allocate_workspace_snapshot_transfers",
            request_sha256,
            command.mutation_id,
            binding.version,
        )
        return self._snapshot_transfer_allocation_result(actor, command)

    def register_workspace_snapshot(
        self,
        actor: WorkspaceGraphActor,
        command: RegisterWorkspaceSnapshotCommand,
    ) -> WorkspaceSnapshotResult:
        request_sha256 = self._request_sha256(command.canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay, actor, "register_workspace_snapshot", request_sha256
            )
            return self._snapshot_result(actor.space_id, replay.target_id)
        self._require_worker_actor(actor, actor.actor_id)

        binding = self.db.scalar(
            select(WorkspaceBinding).where(
                WorkspaceBinding.space_id == actor.space_id,
                WorkspaceBinding.project_id == command.project_id,
                WorkspaceBinding.repository_ref_id == command.repository_ref_id,
                WorkspaceBinding.workspace_binding_id
                == command.source_workspace_binding_id,
            )
        )
        if binding is None:
            raise WorkspaceGraphServiceError("WORKSPACE_NOT_FOUND")
        if binding.worker_id != actor.actor_id:
            raise WorkspaceGraphServiceError("WORKSPACE_WRONG_WORKER")
        if binding.state != "active":
            raise WorkspaceGraphServiceError("WORKSPACE_BINDING_INACTIVE")
        if binding.version != command.expected_version:
            raise WorkspaceGraphServiceError("WORKSPACE_VERSION_CONFLICT")
        locked = self.db.execute(
            update(WorkspaceBinding)
            .where(
                WorkspaceBinding.space_id == actor.space_id,
                WorkspaceBinding.workspace_binding_id == binding.workspace_binding_id,
                WorkspaceBinding.version == command.expected_version,
            )
            .values(version=WorkspaceBinding.version)
        )
        if locked.rowcount != 1:
            raise WorkspaceGraphServiceError("WORKSPACE_VERSION_CONFLICT")
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay, actor, "register_workspace_snapshot", request_sha256
            )
            return self._snapshot_result(actor.space_id, replay.target_id)

        repository = self.db.scalar(
            select(RepositoryRef).where(
                RepositoryRef.space_id == actor.space_id,
                RepositoryRef.project_id == command.project_id,
                RepositoryRef.repository_ref_id == command.repository_ref_id,
            )
        )
        handoff = self.db.scalar(
            select(WorkHandoff).where(
                WorkHandoff.space_id == actor.space_id,
                WorkHandoff.handoff_id == command.handoff_id,
            ).with_for_update()
        )
        link = self.db.scalar(
            select(WorkExecutionLink).where(
                WorkExecutionLink.space_id == actor.space_id,
                WorkExecutionLink.execution_link_id
                == command.source_execution_link_id,
            )
        )
        if repository is None or handoff is None or link is None:
            raise WorkspaceGraphServiceError("WORKSPACE_NOT_FOUND")
        run = self.db.scalar(
            select(WorkRun).where(
                WorkRun.space_id == actor.space_id,
                WorkRun.run_id == link.run_id,
            )
        )
        handoff_source = self.db.scalar(
            select(WorkMutationReceipt).where(
                WorkMutationReceipt.space_id == actor.space_id,
                WorkMutationReceipt.operation == "create_handoff",
                WorkMutationReceipt.target_type == "handoff",
                WorkMutationReceipt.target_id == command.handoff_id,
                WorkMutationReceipt.actor_class == "worker",
                WorkMutationReceipt.actor_id == actor.actor_id,
            )
        )
        if run is None:
            raise WorkspaceGraphServiceError("WORKSPACE_NOT_FOUND")
        if (
            handoff.execution_link_id != link.execution_link_id
            or handoff.run_id != link.run_id
            or handoff.step_id != link.step_id
            or run.project_id != command.project_id
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_SNAPSHOT_HANDOFF_MISMATCH")
        if handoff_source is None:
            raise WorkspaceGraphServiceError("WORKSPACE_SNAPSHOT_SOURCE_MISMATCH")
        try:
            workspace_context = json.loads(handoff.workspace_context_json)
        except (TypeError, ValueError) as error:
            raise WorkspaceGraphServiceError(
                "WORKSPACE_SNAPSHOT_HANDOFF_MISMATCH"
            ) from error
        if (
            not isinstance(workspace_context, dict)
            or workspace_context.get("repository_ref_id")
            != command.repository_ref_id
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_SNAPSHOT_HANDOFF_MISMATCH")
        if self.db.scalar(
            select(WorkspaceSnapshot.snapshot_id).where(
                WorkspaceSnapshot.space_id == actor.space_id,
                WorkspaceSnapshot.handoff_id == handoff.handoff_id,
            )
        ) is not None:
            raise WorkspaceGraphServiceError("WORKSPACE_SNAPSHOT_ALREADY_REGISTERED")
        base_commit = _normalize_commit(command.base_commit)
        head_commit = _normalize_commit(command.head_commit)
        if (
            base_commit != repository.base_commit
            or base_commit != binding.observed_base_commit
            or repository.remote_fingerprint != binding.remote_fingerprint
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_SNAPSHOT_BASE_MISMATCH")

        try:
            envelope = build_workspace_snapshot_manifest(
                repository_ref_id=repository.repository_ref_id,
                remote_fingerprint=repository.remote_fingerprint,
                base_commit=base_commit,
                head_commit=head_commit,
                source_execution_link_id=link.execution_link_id,
                objects=command.objects,
            )
        except WorkspaceSnapshotError as error:
            raise WorkspaceGraphServiceError(str(error)) from error
        for item in envelope.objects:
            transfer = self.db.scalar(
                select(FileTransfer).where(
                    FileTransfer.space_id == actor.space_id,
                    FileTransfer.transfer_id == item.object_id,
                )
            )
            if transfer is None:
                raise WorkspaceGraphServiceError("WORKSPACE_SNAPSHOT_TRANSFER_NOT_FOUND")
            if transfer.worker_id != actor.actor_id:
                raise WorkspaceGraphServiceError("WORKSPACE_WRONG_WORKER")
            if transfer.direction != "download" or transfer.status != "ready":
                raise WorkspaceGraphServiceError("WORKSPACE_SNAPSHOT_TRANSFER_NOT_READY")
            if transfer.expires_at <= utcnow() or not transfer.temp_path:
                raise WorkspaceGraphServiceError("WORKSPACE_SNAPSHOT_TRANSFER_NOT_READY")
            if (
                transfer.sha256 != item.sha256
                or transfer.size_bytes != item.size_bytes
            ):
                raise WorkspaceGraphServiceError("WORKSPACE_SNAPSHOT_TRANSFER_MISMATCH")
            transfer_path = Path(transfer.temp_path)
            try:
                observed_size, observed_sha256 = self._hash_file(transfer_path)
            except OSError as error:
                raise WorkspaceGraphServiceError(
                    "WORKSPACE_SNAPSHOT_TRANSFER_NOT_READY"
                ) from error
            if observed_size != item.size_bytes or observed_sha256 != item.sha256:
                raise WorkspaceGraphServiceError("WORKSPACE_SNAPSHOT_TRANSFER_MISMATCH")
            if item.kind == "untracked_file":
                file_ref = self.db.scalar(
                    select(FileRef).where(
                        FileRef.space_id == actor.space_id,
                        FileRef.file_ref_id == item.file_ref_id,
                    )
                )
                if (
                    file_ref is None
                    or file_ref.project_id != command.project_id
                    or file_ref.repository_ref_id != command.repository_ref_id
                    or file_ref.workspace_binding_id != binding.workspace_binding_id
                    or file_ref.worker_id != actor.actor_id
                    or file_ref.relative_path != item.relative_path
                    or file_ref.captured_base_commit != base_commit
                    or file_ref.sha256 != item.sha256
                    or file_ref.byte_size != item.size_bytes
                ):
                    raise WorkspaceGraphServiceError(
                        "WORKSPACE_SNAPSHOT_FILE_REF_MISMATCH"
                    )
        snapshot = WorkspaceSnapshot(
            snapshot_id=new_id("wss"),
            space_id=actor.space_id,
            project_id=command.project_id,
            repository_ref_id=command.repository_ref_id,
            source_workspace_binding_id=binding.workspace_binding_id,
            source_worker_id=actor.actor_id,
            run_id=link.run_id,
            step_id=link.step_id,
            source_execution_link_id=link.execution_link_id,
            handoff_id=handoff.handoff_id,
            remote_fingerprint=repository.remote_fingerprint,
            base_commit=base_commit,
            head_commit=head_commit,
            manifest_json=envelope.canonical_json,
            manifest_sha256=envelope.manifest_sha256,
            object_count=len(envelope.objects),
            total_size_bytes=envelope.total_size_bytes,
            version=1,
        )
        self.db.add(snapshot)
        self.db.flush()
        receiver_worker = handoff.receiver_worker_selector
        if receiver_worker is not None and receiver_worker != actor.actor_id:
            try:
                workspace_context = json.loads(handoff.workspace_context_json)
                receiver_binding_id = workspace_context.get(
                    "receiver_workspace_binding_id"
                )
            except (AttributeError, TypeError, ValueError):
                receiver_binding_id = None
            receiver_binding = self.db.scalar(
                select(WorkspaceBinding).where(
                    WorkspaceBinding.space_id == actor.space_id,
                    WorkspaceBinding.project_id == command.project_id,
                    WorkspaceBinding.repository_ref_id == command.repository_ref_id,
                    WorkspaceBinding.workspace_binding_id == receiver_binding_id,
                    WorkspaceBinding.worker_id == receiver_worker,
                    WorkspaceBinding.remote_fingerprint
                    == repository.remote_fingerprint,
                    WorkspaceBinding.observed_base_commit == base_commit,
                    WorkspaceBinding.state == "active",
                )
            )
            if receiver_binding is None:
                raise WorkspaceGraphServiceError(
                    "WORKSPACE_SNAPSHOT_RECEIVER_BINDING_UNAVAILABLE"
                )
            receiver_job_id = (
                "job_"
                + hashlib.sha256(
                    f"workspace-snapshot-apply:{snapshot.snapshot_id}".encode(
                        "utf-8"
                    )
                ).hexdigest()[:32]
            )
            receiver_payload = {
                "project_id": command.project_id,
                "snapshot_id": snapshot.snapshot_id,
                "snapshot_version": snapshot.version,
                "handoff_id": handoff.handoff_id,
                "handoff_envelope_sha256": handoff.envelope_sha256,
                "receiver_workspace_binding_id": receiver_binding.workspace_binding_id,
                "base_commit": base_commit,
                "acknowledge_handoff": (
                    handoff.receiver_provider_selector is None
                    and handoff.receiver_runtime_selector is None
                ),
            }
            receiver_job = Job(
                job_id=receiver_job_id,
                space_id=actor.space_id,
                kind="workspace_snapshot_apply",
                worker_id=receiver_worker,
                workspace_root=receiver_binding.workspace_root,
                namespace="default",
                status="queued",
                created_by=actor.actor_id,
            )
            set_job_bodies(
                self.db,
                receiver_job,
                payload_json=json.dumps(
                    receiver_payload,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            )
            self.db.add(receiver_job)
            self.db.flush()
        self._store_receipt(
            actor,
            command.mutation_id,
            "register_workspace_snapshot",
            request_sha256,
            snapshot.snapshot_id,
            snapshot.version,
        )
        return self._snapshot_result(actor.space_id, snapshot.snapshot_id)

    def acknowledge_workspace_snapshot(
        self,
        actor: WorkspaceGraphActor,
        command: AcknowledgeWorkspaceSnapshotCommand,
    ) -> WorkspaceSnapshotReceiptResult:
        request_sha256 = self._request_sha256(command.canonical_request())
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay, actor, "acknowledge_workspace_snapshot", request_sha256
            )
            return self._snapshot_receipt_result(actor.space_id, replay.target_id)
        self._require_worker_actor(actor, actor.actor_id)

        snapshot = self.db.scalar(
            select(WorkspaceSnapshot).where(
                WorkspaceSnapshot.space_id == actor.space_id,
                WorkspaceSnapshot.snapshot_id == command.snapshot_id,
                WorkspaceSnapshot.handoff_id == command.handoff_id,
            )
        )
        binding = self.db.scalar(
            select(WorkspaceBinding).where(
                WorkspaceBinding.space_id == actor.space_id,
                WorkspaceBinding.workspace_binding_id
                == command.receiver_workspace_binding_id,
            )
        )
        if snapshot is None or binding is None:
            raise WorkspaceGraphServiceError("WORKSPACE_NOT_FOUND")
        if snapshot.version != command.expected_version:
            raise WorkspaceGraphServiceError("WORKSPACE_VERSION_CONFLICT")
        if snapshot.project_id != command.project_id:
            raise WorkspaceGraphServiceError("WORKSPACE_NOT_FOUND")
        if binding.worker_id != actor.actor_id:
            raise WorkspaceGraphServiceError("WORKSPACE_WRONG_WORKER")
        if binding.state != "active":
            raise WorkspaceGraphServiceError("WORKSPACE_BINDING_INACTIVE")
        locked = self.db.execute(
            update(WorkspaceBinding)
            .where(
                WorkspaceBinding.space_id == actor.space_id,
                WorkspaceBinding.workspace_binding_id == binding.workspace_binding_id,
                WorkspaceBinding.version == binding.version,
            )
            .values(version=WorkspaceBinding.version)
        )
        if locked.rowcount != 1:
            raise WorkspaceGraphServiceError("WORKSPACE_VERSION_CONFLICT")
        replay = self._load_receipt(actor, command.mutation_id)
        if replay is not None:
            self._require_exact_replay(
                replay, actor, "acknowledge_workspace_snapshot", request_sha256
            )
            return self._snapshot_receipt_result(actor.space_id, replay.target_id)
        handoff = self.db.scalar(
            select(WorkHandoff).where(
                WorkHandoff.space_id == actor.space_id,
                WorkHandoff.handoff_id == snapshot.handoff_id,
            )
        )
        if handoff is None:
            raise WorkspaceGraphServiceError("WORKSPACE_NOT_FOUND")
        if (
            handoff.receiver_worker_selector is not None
            and handoff.receiver_worker_selector != actor.actor_id
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_WRONG_WORKER")
        if (
            binding.project_id != snapshot.project_id
            or binding.repository_ref_id != snapshot.repository_ref_id
            or binding.remote_fingerprint != snapshot.remote_fingerprint
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_SNAPSHOT_BINDING_MISMATCH")
        if self.db.scalar(
            select(WorkspaceSnapshotReceipt.workspace_snapshot_receipt_id).where(
                WorkspaceSnapshotReceipt.space_id == actor.space_id,
                WorkspaceSnapshotReceipt.snapshot_id == snapshot.snapshot_id,
                WorkspaceSnapshotReceipt.receiver_worker_id == actor.actor_id,
            )
        ) is not None:
            raise WorkspaceGraphServiceError(
                "WORKSPACE_SNAPSHOT_ALREADY_ACKNOWLEDGED"
            )
        receiver_base_commit = _normalize_commit(command.receiver_base_commit)
        if binding.observed_base_commit != receiver_base_commit:
            raise WorkspaceGraphServiceError("WORKSPACE_SNAPSHOT_BASE_MISMATCH")
        envelope = self._load_snapshot_envelope(snapshot)
        try:
            verified = verify_workspace_snapshot(
                envelope,
                observed_manifest_sha256=command.observed_manifest_sha256,
                receiver_base_commit=receiver_base_commit,
                observations=command.observations,
            )
        except WorkspaceSnapshotError as error:
            raise WorkspaceGraphServiceError(str(error)) from error

        receipt = WorkspaceSnapshotReceipt(
            workspace_snapshot_receipt_id=new_id("wsr"),
            space_id=actor.space_id,
            snapshot_id=snapshot.snapshot_id,
            handoff_id=snapshot.handoff_id,
            project_id=snapshot.project_id,
            repository_ref_id=snapshot.repository_ref_id,
            receiver_workspace_binding_id=binding.workspace_binding_id,
            receiver_worker_id=actor.actor_id,
            mutation_id=command.mutation_id,
            observed_manifest_sha256=verified.manifest_sha256,
            receiver_base_commit=receiver_base_commit,
            decision="accepted",
            reason_classification="verified",
        )
        self.db.add(receipt)
        self.db.flush()
        self._store_receipt(
            actor,
            command.mutation_id,
            "acknowledge_workspace_snapshot",
            request_sha256,
            receipt.workspace_snapshot_receipt_id,
            snapshot.version,
        )
        return self._snapshot_receipt_result(
            actor.space_id, receipt.workspace_snapshot_receipt_id
        )

    def get_workspace_snapshot_pull_objects(
        self,
        actor: WorkspaceGraphActor,
        snapshot_id: str,
        receiver_workspace_binding_id: str,
        expected_version: int,
        object_id: str | None = None,
    ) -> WorkspaceSnapshotPullPlan:
        self._require_worker_actor(actor, actor.actor_id)
        snapshot = self.db.scalar(
            select(WorkspaceSnapshot).where(
                WorkspaceSnapshot.space_id == actor.space_id,
                WorkspaceSnapshot.snapshot_id == snapshot_id,
            )
        )
        binding = self.db.scalar(
            select(WorkspaceBinding).where(
                WorkspaceBinding.space_id == actor.space_id,
                WorkspaceBinding.workspace_binding_id
                == receiver_workspace_binding_id,
            )
        )
        if snapshot is None or binding is None:
            raise WorkspaceGraphServiceError("WORKSPACE_NOT_FOUND")
        if type(expected_version) is not int or snapshot.version != expected_version:
            raise WorkspaceGraphServiceError("WORKSPACE_VERSION_CONFLICT")
        if binding.worker_id != actor.actor_id:
            raise WorkspaceGraphServiceError("WORKSPACE_WRONG_WORKER")
        if binding.state != "active":
            raise WorkspaceGraphServiceError("WORKSPACE_BINDING_INACTIVE")
        if (
            binding.project_id != snapshot.project_id
            or binding.repository_ref_id != snapshot.repository_ref_id
            or binding.remote_fingerprint != snapshot.remote_fingerprint
            or binding.observed_base_commit != snapshot.base_commit
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_SNAPSHOT_BINDING_MISMATCH")
        handoff = self.db.scalar(
            select(WorkHandoff).where(
                WorkHandoff.space_id == actor.space_id,
                WorkHandoff.handoff_id == snapshot.handoff_id,
            )
        )
        if handoff is None:
            raise WorkspaceGraphServiceError("WORKSPACE_NOT_FOUND")
        if (
            handoff.receiver_worker_selector is not None
            and handoff.receiver_worker_selector != actor.actor_id
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_WRONG_WORKER")
        envelope = self._load_snapshot_envelope(snapshot)
        selected_objects = (
            envelope.objects
            if object_id is None
            else tuple(item for item in envelope.objects if item.object_id == object_id)
        )
        if object_id is not None and len(selected_objects) != 1:
            raise WorkspaceGraphServiceError("WORKSPACE_SNAPSHOT_TRANSFER_NOT_FOUND")
        renewed_until = utcnow() + timedelta(seconds=self.transfer_ttl_seconds)
        results: list[WorkspaceSnapshotPullObject] = []
        for item in selected_objects:
            transfer = self.db.scalar(
                select(FileTransfer).where(
                    FileTransfer.space_id == actor.space_id,
                    FileTransfer.transfer_id == item.object_id,
                )
            )
            if (
                transfer is None
                or transfer.status != "ready"
                or transfer.direction != "download"
                or not transfer.temp_path
                or transfer.sha256 != item.sha256
                or transfer.size_bytes != item.size_bytes
            ):
                raise WorkspaceGraphServiceError(
                    "WORKSPACE_SNAPSHOT_TRANSFER_NOT_READY"
                )
            try:
                observed_size, observed_sha256 = self._hash_file(
                    Path(transfer.temp_path)
                )
            except OSError as error:
                raise WorkspaceGraphServiceError(
                    "WORKSPACE_SNAPSHOT_TRANSFER_NOT_READY"
                ) from error
            if observed_size != item.size_bytes or observed_sha256 != item.sha256:
                raise WorkspaceGraphServiceError(
                    "WORKSPACE_SNAPSHOT_TRANSFER_NOT_READY"
                )
            if transfer.expires_at < renewed_until:
                transfer.expires_at = renewed_until
            transfer.updated_at = utcnow()
            results.append(
                WorkspaceSnapshotPullObject(
                    transfer.transfer_id, item.sha256, item.size_bytes
                )
            )
        return WorkspaceSnapshotPullPlan(
            snapshot.snapshot_id,
            snapshot.version,
            snapshot.manifest_json,
            snapshot.manifest_sha256,
            tuple(results),
        )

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

    def _snapshot_result(
        self, space_id: str, snapshot_id: str
    ) -> WorkspaceSnapshotResult:
        row = self.db.scalar(
            select(WorkspaceSnapshot).where(
                WorkspaceSnapshot.space_id == space_id,
                WorkspaceSnapshot.snapshot_id == snapshot_id,
            )
        )
        if row is None:
            raise WorkspaceGraphServiceError("WORKSPACE_REPLAY_TARGET_MISSING")
        return WorkspaceSnapshotResult(
            row.snapshot_id,
            row.project_id,
            row.repository_ref_id,
            row.handoff_id,
            row.manifest_sha256,
            row.manifest_json,
            row.object_count,
            row.total_size_bytes,
            row.version,
        )

    def _snapshot_receipt_result(
        self, space_id: str, receipt_id: str
    ) -> WorkspaceSnapshotReceiptResult:
        row = self.db.scalar(
            select(WorkspaceSnapshotReceipt).where(
                WorkspaceSnapshotReceipt.space_id == space_id,
                WorkspaceSnapshotReceipt.workspace_snapshot_receipt_id == receipt_id,
            )
        )
        if row is None:
            raise WorkspaceGraphServiceError("WORKSPACE_REPLAY_TARGET_MISSING")
        return WorkspaceSnapshotReceiptResult(
            row.workspace_snapshot_receipt_id,
            row.snapshot_id,
            row.handoff_id,
            row.observed_manifest_sha256,
            row.decision,
        )

    @staticmethod
    def _hash_file(path: Path) -> tuple[int, str]:
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                size += len(chunk)
                digest.update(chunk)
        return size, digest.hexdigest()

    @staticmethod
    def _load_snapshot_envelope(snapshot: WorkspaceSnapshot) -> WorkspaceSnapshotEnvelope:
        try:
            envelope = parse_workspace_snapshot_manifest(
                snapshot.manifest_json,
                expected_manifest_sha256=snapshot.manifest_sha256,
            )
        except WorkspaceSnapshotError as error:
            raise WorkspaceGraphServiceError(
                "WORKSPACE_SNAPSHOT_MANIFEST_INVALID"
            ) from error
        if (
            envelope.canonical_json != snapshot.manifest_json
            or envelope.manifest_sha256 != snapshot.manifest_sha256
            or envelope.repository_ref_id != snapshot.repository_ref_id
            or envelope.base_commit != snapshot.base_commit
            or envelope.head_commit != snapshot.head_commit
            or envelope.source_execution_link_id != snapshot.source_execution_link_id
        ):
            raise WorkspaceGraphServiceError("WORKSPACE_SNAPSHOT_MANIFEST_MISMATCH")
        return envelope

    @staticmethod
    def _snapshot_transfer_id(
        actor: WorkspaceGraphActor,
        command: AllocateWorkspaceSnapshotTransfersCommand,
        capture_id: str,
    ) -> str:
        material = "\0".join(
            (actor.space_id, actor.actor_id, command.mutation_id, capture_id)
        )
        return f"xfr_{hashlib.sha256(material.encode('utf-8')).hexdigest()[:32]}"

    def _snapshot_transfer_allocation_result(
        self,
        actor: WorkspaceGraphActor,
        command: AllocateWorkspaceSnapshotTransfersCommand,
    ) -> WorkspaceSnapshotTransferAllocationResult:
        results: list[WorkspaceSnapshotTransferAllocation] = []
        for item in command.objects:
            transfer_id = self._snapshot_transfer_id(actor, command, item.capture_id)
            transfer = self.db.scalar(
                select(FileTransfer).where(
                    FileTransfer.space_id == actor.space_id,
                    FileTransfer.transfer_id == transfer_id,
                    FileTransfer.worker_id == actor.actor_id,
                )
            )
            if transfer is None:
                raise WorkspaceGraphServiceError("WORKSPACE_REPLAY_TARGET_MISSING")
            if transfer.expires_at <= utcnow():
                if transfer.status == "ready" and transfer.temp_path:
                    try:
                        observed_size, observed_sha256 = self._hash_file(
                            Path(transfer.temp_path)
                        )
                    except OSError as error:
                        raise WorkspaceGraphServiceError(
                            "WORKSPACE_SNAPSHOT_TRANSFER_NOT_READY"
                        ) from error
                    if (
                        observed_size != item.size_bytes
                        or observed_sha256 != item.sha256
                    ):
                        raise WorkspaceGraphServiceError(
                            "WORKSPACE_SNAPSHOT_TRANSFER_MISMATCH"
                        )
                elif transfer.status in {"queued", "expired"} and not transfer.temp_path:
                    transfer.status = "queued"
                    transfer.sha256 = ""
                    transfer.size_bytes = None
                    transfer.completed_at = None
                else:
                    raise WorkspaceGraphServiceError(
                        "WORKSPACE_SNAPSHOT_TRANSFER_NOT_READY"
                    )
                transfer.expires_at = utcnow() + timedelta(
                    seconds=self.transfer_ttl_seconds
                )
                transfer.updated_at = utcnow()
            results.append(
                WorkspaceSnapshotTransferAllocation(
                    item.capture_id,
                    transfer_id,
                    transfer.status,
                    transfer.sha256,
                    transfer.size_bytes,
                )
            )
        return WorkspaceSnapshotTransferAllocationResult(
            command.handoff_id, tuple(results)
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
    "AcknowledgeWorkspaceSnapshotCommand",
    "AllocateWorkspaceSnapshotTransfersCommand",
    "BindWorkspaceCommand",
    "CaptureFileRefCommand",
    "CreateRepositoryRefCommand",
    "FileRefResult",
    "RepositoryRefResult",
    "RegisterWorkspaceSnapshotCommand",
    "WorkspaceBindingResult",
    "WorkspaceGraphActor",
    "WorkspaceGraphService",
    "WorkspaceGraphServiceError",
    "WorkspaceSnapshotReceiptResult",
    "WorkspaceSnapshotTransferAllocation",
    "WorkspaceSnapshotTransferAllocationResult",
    "WorkspaceSnapshotTransferSpec",
    "WorkspaceSnapshotPullObject",
    "WorkspaceSnapshotPullPlan",
    "WorkspaceSnapshotResult",
    "normalize_relative_path",
    "normalize_remote_fingerprint",
]
