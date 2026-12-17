"""Read-only preflight for a fast-forward merge of one reviewed candidate."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request

from agenthub_protocol.verification import COMMIT, validate_report
from agenthub_protocol.workspace_snapshot import normalize_git_remote_fingerprint
from agenthub_worker.executor import _strict_work_workspace
from agenthub_worker.workspace_verification import run_workspace_checks


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def get_manifest(server: str, task: str, token: str, space: str | None = None) -> dict:
    if any(ch.isspace() or ch == "\\" or ord(ch) < 32 for ch in server):
        raise ValueError("Invalid server origin")
    url = urllib.parse.urlsplit(server)
    if (url.path not in ("", "/") or not re.fullmatch(r"[!-~]{1,4096}", token)
            or (space is not None and not re.fullmatch(r"[a-zA-Z0-9_-]{1,160}", space))):
        raise ValueError("Invalid server origin, space ID or token")
    if (not url.hostname or url.username is not None or url.password is not None or url.query or url.fragment
            or (url.scheme != "https" and not (
                url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}))
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,160}", task) or not token):
        raise ValueError("Use HTTPS, a task ID and AGENTHUB_ACCESS_TOKEN")
    endpoint = server.rstrip("/") + "/api/work-graph/v2/tasks/" + task + "/merge-check"
    request = urllib.request.Request(endpoint, headers={
        **({"X-AgentHub-Space": space} if space else {}),
        "Authorization": "Bearer " + token, "Cache-Control": "no-cache", "Accept": "application/json",
    })
    with urllib.request.build_opener(_NoRedirect).open(request, timeout=15) as response:
        body = response.read(65537)
    if len(body) > 65536:
        raise ValueError("Unexpected approval response size")
    manifest = json.loads(body)
    if not isinstance(manifest, dict) or manifest.get("task_head_id") != task:
        raise ValueError("Approval task mismatch")
    return manifest


def remote_main(root: Path, expected: str) -> str:
    # Only the operator's own Git credential helpers / SSH agent are used. Do
    # not pass AgentHub tokens, workspace git config or git helper overrides.
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "HOME", "USERPROFILE",
        "APPDATA", "LOCALAPPDATA", "SSH_AUTH_SOCK", "TMP", "TEMP", "TMPDIR", "LANG",
    }}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="https:ssh", GCM_INTERACTIVE="never",
               GIT_SSH_COMMAND="ssh -oBatchMode=yes -oStrictHostKeyChecking=yes")

    def git(*args, cwd):
        proc = subprocess.run(["git", *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL, timeout=30,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        if proc.returncode:
            raise RuntimeError("Cannot read origin/main")
        return proc.stdout.strip()

    remote = git("config", "--get", "remote.origin.url", cwd=root)
    if (remote.startswith("-") or "\n" in remote or "\r" in remote
            or normalize_git_remote_fingerprint(remote) != expected):
        raise ValueError("Origin does not match the approved repository")
    # Avoid remote command overrides from the checked out project's .git/config.
    import tempfile
    with tempfile.TemporaryDirectory(prefix="agenthub-main-") as temp:
        env["GIT_CEILING_DIRECTORIES"] = str(Path(temp).parent)
        record = git("ls-remote", "--exit-code", "--refs", "--", remote, "refs/heads/main", cwd=temp)
    head, sep, ref = record.partition("\t")
    if not sep or ref != "refs/heads/main" or not COMMIT.fullmatch(head):
        raise ValueError("Main branch identity is unavailable")
    return head


def check_merge(root: Path, read_approval, read_main=remote_main) -> dict:
    """The merge actor must still compare-and-swap these exact two revisions."""
    workspace = _strict_work_workspace({"workspace_root": str(root)}, (root,))
    approval = read_approval()
    target = read_main(Path(workspace.validate()), approval["remote"])
    if not COMMIT.fullmatch(target) or not COMMIT.fullmatch(approval["candidate"]):
        raise ValueError("Invalid candidate or main")
    spec = {**approval, "base": target, "writers": [approval["base"], *approval["writers"]]}
    report = run_workspace_checks(workspace, spec, 3600, threading.Event())
    if not validate_report(report, spec)["passed"]:
        raise ValueError("The checks against main failed")
    if approval != read_approval() or target != read_main(Path(workspace.validate()), approval["remote"]):
        raise ValueError("Approval or main changed, rerun verification")
    return {
        "task_head_id": approval["task_head_id"], "approval_id": approval["approval_id"],
        "run_id": approval["run_id"], "artifact_set_digest": approval["artifact_set_digest"],
        "main": target, "candidate": report["candidate"], "results": report["results"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", required=True, help="Trusted AgentHub server origin")
    parser.add_argument("--space", help="Space ID for multi-space accounts")
    parser.add_argument("--task", required=True, help="Work task head ID")
    parser.add_argument("--workspace", required=True, type=Path, help="Clean, full clone at the reviewed commit")
    args = parser.parse_args()
    token = os.environ.pop("AGENTHUB_ACCESS_TOKEN", "")
    try:
        receipt = check_merge(args.workspace.absolute(), lambda: get_manifest(args.server, args.task, token, args.space))
    except urllib.error.HTTPError as exc:
        print(f"Approval unavailable (HTTP {exc.code}). Check review, grants and evidence.", file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, RecursionError, subprocess.SubprocessError):
        print("Merge blocked. Verify approval, clean HEAD, main ancestry and checks.", file=sys.stderr)
        return 1
    print(json.dumps(receipt, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
