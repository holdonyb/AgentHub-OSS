"""Inspect an explicitly selected local Git workspace without modifying it."""
from pathlib import Path
import hashlib
import hmac
import json

from agenthub_protocol.workspace_snapshot import normalize_git_remote_fingerprint
from agenthub_worker.codex_app_server import _runtime_identity, _runtime_identity_salt
from agenthub_worker.runtime_events import RuntimeConversationIdentity
from agenthub_worker.strict_process import run_strict_process


def preparation_identity(job, state_root):
    session_id = str(job["target_session_id"])
    reference = str(job["payload"].get("session_runtime_ref") or session_id)
    if job["backend"] == "codex":
        return _runtime_identity({**job, "payload": {"runtime_session_ref": reference}}, state_root=state_root)
    # Keep local provider references off the server and use the Worker's durable salt.
    digest = hmac.new(_runtime_identity_salt(state_root),
                      f"claude\0default\0{reference}".encode(), hashlib.sha256).hexdigest()
    return RuntimeConversationIdentity(
        conversation_key=f"claude:{digest}", provider="claude", provider_scope_ref="default",
        provider_conversation_ref=f"claude_ref_{digest}", provider_runtime_ref=f"claude_ref_{digest}",
        compat_session_id=session_id, adapter_name="work-preparation", adapter_version="1")


def execute_work_preparation(job, client, registered_workspace_roots):
    if client is None or not registered_workspace_roots:
        raise ValueError("Workspace preparation requires an authenticated registered Worker")
    root = Path(str(job.get("workspace_root") or ""))
    if not root.is_absolute():
        raise ValueError("Workspace preparation requires an absolute registered workspace")
    root = root.resolve(strict=True)
    if not any(root.is_relative_to(Path(item).resolve(strict=True)) for item in registered_workspace_roots):
        raise ValueError("Workspace is outside registered roots")
    payload = job.get("payload") or {}
    session_id = str(job.get("target_session_id") or "")
    backend = str(job.get("backend") or "")
    if payload.get("schema") != "work-graph.prepare-job.v1" or backend not in {"codex", "claude"} or not session_id:
        raise ValueError("Invalid workspace preparation request")

    def git(*args):
        result, truncated = run_strict_process(
            ["git", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", "-C", str(root), *args],
            cwd=str(root), env=None, timeout_seconds=20, cancellation_event=None,
        )
        if result.returncode:
            # Git diagnostics and remote URLs can contain local credentials.
            raise ValueError("Workspace must be a Git repository with a commit and an origin remote")
        if truncated or len(result.stdout.encode("utf-8")) > 65536:
            raise ValueError("Workspace inspection exceeded its output limit")
        return result.stdout.strip()

    if Path(git("rev-parse", "--show-toplevel")).resolve() != root:
        raise ValueError("Select the repository root session before preparing execution")
    if git("status", "--porcelain", "--untracked-files=all"):
        raise ValueError("Commit or preserve local changes before preparing this workspace")
    commit = git("rev-parse", "HEAD")
    fingerprint = normalize_git_remote_fingerprint(git("remote", "get-url", "origin"))
    runtime_id = payload.get("runtime_id")
    if not runtime_id:
        state_root = getattr(client, "runtime_event_state_dir", None)
        if state_root is None:
            raise ValueError("Enable durable Runtime Fabric state before preparing execution")
        runtime_id = client.prepare_runtime(preparation_identity(job, state_root))
    return json.dumps({
        "schema": "work-graph.workspace-observation.v1", "workspace_root": str(root),
        "base_commit": commit, "remote_fingerprint": fingerprint,
        "dirty": False, "runtime_id": runtime_id,
    })
