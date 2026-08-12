from __future__ import annotations

import math
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from ipaddress import ip_address, ip_network

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from app.core.config import Settings


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, settings: Settings) -> None:  # type: ignore[no-untyped-def]
        super().__init__(app)
        self.settings = settings
        self.buckets: dict[tuple[str, str], deque[float]] = defaultdict(deque)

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

        count, window = limit
        key = (self._client_ip(request), f"{request.method}:{request.url.path}")
        now = time.monotonic()
        bucket = self.buckets[key]
        while bucket and now - bucket[0] > window:
            bucket.popleft()
        if len(bucket) >= count:
            retry_after = max(1, math.ceil(window - (now - bucket[0])))
            if request.url.path.startswith(("/api/internal/runtime/v1/", "/api/worker/runtime/v1/")):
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
        forwarded = request.headers.get("x-forwarded-for")
        peer = request.client.host if request.client else "unknown"
        if forwarded and self._is_trusted_proxy(peer):
            chain = [candidate.strip() for candidate in forwarded.split(",") if candidate.strip()]
            for candidate in reversed(chain):
                if not self._is_trusted_proxy(candidate):
                    return candidate
            if chain:
                return chain[0]
        return peer

    def _is_trusted_proxy(self, candidate: str) -> bool:
        for configured in self.settings.trusted_proxy_ips:
            if candidate == configured:
                return True
            try:
                if ip_address(candidate) in ip_network(configured, strict=False):
                    return True
            except ValueError:
                continue
        return False

    def _limit_for(self, request: Request) -> tuple[int, int] | None:
        path = request.url.path
        if request.method == "POST" and path.startswith(
            ("/api/internal/runtime/v1/", "/api/worker/runtime/v1/")
        ):
            return (
                self.settings.runtime_fabric_rate_limit_count,
                self.settings.runtime_fabric_rate_limit_window_seconds,
            )
        if request.method == "POST" and path == "/api/auth/login":
            return (
                self.settings.login_rate_limit_count,
                self.settings.login_rate_limit_window_seconds,
            )
        if request.method in {"POST", "DELETE"} and (
            path.startswith("/api/tokens")
            or path == "/api/jobs"
            or path == "/api/voice/transcribe"
            or path == "/api/voice/stream-auth"
            or path == "/api/voice/turn"
            or path.endswith("/input")
            or path == "/api/auth/bootstrap"
        ):
            return (
                self.settings.mutation_rate_limit_count,
                self.settings.mutation_rate_limit_window_seconds,
            )
        return None
