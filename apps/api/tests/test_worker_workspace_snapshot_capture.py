from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from agenthub_worker import workspace_materialization


def _git(*args: str, cwd: Path) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return completed.stdout.strip()


def _capture_fixture(tmp_path: Path) -> tuple[Path, str]:
    repository = tmp_path / "repository"
    repository.mkdir()
    _git("init", cwd=repository)
    _git("config", "user.email", "worker@example.test", cwd=repository)
    _git("config", "user.name", "AgentHub Worker", cwd=repository)
    (repository / ".gitignore").write_text("ignored.secret\n", encoding="utf-8")
    (repository / "README.md").write_text("base\n", encoding="utf-8")
    _git("add", ".gitignore", "README.md", cwd=repository)
    _git("commit", "-m", "base", cwd=repository)
    base_commit = _git("rev-parse", "HEAD", cwd=repository)

    attempt = tmp_path / "attempt"
    _git("worktree", "add", "--detach", str(attempt), base_commit, cwd=repository)
    (attempt / "README.md").write_text("committed\n", encoding="utf-8")
    _git("add", "README.md", cwd=attempt)
    _git("commit", "-m", "implementation", cwd=attempt)
    (attempt / "README.md").write_text("committed\npatched\n", encoding="utf-8")
    report = attempt / "reports" / "result.txt"
    report.parent.mkdir()
    report.write_text("verified\n", encoding="utf-8")
    (attempt / "ignored.secret").write_text("must not leave this worker\n", encoding="utf-8")
    return attempt, base_commit


def test_source_captures_commit_patch_and_untracked_objects_without_ignored_files(
    tmp_path: Path,
) -> None:
    attempt, base_commit = _capture_fixture(tmp_path)

    result = workspace_materialization.capture_workspace_snapshot(
        source=attempt,
        output_dir=tmp_path / "capture",
        base_commit=base_commit,
    )

    assert result.base_commit == base_commit
    assert result.head_commit == _git("rev-parse", "HEAD", cwd=attempt)
    assert [item.kind for item in result.objects] == [
        "commit_bundle",
        "patch_bundle",
        "untracked_file",
    ]
    commit_bundle, patch_bundle, untracked = result.objects
    assert commit_bundle.capture_id == "commit-bundle"
    assert _git("bundle", "verify", str(commit_bundle.path), cwd=attempt)
    assert b"patched" in patch_bundle.path.read_bytes()
    assert untracked.relative_path == "reports/result.txt"
    assert untracked.path.read_text(encoding="utf-8") == "verified\n"
    assert all(item.path.is_file() for item in result.objects)
    assert all(item.size_bytes == item.path.stat().st_size for item in result.objects)
    assert all(
        item.sha256 == hashlib.sha256(item.path.read_bytes()).hexdigest()
        for item in result.objects
    )
    assert "ignored.secret" not in {item.relative_path for item in result.objects}


def test_source_omits_empty_patch_object(tmp_path: Path) -> None:
    attempt, base_commit = _capture_fixture(tmp_path)
    _git("checkout", "--", "README.md", cwd=attempt)

    result = workspace_materialization.capture_workspace_snapshot(
        source=attempt,
        output_dir=tmp_path / "capture",
        base_commit=base_commit,
    )

    assert [item.kind for item in result.objects] == [
        "commit_bundle",
        "untracked_file",
    ]


@pytest.mark.parametrize(
    "source_kind,expected_error",
    [
        pytest.param("main", "WORKSPACE_SNAPSHOT_CAPTURE_INVALID", id="main-checkout"),
        pytest.param("attached", "WORKSPACE_DESTINATION_NOT_ISOLATED", id="attached-worktree"),
    ],
)
def test_source_capture_requires_detached_linked_worktree(
    tmp_path: Path, source_kind: str, expected_error: str,
) -> None:
    attempt, base_commit = _capture_fixture(tmp_path)
    source = tmp_path / "repository" if source_kind == "main" else attempt
    if source_kind == "attached":
        _git("checkout", "-b", "synthetic-attached", cwd=attempt)
    original_head = _git("rev-parse", "HEAD", cwd=source)
    original_readme = (source / "README.md").read_bytes()

    with pytest.raises(workspace_materialization.WorkspaceMaterializationError, match=expected_error):
        workspace_materialization.capture_workspace_snapshot(
            source=source, output_dir=tmp_path / "capture", base_commit=base_commit,
        )

    assert not (tmp_path / "capture").exists()
    assert _git("rev-parse", "HEAD", cwd=source) == original_head
    assert (source / "README.md").read_bytes() == original_readme


def test_source_rejects_head_unrelated_to_declared_base(tmp_path: Path) -> None:
    attempt, _base_commit = _capture_fixture(tmp_path)
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    _git("init", cwd=unrelated)
    _git("config", "user.email", "worker@example.test", cwd=unrelated)
    _git("config", "user.name", "AgentHub Worker", cwd=unrelated)
    (unrelated / "other.txt").write_text("unrelated\n", encoding="utf-8")
    _git("add", "other.txt", cwd=unrelated)
    _git("commit", "-m", "unrelated", cwd=unrelated)

    with pytest.raises(
        workspace_materialization.WorkspaceMaterializationError,
        match="WORKSPACE_SNAPSHOT_HEAD_NOT_DESCENDANT",
    ):
        workspace_materialization.capture_workspace_snapshot(
            source=attempt,
            output_dir=tmp_path / "capture",
            base_commit=_git("rev-parse", "HEAD", cwd=unrelated),
        )

    assert not (tmp_path / "capture").exists()


def test_source_rejects_untracked_symlink_escape(tmp_path: Path) -> None:
    attempt, base_commit = _capture_fixture(tmp_path)
    outside = tmp_path / "outside.secret"
    outside.write_text("private\n", encoding="utf-8")
    link = attempt / "outside-link.txt"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is unavailable")

    with pytest.raises(
        workspace_materialization.WorkspaceMaterializationError,
        match="WORKSPACE_SNAPSHOT_UNTRACKED_INVALID",
    ):
        workspace_materialization.capture_workspace_snapshot(
            source=attempt,
            output_dir=tmp_path / "capture",
            base_commit=base_commit,
        )

    assert not (tmp_path / "capture").exists()


def test_source_rejects_workspace_drift_during_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt, base_commit = _capture_fixture(tmp_path)
    original_run_git_bytes = workspace_materialization._run_git_bytes
    mutated = False

    def mutate_after_untracked_scan(root: Path, *args: str, **kwargs) -> bytes:
        nonlocal mutated
        result = original_run_git_bytes(root, *args, **kwargs)
        if not mutated and args[:2] == ("ls-files", "--others"):
            (attempt / "README.md").write_text(
                "changed while capture was running\n", encoding="utf-8"
            )
            mutated = True
        return result

    monkeypatch.setattr(
        workspace_materialization, "_run_git_bytes", mutate_after_untracked_scan
    )

    with pytest.raises(
        workspace_materialization.WorkspaceMaterializationError,
        match="WORKSPACE_SNAPSHOT_CAPTURE_CHANGED",
    ):
        workspace_materialization.capture_workspace_snapshot(
            source=attempt,
            output_dir=tmp_path / "capture",
            base_commit=base_commit,
        )

    assert not (tmp_path / "capture").exists()
