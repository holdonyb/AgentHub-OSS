"""Exercise the real API queue, signed claim, isolated process, report and evidence."""
import json
import os
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace

import pytest

from agenthub_protocol.verification import CAPABILITY, TRUSTED_CAPABILITY
from agenthub_protocol.workspace_snapshot import normalize_git_remote_fingerprint
from agenthub_worker.executor import execute_job
from agenthub_worker.merge_check import check_merge
from agenthub_worker.strict_process import strict_process_supported
from app.core.resource_access import grant_worker_creator
from app.core.security import hash_token
from agenthub_worker.work_lease import WorkLeaseWatchdog
from app.core.work_capabilities import STRICT_WORK_CAPABILITIES
from app.models import (
    AgentArtifact, AgentProfile, AgentSession, WorkArtifactEvidence, WorkArtifactVerification,
    RuntimeConversation, RuntimeInstance, Worker, WorkStep, WorkStepLease, WorkTaskRevision, WorkspaceBinding,
)
from tests.conftest import auth_headers, bootstrap_owner
from tests.test_agent_pool_api import _seed_leasable_step
from tests.test_work_graph_api import enabled_work_graph_client

strict = pytest.mark.skipif(not strict_process_supported(), reason="requires a Job Object or delegated cgroup")
WORKER = "worker-lease-api"
TOKEN = "lease-api-worker-token"
WH = {"Authorization": "Bearer " + TOKEN}
REMOTE = "https://example.org/team/repo.git"
WG = "/api/work-graph/v2"
ORCH = "/api/orchestration/v1/work-runs"


def post(client, path, headers, **body):
    response = client.post(path, headers=headers, json=body)
    assert response.status_code == 200, response.text[:1200]
    return response.json()


def repository(root: Path, bad=False):
    root.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-c", "core.autocrlf=false", "-c", "commit.gpgSign=false",
            "-c", "user.name=CI", "-c", "user.email=ci@example.org", *args], cwd=root, text=True).strip()
    git("init", "-q")
    git("remote", "add", "origin", REMOTE)
    git("config", "core.autocrlf", "false")
    (root / "README").write_bytes(b"base\n")
    git("add", "README")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    (root / "demo.py").write_bytes(b"x = 1   \n" if bad else b"x = 1\n")
    git("add", "demo.py")
    git("commit", "-qm", "change")
    return base, git("rev-parse", "HEAD")


def seed(client, root, base):
    settings = client.app.state.settings
    settings.orchestration_v1_api_enabled = settings.orchestration_v1_writes_enabled = True
    auth = bootstrap_owner(client)
    _seed_leasable_step(client, auth["space"]["space_id"], auth["user"]["id"])
    with client.app.state.SessionLocal() as db:
        worker = db.query(Worker).filter_by(worker_id=WORKER).one()
        worker.workspace_roots_json = json.dumps([str(root)])
        worker.os = "windows" if os.name == "nt" else "linux"
        worker.capabilities_json = json.dumps(dict.fromkeys((*STRICT_WORK_CAPABILITIES, CAPABILITY, TRUSTED_CAPABILITY), True))
        db.query(AgentSession).filter_by(session_id="session-lease-api").one().workspace_root = str(root)
        binding = db.get(WorkspaceBinding, "wbd-lease-api")
        binding.workspace_root = str(root)
        binding.observed_base_commit = base
        binding.remote_fingerprint = normalize_git_remote_fingerprint(REMOTE)
        profile = db.get(AgentProfile, "apf-lease-api")
        profile.allowed_roles_json = '["implementer","verifier"]'
        profile.model_policy_json = '{"role_models":{"implementer":"test-code"},"default_model":"test-default"}'
        db.commit()
    return auth_headers(auth)


def task(client, headers, *, mutation_id="new-task", project_version=1, **extra):
    return post(client, WG + "/tasks", headers, project_id="wpr-lease-api", expected_version=project_version,
                mutation_id=mutation_id, title="Verify commits", brief_markdown="Validate output",
                acceptance_criteria=["Diff is clean", "No sensitive files", "Human review"], **extra)


def step(kind="test", **extra):
    return dict(key=kind, kind=kind, title="Check", objective_markdown="Check revision",
                required_capabilities=["git"], authority_ceiling="read_workspace", **extra)


def dispatch(client, headers, task_id, steps):
    run = post(client, f"{WG}/tasks/{task_id}/execution-plan", headers,
               expected_task_version=1, mutation_id="plan", steps=steps)
    path = ORCH + "/" + run["run_id"]
    post(client, path + "/start", headers, expected_run_version=run["version"],
         expected_version=0, mutation_id="start")
    body = post(client, path + "/dispatch", headers, expected_run_version=run["version"],
                expected_control_version=1, max_steps=4, lease_ttl_seconds=300, mutation_id="dispatch")
    job = post(client, "/api/internal/jobs/claim", WH, worker_id=WORKER)
    assert job and job.get("job"), body
    return job["job"]


@strict
@pytest.mark.parametrize("bad", [False, True])
def test_claim_verify_and_release(enabled_work_graph_client, tmp_path, bad):
    client = enabled_work_graph_client
    root = tmp_path / "work tree"
    base, head = repository(root, bad)
    headers = seed(client, root, base)
    created = task(client, headers, verification_contract={"criterion-1": "git_diff", "criterion-2": "sensitive_paths"})
    job = dispatch(client, headers, created["task_head_id"], [step()])
    assert job["kind"] == "workspace_verify" and "model" not in job["payload"]["controls"]
    path = f"/api/internal/jobs/{job['job_id']}/complete"
    invalid = client.post(path, headers=WH, json={"worker_id": WORKER, "result_text": '{"passed":true}'})
    assert invalid.status_code == 422
    watchdog = WorkLeaseWatchdog(job, request_started=time.monotonic())
    try:
        args = dict(client=SimpleNamespace(worker_token=TOKEN), worker_id=WORKER,
                    registered_workspace_roots=(root,), cancellation_event=watchdog)
        with pytest.raises(ValueError, match="authentication"):
            execute_job({**job, "workspace_root": str(tmp_path)}, **args)
        result = execute_job(job, **args)
    finally:
        watchdog.close()
    assert json.loads(result)["candidate"] == head
    done = post(client, path, WH, worker_id=WORKER, result_text=result)
    status = "failed" if bad else "succeeded"
    assert done["job"]["status"] == status
    detail = client.get(f"{WG}/tasks/{created['task_head_id']}", headers=headers).json()
    observed = detail["executions"][0]
    assert observed["verification"]["passed"] is (not bad)
    assert observed["verification"]["candidate"] == head
    assert observed["lease_state"] == "released" and observed["job_status"] == status
    assert observed["grants"] and observed["session_id"] == "session-lease-api"
    assert "verification_signature" not in json.dumps(detail) and TOKEN not in json.dumps(detail)
    assert detail["task"]["review_state"] != "accepted"
    evidence = detail["evidence"][0]
    rejected = client.post(f"{WG}/evidence/{evidence['artifact_evidence_id']}/verify", headers=headers, json={
        "mutation_id": "try-manual", "criterion_key": "criterion-1",
        "predecessor_artifact_verification_id": evidence["criterion_verifications"][0]["artifact_verification_id"],
        "sequence": 2, "decision": "criterion_verified", "reason_classification": "manual_review",
    })
    assert rejected.status_code == 403 and "AUTOMATED_VERIFICATION_FORBIDDEN" in rejected.text
    assert client.post(path, headers=WH, json={"worker_id": WORKER, "result_text": result}).status_code == 409
    with client.app.state.SessionLocal() as db:
        lease = db.get(WorkStepLease, job["work_lease"]["lease_id"])
        assert lease.state == "released" and lease.terminal_reason == "job_" + status
        assert db.get(WorkStep, lease.step_id).execution_state == status
        evidence = db.query(WorkArtifactEvidence).one()
        assert evidence.content_kind == "verification"
        decisions = {v.criterion_key: v.decision for v in db.query(WorkArtifactVerification).all()}
        assert decisions == {"criterion-1": "rejected" if bad else "criterion_verified",
                             "criterion-2": "criterion_verified"}


def test_role_model_controls_reach_lease(enabled_work_graph_client, tmp_path):
    client = enabled_work_graph_client
    root = tmp_path / "code"
    base, _ = repository(root)
    headers = seed(client, root, base)
    from app.orchestration_service import WorkStepLeaseService
    client.app.state.settings.default_session_job_timeout_seconds = 147
    with client.app.state.BgSessionLocal() as background:
        assert WorkStepLeaseService(background).settings is client.app.state.settings
    created = task(client, headers)
    job = dispatch(client, headers, created["task_head_id"], [step("implement")])
    assert job["kind"] == "session_input"
    assert job["payload"]["timeout_seconds"] == 147
    assert job["payload"]["controls"]["model"] == "test-code"
    assert "session_role" not in job["payload"]
    assert job["payload"]["work_execution"]["enforce_workspace_controls"] is True


def test_auto_checks_invalid_plans_and_revoked_claim(enabled_work_graph_client, tmp_path):
    client = enabled_work_graph_client
    root = tmp_path / "code"
    base, _ = repository(root)
    headers = seed(client, root, base)
    for value in [{"criterion-9": "git_diff"}, {"criterion-1": "pytest -c somefile"}, {}, {"criterion-1": "sh"}]:
        response = client.post(WG + "/tasks", headers=headers, json=dict(
            project_id="wpr-lease-api", expected_version=1, mutation_id="bad", title="T", brief_markdown="B",
            acceptance_criteria=["Check"], verification_contract=value,
        ))
        assert response.status_code == 422
    task_id = task(client, headers, verification_contract={"criterion-1": "git_diff"})["task_head_id"]
    for steps in [[step("implement")], [{**step(), "authority_ceiling": "write_workspace"}],
                  [step(), {**step("implement"), "authority_ceiling": "write_workspace"}]]:
        response = client.post(f"{WG}/tasks/{task_id}/execution-plan", headers=headers,
                               json=dict(expected_task_version=1, mutation_id="bad-plan", steps=steps))
        assert response.status_code == 422 and "VERIFICATION_" in response.text
    job = dispatch(client, headers, task_id, [step()])
    post(client, "/api/orchestration/v1/work-step-leases/" + job["work_lease"]["lease_id"] + "/revoke",
         headers, mutation_id="revoked", expected_version=1, reason="operator_override")
    denied = client.post(f"/api/internal/jobs/{job['job_id']}/complete", headers=WH,
                         json=dict(worker_id=WORKER, result_text="{}"))
    assert denied.status_code == 409
    with client.app.state.SessionLocal() as db:
        assert db.query(WorkArtifactEvidence).count() == 0


@strict
@pytest.mark.parametrize("request_rework", [False, True])
def test_writer_commit_verified_and_human_acceptance(enabled_work_graph_client, tmp_path, monkeypatch, request_rework):
    client = enabled_work_graph_client
    root = tmp_path / "write"
    base, _ = repository(root)
    headers = seed(client, root, base)
    task_id = task(client, headers, verification_contract={"criterion-1": "git_diff", "criterion-2": "python_syntax"})["task_head_id"]
    writer = {**step("implement"), "authority_ceiling": "write_workspace"}
    job = dispatch(client, headers, task_id, [writer, step(depends_on=["implement"])])
    assert job["payload"]["work_execution"]["commit_required"]["base"] == base

    def apply_change(job, payload, *args, **kwargs):
        assert payload["controls"]["model"] == "test-code"
        (root / "demo.py").write_bytes(b"x = 2\n")
        subprocess.run(["git", "-c", "user.name=CI", "-c", "user.email=ci@example.org", "-c", "commit.gpgSign=false",
                        "commit", "-qam", "writer"], cwd=root, check=True)
        return "Model report, requires review"

    monkeypatch.setattr("agenthub_worker.executor._execute_session_input_cli", apply_change)
    def perform(job):
        watchdog = WorkLeaseWatchdog(job, request_started=time.monotonic())
        try:
            value = execute_job(job, client=SimpleNamespace(worker_token=TOKEN), worker_id=WORKER,
                                registered_workspace_roots=(root,), cancellation_event=watchdog)
        finally:
            watchdog.close()
        post(client, f"/api/internal/jobs/{job['job_id']}/complete", WH, worker_id=WORKER, result_text=value)

    perform(job)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    def detail():
        return client.get(f"{WG}/tasks/{task_id}", headers=headers).json()
    after = detail()
    run = after["runs"][0]
    assert after["executions"][0]["selected_model"] == "test-code"
    assert any(item["content_kind"] == "git_commit" for item in after["evidence"])
    post(client, ORCH + "/" + run["run_id"] + "/dispatch", headers,
         expected_run_version=run["version"], expected_control_version=1, max_steps=2,
         lease_ttl_seconds=300, mutation_id="verify")
    verification = post(client, "/api/internal/jobs/claim", WH, worker_id=WORKER)["job"]
    assert verification["payload"]["verification"]["writers"] == [head]
    perform(verification)
    checked = detail()
    ids = sorted(item["artifact_evidence_id"] for item in checked["evidence"])
    proposal = dict(mutation_id="propose", expected_task_version=checked["task"]["version"],
                    expected_run_revision=run["revision"], run_id=run["run_id"],
                    artifact_evidence_ids=ids, note_markdown="Ready")
    refused = client.post(WG + "/completion-proposals", headers=headers, json=proposal)
    assert "ARTIFACT_UNVERIFIED" in refused.text
    evidence = next(item for item in checked["evidence"] if "criterion-3" in item["criterion_keys"])
    assert evidence["criterion_keys"] == ["criterion-3"]
    post(client, WG + "/evidence/" + evidence["artifact_evidence_id"] + "/verify", headers,
         mutation_id="manual", criterion_key="criterion-3", predecessor_artifact_verification_id=None,
         sequence=1, decision="criterion_verified", reason_classification="manual_review")
    proposed = post(client, WG + "/completion-proposals", headers, **proposal)
    assert client.get(f"{WG}/tasks/{task_id}/merge-check", headers=headers).status_code == 409
    if request_rework:
        changed = post(client, WG + "/reviews/" + proposed["review_decision_id"] + "/request-changes", headers,
                       mutation_id="rework", expected_task_version=proposed["task_version"],
                       expected_run_revision=run["revision"], reason="Check failure cases")
        current = detail()
        assert current["observed_run_id"] == changed["successor_run_id"]
        assert not current["evidence"] and not current["executions"]
        path = f"{WG}/tasks/{task_id}?run_id="
        assert client.get(path + "wrn-lease-api", headers=headers).status_code == 404
        archived = client.get(path + run["run_id"], headers=headers).json()
        assert archived["observed_run_id"] == run["run_id"] and archived["task"]["current_run_id"] != run["run_id"]
        assert len(archived["evidence"]) == len(ids) and len(archived["executions"]) == 2
        assert not archived["current_proposal"] and not archived["completion_submission_available"]
        assert archived["reviews"][-1]["decision"] == "request_changes"
        return
    accepted = post(client, WG + "/reviews/" + proposed["review_decision_id"] + "/decision", headers,
                    mutation_id="accept", expected_task_version=proposed["task_version"],
                    expected_run_revision=run["revision"], decision="accept", note_markdown="Reviewed candidate")
    assert accepted["review_state"] == "accepted"
    assert detail()["reviews"][-1]["reviewer_actor_id"]
    path = f"{WG}/tasks/{task_id}/merge-check"

    def approval():
        response = client.get(path, headers=headers)
        assert response.status_code == 200, response.text
        assert response.headers["Cache-Control"] == "no-store"
        return response.json()

    from fastapi.testclient import TestClient
    from app.core.deps import SESSION_COOKIE
    from app.models import SessionToken, SpaceMembership, User
    from tests.test_resource_access import _grant
    other = TestClient(client.app)
    try:
        assert other.get(path).status_code == 401
        with client.app.state.SessionLocal() as db:
            member = User(id="acl-member", email="reader@example.org", password_hash="unused", role="operator")
            db.add(member)
            db.flush()
            db.add(SpaceMembership(space_id=headers["X-AgentHub-Space"], user_id=member.id, role="operator"))
            db.add(SessionToken(user_id=member.id, token_hash=hash_token("reader"), csrf_hash=hash_token("csrf")))
            db.commit()
        assert _grant(client, headers, kind="projects", resource="wpr-lease-api", caps=["project.read"]).is_success
        other.cookies.set(SESSION_COOKIE, "reader")
        space_header = {"X-AgentHub-Space": headers["X-AgentHub-Space"]}
        visible = other.get(f"{WG}/tasks/{task_id}", headers=space_header)
        assert visible.status_code == 200 and all(not x["session_id"] for x in visible.json()["executions"])
        assert other.get(path, headers=space_header).status_code in (403, 404)
    finally:
        other.close()
    snapshot = approval()
    assert snapshot["writers"] == [head] and snapshot["candidate"] == head
    receipt = check_merge(root, approval, lambda *_: base)
    assert receipt["candidate"] == head and receipt["main"] == base
    assert receipt["approval_id"] == accepted["review_decision_id"]
    main = iter([base, head])
    with pytest.raises(ValueError, match="changed"):
        check_merge(root, approval, lambda *_: next(main))
    with pytest.raises(ValueError, match="prerequisite"):
        check_merge(root, approval, lambda *_: "e" * 40)
    subprocess.run(["git", "-c", "user.name=CI", "-c", "user.email=ci@example.org",
                    "-c", "commit.gpgSign=false", "commit", "-q", "--allow-empty", "-m", "stale"],
                   cwd=root, check=True)
    with pytest.raises(ValueError, match="approved commit"):
        check_merge(root, approval, lambda *_: base)
    # Revoking only the writer delegation must block an existing approval
    # even if the current verifier and the reviewing user remain authorized.
    from app.models import ResourceAccessDelegation
    with client.app.state.SessionLocal() as db:
        row = db.query(ResourceAccessDelegation).filter_by(
            resource_type="job", resource_id=job["job_id"],
        ).one()
        original = row.context_json
        row.context_json = json.dumps({**json.loads(original), "grants": []})
        db.commit()
    assert client.get(path, headers=headers).status_code == 403
    with client.app.state.SessionLocal() as db:
        db.query(ResourceAccessDelegation).filter_by(
            resource_type="job", resource_id=job["job_id"],
        ).one().context_json = original
        db.commit()
    assert approval() == snapshot
    with client.app.state.SessionLocal() as db:
        db.query(AgentArtifact).filter_by(kind="verification").one().content_markdown = "changed"
        db.commit()
    assert client.get(path, headers=headers).status_code == 409

def add_worker(client, root, base, name="z"):
    worker_id = "worker-" + name
    with client.app.state.SessionLocal() as db:
        source = db.query(Worker).filter_by(worker_id=WORKER).one()
        space = source.space_id
        profile = db.get(AgentProfile, "apf-lease-api")
        profile.max_concurrency = 8
        ids = json.loads(profile.worker_selector_json)["worker_ids"]
        profile.worker_selector_json = json.dumps({"worker_ids": [*ids, worker_id]})
        worker = Worker(
            space_id=space, worker_id=worker_id, machine_name=source.machine_name, os=source.os,
            token_hash=hash_token("token-" + name), reachable_backends_json=source.reachable_backends_json,
            workspace_roots_json=json.dumps([str(root)]), capabilities_json=source.capabilities_json,
            status="online",
        )
        db.add(worker)
        db.flush()
        grant_worker_creator(db, worker, profile.created_by)
        db.add(AgentSession(space_id=space, session_id="session-" + name, backend="codex", worker_id=worker_id,
                            workspace_root=str(root), project_name="agenthub", runtime_session_ref="codex-" + name,
                            status="ready"))
        db.add(RuntimeConversation(conversation_id="cnv-" + name, space_id=space, provider="codex",
                                   provider_scope_ref=worker_id, provider_conversation_ref="codex-" + name,
                                   compat_session_id="session-" + name, active_generation=3))
        db.flush()
        db.add(RuntimeInstance(runtime_id="rtm-" + name, space_id=space, conversation_id="cnv-" + name,
                               generation=3, owner_worker_id=worker_id, adapter_name="codex", adapter_version="1",
                               protocol_version="1", lifecycle_state="active"))
        db.add(WorkspaceBinding(
            workspace_binding_id="wbd-" + name, space_id=space, project_id="wpr-lease-api",
            repository_ref_id="rrf-lease-api", worker_id=worker_id, workspace_root=str(root),
            workspace_root_key=hash_token(str(root)), remote_fingerprint=normalize_git_remote_fingerprint(REMOTE),
            observed_base_commit=base, state="active", created_by_actor_class="worker", created_by_actor_id=worker_id,
        ))
        db.commit()


@pytest.mark.parametrize("layout,expected", [("independent", 2), ("nested", 1), ("same", 1), ("manual", 1)])
def test_dispatch_protects_workspace_across_worker_identities(enabled_work_graph_client, tmp_path, layout, expected):
    client = enabled_work_graph_client
    root = tmp_path / "first"
    base, _ = repository(root)
    headers = seed(client, root, base)
    second = tmp_path / "second"
    if layout == "nested":
        second = root / "nested"
        second.mkdir()
    elif layout == "same":
        second = root
    else:
        subprocess.run(["git", "worktree", "add", "-q", "--detach", str(second), "HEAD"], cwd=root, check=True)
    add_worker(client, second, base)
    options = {} if layout == "manual" else {"verification_contract": {"criterion-1": "git_diff"}}
    task_id = task(client, headers, **options)["task_head_id"]
    writer = {**step("implement"), "authority_ceiling": "write_workspace"}
    first_job = dispatch(client, headers, task_id, [
        writer, {**writer, "key": "branch2"}, step(depends_on=["implement", "branch2"]),
    ])
    assert first_job["payload"]["controls"]["model"] == "test-code"
    detail = client.get(f"{WG}/tasks/{task_id}", headers=headers).json()
    assert len(detail["executions"]) == expected, detail["executions"]
    response = client.post("/api/internal/jobs/claim", headers={"Authorization": "Bearer token-z"},
                           json={"worker_id": "worker-z"})
    if expected == 2:
        assert response.status_code == 200
        second_claim = response.json()
        assert second_claim["job"]["workspace_root"] == str(second)
        assert second_claim["job"]["job_id"] != first_job["job_id"]
        assert second_claim["job"]["payload"]["work_execution"]["commit_required"]["base"] == base
    else:
        assert response.status_code == 204

@pytest.mark.skipif(not os.getenv("AGENTHUB_TEST_POSTGRES_URL"), reason="requires a disposable PostgreSQL database")
def test_postgres_racing_dispatches_only_one_nested_workspace(monkeypatch, tmp_path, isolated_postgres_url):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from fastapi.testclient import TestClient
    from app.core.database import reset_database
    from app.factory import create_app
    from app.models import WorkProject
    from app.orchestration_service import WorkStepLeaseService

    monkeypatch.setenv("AGENTHUB_DATABASE_URL", isolated_postgres_url)
    monkeypatch.setenv("AGENTHUB_BOOTSTRAP_TOKEN", "bootstrap-test-token")
    monkeypatch.setenv("AGENTHUB_COOKIE_SECURE", "false")
    monkeypatch.setenv("AGENTHUB_RATE_LIMIT_ENABLED", "false")
    monkeypatch.setenv("AGENTHUB_WORK_GRAPH_V2_API_ENABLED", "true")
    monkeypatch.setenv("AGENTHUB_WORK_GRAPH_V2_CANONICAL_WRITES_ENABLED", "true")
    monkeypatch.setenv("AGENTHUB_FILE_TRANSFER_DIR", str(tmp_path / "transfers"))
    app = create_app()
    try:
        reset_database(app.state.db_engine)
        with TestClient(app) as client:
            root = tmp_path / "work"
            base, _ = repository(root)
            headers = seed(client, root, base)
            nested = root / "nested"
            nested.mkdir()
            add_worker(client, nested, base)
            runs = []
            for name in ("one", "two"):
                with app.state.SessionLocal() as db:
                    version = db.get(WorkProject, "wpr-lease-api").graph_version
                created = task(client, headers, mutation_id="race-" + name, project_version=version,
                               verification_contract={"criterion-1": "git_diff"})
                plan = post(client, f"{WG}/tasks/{created['task_head_id']}/execution-plan", headers,
                            expected_task_version=1, mutation_id="plan-" + name, steps=[step()])
                post(client, ORCH + "/" + plan["run_id"] + "/start", headers,
                     expected_run_version=plan["version"], expected_version=0, mutation_id="start-" + name)
                runs.append(plan)
            barrier = Barrier(2, timeout=20)
            original = WorkStepLeaseService._resolve_automatic_assignment

            def simultaneous(self, **kwargs):
                # Both requests start before either acquires a lease.
                barrier.wait()
                return original(self, **kwargs)

            monkeypatch.setattr(WorkStepLeaseService, "_resolve_automatic_assignment", simultaneous)

            def dispatch_one(run):
                return client.post(ORCH + "/" + run["run_id"] + "/dispatch", headers=headers, json={
                    "expected_run_version": run["version"], "expected_control_version": 1, "max_steps": 2,
                    "lease_ttl_seconds": 300, "mutation_id": "dispatch-" + run["run_id"],
                })

            with ThreadPoolExecutor(max_workers=2) as pool:
                responses = list(pool.map(dispatch_one, runs))
            for response in responses:
                assert response.status_code in (200, 409), response.text
            with app.state.SessionLocal() as db:
                assert db.query(WorkStepLease).filter_by(state="active").count() == 1
    finally:
        app.state.db_engine.dispose()

def test_stripping_the_contract_cannot_turn_an_automated_job_into_a_manual_job(enabled_work_graph_client, tmp_path):
    client = enabled_work_graph_client
    root = tmp_path / "workspace"
    base, _ = repository(root)
    headers = seed(client, root, base)
    created = task(client, headers, verification_contract={"criterion-1": "git_diff"})
    target = f"{WG}/tasks/{created['task_head_id']}"
    revision_id = client.get(target, headers=headers).json()["task"]["task_revision_id"]
    with client.app.state.SessionLocal() as db:
        revision = db.get(WorkTaskRevision, revision_id)
        assert revision.criterion_schema_version == 2
        criteria = json.loads(revision.acceptance_criteria_json)
        criteria[0].pop("check")
        criteria[0]["verification_contract"] = "manual_review"
        revision.acceptance_criteria_json = json.dumps(criteria)
        db.commit()
    denied = client.post(target + "/execution-plan", headers=headers, json={
        "mutation_id": "altered", "steps": [step("implement")], "expected_task_version": 1,
    })
    assert denied.status_code == 409 and "WORK_GRAPH_TASK_VERSION_CONFLICT" in denied.text
    with client.app.state.SessionLocal() as db:
        assert not db.query(WorkStepLease).count()
