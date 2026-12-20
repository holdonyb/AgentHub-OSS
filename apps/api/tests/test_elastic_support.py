"""Shared fixtures for the elastic runtime tests.

Everything runs against a temporary SQLite database, synthetic accounts and
the in-memory ``LocalCloudProvider``. ``Machine`` plays the part of a runtime
machine and its Worker strictly through the public HTTP API, the same way the
boot script and the Worker process do on a real machine.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import secrets
import time
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import assistant_execution, cloud_runtime
from app.cloud_runtime_local import LocalCloudProvider
from app.core.config import Settings
from app.core.deps import CSRF_COOKIE, SESSION_COOKIE
from app.core.security import hash_token
from app.models import CloudRuntimeLease, SessionToken, SpaceMembership, User, Worker, utcnow
from conftest import auth_headers, bootstrap_owner

ENROLL_PATH = "/api/assistant/cloud-runtime/boot/enroll"


async def _idle_loop(app, stop) -> None:
    await stop.wait()


def _environment(tmp_path, monkeypatch) -> None:
    database = tmp_path / "agenthub-test.db"
    values = {
        "AGENTHUB_DATABASE_URL": f"sqlite+pysqlite:///{database.as_posix()}",
        "AGENTHUB_BOOTSTRAP_TOKEN": "bootstrap-test-token",
        "AGENTHUB_WORKER_REGISTRATION_TOKEN": "worker-register-test-token",
        "AGENTHUB_COOKIE_SECURE": "false",
        "AGENTHUB_RATE_LIMIT_ENABLED": "true",
        "AGENTHUB_LOGIN_RATE_LIMIT_COUNT": "50",
        "AGENTHUB_LOGIN_RATE_LIMIT_WINDOW_SECONDS": "60",
        "AGENTHUB_TRUSTED_PROXY_IPS": '["testclient"]',
        "AGENTHUB_FILE_TRANSFER_DIR": str(tmp_path / "transfers"),
        "AGENTHUB_CLOUD_RUNTIME_ENABLED": "true",
        "AGENTHUB_CLOUD_RUNTIME_PROJECT_ID": "project-test",
        "AGENTHUB_CLOUD_RUNTIME_PUBLIC_BASE_URL": "https://agenthub.test",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)


@dataclass
class Member:
    client: TestClient
    auth: dict[str, Any]
    headers: dict[str, str]

    @property
    def space_id(self) -> str:
        return self.auth["space"]["space_id"]

    @property
    def user_id(self) -> str:
        return self.auth["user"]["id"]

    def thread(self) -> str:
        response = self.client.post("/api/assistant/threads", headers=self.headers, json={})
        assert response.status_code == 200, response.text
        return response.json()["thread_id"]

    def send(self, thread_id: str, *, request_key: str = "request-1", text: str = "请总结今天的进展",
             cloud: bool = True, **changes: Any):
        body: dict[str, Any] = {"request_key": request_key, "text": text, **changes}
        if cloud:
            body.setdefault("cloud_runtime", {"profile": "default"})
        return self.client.post(f"/api/assistant/threads/{thread_id}/turns", headers=self.headers, json=body)

    def read(self, thread_id: str):
        return self.client.get(f"/api/assistant/threads/{thread_id}", headers=self.headers)

    def last_turn(self, thread_id: str) -> dict[str, Any]:
        response = self.read(thread_id)
        assert response.status_code == 200, response.text
        return response.json()["turns"][-1]

    def runtimes(self) -> list[dict[str, Any]]:
        response = self.client.get("/api/assistant/runtimes", headers=self.headers)
        assert response.status_code == 200, response.text
        return response.json()["items"]

    def runtime(self) -> dict[str, Any]:
        return next(item for item in self.runtimes() if item["billing_source"] == "team_cloud_runtime")

    def stop(self):
        return self.client.post("/api/assistant/cloud-runtime/stop", headers=self.headers, json={"profile": "default"})


class Elastic:
    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.app = client.app
        self.settings = client.app.state.settings
        self.provider: LocalCloudProvider = client.app.state.cloud_runtime_provider

    def db(self):
        return self.app.state.SessionLocal()

    def owner(self, email: str = "owner@example.com") -> Member:
        auth = bootstrap_owner(self.client, email)
        return Member(self.client, auth, auth_headers(auth))

    def member(self, owner: Member, email: str, role: str = "operator") -> Member:
        token, csrf = f"session-{uuid4().hex}", f"csrf-{uuid4().hex}"
        with self.db() as db:
            user = User(email=email, password_hash="unused", role=role)
            db.add(user)
            db.flush()
            db.add(SpaceMembership(space_id=owner.space_id, user_id=user.id, role=role))
            db.add(SessionToken(user_id=user.id, token_hash=hash_token(token), csrf_hash=hash_token(csrf)))
            db.commit()
            user_id = user.id
        client = TestClient(self.app)
        client.cookies.set(SESSION_COOKIE, token)
        client.cookies.set(CSRF_COOKIE, csrf)
        auth = {"user": {"id": user_id}, "space": {"space_id": owner.space_id}, "csrf_token": csrf}
        return Member(client, auth, {"X-CSRF-Token": csrf, "X-AgentHub-Space": owner.space_id})

    def reconcile(self, passes: int = 1) -> int:
        converging = 0
        for _ in range(passes):
            converging = cloud_runtime.reconcile_due_leases(
                self.app.state.SessionLocal, settings=self.settings, provider=self.provider)
        return converging

    def resume(self) -> int:
        return assistant_execution.resume_pending_cloud_turns(self.app)

    def advance(self) -> None:
        assistant_execution.tick(self.app)

    def lease(self, member: Member) -> CloudRuntimeLease | None:
        with self.db() as db:
            return cloud_runtime.lease_for(db, member.space_id, member.user_id, "default")

    def update_lease(self, member: Member, **values: Any) -> None:
        with self.db() as db:
            lease = cloud_runtime.lease_for(db, member.space_id, member.user_id, "default")
            for name, value in values.items():
                setattr(lease, name, value)
            db.commit()

    def lease_count(self) -> int:
        with self.db() as db:
            return db.query(CloudRuntimeLease).count()

    def age_heartbeat(self, machine: "Machine", seconds: float) -> None:
        with self.db() as db:
            worker = db.query(Worker).filter(Worker.worker_id == machine.worker_id).one()
            worker.last_heartbeat_at = utcnow() - _seconds(seconds)
            db.commit()

    def bring_up(self, member: Member) -> "Machine":
        """Create the member's machine, boot it and let the waiting turn reach it."""
        self.reconcile()
        machine = Machine(self, self.lease(member))
        machine.boot()
        self.resume()
        return machine

    def idle_out(self, member: Member) -> None:
        self.update_lease(member, idle_deadline=utcnow() - _seconds(1))
        self.reconcile(2)

    def expire_retention(self, member: Member) -> None:
        self.update_lease(member, retention_deadline=utcnow() - _seconds(1))
        self.reconcile(2)

    def wait_for(self, probe, timeout: float = 15.0, interval: float = 0.1):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = probe()
            if value:
                return value
            time.sleep(interval)
        raise AssertionError("The expected state was not reached in time")


def _seconds(value: float):
    from datetime import timedelta

    return timedelta(seconds=value)


class Machine:
    def __init__(self, env: Elastic, lease: CloudRuntimeLease) -> None:
        self.env = env
        self.name = lease.provider_instance_name
        self.worker_id = lease.worker_id
        self.backend = lease.backend
        self.token = f"ahw_{secrets.token_hex(24)}"
        self.http = TestClient(env.app)

    @property
    def _bearer(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    def exchange(self, secret: str | None = None):
        secret = secret or secrets.token_hex(32)
        self.env.provider.publish(self.name, "enroll-proof", hashlib.sha256(secret.encode()).hexdigest())
        return self.http.post(ENROLL_PATH, json={"instance": self.name, "worker_id": self.worker_id, "proof": secret})

    def enroll(self, enrollment_token: str, worker_id: str | None = None):
        return self.http.post("/api/worker/enroll", json={
            "worker_id": worker_id or self.worker_id,
            "machine_name": self.name,
            "os": "linux",
            "connection_mode": "public_relay",
            "reachable_backends": [self.backend],
            "workspace_roots": ["/workspace"],
            "capabilities": {self.backend: True, "assistant_inference_v1": True},
            "worker_token": self.token,
            "enrollment_token": enrollment_token,
        })

    def boot(self) -> None:
        exchanged = self.exchange()
        assert exchanged.status_code == 200, exchanged.text
        enrolled = self.enroll(exchanged.json()["enrollment_token"])
        assert enrolled.status_code == 200, enrolled.text

    def heartbeat(self):
        return self.http.post("/api/worker/heartbeat", headers=self._bearer, json={"status": "online"})

    def _claim(self):
        return self.http.post("/api/worker/jobs/claim", headers=self._bearer, json={"worker_id": self.worker_id})

    def claim_status(self) -> int:
        return self._claim().status_code

    def claim(self) -> dict[str, Any] | None:
        response = self._claim()
        if response.status_code == 204:
            return None
        assert response.status_code == 200, response.text
        return response.json()["job"]

    def complete(self, job: dict[str, Any], message: str | dict[str, Any]) -> None:
        if isinstance(message, str):
            message = {"role": "assistant", "content": message}
        response = self.http.post(
            f"/api/worker/jobs/{job['job_id']}/complete",
            headers=self._bearer,
            json={"worker_id": self.worker_id, "result_text": json.dumps({"message": message}, ensure_ascii=False)},
        )
        assert response.status_code == 200, response.text

    def answer(self, content: str) -> None:
        job = self.claim()
        assert job is not None
        self.complete(job, content)
        self.env.advance()


def build_app(tmp_path, monkeypatch, *, manual: bool = True):
    _environment(tmp_path, monkeypatch)
    from app.core.database import reset_database
    from app.factory import create_app

    if manual:
        monkeypatch.setattr("app.cloud_runtime_reaper.loop", _idle_loop)
        monkeypatch.setattr("app.assistant_execution.loop", _idle_loop)
    app = create_app(Settings())
    reset_database(app.state.db_engine)
    app.state.cloud_runtime_provider = LocalCloudProvider()
    return app


def _run(app):
    try:
        with TestClient(app) as client:
            yield Elastic(client)
    finally:
        app.state.db_engine.dispose()


@pytest.fixture
def elastic(tmp_path, monkeypatch):
    """Elastic runtime enabled, with reconciliation and turn recovery driven by the test."""
    yield from _run(build_app(tmp_path, monkeypatch))


@pytest.fixture
def hosted(tmp_path, monkeypatch):
    """Same as ``elastic`` with hosted mode on, so quota admission is enforced."""
    monkeypatch.setattr(cloud_runtime, "hosted_enabled", lambda settings: True)
    yield from _run(build_app(tmp_path, monkeypatch))


@pytest.fixture
def elastic_live(tmp_path, monkeypatch):
    """Elastic runtime enabled with the real background loops running."""
    app = build_app(tmp_path, monkeypatch, manual=False)
    app.state.cloud_runtime_poll_seconds = 0.2
    yield from _run(app)
