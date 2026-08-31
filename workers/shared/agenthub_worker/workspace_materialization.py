from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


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
            ["git", "-C", str(source_root), *args],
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


__all__ = [
    "WorkspaceMaterializationError",
    "WorkspaceMaterializationMode",
    "WorkspaceMaterializationRequest",
    "WorkspaceMaterializationResult",
    "materialize_attempt_workspace",
]
