"""Incremental filesystem watcher (`watchfiles`) and 10-minute full reconciliation scheduler."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
import inspect
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any

import watchfiles


DEFAULT_FULL_RECONCILE_INTERVAL_SECONDS = 600.0
DEFAULT_MIN_RESCAN_INTERVAL_SECONDS = 1.5
DEFAULT_WATCHER_DEBOUNCE_MS = 150
DEFAULT_WATCHER_STEP_MS = 50
DEFAULT_VIRTUALIZED_POLL_DELAY_MS = 40

VIRTUALIZED_POLLING_FSTYPES = frozenset(
    {
        "9p",
        "drvfs",
        "fuse.drvfs",
        "cifs",
        "smb3",
        "nfs",
        "nfs4",
        "fuse.sshfs",
        "vboxsf",
    }
)

CODEX_ROLLOUT_STEM_RE = re.compile(r"^rollout-\d{4}-\d{2}-\d{2}t\d{2}-\d{2}-\d{2}-.+", re.IGNORECASE)

IGNORED_WATCH_DIR_NAMES = frozenset(
    {
        ".git",
        ".hg",
        ".hypothesis",
        ".idea",
        ".mypy_cache",
        ".next",
        ".pnpm",
        ".pytest_cache",
        ".ruff_cache",
        ".svn",
        ".tox",
        ".venv",
        "__pycache__",
        "build",
        "dist",
        "node_modules",
        "venv",
    }
)

IGNORED_WATCH_FILE_NAMES = frozenset(
    {
        ".ds_store",
        "discovery-cache.sqlite3",
        "discovery-cache.sqlite3-shm",
        "discovery-cache.sqlite3-wal",
        "linux-worker.env",
        "macos-worker.env",
        "outbox-v1.json",
        "outbox-v1.json.migrated",
        "outbox-v1.lock",
        "outbox-v1.sqlite3",
        "outbox-v1.sqlite3-shm",
        "outbox-v1.sqlite3-wal",
        "outbox-v1.sqlite3.retired",
        "quarantine-archive-v1.jsonl",
        "windows-worker.env.ps1",
    }
)

IGNORED_WATCH_PREFIXES = (
    ".outbox-v1-",
    ".quarantine-archive-v1-",
    ".#",
    "flycheck_",
)

CLI_IGNORED_SUBDIRS: dict[str, frozenset[str]] = {
    ".codex": frozenset({"log", "logs", "tmp"}),
    ".claude": frozenset({"log", "logs", "debug"}),
    ".kimi": frozenset({"log", "logs"}),
    ".gemini": frozenset({"log", "logs"}),
    ".qwen": frozenset({"log", "logs"}),
    ".grok": frozenset({"log", "logs"}),
}

IGNORED_WATCH_SUFFIXES = (
    ".pyc",
    ".pyo",
    ".pyd",
    ".swp",
    ".swo",
    ".worker-token",
    "-shm",
    ".log",
    ".tmp",
    ".part",
    "~",
)

SESSION_RELEVANT_SUFFIXES = (
    ".jsonl",
    ".json",
    ".zstd",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".vscdb",
    "-wal",
)

KNOWN_STATIC_PROVIDERS = frozenset(
    {
        "codex",
        "claude",
        "kimi",
        "opencode",
        "agy",
        "dsh",
        "grok",
        "gemini",
        "qwen",
        "pi",
        "codebuddy",
        "workbuddy",
    }
)


def normalize_only_providers(
    only_providers: set[str] | frozenset[str] | Iterable[str] | None,
) -> frozenset[str] | None:
    """Normalize `only_providers` (`None` means unrestricted full scan across all providers)."""
    if only_providers is None:
        return None
    return frozenset(str(item).strip().lower() for item in only_providers if str(item).strip())


def root_provider_affinities(root: Path) -> frozenset[str] | None:
    """Return the provider set a configured root can serve, or `None` if generic/shared."""
    lower_parts = [part.lower() for part in root.parts]
    lower_name = root.name.lower()
    if "antigravity-cli" in lower_parts or lower_name in {"conversation_summaries.db", "state.vscdb"}:
        return frozenset({"agy"})
    if ".gemini" in lower_parts:
        # `~/.gemini` contains both Gemini CLI (`tmp/*/chats`) and `~/.gemini/antigravity-cli`
        return frozenset({"gemini", "agy"})
    if "aoap_sessions" in lower_parts:
        return frozenset({"aoap"})
    if ".codex" in lower_parts or lower_name in {"codex", "state_5.sqlite"}:
        return frozenset({"codex"})
    if ".claude" in lower_parts or lower_name == "claude":
        return frozenset({"claude"})
    if ".kimi" in lower_parts or lower_name == "kimi":
        return frozenset({"kimi"})
    if ".opencode" in lower_parts or "opencode" in lower_parts or lower_name == "opencode.db":
        return frozenset({"opencode"})
    if ".qwen" in lower_parts:
        return frozenset({"qwen"})
    if ".dsh" in lower_parts or "dsh-home" in lower_parts or lower_name in {"session.jsonl.zstd", "session_projcache.json"}:
        return frozenset({"dsh"})
    if ".grok" in lower_parts:
        return frozenset({"grok"})
    if ".pi" in lower_parts:
        return frozenset({"pi"})
    if ".codebuddy" in lower_parts:
        return frozenset({"codebuddy"})
    if ".workbuddy" in lower_parts:
        return frozenset({"workbuddy"})
    return None


def filter_roots_for_providers(
    roots: Sequence[Path] | None,
    allowed_providers: frozenset[str] | None,
) -> list[Path]:
    """Filter `search_roots` BEFORE touching filesystem directories for excluded providers."""
    if roots is None:
        return []
    if allowed_providers is None:
        return list(roots)
    if not allowed_providers:
        return []
    has_custom_aoap = bool(allowed_providers - KNOWN_STATIC_PROVIDERS)
    filtered: list[Path] = []
    for root in roots:
        affinities = root_provider_affinities(root)
        if affinities is None:
            filtered.append(root)
        elif affinities & allowed_providers:
            filtered.append(root)
        elif "aoap" in affinities and has_custom_aoap:
            filtered.append(root)
    return filtered


def is_ignored_watch_path(raw_path: str | Path) -> bool:
    path = Path(raw_path)
    lower_parts = [part.lower() for part in path.parts]
    if any(part in IGNORED_WATCH_DIR_NAMES for part in lower_parts):
        return True
    for idx in range(len(lower_parts) - 1):
        ignored_children = CLI_IGNORED_SUBDIRS.get(lower_parts[idx])
        if ignored_children is not None and lower_parts[idx + 1] in ignored_children:
            return True
    lower_name = path.name.lower()
    if lower_name in IGNORED_WATCH_FILE_NAMES:
        return True
    if any(lower_name.startswith(prefix) for prefix in IGNORED_WATCH_PREFIXES):
        return True
    if any(lower_name.endswith(suffix) for suffix in IGNORED_WATCH_SUFFIXES):
        return True
    return False


def infer_providers_for_path(raw_path: str | Path) -> frozenset[str] | None:
    """Map a changed filesystem path to affected provider IDs.

    Returns:
      - `frozenset()` when the path is internal/ignored noise (do not wake discovery);
      - non-empty `frozenset[str]` when mapped to specific provider(s);
      - `None` when a session-relevant file changed under an unclassified shared path
        (triggers a full scan across all providers).
    """
    if is_ignored_watch_path(raw_path):
        return frozenset()
    path = Path(raw_path)
    lower_parts = [part.lower() for part in path.parts]
    lower_name = path.name.lower()

    if "antigravity-cli" in lower_parts or lower_name.startswith(("conversation_summaries.db", "state.vscdb")):
        return frozenset({"agy"})
    if ".gemini" in lower_parts:
        if lower_parts and lower_parts[-1] == ".gemini":
            return frozenset({"gemini", "agy"})
        return frozenset({"gemini"})
    if "aoap_sessions" in lower_parts:
        idx = lower_parts.index("aoap_sessions")
        if idx + 1 < len(lower_parts) and not lower_parts[idx + 1].endswith(".jsonl"):
            return frozenset({"aoap", lower_parts[idx + 1]})
        return frozenset({"aoap"})
    if (
        ".codex" in lower_parts
        or "codex" in lower_name
        or lower_name.startswith("state_5.sqlite")
        or bool(CODEX_ROLLOUT_STEM_RE.match(path.stem))
    ):
        return frozenset({"codex"})
    if ".claude" in lower_parts or "claude" in lower_name:
        return frozenset({"claude"})
    if ".kimi" in lower_parts or "kimi" in lower_name:
        return frozenset({"kimi"})
    if ".opencode" in lower_parts or "opencode" in lower_parts or lower_name.startswith("opencode.db"):
        return frozenset({"opencode"})
    if ".qwen" in lower_parts:
        return frozenset({"qwen"})
    if (
        ".dsh" in lower_parts
        or "dsh-home" in lower_parts
        or lower_name in {"session.jsonl.zstd", "session_projcache.json"}
    ):
        return frozenset({"dsh"})
    if ".grok" in lower_parts:
        return frozenset({"grok"})
    if ".pi" in lower_parts:
        return frozenset({"pi"})
    if ".codebuddy" in lower_parts:
        return frozenset({"codebuddy"})
    if ".workbuddy" in lower_parts:
        return frozenset({"workbuddy"})

    if any(lower_name.endswith(suffix) for suffix in SESSION_RELEVANT_SUFFIXES):
        return None
    return frozenset()


class _ReadyStopEvent:
    """Signals `ready_event` as soon as `watchfiles.RustNotify` enters its active OS watch loop."""

    def __init__(self, stop_event: threading.Event, ready_event: threading.Event) -> None:
        self._stop_event = stop_event
        self._ready_event = ready_event

    def is_set(self) -> bool:
        self._ready_event.set()
        return self._stop_event.is_set()


def _unescape_proc_mount_field(raw: str) -> str:
    return (
        raw.replace("\\040", " ")
        .replace("\\011", "\t")
        .replace("\\012", "\n")
        .replace("\\134", "\\")
    )


def _needs_polling_watch(
    roots: Sequence[Path],
    *,
    platform: str | None = None,
    proc_mounts_path: Path = Path("/proc/mounts"),
) -> bool:
    """Return `True` when watched directories reside on virtualized/network mounts lacking host `inotify` events."""
    env_force = os.getenv("AGENTHUB_FS_WATCHER_FORCE_POLLING", "").strip().lower()
    if env_force in {"1", "true", "yes", "on"}:
        return True
    if env_force in {"0", "false", "no", "off"}:
        return False

    effective_platform = sys.platform if platform is None else platform
    if not effective_platform.startswith("linux") or not roots:
        return False

    try:
        raw_mounts = proc_mounts_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False

    mounts: list[tuple[str, str, str, str]] = []
    for line in raw_mounts.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        device = _unescape_proc_mount_field(parts[0]).lower()
        mount_point = _unescape_proc_mount_field(parts[1])
        fstype = parts[2].lower()
        options = parts[3].lower()
        mounts.append((mount_point, fstype, device, options))
    if not mounts:
        return False

    import posixpath

    for raw_root in roots:
        raw_str = str(raw_root).replace("\\", "/")
        if os.name == "nt" and raw_str.startswith("/"):
            resolved_str = posixpath.normpath(raw_str)
        else:
            try:
                resolved_str = str(Path(raw_root).resolve()).replace("\\", "/")
            except OSError:
                resolved_str = os.path.abspath(str(raw_root)).replace("\\", "/")
        best_match: tuple[int, str, str, str] | None = None
        for mount_point, fstype, device, options in mounts:
            mp_clean = mount_point.rstrip("/") or "/"
            if mp_clean == "/":
                matched = resolved_str.startswith("/")
            else:
                matched = resolved_str == mp_clean or resolved_str.startswith(mp_clean + "/")
            if matched:
                score = len(mp_clean)
                if best_match is None or score >= best_match[0]:
                    best_match = (score, fstype, device, options)
        if best_match is not None:
            _score, fstype, device, options = best_match
            if (
                fstype in VIRTUALIZED_POLLING_FSTYPES
                or (fstype == "virtiofs" and (device == "drvfs" or "drvfs" in options))
                or "aname=drvfs" in options
            ):
                return True
    return False


def resolve_watch_directories(roots: Sequence[Path]) -> list[Path]:
    """Expand session roots to existing watchable directories (including `.codex`/`.claude`/`.kimi` metadata parents)."""
    watched: list[Path] = []
    seen: set[str] = set()

    def add_dir(candidate: Path) -> None:
        try:
            if not candidate.exists():
                return
            target = candidate if candidate.is_dir() else candidate.parent
            if not target.is_dir():
                return
            resolved = target.resolve()
        except OSError:
            return
        key = str(resolved).replace("\\", "/").rstrip("/").lower()
        if key in seen:
            return
        seen.add(key)
        watched.append(resolved)

    for raw_root in roots:
        root = Path(raw_root)
        parent = root.parent
        # Watching `.codex`, `.claude`, `.kimi`, `.grok` covers both session subdirs and sidecar index files
        # (`state_5.sqlite`, `history.jsonl`, `kimi.json`), even if `sessions`/`projects` is created later.
        if parent.name.lower() in {".codex", ".claude", ".kimi", ".grok"} and parent.is_dir():
            add_dir(parent)
            continue
        if root.exists():
            add_dir(root)
        elif parent.name.lower().startswith(".") and parent.is_dir():
            add_dir(parent)

    # Collapse subdirectories already covered by an ancestor directory in `watched`
    watched.sort(key=lambda p: len(p.parts))
    minimal: list[Path] = []
    for candidate in watched:
        if any(candidate.is_relative_to(existing) for existing in minimal):
            continue
        minimal.append(candidate)
    return minimal


class ProviderSessionFsWatcher:
    """Background `watchfiles.watch` daemon tracking dirty providers + 10-min full consistency reconciliation."""

    def __init__(
        self,
        roots: Sequence[Path],
        *,
        full_reconcile_interval_seconds: float | None = None,
        min_rescan_interval_seconds: float | None = None,
        debounce_ms: int = DEFAULT_WATCHER_DEBOUNCE_MS,
        step_ms: int = DEFAULT_WATCHER_STEP_MS,
        clock: Callable[[], float] = time.monotonic,
        watch_fn: Callable[..., Iterable[set[tuple[Any, str]]]] | None = None,
    ) -> None:
        if full_reconcile_interval_seconds is None:
            env_reconcile = os.getenv("AGENTHUB_FS_WATCHER_RECONCILE_SECONDS", "").strip()
            try:
                full_reconcile_interval_seconds = (
                    float(env_reconcile) if env_reconcile else DEFAULT_FULL_RECONCILE_INTERVAL_SECONDS
                )
            except ValueError:
                full_reconcile_interval_seconds = DEFAULT_FULL_RECONCILE_INTERVAL_SECONDS
        effective_watch_fn = watch_fn or watchfiles.watch
        if min_rescan_interval_seconds is None:
            is_real_daemon = (effective_watch_fn is watchfiles.watch) and (clock is time.monotonic)
            env_min_rescan = os.getenv("AGENTHUB_FS_WATCHER_MIN_RESCAN_SECONDS", "").strip()
            if env_min_rescan and is_real_daemon:
                try:
                    min_rescan_interval_seconds = float(env_min_rescan)
                except ValueError:
                    min_rescan_interval_seconds = DEFAULT_MIN_RESCAN_INTERVAL_SECONDS
            elif is_real_daemon:
                min_rescan_interval_seconds = DEFAULT_MIN_RESCAN_INTERVAL_SECONDS
            else:
                min_rescan_interval_seconds = 0.0
        self.roots = [Path(root) for root in roots]
        self.full_reconcile_interval_seconds = max(1.0, float(full_reconcile_interval_seconds))
        self.min_rescan_interval_seconds = max(0.0, float(min_rescan_interval_seconds))
        self.debounce_ms = max(10, int(debounce_ms))
        self.step_ms = max(10, int(step_ms))
        self.clock = clock
        self._watch_fn = effective_watch_fn
        self.wake_event = threading.Event()
        self.stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._lock = threading.Lock()
        self._dirty_providers: set[str] = set()
        self._force_full_scan = False
        self._initial_reconcile_pending = True
        self._last_full_reconcile_at: float | None = None
        self._last_scan_at: float | None = None
        self._thread: threading.Thread | None = None
        self._watched_directories: list[Path] = []

    @property
    def watched_directories(self) -> list[Path]:
        with self._lock:
            return list(self._watched_directories)

    @property
    def dirty_providers_snapshot(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._dirty_providers)

    def start(self, *, ready_timeout_seconds: float = 2.0) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self.stop_event.clear()
            self._ready_event.clear()
            watch_dirs = resolve_watch_directories(self.roots)
            self._watched_directories = watch_dirs
            if not watch_dirs:
                self._ready_event.set()
                return
            thread = threading.Thread(
                target=self._watch_loop,
                args=(tuple(watch_dirs),),
                name="agenthub-fs-watcher",
                daemon=True,
            )
            self._thread = thread
        thread.start()
        self._ready_event.wait(timeout=max(0.05, float(ready_timeout_seconds)))

    def stop(self, *, join_timeout_seconds: float = 3.0) -> None:
        self.stop_event.set()
        self.wake_event.set()
        with self._lock:
            thread = self._thread
            self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.1, float(join_timeout_seconds)))

    @staticmethod
    def _watch_filter(_change: Any, raw_path: str) -> bool:
        return not is_ignored_watch_path(raw_path)

    def record_changed_paths(self, paths: Iterable[str | Path]) -> bool:
        """Classify changed paths into `dirty_providers` (or full-scan fallback) and set `wake_event`."""
        added_providers: set[str] = set()
        needs_full = False
        for raw_path in paths:
            inferred = infer_providers_for_path(raw_path)
            if inferred is None:
                needs_full = True
            elif inferred:
                added_providers.update(inferred)

        if not needs_full and not added_providers:
            return False

        with self._lock:
            if needs_full:
                self._force_full_scan = True
            if added_providers:
                self._dirty_providers.update(added_providers)
        self.wake_event.set()
        return True

    def mark_dirty_providers(self, providers: Iterable[str] | None = None) -> None:
        """Explicitly mark providers dirty (or force full reconciliation if `providers is None`)."""
        with self._lock:
            if providers is None:
                self._force_full_scan = True
            else:
                normalized = normalize_only_providers(providers)
                if normalized:
                    self._dirty_providers.update(normalized)
                else:
                    return
        self.wake_event.set()

    def plan_discovery_pass(self, *, now_monotonic: float | None = None) -> tuple[bool, frozenset[str] | None]:
        """Decide whether this tick should scan sessions and which `only_providers` filter to push down.

        Returns `(should_scan, only_providers)`:
          - `(True, None)`: initial startup pass, unclassified path change, or `>= 600s` full reconciliation;
          - `(True, frozenset({...}))`: incremental wakeup scoped strictly to dirty providers;
          - `(False, frozenset())`: steady-state wakeup with zero dirty providers or throttled by
            `min_rescan_interval_seconds` (`0` directory walks, dirty set retained).
        """
        now = self.clock() if now_monotonic is None else float(now_monotonic)
        with self._lock:
            periodic_reconcile_due = (
                self._initial_reconcile_pending
                or self._last_full_reconcile_at is None
                or (now - self._last_full_reconcile_at) >= self.full_reconcile_interval_seconds
            )
            has_pending_work = bool(periodic_reconcile_due or self._force_full_scan or self._dirty_providers)
            if (
                not self._initial_reconcile_pending
                and has_pending_work
                and self.min_rescan_interval_seconds > 0.0
                and self._last_scan_at is not None
                and (self.min_rescan_interval_seconds - max(0.0, now - self._last_scan_at)) > 1e-9
            ):
                return False, frozenset()

            if periodic_reconcile_due or self._force_full_scan:
                self._initial_reconcile_pending = False
                self._force_full_scan = False
                self._dirty_providers.clear()
                self._last_full_reconcile_at = now
                self._last_scan_at = now
                self.wake_event.clear()
                return True, None

            if self._dirty_providers:
                dirty = frozenset(self._dirty_providers)
                self._dirty_providers.clear()
                self._last_scan_at = now
                self.wake_event.clear()
                return True, dirty

            self.wake_event.clear()
            return False, frozenset()

    def wait_for_wakeup(self, timeout_seconds: float) -> bool:
        """Sleep up to `timeout_seconds` (bounded by next full reconciliation deadline), waking early on FS events."""
        budget = max(0.0, float(timeout_seconds))
        wall_deadline = time.monotonic() + budget
        start = self.clock()
        with self._lock:
            if self._initial_reconcile_pending or self.stop_event.is_set():
                return True
            last_reconcile = self._last_full_reconcile_at
            last_scan = self._last_scan_at
            periodic_due_now = (
                last_reconcile is None
                or (start - last_reconcile) >= self.full_reconcile_interval_seconds
            )
            already_pending = bool(self._dirty_providers or self._force_full_scan or periodic_due_now)

        if not already_pending:
            if last_reconcile is not None:
                reconcile_target = last_reconcile + self.full_reconcile_interval_seconds
                if last_scan is not None and self.min_rescan_interval_seconds > 0.0:
                    reconcile_target = max(reconcile_target, last_scan + self.min_rescan_interval_seconds)
                until_reconcile = max(0.0, reconcile_target - start)
                effective_timeout = min(budget, until_reconcile)
            else:
                effective_timeout = budget
            woke = self.wake_event.wait(timeout=effective_timeout)
            if self.stop_event.is_set():
                return True
            if not woke:
                now_after_wait = self.clock()
                with self._lock:
                    periodic_due_after = (
                        self._last_full_reconcile_at is None
                        or (now_after_wait - self._last_full_reconcile_at) >= self.full_reconcile_interval_seconds
                    )
                    has_pending_after = bool(
                        self._dirty_providers or self._force_full_scan or periodic_due_after
                    )
                if not has_pending_after:
                    return False

        if self.min_rescan_interval_seconds > 0.0:
            tolerance = 0.0 if self.clock is time.monotonic else 1e-9
            while not self.stop_event.is_set():
                now = self.clock()
                with self._lock:
                    if self._initial_reconcile_pending:
                        return True
                    periodic_due = (
                        self._last_full_reconcile_at is None
                        or (now - self._last_full_reconcile_at) >= self.full_reconcile_interval_seconds
                    )
                    has_pending = bool(self._dirty_providers or self._force_full_scan or periodic_due)
                    last_scan = self._last_scan_at
                if not has_pending or last_scan is None:
                    break
                elapsed = max(0.0, now - last_scan)
                if (self.min_rescan_interval_seconds - elapsed) <= tolerance:
                    break
                remaining_coalesce = self.min_rescan_interval_seconds - elapsed
                remaining_budget = wall_deadline - time.monotonic()
                if remaining_budget <= 0.0:
                    return False
                self.stop_event.wait(timeout=min(remaining_coalesce, remaining_budget))
                if self.clock is not time.monotonic:
                    now_after = self.clock()
                    if (self.min_rescan_interval_seconds - max(0.0, now_after - last_scan)) > tolerance:
                        return self.stop_event.is_set()
                    break
        return True

    def _watch_loop(self, watch_dirs: tuple[Path, ...]) -> None:
        ready_stop = _ReadyStopEvent(self.stop_event, self._ready_event)
        use_polling = _needs_polling_watch(watch_dirs)
        accepts_polling = self._watch_fn is watchfiles.watch
        if not accepts_polling:
            try:
                sig = inspect.signature(self._watch_fn)
                accepts_polling = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD or p.name == "force_polling"
                    for p in sig.parameters.values()
                )
            except (TypeError, ValueError):
                accepts_polling = False
        extra_watch_kwargs: dict[str, Any] = {}
        effective_debounce = self.debounce_ms
        effective_step = self.step_ms
        if accepts_polling:
            extra_watch_kwargs["force_polling"] = bool(use_polling)
            if use_polling:
                extra_watch_kwargs["poll_delay_ms"] = DEFAULT_VIRTUALIZED_POLL_DELAY_MS
                effective_debounce = min(self.debounce_ms, 40)
                effective_step = min(self.step_ms, 20)
        try:
            iterator = self._watch_fn(
                *watch_dirs,
                watch_filter=self._watch_filter,
                debounce=effective_debounce,
                step=effective_step,
                stop_event=ready_stop,
                raise_interrupt=False,
                ignore_permission_denied=True,
                **extra_watch_kwargs,
            )
            for changes in iterator:
                self._ready_event.set()
                if self.stop_event.is_set():
                    break
                if changes:
                    self.record_changed_paths(raw_path for _change_kind, raw_path in changes)
        except Exception as exc:  # noqa: BLE001 - watcher errors must never crash the worker process
            self._ready_event.set()
            if not self.stop_event.is_set():
                print(f"AgentHub FS watcher degraded to reconciliation: {type(exc).__name__}: {exc}", file=sys.stderr)
                with self._lock:
                    self._force_full_scan = True
                self.wake_event.set()
        finally:
            self._ready_event.set()
