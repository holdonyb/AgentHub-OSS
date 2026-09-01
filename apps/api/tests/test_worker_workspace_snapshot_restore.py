from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

from agenthub_protocol.workspace_snapshot import (
    SnapshotObject,
    build_workspace_snapshot_manifest,
    normalize_git_remote_fingerprint,
)
from agenthub_worker import workspace_materialization


def _git(*args: str, cwd: Path) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return completed.stdout.strip()


def _snapshot_fixture(tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    _git("init", cwd=source)
    _git("config", "user.email", "worker@example.test", cwd=source)
    _git("config", "user.name", "AgentHub Worker", cwd=source)
    remote_url = "https://github.com/agenthub/agenthub-oss.git"
    _git("remote", "add", "origin", remote_url, cwd=source)
    (source / "README.md").write_text("base\n", encoding="utf-8")
    _git("add", "README.md", cwd=source)
    _git("commit", "-m", "base", cwd=source)
    base_commit = _git("rev-parse", "HEAD", cwd=source)

    destination = tmp_path / "destination"
    _git("worktree", "add", "--detach", str(destination), base_commit, cwd=source)
    (source / "README.md").write_text("committed\n", encoding="utf-8")
    _git("add", "README.md", cwd=source)
    _git("commit", "-m", "implementation", cwd=source)
    head_commit = _git("rev-parse", "HEAD", cwd=source)
    (source / "README.md").write_text("committed\npatched\n", encoding="utf-8")
    report = source / "reports" / "result.txt"
    report.parent.mkdir()
    report.write_text("verified\n", encoding="utf-8")

    bundle = tmp_path / "commit.bundle"
    _git("bundle", "create", str(bundle), "HEAD", cwd=source)
    patch = tmp_path / "working.patch"
    patch.write_bytes(
        subprocess.run(
            ["git", "diff", "--binary"],
            cwd=source,
            check=True,
            capture_output=True,
        ).stdout
    )
    objects = (
        SnapshotObject(
            object_id="commit-bundle",
            kind="commit_bundle",
            sha256=hashlib.sha256(bundle.read_bytes()).hexdigest(),
            size_bytes=bundle.stat().st_size,
        ),
        SnapshotObject(
            object_id="working-patch",
            kind="patch_bundle",
            sha256=hashlib.sha256(patch.read_bytes()).hexdigest(),
            size_bytes=patch.stat().st_size,
        ),
        SnapshotObject(
            object_id="untracked-report",
            kind="untracked_file",
            relative_path="reports/result.txt",
            file_ref_id="frf-report",
            sha256=hashlib.sha256(report.read_bytes()).hexdigest(),
            size_bytes=report.stat().st_size,
        ),
    )
    envelope = build_workspace_snapshot_manifest(
        repository_ref_id="rrf-one",
        remote_fingerprint=normalize_git_remote_fingerprint(remote_url),
        base_commit=base_commit,
        head_commit=head_commit,
        source_execution_link_id="wel-source",
        objects=objects,
    )
    return envelope, destination, {
        "commit-bundle": bundle,
        "working-patch": patch,
        "untracked-report": report,
    }


def test_receiver_restores_commit_patch_and_untracked_file_atomically(
    tmp_path: Path,
) -> None:
    envelope, destination, object_paths = _snapshot_fixture(tmp_path)

    result = workspace_materialization.restore_workspace_snapshot(
        envelope=envelope,
        expected_manifest_sha256=envelope.manifest_sha256,
        destination=destination,
        object_paths=object_paths,
    )

    assert result.manifest_sha256 == envelope.manifest_sha256
    assert result.head_commit == envelope.head_commit
    assert _git("rev-parse", "HEAD", cwd=destination) == envelope.head_commit
    assert (destination / "README.md").read_text(encoding="utf-8") == "committed\npatched\n"
    assert (destination / "reports" / "result.txt").read_text(encoding="utf-8") == "verified\n"

    replay = workspace_materialization.restore_workspace_snapshot(
        envelope=envelope,
        expected_manifest_sha256=envelope.manifest_sha256,
        destination=destination,
        object_paths=object_paths,
    )

    assert replay == result
    assert _git("rev-parse", "HEAD", cwd=destination) == envelope.head_commit
    assert (destination / "README.md").read_text(encoding="utf-8") == "committed\npatched\n"


def test_receiver_digest_failure_leaves_base_workspace_unchanged(tmp_path: Path) -> None:
    envelope, destination, object_paths = _snapshot_fixture(tmp_path)
    object_paths["working-patch"].write_bytes(b"tampered")

    with pytest.raises(
        workspace_materialization.WorkspaceMaterializationError,
        match="WORKSPACE_SNAPSHOT_OBJECT_MISMATCH",
    ):
        workspace_materialization.restore_workspace_snapshot(
            envelope=envelope,
            expected_manifest_sha256=envelope.manifest_sha256,
            destination=destination,
            object_paths=object_paths,
        )

    assert _git("rev-parse", "HEAD", cwd=destination) == envelope.base_commit
    assert _git("status", "--porcelain", cwd=destination) == ""


def test_receiver_rejects_a_head_unrelated_to_the_declared_base(
    tmp_path: Path,
) -> None:
    original, destination, _object_paths = _snapshot_fixture(tmp_path)
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    _git("init", cwd=unrelated)
    _git("config", "user.email", "worker@example.test", cwd=unrelated)
    _git("config", "user.name", "AgentHub Worker", cwd=unrelated)
    (unrelated / "README.md").write_text("unrelated\n", encoding="utf-8")
    _git("add", "README.md", cwd=unrelated)
    _git("commit", "-m", "unrelated", cwd=unrelated)
    unrelated_head = _git("rev-parse", "HEAD", cwd=unrelated)
    bundle = tmp_path / "unrelated.bundle"
    _git("bundle", "create", str(bundle), "HEAD", cwd=unrelated)
    commit_object = SnapshotObject(
        object_id="unrelated-bundle",
        kind="commit_bundle",
        sha256=hashlib.sha256(bundle.read_bytes()).hexdigest(),
        size_bytes=bundle.stat().st_size,
    )
    envelope = build_workspace_snapshot_manifest(
        repository_ref_id=original.repository_ref_id,
        remote_fingerprint=original.remote_fingerprint,
        base_commit=original.base_commit,
        head_commit=unrelated_head,
        source_execution_link_id=original.source_execution_link_id,
        objects=(commit_object,),
    )

    with pytest.raises(
        workspace_materialization.WorkspaceMaterializationError,
        match="WORKSPACE_SNAPSHOT_HEAD_NOT_DESCENDANT",
    ):
        workspace_materialization.restore_workspace_snapshot(
            envelope=envelope,
            expected_manifest_sha256=envelope.manifest_sha256,
            destination=destination,
            object_paths={"unrelated-bundle": bundle},
        )

    assert _git("rev-parse", "HEAD", cwd=destination) == original.base_commit
    assert _git("status", "--porcelain", cwd=destination) == ""


def test_receiver_rejects_wrong_repository_identity_before_mutation(
    tmp_path: Path,
) -> None:
    envelope, destination, object_paths = _snapshot_fixture(tmp_path)
    _git(
        "remote",
        "set-url",
        "origin",
        "https://github.com/agenthub/different-repository.git",
        cwd=destination,
    )

    with pytest.raises(
        workspace_materialization.WorkspaceMaterializationError,
        match="WORKSPACE_SNAPSHOT_REPOSITORY_MISMATCH",
    ):
        workspace_materialization.restore_workspace_snapshot(
            envelope=envelope,
            expected_manifest_sha256=envelope.manifest_sha256,
            destination=destination,
            object_paths=object_paths,
        )

    assert _git("rev-parse", "HEAD", cwd=destination) == envelope.base_commit
    assert _git("status", "--porcelain", cwd=destination) == ""


def test_receiver_rechecks_untracked_targets_after_patch_application(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    envelope, destination, object_paths = _snapshot_fixture(tmp_path)
    original_run_git = workspace_materialization._run_git

    def run_git_with_patch_collision(root: Path, *args: str, **kwargs) -> str:
        result = original_run_git(root, *args, **kwargs)
        if args[:2] == ("apply", "--binary"):
            collision = root / "reports" / "result.txt"
            collision.parent.mkdir(parents=True, exist_ok=True)
            collision.write_text("patch-created conflict\n", encoding="utf-8")
        return result

    monkeypatch.setattr(
        workspace_materialization, "_run_git", run_git_with_patch_collision
    )
    with pytest.raises(
        workspace_materialization.WorkspaceMaterializationError,
        match="WORKSPACE_SNAPSHOT_UNTRACKED_CONFLICT",
    ):
        workspace_materialization.restore_workspace_snapshot(
            envelope=envelope,
            expected_manifest_sha256=envelope.manifest_sha256,
            destination=destination,
            object_paths=object_paths,
        )

    assert _git("rev-parse", "HEAD", cwd=destination) == envelope.base_commit
    assert _git("status", "--porcelain", cwd=destination) == ""
    assert not (destination / "reports" / "result.txt").exists()


def test_receiver_requires_a_detached_isolated_worktree(tmp_path: Path) -> None:
    envelope, destination, object_paths = _snapshot_fixture(tmp_path)
    repository = destination.parent / "source"
    attached = tmp_path / "attached"
    _git(
        "worktree",
        "add",
        "-b",
        "receiver-attached",
        str(attached),
        envelope.base_commit,
        cwd=repository,
    )

    with pytest.raises(
        workspace_materialization.WorkspaceMaterializationError,
        match="WORKSPACE_DESTINATION_NOT_ISOLATED",
    ):
        workspace_materialization.restore_workspace_snapshot(
            envelope=envelope,
            expected_manifest_sha256=envelope.manifest_sha256,
            destination=attached,
            object_paths=object_paths,
        )

    assert _git("branch", "--show-current", cwd=attached) == "receiver-attached"
    assert _git("rev-parse", "HEAD", cwd=attached) == envelope.base_commit


def test_receiver_matches_repository_identity_without_assuming_origin_name(
    tmp_path: Path,
) -> None:
    envelope, destination, object_paths = _snapshot_fixture(tmp_path)
    _git("remote", "rename", "origin", "upstream", cwd=destination)

    result = workspace_materialization.restore_workspace_snapshot(
        envelope=envelope,
        expected_manifest_sha256=envelope.manifest_sha256,
        destination=destination,
        object_paths=object_paths,
    )

    assert result.head_commit == envelope.head_commit


def test_receiver_rolls_back_when_patch_creates_a_symlink_loop_at_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = tmp_path / "symlink-probe"
    try:
        probe.symlink_to(probe.name)
        probe.unlink()
    except OSError:
        pytest.skip("local filesystem does not permit symlink creation")
    envelope, destination, object_paths = _snapshot_fixture(tmp_path)
    original_run_git = workspace_materialization._run_git

    def run_git_with_symlink_loop(root: Path, *args: str, **kwargs) -> str:
        result = original_run_git(root, *args, **kwargs)
        if args[:2] == ("apply", "--binary"):
            target = root / "reports" / "result.txt"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(target.name)
        return result

    monkeypatch.setattr(
        workspace_materialization, "_run_git", run_git_with_symlink_loop
    )
    with pytest.raises(
        workspace_materialization.WorkspaceMaterializationError,
        match="WORKSPACE_SNAPSHOT_UNTRACKED_CONFLICT",
    ):
        workspace_materialization.restore_workspace_snapshot(
            envelope=envelope,
            expected_manifest_sha256=envelope.manifest_sha256,
            destination=destination,
            object_paths=object_paths,
        )

    assert _git("rev-parse", "HEAD", cwd=destination) == envelope.base_commit
    assert _git("status", "--porcelain", cwd=destination) == ""
