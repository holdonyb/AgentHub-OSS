from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace

import pytest


REPO_ROOT = Path(__file__).resolve().parents[3]
MAIN_PATH = REPO_ROOT / "workers" / "local-macos" / "agenthub_macos_worker" / "main.py"
INSTALL_SCRIPT_PATH = REPO_ROOT / "scripts" / "install-macos-worker.sh"


def _load_main_module():
    assert MAIN_PATH.is_file(), "macOS worker entrypoint is missing"
    spec = importlib.util.spec_from_file_location("agenthub_macos_worker_main", MAIN_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_macos_installer_accepts_an_empty_session_root_list_under_nounset() -> None:
    source = INSTALL_SCRIPT_PATH.read_text(encoding="utf-8")

    assert 'if [[ -n "${session_roots[0]+set}" ]]; then' in source
    assert 'if [[ -n "${normalized_session_roots[0]+set}" ]]; then' in source
    assert 'if [[ -n "${session_roots[0]+set}" ]]; then\n  session_root_value=' in source


def test_macos_worker_requires_explicit_workspace_roots(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_main_module()
    monkeypatch.delenv("AGENTHUB_WORKSPACE_ROOTS", raising=False)

    with pytest.raises(SystemExit, match="workspace root"):
        module._workspace_roots(None)


def test_macos_worker_maintenance_can_rebuild_discovery_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_main_module()
    roots = [tmp_path / "sessions"]
    roots[0].mkdir()
    monkeypatch.setattr(module, "_session_roots", lambda: roots)
    monkeypatch.setattr(
        module,
        "rebuild_recent_session_index",
        lambda values: {"roots": len(values), "files": 3, "backends": {"claude": 3}},
    )

    result = module._run_maintenance(SimpleNamespace(maintenance_command="rebuild-discovery-index"))

    assert result == 0
    assert '"files": 3' in capsys.readouterr().out


def test_macos_worker_accepts_cli_and_environment_workspace_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_main_module()
    work = tmp_path / "Work"
    projects = tmp_path / "Projects"
    volume = tmp_path / "Code"
    for root in (work, projects, volume):
        root.mkdir()
    monkeypatch.setenv("AGENTHUB_WORKSPACE_ROOTS", os.pathsep.join((str(work), str(projects))))

    assert [str(path).replace("\\", "/") for path in module._workspace_roots(None)] == [
        str(work.resolve()).replace("\\", "/"),
        str(projects.resolve()).replace("\\", "/"),
    ]
    assert [str(path).replace("\\", "/") for path in module._workspace_roots([str(volume)])] == [
        str(volume.resolve()).replace("\\", "/")
    ]


def test_macos_worker_rejects_relative_or_missing_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_main_module()
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SystemExit, match="absolute"):
        module._workspace_roots(["relative-work"])
    with pytest.raises(SystemExit, match="does not exist"):
        module._workspace_roots([str(tmp_path / "missing")])


def test_macos_worker_only_advertises_agent_backends() -> None:
    module = _load_main_module()

    assert module._reachable_backends(
        {"codex": True, "claude": False, "kimi": True, "opencode": True, "tmux": True}
    ) == ["codex", "kimi", "opencode"]


def test_macos_worker_advertises_streamed_file_transfer_capability() -> None:
    module = _load_main_module()

    assert module.discover_capabilities()["file_transfer_v2"] is True
    assert module.discover_capabilities()["workspace_snapshot_v1"] is True


def test_macos_heartbeat_keeps_tmux_as_capability_only() -> None:
    module = _load_main_module()
    payloads: list[dict] = []

    class Client:
        def heartbeat(self, payload: dict) -> dict:
            payloads.append(payload)
            return {"worker": {}}

    client = module._MacOSClientProxy(Client())
    client.heartbeat(
        {
            "reachable_backends": ["codex", "tmux"],
            "capabilities": {"codex": True, "tmux": True},
        }
    )

    assert payloads[0]["reachable_backends"] == ["codex"]
    assert payloads[0]["capabilities"]["tmux"] is True


def test_macos_worker_persists_token_atomically_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_main_module()
    token_path = tmp_path / "worker-token"

    module._persist_worker_token(token_path, "ahw_secret")
    assert token_path.read_text(encoding="utf-8") == "ahw_secret\n"
    if os.name != "nt":
        assert token_path.stat().st_mode & 0o777 == 0o600

    failed_path = tmp_path / "failed-token"
    monkeypatch.setattr(module.os, "chmod", lambda *_args: (_ for _ in ()).throw(OSError("chmod failed")))
    with pytest.raises(OSError, match="chmod failed"):
        module._persist_worker_token(failed_path, "ahw_never_written")
    assert not failed_path.exists()


def test_macos_bootstrap_only_enrolls_without_starting_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_main_module()
    workspace = tmp_path / "Work"
    workspace.mkdir()
    token_path = tmp_path / "runtime" / "mac.worker-token"
    enroll_payloads: list[dict] = []

    class FakeClient:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def enroll(self, payload: dict) -> dict:
            enroll_payloads.append(payload)
            return {"worker": {"worker_id": payload["worker_id"]}}

    monkeypatch.setattr(module, "AgentHubClient", FakeClient)
    monkeypatch.setattr(module, "WorkerRuntime", lambda **_kwargs: (_ for _ in ()).throw(AssertionError("runtime started")))
    monkeypatch.setattr(
        module,
        "discover_capabilities",
        lambda: {"codex": True, "claude": False, "kimi": False, "opencode": False, "tmux": True},
    )
    monkeypatch.setattr(
        module.sys,
        "argv",
        [
            "worker",
            "--api-url",
            "https://agenthub.example.com",
            "--worker-id",
            "macbook",
            "--connection-mode",
            "public_relay",
            "--enrollment-token",
            "ahe_once",
            "--worker-token-path",
            str(token_path),
            "--workspace-root",
            str(workspace),
            "--bootstrap-only",
        ],
    )

    module.main()

    assert token_path.is_file()
    assert enroll_payloads[0]["reachable_backends"] == ["codex"]


def test_macos_explicit_enrollment_consumes_token_when_cached_worker_token_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_main_module()
    workspace = tmp_path / "Work"
    workspace.mkdir()
    token_path = tmp_path / "runtime" / "mac.worker-token"
    module._persist_worker_token(token_path, "ahw_cached")
    enroll_payloads: list[dict] = []

    class FakeClient:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def enroll(self, payload: dict) -> dict:
            enroll_payloads.append(payload)
            return {"worker": {"worker_id": payload["worker_id"]}}

    monkeypatch.setattr(module, "AgentHubClient", FakeClient)
    monkeypatch.setattr(module, "WorkerRuntime", lambda **_kwargs: (_ for _ in ()).throw(AssertionError("runtime started")))
    monkeypatch.setattr(
        module,
        "discover_capabilities",
        lambda: {"codex": True, "claude": False, "kimi": False, "opencode": False, "tmux": True},
    )
    monkeypatch.setattr(
        module.sys,
        "argv",
        [
            "worker",
            "--api-url",
            "https://agenthub.example.com",
            "--worker-id",
            "macbook",
            "--connection-mode",
            "public_relay",
            "--enrollment-token",
            "ahe_once",
            "--worker-token-path",
            str(token_path),
            "--workspace-root",
            str(workspace),
            "--bootstrap-only",
        ],
    )

    module.main()

    assert enroll_payloads == [
        {
            "worker_id": "macbook",
            "machine_name": module.socket.gethostname(),
            "os": "macos",
            "connection_mode": "public_relay",
            "transport_state": "polling",
            "reachable_backends": ["codex"],
            "workspace_roots": [str(workspace).replace("\\", "/")],
            "capabilities": {
                "codex": True,
                "claude": False,
                "kimi": False,
                "opencode": False,
                "tmux": True,
            },
            "worker_token": "ahw_cached",
            "enrollment_token": "ahe_once",
        }
    ]
    assert token_path.read_text(encoding="utf-8") == "ahw_cached\n"


def _ensure_shared_worker_imports() -> None:
    import sys

    for extra_path in (REPO_ROOT / "workers" / "shared", REPO_ROOT / "packages" / "protocol"):
        extra_str = str(extra_path)
        if extra_str not in sys.path:
            sys.path.insert(0, extra_str)


def test_posix_input_injector_malformed_events_osascript_argv_and_chunking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    import subprocess

    _ensure_shared_worker_imports()
    from agenthub_worker.remote_desktop_posix import (
        TEXT_INPUT_CHUNK_SIZE,
        TEXT_INPUT_SUBPROCESS_TIMEOUT_SEC,
        CapturedFrame,
        PosixDesktopAgent,
        PosixInputInjector,
    )
    from agenthub_worker.ws_client import WebSocketTimeoutError

    macos_cmds: list[list[str]] = []
    mac_injector = PosixInputInjector(
        platform_name="darwin",
        environ={},
        run_cmd=lambda cmd: macos_cmds.append(list(cmd)),
    )
    mac_injector._osascript = "/usr/bin/osascript"

    # Malformed coordinates, non-int vk/delta_y, and booleans return False cleanly without raising
    for bad_event in (
        {"type": "mouse_move", "nx": None, "ny": 0.5},
        {"type": "mouse_move", "nx": "NaN", "ny": 0.5},
        {"type": "mouse_move", "nx": "inf", "ny": 0.5},
        {"type": "mouse_button", "nx": "-inf", "ny": 0.5, "action": "click"},
        {"type": "mouse_move", "nx": True, "ny": 0.5},
        {"type": "mouse_wheel", "nx": 0.5, "ny": 0.5, "delta_y": "not-an-int"},
        {"type": "mouse_wheel", "nx": 0.5, "ny": 0.5, "delta_y": "NaN"},
        {"type": "key_event", "vk": "bad-vk", "action": "down"},
    ):
        assert mac_injector.inject(bad_event, phys_w=1920, phys_h=1080) is False
    assert macos_cmds == []

    # Untrusted AppleScript payload is passed via argv (never interpolated) and null bytes are stripped
    evil_text = 'hello\x00" & do shell script "id" & "'
    assert mac_injector.inject({"type": "text_input", "text": evil_text}, phys_w=1920, phys_h=1080) is True
    assert len(macos_cmds) == 1
    assert macos_cmds[0][:3] == [
        "osascript",
        "-e",
        'on run argv\ntell application "System Events" to keystroke (item 1 of argv)\nend run',
    ]
    assert macos_cmds[0][3] == 'hello" & do shell script "id" & "'
    assert "\x00" not in macos_cmds[0][3]

    # Single-char key_event on macOS also uses argv instead of AppleScript string interpolation
    macos_cmds.clear()
    assert mac_injector.inject({"type": "key_event", "vk": 0, "key": '"', "action": "down"}, phys_w=1920, phys_h=1080) is True
    assert macos_cmds == [
        [
            "osascript",
            "-e",
            'on run argv\ntell application "System Events" to keystroke (item 1 of argv)\nend run',
            '"',
        ]
    ]

    # 1500-char paste on Linux chunks to <= 250 chars per xdotool call and strips null bytes
    linux_cmds: list[list[str]] = []
    linux_injector = PosixInputInjector(
        platform_name="linux",
        environ={"DISPLAY": ":0"},
        run_cmd=lambda cmd: linux_cmds.append(list(cmd)),
    )
    linux_injector._xdotool = "/usr/bin/xdotool"
    long_paste = ("Abc12\x00" * 300)  # 1500 non-null chars
    assert linux_injector.inject({"type": "text_input", "text": long_paste}, phys_w=1920, phys_h=1080) is True
    assert len(linux_cmds) >= 6
    assert all(len(cmd[-1]) <= 250 and len(cmd[-1]) <= TEXT_INPUT_CHUNK_SIZE for cmd in linux_cmds)
    assert all("\x00" not in cmd[-1] for cmd in linux_cmds)
    assert "".join(cmd[-1] for cmd in linux_cmds) == "Abc12" * 300

    # Verify _default_run_cmd uses >= 10s timeout for text typing and PosixDesktopAgent.run survives subprocess timeout
    observed_timeouts: list[float] = []

    def fake_subproc_run(cmd: list[str], **kwargs):
        observed_timeouts.append(float(kwargs.get("timeout", 0.0)))
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=float(kwargs.get("timeout", 3.0)))

    monkeypatch.setattr("agenthub_worker.remote_desktop_posix.subprocess.run", fake_subproc_run)
    timeout_injector = PosixInputInjector(platform_name="linux", environ={"DISPLAY": ":0"})
    timeout_injector._xdotool = "/usr/bin/xdotool"
    assert timeout_injector.inject({"type": "text_input", "text": "paste"}, phys_w=1920, phys_h=1080) is False
    assert observed_timeouts == [TEXT_INPUT_SUBPROCESS_TIMEOUT_SEC]
    assert TEXT_INPUT_SUBPROCESS_TIMEOUT_SEC >= 10.0

    class FakeWs:
        def __init__(self, inbound: list[dict]) -> None:
            self.inbound = list(inbound)
            self.binaries: list[bytes] = []

        def send_text(self, _raw: str) -> None:
            pass

        def send_binary(self, pkt: bytes) -> None:
            self.binaries.append(pkt)

        def recv(self, timeout: float = 0.01):
            if self.inbound:
                return ("text", json.dumps(self.inbound.pop(0)))
            raise WebSocketTimeoutError("empty")

    ws = FakeWs(
        [
            {"type": "mouse_move", "nx": None, "ny": "NaN"},
            {"type": "mouse_wheel", "nx": "inf", "ny": 0.2, "delta_y": "bad"},
            {"type": "text_input", "text": "triggers TimeoutExpired in fake_subproc_run"},
        ]
    )
    cap_seq = {"n": 0}

    def _next_frame(w: int, h: int, _s: float, _q: int) -> CapturedFrame:
        cap_seq["n"] += 1
        return CapturedFrame(width=w, height=h, jpeg_bytes=f"frame-{cap_seq['n']}".encode("ascii"))

    agent = PosixDesktopAgent(
        ws=ws,
        mode="control",
        platform_name="linux",
        environ={"DISPLAY": ":0"},
        physical_size=(1280, 720),
        capture_fn=_next_frame,
        input_injector=timeout_injector,
    )
    agent.run(max_frames=2)
    assert len(ws.binaries) >= 1


def test_heartbeat_preserves_headless_posix_remote_desktop_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ensure_shared_worker_imports()
    import agenthub_worker.runtime as runtime_module
    from agenthub_worker.runtime import WorkerRuntime

    monkeypatch.setattr(runtime_module, "strict_process_supported", lambda: False)
    fake_os = SimpleNamespace(**{**runtime_module.os.__dict__, "name": "posix"})
    monkeypatch.setattr(runtime_module, "os", fake_os)
    monkeypatch.setattr(runtime_module.sys, "platform", "darwin", raising=False)
    monkeypatch.setenv("DISPLAY", ":99")

    heartbeats: list[dict] = []

    class AssistCapableClient:
        def heartbeat(self, payload: dict) -> dict:
            heartbeats.append(payload)
            return {"worker": {"worker_id": "mac-ssh"}}

        def issue_remote_assist_ws_ticket(self, session_id: str) -> dict:
            return {"ticket": "tok", "ws_path": f"/api/remote-assist/ws/{session_id}"}

    # 1) Explicit remote_desktop_v1=False from discover_capabilities MUST NOT be overwritten on darwin/DISPLAY!
    runtime_headless = WorkerRuntime(
        client=AssistCapableClient(),
        worker_id="mac-ssh",
        workspace_roots=[tmp_path],
        discover_capabilities=lambda: {"codex": True, "remote_desktop_v1": False},
        discover_sessions=lambda _roots: [],
    )
    try:
        runtime_headless.heartbeat_once()
    finally:
        runtime_headless.shutdown()
    assert heartbeats[-1]["capabilities"]["remote_assist_v1"] is True
    assert heartbeats[-1]["capabilities"]["remote_desktop_v1"] is False

    # 2) When remote_desktop_v1 is omitted from capabilities, fallback calls is_posix_gui_available()
    monkeypatch.setattr(runtime_module, "is_posix_gui_available", lambda: False)
    runtime_fallback = WorkerRuntime(
        client=AssistCapableClient(),
        worker_id="linux-ssh",
        workspace_roots=[tmp_path],
        discover_capabilities=lambda: {"codex": True},
        discover_sessions=lambda _roots: [],
    )
    try:
        runtime_fallback.heartbeat_once()
    finally:
        runtime_fallback.shutdown()
    assert heartbeats[-1]["capabilities"]["remote_desktop_v1"] is False


def test_remote_file_drop_manager_inflight_cap_stale_eviction_and_standby_disconnect_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    _ensure_shared_worker_imports()
    import agenthub_worker.remote_assist as ra_module
    from agenthub_worker.remote_assist import (
        MAX_INFLIGHT_FILE_DROPS,
        RemoteAssistSupervisor,
        RemoteFileDropManager,
    )
    from agenthub_worker.ws_client import WebSocketError

    assert MAX_INFLIGHT_FILE_DROPS == 4
    now_box = [1000.0]
    drop_dir = tmp_path / "drops"
    manager = RemoteFileDropManager(
        drop_dir=drop_dir,
        is_locked_fn=lambda: False,
        clock=lambda: now_box[0],
    )

    for idx in range(4):
        res = manager.handle_message(
            {"type": "file_drop_begin", "transfer_id": f"tx-{idx}", "file_name": f"f{idx}.bin"}
        )
        assert res is None

    # 5th concurrent active transfer is rejected cleanly without leaking a 5th .part file
    fifth = manager.handle_message(
        {"type": "file_drop_begin", "transfer_id": "tx-5", "file_name": "f5.bin"}
    )
    assert fifth is not None
    assert fifth["ok"] is False
    assert fifth["code"] == "TOO_MANY_INFLIGHT_DROPS"
    assert len(list(drop_dir.glob(".part-*.tmp"))) == 4

    # Advance past 10 minutes: stale entries are evicted first so new transfer succeeds
    now_box[0] += 601.0
    after_stale = manager.handle_message(
        {"type": "file_drop_begin", "transfer_id": "tx-fresh", "file_name": "fresh.bin"}
    )
    assert after_stale is None
    assert [p.name for p in drop_dir.glob(".part-*.tmp")] == [".part-tx-fresh.tmp"]
    manager.clear_all()
    assert list(drop_dir.glob(".part-*.tmp")) == []

    # Verify RemoteAssistSupervisor._standby_loop clears inflight .part files on disconnect
    standby_drop_dir = tmp_path / "standby-drops"

    class FakeStandbyWs:
        def __init__(self, supervisor: RemoteAssistSupervisor) -> None:
            self._sent_begin = False
            self._supervisor = supervisor

        def recv(self, timeout: float = 15.0):
            if not self._sent_begin:
                self._sent_begin = True
                return (
                    "text",
                    json.dumps(
                        {
                            "type": "file_drop_begin",
                            "transfer_id": "leak-check-1",
                            "file_name": "partial.bin",
                        }
                    ),
                )
            # Confirm .part file exists while connected, then simulate abrupt socket drop
            assert (standby_drop_dir / ".part-leak-check-1.tmp").is_file()
            self._supervisor._stop_event.set()
            raise WebSocketError("simulated disconnect")

        def send_text(self, _raw: str) -> None:
            pass

        def close(self) -> None:
            pass

    client = SimpleNamespace(
        base_url="http://127.0.0.1:43080",
        worker_token="ahw_tok",
        trust_env=False,
        issue_remote_assist_ws_ticket=lambda _sid: {"ticket": "t"},
    )
    sup = RemoteAssistSupervisor(client=client, worker_id="w1", runtime_dir=tmp_path / "rt")
    sup.file_drop_manager = RemoteFileDropManager(drop_dir=standby_drop_dir, is_locked_fn=lambda: False)
    monkeypatch.setattr(ra_module, "connect_websocket", lambda *_a, **_kw: FakeStandbyWs(sup))

    sup._standby_loop()
    assert list(standby_drop_dir.glob(".part-*.tmp")) == []
    assert sup.file_drop_manager._inflight == {}

