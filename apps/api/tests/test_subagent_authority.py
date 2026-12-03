from __future__ import annotations

from datetime import timedelta
import pytest
from fastapi.testclient import TestClient

from app.core.deps import CSRF_COOKIE, SESSION_COOKIE
from app.core.json import dumps_json, loads_json
from app.core.resource_access import WORKER_CAPABILITIES
from app.core.security import hash_token
from app.factory import create_app
from app.models import AgentSession, Event, SessionToken, SpaceMembership, User, utcnow
from conftest import auth_headers, bootstrap_owner, login


@pytest.fixture()
def subagent_client(tmp_path, monkeypatch) -> TestClient:
    db_path = tmp_path / "subagent-bubble.db"
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", f"sqlite+pysqlite:///{db_path.as_posix()}")
    monkeypatch.setenv("AGENTHUB_BOOTSTRAP_TOKEN", "bootstrap-test-token")
    monkeypatch.setenv("AGENTHUB_WORKER_REGISTRATION_TOKEN", "worker-register-test-token")
    monkeypatch.setenv("AGENTHUB_COOKIE_SECURE", "false")
    monkeypatch.setenv("AGENTHUB_RATE_LIMIT_ENABLED", "false")

    app = create_app()
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.state.db_engine.dispose()


def _register_worker(client: TestClient, worker_id: str, backends: list[str]) -> dict:
    resp = client.post(
        "/api/workers/register",
        headers={"Authorization": "Bearer worker-register-test-token"},
        json={
            "worker_id": worker_id,
            "machine_name": f"Node-{worker_id}",
            "os": "windows",
            "reachable_backends": backends,
            "workspace_roots": ["E:/work"],
            "capabilities": {"psmux": True},
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_subagent_bubble_approval_single_turn_ttl_audit_and_discovery_persistence(
    subagent_client: TestClient,
) -> None:
    bootstrap_owner(subagent_client)
    owner = login(subagent_client)
    headers = auth_headers(owner)
    worker = _register_worker(subagent_client, "win-bubble", ["codex", "claude", "agy", "gemini"])
    worker_headers = {"Authorization": f"Bearer {worker['worker_token']}"}

    # Create primary session and child subagent
    assert (
        subagent_client.post(
            "/api/sessions",
            headers=headers,
            json={
                "session_id": "pri-coord",
                "backend": "claude",
                "worker_id": "win-bubble",
                "workspace_root": "E:/work/App",
                "project_name": "App",
                "mode": "direct_reply",
                "runtime_session_ref": "claude/pri-coord",
                "status": "ready",
                "title": "Primary Coordinator",
            },
        ).status_code
        == 200
    )
    assert (
        subagent_client.post(
            "/api/sessions",
            headers=headers,
            json={
                "session_id": "sub-impl-1",
                "backend": "claude",
                "worker_id": "win-bubble",
                "workspace_root": "E:/work/App",
                "project_name": "App",
                "mode": "direct_reply",
                "runtime_session_ref": "claude/sub-impl-1",
                "status": "ready",
                "session_role": "subagent",
                "parent_session_id": "pri-coord",
                "subagent_role": "implementer",
                "title": "Implementer Subagent",
            },
        ).status_code
        == 200
    )

    # Without approval, direct mutation returns 409 with parent_session_id + bubble_approval_available: True
    blocked = subagent_client.post(
        "/api/sessions/sub-impl-1/input",
        headers=headers,
        json={"prompt": "Run without approval"},
    )
    assert blocked.status_code == 409
    assert blocked.json()["detail"] == {
        "code": "SUBAGENT_DIRECT_MUTATION_FORBIDDEN",
        "message": blocked.json()["detail"]["message"],
        "parent_session_id": "pri-coord",
        "bubble_approval_available": True,
    }

    # Orphan subagent reports bubble_approval_available: False
    assert (
        subagent_client.post(
            "/api/sessions",
            headers=headers,
            json={
                "session_id": "sub-orphan",
                "backend": "claude",
                "worker_id": "win-bubble",
                "workspace_root": "E:/work/App",
                "project_name": "App",
                "mode": "direct_reply",
                "runtime_session_ref": "claude/sub-orphan",
                "status": "ready",
                "session_role": "subagent",
                "subagent_role": "research",
                "title": "Orphan Subagent",
            },
        ).status_code
        == 200
    )
    orphan_blocked = subagent_client.post(
        "/api/sessions/sub-orphan/input",
        headers=headers,
        json={"prompt": "Orphan turn"},
    )
    assert orphan_blocked.status_code == 409
    assert orphan_blocked.json()["detail"]["parent_session_id"] is None
    assert orphan_blocked.json()["detail"]["bubble_approval_available"] is False

    # Reject non-primary parent or mismatched child
    bad_parent = subagent_client.post(
        "/api/sessions/sub-impl-1/subagent-approvals",
        headers=headers,
        json={"subagent_session_id": "sub-orphan"},
    )
    assert bad_parent.status_code == 409
    assert bad_parent.json()["detail"]["code"] == "SUBAGENT_APPROVAL_PARENT_INVALID"

    mismatch = subagent_client.post(
        "/api/sessions/pri-coord/subagent-approvals",
        headers=headers,
        json={"subagent_session_id": "sub-orphan"},
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["detail"]["code"] == "SUBAGENT_PARENT_MISMATCH"

    # Approve single turn via primary session
    approved = subagent_client.post(
        "/api/sessions/pri-coord/subagent-approvals",
        headers=headers,
        json={
            "subagent_session_id": "sub-impl-1",
            "scope": "single_turn",
            "allow_workspace_write": False,
            "reason": "step_verification",
        },
    )
    assert approved.status_code == 200, approved.text
    sub_out = approved.json()["session"]
    grant = sub_out["metadata"]["subagent_bubble_approval"]
    assert grant["parent_session_id"] == "pri-coord"
    assert grant["scope"] == "single_turn"
    assert grant["remaining_turns"] == 1
    assert grant["allow_workspace_write"] is False
    assert grant["approved_by"]
    assert grant["approved_at"]
    assert grant["expires_at"]

    # Audit event written on parent_session_id
    with subagent_client.app.state.SessionLocal() as db:
        audit = (
            db.query(Event)
            .filter(
                Event.source_id == "pri-coord",
                Event.event_type == "session.subagent_bubble_approved",
            )
            .one_or_none()
        )
        assert audit is not None
        audit_payload = loads_json(audit.payload_json, {})
        assert audit_payload["subagent_session_id"] == "sub-impl-1"
        assert audit_payload["scope"] == "single_turn"

    # Worker discovery sync preserves active subagent_bubble_approval metadata
    disc = subagent_client.post(
        "/api/internal/sessions/discovered",
        headers=worker_headers,
        json={
            "worker_id": "win-bubble",
            "sessions": [
                {
                    "session_id": "sub-impl-1",
                    "backend": "claude",
                    "worker_id": "win-bubble",
                    "workspace_root": "E:/work/App",
                    "project_name": "App",
                    "mode": "direct_reply",
                    "runtime_session_ref": "claude/sub-impl-1",
                    "status": "ready",
                    "session_role": "subagent",
                    "parent_session_id": "pri-coord",
                    "subagent_role": "implementer",
                    "title": "Implementer Subagent",
                }
            ],
        },
    )
    assert disc.status_code == 200

    # Turn 1 succeeds WITHOUT allow_subagent_override or allow_subagent_direct, clamped read-only
    turn1 = subagent_client.post(
        "/api/sessions/sub-impl-1/input",
        headers=headers,
        json={"prompt": "Inspect failing assertion"},
    )
    assert turn1.status_code == 200, turn1.text
    assert turn1.json()["job"]["payload"]["controls"]["permission_mode"] == "plan"

    # Turn 2 is rejected with 409 because remaining_turns decremented to 0
    turn2 = subagent_client.post(
        "/api/sessions/sub-impl-1/input",
        headers=headers,
        json={"prompt": "Second unapproved turn"},
    )
    assert turn2.status_code == 409
    assert turn2.json()["detail"]["code"] == "SUBAGENT_DIRECT_MUTATION_FORBIDDEN"

    # ttl_15m allows multiple operations until expired
    ttl_resp = subagent_client.post(
        "/api/sessions/pri-coord/subagent-approvals",
        headers=headers,
        json={
            "subagent_session_id": "sub-impl-1",
            "scope": "ttl_15m",
            "allow_workspace_write": True,
        },
    )
    assert ttl_resp.status_code == 200
    assert ttl_resp.json()["session"]["metadata"]["subagent_bubble_approval"]["remaining_turns"] is None

    assert (
        subagent_client.patch(
            "/api/sessions/sub-impl-1/controls",
            headers=headers,
            json={"permission_mode": "acceptEdits"},
        ).status_code
        == 200
    )
    t_a = subagent_client.post(
        "/api/sessions/sub-impl-1/input",
        headers=headers,
        json={"prompt": "Apply targeted edit"},
    )
    assert t_a.status_code == 200
    assert t_a.json()["job"]["payload"]["controls"]["permission_mode"] == "acceptEdits"

    fork_ok = subagent_client.post(
        "/api/sessions/sub-impl-1/fork",
        headers=headers,
        json={"prompt": "Fork approved subagent"},
    )
    assert fork_ok.status_code == 200

    # Expire the TTL grant and verify 409 returns immediately
    with subagent_client.app.state.SessionLocal() as db:
        row = db.query(AgentSession).filter(AgentSession.session_id == "sub-impl-1").one()
        meta = loads_json(row.metadata_json, {})
        meta["subagent_bubble_approval"]["expires_at"] = (
            (utcnow() - timedelta(minutes=1)).isoformat() + "Z"
        )
        row.metadata_json = dumps_json(meta)
        db.commit()

    expired_turn = subagent_client.post(
        "/api/sessions/sub-impl-1/input",
        headers=headers,
        json={"prompt": "Expired TTL turn"},
    )
    assert expired_turn.status_code == 409


def test_subagent_bubble_authority_ceiling_parent_clamping_secrets_and_acl(
    subagent_client: TestClient,
) -> None:
    boot = bootstrap_owner(subagent_client)
    space_id = boot["space"]["space_id"]
    owner = login(subagent_client)
    headers = auth_headers(owner)

    w_main = _register_worker(subagent_client, "w-main", ["codex", "claude", "agy", "gemini"])
    w_other = _register_worker(subagent_client, "w-other", ["codex", "claude"])
    w_main_headers = {"Authorization": f"Bearer {w_main['worker_token']}"}

    # Create a space secret
    assert (
        subagent_client.post(
            "/api/secrets",
            headers=headers,
            json={"name": "PROD_DB_TOKEN", "value": "top-secret-db"},
        ).status_code
        == 200
    )

    # 1. Parent session in read-only / plan mode clamps allow_workspace_write=True to False!
    subagent_client.post(
        "/api/sessions",
        headers=headers,
        json={
            "session_id": "pri-readonly",
            "backend": "codex",
            "worker_id": "w-main",
            "workspace_root": "E:/work/Core",
            "project_name": "Core",
            "mode": "direct_reply",
            "runtime_session_ref": "codex/pri-readonly",
            "status": "ready",
            "controls": {"sandbox_mode": "read-only"},
        },
    )
    subagent_client.post(
        "/api/sessions",
        headers=headers,
        json={
            "session_id": "sub-codex-child",
            "backend": "codex",
            "worker_id": "w-main",
            "workspace_root": "E:/work/Core",
            "project_name": "Core",
            "mode": "direct_reply",
            "runtime_session_ref": "codex/sub-codex-child",
            "status": "ready",
            "session_role": "subagent",
            "parent_session_id": "pri-readonly",
            "subagent_role": "implementer",
        },
    )

    clamped_approval = subagent_client.post(
        "/api/sessions/pri-readonly/subagent-approvals",
        headers=headers,
        json={
            "subagent_session_id": "sub-codex-child",
            "scope": "ttl_15m",
            "allow_workspace_write": True,
        },
    )
    assert clamped_approval.status_code == 200
    # Because parent is read-only, allow_workspace_write is clamped to False and sandbox stays read-only
    assert clamped_approval.json()["session"]["metadata"]["subagent_bubble_approval"]["allow_workspace_write"] is False
    assert clamped_approval.json()["session"]["controls"]["sandbox_mode"] == "read-only"

    # Even with active bubble approval, bypassPermissions / dontAsk / yolo / danger-full-access / secret_refs are strictly 403
    for forbidden in (
        {"yolo": True},
        {"sandbox_mode": "danger-full-access"},
        {"permission_mode": "bypassPermissions"},
        {"permission_mode": "dontAsk"},
        {"secret_refs": ["PROD_DB_TOKEN"]},
    ):
        esc = subagent_client.patch(
            "/api/sessions/sub-codex-child/controls",
            headers=headers,
            json=forbidden,
        )
        assert esc.status_code == 403, f"Expected 403 for {forbidden}, got {esc.status_code}"
        assert esc.json()["detail"]["code"] == "SUBAGENT_PRIVILEGE_ESCALATION_FORBIDDEN"

    # Queue and claim a bubble-approved subagent job -> secret resolution still strictly 403 SECRET_SUBAGENT_FORBIDDEN!
    job_resp = subagent_client.post(
        "/api/sessions/sub-codex-child/input",
        headers=headers,
        json={"prompt": "Read codebase"},
    )
    assert job_resp.status_code == 200
    claimed = subagent_client.post(
        "/api/internal/jobs/claim",
        headers=w_main_headers,
        json={"worker_id": "w-main"},
    )
    assert claimed.status_code == 200
    claimed_job_id = claimed.json()["job"]["job_id"]

    sec_resolve = subagent_client.post(
        "/api/internal/secrets/resolve",
        headers=w_main_headers,
        json={
            "worker_id": "w-main",
            "job_id": claimed_job_id,
            "names": ["PROD_DB_TOKEN"],
        },
    )
    assert sec_resolve.status_code == 403
    assert sec_resolve.json()["detail"]["code"] == "SECRET_SUBAGENT_FORBIDDEN"

    # 2. ACL enforcement: operator lacking session.control cannot grant allow_workspace_write=True,
    # and operator lacking access to parent session cannot approve child!
    with subagent_client.app.state.SessionLocal() as db:
        op_user = User(
            id="usr-limited-op",
            email="limited@example.com",
            password_hash="unused",
            role="operator",
        )
        db.add(op_user)
        db.flush()
        db.add(SpaceMembership(space_id=space_id, user_id=op_user.id, role="operator"))
        db.add(
            SessionToken(
                user_id=op_user.id,
                token_hash=hash_token("lim-sess"),
                csrf_hash=hash_token("lim-csrf"),
            )
        )
        db.commit()

    # Grant only session.read + session.input (NO session.control) on w-main, and NO access on w-other
    assert (
        subagent_client.post(
            "/api/resource-access/v1/workers/w-main/grants",
            headers=headers,
            json={
                "mutation_id": "grant-input-only",
                "expected_version": 0,
                "user_id": "usr-limited-op",
                "state": "active",
                "capabilities": ["worker.read", "session.read", "session.input"],
            },
        ).status_code
        == 200
    )

    op_client = TestClient(subagent_client.app)
    op_client.cookies.set(SESSION_COOKIE, "lim-sess")
    op_client.cookies.set(CSRF_COOKIE, "lim-csrf")
    op_headers = {"X-CSRF-Token": "lim-csrf", "X-AgentHub-Space": space_id}

    # Operator can grant read-only single_turn (requires session.input), but NOT allow_workspace_write=True (requires session.control)
    ro_ok = op_client.post(
        "/api/sessions/pri-readonly/subagent-approvals",
        headers=op_headers,
        json={"subagent_session_id": "sub-codex-child", "scope": "single_turn", "allow_workspace_write": False},
    )
    assert ro_ok.status_code == 200

    rw_denied = op_client.post(
        "/api/sessions/pri-readonly/subagent-approvals",
        headers=op_headers,
        json={"subagent_session_id": "sub-codex-child", "scope": "single_turn", "allow_workspace_write": True},
    )
    assert rw_denied.status_code == 403
    assert rw_denied.json()["detail"]["code"] == "RESOURCE_ACCESS_DENIED"

    # Parent on w-other (inaccessible to op_client) -> denied
    subagent_client.post(
        "/api/sessions",
        headers=headers,
        json={
            "session_id": "pri-other",
            "backend": "codex",
            "worker_id": "w-other",
            "workspace_root": "E:/work/Secret",
            "project_name": "Secret",
            "mode": "direct_reply",
            "runtime_session_ref": "codex/pri-other",
            "status": "ready",
        },
    )
    subagent_client.post(
        "/api/sessions",
        headers=headers,
        json={
            "session_id": "sub-on-main",
            "backend": "codex",
            "worker_id": "w-main",
            "workspace_root": "E:/work/Secret",
            "project_name": "Secret",
            "mode": "direct_reply",
            "runtime_session_ref": "codex/sub-on-main",
            "status": "ready",
            "session_role": "subagent",
            "parent_session_id": "pri-other",
            "subagent_role": "research",
        },
    )
    no_parent_acl = op_client.post(
        "/api/sessions/pri-other/subagent-approvals",
        headers=op_headers,
        json={"subagent_session_id": "sub-on-main", "scope": "single_turn"},
    )
    assert no_parent_acl.status_code in {403, 404}


def test_subagent_readonly_roles_ceiling_and_atomic_single_turn_cas_across_all_mutations(
    subagent_client: TestClient,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    bootstrap_owner(subagent_client)
    owner = login(subagent_client)
    headers = auth_headers(owner)
    _register_worker(subagent_client, "w-cas", ["codex", "claude"])

    assert (
        subagent_client.post(
            "/api/sessions",
            headers=headers,
            json={
                "session_id": "pri-writable",
                "backend": "codex",
                "worker_id": "w-cas",
                "workspace_root": "E:/work/Writable",
                "project_name": "Writable",
                "mode": "direct_reply",
                "runtime_session_ref": "codex/pri-writable",
                "status": "ready",
                "controls": {"sandbox_mode": "workspace-write"},
            },
        ).status_code
        == 200
    )

    # [BLOCKING-3] READONLY_SUBAGENT_ROLES preserve read-only ceiling even when allow_workspace_write=True!
    for ro_role in ("research", "auditor", "guardian", "plan", "explorer"):
        sid = f"sub-ro-{ro_role}"
        assert (
            subagent_client.post(
                "/api/sessions",
                headers=headers,
                json={
                    "session_id": sid,
                    "backend": "codex",
                    "worker_id": "w-cas",
                    "workspace_root": "E:/work/Writable",
                    "project_name": "Writable",
                    "mode": "direct_reply",
                    "runtime_session_ref": f"codex/{sid}",
                    "status": "ready",
                    "session_role": "subagent",
                    "parent_session_id": "pri-writable",
                    "subagent_role": ro_role,
                },
            ).status_code
            == 200
        )
        appr = subagent_client.post(
            "/api/sessions/pri-writable/subagent-approvals",
            headers=headers,
            json={
                "subagent_session_id": sid,
                "scope": "ttl_15m",
                "allow_workspace_write": True,
            },
        )
        assert appr.status_code == 200, appr.text
        body = appr.json()["session"]
        assert body["metadata"]["subagent_bubble_approval"]["allow_workspace_write"] is False
        assert body["controls"]["sandbox_mode"] == "read-only"

    # [BLOCKING-2] Every subagent mutation endpoint (controls, fast, btw, fork, input) consumes single_turn atomically!
    assert (
        subagent_client.post(
            "/api/sessions",
            headers=headers,
            json={
                "session_id": "sub-mut-codex",
                "backend": "codex",
                "worker_id": "w-cas",
                "workspace_root": "E:/work/Writable",
                "project_name": "Writable",
                "mode": "direct_reply",
                "runtime_session_ref": "codex/sub-mut-codex",
                "status": "ready",
                "session_role": "subagent",
                "parent_session_id": "pri-writable",
                "subagent_role": "implementer",
            },
        ).status_code
        == 200
    )

    for method, path, req_body in (
        ("PATCH", "/api/sessions/sub-mut-codex/controls", {"effort": "high"}),
        ("POST", "/api/sessions/sub-mut-codex/fast", {"enabled": True}),
        ("POST", "/api/sessions/sub-mut-codex/btw", {"prompt": "Quick check"}),
        ("POST", "/api/sessions/sub-mut-codex/fork", {"prompt": "Fork check"}),
        ("POST", "/api/sessions/sub-mut-codex/input", {"prompt": "Input check"}),
    ):
        assert (
            subagent_client.post(
                "/api/sessions/pri-writable/subagent-approvals",
                headers=headers,
                json={"subagent_session_id": "sub-mut-codex", "scope": "single_turn"},
            ).status_code
            == 200
        )
        first = subagent_client.request(method, path, headers=headers, json=req_body)
        assert first.status_code == 200, (path, first.text)
        second = subagent_client.request(method, path, headers=headers, json=req_body)
        assert second.status_code == 409, (path, second.text)
        assert second.json()["detail"]["code"] == "SUBAGENT_DIRECT_MUTATION_FORBIDDEN"

    # [BLOCKING-2] Concurrent race on single_turn: exactly 1 succeeds (200), all contenders fail (409)!
    assert (
        subagent_client.post(
            "/api/sessions/pri-writable/subagent-approvals",
            headers=headers,
            json={"subagent_session_id": "sub-mut-codex", "scope": "single_turn"},
        ).status_code
        == 200
    )

    def _fire_turn(idx: int) -> int:
        with TestClient(subagent_client.app) as c:
            for k, v in subagent_client.cookies.items():
                c.cookies.set(k, v)
            r = c.post(
                "/api/sessions/sub-mut-codex/input",
                headers=headers,
                json={"prompt": f"Parallel race {idx}"},
            )
            return r.status_code

    with ThreadPoolExecutor(max_workers=5) as pool:
        statuses = list(pool.map(_fire_turn, range(5)))

    assert statuses.count(200) == 1, statuses
    assert statuses.count(409) == 4, statuses

