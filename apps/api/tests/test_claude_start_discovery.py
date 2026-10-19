from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agenthub_worker import discovery, executor


@pytest.fixture
def native_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "native-home"
    projects = home / ".claude" / "projects"
    projects.mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("AGENTHUB_CLAUDE_INTERACTIVE_BRIDGE", raising=False)
    monkeypatch.setattr(discovery, "WINDOWS_ACL_REQUIRED", False)
    monkeypatch.setattr(discovery, "_snapshot_cache", discovery._SnapshotCache(tmp_path / "cache.sqlite3"))
    monkeypatch.setattr(discovery, "_recent_session_index", discovery._RecentSessionIndex())
    monkeypatch.setattr(discovery, "_direct_probe_iterators", {})
    monkeypatch.setattr(executor, "discover_opencode_sessions", lambda roots: [])
    # Keep timeout/failure assertions fast without replacing discovery or selection.
    clock = [0.0]
    monkeypatch.setattr(executor, "time", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
    ))
    return projects


def bucket_for(projects: Path, workspace: str) -> Path:
    # Encode the fixture independently of the implementation helper.
    return projects / re.sub(r"[^A-Za-z0-9_-]", "-", workspace)


def write_session(bucket: Path, session_id: str, workspace: str, *, filename: str | None = None) -> Path:
    bucket.mkdir(parents=True, exist_ok=True)
    path = bucket / f"{filename or session_id}.jsonl"
    stamp = datetime.now(timezone.utc).isoformat()
    rows = [
        {"type": "user", "sessionId": session_id, "cwd": workspace, "timestamp": stamp,
         "message": {"role": "user", "content": "Synthetic start"}},
        {"type": "assistant", "sessionId": session_id, "cwd": workspace, "timestamp": stamp,
         "message": {"role": "assistant", "content": [{"type": "text", "text": "SYNTHETIC_READY"}]}},
    ]
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
    return path


def start(workspace: str, job_id: str, published: list[dict]) -> str:
    class Client:
        def publish_sessions(self, sessions: list[dict]) -> None:
            published.extend(sessions)

    return executor.execute_job({
        "job_id": job_id, "kind": "session_start", "backend": "claude",
        "worker_id": "synthetic-worker", "workspace_root": workspace,
        "payload": {"prompt": "Synthetic start", "title": "Synthetic session"},
    }, client=Client(), worker_id="synthetic-worker")


@pytest.mark.parametrize("workspace", [
    "E:/Work/agenthub-acceptance-aee68d8",
    r"E:\Work\space and 中文-project",
    "/srv/space and 中文-project",
])
def test_print_start_discovers_new_bucket_without_history_and_second_unique_session(
    native_store: Path, monkeypatch: pytest.MonkeyPatch, workspace: str,
) -> None:
    bucket = bucket_for(native_store, workspace)
    published: list[dict] = []
    assert not bucket.exists()
    calls = []

    def run(args, cwd, timeout_seconds, **kwargs):
        assert args[:2] == ["claude", "-p"]
        assert cwd == workspace
        calls.append(args)
        write_session(bucket, f"session-{len(calls)}", workspace)
        return "SYNTHETIC_READY"

    monkeypatch.setattr(executor, "_run_backend_command", run)
    first = start(workspace, "start-1", published)
    second = start(workspace, "start-2", published)
    assert "created_session_id=session-1" in first
    assert "created_session_id=session-2" in second
    assert [row["session_id"] for row in published] == ["session-1", "session-2"]
    assert [row["runtime_metadata"]["created_by_job_id"] for row in published] == ["start-1", "start-2"]
    assert all(row["last_message"] == "SYNTHETIC_READY" for row in published)
    assert len(calls) == 2
    assert not (native_store.parent / "history.jsonl").exists()


def test_target_bucket_bypasses_full_global_history_and_preserves_complete_old_id_baseline(
    native_store: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = "E:/Work/target-project"
    bucket = bucket_for(native_store, workspace)
    old_paths = [write_session(bucket, f"old-{n}", workspace, filename=f"file-{n}") for n in range(85)]
    other_workspace = "E:/Work/other"
    other_bucket = bucket_for(native_store, other_workspace)
    history = []
    for n in range(85):
        write_session(other_bucket, f"global-{n}", other_workspace)
        history.append({"sessionId": f"global-{n}", "project": other_workspace})
    (native_store.parent / "history.jsonl").write_text(
        "\n".join(json.dumps(row) for row in history), encoding="utf-8",
    )
    # Populate the existing global index; the targeted sessions have no history entries.
    assert len(discovery.recent_session_files([native_store])) == 80
    published: list[dict] = []

    def run(args, cwd, timeout_seconds, **kwargs):
        # Updating a previously unseen filename must not make its payload sessionId new.
        write_session(bucket, "old-0", workspace, filename="file-0")
        os.utime(old_paths[-1], None)
        write_session(bucket, "created-now", workspace)
        return "SYNTHETIC_READY"

    monkeypatch.setattr(executor, "_run_backend_command", run)
    result = start(workspace, "start-full-history", published)
    assert "created_session_id=created-now" in result
    assert [row["session_id"] for row in published] == ["created-now"]


def test_first_print_start_creates_entire_native_provider_root(
    native_store: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # These are empty directories owned by this temporary fixture.
    native_store.rmdir()
    native_store.parent.rmdir()
    workspace = "E:/Work/first-project"
    bucket = bucket_for(native_store, workspace)
    published: list[dict] = []
    assert native_store not in executor.default_agent_session_roots()

    def run(args, cwd, timeout_seconds, **kwargs):
        assert not native_store.exists()
        write_session(bucket, "first-ever-session", workspace)
        return "SYNTHETIC_READY"

    monkeypatch.setattr(executor, "_run_backend_command", run)
    result = start(workspace, "start-first-native-home", published)
    assert "created_session_id=first-ever-session" in result
    assert [row["session_id"] for row in published] == ["first-ever-session"]


def test_target_bucket_does_not_treat_updated_old_session_or_colliding_workspace_as_created(
    native_store: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = "E:/Work/project.A"
    collision = "E:/Work/project-A"
    bucket = bucket_for(native_store, workspace)
    assert bucket == bucket_for(native_store, collision)
    write_session(bucket, "existing-payload-id", workspace, filename="different-filename")
    published: list[dict] = []

    def run(args, cwd, timeout_seconds, **kwargs):
        write_session(bucket, "existing-payload-id", workspace, filename="different-filename")
        write_session(bucket, "different-workspace", collision)
        return "SYNTHETIC_READY"

    monkeypatch.setattr(executor, "_run_backend_command", run)
    with pytest.raises(RuntimeError, match="no new session was discovered"):
        start(workspace, "start-no-new-match", published)
    assert published == []


def test_claude_start_keeps_global_discovery_fallback(
    native_store: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = "E:/Work/legacy-project"
    legacy_bucket = native_store / "legacy-native-layout"
    published: list[dict] = []

    def run(args, cwd, timeout_seconds, **kwargs):
        path = write_session(legacy_bucket, "global-fallback", workspace)
        # A native global index may supply an older/different bucket layout.
        monkeypatch.setattr(executor, "recent_session_files", lambda roots: [("claude", path)])
        return "SYNTHETIC_READY"

    monkeypatch.setattr(executor, "_run_backend_command", run)
    result = start(workspace, "start-fallback", published)
    assert "created_session_id=global-fallback" in result
    assert [row["session_id"] for row in published] == ["global-fallback"]


def test_target_bucket_does_not_recurse_into_subagents(
    native_store: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = "E:/Work/target-project"
    bucket = bucket_for(native_store, workspace)
    published: list[dict] = []

    def run(args, cwd, timeout_seconds, **kwargs):
        write_session(bucket / "subagents", "subagent-only", workspace)
        return "SYNTHETIC_READY"

    monkeypatch.setattr(executor, "_run_backend_command", run)
    with pytest.raises(RuntimeError, match="no new session was discovered"):
        start(workspace, "start-subagent-only", published)
    assert published == []
