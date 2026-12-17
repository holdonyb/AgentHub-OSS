from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient


ROOT = Path(__file__).resolve().parents[3]
API_ROOT = ROOT / "apps" / "api"
sys.path.insert(0, str(API_ROOT))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "packages" / "protocol"))
sys.path.insert(0, str(ROOT / "workers" / "shared"))
sys.path.insert(0, str(ROOT / "workers" / "local-windows"))
sys.path.insert(0, str(ROOT / "workers" / "local-linux"))


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    db_path = tmp_path / "agenthub-test.db"
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", f"sqlite+pysqlite:///{db_path.as_posix()}")
    monkeypatch.setenv("AGENTHUB_BOOTSTRAP_TOKEN", "bootstrap-test-token")
    monkeypatch.setenv("AGENTHUB_WORKER_REGISTRATION_TOKEN", "worker-register-test-token")
    monkeypatch.setenv("AGENTHUB_COOKIE_SECURE", "false")
    monkeypatch.setenv("AGENTHUB_RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("AGENTHUB_LOGIN_RATE_LIMIT_COUNT", "3")
    monkeypatch.setenv("AGENTHUB_LOGIN_RATE_LIMIT_WINDOW_SECONDS", "60")
    monkeypatch.setenv("AGENTHUB_TRUSTED_PROXY_IPS", '["testclient"]')
    monkeypatch.setenv("AGENTHUB_FILE_TRANSFER_DIR", str(tmp_path / "transfers"))

    from app.core.database import reset_database
    from app.factory import create_app

    app = create_app()
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.state.db_engine.dispose()


def bootstrap_owner(client: TestClient, email: str = "owner@example.com") -> dict[str, Any]:
    response = client.post(
        "/api/auth/bootstrap",
        json={
            "bootstrap_token": "bootstrap-test-token",
            "email": email,
            "password": "Correct Horse Battery Staple 42",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def login(client: TestClient, email: str = "owner@example.com") -> dict[str, Any]:
    response = client.post(
        "/api/auth/login",
        json={"email": email, "password": "Correct Horse Battery Staple 42"},
    )
    assert response.status_code == 200, response.text
    return response.json()


def auth_headers(auth_response: dict[str, Any]) -> dict[str, str]:
    headers = {"X-CSRF-Token": auth_response["csrf_token"]}
    space = auth_response.get("space")
    if isinstance(space, dict) and space.get("space_id"):
        headers["X-AgentHub-Space"] = str(space["space_id"])
    return headers


def create_worker(client: TestClient, worker_id: str = "win-main") -> dict[str, Any]:
    response = client.post(
        "/api/workers/register",
        headers={"Authorization": "Bearer worker-register-test-token"},
        json={
            "worker_id": worker_id,
            "machine_name": "DevBox",
            "os": "windows",
            "reachable_backends": ["codex", "claude"],
            "workspace_roots": ["E:/work"],
            "capabilities": {"psmux": True},
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def isolated_schema_metadata():
    """Keep PostgreSQL ALTER DDL side effects off the shared ORM metadata."""
    from sqlalchemy import MetaData
    from app.core.database import Base

    metadata = MetaData()
    for table in Base.metadata.tables.values():
        table.to_metadata(metadata)
    return metadata


def drop_tables_after_work_graph_baseline(engine) -> None:
    """Remove later empty tables before stamping an ORM fixture as 0008/0010.

    Reverse metadata order keeps new later tables (including external protocol
    tables) from silently introducing FKs into the historical migration fence.
    """
    from sqlalchemy import text
    metadata = isolated_schema_metadata()
    baseline = {
        "users", "spaces", "space_memberships", "setting_entries", "worker_enrollments", "invites",
        "session_tokens", "access_tokens", "workers", "agent_sessions", "agent_timeline", "agent_permissions",
        "jobs", "agent_tasks", "agent_task_executions", "agent_artifacts", "events", "schedules",
        "agent_secrets", "notification_records", "push_devices", "notification_deliveries", "file_transfers",
        "provider_snapshots", "memories",
    }
    # Runtime and Work Graph V2 tables are the structures under test. Later Work
    # controls/leases and all other later protocol families must be absent.
    baseline.update(name for name in metadata.tables if name.startswith("runtime_"))
    baseline.update({"work_projects", "work_task_heads", "work_task_revisions", "work_task_relations", "work_runs",
        "work_steps", "work_step_dependencies", "work_execution_links", "work_checkpoints", "work_handoffs",
        "work_handoff_receipts", "work_review_decisions", "work_artifact_evidence", "work_artifact_verifications",
        "work_mutation_receipts", "work_adoption_runs", "work_adoption_items", "work_shadow_comparisons"})
    with engine.begin() as connection:
        for table in reversed(metadata.sorted_tables):
            if table.name not in baseline:
                connection.execute(text(f'DROP TABLE IF EXISTS "{table.name}"'))


@pytest.fixture
def isolated_postgres_url():
    """Give each schema-changing test a private database, including non-ORM objects.

    Dropping SQLAlchemy metadata alone leaves the changelog staging table and
    functions. Those objects change the empty-database Alembic bootstrap path.
    Never reset the database named by the operator.
    """
    import os
    from uuid import uuid4

    import psycopg
    from psycopg import sql
    from sqlalchemy.engine import make_url

    setting = os.getenv("AGENTHUB_TEST_POSTGRES_URL", "").strip()
    if not setting:
        pytest.skip("AGENTHUB_TEST_POSTGRES_URL is required for PostgreSQL integration tests")
    admin = make_url(setting)
    if admin.get_backend_name() != "postgresql":
        raise ValueError("A PostgreSQL test server is required")
    admin_dsn = admin.set(drivername="postgresql").render_as_string(hide_password=False)
    name = "agenthub_test_" + uuid4().hex
    identifier = sql.Identifier(name)
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {} ENCODING 'UTF8' TEMPLATE template0").format(identifier))
        try:
            yield admin.set(drivername="postgresql+psycopg", database=name).render_as_string(hide_password=False)
        finally:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(identifier))
