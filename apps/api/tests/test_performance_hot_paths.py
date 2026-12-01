"""Quantified SQL query-count, write-lock, and latency benchmark for hot read paths.

Seeds a realistic workspace (40 sessions, 300 timeline items, 600 historical jobs,
20 permissions, 30 notifications, 12 org objectives, 12 responsibilities, 12 projects)
and verifies that hot polling and detail endpoints stay strictly within bounded SQL
budgets with zero write locks on read endpoints.
"""
from __future__ import annotations

import os
import time
from contextlib import contextmanager
from datetime import timedelta

from sqlalchemy import event

from app.core.json import dumps_json
from app.core.resource_access import grant_project_creator, grant_worker_creator
from app.models import (
    AgentPermission,
    AgentSession,
    AgentTimeline,
    Job,
    NotificationRecord,
    Worker,
    WorkProject,
    utcnow,
)
from app.organization_models import (
    OrganizationAssignment,
    OrganizationDecision,
    OrganizationObjective,
    OrganizationResponsibility,
    OrganizationSettings,
)
from conftest import auth_headers, bootstrap_owner


@contextmanager
def count_sql(engine):
    stats = {"queries": 0, "writes": 0, "statements": []}

    def _before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        stats["queries"] += 1
        head = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else ""
        if head in {"INSERT", "UPDATE", "DELETE"}:
            stats["writes"] += 1
        stats["statements"].append(head)

    event.listen(engine, "before_cursor_execute", _before_cursor_execute)
    t0 = time.perf_counter()
    try:
        yield stats
    finally:
        stats["ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        event.remove(engine, "before_cursor_execute", _before_cursor_execute)


def _seed_realistic_workspace(client):
    app = client.app
    app.state.settings.organization_enabled = True
    app.state.settings.rate_limit_enabled = False
    owner = bootstrap_owner(client, "perf-owner@example.com")
    headers = auth_headers(owner)
    space_id = owner["space"]["space_id"]
    user_id = owner["user"]["id"]
    now = utcnow()

    with app.state.SessionLocal() as db:
        worker = Worker(
            worker_id="perf-worker-1",
            space_id=space_id,
            machine_name="Perf Workstation",
            os="windows",
            token_hash="perf-hash",
            reachable_backends_json='["codex","claude"]',
            capabilities_json='{"assistant_inference_v1":true}',
            status="online",
            last_heartbeat_at=now,
        )
        db.add(worker)
        db.flush()
        grant_worker_creator(db, worker, user_id)

        project_ids = []
        for idx in range(12):
            pid = f"perf-proj-{idx:02d}"
            project_ids.append(pid)
            proj = WorkProject(project_id=pid, space_id=space_id, name=f"Project {idx}", created_by=user_id)
            db.add(proj)
            db.flush()
            grant_project_creator(db, proj, user_id)

        # 40 sessions across 20 distinct roots
        session_ids = []
        for idx in range(40):
            sid = f"perf-sess-{idx:03d}"
            session_ids.append(sid)
            db.add(AgentSession(
                session_id=sid,
                space_id=space_id,
                worker_id="perf-worker-1",
                backend="codex" if idx % 2 == 0 else "claude",
                workspace_root=f"E:/PerfWork/repo-{idx % 20:02d}",
                project_name=f"repo-{idx % 20:02d}",
                namespace="default",
                mode="direct_reply",
                runtime_session_ref=f"codex/{sid}",
                status="ready",
                title=f"Session {idx}",
                last_activity_at=now - timedelta(minutes=idx),
                updated_at=now - timedelta(minutes=idx),
            ))
        db.flush()

        active_sid = session_ids[0]
        # 300 timeline items in active session
        for seq in range(1, 301):
            db.add(AgentTimeline(
                space_id=space_id,
                session_id=active_sid,
                seq=seq,
                role="assistant" if seq % 2 == 0 else "user",
                item_type="message",
                text=f"Message line {seq}: " + ("verification payload text " * 12),
                payload_json="{}",
                created_at=now - timedelta(seconds=301 - seq),
                updated_at=now - timedelta(seconds=301 - seq),
            ))

        # 600 historical jobs across sessions
        for idx in range(600):
            sid = session_ids[idx % len(session_ids)]
            db.add(Job(
                space_id=space_id,
                kind="session_input",
                worker_id="perf-worker-1",
                backend="codex",
                target_session_id=sid,
                workspace_root=f"E:/PerfWork/repo-{(idx % len(session_ids)) % 20:02d}",
                status="succeeded",
                payload_json=dumps_json({"prompt": f"run {idx}"}),
                result_text="ok",
                created_by=user_id,
                created_at=now - timedelta(seconds=600 - idx),
                updated_at=now - timedelta(seconds=600 - idx),
            ))

        # 20 permissions + 30 notifications
        for idx in range(20):
            db.add(AgentPermission(
                permission_id=f"perf-perm-{idx:02d}",
                space_id=space_id,
                session_id=session_ids[idx % 10],
                worker_id="perf-worker-1",
                backend="codex",
                kind="question",
                title=f"Approve step {idx}",
                description="Waiting for confirmation",
                status="pending" if idx < 5 else "resolved",
                created_at=now - timedelta(minutes=idx),
            ))
        for idx in range(30):
            db.add(NotificationRecord(
                space_id=space_id,
                recipient_user_id=user_id,
                transition_key=f"perf:notif:{idx}",
                notification_type="completion",
                source_type="job",
                source_id=f"job-{idx}",
                session_id=session_ids[idx % 10],
                title=f"Update {idx}",
                body="Open session to view result.",
                severity="info",
            ))

        # Organization: 12 objectives, 12 responsibilities, assignments & decisions
        db.add(OrganizationSettings(space_id=space_id, state="running", purpose="Perf Org", version=1))
        obj_ids = []
        for idx in range(12):
            obj = OrganizationObjective(
                space_id=space_id,
                title=f"Objective {idx}",
                description="Shared cross-project objective",
                criteria_json=dumps_json(["Criterion A", "Criterion B"]),
                project_ids_json=dumps_json([project_ids[idx % len(project_ids)], project_ids[(idx + 1) % len(project_ids)]]),
                state="active",
                version=1,
                content_version=1,
                created_by=user_id,
            )
            db.add(obj)
            db.flush()
            obj_ids.append(obj.id)
            db.add(OrganizationDecision(
                space_id=space_id,
                objective_id=obj.id,
                objective_version=1,
                kind="principle",
                note=f"Formal decision for objective {idx}",
                sources_json="[]",
                created_by=user_id,
            ))

            resp = OrganizationResponsibility(
                space_id=space_id,
                title=f"Responsibility {idx}",
                description="Owns deliverables",
                project_ids_json=dumps_json([project_ids[idx % len(project_ids)]]),
                state="active",
                version=1,
                created_by=user_id,
            )
            db.add(resp)
            db.flush()
            db.add(OrganizationAssignment(
                space_id=space_id,
                responsibility_id=resp.id,
                user_id=user_id,
                checkpoint="On track",
                responsibility_version=1,
                authorization_json="{}",
                state="active",
                created_by=user_id,
            ))
        db.commit()
    return headers, active_sid, obj_ids[0]


def test_hot_read_paths_stay_within_sql_and_write_lock_budgets(client):
    headers, active_sid, obj_id = _seed_realistic_workspace(client)
    engine = client.app.state.db_engine
    measure_only = os.getenv("AGENTHUB_PERF_BASELINE_ONLY") == "1"

    # Budgets include cookie/session auth middleware (~5-6 base queries) and
    # enforce a 10x-25x drop vs the pre-D1a baseline (136-405 queries/request).
    routes = [
        ("sessions", "/api/sessions", 22, 0),
        ("sync_inbox", "/api/sync/inbox", 18, 0),
        ("sync_session", f"/api/sync/session/{active_sid}", 30, 0),
        ("timeline", f"/api/sessions/{active_sid}/timeline?limit=100", 18, 0),
        ("jobs_by_session", f"/api/jobs?session_id={active_sid}&limit=20", 26, 0),
        ("notifications", "/api/notifications?limit=50", 22, 0),
        ("org_overview", "/api/organization", 22, 0),
        ("org_detail", f"/api/organization/objectives/{obj_id}", 28, 0),
        ("sync_status", f"/api/sync/status?selected_session_id={active_sid}", 34, 0),
    ]

    report = {}
    for name, url, max_queries, max_writes in routes:
        with count_sql(engine) as stats:
            resp = client.get(url, headers=headers)
        assert resp.status_code == 200, f"{name}: {resp.status_code} {resp.text}"
        report[name] = (stats["queries"], stats["writes"], stats["ms"])

    summary = " | ".join(f"{k}: {q}q/{w}w/{ms}ms" for k, (q, w, ms) in report.items())
    print("\n[PERF_HOT_PATHS] " + summary)
    if measure_only:
        return

    for name, _, max_queries, max_writes in routes:
        q, w, ms = report[name]
        assert w <= max_writes, f"{name} executed {w} write queries on GET (max {max_writes}) [{summary}]"
        assert q <= max_queries, f"{name} executed {q} SQL queries (max {max_queries}) [{summary}]"


def test_session_sync_and_sync_status_share_identical_timeline_digest(client):
    headers, active_sid, _ = _seed_realistic_workspace(client)
    sync_sess = client.get(f"/api/sync/session/{active_sid}", headers=headers)
    sync_stat = client.get(f"/api/sync/status?selected_session_id={active_sid}", headers=headers)
    assert sync_sess.status_code == 200
    assert sync_stat.status_code == 200
    digest_before = sync_sess.json()["timeline_digest"]
    assert digest_before
    assert digest_before == sync_stat.json()["selected_timeline_digest"]

    # Mutating an older row's status without changing text length must update both digests identically.
    with client.app.state.SessionLocal() as db:
        row = db.query(AgentTimeline).filter(
            AgentTimeline.session_id == active_sid,
            AgentTimeline.seq == 1,
        ).one()
        row.status = "edited"
        db.commit()

    sync_sess_after = client.get(f"/api/sync/session/{active_sid}", headers=headers)
    sync_stat_after = client.get(f"/api/sync/status?selected_session_id={active_sid}", headers=headers)
    digest_after = sync_sess_after.json()["timeline_digest"]
    assert digest_after != digest_before
    assert digest_after == sync_stat_after.json()["selected_timeline_digest"]
