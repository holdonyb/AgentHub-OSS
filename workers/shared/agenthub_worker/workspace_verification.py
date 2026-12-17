"""Fixed checks on a committed, isolated copy of an authorized Git workspace."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time

from agenthub_protocol.verification import (
    COMMIT, PROJECT_TESTS, claim_signature, digest, normalize_contract, validate_report,
)
from agenthub_protocol.workspace_snapshot import normalize_git_remote_fingerprint
from agenthub_worker.strict_process import run_strict_process
from agenthub_worker.work_lease import WorkLeaseWatchdog


def trusted_roots() -> set[Path]:
    """Local operator opt-in for *executing* project code. Never read this from the job."""
    return _local_roots("AGENTHUB_TRUSTED_VERIFICATION_ROOTS")


def _local_roots(variable: str) -> set[Path]:
    try:
        raw = json.loads(os.getenv(variable, "[]"))
        if not isinstance(raw, list):
            return set()
        return {Path(p).resolve(strict=True) for p in raw
                if isinstance(p, str) and Path(p).is_absolute() and Path(p).is_dir()}
    except (OSError, RuntimeError, ValueError, RecursionError):
        return set()


def _environment(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "LANG", "LC_ALL",
    }}
    for key in ("TMP", "TEMP", "TMPDIR", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        env[key] = str(home)
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
               GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1", GIT_ALLOW_PROTOCOL="file",
               GIT_LFS_SKIP_SMUDGE="1", CI="true", NPM_CONFIG_USERCONFIG=os.devnull,
               NPM_CONFIG_AUDIT="false", NPM_CONFIG_FUND="false")
    return env


def _sensitive(path: str) -> bool:
    parts = path.casefold().replace("\\", "/").split("/")
    name = parts[-1]
    return bool({".ssh", ".aws", ".gnupg", ".codex", ".kube", ".secrets"} & set(parts)
                or name in {".env", ".npmrc", ".pypirc", "id_rsa", "id_ed25519", "credentials.json",
                            "service-account.json", ".netrc", "auth.json"}
                or (name.startswith(".env.") and name not in {".env.example", ".env.sample"})
                or name.endswith((".pem", ".key", ".p12", ".pfx")))


_SYNTAX = """
from pathlib import Path
for path in Path('.').rglob('*.py'):
    if '.git' not in path.parts:
        compile(path.read_bytes(), str(path), 'exec', dont_inherit=True)
"""


def authenticate_claim(job, client, worker_id, cancellation_event):
    if not isinstance(cancellation_event, WorkLeaseWatchdog) or cancellation_event.is_set():
        raise ValueError("Verification requires a live Work lease")
    token = getattr(client, "worker_token", "")
    signature = job.get("verification_signature")
    if (not token or not worker_id or job.get("worker_id") != worker_id
            or not isinstance(signature, str) or not signature.isascii()
            or not hmac.compare_digest(signature, claim_signature(job, hashlib.sha256(token.encode()).hexdigest()))):
        raise ValueError("Verification claim authentication failed")


def _commit_worktree(root: Path, previous: str, query, cancellation_event):
    """Opt-in for a dedicated linked worktree. Never commit an ordinary checkout."""
    if root not in _local_roots("AGENTHUB_AUTO_COMMIT_WORKTREES") or not (root / ".git").is_file():
        raise ValueError("Verification requires a clean committed workspace")
    git_dir = Path(query("rev-parse", "--absolute-git-dir")).resolve()
    common = Path(query("rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
    if (git_dir.parent != common / "worktrees" or (root / ".git").is_symlink()
            or Path((git_dir / "gitdir").read_text(encoding="utf-8").strip()).resolve() != root / ".git"):
        raise ValueError("Automatic commit requires a linked worktree")
    branch = query("symbolic-ref", "HEAD")
    if not branch.startswith("refs/heads/agenthub/") or query("rev-parse", "HEAD") != previous:
        raise ValueError("Automatic commit needs an unchanged, dedicated agenthub/ branch")

    def paths():
        changed = query("diff", "--no-ext-diff", "--no-textconv", "--name-only", "--no-renames", "-z", previous)
        untracked = query("ls-files", "--others", "--exclude-standard", "-z")
        return {name for name in (changed + untracked).split("\0") if name}

    names = paths()
    if not names or len(names) > 512:
        raise ValueError("Automatic commit requires 1-512 changed paths")
    for name in names:
        path = root / name
        if ("\ufffd" in name or _sensitive(name) or path.name.casefold() == ".gitmodules"
                or path.is_symlink() or not path.resolve().is_relative_to(root)
                or (path.exists() and not path.is_file())):
            raise ValueError("Automatic commit refused a sensitive or unsupported path")
    if cancellation_event.is_set() or query("rev-parse", "HEAD") != previous or paths() != names:
        raise ValueError("Automatic commit candidate or authority changed")
    # Literal paths avoid reinterpreting filenames as pathspecs. Hooks and
    # signing are disabled and no remote operation is performed.
    query("--literal-pathspecs", "add", "--all", "--", *sorted(names))
    if (paths() != names or query("diff", "--name-only", "-z")
            or query("ls-files", "--others", "--exclude-standard", "-z")
            or query("rev-parse", "HEAD") != previous or query("symbolic-ref", "HEAD") != branch
            or cancellation_event.is_set()):
        raise ValueError("Automatic commit candidate or authority changed")
    # Inspect and commit the same immutable tree. Compare-and-swap the original
    # branch so a concurrent user commit cannot become our parent or be replaced.
    tree = query("write-tree")
    entries = query("diff", "--raw", "--no-renames", "-z", previous, tree).split("\0")
    if (set(entries[1::2]) != names or any(item.split(" ")[1] not in {"100644", "100755", "000000"}
                                           for item in entries[::2] if item)):
        raise ValueError("Automatic commit refuses unexpected paths, links or submodules")
    commit = query("-c", "user.name=AgentHub Worker", "-c", "user.email=worker@agenthub.invalid",
                   "commit-tree", "--no-gpg-sign", tree, "-p", previous,
                   "-m", "Record worktree changes for verification")
    if (not COMMIT.fullmatch(commit) or query("symbolic-ref", "HEAD") != branch
            or query("write-tree") != tree or cancellation_event.is_set()):
        raise ValueError("Automatic commit candidate or authority changed")
    query("update-ref", "--no-deref", branch, commit, previous)
    return commit


def observe_commit(workspace, spec, cancellation_event, *, previous=None):
    """Record the actual Git revision outside the model's response."""
    git = shutil.which("git")
    if not git or not COMMIT.fullmatch(spec["base"]):
        raise ValueError("Verification requires Git and a prepared base")
    with tempfile.TemporaryDirectory(prefix="agenthub-revision-") as temp:
        env = _environment(Path(temp))
        def query(*args):
            proc, truncated = run_strict_process(
                [git, "-c", "core.fsmonitor=false", "-c", "core.hooksPath=" + temp, *args],
                cwd=workspace.validate(), env=env, timeout_seconds=30,
                cancellation_event=cancellation_event,
            )
            if proc.returncode or truncated:
                raise ValueError("Git writer prerequisite failed")
            return proc.stdout.rstrip("\r\n")

        if (Path(query("rev-parse", "--show-toplevel")).resolve() != Path(workspace.validate())
                or normalize_git_remote_fingerprint(query("config", "--get", "remote.origin.url")) != spec["remote"]):
            raise ValueError("Verification repository identity changed")
        committed = None
        if previous and query("status", "--porcelain=v1", "--untracked-files=normal"):
            committed = _commit_worktree(Path(workspace.validate()), previous, query, cancellation_event)
        if query("status", "--porcelain=v1", "--untracked-files=normal"):
            raise ValueError("Verification requires a clean committed workspace")
        head = query("rev-parse", "--verify", "HEAD^{commit}")
        if not COMMIT.fullmatch(head) or head == previous or (committed and committed != head):
            raise ValueError("Writer did not produce a new commit")
        query("merge-base", "--is-ancestor", previous or spec["base"], head)
        return head


def execute_workspace_verification(job, *, client, worker_id, registered_workspace_roots, cancellation_event):
    from agenthub_worker.executor import _strict_work_workspace
    authenticate_claim(job, client, worker_id, cancellation_event)
    payload = job["payload"]
    envelope = payload["work_execution"]
    if (set(payload) != {"task_id", "controls", "work_execution", "timeout_seconds", "verification"}
            or envelope.get("enforce_workspace_controls") is not True
            or envelope.get("require_cancellation") is not True
            or envelope.get("authority_ceiling") != "read_workspace"
            or not isinstance(cancellation_event, WorkLeaseWatchdog)
            or cancellation_event.is_set()):
        raise ValueError("Verification requires a live read-only Work lease")
    workspace = _strict_work_workspace(job, registered_workspace_roots)
    report = run_workspace_checks(workspace, payload["verification"], payload["timeout_seconds"], cancellation_event)
    return json.dumps(report, separators=(",", ":"))


def run_workspace_checks(workspace, spec, timeout_seconds, cancellation_event):
    """Run the same presets for a leased check and a local, authorized merge preflight."""
    checks = sorted(set(normalize_contract(spec["checks"]).values()), key=lambda p: (p in PROJECT_TESTS, p))
    root = Path(workspace.validate())
    if not COMMIT.fullmatch(spec["base"]):
        raise ValueError("Invalid verification base")
    if PROJECT_TESTS.intersection(checks) and root not in trusted_roots():
        raise ValueError("Project tests require explicit local authorization for this workspace")
    executable = shutil.which("git")
    if not executable:
        raise ValueError("Verification requires Git")
    with tempfile.TemporaryDirectory(prefix="agenthub-verify-") as temp:
        tmp = Path(temp).resolve()
        if tmp.is_relative_to(root):
            raise ValueError("Verification scratch space must be outside the workspace")
        home, copy = tmp / "home", tmp / "candidate"
        home.mkdir()
        env = _environment(home)
        git = [executable, "-c", "core.hooksPath=" + str(tmp / "disabled-hooks"),
               "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
               "-c", "submodule.recurse=false", "-c", "core.quotePath=false"]
        deadline = time.monotonic() + min(timeout_seconds, 3600)

        def run(argv, cwd):
            workspace.validate()
            remaining = int(deadline - time.monotonic())
            if remaining <= 0:
                raise RuntimeError("Verification timed out")
            process, truncated = run_strict_process(
                argv, cwd=str(cwd), env=env, timeout_seconds=min(remaining, 600),
                cancellation_event=cancellation_event,
            )
            if truncated:
                raise RuntimeError("Verification output exceeded the capture limit")
            return process

        def require_git(*args, cwd=root):
            result = run([*git, *args], cwd)
            if result.returncode:
                raise ValueError("Git verification prerequisite failed")
            return result.stdout.rstrip("\r\n")

        def inspect_source():
            if Path(require_git("rev-parse", "--show-toplevel")).resolve() != root:
                raise ValueError("Verification requires the repository root")
            remote = require_git("config", "--get", "remote.origin.url")
            if normalize_git_remote_fingerprint(remote) != spec["remote"]:
                raise ValueError("Verification repository identity changed")
            if require_git("status", "--porcelain=v1", "--untracked-files=normal"):
                raise ValueError("Verification requires a clean committed workspace")
            head = require_git("rev-parse", "--verify", "HEAD^{commit}")
            if not COMMIT.fullmatch(head):
                raise ValueError("Invalid candidate commit")
            return head

        candidate = inspect_source()
        if spec.get("candidate") and spec["candidate"] != candidate:
            raise ValueError("Candidate differs from the approved commit")
        base = spec["base"]
        require_git("merge-base", "--is-ancestor", base, candidate)
        for head in spec["writers"]:
            if not COMMIT.fullmatch(head):
                raise ValueError("Invalid writer commit")
            require_git("merge-base", "--is-ancestor", head, candidate)
        require_git("clone", "--local", "--no-hardlinks", "--no-checkout", "--quiet",
                    "--", str(root), str(copy), cwd=tmp)
        # A checkout may otherwise materialize a link pointing outside the copy.
        entries = require_git("ls-tree", "-rz", candidate, cwd=copy)
        if any(not item.startswith(("100644 ", "100755 ")) for item in entries.split("\0") if item):
            raise ValueError("Verification does not materialize links or submodules")
        require_git("checkout", "--detach", "--quiet", candidate, cwd=copy)
        results = []
        npm_installed = False
        for preset in checks:
            start = time.monotonic()
            timed_out = False
            try:
                if preset == "git_diff":
                    proc = run([*git, "diff", "--no-ext-diff", "--no-textconv", "--check", base, candidate], copy)
                elif preset == "sensitive_paths":
                    proc = run([*git, "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                                "--name-only", "--diff-filter=ACMRT", "-z", base, candidate], copy)
                    if proc.returncode == 0 and any(_sensitive(p) for p in proc.stdout.split("\0") if p):
                        proc.returncode = 1
                elif preset == "python_syntax":
                    proc = run([sys.executable, "-I", "-S", "-c", _SYNTAX], copy)
                elif preset in {"unittest", "pytest"}:
                    args = ["unittest", "discover"] if preset == "unittest" else ["pytest", "-q"]
                    proc = run([sys.executable, "-I", "-m", *args], copy)
                    if preset == "unittest" and "Ran 0 tests" in proc.stderr:
                        proc.returncode = 1
                else:
                    npm = shutil.which("npm")
                    if not npm or not (copy / "package-lock.json").is_file():
                        raise ValueError("Node verification needs npm and a committed package-lock.json")
                    if not npm_installed:
                        proc = run([npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund"], copy)
                        npm_installed = proc.returncode == 0
                    if npm_installed:
                        proc = run([npm, "run", preset.removeprefix("npm_")], copy)
                code = proc.returncode
                output_hash = digest([proc.stdout, proc.stderr])
            except RuntimeError as exc:
                if not str(exc).startswith("Work CLI timed out after "):
                    raise
                timed_out, code, output_hash = True, 124, digest(["timeout"])
            results.append({"preset": preset, "exit_code": code, "timed_out": timed_out,
                            "duration_ms": int((time.monotonic() - start) * 1000),
                            "output_sha256": output_hash})
        if inspect_source() != candidate or cancellation_event.is_set():
            raise ValueError("Verification candidate or authority changed")
        results.sort(key=lambda row: row["preset"])
        report = {"spec_sha256": digest(spec), "candidate": candidate, "results": results}
        validate_report(report, spec)
        return report
