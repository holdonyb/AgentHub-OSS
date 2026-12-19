from __future__ import annotations

from datetime import timedelta

from app.cloud_runtime import ProviderInstance, get_or_create_lease, reap_expired_leases, reconcile_lease
from app.core.config import Settings
from app.models import CloudRuntimeLease, utcnow


def _headers(auth):
    return {"X-CSRF-Token": auth["csrf_token"], "X-AgentHub-Space": auth["space"]["space_id"]}


class FakeProvider:
    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self.state = "PROVISIONING"

    def create(self, *, name, worker_id, enrollment_token, settings):
        self.calls.append(("create", name))
        self.state = "RUNNING"
        return ProviderInstance(name=name, state=self.state, address="34.1.2.3")

    def start(self, *, name, settings):
        self.calls.append(("start", name))
        self.state = "RUNNING"
        return ProviderInstance(name=name, state=self.state)

    def stop(self, *, name, settings):
        self.calls.append(("stop", name))
        self.state = "TERMINATED"
        return ProviderInstance(name=name, state=self.state)

    def delete(self, *, name, settings):
        self.calls.append(("delete", name))
        self.state = "DELETED"
        return ProviderInstance(name=name, state=self.state)

    def inspect(self, *, name, settings):
        self.calls.append(("inspect", name))
        return ProviderInstance(name=name, state=self.state)


def _settings() -> Settings:
    return Settings(
        environment="test",
        database_url="sqlite+pysqlite:///:memory:",
        bootstrap_token="bootstrap-test-token",
        cookie_secure=False,
        cloud_runtime_enabled=True,
        cloud_runtime_project_id="project-test",
        cloud_runtime_public_base_url="https://agenthub.test",
    )


def test_lease_is_idempotent_and_reclaims_stopped_machine(client, monkeypatch):
    response = client.post("/api/auth/bootstrap", json={"bootstrap_token": "bootstrap-test-token", "email": "owner@example.com", "password": "Correct Horse Battery Staple 42"})
    assert response.status_code == 200, response.text
    auth = response.json()
    headers = _headers(auth)
    app = client.app
    with app.state.SessionLocal() as db:
        settings = _settings()
        lease = get_or_create_lease(db, space_id=auth["space"]["space_id"], user_id=auth["user"]["id"], profile="default", backend="codex", settings=settings)
        same = get_or_create_lease(db, space_id=lease.space_id, user_id=lease.user_id, profile="default", backend="codex", settings=settings)
        assert lease.id == same.id
        provider = FakeProvider()
        reconcile_lease(db, lease, settings=settings, actor_id=auth["user"]["id"], provider=provider)
        assert provider.calls[0][0] == "create"
        assert lease.lifecycle_state == "provisioning"
        lease.idle_deadline = utcnow() - timedelta(seconds=1)
        lease.retention_deadline = utcnow() + timedelta(hours=2)
        lease.lifecycle_state = "ready"
        db.commit()
        assert reap_expired_leases(db, settings=settings, provider=provider) == 1
        db.refresh(lease)
        assert lease.lifecycle_state == "stopped"
        lease.retention_deadline = utcnow() - timedelta(seconds=1)
        db.commit()
        assert reap_expired_leases(db, settings=settings, provider=provider) == 1
        db.refresh(lease)
        assert lease.lifecycle_state == "deleted"
        assert [call[0] for call in provider.calls] == ["create", "stop", "delete"]


def test_deleted_provider_instance_is_reprovisioned_with_new_worker_identity(client):
    response = client.post("/api/auth/bootstrap", json={"bootstrap_token": "bootstrap-test-token", "email": "reprovision@example.com", "password": "Correct Horse Battery Staple 42"})
    assert response.status_code == 200, response.text
    auth = response.json()
    app = client.app
    with app.state.SessionLocal() as db:
        settings = _settings()
        lease = get_or_create_lease(db, space_id=auth["space"]["space_id"], user_id=auth["user"]["id"], profile="default", backend="codex", settings=settings)
        provider = FakeProvider()
        reconcile_lease(db, lease, settings=settings, actor_id=auth["user"]["id"], provider=provider)
        old_worker_id = lease.worker_id
        lease.lifecycle_state = "ready"
        db.commit()
        provider.state = "DELETED"
        reconcile_lease(db, lease, settings=settings, actor_id=auth["user"]["id"], provider=provider)
        assert lease.worker_id != old_worker_id
        assert [call[0] for call in provider.calls] == ["create", "inspect", "create"]


def test_provisioning_lease_is_deleted_after_startup_timeout(client):
    response = client.post("/api/auth/bootstrap", json={"bootstrap_token": "bootstrap-test-token", "email": "timeout@example.com", "password": "Correct Horse Battery Staple 42"})
    assert response.status_code == 200, response.text
    auth = response.json()
    with client.app.state.SessionLocal() as db:
        settings = _settings().model_copy(update={"cloud_runtime_provision_timeout_seconds": 60})
        lease = get_or_create_lease(db, space_id=auth["space"]["space_id"], user_id=auth["user"]["id"], profile="default", backend="codex", settings=settings)
        lease.lifecycle_state = "provisioning"
        lease.last_activity_at = utcnow() - timedelta(minutes=2)
        lease.retention_deadline = utcnow() + timedelta(hours=2)
        db.commit()
        provider = FakeProvider()
        assert reap_expired_leases(db, settings=settings, provider=provider) == 1
        db.refresh(lease)
        assert lease.lifecycle_state == "deleted"
        assert lease.last_error == "Cloud runtime provisioning timed out"
        assert [call[0] for call in provider.calls] == ["delete"]
