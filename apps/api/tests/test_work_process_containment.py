from __future__ import annotations

import io
from pathlib import PurePosixPath
from types import SimpleNamespace
import threading

import pytest

from agenthub_worker import strict_process
from agenthub_worker.linux_cgroup import LinuxWorkGuardian, WorkContainmentUnavailable, _validate_cgroup2_root


@pytest.fixture(autouse=True)
def preserve_fault_latch():
    previously_faulted = strict_process.CONTAINMENT_FAULTED.is_set()
    strict_process.CONTAINMENT_FAULTED.clear()
    yield
    strict_process.CONTAINMENT_FAULTED.clear()
    if previously_faulted:
        strict_process.CONTAINMENT_FAULTED.set()


def _linux_os():
    return SimpleNamespace(name="posix", O_CLOEXEC=0, pipe2=lambda flags: (43, 44),
                           close=lambda fd: None, write=lambda fd, data: len(data))


HYBRID = """24 1 0:20 / /sys/fs/cgroup rw - tmpfs tmpfs rw
25 24 0:21 / /sys/fs/cgroup/unified rw - cgroup2 cgroup rw
26 24 0:22 / /sys/fs/cgroup/memory rw - cgroup cgroup rw,memory
"""


def test_hybrid_uses_actual_cgroup2_mount_and_worker_membership():
    _validate_cgroup2_root(PurePosixPath("/sys/fs/cgroup/unified/agenthub"), HYBRID,
                          "3:memory:/user.slice\n0::/agenthub/worker\n")


@pytest.mark.parametrize("root,membership,extra_mount", [
    ("/tmp/pretend-cgroup", "0::/", ""),
    ("/sys/fs/cgroup/memory/agenthub", "0::/agenthub", ""),
    ("/sys/fs/cgroup/unified/agenthub", "0::/other-worker", ""),
    ("/sys/fs/cgroup/unified/agenthub", "3:memory:/agenthub", ""),
    ("/sys/fs/cgroup/unified/agenthub", "0::/agenthub", "27 25 0:24 / /sys/fs/cgroup/unified/agenthub rw - tmpfs tmpfs rw\n"),
])
def test_ordinary_files_v1_unrelated_delegations_and_overmounts_are_rejected(root, membership, extra_mount):
    with pytest.raises(WorkContainmentUnavailable):
        _validate_cgroup2_root(PurePosixPath(root), HYBRID + extra_mount, membership)


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_no_containment_never_spawns_strict_cli(monkeypatch, platform):
    monkeypatch.setattr(strict_process, "os", _linux_os())
    monkeypatch.setattr(strict_process, "sys", SimpleNamespace(platform=platform))
    def unavailable():
        raise WorkContainmentUnavailable("No delegation or kernel cgroup.kill")
    monkeypatch.setattr(strict_process.LinuxWorkCgroup, "create", unavailable)
    monkeypatch.setattr(strict_process.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("CLI must not start"))
    assert strict_process.strict_process_supported() is False
    with pytest.raises(WorkContainmentUnavailable):
        strict_process.run_strict_process(["synthetic-cli"], cwd=None, env=None,
            timeout_seconds=1, cancellation_event=None)


@pytest.mark.parametrize("finish", ["cancel", "success", "spawn_failure"])
def test_cgroup_launch_and_cleanup_order(monkeypatch, finish):
    monkeypatch.setattr(strict_process, "os", _linux_os())
    monkeypatch.setattr(strict_process, "sys", SimpleNamespace(platform="linux"))
    events = []
    cancellation = threading.Event()
    process = SimpleNamespace(stdout=io.BytesIO(b"synthetic report"), stderr=io.BytesIO(), returncode=0)
    process.poll = lambda: None if finish == "cancel" else 0
    process.kill = lambda: events.append("parent-kill")
    process.wait = lambda timeout: 0
    group = SimpleNamespace(process_fd=42, command=lambda args, gate: ["trusted-bootstrap", *args],
                            close=lambda: events.append("cgroup-kill-and-empty"))
    guardian = SimpleNamespace(check=lambda: None, close=lambda: events.append("guardian-stop"))
    monkeypatch.setattr(strict_process, "LinuxWorkGuardian", lambda group, process: guardian)
    monkeypatch.setattr(strict_process.LinuxWorkCgroup, "create", lambda: group)
    def spawn(args, **kwargs):
        assert args == ["trusted-bootstrap", "synthetic-cli"]
        assert kwargs["pass_fds"] == (42, 43)
        events.append("spawn-contained-bootstrap")
        if finish == "spawn_failure":
            raise OSError("synthetic spawn failure")
        if finish == "cancel":
            cancellation.set()
        return process
    monkeypatch.setattr(strict_process.subprocess, "Popen", spawn)
    if finish == "success":
        result, truncated = strict_process.run_strict_process(["synthetic-cli"], cwd=None, env=None,
            timeout_seconds=1, cancellation_event=cancellation)
        assert result.stdout == "synthetic report" and not truncated
    else:
        with pytest.raises(strict_process.WorkExecutionCancelled if finish == "cancel" else OSError):
            strict_process.run_strict_process(["synthetic-cli"], cwd=None, env=None,
                timeout_seconds=1, cancellation_event=cancellation)
    assert events == ["spawn-contained-bootstrap", *(["parent-kill"] if finish == "cancel" else []),
                      *(["guardian-stop"] if finish != "spawn_failure" else []), "cgroup-kill-and-empty"]


def test_unconfirmed_cgroup_teardown_cannot_produce_success(monkeypatch):
    monkeypatch.setattr(strict_process, "os", _linux_os())
    monkeypatch.setattr(strict_process, "sys", SimpleNamespace(platform="linux"))
    def failed_close():
        raise WorkContainmentUnavailable("cgroup still populated")
    group = SimpleNamespace(process_fd=42, command=lambda args, gate: args, close=failed_close)
    monkeypatch.setattr(strict_process.LinuxWorkCgroup, "create", lambda: group)
    monkeypatch.setattr(strict_process, "LinuxWorkGuardian", lambda group, process: SimpleNamespace(check=lambda: None, close=lambda: None))
    process = SimpleNamespace(stdout=io.BytesIO(b"must not count"), stderr=io.BytesIO(),
                              poll=lambda: 0, wait=lambda timeout: 0, returncode=0)
    monkeypatch.setattr(strict_process.subprocess, "Popen", lambda *args, **kwargs: process)
    with pytest.raises(WorkContainmentUnavailable):
        strict_process.run_strict_process(["synthetic-cli"], cwd=None, env=None,
            timeout_seconds=1, cancellation_event=None)


def test_guardian_failure_withdraws_capability_until_worker_restart(monkeypatch):
    monkeypatch.setattr(strict_process, "os", _linux_os())
    monkeypatch.setattr(strict_process, "sys", SimpleNamespace(platform="linux"))
    guardian = object.__new__(LinuxWorkGuardian)
    guardian.process = SimpleNamespace(poll=lambda: -9)
    with pytest.raises(WorkContainmentUnavailable):
        guardian.check()
    assert strict_process.CONTAINMENT_FAULTED.is_set()
    assert strict_process.strict_process_supported() is False


def test_guardian_start_failure_never_releases_cli_gate(monkeypatch):
    writes = []
    fake_os = _linux_os()
    fake_os.write = lambda fd, data: writes.append((fd, data))
    monkeypatch.setattr(strict_process, "os", fake_os)
    monkeypatch.setattr(strict_process, "sys", SimpleNamespace(platform="linux"))
    stopped = []
    group = SimpleNamespace(process_fd=42, command=lambda args, gate: args,
                            close=lambda: stopped.append("group"))
    monkeypatch.setattr(strict_process.LinuxWorkCgroup, "create", lambda: group)
    process = SimpleNamespace(stdout=io.BytesIO(), stderr=io.BytesIO(), poll=lambda: None,
        kill=lambda: stopped.append("launcher"), wait=lambda timeout: 0)
    monkeypatch.setattr(strict_process.subprocess, "Popen", lambda *args, **kwargs: process)
    def failed_guardian(*args):
        raise WorkContainmentUnavailable("synthetic guardian startup failure")
    monkeypatch.setattr(strict_process, "LinuxWorkGuardian", failed_guardian)
    with pytest.raises(WorkContainmentUnavailable):
        strict_process.run_strict_process(["synthetic-cli"], cwd=None, env=None,
            timeout_seconds=1, cancellation_event=None)
    assert writes == []
    assert stopped == ["launcher", "group"]
