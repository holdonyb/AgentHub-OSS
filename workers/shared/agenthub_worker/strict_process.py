"""Owned, cancellable CLI processes for fenced Work execution only."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from typing import BinaryIO, Callable

from agenthub_worker.linux_cgroup import (
    CONTAINMENT_FAULTED, LinuxWorkCgroup, LinuxWorkGuardian,
    WorkContainmentUnavailable, linux_containment_available,
)


MAX_STDOUT_BYTES = 1024 * 1024
MAX_STDERR_BYTES = 64 * 1024


class WorkExecutionCancelled(RuntimeError):
    pass


def strict_process_supported() -> bool:
    if os.name == "nt":
        return True  # Per-process Job Object assignment still fails closed.
    return sys.platform.startswith("linux") and linux_containment_available()


class _BoundedCapture:
    def __init__(self, limit: int, stop_on_line: Callable[[bytes], bool] | None = None) -> None:
        self.limit = limit
        self.stop_on_line = stop_on_line
        self.rejected = threading.Event()
        self.data = bytearray()
        self.truncated = False

    def drain(self, stream: BinaryIO) -> None:
        try:
            cursor = 0
            read = getattr(stream, "read1", stream.read)
            while chunk := read(8192):
                remaining = max(0, self.limit - len(self.data))
                self.data.extend(chunk[:remaining])
                self.truncated = self.truncated or len(chunk) > remaining
                if self.stop_on_line and remaining and not self.rejected.is_set():
                    while (end := self.data.find(b"\n", cursor)) != -1:
                        if self.stop_on_line(bytes(self.data[cursor:end])):
                            self.rejected.set()
                            break
                        cursor = end + 1
        finally:
            stream.close()

    def text(self) -> str:
        return self.data.decode("utf-8", errors="replace")


class _WindowsJob:
    """Kill descendants when the owned handle closes, including orphaned children."""
    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        import ctypes
        from ctypes import wintypes

        class BasicLimits(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
            )]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BasicLimits), ("IoInfo", IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel.SetInformationJobObject.restype = wintypes.BOOL
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        self.kernel = kernel
        self.handle = kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error
        if not kernel.AssignProcessToJobObject(self.handle, int(process._handle)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def close(self) -> None:
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


def terminate_owned_process_tree(process: subprocess.Popen[bytes]) -> None:
    if os.name == "nt":
        if process.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=10,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
            if process.poll() is None:
                process.kill()
    else:
        # Best-effort legacy cleanup only; detached descendants require cgroups.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def run_strict_process(
    args: list[str], *, cwd: str | None, env: dict[str, str] | None,
    timeout_seconds: int, cancellation_event: threading.Event | None,
    reject_provider_capacity: Callable[[bytes], bool] | None = None,
) -> tuple[subprocess.CompletedProcess[str], bool]:
    if cancellation_event is not None and cancellation_event.is_set():
        raise WorkExecutionCancelled("Work execution was cancelled before starting")
    group: LinuxWorkCgroup | None = None
    guardian: LinuxWorkGuardian | None = None
    gate_read = gate_write = None
    launch_options: dict = {}
    command = args
    if os.name != "nt":
        if not sys.platform.startswith("linux"):
            raise WorkContainmentUnavailable("Strict Work process containment is unavailable on this platform")
        # Creation/probing happens before Popen. The trusted bootstrap attaches
        # itself before exec: even immediately detached provider children inherit
        # the owned cgroup. No process-group-only fallback is permitted.
        group = LinuxWorkCgroup.create()
        try:
            gate_read, gate_write = os.pipe2(os.O_CLOEXEC)
            command = group.command(args, gate_read)
            launch_options["pass_fds"] = (group.process_fd, gate_read)
        except BaseException:
            group.close()
            raise
    try:
        if cancellation_event is not None and cancellation_event.is_set():
            raise WorkExecutionCancelled("Work execution was cancelled before starting")
        process = subprocess.Popen(
            command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            start_new_session=os.name != "nt", **launch_options,
        )
    except BaseException:
        if gate_write is not None:
            os.close(gate_write)
        if group is not None:
            group.close()
        raise
    finally:
        if gate_read is not None:
            os.close(gate_read)
    stdout = _BoundedCapture(MAX_STDOUT_BYTES, reject_provider_capacity)
    stderr = _BoundedCapture(MAX_STDERR_BYTES)
    readers: list[threading.Thread] = []
    job: _WindowsJob | None = None
    try:
        if os.name == "nt":
            # Fail closed if the host cannot own/terminate the process tree.
            job = _WindowsJob(process)
        else:
            guardian = LinuxWorkGuardian(group, process)
            if cancellation_event is not None and cancellation_event.is_set():
                raise WorkExecutionCancelled("Work execution was cancelled before starting")
            try:
                os.write(gate_write, b"G")
            except OSError as error:
                CONTAINMENT_FAULTED.set()
                raise WorkContainmentUnavailable("Strict Work launcher could not enter containment") from error
            os.close(gate_write)
            gate_write = None
        assert process.stdout is not None and process.stderr is not None
        for capture, stream in ((stdout, process.stdout), (stderr, process.stderr)):
            reader = threading.Thread(target=capture.drain, args=(stream,), daemon=True)
            reader.start()
            readers.append(reader)
        deadline = time.monotonic() + timeout_seconds
        while True:
            if guardian is not None:
                guardian.check()
            if cancellation_event is not None and cancellation_event.is_set():
                raise WorkExecutionCancelled("Work execution was cancelled; owned CLI stopped")
            if process.poll() is not None:
                break
            if stdout.rejected.is_set():
                raise RuntimeError("WORK_PROVIDER_AT_CAPACITY")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(f"Work CLI timed out after {timeout_seconds} seconds")
            try:
                process.wait(timeout=min(0.2, remaining))
            except subprocess.TimeoutExpired:
                pass
    finally:
        try:
            if group is not None:
                # First kill the owned launcher/main PID so it cannot join the
                # group after an empty-group kill. cgroup.kill then handles all
                # descendants, including setsid/double-fork children. This also
                # cleans dangling children after an otherwise successful exit.
                try:
                    if process.poll() is None:
                        process.kill()
                    if gate_write is not None:
                        os.close(gate_write)
                    if guardian is not None:
                        guardian.close()
                finally:
                    try:
                        group.close()
                    except Exception as error:
                        CONTAINMENT_FAULTED.set()
                        raise WorkContainmentUnavailable("Strict Work process cleanup failed; completion is refused") from error
            else:
                if job is not None:
                    job.close()
                terminate_owned_process_tree(process)
        finally:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
            for reader in readers:
                reader.join(timeout=2)
    if any(reader.is_alive() for reader in readers):
        raise RuntimeError("Work CLI output did not close after process exit")
    if cancellation_event is not None and cancellation_event.is_set():
        raise WorkExecutionCancelled("Work execution was cancelled; report discarded")
    if process.returncode and stdout.rejected.is_set():
        raise RuntimeError("WORK_PROVIDER_AT_CAPACITY")
    return subprocess.CompletedProcess(args, process.returncode, stdout.text(), stderr.text()), stdout.truncated
