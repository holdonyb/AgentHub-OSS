"""Lifecycle of an elastic runtime lease against the local cloud provider."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import hashlib
import threading
import time
from uuid import uuid4

from app import cloud_runtime
from app.assistant_models import AssistantTurn
from app.cloud_runtime import CloudProviderError
from app.models import Job, utcnow
from test_elastic_support import Machine, elastic  # noqa: F401


def _past(seconds: float = 1):
    return utcnow() - timedelta(seconds=seconds)


def _started(elastic):
    """A member whose first turn has been answered on a ready machine."""
    owner = elastic.owner()
    thread = owner.thread()
    assert owner.send(thread).status_code == 200
    machine = elastic.bring_up(owner)
    machine.answer("第一轮已完成。")
    assert owner.last_turn(thread)["status"] == "completed"
    return owner, thread, machine


def test_idle_stop_wake_and_retention_delete_then_rebuild_with_a_new_worker(elastic):
    owner, thread, machine = _started(elastic)
    name, first_worker = machine.name, machine.worker_id

    elastic.idle_out(owner)
    assert elastic.lease(owner).lifecycle_state == "stopped"
    assert elastic.provider.get(name).state == "TERMINATED"
    assert elastic.provider.mutations() == ["create", "stop"]
    elastic.age_heartbeat(machine, 30)

    quiet = len(elastic.provider.calls)
    assert elastic.reconcile(3) == 0
    assert elastic.resume() == 0
    assert len(elastic.provider.calls) == quiet

    woken = owner.send(thread, request_key="request-2")
    assert woken.status_code == 200, woken.text
    assert woken.json()["turns"][-1]["status"] == "processing"
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "starting"
    assert lease.last_activity_at >= _past(30)
    assert len(elastic.provider.calls) == quiet

    elastic.reconcile()
    assert elastic.provider.mutations() == ["create", "stop", "start"]
    assert elastic.resume() == 0
    assert machine.heartbeat().status_code == 200
    assert elastic.resume() == 1
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "ready"
    assert lease.worker_id == first_worker
    machine.answer("第二轮已完成。")
    assert owner.last_turn(thread)["answer"] == "第二轮已完成。"

    elastic.idle_out(owner)
    elastic.expire_retention(owner)
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "deleted"
    assert lease.deleted_at is not None
    assert elastic.provider.get(name) is None
    assert elastic.provider.mutations() == ["create", "stop", "start", "stop", "delete"]
    assert machine.heartbeat().status_code == 403

    rebuilt = owner.send(thread, request_key="request-3")
    assert rebuilt.status_code == 200, rebuilt.text
    elastic.reconcile()
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "provisioning"
    assert lease.worker_id != first_worker
    assert lease.provider_instance_name == name
    assert elastic.provider.mutations()[-1] == "create"
    replacement = Machine(elastic, lease)
    replacement.boot()
    assert elastic.resume() == 1
    replacement.answer("第三轮已完成。")
    assert owner.last_turn(thread)["answer"] == "第三轮已完成。"
    assert machine.claim_status() == 403


def test_waiting_and_running_work_keeps_the_machine_awake(elastic):
    owner = elastic.owner()
    thread = owner.thread()
    assert owner.send(thread).status_code == 200
    machine = elastic.bring_up(owner)
    calls = len(elastic.provider.calls)

    elastic.idle_out(owner)
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "ready"
    assert lease.idle_deadline > utcnow()

    job = machine.claim()
    elastic.idle_out(owner)
    assert elastic.lease(owner).lifecycle_state == "ready"
    machine.complete(job, "已完成。")
    elastic.advance()
    assert owner.last_turn(thread)["status"] == "completed"

    with elastic.db() as db:
        other = Job(space_id=owner.space_id, kind="session_start", worker_id=machine.worker_id,
                    status="running", claimed_at=utcnow(), created_by=owner.user_id)
        db.add(other)
        db.commit()
        other_id = other.job_id
    elastic.idle_out(owner)
    assert elastic.lease(owner).lifecycle_state == "ready"
    assert len(elastic.provider.calls) == calls

    with elastic.db() as db:
        db.query(Job).filter(Job.job_id == other_id).update({Job.status: "succeeded"})
        db.commit()
    elastic.idle_out(owner)
    assert elastic.lease(owner).lifecycle_state == "stopped"
    assert elastic.provider.mutations() == ["create", "stop"]


def test_startup_timeout_reclaims_the_machine_and_never_revives_it(elastic):
    owner = elastic.owner()
    thread = owner.thread()
    assert owner.send(thread).status_code == 200
    elastic.reconcile()
    name = elastic.lease(owner).provider_instance_name
    assert elastic.provider.get(name).state == "RUNNING"

    timeout = elastic.settings.cloud_runtime_provision_timeout_seconds
    elastic.update_lease(owner, last_activity_at=_past(timeout + 5))
    elastic.reconcile()
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "failed"
    assert lease.last_error == cloud_runtime.LEASE_ERROR_TIMEOUT
    turn = owner.last_turn(thread)
    assert turn["status"] == "failed"
    assert turn["error"] == cloud_runtime.MESSAGE_STARTUP_TIMEOUT

    elastic.reconcile(2)
    assert elastic.lease(owner).lifecycle_state == "deleted"
    assert elastic.provider.get(name) is None
    assert elastic.provider.mutations() == ["create", "delete"]

    quiet = len(elastic.provider.calls)
    assert elastic.reconcile(5) == 0
    assert elastic.resume() == 0
    assert len(elastic.provider.calls) == quiet
    assert elastic.lease(owner).lifecycle_state == "deleted"


def test_failed_create_is_cleaned_up_and_the_same_turn_can_be_retried(elastic):
    owner = elastic.owner()
    thread = owner.thread()
    elastic.provider.fail_next("create", CloudProviderError("QUOTA_EXCEEDED", "Quota 'CPUS' exceeded in us-central1"))
    assert owner.send(thread).status_code == 200
    first_worker = elastic.lease(owner).worker_id

    elastic.reconcile()
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "failed"
    assert lease.last_error == cloud_runtime.LEASE_ERROR_CREATE
    turn = owner.last_turn(thread)
    assert turn["status"] == "failed"
    assert turn["error"] == cloud_runtime.MESSAGE_STARTUP_FAILED
    assert "CPUS" not in turn["error"] and "CPUS" not in lease.last_error

    retried = owner.send(thread)
    assert retried.status_code == 200, retried.text
    assert retried.json()["turns"][-1]["status"] == "processing"
    assert len(retried.json()["turns"]) == 1
    assert elastic.lease(owner).lifecycle_state == "failed"

    elastic.reconcile(2)
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "provisioning"
    assert lease.worker_id != first_worker
    assert elastic.provider.mutations() == ["create", "create"]
    assert len(elastic.provider.instances) == 1


def test_interrupted_create_is_adopted_after_the_stale_claim_expires(elastic):
    owner = elastic.owner()
    assert owner.send(owner.thread()).status_code == 200
    elastic.reconcile()
    name = elastic.lease(owner).provider_instance_name
    instance_id = elastic.provider.get(name).instance_id

    elastic.update_lease(owner, provider_state=None, provider_instance_url=None,
                         operation_id=f"rc:{uuid4().hex}:{int(time.time()) + 600}")
    quiet = len(elastic.provider.calls)
    elastic.reconcile(2)
    assert len(elastic.provider.calls) == quiet
    assert elastic.lease(owner).provider_instance_url is None

    elastic.update_lease(owner, operation_id=f"rc:{uuid4().hex}:{int(time.time()) - 1}")
    elastic.reconcile()
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "provisioning"
    assert lease.provider_instance_url.endswith(f"#{instance_id}")
    assert lease.operation_id is None
    assert elastic.provider.mutations() == ["create"]
    assert len(elastic.provider.instances) == 1


def test_interruption_before_the_create_call_fails_closed_without_a_blind_retry(elastic):
    owner = elastic.owner()
    thread = owner.thread()
    assert owner.send(thread).status_code == 200
    elastic.update_lease(owner, lifecycle_state="provisioning", last_activity_at=utcnow())

    elastic.reconcile()
    assert elastic.lease(owner).lifecycle_state == "provisioning"

    elastic.update_lease(owner, last_activity_at=_past(cloud_runtime.CREATE_GRACE_SECONDS + 1))
    elastic.reconcile()
    assert elastic.lease(owner).lifecycle_state == "failed"
    assert owner.last_turn(thread)["error"] == cloud_runtime.MESSAGE_STARTUP_FAILED
    elastic.reconcile()
    assert elastic.lease(owner).lifecycle_state == "deleted"
    assert elastic.provider.mutations() == []


def test_stop_and_delete_become_final_only_after_the_provider_confirms(elastic):
    owner, _, machine = _started(elastic)
    elastic.provider.auto_settle = False

    elastic.update_lease(owner, idle_deadline=_past())
    elastic.reconcile()
    assert elastic.lease(owner).lifecycle_state == "stopping"
    elastic.reconcile(2)
    assert elastic.lease(owner).lifecycle_state == "stopping"
    assert elastic.provider.mutations() == ["create", "stop"]
    elastic.provider.settle()
    elastic.reconcile()
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "stopped"
    assert lease.stopped_at is not None

    elastic.update_lease(owner, retention_deadline=_past())
    elastic.reconcile()
    assert elastic.lease(owner).lifecycle_state == "deleting"
    elastic.reconcile(2)
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "deleting"
    assert lease.deleted_at is None
    assert elastic.provider.get(machine.name) is not None
    assert elastic.provider.mutations() == ["create", "stop", "delete"]
    elastic.provider.settle()
    elastic.reconcile()
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "deleted"
    assert lease.deleted_at is not None


def test_external_deletion_of_a_running_machine_ends_the_turn_and_waits_for_real_work(elastic):
    owner = elastic.owner()
    thread = owner.thread()
    assert owner.send(thread).status_code == 200
    machine = elastic.bring_up(owner)
    first_worker = machine.worker_id

    elastic.provider.remove(machine.name)
    elastic.age_heartbeat(machine, 600)
    elastic.reconcile()
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "deleted"
    assert lease.last_error == cloud_runtime.LEASE_ERROR_LOST
    turn = owner.last_turn(thread)
    assert turn["status"] == "failed"
    assert turn["error"] == cloud_runtime.MESSAGE_RUNTIME_LOST
    with elastic.db() as db:
        assert db.query(Job).filter(Job.status.in_(("queued", "running"))).count() == 0

    assert elastic.reconcile(3) == 0
    assert elastic.resume() == 0
    assert elastic.provider.mutations() == ["create"]
    assert elastic.provider.instances == {}

    assert owner.send(thread).status_code == 200
    elastic.reconcile()
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "provisioning"
    assert lease.worker_id != first_worker
    assert elastic.provider.mutations() == ["create", "create"]


def test_external_deletion_of_a_stopped_machine_is_rebuilt_only_for_a_real_task(elastic):
    owner, thread, machine = _started(elastic)
    elastic.idle_out(owner)
    elastic.provider.remove(machine.name)

    quiet = len(elastic.provider.calls)
    assert elastic.reconcile(3) == 0
    assert len(elastic.provider.calls) == quiet
    assert elastic.lease(owner).lifecycle_state == "stopped"

    assert owner.send(thread, request_key="request-2").status_code == 200
    elastic.reconcile()
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "requested"
    assert lease.worker_id != machine.worker_id
    elastic.reconcile()
    assert elastic.lease(owner).lifecycle_state == "provisioning"
    assert elastic.provider.mutations() == ["create", "stop", "create"]

    replacement = Machine(elastic, elastic.lease(owner))
    replacement.boot()
    assert elastic.resume() == 1
    replacement.answer("已在新云机上完成。")
    assert owner.last_turn(thread)["answer"] == "已在新云机上完成。"


def test_externally_stopped_machine_is_restarted_for_waiting_work(elastic):
    owner = elastic.owner()
    thread = owner.thread()
    assert owner.send(thread).status_code == 200
    machine = elastic.bring_up(owner)

    elastic.provider.halt(machine.name)
    elastic.age_heartbeat(machine, 600)
    elastic.reconcile()
    assert elastic.lease(owner).lifecycle_state == "starting"
    assert elastic.provider.mutations() == ["create", "start"]

    assert machine.heartbeat().status_code == 200
    elastic.reconcile()
    assert elastic.lease(owner).lifecycle_state == "ready"
    machine.answer("重启后完成。")
    assert owner.last_turn(thread)["answer"] == "重启后完成。"
    assert elastic.provider.mutations() == ["create", "start"]


def test_foreign_instance_with_the_same_name_is_never_adopted_or_touched(elastic):
    owner = elastic.owner()
    thread = owner.thread()
    stable = hashlib.sha256(f"{owner.space_id}:{owner.user_id}:default".encode()).hexdigest()[:18]
    name = f"ah-{stable}"
    elastic.provider.seed(name, zone=elastic.settings.cloud_runtime_zone, labels={"team": "billing"})

    assert owner.send(thread).status_code == 200
    assert elastic.lease(owner).provider_instance_name == name
    elastic.reconcile()
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "failed"
    assert lease.provider_state == cloud_runtime.UNOWNED
    assert lease.last_error == cloud_runtime.LEASE_ERROR_UNOWNED
    assert owner.last_turn(thread)["status"] == "failed"

    assert elastic.reconcile(3) == 0
    assert elastic.provider.mutations() == []
    assert elastic.provider.get(name).state == "RUNNING"

    elastic.provider.remove(name)
    assert owner.send(thread).status_code == 200
    elastic.reconcile()
    assert elastic.lease(owner).lifecycle_state == "provisioning"
    assert elastic.provider.mutations() == ["create"]


def test_own_machine_is_adopted_by_its_labels_instead_of_duplicated(elastic):
    owner = elastic.owner()
    assert owner.send(owner.thread()).status_code == 200
    lease = elastic.lease(owner)
    elastic.provider.seed(lease.provider_instance_name, zone=lease.zone, labels=cloud_runtime.instance_labels(lease))

    elastic.reconcile()
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "provisioning"
    assert lease.provider_instance_url is not None
    assert elastic.provider.mutations() == []


def test_member_stop_cancels_cloud_turns_and_is_confirmed_in_the_background(elastic):
    owner = elastic.owner()
    thread = owner.thread()
    assert owner.send(thread).status_code == 200
    machine = elastic.bring_up(owner)

    stopped = owner.stop()
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["ok"] is True
    assert stopped.json()["lease"]["lifecycle_state"] == "stopping"
    assert elastic.provider.mutations() == ["create"]
    turn = owner.last_turn(thread)
    assert turn["status"] == "cancelled"
    assert turn["error"] == cloud_runtime.MESSAGE_STOPPED_BY_MEMBER
    assert machine.claim() is None

    elastic.reconcile(2)
    assert elastic.lease(owner).lifecycle_state == "stopped"
    assert elastic.provider.mutations() == ["create", "stop"]

    quiet = len(elastic.provider.calls)
    assert owner.stop().json()["lease"]["lifecycle_state"] == "stopped"
    assert elastic.reconcile(2) == 0
    assert len(elastic.provider.calls) == quiet


def test_stop_during_first_boot_discards_the_unfinished_machine(elastic):
    owner = elastic.owner()
    thread = owner.thread()
    assert owner.send(thread).status_code == 200
    elastic.reconcile()
    machine = Machine(elastic, elastic.lease(owner))

    assert owner.stop().json()["lease"]["lifecycle_state"] == "deleting"
    assert machine.exchange().status_code == 403
    elastic.reconcile(2)
    assert elastic.lease(owner).lifecycle_state == "deleted"
    assert elastic.provider.mutations() == ["create", "delete"]
    assert owner.last_turn(thread)["status"] == "cancelled"


def test_failed_start_keeps_the_disk_and_reports_the_turn(elastic):
    owner, thread, machine = _started(elastic)
    elastic.idle_out(owner)
    elastic.age_heartbeat(machine, 30)
    assert owner.send(thread, request_key="request-2").status_code == 200

    elastic.provider.fail_next("start")
    elastic.reconcile()
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "starting"
    assert lease.last_error == cloud_runtime.LEASE_ERROR_PROVIDER

    timeout = elastic.settings.cloud_runtime_provision_timeout_seconds
    elastic.update_lease(owner, last_activity_at=_past(timeout + 5))
    elastic.age_heartbeat(machine, timeout + 600)
    elastic.reconcile()
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "stopped"
    assert lease.last_error == cloud_runtime.LEASE_ERROR_START
    assert elastic.provider.get(machine.name).state == "TERMINATED"
    turn = owner.last_turn(thread)
    assert turn["status"] == "failed"
    assert turn["error"] == cloud_runtime.MESSAGE_STARTUP_TIMEOUT
    assert elastic.provider.mutations() == ["create", "stop", "start"]


def test_lease_zone_is_pinned_so_a_config_change_cannot_orphan_the_machine(elastic):
    owner, _, machine = _started(elastic)
    original_zone = elastic.lease(owner).zone
    elastic.settings.cloud_runtime_zone = "europe-west4-b"

    elastic.idle_out(owner)
    assert elastic.lease(owner).lifecycle_state == "stopped"
    assert elastic.provider.get(machine.name, zone=original_zone).state == "TERMINATED"
    assert elastic.provider.mutations() == ["create", "stop"]


def test_concurrent_reconcilers_create_exactly_one_machine(elastic):
    owner = elastic.owner()
    assert owner.send(owner.thread()).status_code == 200
    entered, release = threading.Event(), threading.Event()
    create = elastic.provider.create

    def slow_create(**arguments):
        entered.set()
        assert release.wait(10)
        return create(**arguments)

    elastic.provider.create = slow_create
    with ThreadPoolExecutor(max_workers=4) as pool:
        first = pool.submit(elastic.reconcile)
        assert entered.wait(10)
        try:
            for other in [pool.submit(elastic.reconcile) for _ in range(3)]:
                other.result(timeout=20)
        finally:
            release.set()
        first.result(timeout=20)

    assert elastic.provider.mutations() == ["create"]
    assert len(elastic.provider.instances) == 1
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "provisioning"
    assert lease.operation_id is None


def test_concurrent_first_requests_share_one_lease_and_one_machine(elastic):
    owner = elastic.owner()
    threads = [owner.thread(), owner.thread()]
    barrier = threading.Barrier(2)

    def send(thread_id):
        barrier.wait(10)
        return owner.send(thread_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = [future.result(timeout=30) for future in [pool.submit(send, thread) for thread in threads]]

    assert [response.status_code for response in responses] == [200, 200]
    assert elastic.lease_count() == 1
    elastic.reconcile(2)
    assert elastic.provider.mutations() == ["create"]
    machine = Machine(elastic, elastic.lease(owner))
    machine.boot()
    assert elastic.resume() == 2


def test_losing_the_first_use_race_keeps_the_turn_and_reuses_the_winning_lease(elastic, monkeypatch):
    owner = elastic.owner()
    assert owner.send(owner.thread()).status_code == 200
    winner = elastic.lease(owner).id
    lock_lease, lookups = cloud_runtime.lock_lease, []

    def blind_first_lookup(db, space_id, user_id, profile):
        lease = lock_lease(db, space_id, user_id, profile)
        lookups.append(lease)
        return None if len(lookups) == 1 else lease

    monkeypatch.setattr(cloud_runtime, "lock_lease", blind_first_lookup)
    loser = owner.send(owner.thread(), request_key="request-2")

    assert loser.status_code == 200, loser.text
    assert loser.json()["turns"][-1]["status"] == "processing"
    assert elastic.lease_count() == 1
    assert elastic.lease(owner).id == winner
    with elastic.db() as db:
        assert db.query(AssistantTurn).filter(AssistantTurn.status == "processing").count() == 2
    elastic.reconcile(2)
    assert elastic.provider.mutations() == ["create"]
