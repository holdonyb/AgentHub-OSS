"""Phase 1 Backend/API performance & zero-read-lock contract verification suite.

Covers Contracts 1-5 from 2026-12-06-performance-architecture-plan-v2.md:
1. Write-side summary seq allocation, Codex plan_exit write-side/maintenance reconciliation,
   0 DML across all HTTP GET routes (strict SQLite mode=ro + PRAGMA query_only=ON),
   pagination safety (after_seq=20, limit=5 never skips 25..30; limit=1 drains cleanly),
   last_role == 'user' suppression, privacy tombstone guard, and /api/sync/status digest parity.
2. Frozen InboxSyncOut (cursor preserved + has_more computed before archived filtering)
   and optional GET /api/sessions descending cursor pagination.
3. Decoupled PAT last_used_at accounting via TokenUsageRecorder (0 DML on request connection,
   300s coalescing window, monotonic conditional PK update, thread safety, OperationalError
   resilience, and revoked token protection).
4. Unified background maintenance (run_control_plane_maintenance_once across all spaces),
   immediate read-time 3-field file-job redaction before maintenance runs,
   ix_jobs_file_body_retention query plan & 0-row second pass, and _ListingAccessSnapshot
   path prefix/binding trie invariants (/proj_1 vs /proj_10, Windows case-folding, POSIX
   case-sensitivity, '..' traversal rejection, inactive binding handling).
5. Producer-side worker.heartbeat & session.discovery sampling, LAG-window chronological
   event_retention pruning preserving 100% of non-telemetry events and 100% of worker.heartbeat
   transitions (ordered by created_at ASC, id ASC even when random evt_<uuid> lexical order
   disagrees), second-boot total_changes == 0, ix_events_event_id retention, ix_events_space_id
   removal, and duplicate notification unique index cleanup.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import sqlite3
from urllib.parse import quote

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.database import create_db_engine, create_session_local, init_database
from app.core.deps import Actor, get_db
from app.core.event_retention import (
    clear_telemetry_sample_cache,
    compute_protected_event_digests,
    prune_expired_telemetry_events,
    should_emit_sampled_telemetry_event,
)
from app.core.file_job_retention import prune_expired_file_job_bodies
from app.core.file_transfer_cleanup import run_control_plane_maintenance_once
from app.core.json import dumps_json
from app.core.resource_access import (
    _ListingAccessSnapshot,
    grant_project_creator,
    grant_worker_creator,
)
from app.core.security import hash_password, hash_token
from app.core.token_usage import TokenUsageRecorder, flush_token_usage
from app.factory import create_app
from app.models import (
    AccessToken,
    AgentPermission,
    AgentSession,
    AgentTask,
    AgentTaskExecution,
    AgentTimeline,
    Event,
    Invite,
    Job,
    ProjectGrant,
    RepositoryRef,
    SessionToken,
    Space,
    SpaceMembership,
    User,
    Worker,
    WorkerGrant,
    WorkProject,
    WorkspaceBinding,
    new_id,
    utcnow,
)
from app.privacy_deletion_models import SessionPrivacyTombstone
from app.routers import sync as sync_router
from app.services import CODEX_PLAN_EXIT_CHOICES, ensure_session_summary_timeline_row
from conftest import auth_headers, bootstrap_owner, create_worker, login


_WRITE_SQL_PREFIXES = ("INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "ALTER", "DROP", "VACUUM")


def _is_write_sql(statement: str) -> bool:
    stripped = statement.lstrip()
    if not stripped:
        return False
    upper = stripped.upper()
    if upper.startswith(_WRITE_SQL_PREFIXES):
        return True
    if upper.startswith("WITH "):
        return any(f" {kw} " in f" {upper} " for kw in ("INSERT", "UPDATE", "DELETE", "REPLACE"))
    return False


def _open_strict_ro_engine(db_path: Path):
    ro_uri = f"file:{db_path.as_posix()}?mode=ro"

    def _creator():
        conn = sqlite3.connect(ro_uri, uri=True, check_same_thread=False)
        conn.execute("PRAGMA query_only = ON")
        return conn

    return create_engine("sqlite+pysqlite://", creator=_creator, future=True)


def test_all_12_plus_get_routes_zero_dml_under_strict_sqlite_mode_ro(tmp_path: Path) -> None:
    """Every hot GET route succeeds with 200 OK and 0 attempted DML under mode=ro + query_only=ON."""
    db_file = tmp_path / "strict_ro_check.sqlite3"
    engine = create_db_engine(f"sqlite+pysqlite:///{db_file.as_posix()}")
    init_database(engine)
    SessionLocal = create_session_local(engine)

    # Cookie lifetime and derived expiry projections use the live UTC clock.
    now = utcnow()
    raw_owner_cookie = "ahs_ro_owner_cookie_token"
    raw_member_cookie = "ahs_ro_member_cookie_token"
    raw_pat = "ahp_ro_pat_bearer_token"

    with SessionLocal() as db:
        space = Space(space_id="spc_ro_1", name="RO Space", slug="ro-space", created_at=now)
        owner = User(
            id="usr_ro_owner",
            email="ro-owner@example.com",
            password_hash=hash_password("Correct Horse Battery Staple 42"),
            role="admin",
            is_active=True,
            created_at=now,
        )
        member = User(
            id="usr_ro_member",
            email="ro-member@example.com",
            password_hash=hash_password("Correct Horse Battery Staple 42"),
            role="operator",
            is_active=True,
            created_at=now,
        )
        db.add_all([space, owner, member])
        db.flush()
        db.add_all(
            [
                SpaceMembership(space_id=space.space_id, user_id=owner.id, role="owner", created_at=now),
                SpaceMembership(space_id=space.space_id, user_id=member.id, role="viewer", created_at=now),
                SessionToken(
                    id="stk_ro_owner",
                    user_id=owner.id,
                    token_hash=hash_token(raw_owner_cookie),
                    csrf_hash=hash_token("csrf_ro_owner"),
                    created_at=now,
                ),
                SessionToken(
                    id="stk_ro_member",
                    user_id=member.id,
                    token_hash=hash_token(raw_member_cookie),
                    csrf_hash=hash_token("csrf_ro_member"),
                    created_at=now,
                ),
                AccessToken(
                    id="atk_ro_pat",
                    space_id=space.space_id,
                    user_id=owner.id,
                    name="ro-pat",
                    token_hash=hash_token(raw_pat),
                    scopes_json="[]",
                    last_used_at=None,
                    created_at=now,
                ),
            ]
        )

        worker = Worker(
            id="wrk_ro_1",
            space_id=space.space_id,
            worker_id="win-ro-main",
            machine_name="ROBox",
            os="windows",
            status="online",
            token_hash=hash_token("ahw_ro_1"),
            reachable_backends_json=json.dumps(["codex", "claude"]),
            workspace_roots_json=json.dumps(["E:/RO/Proj_00", "E:/RO/Proj_01"]),
            capabilities_json="{}",
            last_heartbeat_at=now,
            created_at=now,
            updated_at=now,
        )
        stale_worker = Worker(
            id="wrk_ro_stale",
            space_id=space.space_id,
            worker_id="win-ro-stale",
            machine_name="ROStale",
            os="windows",
            status="online",
            token_hash=hash_token("ahw_ro_stale"),
            reachable_backends_json=json.dumps(["codex"]),
            workspace_roots_json=json.dumps(["E:/RO/Proj_00"]),
            capabilities_json="{}",
            last_heartbeat_at=now - timedelta(hours=3),
            created_at=now - timedelta(hours=4),
            updated_at=now - timedelta(hours=3),
        )
        db.add_all([worker, stale_worker])
        db.flush()
        grant_worker_creator(db, worker, owner.id)
        grant_worker_creator(db, stale_worker, owner.id)
        proj_ro = WorkProject(
            project_id="prj_ro_00",
            space_id=space.space_id,
            name="Proj 00",
            description_markdown="",
            version=1,
            graph_version=1,
            created_by=owner.id,
            created_at=now,
            updated_at=now,
        )
        db.add(proj_ro)
        db.flush()
        grant_project_creator(db, proj_ro, owner.id)
        db.add(
            RepositoryRef(
                repository_ref_id="rrf_ro_00",
                space_id=space.space_id,
                project_id="prj_ro_00",
                vcs_kind="git",
                remote_fingerprint="a" * 64,
                base_commit="b" * 40,
                version=1,
                created_by_actor_class="user",
                created_by_actor_id=owner.id,
                created_at=now,
            )
        )
        db.flush()
        db.add_all(
            [
                WorkspaceBinding(
                    workspace_binding_id="wbd_ro_00",
                    space_id=space.space_id,
                    project_id="prj_ro_00",
                    repository_ref_id="rrf_ro_00",
                    worker_id=worker.worker_id,
                    workspace_root="E:/RO/Proj_00",
                    workspace_root_key="c" * 64,
                    remote_fingerprint="a" * 64,
                    observed_base_commit="b" * 40,
                    state="active",
                    version=1,
                    created_by_actor_class="user",
                    created_by_actor_id=owner.id,
                    created_at=now,
                    updated_at=now,
                ),
                WorkerGrant(
                    worker_grant_id="wgr_ro_member",
                    space_id=space.space_id,
                    worker_id=worker.worker_id,
                    user_id=member.id,
                    capabilities_json=json.dumps(["worker.read", "session.read"]),
                    state="active",
                    version=1,
                    created_by=owner.id,
                    created_at=now,
                    updated_at=now,
                ),
                ProjectGrant(
                    project_grant_id="pgr_ro_member",
                    space_id=space.space_id,
                    project_id="prj_ro_00",
                    user_id=member.id,
                    capabilities_json=json.dumps(["project.read", "session.read"]),
                    state="active",
                    version=1,
                    created_by=owner.id,
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )

        hot_sid = "sess-ro-hot"
        summary_sid = "sess-ro-summary"
        codex_sid = "sess-ro-codex-plan"
        plan_text = "<proposed_plan>\n# Plan\n1. Zero DML on GET.\n</proposed_plan>"

        db.add_all(
            [
                AgentSession(
                    space_id=space.space_id,
                    session_id=hot_sid,
                    worker_id=worker.worker_id,
                    backend="codex",
                    workspace_root="E:/RO/Proj_00",
                    project_name="Proj_00",
                    namespace="default",
                    mode="discovered",
                    runtime_session_ref=hot_sid,
                    status="ready",
                    title="Hot Session",
                    last_message="Hot tail reply",
                    last_role="assistant",
                    last_activity_at=now - timedelta(minutes=2),
                    updated_at=now - timedelta(minutes=2),
                    created_at=now - timedelta(minutes=10),
                ),
                AgentSession(
                    space_id=space.space_id,
                    session_id=summary_sid,
                    worker_id=worker.worker_id,
                    backend="claude",
                    workspace_root="E:/RO/Proj_01",
                    project_name="Proj_01",
                    namespace="default",
                    mode="discovered",
                    runtime_session_ref=summary_sid,
                    status="ready",
                    title="Summary Session",
                    last_message="Summary ahead of initial prompt",
                    last_role="assistant",
                    last_activity_at=now - timedelta(minutes=1),
                    updated_at=now - timedelta(minutes=1),
                    created_at=now - timedelta(minutes=10),
                ),
                AgentSession(
                    space_id=space.space_id,
                    session_id=codex_sid,
                    worker_id=worker.worker_id,
                    backend="codex",
                    workspace_root="E:/RO/Proj_00",
                    project_name="Proj_00",
                    namespace="default",
                    mode="direct_reply",
                    runtime_session_ref=codex_sid,
                    status="needs_reply",
                    title="Codex Plan Session",
                    last_message=plan_text,
                    last_role="assistant",
                    last_activity_at=now - timedelta(minutes=3),
                    updated_at=now - timedelta(minutes=3),
                    created_at=now - timedelta(minutes=10),
                ),
            ]
        )
        db.add_all(
            [
                AgentTimeline(
                    space_id=space.space_id,
                    session_id=hot_sid,
                    seq=1,
                    item_type="user_message",
                    role="user",
                    text="Hot prompt",
                    status="completed",
                    payload_json="{}",
                    created_at=now - timedelta(minutes=3),
                    updated_at=now - timedelta(minutes=3),
                ),
                AgentTimeline(
                    space_id=space.space_id,
                    session_id=hot_sid,
                    seq=2,
                    item_type="assistant_message",
                    role="assistant",
                    text="Hot tail reply",
                    status="completed",
                    payload_json="{}",
                    created_at=now - timedelta(minutes=2),
                    updated_at=now - timedelta(minutes=2),
                ),
                AgentTimeline(
                    space_id=space.space_id,
                    session_id=summary_sid,
                    seq=1,
                    item_type="user_message",
                    role="user",
                    text="Initial prompt",
                    status="completed",
                    payload_json="{}",
                    created_at=now - timedelta(minutes=9),
                    updated_at=now - timedelta(minutes=9),
                ),
                AgentTimeline(
                    space_id=space.space_id,
                    session_id=codex_sid,
                    seq=1,
                    item_type="assistant_message",
                    role="assistant",
                    text=plan_text,
                    status="completed",
                    payload_json='{"source":"codex_app_server","reply_mode":"plan","native_turn_mode":"plan"}',
                    created_at=now - timedelta(minutes=4),
                    updated_at=now - timedelta(minutes=4),
                ),
                AgentTimeline(
                    space_id=space.space_id,
                    session_id=codex_sid,
                    seq=2,
                    item_type="tool_call",
                    role="system",
                    text="superseded tool call",
                    status="completed",
                    payload_json='{"source":"codex_app_server"}',
                    created_at=now - timedelta(minutes=3),
                    updated_at=now - timedelta(minutes=3),
                ),
            ]
        )
        db.add_all(
            [
                Job(
                    space_id=space.space_id,
                    job_id="job_ro_expired_file",
                    kind="file_read",
                    target_session_id=hot_sid,
                    worker_id=worker.worker_id,
                    backend="codex",
                    workspace_root="E:/RO/Proj_00",
                    namespace="default",
                    status="succeeded",
                    payload_json=json.dumps({"path": "secret.env", "text": "RAW_SECRET_PAYLOAD", "data_base64": "YWJj"}),
                    result_text=json.dumps({"path": "secret.env", "text": "RAW_SECRET_RESULT", "data_base64": "YWJj"}),
                    error_text="Sensitive internal path error /etc/shadow",
                    created_by=owner.id,
                    completed_at=now - timedelta(days=5),
                    created_at=now - timedelta(days=5),
                    updated_at=now - timedelta(days=5),
                ),
                Job(
                    space_id=space.space_id,
                    job_id="job_ro_stale_running",
                    kind="session_input",
                    target_session_id=hot_sid,
                    worker_id=stale_worker.worker_id,
                    backend="codex",
                    workspace_root="E:/RO/Proj_00",
                    namespace="default",
                    status="running",
                    payload_json=json.dumps({"prompt": "still running", "timeout_seconds": 60}),
                    created_by=owner.id,
                    claimed_at=now - timedelta(hours=2),
                    created_at=now - timedelta(hours=2),
                    updated_at=now - timedelta(hours=2),
                ),
                AgentPermission(
                    space_id=space.space_id,
                    permission_id="perm_ro_superseded_plan",
                    session_id=codex_sid,
                    worker_id=worker.worker_id,
                    backend="codex",
                    kind="plan_exit",
                    title="Plan ready",
                    description="Approve plan",
                    detail_json=dumps_json({"source": "codex_plan_exit", "plan_text": plan_text, "timeline_seq": 1}),
                    actions_json=dumps_json({"choices": CODEX_PLAN_EXIT_CHOICES}),
                    status="pending",
                    response_json="{}",
                    created_at=now - timedelta(minutes=4),
                ),
            ]
        )
        db.commit()

    # Startup reconciliation repairs summary_sid once before freezing DB read-only
    init_database(engine)
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
    engine.dispose()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_file}{suffix}")
        if sidecar.exists() and sidecar.stat().st_size == 0:
            sidecar.unlink()

    ro_engine = _open_strict_ro_engine(db_file)
    ROSession = sessionmaker(bind=ro_engine, autoflush=False, autocommit=False, expire_on_commit=False, future=True)

    attempted_writes: list[str] = []

    @event.listens_for(ro_engine, "before_cursor_execute")
    def _record_writes(_conn, _cursor, statement, _params, _ctx, _executemany):
        if _is_write_sql(statement):
            attempted_writes.append(statement)

    app = create_app(
        Settings(
            _env_file=None,
            database_url="sqlite+pysqlite:///:memory:",
            environment="development",
            expo_push_enabled=False,
            orchestration_v1_scheduler_enabled=False,
            external_mcp_enabled=False,
            rate_limit_enabled=False,
            cookie_secure=False,
        )
    )
    app.state.db_engine.dispose()

    @asynccontextmanager
    async def _noop_lifespan(_app):
        yield

    app.router.lifespan_context = _noop_lifespan

    def _override_get_db():
        db = ROSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db

    with ROSession() as db:
        max_sess = (
            db.query(AgentSession.updated_at, AgentSession.session_id)
            .filter(AgentSession.space_id == "spc_ro_1")
            .order_by(AgentSession.updated_at.desc(), AgentSession.session_id.desc())
            .first()
        )
        inbox_hw_cursor = quote(sync_router._encode_cursor(max_sess[0], max_sess[1]), safe="")
        hot_tail = (
            db.query(AgentTimeline)
            .filter(AgentTimeline.space_id == "spc_ro_1", AgentTimeline.session_id == hot_sid)
            .order_by(AgentTimeline.updated_at.desc(), AgentTimeline.seq.desc())
            .first()
        )
        hot_cursor = quote(sync_router._encode_timeline_cursor(hot_tail.updated_at, hot_tail.seq), safe="")
        sum_prompt = (
            db.query(AgentTimeline)
            .filter(AgentTimeline.space_id == "spc_ro_1", AgentTimeline.session_id == summary_sid, AgentTimeline.seq == 1)
            .one()
        )
        sum_base_cursor = quote(sync_router._encode_timeline_cursor(sum_prompt.updated_at, sum_prompt.seq), safe="")

    owner_headers = {"Cookie": f"agenthub_session={raw_owner_cookie}", "X-AgentHub-Space": "spc_ro_1"}
    member_headers = {"Cookie": f"agenthub_session={raw_member_cookie}", "X-AgentHub-Space": "spc_ro_1"}
    pat_headers = {"Authorization": f"Bearer {raw_pat}", "X-AgentHub-Space": "spc_ro_1"}

    routes = [
        ("/api/sessions", owner_headers),
        ("/api/sessions?limit=2", owner_headers),
        ("/api/jobs", owner_headers),
        ("/api/jobs/job_ro_expired_file", owner_headers),
        ("/api/workers", owner_headers),
        ("/api/workers", pat_headers),
        ("/api/sync/inbox?limit=200", owner_headers),
        (f"/api/sync/inbox?cursor={inbox_hw_cursor}&limit=200", owner_headers),
        (f"/api/sync/inbox?cursor={inbox_hw_cursor}&limit=200", member_headers),
        (f"/api/sync/session/{hot_sid}?limit=300", owner_headers),
        (f"/api/sync/session/{hot_sid}?cursor={hot_cursor}&after_seq=2&limit=200", owner_headers),
        (f"/api/sync/session/{summary_sid}?cursor={sum_base_cursor}&after_seq=0&limit=200", owner_headers),
        (f"/api/sessions/{codex_sid}/timeline?limit=100", owner_headers),
        ("/api/permissions?status=pending", owner_headers),
        (f"/api/permissions?session_id={codex_sid}", owner_headers),
    ]

    try:
        with TestClient(app, raise_server_exceptions=True) as ro_client:
            for path, hdrs in routes:
                resp = ro_client.get(path, headers=hdrs)
                assert resp.status_code == 200, f"{path} failed: {resp.text}"
                if path == "/api/jobs/job_ro_expired_file":
                    job_payload = resp.json()["job"]
                    assert job_payload["payload"] == {"path": "secret.env", "body_expired": True}
                    assert json.loads(job_payload["result_text"]) == {"path": "secret.env", "body_expired": True}
                    assert job_payload["error_text"] == "Workspace file operation failed"
                elif path == "/api/permissions?status=pending":
                    assert resp.json()["items"] == []
                elif path == f"/api/permissions?session_id={codex_sid}":
                    perm_items = resp.json()["items"]
                    assert len(perm_items) == 1
                    assert perm_items[0]["status"] == "expired"
                    assert perm_items[0]["response"]["reason"] == "timeline_no_longer_waiting"
    finally:
        ro_engine.dispose()

    assert attempted_writes == []


def test_contract1_write_side_summary_seq_pagination_suppression_tombstone_and_digest_parity(
    client: TestClient,
) -> None:
    bootstrap_owner(client)
    owner_login = login(client)
    headers = auth_headers(owner_login)
    worker = create_worker(client)
    worker_id = worker["worker"]["worker_id"]
    worker_headers = {"Authorization": f"Bearer {worker['worker_token']}"}
    space_id = worker["worker"]["space_id"]

    # 1. Empty timeline session discovered with assistant summary -> persisted seq == 1 immediately
    disc = client.post(
        "/api/internal/sessions/discovered",
        headers=worker_headers,
        json={
            "worker_id": worker_id,
            "sessions": [
                {
                    "session_id": "sess-c1-empty",
                    "backend": "codex",
                    "worker_id": worker_id,
                    "workspace_root": "E:/work/AgentHub",
                    "project_name": "AgentHub",
                    "namespace": "default",
                    "mode": "discovered",
                    "runtime_session_ref": "codex/sess-c1-empty",
                    "status": "ready",
                    "title": "Empty Timeline Summary",
                    "last_message": "First assistant summary on empty timeline",
                    "last_role": "assistant",
                    "metadata": {},
                },
                {
                    "session_id": "sess-c1-user-only",
                    "backend": "codex",
                    "worker_id": worker_id,
                    "workspace_root": "E:/work/AgentHub",
                    "project_name": "AgentHub",
                    "namespace": "default",
                    "mode": "discovered",
                    "runtime_session_ref": "codex/sess-c1-user-only",
                    "status": "running",
                    "title": "User Role Suppressed",
                    "last_message": "User prompt must not materialize as assistant",
                    "last_role": "user",
                    "metadata": {},
                },
            ],
        },
    )
    assert disc.status_code == 200, disc.text

    with client.app.state.SessionLocal() as db:
        empty_rows = (
            db.query(AgentTimeline)
            .filter(AgentTimeline.space_id == space_id, AgentTimeline.session_id == "sess-c1-empty")
            .all()
        )
        assert len(empty_rows) == 1
        assert empty_rows[0].seq == 1
        assert empty_rows[0].role == "assistant"

        user_rows = (
            db.query(AgentTimeline)
            .filter(AgentTimeline.space_id == space_id, AgentTimeline.session_id == "sess-c1-user-only")
            .all()
        )
        assert user_rows == []

    # Digest parity between /api/sync/status and /api/sync/session/{id}
    sync_sess = client.get("/api/sync/session/sess-c1-empty", headers=headers)
    assert sync_sess.status_code == 200
    status_resp = client.get("/api/sync/status?selected_session_id=sess-c1-empty", headers=headers)
    assert status_resp.status_code == 200
    assert status_resp.json()["selected_timeline_digest"] == sync_sess.json()["timeline_digest"]

    # 2. 1..30 timeline + write-side summary update -> seq == 31, limit=5 never skips 25..30, limit=1 drains all 31
    pub = client.post(
        "/api/internal/sessions/sess-c1-user-only/timeline",
        headers=worker_headers,
        json={
            "worker_id": worker_id,
            "items": [
                {
                    "seq": seq,
                    "item_type": "user_message" if seq % 2 == 1 else "assistant_message",
                    "role": "user" if seq % 2 == 1 else "assistant",
                    "text": f"turn-{seq}",
                }
                for seq in range(1, 31)
            ],
        },
    )
    assert pub.status_code == 200, pub.text

    upd = client.post(
        "/api/internal/sessions/discovered",
        headers=worker_headers,
        json={
            "worker_id": worker_id,
            "sessions": [
                {
                    "session_id": "sess-c1-user-only",
                    "backend": "codex",
                    "worker_id": worker_id,
                    "workspace_root": "E:/work/AgentHub",
                    "project_name": "AgentHub",
                    "namespace": "default",
                    "mode": "discovered",
                    "runtime_session_ref": "codex/sess-c1-user-only",
                    "status": "ready",
                    "title": "Now Answered",
                    "last_message": "Final summary at seq 31",
                    "last_role": "assistant",
                    "last_activity_at": datetime.utcnow().isoformat(),
                    "metadata": {},
                }
            ],
        },
    )
    assert upd.status_code == 200, upd.text

    p1 = client.get("/api/sync/session/sess-c1-user-only?after_seq=20&limit=5", headers=headers).json()
    p2 = client.get("/api/sync/session/sess-c1-user-only?after_seq=25&limit=5", headers=headers).json()
    p3 = client.get("/api/sync/session/sess-c1-user-only?after_seq=30&limit=5", headers=headers).json()
    assert [it["seq"] for it in p1["items"]] == [21, 22, 23, 24, 25]
    assert [it["seq"] for it in p2["items"]] == [26, 27, 28, 29, 30]
    assert [it["seq"] for it in p3["items"]] == [31]
    assert p3["items"][0]["text"] == "Final summary at seq 31"
    assert p3["has_more"] is False

    # Drain from after_seq=28 with limit=1 until exhaustion
    drained: list[int] = []
    cur_seq = 28
    for _ in range(10):
        step = client.get(
            "/api/sync/session/sess-c1-user-only",
            params={"after_seq": cur_seq, "limit": 1},
            headers=headers,
        ).json()
        drained.extend(it["seq"] for it in step["items"])
        cur_seq = step["next_after_seq"]
        if not step["has_more"]:
            break
    assert drained == [29, 30, 31]

    # 3. Privacy tombstone blocks summary materialization
    with client.app.state.SessionLocal() as db:
        db.add(
            SessionPrivacyTombstone(
                space_id=space_id,
                session_id="sess-c1-tombstoned",
                worker_id=worker_id,
                deleted_by=owner_login["user"]["id"],
                deleted_at=utcnow(),
                mutation_id="mut-c1-tomb-1",
            )
        )
        ghost = AgentSession(
            space_id=space_id,
            session_id="sess-c1-tombstoned",
            worker_id=worker_id,
            backend="codex",
            workspace_root="E:/work/AgentHub",
            project_name="AgentHub",
            namespace="default",
            mode="discovered",
            runtime_session_ref="sess-c1-tombstoned",
            status="ready",
            last_message="Should never materialize",
            last_role="assistant",
        )
        db.flush()
        with pytest.raises(HTTPException) as exc_info:
            ensure_session_summary_timeline_row(db, ghost)
        assert exc_info.value.status_code == 410
        db.rollback()


def test_contract2_inbox_has_more_across_archived_pages_and_optional_sessions_pagination(
    client: TestClient,
) -> None:
    bootstrap_owner(client)
    owner_login = login(client)
    headers = auth_headers(owner_login)
    worker = create_worker(client)
    worker_id = worker["worker"]["worker_id"]
    space_id = worker["worker"]["space_id"]

    base_ts = datetime(2026, 12, 6, 1, 0, 0)
    with client.app.state.SessionLocal() as db:
        # First 2 sessions chronologically are archived; next 3 are active!
        for idx in range(5):
            ts = base_ts + timedelta(minutes=idx + 1)
            db.add(
                AgentSession(
                    space_id=space_id,
                    session_id=f"sess-c2-{idx:02d}",
                    worker_id=worker_id,
                    backend="codex",
                    workspace_root="E:/work",
                    project_name="Work",
                    namespace="default",
                    mode="direct_reply",
                    runtime_session_ref=f"codex/sess-c2-{idx:02d}",
                    status="ready",
                    title=f"Session {idx}",
                    last_activity_at=ts,
                    updated_at=ts,
                    created_at=ts,
                    archived_at=ts if idx < 2 else None,
                )
            )
        db.commit()

    # Page 1 (limit=2, archived=false): both raw rows are archived -> items == [], cursor advances, has_more == True!
    r1 = client.get("/api/sync/inbox?archived=false&limit=2", headers=headers)
    assert r1.status_code == 200, r1.text
    assert r1.headers.get("cache-control") == "no-store"
    b1 = r1.json()
    assert b1["items"] == []
    assert b1["cursor"] != ""
    assert b1["has_more"] is True
    assert set(b1["authorized_session_ids"]) == {f"sess-c2-{i:02d}" for i in range(5)}

    # Page 2 (cursor=b1.cursor, limit=2): returns sess-c2-02, sess-c2-03 with has_more == True
    r2 = client.get("/api/sync/inbox", params={"archived": "false", "limit": 2, "cursor": b1["cursor"]}, headers=headers)
    b2 = r2.json()
    assert [it["session_id"] for it in b2["items"]] == ["sess-c2-02", "sess-c2-03"]
    assert b2["has_more"] is True
    assert b2["cursor"] != b1["cursor"]

    # Page 3: returns sess-c2-04 with has_more == False
    r3 = client.get("/api/sync/inbox", params={"archived": "false", "limit": 2, "cursor": b2["cursor"]}, headers=headers)
    b3 = r3.json()
    assert [it["session_id"] for it in b3["items"]] == ["sess-c2-04"]
    assert b3["has_more"] is False

    # Optional GET /api/sessions pagination vs unpaged default parity
    unpaged = client.get("/api/sessions", headers=headers).json()
    assert "next_cursor" not in unpaged
    unpaged_ids = [it["session_id"] for it in unpaged["items"]]
    assert unpaged_ids == ["sess-c2-04", "sess-c2-03", "sess-c2-02"]

    paged_ids: list[str] = []
    next_cur: str | None = None
    while True:
        params: dict[str, object] = {"limit": 2}
        if next_cur:
            params["cursor"] = next_cur
        resp = client.get("/api/sessions", params=params, headers=headers)
        assert resp.status_code == 200, resp.text
        page = resp.json()
        paged_ids.extend(it["session_id"] for it in page["items"])
        if not page["has_more"]:
            assert page["next_cursor"] is None
            break
        next_cur = page["next_cursor"]
        assert next_cur
    assert paged_ids == unpaged_ids


def test_contract3_token_usage_recorder_coalescing_concurrency_readonly_and_revocation(
    client: TestClient,
) -> None:
    bootstrap_owner(client)
    owner_login = login(client)
    headers = auth_headers(owner_login)

    tok_resp = client.post(
        "/api/tokens",
        headers=headers,
        json={"name": "perf-pat", "scopes": []},
    )
    assert tok_resp.status_code == 200, tok_resp.text
    raw_pat = tok_resp.json()["token"]
    token_id = tok_resp.json()["token_id"]
    pat_headers = {"Authorization": f"Bearer {raw_pat}", "X-AgentHub-Space": owner_login["space"]["space_id"]}

    # Verify 0 DML on request connection during PAT-authenticated GET
    req_dml: list[str] = []

    def _capture_req_dml(_conn, _cursor, statement, _params, _ctx, _executemany):
        if _is_write_sql(statement):
            req_dml.append(statement)

    event.listen(client.app.state.db_engine, "before_cursor_execute", _capture_req_dml)
    try:
        res = client.get("/api/workers", headers=pat_headers)
        assert res.status_code == 200, res.text
    finally:
        event.remove(client.app.state.db_engine, "before_cursor_execute", _capture_req_dml)
    assert req_dml == []

    flush_token_usage(client.app)
    with client.app.state.SessionLocal() as db:
        tok_row = db.get(AccessToken, token_id)
        assert tok_row is not None
        assert tok_row.last_used_at is not None

    # Deterministic 300s coalescing window + monotonicity + thread safety + revoked guard
    recorder = TokenUsageRecorder(
        client.app.state.SessionLocal,
        window_seconds=300.0,
        coalesce_delay_seconds=0.0,
    )
    t0 = datetime(2027, 1, 1, 12, 0, 0)
    recorder.record(token_id, seen_at=t0)
    assert recorder.flush_due(now=t0) == 1
    assert recorder.flush_attempts == 1

    # Two hits within 300s coalesce in memory without due flush
    recorder.record(token_id, seen_at=t0 + timedelta(seconds=50))
    recorder.record(token_id, seen_at=t0 + timedelta(seconds=120))
    assert recorder.flush_due(now=t0 + timedelta(seconds=200)) == 0
    assert recorder.flush_attempts == 1

    # After 300s window expires, coalesced newer timestamp flushes once
    assert recorder.flush_due(now=t0 + timedelta(seconds=300)) == 1
    assert recorder.flush_attempts == 2
    with client.app.state.SessionLocal() as db:
        assert db.get(AccessToken, token_id).last_used_at == t0 + timedelta(seconds=120)

    # Older timestamp is ignored monotonically
    recorder.record(token_id, seen_at=t0 + timedelta(seconds=60))
    assert recorder.flush(force=True) == 0

    # Concurrent multi-threaded record() calls
    def _worker_hit(i: int) -> None:
        recorder.record(token_id, seen_at=t0 + timedelta(seconds=400 + i))

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_worker_hit, range(160)))
    assert recorder.flush(force=True) == 1
    with client.app.state.SessionLocal() as db:
        assert db.get(AccessToken, token_id).last_used_at == t0 + timedelta(seconds=559)

    # OperationalError resilience on read-only/locked writer session
    def _failing_session_factory():
        raise OperationalError("UPDATE access_tokens ...", {}, sqlite3.OperationalError("attempt to write a readonly database"))

    ro_recorder = TokenUsageRecorder(_failing_session_factory, window_seconds=300.0, coalesce_delay_seconds=0.0)
    ro_recorder.record(token_id, seen_at=t0 + timedelta(seconds=700))
    assert ro_recorder.flush(force=True) == 0
    assert ro_recorder.flush_errors == 1
    assert ro_recorder.pending_count == 1

    # Revoked token is never updated
    with client.app.state.SessionLocal() as db:
        tok = db.get(AccessToken, token_id)
        tok.revoked_at = t0 + timedelta(seconds=600)
        db.commit()
    recorder.record(token_id, seen_at=t0 + timedelta(seconds=900))
    assert recorder.flush(force=True) == 0
    with client.app.state.SessionLocal() as db:
        assert db.get(AccessToken, token_id).last_used_at == t0 + timedelta(seconds=559)


def test_contract4_immediate_file_redaction_retention_index_all_space_recovery_and_path_trie(
    client: TestClient,
) -> None:
    bootstrap_owner(client)
    owner_login = login(client)
    headers = auth_headers(owner_login)
    worker = create_worker(client, "wrk-c4-space1")
    space1_id = owner_login["space"]["space_id"]
    owner_id = owner_login["user"]["id"]

    now = utcnow()
    with client.app.state.SessionLocal() as db:
        db.add(
            AgentSession(
                space_id=space1_id,
                session_id="sess-c4-1",
                worker_id="wrk-c4-space1",
                backend="codex",
                workspace_root="E:/work",
                project_name="work",
                namespace="default",
                mode="direct_reply",
                runtime_session_ref="sess-c4-1",
                status="ready",
            )
        )
        # Expired file job with dict result + expired file job with unstructured string result + non-file job
        db.add_all(
            [
                Job(
                    space_id=space1_id,
                    job_id="job-c4-expired-dict",
                    kind="file_read",
                    target_session_id="sess-c4-1",
                    worker_id="wrk-c4-space1",
                    backend="codex",
                    workspace_root="E:/work",
                    status="succeeded",
                    payload_json=json.dumps({"path": "a.txt", "text": "SECRET_BODY", "data_base64": "U0VDUkVU"}),
                    result_text=json.dumps({"path": "a.txt", "content": "SECRET_CONTENT"}),
                    error_text="raw error details",
                    created_by=owner_id,
                    completed_at=now - timedelta(days=3),
                    created_at=now - timedelta(days=3),
                    updated_at=now - timedelta(days=3),
                ),
                Job(
                    space_id=space1_id,
                    job_id="job-c4-expired-raw",
                    kind="file_write",
                    target_session_id="sess-c4-1",
                    worker_id="wrk-c4-space1",
                    backend="codex",
                    workspace_root="E:/work",
                    status="failed",
                    payload_json=json.dumps({"path": "b.txt", "content": "RAW_WRITE_SECRET"}),
                    result_text="unstructured raw file body output",
                    error_text="Permission denied: C:/Users/secret/b.txt",
                    created_by=owner_id,
                    completed_at=now - timedelta(days=3),
                    created_at=now - timedelta(days=3),
                    updated_at=now - timedelta(days=3),
                ),
                Job(
                    space_id=space1_id,
                    job_id="job-c4-nonfile",
                    kind="session_input",
                    target_session_id="sess-c4-1",
                    worker_id="wrk-c4-space1",
                    backend="codex",
                    workspace_root="E:/work",
                    status="succeeded",
                    payload_json=json.dumps({"prompt": "hi"}),
                    result_text="Full non-file assistant output preserved",
                    error_text=None,
                    created_by=owner_id,
                    completed_at=now - timedelta(days=3),
                    created_at=now - timedelta(days=3),
                    updated_at=now - timedelta(days=3),
                ),
            ]
        )
        # Second space with permanently offline worker & stale running job (never polled via GET!)
        space2 = Space(space_id="spc_c4_2", name="Second Space", slug="second-space", created_at=now)
        db.add(space2)
        db.flush()
        w2 = Worker(
            space_id=space2.space_id,
            worker_id="wrk-c4-space2-dead",
            machine_name="DeadNode",
            os="linux",
            status="online",
            token_hash=hash_token("ahw_dead"),
            reachable_backends_json='["codex"]',
            workspace_roots_json='["/srv/proj_1"]',
            capabilities_json="{}",
            last_heartbeat_at=now - timedelta(minutes=10),
        )
        db.add(w2)
        db.add(
            AgentSession(
                space_id=space2.space_id,
                session_id="sess-c4-space2",
                worker_id=w2.worker_id,
                backend="codex",
                workspace_root="/srv/proj_1",
                project_name="proj_1",
                namespace="default",
                mode="direct_reply",
                runtime_session_ref="sess-c4-space2",
                status="running",
            )
        )
        db.add(
            Job(
                space_id=space2.space_id,
                job_id="job-c4-space2-stale",
                kind="session_input",
                target_session_id="sess-c4-space2",
                worker_id=w2.worker_id,
                backend="codex",
                workspace_root="/srv/proj_1",
                status="running",
                payload_json=json.dumps({"prompt": "stuck", "timeout_seconds": 60}),
                claimed_at=now - timedelta(hours=2),
                created_at=now - timedelta(hours=2),
                updated_at=now - timedelta(hours=2),
            )
        )
        db.commit()

    # Before maintenance: creator still gets immediate 3-field redaction on GET /jobs/{id} & /sync/session/{id}!
    d_dict = client.get("/api/jobs/job-c4-expired-dict", headers=headers).json()["job"]
    assert d_dict["payload"] == {"path": "a.txt", "body_expired": True}
    assert json.loads(d_dict["result_text"]) == {"path": "a.txt", "body_expired": True}
    assert d_dict["error_text"] == "Workspace file operation failed"

    d_raw = client.get("/api/jobs/job-c4-expired-raw", headers=headers).json()["job"]
    assert d_raw["payload"] == {"path": "b.txt", "body_expired": True}
    assert d_raw["result_text"] is None
    assert d_raw["error_text"] == "Workspace file operation failed"

    sync_jobs = {
        j["job_id"]: j
        for j in client.get("/api/sync/session/sess-c4-1", headers=headers).json()["jobs"]
    }
    assert sync_jobs["job-c4-nonfile"]["result_text"] == "Full non-file assistant output preserved"
    assert sync_jobs["job-c4-expired-raw"]["result_text"] is None
    assert sync_jobs["job-c4-expired-raw"]["error_text"] == "Workspace file operation failed"

    # Verify EXPLAIN QUERY PLAN hits ix_jobs_file_body_retention
    with client.app.state.SessionLocal() as db:
        plan_rows = db.execute(
            text(
                "EXPLAIN QUERY PLAN "
                "SELECT id FROM jobs "
                "WHERE kind IN ('file_read', 'file_write') "
                "AND body_pruned_at IS NULL "
                "AND completed_at < '2026-12-05 00:00:00'"
            )
        ).all()
        plan_detail = " ".join(str(r) for r in plan_rows)
        assert "ix_jobs_file_body_retention" in plan_detail

    # Run unified maintenance once -> recovers space2 worker & job AND stamps body_pruned_at
    run_control_plane_maintenance_once(client.app, now=now)

    with client.app.state.SessionLocal() as db:
        w2_after = db.query(Worker).filter(Worker.worker_id == "wrk-c4-space2-dead").one()
        j2_after = db.query(Job).filter(Job.job_id == "job-c4-space2-stale").one()
        assert w2_after.status == "offline"
        assert j2_after.status == "failed"

        j_dict_db = db.query(Job).filter(Job.job_id == "job-c4-expired-dict").one()
        assert j_dict_db.body_pruned_at is not None

        # Second prune pass scans 0 rows and mutates 0 rows
        raw_conn = db.connection().connection
        before_changes = raw_conn.total_changes
        second_pruned = prune_expired_file_job_bodies(db, ttl_seconds=86400, now=now)
        assert second_pruned == 0
        assert raw_conn.total_changes - before_changes == 0

        # Verify _ListingAccessSnapshot path prefix/binding trie invariants
        mem_user = User(
            id="usr_c4_trie",
            email="trie@example.com",
            password_hash="x",
            role="operator",
            is_active=True,
        )
        db.add(mem_user)
        db.flush()
        sm = SpaceMembership(space_id=space1_id, user_id=mem_user.id, role="viewer")
        db.add(sm)
        w_win = Worker(
            space_id=space1_id,
            worker_id="wrk-trie-win",
            machine_name="WinTrie",
            os="windows",
            status="online",
            token_hash="h1",
            reachable_backends_json='["codex"]',
            workspace_roots_json='["E:/Work/proj_1", "E:/Work/bound_inactive"]',
            capabilities_json="{}",
        )
        w_posix = Worker(
            space_id=space1_id,
            worker_id="wrk-trie-posix",
            machine_name="PosixTrie",
            os="linux",
            status="online",
            token_hash="h2",
            reachable_backends_json='["codex"]',
            workspace_roots_json='["/srv/Proj_1"]',
            capabilities_json="{}",
        )
        proj = WorkProject(
            project_id="prj_trie_1",
            space_id=space1_id,
            name="TrieProj",
            description_markdown="",
            version=1,
            graph_version=1,
            created_by=owner_id,
        )
        db.add_all([w_win, w_posix, proj])
        db.flush()
        db.add(
            RepositoryRef(
                repository_ref_id="rrf_trie_1",
                space_id=space1_id,
                project_id="prj_trie_1",
                vcs_kind="git",
                remote_fingerprint="d" * 64,
                base_commit="e" * 40,
                version=1,
                created_by_actor_class="user",
                created_by_actor_id=owner_id,
            )
        )
        db.flush()
        db.add_all(
            [
                WorkerGrant(
                    worker_grant_id="wgr_trie_win",
                    space_id=space1_id,
                    worker_id="wrk-trie-win",
                    user_id=mem_user.id,
                    capabilities_json='["worker.read", "session.read"]',
                    state="active",
                    version=1,
                    created_by=owner_id,
                ),
                WorkerGrant(
                    worker_grant_id="wgr_trie_posix",
                    space_id=space1_id,
                    worker_id="wrk-trie-posix",
                    user_id=mem_user.id,
                    capabilities_json='["worker.read", "session.read"]',
                    state="active",
                    version=1,
                    created_by=owner_id,
                ),
                # Inactive binding on bound_inactive should NOT require project grant; active binding on proj_1/private_bound requires project grant
                WorkspaceBinding(
                    workspace_binding_id="wb_inactive",
                    space_id=space1_id,
                    project_id="prj_trie_1",
                    repository_ref_id="rrf_trie_1",
                    worker_id="wrk-trie-win",
                    workspace_root="E:/Work/bound_inactive",
                    workspace_root_key="f" * 64,
                    remote_fingerprint="d" * 64,
                    observed_base_commit="e" * 40,
                    state="disabled",
                    version=1,
                    created_by_actor_class="user",
                    created_by_actor_id=owner_id,
                ),
                WorkspaceBinding(
                    workspace_binding_id="wb_active_ungranted",
                    space_id=space1_id,
                    project_id="prj_trie_1",
                    repository_ref_id="rrf_trie_1",
                    worker_id="wrk-trie-win",
                    workspace_root="E:/Work/proj_1/private_bound",
                    workspace_root_key="1" * 64,
                    remote_fingerprint="d" * 64,
                    observed_base_commit="e" * 40,
                    state="active",
                    version=1,
                    created_by_actor_class="user",
                    created_by_actor_id=owner_id,
                ),
            ]
        )
        db.commit()

        actor = Actor(
            "user",
            mem_user.id,
            "cookie",
            user=mem_user,
            space_id=space1_id,
            space_role="viewer",
            space_membership=sm,
        )
        snap = _ListingAccessSnapshot(db, actor)
        # /proj_1 must NEVER match /proj_10
        assert snap.worker_allowed("wrk-trie-win", "session.read", "e:\\work\\PROJ_1\\sub") is True
        assert snap.worker_allowed("wrk-trie-win", "session.read", "E:/Work/proj_10") is False
        # '..' traversal rejected
        assert snap.worker_allowed("wrk-trie-win", "session.read", "E:/Work/proj_1/../proj_10") is False
        # Active AND disabled bindings without project grant both protect bound roots (inactive binding root protection)
        assert snap.worker_allowed("wrk-trie-win", "session.read", "E:/Work/proj_1/private_bound/sub") is False
        assert snap.worker_allowed("wrk-trie-win", "session.read", "E:/Work/bound_inactive/sub") is False
        # POSIX case sensitivity preserved
        assert snap.worker_allowed("wrk-trie-posix", "session.read", "/srv/Proj_1/app") is True
        assert snap.worker_allowed("wrk-trie-posix", "session.read", "/srv/proj_1/app") is False


def test_contract5_telemetry_sampling_chronological_lag_retention_and_second_boot_zero_changes(
    tmp_path: Path,
    client: TestClient,
) -> None:
    clear_telemetry_sample_cache()
    bootstrap_owner(client)
    owner_login = login(client)
    headers = auth_headers(owner_login)
    worker = create_worker(client, "wrk-c5-sample")
    worker_headers = {"Authorization": f"Bearer {worker['worker_token']}"}
    space_id = owner_login["space"]["space_id"]

    # 1. Direct heartbeat sampling: 1st emits, 2nd unchanged suppressed, status transition emits immediately!
    hb1 = client.post(
        "/api/workers/wrk-c5-sample/heartbeat",
        headers=worker_headers,
        json={"status": "online", "active_job_ids": []},
    )
    hb2 = client.post(
        "/api/workers/wrk-c5-sample/heartbeat",
        headers=worker_headers,
        json={"status": "online", "active_job_ids": []},
    )
    # Even after simulated restart (clearing in-memory cache), DB seed suppresses repeat within 3600s!
    clear_telemetry_sample_cache()
    hb3 = client.post(
        "/api/workers/wrk-c5-sample/heartbeat",
        headers=worker_headers,
        json={"status": "online", "active_job_ids": []},
    )
    hb4_transition = client.post(
        "/api/workers/wrk-c5-sample/heartbeat",
        headers=worker_headers,
        json={"status": "degraded", "active_job_ids": []},
    )
    # Public relay heartbeat: repeat unchanged suppressed, transport_state transition emits immediately!
    hb5_relay_same = client.post(
        "/api/worker/heartbeat",
        headers=worker_headers,
        json={"status": "degraded", "transport_state": "polling", "active_job_ids": []},
    )
    hb6_relay_transport = client.post(
        "/api/worker/heartbeat",
        headers=worker_headers,
        json={"status": "degraded", "transport_state": "relay_connected", "active_job_ids": []},
    )
    hb7_relay_repeat = client.post(
        "/api/worker/heartbeat",
        headers=worker_headers,
        json={"status": "degraded", "transport_state": "relay_connected", "active_job_ids": []},
    )
    assert (
        hb1.status_code
        == hb2.status_code
        == hb3.status_code
        == hb4_transition.status_code
        == hb5_relay_same.status_code
        == hb6_relay_transport.status_code
        == hb7_relay_repeat.status_code
        == 200
    )

    with client.app.state.SessionLocal() as db:
        hb_events = (
            db.query(Event)
            .filter(Event.space_id == space_id, Event.source_id == "wrk-c5-sample", Event.event_type == "worker.heartbeat")
            .order_by(Event.created_at.asc(), Event.id.asc())
            .all()
        )
        assert len(hb_events) == 3
        assert json.loads(hb_events[0].payload_json)["status"] == "online"
        assert json.loads(hb_events[1].payload_json)["status"] == "degraded"
        assert json.loads(hb_events[2].payload_json) == {
            "status": "degraded",
            "transport_state": "relay_connected",
            "relay": True,
        }

    # 2. Discovery sampling: 1st with new session emits (changed_count=1), repeat unchanged suppressed!
    sess_payload = {
        "session_id": "sess-c5-disc",
        "backend": "codex",
        "worker_id": "wrk-c5-sample",
        "workspace_root": "E:/work",
        "project_name": "work",
        "namespace": "default",
        "mode": "discovered",
        "runtime_session_ref": "codex/sess-c5-disc",
        "status": "ready",
        "title": "Discovered",
        "last_message": "hello",
        "last_role": "assistant",
        "last_activity_at": "2026-12-06T03:00:00Z",
        "metadata": {},
    }
    d1 = client.post(
        "/api/internal/sessions/discovered",
        headers=worker_headers,
        json={"worker_id": "wrk-c5-sample", "sessions": [sess_payload]},
    )
    d2 = client.post(
        "/api/internal/sessions/discovered",
        headers=worker_headers,
        json={"worker_id": "wrk-c5-sample", "sessions": [sess_payload]},
    )
    assert d1.status_code == d2.status_code == 200
    with client.app.state.SessionLocal() as db:
        disc_events = (
            db.query(Event)
            .filter(Event.space_id == space_id, Event.source_id == "wrk-c5-sample", Event.event_type == "session.discovery")
            .all()
        )
        assert len(disc_events) == 1
        assert json.loads(disc_events[0].payload_json)["changed_count"] == 1

    # 3. Chronological LAG retention with adversarial lexical IDs + SHA-256 protected digest verification
    ret_db_path = tmp_path / "event_retention_adversarial.sqlite3"
    ret_engine = create_db_engine(f"sqlite+pysqlite:///{ret_db_path.as_posix()}")
    init_database(ret_engine)
    RetSession = create_session_local(ret_engine)

    ref_now = datetime(2026, 12, 6, 12, 0, 0)
    with RetSession() as db:
        db.add(Space(space_id="spc_ret", name="Ret", slug="ret", created_at=ref_now - timedelta(days=30)))
        db.flush()
        events_to_seed: list[Event] = [
            # Non-telemetry audit events (>30d old) — MUST be 100% preserved
            Event(
                id="evt_audit_01",
                event_id="evt_audit_01",
                space_id="spc_ret",
                actor_type="system",
                actor_id="recovery",
                source_type="worker",
                source_id="w1",
                event_type="worker.offline_heartbeat_expired",
                payload_json='{"status":"offline"}',
                created_at=ref_now - timedelta(days=25),
            ),
            Event(
                id="evt_audit_02",
                event_id="evt_audit_02",
                space_id="spc_ret",
                actor_type="user",
                actor_id="u1",
                source_type="auth",
                source_id="u1",
                event_type="auth.login",
                payload_json="{}",
                created_at=ref_now - timedelta(days=20),
            ),
            # Adversarial IDs: chronological t=-20d has id 'evt_zzz_first' (online),
            # t=-19d repeat has id 'evt_aaa_repeat' (online),
            # t=-18d transition has id 'evt_mmm_degraded' (degraded),
            # t=-17d repeat has id 'evt_bbb_repeat_deg' (degraded),
            # t=-16d transport transition has id 'evt_ccc_relay' (degraded + relay_connected),
            # t=-2d recent repeat (<7d) has id 'evt_ddd_recent' (degraded + relay_connected).
            Event(
                id="evt_zzz_first",
                event_id="evt_zzz_first",
                space_id="spc_ret",
                actor_type="worker",
                actor_id="w1",
                source_type="worker",
                source_id="w1",
                event_type="worker.heartbeat",
                payload_json='{"status":"online","transport_state":"direct"}',
                created_at=ref_now - timedelta(days=20),
            ),
            Event(
                id="evt_aaa_repeat",
                event_id="evt_aaa_repeat",
                space_id="spc_ret",
                actor_type="worker",
                actor_id="w1",
                source_type="worker",
                source_id="w1",
                event_type="worker.heartbeat",
                payload_json='{"status":"online","transport_state":"direct"}',
                created_at=ref_now - timedelta(days=19),
            ),
            Event(
                id="evt_mmm_degraded",
                event_id="evt_mmm_degraded",
                space_id="spc_ret",
                actor_type="worker",
                actor_id="w1",
                source_type="worker",
                source_id="w1",
                event_type="worker.heartbeat",
                payload_json='{"status":"degraded","transport_state":"direct"}',
                created_at=ref_now - timedelta(days=18),
            ),
            Event(
                id="evt_bbb_repeat_deg",
                event_id="evt_bbb_repeat_deg",
                space_id="spc_ret",
                actor_type="worker",
                actor_id="w1",
                source_type="worker",
                source_id="w1",
                event_type="worker.heartbeat",
                payload_json='{"status":"degraded","transport_state":"direct"}',
                created_at=ref_now - timedelta(days=17),
            ),
            Event(
                id="evt_ccc_relay",
                event_id="evt_ccc_relay",
                space_id="spc_ret",
                actor_type="worker",
                actor_id="w1",
                source_type="worker",
                source_id="w1",
                event_type="worker.heartbeat",
                payload_json='{"status":"degraded","transport_state":"relay_connected"}',
                created_at=ref_now - timedelta(days=16),
            ),
            Event(
                id="evt_ddd_recent",
                event_id="evt_ddd_recent",
                space_id="spc_ret",
                actor_type="worker",
                actor_id="w1",
                source_type="worker",
                source_id="w1",
                event_type="worker.heartbeat",
                payload_json='{"status":"degraded","transport_state":"relay_connected"}',
                created_at=ref_now - timedelta(days=2),
            ),
        ]
        # Add 15 extra >7d repeat heartbeats + daily discovery rows across 2 historical days + <7d discoveries
        for k in range(15):
            events_to_seed.append(
                Event(
                    id=f"evt_rep_{k:02d}",
                    event_id=f"evt_rep_{k:02d}",
                    space_id="spc_ret",
                    actor_type="worker",
                    actor_id="w1",
                    source_type="worker",
                    source_id="w1",
                    event_type="worker.heartbeat",
                    payload_json='{"status":"degraded","transport_state":"relay_connected"}',
                    created_at=ref_now - timedelta(days=15) + timedelta(minutes=k + 1),
                )
            )
        for day_offset in (12, 10):
            day_start = datetime(2026, 12, 6, 0, 0, 0) - timedelta(days=day_offset)
            for m in range(4):
                events_to_seed.append(
                    Event(
                        id=f"evt_disc_d{day_offset}_{m}",
                        event_id=f"evt_disc_d{day_offset}_{m}",
                        space_id="spc_ret",
                        actor_type="worker",
                        actor_id="w1",
                        source_type="worker",
                        source_id="w1",
                        event_type="session.discovery",
                        payload_json='{"count":5}',
                        created_at=day_start + timedelta(hours=m + 1),
                    )
                )
        events_to_seed.append(
            Event(
                id="evt_disc_recent",
                event_id="evt_disc_recent",
                space_id="spc_ret",
                actor_type="worker",
                actor_id="w1",
                source_type="worker",
                source_id="w1",
                event_type="session.discovery",
                payload_json='{"count":5}',
                created_at=ref_now - timedelta(days=1),
            )
        )
        db.add_all(events_to_seed)
        db.commit()

        before_digests = compute_protected_event_digests(db)
        assert before_digests["non_telemetry_count"] == 2
        assert before_digests["heartbeat_transitions_count"] == 3

        # Drain in tiny batches (batch_limit=4) to exercise multi-batch stability
        while True:
            removed = prune_expired_telemetry_events(db, retention_days=7, batch_limit=4, now=ref_now)
            db.commit()
            if removed == 0:
                break

        after_digests = compute_protected_event_digests(db)
        assert after_digests == before_digests

        remaining_hb_ids = {
            r[0]
            for r in db.query(Event.event_id).filter(Event.event_type == "worker.heartbeat").all()
        }
        assert remaining_hb_ids == {
            "evt_zzz_first",
            "evt_mmm_degraded",
            "evt_ccc_relay",
            "evt_ddd_recent",
        }
        remaining_disc_ids = {
            r[0]
            for r in db.query(Event.event_id).filter(Event.event_type == "session.discovery").all()
        }
        assert remaining_disc_ids == {
            "evt_disc_d12_0",
            "evt_disc_d10_0",
            "evt_disc_recent",
        }

    # 4. Verify index invariants & second_boot_total_changes == 0 after first full boot
    init_database(ret_engine)
    with ret_engine.connect() as conn:
        event_indexes = {
            str(r[1]) for r in conn.execute(text("PRAGMA index_list('events')")).all()
        }
        assert "ix_events_event_id" in event_indexes
        assert "ix_events_space_created_at" in event_indexes
        assert "ix_events_space_id" not in event_indexes
    ret_engine.dispose()

    second_engine = create_db_engine(f"sqlite+pysqlite:///{ret_db_path.as_posix()}")
    total_changes_delta = 0
    baselines: dict[int, int] = {}

    @event.listens_for(second_engine, "checkout")
    def _on_checkout(dbapi_conn, _rec, _proxy):
        baselines[id(dbapi_conn)] = dbapi_conn.total_changes

    @event.listens_for(second_engine, "checkin")
    def _on_checkin(dbapi_conn, _rec):
        nonlocal total_changes_delta
        if dbapi_conn is not None:
            start = baselines.pop(id(dbapi_conn), dbapi_conn.total_changes)
            total_changes_delta += dbapi_conn.total_changes - start

    try:
        init_database(second_engine)
    finally:
        second_engine.dispose()
    assert total_changes_delta == 0

    # 5. Legacy SQLite notification_records table-level UNIQUE autoindex drops duplicate named index
    legacy_notif_path = tmp_path / "legacy_notif_dup_idx.sqlite3"
    legacy_engine = create_db_engine(f"sqlite+pysqlite:///{legacy_notif_path.as_posix()}")
    with legacy_engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE notification_records ("
                "id VARCHAR(64) PRIMARY KEY, "
                "record_id VARCHAR(64) UNIQUE, "
                "space_id VARCHAR(64), "
                "recipient_user_id VARCHAR(64) NOT NULL, "
                "source_type VARCHAR(32) NOT NULL, "
                "source_id VARCHAR(180) NOT NULL, "
                "session_id VARCHAR(180), "
                "transition_key VARCHAR(240) NOT NULL, "
                "category VARCHAR(48) NOT NULL, "
                "priority VARCHAR(16) NOT NULL, "
                "title VARCHAR(240) NOT NULL, "
                "body TEXT NOT NULL, "
                "target_route VARCHAR(320) NOT NULL, "
                "status VARCHAR(24) NOT NULL, "
                "acknowledged_at DATETIME, "
                "created_at DATETIME NOT NULL, "
                "updated_at DATETIME NOT NULL, "
                "UNIQUE (space_id, recipient_user_id, transition_key)"
                ")"
            )
        )
        conn.execute(
            text(
                "CREATE UNIQUE INDEX uq_notification_recipient_transition "
                "ON notification_records (space_id, recipient_user_id, transition_key)"
            )
        )
    init_database(legacy_engine)
    with legacy_engine.connect() as conn:
        notif_indexes = [
            (str(r[1]), str(r[3]))
            for r in conn.execute(text("PRAGMA index_list('notification_records')")).all()
        ]
    legacy_engine.dispose()
    named_names = {name for name, _origin in notif_indexes}
    assert "uq_notification_recipient_transition" not in named_names
    assert any(origin == "u" for _name, origin in notif_indexes)


def test_g1_blocking1_reordered_summary_row_pagination_and_fenced_bounded_repair(
    client: TestClient,
) -> None:
    """Astra G1 Blocking #1: 31-row session with reordered summary at seq=2 never drops row 31,
    write-side summary allocates max_seq + 1 instead of reusing ancient seq=2, and startup/batch
    repair is strictly bounded (<=500) and tombstone-fenced via guard_session_content(lock=True).
    """
    from app.services import reconcile_missing_summary_timeline_rows
    import app.privacy_deletion as privacy_deletion_mod

    bootstrap_owner(client)
    owner_login = login(client)
    headers = auth_headers(owner_login)
    worker = create_worker(client, "wrk-g1-b1")
    worker_id = worker["worker"]["worker_id"]
    space_id = owner_login["space"]["space_id"]

    t_base = datetime(2026, 12, 6, 6, 0, 0)
    reordered_summary = "Reordered final summary sitting at seq=2"
    sid = "sess-g1-reordered-31"

    with client.app.state.SessionLocal() as db:
        sess = AgentSession(
            space_id=space_id,
            session_id=sid,
            worker_id=worker_id,
            backend="codex",
            workspace_root="E:/work/AgentHub",
            project_name="AgentHub",
            namespace="default",
            mode="direct_reply",
            runtime_session_ref=sid,
            status="ready",
            title="31-row Reordered Repro",
            last_message=reordered_summary,
            last_role="assistant",
            last_activity_at=t_base + timedelta(minutes=10),
            updated_at=t_base + timedelta(minutes=10),
            created_at=t_base,
        )
        db.add(sess)
        for seq in range(1, 32):
            row_ts = t_base + timedelta(seconds=seq)
            is_reordered_seq2 = seq == 2
            db.add(
                AgentTimeline(
                    space_id=space_id,
                    session_id=sid,
                    seq=seq,
                    item_type="assistant_message" if (seq % 2 == 0 or seq == 31) else "user_message",
                    role="assistant" if (seq % 2 == 0 or seq == 31) else "user",
                    text=reordered_summary if is_reordered_seq2 else f"Row {seq} content",
                    status="completed",
                    payload_json="{}",
                    created_at=row_ts,
                    updated_at=(t_base + timedelta(minutes=10)) if is_reordered_seq2 else row_ts,
                )
            )
        db.commit()

    dml_log: list[str] = []

    def _on_sql(_conn, _cursor, statement, _params, _ctx, _many):
        if _is_write_sql(statement):
            dml_log.append(statement)

    event.listen(client.app.state.db_engine, "before_cursor_execute", _on_sql)
    try:
        # Drain A: legacy after_seq-only caller starting at after_seq=30, limit=1
        seen_seqs_after_seq: list[int] = []
        cur_after_seq = 30
        for _step in range(6):
            res = client.get(
                f"/api/sync/session/{sid}",
                params={"after_seq": cur_after_seq, "limit": 1},
                headers=headers,
            )
            assert res.status_code == 200, res.text
            body = res.json()
            seen_seqs_after_seq.extend(item["seq"] for item in body["items"])
            cur_after_seq = body["next_after_seq"]
            if not body["has_more"]:
                break
        else:
            pytest.fail(f"after_seq pagination did not terminate: {seen_seqs_after_seq}")

        assert 31 in seen_seqs_after_seq
        assert seen_seqs_after_seq[0] == 31
        assert 2 in seen_seqs_after_seq

        # Drain B: caller starting at after_seq=30, limit=1 and switching to next_after_cursor
        first = client.get(
            f"/api/sync/session/{sid}",
            params={"after_seq": 30, "limit": 1},
            headers=headers,
        )
        assert first.status_code == 200, first.text
        p1 = first.json()
        assert [it["seq"] for it in p1["items"]] == [31]
        assert p1["next_after_seq"] == 31
        assert p1["has_more"] is True

        seen_hybrid = [it["seq"] for it in p1["items"]]
        cur_cursor = p1["next_after_cursor"]
        cur_seq = p1["next_after_seq"]
        for _step in range(6):
            params = {"cursor": cur_cursor, "limit": 1} if cur_cursor else {"after_seq": cur_seq, "limit": 1}
            nxt = client.get(f"/api/sync/session/{sid}", params=params, headers=headers)
            assert nxt.status_code == 200, nxt.text
            nb = nxt.json()
            seen_hybrid.extend(it["seq"] for it in nb["items"])
            if nb["next_after_cursor"]:
                cur_cursor = nb["next_after_cursor"]
            cur_seq = nb["next_after_seq"]
            if not nb["has_more"]:
                break
        else:
            pytest.fail(f"cursor continuation did not terminate: {seen_hybrid}")

        assert seen_hybrid == [31, 2]
        assert cur_cursor
        terminal = client.get(
            f"/api/sync/session/{sid}",
            params={"cursor": cur_cursor, "limit": 1},
            headers=headers,
        )
        assert terminal.status_code == 200
        assert terminal.json()["items"] == []
        assert terminal.json()["has_more"] is False
    finally:
        event.remove(client.app.state.db_engine, "before_cursor_execute", _on_sql)

    assert dml_log == []

    # Write-side ensure_session_summary_timeline_row allocates seq=32 (max_seq + 1), never reuses seq=2
    with client.app.state.SessionLocal() as db:
        sess_row = db.query(AgentSession).filter(AgentSession.session_id == sid).one()
        allocated = ensure_session_summary_timeline_row(db, sess_row)
        assert allocated is not None
        assert allocated.seq == 32
        db.commit()

    # Bounded (<=500) + tombstone-fenced repair check
    locked_sessions: list[tuple[str | None, str]] = []
    orig_guard = privacy_deletion_mod.guard_session_content

    def _spy_guard(db_arg, sp_id, s_id, *, lock: bool = False):
        if lock:
            locked_sessions.append((sp_id, s_id))
        return orig_guard(db_arg, sp_id, s_id, lock=lock)

    with client.app.state.SessionLocal() as db:
        for i in range(515):
            b_sid = f"sess-g1-batch-{i:03d}"
            db.add(
                AgentSession(
                    space_id=space_id,
                    session_id=b_sid,
                    worker_id=worker_id,
                    backend="claude",
                    workspace_root="E:/work/AgentHub",
                    project_name="AgentHub",
                    namespace="default",
                    mode="discovered",
                    runtime_session_ref=b_sid,
                    status="ready",
                    title=f"Batch {i}",
                    last_message=f"Assistant batch summary {i}",
                    last_role="assistant",
                    last_activity_at=t_base,
                    updated_at=t_base,
                    created_at=t_base,
                )
            )
            if i < 5:
                db.add(
                    SessionPrivacyTombstone(
                        space_id=space_id,
                        session_id=b_sid,
                        worker_id=worker_id,
                        deleted_by=owner_login["user"]["id"],
                        deleted_at=t_base,
                        mutation_id=f"mut_g1_b1_{i}",
                    )
                )
        db.commit()

    privacy_deletion_mod.guard_session_content = _spy_guard
    try:
        with client.app.state.SessionLocal() as db:
            # 515 total - 5 tombstoned = 510 eligible; clamped to <= 500 per call
            repaired_1 = reconcile_missing_summary_timeline_rows(db, space_id=space_id, limit=5000)
            db.commit()
            assert repaired_1 == 500
            assert len(locked_sessions) == 500

            repaired_2 = reconcile_missing_summary_timeline_rows(db, space_id=space_id, limit=500)
            db.commit()
            assert repaired_2 == 10

            repaired_3 = reconcile_missing_summary_timeline_rows(db, space_id=space_id, limit=500)
            assert repaired_3 == 0

            for i in range(5):
                tomb_sid = f"sess-g1-batch-{i:03d}"
                assert (
                    db.query(AgentTimeline)
                    .filter(AgentTimeline.space_id == space_id, AgentTimeline.session_id == tomb_sid)
                    .count()
                    == 0
                )
    finally:
        privacy_deletion_mod.guard_session_content = orig_guard


def test_g1_blocking2_pre_migration_db_without_body_pruned_at_readonly_200(tmp_path: Path) -> None:
    """Astra G1 Blocking #2: pre-migration SQLite snapshot lacking jobs.body_pruned_at serves
    GET /api/jobs, GET /api/jobs/{id}, and GET /api/sync/session/{id} with HTTP 200 and 0 DML.
    """
    db_file = tmp_path / "pre_migration_frozen.sqlite3"
    engine = create_db_engine(f"sqlite+pysqlite:///{db_file.as_posix()}")
    init_database(engine)
    SessionLocal = create_session_local(engine)

    # The read-only legacy fixture authenticates against the current clock.
    now = utcnow()
    raw_cookie = "ahs_premig_owner_cookie"
    sid = "sess-premig-1"

    with SessionLocal() as db:
        space = Space(space_id="spc_premig", name="PreMig", slug="premig", created_at=now)
        owner = User(
            id="usr_premig",
            email="premig@example.com",
            password_hash=hash_password("Correct Horse Battery Staple 42"),
            role="admin",
            is_active=True,
            created_at=now,
        )
        db.add_all([space, owner])
        db.flush()
        db.add_all(
            [
                SpaceMembership(space_id=space.space_id, user_id=owner.id, role="owner", created_at=now),
                SessionToken(
                    id="stk_premig",
                    user_id=owner.id,
                    token_hash=hash_token(raw_cookie),
                    csrf_hash=hash_token("csrf_premig"),
                    created_at=now,
                ),
            ]
        )
        worker = Worker(
            id="wrk_premig_row",
            space_id=space.space_id,
            worker_id="win-premig",
            machine_name="PreMigBox",
            os="windows",
            status="online",
            token_hash=hash_token("ahw_premig"),
            reachable_backends_json='["codex"]',
            workspace_roots_json='["E:/PreMig"]',
            capabilities_json="{}",
            last_heartbeat_at=now,
            created_at=now,
            updated_at=now,
        )
        db.add(worker)
        db.flush()
        grant_worker_creator(db, worker, owner.id)
        db.add(
            AgentSession(
                space_id=space.space_id,
                session_id=sid,
                worker_id=worker.worker_id,
                backend="codex",
                workspace_root="E:/PreMig",
                project_name="PreMig",
                namespace="default",
                mode="direct_reply",
                runtime_session_ref=sid,
                status="ready",
                title="PreMig Session",
                last_message="Hello",
                last_role="assistant",
                last_activity_at=now,
                updated_at=now,
                created_at=now,
            )
        )
        db.add(
            AgentTimeline(
                space_id=space.space_id,
                session_id=sid,
                seq=1,
                item_type="assistant_message",
                role="assistant",
                text="Hello",
                status="completed",
                payload_json="{}",
                created_at=now,
                updated_at=now,
            )
        )
        db.add_all(
            [
                Job(
                    space_id=space.space_id,
                    job_id="job_premig_expired_file",
                    kind="file_read",
                    target_session_id=sid,
                    worker_id=worker.worker_id,
                    backend="codex",
                    workspace_root="E:/PreMig",
                    namespace="default",
                    status="succeeded",
                    payload_json=json.dumps({"path": "a.txt", "text": "SECRET_FILE_PAYLOAD"}),
                    result_text=json.dumps({"path": "a.txt", "text": "SECRET_FILE_RESULT"}),
                    error_text="Raw internal stack trace",
                    created_by=owner.id,
                    completed_at=now - timedelta(days=3),
                    created_at=now - timedelta(days=3),
                    updated_at=now - timedelta(days=3),
                ),
                Job(
                    space_id=space.space_id,
                    job_id="job_premig_input",
                    kind="session_input",
                    target_session_id=sid,
                    worker_id=worker.worker_id,
                    backend="codex",
                    workspace_root="E:/PreMig",
                    namespace="default",
                    status="succeeded",
                    payload_json=json.dumps({"text": "run"}),
                    result_text="ok_output",
                    created_by=owner.id,
                    completed_at=now - timedelta(minutes=5),
                    created_at=now - timedelta(minutes=5),
                    updated_at=now - timedelta(minutes=5),
                ),
            ]
        )
        db.commit()

    engine.dispose()

    # Rebuild jobs table WITHOUT body_pruned_at to match phase0-frozen-20261206.db schema
    raw_conn = sqlite3.connect(db_file)
    try:
        raw_conn.executescript(
            """
            DROP TRIGGER IF EXISTS trg_ah_p2_jobs_insert;
            DROP TRIGGER IF EXISTS trg_ah_p2_jobs_delete;
            DROP TRIGGER IF EXISTS trg_ah_p2_jobs_update;
            DROP INDEX IF EXISTS ix_jobs_file_body_retention;
            ALTER TABLE jobs DROP COLUMN body_pruned_at;
            PRAGMA wal_checkpoint(TRUNCATE);
            """
        )
        cols_after = {r[1] for r in raw_conn.execute("PRAGMA table_info('jobs')").fetchall()}
        assert "body_pruned_at" not in cols_after
    finally:
        raw_conn.close()

    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_file}{suffix}")
        if sidecar.exists() and sidecar.stat().st_size == 0:
            sidecar.unlink()

    ro_engine = _open_strict_ro_engine(db_file)
    ROSession = sessionmaker(bind=ro_engine, autoflush=False, autocommit=False, expire_on_commit=False, future=True)
    attempted_writes: list[str] = []

    @event.listens_for(ro_engine, "before_cursor_execute")
    def _track_writes(_conn, _cursor, statement, _params, _ctx, _many):
        if _is_write_sql(statement):
            attempted_writes.append(statement)

    # Retention helper also safely skips pre-migration DB without raising OperationalError
    with ROSession() as ro_db:
        assert prune_expired_file_job_bodies(ro_db, ttl_seconds=60) == 0
        full_job = ro_db.query(Job).filter(Job.job_id == "job_premig_expired_file").one()
        assert full_job.job_id == "job_premig_expired_file"

    app = create_app(
        Settings(
            _env_file=None,
            database_url="sqlite+pysqlite:///:memory:",
            environment="development",
            expo_push_enabled=False,
            orchestration_v1_scheduler_enabled=False,
            external_mcp_enabled=False,
            rate_limit_enabled=False,
            cookie_secure=False,
        )
    )
    app.state.db_engine.dispose()

    @asynccontextmanager
    async def _noop_lifespan(_app):
        yield

    app.router.lifespan_context = _noop_lifespan

    def _override_get_db():
        db = ROSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db
    hdrs = {"Cookie": f"agenthub_session={raw_cookie}", "X-AgentHub-Space": "spc_premig"}

    try:
        with TestClient(app, raise_server_exceptions=True) as ro_client:
            r_list = ro_client.get("/api/jobs", headers=hdrs)
            assert r_list.status_code == 200, r_list.text
            assert len(r_list.json()["items"]) == 2

            r_exp = ro_client.get("/api/jobs/job_premig_expired_file", headers=hdrs)
            assert r_exp.status_code == 200, r_exp.text
            exp_job = r_exp.json()["job"]
            assert exp_job["payload"] == {"path": "a.txt", "body_expired": True}
            assert json.loads(exp_job["result_text"]) == {"path": "a.txt", "body_expired": True}
            assert exp_job["error_text"] == "Workspace file operation failed"

            r_in = ro_client.get("/api/jobs/job_premig_input", headers=hdrs)
            assert r_in.status_code == 200, r_in.text
            assert r_in.json()["job"]["result_text"] == "ok_output"

            r_sync = ro_client.get(f"/api/sync/session/{sid}", headers=hdrs)
            assert r_sync.status_code == 200, r_sync.text
            sync_jobs = {j["job_id"]: j for j in r_sync.json()["jobs"]}
            assert sync_jobs["job_premig_input"]["result_text"] == "ok_output"
            assert json.loads(sync_jobs["job_premig_expired_file"]["result_text"]) == {
                "path": "a.txt",
                "body_expired": True,
            }
    finally:
        ro_engine.dispose()

    assert attempted_writes == []


def test_g1_blocking3_all_get_routes_inventory_and_expired_transfer_remote_assist_zero_dml(
    tmp_path: Path,
) -> None:
    """Astra G1 Blocking #3: inspect all app.routes GET endpoints (except RFC 6749 /oauth/authorize)
    and verify expired FileTransfer GETs, stale RemoteAssistSession GETs, worker directives GET,
    and expired RuntimeProjection GET perform 0 DML under strict mode=ro + PRAGMA query_only=ON.
    """
    import ast
    import inspect as py_inspect
    from fastapi.routing import APIRoute
    from app.models import (
        FileTransfer,
        RemoteAssistSession,
        RemoteAssistTicket,
        RuntimeConversation,
        RuntimeInstance,
        RuntimeProjectionRecord,
    )
    from app.core.resource_access import capture_transfer_authorization

    db_file = tmp_path / "g1_blocking3_ro.sqlite3"
    engine = create_db_engine(f"sqlite+pysqlite:///{db_file.as_posix()}")
    init_database(engine)
    SessionLocal = create_session_local(engine)

    now = utcnow()
    raw_owner_cookie = "ahs_g1_b3_owner"
    raw_worker_token = "ahw_g1_b3_worker"

    with SessionLocal() as db:
        space = Space(space_id="spc_g1_b3", name="G1 B3", slug="g1-b3", created_at=now)
        owner = User(
            id="usr_g1_b3",
            email="g1-b3@example.com",
            password_hash=hash_password("Correct Horse Battery Staple 42"),
            role="admin",
            is_active=True,
            created_at=now,
        )
        db.add_all([space, owner])
        db.flush()
        sm = SpaceMembership(space_id=space.space_id, user_id=owner.id, role="owner", created_at=now)
        st = SessionToken(
            id="stk_g1_b3",
            user_id=owner.id,
            token_hash=hash_token(raw_owner_cookie),
            csrf_hash=hash_token("csrf_g1_b3"),
            created_at=now,
        )
        worker = Worker(
            id="wrk_g1_b3",
            space_id=space.space_id,
            worker_id="win-g1-b3",
            machine_name="G1B3Box",
            os="windows",
            status="online",
            token_hash=hash_token(raw_worker_token),
            reachable_backends_json='["codex"]',
            workspace_roots_json='["E:/G1B3"]',
            capabilities_json="{}",
            last_heartbeat_at=now,
            created_at=now,
            updated_at=now,
        )
        db.add_all([sm, st, worker])
        db.flush()
        w_grant = grant_worker_creator(db, worker, owner.id)
        owner_actor = Actor(
            "user",
            owner.id,
            "cookie",
            user=owner,
            session_token=st,
            space_id=space.space_id,
            space_role="owner",
            space=space,
            space_membership=sm,
        )

        # Expired download transfer + expired upload transfer
        xfr_dl = FileTransfer(
            transfer_id="xfr_g1_expired_dl",
            space_id=space.space_id,
            worker_id=worker.worker_id,
            workspace_root="E:/G1B3",
            relative_path="doc.txt",
            direction="download",
            status="ready",
            created_by=owner.id,
            filename="doc.txt",
            content_type="text/plain",
            size_bytes=4,
            sha256="a" * 64,
            temp_path=str(tmp_path / "missing_temp.bin"),
            expires_at=now - timedelta(minutes=5),
            created_at=now - timedelta(minutes=15),
            updated_at=now - timedelta(minutes=15),
        )
        xfr_ul = FileTransfer(
            transfer_id="xfr_g1_expired_ul",
            space_id=space.space_id,
            worker_id=worker.worker_id,
            workspace_root="E:/G1B3",
            relative_path="up.txt",
            direction="upload",
            status="ready",
            created_by=owner.id,
            filename="up.txt",
            content_type="text/plain",
            size_bytes=4,
            sha256="b" * 64,
            temp_path=str(tmp_path / "missing_up.bin"),
            expires_at=now - timedelta(minutes=5),
            created_at=now - timedelta(minutes=15),
            updated_at=now - timedelta(minutes=15),
        )
        db.add_all([xfr_dl, xfr_ul])
        db.flush()
        capture_transfer_authorization(db, xfr_dl, owner_actor)
        capture_transfer_authorization(db, xfr_ul, owner_actor)

        # Stale active RemoteAssistSession + timed-out pending_consent RemoteAssistSession + stale ticket
        ra_expired = RemoteAssistSession(
            assist_session_id="ras_g1_expired",
            space_id=space.space_id,
            worker_id=worker.worker_id,
            initiator_user_id=owner.id,
            mode="view",
            state="active",
            grant_id=w_grant.worker_grant_id,
            grant_version=w_grant.version,
            clipboard_enabled=False,
            reason="debug",
            stop_reason="",
            created_at=now - timedelta(minutes=40),
            started_at=now - timedelta(minutes=40),
            expires_at=now - timedelta(minutes=5),
        )
        ra_consent = RemoteAssistSession(
            assist_session_id="ras_g1_consent_timeout",
            space_id=space.space_id,
            worker_id=worker.worker_id,
            initiator_user_id=owner.id,
            mode="control",
            state="pending_consent",
            grant_id=w_grant.worker_grant_id,
            grant_version=w_grant.version,
            clipboard_enabled=False,
            reason="assist",
            stop_reason="",
            created_at=now - timedelta(minutes=10),
            expires_at=now + timedelta(minutes=20),
        )
        db.add_all([ra_expired, ra_consent])
        db.flush()
        db.add(
            RemoteAssistTicket(
                ticket_hash="rat_g1_stale_ticket",
                assist_session_id=ra_expired.assist_session_id,
                space_id=space.space_id,
                role="client",
                actor_id=owner.id,
                client_mode="viewer",
                created_at=now - timedelta(hours=3),
                expires_at=now - timedelta(hours=2),
            )
        )

        # Session + expired RuntimeProjectionRecord
        db.add(
            AgentSession(
                space_id=space.space_id,
                session_id="sess-g1-proj",
                worker_id=worker.worker_id,
                backend="codex",
                workspace_root="E:/G1B3",
                project_name="G1B3",
                namespace="default",
                mode="direct_reply",
                runtime_session_ref="sess-g1-proj",
                status="ready",
                title="Proj Session",
                last_message="Ready",
                last_role="assistant",
                last_activity_at=now,
                updated_at=now,
                created_at=now,
            )
        )
        db.add(
            AgentTimeline(
                space_id=space.space_id,
                session_id="sess-g1-proj",
                seq=1,
                item_type="assistant_message",
                role="assistant",
                text="Ready",
                status="completed",
                payload_json="{}",
                created_at=now,
                updated_at=now,
            )
        )
        db.add(
            RuntimeConversation(
                conversation_id="rconv_g1_1",
                space_id=space.space_id,
                provider="codex",
                provider_scope_ref="E:/G1B3",
                provider_conversation_ref="conv-g1-1",
                compat_session_id="sess-g1-proj",
                active_generation=1,
                projection_revision=1,
                created_at=now - timedelta(minutes=10),
                updated_at=now - timedelta(minutes=10),
            )
        )
        db.add(
            RuntimeInstance(
                runtime_id="rrt_g1_1",
                space_id=space.space_id,
                conversation_id="rconv_g1_1",
                generation=1,
                owner_worker_id=worker.worker_id,
                adapter_name="codex",
                adapter_version="1.0",
                protocol_version="1",
                lifecycle_state="active",
                started_at=now - timedelta(minutes=10),
                last_seen_at=now - timedelta(minutes=5),
            )
        )
        db.add(
            RuntimeProjectionRecord(
                conversation_id="rconv_g1_1",
                space_id=space.space_id,
                runtime_id="rrt_g1_1",
                generation=1,
                revision=1,
                execution_state="running",
                execution_source="provider_structured",
                execution_observed_at=now - timedelta(minutes=5),
                execution_valid_until=now - timedelta(minutes=1),
                next_expiry_at=now - timedelta(minutes=1),
                created_at=now - timedelta(minutes=10),
                updated_at=now - timedelta(minutes=5),
            )
        )
        db.commit()

    engine.dispose()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_file}{suffix}")
        if sidecar.exists() and sidecar.stat().st_size == 0:
            sidecar.unlink()

    app = create_app(
        Settings(
            _env_file=None,
            database_url="sqlite+pysqlite:///:memory:",
            environment="development",
            expo_push_enabled=False,
            orchestration_v1_scheduler_enabled=False,
            external_mcp_enabled=False,
            runtime_fabric_enabled=True,
            rate_limit_enabled=False,
            cookie_secure=False,
        )
    )
    app.state.db_engine.dispose()

    # 1. Inspect all registered GET routes on app.routes (supporting both flat APIRoute
    # lists and FastAPI 0.165+ _IncludedRouter.effective_route_contexts())
    get_routes: list[tuple[str, Any]] = []
    for entry in app.routes:
        if isinstance(entry, APIRoute) and "GET" in (entry.methods or set()):
            get_routes.append((entry.path, entry.endpoint))
        elif hasattr(entry, "effective_route_contexts"):
            for ctx in entry.effective_route_contexts():
                orig = getattr(ctx, "original_route", None)
                if isinstance(orig, APIRoute) and "GET" in (orig.methods or set()):
                    get_routes.append((getattr(ctx, "path", orig.path), orig.endpoint))
    assert len(get_routes) >= 70
    owned_mutating_gets: list[str] = []
    allowed_get_initiations = {
        "/oauth/authorize",
        "/api/internal/work-graph/v2/snapshots/{snapshot_id}/pull-tickets",
        "/api/worker/work-graph/v2/snapshots/{snapshot_id}/pull-tickets",
        "/api/internal/work-graph/v2/snapshots/{snapshot_id}/objects/{object_id}/pull-ticket",
        "/api/worker/work-graph/v2/snapshots/{snapshot_id}/objects/{object_id}/pull-ticket",
    }
    import textwrap
    for route_path, route_endpoint in get_routes:
        if route_path in allowed_get_initiations:
            continue
        src = textwrap.dedent(py_inspect.getsource(route_endpoint))
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if isinstance(node.func.value, ast.Name) and node.func.value.id == "db":
                    if node.func.attr in {"add", "add_all", "delete", "commit", "flush"}:
                        owned_mutating_gets.append(f"{route_path}:{node.func.attr}")
    assert owned_mutating_gets == []

    # 2. Exercise expired transfer, stale Remote Assist, worker directives, and runtime projection under mode=ro
    ro_engine = _open_strict_ro_engine(db_file)
    ROSession = sessionmaker(bind=ro_engine, autoflush=False, autocommit=False, expire_on_commit=False, future=True)
    attempted_writes: list[str] = []

    @event.listens_for(ro_engine, "before_cursor_execute")
    def _record_ro_writes(_conn, _cursor, statement, _params, _ctx, _many):
        if _is_write_sql(statement):
            attempted_writes.append(statement)

    @asynccontextmanager
    async def _noop_lifespan(_app):
        yield

    app.router.lifespan_context = _noop_lifespan

    def _override_get_db():
        db = ROSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db
    owner_hdrs = {"Cookie": f"agenthub_session={raw_owner_cookie}", "X-AgentHub-Space": "spc_g1_b3"}
    worker_hdrs = {"Authorization": f"Bearer {raw_worker_token}"}

    try:
        with TestClient(app, raise_server_exceptions=True) as ro_client:
            r1 = ro_client.get("/api/workspaces/files/transfers/xfr_g1_expired_dl", headers=owner_hdrs)
            assert r1.status_code == 410
            assert r1.json()["detail"]["code"] == "TRANSFER_EXPIRED"

            r2 = ro_client.get("/api/workspaces/files/transfers/xfr_g1_expired_dl/content", headers=owner_hdrs)
            assert r2.status_code == 410
            assert r2.json()["detail"]["code"] == "TRANSFER_EXPIRED"

            r3 = ro_client.get("/api/worker/transfers/xfr_g1_expired_ul/content", headers=worker_hdrs)
            assert r3.status_code == 410
            assert r3.json()["detail"]["code"] == "TRANSFER_EXPIRED"

            r4 = ro_client.get("/api/remote-assist/sessions?active_only=true", headers=owner_hdrs)
            assert r4.status_code == 200
            assert r4.json()["items"] == []

            r5 = ro_client.get("/api/remote-assist/sessions?active_only=false", headers=owner_hdrs)
            assert r5.status_code == 200
            by_ra = {item["assist_session_id"]: item for item in r5.json()["items"]}
            assert by_ra["ras_g1_expired"]["state"] == "expired"
            assert by_ra["ras_g1_expired"]["stop_reason"] == "expired"
            assert by_ra["ras_g1_consent_timeout"]["state"] == "expired"
            assert by_ra["ras_g1_consent_timeout"]["stop_reason"] == "consent_timeout"

            r6 = ro_client.get("/api/remote-assist/sessions/ras_g1_expired", headers=owner_hdrs)
            assert r6.status_code == 200
            assert r6.json()["state"] == "expired"

            r7 = ro_client.get("/api/worker/remote-assist/directives", headers=worker_hdrs)
            assert r7.status_code == 200
            assert r7.json()["items"] == []

            r8 = ro_client.get("/api/sessions/sess-g1-proj/runtime-projection/v1", headers=owner_hdrs)
            assert r8.status_code == 200, r8.text
            proj = r8.json()["projection"]
            assert proj["execution"]["state"] == "unknown"
            assert proj["revision"] == 2
    finally:
        ro_engine.dispose()

    assert attempted_writes == []

    # 3. Verify background maintenance persists expiration & ticket cleanup cleanly on writable DB
    rw_engine = create_db_engine(f"sqlite+pysqlite:///{db_file.as_posix()}")
    RWSession = create_session_local(rw_engine)
    try:
        with RWSession() as rw_db:
            cleaned = run_control_plane_maintenance_once(rw_db, storage_dir=tmp_path)
            assert cleaned >= 4
            assert rw_db.get(RemoteAssistTicket, "rat_g1_stale_ticket") is None
            assert (
                rw_db.query(RemoteAssistSession)
                .filter(RemoteAssistSession.assist_session_id == "ras_g1_expired")
                .one()
                .state
                == "expired"
            )
    finally:
        rw_engine.dispose()


def test_g1_medium_2_3_4_5_pat_authz_sessions_cursor_permissions_chunking_and_unc_paths(
    client: TestClient,
) -> None:
    """Astra G1 Medium #2, #3, #4, #5 regression checks."""
    from app.core.resource_access import _path_parts
    from app.core.token_usage import (
        DEFAULT_TOKEN_USAGE_COALESCE_DELAY_SECONDS,
        DEFAULT_TOKEN_USAGE_POLL_SECONDS,
        DEFAULT_TOKEN_USAGE_WINDOW_SECONDS,
    )

    # Deadline budget is strictly <= 300.0s even under worst-case poll + coalesce delay
    assert (
        DEFAULT_TOKEN_USAGE_WINDOW_SECONDS
        + DEFAULT_TOKEN_USAGE_POLL_SECONDS
        + DEFAULT_TOKEN_USAGE_COALESCE_DELAY_SECONDS
        <= 300.0
    )

    bootstrap_owner(client)
    owner_login = login(client)
    headers = auth_headers(owner_login)
    space1_id = owner_login["space"]["space_id"]
    owner_id = owner_login["user"]["id"]
    worker = create_worker(client, "wrk-g1-med")
    worker_id = worker["worker"]["worker_id"]

    now = utcnow()
    raw_scoped_pat = "ahp_g1_scoped_pat"
    raw_space_pinned_pat = "ahp_g1_space1_pinned_pat"
    raw_viewer_pat = "ahp_g1_viewer_pat"

    with client.app.state.SessionLocal() as db:
        space2 = Space(space_id="spc_g1_other", name="Other Space", slug="other-space", created_at=now)
        viewer = User(
            id="usr_g1_viewer",
            email="g1-viewer@example.com",
            password_hash=hash_password("Correct Horse Battery Staple 42"),
            role="viewer",
            is_active=True,
            created_at=now,
        )
        db.add_all([space2, viewer])
        db.flush()
        db.add(SpaceMembership(space_id=space1_id, user_id=viewer.id, role="viewer", created_at=now))
        db.add_all(
            [
                AccessToken(
                    id="at_1",
                    space_id=space1_id,
                    user_id=owner_id,
                    name="scoped",
                    token_hash=hash_token(raw_scoped_pat),
                    scopes_json='["sessions:read"]',
                    last_used_at=None,
                    created_at=now,
                ),
                AccessToken(
                    id="at_2",
                    space_id=space1_id,
                    user_id=owner_id,
                    name="pinned",
                    token_hash=hash_token(raw_space_pinned_pat),
                    scopes_json="[]",
                    last_used_at=None,
                    created_at=now,
                ),
                AccessToken(
                    id="at_3",
                    space_id=space1_id,
                    user_id=viewer.id,
                    name="viewer-pat",
                    token_hash=hash_token(raw_viewer_pat),
                    scopes_json="[]",
                    last_used_at=None,
                    created_at=now,
                ),
            ]
        )
        db.commit()

    # Medium #2: Unauthorized PAT requests MUST NEVER record last_used_at
    assert (
        client.get(
            "/api/workers",
            headers={"Authorization": f"Bearer {raw_scoped_pat}", "X-AgentHub-Space": space1_id},
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/api/workers",
            headers={"Authorization": f"Bearer {raw_space_pinned_pat}", "X-AgentHub-Space": "spc_g1_other"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/sessions",
            headers={"Authorization": f"Bearer {raw_viewer_pat}", "X-AgentHub-Space": space1_id},
            json={
                "session_id": "sess-denied",
                "backend": "codex",
                "worker_id": worker_id,
                "workspace_root": "E:/work/AgentHub",
                "project_name": "AgentHub",
                "namespace": "default",
                "mode": "direct_reply",
                "runtime_session_ref": "sess-denied",
                "status": "ready",
                "title": "Denied",
                "metadata": {},
            },
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/api/worker/remote-assist/directives",
            headers={"Authorization": f"Bearer {raw_space_pinned_pat}"},
        ).status_code
        == 403
    )

    flush_token_usage(client.app)
    with client.app.state.SessionLocal() as db:
        assert db.get(AccessToken, "at_1").last_used_at is None
        assert db.get(AccessToken, "at_2").last_used_at is None
        assert db.get(AccessToken, "at_3").last_used_at is None

    # Authorized 200 request DOES record last_used_at
    ok_res = client.get(
        "/api/workers",
        headers={"Authorization": f"Bearer {raw_space_pinned_pat}", "X-AgentHub-Space": space1_id},
    )
    assert ok_res.status_code == 200
    flush_token_usage(client.app)
    with client.app.state.SessionLocal() as db:
        assert db.get(AccessToken, "at_2").last_used_at is not None

    # Medium #3: Passing cursor WITHOUT limit preserves legacy unpaged /api/sessions contract
    plan_text = "<proposed_plan>\n# Plan\n1. Ship cleanly.\n</proposed_plan>"
    with client.app.state.SessionLocal() as db:
        for idx in range(3):
            s_id = f"sess-g1-med-{idx}"
            db.add(
                AgentSession(
                    space_id=space1_id,
                    session_id=s_id,
                    worker_id=worker_id,
                    backend="codex",
                    workspace_root="E:/work/AgentHub",
                    project_name="AgentHub",
                    namespace="default",
                    mode="direct_reply",
                    runtime_session_ref=s_id,
                    status="ready",
                    title=f"Med {idx}",
                    last_message="ok",
                    last_role="assistant",
                    last_activity_at=now - timedelta(minutes=idx),
                    updated_at=now - timedelta(minutes=idx),
                    created_at=now - timedelta(minutes=idx),
                )
            )
        # Seed timeline on sess-g1-med-0 where seq=2 supersedes plan_exit at seq=1
        db.add_all(
            [
                AgentTimeline(
                    space_id=space1_id,
                    session_id="sess-g1-med-0",
                    seq=1,
                    item_type="assistant_message",
                    role="assistant",
                    text=plan_text,
                    status="completed",
                    payload_json='{"source":"codex_app_server","reply_mode":"plan","native_turn_mode":"plan"}',
                    created_at=now - timedelta(minutes=20),
                    updated_at=now - timedelta(minutes=20),
                ),
                AgentTimeline(
                    space_id=space1_id,
                    session_id="sess-g1-med-0",
                    seq=2,
                    item_type="user_message",
                    role="user",
                    text="proceed",
                    status="completed",
                    payload_json="{}",
                    created_at=now - timedelta(minutes=19),
                    updated_at=now - timedelta(minutes=19),
                ),
            ]
        )
        # Older genuinely expired permission behind 205 newer pending tool permissions
        db.add(
            AgentPermission(
                space_id=space1_id,
                permission_id="perm_g1_older_expired",
                session_id="sess-g1-med-0",
                worker_id=worker_id,
                backend="codex",
                kind="tool",
                title="Old Expired",
                status="expired",
                created_at=now - timedelta(hours=5),
            )
        )
        for i in range(205):
            db.add(
                AgentPermission(
                    space_id=space1_id,
                    permission_id=f"perm_g1_superseded_{i:03d}",
                    session_id="sess-g1-med-0",
                    worker_id=worker_id,
                    backend="codex",
                    kind="plan_exit",
                    title=f"Superseded {i}",
                    detail_json=dumps_json(
                        {"source": "codex_plan_exit", "plan_text": plan_text, "timeline_seq": 1}
                    ),
                    actions_json=dumps_json({"choices": CODEX_PLAN_EXIT_CHOICES}),
                    status="pending",
                    created_at=now - timedelta(minutes=10) + timedelta(seconds=i),
                )
            )
        for j in range(3):
            db.add(
                AgentPermission(
                    space_id=space1_id,
                    permission_id=f"perm_g1_live_pending_{j}",
                    session_id="sess-g1-med-1",
                    worker_id=worker_id,
                    backend="codex",
                    kind="tool",
                    title=f"Live Pending {j}",
                    status="pending",
                    created_at=now - timedelta(hours=2) + timedelta(seconds=j),
                )
            )
        # Worker with UNC root for Medium #5
        unc_worker = Worker(
            id="wrk_g1_unc_row",
            space_id=space1_id,
            worker_id="win-g1-unc",
            machine_name="UNCBox",
            os="windows",
            status="online",
            token_hash=hash_token("ahw_g1_unc"),
            reachable_backends_json='["codex"]',
            workspace_roots_json=json.dumps([r"\\FileServer\TeamShare\Proj"]),
            capabilities_json="{}",
            last_heartbeat_at=now,
            created_at=now,
            updated_at=now,
        )
        db.add(unc_worker)
        db.flush()
        grant_worker_creator(db, unc_worker, owner_id)
        db.commit()

    paged_p1 = client.get("/api/sessions?limit=1", headers=headers)
    assert paged_p1.status_code == 200
    assert paged_p1.json()["has_more"] is True
    sample_cursor = paged_p1.json()["next_cursor"]
    assert sample_cursor

    cursor_without_limit = client.get(
        "/api/sessions",
        params={"cursor": sample_cursor},
        headers=headers,
    )
    assert cursor_without_limit.status_code == 200
    unpaged_body = cursor_without_limit.json()
    assert set(unpaged_body.keys()) == {"items"}
    assert len(unpaged_body["items"]) == 3

    # Medium #4: Effective permission filtering happens BEFORE 200-item slice
    pending_res = client.get("/api/permissions?status=pending", headers=headers)
    assert pending_res.status_code == 200
    pending_ids = {item["permission_id"] for item in pending_res.json()["items"]}
    assert pending_ids == {"perm_g1_live_pending_0", "perm_g1_live_pending_1", "perm_g1_live_pending_2"}

    # Even if 205 newer pending tool permissions exist, status=expired still surfaces perm_g1_older_expired
    with client.app.state.SessionLocal() as db:
        for k in range(205):
            db.add(
                AgentPermission(
                    space_id=space1_id,
                    permission_id=f"perm_g1_newer_tool_{k:03d}",
                    session_id="sess-g1-med-1",
                    worker_id=worker_id,
                    backend="codex",
                    kind="tool",
                    title=f"Newer Tool {k}",
                    status="pending",
                    created_at=now + timedelta(seconds=k + 1),
                )
            )
        db.commit()

    exp_res = client.get(
        "/api/permissions",
        params={"status": "expired", "session_id": "sess-g1-med-1"},
        headers=headers,
    )
    assert exp_res.status_code == 200
    assert exp_res.json()["items"] == []

    exp_s0 = client.get(
        "/api/permissions",
        params={"status": "expired", "session_id": "sess-g1-med-0"},
        headers=headers,
    )
    assert exp_s0.status_code == 200
    assert len(exp_s0.json()["items"]) == 200

    # Also seed an expired permission on sess-g1-med-1 older than all 205 newer pending tool rows
    with client.app.state.SessionLocal() as db:
        db.add(
            AgentPermission(
                space_id=space1_id,
                permission_id="perm_g1_s1_older_expired",
                session_id="sess-g1-med-1",
                worker_id=worker_id,
                backend="codex",
                kind="tool",
                title="S1 Older Expired",
                status="expired",
                created_at=now - timedelta(hours=6),
            )
        )
        db.commit()
    exp_s1 = client.get(
        "/api/permissions",
        params={"status": "expired", "session_id": "sess-g1-med-1"},
        headers=headers,
    )
    assert exp_s1.status_code == 200
    assert [it["permission_id"] for it in exp_s1.json()["items"]] == ["perm_g1_s1_older_expired"]

    # Medium #5: Forward-slash and backslash Windows UNC canonical equivalence + boundary safety
    assert _path_parts("//FileServer/TeamShare/Proj/Sub") == _path_parts(
        r"\\fileserver\teamshare\proj\sub"
    )
    assert _path_parts("///srv/PosixOnly") != _path_parts("///srv/posixonly")

    with client.app.state.SessionLocal() as db:
        owner_user = db.get(User, owner_id)
        owner_sm = (
            db.query(SpaceMembership)
            .filter(SpaceMembership.space_id == space1_id, SpaceMembership.user_id == owner_id)
            .one()
        )
        space_obj = db.get(Space, space1_id)
        actor = Actor(
            "user",
            owner_id,
            "cookie",
            user=owner_user,
            space_id=space1_id,
            space_role="owner",
            space=space_obj,
            space_membership=owner_sm,
        )
        snap = _ListingAccessSnapshot(db, actor)
        assert snap.worker_allowed("win-g1-unc", "session.read", "//fileserver/teamshare/proj/app") is True
        assert snap.worker_allowed("win-g1-unc", "session.read", r"\\FILESERVER\TEAMSHARE\PROJ") is True
        assert snap.worker_allowed("win-g1-unc", "session.read", "//fileserver/teamshare/proj2") is False
        assert snap.worker_allowed("win-g1-unc", "session.read", "//fileserver/teamshare/proj/../other") is False


def test_g1_recheck_b1_ansi_summary_repair_keyset_and_m6_scalar_session_sync(
    client: TestClient,
    tmp_path: Path,
) -> None:
    """Astra G1 Recheck B1 + M6:
    - B1: 505 sessions where 001..500 have ANSI-colored last_message ('\\x1b[32mDone\\x1b[0m')
      already matching stripped timeline text ('Done'), and 501..505 lack any timeline row.
      Verifies both single-call keyset scan across 001..505 AND multi-call per-Engine watermark
      advancement when max_inspected < 500, plus 0 total_changes when all rows already match.
    - M6: Cold 300-row GET /api/sync/session/{id}?limit=300 uses scalar column tuples without
      hydrating AgentTimeline/Job ORM entities into db.identity_map.
    """
    from app.services import reconcile_missing_summary_timeline_rows

    # 1. Disposable SQLite fixture for B1 (single-call + cross-call watermark + 0-change idempotency)
    b1_db_path = tmp_path / "b1_ansi_keyset.sqlite3"
    b1_engine = create_db_engine(f"sqlite+pysqlite:///{b1_db_path.as_posix()}")
    init_database(b1_engine)
    B1Session = create_session_local(b1_engine)

    t0 = datetime(2026, 12, 6, 8, 0, 0)
    ansi_summary = "\x1b[32mDone\x1b[0m"

    try:
        with B1Session() as db:
            sp = Space(space_id="spc_b1_ansi", name="B1 ANSI", slug="b1-ansi", created_at=t0)
            db.add(sp)
            db.flush()
            sessions_batch: list[AgentSession] = []
            tl_batch: list[AgentTimeline] = []
            for idx in range(1, 506):
                s_id = f"sess-b1-{idx:04d}"
                is_unrepaired_tail = idx > 500
                sessions_batch.append(
                    AgentSession(
                        space_id=sp.space_id,
                        session_id=s_id,
                        worker_id="wrk-b1",
                        backend="codex",
                        workspace_root="E:/B1",
                        project_name="B1",
                        namespace="default",
                        mode="discovered",
                        runtime_session_ref=s_id,
                        status="ready",
                        title=f"Session {idx}",
                        last_message="Tail summary needing repair" if is_unrepaired_tail else ansi_summary,
                        last_role="assistant",
                        last_activity_at=t0,
                        updated_at=t0,
                        created_at=t0,
                    )
                )
                if not is_unrepaired_tail:
                    tl_batch.append(
                        AgentTimeline(
                            space_id=sp.space_id,
                            session_id=s_id,
                            seq=1,
                            item_type="assistant_message",
                            role="assistant",
                            text="Done",
                            status="completed",
                            payload_json="{}",
                            created_at=t0,
                            updated_at=t0,
                        )
                    )
            db.add_all(sessions_batch)
            db.add_all(tl_batch)
            db.commit()

        # Case A: Constrained max_inspected=200 advances watermark across calls to reach 501..505
        with B1Session() as db:
            assert reconcile_missing_summary_timeline_rows(db, limit=500, max_inspected=200) == 0
        with B1Session() as db:
            assert reconcile_missing_summary_timeline_rows(db, limit=500, max_inspected=200) == 0
        with B1Session() as db:
            repaired_third = reconcile_missing_summary_timeline_rows(db, limit=500, max_inspected=200)
            db.commit()
            assert repaired_third == 5

        # Reset 501..505 timeline rows and verify default single-call (limit=500, max_inspected=2500)
        # advances past all 500 ANSI-matching rows and repairs 501..505 in ONE call!
        with B1Session() as db:
            db.query(AgentTimeline).filter(
                AgentTimeline.space_id == "spc_b1_ansi",
                AgentTimeline.session_id.in_([f"sess-b1-{i:04d}" for i in range(501, 506)]),
            ).delete(synchronize_session=False)
            db.commit()

            repaired_one_shot = reconcile_missing_summary_timeline_rows(db, limit=500)
            db.commit()
            assert repaired_one_shot == 5

            for i in range(501, 506):
                tl_row = (
                    db.query(AgentTimeline)
                    .filter(
                        AgentTimeline.space_id == "spc_b1_ansi",
                        AgentTimeline.session_id == f"sess-b1-{i:04d}",
                    )
                    .one_or_none()
                )
                assert tl_row is not None
                assert tl_row.seq == 1
                assert tl_row.text == "Tail summary needing repair"

        # Complete Boot 1, then verify Boot 2 over 500 ANSI-matching sessions performs 0 writes / 0 total_changes
        init_database(b1_engine)
        changes_delta = 0
        conn_starts: dict[int, int] = {}

        @event.listens_for(b1_engine, "checkout")
        def _co(dbapi_c, _rec, _prx):
            conn_starts[id(dbapi_c)] = dbapi_c.total_changes

        @event.listens_for(b1_engine, "checkin")
        def _ci(dbapi_c, _rec):
            nonlocal changes_delta
            if dbapi_c is not None:
                s = conn_starts.pop(id(dbapi_c), dbapi_c.total_changes)
                changes_delta += dbapi_c.total_changes - s

        init_database(b1_engine)
        assert changes_delta == 0
    finally:
        b1_engine.dispose()

    # 2. M6: Verify cold 300-row get_session_sync leaves 0 AgentTimeline/Job ORM objects in identity_map
    bootstrap_owner(client)
    owner_login = login(client)
    headers = auth_headers(owner_login)
    worker = create_worker(client, "wrk-m6-cold")
    worker_id = worker["worker"]["worker_id"]
    space_id = owner_login["space"]["space_id"]
    cold_sid = "sess-m6-cold-300"

    with client.app.state.SessionLocal() as db:
        db.add(
            AgentSession(
                space_id=space_id,
                session_id=cold_sid,
                worker_id=worker_id,
                backend="codex",
                workspace_root="E:/work/AgentHub",
                project_name="AgentHub",
                namespace="default",
                mode="direct_reply",
                runtime_session_ref=cold_sid,
                status="ready",
                title="Cold 300",
                last_message="Reply 350",
                last_role="assistant",
                last_activity_at=t0 + timedelta(minutes=6),
                updated_at=t0 + timedelta(minutes=6),
                created_at=t0,
            )
        )
        db.add_all(
            [
                AgentTimeline(
                    space_id=space_id,
                    session_id=cold_sid,
                    seq=seq,
                    item_type="assistant_message" if seq % 2 == 0 else "user_message",
                    role="assistant" if seq % 2 == 0 else "user",
                    text=f"Reply {seq}",
                    status="completed",
                    payload_json="{}",
                    created_at=t0 + timedelta(seconds=seq),
                    updated_at=t0 + timedelta(seconds=seq),
                )
                for seq in range(1, 351)
            ]
        )
        db.add(
            Job(
                space_id=space_id,
                job_id="job_m6_cold_1",
                kind="session_input",
                target_session_id=cold_sid,
                worker_id=worker_id,
                backend="codex",
                workspace_root="E:/work/AgentHub",
                namespace="default",
                status="succeeded",
                payload_json='{"text":"go"}',
                result_text="done",
                created_by=owner_login["user"]["id"],
                completed_at=t0 + timedelta(minutes=5),
                created_at=t0 + timedelta(minutes=5),
                updated_at=t0 + timedelta(minutes=5),
            )
        )
        db.commit()

    observed_identity_counts: list[tuple[int, int]] = []
    orig_get_db = client.app.dependency_overrides.get(get_db)

    def _spy_get_db():
        db = client.app.state.SessionLocal()
        try:
            yield db
            tl_orm_count = sum(1 for obj in db.identity_map.values() if isinstance(obj, AgentTimeline))
            job_orm_count = sum(1 for obj in db.identity_map.values() if isinstance(obj, Job))
            observed_identity_counts.append((tl_orm_count, job_orm_count))
        finally:
            db.close()

    client.app.dependency_overrides[get_db] = _spy_get_db
    try:
        cold_resp = client.get(f"/api/sync/session/{cold_sid}", params={"limit": 300}, headers=headers)
        assert cold_resp.status_code == 200, cold_resp.text
        cold_body = cold_resp.json()
        assert len(cold_body["items"]) == 300
        assert cold_body["has_more"] is True
        assert len(cold_body["jobs"]) == 1
        assert cold_body["jobs"][0]["result_text"] == "done"
    finally:
        if orig_get_db is not None:
            client.app.dependency_overrides[get_db] = orig_get_db
        else:
            client.app.dependency_overrides.pop(get_db, None)

    assert observed_identity_counts == [(0, 0)]


def test_g1_round3_legacy_sgr_bracket_stripping_and_zero_orm_load_events(
    client: TestClient,
) -> None:
    """Astra G1 Round 3 (test_cold_loads_and_legacy_text parity):
    - Bare ESC-less SGR markers like '[32mDone[0m' in timeline text and '[31mAlert[0m' in
      payload_json are stripped identically by both GET /api/sync/session/{id} and
      GET /api/sessions/{id}/timeline.
    - SQLAlchemy 'load' event listeners on AgentTimeline and Job record 0 ORM loads across
      both 300-row cold GET endpoints.
    """
    from app.services import ANSI_ESCAPE_RE, strip_ansi

    for sample in (
        "",
        "Plain ASCII text without brackets",
        "Array index items[0] and markdown [link](url) stay intact",
        "[32mDone[0m",
        "[1;31;40mMultiSGR[0m",
        "\x1b[32mEscDone\x1b[0m",
        "Mixed \x1b[1mBold\x1b[0m and [33mWarn[0m!",
    ):
        assert strip_ansi(sample) == ANSI_ESCAPE_RE.sub("", sample)

    bootstrap_owner(client)
    auth = login(client)
    hdr = auth_headers(auth)
    wid = create_worker(client, "wrk-g1-r3-probe")["worker"]["worker_id"]
    sp = auth["space"]["space_id"]
    t = datetime(2026, 12, 1, 0, 0, 0)
    probe_sid = "timeline-probe-r3"

    with client.app.state.SessionLocal.begin() as db:
        db.add(
            AgentSession(
                id=probe_sid,
                space_id=sp,
                session_id=probe_sid,
                worker_id=wid,
                backend="codex",
                workspace_root="E:/work/test",
                project_name="test",
                runtime_session_ref=probe_sid,
                status="ready",
                title=probe_sid,
                last_message="row 300",
                last_role="assistant",
                last_activity_at=t,
                updated_at=t,
                created_at=t,
            )
        )
        db.add_all(
            [
                AgentTimeline(
                    space_id=sp,
                    session_id=probe_sid,
                    seq=i,
                    item_type="assistant_message",
                    role="assistant",
                    text="[32mDone[0m" if i == 1 else f"row {i}",
                    status="completed",
                    payload_json='{"note":"[31mAlert[0m"}' if i == 1 else "{}",
                    created_at=t + timedelta(seconds=i),
                    updated_at=t + timedelta(seconds=i),
                )
                for i in range(1, 301)
            ]
        )
        db.add(
            Job(
                space_id=sp,
                job_id="probe-job-r3",
                kind="session_input",
                target_session_id=probe_sid,
                worker_id=wid,
                backend="codex",
                workspace_root="E:/work/test",
                namespace="default",
                status="succeeded",
                payload_json="{}",
                result_text="done",
                created_by=auth["user"]["id"],
                created_at=t,
                updated_at=t,
            )
        )

    loads: list[str] = []

    def _on_load(obj, _ctx):
        loads.append(type(obj).__name__)

    for cls in (AgentTimeline, Job):
        event.listen(cls, "load", _on_load)
    try:
        sync_resp = client.get(f"/api/sync/session/{probe_sid}?limit=300", headers=hdr)
        assert sync_resp.status_code == 200, sync_resp.text
        sync_body = sync_resp.json()
        assert len(sync_body["items"]) == 300
        assert len(sync_body["jobs"]) == 1

        tl_resp = client.get(f"/api/sessions/{probe_sid}/timeline?limit=300", headers=hdr)
        assert tl_resp.status_code == 200, tl_resp.text
        tl_body = tl_resp.json()
        assert len(tl_body["items"]) == 300
    finally:
        for cls in (AgentTimeline, Job):
            event.remove(cls, "load", _on_load)

    assert sync_body["items"][0]["text"] == "Done"
    assert tl_body["items"][0]["text"] == "Done"
    assert sync_body["items"][0]["payload"]["note"] == "Alert"
    assert tl_body["items"][0]["payload"]["note"] == "Alert"
    assert loads == []


@pytest.mark.parametrize("page_limit", [1, 200])
def test_inbox_cursor_preserves_whitespace_prefixed_session_id_across_page_boundary_and_bootstrap(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    page_limit: int,
) -> None:
    from app.routers import sessions as sessions_router

    bootstrap_owner(client)
    auth = login(client)
    hdr = auth_headers(auth)
    wid = create_worker(client, f"w-boundary-{page_limit}")["worker"]["worker_id"]
    sp = auth["space"]["space_id"]

    t_old = datetime(2026, 12, 6, 1, 0, 0, 1)
    with client.app.state.SessionLocal.begin() as db:
        for idx in range(page_limit - 1):
            db.add(
                AgentSession(
                    space_id=sp,
                    session_id=f"old-{idx:03d}",
                    backend="codex",
                    worker_id=wid,
                    workspace_root="E:/work",
                    project_name="gate",
                    namespace="default",
                    mode="discovered",
                    runtime_session_ref=f"old-{idx:03d}",
                    status="ready",
                    title=f"Old {idx}",
                    last_message="old",
                    last_activity_at=t_old,
                    created_at=t_old,
                    updated_at=t_old,
                )
            )

    t_now = datetime(2026, 12, 6, 2, 0, 0, 1)
    monkeypatch.setattr(sessions_router, "utcnow", lambda: t_now)
    for sid in (" z", "a"):
        resp = client.post(
            "/api/sessions",
            headers=hdr,
            json={
                "session_id": sid,
                "backend": "codex",
                "worker_id": wid,
                "workspace_root": "E:/work",
                "project_name": "gate",
                "runtime_session_ref": sid,
                "custom_title": f"Session {sid}",
                "last_activity_at": t_now.isoformat(),
            },
        )
        assert resp.status_code == 200, resp.text

    full = client.get("/api/sessions", params={"archived": False, "include_subagents": True}, headers=hdr).json()
    first = client.get("/api/sync/inbox", params={"limit": page_limit}, headers=hdr).json()
    second = client.get("/api/sync/inbox", params={"limit": page_limit, "cursor": first["cursor"]}, headers=hdr).json()
    assert first["items"][-1]["session_id"] == " z"
    assert first["cursor"].endswith("| z")
    assert first["has_more"] is True
    assert [s["session_id"] for s in second["items"]] == ["a"]
    assert second["has_more"] is False
    seen = {s["session_id"] for s in first["items"] + second["items"]}
    assert seen == {s["session_id"] for s in full["items"]}
