from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from conftest import auth_headers, bootstrap_owner

PASSWORD = "Correct Horse Battery Staple 42"
REQUEST_CODE = "/api/auth/register/request"
REGISTER = "/api/auth/register"
WORKER = {
    "worker_id": "operator-machine",
    "machine_name": "Operator",
    "os": "linux",
    "reachable_backends": ["codex"],
    "workspace_roots": ["/srv/operator"],
    "capabilities": {},
}


class FakeMailer:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.fail = False

    def send_verification_code(self, *, email: str, code: str, ttl_minutes: int) -> None:
        if self.fail:
            raise RuntimeError("mail relay unavailable")
        self.sent.append((email, code))

    def wait_for(self, count: int) -> None:
        eventually(lambda: len(self.sent) >= count, f"{count} verification mails")

    def code_for(self, email: str) -> str:
        eventually(lambda: any(recipient == email for recipient, _ in self.sent), f"mail to {email}")
        return next(code for recipient, code in reversed(self.sent) if recipient == email)


def eventually(predicate: Callable[[], bool], what: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.01)


def hosted_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "environment": "test",
        "database_url": f"sqlite+pysqlite:///{(tmp_path / 'hosted.db').as_posix()}",
        "bootstrap_token": "bootstrap-test-token",
        "cookie_secure": False,
        "rate_limit_enabled": False,
        "file_transfer_dir": str(tmp_path / "transfers"),
        "hosted_enabled": True,
        "hosted_registration_enabled": True,
        "hosted_verification_ip_hourly_limit": 1000,
        "smtp_host": "smtp.example.com",
        "smtp_from": "AgentHub <no-reply@example.com>",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


@contextmanager
def hosted_app(tmp_path: Path, **overrides: Any) -> Iterator[tuple[TestClient, FakeMailer]]:
    from app.core.database import reset_database
    from app.factory import create_app

    app = create_app(settings=hosted_settings(tmp_path, **overrides))
    reset_database(app.state.db_engine)
    mailer = FakeMailer()
    if app.state.hosted_mailer is not None:
        app.state.hosted_mailer = mailer
    try:
        with TestClient(app) as client:
            yield client, mailer
    finally:
        app.state.db_engine.dispose()


@pytest.fixture
def hosted(tmp_path: Path) -> Iterator[tuple[TestClient, FakeMailer]]:
    with hosted_app(tmp_path) as pair:
        yield pair


def request_code(client: TestClient, mailer: FakeMailer, email: str) -> str:
    response = client.post(REQUEST_CODE, json={"email": email})
    assert response.status_code == 200, response.text
    return mailer.code_for(email.strip().lower())


def submit(client: TestClient, email: str, code: str, password: str = PASSWORD):
    return client.post(REGISTER, json={"email": email, "password": password, "code": code})


def register(client: TestClient, mailer: FakeMailer, email: str) -> dict[str, Any]:
    response = submit(client, email, request_code(client, mailer, email))
    assert response.status_code == 200, response.text
    return response.json()


def join(owner_client: TestClient, owner: dict[str, Any], guest_client: TestClient, email: str,
         role: str = "operator") -> dict[str, Any]:
    invite = owner_client.post("/api/invites", headers=auth_headers(owner), json={"email": email, "role": role})
    assert invite.status_code == 200, invite.text
    accepted = guest_client.post("/api/invites/accept", json={
        "invite_token": invite.json()["invite_token"], "email": email, "password": PASSWORD})
    assert accepted.status_code == 200, accepted.text
    return accepted.json()


def age_challenges(client: TestClient, **delta: float) -> None:
    from app.hosted_models import HostedEmailChallenge

    with client.app.state.SessionLocal() as db:
        for row in db.query(HostedEmailChallenge).all():
            row.created_at = row.created_at - timedelta(**delta)
        db.commit()


def test_hosted_status_is_public_and_reflects_configuration(hosted) -> None:
    client, _ = hosted
    response = client.get("/api/auth/hosted")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "enabled": True,
        "registration_enabled": True,
        "cloud_enabled": False,
        "verification_required": True,
    }


@pytest.mark.parametrize("url,key", [
    ("http://agenthub.example.com", "ad" * 32),
    ("https://other.test@agenthub.example.com", "ad" * 32),
    ("https://agenthub.example.com/test", "ad" * 32),
    ("https://agenthub.example.com", ""),
    ("https://agenthub.example.com", "bad"),
    ("https://agenthub.example.com", "bb" * 32),
])
def test_local_gateway_rejects_invalid_destinations_and_reused_keys(tmp_path: Path, url: str, key: str) -> None:
    with pytest.raises(ValueError, match="Local inference"):
        hosted_settings(tmp_path, cloud_runtime_enabled=True, cloud_runtime_project_id="project-test",
                        cloud_runtime_public_base_url=url, hosted_gateway_provider="local",
                        secret_encryption_key="bb" * 32, hosted_local_key=key)


def test_hosted_status_reports_cloud_only_while_it_can_be_used(tmp_path: Path) -> None:
    from app.hosted_identity import public_status

    cloud = {
        "cloud_runtime_enabled": True,
        "cloud_runtime_project_id": "project-test",
        "cloud_runtime_public_base_url": "https://agenthub.example.com",
    }
    assert public_status(hosted_settings(tmp_path, **cloud), FakeMailer())["cloud_enabled"] is False
    cloud["hosted_gateway_provider"] = "vertex"
    assert public_status(hosted_settings(tmp_path, **cloud), FakeMailer())["cloud_enabled"] is True
    paused = hosted_settings(tmp_path, hosted_global_turn_limit=0, **cloud)
    assert public_status(paused, FakeMailer())["cloud_enabled"] is False
    closed = hosted_settings(tmp_path, hosted_registration_enabled=False, smtp_host="", smtp_from="")
    assert public_status(closed, None) == {
        "enabled": True,
        "registration_enabled": False,
        "cloud_enabled": False,
        "verification_required": True,
    }


def test_self_hosted_install_reports_hosted_off_and_keeps_bootstrap_and_invites(client: TestClient) -> None:
    assert client.get("/api/auth/hosted").json() == {
        "enabled": False,
        "registration_enabled": False,
        "cloud_enabled": False,
        "verification_required": False,
    }
    requested = client.post(REQUEST_CODE, json={"email": "ada@example.com"})
    assert requested.status_code == 404
    assert requested.json()["detail"]["code"] == "HOSTED_REGISTRATION_DISABLED"
    assert submit(client, "ada@example.com", "123456").status_code == 404

    owner = bootstrap_owner(client)
    assert owner["user"]["role"] == "owner"
    usage = client.get("/api/auth/usage", headers=auth_headers(owner))
    assert usage.status_code == 404
    assert usage.json()["detail"]["code"] == "HOSTED_DISABLED"

    invited = join(client, owner, TestClient(client.app), "member@example.com")
    assert invited["user"]["role"] == "operator"
    assert invited["space"]["space_id"] == owner["space"]["space_id"]

    from app.hosted_models import HostedAccount, HostedEmailChallenge

    with client.app.state.SessionLocal() as db:
        assert db.query(HostedAccount).count() == 0
        assert db.query(HostedEmailChallenge).count() == 0


def test_registration_verifies_the_mailbox_and_creates_a_private_space(hosted) -> None:
    client, mailer = hosted
    auth = register(client, mailer, "Ada@Example.com")

    assert set(auth) == {"user", "csrf_token", "space"}
    assert auth["user"]["email"] == "ada@example.com"
    assert auth["user"]["role"] == "viewer"
    assert auth["csrf_token"] == client.cookies.get("agenthub_csrf")
    assert client.cookies.get("agenthub_session")
    assert auth["space"]["role"] == "owner"
    assert auth["space"]["mode"] == "private"
    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["space"] == auth["space"]

    from app.hosted_models import HostedAccount
    from app.models import ResourceAccessBootstrap, SpaceMembership, User

    with client.app.state.SessionLocal() as db:
        user = db.get(User, auth["user"]["id"])
        assert user.password_hash.startswith("$argon2id$")
        account = db.get(HostedAccount, user.id)
        assert account.space_id == auth["space"]["space_id"]
        assert account.email_verified_at is not None
        memberships = db.query(SpaceMembership).filter(SpaceMembership.user_id == user.id).all()
        assert [(row.space_id, row.role) for row in memberships] == [(auth["space"]["space_id"], "owner")]
        assert db.get(ResourceAccessBootstrap, auth["space"]["space_id"]).legacy_owner_id == user.id

    returning = TestClient(client.app)
    signed_in = returning.post("/api/auth/login", json={"email": "ada@example.com", "password": PASSWORD})
    assert signed_in.status_code == 200, signed_in.text
    assert signed_in.json()["space"] == auth["space"]
    assert returning.get("/api/workers", headers=auth_headers(signed_in.json())).json() == {"items": []}


def test_first_registrant_on_an_empty_database_gets_no_platform_authority(tmp_path: Path) -> None:
    with hosted_app(tmp_path, worker_registration_token="worker-register-test-token") as (client, mailer):
        auth = register(client, mailer, "ada@example.com")

        from app.core.spaces import ensure_default_space
        from app.models import Space, SpaceMembership, User

        with client.app.state.SessionLocal() as db:
            assert db.query(User).filter(User.role.in_(["owner", "admin"])).count() == 0
            assert ensure_default_space(db).space_id == "spc_default"
            assert db.query(Space).order_by(Space.created_at.asc()).first().space_id == "spc_default"
            assert db.query(SpaceMembership).filter(SpaceMembership.space_id == "spc_default").count() == 0
        assert auth["space"]["space_id"] != "spc_default"
        assert [item["space_id"] for item in client.get("/api/spaces").json()["items"]] == [auth["space"]["space_id"]]
        assert client.get("/api/auth/me", headers={"X-AgentHub-Space": "spc_default"}).status_code == 403

        takeover = client.post("/api/auth/bootstrap", json={
            "bootstrap_token": "bootstrap-test-token", "email": "ada@example.com", "password": PASSWORD})
        assert takeover.status_code == 409

        registered = client.post(
            "/api/workers/register", headers={"Authorization": "Bearer worker-register-test-token"}, json=WORKER)
        assert registered.status_code == 200, registered.text
        assert registered.json()["worker"]["space_id"] == "spc_default"
        assert client.get("/api/workers", headers=auth_headers(auth)).json() == {"items": []}


def test_operator_owner_and_registrants_stay_in_separate_spaces(hosted) -> None:
    client, mailer = hosted
    operator = bootstrap_owner(client, "operator@example.com")
    tenant = TestClient(client.app)
    ada = register(tenant, mailer, "ada@example.com")

    assert ada["user"]["role"] == "viewer"
    assert ada["space"]["space_id"] != operator["space"]["space_id"]
    operator_space = {"X-AgentHub-Space": operator["space"]["space_id"]}
    assert tenant.get("/api/auth/me", headers=operator_space).status_code == 403
    assert client.get("/api/auth/me", headers={"X-AgentHub-Space": ada["space"]["space_id"]}).status_code == 403

    from app.core.spaces import ensure_default_space
    from app.models import Space

    with client.app.state.SessionLocal() as db:
        assert ensure_default_space(db).space_id == operator["space"]["space_id"]
        assert db.get(Space, "spc_default") is None


def test_hosted_bootstrap_requires_an_explicitly_configured_token(tmp_path: Path) -> None:
    with hosted_app(tmp_path, bootstrap_token=None) as (client, _):
        refused = client.post("/api/auth/bootstrap", json={
            "bootstrap_token": client.app.state.bootstrap_token,
            "email": "operator@example.com",
            "password": PASSWORD,
        })
        assert refused.status_code == 403
        assert refused.json()["detail"]["code"] == "BOOTSTRAP_TOKEN_REQUIRED"

        from app.models import User

        with client.app.state.SessionLocal() as db:
            assert db.query(User).count() == 0


def test_code_is_single_use(hosted) -> None:
    client, mailer = hosted
    code = request_code(client, mailer, "ada@example.com")
    assert submit(client, "ada@example.com", code).status_code == 200

    replay = submit(TestClient(client.app), "ada@example.com", code)
    assert replay.status_code == 400
    assert replay.json()["detail"]["code"] == "HOSTED_VERIFICATION_INVALID"

    from app.models import User

    with client.app.state.SessionLocal() as db:
        assert db.query(User).count() == 1


def test_wrong_codes_exhaust_the_challenge(hosted) -> None:
    client, mailer = hosted
    code = request_code(client, mailer, "ada@example.com")
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        attempt = submit(client, "ada@example.com", wrong)
        assert attempt.status_code == 400
        assert attempt.json()["detail"]["code"] == "HOSTED_VERIFICATION_INVALID"
    assert submit(client, "ada@example.com", code).status_code == 400

    from app.models import Space, User

    with client.app.state.SessionLocal() as db:
        assert db.query(User).count() == 0
        assert db.query(Space).count() == 0


def test_malformed_codes_are_rejected_without_spending_attempts(hosted) -> None:
    client, mailer = hosted
    code = request_code(client, mailer, "ada@example.com")
    for malformed in ("12345", "1234567", "12 34", "abcdef", "１２３４５６"):
        assert submit(client, "ada@example.com", malformed).status_code == 400
    assert submit(client, "ada@example.com", f" {code[:3]} {code[3:]} ").status_code == 200


def test_expired_code_is_rejected(hosted) -> None:
    client, mailer = hosted
    code = request_code(client, mailer, "ada@example.com")

    from app.hosted_models import HostedEmailChallenge
    from app.models import utcnow

    with client.app.state.SessionLocal() as db:
        db.query(HostedEmailChallenge).update({"expires_at": utcnow() - timedelta(seconds=1)})
        db.commit()
    assert submit(client, "ada@example.com", code).status_code == 400


def test_a_new_code_replaces_the_previous_one(hosted) -> None:
    client, mailer = hosted
    first = request_code(client, mailer, "ada@example.com")
    age_challenges(client, minutes=2)
    assert client.post(REQUEST_CODE, json={"email": "ada@example.com"}).status_code == 200
    mailer.wait_for(2)
    second = mailer.sent[-1][1]

    if first != second:
        assert submit(client, "ada@example.com", first).status_code == 400
    assert submit(client, "ada@example.com", second).status_code == 200


def test_weak_or_oversized_passwords_are_refused_before_any_account_exists(hosted) -> None:
    client, mailer = hosted
    code = request_code(client, mailer, "ada@example.com")
    assert submit(client, "ada@example.com", code, password="too-short").status_code == 422
    assert submit(client, "ada@example.com", code, password="x" * 257).status_code == 422
    assert submit(client, "ada@example.com", code).status_code == 200


def test_requests_for_registered_addresses_look_identical_and_send_nothing(hosted) -> None:
    client, mailer = hosted
    register(client, mailer, "ada@example.com")
    age_challenges(client, minutes=2)

    anonymous = TestClient(client.app)
    fresh = anonymous.post(REQUEST_CODE, json={"email": "grace@example.com"})
    known = anonymous.post(REQUEST_CODE, json={"email": "ada@example.com"})
    alias = anonymous.post(REQUEST_CODE, json={"email": "ada+second@example.com"})
    assert fresh.status_code == known.status_code == alias.status_code == 200
    assert fresh.json() == known.json() == alias.json()
    assert fresh.json()["ok"] is True

    mailer.wait_for(2)
    assert [recipient for recipient, _ in mailer.sent] == ["ada@example.com", "grace@example.com"]

    from app.hosted_models import HostedEmailChallenge
    from app.models import User

    with client.app.state.SessionLocal() as db:
        suppressed = db.query(HostedEmailChallenge).filter(HostedEmailChallenge.delivery == "suppressed").all()
        assert sorted(row.email for row in suppressed) == ["ada+second@example.com", "ada@example.com"]
        assert db.query(User).count() == 1

    for email in ("ada@example.com", "ada+second@example.com", "nobody@example.com"):
        guess = submit(anonymous, email, "000000")
        assert guess.status_code == 400
        assert guess.json()["detail"]["code"] == "HOSTED_VERIFICATION_INVALID"


def test_resend_cooldown_sends_one_mail(hosted) -> None:
    client, mailer = hosted
    for _ in range(3):
        assert client.post(REQUEST_CODE, json={"email": "ada@example.com"}).status_code == 200
    mailer.wait_for(1)
    assert len(mailer.sent) == 1

    from app.hosted_models import HostedEmailChallenge

    with client.app.state.SessionLocal() as db:
        assert db.query(HostedEmailChallenge).count() == 1


def test_hourly_cap_per_mailbox(tmp_path: Path) -> None:
    with hosted_app(tmp_path, hosted_verification_email_hourly_limit=2) as (client, mailer):
        for _ in range(3):
            assert client.post(REQUEST_CODE, json={"email": "ada@example.com"}).status_code == 200
            age_challenges(client, minutes=2)
        mailer.wait_for(2)
        assert len(mailer.sent) == 2


def test_hourly_cap_per_requester_ignores_spoofed_forwarding_headers(tmp_path: Path) -> None:
    with hosted_app(tmp_path, hosted_verification_ip_hourly_limit=2) as (client, mailer):
        for name in ("ada", "grace"):
            assert client.post(REQUEST_CODE, json={"email": f"{name}@example.com"}).status_code == 200

        blocked = client.post(REQUEST_CODE, json={"email": "linus@example.com"})
        assert blocked.status_code == 429
        assert blocked.json()["detail"]["code"] == "HOSTED_VERIFICATION_RATE_LIMITED"
        assert blocked.headers["retry-after"] == "3600"
        spoofed = client.post(
            REQUEST_CODE, headers={"X-Forwarded-For": "198.51.100.7"}, json={"email": "linus@example.com"})
        assert spoofed.status_code == 429

        elsewhere = TestClient(client.app, client=("203.0.113.10", 50000))
        assert elsewhere.post(REQUEST_CODE, json={"email": "linus@example.com"}).status_code == 200
        mailer.wait_for(3)
        assert len(mailer.sent) == 3


def test_daily_mail_ceiling_stops_every_requester(tmp_path: Path) -> None:
    with hosted_app(tmp_path, hosted_verification_daily_limit=1) as (client, mailer):
        assert client.post(REQUEST_CODE, json={"email": "ada@example.com"}).status_code == 200
        elsewhere = TestClient(client.app, client=("203.0.113.10", 50000))
        stopped = elsewhere.post(REQUEST_CODE, json={"email": "grace@example.com"})
        assert stopped.status_code == 503
        assert stopped.json()["detail"]["code"] == "HOSTED_VERIFICATION_UNAVAILABLE"
        mailer.wait_for(1)
        assert len(mailer.sent) == 1


def test_account_ceiling_stops_sign_up_and_keeps_a_verified_code_usable(tmp_path: Path) -> None:
    with hosted_app(tmp_path, hosted_max_accounts=1) as (client, mailer):
        ada_code = request_code(client, mailer, "ada@example.com")
        guest = TestClient(client.app)
        grace_code = request_code(guest, mailer, "grace@example.com")
        assert submit(client, "ada@example.com", ada_code).status_code == 200

        full = submit(guest, "grace@example.com", grace_code)
        assert full.status_code == 503
        assert full.json()["detail"]["code"] == "HOSTED_REGISTRATION_FULL"
        late = TestClient(client.app).post(REQUEST_CODE, json={"email": "linus@example.com"})
        assert late.status_code == 503
        assert late.json()["detail"]["code"] == "HOSTED_REGISTRATION_FULL"
        assert [recipient for recipient, _ in mailer.sent] == ["ada@example.com", "grace@example.com"]

        from app.models import Space, User

        with client.app.state.SessionLocal() as db:
            assert db.query(User).count() == 1
            assert db.query(Space).count() == 2

        client.app.state.settings.hosted_max_accounts = 2
        assert submit(guest, "grace@example.com", grace_code).status_code == 200


def test_mail_failure_is_recorded_without_changing_the_response(hosted) -> None:
    client, mailer = hosted
    mailer.fail = True
    response = client.post(REQUEST_CODE, json={"email": "ada@example.com"})
    assert response.status_code == 200
    assert response.json()["ok"] is True

    from app.hosted_models import HostedEmailChallenge

    def failed() -> bool:
        with client.app.state.SessionLocal() as db:
            return [row.delivery for row in db.query(HostedEmailChallenge).all()] == ["failed"]

    eventually(failed, "the failed delivery to be recorded")
    assert mailer.sent == []


def test_email_domain_allow_list(tmp_path: Path) -> None:
    with hosted_app(tmp_path, hosted_allowed_email_domains=["example.org"]) as (client, mailer):
        refused = client.post(REQUEST_CODE, json={"email": "ada@example.com"})
        assert refused.status_code == 403
        assert refused.json()["detail"]["code"] == "HOSTED_EMAIL_DOMAIN_NOT_ALLOWED"
        assert client.post(REQUEST_CODE, json={"email": "ada@example.org"}).status_code == 200
        mailer.wait_for(1)
        assert [recipient for recipient, _ in mailer.sent] == ["ada@example.org"]


def test_invitations_join_verified_accounts_but_never_create_them(hosted) -> None:
    client, mailer = hosted
    owner = register(client, mailer, "ada@example.com")
    invite = client.post(
        "/api/invites", headers=auth_headers(owner), json={"email": "grace@example.com", "role": "admin"})
    assert invite.status_code == 200, invite.text
    acceptance = {
        "invite_token": invite.json()["invite_token"], "email": "grace@example.com", "password": PASSWORD}

    guest = TestClient(client.app)
    refused = guest.post("/api/invites/accept", json=acceptance)
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "HOSTED_VERIFIED_ACCOUNT_REQUIRED"

    from app.models import User

    with client.app.state.SessionLocal() as db:
        assert db.query(User).count() == 1

    grace = register(guest, mailer, "grace@example.com")
    joined = guest.post("/api/invites/accept", json=acceptance)
    assert joined.status_code == 200, joined.text
    assert joined.json()["user"]["id"] == grace["user"]["id"]
    assert joined.json()["user"]["role"] == "viewer"
    assert joined.json()["space"]["space_id"] == owner["space"]["space_id"]
    assert joined.json()["space"]["role"] == "admin"


def test_sign_up_endpoints_share_the_login_rate_limit(tmp_path: Path) -> None:
    limits = {"rate_limit_enabled": True, "login_rate_limit_count": 2, "login_rate_limit_window_seconds": 60}
    with hosted_app(tmp_path, **limits) as (client, _):
        for name in ("ada", "grace"):
            assert client.post(REQUEST_CODE, json={"email": f"{name}@example.com"}).status_code == 200
        assert client.post(REQUEST_CODE, json={"email": "linus@example.com"}).status_code == 429
        for _ in range(2):
            assert submit(client, "ada@example.com", "not-a-code").status_code == 400
        assert submit(client, "ada@example.com", "not-a-code").status_code == 429


@pytest.mark.parametrize(
    ("address", "key"),
    [
        ("ada@example.com", "ada@example.com"),
        ("ada+work@example.com", "ada@example.com"),
        ("first.last@example.com", "first.last@example.com"),
        ("a.d.a+work@gmail.com", "ada@gmail.com"),
        ("ada@googlemail.com", "ada@gmail.com"),
    ],
)
def test_one_mailbox_maps_to_one_account_key(address: str, key: str) -> None:
    from app.hosted_identity import email_key

    assert email_key(address) == key


def test_hosted_mode_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("AGENTHUB_HOSTED_ENABLED", "AGENTHUB_HOSTED_REGISTRATION_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None)
    assert settings.hosted_enabled is False
    assert settings.hosted_registration_enabled is False


def test_hosted_registration_requires_explicit_mail_configuration() -> None:
    registration = {"_env_file": None, "hosted_enabled": True, "hosted_registration_enabled": True}
    relay = {"smtp_host": "smtp.example.com", "smtp_from": "no-reply@example.com"}
    with pytest.raises(ValueError, match="AGENTHUB_SMTP_HOST"):
        Settings(**registration)
    with pytest.raises(ValueError, match="AGENTHUB_SMTP_FROM"):
        Settings(**registration, smtp_host="smtp.example.com", smtp_from="not-an-address")
    with pytest.raises(ValueError, match="AGENTHUB_HOSTED_ENABLED"):
        Settings(_env_file=None, hosted_registration_enabled=True, **relay)
    with pytest.raises(ValueError, match="configured together"):
        Settings(**registration, **relay, smtp_username="mailer")
    assert Settings(**registration, **relay).smtp_security == "starttls"


def test_hosted_production_requires_transport_security() -> None:
    production = {
        "_env_file": None,
        "environment": "production",
        "secret_encryption_key": "k" * 40,
        "hosted_enabled": True,
    }
    with pytest.raises(ValueError, match="AGENTHUB_COOKIE_SECURE"):
        Settings(**production, cookie_secure=False)
    with pytest.raises(ValueError, match="AGENTHUB_SMTP_SECURITY"):
        Settings(
            **production,
            hosted_registration_enabled=True,
            smtp_host="smtp.example.com",
            smtp_from="no-reply@example.com",
            smtp_security="none",
        )


def test_cloud_backend_must_be_allow_listed_for_hosted_mode() -> None:
    with pytest.raises(ValueError, match="AGENTHUB_HOSTED_CLOUD_BACKENDS"):
        Settings(
            _env_file=None,
            hosted_enabled=True,
            cloud_runtime_enabled=True,
            cloud_runtime_project_id="project-test",
            cloud_runtime_public_base_url="https://agenthub.example.com",
            cloud_runtime_backend="claude",
        )


def test_hosted_lists_accept_operator_friendly_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTHUB_HOSTED_ALLOWED_EMAIL_DOMAINS", "Example.com, @example.org")
    monkeypatch.setenv("AGENTHUB_HOSTED_CLOUD_BACKENDS", '["codex","claude"]')
    monkeypatch.setenv("AGENTHUB_HOSTED_CLOUD_PROFILES", "default")
    settings = Settings(_env_file=None)
    assert settings.hosted_allowed_email_domains == ["example.com", "example.org"]
    assert settings.hosted_cloud_backends == ["codex", "claude"]
    assert settings.hosted_cloud_profiles == ["default"]


def test_smtp_mailer_uses_starttls_and_the_configured_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import smtplib

    from app.hosted_mail import SmtpMailer, build_mailer

    sessions: list[Any] = []

    class FakeSmtp:
        def __init__(self, host: str, port: int, timeout: float | None = None) -> None:
            self.calls: list[tuple[Any, ...]] = [("connect", host, port)]
            sessions.append(self)

        def __enter__(self) -> "FakeSmtp":
            return self

        def __exit__(self, *_error: object) -> bool:
            self.calls.append(("quit",))
            return False

        def starttls(self, context: object = None) -> None:
            self.calls.append(("starttls",))

        def login(self, username: str, password: str) -> None:
            self.calls.append(("login", username, password))

        def send_message(self, message: Any) -> None:
            self.calls.append(("send", message))

    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    settings = hosted_settings(
        tmp_path, smtp_port=2525, smtp_username="mailer", smtp_password="synthetic-relay-password")
    assert isinstance(build_mailer(settings), SmtpMailer)
    assert build_mailer(hosted_settings(tmp_path, hosted_registration_enabled=False)) is None

    SmtpMailer(settings).send_verification_code(email="ada@example.com", code="246810", ttl_minutes=10)

    calls = sessions[0].calls
    assert [call[0] for call in calls] == ["connect", "starttls", "login", "send", "quit"]
    assert calls[0] == ("connect", "smtp.example.com", 2525)
    assert calls[2] == ("login", "mailer", "synthetic-relay-password")
    message = calls[3][1]
    assert message["To"] == "ada@example.com"
    assert message["From"] == "AgentHub <no-reply@example.com>"
    assert "验证码" in message["Subject"]
    assert "246810" not in message["Subject"]
    assert "246810" in message.get_content()


def test_username_registration_never_claims_an_inbox_and_limits_new_accounts(tmp_path: Path) -> None:
    from app.hosted_models import HostedAccount
    from app.models import CloudRuntimeLease

    with hosted_app(tmp_path, hosted_registration_method="username", smtp_host="", smtp_from="",
                    hosted_verification_ip_hourly_limit=2, hosted_max_accounts=3) as (client, mailer):
        status = client.get("/api/auth/hosted").json()
        assert status["username_registration"] and status["registration_enabled"] and not status["verification_required"]
        assert client.post(REQUEST_CODE, json={"email": "ada@example.com"}).status_code == 403
        assert submit(client, "ada@example.com", "111111").status_code == 403
        def signup(name):
            return client.post(REGISTER, json={"username": name, "password": PASSWORD})
        for name in ("ada@example.com", "x", "a/bc", "1-test", "a" * 33):
            assert signup(name).status_code == 422
        assert client.post(REGISTER, json={"username":"test_me","password":"123"}).status_code == 422
        first = signup("Test_me")
        assert first.status_code == 200, first.text
        user = first.json()["user"]
        assert user["email"] == "test_me@id.agenthub.example" and user["role"] == "viewer"
        assert signup("test_ME").status_code == 409
        client.cookies.clear()
        login = client.post("/api/auth/login", json={"username":"TEST_me", "password":PASSWORD})
        assert login.status_code == 200 and login.json()["space"] == first.json()["space"]
        second = signup("Another-id")
        assert second.status_code == 200 and second.json()["space"] != first.json()["space"]
        assert signup("Third").status_code == 429
        assert not mailer.sent
        with client.app.state.SessionLocal() as db:
            assert db.query(HostedAccount).count() == 2
            assert all(item.email_verified_at is None for item in db.query(HostedAccount))
            assert db.query(CloudRuntimeLease).count() == 0


def test_username_cannot_bypass_email_verification_or_domain_allowlist(hosted, tmp_path: Path) -> None:
    client, mailer = hosted
    assert client.post(REGISTER, json={"username":"member","password":PASSWORD}).status_code == 404
    assert client.post(REQUEST_CODE, json={"email":"ada@id.agenthub.example"}).status_code == 403
    assert not mailer.sent
    with pytest.raises(ValueError, match="ALLOWED_EMAIL_DOMAINS"):
        hosted_settings(tmp_path, hosted_registration_method="username", hosted_allowed_email_domains=["example.com"])
