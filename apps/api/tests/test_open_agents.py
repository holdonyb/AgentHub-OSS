from __future__ import annotations

import socket as stdlib_socket
import threading
import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.deps import CSRF_COOKIE, SESSION_COOKIE
from app.core.json import loads_json
from app.core.security import hash_token
from app.factory import create_app
from app.models import SettingEntry, SessionToken, SpaceMembership, User, utcnow
from conftest import auth_headers, bootstrap_owner, login


@pytest.fixture()
def aoap_client(tmp_path, monkeypatch) -> TestClient:
    db_path = tmp_path / "open-agents-v140.db"
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", f"sqlite+pysqlite:///{db_path.as_posix()}")
    monkeypatch.setenv("AGENTHUB_BOOTSTRAP_TOKEN", "bootstrap-test-token")
    monkeypatch.setenv("AGENTHUB_WORKER_REGISTRATION_TOKEN", "worker-register-test-token")
    monkeypatch.setenv("AGENTHUB_COOKIE_SECURE", "false")
    monkeypatch.setenv("AGENTHUB_RATE_LIMIT_ENABLED", "false")

    app = create_app()
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.state.db_engine.dispose()


def _parse_sse_events(raw_body: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for frame in raw_body.replace("\r\n", "\n").split("\n\n"):
        if not frame.strip():
            continue
        ev_name = "message"
        data_lines: list[str] = []
        for line in frame.split("\n"):
            if line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            events.append((ev_name, loads_json("\n".join(data_lines), {})))
    return events


def test_open_agent_connector_sse_stream_zero_sqlite_lock_and_json_fallback(
    aoap_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    boot = bootstrap_owner(aoap_client)
    space_id = boot["space"]["space_id"]
    owner = login(aoap_client)
    headers = auth_headers(owner)

    monkeypatch.setattr(
        stdlib_socket,
        "getaddrinfo",
        lambda _h, port, **_kw: [(stdlib_socket.AF_INET, stdlib_socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )

    conn_resp = aoap_client.post(
        "/api/open-agents/v1/connectors",
        headers=headers,
        json={
            "connector_id": "sse-gw",
            "display_name": "SSE Gateway",
            "transport": "openai-chat",
            "endpoint_url": "https://sse-gw.example.org/v1",
            "default_model": "deepseek-v3",
            "api_key": "sk-sse-secret",
        },
    )
    assert conn_resp.status_code == 200, conn_resp.text

    json_conn = aoap_client.post(
        "/api/open-agents/v1/connectors",
        headers=headers,
        json={
            "connector_id": "webhook-gw",
            "display_name": "Webhook Bot",
            "transport": "webhook",
            "endpoint_url": "https://webhook.example.org/hook",
        },
    )
    assert json_conn.status_code == 200, json_conn.text

    captured_requests: list[httpx.Request] = []
    concurrent_sqlite_write_ok = {"committed": False}
    real_httpx_client = httpx.Client

    class _MockSseByteStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b'data: {"choices":[{"delta":{"content":"Hello "}}]}\n\n'
            # While the outbound network stream is mid-flight, perform an independent SQLite write
            # on a separate connection/thread to prove zero SQLite write lock is held!
            def _writer() -> None:
                with aoap_client.app.state.SessionLocal() as side_db:
                    now = utcnow()
                    side_db.add(
                        SettingEntry(
                            scope_type="space",
                            scope_id=space_id,
                            key="concurrent_probe_during_sse",
                            value_json='{"ok":true}',
                            created_at=now,
                            updated_at=now,
                        )
                    )
                    side_db.commit()
                    concurrent_sqlite_write_ok["committed"] = True

            worker_thread = threading.Thread(target=_writer)
            worker_thread.start()
            worker_thread.join(timeout=5.0)
            assert not worker_thread.is_alive(), "SQLite write blocked during outbound SSE stream!"

            yield b'data: {"choices":[{"delta":{"content":"AOAP v1!"}}]}\n\n'
            yield b"data: [DONE]\n\n"

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        if request.headers.get("Host") == "webhook.example.org":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                json={"reply": "Single JSON chunk reply"},
            )
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_MockSseByteStream(),
        )

    monkeypatch.setattr(
        "app.routers.open_agents.httpx.Client",
        lambda **kwargs: real_httpx_client(
            transport=httpx.MockTransport(_mock_handler),
            follow_redirects=kwargs.get("follow_redirects", False),
            trust_env=kwargs.get("trust_env", False),
            timeout=kwargs.get("timeout", 30.0),
        ),
    )

    with aoap_client.stream(
        "POST",
        "/api/open-agents/v1/connectors/sse-gw/turns/stream",
        headers=headers,
        json={"prompt": "Stream test prompt", "title": "Live Stream Session"},
    ) as stream_resp:
        assert stream_resp.status_code == 200
        assert stream_resp.headers["content-type"].startswith("text/event-stream")
        raw_sse = stream_resp.read().decode("utf-8")

    assert concurrent_sqlite_write_ok["committed"] is True
    assert len(captured_requests) == 1
    assert captured_requests[0].url.host == "93.184.216.34"
    assert captured_requests[0].headers["Host"] == "sse-gw.example.org"
    assert captured_requests[0].headers["Authorization"] == "Bearer sk-sse-secret"
    assert captured_requests[0].extensions.get("sni_hostname") == "sse-gw.example.org"

    events = _parse_sse_events(raw_sse)
    deltas = [payload["text"] for name, payload in events if name == "delta"]
    assert deltas == ["Hello ", "AOAP v1!"]
    done_events = [payload for name, payload in events if name == "done"]
    assert len(done_events) == 1
    created_sid = done_events[0]["session_id"]
    assert done_events[0]["text"] == "Hello AOAP v1!"
    assert done_events[0]["timeline_item"]["text"] == "Hello AOAP v1!"

    # Verify timeline & session summary persisted in DB
    tl = aoap_client.get(f"/api/sessions/{created_sid}/timeline", headers=headers).json()["items"]
    assert [(item["role"], item["text"]) for item in tl] == [
        ("user", "Stream test prompt"),
        ("assistant", "Hello AOAP v1!"),
    ]

    # Verify non-SSE JSON endpoint yields single delta + done
    json_stream = aoap_client.post(
        "/api/open-agents/v1/connectors/webhook-gw/turns/stream",
        headers=headers,
        json={"prompt": "Ping webhook"},
    )
    assert json_stream.status_code == 200
    json_events = _parse_sse_events(json_stream.text)
    assert [name for name, _ in json_events] == ["delta", "done"]
    assert json_events[0][1]["text"] == "Single JSON chunk reply"


def test_open_agent_connector_scoped_readonly_workspace_context_authorization(
    aoap_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    boot = bootstrap_owner(aoap_client)
    space_id = boot["space"]["space_id"]
    owner = login(aoap_client)
    headers = auth_headers(owner)

    # Register worker with explicit allowed workspace root E:/work/AllowedRepo
    reg = aoap_client.post(
        "/api/workers/register",
        headers={"Authorization": "Bearer worker-register-test-token"},
        json={
            "worker_id": "win-ws-ctx",
            "machine_name": "WS-Node",
            "os": "windows",
            "reachable_backends": ["codex"],
            "workspace_roots": ["E:/work/AllowedRepo"],
        },
    )
    assert reg.status_code == 200, reg.text

    monkeypatch.setattr(
        stdlib_socket,
        "getaddrinfo",
        lambda _h, port, **_kw: [(stdlib_socket.AF_INET, stdlib_socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )
    assert (
        aoap_client.post(
            "/api/open-agents/v1/connectors",
            headers=headers,
            json={
                "connector_id": "ctx-gw",
                "display_name": "Context Gateway",
                "transport": "http-sse",
                "endpoint_url": "https://ctx-gw.example.org/aoap",
            },
        ).status_code
        == 200
    )

    outbound_bodies: list[dict] = []
    real_httpx_client = httpx.Client

    def _capture_handler(req: httpx.Request) -> httpx.Response:
        outbound_bodies.append(loads_json(req.content.decode("utf-8"), {}))
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=b'data: {"type":"delta","text":"Scoped OK"}\n\n',
        )

    monkeypatch.setattr(
        "app.routers.open_agents.httpx.Client",
        lambda **kwargs: real_httpx_client(
            transport=httpx.MockTransport(_capture_handler),
            follow_redirects=kwargs.get("follow_redirects", False),
            trust_env=kwargs.get("trust_env", False),
        ),
    )

    # 1. Authorized worker + allowed workspace_root injects ONLY safe metadata (project_name, workspace_root)
    ok_resp = aoap_client.post(
        "/api/open-agents/v1/connectors/ctx-gw/turns/stream",
        headers=headers,
        json={
            "prompt": "Summarize workspace",
            "workspace_context": {
                "worker_id": "win-ws-ctx",
                "workspace_root": "E:/work/AllowedRepo/packages/core",
            },
        },
    )
    assert ok_resp.status_code == 200, ok_resp.text
    assert len(outbound_bodies) == 1
    assert outbound_bodies[0]["system_context"] == {
        "workspace": {
            "project_name": "core",
            "workspace_root": "E:/work/AllowedRepo/packages/core",
        }
    }
    assert "worker_id" not in str(outbound_bodies[0]["system_context"])

    # 2. Unregistered workspace_root on that worker -> 403 RESOURCE_ACCESS_DENIED
    outside_root = aoap_client.post(
        "/api/open-agents/v1/connectors/ctx-gw/turns/stream",
        headers=headers,
        json={
            "prompt": "Read secret folder",
            "workspace_context": {
                "worker_id": "win-ws-ctx",
                "workspace_root": "E:/work/ForbiddenSecretRepo",
            },
        },
    )
    assert outside_root.status_code == 403
    assert outside_root.json()["detail"]["code"] == "RESOURCE_ACCESS_DENIED"

    # 3. Path traversal in workspace_root -> 403 RESOURCE_ACCESS_DENIED
    traversal = aoap_client.post(
        "/api/open-agents/v1/connectors/ctx-gw/turns/stream",
        headers=headers,
        json={
            "prompt": "Traverse",
            "workspace_context": {
                "worker_id": "win-ws-ctx",
                "workspace_root": "E:/work/AllowedRepo/../ForbiddenSecretRepo",
            },
        },
    )
    assert traversal.status_code == 403

    # 4. Operator member WITHOUT file.read grant on win-ws-ctx -> 403 RESOURCE_ACCESS_DENIED
    with aoap_client.app.state.SessionLocal() as db:
        member = User(
            id="usr-no-file-read",
            email="nofileread@example.com",
            password_hash="unused",
            role="operator",
        )
        db.add(member)
        db.flush()
        db.add(SpaceMembership(space_id=space_id, user_id=member.id, role="operator"))
        db.add(
            SessionToken(
                user_id=member.id,
                token_hash=hash_token("nfr-sess"),
                csrf_hash=hash_token("nfr-csrf"),
            )
        )
        db.commit()

    member_client = TestClient(aoap_client.app)
    member_client.cookies.set(SESSION_COOKIE, "nfr-sess")
    member_client.cookies.set(CSRF_COOKIE, "nfr-csrf")
    member_headers = {"X-CSRF-Token": "nfr-csrf", "X-AgentHub-Space": space_id}

    denied_member = member_client.post(
        "/api/open-agents/v1/connectors/ctx-gw/turns/stream",
        headers=member_headers,
        json={
            "prompt": "Unauthorized worker read",
            "workspace_context": {
                "worker_id": "win-ws-ctx",
                "workspace_root": "E:/work/AllowedRepo",
            },
        },
    )
    assert denied_member.status_code == 403
    assert denied_member.json()["detail"]["code"] == "RESOURCE_ACCESS_DENIED"


def test_open_agent_connector_backend_match_subagent_ceiling_single_turn_commit_and_stream_bounds(
    aoap_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    boot = bootstrap_owner(aoap_client)
    space_id = boot["space"]["space_id"]
    owner = login(aoap_client)
    headers = auth_headers(owner)

    monkeypatch.setattr(
        stdlib_socket,
        "getaddrinfo",
        lambda _h, port, **_kw: [(stdlib_socket.AF_INET, stdlib_socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )

    for cid, bid in (("alpha-gw", "open:alpha-gw"), ("beta-gw", "open:beta-gw")):
        resp = aoap_client.post(
            "/api/open-agents/v1/connectors",
            headers=headers,
            json={
                "connector_id": cid,
                "backend_id": bid,
                "display_name": cid,
                "transport": "http-sse",
                "endpoint_url": f"https://{cid}.example.org/aoap",
            },
        )
        assert resp.status_code == 200, resp.text

    pat = aoap_client.post(
        "/api/tokens",
        headers=headers,
        json={"name": "aoap-pat", "scopes": ["sessions:write"]},
    ).json()["token"]
    pat_headers = {"Authorization": f"Bearer {pat}"}

    # Push a read-only open-ingest session on a backend without a connector + a primary/subagent pair on alpha-gw
    assert (
        aoap_client.post(
            "/api/open-agents/v1/ingest",
            headers=pat_headers,
            json={
                "session_id": "ro-ingest-1",
                "backend": "open:readonly-ci",
                "title": "Read-Only CI Session",
            },
        ).status_code
        == 200
    )
    assert (
        aoap_client.post(
            "/api/open-agents/v1/ingest",
            headers=pat_headers,
            json={
                "session_id": "alpha-pri-1",
                "backend": "open:alpha-gw",
                "title": "Alpha Primary",
                "session_role": "primary",
            },
        ).status_code
        == 200
    )
    assert (
        aoap_client.post(
            "/api/open-agents/v1/ingest",
            headers=pat_headers,
            json={
                "session_id": "alpha-sub-1",
                "backend": "open:alpha-gw",
                "title": "Alpha Subagent",
                "session_role": "subagent",
                "parent_session_id": "alpha-pri-1",
                "subagent_role": "implementer",
            },
        ).status_code
        == 200
    )

    # [BLOCKING-1] Cross-backend & read-only open-ingest session hijack rejected with 409 SESSION_BACKEND_MISMATCH
    for wrong_sid in ("ro-ingest-1", "alpha-pri-1"):
        mismatch = aoap_client.post(
            "/api/open-agents/v1/connectors/beta-gw/turns/stream",
            headers=headers,
            json={"prompt": "Hijack attempt", "session_id": wrong_sid},
        )
        assert mismatch.status_code == 409, mismatch.text
        assert mismatch.json()["detail"]["code"] == "SESSION_BACKEND_MISMATCH"

    # [BLOCKING-1] Subagent ceiling enforced on /turns/stream before merging/clamping controls
    assert (
        aoap_client.post(
            "/api/secrets",
            headers=headers,
            json={"name": "AOAP_SEC", "value": "secret-val"},
        ).status_code
        == 200
    )
    assert (
        aoap_client.post(
            "/api/sessions/alpha-pri-1/subagent-approvals",
            headers=headers,
            json={"subagent_session_id": "alpha-sub-1", "scope": "single_turn"},
        ).status_code
        == 200
    )
    for forbidden_ctrl in (
        {"secret_refs": ["AOAP_SEC"]},
        {"yolo": True},
        {"permission_mode": "bypassPermissions"},
        {"sandbox_mode": "danger-full-access"},
    ):
        esc = aoap_client.post(
            "/api/open-agents/v1/connectors/alpha-gw/turns/stream",
            headers=headers,
            json={
                "prompt": "Try escalate",
                "session_id": "alpha-sub-1",
                "reply_mode": "plan",
                "controls": forbidden_ctrl,
            },
        )
        assert esc.status_code == 403, (forbidden_ctrl, esc.text)
        assert esc.json()["detail"]["code"] == "SUBAGENT_PRIVILEGE_ESCALATION_FORBIDDEN"

    # [BLOCKING-2] single_turn approval is consumed & committed BEFORE outbound SSE stream opens,
    # so disconnecting mid-stream cannot replay the single_turn approval!
    real_httpx_client = httpx.Client
    closed_tracker = {"response_closed": 0}
    closed_event = threading.Event()

    class _InterruptibleStream(httpx.SyncByteStream):
        def __iter__(self):
            # Verify DB already committed remaining_turns == 0 while stream is in flight!
            with aoap_client.app.state.SessionLocal() as check_db:
                from app.models import AgentSession

                sub_row = (
                    check_db.query(AgentSession)
                    .filter(AgentSession.session_id == "alpha-sub-1")
                    .one()
                )
                meta = loads_json(sub_row.metadata_json, {})
                assert meta["subagent_bubble_approval"]["remaining_turns"] == 0
            yield b'data: {"type":"delta","text":"First chunk"}\n\n'
            yield b'data: {"type":"delta","text":"Second chunk"}\n\n'

        def close(self) -> None:
            closed_tracker["response_closed"] += 1
            closed_event.set()

    monkeypatch.setattr(
        "app.routers.open_agents.httpx.Client",
        lambda **kwargs: real_httpx_client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    stream=_InterruptibleStream(),
                )
            ),
            follow_redirects=kwargs.get("follow_redirects", False),
            trust_env=kwargs.get("trust_env", False),
        ),
    )

    with aoap_client.stream(
        "POST",
        "/api/open-agents/v1/connectors/alpha-gw/turns/stream",
        headers=headers,
        json={"prompt": "Approved single turn", "session_id": "alpha-sub-1"},
    ) as stream_resp:
        assert stream_resp.status_code == 200
        first_line = next(stream_resp.iter_lines())
        assert "event: delta" in first_line
        # Disconnect early before reading remaining chunks!

    assert closed_event.wait(timeout=3.0)
    assert closed_tracker["response_closed"] >= 1

    replay = aoap_client.post(
        "/api/open-agents/v1/connectors/alpha-gw/turns/stream",
        headers=headers,
        json={"prompt": "Replay after disconnect", "session_id": "alpha-sub-1"},
    )
    assert replay.status_code == 409
    assert replay.json()["detail"]["code"] == "SUBAGENT_DIRECT_MUTATION_FORBIDDEN"

    # [MEDIUM-3] > 2 MiB upstream response capped in both non-streaming and streaming connector turns
    oversized_chunk = b"x" * (1024 * 1024 + 512)

    class _OversizedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"data: " + oversized_chunk + b"\n\n"
            yield b"data: " + oversized_chunk + b"\n\n"

    monkeypatch.setattr(
        "app.routers.open_agents.httpx.Client",
        lambda **kwargs: real_httpx_client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    stream=_OversizedStream(),
                )
            ),
            follow_redirects=kwargs.get("follow_redirects", False),
            trust_env=kwargs.get("trust_env", False),
        ),
    )

    non_stream_big = aoap_client.post(
        "/api/sessions/alpha-pri-1/input",
        headers=headers,
        json={"prompt": "Trigger >2MiB non-stream"},
    )
    assert non_stream_big.status_code == 502
    assert non_stream_big.json()["detail"]["code"] == "OPEN_AGENT_RESPONSE_TOO_LARGE"

    stream_big = aoap_client.post(
        "/api/open-agents/v1/connectors/alpha-gw/turns/stream",
        headers=headers,
        json={"prompt": "Trigger >2MiB stream"},
    )
    assert stream_big.status_code == 200
    big_events = _parse_sse_events(stream_big.text)
    assert any(
        name == "error" and payload.get("code") == "OPEN_AGENT_RESPONSE_TOO_LARGE"
        for name, payload in big_events
    )
    assert not any(name == "done" for name, _ in big_events)

    # [MEDIUM-3] Mid-stream HTTPException during write_db persistence yields SSE error frame instead of crashing ASGI
    with aoap_client.app.state.SessionLocal() as db:
        op_user = User(
            id="usr-midstream-revoke",
            email="midstream@example.com",
            password_hash="unused",
            role="operator",
        )
        db.add(op_user)
        db.flush()
        db.add(SpaceMembership(space_id=space_id, user_id=op_user.id, role="operator"))
        db.add(
            SessionToken(
                user_id=op_user.id,
                token_hash=hash_token("mid-sess"),
                csrf_hash=hash_token("mid-csrf"),
            )
        )
        db.commit()

    class _RevokeDuringStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b'data: {"type":"delta","text":"Before revoke"}\n\n'
            with aoap_client.app.state.SessionLocal() as side_db:
                side_db.query(SpaceMembership).filter(
                    SpaceMembership.space_id == space_id,
                    SpaceMembership.user_id == "usr-midstream-revoke",
                ).delete()
                side_db.commit()

    monkeypatch.setattr(
        "app.routers.open_agents.httpx.Client",
        lambda **kwargs: real_httpx_client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    stream=_RevokeDuringStream(),
                )
            ),
            follow_redirects=kwargs.get("follow_redirects", False),
            trust_env=kwargs.get("trust_env", False),
        ),
    )

    op_client = TestClient(aoap_client.app)
    op_client.cookies.set(SESSION_COOKIE, "mid-sess")
    op_client.cookies.set(CSRF_COOKIE, "mid-csrf")
    op_headers = {"X-CSRF-Token": "mid-csrf", "X-AgentHub-Space": space_id}

    revoked_stream = op_client.post(
        "/api/open-agents/v1/connectors/alpha-gw/turns/stream",
        headers=op_headers,
        json={"prompt": "Revoke me mid-stream"},
    )
    assert revoked_stream.status_code == 200
    revoked_events = _parse_sse_events(revoked_stream.text)
    assert [name for name, _ in revoked_events] == ["delta", "error"]
    assert revoked_events[-1][1]["code"]

