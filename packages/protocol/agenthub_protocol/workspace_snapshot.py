from __future__ import annotations

import hashlib
import hmac
import json
import posixpath
import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit


SnapshotObjectKind = Literal["commit_bundle", "patch_bundle", "untracked_file"]
_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_SCP_REMOTE_RE = re.compile(r"^(?:[^@/:]+@)?(?P<host>[^/:]+):(?P<path>[^\\].+)$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[/\\]")
_WINDOWS_RESERVED_COMPONENTS = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
}
_WINDOWS_DEVICE_DIGIT_TRANSLATION = str.maketrans("¹²³", "123")


class WorkspaceSnapshotError(ValueError):
    """A stable, cross-language snapshot contract failure."""


def _bounded(value: object, maximum_bytes: int) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        return len(value.encode("utf-8")) <= maximum_bytes
    except UnicodeEncodeError:
        return False


def normalize_git_remote_fingerprint(remote_url: str) -> str:
    candidate = remote_url.strip()
    if (
        not _bounded(candidate, 2048)
        or _WINDOWS_DRIVE_RE.match(candidate)
        or candidate.startswith(("/", "\\", "."))
    ):
        raise WorkspaceSnapshotError("WORKSPACE_REMOTE_UNSUPPORTED")
    scp_match = _SCP_REMOTE_RE.fullmatch(candidate)
    if scp_match and "://" not in candidate:
        host = scp_match.group("host").lower()
        path = scp_match.group("path")
        port = None
    else:
        parsed = urlsplit(candidate)
        if parsed.scheme.lower() not in {"https", "ssh", "git"}:
            raise WorkspaceSnapshotError("WORKSPACE_REMOTE_UNSUPPORTED")
        if (
            parsed.query
            or parsed.fragment
            or not parsed.hostname
            or parsed.password is not None
            or (parsed.scheme.lower() == "https" and parsed.username is not None)
        ):
            raise WorkspaceSnapshotError("WORKSPACE_REMOTE_UNSUPPORTED")
        host = parsed.hostname.lower()
        path = parsed.path
        try:
            port = parsed.port
        except ValueError as exc:
            raise WorkspaceSnapshotError("WORKSPACE_REMOTE_UNSUPPORTED") from exc
        if (parsed.scheme.lower(), port) in {
            ("https", 443),
            ("ssh", 22),
            ("git", 9418),
        }:
            port = None
    normalized_path = posixpath.normpath(path.replace("\\", "/")).strip("/")
    if normalized_path in {"", ".", ".."} or normalized_path.startswith("../"):
        raise WorkspaceSnapshotError("WORKSPACE_REMOTE_UNSUPPORTED")
    if normalized_path.endswith(".git"):
        normalized_path = normalized_path[:-4]
    if not normalized_path:
        raise WorkspaceSnapshotError("WORKSPACE_REMOTE_UNSUPPORTED")
    authority = host if port is None else f"{host}:{port}"
    canonical = f"git://{authority}/{normalized_path}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _relative_path(value: str) -> str:
    if not _bounded(value, 4096) or "\x00" in value:
        raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_PATH_INVALID")
    candidate = value.replace("\\", "/")
    if candidate.startswith("/") or re.match(r"^[A-Za-z]:/", candidate):
        raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_PATH_INVALID")
    if any(part == ".." for part in candidate.split("/")):
        raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_PATH_INVALID")
    normalized = posixpath.normpath(candidate)
    if normalized in {"", ".", ".."} or normalized.startswith("../"):
        raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_PATH_INVALID")
    for component in normalized.split("/"):
        device_name = (
            component.split(".", 1)[0].upper().translate(_WINDOWS_DEVICE_DIGIT_TRANSLATION)
        )
        if (
            any(ord(character) < 32 for character in component)
            or any(character in '<>:"|?*' for character in component)
            or component.endswith((" ", "."))
            or device_name in _WINDOWS_RESERVED_COMPONENTS
        ):
            raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_PATH_INVALID")
    return normalized


@dataclass(frozen=True)
class SnapshotObject:
    object_id: str
    kind: SnapshotObjectKind
    sha256: str
    size_bytes: int
    relative_path: str | None = None
    file_ref_id: str | None = None

    def __post_init__(self) -> None:
        if not _IDENTIFIER_RE.fullmatch(self.object_id):
            raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_OBJECT_INVALID")
        if self.kind not in {"commit_bundle", "patch_bundle", "untracked_file"}:
            raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_OBJECT_INVALID")
        if not _SHA256_RE.fullmatch(self.sha256):
            raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_OBJECT_INVALID")
        if type(self.size_bytes) is not int or self.size_bytes < 0:
            raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_OBJECT_INVALID")
        if self.kind == "untracked_file":
            if self.relative_path is None or not _bounded(self.file_ref_id, 64):
                raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_OBJECT_INVALID")
            object.__setattr__(self, "relative_path", _relative_path(self.relative_path))
        elif self.relative_path is not None or self.file_ref_id is not None:
            raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_OBJECT_INVALID")

    def canonical_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "object_id": self.object_id,
            "kind": self.kind,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
        }
        if self.kind == "untracked_file":
            payload["relative_path"] = self.relative_path
            payload["file_ref_id"] = self.file_ref_id
        return payload


@dataclass(frozen=True)
class WorkspaceSnapshotEnvelope:
    repository_ref_id: str
    remote_fingerprint: str
    base_commit: str
    head_commit: str
    source_execution_link_id: str
    objects: tuple[SnapshotObject, ...]
    canonical_json: str
    manifest_sha256: str
    total_size_bytes: int


@dataclass(frozen=True)
class SnapshotObjectObservation:
    object_id: str
    sha256: str
    size_bytes: int
    complete: bool

    def __post_init__(self) -> None:
        if (
            not _IDENTIFIER_RE.fullmatch(self.object_id)
            or not _SHA256_RE.fullmatch(self.sha256)
            or type(self.size_bytes) is not int
            or self.size_bytes < 0
            or type(self.complete) is not bool
        ):
            raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_OBSERVATION_INVALID")


@dataclass(frozen=True)
class VerifiedWorkspaceSnapshot:
    manifest_sha256: str
    object_count: int
    total_size_bytes: int


def build_workspace_snapshot_manifest(
    *,
    repository_ref_id: str,
    remote_fingerprint: str,
    base_commit: str,
    head_commit: str,
    source_execution_link_id: str,
    objects: tuple[SnapshotObject, ...],
    max_objects: int = 4096,
    max_manifest_bytes: int = 1024 * 1024,
    max_total_bytes: int = 1024 * 1024 * 1024,
) -> WorkspaceSnapshotEnvelope:
    if (
        not _bounded(repository_ref_id, 64)
        or not _SHA256_RE.fullmatch(remote_fingerprint)
        or not _COMMIT_RE.fullmatch(base_commit)
        or not _COMMIT_RE.fullmatch(head_commit)
        or not _bounded(source_execution_link_id, 64)
    ):
        raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_IDENTITY_INVALID")
    if (
        type(max_objects) is not int
        or type(max_manifest_bytes) is not int
        or type(max_total_bytes) is not int
        or min(max_objects, max_manifest_bytes, max_total_bytes) < 1
        or not objects
        or len(objects) > max_objects
    ):
        raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_LIMIT_EXCEEDED")
    object_ids = [item.object_id for item in objects]
    if len(object_ids) != len(set(object_ids)):
        raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_OBJECT_DUPLICATE")
    if sum(item.kind == "commit_bundle" for item in objects) != 1:
        raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_COMMIT_BUNDLE_INVALID")
    if sum(item.kind == "patch_bundle" for item in objects) > 1:
        raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_PATCH_BUNDLE_INVALID")
    paths = [item.relative_path for item in objects if item.kind == "untracked_file"]
    portable_path_keys = [str(path).casefold() for path in paths]
    if len(portable_path_keys) != len(set(portable_path_keys)):
        raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_PATH_DUPLICATE")
    total_size = sum(item.size_bytes for item in objects)
    if total_size > max_total_bytes:
        raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_LIMIT_EXCEEDED")
    ordered = tuple(
        sorted(
            objects,
            key=lambda item: (
                item.kind,
                item.relative_path or "",
                item.file_ref_id or "",
                item.object_id,
            ),
        )
    )
    payload = {
        "schema": "workspace-snapshot.v1",
        "repository_ref_id": repository_ref_id,
        "remote_fingerprint": remote_fingerprint,
        "base_commit": base_commit,
        "head_commit": head_commit,
        "source_execution_link_id": source_execution_link_id,
        "objects": [item.canonical_payload() for item in ordered],
        "total_size_bytes": total_size,
    }
    canonical_json = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    if len(canonical_json.encode("utf-8")) > max_manifest_bytes:
        raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_LIMIT_EXCEEDED")
    return WorkspaceSnapshotEnvelope(
        repository_ref_id=repository_ref_id,
        remote_fingerprint=remote_fingerprint,
        base_commit=base_commit,
        head_commit=head_commit,
        source_execution_link_id=source_execution_link_id,
        objects=ordered,
        canonical_json=canonical_json,
        manifest_sha256=hashlib.sha256(canonical_json.encode("utf-8")).hexdigest(),
        total_size_bytes=total_size,
    )


def parse_workspace_snapshot_manifest(
    canonical_json: str,
    *,
    expected_manifest_sha256: str,
) -> WorkspaceSnapshotEnvelope:
    if not _bounded(canonical_json, 1024 * 1024) or not _SHA256_RE.fullmatch(
        expected_manifest_sha256
    ):
        raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_MANIFEST_MISMATCH")
    try:
        payload = json.loads(canonical_json)
        if (
            not isinstance(payload, dict)
            or payload.get("schema") != "workspace-snapshot.v1"
            or set(payload)
            != {
                "schema",
                "repository_ref_id",
                "remote_fingerprint",
                "base_commit",
                "head_commit",
                "source_execution_link_id",
                "objects",
                "total_size_bytes",
            }
            or not isinstance(payload["objects"], list)
        ):
            raise ValueError
        objects = tuple(
            SnapshotObject(
                object_id=item["object_id"],
                kind=item["kind"],
                sha256=item["sha256"],
                size_bytes=item["size_bytes"],
                relative_path=item.get("relative_path"),
                file_ref_id=item.get("file_ref_id"),
            )
            for item in payload["objects"]
            if isinstance(item, dict)
        )
        if len(objects) != len(payload["objects"]):
            raise ValueError
        envelope = build_workspace_snapshot_manifest(
            repository_ref_id=payload["repository_ref_id"],
            remote_fingerprint=payload["remote_fingerprint"],
            base_commit=payload["base_commit"],
            head_commit=payload["head_commit"],
            source_execution_link_id=payload["source_execution_link_id"],
            objects=objects,
        )
    except (KeyError, TypeError, ValueError, WorkspaceSnapshotError) as error:
        raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_MANIFEST_MISMATCH") from error
    if (
        envelope.canonical_json != canonical_json
        or payload["total_size_bytes"] != envelope.total_size_bytes
        or not hmac.compare_digest(
            envelope.manifest_sha256, expected_manifest_sha256
        )
    ):
        raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_MANIFEST_MISMATCH")
    return envelope


def verify_workspace_snapshot(
    envelope: WorkspaceSnapshotEnvelope,
    *,
    observed_manifest_sha256: str,
    receiver_base_commit: str,
    observations: tuple[SnapshotObjectObservation, ...],
) -> VerifiedWorkspaceSnapshot:
    trusted = parse_workspace_snapshot_manifest(
        envelope.canonical_json,
        expected_manifest_sha256=observed_manifest_sha256,
    )
    if (
        trusted != envelope
        or not hmac.compare_digest(observed_manifest_sha256, envelope.manifest_sha256)
    ):
        raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_MANIFEST_MISMATCH")
    if receiver_base_commit != envelope.base_commit:
        raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_BASE_MISMATCH")
    expected = {item.object_id: item for item in envelope.objects}
    observed = {item.object_id: item for item in observations}
    if len(observed) != len(observations) or set(observed) != set(expected):
        raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_OBJECT_SET_MISMATCH")
    for object_id, expected_item in expected.items():
        observed_item = observed[object_id]
        if not observed_item.complete:
            raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_INCOMPLETE")
        if (
            not hmac.compare_digest(observed_item.sha256, expected_item.sha256)
            or observed_item.size_bytes != expected_item.size_bytes
        ):
            raise WorkspaceSnapshotError("WORKSPACE_SNAPSHOT_OBJECT_MISMATCH")
    return VerifiedWorkspaceSnapshot(
        manifest_sha256=envelope.manifest_sha256,
        object_count=len(envelope.objects),
        total_size_bytes=envelope.total_size_bytes,
    )


__all__ = [
    "SnapshotObject",
    "SnapshotObjectKind",
    "SnapshotObjectObservation",
    "VerifiedWorkspaceSnapshot",
    "WorkspaceSnapshotEnvelope",
    "WorkspaceSnapshotError",
    "build_workspace_snapshot_manifest",
    "normalize_git_remote_fingerprint",
    "parse_workspace_snapshot_manifest",
    "verify_workspace_snapshot",
]
