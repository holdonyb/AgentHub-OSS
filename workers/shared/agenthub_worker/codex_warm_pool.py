"""Phase 2 isolated Codex app-server warm process pool and OS process containment."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any
from uuid import uuid4

from agenthub_worker.cli_resolver import (
    build_sanitized_child_env,
    resolve_windows_shim_command,
)
from agenthub_worker.linux_cgroup import (
    CONTAINMENT_FAULTED,
    LinuxWorkCgroup,
    LinuxWorkGuardian,
    WorkContainmentUnavailable,
    linux_containment_available,
)
from agenthub_worker.paths import normalize_workspace_root
from agenthub_worker.strict_process import (
    WorkExecutionCancelled,
    terminate_owned_process_tree,
)


WARM_POOL_ENABLED_ENV = "AGENTHUB_CODEX_WARM_POOL_ENABLED"
ALLOWED_WARM_SANDBOX_MODES = frozenset({"read-only", "workspace-write", "danger-full-access"})
ALLOWED_WARM_APPROVAL_POLICIES = frozenset({"never", "on-request", "on-failure", "untrusted"})
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

_CREATE_NO_WINDOW = 0x08000000
_CREATE_SUSPENDED = 0x00000004
_STARTF_USESTDHANDLES = 0x00000100
_HANDLE_FLAG_INHERIT = 0x00000001
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFO_CLASS = 9
_WAIT_OBJECT_0 = 0x00000000
_WAIT_TIMEOUT = 0x00000102
_INVALID_RESUME_COUNT = 0xFFFFFFFF


class CodexWarmPoolIsolationError(RuntimeError):
    """Raised when a Codex warm-pool lease or message correlation check fails closed."""


def is_codex_warm_pool_enabled(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    raw = str(source.get(WARM_POOL_ENABLED_ENV, "0") or "0").strip().lower()
    return raw in {"1", "true", "yes", "on", "enabled"}


@dataclass(frozen=True)
class CodexWarmPoolKey:
    worker_space_scope: str
    target_session_id: str
    launched_command_fp: str
    auth_fp: str
    canonical_workspace_root: str
    effective_sandbox_mode: str
    effective_approval_policy: str
    sanitized_env_sha256: str


@dataclass
class CodexDispatchTracker:
    may_have_dispatched: bool = False


@dataclass
class CodexTurnLeaseContext:
    lease_epoch: str
    expected_provider_thread_id: str
    known_past_turn_ids: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class CodexWarmPoolCandidate:
    key: CodexWarmPoolKey
    expected_provider_thread_id: str
    launched_argv: tuple[str, ...]
    sanitized_env: dict[str, str]
    canonical_workspace_root: str


def _sha256_json(payload: Any) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _file_fingerprint(path: Path) -> dict[str, Any]:
    try:
        st = path.stat()
    except OSError:
        return {"exists": False}
    mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
    content_sha256: str | None = None
    if st.st_size <= 2 * 1024 * 1024:
        try:
            content_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            content_sha256 = None
    return {
        "exists": True,
        "size": int(st.st_size),
        "mtime_ns": mtime_ns,
        "sha256": content_sha256,
    }


def compute_launched_command_fingerprint(launched_argv: Sequence[str]) -> str:
    argv_list = [str(part) for part in launched_argv]
    exe_meta: dict[str, Any] = {"exists": False}
    if argv_list:
        exe_path = Path(argv_list[0])
        try:
            resolved_exe = exe_path.resolve()
        except OSError:
            resolved_exe = exe_path
        try:
            st = resolved_exe.stat()
            exe_meta = {
                "exists": True,
                "resolved": str(resolved_exe),
                "size": int(st.st_size),
                "mtime_ns": int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000))),
            }
        except OSError:
            exe_meta = {"exists": False, "resolved": str(resolved_exe)}
    return _sha256_json({"argv": argv_list, "exe": exe_meta})


def compute_sanitized_env_sha256(sanitized_env: Mapping[str, str]) -> str:
    if os.name == "nt":
        items = sorted((str(k).upper(), str(v)) for k, v in sanitized_env.items())
    else:
        items = sorted((str(k), str(v)) for k, v in sanitized_env.items())
    return _sha256_json(items)


def _env_lookup(env: Mapping[str, str], name: str) -> str:
    if name in env:
        return str(env[name] or "")
    if os.name == "nt":
        target = name.upper()
        for key, value in env.items():
            if str(key).upper() == target:
                return str(value or "")
    return ""


def compute_codex_auth_fingerprint(env: Mapping[str, str] | None = None) -> str:
    """Compute a credential-value-redacted SHA-256 fingerprint of Codex auth & config state."""
    source = os.environ if env is None else env
    raw_home = _env_lookup(source, "USERPROFILE") or _env_lookup(source, "HOME") or str(Path.home())
    home = Path(raw_home)
    raw_codex_home = _env_lookup(source, "CODEX_HOME")
    codex_home = Path(raw_codex_home) if raw_codex_home.strip() else (home / ".codex")
    env_digests: dict[str, str | None] = {}
    for key_name in (
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_ORG_ID",
        "OPENAI_PROJECT_ID",
        "CODEX_API_KEY",
        "CODEX_HOME",
    ):
        val = _env_lookup(source, key_name)
        env_digests[key_name] = hashlib.sha256(val.encode("utf-8")).hexdigest() if val else None
    return _sha256_json(
        {
            "codex_home": str(codex_home),
            "auth_json": _file_fingerprint(codex_home / "auth.json"),
            "config_toml": _file_fingerprint(codex_home / "config.toml"),
            "env": env_digests,
        }
    )


def _is_subagent_job(job: dict[str, Any]) -> bool:
    if str(job.get("session_role") or "").strip().lower() == "subagent":
        return True
    payload = job.get("payload")
    if isinstance(payload, dict):
        if str(payload.get("session_role") or "").strip().lower() == "subagent":
            return True
        raw_controls = payload.get("controls")
        if isinstance(raw_controls, dict) and str(raw_controls.get("session_role") or "").strip().lower() == "subagent":
            return True
        target_session = payload.get("target_session")
        if isinstance(target_session, dict) and str(target_session.get("session_role") or "").strip().lower() == "subagent":
            return True
        handoff = payload.get("handoff_context")
        if isinstance(handoff, dict) and str(handoff.get("session_role") or "").strip().lower() == "subagent":
            return True
    target_sid = str(job.get("target_session_id") or "").strip()
    return ":agent-" in target_sid


def _has_declared_secret_refs(raw_controls: Mapping[str, Any]) -> bool:
    if "secret_refs" not in raw_controls:
        return False
    refs = raw_controls.get("secret_refs")
    if refs is None or refs is False:
        return False
    if isinstance(refs, (list, tuple, set, frozenset, dict, str, bytes)):
        return len(refs) > 0
    return True


def _resolve_effective_warm_controls(raw_controls: Mapping[str, Any], *, is_subagent: bool) -> tuple[str | None, str | None]:
    controls = {str(k): v for k, v in raw_controls.items() if isinstance(k, str) and not k.startswith("_")}
    if is_subagent:
        controls["yolo"] = False
        if str(controls.get("approval_mode") or "").strip().lower() in {"never", "yolo"}:
            controls.pop("approval_mode", None)
        if str(controls.get("approval_policy") or "").strip().lower() in {"never", "yolo"}:
            controls.pop("approval_policy", None)
        if str(controls.get("sandbox_mode") or "").strip().lower() == "danger-full-access":
            controls["sandbox_mode"] = "workspace-write"

    raw_sandbox = controls.get("sandbox_mode")
    if raw_sandbox is not None and raw_sandbox != "":
        if not isinstance(raw_sandbox, str):
            return None, None
        eff_sandbox = raw_sandbox.strip()
    elif controls.get("yolo") is True:
        eff_sandbox = "danger-full-access"
    else:
        eff_sandbox = ""

    has_mode = controls.get("approval_mode") not in (None, "")
    has_policy = controls.get("approval_policy") not in (None, "")
    if has_mode and has_policy:
        if not isinstance(controls.get("approval_mode"), str) or not isinstance(controls.get("approval_policy"), str):
            return None, None
        m_val = str(controls["approval_mode"]).strip()
        p_val = str(controls["approval_policy"]).strip()
        if m_val != p_val:
            return None, None
        eff_approval = m_val
    elif has_mode:
        if not isinstance(controls.get("approval_mode"), str):
            return None, None
        eff_approval = str(controls["approval_mode"]).strip()
    elif has_policy:
        if not isinstance(controls.get("approval_policy"), str):
            return None, None
        eff_approval = str(controls["approval_policy"]).strip()
    elif controls.get("yolo") is True:
        eff_approval = "never"
    else:
        eff_approval = ""

    if eff_sandbox not in ALLOWED_WARM_SANDBOX_MODES or eff_approval not in ALLOWED_WARM_APPROVAL_POLICIES:
        return None, None
    return eff_sandbox, eff_approval


def _host_os_name() -> str:
    return os.name


def _host_platform() -> str:
    return sys.platform


def warm_pool_containment_supported() -> bool:
    if _host_os_name() == "nt":
        return True
    if _host_platform().startswith("linux"):
        return linux_containment_available()
    return False


def evaluate_warm_pool_candidate(
    job: dict[str, Any],
    *,
    worker_id: str,
    warm_pool: "CodexWarmProcessPool | None",
    secret_env: Mapping[str, str] | None = None,
    executable: str,
    extra_env: Mapping[str, str] | None = None,
    base_env: Mapping[str, str] | None = None,
) -> tuple[CodexWarmPoolCandidate | None, str]:
    """Evaluate all C5 mandatory bypass conditions and build the 8-dimension isolation key."""
    if warm_pool is None or not warm_pool.enabled or warm_pool.is_closed:
        return None, "pool_disabled"

    raw_payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
    raw_controls = raw_payload.get("controls") if isinstance(raw_payload.get("controls"), dict) else {}

    if _has_declared_secret_refs(raw_controls):
        return None, "secret_refs"
    if secret_env:
        return None, "secret_env"
    if bool(raw_controls.get("disable_warm_pool")) or bool(raw_payload.get("disable_warm_pool")):
        return None, "disable_warm_pool"

    target_session_id = str(job.get("target_session_id") or "").strip()
    if not target_session_id or not SESSION_ID_RE.fullmatch(target_session_id):
        return None, "invalid_target_session_id"

    if "provider_thread_id" in raw_payload:
        provider_tid = str(raw_payload.get("provider_thread_id") or "").strip()
        if not provider_tid:
            return None, "invalid_provider_thread_id"
        expected_provider_thread_id = provider_tid
    else:
        expected_provider_thread_id = target_session_id

    eff_sandbox, eff_approval = _resolve_effective_warm_controls(
        raw_controls,
        is_subagent=_is_subagent_job(job),
    )
    if eff_sandbox is None or eff_approval is None:
        return None, "controls_not_in_safe_enum"

    if warm_pool.requires_os_containment and not warm_pool_containment_supported():
        return None, "containment_unavailable"

    raw_workspace = str(job.get("workspace_root") or ".").strip() or "."
    try:
        resolved_ws = Path(raw_workspace).resolve()
    except OSError:
        return None, "invalid_workspace_root"
    canonical_ws = normalize_workspace_root(str(resolved_ws))
    if os.name == "nt":
        canonical_ws_key = os.path.normcase(canonical_ws)
    else:
        canonical_ws_key = canonical_ws

    cmd_prefix = resolve_windows_shim_command(executable)
    launched_argv = tuple([*cmd_prefix, "app-server", "--listen", "stdio://", "--enable", "goals"])
    launched_command_fp = compute_launched_command_fingerprint(launched_argv)

    sanitized_env = build_sanitized_child_env(extra_env, base_env=base_env)
    sanitized_env_sha256 = compute_sanitized_env_sha256(sanitized_env)
    auth_fp = compute_codex_auth_fingerprint(sanitized_env)

    eff_worker_id = str(worker_id or job.get("worker_id") or "").strip()
    eff_space_id = str(job.get("space_id") or raw_payload.get("space_id") or "").strip()
    eff_namespace = str(job.get("namespace") or raw_payload.get("namespace") or "default").strip() or "default"
    worker_space_scope = f"{eff_worker_id}:{eff_space_id}:{eff_namespace}"

    key = CodexWarmPoolKey(
        worker_space_scope=worker_space_scope,
        target_session_id=target_session_id,
        launched_command_fp=launched_command_fp,
        auth_fp=auth_fp,
        canonical_workspace_root=canonical_ws_key,
        effective_sandbox_mode=eff_sandbox,
        effective_approval_policy=eff_approval,
        sanitized_env_sha256=sanitized_env_sha256,
    )
    return (
        CodexWarmPoolCandidate(
            key=key,
            expected_provider_thread_id=expected_provider_thread_id,
            launched_argv=launched_argv,
            sanitized_env=sanitized_env,
            canonical_workspace_root=str(resolved_ws),
        ),
        "eligible",
    )


def _get_win32_kernel() -> Any:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel.SetInformationJobObject.restype = wintypes.BOOL
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.TerminateJobObject.restype = wintypes.BOOL
    kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.TerminateProcess.restype = wintypes.BOOL
    kernel.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel.ResumeThread.restype = wintypes.DWORD
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    kernel.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    kernel.SetHandleInformation.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    return kernel


def _win32_assign_process_to_job(kernel: Any, job_handle: int, process_handle: int) -> bool:
    return bool(kernel.AssignProcessToJobObject(job_handle, process_handle))


def _win32_resume_thread(kernel: Any, thread_handle: int) -> int:
    return int(kernel.ResumeThread(thread_handle))


class ContainedProcessHandle:
    """OS-contained process handle supporting Win32 Job Objects and Linux cgroup v2."""

    def __init__(
        self,
        *,
        args: Sequence[str],
        pid: int,
        stdin: io.TextIOBase,
        stdout: io.TextIOBase,
        stderr: io.TextIOBase,
        win_kernel: Any = None,
        win_job_handle: int | None = None,
        win_process_handle: int | None = None,
        posix_process: subprocess.Popen[bytes] | None = None,
        linux_group: LinuxWorkCgroup | None = None,
        linux_guardian: LinuxWorkGuardian | None = None,
    ) -> None:
        self.args = list(args)
        self.pid = int(pid)
        self.stdin = stdin
        self.stdout = stdout
        self.stderr = stderr
        self.returncode: int | None = None
        self._win_kernel = win_kernel
        self._win_job_handle = win_job_handle
        self._win_process_handle = win_process_handle
        self._posix_process = posix_process
        self._linux_group = linux_group
        self._linux_guardian = linux_guardian
        self._lock = threading.Lock()
        self._destroyed = False

    def poll(self) -> int | None:
        with self._lock:
            if self.returncode is not None:
                return self.returncode
            if os.name == "nt":
                if self._win_process_handle is None or self._win_kernel is None:
                    return self.returncode
                state = int(self._win_kernel.WaitForSingleObject(self._win_process_handle, 0))
                if state != _WAIT_OBJECT_0:
                    return None
                import ctypes
                from ctypes import wintypes

                code = wintypes.DWORD(0)
                if self._win_kernel.GetExitCodeProcess(self._win_process_handle, ctypes.byref(code)):
                    self.returncode = int(code.value)
                else:
                    self.returncode = 1
                return self.returncode
            if self._posix_process is not None:
                rc = self._posix_process.poll()
                if rc is not None:
                    self.returncode = int(rc)
                return self.returncode
            return None

    def wait(self, timeout: float | None = None) -> int:
        if os.name == "nt":
            with self._lock:
                if self.returncode is not None:
                    return self.returncode
                proc_handle = self._win_process_handle
                kernel = self._win_kernel
            if proc_handle is None or kernel is None:
                return 0 if self.returncode is None else self.returncode
            timeout_ms = 0xFFFFFFFF if timeout is None else max(0, int(timeout * 1000))
            state = int(kernel.WaitForSingleObject(proc_handle, timeout_ms))
            if state == _WAIT_TIMEOUT:
                raise subprocess.TimeoutExpired(self.args, timeout or 0.0)
            polled = self.poll()
            return 0 if polled is None else polled
        if self._posix_process is not None:
            rc = self._posix_process.wait(timeout=timeout)
            with self._lock:
                self.returncode = int(rc)
            return int(rc)
        return 0 if self.returncode is None else self.returncode

    def terminate(self) -> None:
        self.destroy()

    def kill(self) -> None:
        self.destroy()

    def destroy(
        self,
        *,
        reader_threads: Sequence[threading.Thread] = (),
        join_timeout: float = 2.0,
    ) -> None:
        try:
            self.stdin.close()
        except Exception:
            pass

        if os.name == "nt":
            with self._lock:
                kernel = self._win_kernel
                job_handle = self._win_job_handle
                proc_handle = self._win_process_handle
                self._win_job_handle = None
                self._win_process_handle = None
                self._destroyed = True
            if kernel is not None:
                if job_handle is not None:
                    try:
                        kernel.TerminateJobObject(job_handle, 1)
                    finally:
                        kernel.CloseHandle(job_handle)
                if proc_handle is not None:
                    try:
                        kernel.WaitForSingleObject(proc_handle, 2000)
                        import ctypes
                        from ctypes import wintypes

                        code = wintypes.DWORD(1)
                        if kernel.GetExitCodeProcess(proc_handle, ctypes.byref(code)):
                            with self._lock:
                                if self.returncode is None:
                                    self.returncode = int(code.value)
                    finally:
                        kernel.CloseHandle(proc_handle)
                        with self._lock:
                            if self.returncode is None:
                                self.returncode = 1
        else:
            with self._lock:
                posix_proc = self._posix_process
                group = self._linux_group
                guardian = self._linux_guardian
                self._linux_group = None
                self._linux_guardian = None
                self._destroyed = True
            try:
                if posix_proc is not None and posix_proc.poll() is None:
                    posix_proc.kill()
                if guardian is not None:
                    try:
                        guardian.close()
                    except Exception:
                        pass
                if group is not None:
                    group.close()
                elif posix_proc is not None:
                    terminate_owned_process_tree(posix_proc)
            finally:
                if posix_proc is not None:
                    try:
                        rc = posix_proc.wait(timeout=2.0)
                        with self._lock:
                            self.returncode = int(rc)
                    except subprocess.TimeoutExpired:
                        posix_proc.kill()

        current = threading.current_thread()
        for reader in reader_threads:
            if reader is not None and reader is not current and reader.is_alive():
                reader.join(timeout=join_timeout)

        for stream in (self.stdout, self.stderr):
            try:
                if not stream.closed:
                    stream.close()
            except Exception:
                pass


def _spawn_job_contained_windows_process(
    args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
) -> ContainedProcessHandle:
    """Spawn a Windows process suspended, assign to a KILL_ON_JOB_CLOSE Job Object, then resume."""
    import ctypes
    from ctypes import wintypes
    import msvcrt
    import _winapi

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            (name, ctypes.c_uint64)
            for name in (
                "ReadOperationCount",
                "WriteOperationCount",
                "OtherOperationCount",
                "ReadTransferCount",
                "WriteTransferCount",
                "OtherTransferCount",
            )
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel = _get_win32_kernel()
    raw_job = kernel.CreateJobObjectW(None, None)
    if not raw_job:
        raise ctypes.WinError(ctypes.get_last_error())
    job_handle = int(raw_job)

    limits = _ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel.SetInformationJobObject(
        job_handle,
        _JOB_OBJECT_EXTENDED_LIMIT_INFO_CLASS,
        ctypes.byref(limits),
        ctypes.sizeof(limits),
    ):
        err = ctypes.WinError(ctypes.get_last_error())
        kernel.CloseHandle(job_handle)
        raise err

    stdin_r = stdin_w = stdout_r = stdout_w = stderr_r = stderr_w = None
    proc_handle: int | None = None
    thread_handle: int | None = None

    def _safe_close_winapi_handle(handle: int | None) -> None:
        if handle is not None:
            try:
                _winapi.CloseHandle(int(handle))
            except OSError:
                pass

    try:
        stdin_r, stdin_w = _winapi.CreatePipe(None, 0)
        stdout_r, stdout_w = _winapi.CreatePipe(None, 0)
        stderr_r, stderr_w = _winapi.CreatePipe(None, 0)

        for child_handle in (stdin_r, stdout_w, stderr_w):
            if not kernel.SetHandleInformation(int(child_handle), _HANDLE_FLAG_INHERIT, _HANDLE_FLAG_INHERIT):
                raise ctypes.WinError(ctypes.get_last_error())

        startup_info = subprocess.STARTUPINFO(
            dwFlags=_STARTF_USESTDHANDLES,
            hStdInput=stdin_r,
            hStdOutput=stdout_w,
            hStdError=stderr_w,
            lpAttributeList={"handle_list": [int(stdin_r), int(stdout_w), int(stderr_w)]},
        )
        command_line = subprocess.list2cmdline([str(part) for part in args])
        effective_cwd = cwd if (cwd and os.path.isdir(cwd)) else None
        effective_env = dict(env) if env is not None else None

        try:
            hp, ht, pid, _tid = _winapi.CreateProcess(
                None,
                command_line,
                None,
                None,
                True,
                _CREATE_NO_WINDOW | _CREATE_SUSPENDED,
                effective_env,
                effective_cwd,
                startup_info,
            )
            proc_handle = int(hp)
            thread_handle = int(ht)
        finally:
            _safe_close_winapi_handle(stdin_r)
            stdin_r = None
            _safe_close_winapi_handle(stdout_w)
            stdout_w = None
            _safe_close_winapi_handle(stderr_w)
            stderr_w = None

        if not _win32_assign_process_to_job(kernel, job_handle, proc_handle):
            assign_err = ctypes.WinError(ctypes.get_last_error())
            kernel.TerminateProcess(proc_handle, 1)
            kernel.WaitForSingleObject(proc_handle, 2000)
            raise OSError(f"AssignProcessToJobObject failed while suspended: {assign_err}") from assign_err

        prev_suspend_count = _win32_resume_thread(kernel, thread_handle)
        if prev_suspend_count != 1:
            resume_err: Exception
            if prev_suspend_count == _INVALID_RESUME_COUNT:
                resume_err = ctypes.WinError(ctypes.get_last_error())
            else:
                resume_err = RuntimeError(f"ResumeThread returned unexpected suspend count {prev_suspend_count}")
            kernel.TerminateJobObject(job_handle, 1)
            kernel.TerminateProcess(proc_handle, 1)
            kernel.WaitForSingleObject(proc_handle, 2000)
            raise RuntimeError(f"ResumeThread failed after Job Object assignment: {resume_err}") from resume_err

        kernel.CloseHandle(thread_handle)
        thread_handle = None

        assert stdin_w is not None and stdout_r is not None and stderr_r is not None
        fd_in = msvcrt.open_osfhandle(int(stdin_w), os.O_WRONLY)
        stdin_w = None
        fd_out = msvcrt.open_osfhandle(int(stdout_r), os.O_RDONLY)
        stdout_r = None
        fd_err = msvcrt.open_osfhandle(int(stderr_r), os.O_RDONLY)
        stderr_r = None

        stdin_stream = io.TextIOWrapper(
            io.open(fd_in, "wb", buffering=0),
            encoding="utf-8",
            errors="replace",
            newline="\n",
            write_through=True,
        )
        stdout_stream = io.TextIOWrapper(
            io.open(fd_out, "rb", buffering=0),
            encoding="utf-8",
            errors="replace",
            line_buffering=True,
        )
        stderr_stream = io.TextIOWrapper(
            io.open(fd_err, "rb", buffering=0),
            encoding="utf-8",
            errors="replace",
            line_buffering=True,
        )

        transferred_job = job_handle
        transferred_proc = proc_handle
        job_handle = None  # type: ignore[assignment]
        proc_handle = None
        return ContainedProcessHandle(
            args=args,
            pid=int(pid),
            stdin=stdin_stream,
            stdout=stdout_stream,
            stderr=stderr_stream,
            win_kernel=kernel,
            win_job_handle=transferred_job,
            win_process_handle=transferred_proc,
        )
    except BaseException:
        for h in (stdin_r, stdin_w, stdout_r, stdout_w, stderr_r, stderr_w):
            _safe_close_winapi_handle(h)
        if thread_handle is not None:
            kernel.CloseHandle(thread_handle)
        if proc_handle is not None:
            kernel.TerminateProcess(proc_handle, 1)
            kernel.WaitForSingleObject(proc_handle, 2000)
            kernel.CloseHandle(proc_handle)
        if job_handle is not None:
            kernel.TerminateJobObject(job_handle, 1)
            kernel.CloseHandle(job_handle)
        raise


def _spawn_cgroup_contained_linux_process(
    args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
) -> ContainedProcessHandle:
    """Spawn a Linux app-server process inside an owned pre-exec cgroup v2 with lifetime guardian."""
    if not sys.platform.startswith("linux"):
        raise WorkContainmentUnavailable("Linux cgroup containment is only supported on Linux")
    group = LinuxWorkCgroup.create()
    gate_read: int | None = None
    gate_write: int | None = None
    guardian: LinuxWorkGuardian | None = None
    process: subprocess.Popen[bytes] | None = None
    try:
        gate_read, gate_write = os.pipe2(os.O_CLOEXEC)
        command = group.command([str(part) for part in args], gate_read)
        process = subprocess.Popen(
            command,
            cwd=cwd if (cwd and os.path.isdir(cwd)) else None,
            env=dict(env) if env is not None else None,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            pass_fds=(group.process_fd, gate_read),
        )
        os.close(gate_read)
        gate_read = None
        guardian = LinuxWorkGuardian(group, process)
        try:
            os.write(gate_write, b"G")
        except OSError as exc:
            CONTAINMENT_FAULTED.set()
            raise WorkContainmentUnavailable("Warm app-server launcher could not enter cgroup containment") from exc
        os.close(gate_write)
        gate_write = None
        assert process.stdin is not None and process.stdout is not None and process.stderr is not None
        stdin_stream = io.TextIOWrapper(
            process.stdin,
            encoding="utf-8",
            errors="replace",
            newline="\n",
            write_through=True,
        )
        stdout_stream = io.TextIOWrapper(
            process.stdout,
            encoding="utf-8",
            errors="replace",
            line_buffering=True,
        )
        stderr_stream = io.TextIOWrapper(
            process.stderr,
            encoding="utf-8",
            errors="replace",
            line_buffering=True,
        )
        return ContainedProcessHandle(
            args=args,
            pid=process.pid,
            stdin=stdin_stream,
            stdout=stdout_stream,
            stderr=stderr_stream,
            posix_process=process,
            linux_group=group,
            linux_guardian=guardian,
        )
    except BaseException:
        if gate_read is not None:
            try:
                os.close(gate_read)
            except OSError:
                pass
        if gate_write is not None:
            try:
                os.close(gate_write)
            except OSError:
                pass
        if process is not None and process.poll() is None:
            process.kill()
        if guardian is not None:
            try:
                guardian.close()
            except Exception:
                pass
        group.close()
        raise


def spawn_contained_app_server_process(
    args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
) -> ContainedProcessHandle:
    if os.name == "nt":
        return _spawn_job_contained_windows_process(args, env=env, cwd=cwd)
    if sys.platform.startswith("linux"):
        return _spawn_cgroup_contained_linux_process(args, env=env, cwd=cwd)
    raise WorkContainmentUnavailable("Process containment for warm pool is unavailable on this platform")


@dataclass
class _PooledCodexEntry:
    key: CodexWarmPoolKey
    client: Any
    sanitized_env: dict[str, str]
    auth_fp_fn: Callable[[], str]
    turn_count: int = 0
    known_past_turn_ids: frozenset[str] = field(default_factory=frozenset)
    last_returned_at: float = 0.0
    spawning: bool = False


@dataclass(frozen=True)
class CodexWarmLeaseHandle:
    key: CodexWarmPoolKey
    client: Any
    lease_epoch: str
    known_past_turn_ids: frozenset[str]
    is_warm_hit: bool
    _entry: _PooledCodexEntry = field(repr=False)


class CodexWarmProcessPool:
    """Per-WorkerRuntime isolated warm pool (disabled by default via AGENTHUB_CODEX_WARM_POOL_ENABLED=0)."""

    def __init__(
        self,
        *,
        enabled: bool | None = None,
        max_processes: int = 4,
        max_turns_per_process: int = 16,
        idle_ttl_seconds: float = 300.0,
        clock: Callable[[], float] | None = None,
        client_factory: Callable[[CodexWarmPoolCandidate], Any] | None = None,
        auth_fp_probe: Callable[[Mapping[str, str]], str] | None = None,
    ) -> None:
        self.enabled = is_codex_warm_pool_enabled() if enabled is None else bool(enabled)
        self.max_processes = max(0, int(max_processes))
        self.max_turns_per_process = max(1, int(max_turns_per_process))
        self.idle_ttl_seconds = max(0.0, float(idle_ttl_seconds))
        self._clock: Callable[[], float] = time.monotonic if clock is None else clock
        self._client_factory = client_factory
        self._auth_fp_probe = compute_codex_auth_fingerprint if auth_fp_probe is None else auth_fp_probe
        self._uses_real_clock = clock is None
        self._closed = False
        self._lock = threading.Lock()
        self._reaper_cond = threading.Condition(self._lock)
        self._reaper_thread: threading.Thread | None = None
        self._active_cancel_events: set[threading.Event] = set()
        self._idle: dict[CodexWarmPoolKey, _PooledCodexEntry] = {}
        self._leased: dict[CodexWarmPoolKey, _PooledCodexEntry] = {}
        self._counters: dict[str, int] = {
            "spawns": 0,
            "warm_hits": 0,
            "cold_misses": 0,
            "contention_bypasses": 0,
            "capacity_bypasses": 0,
            "capacity_evictions": 0,
            "ttl_evictions": 0,
            "max_turns_evictions": 0,
            "auth_mismatch_evictions": 0,
            "unclean_evictions": 0,
            "late_return_destroys": 0,
        }

    @property
    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def requires_os_containment(self) -> bool:
        return self._client_factory is None

    def register_cancel_event(self, event: threading.Event) -> None:
        with self._lock:
            if self._closed:
                event.set()
                return
            self._active_cancel_events.add(event)

    def unregister_cancel_event(self, event: threading.Event) -> None:
        with self._lock:
            self._active_cancel_events.discard(event)

    def _destroy_entries(self, entries: Sequence[_PooledCodexEntry]) -> None:
        for entry in entries:
            client = entry.client
            if client is None:
                continue
            try:
                force_kill = getattr(client, "force_kill", None)
                if callable(force_kill):
                    force_kill()
                else:
                    client.close()
            except Exception:
                pass

    def _ensure_reaper_started_locked(self) -> None:
        if not self._uses_real_clock or self._closed or self.idle_ttl_seconds <= 0:
            return
        if self._reaper_thread is not None and self._reaper_thread.is_alive():
            self._reaper_cond.notify_all()
            return
        thread = threading.Thread(
            target=self._reaper_loop,
            name="agenthub-codex-warm-reaper",
            daemon=True,
        )
        self._reaper_thread = thread
        thread.start()

    def _reaper_loop(self) -> None:
        while True:
            to_destroy: list[_PooledCodexEntry] = []
            with self._reaper_cond:
                if self._closed:
                    return
                now = self._clock()
                to_destroy.extend(self._collect_expired_locked(now))
                if not to_destroy:
                    if not self._idle:
                        return
                    earliest_expiry = min(
                        entry.last_returned_at + self.idle_ttl_seconds
                        for entry in self._idle.values()
                    )
                    wait_seconds = max(0.01, earliest_expiry - now)
                    self._reaper_cond.wait(timeout=wait_seconds)
                    continue
            self._destroy_entries(to_destroy)

    def _collect_expired_locked(
        self,
        now: float,
        *,
        incoming_key: CodexWarmPoolKey | None = None,
    ) -> list[_PooledCodexEntry]:
        evicted: list[_PooledCodexEntry] = []
        for k, entry in list(self._idle.items()):
            alive_fn = getattr(entry.client, "is_alive", None)
            is_alive = bool(alive_fn()) if callable(alive_fn) else True
            if not is_alive:
                self._idle.pop(k, None)
                self._counters["unclean_evictions"] += 1
                evicted.append(entry)
                continue
            if (now - entry.last_returned_at) >= self.idle_ttl_seconds:
                self._idle.pop(k, None)
                self._counters["ttl_evictions"] += 1
                evicted.append(entry)
                continue
            if entry.turn_count >= self.max_turns_per_process:
                self._idle.pop(k, None)
                self._counters["max_turns_evictions"] += 1
                evicted.append(entry)
                continue
            if incoming_key is not None and (
                k.worker_space_scope == incoming_key.worker_space_scope
                and k.target_session_id == incoming_key.target_session_id
                and k != incoming_key
            ):
                self._idle.pop(k, None)
                if k.auth_fp != incoming_key.auth_fp:
                    self._counters["auth_mismatch_evictions"] += 1
                else:
                    self._counters["capacity_evictions"] += 1
                evicted.append(entry)
        return evicted

    def evict_expired(self) -> int:
        with self._lock:
            to_destroy = self._collect_expired_locked(self._clock())
        self._destroy_entries(to_destroy)
        return len(to_destroy)

    def _default_create_client(self, candidate: CodexWarmPoolCandidate) -> Any:
        from agenthub_worker.codex_app_server import CodexAppServerClient

        client = CodexAppServerClient(
            executable=candidate.launched_argv[0],
            launched_argv=candidate.launched_argv,
            use_contained_process=True,
            child_env=dict(candidate.sanitized_env),
            cwd=candidate.canonical_workspace_root,
        )
        client.start()
        try:
            client.initialize()
        except BaseException:
            client.force_kill()
            raise
        return client

    def borrow(
        self,
        candidate: CodexWarmPoolCandidate,
        *,
        cancellation_event: threading.Event | None = None,
    ) -> CodexWarmLeaseHandle | None:
        if cancellation_event is not None and cancellation_event.is_set():
            raise WorkExecutionCancelled("Codex execution was cancelled before borrowing warm process")
        key = candidate.key
        to_destroy: list[_PooledCodexEntry] = []
        hit_entry: _PooledCodexEntry | None = None
        placeholder: _PooledCodexEntry | None = None

        with self._lock:
            now = self._clock()
            to_destroy.extend(self._collect_expired_locked(now, incoming_key=key))
            if self._closed or not self.enabled or self.max_processes <= 0:
                should_return_none = True
            elif key in self._leased:
                self._counters["contention_bypasses"] += 1
                should_return_none = True
            else:
                should_return_none = False
                existing = self._idle.pop(key, None)
                if existing is not None:
                    hit_entry = existing
                    self._leased[key] = existing
                else:
                    if (len(self._idle) + len(self._leased)) >= self.max_processes:
                        if self._idle:
                            lru_key = min(
                                self._idle,
                                key=lambda idle_k: self._idle[idle_k].last_returned_at,
                            )
                            evicted_lru = self._idle.pop(lru_key)
                            self._counters["capacity_evictions"] += 1
                            to_destroy.append(evicted_lru)
                        else:
                            self._counters["capacity_bypasses"] += 1
                            should_return_none = True
                    if not should_return_none:
                        frozen_env = dict(candidate.sanitized_env)
                        placeholder = _PooledCodexEntry(
                            key=key,
                            client=None,
                            sanitized_env=frozen_env,
                            auth_fp_fn=lambda env_ref=frozen_env: self._auth_fp_probe(env_ref),
                            spawning=True,
                        )
                        self._leased[key] = placeholder

        self._destroy_entries(to_destroy)
        if should_return_none:
            return None

        if hit_entry is not None:
            live_auth_fp = hit_entry.auth_fp_fn()
            clean_fn = getattr(hit_entry.client, "is_clean_for_pool_return", None)
            is_clean = bool(clean_fn()) if callable(clean_fn) else True
            if live_auth_fp == key.auth_fp and is_clean:
                with self._lock:
                    if self._closed:
                        self._leased.pop(key, None)
                        self._counters["late_return_destroys"] += 1
                        need_destroy = True
                    else:
                        self._counters["warm_hits"] += 1
                        need_destroy = False
                if need_destroy:
                    self._destroy_entries([hit_entry])
                    return None
                return CodexWarmLeaseHandle(
                    key=key,
                    client=hit_entry.client,
                    lease_epoch=uuid4().hex,
                    known_past_turn_ids=hit_entry.known_past_turn_ids,
                    is_warm_hit=True,
                    _entry=hit_entry,
                )

            # Stale auth_fp or dirty process discovered on borrow -> evict & spawn fresh!
            self._destroy_entries([hit_entry])
            frozen_env = dict(candidate.sanitized_env)
            replacement = _PooledCodexEntry(
                key=key,
                client=None,
                sanitized_env=frozen_env,
                auth_fp_fn=lambda env_ref=frozen_env: self._auth_fp_probe(env_ref),
                spawning=True,
            )
            with self._lock:
                if live_auth_fp != key.auth_fp:
                    self._counters["auth_mismatch_evictions"] += 1
                else:
                    self._counters["unclean_evictions"] += 1
                if self._closed:
                    self._leased.pop(key, None)
                    return None
                self._leased[key] = replacement
            placeholder = replacement

        assert placeholder is not None
        factory = self._default_create_client if self._client_factory is None else self._client_factory
        try:
            if cancellation_event is not None and cancellation_event.is_set():
                raise WorkExecutionCancelled("Codex execution was cancelled before spawning warm process")
            live_auth_before_spawn = placeholder.auth_fp_fn()
            if live_auth_before_spawn != key.auth_fp:
                with self._lock:
                    self._leased.pop(key, None)
                    self._counters["auth_mismatch_evictions"] += 1
                return None
            client = factory(candidate)
        except BaseException:
            with self._lock:
                if self._leased.get(key) is placeholder:
                    self._leased.pop(key, None)
            raise

        destroy_after_spawn = False
        with self._lock:
            placeholder.client = client
            placeholder.spawning = False
            self._counters["spawns"] += 1
            self._counters["cold_misses"] += 1
            if self._closed or (cancellation_event is not None and cancellation_event.is_set()):
                if self._leased.get(key) is placeholder:
                    self._leased.pop(key, None)
                self._counters["late_return_destroys"] += 1
                destroy_after_spawn = True

        if destroy_after_spawn:
            self._destroy_entries([placeholder])
            if cancellation_event is not None and cancellation_event.is_set():
                raise WorkExecutionCancelled("Codex execution was cancelled during warm process startup")
            return None

        return CodexWarmLeaseHandle(
            key=key,
            client=client,
            lease_epoch=uuid4().hex,
            known_past_turn_ids=placeholder.known_past_turn_ids,
            is_warm_hit=False,
            _entry=placeholder,
        )

    def release(
        self,
        lease: CodexWarmLeaseHandle,
        *,
        clean: bool,
        completed_turn_id: str | None = None,
    ) -> bool:
        """Return a cleanly completed process to the pool, or immediately kill & destroy it."""
        entry = lease._entry
        key = lease.key
        clear_fn = getattr(entry.client, "clear_active_lease", None)
        if callable(clear_fn):
            try:
                clear_fn()
            except Exception:
                clean = False

        with self._lock:
            if self._closed:
                if self._leased.get(key) is entry:
                    self._leased.pop(key, None)
                self._counters["late_return_destroys"] += 1
                closed_now = True
            else:
                closed_now = False
        if closed_now:
            self._destroy_entries([entry])
            return False

        clean_check_fn = getattr(entry.client, "is_clean_for_pool_return", None)
        client_is_clean = bool(clean_check_fn()) if callable(clean_check_fn) else True

        if not clean or not completed_turn_id or not client_is_clean:
            with self._lock:
                if self._leased.get(key) is entry:
                    self._leased.pop(key, None)
                self._counters["unclean_evictions"] += 1
            self._destroy_entries([entry])
            return False

        live_auth_fp = entry.auth_fp_fn()
        if live_auth_fp != key.auth_fp:
            with self._lock:
                if self._leased.get(key) is entry:
                    self._leased.pop(key, None)
                self._counters["auth_mismatch_evictions"] += 1
            self._destroy_entries([entry])
            return False

        next_turn_count = entry.turn_count + 1
        next_past_turns = entry.known_past_turn_ids | {completed_turn_id}
        if next_turn_count >= self.max_turns_per_process:
            with self._lock:
                if self._leased.get(key) is entry:
                    self._leased.pop(key, None)
                self._counters["max_turns_evictions"] += 1
            self._destroy_entries([entry])
            return False

        evicted_for_capacity: list[_PooledCodexEntry] = []
        destroy_self = False
        with self._lock:
            now = self._clock()
            evicted_for_capacity.extend(self._collect_expired_locked(now))
            if self._leased.get(key) is entry:
                self._leased.pop(key, None)
            if self._closed or not self.enabled or self.max_processes <= 0 or self.idle_ttl_seconds <= 0:
                self._counters["late_return_destroys"] += 1
                destroy_self = True
            else:
                while (len(self._idle) + len(self._leased)) >= self.max_processes and self._idle:
                    lru_key = min(
                        self._idle,
                        key=lambda idle_k: self._idle[idle_k].last_returned_at,
                    )
                    evicted_for_capacity.append(self._idle.pop(lru_key))
                    self._counters["capacity_evictions"] += 1
                if (len(self._idle) + len(self._leased)) >= self.max_processes:
                    self._counters["capacity_evictions"] += 1
                    destroy_self = True
                else:
                    entry.turn_count = next_turn_count
                    entry.known_past_turn_ids = next_past_turns
                    entry.last_returned_at = now
                    self._idle[key] = entry
                    self._ensure_reaper_started_locked()

        self._destroy_entries(evicted_for_capacity)
        if destroy_self:
            self._destroy_entries([entry])
            return False
        return True

    def close(self) -> None:
        with self._lock:
            self._closed = True
            events = list(self._active_cancel_events)
            self._active_cancel_events.clear()
            idle_entries = list(self._idle.values())
            self._idle.clear()
            active_leased = [entry for entry in self._leased.values() if entry.client is not None]
            reaper = self._reaper_thread
            self._reaper_cond.notify_all()
        for ev in events:
            ev.set()
        self._destroy_entries(idle_entries)
        self._destroy_entries(active_leased)
        if reaper is not None and reaper is not threading.current_thread() and reaper.is_alive():
            reaper.join(timeout=2.0)

    def stats(self) -> dict[str, Any]:
        self.evict_expired()
        with self._lock:
            return {
                "enabled": self.enabled,
                "closed": self._closed,
                "idle_count": len(self._idle),
                "leased_count": len(self._leased),
                "max_processes": self.max_processes,
                "max_turns_per_process": self.max_turns_per_process,
                "idle_ttl_seconds": self.idle_ttl_seconds,
                **self._counters,
            }
