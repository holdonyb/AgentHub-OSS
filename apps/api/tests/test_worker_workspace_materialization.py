from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agenthub_worker.workspace_materialization import (
    WorkspaceMaterializationError,
    WorkspaceMaterializationRequest,
    materialize_attempt_workspace,
)


def _git(*args: str, cwd: Path) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


@pytest.fixture()
def clean_repository(tmp_path: Path) -> tuple[Path, str]:
    repository = tmp_path / "source"
    repository.mkdir()
    _git("init", cwd=repository)
    _git("config", "user.email", "worker@example.test", cwd=repository)
    _git("config", "user.name", "AgentHub Worker", cwd=repository)
    (repository / "README.md").write_text("baseline\n", encoding="utf-8")
    _git("add", "README.md", cwd=repository)
    _git("commit", "-m", "baseline", cwd=repository)
    return repository, _git("rev-parse", "HEAD", cwd=repository)


def test_write_attempt_gets_detached_isolated_worktree(
    tmp_path: Path, clean_repository: tuple[Path, str]
) -> None:
    source, base_commit = clean_repository
    result = materialize_attempt_workspace(
        WorkspaceMaterializationRequest(
            source_root=source,
            registered_roots=(tmp_path,),
            materialization_root=tmp_path / "attempts",
            materialization_key="wel_attempt_1",
            base_commit=base_commit,
            mode="isolated_write",
        )
    )

    assert result.path == (tmp_path / "attempts" / "wel_attempt_1").resolve()
    assert result.base_commit == base_commit
    assert result.sandbox_mode == "workspace-write"
    assert _git("rev-parse", "HEAD", cwd=result.path) == base_commit
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=result.path) == "HEAD"

    (result.path / "README.md").write_text("attempt change\n", encoding="utf-8")
    assert (source / "README.md").read_text(encoding="utf-8") == "baseline\n"


def test_review_attempt_gets_independent_checkout_and_read_only_sandbox(
    tmp_path: Path, clean_repository: tuple[Path, str]
) -> None:
    source, base_commit = clean_repository
    result = materialize_attempt_workspace(
        WorkspaceMaterializationRequest(
            source_root=source,
            registered_roots=(tmp_path,),
            materialization_root=tmp_path / "attempts",
            materialization_key="wel_review_1",
            base_commit=base_commit,
            mode="independent_review",
        )
    )

    assert result.path != source.resolve()
    assert result.sandbox_mode == "read-only"
    assert _git("rev-parse", "HEAD", cwd=result.path) == base_commit


@pytest.mark.parametrize(
    ("mutation", "error"),
    [
        ("dirty", "WORKSPACE_SOURCE_DIRTY"),
        ("base", "WORKSPACE_BASE_MISMATCH"),
        ("destination", "WORKSPACE_DESTINATION_EXISTS"),
    ],
)
def test_materialization_fails_closed_before_agent_start(
    tmp_path: Path,
    clean_repository: tuple[Path, str],
    mutation: str,
    error: str,
) -> None:
    source, base_commit = clean_repository
    destination_root = tmp_path / "attempts"
    if mutation == "dirty":
        (source / "dirty.txt").write_text("dirty", encoding="utf-8")
    elif mutation == "base":
        base_commit = "f" * 40
    elif mutation == "destination":
        (destination_root / "wel_conflict").mkdir(parents=True)

    with pytest.raises(WorkspaceMaterializationError, match=error):
        materialize_attempt_workspace(
            WorkspaceMaterializationRequest(
                source_root=source,
                registered_roots=(tmp_path,),
                materialization_root=destination_root,
                materialization_key="wel_conflict",
                base_commit=base_commit,
                mode="isolated_write",
            )
        )


def test_materialization_rejects_unregistered_source_and_unsafe_key(
    tmp_path: Path, clean_repository: tuple[Path, str]
) -> None:
    source, base_commit = clean_repository
    with pytest.raises(WorkspaceMaterializationError, match="WORKSPACE_ROOT_UNREGISTERED"):
        materialize_attempt_workspace(
            WorkspaceMaterializationRequest(
                source_root=source,
                registered_roots=(tmp_path / "somewhere-else",),
                materialization_root=tmp_path / "attempts",
                materialization_key="wel_attempt",
                base_commit=base_commit,
                mode="isolated_write",
            )
        )
    with pytest.raises(WorkspaceMaterializationError, match="WORKSPACE_KEY_INVALID"):
        materialize_attempt_workspace(
            WorkspaceMaterializationRequest(
                source_root=source,
                registered_roots=(tmp_path,),
                materialization_root=tmp_path / "attempts",
                materialization_key="../escape",
                base_commit=base_commit,
                mode="isolated_write",
            )
        )


def test_write_attempt_resume_reuses_only_matching_worktree_and_preserves_progress(
    tmp_path: Path, clean_repository: tuple[Path, str]
) -> None:
    source, base_commit = clean_repository
    initial = materialize_attempt_workspace(
        WorkspaceMaterializationRequest(
            source_root=source,
            registered_roots=(tmp_path,),
            materialization_root=tmp_path / "attempts",
            materialization_key="wel_resume",
            base_commit=base_commit,
            mode="isolated_write",
        )
    )
    (initial.path / "progress.txt").write_text("keep me", encoding="utf-8")

    resumed = materialize_attempt_workspace(
        WorkspaceMaterializationRequest(
            source_root=source,
            registered_roots=(tmp_path,),
            materialization_root=tmp_path / "attempts",
            materialization_key="wel_resume",
            base_commit=base_commit,
            mode="isolated_write",
            reuse_existing=True,
        )
    )

    assert resumed.path == initial.path
    assert (resumed.path / "progress.txt").read_text(encoding="utf-8") == "keep me"


def test_review_snapshot_resume_rejects_any_workspace_mutation(
    tmp_path: Path, clean_repository: tuple[Path, str]
) -> None:
    source, base_commit = clean_repository
    initial = materialize_attempt_workspace(
        WorkspaceMaterializationRequest(
            source_root=source,
            registered_roots=(tmp_path,),
            materialization_root=tmp_path / "attempts",
            materialization_key="wel_review_resume",
            base_commit=base_commit,
            mode="independent_review",
        )
    )
    (initial.path / "unexpected.txt").write_text("mutation", encoding="utf-8")

    with pytest.raises(
        WorkspaceMaterializationError, match="WORKSPACE_REVIEW_SNAPSHOT_DIRTY"
    ):
        materialize_attempt_workspace(
            WorkspaceMaterializationRequest(
                source_root=source,
                registered_roots=(tmp_path,),
                materialization_root=tmp_path / "attempts",
                materialization_key="wel_review_resume",
                base_commit=base_commit,
                mode="independent_review",
                reuse_existing=True,
            )
        )
