from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier
from typing import Any
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.core.deps import Actor
from app.hosted_models import HostedUsageLedger
from app.hosted_quota import MACHINE_CLAIM_SECONDS, check_cloud_capacity, reserve_cloud_turn
from app.models import CloudRuntimeLease, SettingEntry, utcnow
from conftest import auth_headers, bootstrap_owner
from test_hosted_identity import hosted, hosted_app, join, register  # noqa: F401


def actor_for(auth: dict[str, Any], space_id: str | None = None) -> Actor:
    return Actor("user", auth["user"]["id"], "delegated", space_id=space_id or auth["space"]["space_id"])


def add_lease(db, auth: dict[str, Any], *, profile: str = "default", state: str = "ready",
              space_id: str | None = None) -> CloudRuntimeLease:
    suffix = uuid4().hex[:12]
    lease = CloudRuntimeLease(
        space_id=space_id or auth["space"]["space_id"],
        user_id=auth["user"]["id"],
        profile=profile,
        provider_instance_name=f"ah-{suffix}",
        zone="us-central1-a",
        machine_type="e2-small",
        worker_id=f"cloud-{suffix}",
        backend="codex",
        lifecycle_state=state,
    )
    db.add(lease)
    db.flush()
    return lease


def set_lease_state(client: TestClient, state: str) -> None:
    with client.app.state.SessionLocal() as db:
        db.query(CloudRuntimeLease).update({"lifecycle_state": state})
        db.commit()


def check(client: TestClient, auth: dict[str, Any], *, space_id: str | None = None,
          profile: str = "default", backend: str = "codex") -> None:
    with client.app.state.SessionLocal() as db:
        check_cloud_capacity(
            db, actor_for(auth, space_id), client.app.state.settings, profile=profile, backend=backend)
        db.commit()


def reserve(client: TestClient, auth: dict[str, Any], turn_id: str, *, space_id: str | None = None,
            profile: str = "default", backend: str = "codex") -> None:
    with client.app.state.SessionLocal() as db:
        reserve_cloud_turn(
            db, actor_for(auth, space_id), client.app.state.settings,
            turn_id=turn_id, profile=profile, backend=backend)
        db.commit()


def denied(call, *args: Any, **kwargs: Any) -> HTTPException:
    with pytest.raises(HTTPException) as error:
        call(*args, **kwargs)
    return error.value


def ledger_count(client: TestClient) -> int:
    with client.app.state.SessionLocal() as db:
        return db.query(HostedUsageLedger).count()


def two_tenants(client: TestClient, mailer) -> tuple[dict[str, Any], TestClient, dict[str, Any]]:
    ada = register(client, mailer, "ada@example.com")
    guest = TestClient(client.app)
    grace = register(guest, mailer, "grace@example.com")
    return ada, guest, grace


def test_quota_functions_do_nothing_for_a_self_hosted_install(client: TestClient) -> None:
    owner = bootstrap_owner(client)
    settings = client.app.state.settings
    assert settings.hosted_enabled is False
    with client.app.state.SessionLocal() as db:
        actor = actor_for(owner)
        assert check_cloud_capacity(db, actor, settings, profile="unlisted", backend="unlisted") is None
        assert reserve_cloud_turn(
            db, actor, settings, turn_id="turn-1", profile="unlisted", backend="unlisted") is None
        db.commit()
        assert db.query(HostedUsageLedger).count() == 0
        assert db.query(SettingEntry).filter(SettingEntry.key.like("hosted.%")).count() == 0


def test_reservation_is_idempotent_and_shows_in_usage(hosted) -> None:
    client, mailer = hosted
    ada = register(client, mailer, "ada@example.com")
    for _ in range(3):
        reserve(client, ada, "turn-1")
    reserve(client, ada, "turn-2")
    assert ledger_count(client) == 2

    usage = client.get("/api/auth/usage", headers=auth_headers(ada))
    assert usage.status_code == 200, usage.text
    assert usage.json() == {"active_machines": 0, "machine_limit": 1, "turns_used": 2, "turn_limit": 100}

    with client.app.state.SessionLocal() as db:
        add_lease(db, ada)
        db.commit()
    assert client.get("/api/auth/usage", headers=auth_headers(ada)).json()["active_machines"] == 1
    set_lease_state(client, "deleted")
    assert client.get("/api/auth/usage", headers=auth_headers(ada)).json()["active_machines"] == 0


def test_member_turn_budget_is_enforced_and_replays_are_free(tmp_path: Path) -> None:
    with hosted_app(tmp_path, hosted_member_turn_limit=2) as (client, mailer):
        ada = register(client, mailer, "ada@example.com")
        reserve(client, ada, "turn-1")
        reserve(client, ada, "turn-2")

        error = denied(reserve, client, ada, "turn-3")
        assert error.status_code == 429
        assert error.detail["code"] == "HOSTED_TURN_LIMIT_REACHED"
        assert (error.detail["scope"], error.detail["limit"], error.detail["used"]) == ("member", 2, 2)
        reserve(client, ada, "turn-1")
        assert ledger_count(client) == 2

        assert denied(check, client, ada).detail["code"] == "HOSTED_TURN_LIMIT_REACHED"
        with client.app.state.SessionLocal() as db:
            add_lease(db, ada)
            db.commit()
        check(client, ada)
        assert denied(reserve, client, ada, "turn-3").detail["code"] == "HOSTED_TURN_LIMIT_REACHED"


def test_account_budget_spans_every_space_of_one_account(tmp_path: Path) -> None:
    with hosted_app(tmp_path, hosted_account_turn_limit=2) as (client, mailer):
        ada = register(client, mailer, "ada@example.com")
        created = client.post("/api/spaces", headers=auth_headers(ada), json={"name": "Team", "mode": "team"})
        assert created.status_code == 200, created.text
        team = created.json()["space"]["space_id"]

        reserve(client, ada, "turn-1")
        reserve(client, ada, "turn-2", space_id=team)
        error = denied(reserve, client, ada, "turn-3", space_id=team)
        assert (error.detail["code"], error.detail["scope"]) == ("HOSTED_TURN_LIMIT_REACHED", "account")
        assert ledger_count(client) == 2


def test_space_budget_is_shared_by_its_members(tmp_path: Path) -> None:
    with hosted_app(tmp_path, hosted_space_turn_limit=2) as (client, mailer):
        ada, guest, grace = two_tenants(client, mailer)
        join(client, ada, guest, "grace@example.com")
        shared = ada["space"]["space_id"]

        reserve(client, ada, "turn-1")
        reserve(client, grace, "turn-2", space_id=shared)
        error = denied(reserve, client, grace, "turn-3", space_id=shared)
        assert (error.detail["code"], error.detail["scope"]) == ("HOSTED_TURN_LIMIT_REACHED", "space")
        reserve(client, grace, "turn-4")


def test_global_budget_is_a_ceiling_and_hides_platform_totals(tmp_path: Path) -> None:
    with hosted_app(tmp_path, hosted_global_turn_limit=1) as (client, mailer):
        ada, _, grace = two_tenants(client, mailer)
        reserve(client, ada, "turn-1")

        error = denied(reserve, client, grace, "turn-2")
        assert error.status_code == 429
        assert (error.detail["code"], error.detail["scope"]) == ("HOSTED_TURN_LIMIT_REACHED", "global")
        assert "limit" not in error.detail
        assert "used" not in error.detail


def test_only_allow_listed_backends_and_profiles_run(hosted) -> None:
    client, mailer = hosted
    ada = register(client, mailer, "ada@example.com")
    for call in (check, lambda *args, **kwargs: reserve(*args, "turn-1", **kwargs)):
        backend = denied(call, client, ada, backend="claude")
        assert (backend.status_code, backend.detail["code"]) == (403, "HOSTED_BACKEND_NOT_ALLOWED")
        profile = denied(call, client, ada, profile="gpu")
        assert (profile.status_code, profile.detail["code"]) == (403, "HOSTED_PROFILE_NOT_ALLOWED")
    assert ledger_count(client) == 0


def test_one_machine_per_member_in_a_space(tmp_path: Path) -> None:
    with hosted_app(tmp_path, hosted_cloud_profiles=["default", "large"]) as (client, mailer):
        ada = register(client, mailer, "ada@example.com")
        check(client, ada)
        with client.app.state.SessionLocal() as db:
            add_lease(db, ada)
            db.commit()
        check(client, ada)

        error = denied(check, client, ada, profile="large")
        assert error.status_code == 429
        assert (error.detail["code"], error.detail["scope"]) == ("HOSTED_MACHINE_LIMIT_REACHED", "member")
        assert (error.detail["limit"], error.detail["used"]) == (1, 1)

        set_lease_state(client, "stopped")
        assert denied(check, client, ada, profile="large").detail["scope"] == "member"
        set_lease_state(client, "deleted")
        check(client, ada, profile="large")


def test_account_machine_limit_spans_spaces(tmp_path: Path) -> None:
    with hosted_app(tmp_path, hosted_account_machine_limit=1) as (client, mailer):
        ada = register(client, mailer, "ada@example.com")
        created = client.post("/api/spaces", headers=auth_headers(ada), json={"name": "Team", "mode": "team"})
        assert created.status_code == 200, created.text
        with client.app.state.SessionLocal() as db:
            add_lease(db, ada)
            db.commit()

        error = denied(check, client, ada, space_id=created.json()["space"]["space_id"])
        assert (error.detail["code"], error.detail["scope"]) == ("HOSTED_MACHINE_LIMIT_REACHED", "account")


def test_space_machine_limit_is_shared_by_its_members(tmp_path: Path) -> None:
    with hosted_app(tmp_path, hosted_space_machine_limit=1) as (client, mailer):
        ada, guest, grace = two_tenants(client, mailer)
        join(client, ada, guest, "grace@example.com")
        with client.app.state.SessionLocal() as db:
            add_lease(db, ada)
            db.commit()

        error = denied(check, client, grace, space_id=ada["space"]["space_id"])
        assert (error.detail["code"], error.detail["scope"]) == ("HOSTED_MACHINE_LIMIT_REACHED", "space")
        check(client, grace)


def test_global_machine_ceiling_hides_platform_totals_and_frees_on_deletion(tmp_path: Path) -> None:
    with hosted_app(tmp_path, hosted_global_machine_limit=1) as (client, mailer):
        ada, _, grace = two_tenants(client, mailer)
        with client.app.state.SessionLocal() as db:
            add_lease(db, ada, state="stopped")
            db.commit()

        error = denied(check, client, grace)
        assert error.status_code == 429
        assert (error.detail["code"], error.detail["scope"]) == ("HOSTED_MACHINE_LIMIT_REACHED", "global")
        assert "limit" not in error.detail
        assert "used" not in error.detail
        assert denied(reserve, client, grace, "turn-1").detail["scope"] == "global"

        set_lease_state(client, "deleted")
        check(client, grace)
        reserve(client, grace, "turn-1")


def test_reviving_deleted_machines_cannot_overrun_the_ceiling(tmp_path: Path) -> None:
    with hosted_app(tmp_path, hosted_global_machine_limit=1) as (client, mailer):
        ada, _, grace = two_tenants(client, mailer)
        with client.app.state.SessionLocal() as db:
            add_lease(db, ada, state="deleted")
            add_lease(db, grace, state="deleted")
            db.commit()
        check(client, ada)
        check(client, grace)

        reserve(client, ada, "turn-1")
        assert denied(check, client, grace).detail["scope"] == "global"
        refused = denied(reserve, client, grace, "turn-2")
        assert (refused.detail["code"], refused.detail["scope"]) == ("HOSTED_MACHINE_LIMIT_REACHED", "global")
        assert ledger_count(client) == 1
        reserve(client, ada, "turn-1")

        with client.app.state.SessionLocal() as db:
            db.query(HostedUsageLedger).update(
                {"machine_claimed_at": utcnow() - timedelta(seconds=MACHINE_CLAIM_SECONDS + 1)})
            db.commit()
        reserve(client, grace, "turn-2")
        assert denied(reserve, client, ada, "turn-1").detail["scope"] == "global"


def test_concurrent_first_use_cannot_exceed_the_machine_ceiling(tmp_path: Path) -> None:
    with hosted_app(tmp_path, hosted_global_machine_limit=1) as (client, mailer):
        ada, _, grace = two_tenants(client, mailer)
        settings = client.app.state.settings
        barrier = Barrier(2)

        def first_use(auth: dict[str, Any]) -> str:
            with client.app.state.SessionLocal() as db:
                barrier.wait(timeout=10)
                try:
                    check_cloud_capacity(db, actor_for(auth), settings, profile="default", backend="codex")
                    add_lease(db, auth, state="requested")
                    db.commit()
                    return "created"
                except HTTPException as error:
                    db.rollback()
                    return error.detail["scope"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = sorted(pool.map(first_use, [ada, grace]))
        assert outcomes == ["created", "global"]
        with client.app.state.SessionLocal() as db:
            assert db.query(CloudRuntimeLease).count() == 1


def test_concurrent_reservations_cannot_overspend_a_budget(tmp_path: Path) -> None:
    with hosted_app(tmp_path, hosted_member_turn_limit=3) as (client, mailer):
        ada = register(client, mailer, "ada@example.com")
        settings = client.app.state.settings
        barrier = Barrier(6)

        def spend(index: int) -> str:
            with client.app.state.SessionLocal() as db:
                barrier.wait(timeout=10)
                try:
                    reserve_cloud_turn(
                        db, actor_for(ada), settings,
                        turn_id=f"turn-{index}", profile="default", backend="codex")
                    db.commit()
                    return "reserved"
                except HTTPException as error:
                    db.rollback()
                    return error.detail["code"]

        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(spend, range(6)))
        assert outcomes.count("reserved") == 3
        assert outcomes.count("HOSTED_TURN_LIMIT_REACHED") == 3
        assert ledger_count(client) == 3


def test_concurrent_replays_of_one_turn_spend_one_unit(hosted) -> None:
    client, mailer = hosted
    ada = register(client, mailer, "ada@example.com")
    settings = client.app.state.settings
    barrier = Barrier(4)

    def replay(_: int) -> str:
        with client.app.state.SessionLocal() as db:
            barrier.wait(timeout=10)
            reserve_cloud_turn(
                db, actor_for(ada), settings, turn_id="turn-1", profile="default", backend="codex")
            db.commit()
            return "reserved"

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(replay, range(4))) == ["reserved"] * 4
    assert ledger_count(client) == 1


def test_cloud_use_requires_live_operator_membership(hosted) -> None:
    client, mailer = hosted
    ada, guest, grace = two_tenants(client, mailer)
    ada_space = ada["space"]["space_id"]

    for call in (check, lambda *args, **kwargs: reserve(*args, "turn-1", **kwargs)):
        outsider = denied(call, client, grace, space_id=ada_space)
        assert (outsider.status_code, outsider.detail["code"]) == (403, "HOSTED_CLOUD_FORBIDDEN")

    join(client, ada, guest, "grace@example.com", role="viewer")
    viewer = denied(check, client, grace, space_id=ada_space)
    assert (viewer.status_code, viewer.detail["code"]) == (403, "HOSTED_CLOUD_FORBIDDEN")

    settings = client.app.state.settings
    with client.app.state.SessionLocal() as db:
        worker = Actor("worker", "cloud-worker", "worker", space_id=ada_space)
        with pytest.raises(HTTPException) as error:
            check_cloud_capacity(db, worker, settings, profile="default", backend="codex")
        assert error.value.detail["code"] == "HOSTED_CLOUD_FORBIDDEN"
    assert ledger_count(client) == 0


def test_a_turn_cannot_be_charged_to_two_tenants(hosted) -> None:
    client, mailer = hosted
    ada, _, grace = two_tenants(client, mailer)
    reserve(client, ada, "turn-1")

    conflict = denied(reserve, client, grace, "turn-1")
    assert (conflict.status_code, conflict.detail["code"]) == (409, "HOSTED_TURN_CONFLICT")
    invalid = denied(reserve, client, ada, "")
    assert (invalid.status_code, invalid.detail["code"]) == (422, "HOSTED_TURN_INVALID")
    assert ledger_count(client) == 1


def test_zero_global_limit_pauses_hosted_cloud_use(tmp_path: Path) -> None:
    with hosted_app(tmp_path, hosted_global_turn_limit=0) as (client, mailer):
        ada = register(client, mailer, "ada@example.com")
        with client.app.state.SessionLocal() as db:
            add_lease(db, ada)
            db.commit()
        for call in (check, lambda *args, **kwargs: reserve(*args, "turn-1", **kwargs)):
            paused = denied(call, client, ada)
            assert (paused.status_code, paused.detail["code"]) == (503, "HOSTED_CLOUD_PAUSED")
        assert ledger_count(client) == 0


def test_concurrency_limit_counts_turns_that_are_still_processing(tmp_path: Path) -> None:
    from app.assistant_models import AssistantThread, AssistantTurn

    with hosted_app(tmp_path, hosted_member_concurrent_turns=1) as (client, mailer):
        ada = register(client, mailer, "ada@example.com")
        with client.app.state.SessionLocal() as db:
            thread = AssistantThread(space_id=ada["space"]["space_id"], actor_id=ada["user"]["id"])
            db.add(thread)
            db.flush()
            turn = AssistantTurn(
                thread_id=thread.thread_id, request_key="first", request_sha256="0" * 64,
                text="synthetic task", lease_token="lease", lease_until=utcnow() + timedelta(minutes=2))
            db.add(turn)
            db.commit()
            running = turn.turn_id
        reserve(client, ada, running)

        busy = denied(reserve, client, ada, "turn-2")
        assert busy.status_code == 429
        assert (busy.detail["code"], busy.detail["scope"]) == ("HOSTED_CONCURRENCY_LIMIT_REACHED", "member")
        reserve(client, ada, running)

        with client.app.state.SessionLocal() as db:
            db.get(AssistantTurn, running).status = "completed"
            db.commit()
        reserve(client, ada, "turn-2")
        assert ledger_count(client) == 2


def test_usage_is_scoped_to_the_member_and_space(hosted) -> None:
    client, mailer = hosted
    ada, guest, grace = two_tenants(client, mailer)
    reserve(client, ada, "turn-1")
    reserve(client, ada, "turn-2")
    reserve(client, grace, "turn-3")
    with client.app.state.SessionLocal() as db:
        add_lease(db, ada)
        db.commit()

    assert client.get("/api/auth/usage", headers=auth_headers(ada)).json() == {
        "active_machines": 1, "machine_limit": 1, "turns_used": 2, "turn_limit": 100}
    assert guest.get("/api/auth/usage", headers=auth_headers(grace)).json() == {
        "active_machines": 0, "machine_limit": 1, "turns_used": 1, "turn_limit": 100}
    foreign = guest.get("/api/auth/usage", headers={"X-AgentHub-Space": ada["space"]["space_id"]})
    assert foreign.status_code == 403
    assert TestClient(client.app).get("/api/auth/usage").status_code == 401


def test_ledger_lists_own_rows_and_lets_space_admins_audit_only_their_space(hosted) -> None:
    client, mailer = hosted
    ada, guest, grace = two_tenants(client, mailer)
    joined = join(client, ada, guest, "grace@example.com")
    shared = ada["space"]["space_id"]
    reserve(client, ada, "turn-1")
    reserve(client, grace, "turn-2", space_id=shared)
    reserve(client, grace, "turn-3")

    def turns(browser: TestClient, auth: dict[str, Any], scope: str = "member") -> list[str]:
        response = browser.get(f"/api/auth/usage/ledger?scope={scope}", headers=auth_headers(auth))
        assert response.status_code == 200, response.text
        return sorted(item["turn_id"] for item in response.json()["items"])

    assert turns(guest, joined) == ["turn-2"]
    assert turns(guest, grace) == ["turn-3"]
    assert turns(guest, grace, "space") == ["turn-3"]
    assert turns(client, ada) == ["turn-1"]
    assert turns(client, ada, "space") == ["turn-1", "turn-2"]

    refused = guest.get("/api/auth/usage/ledger?scope=space", headers=auth_headers(joined))
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "FORBIDDEN"
