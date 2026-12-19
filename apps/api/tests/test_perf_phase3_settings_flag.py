"""Phase 3 API contract tests: repeatable snapshot, td2_ timeline digest, auth echo headers, settings policy & continuity token, cursor pagination, and G3-3 dual-identity fixture."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from app.core.config import Settings
from app.core.database import reset_database
from app.core.deps import SESSION_COOKIE, compute_session_cookie_tag
from app.core.json import dumps_json
from app.core.phase2_ddl import SYNC_DB_INCARNATION_SETTING, SYNC_RESTORE_ID_SETTING
from app.core.resource_access import initialize_space_access
from app.core.security import hash_password, hash_token
from app.core.space_changelog import begin_readonly_repeatable_snapshot, open_readonly_snapshot_session
from app.factory import create_app
from app.models import (
    AccessToken,
    AgentSession,
    AgentTimeline,
    SettingEntry,
    Space,
    SpaceMembership,
    User,
    Worker,
    WorkerGrant,
)
from tests.conftest import auth_headers, bootstrap_owner, create_worker, login

EMPTY_TD2_DIGEST = "td2_4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"
TD2_RE = re.compile(r"^td2_[0-9a-f]{64}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
ACL_TOKEN_RE = re.compile(r"^at2_[0-9a-f]{40}$")


def _make_app_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **env_overrides: str) -> TestClient:
    tmp_path.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "p3-api.db"
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", f"sqlite+pysqlite:///{db_path.as_posix()}")
    monkeypatch.setenv("AGENTHUB_BOOTSTRAP_TOKEN", "bootstrap-test-token")
    monkeypatch.setenv("AGENTHUB_WORKER_REGISTRATION_TOKEN", "worker-register-test-token")
    monkeypatch.setenv("AGENTHUB_COOKIE_SECURE", "false")
    monkeypatch.setenv("AGENTHUB_RATE_LIMIT_ENABLED", "false")
    monkeypatch.setenv("AGENTHUB_CORS_ORIGINS", '["http://localhost:43073"]')
    monkeypatch.setenv("AGENTHUB_FILE_TRANSFER_DIR", str(tmp_path / "transfers"))
    for k, v in env_overrides.items():
        monkeypatch.setenv(k, v)
    app = create_app()
    reset_database(app.state.db_engine)
    return TestClient(app)


def test_settings_readonly_cache_flag_and_continuity_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings(_env_file=None).readonly_local_cache_disabled is False

    with _make_app_client(tmp_path / "default_enabled", monkeypatch) as client:
        boot = bootstrap_owner(client)
        headers = auth_headers(boot)
        resp = client.get("/api/settings", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert isinstance(body["features"], dict)
        assert all(isinstance(v, bool) for v in body["features"].values())
        assert body["features"]["readonly_local_cache_disabled"] is False
        cont_1 = body["options"]["cache_continuity_token"]
        assert HEX64_RE.fullmatch(cont_1) is not None

        with client.app.state.SessionLocal() as db:
            rows = dict(
                db.execute(
                    text(
                        "SELECT key, value_json FROM setting_entries "
                        "WHERE scope_type = 'system' AND scope_id = 'global' "
                        "AND key IN (:k1, :k2)"
                    ),
                    {"k1": SYNC_DB_INCARNATION_SETTING, "k2": SYNC_RESTORE_ID_SETTING},
                ).all()
            )
            inc = json.loads(rows[SYNC_DB_INCARNATION_SETTING])
            rest = json.loads(rows[SYNC_RESTORE_ID_SETTING])
            expected_cont = hashlib.sha256(
                f"agenthub-cache-cont-v1|{inc}|{rest}".encode("utf-8")
            ).hexdigest()
            assert cont_1 == expected_cont

            # Simulate DB restore changing restore_id -> continuity token changes deterministically
            new_restore_id = "f" * 32 if rest != "f" * 32 else "e" * 32
            db.execute(
                text(
                    "UPDATE setting_entries SET value_json = :val "
                    "WHERE scope_type = 'system' AND scope_id = 'global' AND key = :k"
                ),
                {"val": json.dumps(new_restore_id), "k": SYNC_RESTORE_ID_SETTING},
            )
            db.commit()

        resp_rotated = client.get("/api/settings", headers=headers)
        assert resp_rotated.status_code == 200
        cont_2 = resp_rotated.json()["options"]["cache_continuity_token"]
        assert HEX64_RE.fullmatch(cont_2) is not None
        assert cont_2 != cont_1

        # Remove Phase 2 metadata -> cache_continuity_token falls back to ""
        with client.app.state.SessionLocal() as db:
            db.query(SettingEntry).filter(
                SettingEntry.scope_type == "system",
                SettingEntry.scope_id == "global",
                SettingEntry.key == SYNC_RESTORE_ID_SETTING,
            ).delete()
            db.commit()

        resp_missing = client.get("/api/settings", headers=headers)
        assert resp_missing.status_code == 200
        assert resp_missing.json()["options"]["cache_continuity_token"] == ""
    client.app.state.db_engine.dispose()

    with _make_app_client(
        tmp_path / "flag_disabled",
        monkeypatch,
        AGENTHUB_READONLY_LOCAL_CACHE_DISABLED="true",
    ) as disabled_client:
        boot = bootstrap_owner(disabled_client)
        resp = disabled_client.get("/api/settings", headers=auth_headers(boot))
        assert resp.status_code == 200
        assert resp.json()["features"]["readonly_local_cache_disabled"] is True
    disabled_client.app.state.db_engine.dispose()


def test_cors_expose_headers_and_auth_provenance_echo_contract(client: TestClient) -> None:
    # 1. Unauthenticated /api/auth/me without credentials + CORS expose_headers check
    unauth = client.get("/api/auth/me", headers={"Origin": "http://localhost:43073"})
    assert unauth.status_code == 401
    assert unauth.json()["detail"]["code"] == "AUTH_REQUIRED"
    assert unauth.headers["X-AgentHub-Credential-Selected"] == "none"
    assert unauth.headers["X-AgentHub-Authenticated-Actor-Mode"] == "unauthenticated"
    assert unauth.headers["X-AgentHub-Inbound-Cookie-Tag"] == "none"
    exposed = {
        h.strip()
        for h in unauth.headers.get("access-control-expose-headers", "").split(",")
        if h.strip()
    }
    assert {
        "X-AgentHub-Credential-Selected",
        "X-AgentHub-Authenticated-Actor-Mode",
        "X-AgentHub-Inbound-Cookie-Tag",
    }.issubset(exposed)

    # 2. Bootstrap returns issued_session_tag matching newly issued session cookie
    boot_resp = client.post(
        "/api/auth/bootstrap",
        json={
            "bootstrap_token": "bootstrap-test-token",
            "email": "owner@example.com",
            "password": "Correct Horse Battery Staple 42",
        },
    )
    assert boot_resp.status_code == 200
    boot_body = boot_resp.json()
    raw_boot_cookie = client.cookies.get(SESSION_COOKIE)
    assert raw_boot_cookie
    expected_boot_tag = compute_session_cookie_tag(raw_boot_cookie)
    assert HEX64_RE.fullmatch(expected_boot_tag) is not None
    assert boot_body["issued_session_tag"] == expected_boot_tag

    # 3. Cookie /api/auth/me echoes session_tag == X-AgentHub-Inbound-Cookie-Tag
    me_cookie = client.get("/api/auth/me")
    assert me_cookie.status_code == 200
    assert me_cookie.json()["session_tag"] == expected_boot_tag
    assert me_cookie.headers["X-AgentHub-Credential-Selected"] == "cookie"
    assert me_cookie.headers["X-AgentHub-Authenticated-Actor-Mode"] == "cookie"
    assert me_cookie.headers["X-AgentHub-Inbound-Cookie-Tag"] == expected_boot_tag

    # 4. Cookie POST without CSRF returns 403 CSRF_REQUIRED while still reporting mode="cookie"
    csrf_err = client.post("/api/auth/logout", json={})
    assert csrf_err.status_code == 403
    assert csrf_err.json()["detail"]["code"] == "CSRF_REQUIRED"
    assert csrf_err.headers["X-AgentHub-Credential-Selected"] == "cookie"
    assert csrf_err.headers["X-AgentHub-Authenticated-Actor-Mode"] == "cookie"
    assert csrf_err.headers["X-AgentHub-Inbound-Cookie-Tag"] == expected_boot_tag

    # 5. Create invite & accept via /api/invites/accept -> issued_session_tag
    inv_resp = client.post(
        "/api/invites",
        headers=auth_headers(boot_body),
        json={"email": "member@example.com", "role": "viewer", "expires_in_hours": 24},
    )
    assert inv_resp.status_code == 200
    invite_token = inv_resp.json()["invite_token"]

    with TestClient(client.app) as invite_client:
        acc_resp = invite_client.post(
            "/api/invites/accept",
            json={
                "invite_token": invite_token,
                "email": "member@example.com",
                "password": "Member Horse Battery Staple 99",
            },
        )
        assert acc_resp.status_code == 200
        raw_inv_cookie = invite_client.cookies.get(SESSION_COOKIE)
        assert raw_inv_cookie
        expected_inv_tag = compute_session_cookie_tag(raw_inv_cookie)
        assert acc_resp.json()["issued_session_tag"] == expected_inv_tag
        me_inv = invite_client.get("/api/auth/me")
        assert me_inv.status_code == 200
        assert me_inv.json()["session_tag"] == expected_inv_tag

        # Login also returns fresh issued_session_tag
        login_resp = invite_client.post(
            "/api/auth/login",
            json={
                "email": "member@example.com",
                "password": "Member Horse Battery Staple 99",
            },
        )
        assert login_resp.status_code == 200
        raw_login_cookie = invite_client.cookies.get(SESSION_COOKIE)
        assert login_resp.json()["issued_session_tag"] == compute_session_cookie_tag(raw_login_cookie)

    # 6. PAT authentication (with and without inbound cookie) & worker token 403 echo
    space_id = boot_body["space"]["space_id"]
    raw_pat = "ahp_phase3_test_pat_unscoped"
    with client.app.state.SessionLocal() as db:
        db.add(
            AccessToken(
                user_id=boot_body["user"]["id"],
                space_id=space_id,
                name="p3-unscoped",
                token_hash=hash_token(raw_pat),
                scopes_json="[]",
            )
        )
        db.commit()

    # Client still holds raw_boot_cookie, AND sends Authorization: Bearer <pat>
    me_pat_with_cookie = client.get(
        "/api/auth/me",
        headers={"Authorization": f"Bearer {raw_pat}"},
    )
    assert me_pat_with_cookie.status_code == 200
    assert me_pat_with_cookie.json()["session_tag"] is None
    assert me_pat_with_cookie.headers["X-AgentHub-Credential-Selected"] == "bearer"
    assert me_pat_with_cookie.headers["X-AgentHub-Authenticated-Actor-Mode"] == "pat"
    assert me_pat_with_cookie.headers["X-AgentHub-Inbound-Cookie-Tag"] == expected_boot_tag

    wrk = create_worker(client, "wrk-p3-echo")
    worker_token = wrk["worker_token"]
    with TestClient(client.app) as bare_client:
        me_worker = bare_client.get(
            "/api/auth/me",
            headers={"Authorization": f"Bearer {worker_token}"},
        )
        assert me_worker.status_code == 403
        assert me_worker.json()["detail"]["code"] == "USER_REQUIRED"
        assert me_worker.headers["X-AgentHub-Credential-Selected"] == "bearer"
        assert me_worker.headers["X-AgentHub-Authenticated-Actor-Mode"] == "worker"
        assert me_worker.headers["X-AgentHub-Inbound-Cookie-Tag"] == "none"

        # Revoke owner cookie on server, then probe with stale cookie in jar (Row 2 of classifyCookieAccountProbe)
        stale_cookie_val = raw_boot_cookie
        out_resp = client.post("/api/auth/logout", headers=auth_headers(boot_body), json={})
        assert out_resp.status_code == 200

        bare_client.cookies.set(SESSION_COOKIE, stale_cookie_val)
        revoked_probe = bare_client.get("/api/auth/me")
        assert revoked_probe.status_code == 401
        assert revoked_probe.json()["detail"]["code"] == "AUTH_REQUIRED"
        assert revoked_probe.headers["X-AgentHub-Credential-Selected"] == "cookie"
        assert revoked_probe.headers["X-AgentHub-Authenticated-Actor-Mode"] == "unauthenticated"
        assert revoked_probe.headers["X-AgentHub-Inbound-Cookie-Tag"] == expected_boot_tag


def test_td2_timeline_digest_type_fidelity_generated_at_and_repeatable_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_app_client(tmp_path, monkeypatch) as client:
        boot = bootstrap_owner(client)
        headers = auth_headers(boot)
        space_id = boot["space"]["space_id"]
        wrk = create_worker(client, "wrk-p3-td2")
        worker_id = wrk["worker"]["worker_id"]
        sid = "ses_p3_td2_probe"
        frozen_ts = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)

        with client.app.state.SessionLocal() as db:
            db.add(
                AgentSession(
                    space_id=space_id,
                    session_id=sid,
                    worker_id=worker_id,
                    backend="codex",
                    workspace_root="E:/work",
                    project_name="AgentHub",
                    namespace="default",
                    mode="direct_reply",
                    runtime_session_ref=sid,
                    status="ready",
                    title="TD2 Session",
                    display_title="TD2 Session",
                    last_activity_at=frozen_ts,
                    updated_at=frozen_ts,
                    created_at=frozen_ts,
                )
            )
            db.commit()

        # 1. Empty timeline [] -> exact canonical td2_ digest on both endpoints
        s_empty = client.get(f"/api/sync/session/{sid}", headers=headers)
        st_empty = client.get(f"/api/sync/status?selected_session_id={sid}", headers=headers)
        assert s_empty.status_code == 200
        assert st_empty.status_code == 200
        assert s_empty.json()["timeline_digest"] == EMPTY_TD2_DIGEST
        assert st_empty.json()["selected_timeline_digest"] == EMPTY_TD2_DIGEST

        # 2. Nullable fields None <-> "", same-length "east" -> "west", payload-only edit under frozen timestamps
        with client.app.state.SessionLocal() as db:
            db.add(
                AgentTimeline(
                    space_id=space_id,
                    session_id=sid,
                    seq=1,
                    item_type="tool_call",
                    role=None,
                    status=None,
                    tool_call_id=None,
                    tool_name=None,
                    text="east",
                    payload_json='{"summary":"k"}',
                    created_at=frozen_ts,
                    updated_at=frozen_ts,
                )
            )
            db.commit()

        def _fetch_verified_digest() -> str:
            r1 = client.get(f"/api/sync/session/{sid}", headers=headers)
            r2 = client.get(f"/api/sync/status?selected_session_id={sid}", headers=headers)
            assert r1.status_code == 200 and r2.status_code == 200
            d1 = r1.json()["timeline_digest"]
            d2 = r2.json()["selected_timeline_digest"]
            assert TD2_RE.fullmatch(d1) is not None
            assert d1 == d2
            return d1

        d_base = _fetch_verified_digest()
        assert _fetch_verified_digest() == d_base  # Positive unchanged match

        for col_name in ("tool_name", "role", "status", "tool_call_id"):
            with client.app.state.SessionLocal() as db:
                db.execute(
                    text(f"UPDATE agent_timeline SET {col_name} = '' WHERE session_id = :sid AND seq = 1"),
                    {"sid": sid},
                )
                db.commit()
            d_empty_str = _fetch_verified_digest()
            assert d_empty_str != d_base, f"{col_name}: None -> '' must produce distinct td2_ digest"

            with client.app.state.SessionLocal() as db:
                db.execute(
                    text(f"UPDATE agent_timeline SET {col_name} = NULL WHERE session_id = :sid AND seq = 1"),
                    {"sid": sid},
                )
                db.commit()
            d_back_null = _fetch_verified_digest()
            assert d_back_null != d_empty_str, f"{col_name}: '' -> None must produce distinct td2_ digest"
            assert d_back_null == d_base

        # Same-length text edit "east" -> "west" under frozen timestamps
        with client.app.state.SessionLocal() as db:
            db.execute(
                text("UPDATE agent_timeline SET text = 'west' WHERE session_id = :sid AND seq = 1"),
                {"sid": sid},
            )
            db.commit()
        d_west = _fetch_verified_digest()
        assert d_west != d_base

        # Payload-only edit {"summary":"k"} -> {"summary":"w"} under frozen timestamps
        with client.app.state.SessionLocal() as db:
            db.execute(
                text("UPDATE agent_timeline SET payload_json = :p WHERE session_id = :sid AND seq = 1"),
                {"p": '{"summary":"w"}', "sid": sid},
            )
            db.commit()
        d_payload = _fetch_verified_digest()
        assert d_payload != d_west

        # 3. SyncStatusOut.generated_at preserves native datetime when timeline is latest (2090-01-01T00:00:00Z)
        future_ts = datetime(2090, 1, 1, 0, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)
        with client.app.state.SessionLocal() as db:
            db.execute(
                text("UPDATE agent_timeline SET updated_at = :ts WHERE session_id = :sid AND seq = 1"),
                {"ts": future_ts, "sid": sid},
            )
            db.commit()
        st_future = client.get(f"/api/sync/status?selected_session_id={sid}", headers=headers)
        assert st_future.status_code == 200
        gen_str = st_future.json()["generated_at"]
        parsed_gen = datetime.fromisoformat(gen_str.replace("Z", "+00:00"))
        assert parsed_gen == datetime(2090, 1, 1, 0, 0, 0, tzinfo=timezone.utc)

        # 4. Repeatable read-only snapshot physical WAL pin + intra-request & cross-request 1..5 -> 2..5
        sid_snap = "ses_p3_repeatable_1to5"
        with client.app.state.SessionLocal() as db:
            db.add(
                AgentSession(
                    space_id=space_id,
                    session_id=sid_snap,
                    worker_id=worker_id,
                    backend="codex",
                    workspace_root="E:/work",
                    project_name="AgentHub",
                    namespace="default",
                    mode="direct_reply",
                    runtime_session_ref=sid_snap,
                    status="ready",
                    title="Snap 1..5",
                    display_title="Snap 1..5",
                    last_activity_at=frozen_ts,
                    updated_at=frozen_ts,
                    created_at=frozen_ts,
                )
            )
            for seq in range(1, 6):
                db.add(
                    AgentTimeline(
                        space_id=space_id,
                        session_id=sid_snap,
                        seq=seq,
                        item_type="assistant_message",
                        role="assistant",
                        text=f"row-{seq}",
                        payload_json="{}",
                        created_at=frozen_ts,
                        updated_at=frozen_ts,
                    )
                )
            db.commit()

        # Check raw_conn.in_transaction == True right after begin_readonly_repeatable_snapshot
        with open_readonly_snapshot_session(session_factory=client.app.state.SessionLocal) as snap_db:
            raw_conn = snap_db.connection().connection.dbapi_connection
            assert getattr(raw_conn, "in_transaction", False) is True

        pre_snap = client.get(f"/api/sync/session/{sid_snap}", headers=headers).json()
        assert [it["seq"] for it in pre_snap["items"]] == [1, 2, 3, 4, 5]
        digest_1_to_5 = pre_snap["timeline_digest"]

        # Inject a concurrent external commit (deleting seq=1 -> 2..5) mid-request BEFORE _timeline_digest_for_session!
        from app.routers import sync as sync_router

        orig_digest_fn = sync_router._timeline_digest_for_session
        writer_ran = False

        def _hooked_digest_fn(db_arg, sp_arg, s_arg):
            nonlocal writer_ran
            if s_arg == sid_snap and not writer_ran:
                writer_ran = True
                with client.app.state.SessionLocal() as writer_db:
                    writer_db.query(AgentTimeline).filter(
                        AgentTimeline.space_id == space_id,
                        AgentTimeline.session_id == sid_snap,
                        AgentTimeline.seq == 1,
                    ).delete()
                    writer_db.commit()
            return orig_digest_fn(db_arg, sp_arg, s_arg)

        monkeypatch.setattr(sync_router, "_timeline_digest_for_session", _hooked_digest_fn)
        mid_resp = client.get(f"/api/sync/session/{sid_snap}", headers=headers)
        monkeypatch.setattr(sync_router, "_timeline_digest_for_session", orig_digest_fn)
        assert writer_ran is True
        assert mid_resp.status_code == 200
        mid_body = mid_resp.json()
        # Intra-request repeatable snapshot: items AND timeline_digest BOTH reflect 1..5!
        assert [it["seq"] for it in mid_body["items"]] == [1, 2, 3, 4, 5]
        assert mid_body["timeline_digest"] == digest_1_to_5

        # Cross-request: subsequent request sees committed 2..5 and a strictly different td2_ digest!
        post_resp = client.get(f"/api/sync/session/{sid_snap}", headers=headers)
        assert post_resp.status_code == 200
        post_body = post_resp.json()
        assert [it["seq"] for it in post_body["items"]] == [2, 3, 4, 5]
        assert post_body["timeline_digest"] != digest_1_to_5

        # Also verify PAT usage accounting still commits cleanly after get_session_sync readonly snapshot closes
        raw_pat = "ahp_phase3_sync_session_pat"
        with client.app.state.SessionLocal() as db:
            pat_row = AccessToken(
                user_id=boot["user"]["id"],
                space_id=space_id,
                name="p3-sync-pat",
                token_hash=hash_token(raw_pat),
                scopes_json="[]",
            )
            db.add(pat_row)
            db.commit()
            pat_id = pat_row.id

        pat_sync = client.get(
            f"/api/sync/session/{sid_snap}",
            headers={"Authorization": f"Bearer {raw_pat}"},
        )
        assert pat_sync.status_code == 200
        assert pat_sync.headers["X-AgentHub-Credential-Selected"] == "bearer"
        assert pat_sync.headers["X-AgentHub-Authenticated-Actor-Mode"] == "pat"
        client.app.state.token_usage_recorder.flush()
        with client.app.state.SessionLocal() as db:
            refreshed_pat = db.get(AccessToken, pat_id)
            assert refreshed_pat is not None and refreshed_pat.last_used_at is not None
    client.app.state.db_engine.dispose()


def test_session_sync_cursor_fixtures_m_m_revised_x_y_and_205_201_inbox(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_app_client(tmp_path, monkeypatch) as client:
        boot = bootstrap_owner(client)
        headers = auth_headers(boot)
        space_id = boot["space"]["space_id"]
        wrk = create_worker(client, "wrk-p3-cursors")
        worker_id = wrk["worker"]["worker_id"]

        def _dt(iso_z: str) -> datetime:
            return datetime.fromisoformat(iso_z.replace("Z", "+00:00")).replace(tzinfo=None)

        with client.app.state.SessionLocal() as db:
            # Fixture M: limit=2, seq 1,2,3 all user_message
            db.add(
                AgentSession(
                    space_id=space_id,
                    session_id="ses_M",
                    worker_id=worker_id,
                    backend="codex",
                    workspace_root="E:/work",
                    project_name="AgentHub",
                    namespace="default",
                    mode="direct_reply",
                    runtime_session_ref="ses_M",
                    status="ready",
                    title="Fixture M",
                    display_title="Fixture M",
                    last_activity_at=_dt("2026-12-01T00:02:00Z"),
                    updated_at=_dt("2026-12-01T00:02:00Z"),
                    created_at=_dt("2026-12-01T00:00:01Z"),
                )
            )
            for seq, c_iso, u_iso in [
                (1, "2026-12-01T00:00:01Z", "2026-12-01T00:01:03Z"),
                (2, "2026-12-01T00:00:02Z", "2026-12-01T00:01:01Z"),
                (3, "2026-12-01T00:00:03Z", "2026-12-01T00:01:02Z"),
            ]:
                db.add(
                    AgentTimeline(
                        space_id=space_id,
                        session_id="ses_M",
                        seq=seq,
                        item_type="user_message",
                        role="user",
                        text=f"m-{seq}",
                        payload_json="{}",
                        created_at=_dt(c_iso),
                        updated_at=_dt(u_iso),
                    )
                )

            # Fixture M_revised_assistant: seq 2 is assistant_message with updated_at > created_at
            db.add(
                AgentSession(
                    space_id=space_id,
                    session_id="ses_M_rev",
                    worker_id=worker_id,
                    backend="codex",
                    workspace_root="E:/work",
                    project_name="AgentHub",
                    namespace="default",
                    mode="direct_reply",
                    runtime_session_ref="ses_M_rev",
                    status="ready",
                    title="Fixture M Revised",
                    display_title="Fixture M Revised",
                    last_activity_at=_dt("2026-12-01T00:02:00Z"),
                    updated_at=_dt("2026-12-01T00:02:00Z"),
                    created_at=_dt("2026-12-01T00:00:01Z"),
                )
            )
            for seq, i_type, role, c_iso, u_iso in [
                (1, "user_message", "user", "2026-12-01T00:00:01Z", "2026-12-01T00:01:03Z"),
                (2, "assistant_message", "assistant", "2026-12-01T00:00:02Z", "2026-12-01T00:01:01Z"),
                (3, "user_message", "user", "2026-12-01T00:00:03Z", "2026-12-01T00:01:02Z"),
            ]:
                db.add(
                    AgentTimeline(
                        space_id=space_id,
                        session_id="ses_M_rev",
                        seq=seq,
                        item_type=i_type,
                        role=role,
                        text=f"mr-{seq}",
                        payload_json="{}",
                        created_at=_dt(c_iso),
                        updated_at=_dt(u_iso),
                    )
                )

            # Fixture X (seq 1 @ :03, seq 2 @ :01) & Y (seq 1 @ :01, seq 2 @ :01)
            for sid_xy, u1_iso, u2_iso in [
                ("ses_X", "2026-12-01T00:01:03Z", "2026-12-01T00:01:01Z"),
                ("ses_Y", "2026-12-01T00:01:01Z", "2026-12-01T00:01:01Z"),
            ]:
                db.add(
                    AgentSession(
                        space_id=space_id,
                        session_id=sid_xy,
                        worker_id=worker_id,
                        backend="codex",
                        workspace_root="E:/work",
                        project_name="AgentHub",
                        namespace="default",
                        mode="direct_reply",
                        runtime_session_ref=sid_xy,
                        status="ready",
                        title=sid_xy,
                        display_title=sid_xy,
                        last_activity_at=_dt("2026-12-01T00:02:00Z"),
                        updated_at=_dt("2026-12-01T00:02:00Z"),
                        created_at=_dt("2026-12-01T00:00:01Z"),
                    )
                )
                db.add(
                    AgentTimeline(
                        space_id=space_id,
                        session_id=sid_xy,
                        seq=1,
                        item_type="user_message",
                        role="user",
                        text=f"{sid_xy}-1",
                        payload_json="{}",
                        created_at=_dt("2026-12-01T00:00:01Z"),
                        updated_at=_dt(u1_iso),
                    )
                )
                db.add(
                    AgentTimeline(
                        space_id=space_id,
                        session_id=sid_xy,
                        seq=2,
                        item_type="user_message",
                        role="user",
                        text=f"{sid_xy}-2",
                        payload_json="{}",
                        created_at=_dt("2026-12-01T00:00:02Z"),
                        updated_at=_dt(u2_iso),
                    )
                )
            db.commit()

        # Verify M
        m_p1 = client.get("/api/sync/session/ses_M?limit=2", headers=headers).json()
        assert [r["seq"] for r in m_p1["items"]] == [1, 2]
        assert m_p1["has_more"] is True
        assert m_p1["next_after_seq"] == 2
        assert m_p1["next_after_cursor"] == ""
        m_p2 = client.get("/api/sync/session/ses_M?after_seq=2&limit=2", headers=headers).json()
        assert [r["seq"] for r in m_p2["items"]] == [3]
        assert m_p2["has_more"] is False

        # Verify M_revised_assistant
        mr_p1 = client.get("/api/sync/session/ses_M_rev?limit=2", headers=headers).json()
        assert [r["seq"] for r in mr_p1["items"]] == [1, 2]
        assert mr_p1["next_after_seq"] == 2
        assert mr_p1["next_after_cursor"] == ""
        mr_p2 = client.get("/api/sync/session/ses_M_rev?after_seq=2&limit=2", headers=headers).json()
        assert [r["seq"] for r in mr_p2["items"]] == [3, 2]
        assert mr_p2["timeline_digest"] == mr_p1["timeline_digest"]

        # Verify X and Y
        x_p1 = client.get("/api/sync/session/ses_X?limit=1", headers=headers).json()
        assert [r["seq"] for r in x_p1["items"]] == [1]
        assert x_p1["next_after_seq"] == 1
        assert x_p1["next_after_cursor"] == ""
        x_p2 = client.get("/api/sync/session/ses_X?after_seq=1&limit=1", headers=headers).json()
        assert [r["seq"] for r in x_p2["items"]] == [2]

        y_p1 = client.get("/api/sync/session/ses_Y?limit=1", headers=headers).json()
        assert [r["seq"] for r in y_p1["items"]] == [1]
        assert y_p1["next_after_cursor"] != ""
        y_p2 = client.get(
            "/api/sync/session/ses_Y",
            params={"cursor": y_p1["next_after_cursor"], "limit": 1},
            headers=headers,
        ).json()
        assert [r["seq"] for r in y_p2["items"]] == [2]

        # Verify 205/201 pinned-timestamp dual-tail-page inbox fixture (omitted=True vs omitted=False)
        sp_205 = "sp_p3_205_201"
        with client.app.state.SessionLocal() as db:
            db.add(Space(space_id=sp_205, slug="sp-p3-205", name="205 Fixture Space", mode="private"))
            db.flush()
            db.add(SpaceMembership(space_id=sp_205, user_id=boot["user"]["id"], role="owner"))
            db.flush()
            initialize_space_access(db, sp_205)
            db.add(
                Worker(
                    space_id=sp_205,
                    worker_id="wrk-205",
                    machine_name="W205",
                    os="linux",
                    status="online",
                    token_hash=hash_token("wtok-205"),
                    workspace_roots_json=dumps_json(["/srv/205"]),
                    reachable_backends_json=dumps_json(["codex"]),
                )
            )
            db.flush()
            db.add(
                WorkerGrant(
                    space_id=sp_205,
                    worker_id="wrk-205",
                    user_id=boot["user"]["id"],
                    created_by=boot["user"]["id"],
                    capabilities_json=dumps_json(["session.control", "session.read", "worker.manage", "worker.read"]),
                    version=1,
                    state="active",
                )
            )
            for idx in range(1, 206):
                sid_k = f"s{idx:03d}"
                if idx >= 202:
                    init_ts = _dt(f"2026-12-01T00:00:{206 - idx:02d}.000000Z")
                else:
                    init_ts = datetime(2026, 12, 1, 0, 1, 0) + timedelta(seconds=202 - idx)
                db.add(
                    AgentSession(
                        space_id=sp_205,
                        session_id=sid_k,
                        worker_id="wrk-205",
                        backend="codex",
                        workspace_root="/srv/205",
                        project_name="P205",
                        namespace="default",
                        mode="direct_reply",
                        runtime_session_ref=sid_k,
                        status="idle",
                        title=sid_k,
                        display_title=sid_k,
                        last_activity_at=init_ts,
                        updated_at=init_ts,
                        created_at=init_ts,
                    )
                )
            db.commit()

        hdrs_205 = {"X-CSRF-Token": boot["csrf_token"], "X-AgentHub-Space": sp_205}
        cold_p0 = client.get("/api/sync/inbox?limit=200", headers=hdrs_205).json()
        cold_p1 = client.get(
            "/api/sync/inbox",
            params={"cursor": cold_p0["cursor"], "limit": 200},
            headers=hdrs_205,
        ).json()
        assert cold_p1["has_more"] is False
        c0_cursor = cold_p1["cursor"]
        c0_acl = cold_p1["acl_token"]
        assert c0_cursor.startswith("2026-12-01T00:04:21")

        # Apply 201 mutations: s002 archived @ 01:00:00Z, L=[s001, s003..s201] @ 02:00:00Z + (200-j)s
        l_order = ["s001", *[f"s{k:03d}" for k in range(3, 202)]]
        assert len(l_order) == 200
        with client.app.state.SessionLocal() as db:
            ts_arch = _dt("2026-12-01T01:00:00.000000Z")
            db.query(AgentSession).filter(
                AgentSession.space_id == sp_205,
                AgentSession.session_id == "s002",
            ).update({"archived_at": ts_arch, "updated_at": ts_arch})
            base_2h = _dt("2026-12-01T02:00:00.000000Z")
            for j, sid_u in enumerate(l_order):
                ts_u = base_2h + timedelta(seconds=200 - j)
                db.query(AgentSession).filter(
                    AgentSession.space_id == sp_205,
                    AgentSession.session_id == sid_u,
                ).update({"updated_at": ts_u, "last_activity_at": ts_u})
            db.commit()

        expected_204 = ["s001", *[f"s{k:03d}" for k in range(3, 206)]]
        assert len(expected_204) == 204

        for omit_enabled, expect_omitted_tail in [(True, True), (False, False)]:
            client.app.state.settings.inbox_acl_omission_enabled = omit_enabled
            w_p0 = client.get(
                "/api/sync/inbox",
                params={"cursor": c0_cursor, "known_acl_token": c0_acl, "limit": 200},
                headers=hdrs_205,
            ).json()
            assert w_p0["has_more"] is True
            assert w_p0["removed_session_ids"] == ["s002"]
            assert len(w_p0["items"]) == 199
            assert w_p0["authorized_session_ids_omitted"] is False
            assert len(w_p0["authorized_session_ids"]) == 205

            # Continuation page sends known_acl_token="" unless testing tail omission directly; test tail with c0_acl to verify omission toggle!
            w_p1 = client.get(
                "/api/sync/inbox",
                params={"cursor": w_p0["cursor"], "known_acl_token": c0_acl, "limit": 200},
                headers=hdrs_205,
            ).json()
            assert w_p1["has_more"] is False
            assert [it["session_id"] for it in w_p1["items"]] == ["s001"]
            assert w_p1["authorized_session_ids_omitted"] is expect_omitted_tail
            if expect_omitted_tail:
                assert w_p1["authorized_session_ids"] is None
            else:
                assert len(w_p1["authorized_session_ids"]) == 205

            staged = {
                f"s{idx:03d}": (
                    f"2026-12-01T00:00:{206 - idx:02d}+00:00"
                    if idx >= 202
                    else (datetime(2026, 12, 1, 0, 1, 0, tzinfo=timezone.utc) + timedelta(seconds=202 - idx)).isoformat()
                )
                for idx in range(1, 206)
            }
            for rem_id in w_p0["removed_session_ids"]:
                staged.pop(rem_id, None)
            for it in w_p0["items"]:
                staged[it["session_id"]] = it["updated_at"]
            for rem_id in w_p1["removed_session_ids"]:
                staged.pop(rem_id, None)
            for it in w_p1["items"]:
                staged[it["session_id"]] = it["updated_at"]
            def _parse_utc(raw_iso: str) -> datetime:
                dt_val = datetime.fromisoformat(raw_iso.replace("Z", "+00:00"))
                return dt_val if dt_val.tzinfo is not None else dt_val.replace(tzinfo=timezone.utc)

            sorted_ids = [
                sid_k
                for sid_k, _ in sorted(
                    staged.items(),
                    key=lambda kv: (_parse_utc(kv[1]), kv[0]),
                    reverse=True,
                )
            ]
            assert sorted_ids == expected_204
    client.app.state.db_engine.dispose()


def test_g3_3_dual_identity_worker_grants_and_privacy_deletion_18_timelines(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_app_client(tmp_path, monkeypatch) as client:
        owner_id = "u_p3_owner"
        viewer_id = "u_p3_viewer"
        space_id = "sp_p3_rev"
        password = "Correct Horse Battery Staple 42"
        base_ts = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)

        with client.app.state.SessionLocal() as db:
            owner_user = User(
                id=owner_id,
                email="owner.g33@example.com",
                password_hash=hash_password(password),
                role="owner",
            )
            viewer_user = User(
                id=viewer_id,
                email="viewer.g33@example.com",
                password_hash=hash_password(password),
                role="viewer",
            )
            space = Space(space_id=space_id, slug="sp-p3-rev", name="Phase3 Revocation Space", mode="team")
            db.add_all([owner_user, viewer_user, space])
            db.flush()
            db.add_all(
                [
                    SpaceMembership(space_id=space_id, user_id=owner_id, role="owner"),
                    SpaceMembership(space_id=space_id, user_id=viewer_id, role="viewer"),
                ]
            )
            db.flush()
            initialize_space_access(db, space_id)

            wrk_alpha = Worker(
                space_id=space_id,
                worker_id="wrk-p3-alpha",
                machine_name="Alpha",
                os="linux",
                status="online",
                token_hash=hash_token("wtok-alpha"),
                workspace_roots_json=dumps_json(["/srv/unbound-alpha"]),
                reachable_backends_json=dumps_json(["codex"]),
            )
            wrk_beta = Worker(
                space_id=space_id,
                worker_id="wrk-p3-beta",
                machine_name="Beta",
                os="linux",
                status="online",
                token_hash=hash_token("wtok-beta"),
                workspace_roots_json=dumps_json(["/srv/unbound-beta"]),
                reachable_backends_json=dumps_json(["codex"]),
            )
            db.add_all([wrk_alpha, wrk_beta])
            db.flush()

            # Configure creator full worker grants (version = 1) for owner on wrk-p3-alpha and wrk-p3-beta
            owner_caps = ["session.control", "session.read", "worker.manage", "worker.read"]
            for wid in ("wrk-p3-alpha", "wrk-p3-beta"):
                db.add(
                    WorkerGrant(
                        space_id=space_id,
                        worker_id=wid,
                        user_id=owner_id,
                        created_by=owner_id,
                        capabilities_json=dumps_json(owner_caps),
                        version=1,
                        state="active",
                    )
                )

            seq_clock = [0]

            def _add_session(
                sid: str,
                wid: str,
                ws: str,
                *,
                role: str = "primary",
                parent_id: str | None = None,
                archived: bool = False,
            ) -> datetime:
                seq_clock[0] += 1
                ts = base_ts + timedelta(seconds=seq_clock[0])
                db.add(
                    AgentSession(
                        space_id=space_id,
                        session_id=sid,
                        worker_id=wid,
                        backend="codex",
                        workspace_root=ws,
                        project_name="UnboundProj",
                        namespace="default",
                        mode="direct_reply",
                        runtime_session_ref=sid,
                        status="idle",
                        session_role=role,
                        parent_session_id=parent_id,
                        subagent_role="helper" if role == "subagent" else None,
                        title=f"Title {sid}",
                        display_title=f"Title {sid}",
                        last_activity_at=ts,
                        updated_at=ts,
                        created_at=ts,
                        archived_at=ts if archived else None,
                    )
                )
                return ts

            # wrk-p3-alpha: 70 sessions (47 active primary + 3 active sub, 15 archived primary + 5 archived sub)
            for i in range(1, 48):
                _add_session(f"ses_alpha_act_{i:02d}", "wrk-p3-alpha", "/srv/unbound-alpha")
            for i in range(1, 4):
                _add_session(
                    f"ses_alpha_sub_{i:02d}",
                    "wrk-p3-alpha",
                    "/srv/unbound-alpha",
                    role="subagent",
                    parent_id="ses_alpha_act_01",
                )
            for i in range(1, 16):
                _add_session(f"ses_alpha_arc_{i:02d}", "wrk-p3-alpha", "/srv/unbound-alpha", archived=True)
            for i in range(1, 6):
                _add_session(
                    f"ses_alpha_arc_sub_{i:02d}",
                    "wrk-p3-alpha",
                    "/srv/unbound-alpha",
                    role="subagent",
                    parent_id="ses_alpha_arc_01",
                    archived=True,
                )

            # wrk-p3-beta: 65 sessions (ses_beta_p01 + 7 descendants ses_beta_c01..c07, 32 active primary, 25 archived primary)
            beta_p01_updated_at = _add_session("ses_beta_p01", "wrk-p3-beta", "/srv/unbound-beta")
            _add_session("ses_beta_c01", "wrk-p3-beta", "/srv/unbound-beta", role="subagent", parent_id="ses_beta_p01")
            _add_session("ses_beta_c02", "wrk-p3-beta", "/srv/unbound-beta", role="subagent", parent_id="ses_beta_c01")
            for i in range(3, 8):
                _add_session(
                    f"ses_beta_c{i:02d}",
                    "wrk-p3-beta",
                    "/srv/unbound-beta",
                    role="subagent",
                    parent_id="ses_beta_p01",
                )
            for i in range(1, 33):
                _add_session(f"ses_beta_act_{i:02d}", "wrk-p3-beta", "/srv/unbound-beta")
            for i in range(1, 26):
                _add_session(f"ses_beta_arc_{i:02d}", "wrk-p3-beta", "/srv/unbound-beta", archived=True)

            # Named 18 timelines (5 rows each: SENTINEL_TL_<id>_SEQ_1..5)
            named_18 = [
                "ses_alpha_act_01",
                "ses_alpha_act_02",
                "ses_alpha_act_03",
                "ses_alpha_arc_01",
                "ses_alpha_arc_02",
                "ses_beta_p01",
                "ses_beta_c01",
                "ses_beta_c02",
                *[f"ses_beta_act_{i:02d}" for i in range(1, 8)],
                *[f"ses_beta_arc_{i:02d}" for i in range(1, 4)],
            ]
            assert len(named_18) == 18
            for tl_sid in named_18:
                for seq in range(1, 6):
                    tl_ts = base_ts + timedelta(minutes=10, seconds=seq)
                    db.add(
                        AgentTimeline(
                            space_id=space_id,
                            session_id=tl_sid,
                            seq=seq,
                            item_type="assistant_message",
                            role="assistant",
                            text=f"SENTINEL_TL_{tl_sid}_SEQ_{seq}",
                            payload_json="{}",
                            created_at=tl_ts,
                            updated_at=tl_ts,
                        )
                    )
            db.commit()

        with TestClient(client.app) as owner_client, TestClient(client.app) as viewer_client:
            owner_auth = login(owner_client, "owner.g33@example.com")
            viewer_auth = login(viewer_client, "viewer.g33@example.com")
            owner_hdrs = {"X-CSRF-Token": owner_auth["csrf_token"], "X-AgentHub-Space": space_id}
            viewer_hdrs = {"X-CSRF-Token": viewer_auth["csrf_token"], "X-AgentHub-Space": space_id}

            # Provision viewer grants on wrk-p3-alpha and wrk-p3-beta via frozen routes (version = 1)
            for wid, mut_id in [
                ("wrk-p3-alpha", "mut-p3-g33-alpha-v1"),
                ("wrk-p3-beta", "mut-p3-g33-beta-v1"),
            ]:
                gr = owner_client.post(
                    f"/api/resource-access/v1/workers/{wid}/grants",
                    headers=owner_hdrs,
                    json={
                        "mutation_id": mut_id,
                        "expected_version": 0,
                        "user_id": viewer_id,
                        "state": "active",
                        "capabilities": ["session.read", "worker.read"],
                    },
                )
                assert gr.status_code == 200, gr.text
                assert gr.json()["version"] == 1

            def _drain_view(c: TestClient, hdrs: dict[str, str], archived: bool):
                cur = ""
                pages = []
                items = []
                while True:
                    r = c.get(
                        "/api/sync/inbox",
                        params={
                            "archived": "true" if archived else "false",
                            "cursor": cur,
                            "updated_after": "",
                            "session_after": "",
                            "known_acl_token": "",
                            "limit": 50,
                        },
                        headers=hdrs,
                    )
                    assert r.status_code == 200, r.text
                    body = r.json()
                    pages.append(body)
                    items.extend(body["items"])
                    if not body["has_more"]:
                        break
                    cur = body["cursor"]
                return pages, items

            # Verify initial state: both identities see 135 authorized IDs (90 active / 45 archived, 2 pages each? Wait: 90 @ limit=50 -> 2 pages! Wait: 45 @ limit=50 -> 1 page; let's check!)
            o_act_pages, o_act_items = _drain_view(owner_client, owner_hdrs, False)
            o_arc_pages, o_arc_items = _drain_view(owner_client, owner_hdrs, True)
            v_act_pages, v_act_items = _drain_view(viewer_client, viewer_hdrs, False)
            v_arc_pages, v_arc_items = _drain_view(viewer_client, viewer_hdrs, True)

            assert len(o_act_items) == 90 and len(o_arc_items) == 45
            assert len(v_act_items) == 90 and len(v_arc_items) == 45
            assert len(o_act_pages[0]["authorized_session_ids"]) == 135
            assert len(v_act_pages[0]["authorized_session_ids"]) == 135
            initial_viewer_acl = v_act_pages[-1]["acl_token"]
            initial_owner_acl = o_act_pages[-1]["acl_token"]
            assert ACL_TOKEN_RE.fullmatch(initial_viewer_acl) is not None
            assert ACL_TOKEN_RE.fullmatch(initial_owner_acl) is not None

            # Seal all 18 named timelines for both identities
            sealed_by_sid: dict[str, tuple[int, str, str]] = {}
            for tl_sid in named_18:
                ro = owner_client.get(f"/api/sync/session/{tl_sid}?after_seq=0&limit=200", headers=owner_hdrs).json()
                rv = viewer_client.get(f"/api/sync/session/{tl_sid}?after_seq=0&limit=200", headers=viewer_hdrs).json()
                assert ro["has_more"] is False and len(ro["items"]) == 5
                assert TD2_RE.fullmatch(ro["timeline_digest"]) is not None
                assert ro["timeline_digest"] == rv["timeline_digest"]
                sealed_by_sid[tl_sid] = (ro["next_after_seq"], ro["next_after_cursor"], ro["timeline_digest"])

            # Revoke alpha v2 (version=2) -> Re-grant alpha v3 (version=3) restores original viewer ACL proof!
            r_v2 = owner_client.post(
                "/api/resource-access/v1/workers/wrk-p3-alpha/grants",
                headers=owner_hdrs,
                json={
                    "mutation_id": "mut-p3-g33-alpha-v2",
                    "expected_version": 1,
                    "user_id": viewer_id,
                    "state": "revoked",
                    "capabilities": ["session.read", "worker.read"],
                },
            )
            assert r_v2.status_code == 200 and r_v2.json()["version"] == 2
            rev_acl = viewer_client.get("/api/sync/inbox?limit=50", headers=viewer_hdrs).json()["acl_token"]
            assert rev_acl != initial_viewer_acl

            r_v3 = owner_client.post(
                "/api/resource-access/v1/workers/wrk-p3-alpha/grants",
                headers=owner_hdrs,
                json={
                    "mutation_id": "mut-p3-g33-alpha-v3",
                    "expected_version": 2,
                    "user_id": viewer_id,
                    "state": "active",
                    "capabilities": ["session.read", "worker.read"],
                },
            )
            assert r_v3.status_code == 200 and r_v3.json()["version"] == 3
            regrant_acl = viewer_client.get("/api/sync/inbox?limit=50", headers=viewer_hdrs).json()["acl_token"]
            assert regrant_acl == initial_viewer_acl

            # Final revoke alpha v4 (version=4) + privacy delete ses_beta_p01 (deletes p01 + 7 descendants!)
            r_v4 = owner_client.post(
                "/api/resource-access/v1/workers/wrk-p3-alpha/grants",
                headers=owner_hdrs,
                json={
                    "mutation_id": "mut-p3-g33-alpha-v4",
                    "expected_version": 3,
                    "user_id": viewer_id,
                    "state": "revoked",
                    "capabilities": ["session.read", "worker.read"],
                },
            )
            assert r_v4.status_code == 200 and r_v4.json()["version"] == 4

            del_resp = owner_client.post(
                "/api/privacy/v1/sessions/ses_beta_p01/delete",
                headers=owner_hdrs,
                json={
                    "mutation_id": "mut-p3-g33-del-beta-p01",
                    "expected_updated_at": beta_p01_updated_at.replace(tzinfo=timezone.utc).isoformat(),
                },
            )
            assert del_resp.status_code == 200, del_resp.text

            # Verify post-revocation + post-deletion counts & survivor validation for viewer (57 IDs: 32/25, 10 survivors)
            v_act_post, v_act_items_post = _drain_view(viewer_client, viewer_hdrs, False)
            v_arc_post, v_arc_items_post = _drain_view(viewer_client, viewer_hdrs, True)
            assert v_act_post[-1]["acl_token"] != initial_viewer_acl
            assert len(v_act_post[0]["authorized_session_ids"]) == 57
            assert len(v_act_items_post) == 32 and len(v_arc_items_post) == 25

            viewer_survivors = [
                *[f"ses_beta_act_{i:02d}" for i in range(1, 8)],
                *[f"ses_beta_arc_{i:02d}" for i in range(1, 4)],
            ]
            viewer_denied = [s for s in named_18 if s not in viewer_survivors]
            assert len(viewer_survivors) == 10 and len(viewer_denied) == 8
            for s_ok in viewer_survivors:
                max_seq, val_cur, td2_dig = sealed_by_sid[s_ok]
                vr = viewer_client.get(
                    f"/api/sync/session/{s_ok}",
                    params={"after_seq": max_seq, "cursor": val_cur, "limit": 200},
                    headers=viewer_hdrs,
                )
                assert vr.status_code == 200
                vb = vr.json()
                assert vb["items"] == [] and vb["has_more"] is False and vb["timeline_digest"] == td2_dig
            for s_no in viewer_denied:
                vr = viewer_client.get(f"/api/sync/session/{s_no}", headers=viewer_hdrs)
                assert vr.status_code in (404, 410)

            # Verify post-deletion counts & survivor validation for owner (127 IDs: 82/45, 15 survivors)
            o_act_post, o_act_items_post = _drain_view(owner_client, owner_hdrs, False)
            o_arc_post, o_arc_items_post = _drain_view(owner_client, owner_hdrs, True)
            assert o_act_post[-1]["acl_token"] != initial_owner_acl
            assert len(o_act_post[0]["authorized_session_ids"]) == 127
            assert len(o_act_items_post) == 82 and len(o_arc_items_post) == 45

            owner_deleted = ["ses_beta_p01", "ses_beta_c01", "ses_beta_c02"]
            owner_survivors = [s for s in named_18 if s not in owner_deleted]
            assert len(owner_survivors) == 15
            for s_ok in owner_survivors:
                max_seq, val_cur, td2_dig = sealed_by_sid[s_ok]
                orr = owner_client.get(
                    f"/api/sync/session/{s_ok}",
                    params={"after_seq": max_seq, "cursor": val_cur, "limit": 200},
                    headers=owner_hdrs,
                )
                assert orr.status_code == 200
                ob = orr.json()
                assert ob["items"] == [] and ob["has_more"] is False and ob["timeline_digest"] == td2_dig
            for s_del in owner_deleted:
                orr = owner_client.get(f"/api/sync/session/{s_del}", headers=owner_hdrs)
                assert orr.status_code in (404, 410)
    client.app.state.db_engine.dispose()
