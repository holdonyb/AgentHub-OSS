"""Fail-closed local deadline for one server-owned Work attempt."""
from __future__ import annotations

from datetime import datetime, timezone
import math
import threading
import time
from typing import Any


# Stop before the server can replace the attempt; process teardown needs time.
LEASE_STOP_GRACE_SECONDS = 5.0
_IDENTITY_FIELDS = ("job_id", "lease_id", "lease_epoch", "attempt_number", "runtime_id", "runtime_generation")


def _timestamp(value: Any) -> float:
    if not isinstance(value, str):
        raise ValueError("Missing lease timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


class WorkLeaseWatchdog(threading.Event):
    """An expired/cancelled instance can never be renewed or reused."""

    def __init__(self, job: dict[str, Any], *, request_started: float) -> None:
        super().__init__()
        self._lock = threading.RLock()
        self._timer: threading.Timer | None = None
        self._deadline = 0.0
        self._version = -1
        self._last_request_started = -math.inf
        envelope = job.get("payload", {}).get("work_execution", {})
        self._identity = {key: job.get(key) if key == "job_id" else envelope.get(key) for key in _IDENTITY_FIELDS}
        try:
            if any(value is None for value in self._identity.values()):
                raise ValueError("Missing Work attempt identity")
            if not self._apply(job.get("work_lease"), request_started, initial=True):
                self.set()
        except (ValueError, TypeError, OverflowError):
            self.set()

    def _expire_locked(self) -> bool:
        if super().is_set():
            return True
        if time.monotonic() >= self._deadline:
            self.set()
            return True
        return False

    def is_set(self) -> bool:
        with self._lock:
            return self._expire_locked()

    def set(self) -> None:
        with self._lock:
            super().set()
            if self._timer is not None:
                self._timer.cancel()

    def clear(self) -> None:
        raise RuntimeError("A Work lease cancellation cannot be cleared")

    def close(self) -> None:
        self.set()

    def _wake(self) -> None:
        with self._lock:
            if not self._expire_locked():
                self._arm_locked()

    def _arm_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        self._timer = threading.Timer(max(0.001, self._deadline - time.monotonic()), self._wake)
        self._timer.daemon = True
        self._timer.start()

    def _apply(self, value: Any, request_started: float, *, initial: bool = False) -> bool:
        with self._lock:
            # Check expiry under the same lock as renewal, before reading a new deadline.
            if (not initial and self._expire_locked()) or super().is_set():
                return False
            if not isinstance(value, dict) or any(value.get(key) != expected for key, expected in self._identity.items()):
                return False
            version = value.get("lease_version")
            if type(version) is not int or version <= self._version or request_started <= self._last_request_started:
                return False
            remaining = _timestamp(value.get("expires_at")) - _timestamp(value.get("server_now"))
            deadline = request_started + remaining - LEASE_STOP_GRACE_SECONDS
            if not math.isfinite(deadline) or deadline <= time.monotonic():
                self.set()
                return False
            self._deadline = deadline
            self._version = version
            self._last_request_started = request_started
            self._arm_locked()
            return True

    def renew(self, value: Any, *, request_started: float) -> bool:
        try:
            return self._apply(value, request_started)
        except (ValueError, TypeError, OverflowError):
            # Invalid responses cannot grant extra execution time.
            return False
