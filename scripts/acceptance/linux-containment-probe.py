"""Opt-in, synthetic Linux strict-process acceptance; no API, Worker or model.

Run inside the candidate checkout, or pass --source-root for an exported Worker
tree. The operator supplies an exclusive, already created cgroup v2 delegation.
Only this probe process moves into it; mounts/controllers/services are unchanged.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        # Diagnostic only: teardown is enforced by cgroup.kill/populated, never
        # by a snapshot of /proc descendants. A dead zombie cannot write markers.
        return Path(f"/proc/{pid}/stat").read_text().split(")", 1)[1].split()[0] != "Z"
    except (ProcessLookupError, FileNotFoundError):
        return False


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-synthetic-processes", action="store_true", required=True)
    parser.add_argument("--cgroup-root", required=True)
    parser.add_argument("--source-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--temp-root", type=Path)
    args = parser.parse_args()
    if not sys.platform.startswith("linux"):
        parser.error("This acceptance probe requires Linux")
    source = args.source_root.resolve(strict=True)
    sys.path[:0] = [str(source / "workers/shared"), str(source / "packages/protocol")]
    from agenthub_worker.linux_cgroup import CGROUP_ROOT_ENV, LinuxWorkCgroup, WorkContainmentUnavailable
    from agenthub_worker.strict_process import WorkExecutionCancelled, run_strict_process, strict_process_supported

    root = Path(args.cgroup_root)
    if not root.is_absolute() or not root.is_dir():
        parser.error("Supply an existing, absolute, exclusive cgroup v2 directory")
    root = root.resolve(strict=True)
    if any(path.is_dir() for path in root.iterdir()):
        parser.error("The probe delegation must have no existing child cgroups")
    if (root / "cgroup.procs").read_text().strip():
        parser.error("The probe delegation must contain no existing processes")
    # This is an explicitly requested, disposable probe process, not a service.
    (root / "cgroup.procs").write_text(str(os.getpid()))

    os.environ.pop(CGROUP_ROOT_ENV, None)
    assert strict_process_supported() is False, "Missing delegation advertised strict support"
    try:
        run_strict_process([sys.executable, "-c", "raise SystemExit(99)"], cwd=str(source), env=None,
                           timeout_seconds=1, cancellation_event=None)
    except WorkContainmentUnavailable:
        pass
    else:
        raise AssertionError("Uncontained strict execution was accepted")

    # Ordinary input still takes the legacy executor path without delegation.
    # This only runs synthetic Python text; no provider CLI or model is invoked.
    from agenthub_worker.executor import _run_backend_command
    assert "legacy-synthetic-ok" in _run_backend_command(
        [sys.executable, "-c", "print('legacy-synthetic-ok')"], str(source), 5)

    os.environ[CGROUP_ROOT_ENV] = str(root)
    assert strict_process_supported(), "Delegation or kernel cgroup.kill is unavailable"
    owned_groups = []
    original_create = LinuxWorkCgroup.create.__func__

    def recording_create(cls):
        group = original_create(cls)
        owned_groups.append(group.path)
        return group

    LinuxWorkCgroup.create = classmethod(recording_create)
    results = []
    try:
        with tempfile.TemporaryDirectory(prefix="agenthub-containment-", dir=args.temp_root) as directory:
            directory = Path(directory)
            for finish in ("cancel", "normal_exit"):
                current = directory / finish
                current.mkdir()
                marker = current / "marker"
                identities = current / "pids.json"
                child = current / "child.py"
                child.write_text("import pathlib,time\np=pathlib.Path(" + repr(str(marker)) + ")\n"
                                 "for i in range(1500):\n p.write_text(str(i)); time.sleep(0.02)\n")
                parent = current / "parent.py"
                parent.write_text(
                    "import json,os,pathlib,subprocess,sys,time\n"
                    f"p=subprocess.Popen([sys.executable,{str(child)!r}],start_new_session=True,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
                    f"pathlib.Path({str(identities)!r}).write_text(json.dumps({{'parent':os.getpid(),'child':p.pid,'sid':os.getsid(p.pid)}}))\n"
                    f"marker=pathlib.Path({str(marker)!r})\n"
                    "deadline=time.monotonic()+5\n"
                    "while not marker.exists() and time.monotonic()<deadline: time.sleep(0.01)\n"
                    "assert marker.exists()\n"
                    + ("time.sleep(30)\n" if finish == "cancel" else "print('synthetic normal exit')\n"))
                cancellation = threading.Event()
                with ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(run_strict_process, [sys.executable, str(parent)],
                        cwd=str(current), env=None, timeout_seconds=10, cancellation_event=cancellation)
                    try:
                        deadline = time.monotonic() + 6
                        while (not marker.exists() or not identities.exists()) and not future.done() and time.monotonic() < deadline:
                            time.sleep(0.02)
                        assert marker.exists() and identities.exists(), "Synthetic detached child did not start"
                        pids = json.loads(identities.read_text())
                        assert pids["child"] == pids["sid"] and pids["child"] != pids["parent"]
                        if finish == "cancel":
                            cancellation.set()
                            try:
                                future.result(timeout=10)
                            except WorkExecutionCancelled:
                                pass
                            else:
                                raise AssertionError("Cancelled execution produced success")
                        else:
                            completed, truncated = future.result(timeout=10)
                            assert completed.returncode == 0 and not truncated
                        assert not alive(pids["parent"]) and not alive(pids["child"])
                        value = marker.read_bytes()
                        time.sleep(0.2)
                        assert marker.read_bytes() == value, "Detached child continued writing"
                        assert not any(path.exists() for path in owned_groups), "Owned cgroup was not empty/removed"
                        results.append({"case": finish, "detached_child_stopped": True,
                                        "parent_stopped": True, "marker_stopped": True, "cgroup_empty": True})
                    finally:
                        cancellation.set()

            # A separate synthetic Worker owns the lifetime pipe. SIGKILL it
            # without running Python finally blocks; the independent guardian
            # must stop both the CLI and its detached child, then exit itself.
            current = directory / "worker_sigkill"
            current.mkdir()
            marker = current / "marker"
            identities = current / "pids.json"
            group_file = current / "group"
            guardian_file = current / "guardian"
            child = current / "child.py"
            child.write_text("import pathlib,time\np=pathlib.Path(" + repr(str(marker)) + ")\n"
                             "for i in range(1500):\n p.write_text(str(i)); time.sleep(0.02)\n")
            parent = current / "parent.py"
            parent.write_text(
                "import json,os,pathlib,subprocess,sys,time\n"
                f"p=subprocess.Popen([sys.executable,{str(child)!r}],start_new_session=True,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
                f"pathlib.Path({str(identities)!r}).write_text(json.dumps({{'parent':os.getpid(),'child':p.pid,'sid':os.getsid(p.pid)}}))\n"
                "time.sleep(30)\n")
            driver = current / "worker.py"
            driver.write_text(
                "import pathlib,sys\n"
                f"sys.path[:0]={[str(source / 'workers/shared'), str(source / 'packages/protocol')]!r}\n"
                "from agenthub_worker.linux_cgroup import LinuxWorkCgroup,LinuxWorkGuardian\n"
                "from agenthub_worker.strict_process import run_strict_process\n"
                "create=LinuxWorkCgroup.create.__func__\n"
                "def recorded(cls):\n g=create(cls)\n"
                f" pathlib.Path({str(group_file)!r}).write_text(str(g.path))\n return g\n"
                "LinuxWorkCgroup.create=classmethod(recorded)\n"
                "init=LinuxWorkGuardian.__init__\n"
                "def guardian(self,*args):\n init(self,*args)\n"
                f" pathlib.Path({str(guardian_file)!r}).write_text(str(self.process.pid))\n"
                "LinuxWorkGuardian.__init__=guardian\n"
                f"run_strict_process([sys.executable,{str(parent)!r}],cwd={str(current)!r},env=None,timeout_seconds=15,cancellation_event=None)\n")
            stderr_path = current / "worker.stderr.log"
            with stderr_path.open("wb") as stderr_stream:
                worker = subprocess.Popen([sys.executable, "-I", str(driver)], stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=stderr_stream, start_new_session=True)
            try:
                deadline = time.monotonic() + 6
                while not all(path.exists() for path in (marker, identities, group_file, guardian_file)) and worker.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                ready = {path.name: path.exists() for path in (marker, identities, group_file, guardian_file)}
                if not all(ready.values()):
                    with stderr_path.open("rb") as diagnostics:
                        diagnostics.seek(0, os.SEEK_END)
                        diagnostics.seek(max(0, diagnostics.tell() - 8192))
                        tail = diagnostics.read(8192).decode("utf-8", errors="replace")
                    # This is a synthetic fixture's bounded traceback, not model
                    # output. Preserve it in the parent acceptance log before
                    # TemporaryDirectory cleans the generated fixture files.
                    raise RuntimeError(f"Synthetic Worker startup failed: exit={worker.poll()}, ready={ready}, stderr={tail!r}")
                pids = json.loads(identities.read_text())
                guardian_pid = int(guardian_file.read_text())
                group_path = Path(group_file.read_text())
                assert group_path.parent == root and group_path.name.startswith("agenthub-work-")
                owned_groups.append(group_path)
                assert pids["sid"] == pids["child"] and alive(pids["child"])
                worker.kill()
                worker.wait(timeout=5)
                deadline = time.monotonic() + 5
                while any(alive(pid) for pid in (*pids.values(), guardian_pid)) and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert not any(alive(pid) for pid in (*pids.values(), guardian_pid)), "Worker death left a CLI, detached child or guardian running"
                assert "populated 0" in (group_path / "cgroup.events").read_text()
                value = marker.read_bytes()
                time.sleep(0.2)
                assert marker.read_bytes() == value
                group_path.rmdir()  # Empty metadata only; the guardian killed processes.
                results.append({"case": "worker_sigkill", "detached_child_stopped": True,
                    "parent_stopped": True, "guardian_stopped": True, "marker_stopped": True, "cgroup_empty": True})
            finally:
                if worker.poll() is None:
                    worker.kill()
                    worker.wait(timeout=5)
    finally:
        LinuxWorkCgroup.create = classmethod(original_create)
        # Emergency cleanup only targets groups this probe itself created. Never
        # kill the parent delegation, SSH, a service, or an arbitrary PID tree.
        for path in owned_groups:
            if path.exists():
                (path / "cgroup.kill").write_text("1")
    print(json.dumps({"status": "passed", "missing_delegation_rejected": True,
        "legacy_input_without_delegation": True, "cases": results}, separators=(",", ":")))


if __name__ == "__main__":
    main()
