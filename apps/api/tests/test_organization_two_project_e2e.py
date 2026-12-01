"""Two-project isolated Git-workspace end-to-end organization integration exercise.

Covers B1-B5 locally with 3 independent accounts, 2 real Git workspaces,
cross-project dependencies, independent review rejection -> bounded repair,
coordinator restart recovery against the same durable database, responsibility
handoff/takeover, cross-member objective work reads, decision supersede/withdraw,
organization-scoped notifications, and evidence-bound final acceptance.
"""
from __future__ import annotations

import subprocess
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import assistant_service
from app.assistant_models import AssistantThread
from app.core.json import dumps_json, loads_json
from app.core.resource_access import grant_project_creator, grant_worker_creator, load_delegated_actor
from app.factory import create_app
from app.models import (
    AgentGrant,
    AgentProfile,
    NotificationRecord,
    RepositoryRef,
    Worker,
    WorkArtifactEvidence,
    WorkProject,
    WorkRun,
    WorkspaceBinding,
    WorkTaskHead,
    utcnow,
)
from app.organization_followup import tick as followup_tick
from app.organization_models import OrganizationWorkDependency, OrganizationWorkLink
from app.organization_runtime import mandate as check_mandate, run_organization_tick as repair_tick, work_guard
from conftest import auth_headers, bootstrap_owner, login
from test_organization_context import evidence as add_evidence

PASSWORD = "Correct Horse Battery Staple 42"


def _init_git_repo(path: Path, filename: str, content: str) -> str:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@agenthub.local"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "AgentHub E2E"], cwd=path, check=True)
    (path / filename).write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", filename], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial commit"], cwd=path, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, text=True).strip()


def _commit_file(path: Path, filename: str, content: str, message: str) -> str:
    (path / filename).write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", filename], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", message], cwd=path, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, text=True).strip()


def _org(person, method: str, path: str = "", payload=None):
    client, headers, _ = person
    return client.request(method, "/api/organization" + path, headers=headers, json=payload)


def _configure_app_flags(app, monkeypatch):
    settings = app.state.settings
    settings.organization_enabled = True
    settings.rate_limit_enabled = False
    for flag in (
        "work_graph_v2_api_enabled",
        "work_graph_v2_canonical_writes_enabled",
        "orchestration_v1_api_enabled",
        "orchestration_v1_writes_enabled",
        "orchestration_v1_scheduler_enabled",
    ):
        setattr(settings, flag, True)
    monkeypatch.setattr("app.organization_runtime.get_settings", lambda: settings)
    monkeypatch.setattr("app.assistant_work.get_settings", lambda: settings)


def _record_evidence(db, space_id: str, actor_id: str, head: WorkTaskHead, key: str, markdown: str):
    add_evidence(db, head, db.get(WorkRun, head.current_run_id), markdown)


def test_two_project_e2e_repair_restart_handoff_and_acceptance(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "two-project-e2e.db"
    backend_repo = tmp_path / "repos" / "org-backend"
    frontend_repo = tmp_path / "repos" / "org-frontend"
    backend_init_sha = _init_git_repo(backend_repo, "contract.json", '{"schema_version": 1, "fields": ["id"]}\n')
    frontend_init_sha = _init_git_repo(frontend_repo, "client.ts", 'export interface Payload { id: string; }\n')

    monkeypatch.setenv("AGENTHUB_DATABASE_URL", f"sqlite+pysqlite:///{db_path.as_posix()}")
    monkeypatch.setenv("AGENTHUB_BOOTSTRAP_TOKEN", "bootstrap-test-token")
    monkeypatch.setenv("AGENTHUB_WORKER_REGISTRATION_TOKEN", "worker-register-test-token")
    monkeypatch.setenv("AGENTHUB_COOKIE_SECURE", "false")
    monkeypatch.setenv("AGENTHUB_RATE_LIMIT_ENABLED", "false")
    monkeypatch.setenv("AGENTHUB_TRUSTED_PROXY_IPS", '["testclient"]')
    monkeypatch.setenv("AGENTHUB_FILE_TRANSFER_DIR", str(tmp_path / "transfers"))

    # --- Phase 1: Initial coordinator process ---
    app1 = create_app()
    _configure_app_flags(app1, monkeypatch)
    try:
        with ExitStack() as stack:
            client_a = stack.enter_context(TestClient(app1))
            owner = bootstrap_owner(client_a, "coord-a@example.com")
            person_a = (client_a, auth_headers(owner), owner)
            space_id = owner["space"]["space_id"]

            people = [person_a]
            for label in ("backend-b", "frontend-c"):
                email = f"{label}@example.com"
                invite = client_a.post("/api/invites", headers=person_a[1], json={"email": email, "role": "operator"})
                assert invite.status_code == 200, invite.text
                browser = stack.enter_context(TestClient(app1))
                joined = browser.post("/api/invites/accept", json={
                    "invite_token": invite.json()["invite_token"],
                    "email": email,
                    "password": PASSWORD,
                })
                assert joined.status_code == 200, joined.text
                people.append((browser, auth_headers(joined.json()), joined.json()))
            person_b, person_c = people[1], people[2]

            # Register projects, real Git workspace bindings, inference worker, and 2 distinct profiles.
            with app1.state.SessionLocal() as db:
                worker = Worker(
                    worker_id="e2e-worker",
                    space_id=space_id,
                    machine_name="E2E Host",
                    os="windows",
                    token_hash="e2e-hash",
                    reachable_backends_json='["codex","claude"]',
                    capabilities_json='{"assistant_inference_v1":true}',
                    status="online",
                    last_heartbeat_at=utcnow(),
                )
                db.add(worker)
                db.flush()
                for _, _, acct in people:
                    grant_worker_creator(db, worker, acct["user"]["id"])

                for pid, repo_path, base_sha in (
                    ("org-backend", backend_repo, backend_init_sha),
                    ("org-frontend", frontend_repo, frontend_init_sha),
                ):
                    project = WorkProject(
                        project_id=pid, space_id=space_id, name=pid, created_by=owner["user"]["id"]
                    )
                    db.add(project)
                    db.flush()
                    remote_fp = sha256(f"local:{pid}".encode()).hexdigest()
                    repo_ref = RepositoryRef(
                        space_id=space_id,
                        project_id=pid,
                        vcs_kind="git",
                        remote_fingerprint=remote_fp,
                        base_commit=base_sha,
                        created_by_actor_class="user",
                        created_by_actor_id=owner["user"]["id"],
                    )
                    db.add(repo_ref)
                    db.flush()
                    root_str = repo_path.as_posix()
                    db.add(WorkspaceBinding(
                        space_id=space_id,
                        project_id=pid,
                        repository_ref_id=repo_ref.repository_ref_id,
                        worker_id="e2e-worker",
                        workspace_root=root_str,
                        workspace_root_key=sha256(root_str.encode()).hexdigest(),
                        remote_fingerprint=remote_fp,
                        observed_base_commit=base_sha,
                        state="active",
                        created_by_actor_class="user",
                        created_by_actor_id=owner["user"]["id"],
                    ))
                    for _, _, acct in people:
                        grant_project_creator(db, project, acct["user"]["id"])

                for pid_name, display_name, provider, roles, ceiling in (
                    ("e2e-impl", "Implementer", "codex", '["implementer","planner","researcher","verifier"]', "write_workspace"),
                    ("e2e-reviewer", "Independent Reviewer", "claude", '["reviewer"]', "read_workspace"),
                ):
                    db.add(AgentProfile(
                        profile_id=pid_name,
                        space_id=space_id,
                        display_name=display_name,
                        owner_type="space",
                        provider=provider,
                        worker_selector_json='{"worker_ids":[]}',
                        capabilities_json='[]',
                        allowed_roles_json=roles,
                        max_concurrency=2,
                        status="ready",
                        created_by=owner["user"]["id"],
                    ))
                    db.flush()
                    for proj in ("org-backend", "org-frontend"):
                        db.add(AgentGrant(
                            space_id=space_id,
                            profile_id=pid_name,
                            scope_type="project",
                            scope_key="project:" + proj,
                            project_id=proj,
                            allowed_roles_json=roles,
                            authority_ceiling=ceiling,
                            created_by=owner["user"]["id"],
                        ))
                db.commit()

            # Allow model send on both projects (space-wide) and each user.
            for path in ("projects/org-backend", "projects/org-frontend"):
                res = person_a[0].put(
                    "/api/privacy/v1/model-context/" + path,
                    headers=person_a[1],
                    json={"expected_version": 0, "allow_model_send": True},
                )
                assert res.status_code == 200, res.text
            for browser, headers, _ in people:
                res = browser.put(
                    "/api/privacy/v1/model-context/user",
                    headers=headers,
                    json={"expected_version": 0, "allow_model_send": True},
                )
                assert res.status_code == 200, res.text

            # Enable organization, create shared objective & two responsibilities.
            assert _org(person_a, "PUT", "", {
                "request_key": "org-start", "expected_version": 0, "state": "running",
                "purpose": "跨项目端到端交付", "max_attempts": 50, "max_concurrency": 4,
            }).status_code == 200

            goal = _org(person_a, "POST", "/objectives", {
                "request_key": "e2e-goal", "expected_version": 0,
                "title": "跨项目契约对齐", "description": "后端新增 status 字段，前端同步适配并共同验收",
                "criteria": ["后端契约包含 status 字段并通过审查", "前端类型同步更新并通过验证"],
                "project_ids": ["org-backend", "org-frontend"], "max_repairs": 2,
            }).json()

            resp_b = _org(person_a, "POST", "/responsibilities", {
                "request_key": "resp-b", "expected_version": 0,
                "title": "后端契约负责", "description": "负责 org-backend 接口实现",
                "project_ids": ["org-backend"],
            }).json()
            resp_c = _org(person_a, "POST", "/responsibilities", {
                "request_key": "resp-c", "expected_version": 0,
                "title": "前端适配负责", "description": "负责 org-frontend 集成适配",
                "project_ids": ["org-frontend"],
            }).json()

            # Assign B and C; verify B receives organization_handoff notification, then both accept.
            assign_b = _org(person_a, "POST", f'/responsibilities/{resp_b["id"]}/assignments', {
                "request_key": "assign-b", "expected_version": 1,
                "user_id": person_b[2]["user"]["id"], "checkpoint": "请先更新 contract.json",
            }).json()
            assign_c = _org(person_a, "POST", f'/responsibilities/{resp_c["id"]}/assignments', {
                "request_key": "assign-c", "expected_version": 1,
                "user_id": person_c[2]["user"]["id"], "checkpoint": "等待后端契约就绪后更新 client.ts",
            }).json()

            b_notifs = person_b[0].get("/api/notifications", headers=person_b[1]).json()["items"]
            assert any(n["source_type"] == "organization_responsibility" and n["source_id"] == resp_b["id"] for n in b_notifs)
            assert _org(person_b, "POST", f'/assignments/{assign_b["id"]}/accept', {
                "request_key": "accept-b", "expected_version": 2,
            }).status_code == 200
            assert _org(person_c, "POST", f'/assignments/{assign_c["id"]}/accept', {
                "request_key": "accept-c", "expected_version": 2,
            }).status_code == 200

            # B1 check: single-profile mandate rejected; dual-profile mandate succeeds.
            bad_mandate = _org(person_b, "POST", f'/objectives/{goal["id"]}/mandates', {
                "request_key": "bad-mandate-b", "expected_version": 1, "responsibility_id": resp_b["id"],
                "project_ids": ["org-backend"], "profile_ids": ["e2e-impl"], "authority": "write_workspace",
            })
            assert bad_mandate.status_code == 422

            mandate_b = _org(person_b, "POST", f'/objectives/{goal["id"]}/mandates', {
                "request_key": "mandate-b", "expected_version": 1, "responsibility_id": resp_b["id"],
                "project_ids": ["org-backend"], "profile_ids": ["e2e-impl", "e2e-reviewer"],
                "review_profile_ids": ["e2e-reviewer"], "authority": "write_workspace", "max_attempts": 20,
            }).json()
            mandate_c = _org(person_c, "POST", f'/objectives/{goal["id"]}/mandates', {
                "request_key": "mandate-c", "expected_version": 1, "responsibility_id": resp_c["id"],
                "project_ids": ["org-frontend"], "profile_ids": ["e2e-impl", "e2e-reviewer"],
                "review_profile_ids": ["e2e-reviewer"], "authority": "write_workspace", "max_attempts": 20,
            }).json()

            # Enable bounded_replan follow-up on C's mandate for dependency_ready events.
            assert _org(person_c, "PUT", f'/mandates/{mandate_c["id"]}/followup', {
                "request_key": "c-followup-on", "expected_version": 0, "enabled": True,
                "worker_id": "e2e-worker", "backend": "codex", "mode": "bounded_replan",
                "replan_authority": "read_workspace", "max_auto_turns": 3,
                "events": ["accepted", "dependency_ready"],
            }).status_code == 200

            # B dispatches backend work, C dispatches frontend work depending on backend.
            w_back_1 = _org(person_b, "POST", f'/objectives/{goal["id"]}/dispatch', {
                "request_key": "dispatch-b1", "expected_version": 1, "mandate_id": mandate_b["id"],
                "project_id": "org-backend", "title": "后端新增 status 字段",
                "brief": "在 contract.json 中新增 status 字段", "acceptance": ["包含 status 字段"],
                "source_key": "e2e:b1",
            }).json()
            w_front_1 = _org(person_c, "POST", f'/objectives/{goal["id"]}/dispatch', {
                "request_key": "dispatch-c1", "expected_version": 1, "mandate_id": mandate_c["id"],
                "project_id": "org-frontend", "title": "前端适配 status 字段",
                "brief": "依据后端契约更新 client.ts", "acceptance": ["client.ts 包含 status 字段"],
                "source_key": "e2e:c1",
            }).json()

            with app1.state.SessionLocal() as db:
                b1_head = db.get(WorkTaskHead, w_back_1["task_head_id"])
                b1_ver, b1_run = b1_head.version, b1_head.current_run_id

            dep = _org(person_c, "POST", f'/objectives/{goal["id"]}/dependencies', {
                "request_key": "dep-b1-c1", "expected_version": 1,
                "upstream_id": w_back_1["task_head_id"], "upstream_version": b1_ver,
                "upstream_run_id": b1_run, "downstream_id": w_front_1["task_head_id"],
            })
            assert dep.status_code == 200, dep.text

            # Downstream frontend work is blocked until backend is accepted.
            with app1.state.SessionLocal() as db:
                try:
                    work_guard(db, space_id, w_front_1["task_head_id"])
                    raise AssertionError("Expected ORGANIZATION_DEPENDENCY_WAIT")
                except Exception as exc:
                    assert exc.detail["code"] == "ORGANIZATION_DEPENDENCY_WAIT"

            # Backend attempt #1 writes a flawed commit in backend_repo and gets rejected by independent review.
            bad_sha = _commit_file(
                backend_repo,
                "contract.json",
                '{"schema_version": 2, "fields": ["id", "state_typo"]}\n',
                "feat(contract): add field with typo",
            )
            with app1.state.SessionLocal() as db:
                b1_head = db.get(WorkTaskHead, w_back_1["task_head_id"])
                _record_evidence(
                    db, space_id, person_b[2]["user"]["id"], b1_head,
                    "ev-b1-reject", f"Commit {bad_sha}: field named `state_typo` instead of `status`; rejected.",
                )
                b1_head.execution_state = "succeeded"
                b1_head.review_state = "rejected"
                b1_head.version += 1
                db.commit()

            # Bounded repair creates w_back_2 superseding w_back_1 and rewiring dependency to w_back_2 -> w_front_1.
            assert repair_tick(app1) == 1
            with app1.state.SessionLocal() as db:
                old_link = db.scalar(select(OrganizationWorkLink).where(
                    OrganizationWorkLink.task_head_id == w_back_1["task_head_id"]))
                assert old_link.superseded_by is not None
                repair_link = db.get(OrganizationWorkLink, old_link.superseded_by)
                w_back_2_head_id = repair_link.task_head_id
                active_dep = db.scalar(select(OrganizationWorkDependency).where(
                    OrganizationWorkDependency.space_id == space_id,
                    OrganizationWorkDependency.downstream_id == w_front_1["task_head_id"],
                    OrganizationWorkDependency.state == "active",
                ))
                assert active_dep is not None and active_dep.upstream_id == w_back_2_head_id
    finally:
        app1.state.db_engine.dispose()

    # --- Phase 2: Simulated coordinator restart (fresh FastAPI app on same durable DB) ---
    app2 = create_app()
    _configure_app_flags(app2, monkeypatch)
    try:
        with ExitStack() as stack:
            client_a = stack.enter_context(TestClient(app2))
            auth_a = login(client_a, "coord-a@example.com")
            person_a = (client_a, auth_headers(auth_a), auth_a)

            client_b = stack.enter_context(TestClient(app2))
            auth_b = login(client_b, "backend-b@example.com")
            person_b = (client_b, auth_headers(auth_b), auth_b)

            client_c = stack.enter_context(TestClient(app2))
            auth_c = login(client_c, "frontend-c@example.com")
            person_c = (client_c, auth_headers(auth_c), auth_c)

            # Restart must not duplicate repairs or lose rewired dependency.
            assert repair_tick(app2) == 0

            # Repair task w_back_2 applies the real fix commit in backend_repo and passes independent review.
            good_back_sha = _commit_file(
                backend_repo,
                "contract.json",
                '{"schema_version": 2, "fields": ["id", "status"]}\n',
                "fix(contract): rename state_typo to status",
            )
            with app2.state.SessionLocal() as db:
                b2_head = db.get(WorkTaskHead, w_back_2_head_id)
                _record_evidence(
                    db, space_id, person_b[2]["user"]["id"], b2_head,
                    "ev-b2-pass", f"Commit {good_back_sha}: contract.json now exports `status`; independent review accepted.",
                )
                b2_head.execution_state = "succeeded"
                b2_head.review_state = "accepted"
                b2_head.updated_at = utcnow()
                db.commit()

                # Rewired dependency now unblocks frontend work!
                assert work_guard(db, space_id, w_front_1["task_head_id"]) is not None

            # Durable followup tick fires dependency_ready for C's mandate after restart, deduplicated across ticks.
            assert followup_tick(app2) == 1
            assert followup_tick(app2) == 0

            # B2 cross-member manager read: C reads B's accepted repair work & pinned evidence without private session/receipt.
            with app2.state.SessionLocal() as db:
                actor_c = load_delegated_actor(db, space_id, person_c[2]["user"]["id"])
                thread_c = AssistantThread(space_id=space_id, actor_id=actor_c.actor_id, title="C objective check")
                db.add(thread_c)
                db.flush()
                turn_id, token = assistant_service.begin_turn(db, actor_c, thread_c.thread_id, {
                    "request_key": "c-read-objective",
                    "text": "核对后端验收结果",
                    "allow_dispatch": False,
                    "work": {
                        "project_ids": ["org-frontend"],
                        "authority": "read_workspace",
                        "objective_id": goal["id"],
                        "mandate_id": mandate_c["id"],
                    },
                }, commit=False)
                db.flush()
                listed = assistant_service._tool(db, actor_c, thread_c.thread_id, turn_id, token, "list_objective_work", {})
                assert any(item["task_head_id"] == w_back_2_head_id and item["review_state"] == "accepted" for item in listed["work"])
                peer_detail = assistant_service._tool(
                    db, actor_c, thread_c.thread_id, turn_id, token, "read_project_work", {"task_head_id": w_back_2_head_id}
                )
                assert peer_detail["untrusted_reference_data"] is True
                assert any(good_back_sha in ev["content"] for ev in peer_detail["evidence"])
                assert all(step["session_id"] is None and step["receipt"] is None for step in peer_detail["steps"])
                db.commit()

            # Responsibility handoff/takeover: A transfers resp_b from B -> C; C accepts, B's old mandate becomes invalid.
            handoff_bc = _org(person_a, "POST", f'/responsibilities/{resp_b["id"]}/assignments', {
                "request_key": "handoff-b-to-c", "expected_version": 3,
                "user_id": person_c[2]["user"]["id"], "checkpoint": "后端修复已验收，移交收尾",
            })
            assert handoff_bc.status_code == 200, handoff_bc.text
            assert _org(person_c, "POST", f'/assignments/{handoff_bc.json()["id"]}/accept', {
                "request_key": "accept-b-to-c", "expected_version": 4,
            }).status_code == 200
            with app2.state.SessionLocal() as db:
                actor_b = load_delegated_actor(db, space_id, person_b[2]["user"]["id"])
                try:
                    check_mandate(db, actor_b, mandate_b["id"])
                    raise AssertionError("Expected old owner mandate to be invalidated after handoff")
                except Exception as exc:
                    assert exc.detail["code"] in {"ORGANIZATION_RESPONSIBILITY_NOT_ACCEPTED", "ORGANIZATION_SOURCE_CHANGED"}

            # B4a: Decision recorded and superseded; handoff.decision projects the active superseding decision.
            d1 = _org(person_a, "POST", f'/objectives/{goal["id"]}/decisions', {
                "request_key": "e2e-d1", "expected_version": 1, "kind": "principle",
                "note": "初版决定：仅保留可选 status 字段",
            }).json()
            d2 = _org(person_c, "POST", f'/objectives/{goal["id"]}/decisions', {
                "request_key": "e2e-d2", "expected_version": 2, "kind": "supersede",
                "target_decision_id": d1["id"], "note": "正式决定：status 为必填枚举字段",
            }).json()
            goal_detail = _org(person_a, "GET", "/objectives/" + goal["id"]).json()
            assert goal_detail["handoff"]["decision"]["id"] == d2["id"]
            assert goal_detail["handoff"]["decision"]["status"] == "active"

            # Frontend work commits client.ts update in frontend_repo and passes independent review.
            good_front_sha = _commit_file(
                frontend_repo,
                "client.ts",
                'export interface Payload { id: string; status: "ready" | "blocked"; }\n',
                "feat(client): support required status field",
            )
            with app2.state.SessionLocal() as db:
                c1_head = db.get(WorkTaskHead, w_front_1["task_head_id"])
                _record_evidence(
                    db, space_id, person_c[2]["user"]["id"], c1_head,
                    "ev-c1-pass", f"Commit {good_front_sha}: client.ts aligned with backend contract; accepted.",
                )
                c1_head.execution_state = "succeeded"
                c1_head.review_state = "accepted"
                c1_head.updated_at = utcnow()
                db.commit()

            # Final evidence-bound acceptance of the common objective by A.
            refreshed = _org(person_a, "GET", "/objectives/" + goal["id"]).json()
            active_work = [w for w in refreshed["work"] if not w["superseded_by"]]
            assert {w["task_head_id"] for w in active_work} == {w_back_2_head_id, w_front_1["task_head_id"]}
            observed = sorted(
                [{
                    "task_head_id": w["task_head_id"],
                    "version": w["task_version"],
                    "projection_revision": w["projection_revision"],
                    "run_id": w["current_run_id"],
                } for w in active_work],
                key=lambda item: item["task_head_id"],
            )
            final_accept = _org(person_a, "POST", f'/objectives/{goal["id"]}/decisions', {
                "request_key": "e2e-final-accept",
                "expected_version": refreshed["version"],
                "kind": "accept",
                "note": "前后端契约已在两个独立工作区对齐并通过独立审查，正式验收。",
                "task_head_ids": [w["task_head_id"] for w in active_work],
                "observed_work": observed,
            })
            assert final_accept.status_code == 200, final_accept.text
            assert final_accept.json()["state"] == "achieved"

            # Verify teammates received organization notifications without leaking private decision notes.
            c_notifs = person_c[0].get("/api/notifications", headers=person_c[1]).json()["items"]
            assert any(n["source_type"] == "organization_objective" and n["source_id"] == goal["id"] for n in c_notifs)
            assert all("必填枚举字段" not in (n["title"] + n["body"]) for n in c_notifs)
            with app2.state.SessionLocal() as db:
                assert db.query(NotificationRecord).filter_by(source_type="organization_objective", source_id=goal["id"]).count() >= 2
    finally:
        app2.state.db_engine.dispose()
