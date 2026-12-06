from __future__ import annotations

from datetime import timedelta
import json
import struct
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect

from app.core.json import dumps_json, loads_json
from app.core.resource_access import bootstrap_resource_access
from app.models import (
    Event,
    RemoteAssistSession,
    RemoteAssistTicket,
    SessionToken,
    Worker,
    WorkerGrant,
    utcnow,
)
from conftest import auth_headers, bootstrap_owner, create_worker

PASSWORD = "Correct Horse Battery Staple 42"


def _invite_and_accept(
    owner_client: TestClient,
    owner_auth: dict,
    email: str,
    role: str = "operator",
    password: str = PASSWORD,
) -> tuple[TestClient, dict]:
    inv = owner_client.post(
        "/api/invites",
        headers=auth_headers(owner_auth),
        json={"email": email, "role": role},
    )
    assert inv.status_code == 200, inv.text
    member_client = TestClient(owner_client.app)
    accepted = member_client.post(
        "/api/invites/accept",
        json={
            "invite_token": inv.json()["invite_token"],
            "email": email,
            "password": password,
        },
    )
    assert accepted.status_code == 200, accepted.text
    return member_client, accepted.json()


def _grant_worker(
    owner_client: TestClient,
    owner_auth: dict,
    *,
    worker_id: str,
    user_id: str,
    capabilities: list[str],
    expected_version: int = 0,
    state: str = "active",
    mutation_id: str | None = None,
):
    return owner_client.post(
        f"/api/resource-access/v1/workers/{worker_id}/grants",
        headers=auth_headers(owner_auth),
        json={
            "mutation_id": mutation_id or f"mut-{worker_id}-{user_id}-{expected_version}-{state}",
            "expected_version": expected_version,
            "user_id": user_id,
            "state": state,
            "capabilities": capabilities,
        },
    )


def _sample_ahrf_frame(seq: int = 1, kind: int = 1, flags: int = 0b0000_1001) -> bytes:
    header = struct.pack(
        ">4sBBBBIHHhhHI",
        b"AHRF",
        1,
        kind,
        flags,
        0,
        seq,
        1920,
        1080,
        240,
        180,
        1,
        12345,
    )
    payload = b"\x89PNG\r\n\x1a\nsynthetic-tile"
    tile_header = struct.pack(">HHHHBBI", 0, 0, 64, 64, 2, 0, len(payload))
    return header + tile_header + payload


def test_non_human_tokens_rejected_on_remote_assist_endpoints(client: TestClient) -> None:
    owner = bootstrap_owner(client)
    worker = create_worker(client, "win-box")
    pat_resp = client.post(
        "/api/tokens",
        headers=auth_headers(owner),
        json={"name": "cli-pat"},
    )
    assert pat_resp.status_code == 200, pat_resp.text
    pat_token = pat_resp.json()["token"]
    worker_token = worker["worker_token"]

    for token in (pat_token, worker_token, "mcp_oauth_synthetic_bearer_token"):
        for method, path, body in (
            ("GET", "/api/remote-assist/sessions", None),
            ("GET", "/api/remote-assist/step-up/status", None),
            ("POST", "/api/remote-assist/sessions", {"worker_id": "win-box", "mode": "view"}),
        ):
            res = client.request(
                method,
                path,
                headers={"Authorization": f"Bearer {token}"},
                json=body,
            )
            assert res.status_code == 403, (token, path, res.text)
            assert res.json()["detail"]["code"] == "REMOTE_ASSIST_HUMAN_SESSION_REQUIRED"
            assert res.headers.get("Cache-Control") == "no-store"

    # Missing CSRF on cookie POST is also rejected.
    no_csrf = client.post("/api/remote-assist/sessions", json={"worker_id": "win-box", "mode": "view"})
    assert no_csrf.status_code == 403
    assert no_csrf.json()["detail"]["code"] == "CSRF_REQUIRED"


def test_viewer_role_and_inference_only_worker_restrictions_and_backfill(client: TestClient) -> None:
    owner = bootstrap_owner(client)
    create_worker(client, "win-dev")
    infer_reg = client.post(
        "/api/workers/register",
        headers={"Authorization": "Bearer worker-register-test-token"},
        json={
            "worker_id": "gcp-infer-a",
            "machine_name": "InferNode",
            "os": "linux",
            "reachable_backends": ["codex"],
            "workspace_roots": [],
            "capabilities": {"assistant_inference_v1": True, "assistant_inference_only_v1": True},
        },
    )
    assert infer_reg.status_code == 200, infer_reg.text

    viewer_client, viewer_auth = _invite_and_accept(client, owner, "viewer@example.com", role="viewer")
    admin_client, admin_auth = _invite_and_accept(client, owner, "admin@example.com", role="admin")
    op_client, op_auth = _invite_and_accept(client, owner, "op@example.com", role="operator")
    try:
        # Inference-only worker must reject worker.remote_* grants with 422.
        for remote_cap in ("worker.remote_view", "worker.remote_control", "worker.remote_unattended"):
            bad_grant = _grant_worker(
                client,
                owner,
                worker_id="gcp-infer-a",
                user_id=op_auth["user"]["id"],
                capabilities=["worker.read", remote_cap],
                mutation_id=f"bad-infer-{remote_cap}",
            )
            assert bad_grant.status_code == 422, bad_grant.text

        # Owner cannot start a remote assist session against inference-only worker either.
        infer_session = client.post(
            "/api/remote-assist/sessions",
            headers=auth_headers(owner),
            json={"worker_id": "gcp-infer-a", "mode": "view"},
        )
        assert infer_session.status_code == 403

        # Even if viewer has capability bits in DB, viewer Space role ceiling blocks remote_view/control.
        g_viewer = _grant_worker(
            client,
            owner,
            worker_id="win-dev",
            user_id=viewer_auth["user"]["id"],
            capabilities=["worker.read", "worker.remote_view"],
        )
        assert g_viewer.status_code == 200, g_viewer.text
        viewer_attempt = viewer_client.post(
            "/api/remote-assist/sessions",
            headers=auth_headers(viewer_auth),
            json={"worker_id": "win-dev", "mode": "view"},
        )
        assert viewer_attempt.status_code == 403
        assert viewer_attempt.json()["detail"]["code"] == "RESOURCE_ACCESS_DENIED"

        # Verify bootstrap_resource_access backfill rules:
        # Backfills active admin/owner grants with manage+execute on non-inference workers,
        # without bumping version and without modifying operator or revoked grants.
        g_admin = _grant_worker(
            client,
            owner,
            worker_id="win-dev",
            user_id=admin_auth["user"]["id"],
            capabilities=["worker.read", "worker.manage", "worker.execute"],
            mutation_id="admin-legacy-grant",
        )
        assert g_admin.status_code == 200, g_admin.text
        g_op = _grant_worker(
            client,
            owner,
            worker_id="win-dev",
            user_id=op_auth["user"]["id"],
            capabilities=["worker.read", "worker.manage", "worker.execute"],
            mutation_id="op-legacy-grant",
        )
        assert g_op.status_code == 200, g_op.text

        bootstrap_resource_access(client.app.state.db_engine)
        bootstrap_resource_access(client.app.state.db_engine)  # idempotent

        with client.app.state.SessionLocal() as db:
            admin_grant = db.scalar(
                select(WorkerGrant).where(
                    WorkerGrant.worker_id == "win-dev",
                    WorkerGrant.user_id == admin_auth["user"]["id"],
                )
            )
            op_grant = db.scalar(
                select(WorkerGrant).where(
                    WorkerGrant.worker_id == "win-dev",
                    WorkerGrant.user_id == op_auth["user"]["id"],
                )
            )
            assert admin_grant is not None and op_grant is not None
            assert admin_grant.version == 1
            assert {
                "worker.remote_view",
                "worker.remote_control",
                "worker.remote_unattended",
            }.issubset(set(loads_json(admin_grant.capabilities_json, [])))
            assert "worker.remote_unattended" not in set(loads_json(op_grant.capabilities_json, []))
    finally:
        viewer_client.close()
        admin_client.close()
        op_client.close()


def test_step_up_reauthentication_and_unattended_enforcement(client: TestClient) -> None:
    owner = bootstrap_owner(client)
    create_worker(client, "win-unattended")
    headers = auth_headers(owner)

    status0 = client.get("/api/remote-assist/step-up/status", headers=headers)
    assert status0.status_code == 200
    assert status0.json() == {"verified": False, "expires_at": None}

    # Unattended blocked before step-up.
    blocked = client.post(
        "/api/remote-assist/sessions",
        headers=headers,
        json={"worker_id": "win-unattended", "mode": "unattended", "ttl_minutes": 45},
    )
    assert blocked.status_code == 403
    assert blocked.json()["detail"]["code"] == "STEP_UP_AUTH_REQUIRED"

    # Wrong step-up password returns 401.
    wrong = client.post(
        "/api/remote-assist/step-up",
        headers=headers,
        json={"password": "wrong-password"},
    )
    assert wrong.status_code == 401
    assert wrong.json()["detail"]["code"] == "STEP_UP_INVALID_PASSWORD"

    # Valid step-up password unlocks 15m window.
    ok = client.post(
        "/api/remote-assist/step-up",
        headers=headers,
        json={"password": PASSWORD},
    )
    assert ok.status_code == 200, ok.text
    assert ok.headers.get("Cache-Control") == "no-store"
    assert ok.json()["verified"] is True
    assert ok.json()["expires_at"] is not None

    status1 = client.get("/api/remote-assist/step-up/status", headers=headers)
    assert status1.json()["verified"] is True

    started = client.post(
        "/api/remote-assist/sessions",
        headers=headers,
        json={"worker_id": "win-unattended", "mode": "unattended", "ttl_minutes": 45},
    )
    assert started.status_code == 200, started.text
    body = started.json()
    assert body["state"] == "active"
    assert body["mode"] == "unattended"
    assert body["clipboard_enabled"] is False

    # Expire step_up_verified_at (>15m) and verify unattended is blocked again.
    with client.app.state.SessionLocal() as db:
        st = db.scalar(select(SessionToken).where(SessionToken.user_id == owner["user"]["id"]))
        assert st is not None
        st.step_up_verified_at = utcnow() - timedelta(minutes=16)
        db.commit()

    assert client.get("/api/remote-assist/step-up/status", headers=headers).json()["verified"] is False
    blocked_again = client.post(
        "/api/remote-assist/sessions",
        headers=headers,
        json={"worker_id": "win-unattended", "mode": "unattended"},
    )
    assert blocked_again.status_code == 403
    assert blocked_again.json()["detail"]["code"] == "STEP_UP_AUTH_REQUIRED"

    # Login rate-limit bucket protects step-up against brute force (3 attempts in conftest).
    # Two POSTs already consumed in this window; third succeeds/fails, fourth hits 429.
    r3 = client.post("/api/remote-assist/step-up", headers=headers, json={"password": "bad"})
    assert r3.status_code == 401
    r4 = client.post("/api/remote-assist/step-up", headers=headers, json={"password": "bad"})
    assert r4.status_code == 429


def test_attended_pending_consent_standby_directives_and_approval_flows(client: TestClient) -> None:
    owner = bootstrap_owner(client)
    worker = create_worker(client, "win-office")
    worker_headers = {"Authorization": f"Bearer {worker['worker_token']}"}
    op_client, op_auth = _invite_and_accept(client, owner, "operator@example.com", role="operator")
    try:
        g = _grant_worker(
            client,
            owner,
            worker_id="win-office",
            user_id=op_auth["user"]["id"],
            capabilities=["worker.read", "worker.remote_view", "worker.remote_control"],
        )
        assert g.status_code == 200, g.text

        with client.websocket_connect(
            "/api/worker/remote-assist/standby",
            headers=worker_headers,
        ) as standby_ws:
            initial = standby_ws.receive_json()
            assert initial == {"type": "directives", "items": []}

            standby_ws.send_json({"type": "ping", "ts": 101})
            assert standby_ws.receive_json() == {"type": "pong", "ts": 101}

            # Non-admin operator requesting control enters pending_consent.
            s1_res = op_client.post(
                "/api/remote-assist/sessions",
                headers=auth_headers(op_auth),
                json={"worker_id": "win-office", "mode": "control", "reason": "Fix build"},
            )
            assert s1_res.status_code == 200, s1_res.text
            s1 = s1_res.json()
            assert s1["state"] == "pending_consent"

            pushed_pending = standby_ws.receive_json()
            assert pushed_pending["type"] == "directives"
            assert len(pushed_pending["items"]) == 1
            assert pushed_pending["items"][0]["assist_session_id"] == s1["assist_session_id"]

            # Heartbeat also exposes remote_assist_directives.
            hb = client.post(
                "/api/worker/heartbeat",
                headers=worker_headers,
                json={"status": "online"},
            )
            assert hb.status_code == 200, hb.text
            assert len(hb.json()["remote_assist_directives"]) == 1

            # ws-ticket cannot be issued while still pending_consent.
            premature = op_client.post(
                f"/api/remote-assist/sessions/{s1['assist_session_id']}/ws-ticket",
                headers=auth_headers(op_auth),
            )
            assert premature.status_code == 409

            # Owner approves -> transitions to active and pushes start_assist to standby WS.
            approved = client.post(
                f"/api/remote-assist/sessions/{s1['assist_session_id']}/approve",
                headers=auth_headers(owner),
            )
            assert approved.status_code == 200, approved.text
            assert approved.json()["state"] == "active"
            assert approved.json()["approved_by_user_id"] == owner["user"]["id"]

            start_event = standby_ws.receive_json()
            assert start_event["type"] == "start_assist"
            assert start_event["session"]["assist_session_id"] == s1["assist_session_id"]
            assert start_event["session"]["state"] == "active"

            # Second session enters pending_consent; third session hits concurrency limit (429).
            s2_res = op_client.post(
                "/api/remote-assist/sessions",
                headers=auth_headers(op_auth),
                json={"worker_id": "win-office", "mode": "view"},
            )
            assert s2_res.status_code == 200, s2_res.text
            s2 = s2_res.json()
            assert s2["state"] == "pending_consent"
            assert standby_ws.receive_json()["type"] == "directives"

            s3_res = op_client.post(
                "/api/remote-assist/sessions",
                headers=auth_headers(op_auth),
                json={"worker_id": "win-office", "mode": "view"},
            )
            assert s3_res.status_code == 429
            assert s3_res.json()["detail"]["code"] == "REMOTE_ASSIST_CONCURRENCY_LIMIT"

            # Physical local console on Worker approves s2 via /local-consent.
            local_ok = client.post(
                f"/api/worker/remote-assist/{s2['assist_session_id']}/local-consent",
                headers=worker_headers,
                json={"action": "approve"},
            )
            assert local_ok.status_code == 200, local_ok.text
            assert local_ok.json()["state"] == "active"
            assert standby_ws.receive_json()["type"] == "start_assist"

            # Physical local console triggers Ctrl+Alt+End emergency_stop on s1.
            estop = client.post(
                f"/api/worker/remote-assist/{s1['assist_session_id']}/local-consent",
                headers=worker_headers,
                json={"action": "emergency_stop"},
            )
            assert estop.status_code == 200, estop.text
            assert estop.json()["state"] == "stopped"
            assert estop.json()["stop_reason"] == "local_emergency_stop"
            stop_msg = standby_ws.receive_json()
            assert stop_msg["type"] == "stop_assist"
            assert stop_msg["assist_session_id"] == s1["assist_session_id"]
    finally:
        op_client.close()


def test_ws_ticket_single_use_origin_check_wire_firewall_and_instant_revocation(
    client: TestClient,
) -> None:
    client.app.state.settings.rate_limit_enabled = False
    owner = bootstrap_owner(client)
    worker = create_worker(client, "win-studio")
    worker_headers = {"Authorization": f"Bearer {worker['worker_token']}"}
    op_client, op_auth = _invite_and_accept(client, owner, "collab@example.com", role="operator")
    peer_client, peer_auth = _invite_and_accept(client, owner, "viewer-op@example.com", role="operator")

    try:
        g_op = _grant_worker(
            client,
            owner,
            worker_id="win-studio",
            user_id=op_auth["user"]["id"],
            capabilities=["worker.read", "worker.remote_view", "worker.remote_control"],
        )
        assert g_op.status_code == 200, g_op.text
        g_peer = _grant_worker(
            client,
            owner,
            worker_id="win-studio",
            user_id=peer_auth["user"]["id"],
            capabilities=["worker.read", "worker.remote_view"],
        )
        assert g_peer.status_code == 200, g_peer.text

        # 1) View-only session: verify clipboard toggle 403 and input firewall drops mouse/key/text.
        view_sess = op_client.post(
            "/api/remote-assist/sessions",
            headers=auth_headers(op_auth),
            json={"worker_id": "win-studio", "mode": "view"},
        ).json()
        client.post(
            f"/api/remote-assist/sessions/{view_sess['assist_session_id']}/approve",
            headers=auth_headers(owner),
        )
        sid_view = view_sess["assist_session_id"]

        clip_denied = op_client.post(
            f"/api/remote-assist/sessions/{sid_view}/clipboard",
            headers=auth_headers(op_auth),
            json={"enabled": True},
        )
        assert clip_denied.status_code == 403
        assert clip_denied.json()["detail"]["code"] == "REMOTE_ASSIST_CLIPBOARD_FORBIDDEN"

        c_ticket = op_client.post(
            f"/api/remote-assist/sessions/{sid_view}/ws-ticket",
            headers=auth_headers(op_auth),
        ).json()
        assert c_ticket["client_mode"] == "viewer"

        # Cross-origin Origin header must be rejected with 4403 BEFORE consuming ticket.
        with pytest.raises(WebSocketDisconnect) as evil_exc:
            with op_client.websocket_connect(
                f"{c_ticket['ws_path']}?role=client&ticket={c_ticket['ticket']}",
                headers={"Origin": "https://evil.example"},
            ):
                pass
        assert evil_exc.value.code == 4403

        w_ticket = client.post(
            f"/api/worker/remote-assist/{sid_view}/ws-ticket",
            headers=worker_headers,
        ).json()

        with (
            op_client.websocket_connect(
                f"{c_ticket['ws_path']}?role=client&ticket={c_ticket['ticket']}",
                headers={"Origin": "http://localhost:43073"},
            ) as view_ws,
            client.websocket_connect(
                f"{w_ticket['ws_path']}?role=worker&ticket={w_ticket['ticket']}"
            ) as worker_ws,
        ):
            # Replaying single-use ticket fails immediately with 4403.
            with pytest.raises(WebSocketDisconnect) as replay_exc:
                with op_client.websocket_connect(
                    f"{c_ticket['ws_path']}?role=client&ticket={c_ticket['ticket']}"
                ):
                    pass
            assert replay_exc.value.code == 4403

            # Binary AHRF frame from worker relays cleanly; invalid binary magic is dropped.
            worker_ws.send_bytes(b"NOPE" + b"\x00" * 22)
            frame = _sample_ahrf_frame(seq=7)
            worker_ws.send_bytes(frame)
            assert view_ws.receive_bytes() == frame

            # View mode drops mouse_button, key_event, text_input, clipboard_set, and binary client data,
            # while forwarding pointer_laser (as peer_laser) and ack!
            view_ws.send_bytes(frame)
            view_ws.send_json({"type": "mouse_button", "button": "left", "down": True, "x": 10, "y": 20})
            view_ws.send_json({"type": "key_event", "code": "KeyA", "down": True})
            view_ws.send_json({"type": "text_input", "text": "rm -rf /"})
            view_ws.send_json({"type": "clipboard_set", "text": "secret-clip"})
            view_ws.send_json(
                {"type": "pointer_laser", "nx": 0.25, "ny": 0.75, "active": True, "click_ripple": True}
            )
            view_ws.send_json({"type": "ack", "frame_seq": 7})

            first_at_worker = worker_ws.receive_json()
            assert first_at_worker == {
                "type": "peer_laser",
                "actor_id": op_auth["user"]["id"],
                "actor_email": "collab@example.com",
                "nx": 0.25,
                "ny": 0.75,
                "active": True,
                "click_ripple": True,
            }
            second_at_worker = worker_ws.receive_json()
            assert second_at_worker == {"type": "ack", "frame_seq": 7}

        op_client.post(
            f"/api/remote-assist/sessions/{sid_view}/stop",
            headers=auth_headers(op_auth),
        )

        # 2) Control session: test controller input + clipboard gating + viewer isolation + <1.2s grant revocation!
        ctrl_sess = op_client.post(
            "/api/remote-assist/sessions",
            headers=auth_headers(op_auth),
            json={"worker_id": "win-studio", "mode": "control"},
        ).json()
        sid_ctrl = ctrl_sess["assist_session_id"]
        client.post(
            f"/api/remote-assist/sessions/{sid_ctrl}/approve",
            headers=auth_headers(owner),
        )

        ctrl_ticket = op_client.post(
            f"/api/remote-assist/sessions/{sid_ctrl}/ws-ticket",
            headers=auth_headers(op_auth),
        ).json()
        assert ctrl_ticket["client_mode"] == "controller"

        teammate_ticket = peer_client.post(
            f"/api/remote-assist/sessions/{sid_ctrl}/ws-ticket",
            headers=auth_headers(peer_auth),
        ).json()
        assert teammate_ticket["client_mode"] == "viewer"

        ctrl_worker_ticket = client.post(
            f"/api/worker/remote-assist/{sid_ctrl}/ws-ticket",
            headers=worker_headers,
        ).json()

        with (
            op_client.websocket_connect(
                f"{ctrl_ticket['ws_path']}?role=client&ticket={ctrl_ticket['ticket']}"
            ) as ctrl_ws,
            peer_client.websocket_connect(
                f"{teammate_ticket['ws_path']}?role=client&ticket={teammate_ticket['ticket']}"
            ) as teammate_ws,
            client.websocket_connect(
                f"{ctrl_worker_ticket['ws_path']}?role=worker&ticket={ctrl_worker_ticket['ticket']}"
            ) as worker_ws,
        ):
            # Clipboard disabled by default -> clipboard_set from controller and clipboard_data from worker dropped!
            ctrl_ws.send_json({"type": "clipboard_set", "text": "blocked-before-enable"})
            worker_ws.send_json({"type": "clipboard_data", "text": "worker-clip-blocked"})
            ctrl_ws.send_json({"type": "key_event", "code": "Enter", "down": True})
            assert worker_ws.receive_json() == {"type": "key_event", "code": "Enter", "down": True}

            # Enable clipboard via HTTP -> immediately takes effect on live relay!
            clip_on = op_client.post(
                f"/api/remote-assist/sessions/{sid_ctrl}/clipboard",
                headers=auth_headers(op_auth),
                json={"enabled": True},
            )
            assert clip_on.status_code == 200, clip_on.text
            assert clip_on.json()["clipboard_enabled"] is True

            ctrl_ws.send_json({"type": "clipboard_set", "text": "sensitive-clipboard-payload"})
            assert worker_ws.receive_json() == {
                "type": "clipboard_set",
                "text": "sensitive-clipboard-payload",
            }

            # Worker clipboard_data goes ONLY to controller, NEVER to read-only teammate viewer!
            worker_ws.send_json({"type": "clipboard_data", "text": "host-clipboard-only-for-controller"})
            worker_ws.send_json({"type": "desktop_changed", "desktop": "Default", "monitors": 2})
            assert ctrl_ws.receive_json() == {
                "type": "clipboard_data",
                "text": "host-clipboard-only-for-controller",
            }
            assert ctrl_ws.receive_json()["type"] == "desktop_changed"
            # Teammate viewer receives desktop_changed as its VERY FIRST message (never received clipboard_data)!
            assert teammate_ws.receive_json()["type"] == "desktop_changed"

            # Revoke operator's WorkerGrant -> active WebSockets MUST terminate with 4403 within < 1.2s!
            t0 = time.perf_counter()
            revoke_res = _grant_worker(
                client,
                owner,
                worker_id="win-studio",
                user_id=op_auth["user"]["id"],
                capabilities=["worker.read"],
                expected_version=1,
                state="revoked",
                mutation_id="revoke-live-operator",
            )
            assert revoke_res.status_code == 200, revoke_res.text

            with pytest.raises(WebSocketDisconnect) as dc_ctrl:
                ctrl_ws.receive_bytes()
            elapsed = time.perf_counter() - t0
            assert dc_ctrl.value.code == 4403
            assert elapsed < 1.2, f"Expected WS kill < 1.2s, took {elapsed:.3f}s"

            with pytest.raises(WebSocketDisconnect) as dc_worker:
                worker_ws.receive_text()
            assert dc_worker.value.code == 4403

        # Confirm zero-persistence privacy & audit trail in DB!
        with client.app.state.SessionLocal() as db:
            revoked_session = db.scalar(
                select(RemoteAssistSession).where(RemoteAssistSession.assist_session_id == sid_ctrl)
            )
            assert revoked_session is not None
            assert revoked_session.state == "stopped"
            assert revoked_session.stop_reason == "grant_revoked_or_expired"

            events = db.scalars(select(Event)).all()
            event_types = {e.event_type for e in events}
            assert {
                "remote_assist.start",
                "remote_assist.approve",
                "remote_assist.clipboard",
                "remote_assist.revoked",
            }.issubset(event_types)
            serialized_events = json.dumps([e.payload_json for e in events])
            assert "sensitive-clipboard-payload" not in serialized_events
            assert "host-clipboard-only-for-controller" not in serialized_events
            assert "synthetic-tile" not in serialized_events
            assert db.query(RemoteAssistTicket).filter(RemoteAssistTicket.used_at.is_(None)).count() == 0
    finally:
        op_client.close()
        peer_client.close()


def test_creator_grant_ceiling_share_offer_deny_listing_and_fast_stop(client: TestClient) -> None:
    from app.core.resource_access import grant_worker_creator

    client.app.state.settings.rate_limit_enabled = False
    owner = bootstrap_owner(client)
    worker = create_worker(client, "win-share")
    worker_headers = {"Authorization": f"Bearer {worker['worker_token']}"}
    op_client, op_auth = _invite_and_accept(client, owner, "op-creator@example.com", role="operator")
    admin_client, admin_auth = _invite_and_accept(client, owner, "mgr@example.com", role="admin")

    try:
        # Operator-enrolled worker creator gets remote_view + remote_control, NOT remote_unattended.
        with client.app.state.SessionLocal() as db:
            op_worker = Worker(
                space_id=owner["space"]["space_id"],
                worker_id="op-laptop",
                machine_name="OpLaptop",
                os="windows",
                token_hash="unused-hash",
            )
            db.add(op_worker)
            db.flush()
            created_grant = grant_worker_creator(db, op_worker, op_auth["user"]["id"])
            assert created_grant is not None
            op_caps = set(loads_json(created_grant.capabilities_json, []))
            assert "worker.remote_view" in op_caps
            assert "worker.remote_control" in op_caps
            assert "worker.remote_unattended" not in op_caps
            db.commit()

        # Operator cannot escalate to unattended control via share_offer=True (even as creator).
        op_ctrl_offer = op_client.post(
            "/api/remote-assist/sessions",
            headers=auth_headers(op_auth),
            json={"worker_id": "op-laptop", "mode": "control", "share_offer": True},
        )
        assert op_ctrl_offer.status_code == 403

        # Admin with worker.manage (without Step-Up or remote_unattended) can share_offer=True ONLY in view mode,
        # and is rejected with 403 when attempting mode="control" with share_offer=True.
        g_mgr = _grant_worker(
            client,
            owner,
            worker_id="op-laptop",
            user_id=admin_auth["user"]["id"],
            capabilities=["worker.read", "worker.manage", "worker.remote_view", "worker.remote_control"],
        )
        assert g_mgr.status_code == 200, g_mgr.text
        offer_view = admin_client.post(
            "/api/remote-assist/sessions",
            headers=auth_headers(admin_auth),
            json={"worker_id": "op-laptop", "mode": "view", "share_offer": True},
        )
        assert offer_view.status_code == 200, offer_view.text
        assert offer_view.json()["state"] == "active"

        offer_ctrl_no_unattended = admin_client.post(
            "/api/remote-assist/sessions",
            headers=auth_headers(admin_auth),
            json={"worker_id": "op-laptop", "mode": "control", "share_offer": True},
        )
        assert offer_ctrl_no_unattended.status_code == 403
        assert offer_ctrl_no_unattended.json()["detail"]["code"] == "RESOURCE_ACCESS_DENIED"

        # Owner with remote_unattended still requires Step-Up for share_offer=True in control mode
        # AND for self-/approve of a pending_consent control session.
        owner_ctrl_offer_no_stepup = client.post(
            "/api/remote-assist/sessions",
            headers=auth_headers(owner),
            json={"worker_id": "win-share", "mode": "control", "share_offer": True},
        )
        assert owner_ctrl_offer_no_stepup.status_code == 403
        assert owner_ctrl_offer_no_stepup.json()["detail"]["code"] == "STEP_UP_AUTH_REQUIRED"

        owner_pending_ctrl = client.post(
            "/api/remote-assist/sessions",
            headers=auth_headers(owner),
            json={"worker_id": "win-share", "mode": "control"},
        )
        assert owner_pending_ctrl.status_code == 200, owner_pending_ctrl.text
        assert owner_pending_ctrl.json()["state"] == "pending_consent"
        self_approve_no_stepup = client.post(
            f"/api/remote-assist/sessions/{owner_pending_ctrl.json()['assist_session_id']}/approve",
            headers=auth_headers(owner),
        )
        assert self_approve_no_stepup.status_code == 403
        assert self_approve_no_stepup.json()["detail"]["code"] == "STEP_UP_AUTH_REQUIRED"
        client.post(
            f"/api/remote-assist/sessions/{owner_pending_ctrl.json()['assist_session_id']}/stop",
            headers=auth_headers(owner),
        )

        # Non-creator operator without worker.manage cannot spoof share_offer=True on win-share.
        _grant_worker(
            client,
            owner,
            worker_id="win-share",
            user_id=op_auth["user"]["id"],
            capabilities=["worker.read", "worker.remote_view", "worker.remote_control"],
        )
        spoof_offer = op_client.post(
            "/api/remote-assist/sessions",
            headers=auth_headers(op_auth),
            json={"worker_id": "win-share", "mode": "control", "share_offer": True},
        )
        assert spoof_offer.status_code == 403

        # Pending consent -> owner /deny transitions to denied.
        pending = op_client.post(
            "/api/remote-assist/sessions",
            headers=auth_headers(op_auth),
            json={"worker_id": "win-share", "mode": "view"},
        ).json()
        assert pending["state"] == "pending_consent"

        directives_res = client.get("/api/worker/remote-assist/directives", headers=worker_headers)
        assert directives_res.status_code == 200
        assert [d["assist_session_id"] for d in directives_res.json()["items"]] == [
            pending["assist_session_id"]
        ]

        denied = client.post(
            f"/api/remote-assist/sessions/{pending['assist_session_id']}/deny",
            headers=auth_headers(owner),
        )
        assert denied.status_code == 200, denied.text
        assert denied.json()["state"] == "denied"

        # Active session list vs all sessions list & GET single session.
        active_list = op_client.get(
            "/api/remote-assist/sessions?worker_id=win-share&active_only=true",
            headers=auth_headers(op_auth),
        )
        assert active_list.status_code == 200
        assert active_list.json()["items"] == []

        all_list = op_client.get(
            "/api/remote-assist/sessions?worker_id=win-share&active_only=false",
            headers=auth_headers(op_auth),
        )
        assert len(all_list.json()["items"]) == 2
        got = op_client.get(
            f"/api/remote-assist/sessions/{pending['assist_session_id']}",
            headers=auth_headers(op_auth),
        )
        assert got.status_code == 200
        assert got.json()["state"] == "denied"

        # Live WS stop closes connected socket immediately.
        s_live = client.post(
            "/api/remote-assist/sessions",
            headers=auth_headers(owner),
            json={"worker_id": "win-share", "mode": "view", "share_offer": True},
        ).json()
        sid_live = s_live["assist_session_id"]
        c_tok = client.post(
            f"/api/remote-assist/sessions/{sid_live}/ws-ticket",
            headers=auth_headers(owner),
        ).json()
        with client.websocket_connect(
            f"{c_tok['ws_path']}?role=client&ticket={c_tok['ticket']}"
        ) as live_ws:
            t0 = time.perf_counter()
            stop_res = client.post(
                f"/api/remote-assist/sessions/{sid_live}/stop",
                headers=auth_headers(owner),
            )
            assert stop_res.status_code == 200
            with pytest.raises(WebSocketDisconnect) as stop_exc:
                live_ws.receive_text()
            stop_elapsed = time.perf_counter() - t0
            assert stop_exc.value.code == 4000
            assert stop_elapsed < 0.25
    finally:
        op_client.close()
        admin_client.close()


def test_secondary_viewer_revocation_winlogon_clipboard_firewall_and_ticket_gc(
    client: TestClient,
) -> None:
    client.app.state.settings.rate_limit_enabled = False
    owner = bootstrap_owner(client)
    worker = create_worker(client, "win-secure")
    worker_headers = {"Authorization": f"Bearer {worker['worker_token']}"}
    ctrl_client, ctrl_auth = _invite_and_accept(client, owner, "ctrl-op@example.com", role="operator")
    viewer_client, viewer_auth = _invite_and_accept(client, owner, "sec-viewer@example.com", role="operator")

    try:
        assert _grant_worker(
            client,
            owner,
            worker_id="win-secure",
            user_id=ctrl_auth["user"]["id"],
            capabilities=["worker.read", "worker.remote_view", "worker.remote_control"],
        ).status_code == 200
        assert _grant_worker(
            client,
            owner,
            worker_id="win-secure",
            user_id=viewer_auth["user"]["id"],
            capabilities=["worker.read", "worker.remote_view"],
        ).status_code == 200

        sess = ctrl_client.post(
            "/api/remote-assist/sessions",
            headers=auth_headers(ctrl_auth),
            json={"worker_id": "win-secure", "mode": "control"},
        ).json()
        sid = sess["assist_session_id"]
        assert client.post(
            f"/api/remote-assist/sessions/{sid}/approve",
            headers=auth_headers(owner),
        ).status_code == 200
        assert ctrl_client.post(
            f"/api/remote-assist/sessions/{sid}/clipboard",
            headers=auth_headers(ctrl_auth),
            json={"enabled": True},
        ).status_code == 200

        ctrl_tok = ctrl_client.post(
            f"/api/remote-assist/sessions/{sid}/ws-ticket",
            headers=auth_headers(ctrl_auth),
        ).json()
        viewer_tok_live = viewer_client.post(
            f"/api/remote-assist/sessions/{sid}/ws-ticket",
            headers=auth_headers(viewer_auth),
        ).json()
        viewer_tok_unredeemed = viewer_client.post(
            f"/api/remote-assist/sessions/{sid}/ws-ticket",
            headers=auth_headers(viewer_auth),
        ).json()
        worker_tok = client.post(
            f"/api/worker/remote-assist/{sid}/ws-ticket",
            headers=worker_headers,
        ).json()

        with (
            ctrl_client.websocket_connect(
                f"{ctrl_tok['ws_path']}?role=client&ticket={ctrl_tok['ticket']}"
            ) as ctrl_ws,
            viewer_client.websocket_connect(
                f"{viewer_tok_live['ws_path']}?role=client&ticket={viewer_tok_live['ticket']}"
            ) as viewer_ws,
            client.websocket_connect(
                f"{worker_tok['ws_path']}?role=worker&ticket={worker_tok['ticket']}"
            ) as worker_ws,
        ):
            # Initial keyframe request(s) emitted when clients joined before worker or vice versa;
            # verify live frame reaches both controller and secondary viewer.
            f1 = _sample_ahrf_frame(seq=1, flags=0x09)
            worker_ws.send_bytes(f1)
            assert ctrl_ws.receive_bytes() == f1
            assert viewer_ws.receive_bytes() == f1

            # Revoke ONLY secondary viewer's WorkerGrant -> viewer WS closes with 4403 within ~1s,
            # unredeemed viewer ticket is rejected, while controller + worker stay alive!
            t0 = time.perf_counter()
            rev_viewer = _grant_worker(
                client,
                owner,
                worker_id="win-secure",
                user_id=viewer_auth["user"]["id"],
                capabilities=["worker.read"],
                expected_version=1,
                state="revoked",
                mutation_id="revoke-secondary-viewer",
            )
            assert rev_viewer.status_code == 200, rev_viewer.text

            with pytest.raises(WebSocketDisconnect) as v_dc:
                viewer_ws.receive_bytes()
            v_elapsed = time.perf_counter() - t0
            assert v_dc.value.code == 4403
            assert v_elapsed < 1.2

            with pytest.raises(WebSocketDisconnect) as unredeemed_dc:
                with viewer_client.websocket_connect(
                    f"{viewer_tok_unredeemed['ws_path']}?role=client&ticket={viewer_tok_unredeemed['ticket']}"
                ):
                    pass
            assert unredeemed_dc.value.code == 4403

            # Controller and worker remain connected!
            f2 = _sample_ahrf_frame(seq=2, flags=0x09)
            worker_ws.send_bytes(f2)
            assert ctrl_ws.receive_bytes() == f2

            # API-layer Winlogon clipboard firewall via desktop_changed JSON:
            worker_ws.send_json(
                {"type": "desktop_changed", "desktop_name": "Winlogon", "is_secure_desktop": True}
            )
            assert ctrl_ws.receive_json()["type"] == "desktop_changed"

            ctrl_ws.send_json({"type": "clipboard_set", "text": "blocked-on-winlogon"})
            ctrl_ws.send_json({"type": "clipboard_get"})
            worker_ws.send_json({"type": "clipboard_data", "text": "winlogon-clip-blocked"})
            ctrl_ws.send_json({"type": "key_event", "code": "KeyP", "down": True})
            assert worker_ws.receive_json() == {"type": "key_event", "code": "KeyP", "down": True}

            # Return to Default desktop -> clipboard resumes!
            worker_ws.send_json(
                {"type": "desktop_changed", "desktop_name": "Default", "is_secure_desktop": False}
            )
            assert ctrl_ws.receive_json()["type"] == "desktop_changed"
            ctrl_ws.send_json({"type": "clipboard_set", "text": "allowed-on-default"})
            assert worker_ws.receive_json() == {"type": "clipboard_set", "text": "allowed-on-default"}
            worker_ws.send_json({"type": "clipboard_data", "text": "default-clip-ok"})
            assert ctrl_ws.receive_json() == {"type": "clipboard_data", "text": "default-clip-ok"}

            # API-layer Winlogon clipboard firewall via binary AHRF 0x02 secure-desktop flag:
            f_secure = _sample_ahrf_frame(seq=3, flags=0x02)
            worker_ws.send_bytes(f_secure)
            assert ctrl_ws.receive_bytes() == f_secure

            ctrl_ws.send_json({"type": "clipboard_set", "text": "blocked-by-ahrf-flag"})
            worker_ws.send_json({"type": "clipboard_data", "text": "blocked-worker-ahrf-flag"})
            ctrl_ws.send_json({"type": "ack", "frame_seq": 3})
            assert worker_ws.receive_json() == {"type": "ack", "frame_seq": 3}

            # Clear 0x02 flag -> clipboard resumes!
            f_normal = _sample_ahrf_frame(seq=4, flags=0x09)
            worker_ws.send_bytes(f_normal)
            assert ctrl_ws.receive_bytes() == f_normal
            ctrl_ws.send_json({"type": "clipboard_get"})
            assert worker_ws.receive_json() == {"type": "clipboard_get"}

        # Verify L4 expired RemoteAssistTicket cleanup (>1 hour past expires_at).
        with client.app.state.SessionLocal() as db:
            db.add(
                RemoteAssistTicket(
                    ticket_hash="stale_gc_ticket_hash",
                    assist_session_id=sid,
                    space_id=owner["space"]["space_id"],
                    role="client",
                    actor_id=owner["user"]["id"],
                    client_mode="viewer",
                    created_at=utcnow() - timedelta(hours=3),
                    expires_at=utcnow() - timedelta(hours=2),
                )
            )
            db.commit()

        assert client.get("/api/remote-assist/sessions", headers=auth_headers(owner)).status_code == 200
        from app.core.file_transfer_cleanup import run_control_plane_maintenance_once
        run_control_plane_maintenance_once(client.app)
        with client.app.state.SessionLocal() as db:
            assert (
                db.scalar(
                    select(RemoteAssistTicket).where(
                        RemoteAssistTicket.ticket_hash == "stale_gc_ticket_hash"
                    )
                )
                is None
            )
    finally:
        ctrl_client.close()
        viewer_client.close()


def test_enable_worker_system_bridge_step_up_and_standby_dispatch(client: TestClient) -> None:
    owner = bootstrap_owner(client)
    owner_h = auth_headers(owner)
    worker = create_worker(client, "win-bridge-host")
    worker_headers = {"Authorization": f"Bearer {worker['worker_token']}"}
    reg_infer = client.post(
        "/api/workers/register",
        headers={"Authorization": "Bearer worker-register-test-token"},
        json={
            "worker_id": "gcp-infer-bridge",
            "machine_name": "gcp-infer-bridge",
            "os": "linux",
            "reachable_backends": ["codex"],
            "workspace_roots": ["/srv/infer"],
            "capabilities": {"assistant_inference_only_v1": True},
        },
    )
    assert reg_infer.status_code == 200, reg_infer.text

    # Requires step-up verification first.
    no_step_up = client.post(
        "/api/remote-assist/workers/win-bridge-host/enable-system-bridge",
        headers=owner_h,
        json={},
    )
    assert no_step_up.status_code == 403
    assert no_step_up.json()["detail"]["code"] == "STEP_UP_AUTH_REQUIRED"

    verified = client.post(
        "/api/remote-assist/step-up",
        headers=owner_h,
        json={"password": PASSWORD},
    )
    assert verified.status_code == 200, verified.text

    # Inference-only worker cannot accept desktop system bridge setup.
    infer_blocked = client.post(
        "/api/remote-assist/workers/gcp-infer-bridge/enable-system-bridge",
        headers=owner_h,
        json={},
    )
    assert infer_blocked.status_code == 403

    with client.websocket_connect(
        "/api/worker/remote-assist/standby",
        headers=worker_headers,
    ) as standby_ws:
        assert standby_ws.receive_json() == {"type": "directives", "items": []}
        dispatched = client.post(
            "/api/remote-assist/workers/win-bridge-host/enable-system-bridge",
            headers=owner_h,
            json={},
        )
        assert dispatched.status_code == 200, dispatched.text
        assert dispatched.json() == {
            "dispatched": True,
            "worker_id": "win-bridge-host",
            "standby_connected": True,
        }
        msg = standby_ws.receive_json()
        assert msg == {
            "type": "enable_system_bridge",
            "requested_by": owner["user"]["id"],
        }


def test_remote_file_drop_security_sanitization_atomic_save_and_audit(
    client: TestClient,
    tmp_path,
) -> None:
    import hashlib
    import os
    from pathlib import Path
    import sys
    import threading
    from urllib.parse import quote

    root_dir = Path(__file__).resolve().parents[3]
    for extra in (root_dir / "workers" / "shared", root_dir / "packages" / "protocol"):
        if str(extra) not in sys.path:
            sys.path.insert(0, str(extra))
    from agenthub_worker.remote_assist import RemoteFileDropManager

    client.app.state.settings.rate_limit_enabled = False
    owner = bootstrap_owner(client)
    owner_h = auth_headers(owner)
    worker = create_worker(client, "win-drop-host")
    worker_headers = {"Authorization": f"Bearer {worker['worker_token']}"}
    op_client, op_auth = _invite_and_accept(client, owner, "drop-op@example.com", role="operator")
    viewer_client, viewer_auth = _invite_and_accept(client, owner, "drop-viewer@example.com", role="operator")

    try:
        assert _grant_worker(
            client,
            owner,
            worker_id="win-drop-host",
            user_id=op_auth["user"]["id"],
            capabilities=["worker.read", "worker.remote_view", "worker.remote_control"],
        ).status_code == 200
        assert _grant_worker(
            client,
            owner,
            worker_id="win-drop-host",
            user_id=viewer_auth["user"]["id"],
            capabilities=["worker.read", "worker.remote_view"],
        ).status_code == 200

        # 1) View-only session must strictly reject file drop with 403!
        view_sess = op_client.post(
            "/api/remote-assist/sessions",
            headers=auth_headers(op_auth),
            json={"worker_id": "win-drop-host", "mode": "view"},
        ).json()
        assert client.post(
            f"/api/remote-assist/sessions/{view_sess['assist_session_id']}/approve",
            headers=owner_h,
        ).status_code == 200
        view_drop = op_client.post(
            f"/api/remote-assist/sessions/{view_sess['assist_session_id']}/files",
            headers={**auth_headers(op_auth), "X-File-Name": "notes.txt"},
            content=b"hello",
        )
        assert view_drop.status_code == 403
        assert view_drop.json()["detail"]["code"] == "REMOTE_ASSIST_FILE_DROP_FORBIDDEN"
        op_client.post(
            f"/api/remote-assist/sessions/{view_sess['assist_session_id']}/stop",
            headers=auth_headers(op_auth),
        )

        # 2) Active control session: verify PAT/Worker/CSRF rejection, non-initiator rejection, filename firewall, >50MB 413, locked refusal, and atomic save!
        ctrl_sess = op_client.post(
            "/api/remote-assist/sessions",
            headers=auth_headers(op_auth),
            json={"worker_id": "win-drop-host", "mode": "control"},
        ).json()
        sid = ctrl_sess["assist_session_id"]
        assert client.post(f"/api/remote-assist/sessions/{sid}/approve", headers=owner_h).status_code == 200

        pat_tok = client.post("/api/tokens", headers=owner_h, json={"name": "drop-pat"}).json()["token"]
        for bad_bearer in (pat_tok, worker["worker_token"], "mcp_oauth_tok"):
            bad_res = client.post(
                f"/api/remote-assist/sessions/{sid}/files",
                headers={"Authorization": f"Bearer {bad_bearer}", "X-File-Name": "a.txt"},
                content=b"abc",
            )
            assert bad_res.status_code == 403
            assert bad_res.json()["detail"]["code"] == "REMOTE_ASSIST_HUMAN_SESSION_REQUIRED"

        # Missing CSRF rejected with 403.
        no_csrf = op_client.post(
            f"/api/remote-assist/sessions/{sid}/files",
            headers={"X-File-Name": "a.txt"},
            content=b"abc",
        )
        assert no_csrf.status_code == 403

        # Secondary viewer cannot upload files even to an active control session.
        viewer_drop = viewer_client.post(
            f"/api/remote-assist/sessions/{sid}/files",
            headers={**auth_headers(viewer_auth), "X-File-Name": "a.txt"},
            content=b"abc",
        )
        assert viewer_drop.status_code == 403

        # Oversized Content-Length (> 50 MB) rejected with 413 immediately.
        too_big = op_client.post(
            f"/api/remote-assist/sessions/{sid}/files",
            headers={
                **auth_headers(op_auth),
                "X-File-Name": "big.bin",
                "Content-Length": str(50 * 1024 * 1024 + 1),
            },
            content=b"short",
        )
        assert too_big.status_code == 413
        assert too_big.json()["detail"]["code"] == "FILE_TOO_LARGE"

        # Spin up a standby worker responder thread backed by RemoteFileDropManager!
        drop_dir = tmp_path / "Downloads" / "AgentHub-RemoteDrop"
        locked_flag = {"locked": False}
        manager = RemoteFileDropManager(
            drop_dir=drop_dir,
            is_locked_fn=lambda: locked_flag["locked"],
        )
        stop_standby = threading.Event()
        ready_standby = threading.Event()

        def _standby_worker() -> None:
            with client.websocket_connect(
                "/api/worker/remote-assist/standby",
                headers=worker_headers,
            ) as ws:
                assert ws.receive_json()["type"] == "directives"
                ready_standby.set()
                while not stop_standby.is_set():
                    msg = ws.receive_json()
                    if msg.get("type") == "stop_standby_test":
                        break
                    reply = manager.handle_message(msg)
                    if reply is not None:
                        ws.send_json(reply)

        worker_thread = threading.Thread(target=_standby_worker, daemon=True)
        worker_thread.start()
        assert ready_standby.wait(timeout=3.0)

        try:
            # Strict filename sanitization rejects traversal, separators, ADS colons, control chars, and Windows device names.
            for evil_name in (
                "",
                ".",
                "..",
                "../evil.sh",
                "..\\evil.bat",
                "sub/file.txt",
                "CON",
                "con.txt",
                "NUL",
                "COM1.log",
                "LPT9",
                "secret.txt:$DATA",
                "C:evil.exe",
                "trailing.",
                "bad%00null.txt",
            ):
                bad_fn_res = op_client.post(
                    f"/api/remote-assist/sessions/{sid}/files",
                    headers={**auth_headers(op_auth), "X-File-Name": evil_name},
                    content=b"payload",
                )
                assert bad_fn_res.status_code == 400, (evil_name, bad_fn_res.text)
                assert bad_fn_res.json()["detail"]["code"] == "INVALID_FILE_NAME"

            # Desktop locked / Winlogon on Worker refuses file drop with 409 and writes zero files!
            locked_flag["locked"] = True
            locked_res = op_client.post(
                f"/api/remote-assist/sessions/{sid}/files",
                headers={**auth_headers(op_auth), "X-File-Name": "locked.txt"},
                content=b"should-not-write",
            )
            assert locked_res.status_code == 409
            assert not drop_dir.exists() or list(drop_dir.iterdir()) == []

            # Unlocked desktop: raw binary upload (multi-chunk > 512 KB) + multipart UploadFile succeed atomically!
            locked_flag["locked"] = False
            raw_bytes = b"SecretFileBody-XYZ-" + os.urandom(600 * 1024)
            expected_sha = hashlib.sha256(raw_bytes).hexdigest()
            ok_raw = op_client.post(
                f"/api/remote-assist/sessions/{sid}/files",
                headers={
                    **auth_headers(op_auth),
                    "X-File-Name": quote("排查数据包.bin"),
                    "Content-Type": "application/octet-stream",
                },
                content=raw_bytes,
            )
            assert ok_raw.status_code == 200, ok_raw.text
            raw_json = ok_raw.json()
            assert raw_json["file_name"] == "排查数据包.bin"
            assert raw_json["size_bytes"] == len(raw_bytes)
            assert raw_json["sha256"] == expected_sha
            saved_file = Path(raw_json["saved_path"])
            assert saved_file.is_file()
            assert saved_file.parent == drop_dir.resolve()
            assert saved_file.name.endswith("-排查数据包.bin")
            assert saved_file.read_bytes() == raw_bytes

            # Multipart UploadFile also works!
            mp_bytes = b"multipart-diagnostic-report"
            ok_mp = op_client.post(
                f"/api/remote-assist/sessions/{sid}/files",
                headers=auth_headers(op_auth),
                files={"file": ("report.log", mp_bytes, "text/plain")},
            )
            assert ok_mp.status_code == 200, ok_mp.text
            assert ok_mp.json()["sha256"] == hashlib.sha256(mp_bytes).hexdigest()
            assert Path(ok_mp.json()["saved_path"]).read_bytes() == mp_bytes

            # Revalidate WorkerGrant: revoking operator grant blocks subsequent file uploads with 403!
            assert _grant_worker(
                client,
                owner,
                worker_id="win-drop-host",
                user_id=op_auth["user"]["id"],
                capabilities=["worker.read"],
                expected_version=1,
                state="revoked",
                mutation_id="revoke-drop-op",
            ).status_code == 200

            revoked_drop = op_client.post(
                f"/api/remote-assist/sessions/{sid}/files",
                headers={**auth_headers(op_auth), "X-File-Name": "after-revoke.txt"},
                content=b"blocked",
            )
            assert revoked_drop.status_code == 403
        finally:
            stop_standby.set()
            from app.routers.remote_assist import get_remote_assist_hub

            get_remote_assist_hub(client.app).push_worker_standby(
                owner["space"]["space_id"],
                "win-drop-host",
                {"type": "stop_standby_test"},
            )
            worker_thread.join(timeout=3.0)

        # Verify metadata-only AuditEvent (`remote_assist.file_transfer`) with ZERO raw file bytes persisted!
        with client.app.state.SessionLocal() as db:
            xfer_events = db.scalars(
                select(Event).where(Event.event_type == "remote_assist.file_transfer")
            ).all()
            assert len(xfer_events) == 2
            first_payload = loads_json(xfer_events[0].payload_json, {})
            assert first_payload["file_name"] == "排查数据包.bin"
            assert first_payload["size_bytes"] == len(raw_bytes)
            assert first_payload["sha256"] == expected_sha
            all_serialized = json.dumps([e.payload_json for e in xfer_events])
            assert "SecretFileBody-XYZ-" not in all_serialized
            assert "multipart-diagnostic-report" not in all_serialized
    finally:
        op_client.close()
        viewer_client.close()


def test_quality_mode_client_profile_relay_and_posix_desktop_agent() -> None:
    from pathlib import Path
    import sys

    root_dir = Path(__file__).resolve().parents[3]
    for extra in (
        root_dir / "workers" / "shared",
        root_dir / "workers" / "local-linux",
        root_dir / "workers" / "local-macos",
        root_dir / "packages" / "protocol",
    ):
        if str(extra) not in sys.path:
            sys.path.insert(0, str(extra))

    from agenthub_worker.ahrf_protocol import KIND_KEYFRAME_FULL, unpack_ahrf_frame
    from agenthub_worker.remote_desktop_posix import (
        CapturedFrame,
        PosixDesktopAgent,
        PosixInputInjector,
        is_posix_gui_available,
        resolve_effective_quality,
    )
    import agenthub_linux_worker.discovery as linux_disc
    import agenthub_macos_worker.discovery as macos_disc

    # 1) Headless Linux (no DISPLAY/WAYLAND_DISPLAY) stays False; GUI Linux with capture tool is True.
    assert is_posix_gui_available(platform_name="linux", environ={}, which_fn=lambda _: "/usr/bin/scrot") is False
    assert (
        is_posix_gui_available(
            platform_name="linux",
            environ={"DISPLAY": ":0"},
            which_fn=lambda name: "/usr/bin/scrot" if name == "scrot" else None,
        )
        is True
    )
    assert (
        is_posix_gui_available(
            platform_name="darwin",
            environ={"AGENTHUB_POSIX_GUI_SESSION": "1"},
            which_fn=lambda name: "/usr/sbin/screencapture" if name == "screencapture" else None,
        )
        is True
    )
    assert (
        is_posix_gui_available(
            platform_name="darwin",
            environ={"AGENTHUB_POSIX_GUI_SESSION": "0"},
            which_fn=lambda name: "/usr/sbin/screencapture" if name == "screencapture" else None,
        )
        is False
    )
    assert "remote_desktop_v1" in linux_disc.discover_capabilities()
    assert "remote_desktop_v1" in macos_disc.discover_capabilities()

    # 2) Hysteresis quality transitions: <220ms stays sharp, >=220ms switches smooth, 150ms holds smooth, <120ms recovers sharp!
    eff = "sharp"
    eff = resolve_effective_quality("auto", eff, 90.0)
    assert eff == "sharp"
    eff = resolve_effective_quality("auto", eff, 240.0)
    assert eff == "smooth"
    eff = resolve_effective_quality("auto", eff, 160.0)
    assert eff == "smooth"
    eff = resolve_effective_quality("auto", eff, 95.0)
    assert eff == "sharp"

    # 3) PosixDesktopAgent: 0.65x smooth scaling, view-only input block, and control-mode xdotool mapping.
    injected_cmds: list[list[str]] = []

    class FakeWs:
        def __init__(self, inbound: list[dict]) -> None:
            self.inbound = list(inbound)
            self.texts: list[dict] = []
            self.binaries: list[bytes] = []

        def send_text(self, raw: str) -> None:
            self.texts.append(json.loads(raw))

        def send_binary(self, pkt: bytes) -> None:
            self.binaries.append(pkt)

        def recv(self, timeout: float = 0.01):
            if self.inbound:
                return ("text", json.dumps(self.inbound.pop(0)))
            from agenthub_worker.ws_client import WebSocketTimeoutError

            raise WebSocketTimeoutError("empty")

    injector = PosixInputInjector(
        platform_name="linux",
        environ={"DISPLAY": ":0"},
        run_cmd=lambda cmd: injected_cmds.append(cmd),
    )
    injector._xdotool = "/usr/bin/xdotool"

    # View mode: mouse_button and key_event MUST be blocked!
    ws_view = FakeWs(
        [
            {"type": "quality_mode", "mode": "smooth"},
            {"type": "mouse_button", "nx": 0.5, "ny": 0.5, "button": "left", "action": "click"},
            {"type": "key_event", "vk": 0x0D, "action": "down"},
        ]
    )
    frame_counter = {"n": 0}

    def fake_capture(w: int, h: int, scale: float, q: int) -> CapturedFrame:
        frame_counter["n"] += 1
        sw = int(round(w * scale))
        sh = int(round(h * scale))
        return CapturedFrame(width=sw, height=sh, jpeg_bytes=f"jpg-{frame_counter['n']}-{q}".encode("ascii"))

    view_agent = PosixDesktopAgent(
        ws=ws_view,
        mode="view",
        platform_name="linux",
        environ={"DISPLAY": ":0"},
        physical_size=(2000, 1000),
        capture_fn=fake_capture,
        input_injector=injector,
    )
    view_agent.run(max_frames=2)
    assert injected_cmds == []
    assert ws_view.texts[0]["type"] == "hello"
    first_frame = unpack_ahrf_frame(ws_view.binaries[0])
    second_frame = unpack_ahrf_frame(ws_view.binaries[1])
    assert first_frame["kind"] == KIND_KEYFRAME_FULL
    assert (first_frame["screen_w"], first_frame["screen_h"]) == (2000, 1000)
    # Second frame switched to `smooth` (0.65x -> 1300x650)!
    assert (second_frame["screen_w"], second_frame["screen_h"]) == (1300, 650)

    # Control mode: normalized nx=0.5, ny=0.5 maps accurately to physical (1000, 500) even in smooth mode!
    ws_ctrl = FakeWs(
        [
            {"type": "quality_mode", "mode": "smooth"},
            {"type": "client_profile", "full_frame_tiles": True},
            {"type": "mouse_button", "nx": 0.5, "ny": 0.5, "button": "left", "action": "click"},
        ]
    )
    ctrl_agent = PosixDesktopAgent(
        ws=ws_ctrl,
        mode="control",
        platform_name="linux",
        environ={"DISPLAY": ":0"},
        physical_size=(2001, 1001),
        capture_fn=fake_capture,
        input_injector=injector,
    )
    ctrl_agent.run(max_frames=1)
    assert ["xdotool", "mousemove", "1000", "500"] in injected_cmds
    assert ["xdotool", "click", "1"] in injected_cmds


def test_ws_relay_validates_quality_mode_and_client_profile(client: TestClient) -> None:
    owner = bootstrap_owner(client)
    owner_h = auth_headers(owner)
    worker = create_worker(client, "win-qmode")
    worker_headers = {"Authorization": f"Bearer {worker['worker_token']}"}
    assert client.post("/api/remote-assist/step-up", headers=owner_h, json={"password": PASSWORD}).status_code == 200
    sess = client.post(
        "/api/remote-assist/sessions",
        headers=owner_h,
        json={"worker_id": "win-qmode", "mode": "unattended"},
    ).json()
    sid = sess["assist_session_id"]
    c_tok = client.post(f"/api/remote-assist/sessions/{sid}/ws-ticket", headers=owner_h).json()
    w_tok = client.post(
        f"/api/worker/remote-assist/{sid}/ws-ticket",
        headers=worker_headers,
    ).json()

    with (
        client.websocket_connect(
            f"{w_tok['ws_path']}?role=worker&ticket={w_tok['ticket']}"
        ) as worker_ws,
        client.websocket_connect(
            f"{c_tok['ws_path']}?role=client&ticket={c_tok['ticket']}"
        ) as client_ws,
    ):
        assert worker_ws.receive_json() == {"type": "request_keyframe"}
        # Invalid quality_mode must be dropped by API relay!
        client_ws.send_json({"type": "quality_mode", "mode": "ultra_4k"})
        client_ws.send_json({"type": "client_profile", "full_frame_tiles": "not-a-bool"})
        # Valid quality_mode and client_profile must be forwarded cleanly!
        client_ws.send_json({"type": "quality_mode", "mode": "smooth"})
        client_ws.send_json({"type": "client_profile", "client": "mobile-native", "full_frame_tiles": True})

        assert worker_ws.receive_json() == {"type": "quality_mode", "mode": "smooth"}
        assert worker_ws.receive_json() == {
            "type": "client_profile",
            "full_frame_tiles": True,
            "client": "mobile-native",
        }


def test_file_drop_requires_standby_ws_and_zero_split_multipart_view(client: TestClient) -> None:
    from app.routers.remote_assist import _parse_multipart_file_payload

    # [MEDIUM-5] Zero-split multipart parser returns memoryview into bytearray without splitting copies
    boundary = b"----AgentHubZeroSplitBoundary99"
    raw_mp = bytearray(
        b"------AgentHubZeroSplitBoundary99\r\n"
        b'Content-Disposition: form-data; name="file_name"\r\n\r\n'
        b"diag-bundle.bin\r\n"
        b"------AgentHubZeroSplitBoundary99\r\n"
        b'Content-Disposition: form-data; name="file"; filename="ignored.bin"\r\n'
        b"Content-Type: application/octet-stream\r\n\r\n"
        b"\x00\x01\r\n--inner--\r\n\xff"
        b"\r\n------AgentHubZeroSplitBoundary99--\r\n"
    )
    fname, fview = _parse_multipart_file_payload(raw_mp, boundary)
    try:
        assert fname == "diag-bundle.bin"
        assert isinstance(fview, memoryview)
        assert bytes(fview) == b"\x00\x01\r\n--inner--\r\n\xff"
    finally:
        fview.release()

    # [BLOCKING-4] Active room.worker WS alone MUST NOT be used for file drop; standby offline -> 503!
    owner = bootstrap_owner(client)
    owner_h = auth_headers(owner)
    worker = create_worker(client, "win-standby-only")
    worker_headers = {"Authorization": f"Bearer {worker['worker_token']}"}
    assert (
        client.post("/api/remote-assist/step-up", headers=owner_h, json={"password": PASSWORD}).status_code
        == 200
    )
    sess = client.post(
        "/api/remote-assist/sessions",
        headers=owner_h,
        json={"worker_id": "win-standby-only", "mode": "unattended"},
    ).json()
    sid = sess["assist_session_id"]
    w_tok = client.post(
        f"/api/worker/remote-assist/{sid}/ws-ticket",
        headers=worker_headers,
    ).json()

    with client.websocket_connect(
        f"{w_tok['ws_path']}?role=worker&ticket={w_tok['ticket']}"
    ) as _room_worker_ws:
        drop_without_standby = client.post(
            f"/api/remote-assist/sessions/{sid}/files",
            headers={**owner_h, "X-File-Name": "probe.txt"},
            content=b"hello-standby-only",
        )
        assert drop_without_standby.status_code == 503, drop_without_standby.text
        assert drop_without_standby.json()["detail"]["code"] == "REMOTE_ASSIST_WORKER_OFFLINE"





