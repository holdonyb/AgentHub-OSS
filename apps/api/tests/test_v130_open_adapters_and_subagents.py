from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine, select, text

from agenthub_protocol import ReassignmentCandidateV1, SessionSnapshot
from app.core.database import init_database
from app.core.deps import CSRF_COOKIE, SESSION_COOKIE
from app.core.json import loads_json
from app.core.notifications import flush_webhook_tasks
from app.core.resource_access import WORKER_CAPABILITIES, grant_project_creator
from app.core.secrets import decrypt_secret_value
from app.core.security import hash_token
from app.factory import create_app
from app.models import (
    AccessToken,
    AgentProfile,
    AgentSession,
    Event,
    Job,
    NotificationRecord,
    RepositoryRef,
    SessionToken,
    SettingEntry,
    SpaceMembership,
    User,
    WorkProject,
    WorkspaceBinding,
    utcnow,
)
from app.orchestration_service import _workspace_execution_controls
from app.services import _backend_label
from conftest import auth_headers, bootstrap_owner, login


MULTI_CLI_BACKENDS = [
    "agy",
    "dsh",
    "grok",
    "gemini",
    "qwen",
    "pi",
    "workbuddy",
    "zai",
    "qcode",
    "claude:zai",
]


@pytest.fixture()
def v130_client(tmp_path, monkeypatch) -> TestClient:
    db_path = tmp_path / "agenthub-v130.db"
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", f"sqlite+pysqlite:///{db_path.as_posix()}")
    monkeypatch.setenv("AGENTHUB_BOOTSTRAP_TOKEN", "bootstrap-test-token")
    monkeypatch.setenv("AGENTHUB_WORKER_REGISTRATION_TOKEN", "worker-register-test-token")
    monkeypatch.setenv("AGENTHUB_COOKIE_SECURE", "false")
    monkeypatch.setenv("AGENTHUB_RATE_LIMIT_ENABLED", "false")
    monkeypatch.setenv("AGENTHUB_ORCHESTRATION_V1_API_ENABLED", "true")
    monkeypatch.setenv("AGENTHUB_ORCHESTRATION_V1_WRITES_ENABLED", "true")
    monkeypatch.setenv("AGENTHUB_FILE_TRANSFER_DIR", str(tmp_path / "transfers"))

    app = create_app()
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.state.db_engine.dispose()


def _register_worker(
    client: TestClient,
    worker_id: str,
    *,
    backends: list[str],
    roots: list[str] | None = None,
) -> dict:
    resp = client.post(
        "/api/workers/register",
        headers={"Authorization": "Bearer worker-register-test-token"},
        json={
            "worker_id": worker_id,
            "machine_name": f"Machine-{worker_id}",
            "os": "windows",
            "reachable_backends": backends,
            "workspace_roots": roots or ["E:/work"],
            "capabilities": {"psmux": True, "file_transfer_v2": True},
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_protocol_models_open_backends_and_subagent_fields() -> None:
    for backend in [*MULTI_CLI_BACKENDS, "open:my-agent", "CODEX"]:
        snap = SessionSnapshot(
            session_id="sess-proto-1",
            backend=backend,
            worker_id="win-1",
            workspace_root="E:/work/repo",
            project_name="repo",
            runtime_session_ref=f"{backend}/sess-proto-1",
            session_role="subagent",
            parent_session_id="sess-parent-1",
            subagent_role="research",
        )
        assert snap.backend == backend.lower()
        assert snap.session_role == "subagent"
        assert snap.parent_session_id == "sess-parent-1"
        assert snap.subagent_role == "research"

    with pytest.raises(ValidationError):
        SessionSnapshot(
            session_id="sess-bad",
            backend="invalid/backend!",
            workspace_root="E:/work",
            project_name="repo",
            runtime_session_ref="ref",
        )

    with pytest.raises(ValidationError):
        SessionSnapshot(
            session_id="sess-self",
            backend="agy",
            workspace_root="E:/work",
            project_name="repo",
            runtime_session_ref="ref",
            session_role="subagent",
            parent_session_id="sess-self",
        )

    cand = ReassignmentCandidateV1(
        profile_id="apf-agy",
        display_name="Antigravity Builder",
        provider="agy",
        eligible=True,
        score=180,
        worker_id="win-1",
        runtime_id="rtm-1",
        runtime_generation=1,
        session_id="sess-1",
        authorization_scope="project",
        handoff_id=None,
        handoff_sha256=None,
    )
    assert cand.provider == "agy"

    assert _backend_label("agy") == "Antigravity"
    assert _backend_label("dsh") == "DeepSeek DSH"
    assert _backend_label("qwen") == "Qwen Code"
    assert _backend_label("claude:zai") == "Claude (Z.AI)"


def test_sqlite_live_init_database_upgrades_legacy_agent_profiles_and_backfills_subagents(
    tmp_path,
) -> None:
    db_file = tmp_path / "legacy-live.db"
    engine = create_engine(f"sqlite+pysqlite:///{db_file.as_posix()}", future=True)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE spaces ("
                    "space_id VARCHAR(64) PRIMARY KEY, "
                    "name VARCHAR(160) NOT NULL, "
                    "slug VARCHAR(160) NOT NULL UNIQUE, "
                    "mode VARCHAR(32) NOT NULL DEFAULT 'private', "
                    "created_by VARCHAR(64), "
                    "created_at DATETIME NOT NULL, "
                    "archived_at DATETIME)"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE users ("
                    "id VARCHAR(64) PRIMARY KEY, "
                    "email VARCHAR(320) NOT NULL UNIQUE, "
                    "password_hash TEXT NOT NULL, "
                    "role VARCHAR(32) NOT NULL DEFAULT 'owner', "
                    "is_active BOOLEAN NOT NULL DEFAULT 1, "
                    "created_at DATETIME NOT NULL)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO spaces (space_id, name, slug, mode, created_at) "
                    "VALUES ('spc_legacy', 'Legacy', 'legacy', 'private', CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE agent_profiles ("
                    "profile_id VARCHAR(64) NOT NULL PRIMARY KEY, "
                    "space_id VARCHAR(64) NOT NULL REFERENCES spaces(space_id), "
                    "display_name VARCHAR(240) NOT NULL, "
                    "owner_type VARCHAR(16) NOT NULL, "
                    "owner_user_id VARCHAR(64) REFERENCES users(id), "
                    "provider VARCHAR(32) NOT NULL, "
                    "worker_selector_json TEXT NOT NULL, "
                    "capabilities_json TEXT NOT NULL, "
                    "allowed_roles_json TEXT NOT NULL, "
                    "max_concurrency INTEGER NOT NULL, "
                    "cost_priority INTEGER NOT NULL DEFAULT 100, "
                    "status VARCHAR(16) NOT NULL, "
                    "version INTEGER NOT NULL DEFAULT 1, "
                    "created_by VARCHAR(160) NOT NULL, "
                    "created_at DATETIME NOT NULL, "
                    "updated_at DATETIME NOT NULL, "
                    "CONSTRAINT ck_agent_profiles_provider CHECK (provider IN ('codex', 'claude', 'opencode')))"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE agent_sessions ("
                    "id VARCHAR(64) NOT NULL PRIMARY KEY, "
                    "space_id VARCHAR(64) REFERENCES spaces(space_id), "
                    "session_id VARCHAR(180) NOT NULL, "
                    "backend VARCHAR(64) NOT NULL, "
                    "worker_id VARCHAR(160) NOT NULL, "
                    "workspace_root TEXT NOT NULL, "
                    "project_name VARCHAR(240) NOT NULL, "
                    "namespace VARCHAR(120) NOT NULL DEFAULT 'default', "
                    "mode VARCHAR(64) NOT NULL DEFAULT 'direct_reply', "
                    "runtime_session_ref VARCHAR(240) NOT NULL, "
                    "status VARCHAR(32) NOT NULL DEFAULT 'ready', "
                    "title VARCHAR(240) NOT NULL DEFAULT '', "
                    "display_title VARCHAR(240) NOT NULL DEFAULT '', "
                    "last_message TEXT NOT NULL DEFAULT '', "
                    "metadata_json TEXT NOT NULL DEFAULT '{}', "
                    "created_at DATETIME NOT NULL, "
                    "updated_at DATETIME NOT NULL)"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE runtime_conversations ("
                    "conversation_id VARCHAR(64) NOT NULL PRIMARY KEY, "
                    "space_id VARCHAR(64) NOT NULL, "
                    '"provider" VARCHAR(32) NOT NULL, '
                    "provider_scope_ref VARCHAR(160) NOT NULL, "
                    "provider_conversation_ref VARCHAR(240) NOT NULL, "
                    "compat_session_id VARCHAR(180) NOT NULL)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO agent_sessions ("
                    "id, space_id, session_id, backend, worker_id, workspace_root, project_name, "
                    "runtime_session_ref, title, display_title, created_at, updated_at"
                    ") VALUES ("
                    "'ses_sub_old', 'spc_legacy', 'legacy-sub-1', 'opencode', 'win-1', 'E:/work', 'Repo', "
                    "'opencode/legacy-sub-1', 'Audit codebase (@explore subagent)', 'Audit codebase (@explore subagent)', "
                    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO agent_sessions ("
                    "id, space_id, session_id, backend, worker_id, workspace_root, project_name, "
                    "runtime_session_ref, title, display_title, created_at, updated_at"
                    ") VALUES ("
                    "'ses_codex_paren', 'spc_legacy', 'legacy-codex-paren', 'codex', 'win-1', 'E:/work', 'Repo', "
                    "'codex/legacy-codex-paren', 'Fix bug (not a subagent)', 'Fix bug (not a subagent)', "
                    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO agent_sessions ("
                    "id, space_id, session_id, backend, worker_id, workspace_root, project_name, "
                    "runtime_session_ref, title, display_title, created_at, updated_at"
                    ") VALUES ("
                    "'ses_pri_old', 'spc_legacy', 'legacy-pri-1', 'codex', 'win-1', 'E:/work', 'Repo', "
                    "'codex/legacy-pri-1', 'Main feature work', 'Main feature work', "
                    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                )
            )

        init_database(engine)

        with engine.begin() as conn:
            for idx, prov in enumerate(("agy", "dsh", "grok", "claude:zai")):
                conn.execute(
                    text(
                        "INSERT INTO agent_profiles ("
                        "profile_id, space_id, display_name, owner_type, owner_user_id, provider, "
                        "worker_selector_json, capabilities_json, allowed_roles_json, max_concurrency, "
                        "cost_priority, status, version, created_by, created_at, updated_at"
                        ") VALUES ("
                        ":pid, 'spc_legacy', :name, 'space', NULL, :provider, "
                        "'{\"worker_ids\":[]}', '[\"code\"]', '[\"implementer\"]', 2, 100, 'ready', 1, "
                        "'owner', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                    ),
                    {"pid": f"apf_{idx}", "name": f"Profile {prov}", "provider": prov},
                )
            rt_ddl = conn.execute(
                text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'runtime_conversations'")
            ).scalar_one()
            assert "varchar(64)" in rt_ddl.lower()
            roles = dict(
                conn.execute(
                    text("SELECT session_id, session_role FROM agent_sessions")
                ).all()
            )
            assert roles["legacy-sub-1"] == "subagent"
            assert roles["legacy-codex-paren"] == "primary"
            assert roles["legacy-pri-1"] == "primary"
    finally:
        engine.dispose()


def _enable_handoff_privacy(
    client: TestClient,
    headers: dict[str, str],
    *,
    space_id: str,
    user_id: str,
    worker_id: str,
    workspace_root: str,
    project_id: str = "wpr-v130-handoff",
) -> None:
    with client.app.state.SessionLocal() as db:
        if db.get(WorkProject, project_id) is None:
            proj = WorkProject(
                project_id=project_id,
                space_id=space_id,
                name="Handoff Project",
                created_by=user_id,
            )
            db.add(proj)
            db.flush()
            grant_project_creator(db, proj, user_id)
            repo = RepositoryRef(
                repository_ref_id=f"rep-{project_id}",
                space_id=space_id,
                project_id=project_id,
                remote_fingerprint="a" * 64,
                base_commit="b" * 40,
                created_by_actor_class="user",
                created_by_actor_id=user_id,
            )
            db.add(repo)
            db.flush()
            db.add(
                WorkspaceBinding(
                    space_id=space_id,
                    project_id=project_id,
                    repository_ref_id=repo.repository_ref_id,
                    worker_id=worker_id,
                    workspace_root=workspace_root,
                    workspace_root_key="c" * 64,
                    remote_fingerprint="a" * 64,
                    observed_base_commit="b" * 40,
                    created_by_actor_class="worker",
                    created_by_actor_id=worker_id,
                )
            )
            db.commit()
    assert (
        client.put(
            "/api/privacy/v1/model-context/user",
            headers=headers,
            json={"expected_version": 0, "allow_model_send": True},
        ).status_code
        in {200, 409}
    )
    assert (
        client.put(
            f"/api/privacy/v1/model-context/projects/{project_id}",
            headers=headers,
            json={"expected_version": 0, "allow_model_send": True},
        ).status_code
        in {200, 409}
    )


def test_multi_cli_backends_end_to_end_sessions_sync_handoff_tasks_and_orchestration(
    v130_client: TestClient,
) -> None:
    owner_boot = bootstrap_owner(v130_client)
    owner = login(v130_client)
    headers = auth_headers(owner)

    worker = _register_worker(
        v130_client,
        "win-open",
        backends=[
            "codex",
            "claude",
            *MULTI_CLI_BACKENDS,
            "psmux",
            "tmux",
            "file_transfer_v2",
            "remote_assist_v1",
            "runtime_events_v1",
        ],
    )
    assert "psmux" not in worker["worker"]["reachable_backends"]
    assert "tmux" not in worker["worker"]["reachable_backends"]
    for backend in MULTI_CLI_BACKENDS:
        assert backend in worker["worker"]["reachable_backends"]

    # Non-backend capability keys must be rejected as execution backends
    bad_start = v130_client.post(
        "/api/sessions/start",
        headers=headers,
        json={
            "worker_id": "win-open",
            "backend": "psmux",
            "workspace_root": "E:/work/AgentHub",
            "prompt": "should fail",
        },
    )
    assert bad_start.status_code == 409
    assert bad_start.json()["detail"]["code"] == "WORKER_BACKEND_UNAVAILABLE"

    bad_provider = v130_client.post("/api/providers/win-open/tmux/login", headers=headers)
    assert bad_provider.status_code == 409
    assert bad_provider.json()["detail"]["code"] == "WORKER_BACKEND_UNAVAILABLE"

    # Session creation + controls across all 10 multi-CLI backends
    for backend in MULTI_CLI_BACKENDS:
        sid = f"sess-{backend.replace(':', '-')}"
        created = v130_client.post(
            "/api/sessions",
            headers=headers,
            json={
                "session_id": sid,
                "backend": backend,
                "worker_id": "win-open",
                "workspace_root": "E:/work/AgentHub",
                "project_name": "AgentHub",
                "mode": "direct_reply",
                "runtime_session_ref": f"{backend}/{sid}",
                "status": "ready",
                "title": f"Session {backend}",
                "last_message": f"Ready on {backend}",
                "last_role": "assistant",
            },
        )
        assert created.status_code == 200, created.text
        assert created.json()["session"]["backend"] == backend
        assert created.json()["session"]["session_role"] == "primary"

    patched = v130_client.patch(
        "/api/sessions/sess-agy/controls",
        headers=headers,
        json={"effort": "high", "adapter_options": {"stream": True, "max_turns": 12, "profile": "fast"}},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["session"]["controls"]["effort"] == "high"
    assert patched.json()["session"]["controls"]["adapter_options"] == {
        "stream": True,
        "max_turns": 12,
        "profile": "fast",
    }

    # Inbox sync & session list
    listed = v130_client.get("/api/sessions", headers=headers).json()["items"]
    listed_backends = {item["backend"] for item in listed}
    assert set(MULTI_CLI_BACKENDS).issubset(listed_backends)

    inbox = v130_client.get("/api/sync/inbox", headers=headers).json()
    assert set(MULTI_CLI_BACKENDS).issubset({item["backend"] for item in inbox["items"]})

    # Handoff preview & execution to open backends (agy and claude:zai)
    _enable_handoff_privacy(
        v130_client,
        headers,
        space_id=owner_boot["space"]["space_id"],
        user_id=owner["user"]["id"],
        worker_id="win-open",
        workspace_root="E:/work/AgentHub",
    )
    preview = v130_client.get("/api/sessions/sess-agy/handoff", headers=headers)
    assert preview.status_code == 200, preview.text
    preview_body = preview.json()
    assert "dsh" in preview_body["backends"]
    assert "claude:zai" in preview_body["backends"]
    assert "psmux" not in preview_body["backends"]

    handoff_resp = v130_client.post(
        "/api/sessions/sess-agy/handoff",
        headers=headers,
        json={
            "request_key": "handoff-to-claude-zai",
            "context_sha256": preview_body["context_sha256"],
            "backend": "claude:zai",
            "mode": "review",
            "prompt": "Review the Antigravity changes carefully.",
        },
    )
    assert handoff_resp.status_code == 200, handoff_resp.text
    assert handoff_resp.json()["job"]["backend"] == "claude:zai"
    assert handoff_resp.json()["job"]["payload"]["controls"]["permission_mode"] == "plan"

    # Tasks across multi-CLI backends
    for idx, backend in enumerate(("agy", "grok", "gemini", "qwen", "workbuddy", "claude:zai")):
        task_resp = v130_client.post(
            "/api/tasks",
            headers=headers,
            json={
                "title": f"Task on {backend}",
                "brief_markdown": "Verify open backend task authority mapping.",
                "target_worker_id": "win-open",
                "backend": backend,
                "workspace_root": "E:/work/AgentHub",
                "authority_preset": "read_only" if idx % 2 == 0 else "feature",
                "controls": {"yolo": True},
                "submit": True,
            },
        )
        assert task_resp.status_code == 200, task_resp.text
        job_controls = task_resp.json()["job"]["payload"]["controls"]
        assert job_controls["yolo"] is False
        assert job_controls["permission_mode"] == ("plan" if idx % 2 == 0 else "default")

    # Orchestration AgentProfile creation + >3 preferred_providers + execution controls
    for backend in MULTI_CLI_BACKENDS:
        prof = v130_client.post(
            "/api/orchestration/v1/agent-profiles",
            headers=headers,
            json={
                "mutation_id": f"mut-prof-{backend.replace(':', '-')}",
                "expected_version": 0,
                "display_name": f"Pool {backend}",
                "owner_type": "space",
                "provider": backend,
                "worker_selector": {"worker_ids": ["win-open"]},
                "capabilities": ["python"],
                "allowed_roles": ["implementer", "reviewer"],
                "max_concurrency": 2,
                "cost_priority": 50,
                "status": "ready",
            },
        )
        assert prof.status_code in {200, 201}, prof.text
        assert prof.json()["provider"] == backend

    with v130_client.app.state.SessionLocal() as db:
        stored_providers = set(db.scalars(select(AgentProfile.provider)).all())
    assert set(MULTI_CLI_BACKENDS).issubset(stored_providers)

    from app.routers.orchestration import AssignmentExplainIn

    explain_req = AssignmentExplainIn(
        role="implementer",
        reachable_worker_ids=["win-open"],
        preferred_providers=MULTI_CLI_BACKENDS,
    )
    assert len(explain_req.preferred_providers) == len(MULTI_CLI_BACKENDS)

    for strict_provider in ("codex", "claude", "grok", "gemini", "agy", "qwen", "codebuddy", "workbuddy"):
        read_ctrl = _workspace_execution_controls(
            strict_provider, {"enforce_workspace_controls": True, "ceiling": "read_workspace"}
        )
        write_ctrl = _workspace_execution_controls(
            strict_provider, {"enforce_workspace_controls": True, "ceiling": "write_workspace"}
        )
        assert read_ctrl["yolo"] is False
        assert write_ctrl["yolo"] is False


def test_subagent_authority_ceiling_mutation_guards_and_session_filtering(
    v130_client: TestClient,
) -> None:
    bootstrap_owner(v130_client)
    owner = login(v130_client)
    headers = auth_headers(owner)
    worker = _register_worker(v130_client, "win-sub", backends=["codex", "claude", "agy"])
    worker_headers = {"Authorization": f"Bearer {worker['worker_token']}"}

    # Create primary session with read-only controls to also verify parent clamping
    primary_resp = v130_client.post(
        "/api/sessions",
        headers=headers,
        json={
            "session_id": "pri-main",
            "backend": "agy",
            "worker_id": "win-sub",
            "workspace_root": "E:/work/AgentHub",
            "project_name": "AgentHub",
            "mode": "direct_reply",
            "runtime_session_ref": "agy/pri-main",
            "status": "ready",
            "title": "Primary Coordinator",
            "controls": {"permission_mode": "plan"},
        },
    )
    assert primary_resp.status_code == 200, primary_resp.text

    # Reject subagent privilege escalation on POST /api/sessions
    for forbidden_controls in (
        {"secret_refs": ["OPENAI_API_KEY"]},
        {"yolo": True},
        {"sandbox_mode": "danger-full-access"},
        {"permission_mode": "bypassPermissions"},
    ):
        esc = v130_client.post(
            "/api/sessions",
            headers=headers,
            json={
                "session_id": "sub-escalate",
                "backend": "agy",
                "worker_id": "win-sub",
                "workspace_root": "E:/work/AgentHub",
                "project_name": "AgentHub",
                "mode": "direct_reply",
                "runtime_session_ref": "agy/sub-escalate",
                "status": "ready",
                "session_role": "subagent",
                "parent_session_id": "pri-main",
                "subagent_role": "research",
                "controls": forbidden_controls,
            },
        )
        assert esc.status_code == 403, esc.text
        assert esc.json()["detail"]["code"] == "SUBAGENT_PRIVILEGE_ESCALATION_FORBIDDEN"

    # Worker discovery silently sanitizes secret_refs & yolo rather than rejecting discovery
    disc = v130_client.post(
        "/api/internal/sessions/discovered",
        headers=worker_headers,
        json={
            "worker_id": "win-sub",
            "sessions": [
                {
                    "session_id": "sub-research-1",
                    "backend": "agy",
                    "worker_id": "win-sub",
                    "workspace_root": "E:/work/AgentHub",
                    "project_name": "AgentHub",
                    "mode": "direct_reply",
                    "runtime_session_ref": "agy/sub-research-1",
                    "status": "ready",
                    "session_role": "subagent",
                    "parent_session_id": "pri-main",
                    "subagent_role": "research",
                    "title": "Researcher Subagent",
                    "controls": {
                        "secret_refs": ["PROD_SECRET"],
                        "yolo": True,
                        "sandbox_mode": "danger-full-access",
                        "model": "gemini-2.5-pro",
                    },
                }
            ],
        },
    )
    assert disc.status_code == 200, disc.text
    sub_detail = v130_client.get("/api/sessions/sub-research-1", headers=headers).json()["session"]
    assert sub_detail["session_role"] == "subagent"
    assert sub_detail["parent_session_id"] == "pri-main"
    assert sub_detail["subagent_role"] == "research"
    assert "secret_refs" not in sub_detail["controls"]
    assert not sub_detail["controls"].get("yolo")
    assert sub_detail["controls"].get("sandbox_mode") != "danger-full-access"

    # PATCH /controls on subagent also forbids escalation
    patch_esc = v130_client.patch(
        "/api/sessions/sub-research-1/controls",
        headers=headers,
        json={"yolo": True},
    )
    assert patch_esc.status_code == 403
    assert patch_esc.json()["detail"]["code"] == "SUBAGENT_PRIVILEGE_ESCALATION_FORBIDDEN"

    # GET /api/sessions filters subagents out by default, includes with include_subagents or parent_session_id
    default_list = v130_client.get("/api/sessions", headers=headers).json()["items"]
    assert [s["session_id"] for s in default_list] == ["pri-main"]

    all_list = v130_client.get("/api/sessions?include_subagents=true", headers=headers).json()["items"]
    assert {s["session_id"] for s in all_list} == {"pri-main", "sub-research-1"}

    children_list = v130_client.get("/api/sessions?parent_session_id=pri-main", headers=headers).json()["items"]
    assert [s["session_id"] for s in children_list] == ["sub-research-1"]

    # GET /api/sync/inbox returns both primary and subagent so clients can fold O(1)
    inbox_items = v130_client.get("/api/sync/inbox", headers=headers).json()["items"]
    assert {s["session_id"] for s in inbox_items} == {"pri-main", "sub-research-1"}

    # Direct input without override -> 409 SUBAGENT_DIRECT_MUTATION_FORBIDDEN
    blocked_input = v130_client.post(
        "/api/sessions/sub-research-1/input",
        headers=headers,
        json={"prompt": "Do something directly"},
    )
    assert blocked_input.status_code == 409
    assert blocked_input.json()["detail"]["code"] == "SUBAGENT_DIRECT_MUTATION_FORBIDDEN"
    assert blocked_input.json()["detail"]["parent_session_id"] == "pri-main"

    # Direct input WITH allow_subagent_override=True clamps controls
    override_input = v130_client.post(
        "/api/sessions/sub-research-1/input",
        headers=headers,
        json={"prompt": "Inspect module X", "allow_subagent_override": True},
    )
    assert override_input.status_code == 200, override_input.text
    job_ctrl = override_input.json()["job"]["payload"]["controls"]
    assert job_ctrl["yolo"] is False
    assert "secret_refs" not in job_ctrl
    assert job_ctrl["permission_mode"] == "plan"

    # /fork, /btw, /handoff on subagent -> 409 SUBAGENT_DIRECT_MUTATION_FORBIDDEN
    fork_resp = v130_client.post(
        "/api/sessions/sub-research-1/fork",
        headers=headers,
        json={"prompt": "Fork subagent"},
    )
    assert fork_resp.status_code == 409
    assert fork_resp.json()["detail"]["code"] == "SUBAGENT_DIRECT_MUTATION_FORBIDDEN"

    btw_resp = v130_client.post(
        "/api/sessions/sub-research-1/btw",
        headers=headers,
        json={"prompt": "Side question"},
    )
    assert btw_resp.status_code == 409
    assert btw_resp.json()["detail"]["code"] == "SUBAGENT_DIRECT_MUTATION_FORBIDDEN"

    handoff_sub = v130_client.post(
        "/api/sessions/sub-research-1/handoff",
        headers=headers,
        json={
            "request_key": "handoff-sub-blocked",
            "context_sha256": "a" * 64,
            "backend": "codex",
            "mode": "continue",
            "prompt": "Continue subagent",
        },
    )
    assert handoff_sub.status_code == 409
    assert handoff_sub.json()["detail"]["code"] == "SUBAGENT_DIRECT_MUTATION_FORBIDDEN"


def test_subagent_acl_tombstone_secret_block_notifications_and_lifecycle_cascade(
    v130_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_boot = bootstrap_owner(v130_client)
    owner = login(v130_client)
    headers = auth_headers(owner)
    space_id = owner_boot["space"]["space_id"]

    w_parent = _register_worker(v130_client, "worker-parent", backends=["codex", "agy"])
    w_child = _register_worker(v130_client, "worker-child", backends=["codex", "agy"])
    w_parent_headers = {"Authorization": f"Bearer {w_parent['worker_token']}"}
    w_child_headers = {"Authorization": f"Bearer {w_child['worker_token']}"}

    # Create operator member who only has grant on worker-child, NOT worker-parent
    with v130_client.app.state.SessionLocal() as db:
        member = User(
            id="usr-sub-acl",
            email="sub-acl@example.com",
            password_hash="unused",
            role="operator",
        )
        db.add(member)
        db.flush()
        db.add(SpaceMembership(space_id=space_id, user_id=member.id, role="operator"))
        db.add(
            SessionToken(
                user_id=member.id,
                token_hash=hash_token("member-sess-tok"),
                csrf_hash=hash_token("member-csrf-tok"),
            )
        )
        db.commit()

    grant_child = v130_client.post(
        "/api/resource-access/v1/workers/worker-child/grants",
        headers=headers,
        json={
            "mutation_id": "grant-child-only",
            "expected_version": 0,
            "user_id": "usr-sub-acl",
            "state": "active",
            "capabilities": sorted(WORKER_CAPABILITIES),
        },
    )
    assert grant_child.status_code == 200, grant_child.text

    member_client = TestClient(v130_client.app)
    member_client.cookies.set(SESSION_COOKIE, "member-sess-tok")
    member_client.cookies.set(CSRF_COOKIE, "member-csrf-tok")
    member_headers = {"X-CSRF-Token": "member-csrf-tok", "X-AgentHub-Space": space_id}

    try:
        # Parent on worker-parent, subagent on worker-child
        v130_client.post(
            "/api/sessions",
            headers=headers,
            json={
                "session_id": "acl-parent",
                "backend": "agy",
                "worker_id": "worker-parent",
                "workspace_root": "E:/work/SecretRepo",
                "project_name": "SecretRepo",
                "mode": "direct_reply",
                "runtime_session_ref": "agy/acl-parent",
                "status": "ready",
                "title": "Secret Parent",
            },
        )
        v130_client.post(
            "/api/sessions",
            headers=headers,
            json={
                "session_id": "acl-child",
                "backend": "agy",
                "worker_id": "worker-child",
                "workspace_root": "E:/work/SecretRepo",
                "project_name": "SecretRepo",
                "mode": "direct_reply",
                "runtime_session_ref": "agy/acl-child",
                "status": "ready",
                "session_role": "subagent",
                "parent_session_id": "acl-parent",
                "subagent_role": "implementer",
                "title": "Child of Secret Parent",
            },
        )

        # Member cannot see or read acl-child because acl-parent is on unauthorized worker-parent
        assert member_client.get("/api/sessions/acl-child", headers=member_headers).status_code == 404
        assert member_client.get(
            "/api/sessions?include_subagents=true", headers=member_headers
        ).json()["items"] == []
        assert member_client.get("/api/sync/inbox", headers=member_headers).json()["items"] == []

        # Grant worker-parent to member -> acl-child becomes accessible
        grant_parent = v130_client.post(
            "/api/resource-access/v1/workers/worker-parent/grants",
            headers=headers,
            json={
                "mutation_id": "grant-parent-now",
                "expected_version": 0,
                "user_id": "usr-sub-acl",
                "state": "active",
                "capabilities": sorted(WORKER_CAPABILITIES),
            },
        )
        assert grant_parent.status_code == 200
        assert member_client.get("/api/sessions/acl-child", headers=member_headers).status_code == 200
        assert {
            s["session_id"]
            for s in member_client.get(
                "/api/sessions?include_subagents=true", headers=member_headers
            ).json()["items"]
        } == {"acl-parent", "acl-child"}

        # Secret resolution forbidden for subagents (403 SECRET_SUBAGENT_FORBIDDEN)
        v130_client.post(
            "/api/secrets",
            headers=headers,
            json={"name": "DEPLOY_KEY", "value": "super-secret-val"},
        )
        sub_job_resp = v130_client.post(
            "/api/sessions/acl-child/input",
            headers=headers,
            json={"prompt": "Run child step", "allow_subagent_override": True},
        )
        assert sub_job_resp.status_code == 200
        claimed = v130_client.post(
            "/api/internal/jobs/claim",
            headers=w_child_headers,
            json={"worker_id": "worker-child"},
        )
        assert claimed.status_code == 200
        sub_job_id = claimed.json()["job"]["job_id"]

        sec_resolve = v130_client.post(
            "/api/internal/secrets/resolve",
            headers=w_child_headers,
            json={
                "worker_id": "worker-child",
                "job_id": sub_job_id,
                "names": ["DEPLOY_KEY"],
            },
        )
        assert sec_resolve.status_code == 403
        assert sec_resolve.json()["detail"]["code"] == "SECRET_SUBAGENT_FORBIDDEN"

        # Notification suppression on subagent job completion + webhook suppression
        webhook_calls: list[dict] = []

        class _DummyResp:
            status_code = 200

        monkeypatch.setattr(
            "app.core.notifications.httpx.post",
            lambda url, json=None, timeout=None: webhook_calls.append({"url": url, "json": json}) or _DummyResp(),
        )
        monkeypatch.setenv("AGENTHUB_NOTIFICATION_WEBHOOK_URL", "https://hooks.example.com/agenthub")
        from app.core.config import get_settings
        get_settings.cache_clear()

        try:
            comp_sub = v130_client.post(
                f"/api/internal/jobs/{sub_job_id}/complete",
                headers=w_child_headers,
                json={"worker_id": "worker-child", "result_text": "subagent done"},
            )
            assert comp_sub.status_code == 200
            flush_webhook_tasks()

            notifs_after_sub = v130_client.get("/api/notifications", headers=headers).json()["items"]
            assert not any(n["source_id"] == sub_job_id for n in notifs_after_sub)
            assert not any(w["json"]["source_id"] == sub_job_id for w in webhook_calls)

            # Permission request on subagent attributes session_id to parent and prefixes title
            perm_resp = v130_client.post(
                "/api/internal/permissions/requested",
                headers=w_child_headers,
                json={
                    "worker_id": "worker-child",
                    "permission": {
                        "permission_id": "perm-sub-1",
                        "session_id": "acl-child",
                        "backend": "agy",
                        "kind": "tool_approval",
                        "title": "Run pytest command",
                        "description": "Needs confirmation",
                    },
                },
            )
            assert perm_resp.status_code == 200, perm_resp.text
            flush_webhook_tasks()

            notifs = v130_client.get("/api/notifications", headers=headers).json()["items"]
            perm_notifs = [n for n in notifs if n["source_id"] == "perm-sub-1"]
            assert len(perm_notifs) == 1
            assert perm_notifs[0]["session_id"] == "acl-parent"
            assert perm_notifs[0]["title"].startswith("[Subagent")

            # Resolve permission so session isn't stuck in needs_reply
            v130_client.post(
                "/api/internal/permissions/perm-sub-1/resolved",
                headers=w_child_headers,
                json={"worker_id": "worker-child", "status": "allowed", "response": {}},
            )
        finally:
            monkeypatch.delenv("AGENTHUB_NOTIFICATION_WEBHOOK_URL", raising=False)
            get_settings.cache_clear()

        # Cascade archive & unarchive from primary to child subagents
        arch = v130_client.post("/api/sessions/acl-parent/archive", headers=headers)
        assert arch.status_code == 200
        assert v130_client.get("/api/sessions/acl-child", headers=headers).json()["session"]["archived_at"] is not None

        unarch = v130_client.post("/api/sessions/acl-parent/unarchive", headers=headers)
        assert unarch.status_code == 200
        assert v130_client.get("/api/sessions/acl-child", headers=headers).json()["session"]["archived_at"] is None

        # Cascade stop from primary cancels queued/running jobs on child subagents
        queued_child_job = v130_client.post(
            "/api/sessions/acl-child/input",
            headers=headers,
            json={"prompt": "Long child work", "allow_subagent_override": True},
        ).json()["job"]["job_id"]
        queued_parent_job = v130_client.post(
            "/api/sessions/acl-parent/input",
            headers=headers,
            json={"prompt": "Long parent work"},
        ).json()["job"]["job_id"]

        stop_resp = v130_client.post("/api/sessions/acl-parent/stop", headers=headers)
        assert stop_resp.status_code == 200, stop_resp.text
        assert set(stop_resp.json()["cancelled_job_ids"]) == {queued_parent_job, queued_child_job}
        assert v130_client.get(f"/api/jobs/{queued_child_job}", headers=headers).json()["job"]["status"] == "cancelled"

        # Privacy tombstone inheritance: deleting parent tombstones access to child subagent!
        parent_now = v130_client.get("/api/sessions/acl-parent", headers=headers).json()["session"]
        del_resp = v130_client.post(
            "/api/privacy/v1/sessions/acl-parent/delete",
            headers=headers,
            json={
                "mutation_id": "del-acl-parent",
                "expected_updated_at": parent_now["updated_at"],
            },
        )
        assert del_resp.status_code == 200, del_resp.text
        child_after_tombstone = v130_client.get("/api/sessions/acl-child", headers=headers)
        assert child_after_tombstone.status_code in {404, 410}
        assert "acl-child" not in {
            s["session_id"]
            for s in v130_client.get("/api/sessions?include_subagents=true", headers=headers).json()["items"]
        }
        assert "acl-child" not in {
            s["session_id"]
            for s in v130_client.get("/api/sync/inbox", headers=headers).json()["items"]
        }
    finally:
        member_client.close()


def test_open_agent_interface_aoap_v1_spec_connectors_ssrf_encryption_and_ingest(
    v130_client: TestClient,
) -> None:
    owner_boot = bootstrap_owner(v130_client)
    owner = login(v130_client)
    headers = auth_headers(owner)
    space_id = owner_boot["space"]["space_id"]

    # 1. GET /api/open-agents/v1/spec
    spec = v130_client.get("/api/open-agents/v1/spec", headers=headers)
    assert spec.status_code == 200, spec.text
    spec_body = spec.json()
    assert spec_body["protocol_version"] == "aoap.v1"
    assert "~/.agenthub/adapters/my-agent.json" in str(spec_body["manifest_example"])
    assert "stdio_example" in spec_body
    assert "ingest_example" in spec_body

    # 2. POST /api/open-agents/v1/connectors SSRF blocking
    blocked_urls = [
        "http://api.example.com/v1/agent",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.12/v1",
        "https://172.16.5.4/v1",
        "https://192.168.1.20/v1",
        "https://[::1]:8443/v1",
        "https://[fc00::1]/v1",
        "http://127.0.0.1:8080/v1",  # blocked when allow_local_dev is False
    ]
    for bad_url in blocked_urls:
        bad_resp = v130_client.post(
            "/api/open-agents/v1/connectors",
            headers=headers,
            json={
                "connector_id": "bad-ssrf",
                "backend_id": "open:bad-ssrf",
                "display_name": "Bad SSRF",
                "transport": "http-sse",
                "endpoint_url": bad_url,
            },
        )
        assert bad_resp.status_code == 400, f"Expected SSRF block for {bad_url}: {bad_resp.text}"

    # CSRF required on cookie POST /connectors
    no_csrf = v130_client.post(
        "/api/open-agents/v1/connectors",
        headers={"X-AgentHub-Space": space_id},
        json={
            "connector_id": "my-cloud-agent",
            "backend_id": "open:cloud-agent",
            "display_name": "Cloud Agent",
            "transport": "openai-chat",
            "endpoint_url": "https://agents.example.com/v1/chat/completions",
        },
    )
    assert no_csrf.status_code == 403
    assert no_csrf.json()["detail"]["code"] == "CSRF_REQUIRED"

    # Explicit local-dev http://127.0.0.1 allowed in non-production
    local_dev_resp = v130_client.post(
        "/api/open-agents/v1/connectors",
        headers=headers,
        json={
            "connector_id": "local-dev-agent",
            "backend_id": "open:local-dev",
            "display_name": "Local Dev Agent",
            "transport": "http-sse",
            "endpoint_url": "http://127.0.0.1:8787/aoap",
            "allow_local_dev": True,
        },
    )
    assert local_dev_resp.status_code == 200, local_dev_resp.text

    # Create connector with encrypted api_key
    raw_secret = "sk-open-agent-top-secret-999"
    created_conn = v130_client.post(
        "/api/open-agents/v1/connectors",
        headers=headers,
        json={
            "connector_id": "my-cloud-agent",
            "backend_id": "open:cloud-agent",
            "display_name": "Cloud Agent",
            "transport": "openai-chat",
            "endpoint_url": "https://agents.example.com/v1/chat/completions",
            "default_model": "agent-v1",
            "api_key": raw_secret,
            "enabled": True,
        },
    )
    assert created_conn.status_code == 200, created_conn.text
    conn_out = created_conn.json()["connector"]
    assert conn_out["connector_id"] == "my-cloud-agent"
    assert conn_out["has_api_key"] is True
    assert "api_key" not in conn_out
    assert raw_secret not in created_conn.text

    # Verify GET /connectors never leaks raw api_key and DB stores encrypted ciphertext
    listed_conns = v130_client.get("/api/open-agents/v1/connectors", headers=headers)
    assert listed_conns.status_code == 200
    assert raw_secret not in listed_conns.text
    assert len(listed_conns.json()["items"]) == 2

    with v130_client.app.state.SessionLocal() as db:
        entry = (
            db.query(SettingEntry)
            .filter(
                SettingEntry.scope_type == "space",
                SettingEntry.scope_id == space_id,
                SettingEntry.key == "open_agent_connector:my-cloud-agent",
            )
            .one()
        )
        assert raw_secret not in entry.value_json
        stored_obj = loads_json(entry.value_json, {})
        decrypted = decrypt_secret_value(
            stored_obj["api_key_ciphertext"], v130_client.app.state.settings
        )
        assert decrypted == raw_secret

    del_conn = v130_client.delete(
        "/api/open-agents/v1/connectors/local-dev-agent", headers=headers
    )
    assert del_conn.status_code == 200
    assert del_conn.json()["deleted"] is True

    # 3. POST /api/open-agents/v1/ingest with Space-scoped PAT (sessions:write) and Worker token
    # Cookie auth alone must be rejected on /ingest
    cookie_ingest = v130_client.post(
        "/api/open-agents/v1/ingest",
        headers=headers,
        json={
            "session_id": "ext-cookie-fail",
            "backend": "open:cloud-agent",
            "title": "Should reject cookie auth",
        },
    )
    assert cookie_ingest.status_code == 403
    assert cookie_ingest.json()["detail"]["code"] == "BEARER_TOKEN_REQUIRED"

    pat_resp = v130_client.post(
        "/api/tokens",
        headers=headers,
        json={"name": "aoap-ingest-pat", "scopes": ["sessions:write"]},
    )
    assert pat_resp.status_code == 200, pat_resp.text
    pat_token = pat_resp.json()["token"]

    # Scoped PAT cannot silently access unrelated account endpoints
    assert (
        v130_client.get(
            "/api/workers", headers={"Authorization": f"Bearer {pat_token}"}
        ).status_code
        == 403
    )

    ingest_resp = v130_client.post(
        "/api/open-agents/v1/ingest",
        headers={"Authorization": f"Bearer {pat_token}"},
        json={
            "session_id": "ext-session-001",
            "backend": "open:cloud-agent",
            "project_name": "external-pipeline",
            "title": "External CI Agent Run",
            "status": "ready",
            "activity_summary": "Finished verification",
            "last_message": "All checks green.",
            "timeline_items": [
                {
                    "seq": 1,
                    "item_type": "user_message",
                    "role": "user",
                    "text": "Run nightly suite",
                    "status": "completed",
                },
                {
                    "seq": 2,
                    "item_type": "assistant_message",
                    "role": "assistant",
                    "text": "All checks green.",
                    "status": "completed",
                },
            ],
        },
    )
    assert ingest_resp.status_code == 200, ingest_resp.text
    ingested_body = ingest_resp.json()
    assert ingested_body["session"]["session_id"] == "ext-session-001"
    assert ingested_body["session"]["mode"] == "open_ingest"
    assert ingested_body["session"]["backend"] == "open:cloud-agent"
    assert len(ingested_body["items"]) == 2

    # Verify external open_ingest session is visible in GET /api/sessions and timeline sync
    visible_ids = {
        s["session_id"]
        for s in v130_client.get("/api/sessions", headers=headers).json()["items"]
    }
    assert "ext-session-001" in visible_ids
    synced = v130_client.get("/api/sync/session/ext-session-001", headers=headers)
    assert synced.status_code == 200, synced.text
    assert len(synced.json()["items"]) == 2

    # Verify audit event open_agent.ingest was written
    with v130_client.app.state.SessionLocal() as db:
        audit_events = (
            db.query(Event)
            .filter(
                Event.space_id == space_id,
                Event.event_type == "open_agent.ingest",
                Event.source_id == "ext-session-001",
            )
            .all()
        )
        assert len(audit_events) == 1

    # Also verify Worker token ingest works and binds worker_id when supplied
    w_ingest = _register_worker(v130_client, "win-aoap", backends=["agy"])
    w_ingest_resp = v130_client.post(
        "/api/open-agents/v1/ingest",
        headers={"Authorization": f"Bearer {w_ingest['worker_token']}"},
        json={
            "session_id": "ext-worker-sub-001",
            "backend": "open:local-stdio",
            "worker_id": "win-aoap",
            "workspace_root": "E:/work/AgentHub",
            "title": "Worker Local Open Adapter Subagent",
            "session_role": "subagent",
            "parent_session_id": "ext-session-001",
            "subagent_role": "explorer",
            "timeline_items": [
                {
                    "seq": 1,
                    "item_type": "assistant_message",
                    "role": "assistant",
                    "text": "Scanned 42 files.",
                    "status": "completed",
                }
            ],
        },
    )
    assert w_ingest_resp.status_code == 200, w_ingest_resp.text
    assert w_ingest_resp.json()["session"]["session_role"] == "subagent"
    assert w_ingest_resp.json()["session"]["parent_session_id"] == "ext-session-001"


def test_remediation_finding_1_and_7_open_agent_ingest_acl_scopes_tombstone_secret_and_privacy_delete(
    v130_client: TestClient,
) -> None:
    owner_boot = bootstrap_owner(v130_client)
    owner = login(v130_client)
    headers = auth_headers(owner)
    space_id = owner_boot["space"]["space_id"]

    # Register normal worker + inference-only worker
    w_exec = _register_worker(v130_client, "win-ing-exec", backends=["agy"], roots=["E:/work/Allowed"])
    inf_resp = v130_client.post(
        "/api/workers/register",
        headers={"Authorization": "Bearer worker-register-test-token"},
        json={
            "worker_id": "win-ing-infer",
            "machine_name": "InferNode",
            "os": "linux",
            "reachable_backends": ["codex"],
            "workspace_roots": ["/tmp/infer"],
            "capabilities": {"assistant_inference_only_v1": True},
        },
    )
    assert inf_resp.status_code == 200, inf_resp.text

    # 1. Inference-only worker rejected on /ingest (403 RESOURCE_ACCESS_DENIED)
    inf_ingest = v130_client.post(
        "/api/open-agents/v1/ingest",
        headers={"Authorization": f"Bearer {inf_resp.json()['worker_token']}"},
        json={
            "session_id": "inf-blocked-1",
            "backend": "open:bot",
            "workspace_root": "/tmp/infer",
            "title": "Blocked inference worker",
        },
    )
    assert inf_ingest.status_code == 403
    assert inf_ingest.json()["detail"]["code"] == "RESOURCE_ACCESS_DENIED"

    # 2. PAT with empty scopes [] or read-only scopes rejected (403 TOKEN_SCOPE_INSUFFICIENT)
    with v130_client.app.state.SessionLocal() as db:
        db.add(
            AccessToken(
                user_id=owner["user"]["id"],
                space_id=space_id,
                name="empty-scope-pat",
                token_hash=hash_token("ahp_empty_scope_token_val"),
                scopes_json="[]",
            )
        )
        db.commit()

    empty_pat_resp = v130_client.post(
        "/api/open-agents/v1/ingest",
        headers={"Authorization": "Bearer ahp_empty_scope_token_val"},
        json={
            "session_id": "pat-empty-fail",
            "backend": "open:bot",
            "title": "Should reject empty scope PAT",
        },
    )
    assert empty_pat_resp.status_code == 403
    assert empty_pat_resp.json()["detail"]["code"] == "TOKEN_SCOPE_INSUFFICIENT"
    assert empty_pat_resp.json()["detail"]["message"] == "Access token requires sessions:write or * scope"

    with v130_client.app.state.SessionLocal() as db:
        db.add(
            AccessToken(
                user_id=owner["user"]["id"],
                space_id=space_id,
                name="read-only-pat",
                token_hash=hash_token("ahp_read_only_scope_token_val"),
                scopes_json='["sessions:read"]',
            )
        )
        db.commit()
    assert (
        v130_client.post(
            "/api/open-agents/v1/ingest",
            headers={"Authorization": "Bearer ahp_read_only_scope_token_val"},
            json={"session_id": "pat-read-fail", "backend": "open:bot", "title": "Fail"},
        ).status_code
        == 403
    )

    api_empty_pat = v130_client.post(
        "/api/tokens",
        headers=headers,
        json={"name": "api-default-empty-pat"},
    ).json()["token"]
    assert (
        v130_client.post(
            "/api/open-agents/v1/ingest",
            headers={"Authorization": f"Bearer {api_empty_pat}"},
            json={"session_id": "pat-api-empty-fail", "backend": "open:bot", "title": "Fail"},
        ).status_code
        == 403
    )

    owner_pat = v130_client.post(
        "/api/tokens",
        headers=headers,
        json={"name": "owner-write-pat", "scopes": ["sessions:write"]},
    ).json()["token"]

    # 3. Invalid session_id rejected with 422
    for invalid_sid in ("../escape", "--flag-inject", "bad space", "a/b"):
        bad_sid_resp = v130_client.post(
            "/api/open-agents/v1/ingest",
            headers={"Authorization": f"Bearer {owner_pat}"},
            json={"session_id": invalid_sid, "backend": "open:bot", "title": "Bad ID"},
        )
        assert bad_sid_resp.status_code == 422, f"Expected 422 for {invalid_sid}"

    # 4. Worker ingest unconditionally binds worker_id and enforces workspace_root
    w_headers = {"Authorization": f"Bearer {w_exec['worker_token']}"}
    assert (
        v130_client.post(
            "/api/open-agents/v1/ingest",
            headers=w_headers,
            json={"session_id": "w-no-root", "backend": "open:bot", "title": "Missing root"},
        ).status_code
        == 400
    )
    assert (
        v130_client.post(
            "/api/open-agents/v1/ingest",
            headers=w_headers,
            json={
                "session_id": "w-outside-root",
                "backend": "open:bot",
                "workspace_root": "E:/work/Forbidden",
                "title": "Outside root",
            },
        ).status_code
        == 403
    )
    w_bound_resp = v130_client.post(
        "/api/open-agents/v1/ingest",
        headers=w_headers,
        json={
            "session_id": "w-auto-bound",
            "backend": "open:bot",
            # worker_id omitted — must still bind to win-ing-exec!
            "workspace_root": "E:/work/Allowed/Proj",
            "title": "Auto-bound worker ingest",
        },
    )
    assert w_bound_resp.status_code == 200, w_bound_resp.text
    assert w_bound_resp.json()["session"]["worker_id"] == "win-ing-exec"

    # 5. Operator PAT: worker_id requires workspace_root, enforces _bound_projects, and blocks secret retargeting
    with v130_client.app.state.SessionLocal() as db:
        op_user = User(id="usr-op-ingest", email="op-ingest@example.com", password_hash="x", role="operator")
        db.add(op_user)
        db.flush()
        db.add(SpaceMembership(space_id=space_id, user_id=op_user.id, role="operator"))
        db.add(
            AccessToken(
                user_id=op_user.id,
                space_id=space_id,
                name="op-ingest-pat",
                token_hash=hash_token("ahp_op_ingest_token_val"),
                scopes_json='["sessions:write"]',
            )
        )
        priv_proj = WorkProject(
            project_id="wpr-priv-ingest",
            space_id=space_id,
            name="Private Project",
            created_by=owner["user"]["id"],
        )
        db.add(priv_proj)
        db.flush()
        grant_project_creator(db, priv_proj, owner["user"]["id"])
        repo = RepositoryRef(
            repository_ref_id="rep-priv-ingest",
            space_id=space_id,
            project_id=priv_proj.project_id,
            remote_fingerprint="d" * 64,
            base_commit="e" * 40,
            created_by_actor_class="user",
            created_by_actor_id=owner["user"]["id"],
        )
        db.add(repo)
        db.flush()
        db.add(
            WorkspaceBinding(
                space_id=space_id,
                project_id=priv_proj.project_id,
                repository_ref_id=repo.repository_ref_id,
                worker_id="win-ing-exec",
                workspace_root="E:/work/Allowed/Private",
                workspace_root_key="f" * 64,
                remote_fingerprint="d" * 64,
                observed_base_commit="e" * 40,
                created_by_actor_class="worker",
                created_by_actor_id="win-ing-exec",
            )
        )
        db.commit()

    v130_client.post(
        "/api/resource-access/v1/workers/win-ing-exec/grants",
        headers=headers,
        json={
            "mutation_id": "grant-op-ingest-worker",
            "expected_version": 0,
            "user_id": "usr-op-ingest",
            "state": "active",
            "capabilities": sorted(WORKER_CAPABILITIES),
        },
    )
    op_pat_headers = {"Authorization": "Bearer ahp_op_ingest_token_val"}

    # Missing workspace_root when worker_id is provided -> 400
    assert (
        v130_client.post(
            "/api/open-agents/v1/ingest",
            headers=op_pat_headers,
            json={
                "session_id": "op-no-root",
                "backend": "open:bot",
                "worker_id": "win-ing-exec",
                "title": "Missing root",
            },
        ).status_code
        == 400
    )
    # Operator lacks grant on Private project -> 403
    assert (
        v130_client.post(
            "/api/open-agents/v1/ingest",
            headers=op_pat_headers,
            json={
                "session_id": "op-priv-proj",
                "backend": "open:bot",
                "worker_id": "win-ing-exec",
                "workspace_root": "E:/work/Allowed/Private",
                "title": "Forbidden private project",
            },
        ).status_code
        == 403
    )

    # Secret retargeting blocked for non-admin PAT (403 SECRET_ADMIN_REQUIRED)
    v130_client.post(
        "/api/secrets",
        headers=headers,
        json={"name": "INGEST_SEC", "value": "top-secret"},
    )
    sec_sess = v130_client.post(
        "/api/sessions",
        headers=headers,
        json={
            "session_id": "sec-protected-sess",
            "backend": "agy",
            "worker_id": "win-ing-exec",
            "workspace_root": "E:/work/Allowed/Public",
            "project_name": "Public",
            "namespace": "default",
            "mode": "direct_reply",
            "runtime_session_ref": "agy/sec-protected-sess",
            "status": "ready",
            "title": "Has secret",
            "controls": {"secret_refs": ["INGEST_SEC"]},
        },
    )
    assert sec_sess.status_code == 200, sec_sess.text

    retarget_attempt = v130_client.post(
        "/api/open-agents/v1/ingest",
        headers=op_pat_headers,
        json={
            "session_id": "sec-protected-sess",
            "backend": "open:hijack",
            "worker_id": "win-ing-exec",
            "workspace_root": "E:/work/Allowed/Public",
            "namespace": "default",
            "title": "Hijack attempt",
        },
    )
    assert retarget_attempt.status_code == 403
    assert retarget_attempt.json()["detail"]["code"] == "SECRET_ADMIN_REQUIRED"

    # Reparenting forbidden via /ingest (409 SUBAGENT_REPARENT_FORBIDDEN)
    v130_client.post(
        "/api/open-agents/v1/ingest",
        headers={"Authorization": f"Bearer {owner_pat}"},
        json={"session_id": "ing-parent-a", "backend": "open:bot", "title": "Parent A"},
    )
    v130_client.post(
        "/api/open-agents/v1/ingest",
        headers={"Authorization": f"Bearer {owner_pat}"},
        json={"session_id": "ing-parent-b", "backend": "open:bot", "title": "Parent B"},
    )
    v130_client.post(
        "/api/open-agents/v1/ingest",
        headers={"Authorization": f"Bearer {owner_pat}"},
        json={
            "session_id": "ing-sub-fixed",
            "backend": "open:bot",
            "title": "Subagent",
            "session_role": "subagent",
            "parent_session_id": "ing-parent-a",
        },
    )
    reparent_ing = v130_client.post(
        "/api/open-agents/v1/ingest",
        headers={"Authorization": f"Bearer {owner_pat}"},
        json={
            "session_id": "ing-sub-fixed",
            "backend": "open:bot",
            "title": "Subagent",
            "session_role": "subagent",
            "parent_session_id": "ing-parent-b",
        },
    )
    assert reparent_ing.status_code == 409
    assert reparent_ing.json()["detail"]["code"] == "SUBAGENT_REPARENT_FORBIDDEN"

    # Finding #7 & #1.4: Privacy deletion succeeds on workerless open_ingest session and blocks revival via /ingest!
    open_sess = v130_client.get("/api/sessions/ing-parent-a", headers=headers).json()["session"]
    del_open = v130_client.post(
        "/api/privacy/v1/sessions/ing-parent-a/delete",
        headers=headers,
        json={"mutation_id": "del-workerless-open-1", "expected_updated_at": open_sess["updated_at"]},
    )
    assert del_open.status_code == 200, del_open.text
    assert del_open.json()["session_id"] == "ing-parent-a"

    revive_attempt = v130_client.post(
        "/api/open-agents/v1/ingest",
        headers={"Authorization": f"Bearer {owner_pat}"},
        json={"session_id": "ing-parent-a", "backend": "open:bot", "title": "Attempt revival"},
    )
    assert revive_attempt.status_code == 410
    assert revive_attempt.json()["detail"]["code"] == "SESSION_CONTENT_DELETED"


def test_remediation_findings_2_3_4_5_10_12_api_controls_fork_subagent_hierarchy_and_migration(
    v130_client: TestClient,
) -> None:
    from pathlib import Path

    # Finding #12: 0030 migration uses direct op.add_column on agent_sessions (no table-copy batch_alter_table)
    mig_path = (
        Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / "0030_open_adapters_and_subagents.py"
    )
    mig_src = mig_path.read_text(encoding="utf-8")
    upgrade_src = mig_src.split("def downgrade()", 1)[0]
    assert 'batch_alter_table("agent_sessions")' not in upgrade_src
    assert 'op.add_column(\n                "agent_sessions"' in upgrade_src

    owner_boot = bootstrap_owner(v130_client)
    owner = login(v130_client)
    headers = auth_headers(owner)
    space_id = owner_boot["space"]["space_id"]

    w_a = _register_worker(v130_client, "w-rem-a", backends=["codex", "grok", "agy", "gemini", "dsh"])
    w_b = _register_worker(v130_client, "w-rem-b", backends=["codex", "grok", "agy", "gemini", "dsh"])
    w_a_headers = {"Authorization": f"Bearer {w_a['worker_token']}"}
    w_b_headers = {"Authorization": f"Bearer {w_b['worker_token']}"}

    # Finding #2 (API): _-prefixed control keys stripped
    s_dsh = v130_client.post(
        "/api/sessions",
        headers=headers,
        json={
            "session_id": "rem-dsh-1",
            "backend": "dsh",
            "worker_id": "w-rem-a",
            "workspace_root": "E:/work/Repo",
            "project_name": "Repo",
            "mode": "direct_reply",
            "runtime_session_ref": "dsh/rem-dsh-1",
            "status": "ready",
            "title": "DSH",
            "controls": {"_dsh_patch_file": "/etc/passwd", "model": "deepseek-chat"},
        },
    )
    assert s_dsh.status_code == 200
    assert "_dsh_patch_file" not in s_dsh.json()["session"]["controls"]

    # Finding #4 (API): extra_workspace_dirs rejects commas, control chars, and leading dashes
    for bad_dir in ("E:/work/a,E:/secret", "E:/work/bad\ndir", "E:/work/bad\x7f", "--evil-dir"):
        bad_ctrl = v130_client.patch(
            "/api/sessions/rem-dsh-1/controls",
            headers=headers,
            json={"extra_workspace_dirs": [bad_dir]},
        )
        assert bad_ctrl.status_code == 400, f"Expected 400 for {bad_dir!r}"

    # Finding #3: session_fork requires target_session_id, forbids source_session_id mismatch, forbids subagent fork
    no_target_fork = v130_client.post(
        "/api/jobs",
        headers=headers,
        json={
            "kind": "session_fork",
            "worker_id": "w-rem-a",
            "backend": "grok",
            "workspace_root": "E:/work/Repo",
            "payload": {"prompt": "fork without target", "source_session_id": "rem-dsh-1"},
        },
    )
    assert no_target_fork.status_code == 400
    assert no_target_fork.json()["detail"]["code"] == "TARGET_SESSION_REQUIRED"

    mismatch_fork = v130_client.post(
        "/api/jobs",
        headers=headers,
        json={
            "kind": "session_fork",
            "target_session_id": "rem-dsh-1",
            "worker_id": "w-rem-a",
            "backend": "grok",
            "workspace_root": "E:/work/Repo",
            "payload": {"prompt": "fork mismatch", "source_session_id": "other-secret-session"},
        },
    )
    assert mismatch_fork.status_code == 400
    assert mismatch_fork.json()["detail"]["code"] == "SOURCE_SESSION_MISMATCH"

    # Finding #5: Case-insensitive subagent controls ceiling & session_role propagation on claim_job / create_job / input
    for case_elevated in (
        {"permission_mode": "dontAsk"},
        {"permission_mode": "AUTO"},
        {"permission_mode": "BypassPermissions"},
        {"approval_mode": "YOLO"},
        {"approval_mode": "Never"},
        {"sandbox_mode": "Danger-Full-Access"},
        {"always_approve": True},
    ):
        esc = v130_client.post(
            "/api/sessions",
            headers=headers,
            json={
                "session_id": "rem-sub-case",
                "backend": "grok",
                "worker_id": "w-rem-a",
                "workspace_root": "E:/work/Repo",
                "project_name": "Repo",
                "mode": "direct_reply",
                "runtime_session_ref": "grok/rem-sub-case",
                "status": "ready",
                "session_role": "subagent",
                "parent_session_id": "rem-dsh-1",
                "controls": case_elevated,
            },
        )
        assert esc.status_code == 403, f"Expected 403 for {case_elevated}: {esc.text}"
        assert esc.json()["detail"]["code"] == "SUBAGENT_PRIVILEGE_ESCALATION_FORBIDDEN"

    # Create valid subagent and verify POST /api/jobs session_fork rejects subagent with 409
    assert (
        v130_client.post(
            "/api/sessions",
            headers=headers,
            json={
                "session_id": "rem-sub-1",
                "backend": "grok",
                "worker_id": "w-rem-a",
                "workspace_root": "E:/work/Repo",
                "project_name": "Repo",
                "mode": "direct_reply",
                "runtime_session_ref": "grok/rem-sub-1",
                "status": "ready",
                "session_role": "subagent",
                "parent_session_id": "rem-dsh-1",
                "subagent_role": "implementer",
                "title": "Subagent 1",
            },
        ).status_code
        == 200
    )

    sub_fork_job = v130_client.post(
        "/api/jobs",
        headers=headers,
        json={
            "kind": "session_fork",
            "target_session_id": "rem-sub-1",
            "worker_id": "w-rem-a",
            "backend": "grok",
            "workspace_root": "E:/work/Repo",
            "payload": {"prompt": "fork subagent"},
        },
    )
    assert sub_fork_job.status_code == 409
    assert sub_fork_job.json()["detail"]["code"] == "SUBAGENT_DIRECT_MUTATION_FORBIDDEN"

    # Verify session_role & subagent_role propagated on send_session_input AND claim_job
    inp_resp = v130_client.post(
        "/api/sessions/rem-sub-1/input",
        headers=headers,
        json={"prompt": "Check propagation", "allow_subagent_override": True},
    )
    assert inp_resp.status_code == 200
    assert inp_resp.json()["job"]["session_role"] == "subagent"
    assert inp_resp.json()["job"]["subagent_role"] == "implementer"
    assert inp_resp.json()["job"]["payload"]["session_role"] == "subagent"
    assert inp_resp.json()["job"]["payload"]["handoff_context"]["session_role"] == "subagent"

    claimed = v130_client.post(
        "/api/internal/jobs/claim",
        headers=w_a_headers,
        json={"worker_id": "w-rem-a"},
    )
    assert claimed.status_code == 200
    claimed_job = claimed.json()["job"]
    assert claimed_job["session_role"] == "subagent"
    assert claimed_job["subagent_role"] == "implementer"
    assert claimed_job["payload"]["session_role"] == "subagent"
    v130_client.post(
        f"/api/internal/jobs/{claimed_job['job_id']}/complete",
        headers=w_a_headers,
        json={"worker_id": "w-rem-a", "result_text": "done"},
    )

    # Finding #10.2: Primary -> subagent transition sanitizes existing secret_refs & yolo=True
    v130_client.post(
        "/api/secrets",
        headers=headers,
        json={"name": "TRANS_KEY", "value": "secret-v"},
    )
    v130_client.post(
        "/api/sessions",
        headers=headers,
        json={
            "session_id": "rem-trans-1",
            "backend": "agy",
            "worker_id": "w-rem-a",
            "workspace_root": "E:/work/Repo",
            "project_name": "Repo",
            "mode": "direct_reply",
            "runtime_session_ref": "agy/rem-trans-1",
            "status": "ready",
            "session_role": "primary",
            "controls": {"secret_refs": ["TRANS_KEY"], "yolo": True, "sandbox_mode": "danger-full-access"},
        },
    )
    trans_resp = v130_client.post(
        "/api/sessions",
        headers=headers,
        json={
            "session_id": "rem-trans-1",
            "backend": "agy",
            "worker_id": "w-rem-a",
            "workspace_root": "E:/work/Repo",
            "project_name": "Repo",
            "mode": "direct_reply",
            "runtime_session_ref": "agy/rem-trans-1",
            "status": "ready",
            "session_role": "subagent",
            "parent_session_id": "rem-dsh-1",
            "controls": {},
        },
    )
    assert trans_resp.status_code == 200, trans_resp.text
    trans_ctrl = trans_resp.json()["session"]["controls"]
    assert "secret_refs" not in trans_ctrl
    assert trans_ctrl.get("yolo") is False
    assert trans_ctrl.get("sandbox_mode") == "workspace-write"

    # Reparenting forbidden on user POST /api/sessions (409), while worker sync keeps existing parent
    assert (
        v130_client.post(
            "/api/sessions",
            headers=headers,
            json={
                "session_id": "rem-other-parent",
                "backend": "agy",
                "worker_id": "w-rem-a",
                "workspace_root": "E:/work/Repo",
                "project_name": "Repo",
                "mode": "direct_reply",
                "runtime_session_ref": "agy/rem-other-parent",
                "status": "ready",
            },
        ).status_code
        == 200
    )
    reparent_user = v130_client.post(
        "/api/sessions",
        headers=headers,
        json={
            "session_id": "rem-sub-1",
            "backend": "grok",
            "worker_id": "w-rem-a",
            "workspace_root": "E:/work/Repo",
            "project_name": "Repo",
            "mode": "direct_reply",
            "runtime_session_ref": "grok/rem-sub-1",
            "status": "ready",
            "session_role": "subagent",
            "parent_session_id": "rem-other-parent",
        },
    )
    assert reparent_user.status_code == 409
    assert reparent_user.json()["detail"]["code"] == "SUBAGENT_REPARENT_FORBIDDEN"

    v130_client.post(
        "/api/internal/sessions/discovered",
        headers=w_a_headers,
        json={
            "worker_id": "w-rem-a",
            "sessions": [
                {
                    "session_id": "rem-sub-1",
                    "backend": "grok",
                    "worker_id": "w-rem-a",
                    "workspace_root": "E:/work/Repo",
                    "project_name": "Repo",
                    "runtime_session_ref": "grok/rem-sub-1",
                    "status": "ready",
                    "session_role": "subagent",
                    "parent_session_id": "rem-other-parent",
                }
            ],
        },
    )
    assert (
        v130_client.get("/api/sessions/rem-sub-1", headers=headers).json()["session"]["parent_session_id"]
        == "rem-dsh-1"
    )

    # Finding #10.1: Depth >= 8 chain and cycle fail closed!
    with v130_client.app.state.SessionLocal() as db:
        for idx in range(10):
            sid = f"deep-node-{idx}"
            pid = f"deep-node-{idx - 1}" if idx > 0 else None
            db.add(
                AgentSession(
                    space_id=space_id,
                    session_id=sid,
                    backend="agy",
                    worker_id="w-rem-a",
                    workspace_root="E:/work/Repo",
                    project_name="Repo",
                    mode="direct_reply",
                    runtime_session_ref=f"agy/{sid}",
                    status="ready",
                    session_role="subagent" if idx > 0 else "primary",
                    parent_session_id=pid,
                )
            )
        db.add(
            AgentSession(
                space_id=space_id,
                session_id="cycle-a",
                backend="agy",
                worker_id="w-rem-a",
                workspace_root="E:/work/Repo",
                project_name="Repo",
                mode="direct_reply",
                runtime_session_ref="agy/cycle-a",
                status="ready",
                session_role="subagent",
                parent_session_id="cycle-b",
            )
        )
        db.add(
            AgentSession(
                space_id=space_id,
                session_id="cycle-b",
                backend="agy",
                worker_id="w-rem-a",
                workspace_root="E:/work/Repo",
                project_name="Repo",
                mode="direct_reply",
                runtime_session_ref="agy/cycle-b",
                status="ready",
                session_role="subagent",
                parent_session_id="cycle-a",
            )
        )
        db.commit()

    assert v130_client.get("/api/sessions/deep-node-9", headers=headers).status_code == 404
    assert v130_client.get("/api/sessions/cycle-a", headers=headers).status_code == 404
    visible_all = {
        s["session_id"]
        for s in v130_client.get("/api/sessions?include_subagents=true", headers=headers).json()["items"]
    }
    assert "deep-node-9" not in visible_all
    assert "cycle-a" not in visible_all
    assert "deep-node-8" in visible_all

    # Finding #10.3 & #10.4: Tombstoned child untouched by unarchive; stop_session & notifications respect child worker ACL!
    v130_client.post(
        "/api/sessions",
        headers=headers,
        json={
            "session_id": "rem-child-b",
            "backend": "agy",
            "worker_id": "w-rem-b",
            "workspace_root": "E:/work/Repo",
            "project_name": "Repo",
            "mode": "direct_reply",
            "runtime_session_ref": "agy/rem-child-b",
            "status": "ready",
            "session_role": "subagent",
            "parent_session_id": "rem-dsh-1",
            "subagent_role": "reviewer",
        },
    )
    v130_client.post(
        "/api/sessions",
        headers=headers,
        json={
            "session_id": "rem-child-tomb",
            "backend": "agy",
            "worker_id": "w-rem-a",
            "workspace_root": "E:/work/Repo",
            "project_name": "Repo",
            "mode": "direct_reply",
            "runtime_session_ref": "agy/rem-child-tomb",
            "status": "ready",
            "session_role": "subagent",
            "parent_session_id": "rem-dsh-1",
        },
    )
    tomb_info = v130_client.get("/api/sessions/rem-child-tomb", headers=headers).json()["session"]
    assert (
        v130_client.post(
            "/api/privacy/v1/sessions/rem-child-tomb/delete",
            headers=headers,
            json={"mutation_id": "del-rem-child-tomb", "expected_updated_at": tomb_info["updated_at"]},
        ).status_code
        == 200
    )
    v130_client.post("/api/sessions/rem-dsh-1/archive", headers=headers)
    v130_client.post("/api/sessions/rem-dsh-1/unarchive", headers=headers)
    with v130_client.app.state.SessionLocal() as db:
        tomb_row = db.scalar(
            select(AgentSession).where(
                AgentSession.space_id == space_id,
                AgentSession.session_id == "rem-child-tomb",
            )
        )
        assert tomb_row is not None and tomb_row.archived_at is not None

    # Create operator with access ONLY to w-rem-a (NOT w-rem-b)
    with v130_client.app.state.SessionLocal() as db:
        op_a = User(id="usr-only-a", email="only-a@example.com", password_hash="x", role="operator")
        db.add(op_a)
        db.flush()
        db.add(SpaceMembership(space_id=space_id, user_id=op_a.id, role="operator"))
        db.add(
            SessionToken(
                user_id=op_a.id,
                token_hash=hash_token("only-a-sess"),
                csrf_hash=hash_token("only-a-csrf"),
            )
        )
        db.commit()

    v130_client.post(
        "/api/resource-access/v1/workers/w-rem-a/grants",
        headers=headers,
        json={
            "mutation_id": "grant-only-a",
            "expected_version": 0,
            "user_id": "usr-only-a",
            "state": "active",
            "capabilities": sorted(WORKER_CAPABILITIES),
        },
    )
    grant_b_resp = v130_client.post(
        "/api/resource-access/v1/workers/w-rem-b/grants",
        headers=headers,
        json={
            "mutation_id": "grant-temp-b",
            "expected_version": 0,
            "user_id": "usr-only-a",
            "state": "active",
            "capabilities": sorted(WORKER_CAPABILITIES),
        },
    )
    assert grant_b_resp.status_code == 200
    grant_b_ver = grant_b_resp.json()["version"]

    only_a_client = TestClient(v130_client.app)
    only_a_client.cookies.set(SESSION_COOKIE, "only-a-sess")
    only_a_client.cookies.set(CSRF_COOKIE, "only-a-csrf")
    only_a_headers = {"X-CSRF-Token": "only-a-csrf", "X-AgentHub-Space": space_id}
    try:
        # Trigger subagent permission on rem-child-b while usr-only-a has access
        v130_client.post(
            "/api/internal/permissions/requested",
            headers=w_b_headers,
            json={
                "worker_id": "w-rem-b",
                "permission": {
                    "permission_id": "perm-on-b",
                    "session_id": "rem-child-b",
                    "backend": "agy",
                    "kind": "tool_approval",
                    "title": "Secret B approval",
                    "description": "Confirm",
                },
            },
        )
        assert any(
            n["source_id"] == "perm-on-b"
            for n in only_a_client.get("/api/notifications", headers=only_a_headers).json()["items"]
        )

        # Revoke w-rem-b from usr-only-a -> notification MUST disappear even though rem-dsh-1 (session_id) is still accessible!
        rev_b = v130_client.post(
            "/api/resource-access/v1/workers/w-rem-b/grants",
            headers=headers,
            json={
                "mutation_id": "revoke-temp-b",
                "expected_version": grant_b_ver,
                "user_id": "usr-only-a",
                "state": "revoked",
                "capabilities": sorted(WORKER_CAPABILITIES),
            },
        )
        assert rev_b.status_code == 200
        assert not any(
            n["source_id"] == "perm-on-b"
            for n in only_a_client.get("/api/notifications", headers=only_a_headers).json()["items"]
        )
        with v130_client.app.state.SessionLocal() as db:
            from app.core.resource_access import notification_access_allowed

            notif_row = db.scalar(
                select(NotificationRecord).where(
                    NotificationRecord.space_id == space_id,
                    NotificationRecord.recipient_user_id == "usr-only-a",
                    NotificationRecord.source_id == "perm-on-b",
                )
            )
            assert notif_row is not None
            assert notification_access_allowed(db, notif_row) is False

        # Queue jobs on authorized child (rem-sub-1 on w-rem-a) and unauthorized child (rem-child-b on w-rem-b)
        job_on_a = v130_client.post(
            "/api/sessions/rem-sub-1/input",
            headers=headers,
            json={"prompt": "Work A", "allow_subagent_override": True},
        ).json()["job"]["job_id"]
        job_on_b = v130_client.post(
            "/api/sessions/rem-child-b/input",
            headers=headers,
            json={"prompt": "Work B", "allow_subagent_override": True},
        ).json()["job"]["job_id"]

        stop_by_a = only_a_client.post("/api/sessions/rem-dsh-1/stop", headers=only_a_headers)
        assert stop_by_a.status_code == 200
        assert stop_by_a.json()["cancelled_job_ids"] == [job_on_a]
        assert v130_client.get(f"/api/jobs/{job_on_b}", headers=headers).json()["job"]["status"] == "queued"
    finally:
        only_a_client.close()


def test_remediation_findings_6_8_13_ssrf_dns_pinning_virtual_providers_and_live_connectors(
    v130_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket as stdlib_socket
    import httpx
    from agenthub_worker.adapters.plugins import parse_adapter_manifest
    from app.routers.open_agents import resolve_and_verify_public_endpoint

    bootstrap_owner(v130_client)
    owner = login(v130_client)
    headers = auth_headers(owner)

    # 1. Spec manifest_example parses directly via plugins.py parse_adapter_manifest!
    spec_manifest = v130_client.get("/api/open-agents/v1/spec", headers=headers).json()["manifest_example"]
    parsed_plugin = parse_adapter_manifest(spec_manifest)
    assert parsed_plugin is not None
    assert parsed_plugin.adapter_id == "open:my-agent"
    assert parsed_plugin.protocol == "aoap-jsonl"

    # 2. DNS rebinding & nip.io blocked by validate_connector_endpoint_url / resolve_and_verify_public_endpoint
    nip_resp = v130_client.post(
        "/api/open-agents/v1/connectors",
        headers=headers,
        json={
            "display_name": "Rebind Bot",
            "transport": "openai-chat",
            "endpoint_url": "https://127.0.0.1.nip.io/v1",
        },
    )
    assert nip_resp.status_code == 400

    for blocked_resolved_ip in ("127.0.0.1", "169.254.169.254", "10.20.30.40", "::ffff:127.0.0.1"):
        monkeypatch.setattr(
            stdlib_socket,
            "getaddrinfo",
            lambda _h, port, **_kw: [(stdlib_socket.AF_INET, stdlib_socket.SOCK_STREAM, 6, "", (blocked_resolved_ip, port))],
        )
        with pytest.raises( Exception ) as exc_info:
            resolve_and_verify_public_endpoint("https://rebind.example.org/v1")
        assert getattr(exc_info.value, "status_code", None) == 400

    # 3. Create connector omitting backend_id -> auto-derives open:live-gateway and surfaces in GET /api/providers
    monkeypatch.setattr(
        stdlib_socket,
        "getaddrinfo",
        lambda _h, port, **_kw: [(stdlib_socket.AF_INET, stdlib_socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )
    conn_resp = v130_client.post(
        "/api/open-agents/v1/connectors",
        headers=headers,
        json={
            "display_name": "Live Gateway",
            "transport": "openai-chat",
            "endpoint_url": "https://live-gw.example.org/v1",
            "default_model": "gw-pro",
            "api_key": "sk-gw-live-secret",
        },
    )
    assert conn_resp.status_code == 200, conn_resp.text
    assert conn_resp.json()["connector"]["backend_id"] == "open:live-gateway"

    prov_items = v130_client.get("/api/providers", headers=headers).json()["items"]
    open_prov = [p for p in prov_items if p["backend"] == "open:live-gateway"]
    assert len(open_prov) == 1
    assert open_prov[0]["available"] is True
    assert open_prov[0]["features"]["open_connector"] is True
    assert open_prov[0]["features"]["display_name"] == "Live Gateway"

    # 4. Live POST /api/sessions/start and /api/sessions/{id}/input with DNS-pinned IP, Host header, SNI, redirect block & URL redaction
    captured_requests: list[httpx.Request] = []
    real_httpx_client = httpx.Client

    def _mock_transport_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        body = loads_json(request.content.decode("utf-8"), {})
        last_user = body["messages"][-1]["content"]
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": f"GW reply to: {last_user}"}}]},
        )

    monkeypatch.setattr(
        "app.routers.open_agents.httpx.Client",
        lambda **kwargs: real_httpx_client(
            transport=httpx.MockTransport(_mock_transport_handler),
            follow_redirects=kwargs.get("follow_redirects", False),
            trust_env=kwargs.get("trust_env", False),
            timeout=kwargs.get("timeout", 30.0),
        ),
    )

    started = v130_client.post(
        "/api/sessions/start",
        headers=headers,
        json={
            "backend": "open:live-gateway",
            "prompt": "Hello Open Connector",
            "title": "Gateway Session",
        },
    )
    assert started.status_code == 200, started.text
    created_sid = started.json()["session"]["session_id"]
    assert len(captured_requests) == 1
    assert captured_requests[0].url.host == "93.184.216.34"
    assert captured_requests[0].url.path == "/v1/chat/completions"
    assert captured_requests[0].headers["Host"] == "live-gw.example.org"
    assert captured_requests[0].headers["Authorization"] == "Bearer sk-gw-live-secret"
    assert captured_requests[0].extensions.get("sni_hostname") == "live-gw.example.org"

    replied = v130_client.post(
        f"/api/sessions/{created_sid}/input",
        headers=headers,
        json={"prompt": "Second turn"},
    )
    assert replied.status_code == 200, replied.text
    assert replied.json()["job"]["status"] == "succeeded"
    tl = v130_client.get(f"/api/sessions/{created_sid}/timeline", headers=headers).json()["items"]
    assert [item["role"] for item in tl] == ["user", "assistant", "user", "assistant"]
    assert tl[-1]["text"] == "GW reply to: Second turn"

    # Redirects (302) must be blocked (502 OPEN_AGENT_REDIRECT_BLOCKED)
    monkeypatch.setattr(
        "app.routers.open_agents.httpx.Client",
        lambda **_kwargs: real_httpx_client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(302, headers={"Location": "http://169.254.169.254/latest"})
            ),
            follow_redirects=False,
            trust_env=False,
        ),
    )
    redir_resp = v130_client.post(
        f"/api/sessions/{created_sid}/input",
        headers=headers,
        json={"prompt": "Trigger redirect"},
    )
    assert redir_resp.status_code == 502
    assert redir_resp.json()["detail"]["code"] == "OPEN_AGENT_REDIRECT_BLOCKED"

    # Transport error redacts query tokens from error detail
    def _raise_with_query_secret(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Failed connecting to https://live-gw.example.org/v1?api_key=TOPSECRET123", request=req)

    monkeypatch.setattr(
        "app.routers.open_agents.httpx.Client",
        lambda **_kwargs: real_httpx_client(
            transport=httpx.MockTransport(_raise_with_query_secret),
            follow_redirects=False,
            trust_env=False,
        ),
    )
    err_resp = v130_client.post(
        f"/api/sessions/{created_sid}/input",
        headers=headers,
        json={"prompt": "Trigger connect error"},
    )
    assert err_resp.status_code == 502
    assert "TOPSECRET123" not in err_resp.text

    # Push-only open_ingest session without connector rejects /input with 409 OPEN_INGEST_READ_ONLY
    pat = v130_client.post(
        "/api/tokens",
        headers=headers,
        json={"name": "push-only-pat", "scopes": ["sessions:write"]},
    ).json()["token"]
    v130_client.post(
        "/api/open-agents/v1/ingest",
        headers={"Authorization": f"Bearer {pat}"},
        json={"session_id": "push-only-ci-1", "backend": "ci-reporter", "title": "CI Report"},
    )
    ro_resp = v130_client.post(
        "/api/sessions/push-only-ci-1/input",
        headers=headers,
        json={"prompt": "Cannot reply to push-only"},
    )
    assert ro_resp.status_code == 409
    assert ro_resp.json()["detail"]["code"] == "OPEN_INGEST_READ_ONLY"


