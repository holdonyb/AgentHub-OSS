"""Explicitly delegated cgroup v2 lifecycle containment for strict Work CLIs.

No controllers, mounts or service settings are changed here. A process group is
not an adequate substitute: a CLI descendant may start its own session.
"""
from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
import re
import select
import signal
import subprocess
import sys
import threading
import time
from uuid import uuid4


CGROUP_ROOT_ENV = "AGENTHUB_WORK_EXECUTION_CGROUP_ROOT"
CONTAINMENT_FAULTED = threading.Event()


class WorkContainmentUnavailable(RuntimeError):
    pass


def _mount_path(value: str) -> PurePosixPath:
    # mountinfo uses octal escapes for whitespace and backslashes.
    return PurePosixPath(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value))


def _validate_cgroup2_root(root: Path, mountinfo: str, membership: str) -> None:
    root = PurePosixPath(root.as_posix())
    mounts = []
    for line in mountinfo.splitlines():
        fields = line.split()
        if "-" not in fields or len(fields) < 7:
            continue
        separator = fields.index("-")
        if len(fields) <= separator + 1:
            continue
        mount = _mount_path(fields[4])
        if root.is_relative_to(mount):
            mounts.append((len(mount.parts), mount, _mount_path(fields[3]), fields[separator + 1]))
    if not mounts:
        raise WorkContainmentUnavailable("Strict Work requires a delegated cgroup v2 mount")
    _, mount, hierarchy_root, filesystem = max(mounts, key=lambda item: item[0])
    if filesystem != "cgroup2":
        raise WorkContainmentUnavailable("Strict Work requires a delegated cgroup v2 mount")
    own_paths = [PurePosixPath(line[3:]) for line in membership.splitlines() if line.startswith("0::/")]
    delegated = hierarchy_root / root.relative_to(mount)
    # Joining a descendant requires write access at the common ancestor. Only
    # accept a delegation containing this Worker, never an unrelated subtree.
    if len(own_paths) != 1 or not own_paths[0].is_relative_to(delegated):
        raise WorkContainmentUnavailable("The Worker must run within its delegated cgroup subtree")


# -I -S prevents local cwd/PYTHONPATH/site code from running before containment.
# This trusted process cannot execute the CLI if attachment fails. The fd is
# pinned to the owned kernel cgroup and is closed before any provider code runs.
_BOOTSTRAP = """import os, sys
fd = int(sys.argv[1])
gate = int(sys.argv[2])
try:
    os.write(fd, b'0')
    os.close(fd)
    if os.read(gate, 1) != b'G':
        os._exit(125)
    os.close(gate)
except OSError:
    os._exit(125)
os.execvpe(sys.argv[3], sys.argv[3:], os.environ)
"""


# An invocation-scoped guardian runs outside the Work cgroup. Only the Worker
# holds the write end of its lifetime pipe. Worker SIGKILL closes that pipe; the
# guardian kills the exact launcher through a pidfd and then its entire cgroup.
# The CLI's startup gate is released only after this guardian is ready.
_GUARDIAN = """import os, signal, sys
life, kill, pid, ready = map(int, sys.argv[1:])
os.write(ready, b'R')
os.close(ready)
try:
    while os.read(life, 1):
        pass
finally:
    try:
        signal.pidfd_send_signal(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    os.lseek(kill, 0, os.SEEK_SET)
    os.write(kill, b'1')
"""


class LinuxWorkGuardian:
    def __init__(self, group: "LinuxWorkCgroup", process: subprocess.Popen[bytes]) -> None:
        self.process = None
        self.lifetime_fd = None
        descriptors = []
        try:
            pid_fd = os.pidfd_open(process.pid)
            descriptors.append(pid_fd)
            life_read, self.lifetime_fd = os.pipe2(os.O_CLOEXEC)
            descriptors.append(life_read)
            ready_read, ready_write = os.pipe2(os.O_CLOEXEC)
            descriptors.extend([ready_read, ready_write])
            self.process = subprocess.Popen(
                [sys.executable, "-I", "-S", "-c", _GUARDIAN, str(life_read), str(group.kill_fd), str(pid_fd), str(ready_write)],
                cwd="/", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                pass_fds=(life_read, group.kill_fd, pid_fd, ready_write), start_new_session=True,
            )
            os.close(ready_write)
            descriptors.remove(ready_write)
            if not select.select([ready_read], [], [], 3)[0] or os.read(ready_read, 1) != b"R":
                raise WorkContainmentUnavailable("Strict Work lifetime guardian did not become ready")
            if self.process.poll() is not None:
                raise WorkContainmentUnavailable("Strict Work lifetime guardian exited before launch")
        except Exception as error:
            CONTAINMENT_FAULTED.set()
            self.close()
            raise WorkContainmentUnavailable("Strict Work lifetime guardian could not start") from error
        finally:
            for descriptor in descriptors:
                os.close(descriptor)

    def check(self) -> None:
        if self.process.poll() is not None:
            CONTAINMENT_FAULTED.set()
            raise WorkContainmentUnavailable("Strict Work lifetime guardian failed; Worker restart is required")

    def close(self) -> None:
        if self.lifetime_fd is not None:
            os.close(self.lifetime_fd)
            self.lifetime_fd = None
        if self.process is not None:
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                CONTAINMENT_FAULTED.set()
                self.process.kill()
                self.process.wait(timeout=3)
                raise WorkContainmentUnavailable("Strict Work lifetime guardian did not stop")
            if self.process.returncode != 0:
                CONTAINMENT_FAULTED.set()
                raise WorkContainmentUnavailable("Strict Work lifetime guardian failed")


class LinuxWorkCgroup:
    def __init__(self, path: Path, directory_fd: int, process_fd: int, kill_fd: int) -> None:
        self.path = path
        self.directory_fd = directory_fd
        self.process_fd = process_fd
        self.kill_fd = kill_fd
        self.closed = False

    @classmethod
    def create(cls) -> "LinuxWorkCgroup":
        if CONTAINMENT_FAULTED.is_set():
            raise WorkContainmentUnavailable("Strict Work containment failed; Worker restart is required")
        configured = os.environ.get(CGROUP_ROOT_ENV, "")
        if not sys.platform.startswith("linux") or not configured or not Path(configured).is_absolute():
            raise WorkContainmentUnavailable("Strict Work requires an explicit delegated cgroup v2 root")
        path = None
        handles: list[int] = []
        try:
            # The guardian must identify the launcher without a PID-reuse race.
            if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
                raise WorkContainmentUnavailable("Strict Work requires pidfd lifetime monitoring")
            pid_fd = os.pidfd_open(os.getpid())
            try:
                signal.pidfd_send_signal(pid_fd, 0)
            finally:
                os.close(pid_fd)
            root = Path(configured).resolve(strict=True)
            _validate_cgroup2_root(root, Path("/proc/self/mountinfo").read_text(), Path("/proc/self/cgroup").read_text())
            # Verify the common ancestor's migration permission without moving
            # the Worker or enabling resource controllers.
            parent_fd = os.open(root / "cgroup.procs", os.O_WRONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
            os.close(parent_fd)
            path = root / ("agenthub-work-" + uuid4().hex)
            path.mkdir(mode=0o700)
            directory_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
            handles.append(directory_fd)
            if (path / "cgroup.type").read_text().strip() != "domain":
                raise WorkContainmentUnavailable("Strict Work requires a domain cgroup")
            process_fd = os.open("cgroup.procs", os.O_WRONLY | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=directory_fd)
            handles.append(process_fd)
            kill_fd = os.open("cgroup.kill", os.O_WRONLY | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=directory_fd)
            handles.append(kill_fd)
            group = cls(path, directory_fd, process_fd, kill_fd)
            # Exercise the actual kernel interface on this empty owned group;
            # existence or access() alone does not prove cgroup.kill support.
            group.kill()
            if group.populated():
                raise WorkContainmentUnavailable("New strict Work cgroup is unexpectedly populated")
            return group
        except (OSError, ValueError, WorkContainmentUnavailable) as error:
            for handle in reversed(handles):
                os.close(handle)
            if path is not None:
                try:
                    path.rmdir()
                except OSError:
                    pass
            raise WorkContainmentUnavailable("Strict Work cgroup delegation or cgroup.kill is unavailable") from error

    def command(self, args: list[str], gate_fd: int) -> list[str]:
        return [sys.executable, "-I", "-S", "-c", _BOOTSTRAP, str(self.process_fd), str(gate_fd), *args]

    def kill(self) -> None:
        os.lseek(self.kill_fd, 0, os.SEEK_SET)
        os.write(self.kill_fd, b"1")

    def populated(self) -> bool:
        descriptor = os.open("cgroup.events", os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=self.directory_fd)
        with os.fdopen(descriptor) as stream:
            values = dict(line.split() for line in stream if line.strip())
        if values.get("populated") not in {"0", "1"}:
            raise WorkContainmentUnavailable("Cannot confirm strict Work cgroup process state")
        return values["populated"] == "1"

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self.kill()
            deadline = time.monotonic() + 3
            while self.populated():
                if time.monotonic() >= deadline:
                    raise WorkContainmentUnavailable("Strict Work cgroup did not stop; completion is refused")
                time.sleep(0.02)
        finally:
            for descriptor in (self.process_fd, self.kill_fd, self.directory_fd):
                os.close(descriptor)
        # Only remove our unique, now-empty group. Never recursively remove an
        # operator's delegation, another job's group, or any process by PID scan.
        self.path.rmdir()


def linux_containment_available() -> bool:
    try:
        LinuxWorkCgroup.create().close()
        return True
    except (OSError, ValueError, WorkContainmentUnavailable):
        return False
