"""PostgreSQL concurrency, constraint, and migration verification for organization layer.

Skipped automatically unless AGENTHUB_TEST_POSTGRES_URL is set to an isolated
PostgreSQL test database URL (never a production database).
"""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text

from app.core.database import create_db_engine, reset_database
from app.core.resource_access import grant_project_creator
from app.factory import create_app
from app.models import WorkProject
from app.organization_models import OrganizationObjective, OrganizationRevision
from conftest import auth_headers, bootstrap_owner

POSTGRES_URL = os.getenv("AGENTHUB_TEST_POSTGRES_URL")
ROOT = Path(__file__).resolve().parents[3]

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="AGENTHUB_TEST_POSTGRES_URL is required for PostgreSQL organization tests",
)


@pytest.fixture()
def pg_team(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    assert POSTGRES_URL is not None
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", POSTGRES_URL)
    monkeypatch.setenv("AGENTHUB_BOOTSTRAP_TOKEN", "bootstrap-test-token")
    monkeypatch.setenv("AGENTHUB_WORKER_REGISTRATION_TOKEN", "worker-register-test-token")
    monkeypatch.setenv("AGENTHUB_COOKIE_SECURE", "false")
    monkeypatch.setenv("AGENTHUB_RATE_LIMIT_ENABLED", "false")
    monkeypatch.setenv("AGENTHUB_TRUSTED_PROXY_IPS", '["testclient"]')
    monkeypatch.setenv("AGENTHUB_FILE_TRANSFER_DIR", str(tmp_path / "transfers"))

    app = create_app()
    app.state.settings.organization_enabled = True
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as client_a:
            owner = bootstrap_owner(client_a, "pg-owner@example.com")
            headers_a = auth_headers(owner)
            people = [(client_a, headers_a, owner)]
            for idx in (1, 2):
                email = f"pg-member-{idx}@example.com"
                inv = client_a.post("/api/invites", headers=headers_a, json={"email": email, "role": "operator"})
                assert inv.status_code == 200, inv.text
                browser = TestClient(app)
                browser.__enter__()
                joined = browser.post("/api/invites/accept", json={
                    "invite_token": inv.json()["invite_token"],
                    "email": email,
                    "password": "Correct Horse Battery Staple 42",
                })
                assert joined.status_code == 200, joined.text
                people.append((browser, auth_headers(joined.json()), joined.json()))
            with app.state.SessionLocal() as db:
                for pid in ("pg-backend", "pg-frontend"):
                    project = WorkProject(
                        project_id=pid,
                        space_id=owner["space"]["space_id"],
                        name=pid,
                        created_by=owner["user"]["id"],
                    )
                    db.add(project)
                    db.flush()
                    for _, _, person in people:
                        grant_project_creator(db, project, person["user"]["id"])
                db.commit()
            try:
                yield app, people
            finally:
                for browser, _, _ in people[1:]:
                    browser.__exit__(None, None, None)
    finally:
        reset_database(app.state.db_engine)
        app.state.db_engine.dispose()


def test_postgres_concurrent_objective_edit_and_decision_supersede(pg_team):
    app, people = pg_team
    created = people[0][0].post("/api/organization/objectives", headers=people[0][1], json={
        "request_key": "pg-goal", "expected_version": 0, "title": "PG 并发测试",
        "description": "验证 PostgreSQL 并发锁与版本控制", "criteria": ["无丢失更新"],
        "project_ids": ["pg-backend", "pg-frontend"],
    })
    assert created.status_code == 200, created.text
    goal_id = created.json()["id"]

    def edit(idx: int):
        return people[idx][0].put(f"/api/organization/objectives/{goal_id}", headers=people[idx][1], json={
            "request_key": f"pg-edit-{idx}", "expected_version": 1, "title": f"成员 {idx} 更新",
            "description": "并发更新", "criteria": ["无丢失更新"], "project_ids": ["pg-backend", "pg-frontend"],
        })

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(edit, [1, 2]))
    assert sorted(r.status_code for r in results) == [200, 409]

    # Record a formal principle decision, then race two concurrent supersedes.
    d1 = people[0][0].post(f"/api/organization/objectives/{goal_id}/decisions", headers=people[0][1], json={
        "request_key": "pg-d1", "expected_version": 2, "kind": "principle", "note": "初版方案",
    })
    assert d1.status_code == 200, d1.text
    d1_id = d1.json()["id"]

    def supersede(idx: int):
        return people[idx][0].post(f"/api/organization/objectives/{goal_id}/decisions", headers=people[idx][1], json={
            "request_key": f"pg-sup-{idx}", "expected_version": 3, "kind": "supersede",
            "target_decision_id": d1_id, "note": f"成员 {idx} 替代方案",
        })

    with ThreadPoolExecutor(max_workers=2) as pool:
        sup_results = list(pool.map(supersede, [1, 2]))
    assert sorted(r.status_code for r in sup_results) == [200, 409]
    with app.state.SessionLocal() as db:
        assert db.get(OrganizationObjective, goal_id).version == 4
        assert db.query(OrganizationRevision).filter_by(entity_id=goal_id).count() == 4


def test_postgres_alembic_organization_upgrade_and_downgrade(monkeypatch: pytest.MonkeyPatch):
    assert POSTGRES_URL is not None
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", POSTGRES_URL)
    config = Config(str(ROOT / "apps/api/alembic.ini"))
    engine = create_db_engine(POSTGRES_URL)
    try:
        with engine.begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
        command.upgrade(config, "head")
        assert "organization_mandates" in inspect(engine).get_table_names()
        command.downgrade(config, "0027_shared_skills")
        assert "organization_objectives" not in inspect(engine).get_table_names()
        command.upgrade(config, "head")
    finally:
        engine.dispose()
