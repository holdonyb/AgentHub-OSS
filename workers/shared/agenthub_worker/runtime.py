from __future__ import annotations

import time
import hashlib
import inspect
import json
import os
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sys
import threading
from typing import Any, Protocol
from uuid import uuid4

import httpx

from agenthub_worker.codex_warm_pool import CodexWarmProcessPool
from agenthub_worker.executor import execute_job
from agenthub_worker.fs_watcher import ProviderSessionFsWatcher
from agenthub_worker.strict_process import WorkExecutionCancelled, strict_process_supported
from agenthub_worker.linux_cgroup import WorkContainmentUnavailable
from agenthub_worker.work_lease import WorkLeaseWatchdog
from agenthub_worker.paths import is_workspace_within_roots, normalize_workspace_root
from agenthub_worker.providers import (
    invalidate_provider_diagnostics_cache,
    provider_snapshots_from_capabilities,
)
from agenthub_worker.remote_assist import RemoteAssistSupervisor
from agenthub_worker.remote_desktop_posix import is_posix_gui_available
from agenthub_worker.runtime_events import (
    RuntimeConflictQuarantined,
    RuntimeConversationIdentity,
    RuntimeEventOutbox,
    RuntimeEventPublisher,
    RuntimeOutboxBounds,
    RuntimeOutboxError,
    RuntimeOutboxFull,
    RuntimePreparationDeferred,
    _TickFlushScope,
)

SESSION_DISCOVERY_BATCH_SIZE = 25
MAX_DISCOVERY_PAYLOAD_BYTES = 700_000
MAX_TIMELINE_PAYLOAD_BYTES = 700_000
MAX_ACTIVITY_CHARS = 500
MAX_TOOL_MESSAGE_CHARS = 1200
MAX_CONVERSATION_MESSAGE_CHARS = 20_000
MAX_MESSAGE_CHARS = MAX_TOOL_MESSAGE_CHARS
MAX_RUNTIME_MESSAGES = 8
MAX_RUNTIME_TIMELINE_ITEMS = 300
TRUNCATION_MARKER = "\n\n[AgentHub truncated this item]"
CONVERSATION_TIMELINE_TYPES = {"user_message", "assistant_message", "reasoning"}
CONVERSATION_MESSAGE_ROLES = {"user", "assistant"}
WORKSPACE_SCOPED_JOB_KINDS = frozenset(
    {
        "workspace_verify",
        "session_start",
        "session_fork",
        "session_input",
        "session_btw",
        "workspace_snapshot_prepare",
        "workspace_snapshot_apply",
        "workspace_prepare",
        "session_fast_state_refresh",
        "session_fast_toggle",
    }
)
REQUIRED_ROOT_WORKSPACE_JOB_KINDS = frozenset(
    {
        "workspace_verify",
        "session_start",
        "session_fork",
        "workspace_snapshot_prepare",
        "workspace_snapshot_apply",
    }
)
WORKER_SYSTEM_CAPABILITY_KEYS = frozenset(
    {
        "psmux",
        "tmux",
        "file_transfer_v2",
        "workspace_snapshot_v1",
        "assistant_inference_v1",
        "assistant_inference_only_v1",
        "work_execution_workspace_controls_v1",
        "work_execution_cancellation_v1",
        "work_execution_verification_v1",
        "work_execution_project_tests_v1",
        "work_execution_lease_watchdog_v1",
        "work_execution_preparation_v1",
        "work_execution_process_containment_v1",
        "remote_assist_v1",
        "remote_desktop_v1",
        "remote_uac_bridge_v1",
        "runtime_events_v1",
    }
)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off", ""}:
        return False
    return default


def reachable_backends_from_capabilities(capabilities: dict[str, Any]) -> list[str]:
    return [
        name
        for name, available in capabilities.items()
        if bool(available) and name not in WORKER_SYSTEM_CAPABILITY_KEYS
    ]


def _preparation_rejection_was_recorded(job: dict[str, Any], error: Exception) -> bool:
    """Only an exact server terminal receipt resolves a rejected observation."""
    if job.get("kind") != "workspace_prepare" or not isinstance(error, httpx.HTTPStatusError):
        return False
    if error.response.status_code not in {409, 422}:
        return False
    try:
        response = error.response.json()
    except ValueError:
        return False
    detail = response.get("detail") if isinstance(response, dict) else None
    return bool(isinstance(detail, dict) and detail.get("job_id") == job.get("job_id")
                and detail.get("job_terminal_status") == "failed")


class WorkerClient(Protocol):
    def heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]: ...

    def publish_sessions(self, sessions: list[dict[str, Any]]) -> None: ...

    def publish_provider_snapshots(self, providers: list[dict[str, Any]]) -> None: ...

    def publish_timeline(self, session_id: str, items: list[dict[str, Any]], *, replace: bool = False) -> None: ...

    def open_runtime(
        self,
        payload: dict[str, Any],
        *,
        previous_lease_token: str | None = None,
    ) -> dict[str, Any]: ...

    def publish_runtime_events(
        self,
        payload: dict[str, Any],
        *,
        lease_token: str,
    ) -> dict[str, Any]: ...

    def request_permission(self, permission: dict[str, Any]) -> dict[str, Any]: ...

    def get_permission(self, permission_id: str) -> dict[str, Any]: ...

    def resolve_secrets(self, refs: list[str], *, environment: str, namespace: str, job_id: str) -> dict[str, str]: ...

    def claim_job(self) -> dict[str, Any] | None: ...

    def complete_job(self, job_id: str, result_text: str) -> None: ...

    def fail_job(self, job_id: str, error_text: str) -> None: ...

    def upload_transfer(
        self,
        transfer_id: str,
        path: Path,
        *,
        content_type: str,
        filename: str,
        modified_at: str,
    ) -> dict[str, Any]: ...

    def download_transfer(self, transfer_id: str, destination: Path) -> dict[str, Any]: ...

    def capture_workspace_file_ref(
        self, project_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]: ...

    def allocate_workspace_snapshot_transfers(
        self, project_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]: ...

    def acknowledge_work_handoff(
        self, handoff_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]: ...


class _RuntimeAwareClient:
    def __init__(self, runtime: "WorkerRuntime") -> None:
        self._runtime = runtime

    def __getattr__(self, name: str) -> Any:
        return getattr(self._runtime.client, name)

    @property
    def runtime_fabric_enabled(self) -> bool:
        return self._runtime.runtime_fabric_enabled

    @property
    def runtime_event_state_dir(self) -> Path | None:
        return self._runtime.runtime_event_state_dir

    @property
    def runtime_fabric_supported_schemas(self) -> frozenset[str]:
        schemas = self._runtime.runtime_fabric_settings.get("supported_payload_schemas", [])
        return frozenset(str(schema) for schema in schemas)

    def queue_runtime_event(
        self,
        identity: RuntimeConversationIdentity,
        stream_id: str,
        event: dict[str, Any],
    ) -> None:
        self._runtime.queue_runtime_event(identity, stream_id, event)

    def flush_runtime_events(self, identity: RuntimeConversationIdentity) -> int:
        return self._runtime.flush_runtime_events(identity)

    def prepare_runtime(self, identity: RuntimeConversationIdentity) -> str:
        return self._runtime.prepare_runtime(identity)


@dataclass
class WorkerRuntime:
    client: WorkerClient
    worker_id: str
    workspace_roots: list[Path]
    discover_capabilities: Callable[[], dict[str, bool]]
    discover_sessions: Callable[[list[Path]], list[dict[str, Any]]]
    mark_sessions_published: Callable[[list[dict[str, Any]]], None] | None = None
    session_roots: list[Path] | None = None
    background_jobs: bool = False
    max_concurrent_jobs: int = 2
    job_poll_interval_seconds: float = 5.0
    heartbeat_interval_seconds: float = 30.0
    runtime_event_state_dir: Path | None = None
    runtime_outbox_bounds: dict[str, int] | None = None
    inference_only_backend: str | None = None
    fs_watcher: ProviderSessionFsWatcher | None = None
    codex_warm_pool: CodexWarmProcessPool | None = None

    def __post_init__(self) -> None:
        self.max_concurrent_jobs = self._normalize_max_concurrent_jobs(self.max_concurrent_jobs)
        self.job_poll_interval_seconds = self._normalize_interval_seconds(self.job_poll_interval_seconds)
        self.heartbeat_interval_seconds = self._normalize_interval_seconds(self.heartbeat_interval_seconds)
        if self.codex_warm_pool is None:
            self.codex_warm_pool = CodexWarmProcessPool(
                enabled=_env_bool("AGENTHUB_CODEX_WARM_POOL_ENABLED", False)
            )
        self._executor: ThreadPoolExecutor | None = self._build_executor() if self.background_jobs else None
        self._active_jobs: dict[Future[None], str] = {}
        self._synchronous_job_ids: set[str] = set()
        self._deferred_claimed_jobs: dict[str, dict[str, Any]] = {}
        self._retrying_deferred_job_ids: set[str] = set()
        self._work_cancellations: dict[str, threading.Event] = {}
        self._active_jobs_lock = threading.Lock()
        self._job_poller_stop: threading.Event | None = None
        self._job_poller_thread: threading.Thread | None = None
        self._heartbeat_poller_stop: threading.Event | None = None
        self._heartbeat_poller_thread: threading.Thread | None = None
        self._heartbeat_state_lock = threading.Lock()
        self._poller_epoch = 0
        self._last_poller_heartbeat_epoch = -1
        self._last_heartbeat_completed_at: float | None = None
        self._last_heartbeat_capabilities: dict[str, bool] | None = None
        self._published_timeline_digests: dict[str, str] = {}
        self._pending_max_concurrent_jobs: int | None = None
        self._runtime_aware_client = _RuntimeAwareClient(self)
        self.runtime_fabric_enabled = False
        self.runtime_fabric_settings: dict[str, Any] = {}
        self._runtime_fabric_suppressed_until = 0.0
        self.runtime_event_outbox: RuntimeEventOutbox | None = None
        self.runtime_event_publisher: RuntimeEventPublisher | None = None
        if self.runtime_event_state_dir is not None:
            bounds = RuntimeOutboxBounds(**(self.runtime_outbox_bounds or {}))
            self.runtime_event_outbox = RuntimeEventOutbox(self.runtime_event_state_dir, bounds=bounds)
            self.runtime_event_publisher = RuntimeEventPublisher(
                self.client,
                self.runtime_event_outbox,
                worker_id=self.worker_id,
                unsupported_callback=self.handle_runtime_transport_failure,
            )
        assist_runtime_dir = self.runtime_event_state_dir or (Path(__file__).resolve().parents[3] / ".runtime")
        self.remote_assist_supervisor = RemoteAssistSupervisor(
            client=self.client,
            worker_id=self.worker_id,
            runtime_dir=assist_runtime_dir,
            inference_only=bool(self.inference_only_backend),
        )

    @staticmethod
    def _normalize_max_concurrent_jobs(value: Any) -> int:
        return max(1, int(value or 1))

    @staticmethod
    def _normalize_interval_seconds(value: Any) -> float:
        return max(1.0, float(value or 1.0))

    def _build_executor(self) -> ThreadPoolExecutor:
        return ThreadPoolExecutor(max_workers=self.max_concurrent_jobs, thread_name_prefix="agenthub-job")

    def _rebuild_executor(self) -> None:
        previous = self._executor
        self._executor = self._build_executor()
        if previous is not None:
            previous.shutdown(wait=False)

    def _apply_runtime_settings(self, settings: dict[str, Any] | None) -> None:
        if not isinstance(settings, dict):
            return
        next_max = self._normalize_max_concurrent_jobs(settings.get("max_concurrent_jobs", self.max_concurrent_jobs))
        next_job_poll = self._normalize_interval_seconds(
            settings.get("job_poll_interval_seconds", self.job_poll_interval_seconds)
        )
        next_heartbeat = self._normalize_interval_seconds(
            settings.get("heartbeat_interval_seconds", self.heartbeat_interval_seconds)
        )
        if self.inference_only_backend is None and next_max != self.max_concurrent_jobs:
            self._set_max_concurrent_jobs(next_max)
        self.job_poll_interval_seconds = next_job_poll
        self.heartbeat_interval_seconds = next_heartbeat

    def _apply_runtime_fabric_advertisement(self, advertisement: Any) -> None:
        self.runtime_fabric_enabled = False
        self.runtime_fabric_settings = {}
        if time.monotonic() < self._runtime_fabric_suppressed_until:
            return
        if not isinstance(advertisement, dict) or advertisement.get("enabled") is not True:
            return
        if advertisement.get("protocol_version") != "1":
            return
        limits = advertisement.get("limits")
        schemas = advertisement.get("supported_payload_schemas")
        ttl_seconds = advertisement.get("ttl_seconds")
        required_limits = {
            "max_events_per_batch",
            "max_event_bytes",
            "max_batch_bytes",
            "max_pending_events",
            "max_pending_bytes",
        }
        if (
            not isinstance(limits, dict)
            or not required_limits.issubset(limits)
            or any(not isinstance(limits[key], int) or limits[key] < 1 for key in required_limits)
            or not isinstance(schemas, list)
            or not schemas
            or any(not isinstance(schema, str) or not schema for schema in schemas)
            or not isinstance(ttl_seconds, dict)
        ):
            return
        self.runtime_fabric_enabled = True
        self.runtime_fabric_settings = {
            "enabled": True,
            "protocol_version": "1",
            "supported_payload_schemas": list(schemas),
            "limits": {key: int(limits[key]) for key in required_limits},
            "ttl_seconds": dict(ttl_seconds),
        }

    def disable_runtime_fabric(self) -> None:
        self.runtime_fabric_enabled = False
        self.runtime_fabric_settings = {}

    def handle_runtime_transport_failure(self, status_code: int) -> None:
        if status_code not in {404, 426}:
            return
        self._runtime_fabric_suppressed_until = time.monotonic() + max(
            300.0,
            self.heartbeat_interval_seconds * 2,
        )
        self.disable_runtime_fabric()

    def queue_runtime_event(
        self,
        identity: RuntimeConversationIdentity,
        stream_id: str,
        event: dict[str, Any],
    ) -> None:
        if self.runtime_event_publisher is None:
            return
        self.runtime_event_publisher.enqueue(identity, stream_id, event)

    def flush_runtime_events(self, identity: RuntimeConversationIdentity) -> int:
        if not self.runtime_fabric_enabled or self.runtime_event_publisher is None:
            return 0
        use_scope = getattr(self.runtime_event_publisher, "_use_tick_scope", None)
        if callable(use_scope):
            with use_scope(None):
                return self.runtime_event_publisher.flush(identity, self.runtime_fabric_settings)
        return self.runtime_event_publisher.flush(identity, self.runtime_fabric_settings)

    @staticmethod
    def _is_retryable_runtime_prep_error(
        exc: Exception,
        outbox: RuntimeEventOutbox | None,
        conversation_key: str,
    ) -> bool:
        if isinstance(exc, RuntimePreparationDeferred):
            return True
        if isinstance(exc, RuntimeOutboxFull):
            return True
        if outbox is not None:
            binding = outbox.runtime_binding(conversation_key)
            if isinstance(binding, dict) and binding.get("quarantined") is True:
                return False
        if isinstance(exc, RuntimeOutboxError):
            return False
        if isinstance(exc, httpx.TransportError):
            return True
        if isinstance(exc, httpx.HTTPStatusError):
            return exc.response.status_code in {408, 429} or exc.response.status_code >= 500
        return False

    def prepare_runtime(self, identity: RuntimeConversationIdentity) -> str:
        if not self.runtime_fabric_enabled or self.runtime_event_publisher is None:
            raise RuntimeError("Runtime preparation requires negotiated Runtime Fabric and a durable outbox")
        if self.runtime_event_outbox is not None and self.runtime_fabric_settings.get("enabled") is True:
            is_inflight_fn = getattr(self.runtime_event_publisher, "_is_terminal_send_in_flight", None)
            unsettled_fn = getattr(self.runtime_event_outbox, "has_unsettled_terminal_state", None)
            if (
                callable(unsettled_fn)
                and unsettled_fn(identity.conversation_key)
                and not (callable(is_inflight_fn) and is_inflight_fn(identity.conversation_key))
            ):
                try:
                    self.flush_runtime_events(identity)
                except Exception as exc:
                    if self._is_retryable_runtime_prep_error(
                        exc, self.runtime_event_outbox, identity.conversation_key
                    ):
                        if isinstance(exc, RuntimePreparationDeferred):
                            raise
                        raise RuntimePreparationDeferred(
                            "Runtime terminal settlement encountered a transient error; retry workspace preparation"
                        ) from exc
                    raise
        try:
            return self.runtime_event_publisher.prepare(identity)
        except Exception as exc:
            if self._is_retryable_runtime_prep_error(
                exc, self.runtime_event_outbox, identity.conversation_key
            ):
                if isinstance(exc, RuntimePreparationDeferred):
                    raise
                raise RuntimePreparationDeferred(
                    "Runtime preparation encountered a transient error; retry workspace preparation"
                ) from exc
            raise

    def _sweep_expired_quarantined_outbox(self) -> int:
        if self.runtime_event_outbox is None:
            return 0
        now = (
            self.runtime_event_publisher.clock()
            if self.runtime_event_publisher is not None and callable(getattr(self.runtime_event_publisher, "clock", None))
            else None
        )
        try:
            return self.runtime_event_outbox.archive_expired_quarantined(now=now)
        except Exception as exc:  # noqa: BLE001 - outbox sweep must never crash worker loop
            print(
                f"AgentHub Runtime Fabric quarantine sweep deferred: {type(exc).__name__}",
                file=sys.stderr,
            )
            return 0

    def flush_pending_runtime_events(self) -> int:
        if self.runtime_event_outbox is not None:
            self._sweep_expired_quarantined_outbox()
        if not self.runtime_fabric_enabled or self.runtime_event_publisher is None or self.runtime_event_outbox is None:
            return 0
        newly_quarantined = False
        deferred_identities: list[RuntimeConversationIdentity] = []
        later_flushed_after_defer = False
        snapshot_fn = getattr(self.runtime_event_outbox, "snapshot_pending_tick", None)
        elig_fn = getattr(self.runtime_event_outbox, "eligible_streams_for_tick", None)
        if callable(snapshot_fn):
            initial_identities, max_entry_seq = snapshot_fn()
            if not initial_identities or max_entry_seq <= 0:
                return 0
        else:
            initial_identities = self.runtime_event_outbox.pending_identities()
            max_entry_seq = 1
        tick_scope = _TickFlushScope(max_entry_seq=max_entry_seq)
        use_scope = getattr(self.runtime_event_publisher, "_use_tick_scope", None)
        scope_cm = use_scope(tick_scope) if callable(use_scope) else nullcontext()

        def _has_remaining_in_scope(conv_key: str) -> bool:
            if not callable(elig_fn):
                return True
            return bool(elig_fn(conv_key, max_entry_seq=tick_scope.max_entry_seq))

        def _flush_one_identity(
            identity: RuntimeConversationIdentity,
            *,
            collect_defer: bool,
        ) -> int:
            nonlocal newly_quarantined
            existing_binding = self.runtime_event_outbox.runtime_binding(identity.conversation_key)  # type: ignore[union-attr]
            if isinstance(existing_binding, dict) and existing_binding.get("quarantined") is True:
                return 0
            before_acked = tick_scope.acked_count
            try:
                ret_val = self.runtime_event_publisher.flush(  # type: ignore[union-attr]
                    identity,
                    self.runtime_fabric_settings,
                )
                if tick_scope.acked_count == before_acked and isinstance(ret_val, int) and ret_val > 0:
                    tick_scope.acked_count += ret_val
                return tick_scope.acked_count - before_acked
            except RuntimeConflictQuarantined:
                newly_quarantined = True
                return tick_scope.acked_count - before_acked
            except RuntimeOutboxFull as exc:
                if collect_defer:
                    deferred_identities.append(identity)
                print(
                    f"AgentHub Runtime Fabric flush deferred: {type(exc).__name__}",
                    file=sys.stderr,
                )
                return tick_scope.acked_count - before_acked
            except Exception as exc:  # noqa: BLE001 - durable outbox keeps events for a later tick
                after_binding = self.runtime_event_outbox.runtime_binding(identity.conversation_key)  # type: ignore[union-attr]
                if isinstance(after_binding, dict) and after_binding.get("quarantined") is True:
                    newly_quarantined = True
                    return tick_scope.acked_count - before_acked
                print(
                    f"AgentHub Runtime Fabric flush deferred: {type(exc).__name__}",
                    file=sys.stderr,
                )
                return tick_scope.acked_count - before_acked

        with scope_cm:
            for identity in initial_identities:
                had_deferred_before = bool(deferred_identities)
                acked_delta = _flush_one_identity(identity, collect_defer=True)
                if acked_delta > 0 and had_deferred_before:
                    later_flushed_after_defer = True

            if deferred_identities and later_flushed_after_defer:
                for identity in deferred_identities:
                    if _has_remaining_in_scope(identity.conversation_key):
                        _flush_one_identity(identity, collect_defer=False)

        if newly_quarantined:
            self._sweep_expired_quarantined_outbox()
        return tick_scope.acked_count

    def _can_retry_deferred_job(self, job: dict[str, Any]) -> bool:
        if (
            job.get("kind") == "workspace_prepare"
            and self.runtime_event_state_dir is not None
            and self.runtime_event_publisher is not None
        ):
            try:
                from agenthub_worker.work_preparation import preparation_identity

                ident = preparation_identity(job, self.runtime_event_state_dir)
                if self.runtime_event_publisher._is_terminal_send_in_flight(ident.conversation_key):
                    return False
            except Exception:
                pass
        return True

    def _claim_job_from_client(self, deferred_ids: list[str]) -> dict[str, Any] | None:
        if deferred_ids:
            try:
                sig = inspect.signature(self.client.claim_job)
                accepts_deferred = "deferred_job_ids" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
            except (TypeError, ValueError):
                accepts_deferred = False
            if accepts_deferred:
                return self.client.claim_job(deferred_job_ids=deferred_ids)  # type: ignore[call-arg]
        return self.client.claim_job()

    def _drain_jobs(self) -> None:
        if self.background_jobs:
            self._drain_jobs_background()
            return
        with self._active_jobs_lock:
            deferred_ids = list(self._deferred_claimed_jobs.keys())
        for d_job_id in deferred_ids:
            with self._active_jobs_lock:
                peek_job = self._deferred_claimed_jobs.get(d_job_id)
            if peek_job is None or not self._can_retry_deferred_job(peek_job):
                continue
            with self._active_jobs_lock:
                d_job = self._deferred_claimed_jobs.pop(d_job_id, None)
                if d_job is None:
                    continue
                self._synchronous_job_ids.add(d_job_id)
                self._retrying_deferred_job_ids.add(d_job_id)
                self._register_work_cancellation_locked(d_job)
            try:
                result = self._execute_scoped_job(d_job)
            except WorkExecutionCancelled:
                pass
            except RuntimePreparationDeferred as exc:
                with self._active_jobs_lock:
                    self._deferred_claimed_jobs[d_job_id] = deepcopy(d_job)
                print(
                    f"AgentHub workspace preparation deferred while runtime settles for {d_job_id}: {exc}",
                    file=sys.stderr,
                )
            except Exception as exc:  # noqa: BLE001 - job failure must be reported to the control plane
                try:
                    self.client.fail_job(d_job_id, str(exc))
                except Exception as report_exc:  # noqa: BLE001 - keep worker alive even if API reporting fails
                    print(
                        f"AgentHub worker failed to report job failure for {d_job_id}: {report_exc}",
                        file=sys.stderr,
                    )
            else:
                try:
                    self.client.complete_job(d_job_id, result)
                except Exception as exc:  # noqa: BLE001 - stale recovery will make the running job visible again
                    if not _preparation_rejection_was_recorded(d_job, exc):
                        print(
                            f"AgentHub worker failed to report job completion for {d_job_id}: {exc}",
                            file=sys.stderr,
                        )
            finally:
                with self._active_jobs_lock:
                    self._synchronous_job_ids.discard(d_job_id)
                    self._retrying_deferred_job_ids.discard(d_job_id)
                    event = self._work_cancellations.pop(d_job_id, None)
                    if event is not None:
                        event.set()
        with self._active_jobs_lock:
            if len(self._deferred_claimed_jobs) >= self.max_concurrent_jobs:
                return
        while True:
            with self._active_jobs_lock:
                if len(self._deferred_claimed_jobs) >= self.max_concurrent_jobs:
                    break
                cur_deferred = sorted(
                    set(self._deferred_claimed_jobs) | self._retrying_deferred_job_ids
                )
            claim_started = time.monotonic()
            job = self._claim_job_from_client(cur_deferred)
            if job is None:
                break
            job_id = str(job["job_id"])
            with self._active_jobs_lock:
                self._synchronous_job_ids.add(job_id)
                self._register_work_cancellation_locked(job, request_started=claim_started)
            try:
                result = self._execute_scoped_job(job)
            except WorkExecutionCancelled:
                # The control plane already fenced this attempt. Do not turn a
                # stop request into another terminal callback or report.
                pass
            except RuntimePreparationDeferred as exc:
                with self._active_jobs_lock:
                    self._deferred_claimed_jobs[job_id] = deepcopy(job)
                print(
                    f"AgentHub workspace preparation deferred while runtime settles for {job_id}: {exc}",
                    file=sys.stderr,
                )
            except Exception as exc:  # noqa: BLE001 - job failure must be reported to the control plane
                try:
                    self.client.fail_job(job_id, str(exc))
                except Exception as report_exc:  # noqa: BLE001 - keep worker alive even if API reporting fails
                    print(
                        f"AgentHub worker failed to report job failure for {job_id}: {report_exc}",
                        file=sys.stderr,
                    )
            else:
                try:
                    self.client.complete_job(job_id, result)
                except Exception as exc:  # noqa: BLE001 - stale recovery will make the running job visible again
                    if not _preparation_rejection_was_recorded(job, exc):
                        print(
                            f"AgentHub worker failed to report job completion for {job_id}: {exc}",
                            file=sys.stderr,
                        )
            finally:
                with self._active_jobs_lock:
                    self._synchronous_job_ids.discard(job_id)
                    event = self._work_cancellations.pop(job_id, None)
                    if event is not None:
                        event.set()

    def _register_work_cancellation_locked(self, job: dict[str, Any], *, request_started: float | None = None) -> None:
        payload = job.get("payload")
        envelope = payload.get("work_execution") if isinstance(payload, dict) else None
        if job.get("kind") in {"session_input", "workspace_verify"} and isinstance(envelope, dict) and envelope.get("enforce_workspace_controls") is True:
            self._work_cancellations[str(job["job_id"])] = WorkLeaseWatchdog(
                job, request_started=time.monotonic() if request_started is None else request_started,
            )

    def _execute_scoped_job(self, job: dict[str, Any]) -> str:
        if self.inference_only_backend and (
            job.get("kind") != "assistant_inference"
            or job.get("backend") != self.inference_only_backend
            or job.get("worker_id") != self.worker_id
            or job.get("target_session_id")
            or job.get("workspace_root")
        ):
            raise ValueError("This worker only runs inference for its configured backend")
        kind = str(job.get("kind") or "")
        if kind.startswith("file_"):
            # The local worker is an independent boundary, including for queued
            # jobs received from an older server or through schedules.
            requested = str(job.get("workspace_root") or "").strip()
            if not requested or not Path(requested).is_absolute():
                raise ValueError("File job requires an absolute registered workspace root")
            if not is_workspace_within_roots(requested, self.workspace_roots):
                raise ValueError("Workspace root is not registered for this worker")
            if job.get("worker_id") != self.worker_id:
                raise ValueError("File job is not bound to this worker")
        elif kind in WORKSPACE_SCOPED_JOB_KINDS:
            job_worker_id = str(job.get("worker_id") or "").strip()
            if job_worker_id and job_worker_id != self.worker_id:
                raise ValueError("Workspace job is not bound to this worker")
            if self.workspace_roots:
                raw_root = str(job.get("workspace_root") or "").strip()
                if not raw_root and kind in REQUIRED_ROOT_WORKSPACE_JOB_KINDS:
                    raise ValueError("Workspace job requires a registered workspace root")
                if raw_root and not is_workspace_within_roots(raw_root, self.workspace_roots):
                    raise ValueError("Workspace root is not registered for this worker")
        with self._active_jobs_lock:
            cancellation_event = self._work_cancellations.get(str(job["job_id"]))
        if cancellation_event is not None and cancellation_event.is_set():
            raise WorkExecutionCancelled("Work lease is unavailable or expired; execution refused")
        kwargs: dict[str, Any] = {"cancellation_event": cancellation_event} if cancellation_event is not None else {}
        report_progress = getattr(self.client, "report_job_progress", None)
        if callable(report_progress):
            report_progress(job, "executing")

        target_sid = str(job.get("target_session_id") or "").strip()
        backend_name = str(job.get("backend") or "cli").strip().lower() or "cli"
        publish_timeline_fn = getattr(self.client, "publish_timeline", None)
        last_job_touch = [time.monotonic()]
        stream_revision = [0]
        tool_counter = [0]
        stream_identity: RuntimeConversationIdentity | None = None
        if (
            kind == "session_input"
            and target_sid
            and backend_name != "codex"
            and self.runtime_fabric_enabled
            and "timeline.item.v1" in self._runtime_aware_client.runtime_fabric_supported_schemas
        ):
            digest = hashlib.sha256(f"{backend_name}\0default\0{target_sid}".encode("utf-8")).hexdigest()
            stream_identity = RuntimeConversationIdentity(
                conversation_key=f"{backend_name}:{digest}",
                provider=backend_name,
                provider_scope_ref="default",
                provider_conversation_ref=f"{backend_name}_ref_{digest}",
                provider_runtime_ref=f"{backend_name}_ref_{digest}",
                compat_session_id=target_sid,
                adapter_name="cli-stream-json",
                adapter_version="1",
            )

        def _live_progress_callback(update: dict[str, Any]) -> None:
            now_mono = time.monotonic()
            if callable(report_progress) and (now_mono - last_job_touch[0]) >= 10.0:
                last_job_touch[0] = now_mono
                try:
                    report_progress(job, "executing")
                except Exception:
                    pass
            if kind == "session_input" and target_sid:
                item_type = str(update.get("item_type") or "")
                text_val = str(update.get("text") or "").strip()
                if item_type == "tool_call" and text_val and callable(publish_timeline_fn):
                    try:
                        publish_timeline_fn(
                            target_sid,
                            [
                                {
                                    "item_type": "tool_call",
                                    "role": "system",
                                    "text": text_val[:MAX_TOOL_MESSAGE_CHARS],
                                    "tool_name": update.get("tool_name"),
                                    "tool_call_id": update.get("tool_call_id"),
                                    "status": "completed",
                                    "payload": {"source": "cli_stream"},
                                }
                            ],
                            replace=False,
                        )
                    except Exception:
                        pass
                if stream_identity is not None and text_val:
                    try:
                        if item_type == "tool_call":
                            tool_counter[0] += 1
                            provider_item_id = f"{job.get('job_id')}:tool:{tool_counter[0]}"[:320]
                            rev = 0
                        else:
                            provider_item_id = f"{job.get('job_id')}:assistant"[:320]
                            rev = stream_revision[0]
                            stream_revision[0] += 1
                        self.queue_runtime_event(
                            stream_identity,
                            "timeline",
                            {
                                "event_id": str(uuid4()),
                                "provider_event_id": None,
                                "event_type": "timeline.item",
                                "source": "provider_structured",
                                "payload_schema": "timeline.item.v1",
                                "observed_at": datetime.now(timezone.utc).isoformat(),
                                "payload": {
                                    "provider_item_id": provider_item_id,
                                    "provider_revision": rev,
                                    "text": text_val[:MAX_CONVERSATION_MESSAGE_CHARS],
                                },
                            },
                        )
                        self.flush_runtime_events(stream_identity)
                    except Exception:
                        pass

        try:
            sig = inspect.signature(execute_job)
            has_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            accepts_progress = has_var_kw or "progress_callback" in sig.parameters
            accepts_warm_pool = has_var_kw or "warm_pool" in sig.parameters
        except (TypeError, ValueError):
            accepts_progress = False
            accepts_warm_pool = False
        if accepts_progress:
            kwargs["progress_callback"] = _live_progress_callback
        if accepts_warm_pool and self.codex_warm_pool is not None:
            kwargs["warm_pool"] = self.codex_warm_pool

        try:
            result = execute_job(
                job, client=self._runtime_aware_client, worker_id=self.worker_id,
                registered_workspace_roots=tuple(self.workspace_roots),
                **kwargs,
            )
        except WorkContainmentUnavailable:
            with self._active_jobs_lock:
                for event in self._work_cancellations.values():
                    event.set()
            # Stop local attempts first, then immediately withdraw capability.
            # A network failure cannot clear the cancellation or fault latch.
            try:
                self.heartbeat_once()
            except Exception:
                print("AgentHub worker could not report unavailable process containment", file=sys.stderr)
            raise
        finally:
            if kind in {"provider_login", "provider_logout"}:
                raw_backend = str(job.get("backend") or "").strip().lower()
                invalidate_provider_diagnostics_cache(raw_backend or None)
        if cancellation_event is not None and cancellation_event.is_set():
            raise WorkExecutionCancelled("Work execution was cancelled; report discarded")
        if callable(report_progress):
            report_progress(job, "returning_result")
        return result

    def _run_job_and_report(self, job: dict[str, Any]) -> None:
        job_id = str(job["job_id"])
        try:
            try:
                result = self._execute_scoped_job(job)
            except WorkExecutionCancelled:
                return
            except RuntimePreparationDeferred as exc:
                with self._active_jobs_lock:
                    self._deferred_claimed_jobs[job_id] = deepcopy(job)
                print(
                    f"AgentHub workspace preparation deferred while runtime settles for {job_id}: {exc}",
                    file=sys.stderr,
                )
                return
            except Exception as exc:  # noqa: BLE001 - job failure must be reported to the control plane
                try:
                    self.client.fail_job(job_id, str(exc))
                except Exception as report_exc:  # noqa: BLE001 - keep worker alive even if API reporting fails
                    print(f"AgentHub worker failed to report job failure for {job_id}: {report_exc}", file=sys.stderr)
                return
            try:
                self.client.complete_job(job_id, result)
            except Exception as exc:  # noqa: BLE001 - stale recovery will make the running job visible again
                if not _preparation_rejection_was_recorded(job, exc):
                    print(f"AgentHub worker failed to report job completion for {job_id}: {exc}", file=sys.stderr)
        finally:
            with self._active_jobs_lock:
                self._retrying_deferred_job_ids.discard(job_id)

    def _collect_finished_jobs(self) -> None:
        finished = [future for future in self._active_jobs if future.done()]
        for future in finished:
            job_id = self._active_jobs.pop(future)
            event = self._work_cancellations.pop(job_id, None)
            if event is not None:
                event.set()
            try:
                future.result()
            except Exception as exc:  # noqa: BLE001 - _run_job_and_report should catch, this is defensive
                print(f"AgentHub worker job task crashed for {job_id}: {exc}", file=sys.stderr)
        if not self._active_jobs and self._pending_max_concurrent_jobs is not None:
            self._swap_executor_locked(self._pending_max_concurrent_jobs)

    def _active_job_ids_snapshot(self) -> list[str]:
        with self._active_jobs_lock:
            self._collect_finished_jobs()
            return sorted(
                set(self._active_jobs.values())
                | self._synchronous_job_ids
                | set(self._deferred_claimed_jobs)
            )

    def _deferred_job_ids_snapshot(self) -> list[str]:
        with self._active_jobs_lock:
            self._collect_finished_jobs()
            return sorted(set(self._deferred_claimed_jobs) | self._retrying_deferred_job_ids)

    def _drain_jobs_background(self) -> None:
        if self._executor is None:
            raise RuntimeError("background job executor is not initialized")
        with self._active_jobs_lock:
            self._collect_finished_jobs()
            for d_job_id in list(self._deferred_claimed_jobs.keys()):
                if len(self._active_jobs) >= self.max_concurrent_jobs:
                    break
                if d_job_id in self._active_jobs.values():
                    continue
                peek_job = self._deferred_claimed_jobs.get(d_job_id)
                if peek_job is None or not self._can_retry_deferred_job(peek_job):
                    continue
                d_job = self._deferred_claimed_jobs.pop(d_job_id)
                self._retrying_deferred_job_ids.add(d_job_id)
                self._register_work_cancellation_locked(d_job)
                future = self._executor.submit(self._run_job_and_report, d_job)
                self._active_jobs[future] = d_job_id
            self._collect_finished_jobs()
            while (
                len(set(self._active_jobs.values()) | set(self._deferred_claimed_jobs))
                < self.max_concurrent_jobs
            ):
                cur_deferred = sorted(
                    set(self._deferred_claimed_jobs) | self._retrying_deferred_job_ids
                )
                claim_started = time.monotonic()
                job = self._claim_job_from_client(cur_deferred)
                if job is None:
                    break
                job_id = str(job["job_id"])
                self._register_work_cancellation_locked(job, request_started=claim_started)
                future = self._executor.submit(self._run_job_and_report, job)
                self._active_jobs[future] = job_id
                self._collect_finished_jobs()

    def start_job_poller(self) -> None:
        if not self.background_jobs:
            return
        if self._job_poller_thread is not None and self._job_poller_thread.is_alive():
            return
        stop_event = threading.Event()
        self._job_poller_stop = stop_event

        def poll_loop() -> None:
            while not stop_event.wait(self.job_poll_interval_seconds):
                try:
                    self._drain_jobs_background()
                except Exception as exc:  # noqa: BLE001 - polling should not kill the worker
                    print(f"AgentHub worker job poll failed: {exc}", file=sys.stderr)

        self._job_poller_thread = threading.Thread(target=poll_loop, name="agenthub-job-poller", daemon=True)
        self._job_poller_thread.start()

    def stop_job_poller(self) -> None:
        if self._job_poller_stop is not None:
            self._job_poller_stop.set()
        if self._job_poller_thread is not None and self._job_poller_thread is not threading.current_thread():
            self._job_poller_thread.join(timeout=max(2.0, self.job_poll_interval_seconds + 1.0))

    def heartbeat_once(self) -> dict[str, bool]:
        capabilities = self.discover_capabilities()
        if self.inference_only_backend:
            capabilities = {self.inference_only_backend: bool(capabilities.get(self.inference_only_backend))}
        workspace_roots = [normalize_workspace_root(str(root)) for root in self.workspace_roots]
        reachable_backends = reachable_backends_from_capabilities(capabilities)
        advertised_capabilities = dict(capabilities)
        advertised_capabilities["assistant_inference_v1"] = True
        if self.inference_only_backend:
            advertised_capabilities["assistant_inference_only_v1"] = True
        else:
            containment = strict_process_supported()
            advertised_capabilities["work_execution_workspace_controls_v1"] = containment
            advertised_capabilities["work_execution_cancellation_v1"] = containment
            from agenthub_worker.workspace_verification import trusted_roots
            advertised_capabilities["work_execution_verification_v1"] = containment
            advertised_capabilities["work_execution_project_tests_v1"] = containment and bool(trusted_roots())
            advertised_capabilities["work_execution_lease_watchdog_v1"] = containment
            advertised_capabilities["work_execution_preparation_v1"] = containment
            advertised_capabilities["work_execution_process_containment_v1"] = containment
            if self.remote_assist_supervisor.supported():
                from agenthub_worker.remote_assist import windows_system_bridge_ready

                advertised_capabilities["remote_assist_v1"] = True
                if "remote_desktop_v1" in capabilities:
                    advertised_capabilities["remote_desktop_v1"] = bool(capabilities["remote_desktop_v1"])
                else:
                    advertised_capabilities["remote_desktop_v1"] = (
                        True if os.name == "nt" else is_posix_gui_available()
                    )
                if os.name == "nt":
                    advertised_capabilities["remote_uac_bridge_v1"] = windows_system_bridge_ready(self.worker_id)
        if self.runtime_event_outbox is not None:
            advertised_capabilities["runtime_events_v1"] = True
            self._sweep_expired_quarantined_outbox()
        outbox_degraded = (
            self.runtime_event_outbox is not None
            and self.runtime_event_outbox.health()["status"] == "degraded"
        )
        heartbeat_started = time.monotonic()
        active_job_ids = self._active_job_ids_snapshot()
        deferred_job_ids = self._deferred_job_ids_snapshot()
        hb_payload: dict[str, Any] = {
            "status": "online" if reachable_backends and not outbox_degraded else "degraded",
            "reachable_backends": reachable_backends,
            "workspace_roots": workspace_roots,
            "capabilities": advertised_capabilities,
            "active_job_ids": active_job_ids,
        }
        if deferred_job_ids:
            hb_payload["deferred_job_ids"] = deferred_job_ids
        response = self.client.heartbeat(hb_payload)
        runtime_settings = None
        if isinstance(response, dict):
            cancelled_ids = response.get("cancelled_work_job_ids")
            if isinstance(cancelled_ids, list):
                with self._active_jobs_lock:
                    for job_id in cancelled_ids[:64]:
                        if isinstance(job_id, str):
                            self._deferred_claimed_jobs.pop(job_id, None)
                            if job_id in self._work_cancellations:
                                self._work_cancellations[job_id].set()
            leases = response.get("active_work_leases")
            if isinstance(leases, list):
                with self._active_jobs_lock:
                    for lease in leases[:64]:
                        if not isinstance(lease, dict):
                            continue
                        event = self._work_cancellations.get(lease.get("job_id"))
                        if isinstance(event, WorkLeaseWatchdog):
                            event.renew(lease, request_started=heartbeat_started)
            if isinstance(response.get("runtime_settings"), dict):
                runtime_settings = response.get("runtime_settings")
            else:
                worker_payload = response.get("worker")
                if isinstance(worker_payload, dict) and isinstance(worker_payload.get("runtime_settings"), dict):
                    runtime_settings = worker_payload.get("runtime_settings")
        self._apply_runtime_settings(runtime_settings)
        self._apply_runtime_fabric_advertisement(
            response.get("runtime_fabric") if isinstance(response, dict) else None
        )
        if isinstance(response, dict) and isinstance(response.get("remote_assist_directives"), list):
            self.remote_assist_supervisor.apply_directives(response["remote_assist_directives"])
        completed_at = time.monotonic()
        with self._heartbeat_state_lock:
            self._last_heartbeat_completed_at = completed_at
            self._last_heartbeat_capabilities = dict(capabilities)
            if (
                self._heartbeat_poller_thread is not None
                and threading.current_thread() is self._heartbeat_poller_thread
            ):
                self._last_poller_heartbeat_epoch = self._poller_epoch
        return capabilities

    def _set_max_concurrent_jobs(self, desired: int) -> None:
        if not self.background_jobs:
            self.max_concurrent_jobs = desired
            return
        with self._active_jobs_lock:
            self._collect_finished_jobs()
            if self._active_jobs:
                self._pending_max_concurrent_jobs = desired
                return
            self._swap_executor_locked(desired)

    def _swap_executor_locked(self, desired: int) -> None:
        previous = self._executor
        self._executor = ThreadPoolExecutor(
            max_workers=desired,
            thread_name_prefix="agenthub-job",
        )
        self.max_concurrent_jobs = desired
        self._pending_max_concurrent_jobs = None
        if previous is not None:
            previous.shutdown(wait=False)

    def start_heartbeat_poller(self) -> None:
        if self._heartbeat_poller_thread is not None and self._heartbeat_poller_thread.is_alive():
            return
        with self._heartbeat_state_lock:
            self._poller_epoch += 1
            self._last_poller_heartbeat_epoch = -1
        stop_event = threading.Event()
        self._heartbeat_poller_stop = stop_event

        def heartbeat_loop() -> None:
            while not stop_event.wait(self.heartbeat_interval_seconds):
                try:
                    self.heartbeat_once()
                except Exception as exc:  # noqa: BLE001 - heartbeat polling should not kill the worker
                    print(f"AgentHub worker heartbeat poll failed: {exc}", file=sys.stderr)

        self._heartbeat_poller_thread = threading.Thread(target=heartbeat_loop, name="agenthub-heartbeat-poller", daemon=True)
        self._heartbeat_poller_thread.start()

    def stop_heartbeat_poller(self) -> None:
        if self._heartbeat_poller_stop is not None:
            self._heartbeat_poller_stop.set()
        if self._heartbeat_poller_thread is not None and self._heartbeat_poller_thread is not threading.current_thread():
            self._heartbeat_poller_thread.join(timeout=max(2.0, self.heartbeat_interval_seconds + 1.0))
        with self._heartbeat_state_lock:
            self._last_poller_heartbeat_epoch = -1

    def _reusable_poller_capabilities(self) -> dict[str, bool] | None:
        poller = self._heartbeat_poller_thread
        if poller is None or not poller.is_alive():
            return None
        now = time.monotonic()
        freshness_window = max(self.heartbeat_interval_seconds * 2.5, 60.0)
        with self._heartbeat_state_lock:
            if (
                self._last_poller_heartbeat_epoch != self._poller_epoch
                or self._last_heartbeat_capabilities is None
                or self._last_heartbeat_completed_at is None
            ):
                return None
            if (now - self._last_heartbeat_completed_at) > freshness_window:
                return None
            return dict(self._last_heartbeat_capabilities)

    def start_remote_assist_standby(self) -> None:
        self.remote_assist_supervisor.start()

    def start_fs_watcher(self) -> None:
        if self.inference_only_backend:
            return
        if not _env_bool("AGENTHUB_FS_WATCHER_ENABLED", True):
            return
        if self.fs_watcher is None:
            discovery_roots = self.workspace_roots if self.session_roots is None else self.session_roots
            if not discovery_roots:
                return
            self.fs_watcher = ProviderSessionFsWatcher(discovery_roots)
        self.fs_watcher.start()

    def stop_fs_watcher(self) -> None:
        if self.fs_watcher is not None:
            self.fs_watcher.stop()

    def wait_for_next_tick(self, interval_seconds: float) -> bool:
        if self.fs_watcher is not None:
            return self.fs_watcher.wait_for_wakeup(interval_seconds)
        time.sleep(interval_seconds)
        return False

    def _invoke_discover_sessions(
        self,
        discovery_roots: list[Path],
        only_providers: frozenset[str] | None,
    ) -> list[dict[str, Any]]:
        if only_providers is None:
            return self.discover_sessions(discovery_roots)
        accepts_only = False
        try:
            sig = inspect.signature(self.discover_sessions)
            accepts_only = any(
                p.kind == inspect.Parameter.VAR_KEYWORD or p.name == "only_providers"
                for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            accepts_only = False
        if accepts_only:
            return self.discover_sessions(discovery_roots, only_providers=only_providers)  # type: ignore[call-arg]
        return self.discover_sessions(discovery_roots)

    def shutdown(self, *, wait: bool = True) -> None:
        with self._active_jobs_lock:
            for event in self._work_cancellations.values():
                event.set()
            self._deferred_claimed_jobs.clear()
            self._retrying_deferred_job_ids.clear()
        if self.codex_warm_pool is not None:
            self.codex_warm_pool.close()
        self.stop_fs_watcher()
        self.remote_assist_supervisor.stop()
        self.stop_heartbeat_poller()
        self.stop_job_poller()
        if self._executor is not None:
            self._executor.shutdown(wait=wait)
            if wait:
                with self._active_jobs_lock:
                    self._collect_finished_jobs()
        if self.runtime_event_outbox is not None:
            self.runtime_event_outbox.close()
        close_client = getattr(self.client, "close", None)
        if callable(close_client):
            close_client()

    def run_once(self) -> None:
        reused_capabilities = self._reusable_poller_capabilities()
        capabilities = (
            reused_capabilities if reused_capabilities is not None else self.heartbeat_once()
        )
        if self.inference_only_backend:
            self._drain_jobs()
            return
        self.flush_pending_runtime_events()
        self._drain_jobs()

        if hasattr(self.client, "publish_provider_snapshots"):
            try:
                self.client.publish_provider_snapshots(provider_snapshots_from_capabilities(capabilities))
            except Exception as exc:  # noqa: BLE001 - provider snapshots are auxiliary sync data
                print(f"AgentHub worker provider snapshot publish failed: {exc}", file=sys.stderr)

        discovery_roots = self.workspace_roots if self.session_roots is None else self.session_roots
        should_scan = True
        only_providers: frozenset[str] | None = None
        if self.fs_watcher is not None:
            should_scan, only_providers = self.fs_watcher.plan_discovery_pass()

        if should_scan:
            try:
                sessions = self._invoke_discover_sessions(discovery_roots, only_providers)
                if (
                    self.workspace_roots
                    and os.environ.get("AGENTHUB_DISCOVER_ALL_LOCAL_SESSIONS", "").strip().lower() not in {"1", "true", "yes"}
                ):
                    sessions = [
                        session
                        for session in sessions
                        if not isinstance(session, dict)
                        or not str(session.get("workspace_root") or "").strip()
                        or is_workspace_within_roots(str(session.get("workspace_root")), self.workspace_roots)
                    ]
                for batch in session_batches(sessions, self.worker_id):
                    self.client.publish_sessions(batch)
                timeline_failed_sessions: set[str] = set()
                if hasattr(self.client, "publish_timeline"):
                    batches_by_session: dict[str, list[TimelineBatch]] = {}
                    for batch in timeline_batches(sessions, self.worker_id):
                        batches_by_session.setdefault(batch.session_id, []).append(batch)
                    for session_id, batches in batches_by_session.items():
                        digest = timeline_batches_digest(batches)
                        if self._published_timeline_digests.get(session_id) == digest:
                            continue
                        published_all = True
                        for batch in batches:
                            try:
                                self.client.publish_timeline(batch.session_id, batch.items, replace=batch.replace)
                            except Exception as exc:  # noqa: BLE001 - keep core session discovery alive
                                print(f"AgentHub worker timeline publish failed for {batch.session_id}: {exc}", file=sys.stderr)
                                published_all = False
                                timeline_failed_sessions.add(session_id)
                                break
                        if published_all:
                            self._published_timeline_digests[session_id] = digest

                if self.mark_sessions_published is not None:
                    published_sessions = [
                        session
                        for session in sessions
                        if str(session.get("session_id") or "") not in timeline_failed_sessions
                    ]
                    if published_sessions:
                        try:
                            self.mark_sessions_published(published_sessions)
                        except Exception as exc:  # noqa: BLE001 - a missed checkpoint only causes a safe retry
                            print(f"AgentHub worker publication checkpoint failed: {exc}", file=sys.stderr)
            except Exception:
                if self.fs_watcher is not None:
                    self.fs_watcher.mark_dirty_providers(only_providers)
                raise

        self._drain_jobs()


def run_forever(runtime: WorkerRuntime, interval_seconds: int) -> None:
    start_heartbeat_poller = getattr(runtime, "start_heartbeat_poller", None)
    if callable(start_heartbeat_poller):
        start_heartbeat_poller()
    start_job_poller = getattr(runtime, "start_job_poller", None)
    if callable(start_job_poller):
        start_job_poller()
    start_remote_assist = getattr(runtime, "start_remote_assist_standby", None)
    if callable(start_remote_assist):
        start_remote_assist()
    start_fs_watcher = getattr(runtime, "start_fs_watcher", None)
    if callable(start_fs_watcher):
        start_fs_watcher()
    try:
        while True:
            try:
                runtime.run_once()
            except Exception as exc:  # noqa: BLE001 - workers should survive transient API/network failures
                print(f"AgentHub worker tick failed: {exc}", file=sys.stderr)
            wait_for_next_tick = getattr(runtime, "wait_for_next_tick", None)
            if callable(wait_for_next_tick):
                wait_for_next_tick(interval_seconds)
            else:
                time.sleep(interval_seconds)
    finally:
        shutdown = getattr(runtime, "shutdown", None)
        if callable(shutdown):
            shutdown(wait=True)


def _truncate_text(value: Any, limit: int, marker: str = "...") -> Any:
    if not isinstance(value, str):
        return value
    if len(value) <= limit:
        return value
    keep = max(0, limit - len(marker))
    return f"{value[:keep]}{marker}"


def _json_payload_bytes(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8"))


class _JsonArrayPayloadSizer:
    def __init__(self, base_payload: dict[str, Any], array_key: str) -> None:
        payload = dict(base_payload)
        payload[array_key] = []
        self._base_bytes = _json_payload_bytes(payload)
        self._content_bytes = 0
        self._count = 0

    @property
    def count(self) -> int:
        return self._count

    def candidate_bytes(self, item: dict[str, Any]) -> tuple[int, int]:
        item_bytes = _json_payload_bytes(item)
        separator_bytes = 1 if self._count else 0
        return self._base_bytes + self._content_bytes + separator_bytes + item_bytes, item_bytes

    def append(self, item_bytes: int) -> None:
        if self._count:
            self._content_bytes += 1
        self._content_bytes += item_bytes
        self._count += 1


def _trim_timeline_items(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    trimmed: list[dict[str, Any]] = []
    for item in value[-MAX_RUNTIME_TIMELINE_ITEMS:]:
        if not isinstance(item, dict):
            continue
        next_item = dict(item)
        item_type = str(next_item.get("item_type") or "")
        limit = MAX_CONVERSATION_MESSAGE_CHARS if item_type in CONVERSATION_TIMELINE_TYPES else MAX_TOOL_MESSAGE_CHARS
        next_item["text"] = _truncate_text(next_item.get("text"), limit, TRUNCATION_MARKER)
        trimmed.append(next_item)
    return trimmed


def _runtime_message_limit(message: dict[str, Any]) -> int:
    kind = str(message.get("kind") or message.get("item_type") or "")
    role = str(message.get("role") or "")
    if kind in CONVERSATION_TIMELINE_TYPES or role in CONVERSATION_MESSAGE_ROLES:
        return MAX_CONVERSATION_MESSAGE_CHARS
    return MAX_TOOL_MESSAGE_CHARS


def _trim_runtime_metadata(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    metadata = dict(value)
    messages = metadata.get("messages")
    if isinstance(messages, list):
        trimmed_messages = []
        for message in messages[-MAX_RUNTIME_MESSAGES:]:
            if isinstance(message, dict):
                next_message = dict(message)
                next_message["text"] = _truncate_text(
                    next_message.get("text"),
                    _runtime_message_limit(next_message),
                    TRUNCATION_MARKER,
                )
                trimmed_messages.append(next_message)
            else:
                trimmed_messages.append(message)
        metadata["messages"] = trimmed_messages
    timeline = metadata.get("timeline")
    if isinstance(timeline, list):
        metadata["timeline"] = _trim_timeline_items(timeline)
    return metadata


def trim_session_for_publish(session: dict[str, Any], worker_id: str) -> dict[str, Any]:
    trimmed = {**session, "worker_id": worker_id}
    for key in [key for key in trimmed if key.startswith("_agenthub_")]:
        trimmed.pop(key, None)
    trimmed.pop("timeline", None)
    trimmed["activity_summary"] = _truncate_text(trimmed.get("activity_summary"), MAX_ACTIVITY_CHARS)
    trimmed["last_message"] = _truncate_text(trimmed.get("last_message"), MAX_MESSAGE_CHARS)
    runtime_metadata = _trim_runtime_metadata(trimmed.get("runtime_metadata"))
    if isinstance(runtime_metadata, dict):
        runtime_metadata.pop("timeline", None)
    trimmed["runtime_metadata"] = runtime_metadata
    return trimmed


def session_batches(sessions: list[dict[str, Any]], worker_id: str) -> list[list[dict[str, Any]]]:
    trimmed_sessions = [trim_session_for_publish(session, worker_id) for session in sessions]
    batches: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_sizer = _JsonArrayPayloadSizer({"worker_id": worker_id}, "sessions")
    for session in trimmed_sessions:
        candidate_bytes, session_bytes = current_sizer.candidate_bytes(session)
        too_many_sessions = current_sizer.count + 1 > SESSION_DISCOVERY_BATCH_SIZE
        too_large = candidate_bytes > MAX_DISCOVERY_PAYLOAD_BYTES
        if current and (too_many_sessions or too_large):
            batches.append(current)
            current = [session]
            current_sizer = _JsonArrayPayloadSizer({"worker_id": worker_id}, "sessions")
            _, session_bytes = current_sizer.candidate_bytes(session)
            current_sizer.append(session_bytes)
        else:
            current.append(session)
            current_sizer.append(session_bytes)
    if current:
        batches.append(current)
    return batches


@dataclass(frozen=True)
class TimelineBatch:
    session_id: str
    items: list[dict[str, Any]]
    replace: bool


def timeline_batches_digest(batches: list[TimelineBatch]) -> str:
    payload = [
        {
            "session_id": batch.session_id,
            "replace": batch.replace,
            "items": batch.items,
        }
        for batch in batches
    ]
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _timeline_items_for_publish(session: dict[str, Any]) -> list[dict[str, Any]]:
    timeline = session.get("timeline")
    if not isinstance(timeline, list):
        runtime_metadata = session.get("runtime_metadata")
        if isinstance(runtime_metadata, dict):
            timeline = runtime_metadata.get("timeline")
    return _trim_timeline_items(timeline)


def timeline_batches(sessions: list[dict[str, Any]], worker_id: str) -> list[TimelineBatch]:
    batches: list[TimelineBatch] = []
    for session in sessions:
        session_id = str(session.get("session_id") or "")
        if not session_id:
            continue
        current: list[dict[str, Any]] = []
        replace = True
        current_sizer = _JsonArrayPayloadSizer({"worker_id": worker_id, "replace": replace}, "items")
        for item in _timeline_items_for_publish(session):
            candidate_bytes, item_bytes = current_sizer.candidate_bytes(item)
            too_large = candidate_bytes > MAX_TIMELINE_PAYLOAD_BYTES
            if current and too_large:
                batches.append(TimelineBatch(session_id=session_id, items=current, replace=replace))
                current = [item]
                replace = False
                current_sizer = _JsonArrayPayloadSizer({"worker_id": worker_id, "replace": replace}, "items")
                _, item_bytes = current_sizer.candidate_bytes(item)
                current_sizer.append(item_bytes)
            else:
                current.append(item)
                current_sizer.append(item_bytes)
        if current:
            batches.append(TimelineBatch(session_id=session_id, items=current, replace=replace))
    return batches
