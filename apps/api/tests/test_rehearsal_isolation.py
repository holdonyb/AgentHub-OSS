from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location("isolated_api_smoke", ROOT / "scripts/isolated-api-smoke.py")
smoke = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(smoke)


def test_http_smoke_refuses_without_linux_namespace():
    if smoke.sys.platform == "linux":
        pytest.skip("The remaining tests exercise explicit Linux boundaries")
    with pytest.raises(RuntimeError, match="Linux"):
        smoke.isolation_check()


@pytest.mark.parametrize("same_network,capabilities,readable_production", [
    (True, 0, False), (False, 1, False), (False, 0, True), (False, 0, False),
])
def test_http_smoke_requires_every_os_boundary(monkeypatch, same_network, capabilities, readable_production):
    monkeypatch.delenv("AGENTHUB_REHEARSAL_HOST_NETNS", raising=False)
    monkeypatch.setattr(smoke.sys, "platform", "linux")
    monkeypatch.setattr(smoke.os, "O_DIRECTORY", getattr(smoke.os, "O_DIRECTORY", 0), raising=False)
    stat, read_text, open_file, close_file = smoke.os.stat, Path.read_text, smoke.os.open, smoke.os.close
    def fake_stat(path, *args, **kwargs):
        if path == "/proc/self/ns/net":
            return SimpleNamespace(st_ino=1 if same_network else 2)
        if path == "/proc/1/ns/net":
            return SimpleNamespace(st_ino=1)
        return stat(path, *args, **kwargs)
    def fake_read(path, *args, **kwargs):
        if path.as_posix() == "/proc/self/status":
            return f"CapEff:\t{capabilities:016x}\n"
        return read_text(path, *args, **kwargs)
    def fake_open(path, *args, **kwargs):
        if path in ("/var/lib/agenthub", "/opt/agenthub"):
            if readable_production:
                return 99999
            raise PermissionError("synthetic boundary")
        return open_file(path, *args, **kwargs)
    monkeypatch.setattr(smoke.os, "stat", fake_stat)
    monkeypatch.setattr(Path, "read_text", fake_read)
    monkeypatch.setattr(smoke.os, "open", fake_open)
    monkeypatch.setattr(smoke.os, "close", lambda descriptor: None if descriptor == 99999 else close_file(descriptor))
    if same_network or capabilities or readable_production:
        with pytest.raises(RuntimeError):
            smoke.isolation_check()
    else:
        assert all(smoke.isolation_check().values())


@pytest.mark.parametrize("recorded,allowed", [("1", True), ("2", False), ("0", False), ("-1", False), ("unknown", False)])
def test_recorded_host_namespace_without_pid_one_access(monkeypatch, recorded, allowed):
    monkeypatch.setattr(smoke.sys, "platform", "linux")
    monkeypatch.setenv("AGENTHUB_REHEARSAL_HOST_NETNS", recorded)
    monkeypatch.setattr(smoke.os, "O_DIRECTORY", getattr(smoke.os, "O_DIRECTORY", 0), raising=False)
    original_stat, original_read, original_open = smoke.os.stat, Path.read_text, smoke.os.open
    def fake_stat(path, *args, **kwargs):
        if path == "/proc/1/ns/net":
            raise PermissionError("PID 1 namespace inaccessible after capability drop")
        if path == "/proc/self/ns/net":
            return SimpleNamespace(st_ino=2)
        return original_stat(path, *args, **kwargs)
    def fake_read(path, *args, **kwargs):
        return "CapEff:\t0000000000000000\n" if path.as_posix() == "/proc/self/status" else original_read(path, *args, **kwargs)
    def fake_open(path, *args, **kwargs):
        if path in ("/var/lib/agenthub", "/opt/agenthub"):
            raise PermissionError("production inaccessible")
        return original_open(path, *args, **kwargs)
    monkeypatch.setattr(smoke.os, "stat", fake_stat)
    monkeypatch.setattr(Path, "read_text", fake_read)
    monkeypatch.setattr(smoke.os, "open", fake_open)
    if allowed:
        assert all(smoke.isolation_check().values())
    else:
        with pytest.raises(RuntimeError):
            smoke.isolation_check()
