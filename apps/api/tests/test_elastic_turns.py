"""Authenticated assistant turns routed to an elastic runtime machine."""

from __future__ import annotations

from datetime import timedelta
import sys
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import app as app_package
from app import cloud_runtime
from app.assistant_execution_models import AssistantExecution
from app.assistant_models import AssistantTurn
from app.core.json import loads_json
from app.models import CloudRuntimeLease, Job, utcnow
from test_elastic_support import Machine, elastic, elastic_live, hosted  # noqa: F401


class Quota:
    """Stands in for ``app.hosted_quota`` and records how the runtime calls it."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.capacity_error: HTTPException | None = None
        self.reserve_error: HTTPException | None = None

    def check_cloud_capacity(self, db, actor, settings, *, profile: str, backend: str) -> None:
        self.calls.append(("capacity", actor.actor_id, profile, backend, db.query(CloudRuntimeLease).count()))
        if self.capacity_error is not None:
            raise self.capacity_error

    def reserve_cloud_turn(self, db, actor, settings, *, turn_id: str, profile: str, backend: str) -> None:
        self.calls.append(("reserve", actor.actor_id, turn_id, profile, backend))
        if self.reserve_error is not None:
            raise self.reserve_error


def _install(monkeypatch, name: str, module) -> None:
    monkeypatch.setitem(sys.modules, f"app.{name}", module)
    if module is None:
        monkeypatch.delattr(app_package, name, raising=False)
    else:
        monkeypatch.setattr(app_package, name, module, raising=False)


def _rows(env):
    with env.db() as db:
        return db.query(AssistantTurn).count(), db.query(CloudRuntimeLease).count()


def test_first_turn_starts_one_machine_and_resumes_without_a_resend(elastic):
    owner = elastic.owner()
    thread = owner.thread()

    sent = owner.send(thread)
    assert sent.status_code == 200, sent.text
    assert sent.headers["cache-control"] == "no-store"
    assert sent.json()["turns"][-1]["status"] == "processing"
    assert elastic.provider.calls == []
    assert elastic.lease(owner).lifecycle_state == "requested"
    assert owner.runtime()["status"] == "requested"

    assert elastic.reconcile() == 1
    assert elastic.provider.mutations() == ["create"]
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "provisioning"
    instance = elastic.provider.get(lease.provider_instance_name)
    assert instance.labels == cloud_runtime.instance_labels(lease)
    assert instance.worker_id == lease.worker_id
    assert elastic.resume() == 0
    assert owner.last_turn(thread)["status"] == "processing"

    machine = Machine(elastic, lease)
    machine.boot()
    assert elastic.resume() == 1
    assert elastic.lease(owner).lifecycle_state == "ready"
    runtime = owner.runtime()
    assert runtime["status"] == "online"
    assert runtime["worker_id"] == machine.worker_id
    assert [item["billing_source"] for item in owner.runtimes()] == ["team_cloud_runtime"]

    job = machine.claim()
    assert job["kind"] == "assistant_inference"
    assert job["backend"] == "codex"
    assert job["payload"]["messages"][-1]["role"] == "user"
    machine.complete(job, "今天完成了三项工作。")
    elastic.advance()

    turn = owner.last_turn(thread)
    assert turn["status"] == "completed"
    assert turn["answer"] == "今天完成了三项工作。"
    assert turn["inference"]["source"]["cloud_runtime"] == {"profile": "default", "backend": "codex"}
    assert elastic.provider.mutations() == ["create"]
    assert elastic.reconcile() == 0


def test_replay_is_idempotent_and_never_revives_a_reclaimed_machine(elastic):
    owner = elastic.owner()
    thread = owner.thread()
    assert owner.send(thread).status_code == 200
    duplicate = owner.send(thread)
    assert duplicate.status_code == 200
    assert len(duplicate.json()["turns"]) == 1
    busy = owner.send(thread, request_key="request-2")
    assert busy.status_code == 409
    assert busy.json()["detail"]["code"] == "ASSISTANT_BUSY"
    assert _rows(elastic) == (1, 1)

    machine = elastic.bring_up(owner)
    assert elastic.provider.mutations() == ["create"]
    machine.answer("已完成。")
    elastic.idle_out(owner)
    elastic.expire_retention(owner)
    assert elastic.lease(owner).lifecycle_state == "deleted"

    quiet = list(elastic.provider.calls)
    replay = owner.send(thread)
    assert replay.status_code == 200
    assert replay.json() == owner.read(thread).json()
    assert replay.json()["turns"][-1]["answer"] == "已完成。"
    conflict = owner.send(thread, text="换一个问题")
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "ASSISTANT_REQUEST_CONFLICT"

    assert elastic.reconcile(3) == 0
    assert elastic.resume() == 0
    assert elastic.provider.calls == quiet
    assert elastic.lease(owner).lifecycle_state == "deleted"
    assert _rows(elastic) == (1, 1)


def test_rejected_requests_leave_no_turn_no_lease_and_no_cloud_work(elastic):
    owner = elastic.owner()
    outsider = elastic.member(owner, "outsider@example.com")
    thread = owner.thread()

    assert outsider.send(thread).status_code == 404
    assert owner.send(thread, text="   ").status_code == 422
    for body, code in (
        ({"cloud_runtime": {"profile": "gpu"}}, "CLOUD_RUNTIME_PROFILE_UNSUPPORTED"),
        ({"cloud_runtime": {"profile": "default", "backend": "gemini"}}, "CLOUD_RUNTIME_BACKEND_UNSUPPORTED"),
        ({"runtime": {"worker_id": "win-main", "backend": "codex"}}, "CLOUD_RUNTIME_ROUTE_CONFLICT"),
        ({"allow_dispatch": True}, "ASSISTANT_TARGET_REQUIRED"),
    ):
        refused = owner.send(thread, **body)
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"]["code"] == code
    unreadable = owner.send(thread, reading={"source_type": "session_message", "source_id": "1",
                                             "session_id": "someone-elses-session", "content": "机密内容"})
    assert unreadable.status_code == 404

    assert _rows(elastic) == (0, 0)
    assert elastic.reconcile(2) == 0
    assert elastic.resume() == 0
    assert elastic.provider.calls == []


def test_quota_is_checked_before_new_capacity_and_reserved_once_per_accepted_turn(hosted, monkeypatch):
    quota = Quota()
    _install(monkeypatch, "hosted_quota", quota)
    owner = hosted.owner()
    thread = owner.thread()

    first = owner.send(thread)
    assert first.status_code == 200, first.text
    first_turn = first.json()["turns"][-1]["turn_id"]
    assert quota.calls == [
        ("capacity", owner.user_id, "default", "codex", 0),
        ("reserve", owner.user_id, first_turn, "default", "codex"),
    ]
    assert hosted.provider.calls == []

    assert owner.send(thread).status_code == 200
    assert len(quota.calls) == 2

    machine = hosted.bring_up(owner)
    machine.answer("好的。")
    assert owner.send(thread).status_code == 200
    assert len(quota.calls) == 2

    second = owner.send(thread, request_key="request-2")
    second_turn = second.json()["turns"][-1]["turn_id"]
    assert quota.calls[2:] == [("reserve", owner.user_id, second_turn, "default", "codex")]
    machine.answer("第二轮。")

    hosted.idle_out(owner)
    third = owner.send(thread, request_key="request-3")
    third_turn = third.json()["turns"][-1]["turn_id"]
    assert quota.calls[3:] == [("reserve", owner.user_id, third_turn, "default", "codex")]
    hosted.reconcile()
    assert machine.heartbeat().status_code == 200
    hosted.resume()
    machine.answer("第三轮。")

    hosted.idle_out(owner)
    hosted.expire_retention(owner)
    fourth = owner.send(thread, request_key="request-4")
    fourth_turn = fourth.json()["turns"][-1]["turn_id"]
    assert quota.calls[4:] == [
        ("capacity", owner.user_id, "default", "codex", 1),
        ("reserve", owner.user_id, fourth_turn, "default", "codex"),
    ]


@pytest.mark.parametrize("denied", ["capacity", "reserve"])
def test_quota_denial_rolls_back_the_turn_the_lease_and_all_demand(hosted, monkeypatch, denied):
    quota = Quota()
    _install(monkeypatch, "hosted_quota", quota)
    error = HTTPException(429, detail={"code": "HOSTED_QUOTA_EXCEEDED", "message": "本月的云端额度已用完。"})
    setattr(quota, f"{denied}_error", error)
    owner = hosted.owner()
    thread = owner.thread()

    refused = owner.send(thread)
    assert refused.status_code == 429
    assert refused.json()["detail"]["code"] == "HOSTED_QUOTA_EXCEEDED"
    assert _rows(hosted) == (0, 0)
    assert hosted.reconcile(2) == 0
    assert hosted.provider.calls == []

    setattr(quota, f"{denied}_error", None)
    accepted = owner.send(thread)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["turns"][-1]["status"] == "processing"
    assert _rows(hosted) == (1, 1)


def test_hosted_mode_fails_closed_when_the_quota_service_is_missing(hosted, monkeypatch):
    _install(monkeypatch, "hosted_quota", None)
    owner = hosted.owner()

    refused = owner.send(owner.thread())
    assert refused.status_code == 503
    assert refused.json()["detail"]["code"] == "CLOUD_RUNTIME_QUOTA_UNAVAILABLE"
    assert _rows(hosted) == (0, 0)
    assert hosted.provider.calls == []


def test_self_hosted_cloud_runtime_does_not_consult_hosted_quota(elastic, monkeypatch):
    quota = Quota()
    quota.capacity_error = quota.reserve_error = HTTPException(429, detail={"code": "HOSTED_QUOTA_EXCEEDED"})
    _install(monkeypatch, "hosted_quota", quota)
    monkeypatch.setattr(cloud_runtime, "hosted_enabled", lambda settings: False)
    owner = elastic.owner()

    assert owner.send(owner.thread()).status_code == 200
    assert quota.calls == []


def test_hosted_mode_follows_the_settings_flag():
    assert cloud_runtime.hosted_enabled(SimpleNamespace(hosted_enabled=True)) is True
    assert cloud_runtime.hosted_enabled(SimpleNamespace(hosted_enabled=False)) is False
    assert cloud_runtime.hosted_enabled(SimpleNamespace()) is False


def test_cold_start_keeps_the_turn_alive_and_the_round_deadline_starts_at_the_machine(elastic):
    owner = elastic.owner()
    thread = owner.thread()
    turn_id = owner.send(thread).json()["turns"][-1]["turn_id"]
    budget = timedelta(seconds=elastic.settings.cloud_runtime_provision_timeout_seconds)
    with elastic.db() as db:
        assert db.get(AssistantExecution, turn_id).deadline > utcnow() + budget
        db.get(AssistantTurn, turn_id).lease_until = utcnow() + timedelta(seconds=5)
        db.commit()

    elastic.reconcile()
    assert elastic.resume() == 0
    with elastic.db() as db:
        assert db.get(AssistantTurn, turn_id).lease_until > utcnow() + timedelta(seconds=60)
        assert db.get(AssistantExecution, turn_id).job_id is None
    assert owner.last_turn(thread)["status"] == "processing"

    Machine(elastic, elastic.lease(owner)).boot()
    assert elastic.resume() == 1
    with elastic.db() as db:
        run = db.get(AssistantExecution, turn_id)
        assert run.job_id is not None
        assert utcnow() + timedelta(minutes=14) < run.deadline <= utcnow() + timedelta(minutes=15)


def test_turn_ends_with_a_clear_error_when_the_cold_start_budget_runs_out(elastic):
    owner = elastic.owner()
    thread = owner.thread()
    turn_id = owner.send(thread).json()["turns"][-1]["turn_id"]
    elastic.reconcile()
    first_worker = elastic.lease(owner).worker_id
    with elastic.db() as db:
        db.get(AssistantExecution, turn_id).deadline = utcnow() - timedelta(seconds=1)
        db.commit()

    assert elastic.resume() == 0
    turn = owner.last_turn(thread)
    assert turn["status"] == "failed"
    assert turn["error"] == cloud_runtime.MESSAGE_STARTUP_TIMEOUT

    timeout = elastic.settings.cloud_runtime_provision_timeout_seconds
    elastic.update_lease(owner, last_activity_at=utcnow() - timedelta(seconds=timeout + 5))
    elastic.reconcile(3)
    assert elastic.lease(owner).lifecycle_state == "deleted"
    assert elastic.provider.mutations() == ["create", "delete"]

    retried = owner.send(thread)
    assert retried.status_code == 200, retried.text
    assert retried.json()["turns"][-1]["status"] == "processing"
    assert len(retried.json()["turns"]) == 1
    elastic.reconcile()
    lease = elastic.lease(owner)
    assert lease.lifecycle_state == "provisioning"
    assert lease.worker_id != first_worker
    machine = Machine(elastic, lease)
    machine.boot()
    assert elastic.resume() == 1
    machine.answer("重试后完成。")
    assert owner.last_turn(thread)["answer"] == "重试后完成。"


def test_tool_round_runs_once_when_the_machine_goes_silent_between_rounds(elastic):
    owner = elastic.owner()
    thread = owner.thread()
    turn_id = owner.send(thread).json()["turns"][-1]["turn_id"]
    machine = elastic.bring_up(owner)

    first = machine.claim()
    machine.complete(first, {"role": "assistant", "content": "", "tool_calls": [
        {"id": "call_1", "type": "function", "function": {"name": "list_projects", "arguments": "{}"}}]})
    elastic.age_heartbeat(machine, 600)
    elastic.advance()
    elastic.advance()

    with elastic.db() as db:
        run = db.get(AssistantExecution, turn_id)
        assert run.job_id is None
        assert (run.round_number, run.tool_count) == (1, 1)
        assert [message["role"] for message in loads_json(run.messages_json, [])].count("tool") == 1
        assert db.query(Job).count() == 1
    assert owner.last_turn(thread)["status"] == "processing"

    assert machine.heartbeat().status_code == 200
    assert elastic.resume() == 1
    second = machine.claim()
    assert second["job_id"] != first["job_id"]
    assert second["payload"]["round"] == 1
    assert second["payload"]["messages"][-1]["role"] == "tool"
    machine.complete(second, "目前没有可见的项目。")
    elastic.advance()

    turn = owner.last_turn(thread)
    assert turn["status"] == "completed"
    assert turn["answer"] == "目前没有可见的项目。"
    with elastic.db() as db:
        assert db.query(Job).count() == 2
    assert elastic.provider.mutations() == ["create"]


def test_each_member_gets_an_isolated_machine_and_cannot_bypass_the_cloud_route(elastic):
    owner = elastic.owner()
    member = elastic.member(owner, "member@example.com")
    owner_thread, member_thread = owner.thread(), member.thread()
    assert owner.send(owner_thread).status_code == 200
    assert member.send(member_thread).status_code == 200
    elastic.reconcile()

    owner_lease, member_lease = elastic.lease(owner), elastic.lease(member)
    assert owner_lease.provider_instance_name != member_lease.provider_instance_name
    assert owner_lease.worker_id != member_lease.worker_id
    assert elastic.provider.mutations() == ["create", "create"]

    machine = Machine(elastic, owner_lease)
    impostor = Machine(elastic, member_lease)
    impostor.name = owner_lease.provider_instance_name
    assert impostor.exchange().status_code == 403
    machine.boot()
    assert elastic.resume() == 1

    job = machine.claim()
    assert job["payload"]["turn_id"] == owner.last_turn(owner_thread)["turn_id"]
    assert machine.claim() is None
    machine.complete(job, "只属于我的回答。")
    elastic.advance()
    assert owner.last_turn(owner_thread)["answer"] == "只属于我的回答。"
    assert member.last_turn(member_thread)["status"] == "processing"

    assert owner.read(member_thread).status_code == 404
    assert member.runtime()["worker_id"] == member_lease.worker_id
    assert all(item["worker_id"] != owner_lease.worker_id for item in member.runtimes())
    assert [item["billing_source"] for item in owner.runtimes()] == ["team_cloud_runtime"]

    for person, thread_id in ((owner, owner_thread), (member, member.thread())):
        direct = person.send(thread_id, request_key="direct", cloud=False,
                             runtime={"worker_id": owner_lease.worker_id, "backend": "codex"})
        assert direct.status_code in {404, 409}, direct.text
    direct = owner.send(owner_thread, request_key="direct", cloud=False,
                        runtime={"worker_id": owner_lease.worker_id, "backend": "codex"})
    assert direct.json()["detail"]["code"] == "ASSISTANT_RUNTIME_UNAVAILABLE"
    with elastic.db() as db:
        assert db.query(Job).count() == 1


def test_cancelled_first_turn_leaves_no_demand_and_creates_nothing(elastic):
    owner = elastic.owner()
    thread = owner.thread()
    turn_id = owner.send(thread).json()["turns"][-1]["turn_id"]

    cancelled = owner.client.post(f"/api/assistant/threads/{thread}/turns/{turn_id}/cancel", headers=owner.headers)
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["turns"][-1]["status"] == "cancelled"

    assert elastic.reconcile(2) == 0
    assert elastic.resume() == 0
    assert elastic.lease(owner).lifecycle_state == "deleted"
    assert elastic.provider.mutations() == []
    assert owner.send(thread).json()["turns"][-1]["status"] == "cancelled"
    assert elastic.reconcile(2) == 0
    assert elastic.provider.mutations() == []


def test_background_loops_carry_a_first_turn_to_completion(elastic_live):
    env = elastic_live
    owner = env.owner()
    thread = owner.thread()
    assert owner.send(thread).status_code == 200

    def provisioned():
        lease = env.lease(owner)
        return lease if lease.lifecycle_state == "provisioning" and env.provider.get(lease.provider_instance_name) else None

    machine = Machine(env, env.wait_for(provisioned))
    machine.boot()
    job = env.wait_for(machine.claim)
    machine.complete(job, "后台循环已完成这一轮。")
    env.wait_for(lambda: owner.last_turn(thread)["status"] == "completed")

    assert owner.last_turn(thread)["answer"] == "后台循环已完成这一轮。"
    assert env.lease(owner).lifecycle_state == "ready"
    assert env.provider.mutations() == ["create"]
