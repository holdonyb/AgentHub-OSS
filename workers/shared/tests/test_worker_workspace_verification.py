"""Real Git, strict subprocess and lease checks without any provider or network."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import time
from threading import Event
from types import SimpleNamespace

import pytest

from agenthub_protocol.verification import claim_signature, validate_report
from agenthub_protocol.workspace_snapshot import normalize_git_remote_fingerprint
from agenthub_worker.executor import _strict_work_workspace, execute_job
from agenthub_worker.workspace_verification import observe_commit
from agenthub_worker.strict_process import strict_process_supported
from agenthub_worker.work_lease import WorkLeaseWatchdog

TOKEN = "synthetic-test-worker"
REMOTE = "https://example.org/team/repo.git"
strict = pytest.mark.skipif(not strict_process_supported(), reason="requires a Job Object or delegated cgroup")


def git(path, *args):
    return subprocess.check_output(["git", "-c", "core.autocrlf=false", "-c", "commit.gpgSign=false",
        "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
        cwd=path, text=True).strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTHUB_TRUSTED_VERIFICATION_ROOTS", raising=False)
    root = tmp_path / "source with spaces"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "remote", "add", "origin", REMOTE)
    (root / "test_example.py").write_text(
        "import os, unittest\nfrom pathlib import Path\n"
        "class Example(unittest.TestCase):\n"
        "    def test_isolation(self):\n"
        "        self.assertNotIn('MY_TEST_SECRET', os.environ)\n"
        "        Path('marker').write_text('in copy')\n"
        "        print('RAW_OUTPUT_DO_NOT_STORE')\n",
        encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-qm", "base")
    base = git(root, "rev-parse", "HEAD")
    return root, {"base": base, "remote": normalize_git_remote_fingerprint(REMOTE),
                  "writers": [], "checks": {"criterion-1": "git_diff"}}


def run(root, spec, *, registered=None, ttl=120, tamper=False, extra=None):
    now = datetime.now(timezone.utc)
    identity = dict(lease_id="l", lease_epoch=1, attempt_number=1, runtime_id="r", runtime_generation=1)
    lease = dict(**identity, job_id="j", lease_version=1, server_now=now.isoformat(),
                 expires_at=(now + timedelta(seconds=ttl)).isoformat())
    work = dict(**identity, enforce_workspace_controls=True, require_cancellation=True,
                authority_ceiling="read_workspace")
    job = dict(job_id="j", worker_id="w", kind="workspace_verify", workspace_root=str(root), work_lease=lease,
               payload=dict(task_id="t", controls={}, work_execution=work, timeout_seconds=120,
                            verification=spec, **(extra or {})))
    job["verification_signature"] = claim_signature(job, hashlib.sha256(TOKEN.encode()).hexdigest())
    if tamper:
        job["payload"]["timeout_seconds"] = 900
    watchdog = WorkLeaseWatchdog(job, request_started=time.monotonic())
    try:
        result = execute_job(job, worker_id="w", client=SimpleNamespace(worker_token=TOKEN),
                             registered_workspace_roots=(registered or root,), cancellation_event=watchdog)
        return validate_report(json.loads(result), spec)
    finally:
        watchdog.close()


def test_worker_rejects_invalid_claims(repo, tmp_path):
    root, spec = repo
    other = tmp_path / "outside"
    other.mkdir()
    with pytest.raises(ValueError, match="registered roots"):
        run(root, spec, registered=other)
    with pytest.raises(ValueError, match="authentication"):
        run(root, spec, tamper=True)
    with pytest.raises(ValueError, match="live Work lease"):
        run(root, spec, ttl=-1)
    with pytest.raises(ValueError, match="read-only Work lease"):
        run(root, spec, extra={"command": ["unexpected"]})
    with pytest.raises(ValueError, match="preset"):
        run(root, {**spec, "checks": {"criterion-1": "custom"}})
    with pytest.raises(ValueError, match="authorization"):
        run(root, {**spec, "checks": {"criterion-1": "pytest"}})


@strict
def test_project_tests_need_exact_local_grant_and_run_in_disposable_copy(repo, monkeypatch):
    root, spec = repo
    spec["checks"] = {"criterion-1": "unittest", "criterion-2": "python_syntax"}
    monkeypatch.setenv("AGENTHUB_TRUSTED_VERIFICATION_ROOTS", json.dumps([str(root.parent)]))
    with pytest.raises(ValueError, match="authorization"):
        run(root, spec)
    monkeypatch.setenv("MY_TEST_SECRET", "private-marker")
    monkeypatch.setenv("AGENTHUB_TRUSTED_VERIFICATION_ROOTS", json.dumps([str(root)]))
    result = run(root, spec)
    assert result["passed"] and not (root / "marker").exists()
    assert "RAW_OUTPUT_DO_NOT_STORE" not in json.dumps(result)
    assert "private-marker" not in json.dumps(result)
    assert not git(root, "status", "--porcelain")


@strict
def test_wrong_remote_missing_writer_and_dirty_tree_fail_closed(repo):
    root, spec = repo
    with pytest.raises(ValueError, match="identity"):
        run(root, {**spec, "remote": "b" * 64})
    with pytest.raises(ValueError, match="prerequisite"):
        run(root, {**spec, "writers": ["b" * 40]})
    (root / "dirty").write_bytes(b"incomplete\n")
    with pytest.raises(ValueError, match="clean committed"):
        run(root, spec)


@strict
def test_sensitive_path_commit_rejected_and_no_raw_content(repo):
    root, spec = repo
    spec["checks"] = {"criterion-1": "sensitive_paths", "criterion-2": "git_diff"}
    (root / ".env.production").write_bytes(b"FAKE_VALUE=synthetic\n")
    git(root, "add", "-f", ".env.production")
    git(root, "commit", "-qm", "forbidden path")
    result = run(root, spec)
    assert result["verdicts"] == {"git_diff": True, "sensitive_paths": False}
    assert not result["passed"] and ".env.production" not in json.dumps(result)

@strict
def test_auto_commit_opt_in_only_on_dedicated_branch(repo, monkeypatch):
    root, spec = repo
    worktree = root.parent / "delegated"
    git(root, "worktree", "add", "-q", "-b", "agenthub/test-01", str(worktree), "HEAD")
    workspace = _strict_work_workspace({"workspace_root": str(worktree)}, (worktree,))
    event = Event()
    before = observe_commit(workspace, spec, event)
    (worktree / "source file.py").write_bytes(b"example = 1\n")
    monkeypatch.setenv("AGENTHUB_AUTO_COMMIT_WORKTREES", json.dumps([str(root.parent)]))
    with pytest.raises(ValueError, match="clean committed"):
        observe_commit(workspace, spec, event, previous=before)
    monkeypatch.setenv("AGENTHUB_AUTO_COMMIT_WORKTREES", json.dumps([str(worktree)]))
    (worktree / "credentials.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="sensitive"):
        observe_commit(workspace, spec, event, previous=before)
    assert git(worktree, "rev-parse", "HEAD") == before
    assert not git(worktree, "diff", "--cached", "--name-only")
    (worktree / "credentials.json").unlink()
    candidate = observe_commit(workspace, spec, event, previous=before)
    assert candidate != before and git(worktree, "rev-parse", "HEAD") == candidate
    assert not git(worktree, "status", "--porcelain")
    assert git(root, "rev-parse", "HEAD") == before
    assert not (root / "source file.py").exists()
    assert run(worktree, {**spec, "writers": [candidate]})["passed"]


@strict
def test_auto_commit_ignores_regular_checkout_even_when_listed(repo, monkeypatch):
    root, spec = repo
    workspace = _strict_work_workspace({"workspace_root": str(root)}, (root,))
    before = git(root, "rev-parse", "HEAD")
    monkeypatch.setenv("AGENTHUB_AUTO_COMMIT_WORKTREES", json.dumps([str(root)]))
    (root / "draft.txt").write_bytes(b"unsaved\n")
    with pytest.raises(ValueError, match="clean committed"):
        observe_commit(workspace, spec, Event(), previous=before)
    assert git(root, "rev-parse", "HEAD") == before
    assert not git(root, "diff", "--cached", "--name-only")


@strict
def test_auto_commit_respects_concurrent_branch_update(repo, monkeypatch):
    from agenthub_worker import workspace_verification as verifier

    root, spec = repo
    worktree = root.parent / "race"
    git(root, "worktree", "add", "-q", "-b", "agenthub/race", str(worktree), "HEAD")
    workspace = _strict_work_workspace({"workspace_root": str(worktree)}, (worktree,))
    before = observe_commit(workspace, spec, Event())
    monkeypatch.setenv("AGENTHUB_AUTO_COMMIT_WORKTREES", json.dumps([str(worktree)]))
    (worktree / "draft.txt").write_bytes(b"new\n")
    manual = git(worktree, "commit-tree", "HEAD^{tree}", "-p", before, "-m", "manual")
    run_process = verifier.run_strict_process

    def advance_before_commit(argv, **kwargs):
        if "update-ref" in argv:
            git(worktree, "update-ref", "refs/heads/agenthub/race", manual, before)
        return run_process(argv, **kwargs)

    monkeypatch.setattr(verifier, "run_strict_process", advance_before_commit)
    with pytest.raises(ValueError, match="prerequisite"):
        observe_commit(workspace, spec, Event(), previous=before)
    assert git(worktree, "rev-parse", "HEAD") == manual
    assert (worktree / "draft.txt").read_bytes() == b"new\n"


def test_manifest_rejects_unsafe_urls_and_headers(monkeypatch):
    from agenthub_worker.merge_check import get_manifest
    monkeypatch.setattr("urllib.request.build_opener", lambda *_: pytest.fail("Unexpected network access"))

    for server in ("http://example.com", "https://fake@example.org", "https://example.org/?next=x",
                   "https://example.org/redirect", "https://example.org\\@other", "https://bad host"):
        with pytest.raises(ValueError):
            get_manifest(server, "task", "mock")
    for task, token, space in [("../task", "fake", None), ("task", "secret\nheader", None),
                               ("task", "fake", "space\nheader")]:
        with pytest.raises(ValueError):
            get_manifest("https://example.com", task, token, space)


def test_manifest_rejects_redirect_and_cross_task(monkeypatch):
    import urllib.error
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread
    from agenthub_worker.merge_check import get_manifest

    observed = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            observed.append((self.path, self.headers.get("X-AgentHub-Space"), self.headers.get("Authorization")))
            if "/redirect/" in self.path:
                self.send_response(302)
                self.send_header("Location", "/unexpected")
            else:
                self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"task_head_id":"task"}')

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    with HTTPServer(("127.0.0.1", 0), Handler) as http:
        origin = f"http://127.0.0.1:{http.server_port}"
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            with pytest.raises(urllib.error.HTTPError, match="302"):
                get_manifest(origin, "redirect", "mock", "space")
            with pytest.raises(ValueError, match="mismatch"):
                get_manifest(origin, "other", "mock", "space")
            assert get_manifest(origin, "task", "mock", "space") == {"task_head_id": "task"}
        finally:
            http.shutdown()
            thread.join(3)
    assert observed == [(f"/api/work-graph/v2/tasks/{name}/merge-check", "space", "Bearer mock")
                        for name in ("redirect", "other", "task")]
