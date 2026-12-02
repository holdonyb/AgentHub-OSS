"""On-demand Remote Assistance session supervisor for AgentHub workers."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import quote

from agenthub_worker.ahrf_protocol import (
    CODEC_JPEG,
    FLAG_CURSOR_VISIBLE,
    FLAG_INPUT_ENABLED,
    KIND_KEYFRAME_FULL,
    AhrfTile,
    pack_ahrf_frame,
)
from agenthub_worker.ws_client import WebSocketError, WebSocketTimeoutError, connect_websocket, http_url_to_ws_url


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _windows_csc_path() -> Path | None:
    windir = Path(os.environ.get("SystemRoot") or r"C:\Windows")
    for rel in (
        "Microsoft.NET/Framework64/v4.0.30319/csc.exe",
        "Microsoft.NET/Framework/v4.0.30319/csc.exe",
    ):
        candidate = windir / rel
        if candidate.is_file():
            return candidate
    found = shutil.which("csc.exe") or shutil.which("csc")
    return Path(found) if found else None


def ensure_windows_desktop_agent_binary(runtime_dir: Path) -> Path:
    source_dir = _repo_root() / "workers" / "local-windows" / "agenthub_windows_worker" / "native"
    sources = [
        source_dir / "NativeInterop.cs",
        source_dir / "InputAndUi.cs",
        source_dir / "DesktopAgentMain.cs",
    ]
    for src in sources:
        if not src.is_file():
            raise FileNotFoundError(f"Missing native desktop helper source: {src}")

    digest = hashlib.sha256()
    for src in sources:
        digest.update(src.read_bytes())
    short_hash = digest.hexdigest()[:12]

    bin_dir = runtime_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe_path = bin_dir / f"AgentHubDesktopAgent-{short_hash}.exe"
    if exe_path.is_file():
        return exe_path

    csc = _windows_csc_path()
    if csc is None:
        raise RuntimeError(".NET Framework csc.exe compiler is not available on this Windows host")

    tmp_exe = bin_dir / f".AgentHubDesktopAgent-{short_hash}.{os.getpid()}.exe"
    cmd = [
        str(csc),
        "/nologo",
        "/optimize+",
        "/unsafe",
        "/target:exe",
        "/r:System.dll",
        "/r:System.Core.dll",
        "/r:System.Drawing.dll",
        "/r:System.Windows.Forms.dll",
        "/r:System.Web.Extensions.dll",
        f"/out:{tmp_exe}",
        *(str(s) for s in sources),
    ]
    completed = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="mbcs",
        errors="replace",
        timeout=45,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if completed.returncode != 0 or not tmp_exe.is_file():
        tmp_exe.unlink(missing_ok=True)
        detail = (completed.stdout or "") + "\n" + (completed.stderr or "")
        raise RuntimeError(f"Failed to compile AgentHubDesktopAgent: {detail.strip()[:800]}")

    os.replace(tmp_exe, exe_path)
    return exe_path


def _sanitize_pipe_token(worker_id: str) -> str:
    cleaned = "".join(ch for ch in (worker_id or "default") if ch.isalnum() or ch in "-_")
    return cleaned or "default"


def _send_windows_bridge_command(worker_id: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    if os.name != "nt":
        return None
    pipe_path = rf"\\.\pipe\AgentHubRemoteBridge_{_sanitize_pipe_token(worker_id)}"
    try:
        with open(pipe_path, "r+b", buffering=0) as pipe:
            line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            pipe.write(line)
            chunks: list[bytes] = []
            while True:
                b = pipe.read(1)
                if not b or b == b"\n":
                    break
                chunks.append(b)
                if len(chunks) > 32768:
                    break
            if not chunks:
                return None
            parsed = json.loads(b"".join(chunks).decode("utf-8", errors="replace"))
            return parsed if isinstance(parsed, dict) else None
    except OSError:
        return None
    except ValueError:
        return None


def windows_system_bridge_ready(worker_id: str) -> bool:
    if os.name != "nt":
        return False
    res = _send_windows_bridge_command(worker_id, {"cmd": "ping"})
    return isinstance(res, dict) and res.get("ok") is True


class _ActiveSessionRunner:
    def __init__(self, session_id: str, stop_fn) -> None:
        self.session_id = session_id
        self._stop_fn = stop_fn
        self.stopped = False

    def stop(self) -> None:
        if self.stopped:
            return
        self.stopped = True
        try:
            self._stop_fn()
        except Exception:  # noqa: BLE001
            pass


class RemoteAssistSupervisor:
    """Manages on-demand screen sharing & troubleshooting sessions with zero idle capture processes."""

    def __init__(
        self,
        *,
        client: Any,
        worker_id: str,
        runtime_dir: Path,
        inference_only: bool = False,
    ) -> None:
        self.client = client
        self.worker_id = worker_id
        self.runtime_dir = runtime_dir
        self.inference_only = inference_only
        self._lock = threading.Lock()
        self._active: dict[str, _ActiveSessionRunner] = {}
        self._prompted_consent: set[str] = set()
        self._stop_event = threading.Event()
        self._standby_thread: threading.Thread | None = None
        self._standby_ws: Any = None

    def supported(self) -> bool:
        if self.inference_only:
            return False
        return callable(getattr(self.client, "issue_remote_assist_ws_ticket", None))

    def start(self) -> None:
        if not self.supported():
            return
        if self._standby_thread is not None and self._standby_thread.is_alive():
            return
        base_url = getattr(self.client, "base_url", "")
        token = getattr(self.client, "worker_token", "")
        if not isinstance(base_url, str) or not base_url.strip() or not isinstance(token, str) or not token.strip():
            return
        self._stop_event.clear()
        self._standby_thread = threading.Thread(
            target=self._standby_loop,
            name="agenthub-remote-assist-standby",
            daemon=True,
        )
        self._standby_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        ws = self._standby_ws
        if ws is not None:
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass
        if self._standby_thread is not None and self._standby_thread is not threading.current_thread():
            self._standby_thread.join(timeout=3.0)
        with self._lock:
            runners = list(self._active.values())
            self._active.clear()
        for runner in runners:
            runner.stop()

    def apply_directives(self, directives: Any) -> None:
        if not self.supported() or not isinstance(directives, list):
            return
        seen_active: set[str] = set()
        for item in directives:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("assist_session_id") or "").strip()
            state = str(item.get("state") or "").strip()
            if not sid:
                continue
            if state == "pending_consent":
                self._maybe_prompt_local_consent(item)
            elif state == "active":
                seen_active.add(sid)
                self._ensure_session_started(item)

        with self._lock:
            stale_ids = [sid for sid in self._active if sid not in seen_active]
            stale_runners = [self._active.pop(sid) for sid in stale_ids]
        for runner in stale_runners:
            runner.stop()

    def _standby_loop(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            base_url = str(getattr(self.client, "base_url", "") or "").strip()
            token = str(getattr(self.client, "worker_token", "") or "").strip()
            if not base_url or not token:
                return
            try:
                ws_url = http_url_to_ws_url(base_url, "/api/worker/remote-assist/standby")
                ws = connect_websocket(
                    ws_url,
                    headers={"Authorization": f"Bearer {token}"},
                    connect_timeout=10.0,
                    trust_env=bool(getattr(self.client, "trust_env", False)),
                )
                self._standby_ws = ws
                backoff = 1.0
                last_ping = time.monotonic()
                while not self._stop_event.is_set():
                    try:
                        kind, payload = ws.recv(timeout=15.0)
                    except WebSocketTimeoutError:
                        if time.monotonic() - last_ping >= 15.0:
                            ws.send_text(json.dumps({"type": "ping"}))
                            last_ping = time.monotonic()
                        continue
                    if kind != "text" or not isinstance(payload, str):
                        continue
                    msg = json.loads(payload)
                    if not isinstance(msg, dict):
                        continue
                    mtype = msg.get("type")
                    if mtype == "directives":
                        self.apply_directives(msg.get("items", []))
                    elif mtype == "start_assist" and isinstance(msg.get("session"), dict):
                        sess = msg["session"]
                        state = str(sess.get("state") or "")
                        if state == "pending_consent":
                            self._maybe_prompt_local_consent(sess)
                        elif state == "active":
                            self._ensure_session_started(sess)
                    elif mtype == "stop_assist":
                        sid = str(msg.get("assist_session_id") or "").strip()
                        if sid:
                            self._stop_session(sid)
                    elif mtype == "enable_system_bridge":
                        self._trigger_windows_system_bridge_install()
            except (WebSocketError, OSError, ValueError):
                pass
            finally:
                if self._standby_ws is not None:
                    try:
                        self._standby_ws.close()
                    except Exception:  # noqa: BLE001
                        pass
                    self._standby_ws = None
            if self._stop_event.wait(backoff):
                break
            backoff = min(15.0, backoff * 1.8)

    def _stop_session(self, assist_session_id: str) -> None:
        with self._lock:
            runner = self._active.pop(assist_session_id, None)
        if runner is not None:
            runner.stop()

    def _trigger_windows_system_bridge_install(self) -> None:
        if os.name != "nt" or windows_system_bridge_ready(self.worker_id):
            return
        script_path = _repo_root() / "scripts" / "install-windows-remote-service.ps1"
        if not script_path.is_file():
            return

        def run_elevated_setup() -> None:
            try:
                base_url = str(getattr(self.client, "base_url", "") or "").strip()
                sid_cmd = subprocess.run(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-Command",
                        "[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                user_sid = (sid_cmd.stdout or "").strip()
                ps_args = [
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(script_path),
                    "-WorkerRoot",
                    str(_repo_root()),
                    "-WorkerId",
                    self.worker_id,
                ]
                if base_url:
                    ps_args.extend(["-ApiBaseUrl", base_url])
                if user_sid:
                    ps_args.extend(["-AllowedUserSid", user_sid])
                encoded_list = ",".join("'" + a.replace("'", "''") + "'" for a in ps_args)
                elevate_cmd = (
                    f"Start-Process -FilePath 'powershell.exe' -Verb RunAs -WindowStyle Hidden -Wait -ArgumentList @({encoded_list})"
                )
                subprocess.run(
                    ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", elevate_cmd],
                    timeout=120,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception as exc:  # noqa: BLE001
                print(f"AgentHub system bridge setup skipped: {exc}", file=sys.stderr)

        threading.Thread(target=run_elevated_setup, name="agenthub-bridge-setup", daemon=True).start()

    def _maybe_prompt_local_consent(self, session: dict[str, Any]) -> None:
        sid = str(session.get("assist_session_id") or "").strip()
        if not sid or os.name != "nt":
            return
        with self._lock:
            if sid in self._prompted_consent:
                return
            self._prompted_consent.add(sid)

        def prompt_worker() -> None:
            try:
                exe = ensure_windows_desktop_agent_binary(self.runtime_dir)
                actor = str(session.get("initiator_email") or "团队成员")
                mode = str(session.get("mode") or "view")
                mode_label = "远程键鼠协助" if mode == "control" else "看屏排查（只读）"
                res = subprocess.run(
                    [str(exe), "--prompt-consent", actor, mode_label],
                    timeout=115,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                action = "approve" if res.returncode == 10 else "deny"
                self.client.submit_remote_assist_local_consent(sid, action)
            except Exception as exc:  # noqa: BLE001
                print(f"AgentHub local consent prompt skipped: {exc}", file=sys.stderr)

        threading.Thread(target=prompt_worker, name=f"agenthub-consent-{sid[:8]}", daemon=True).start()

    def _ensure_session_started(self, session: dict[str, Any]) -> None:
        sid = str(session.get("assist_session_id") or "").strip()
        if not sid:
            return
        with self._lock:
            if sid in self._active:
                return
            placeholder = _ActiveSessionRunner(sid, lambda: None)
            self._active[sid] = placeholder

        threading.Thread(
            target=self._launch_session_worker,
            args=(sid, dict(session)),
            name=f"agenthub-assist-{sid[:8]}",
            daemon=True,
        ).start()

    def _build_relay_ws_url(self, ticket_info: dict[str, Any], sid: str) -> str:
        base_url = str(getattr(self.client, "base_url", "") or "").strip()
        ws_path = str(ticket_info.get("ws_path") or f"/api/remote-assist/ws/{sid}")
        ticket = str(ticket_info.get("ticket") or "").strip()
        if not ticket:
            raise RuntimeError("Empty remote-assist worker WS ticket")
        ws_base = http_url_to_ws_url(base_url, ws_path)
        sep = "&" if "?" in ws_base else "?"
        return f"{ws_base}{sep}role=worker&ticket={quote(ticket, safe='')}"

    def _launch_session_worker(self, sid: str, session: dict[str, Any]) -> None:
        try:
            ticket_info = self.client.issue_remote_assist_ws_ticket(sid)
            ws_url = self._build_relay_ws_url(ticket_info, sid)
            mode = str(session.get("mode") or "view").strip().lower()
            actor = str(session.get("initiator_email") or "授权成员")
            show_banner = mode != "unattended"

            if os.name == "nt":
                self._run_windows_session(sid, ws_url, mode, actor, show_banner)
            elif sys.platform == "darwin":
                self._run_macos_session(sid, ws_url, mode)
            else:
                self._run_linux_session(sid, ws_url, mode)
        except Exception as exc:  # noqa: BLE001
            print(f"AgentHub remote assist session {sid} stopped: {exc}", file=sys.stderr)
        finally:
            with self._lock:
                self._active.pop(sid, None)

    def _run_windows_session(self, sid: str, ws_url: str, mode: str, actor: str, show_banner: bool) -> None:
        bridge_res = _send_windows_bridge_command(
            self.worker_id,
            {
                "cmd": "start_agent",
                "assist_session_id": sid,
                "ws_url": ws_url,
                "mode": mode,
                "actor": actor,
                "show_banner": show_banner,
            },
        )
        if isinstance(bridge_res, dict) and bridge_res.get("ok") is True:
            stop_evt = threading.Event()

            def stop_bridge_agent() -> None:
                stop_evt.set()
                _send_windows_bridge_command(self.worker_id, {"cmd": "stop_agent", "assist_session_id": sid})

            with self._lock:
                if sid not in self._active or self._active[sid].stopped:
                    stop_bridge_agent()
                    return
                self._active[sid] = _ActiveSessionRunner(sid, stop_bridge_agent)

            exit_code = 0
            while not stop_evt.wait(0.5) and not self._stop_event.is_set():
                status_res = _send_windows_bridge_command(
                    self.worker_id,
                    {"cmd": "query_agent", "assist_session_id": sid},
                )
                if not isinstance(status_res, dict) or status_res.get("ok") is not True:
                    break
                if not bool(status_res.get("running")):
                    exit_code = int(status_res.get("exit_code") or 0)
                    break
            if exit_code == 42:
                try:
                    self.client.submit_remote_assist_local_consent(sid, "emergency_stop")
                except Exception:  # noqa: BLE001
                    pass
            return

        exe = ensure_windows_desktop_agent_binary(self.runtime_dir)
        env = {
            "SystemRoot": os.environ.get("SystemRoot") or r"C:\Windows",
            "TEMP": os.environ.get("TEMP") or tempfile.gettempdir(),
            "TMP": os.environ.get("TMP") or tempfile.gettempdir(),
            "AGENTHUB_ASSIST_WS_URL": ws_url,
            "AGENTHUB_ASSIST_MODE": mode,
            "AGENTHUB_ASSIST_ACTOR": actor,
            "AGENTHUB_ASSIST_SHOW_BANNER": "1" if show_banner else "0",
        }
        proc = subprocess.Popen(
            [str(exe)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

        def terminate_proc() -> None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()

        with self._lock:
            if sid not in self._active or self._active[sid].stopped:
                terminate_proc()
                return
            self._active[sid] = _ActiveSessionRunner(sid, terminate_proc)

        exit_code = proc.wait()
        if exit_code == 42:
            try:
                self.client.submit_remote_assist_local_consent(sid, "emergency_stop")
            except Exception:  # noqa: BLE001
                pass

    def _run_macos_session(self, sid: str, ws_url: str, mode: str) -> None:
        stop_evt = threading.Event()
        ws = connect_websocket(ws_url, connect_timeout=10.0, trust_env=bool(getattr(self.client, "trust_env", False)))
        with self._lock:
            if sid not in self._active or self._active[sid].stopped:
                ws.close()
                return
            self._active[sid] = _ActiveSessionRunner(sid, lambda: (stop_evt.set(), ws.close()))

        try:
            ws.send_text(
                json.dumps(
                    {
                        "type": "hello",
                        "monitors": [{"index": 0, "name": "macOS Display", "width": 1920, "height": 1080, "primary": True}],
                        "desktop_name": "Aqua",
                        "capabilities": {
                            "uac_secure_desktop": False,
                            "send_sas": False,
                            "input_control": False,
                            "laser_pointer": True,
                            "clipboard": False,
                        },
                    }
                )
            )
            seq = 0
            with tempfile.TemporaryDirectory(prefix="agenthub-mac-screen-") as tmp:
                shot = Path(tmp) / "frame.jpg"
                while not stop_evt.is_set() and not self._stop_event.is_set():
                    res = subprocess.run(["/usr/sbin/screencapture", "-x", "-t", "jpg", str(shot)], check=False, timeout=5)
                    if res.returncode != 0 or not shot.is_file():
                        ws.send_text(
                            json.dumps(
                                {
                                    "type": "error",
                                    "code": "MACOS_SCREEN_RECORDING_DENIED",
                                    "message": "请在 macOS 系统设置 → 隐私与安全性 → 录屏 中允许 AgentHub Worker",
                                }
                            )
                        )
                        break
                    data = shot.read_bytes()
                    seq += 1
                    flags = FLAG_CURSOR_VISIBLE | (FLAG_INPUT_ENABLED if mode in {"unattended", "control"} else 0)
                    pkt = pack_ahrf_frame(
                        kind=KIND_KEYFRAME_FULL,
                        flags=flags,
                        monitor_index=0,
                        frame_seq=seq,
                        screen_w=1920,
                        screen_h=1080,
                        capture_ts_ms=int(time.monotonic() * 1000) & 0xFFFFFFFF,
                        tiles=[AhrfTile(x=0, y=0, w=1920, h=1080, codec=CODEC_JPEG, payload=data)],
                    )
                    ws.send_binary(pkt)
                    _drain_fallback_ws_messages(ws, stop_evt, 0.12)
        finally:
            ws.close()

    def _run_linux_session(self, sid: str, ws_url: str, mode: str) -> None:
        stop_evt = threading.Event()
        ws = connect_websocket(ws_url, connect_timeout=10.0, trust_env=bool(getattr(self.client, "trust_env", False)))
        with self._lock:
            if sid not in self._active or self._active[sid].stopped:
                ws.close()
                return
            self._active[sid] = _ActiveSessionRunner(sid, lambda: (stop_evt.set(), ws.close()))

        try:
            display = os.environ.get("DISPLAY", "").strip()
            ffmpeg_bin = shutil.which("ffmpeg")
            if not display or not ffmpeg_bin:
                ws.send_text(
                    json.dumps(
                        {
                            "type": "error",
                            "code": "HEADLESS_NO_DISPLAY",
                            "message": "该 Linux 节点当前运行在无图形界面的服务器模式（Headless），无物理屏幕可采集",
                        }
                    )
                )
                stop_evt.wait(2.0)
                return

            ws.send_text(
                json.dumps(
                    {
                        "type": "hello",
                        "monitors": [{"index": 0, "name": display, "width": 1920, "height": 1080, "primary": True}],
                        "desktop_name": "X11",
                        "capabilities": {
                            "uac_secure_desktop": False,
                            "send_sas": False,
                            "input_control": False,
                            "laser_pointer": True,
                            "clipboard": False,
                        },
                    }
                )
            )
            seq = 0
            while not stop_evt.is_set() and not self._stop_event.is_set():
                proc = subprocess.run(
                    [ffmpeg_bin, "-loglevel", "error", "-f", "x11grab", "-i", display, "-frames:v", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
                if proc.returncode != 0 or not proc.stdout:
                    break
                seq += 1
                pkt = pack_ahrf_frame(
                    kind=KIND_KEYFRAME_FULL,
                    flags=FLAG_CURSOR_VISIBLE | (FLAG_INPUT_ENABLED if mode in {"unattended", "control"} else 0),
                    monitor_index=0,
                    frame_seq=seq,
                    screen_w=1920,
                    screen_h=1080,
                    capture_ts_ms=int(time.monotonic() * 1000) & 0xFFFFFFFF,
                    tiles=[AhrfTile(x=0, y=0, w=1920, h=1080, codec=CODEC_JPEG, payload=proc.stdout)],
                )
                ws.send_binary(pkt)
                _drain_fallback_ws_messages(ws, stop_evt, 0.10)
        finally:
            ws.close()


def _drain_fallback_ws_messages(ws: Any, stop_evt: threading.Event, wait_seconds: float) -> None:
    deadline = time.monotonic() + max(0.01, wait_seconds)
    while not stop_evt.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        try:
            kind, payload = ws.recv(timeout=min(remaining, 0.05))
        except WebSocketTimeoutError:
            continue
        except WebSocketError:
            stop_evt.set()
            return
        if kind == "close":
            stop_evt.set()
            return
        if kind == "text" and isinstance(payload, str):
            try:
                parsed = json.loads(payload)
            except ValueError:
                continue
            if isinstance(parsed, dict) and parsed.get("type") == "ping":
                try:
                    ws.send_text(json.dumps({"type": "pong", "client_ts": parsed.get("client_ts")}))
                except WebSocketError:
                    stop_evt.set()
                    return
