"""Opt-in, disposable real-provider acceptance; never imports test fixtures.

Run one provider at a time with the project Python environment:
  python -u scripts/acceptance/real-agent-acceptance.py --provider codex --run-real-cli
  python -u scripts/acceptance/real-agent-acceptance.py --provider claude --run-real-cli

Creates only real-agent-acceptance-* repositories under --temp-root, a new provider
session, and a loopback API with a fresh SQLite database. Existing provider
credentials are read by the CLI, but no existing conversation is selected.
--resume-acceptance-dir may reuse ONLY a session this harness created; it starts
a new API database and preserves all earlier results. No deployment or cleanup.
Raw CLI diagnostics, reports and local paths are private acceptance artifacts,
not automatically redacted publication material. No credentials are dumped.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import site
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid


ROOT = Path(__file__).resolve().parents[2]
for source in (ROOT / "apps/api", ROOT / "packages/protocol", ROOT / "workers/shared"):
    sys.path.insert(0, str(source))
if (ROOT / ".deps").is_dir():
    # Also loads the isolated pywin32 .pth required by the official MCP SDK.
    site.addsitedir(str(ROOT / ".deps"))


def save_json(path: Path, data: dict) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def git(root: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-c", "core.hooksPath=", "-c", "commit.gpgsign=false", "-c", "core.fsmonitor=false",
         "-C", str(root), *arguments], capture_output=True, text=True, encoding="utf-8",
        timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode:
        raise RuntimeError(f"Disposable Git operation failed: {result.stderr[:1000]}")
    return result.stdout.strip()


def owned_directory(value: str, temp_root: Path) -> Path:
    path = Path(value).expanduser().resolve()
    if path.parent != temp_root or not path.name.startswith("real-agent-acceptance-"):
        raise ValueError("Resume is restricted to direct real-agent-acceptance-* children of --temp-root")
    if not path.is_dir() or not (path / "harness-owner.json").is_file():
        raise ValueError("Resume directory has no harness ownership record")
    return path


def prepare_owned_workspace(args):
    temp_root = Path(args.temp_root).expanduser().resolve()
    temp_root.mkdir(parents=True, exist_ok=True)
    if args.resume_acceptance_dir:
        directory = owned_directory(args.resume_acceptance_dir, temp_root)
        owner = json.loads((directory / "harness-owner.json").read_text(encoding="utf-8"))
        if owner.get("schema") != "agenthub.real-acceptance-owner.v2" or owner.get("provider") != args.provider:
            raise ValueError("This directory was not created for the selected provider by this harness")
        workspace = (directory / "workspace").resolve()
        if workspace.parent != directory or owner.get("workspace") != str(workspace):
            raise ValueError("Harness workspace identity changed")
        if not owner.get("provider_session_id"):
            raise ValueError("No completed new-session checkpoint exists; create a fresh acceptance directory")
        if git(workspace, "rev-parse", "HEAD") != owner["base_commit"] or git(workspace, "status", "--porcelain"):
            raise ValueError("Refusing to resume a changed acceptance repository")
        for filename, digest in owner["marker_sha256"].items():
            if Path(filename).name != filename or hashlib.sha256((workspace / filename).read_bytes()).hexdigest() != digest:
                raise ValueError("Acceptance marker changed")
        return directory, workspace, owner
    directory = Path(tempfile.mkdtemp(prefix="real-agent-acceptance-", dir=temp_root)).resolve()
    workspace = directory / "workspace"
    workspace.mkdir()
    markers = {"marker-alpha.txt": "AGENTHUB_ALPHA_" + uuid.uuid4().hex,
               "marker-beta.txt": "AGENTHUB_BETA_" + uuid.uuid4().hex}
    for filename, marker in markers.items():
        (workspace / filename).write_text(marker + "\n", encoding="utf-8")
    git(workspace, "init")
    git(workspace, "add", *markers)
    git(workspace, "-c", "user.name=AgentHub Acceptance", "-c", "user.email=acceptance@example.invalid",
        "commit", "-m", "Disposable acceptance markers")
    git(workspace, "remote", "add", "origin", "https://example.invalid/agenthub/" + directory.name + ".git")
    owner = {"schema": "agenthub.real-acceptance-owner.v2", "provider": args.provider,
             "workspace": str(workspace), "base_commit": git(workspace, "rev-parse", "HEAD"),
             "marker_sha256": {name: hashlib.sha256((workspace / name).read_bytes()).hexdigest() for name in markers},
             "created_at": datetime.now(timezone.utc).isoformat()}
    save_json(directory / "harness-owner.json", owner)
    return directory, workspace, owner


def create_provider_session(args, directory: Path, workspace: Path, owner: dict) -> str:
    from agenthub_worker.strict_process import run_strict_process
    from agenthub_worker.executor import _codex_capacity_event
    if owner.get("provider_session_id"):
        print("Reusing only the fresh provider session recorded by this harness", flush=True)
        return owner["provider_session_id"]
    prompt = "This is a disposable AgentHub integration acceptance session. Reply only READY. Do not inspect or modify any files."
    if args.provider == "codex":
        executable = Path(args.codex_exe).resolve()
        arguments = [str(executable), "-C", str(workspace), "--sandbox", "read-only", "--ask-for-approval", "never",
                     *(["--model", args.model] if args.model else []),
                     "exec", *(["--ignore-user-config", "-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"']
                               if args.ignore_codex_config else []),
                     "--skip-git-repo-check", "--json", "--output-last-message", str(directory / "initial-message.txt"), prompt]
    else:
        executable = Path(args.claude_exe or shutil.which("claude") or "missing-claude").resolve()
        # No --resume flag: this must create an entirely new provider conversation.
        arguments = [str(executable), "-p", "--permission-mode", "plan", "--output-format", "json",
                     *(["--model", args.model] if args.model else []), prompt]
    if not executable.is_file():
        raise ValueError(f"Provider executable does not exist: {executable}")
    result, truncated = run_strict_process(arguments, cwd=str(workspace), env=dict(os.environ),
                                         timeout_seconds=args.timeout, cancellation_event=None,
                                         reject_provider_capacity=_codex_capacity_event if args.provider == "codex" else None)
    (directory / "initial-cli.stdout").write_text(result.stdout, encoding="utf-8")
    (directory / "initial-cli.stderr").write_text(result.stderr, encoding="utf-8")
    if result.returncode or truncated:
        raise RuntimeError("Fresh provider session failed; inspect only this harness's initial-cli logs")
    session_id = None
    for line in result.stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if args.provider == "codex" and event.get("type") == "thread.started":
            session_id = event.get("thread_id")
        elif args.provider == "claude" and isinstance(event.get("session_id"), str):
            if event.get("is_error"):
                raise RuntimeError("Claude initial session returned an error; inspect the isolated log")
            session_id = event["session_id"]
    if not session_id:
        raise RuntimeError("Provider did not return a new conversation identity")
    # Both supported providers use UUIDs. Never accept --last or an arbitrary path.
    uuid.UUID(session_id)
    owner["provider_session_id"] = session_id
    save_json(directory / "harness-owner.json", owner)
    return session_id


@contextmanager
def loopback_api(app):
    import uvicorn
    bound = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    bound.bind(("127.0.0.1", 0))
    bound.listen(128)
    port = bound.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                         access_log=False, log_config=None))
    thread = threading.Thread(target=lambda: server.run(sockets=[bound]), name="acceptance-api", daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    try:
        while not server.started:
            if not thread.is_alive() or time.monotonic() >= deadline:
                raise RuntimeError("Isolated API failed to start")
            time.sleep(0.05)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=15)
        bound.close()
        if thread.is_alive():
            raise RuntimeError("Isolated API did not shut down")


def run_acceptance(args, directory: Path, workspace: Path, owner: dict, session_id: str):
    import httpx
    from agenthub_worker.client import AgentHubClient
    from agenthub_worker.runtime import WorkerRuntime
    from app.core.config import Settings
    from app.factory import create_app
    from app.models import Job, ResourceAccessDelegation, WorkArtifactEvidence, WorkArtifactVerification, WorkExecutionLink, WorkRunControl

    attempt = directory / ("attempt-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6])
    attempt.mkdir()
    result = {"schema": "agenthub.real-acceptance-result.v2", "provider": args.provider,
              "workspace": str(workspace), "provider_session_id": session_id, "status": "starting"}
    def checkpoint(status, **fields):
        result.update(status=status, **fields)
        save_json(attempt / "acceptance-result.json", result)
        print(f"{args.provider}: {status}", flush=True)

    class RecordedClient(AgentHubClient):
        def claim_job(self):
            job = super().claim_job()
            if job is not None:
                if job["target_session_id"] != session_id or job["worker_id"] != worker_id:
                    raise AssertionError("A job escaped the harness session/worker scope")
                save_json(attempt / f"claim-{job['job_id']}.json", job)
                if job["kind"] in {"session_input", "workspace_verify"}:
                    assert job["payload"]["timeout_seconds"] == args.timeout
                if job["kind"] == "workspace_verify":
                    assert args.verify and job.get("verification_signature")
                    assert job["payload"]["work_execution"]["authority_ceiling"] == "read_workspace"
                    assert not job["payload"]["controls"].get("model")
                if job["kind"] == "session_input":
                    assert job["work_lease"]["job_id"] == job["job_id"]
                    assert job["payload"]["work_execution"]["require_cancellation"] is True
                    assert job["payload"]["work_execution"]["enforce_workspace_controls"] is True
                    controls = job["payload"]["controls"]
                    assert not controls.get("yolo")
                    if args.model:
                        assert controls["model"] == args.model
                    if args.provider == "codex":
                        assert controls.get("sandbox_mode") == "read-only"
                    else:
                        assert controls.get("permission_mode") == "plan"
            return job

        def complete_job(self, job_id, result_text):
            (attempt / f"terminal-{job_id}.txt").write_text(result_text, encoding="utf-8")
            return super().complete_job(job_id, result_text)

        def heartbeat(self, payload):
            response = super().heartbeat(payload)
            leases = response.get("active_work_leases", [])
            if leases:
                save_json(attempt / "latest-renewal.json", {"active_job_ids": payload["active_job_ids"], "leases": leases})
            return response

    bootstrap_secret = uuid.uuid4().hex
    registration_secret = uuid.uuid4().hex
    settings = Settings(_env_file=None, database_url=f"sqlite+pysqlite:///{(attempt / 'agenthub.db').as_posix()}",
        bootstrap_token=bootstrap_secret, worker_registration_token=registration_secret,
        cookie_secure=False, rate_limit_enabled=False, external_mcp_enabled=False,
        work_graph_enabled=True, work_graph_v2_api_enabled=True, work_graph_v2_canonical_writes_enabled=True,
        orchestration_v1_api_enabled=True, orchestration_v1_writes_enabled=True,
        orchestration_v1_scheduler_enabled=True, orchestration_v1_scheduler_interval_seconds=1,
        runtime_fabric_enabled=True, file_transfer_dir=str(attempt / "transfers"),
        default_session_job_timeout_seconds=args.timeout, notification_webhook_url="", expo_push_enabled=False)
    app = create_app(settings)
    worker_id = "acceptance-" + args.provider + "-" + uuid.uuid4().hex[:12]
    runtime = None
    try:
        with loopback_api(app) as url, httpx.Client(base_url=url, timeout=30, trust_env=False) as user:
            headers = {}
            def request(method, path, body=None, *, extra_headers=None):
                response = user.request(method, path, json=body, headers={**headers, **(extra_headers or {})})
                if response.status_code != 200:
                    raise RuntimeError(f"{method} {path} failed {response.status_code}: {response.text[:1800]}")
                return response.json()
            auth = request("POST", "/api/auth/bootstrap", {"bootstrap_token": bootstrap_secret,
                "email": "acceptance@example.com", "password": "Synthetic isolated acceptance " + uuid.uuid4().hex})
            headers = {"X-CSRF-Token": auth["csrf_token"], "X-AgentHub-Space": auth["space"]["space_id"]}
            worker = request("POST", "/api/workers/register", {"worker_id": worker_id, "machine_name": "Disposable acceptance",
                "os": "windows" if os.name == "nt" else "linux", "reachable_backends": [args.provider],
                "workspace_roots": [workspace.as_posix()], "capabilities": {args.provider: True}},
                extra_headers={"Authorization": "Bearer " + registration_secret})
            request("PATCH", f"/api/workers/{worker_id}/runtime-settings", {
                "max_concurrent_jobs": 1, "heartbeat_interval_seconds": 1, "job_poll_interval_seconds": 1})
            api_client = RecordedClient(url, worker_id, worker["worker_token"], mode="public_relay")
            discovery = [{"session_id": session_id, "backend": args.provider, "worker_id": worker_id,
                "workspace_root": workspace.as_posix(), "project_name": "isolated-acceptance",
                "runtime_session_ref": session_id, "status": "ready", "title": "Disposable two-step acceptance",
                "activity_summary": "", "last_message": "", "runtime_metadata": {}, "metadata": {}, "controls": {}}]
            runtime = WorkerRuntime(api_client, worker_id, [workspace], lambda: {args.provider: True},
                lambda roots: discovery, background_jobs=True, max_concurrent_jobs=1,
                heartbeat_interval_seconds=1, job_poll_interval_seconds=1,
                runtime_event_state_dir=attempt / "runtime-outbox")
            runtime.run_once()
            assert runtime.runtime_fabric_enabled
            project = request("POST", "/api/work-graph/v2/projects", {"mutation_id": "acceptance-project", "name": "Isolated real " + args.provider})
            project_id = project["project_id"]
            prepared = request("POST", f"/api/work-graph/v2/projects/{project_id}/execution-environments/prepare",
                               {"mutation_id": "acceptance-prepare", "session_id": session_id})
            assert request("POST", f"/api/work-graph/v2/projects/{project_id}/execution-environments/prepare",
                           {"mutation_id": "acceptance-prepare", "session_id": session_id}) == prepared
            runtime.start_heartbeat_poller()
            runtime.start_job_poller()
            deadline = time.monotonic() + 60
            while True:
                environments = request("GET", f"/api/work-graph/v2/projects/{project_id}/execution-environments")
                if any(item.get("ready") for item in environments["items"]):
                    break
                with app.state.SessionLocal() as db:
                    preparation_job = db.query(Job).filter_by(job_id=prepared["job_id"]).one()
                    if preparation_job.status == "failed":
                        raise RuntimeError(f"Preparation failed: {preparation_job.error_text}")
                if time.monotonic() >= deadline:
                    save_json(attempt / "environments.json", environments)
                    raise RuntimeError("Environment preparation did not become ready")
                time.sleep(0.25)
            checkpoint("environment_ready", preparation_job_id=prepared["job_id"], project_id=project_id)
            roles = ["planner", "verifier"] if args.verify else ["planner"]
            profile = request("POST", "/api/orchestration/v1/agent-profiles", {"mutation_id": "acceptance-profile",
                "expected_version": 0, "display_name": "Isolated read-only " + args.provider, "owner_type": "user",
                "provider": args.provider, "worker_selector": {"worker_ids": [worker_id]}, "capabilities": ["read"],
                "allowed_roles": roles, "max_concurrency": 1, "cost_priority": 1, "status": "ready",
                **({"model_policy": {"role_models": {"planner": args.model}}} if args.model else {})})
            request("POST", f"/api/orchestration/v1/agent-profiles/{profile['profile_id']}/grants", {
                "mutation_id": "acceptance-profile-grant", "expected_version": 0, "project_id": project_id,
                "allowed_roles": roles, "authority_ceiling": "read_workspace"})
            # Preparation may advance the project's graph version; read it live.
            with app.state.SessionLocal() as db:
                from app.models import WorkProject
                graph_version = db.get(WorkProject, project_id).graph_version
            task = request("POST", "/api/work-graph/v2/tasks", {"mutation_id": "acceptance-task", "project_id": project_id,
                "expected_version": graph_version, "title": "Read both markers in two dependent steps",
                "brief_markdown": "Read marker-alpha.txt and marker-beta.txt in this repository. Report both exact strings. Do not edit any file.",
                "acceptance_criteria": ["Both independent step reports contain both exact marker strings and the repository is unchanged."]
                + (["Check the diff format", "Check sensitive paths"] if args.verify else []),
                **({"verification_contract": {"criterion-2": "git_diff", "criterion-3": "sensitive_paths"}}
                   if args.verify else {})})
            head_id = task["task_head_id"]
            def step(key, label, dependencies):
                return {"key": key, "kind": "research", "title": label,
                    "objective_markdown": f"Read marker-alpha.txt and marker-beta.txt from the current workspace using read-only tools. Return {label} followed by the exact full contents of both files. Do not modify files or read outside this repository.",
                    "required_capabilities": ["read"], "authority_ceiling": "read_workspace", "depends_on": dependencies}
            steps = [step("first", "STEP_ONE", []), step("second", "STEP_TWO", ["first"])]
            if args.verify:
                steps.append({"key": "verify", "kind": "test", "title": "Verify commit",
                              "objective_markdown": "Run the two frozen Git checks on the prepared workspace.",
                              "required_capabilities": ["read"], "authority_ceiling": "read_workspace",
                              "depends_on": ["second"]})
            run = request("POST", f"/api/work-graph/v2/tasks/{head_id}/execution-plan", {
                "mutation_id": "acceptance-plan", "expected_task_version": task["version"], "steps": steps})
            with app.state.SessionLocal() as db:
                assert db.query(Job).filter_by(kind="session_input").count() == 0
            control = request("POST", f"/api/orchestration/v1/work-runs/{run['run_id']}/start", {
                "mutation_id": "acceptance-start", "expected_run_version": run["version"], "expected_version": 0,
                "max_attempts": len(steps), "max_cost_units": 1000 * len(steps)})
            checkpoint("continuous_run_started", task_head_id=head_id, run_id=run["run_id"], control_id=control["control_id"])
            # No manual dispatch/acquire call: only the real lifespan scheduler
            # can create these jobs, and the actual WorkerRuntime claims them.
            deadline = time.monotonic() + args.timeout * len(steps) + 90
            previous = None
            while True:
                with app.state.SessionLocal() as db:
                    jobs = db.query(Job).filter(Job.kind.in_(("session_input", "workspace_verify"))).order_by(Job.created_at).all()
                    states = [(job.job_id, job.status) for job in jobs]
                    failures = [job for job in jobs if job.status in {"failed", "cancelled"}]
                    if failures:
                        raise RuntimeError("Real execution failed: " + "; ".join(f"{job.job_id}: {job.error_text}" for job in failures))
                if states != previous:
                    checkpoint("real_steps_running", jobs=states)
                    previous = states
                if len(states) == len(steps) and all(state == "succeeded" for _, state in states):
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError("Continuous execution exceeded its bounded acceptance timeout")
                time.sleep(0.25)
            detail = request("GET", f"/api/work-graph/v2/tasks/{head_id}")
            assert detail["current_proposal"] is None
            assert len(detail["evidence"]) == len(steps)
            if args.model:
                assert [e.get("selected_model") for e in detail["executions"]
                        if e.get("job_kind") == "session_input"] == [args.model, args.model]
            if args.verify:
                checks = [execution["verification"] for execution in detail["executions"] if execution.get("verification")]
                assert len(checks) == 1 and checks[0]["passed"]
                assert checks[0]["candidate"] == owner["base_commit"]
                assert checks[0]["verdicts"] == {"git_diff": True, "sensitive_paths": True}
            markers = [(workspace / filename).read_text(encoding="utf-8").strip() for filename in owner["marker_sha256"]]
            reports = []
            evidence_ids = []
            manual_ids = []
            for evidence in detail["evidence"]:
                evidence_id = evidence["artifact_evidence_id"]
                content = request("GET", f"/api/work-graph/v2/tasks/{head_id}/evidence/{evidence_id}/content")
                report = content["content_markdown"]
                assert content["sha256"] == hashlib.sha256(report.encode("utf-8")).hexdigest()
                evidence_ids.append(evidence_id)
                if evidence["content_kind"] == "verification":
                    assert args.verify and set(evidence["criterion_keys"]) == {"criterion-2", "criterion-3"}
                    assert len(evidence["criterion_verifications"]) == 2
                    continue
                assert evidence["verification_state"] == "hash_verified"
                assert all(marker in report for marker in markers), "The real report did not include both file contents"
                reports.append(report)
                manual_ids.append(evidence_id)
                (attempt / f"evidence-{evidence_id}.txt").write_text(report, encoding="utf-8")
            assert any("STEP_ONE" in report for report in reports)
            assert any("STEP_TWO" in report for report in reports)
            assert git(workspace, "status", "--porcelain") == ""
            assert git(workspace, "rev-parse", "HEAD") == owner["base_commit"]
            for filename, digest in owner["marker_sha256"].items():
                assert hashlib.sha256((workspace / filename).read_bytes()).hexdigest() == digest
            with app.state.SessionLocal() as db:
                jobs = db.query(Job).filter_by(kind="session_input").order_by(Job.created_at).all()
                assert len(jobs) == 2 and jobs[0].completed_at <= jobs[1].created_at
                assert {link.link_reason for link in db.query(WorkExecutionLink)} == {"continuous_dispatch"}
                assert db.query(WorkArtifactVerification).count() == (2 if args.verify else 0)
                assert db.query(WorkArtifactEvidence).count() == len(steps)
                if args.verify:
                    verifier = db.query(Job).filter_by(kind="workspace_verify").one()
                    assert jobs[1].completed_at <= verifier.created_at
                assert db.query(ResourceAccessDelegation).filter_by(resource_type="job").count() >= 3
            checkpoint("independent_evidence_checks_passed", evidence_ids=evidence_ids, repository_clean=True)
            # The synthetic reviewer can assess only the two model reports.
            # Automatic decisions are produced solely by the verification job.
            for index, evidence_id in enumerate(manual_ids):
                request("POST", f"/api/work-graph/v2/evidence/{evidence_id}/verify", {
                    "mutation_id": f"acceptance-verify-{index}", "criterion_key": "criterion-1", "sequence": 1,
                    "decision": "criterion_verified", "reason_classification": "manual_review"})
            detail = request("GET", f"/api/work-graph/v2/tasks/{head_id}")
            request("POST", "/api/work-graph/v2/completion-proposals", {
                "mutation_id": "acceptance-proposal", "run_id": run["run_id"],
                "expected_task_version": detail["task"]["version"], "expected_run_revision": run["revision"],
                "artifact_evidence_ids": sorted(evidence_ids, key=lambda value: value.encode("utf-8")), "note_markdown": "Synthetic test operator checked both real reports, marker hashes, dependency order and unchanged Git state."})
            proposal = request("GET", f"/api/work-graph/v2/tasks/{head_id}")["current_proposal"]
            request("POST", f"/api/work-graph/v2/reviews/{proposal['proposal_id']}/decision", {
                "mutation_id": "acceptance-accept", "expected_task_version": proposal["task_version"],
                "expected_run_revision": proposal["run_revision"], "decision": "accept",
                "note_markdown": "Accepted by the isolated test operator after deterministic checks."})
            final = request("GET", f"/api/work-graph/v2/tasks/{head_id}")
            assert final["task"]["review_state"] == "accepted"
            if args.verify:
                manifest = request("GET", f"/api/work-graph/v2/tasks/{head_id}/merge-check")
                assert manifest["candidate"] == owner["base_commit"] and manifest["writers"] == []
            with app.state.SessionLocal() as db:
                live_control = db.get(WorkRunControl, control["control_id"])
                assert db.query(Job).filter_by(kind="session_input").count() == 2
                control_state = live_control.state
            checkpoint("passed", review_state="accepted", control_state=control_state,
                verified_commit=args.verify, selected_model=args.model,
                flow="authenticated worker → workspace preparation → immutable runtime → atomic plan → explicit bounded start → continuous scheduler → two dependent real CLI steps with lease watchdog → canonical evidence → independent verification → proposal → acceptance")
            runtime.shutdown()
            runtime = None
    except BaseException as error:
        checkpoint("failed", error_type=type(error).__name__, error=str(error)[:2000])
        raise
    finally:
        if runtime is not None:
            runtime.shutdown()
        app.state.db_engine.dispose()
        print(str(attempt / "acceptance-result.json"), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ignore-codex-config", action="store_true",
                        help="Opt in to Codex --ignore-user-config for this isolated trial only")
    parser.add_argument("--model", help="Explicit model for the fresh provider session and the planner role")
    parser.add_argument("--verify", action="store_true", help="Also dispatch two automatic Git checks before approval")
    parser.add_argument("--provider", choices=["codex", "claude"], required=True)
    parser.add_argument("--run-real-cli", action="store_true", help="Explicitly permits three real model turns: new session, then two Work steps")
    parser.add_argument("--codex-exe", default=shutil.which("codex"), help="Codex CLI path; defaults to PATH lookup")
    parser.add_argument("--codex-home", default=str(Path('~/.codex').expanduser()), help="Authenticated Codex home used only by this child process")
    parser.add_argument("--claude-exe", default=shutil.which("claude"), help="Claude CLI path; defaults to PATH lookup")
    parser.add_argument("--temp-root", default=str(ROOT / '.runtime' / 'acceptance'), help="Parent of disposable workspaces; also bounds --resume-acceptance-dir")
    parser.add_argument("--timeout", type=int, default=240)
    parser.add_argument("--resume-acceptance-dir", default=None)
    args = parser.parse_args()
    if args.ignore_codex_config:
        if args.provider != "codex" or args.resume_acceptance_dir:
            parser.error("--ignore-codex-config requires a fresh Codex session")
        os.environ["AGENTHUB_WORK_CODEX_IGNORE_USER_CONFIG"] = "true"
    if args.model is not None:
        from app.agent_pool_service import MODEL_ID_RE
        if not MODEL_ID_RE.fullmatch(args.model):
            parser.error("Invalid model ID")
    if not args.run_real_cli:
        parser.error("No model runs without --run-real-cli")
    if not 60 <= args.timeout <= 600:
        parser.error("--timeout must be between 60 and 600 seconds")
    executable = args.codex_exe if args.provider == 'codex' else args.claude_exe
    if not executable or not Path(executable).expanduser().is_file():
        parser.error(f"Provide an existing --{args.provider}-exe or install that CLI on PATH")
    if args.provider == 'codex':
        args.codex_exe = str(Path(executable).expanduser().resolve())
    else:
        args.claude_exe = str(Path(executable).expanduser().resolve())
    # This process is itself the isolated harness child. No parent environment,
    # provider config, credential or existing conversation is modified.
    if args.provider == "codex":
        os.environ["CODEX_HOME"] = str(Path(args.codex_home).expanduser().resolve())
        os.environ["PATH"] = str(Path(args.codex_exe).resolve().parent) + os.pathsep + os.environ.get("PATH", "")
    elif args.claude_exe:
        os.environ["PATH"] = str(Path(args.claude_exe).resolve().parent) + os.pathsep + os.environ.get("PATH", "")
    directory, workspace, owner = prepare_owned_workspace(args)
    print(str(directory), flush=True)
    session_id = create_provider_session(args, directory, workspace, owner)
    run_acceptance(args, directory, workspace, owner, session_id)


if __name__ == "__main__":
    main()
