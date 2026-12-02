from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import threading

import pytest

from agenthub_worker.ahrf_protocol import (
    CODEC_JPEG,
    CODEC_PNG,
    FLAG_CURSOR_VISIBLE,
    FLAG_INPUT_ENABLED,
    FLAG_IS_SECURE_DESKTOP,
    KIND_CURSOR_ONLY,
    KIND_DIRTY_TILES,
    KIND_KEYFRAME_FULL,
    KIND_LOSSLESS_POLISH,
    AhrfTile,
    is_control_event_allowed,
    pack_ahrf_frame,
    unpack_ahrf_frame,
)
from agenthub_worker.remote_assist import ensure_windows_desktop_agent_binary
from agenthub_worker.ws_client import connect_websocket, http_url_to_ws_url


def test_ahrf_protocol_round_trip_all_frame_kinds() -> None:
    tiles = [
        AhrfTile(x=0, y=0, w=320, h=200, codec=CODEC_JPEG, payload=b"\xff\xd8\xff\xd9"),
        AhrfTile(x=320, y=200, w=120, h=80, codec=CODEC_PNG, payload=b"\x89PNG\r\n\x1a\n"),
    ]
    raw = pack_ahrf_frame(
        kind=KIND_DIRTY_TILES,
        flags=FLAG_CURSOR_VISIBLE | FLAG_INPUT_ENABLED,
        monitor_index=1,
        frame_seq=42,
        screen_w=2560,
        screen_h=1600,
        cursor_x=1280,
        cursor_y=800,
        capture_ts_ms=987654,
        tiles=tiles,
    )
    parsed = unpack_ahrf_frame(raw)
    assert parsed["version"] == 1
    assert parsed["kind"] == KIND_DIRTY_TILES
    assert parsed["monitor_index"] == 1
    assert parsed["frame_seq"] == 42
    assert parsed["screen_w"] == 2560
    assert parsed["screen_h"] == 1600
    assert parsed["cursor_x"] == 1280
    assert parsed["cursor_y"] == 800
    assert parsed["capture_ts_ms"] == 987654
    assert len(parsed["tiles"]) == 2
    assert parsed["tiles"][0]["codec"] == CODEC_JPEG
    assert parsed["tiles"][1]["codec"] == CODEC_PNG

    cursor_pkt = pack_ahrf_frame(
        kind=KIND_CURSOR_ONLY,
        flags=FLAG_CURSOR_VISIBLE,
        monitor_index=0,
        frame_seq=43,
        screen_w=1920,
        screen_h=1080,
        cursor_x=10,
        cursor_y=20,
        capture_ts_ms=1000,
    )
    assert len(cursor_pkt) == 26
    assert unpack_ahrf_frame(cursor_pkt)["kind"] == KIND_CURSOR_ONLY

    polish_pkt = pack_ahrf_frame(
        kind=KIND_LOSSLESS_POLISH,
        flags=FLAG_IS_SECURE_DESKTOP,
        monitor_index=0,
        frame_seq=44,
        screen_w=1920,
        screen_h=1080,
        tiles=[AhrfTile(x=0, y=0, w=64, h=64, codec=CODEC_PNG, payload=b"png")],
    )
    assert unpack_ahrf_frame(polish_pkt)["kind"] == KIND_LOSSLESS_POLISH


def test_worker_control_event_firewall() -> None:
    assert is_control_event_allowed(
        {"type": "pointer_laser", "nx": 0.5, "ny": 0.5},
        mode="view",
        is_secure_desktop=False,
        clipboard_enabled=False,
    )
    assert is_control_event_allowed(
        {"type": "set_quality", "profile": "sharp_text"},
        mode="view",
        is_secure_desktop=False,
        clipboard_enabled=False,
    )
    assert not is_control_event_allowed(
        {"type": "mouse_button", "button": "left", "action": "down"},
        mode="view",
        is_secure_desktop=False,
        clipboard_enabled=True,
    )
    assert not is_control_event_allowed(
        {"type": "clipboard_get"},
        mode="unattended",
        is_secure_desktop=True,
        clipboard_enabled=True,
    )
    assert is_control_event_allowed(
        {"type": "clipboard_get"},
        mode="unattended",
        is_secure_desktop=False,
        clipboard_enabled=True,
    )


def test_stdlib_ws_client_rfc6455_round_trip() -> None:
    assert http_url_to_ws_url("https://agenthub.example.test", "/api/worker/remote-assist/standby") == (
        "wss://agenthub.example.test/api/worker/remote-assist/standby"
    )

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]

    def run_echo_server() -> None:
        conn, _ = server.accept()
        with conn:
            req = b""
            while b"\r\n\r\n" not in req:
                req += conn.recv(4096)
            key = ""
            for line in req.decode("utf-8").split("\r\n"):
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            accept = base64.b64encode(
                hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
            ).decode("ascii")
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii")
            )
            # Read 1 masked text frame & echo unmasked binary frame
            hdr = conn.recv(2)
            length = hdr[1] & 0x7F
            mask = conn.recv(4)
            masked = conn.recv(length)
            unmasked = bytes(masked[i] ^ mask[i % 4] for i in range(length))
            reply = b"echo:" + unmasked
            conn.sendall(bytes([0x82, len(reply)]) + reply)
            conn.sendall(bytes([0x88, 2]) + struct.pack(">H", 1000))

    thread = threading.Thread(target=run_echo_server, daemon=True)
    thread.start()
    try:
        ws = connect_websocket(f"ws://127.0.0.1:{port}/test", connect_timeout=5.0)
        try:
            ws.send_text("hello")
            kind, payload = ws.recv(timeout=5.0)
            assert kind == "binary"
            assert payload == b"echo:hello"
        finally:
            ws.close()
    finally:
        server.close()
        thread.join(timeout=3.0)


@pytest.mark.skipif(os.name != "nt", reason="Windows native desktop helper test")
def test_windows_desktop_helper_compiles_and_captures_ahrf(tmp_path: Path) -> None:
    from agenthub_worker.remote_assist import _repo_root, _windows_csc_path

    exe = ensure_windows_desktop_agent_binary(tmp_path)
    assert exe.is_file()
    res = subprocess.run([str(exe), "--self-test"], capture_output=True, text=True, timeout=20, check=True)
    info = json.loads(res.stdout.strip())
    assert info["ok"] is True
    assert info["primary_width"] > 0 and info["primary_height"] > 0
    assert info["ahrf_bytes"] > 26
    assert info["identical_diff_mask"] == 0

    csc = _windows_csc_path()
    assert csc is not None
    svc_cs = _repo_root() / "workers" / "local-windows" / "agenthub_windows_worker" / "native" / "AgentHubRemoteService.cs"
    svc_exe = tmp_path / "AgentHubRemoteService.exe"
    svc_build = subprocess.run(
        [
            str(csc),
            "/nologo",
            "/optimize+",
            "/target:exe",
            "/r:System.dll",
            "/r:System.Core.dll",
            "/r:System.ServiceProcess.dll",
            "/r:System.Web.Extensions.dll",
            f"/out:{svc_exe}",
            str(svc_cs),
        ],
        capture_output=True,
        text=True,
        encoding="mbcs",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert svc_build.returncode == 0, f"{svc_build.stdout}\n{svc_build.stderr}"
    svc_check = subprocess.run([str(svc_exe), "--compile-check"], capture_output=True, text=True, timeout=10, check=True)
    assert json.loads(svc_check.stdout.strip())["ok"] is True


@pytest.mark.skipif(os.name != "nt", reason="Windows live relay screen-share test")
def test_windows_live_loopback_relay_keyframe_and_polish(tmp_path: Path) -> None:
    import secrets
    import time
    import httpx
    import uvicorn
    from app.core.config import Settings
    from app.core.database import reset_database
    from app.factory import create_app

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    base_url = f"http://127.0.0.1:{port}"
    boot_tok = secrets.token_urlsafe(24)
    reg_tok = secrets.token_urlsafe(24)
    pwd = "StrongPassword!2026#RA"

    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'e2e.db').as_posix()}",
        bootstrap_token=boot_tok,
        worker_registration_token=reg_tok,
        cookie_secure=False,
        cors_origins=[base_url],
        file_transfer_dir=str(tmp_path / "xfers"),
    )
    app = create_app(settings)
    reset_database(app.state.db_engine)

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()

    for _ in range(50):
        try:
            if httpx.get(f"{base_url}/healthz", timeout=1.0).status_code == 200:
                break
        except Exception:
            time.sleep(0.1)

    try:
        with httpx.Client(base_url=base_url, trust_env=False, timeout=10.0) as client:
            boot = client.post(
                "/api/auth/bootstrap",
                json={"bootstrap_token": boot_tok, "email": "owner@example.com", "password": pwd},
            )
            assert boot.status_code == 200, boot.text
            auth = boot.json()
            headers = {"X-CSRF-Token": auth["csrf_token"], "X-AgentHub-Space": auth["space"]["space_id"]}

            enr = client.post("/api/worker-enrollments", headers=headers, json={"label": "win-e2e"})
            assert enr.status_code == 200, enr.text
            w_res = client.post(
                "/api/worker/enroll",
                json={
                    "enrollment_token": enr.json()["enrollment_token"],
                    "worker_id": "win-e2e",
                    "machine_name": "win-e2e",
                    "os": "windows",
                    "connection_mode": "public_relay",
                    "reachable_backends": ["codex"],
                    "workspace_roots": ["E:/Work"],
                    "capabilities": {"codex": True, "remote_assist_v1": True, "remote_desktop_v1": True},
                },
            )
            assert w_res.status_code == 200, w_res.text
            worker_token = w_res.json()["worker_token"]

            assert client.post("/api/remote-assist/step-up", headers=headers, json={"password": pwd}).status_code == 200
            sess = client.post(
                "/api/remote-assist/sessions",
                headers=headers,
                json={"worker_id": "win-e2e", "mode": "unattended", "ttl_minutes": 15},
            )
            assert sess.status_code == 200, sess.text
            sid = sess.json()["assist_session_id"]

            c_tok = client.post(f"/api/remote-assist/sessions/{sid}/ws-ticket", headers=headers).json()["ticket"]
            w_tok = client.post(
                f"/api/worker/remote-assist/{sid}/ws-ticket",
                headers={"Authorization": f"Bearer {worker_token}"},
            ).json()["ticket"]

            exe = ensure_windows_desktop_agent_binary(tmp_path)
            c_ws = connect_websocket(
                f"ws://127.0.0.1:{port}/api/remote-assist/ws/{sid}?role=client&ticket={c_tok}",
                headers={"Origin": base_url},
                connect_timeout=5.0,
            )
            proc = subprocess.Popen(
                [str(exe)],
                env={
                    **os.environ,
                    "AGENTHUB_ASSIST_WS_URL": f"ws://127.0.0.1:{port}/api/remote-assist/ws/{sid}?role=worker&ticket={w_tok}",
                    "AGENTHUB_ASSIST_MODE": "view",
                    "AGENTHUB_ASSIST_ACTOR": "owner@example.com",
                    "AGENTHUB_ASSIST_SHOW_BANNER": "0",
                    "AGENTHUB_ASSIST_TEST_PATTERN": "1",
                },
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                hello_seen = False
                keyframe_seen = False
                polish_seen = False
                deadline = time.monotonic() + 8.0
                seen_kinds: list[object] = []
                while time.monotonic() < deadline and not (hello_seen and keyframe_seen and polish_seen):
                    if proc.poll() is not None:
                        out_s, err_s = proc.communicate(timeout=2.0)
                        raise AssertionError(
                            f"DesktopAgent exited early rc={proc.returncode} stdout={out_s!r} stderr={err_s!r}"
                        )
                    try:
                        kind, payload = c_ws.recv(timeout=3.0)
                    except Exception as exc:
                        proc.kill()
                        out_s, err_s = proc.communicate(timeout=2.0)
                        raise AssertionError(
                            f"recv failed ({exc!r}) seen={seen_kinds} hello={hello_seen} kf={keyframe_seen} polish={polish_seen} stdout={out_s!r} stderr={err_s!r}"
                        ) from exc
                    if kind == "text" and isinstance(payload, str):
                        msg = json.loads(payload)
                        seen_kinds.append(("text", msg))
                        if msg.get("type") == "hello":
                            hello_seen = True
                    elif kind == "binary" and isinstance(payload, bytes):
                        parsed = unpack_ahrf_frame(payload)
                        seen_kinds.append(("bin", parsed["kind"], parsed["frame_seq"], len(payload)))
                        c_ws.send_text(
                            json.dumps(
                                {
                                    "type": "ack",
                                    "frame_seq": parsed["frame_seq"],
                                    "capture_ts_ms": parsed["capture_ts_ms"],
                                }
                            )
                        )
                        if parsed["kind"] == KIND_KEYFRAME_FULL:
                            keyframe_seen = True
                        elif parsed["kind"] == KIND_LOSSLESS_POLISH:
                            polish_seen = True

                assert hello_seen
                assert keyframe_seen
                assert polish_seen

                assert client.post(f"/api/remote-assist/sessions/{sid}/stop", headers=headers).status_code == 200
                proc.wait(timeout=4.0)
                c_ws.close()
            finally:
                if proc.poll() is None:
                    proc.kill()
    finally:
        server.should_exit = True
        server_thread.join(timeout=3.0)
        app.state.db_engine.dispose()

