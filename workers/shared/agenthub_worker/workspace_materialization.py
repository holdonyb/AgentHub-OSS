from __future__ import annotations

import os
import re
import hashlib
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from agenthub_protocol.workspace_snapshot import (
    SnapshotObject,
    SnapshotObjectObservation,
    WorkspaceSnapshotEnvelope,
    WorkspaceSnapshotError,
    normalize_git_remote_fingerprint,
    parse_workspace_snapshot_manifest,
    verify_workspace_snapshot,
)


WorkspaceMaterializationMode = Literal["isolated_write", "independent_review"]
_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_COMMIT_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


class WorkspaceMaterializationError(ValueError):
    """A stable Worker-local workspace preparation failure."""


@dataclass(frozen=True)
class WorkspaceMaterializationRequest:
    source_root: Path
    registered_roots: tuple[Path, ...]
    materialization_root: Path
    materialization_key: str
    base_commit: str
    mode: WorkspaceMaterializationMode
    reuse_existing: bool = False

    def __post_init__(self) -> None:
        if not _KEY_RE.fullmatch(self.materialization_key):
            raise WorkspaceMaterializationError("WORKSPACE_KEY_INVALID")
        if not _COMMIT_RE.fullmatch(self.base_commit):
            raise WorkspaceMaterializationError("WORKSPACE_COMMIT_INVALID")
        if self.mode not in {"isolated_write", "independent_review"}:
            raise WorkspaceMaterializationError("WORKSPACE_MODE_INVALID")
        if type(self.reuse_existing) is not bool:
            raise WorkspaceMaterializationError("WORKSPACE_REUSE_INVALID")
        if not self.registered_roots:
            raise WorkspaceMaterializationError("WORKSPACE_ROOT_UNREGISTERED")


@dataclass(frozen=True)
class WorkspaceMaterializationResult:
    path: Path
    base_commit: str
    mode: WorkspaceMaterializationMode
    sandbox_mode: Literal["workspace-write", "read-only"]


@dataclass(frozen=True)
class WorkspaceSnapshotRestoreResult:
    path: Path
    manifest_sha256: str
    head_commit: str
    object_count: int


@dataclass(frozen=True)
class CapturedWorkspaceSnapshotObject:
    capture_id: str
    kind: Literal["commit_bundle", "patch_bundle", "untracked_file"]
    path: Path
    sha256: str
    size_bytes: int
    relative_path: str | None = None


@dataclass(frozen=True)
class WorkspaceSnapshotCaptureResult:
    source: Path
    output_dir: Path
    base_commit: str
    head_commit: str
    objects: tuple[CapturedWorkspaceSnapshotObject, ...]


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _run_git(
    source_root: Path,
    *args: str,
    failure_code: str,
    timeout_seconds: int = 30,
) -> str:
    environment = os.environ.copy()
    environment["GIT_TERMINAL_PROMPT"] = "0"
    try:
        completed = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", str(source_root), *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            env=environment,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorkspaceMaterializationError(failure_code) from exc
    if completed.returncode != 0:
        raise WorkspaceMaterializationError(failure_code)
    return completed.stdout.strip()


def _run_git_bytes(
    source_root: Path,
    *args: str,
    failure_code: str,
    timeout_seconds: int = 30,
) -> bytes:
    environment = os.environ.copy()
    environment["GIT_TERMINAL_PROMPT"] = "0"
    try:
        completed = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", str(source_root), *args],
            check=False,
            capture_output=True,
            timeout=timeout_seconds,
            env=environment,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorkspaceMaterializationError(failure_code) from exc
    if completed.returncode != 0:
        raise WorkspaceMaterializationError(failure_code)
    return completed.stdout


def _resolved_git_path(repository_root: Path, value: str) -> Path:
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = repository_root / candidate
    try:
        return candidate.resolve(strict=True)
    except OSError as exc:
        raise WorkspaceMaterializationError("WORKSPACE_REPOSITORY_INVALID") from exc


def materialize_attempt_workspace(
    request: WorkspaceMaterializationRequest,
) -> WorkspaceMaterializationResult:
    try:
        source_root = request.source_root.resolve(strict=True)
    except OSError as exc:
        raise WorkspaceMaterializationError("WORKSPACE_SOURCE_MISSING") from exc
    registered_roots = tuple(root.resolve(strict=False) for root in request.registered_roots)
    if not any(_is_within(source_root, root) for root in registered_roots):
        raise WorkspaceMaterializationError("WORKSPACE_ROOT_UNREGISTERED")

    repository_root_text = _run_git(
        source_root,
        "rev-parse",
        "--show-toplevel",
        failure_code="WORKSPACE_REPOSITORY_INVALID",
    )
    try:
        repository_root = Path(repository_root_text).resolve(strict=True)
    except OSError as exc:
        raise WorkspaceMaterializationError("WORKSPACE_REPOSITORY_INVALID") from exc
    if repository_root != source_root:
        raise WorkspaceMaterializationError("WORKSPACE_REPOSITORY_ROOT_MISMATCH")

    observed_head = _run_git(
        source_root,
        "rev-parse",
        "HEAD",
        failure_code="WORKSPACE_REPOSITORY_INVALID",
    ).lower()
    if observed_head != request.base_commit:
        raise WorkspaceMaterializationError("WORKSPACE_BASE_MISMATCH")
    dirty = _run_git(
        source_root,
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
        failure_code="WORKSPACE_STATUS_UNAVAILABLE",
    )
    if dirty:
        raise WorkspaceMaterializationError("WORKSPACE_SOURCE_DIRTY")
    _run_git(
        source_root,
        "cat-file",
        "-e",
        f"{request.base_commit}^{{commit}}",
        failure_code="WORKSPACE_BASE_MISMATCH",
    )

    materialization_root = request.materialization_root.resolve(strict=False)
    if _is_within(materialization_root, source_root):
        raise WorkspaceMaterializationError("WORKSPACE_DESTINATION_INVALID")
    destination = (materialization_root / request.materialization_key).resolve(strict=False)
    if destination.parent != materialization_root:
        raise WorkspaceMaterializationError("WORKSPACE_KEY_INVALID")
    if destination.exists():
        if not request.reuse_existing:
            raise WorkspaceMaterializationError("WORKSPACE_DESTINATION_EXISTS")
        if destination.is_symlink() or not destination.is_dir():
            raise WorkspaceMaterializationError("WORKSPACE_DESTINATION_CONFLICT")
        existing_root_text = _run_git(
            destination,
            "rev-parse",
            "--show-toplevel",
            failure_code="WORKSPACE_DESTINATION_CONFLICT",
        )
        try:
            existing_root = Path(existing_root_text).resolve(strict=True)
        except OSError as exc:
            raise WorkspaceMaterializationError(
                "WORKSPACE_DESTINATION_CONFLICT"
            ) from exc
        if existing_root != destination:
            raise WorkspaceMaterializationError("WORKSPACE_DESTINATION_CONFLICT")
        source_common = _resolved_git_path(
            source_root,
            _run_git(
                source_root,
                "rev-parse",
                "--git-common-dir",
                failure_code="WORKSPACE_REPOSITORY_INVALID",
            ),
        )
        destination_common = _resolved_git_path(
            destination,
            _run_git(
                destination,
                "rev-parse",
                "--git-common-dir",
                failure_code="WORKSPACE_DESTINATION_CONFLICT",
            ),
        )
        if destination_common != source_common:
            raise WorkspaceMaterializationError("WORKSPACE_DESTINATION_CONFLICT")
        _run_git(
            destination,
            "merge-base",
            "--is-ancestor",
            request.base_commit,
            "HEAD",
            failure_code="WORKSPACE_BASE_MISMATCH",
        )
        if request.mode == "independent_review":
            review_head = _run_git(
                destination,
                "rev-parse",
                "HEAD",
                failure_code="WORKSPACE_DESTINATION_CONFLICT",
            ).lower()
            review_dirty = _run_git(
                destination,
                "status",
                "--porcelain=v1",
                "--untracked-files=all",
                failure_code="WORKSPACE_STATUS_UNAVAILABLE",
            )
            if review_head != request.base_commit or review_dirty:
                raise WorkspaceMaterializationError(
                    "WORKSPACE_REVIEW_SNAPSHOT_DIRTY"
                )
        return WorkspaceMaterializationResult(
            path=destination,
            base_commit=request.base_commit,
            mode=request.mode,
            sandbox_mode=(
                "workspace-write"
                if request.mode == "isolated_write"
                else "read-only"
            ),
        )
    materialization_root.mkdir(parents=True, exist_ok=True)
    if materialization_root.resolve(strict=True) != destination.parent:
        raise WorkspaceMaterializationError("WORKSPACE_DESTINATION_INVALID")

    _run_git(
        source_root,
        "worktree",
        "add",
        "--detach",
        str(destination),
        request.base_commit,
        failure_code="WORKSPACE_MATERIALIZATION_FAILED",
        timeout_seconds=120,
    )
    materialized_head = _run_git(
        destination,
        "rev-parse",
        "HEAD",
        failure_code="WORKSPACE_MATERIALIZATION_FAILED",
    ).lower()
    if materialized_head != request.base_commit:
        raise WorkspaceMaterializationError("WORKSPACE_MATERIALIZATION_MISMATCH")

    return WorkspaceMaterializationResult(
        path=destination,
        base_commit=request.base_commit,
        mode=request.mode,
        sandbox_mode=(
            "workspace-write" if request.mode == "isolated_write" else "read-only"
        ),
    )


def _hash_snapshot_object(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


@contextmanager
def _workspace_snapshot_capture_lock(source: Path, *, timeout_seconds: float = 30.0):
    """Serialize captures for one local workspace across worker processes."""
    identity = str(source.resolve(strict=False)).casefold().encode("utf-8")
    lock_root = Path(tempfile.gettempdir()) / "agenthub-workspace-snapshot-locks"
    lock_root.mkdir(parents=True, exist_ok=True)
    lock_path = lock_root / f"{hashlib.sha256(identity).hexdigest()}.lock"
    stream = lock_path.open("a+b")
    if stream.tell() == 0:
        stream.write(b"\0")
        stream.flush()
    deadline = time.monotonic() + timeout_seconds
    acquired = False
    try:
        while not acquired:
            try:
                if os.name == "nt":
                    import msvcrt

                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise WorkspaceMaterializationError(
                        "WORKSPACE_SNAPSHOT_CAPTURE_BUSY"
                    ) from exc
                time.sleep(0.05)
        yield
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt

                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        stream.close()


def capture_workspace_snapshot(
    *,
    source: Path,
    output_dir: Path,
    base_commit: str,
    max_objects: int = 4096,
    max_total_bytes: int = 1024 * 1024 * 1024,
) -> WorkspaceSnapshotCaptureResult:
    with _workspace_snapshot_capture_lock(source):
        return _capture_workspace_snapshot_unlocked(
            source=source,
            output_dir=output_dir,
            base_commit=base_commit,
            max_objects=max_objects,
            max_total_bytes=max_total_bytes,
        )


def _capture_workspace_snapshot_unlocked(
    *,
    source: Path,
    output_dir: Path,
    base_commit: str,
    max_objects: int = 4096,
    max_total_bytes: int = 1024 * 1024 * 1024,
) -> WorkspaceSnapshotCaptureResult:
    if (
        not _COMMIT_RE.fullmatch(base_commit)
        or type(max_objects) is not int
        or type(max_total_bytes) is not int
        or min(max_objects, max_total_bytes) < 1
    ):
        raise WorkspaceMaterializationError("WORKSPACE_SNAPSHOT_CAPTURE_INVALID")
    try:
        root = source.resolve(strict=True)
        output_parent = output_dir.parent.resolve(strict=True)
        capture_root = (output_parent / output_dir.name).resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise WorkspaceMaterializationError("WORKSPACE_SNAPSHOT_CAPTURE_INVALID") from exc
    if (
        not root.is_dir()
        or not (root / ".git").is_file()
        or output_dir.exists()
        or _is_within(capture_root, root)
    ):
        raise WorkspaceMaterializationError("WORKSPACE_SNAPSHOT_CAPTURE_INVALID")
    repository_root = _run_git(
        root,
        "rev-parse",
        "--show-toplevel",
        failure_code="WORKSPACE_REPOSITORY_INVALID",
    )
    try:
        if Path(repository_root).resolve(strict=True) != root:
            raise WorkspaceMaterializationError("WORKSPACE_REPOSITORY_ROOT_MISMATCH")
    except OSError as exc:
        raise WorkspaceMaterializationError("WORKSPACE_REPOSITORY_INVALID") from exc
    if _run_git(
        root,
        "branch",
        "--show-current",
        failure_code="WORKSPACE_REPOSITORY_INVALID",
    ):
        raise WorkspaceMaterializationError("WORKSPACE_DESTINATION_NOT_ISOLATED")
    head_commit = _run_git(
        root, "rev-parse", "HEAD", failure_code="WORKSPACE_REPOSITORY_INVALID"
    ).lower()
    try:
        _run_git(
            root,
            "cat-file",
            "-e",
            f"{base_commit}^{{commit}}",
            failure_code="WORKSPACE_SNAPSHOT_HEAD_NOT_DESCENDANT",
        )
        _run_git(
            root,
            "merge-base",
            "--is-ancestor",
            base_commit,
            head_commit,
            failure_code="WORKSPACE_SNAPSHOT_HEAD_NOT_DESCENDANT",
        )
    except WorkspaceMaterializationError:
        raise

    capture_root.mkdir()
    try:
        objects: list[CapturedWorkspaceSnapshotObject] = []
        commit_bundle = capture_root / "commit.bundle"
        _run_git(
            root,
            "bundle",
            "create",
            str(commit_bundle),
            "HEAD",
            failure_code="WORKSPACE_SNAPSHOT_CAPTURE_FAILED",
            timeout_seconds=120,
        )
        commit_size, commit_sha256 = _hash_snapshot_object(commit_bundle)
        objects.append(
            CapturedWorkspaceSnapshotObject(
                "commit-bundle",
                "commit_bundle",
                commit_bundle,
                commit_sha256,
                commit_size,
            )
        )

        patch_bytes = _run_git_bytes(
            root,
            "diff",
            "--binary",
            "HEAD",
            "--",
            failure_code="WORKSPACE_SNAPSHOT_CAPTURE_FAILED",
            timeout_seconds=120,
        )
        if patch_bytes:
            patch_bundle = capture_root / "working-tree.patch"
            patch_bundle.write_bytes(patch_bytes)
            patch_size, patch_sha256 = _hash_snapshot_object(patch_bundle)
            objects.append(
                CapturedWorkspaceSnapshotObject(
                    "working-tree-patch",
                    "patch_bundle",
                    patch_bundle,
                    patch_sha256,
                    patch_size,
                )
            )

        raw_untracked = _run_git_bytes(
            root,
            "ls-files",
            "--others",
            "--exclude-standard",
            "-z",
            failure_code="WORKSPACE_SNAPSHOT_CAPTURE_FAILED",
        )
        try:
            untracked_paths = sorted(
                (item.decode("utf-8") for item in raw_untracked.split(b"\0") if item),
                key=str.casefold,
            )
        except UnicodeDecodeError as exc:
            raise WorkspaceMaterializationError(
                "WORKSPACE_SNAPSHOT_UNTRACKED_INVALID"
            ) from exc
        portable_keys: set[str] = set()
        blobs = capture_root / "untracked"
        for index, relative_path in enumerate(untracked_paths):
            capture_id = f"untracked-{hashlib.sha256(relative_path.encode('utf-8')).hexdigest()[:24]}"
            try:
                portable = SnapshotObject(
                    object_id=capture_id,
                    kind="untracked_file",
                    sha256="0" * 64,
                    size_bytes=0,
                    relative_path=relative_path,
                    file_ref_id="capture-pending",
                ).relative_path
            except WorkspaceSnapshotError as exc:
                raise WorkspaceMaterializationError(
                    "WORKSPACE_SNAPSHOT_UNTRACKED_INVALID"
                ) from exc
            assert portable is not None
            portable_key = portable.casefold()
            if portable_key in portable_keys:
                raise WorkspaceMaterializationError(
                    "WORKSPACE_SNAPSHOT_UNTRACKED_INVALID"
                )
            portable_keys.add(portable_key)
            candidate = root
            for component in portable.split("/"):
                candidate = candidate / component
                if candidate.is_symlink():
                    raise WorkspaceMaterializationError(
                        "WORKSPACE_SNAPSHOT_UNTRACKED_INVALID"
                    )
            try:
                resolved = candidate.resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise WorkspaceMaterializationError(
                    "WORKSPACE_SNAPSHOT_UNTRACKED_INVALID"
                ) from exc
            if not _is_within(resolved, root) or not resolved.is_file():
                raise WorkspaceMaterializationError(
                    "WORKSPACE_SNAPSHOT_UNTRACKED_INVALID"
                )
            blobs.mkdir(exist_ok=True)
            blob = blobs / f"{index:04d}-{capture_id}.blob"
            shutil.copyfile(resolved, blob)
            size_bytes, sha256 = _hash_snapshot_object(blob)
            objects.append(
                CapturedWorkspaceSnapshotObject(
                    capture_id,
                    "untracked_file",
                    blob,
                    sha256,
                    size_bytes,
                    portable,
                )
            )

        if len(objects) > max_objects or sum(item.size_bytes for item in objects) > max_total_bytes:
            raise WorkspaceMaterializationError("WORKSPACE_SNAPSHOT_LIMIT_EXCEEDED")
        final_head = _run_git(
            root, "rev-parse", "HEAD", failure_code="WORKSPACE_REPOSITORY_INVALID"
        ).lower()
        final_patch = _run_git_bytes(
            root,
            "diff",
            "--binary",
            "HEAD",
            "--",
            failure_code="WORKSPACE_SNAPSHOT_CAPTURE_FAILED",
            timeout_seconds=120,
        )
        final_untracked = _run_git_bytes(
            root,
            "ls-files",
            "--others",
            "--exclude-standard",
            "-z",
            failure_code="WORKSPACE_SNAPSHOT_CAPTURE_FAILED",
        )
        if (
            final_head != head_commit
            or final_patch != patch_bytes
            or final_untracked != raw_untracked
        ):
            raise WorkspaceMaterializationError("WORKSPACE_SNAPSHOT_CAPTURE_CHANGED")
        for item in objects:
            if item.kind != "untracked_file" or item.relative_path is None:
                continue
            candidate = root / item.relative_path
            if candidate.is_symlink():
                raise WorkspaceMaterializationError(
                    "WORKSPACE_SNAPSHOT_CAPTURE_CHANGED"
                )
            try:
                observed_size, observed_sha256 = _hash_snapshot_object(candidate)
            except OSError as exc:
                raise WorkspaceMaterializationError(
                    "WORKSPACE_SNAPSHOT_CAPTURE_CHANGED"
                ) from exc
            if observed_size != item.size_bytes or observed_sha256 != item.sha256:
                raise WorkspaceMaterializationError(
                    "WORKSPACE_SNAPSHOT_CAPTURE_CHANGED"
                )
        return WorkspaceSnapshotCaptureResult(
            root,
            capture_root,
            base_commit,
            head_commit,
            tuple(objects),
        )
    except Exception:
        shutil.rmtree(capture_root, ignore_errors=True)
        raise


def _resolve_snapshot_target(root: Path, relative_path: str) -> Path:
    try:
        target = (root / relative_path).resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise WorkspaceMaterializationError(
            "WORKSPACE_SNAPSHOT_UNTRACKED_CONFLICT"
        ) from exc
    if not _is_within(target, root) or target.exists():
        raise WorkspaceMaterializationError("WORKSPACE_SNAPSHOT_UNTRACKED_CONFLICT")
    return target


def _verify_restored_workspace_snapshot(
    root: Path,
    *,
    patch_path: Path | None,
    untracked_objects: list[SnapshotObject],
) -> None:
    observed_patch = _run_git_bytes(
        root,
        "diff",
        "--binary",
        "HEAD",
        "--",
        failure_code="WORKSPACE_STATUS_UNAVAILABLE",
        timeout_seconds=120,
    )
    expected_patch = b"" if patch_path is None else patch_path.read_bytes()
    if observed_patch != expected_patch:
        raise WorkspaceMaterializationError("WORKSPACE_SNAPSHOT_RESTORE_CONFLICT")
    raw_untracked = _run_git_bytes(
        root,
        "ls-files",
        "--others",
        "--exclude-standard",
        "-z",
        failure_code="WORKSPACE_STATUS_UNAVAILABLE",
    )
    raw_ignored = _run_git_bytes(
        root,
        "ls-files",
        "--others",
        "--ignored",
        "--exclude-standard",
        "-z",
        failure_code="WORKSPACE_STATUS_UNAVAILABLE",
    )
    try:
        observed_untracked = {
            item.decode("utf-8") for item in raw_untracked.split(b"\0") if item
        }
    except UnicodeDecodeError as exc:
        raise WorkspaceMaterializationError(
            "WORKSPACE_SNAPSHOT_RESTORE_CONFLICT"
        ) from exc
    expected_untracked = {str(item.relative_path) for item in untracked_objects}
    if raw_ignored or observed_untracked != expected_untracked:
        raise WorkspaceMaterializationError("WORKSPACE_SNAPSHOT_RESTORE_CONFLICT")
    for item in untracked_objects:
        candidate = root
        for component in str(item.relative_path).split("/"):
            candidate = candidate / component
            if candidate.is_symlink():
                raise WorkspaceMaterializationError(
                    "WORKSPACE_SNAPSHOT_RESTORE_CONFLICT"
                )
        try:
            target = candidate.resolve(strict=True)
            if not _is_within(target, root) or not target.is_file():
                raise OSError
            size_bytes, sha256 = _hash_snapshot_object(target)
        except (OSError, RuntimeError) as exc:
            raise WorkspaceMaterializationError(
                "WORKSPACE_SNAPSHOT_RESTORE_CONFLICT"
            ) from exc
        if size_bytes != item.size_bytes or sha256 != item.sha256:
            raise WorkspaceMaterializationError(
                "WORKSPACE_SNAPSHOT_RESTORE_CONFLICT"
            )


def restore_workspace_snapshot(
    *,
    envelope: WorkspaceSnapshotEnvelope,
    expected_manifest_sha256: str,
    destination: Path,
    object_paths: dict[str, Path],
) -> WorkspaceSnapshotRestoreResult:
    try:
        trusted_envelope = parse_workspace_snapshot_manifest(
            envelope.canonical_json,
            expected_manifest_sha256=expected_manifest_sha256,
        )
    except WorkspaceSnapshotError as exc:
        raise WorkspaceMaterializationError(str(exc)) from exc
    if trusted_envelope != envelope:
        raise WorkspaceMaterializationError("WORKSPACE_SNAPSHOT_MANIFEST_MISMATCH")
    try:
        root = destination.resolve(strict=True)
    except OSError as exc:
        raise WorkspaceMaterializationError("WORKSPACE_DESTINATION_INVALID") from exc
    if not root.is_dir() or not (root / ".git").is_file():
        raise WorkspaceMaterializationError("WORKSPACE_DESTINATION_NOT_ISOLATED")
    repository_root = _run_git(
        root,
        "rev-parse",
        "--show-toplevel",
        failure_code="WORKSPACE_REPOSITORY_INVALID",
    )
    try:
        if Path(repository_root).resolve(strict=True) != root:
            raise WorkspaceMaterializationError("WORKSPACE_REPOSITORY_ROOT_MISMATCH")
    except OSError as exc:
        raise WorkspaceMaterializationError("WORKSPACE_REPOSITORY_INVALID") from exc
    if _run_git(
        root,
        "branch",
        "--show-current",
        failure_code="WORKSPACE_REPOSITORY_INVALID",
    ):
        raise WorkspaceMaterializationError("WORKSPACE_DESTINATION_NOT_ISOLATED")
    remote_names = _run_git(
        root,
        "remote",
        failure_code="WORKSPACE_SNAPSHOT_REPOSITORY_MISMATCH",
    ).splitlines()
    matching_remote = False
    for remote_name in remote_names:
        remote_url = _run_git(
            root,
            "remote",
            "get-url",
            remote_name,
            failure_code="WORKSPACE_SNAPSHOT_REPOSITORY_MISMATCH",
        )
        try:
            fingerprint = normalize_git_remote_fingerprint(remote_url)
        except WorkspaceSnapshotError:
            continue
        if fingerprint == envelope.remote_fingerprint:
            matching_remote = True
            break
    if not matching_remote:
        raise WorkspaceMaterializationError("WORKSPACE_SNAPSHOT_REPOSITORY_MISMATCH")
    observed_head = _run_git(
        root, "rev-parse", "HEAD", failure_code="WORKSPACE_REPOSITORY_INVALID"
    ).lower()
    status = _run_git(
        root,
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
        failure_code="WORKSPACE_STATUS_UNAVAILABLE",
    )
    ignored = _run_git_bytes(
        root,
        "ls-files",
        "--others",
        "--ignored",
        "--exclude-standard",
        "-z",
        failure_code="WORKSPACE_STATUS_UNAVAILABLE",
    )
    clean_base = observed_head == envelope.base_commit and not status and not ignored
    replay_candidate = observed_head == envelope.head_commit and not clean_base
    if not clean_base and not replay_candidate:
        raise WorkspaceMaterializationError("WORKSPACE_SNAPSHOT_BASE_MISMATCH")
    expected_ids = {item.object_id for item in envelope.objects}
    if set(object_paths) != expected_ids:
        raise WorkspaceMaterializationError("WORKSPACE_SNAPSHOT_OBJECT_SET_MISMATCH")

    observations: list[SnapshotObjectObservation] = []
    resolved_paths: dict[str, Path] = {}
    for item in envelope.objects:
        try:
            path = object_paths[item.object_id].resolve(strict=True)
            if not path.is_file():
                raise OSError
            size_bytes, sha256 = _hash_snapshot_object(path)
        except OSError as exc:
            raise WorkspaceMaterializationError("WORKSPACE_SNAPSHOT_INCOMPLETE") from exc
        resolved_paths[item.object_id] = path
        observations.append(
            SnapshotObjectObservation(
                object_id=item.object_id,
                sha256=sha256,
                size_bytes=size_bytes,
                complete=True,
            )
        )
    try:
        verify_workspace_snapshot(
            envelope,
            observed_manifest_sha256=expected_manifest_sha256,
            receiver_base_commit=envelope.base_commit,
            observations=tuple(observations),
        )
    except WorkspaceSnapshotError as exc:
        raise WorkspaceMaterializationError(str(exc)) from exc

    commit_bundle = next(
        item for item in envelope.objects if item.kind == "commit_bundle"
    )
    patch_bundle = next(
        (item for item in envelope.objects if item.kind == "patch_bundle"), None
    )
    untracked = [item for item in envelope.objects if item.kind == "untracked_file"]
    bundle_path = resolved_paths[commit_bundle.object_id]
    _run_git(
        root,
        "bundle",
        "verify",
        str(bundle_path),
        failure_code="WORKSPACE_SNAPSHOT_BUNDLE_INVALID",
        timeout_seconds=120,
    )
    if replay_candidate:
        _run_git(
            root,
            "merge-base",
            "--is-ancestor",
            envelope.base_commit,
            envelope.head_commit,
            failure_code="WORKSPACE_SNAPSHOT_HEAD_NOT_DESCENDANT",
        )
        _verify_restored_workspace_snapshot(
            root,
            patch_path=(
                None
                if patch_bundle is None
                else resolved_paths[patch_bundle.object_id]
            ),
            untracked_objects=untracked,
        )
        return WorkspaceSnapshotRestoreResult(
            path=root,
            manifest_sha256=envelope.manifest_sha256,
            head_commit=envelope.head_commit,
            object_count=len(envelope.objects),
        )
    for item in untracked:
        _resolve_snapshot_target(root, str(item.relative_path))

    _run_git(
        root,
        "fetch",
        "--no-tags",
        str(bundle_path),
        "HEAD",
        failure_code="WORKSPACE_SNAPSHOT_BUNDLE_INVALID",
        timeout_seconds=120,
    )
    fetched_head = _run_git(
        root,
        "rev-parse",
        "FETCH_HEAD",
        failure_code="WORKSPACE_SNAPSHOT_BUNDLE_INVALID",
    ).lower()
    if fetched_head != envelope.head_commit:
        raise WorkspaceMaterializationError("WORKSPACE_SNAPSHOT_HEAD_MISMATCH")
    _run_git(
        root,
        "merge-base",
        "--is-ancestor",
        envelope.base_commit,
        envelope.head_commit,
        failure_code="WORKSPACE_SNAPSHOT_HEAD_NOT_DESCENDANT",
    )

    rollback_needed = False
    try:
        rollback_needed = True
        _run_git(
            root,
            "checkout",
            "--detach",
            envelope.head_commit,
            failure_code="WORKSPACE_SNAPSHOT_RESTORE_FAILED",
            timeout_seconds=120,
        )
        if patch_bundle is not None:
            patch_path = resolved_paths[patch_bundle.object_id]
            _run_git(
                root,
                "apply",
                "--check",
                "--binary",
                str(patch_path),
                failure_code="WORKSPACE_SNAPSHOT_PATCH_INVALID",
                timeout_seconds=120,
            )
            _run_git(
                root,
                "apply",
                "--binary",
                str(patch_path),
                failure_code="WORKSPACE_SNAPSHOT_RESTORE_FAILED",
                timeout_seconds=120,
            )
        for item in untracked:
            target = _resolve_snapshot_target(root, str(item.relative_path))
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(resolved_paths[item.object_id], target)
    except (OSError, WorkspaceMaterializationError) as exc:
        if rollback_needed:
            try:
                _run_git(
                    root,
                    "reset",
                    "--hard",
                    envelope.base_commit,
                    failure_code="WORKSPACE_SNAPSHOT_ROLLBACK_FAILED",
                )
                _run_git(
                    root,
                    "clean",
                    "-fdx",
                    failure_code="WORKSPACE_SNAPSHOT_ROLLBACK_FAILED",
                )
            except WorkspaceMaterializationError as rollback_error:
                raise WorkspaceMaterializationError(
                    "WORKSPACE_SNAPSHOT_ROLLBACK_FAILED"
                ) from exc
        if isinstance(exc, WorkspaceMaterializationError):
            raise
        raise WorkspaceMaterializationError("WORKSPACE_SNAPSHOT_RESTORE_FAILED") from exc

    return WorkspaceSnapshotRestoreResult(
        path=root,
        manifest_sha256=envelope.manifest_sha256,
        head_commit=envelope.head_commit,
        object_count=len(envelope.objects),
    )


__all__ = [
    "CapturedWorkspaceSnapshotObject",
    "WorkspaceMaterializationError",
    "WorkspaceMaterializationMode",
    "WorkspaceMaterializationRequest",
    "WorkspaceMaterializationResult",
    "WorkspaceSnapshotCaptureResult",
    "WorkspaceSnapshotRestoreResult",
    "capture_workspace_snapshot",
    "materialize_attempt_workspace",
    "restore_workspace_snapshot",
]
