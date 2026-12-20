from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import cloud_runtime, cloud_runtime_reaper
from app.cloud_runtime import ProviderInstance
from app.cloud_runtime_local import LocalCloudProvider
from app.models import CloudRuntimeLease
from conftest import auth_headers, bootstrap_owner, login
from test_elastic_support import Member, elastic  # noqa: F401


def _lease(**values) -> CloudRuntimeLease:
    defaults = dict(id="cld_0123456789abcdef0123456789abcdef", space_id="space", user_id="user", profile="default",
                    provider="gcp", provider_instance_name="ah-0123456789abcdef01", zone="us-central1-a",
                    machine_type="e2-small", worker_id="cloud-0123456789abcdef0123", backend="codex")
    return CloudRuntimeLease(**{**defaults, **values})


def test_signup_login_and_browsing_never_touch_the_cloud(elastic):
    elastic.owner()
    session = login(elastic.client)
    owner = Member(elastic.client, session, auth_headers(session))
    thread = owner.thread()
    assert owner.read(thread).status_code == 200
    assert owner.client.get("/api/assistant/threads", headers=owner.headers).status_code == 200
    runtime = owner.runtime()
    assert runtime["status"] == "available"
    assert runtime["cloud_runtime"] == {"profile": "default", "lifecycle_state": "available"}
    status = owner.client.get("/api/assistant/cloud-runtime", headers=owner.headers)
    assert status.json() == {"enabled": True, "lease": None}
    assert owner.stop().json() == {"ok": True, "lease": None}

    assert elastic.reconcile(3) == 0
    assert elastic.resume() == 0
    assert elastic.provider.calls == []
    assert elastic.lease_count() == 0


def test_self_hosted_mode_keeps_the_cloud_runtime_off(client):
    owner = bootstrap_owner(client)
    headers = auth_headers(owner)
    thread = client.post("/api/assistant/threads", headers=headers, json={}).json()["thread_id"]
    refused = client.post(f"/api/assistant/threads/{thread}/turns", headers=headers,
                          json={"request_key": "request-1", "text": "你好", "cloud_runtime": {"profile": "default"}})
    assert refused.status_code == 503
    assert refused.json()["detail"]["code"] == "CLOUD_RUNTIME_DISABLED"
    listing = client.get("/api/assistant/runtimes", headers=headers).json()
    assert listing["cloud_runtime_available"] is False
    assert all(item["billing_source"] != "team_cloud_runtime" for item in listing["items"])
    enrollment = client.post("/api/assistant/cloud-runtime/boot/enroll",
                             json={"instance": "ah-0123456789abcdef01", "worker_id": "cloud-0123", "proof": "0" * 64})
    assert enrollment.status_code == 403

    provider = LocalCloudProvider()
    assert cloud_runtime.reconcile_due_leases(
        client.app.state.SessionLocal, settings=client.app.state.settings, provider=provider) == 0
    assert provider.calls == []
    with client.app.state.SessionLocal() as db:
        assert db.query(CloudRuntimeLease).count() == 0


def test_request_validation_accepts_only_known_profiles_and_backends(elastic):
    settings = elastic.settings
    assert cloud_runtime.resolve_request(settings, profile="default", backend="") == {"profile": "default", "backend": "codex"}
    assert cloud_runtime.resolve_request(settings, profile="default", backend="claude")["backend"] == "claude"
    for profile, backend, code in (("gpu", "", "CLOUD_RUNTIME_PROFILE_UNSUPPORTED"),
                                   ("default", "gemini", "CLOUD_RUNTIME_BACKEND_UNSUPPORTED")):
        with pytest.raises(HTTPException) as error:
            cloud_runtime.resolve_request(settings, profile=profile, backend=backend)
        assert error.value.status_code == 422
        assert error.value.detail["code"] == code


def test_ownership_requires_the_labels_of_this_lease_and_generation():
    lease = _lease()
    labels = cloud_runtime.instance_labels(lease)
    assert labels == {"managed-by": "agenthub", "agenthub-runtime": "elastic",
                      "agenthub-lease": "cld_0123456789abcdef0123456789abcdef",
                      "agenthub-worker": "cloud-0123456789abcdef0123"}

    def owner_of(**changes):
        instance = ProviderInstance(name=lease.provider_instance_name, state="RUNNING", instance_id="42",
                                    labels={**labels, **changes})
        return cloud_runtime._ownership(lease, instance)

    assert owner_of() == "current"
    assert owner_of(**{"agenthub-worker": "cloud-older"}) == "stale"
    assert owner_of(**{"agenthub-lease": "cld_another"}) == "foreign"
    assert owner_of(**{"managed-by": "someone"}) == "foreign"
    unlabelled = ProviderInstance(name=lease.provider_instance_name, state="RUNNING")
    assert cloud_runtime._ownership(lease, unlabelled) == "foreign"

    legacy = ProviderInstance(name=lease.provider_instance_name, state="RUNNING",
                              labels={"managed-by": "agenthub", "agenthub-runtime": "elastic",
                                      "worker-id": "cloud-0123456789abcdef0123"})
    assert cloud_runtime._ownership(lease, legacy) == "current"

    lease.provider_instance_url = "gcp://us-central1-a/ah-0123456789abcdef01#42"
    assert owner_of() == "current"
    replaced = ProviderInstance(name=lease.provider_instance_name, state="RUNNING", instance_id="43", labels=labels)
    assert cloud_runtime._ownership(lease, replaced) == "foreign"


def test_single_flight_claim_excludes_other_processes_until_it_expires(elastic):
    owner = elastic.owner()
    assert owner.send(owner.thread()).status_code == 200
    lease_id = elastic.lease(owner).id
    sessions, settings = elastic.app.state.SessionLocal, elastic.settings

    token = cloud_runtime._claim(sessions, lease_id, settings)
    assert token is not None
    assert cloud_runtime._claim(sessions, lease_id, settings) is None
    assert cloud_runtime.reconcile_lease(sessions, lease_id, settings=settings, provider=elastic.provider) == "busy"
    assert elastic.provider.calls == []

    with elastic.db() as db:
        assert cloud_runtime._locked(db, lease_id, "rc:someone-else:0") is None
    cloud_runtime._release(sessions, lease_id, "rc:someone-else:0")
    assert cloud_runtime._claim(sessions, lease_id, settings) is None

    cloud_runtime._release(sessions, lease_id, token)
    assert elastic.lease(owner).operation_id is None

    for abandoned in (f"rc:crashed:{int(time.time()) - 1}", "operation-1700000000000-legacy"):
        elastic.update_lease(owner, operation_id=abandoned)
        takeover = cloud_runtime._claim(sessions, lease_id, settings)
        assert takeover is not None and takeover != abandoned
        cloud_runtime._release(sessions, lease_id, takeover)


def test_reaper_loop_keeps_provider_work_off_the_event_loop_and_wakes_on_demand(monkeypatch):
    passes: list[threading.Thread] = []

    def run_once(app) -> int:
        passes.append(threading.current_thread())
        return 0

    monkeypatch.setattr(cloud_runtime_reaper, "run_once", run_once)
    app = SimpleNamespace(state=SimpleNamespace(
        settings=SimpleNamespace(cloud_runtime_reaper_interval_seconds=3600)))

    async def until(count: int) -> None:
        for _ in range(300):
            if len(passes) >= count:
                return
            await asyncio.sleep(0.01)
        raise AssertionError("The reconciler did not run")

    async def scenario() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(cloud_runtime_reaper.loop(app, stop))
        await until(1)
        assert passes[0] is not threading.current_thread()
        cloud_runtime.request_reconcile(app)
        await until(2)
        stop.set()
        await asyncio.wait_for(task, timeout=3)
        assert app.state.cloud_runtime_wakeup is None

    asyncio.run(scenario())
    cloud_runtime.request_reconcile(app)


def test_drain_reclaims_every_machine_before_the_feature_is_switched_off(elastic):
    owner = elastic.owner()
    member = elastic.member(owner, "member@example.com")
    owner_thread, member_thread = owner.thread(), member.thread()
    assert owner.send(owner_thread).status_code == 200
    machine = elastic.bring_up(owner)
    assert member.send(member_thread).status_code == 200
    elastic.reconcile()
    assert elastic.lease(owner).lifecycle_state == "ready"
    assert elastic.lease(member).lifecycle_state == "provisioning"
    assert len(elastic.provider.instances) == 2

    remaining = cloud_runtime.drain_leases(elastic.app.state.SessionLocal, settings=elastic.settings,
                                           provider=elastic.provider, deadline_seconds=10, poll_seconds=0)

    assert remaining == []
    assert elastic.provider.instances == {}
    assert elastic.lease(owner).lifecycle_state == "deleted"
    assert elastic.lease(member).lifecycle_state == "deleted"
    for person, thread in ((owner, owner_thread), (member, member_thread)):
        turn = person.last_turn(thread)
        assert turn["status"] == "failed"
        assert turn["error"] == cloud_runtime.MESSAGE_RUNTIME_LOST
    assert machine.heartbeat().status_code == 403
