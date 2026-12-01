from __future__ import annotations

from dataclasses import replace

import pytest

from agenthub_protocol.workspace_snapshot import (
    SnapshotObject,
    SnapshotObjectObservation,
    WorkspaceSnapshotError,
    build_workspace_snapshot_manifest,
    parse_workspace_snapshot_manifest,
    verify_workspace_snapshot,
)


def _objects() -> tuple[SnapshotObject, ...]:
    return (
        SnapshotObject(
            object_id="commit-bundle",
            kind="commit_bundle",
            sha256="a" * 64,
            size_bytes=1024,
        ),
        SnapshotObject(
            object_id="working-patch",
            kind="patch_bundle",
            sha256="b" * 64,
            size_bytes=128,
        ),
        SnapshotObject(
            object_id="untracked-report",
            kind="untracked_file",
            relative_path="reports/result.txt",
            file_ref_id="frf-report",
            sha256="c" * 64,
            size_bytes=42,
        ),
    )


def test_manifest_digest_is_canonical_and_does_not_contain_local_paths() -> None:
    first = build_workspace_snapshot_manifest(
        repository_ref_id="rrf-one",
        remote_fingerprint="d" * 64,
        base_commit="e" * 40,
        head_commit="f" * 40,
        source_execution_link_id="wel-one",
        objects=_objects(),
    )
    reordered = build_workspace_snapshot_manifest(
        repository_ref_id="rrf-one",
        remote_fingerprint="d" * 64,
        base_commit="e" * 40,
        head_commit="f" * 40,
        source_execution_link_id="wel-one",
        objects=tuple(reversed(_objects())),
    )

    assert first.manifest_sha256 == reordered.manifest_sha256
    assert first.canonical_json == reordered.canonical_json
    assert first.total_size_bytes == 1194
    assert "workspace_root" not in first.canonical_json
    assert "E:/" not in first.canonical_json


def test_receiver_accepts_only_complete_exact_objects_and_base() -> None:
    envelope = build_workspace_snapshot_manifest(
        repository_ref_id="rrf-one",
        remote_fingerprint="d" * 64,
        base_commit="e" * 40,
        head_commit="f" * 40,
        source_execution_link_id="wel-one",
        objects=_objects(),
    )
    observations = tuple(
        SnapshotObjectObservation(
            object_id=item.object_id,
            sha256=item.sha256,
            size_bytes=item.size_bytes,
            complete=True,
        )
        for item in _objects()
    )

    verified = verify_workspace_snapshot(
        envelope,
        observed_manifest_sha256=envelope.manifest_sha256,
        receiver_base_commit="e" * 40,
        observations=observations,
    )

    assert verified.manifest_sha256 == envelope.manifest_sha256
    assert verified.object_count == 3
    assert verified.total_size_bytes == 1194
    assert parse_workspace_snapshot_manifest(
        envelope.canonical_json,
        expected_manifest_sha256=envelope.manifest_sha256,
    ) == envelope


def test_receiver_rejects_envelope_fields_not_bound_by_the_canonical_manifest() -> None:
    envelope = build_workspace_snapshot_manifest(
        repository_ref_id="rrf-one",
        remote_fingerprint="d" * 64,
        base_commit="e" * 40,
        head_commit="f" * 40,
        source_execution_link_id="wel-one",
        objects=_objects(),
    )
    forged = replace(envelope, head_commit="1" * 40)
    observations = tuple(
        SnapshotObjectObservation(
            object_id=item.object_id,
            sha256=item.sha256,
            size_bytes=item.size_bytes,
            complete=True,
        )
        for item in forged.objects
    )

    with pytest.raises(
        WorkspaceSnapshotError, match="WORKSPACE_SNAPSHOT_MANIFEST_MISMATCH"
    ):
        verify_workspace_snapshot(
            forged,
            observed_manifest_sha256=envelope.manifest_sha256,
            receiver_base_commit=envelope.base_commit,
            observations=observations,
        )


@pytest.mark.parametrize(
    ("mutation", "error"),
    [
        ("interrupted", "WORKSPACE_SNAPSHOT_INCOMPLETE"),
        ("object_digest", "WORKSPACE_SNAPSHOT_OBJECT_MISMATCH"),
        ("manifest_digest", "WORKSPACE_SNAPSHOT_MANIFEST_MISMATCH"),
        ("receiver_base", "WORKSPACE_SNAPSHOT_BASE_MISMATCH"),
        ("missing", "WORKSPACE_SNAPSHOT_OBJECT_SET_MISMATCH"),
    ],
)
def test_receiver_rejects_interrupted_tampered_or_incompatible_snapshot(
    mutation: str, error: str
) -> None:
    envelope = build_workspace_snapshot_manifest(
        repository_ref_id="rrf-one",
        remote_fingerprint="d" * 64,
        base_commit="e" * 40,
        head_commit="f" * 40,
        source_execution_link_id="wel-one",
        objects=_objects(),
    )
    observations = [
        SnapshotObjectObservation(
            object_id=item.object_id,
            sha256=item.sha256,
            size_bytes=item.size_bytes,
            complete=True,
        )
        for item in _objects()
    ]
    observed_manifest = envelope.manifest_sha256
    receiver_base = "e" * 40
    if mutation == "interrupted":
        observations[0] = SnapshotObjectObservation(
            **{**observations[0].__dict__, "complete": False}
        )
    elif mutation == "object_digest":
        observations[1] = SnapshotObjectObservation(
            **{**observations[1].__dict__, "sha256": "0" * 64}
        )
    elif mutation == "manifest_digest":
        observed_manifest = "0" * 64
    elif mutation == "receiver_base":
        receiver_base = "1" * 40
    elif mutation == "missing":
        observations.pop()

    with pytest.raises(WorkspaceSnapshotError, match=error):
        verify_workspace_snapshot(
            envelope,
            observed_manifest_sha256=observed_manifest,
            receiver_base_commit=receiver_base,
            observations=tuple(observations),
        )


def test_manifest_rejects_duplicate_paths_and_unbounded_payloads() -> None:
    duplicate = SnapshotObject(
        object_id="other",
        kind="untracked_file",
        relative_path="reports/result.txt",
        file_ref_id="frf-other",
        sha256="9" * 64,
        size_bytes=1,
    )
    with pytest.raises(WorkspaceSnapshotError, match="WORKSPACE_SNAPSHOT_PATH_DUPLICATE"):
        build_workspace_snapshot_manifest(
            repository_ref_id="rrf-one",
            remote_fingerprint="d" * 64,
            base_commit="e" * 40,
            head_commit="f" * 40,
            source_execution_link_id="wel-one",
            objects=(*_objects(), duplicate),
        )

    with pytest.raises(WorkspaceSnapshotError, match="WORKSPACE_SNAPSHOT_LIMIT_EXCEEDED"):
        build_workspace_snapshot_manifest(
            repository_ref_id="rrf-one",
            remote_fingerprint="d" * 64,
            base_commit="e" * 40,
            head_commit="f" * 40,
            source_execution_link_id="wel-one",
            objects=_objects(),
            max_total_bytes=100,
        )


@pytest.mark.parametrize(
    "path",
    [
        "reports/CON.txt",
        "reports/file.txt:stream",
        "reports/trailing. ",
        "reports/a?.txt",
        "reports/a*.txt",
        "reports/a|b.txt",
        'reports/a"b.txt',
        "reports/a<.txt",
        "reports/a>.txt",
        "reports/a\x01b.txt",
        "reports/a\nb.txt",
        "reports/COM¹.txt",
        "reports/LPT².log",
    ],
)
def test_manifest_rejects_non_portable_untracked_paths(path: str) -> None:
    with pytest.raises(WorkspaceSnapshotError, match="WORKSPACE_SNAPSHOT_PATH_INVALID"):
        SnapshotObject(
            object_id="unsafe",
            kind="untracked_file",
            relative_path=path,
            file_ref_id="frf-unsafe",
            sha256="9" * 64,
            size_bytes=1,
        )


def test_manifest_rejects_case_insensitive_path_collisions() -> None:
    first = SnapshotObject(
        object_id="first",
        kind="untracked_file",
        relative_path="reports/Result.txt",
        file_ref_id="frf-first",
        sha256="8" * 64,
        size_bytes=1,
    )
    second = SnapshotObject(
        object_id="second",
        kind="untracked_file",
        relative_path="reports/result.txt",
        file_ref_id="frf-second",
        sha256="9" * 64,
        size_bytes=1,
    )
    with pytest.raises(WorkspaceSnapshotError, match="WORKSPACE_SNAPSHOT_PATH_DUPLICATE"):
        build_workspace_snapshot_manifest(
            repository_ref_id="rrf-one",
            remote_fingerprint="d" * 64,
            base_commit="e" * 40,
            head_commit="f" * 40,
            source_execution_link_id="wel-one",
            objects=(_objects()[0], first, second),
        )
