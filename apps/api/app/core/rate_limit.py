from __future__ import annotations

import math
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Iterable

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from app.core.config import Settings

MAX_RATE_LIMIT_BUCKETS = 4096


def client_ip(request: Request, trusted_proxy_ips: Iterable[str]) -> str:
    """Resolve the caller's address; X-Forwarded-For counts only behind a trusted proxy."""
    direct_ip = request.client.host if request.client else "unknown"
    trusted = {ip.strip() for ip in trusted_proxy_ips if ip and ip.strip()}
    if direct_ip in trusted:
        forwarded_for = request.headers.get("x-forwarded-for", "")
        if forwarded_for:
            hops = [hop.strip() for hop in forwarded_for.split(",") if hop.strip()]
            for hop in reversed(hops):
                if hop not in trusted:
                    return hop
            if hops:
                return hops[0]
    return direct_ip


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, settings: Settings) -> None:  # type: ignore[no-untyped-def]
        super().__init__(app)
        self.settings = settings
        self.buckets: OrderedDict[tuple[str, str], deque[float]] = OrderedDict()

    def _max_window_seconds(self) -> int:
        return max(
            1,
            self.settings.login_rate_limit_window_seconds,
            self.settings.mutation_rate_limit_window_seconds,
            self.settings.runtime_fabric_rate_limit_window_seconds,
        )

    def _prune_buckets(self, now: float) -> None:
        max_window = self._max_window_seconds()
        stale_keys = [
            bucket_key
            for bucket_key, timestamps in self.buckets.items()
            if not timestamps or now - timestamps[-1] > max_window
        ]
        for bucket_key in stale_keys:
            self.buckets.pop(bucket_key, None)
        while len(self.buckets) >= MAX_RATE_LIMIT_BUCKETS:
            self.buckets.popitem(last=False)

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        if not self.settings.rate_limit_enabled:
            return await call_next(request)

        limit = self._limit_for(request)
        if limit is None:
            return await call_next(request)

        rule_name, count, window = limit
        key = (self._client_ip(request), rule_name)
        now = time.monotonic()
        bucket = self.buckets.get(key)
        if bucket is not None:
            while bucket and now - bucket[0] > window:
                bucket.popleft()
            if not bucket:
                self.buckets.pop(key, None)
                bucket = None
        if bucket is None:
            if len(self.buckets) >= MAX_RATE_LIMIT_BUCKETS:
                self._prune_buckets(now)
            bucket = deque()
            self.buckets[key] = bucket
        else:
            self.buckets.move_to_end(key)

        if len(bucket) >= count:
            retry_after = max(1, math.ceil(window - (now - bucket[0])))
            if rule_name == "runtime_fabric":
                return JSONResponse(
                    status_code=429,
                    headers={"Retry-After": str(retry_after)},
                    content={
                        "detail": {
                            "message": "Runtime Fabric rate limit exceeded",
                            "code": "RUNTIME_RATE_LIMITED",
                        }
                    },
                )
            return JSONResponse(
                status_code=429,
                headers={"Retry-After": str(retry_after)},
                content={"detail": "Rate limit exceeded", "code": "RATE_LIMITED"},
            )
        bucket.append(now)
        return await call_next(request)

    def _client_ip(self, request: Request) -> str:
        return client_ip(request, self.settings.trusted_proxy_ips)

    def _limit_for(self, request: Request) -> tuple[str, int, int] | None:
        path = request.url.path
        method = request.method
        if method == "POST" and path.startswith(
            ("/api/internal/runtime/v1/", "/api/worker/runtime/v1/")
        ):
            return (
                "runtime_fabric",
                self.settings.runtime_fabric_rate_limit_count,
                self.settings.runtime_fabric_rate_limit_window_seconds,
            )
        if method == "POST":
            login_rules = {
                "/api/auth/login": "auth_login",
                "/api/auth/register": "auth_register",
                "/api/auth/register/request": "auth_register_request",
                "/api/remote-assist/step-up": "remote_assist_step_up",
                "/api/invites/accept": "invite_accept",
                "/api/worker/enroll": "worker_enroll",
                "/api/workers/register": "worker_register",
                "/oauth/token": "oauth_token",
                "/oauth/revoke": "oauth_revoke",
            }
            if path in login_rules:
                return (
                    login_rules[path],
                    self.settings.login_rate_limit_count,
                    self.settings.login_rate_limit_window_seconds,
                )
            if path.startswith("/api/assistant/threads/") and path.endswith("/turns"):
                return (
                    "assistant_turns",
                    self.settings.mutation_rate_limit_count,
                    self.settings.mutation_rate_limit_window_seconds,
                )
        if method in {"POST", "DELETE"}:
            mutation_rule: str | None = None
            if path.startswith("/api/tokens"):
                mutation_rule = "tokens_mutate"
            elif path == "/api/jobs":
                mutation_rule = "jobs_create"
            elif path == "/api/voice/transcribe":
                mutation_rule = "voice_transcribe"
            elif path == "/api/voice/stream-auth":
                mutation_rule = "voice_stream_auth"
            elif path == "/api/voice/turn":
                mutation_rule = "voice_turn"
            elif path.endswith("/input"):
                mutation_rule = "session_input"
            elif path == "/api/auth/bootstrap":
                mutation_rule = "auth_bootstrap"
            elif self.settings.hosted_enabled and method == "POST" and path in {"/api/spaces", "/api/invites"}:
                mutation_rule = "spaces_create" if path == "/api/spaces" else "invites_create"
            if mutation_rule is not None:
                return (
                    mutation_rule,
                    self.settings.mutation_rate_limit_count,
                    self.settings.mutation_rate_limit_window_seconds,
                )
        return None
