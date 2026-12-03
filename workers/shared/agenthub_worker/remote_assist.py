"""On-demand Remote Assistance session supervisor for AgentHub workers."""
from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import quote

from agenthub_worker.remote_desktop_posix import is_posix_gui_available, run_posix_desktop_session
from agenthub_worker.ws_client import WebSocketError, WebSocketTimeoutError, connect_websocket, http_url_to_ws_url

MAX_REMOTE_DROP_BYTES = 50 * 1024 * 1024
MAX_INFLIGHT_FILE_DROPS = 4
STALE_INFLIGHT_DROP_SECONDS = 600.0
_WINDOWS_RESERVED_NAMES = frozenset({
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{idx}" for idx in range(10)),
    *(f"LPT{idx}" for idx in range(10)),
})


def sanitize_worker_drop_filename(raw_name: str | None) -> str:
    """Defense-in-depth filename validator on the receiving Worker."""
    if not isinstance(raw_name, str) or not raw_name:
        raise ValueError("File name is empty")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_name):
        raise ValueError("File name contains control characters")
    if raw_name.endswith((".", " ")):
        raise ValueError("File name cannot end with dot or space")
    name = raw_name.strip()
    if not name or len(name) > 200 or name in {".", ".."}:
        raise ValueError("Invalid file name")
    if any(ch in name for ch in ("/", "\\", ":", "<", ">", '"', "|", "?", "*")):
        raise ValueError("File name contains forbidden path or stream characters")
    if PurePosixPath(name).name != name or PureWindowsPath(name).name != name:
        raise ValueError("Only basename is allowed")
    stem = name.split(".", 1)[0].strip().upper()
    if not stem or stem in _WINDOWS_RESERVED_NAMES:
        raise ValueError("Reserved device name is forbidden")
    return name


def _win32_desktop_name(user32: Any, hdesk: int) -> str:
    if not hdesk:
        return ""
    needed = ctypes.c_ulong(0)
    user32.GetUserObjectInformationW(ctypes.c_void_p(hdesk), 2, None, 0, ctypes.byref(needed))
    if needed.value == 0:
        return ""
    buf = ctypes.create_unicode_buffer(int(needed.value // 2) + 4)
    ok = user32.GetUserObjectInformationW(
        ctypes.c_void_p(hdesk),
        2,
        buf,
        needed.value,
        ctypes.byref(needed),
    )
    return (buf.value or "") if ok else ""


def is_local_desktop_locked_or_secure() -> bool:
    """Return True if the host desktop is currently locked or on Winlogon / secure desktop."""
    override = (os.environ.get("AGENTHUB_REMOTE_DROP_DESKTOP_LOCKED") or "").strip().lower()
    if override in {"1", "true", "yes"}:
        return True
    if override in {"0", "false", "no"}:
        return False

    if os.name == "nt":
        try:
            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            user32.GetThreadDesktop.restype = ctypes.c_void_p
            user32.OpenInputDesktop.restype = ctypes.c_void_p
            tid = kernel32.GetCurrentThreadId()
            thread_desk = user32.GetThreadDesktop(tid)
            thread_name = _win32_desktop_name(user32, thread_desk)
            if thread_name.lower().startswith("exebox-"):
                return False
            if thread_name.lower() in {"winlogon", "screensaver"}:
                return True
            h_input = user32.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
            if not h_input:
                # Only treat missing input desktop as Winlogon/UAC when running inside interactive Default desktop
                return thread_name.lower() == "default"
            try:
                input_name = _win32_desktop_name(user32, h_input).strip().lower()
                return input_name in {"winlogon", "screensaver"}
            finally:
                user32.CloseDesktop(ctypes.c_void_p(h_input))
        except Exception:  # noqa: BLE001
            return False

    if sys.platform.startswith("linux"):
        xdg_sid = (os.environ.get("XDG_SESSION_ID") or "").strip()
        if xdg_sid and shutil.which("loginctl"):
            try:
                res = subprocess.run(
                    ["loginctl", "show-session", xdg_sid, "-p", "LockedHint"],
                    capture_output=True,
                    text=True,
                    timeout=1.5,
                    check=False,
                )
                if "LockedHint=yes" in (res.stdout or ""):
                    return True
            except Exception:  # noqa: BLE001
                pass
    return False


class _InFlightDrop:
    def __init__(
        self,
        transfer_id: str,
        safe_name: str,
        part_path: Path,
        fd: int,
        *,
        now: float | None = None,
    ) -> None:
        self.transfer_id = transfer_id
        self.safe_name = safe_name
        self.part_path = part_path
        self.stream = os.fdopen(fd, "wb")
        self.digest = hashlib.sha256()
        self.size_bytes = 0
        self.expected_seq = 0
        ts = time.monotonic() if now is None else float(now)
        self.created_mono = ts
        self.updated_mono = ts
        self.closed = False

    def cleanup(self) -> None:
        if not self.closed:
            self.closed = True
            try:
                self.stream.close()
            except OSError:
                pass
        try:
            self.part_path.unlink(missing_ok=True)
        except OSError:
            pass


class RemoteFileDropManager:
    """Receives bounded chunks and atomically commits files to ~/Downloads/AgentHub-RemoteDrop."""

    def __init__(
        self,
        *,
        drop_dir: Path | None = None,
        is_locked_fn=is_local_desktop_locked_or_secure,
        clock=time.monotonic,
    ) -> None:
        self._explicit_drop_dir = drop_dir
        self._is_locked_fn = is_locked_fn
        self._clock = clock
        self._lock = threading.Lock()
        self._inflight: dict[str, _InFlightDrop] = {}

    def _resolve_drop_dir(self) -> Path:
        if self._explicit_drop_dir is not None:
            base = self._explicit_drop_dir
        else:
            env_dir = (os.environ.get("AGENTHUB_REMOTE_DROP_DIR") or "").strip()
            base = Path(env_dir) if env_dir else (Path.home() / "Downloads" / "AgentHub-RemoteDrop")
        base.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(base, 0o700)
        except OSError:
            pass
        return base.resolve()

    def clear_all(self) -> None:
        with self._lock:
            items = list(self._inflight.values())
            self._inflight.clear()
        for item in items:
            item.cleanup()

    def begin(self, transfer_id: str, file_name: Any) -> dict[str, Any] | None:
        if self._is_locked_fn():
            return {
                "type": "file_drop_result",
                "transfer_id": transfer_id,
                "ok": False,
                "code": "REMOTE_ASSIST_DESKTOP_LOCKED",
                "message": "远端桌面已处于锁屏或 Winlogon 安全桌面，已拒绝接收文件",
            }
        try:
            safe_name = sanitize_worker_drop_filename(file_name)
        except Exception as exc:  # noqa: BLE001
            return {
                "type": "file_drop_result",
                "transfer_id": transfer_id,
                "ok": False,
                "code": "INVALID_FILE_DROP",
                "message": f"无法创建临时接收文件: {exc}",
            }

        now = float(self._clock())
        stale_entries: list[_InFlightDrop] = []
        old_same_id: _InFlightDrop | None = None
        over_limit = False
        with self._lock:
            stale_ids = [
                tid
                for tid, item in self._inflight.items()
                if (now - item.updated_mono) > STALE_INFLIGHT_DROP_SECONDS
            ]
            for tid in stale_ids:
                popped = self._inflight.pop(tid, None)
                if popped is not None:
                    stale_entries.append(popped)
            old_same_id = self._inflight.pop(transfer_id, None)
            if len(self._inflight) >= MAX_INFLIGHT_FILE_DROPS:
                over_limit = True

        for stale in stale_entries:
            stale.cleanup()
        if old_same_id is not None:
            old_same_id.cleanup()
        if over_limit:
            return {
                "type": "file_drop_result",
                "transfer_id": transfer_id,
                "ok": False,
                "code": "TOO_MANY_INFLIGHT_DROPS",
                "message": f"并发文件传输数已达上限（最多 {MAX_INFLIGHT_FILE_DROPS} 个），请稍后重试",
            }

        try:
            drop_dir = self._resolve_drop_dir()
            part_path = drop_dir / f".part-{transfer_id}.tmp"
            part_path.unlink(missing_ok=True)
            fd = os.open(part_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.chmod(part_path, 0o600)
            except OSError:
                pass
            entry = _InFlightDrop(transfer_id, safe_name, part_path, fd, now=now)
        except Exception as exc:  # noqa: BLE001
            return {
                "type": "file_drop_result",
                "transfer_id": transfer_id,
                "ok": False,
                "code": "INVALID_FILE_DROP",
                "message": f"无法创建临时接收文件: {exc}",
            }

        raced_limit = False
        replaced: _InFlightDrop | None = None
        with self._lock:
            replaced = self._inflight.pop(transfer_id, None)
            if len(self._inflight) >= MAX_INFLIGHT_FILE_DROPS:
                raced_limit = True
            else:
                self._inflight[transfer_id] = entry
        if replaced is not None:
            replaced.cleanup()
        if raced_limit:
            entry.cleanup()
            return {
                "type": "file_drop_result",
                "transfer_id": transfer_id,
                "ok": False,
                "code": "TOO_MANY_INFLIGHT_DROPS",
                "message": f"并发文件传输数已达上限（最多 {MAX_INFLIGHT_FILE_DROPS} 个），请稍后重试",
            }
        return None

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        mtype = str(msg.get("type") or "")
        transfer_id = str(msg.get("transfer_id") or "").strip()
        if not transfer_id or not all(ch.isalnum() or ch in "-_" for ch in transfer_id):
            return None

        if mtype == "file_drop_abort":
            with self._lock:
                dropped = self._inflight.pop(transfer_id, None)
            if dropped is not None:
                dropped.cleanup()
            return None

        if mtype == "file_drop_begin":
            return self.begin(transfer_id, msg.get("file_name"))

        if mtype == "file_drop_chunk":
            with self._lock:
                entry = self._inflight.get(transfer_id)
            if entry is None:
                return None
            try:
                seq = int(msg.get("seq", -1))
                if seq != entry.expected_seq:
                    raise ValueError("Out-of-order file chunk")
                raw = base64.b64decode(str(msg.get("data_b64") or ""), validate=True)
                if entry.size_bytes + len(raw) > MAX_REMOTE_DROP_BYTES:
                    raise ValueError("File exceeds 50 MB limit")
                entry.stream.write(raw)
                entry.digest.update(raw)
                entry.size_bytes += len(raw)
                entry.expected_seq += 1
                entry.updated_mono = float(self._clock())
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    popped = self._inflight.pop(transfer_id, None)
                if popped is not None:
                    popped.cleanup()
                return {
                    "type": "file_drop_result",
                    "transfer_id": transfer_id,
                    "ok": False,
                    "code": "FILE_DROP_WRITE_FAILED",
                    "message": str(exc),
                }
            return None

        if mtype == "file_drop_commit":
            with self._lock:
                entry = self._inflight.pop(transfer_id, None)
            if entry is None:
                return {
                    "type": "file_drop_result",
                    "transfer_id": transfer_id,
                    "ok": False,
                    "code": "FILE_DROP_NOT_FOUND",
                    "message": "未找到对应的文件传输上下文",
                }
            try:
                if self._is_locked_fn():
                    entry.cleanup()
                    return {
                        "type": "file_drop_result",
                        "transfer_id": transfer_id,
                        "ok": False,
                        "code": "REMOTE_ASSIST_DESKTOP_LOCKED",
                        "message": "远端桌面已处于锁屏或 Winlogon 安全桌面，已拒绝落盘文件",
                    }
                expected_size = int(msg.get("size_bytes", -1))
                expected_sha = str(msg.get("expected_sha256") or "").strip().lower()
                entry.stream.flush()
                try:
                    os.fsync(entry.stream.fileno())
                except OSError:
                    pass
                entry.stream.close()
                entry.closed = True

                actual_sha = entry.digest.hexdigest()
                if entry.size_bytes != expected_size or not hmac.compare_digest(actual_sha, expected_sha):
                    entry.cleanup()
                    return {
                        "type": "file_drop_result",
                        "transfer_id": transfer_id,
                        "ok": False,
                        "code": "FILE_DROP_CHECKSUM_MISMATCH",
                        "message": "文件完整性校验未通过",
                    }

                drop_dir = self._resolve_drop_dir()
                ts_prefix = time.strftime("%Y%m%d-%H%M%S")
                candidate = (drop_dir / f"{ts_prefix}-{entry.safe_name}").resolve()
                counter = 1
                while candidate.exists():
                    candidate = (drop_dir / f"{ts_prefix}-{counter}-{entry.safe_name}").resolve()
                    counter += 1
                if candidate.parent != drop_dir:
                    entry.cleanup()
                    return {
                        "type": "file_drop_result",
                        "transfer_id": transfer_id,
                        "ok": False,
                        "code": "INVALID_FILE_NAME",
                        "message": "非法文件路径",
                    }

                os.replace(entry.part_path, candidate)
                try:
                    os.chmod(candidate, 0o600)
                except OSError:
                    pass
                return {
                    "type": "file_drop_result",
                    "transfer_id": transfer_id,
                    "ok": True,
                    "file_name": entry.safe_name,
                    "saved_path": str(candidate),
                    "size_bytes": entry.size_bytes,
                    "sha256": actual_sha,
                }
            except Exception as exc:  # noqa: BLE001
                entry.cleanup()
                return {
                    "type": "file_drop_result",
                    "transfer_id": transfer_id,
                    "ok": False,
                    "code": "FILE_DROP_COMMIT_FAILED",
                    "message": f"保存文件失败: {exc}",
                }

        return None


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
        self.file_drop_manager = RemoteFileDropManager()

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
        self.file_drop_manager.clear_all()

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
                    elif isinstance(mtype, str) and mtype.startswith("file_drop_"):
                        reply = self.file_drop_manager.handle_message(msg)
                        if reply is not None:
                            ws.send_text(json.dumps(reply, ensure_ascii=False))
            except (WebSocketError, OSError, ValueError):
                pass
            finally:
                if self._standby_ws is not None:
                    try:
                        self._standby_ws.close()
                    except Exception:  # noqa: BLE001
                        pass
                    self._standby_ws = None
                self.file_drop_manager.clear_all()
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
            else:
                self._run_posix_session(sid, ws_url, mode)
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

    def _run_posix_session(self, sid: str, ws_url: str, mode: str) -> None:
        stop_evt = threading.Event()
        trust_env = bool(getattr(self.client, "trust_env", False))
        if not is_posix_gui_available():
            ws = connect_websocket(ws_url, connect_timeout=10.0, trust_env=trust_env)
            try:
                err_code = "MACOS_NO_GUI_SESSION" if sys.platform == "darwin" else "HEADLESS_NO_DISPLAY"
                err_msg = (
                    "当前 macOS 节点未登录图形桌面会话，无法开启远程桌面"
                    if sys.platform == "darwin"
                    else "该 Linux 节点当前运行在无图形界面的服务器模式（Headless），无物理屏幕可采集"
                )
                ws.send_text(json.dumps({"type": "error", "code": err_code, "message": err_msg}))
                stop_evt.wait(1.5)
            finally:
                ws.close()
            return

        def _register_stop(stop_fn) -> bool:
            with self._lock:
                if sid not in self._active or self._active[sid].stopped:
                    return False
                self._active[sid] = _ActiveSessionRunner(sid, stop_fn)
                return True

        run_posix_desktop_session(
            ws_url,
            mode=mode,
            stop_event=stop_evt,
            trust_env=trust_env,
            register_stop_cb=_register_stop,
        )
