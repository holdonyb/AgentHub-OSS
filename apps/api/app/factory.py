from __future__ import annotations

from contextlib import AsyncExitStack, asynccontextmanager
import asyncio
import logging
import re

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError, OperationalError

from app.core.config import Settings
from app.core.database import create_db_engine, create_session_local, init_database
from app.core.deps import AUTH_PROVENANCE_HEADERS, compute_auth_provenance_raw_headers
from app.core.file_transfer_cleanup import FileTransferCleanupWorker
from app.core.rate_limit import RateLimitMiddleware
from app.core.push_dispatcher import PushDispatchWorker
from app.core.security import generate_token
from app.core.space_changelog import ensure_sqlalchemy_commit_wakeup_listener, get_space_changelog_hub
from app.core.token_usage import TokenUsageRecorder
from app.core.work_dispatch import work_dispatch_loop
from app.external.router import router as external_router
from app.privacy_deletion import router as privacy_deletion_router
from app.job_receipts import router as job_receipts_router
from app.companions import router as companions_router
from app.session_handoff import router as session_handoff_router
from app.shared_skills import router as shared_skills_router
from app.organization import router as organization_router
from app.organization_runtime import router as organization_runtime_router
from app import organization_followup as _organization_followup  # noqa: F401
from app.organization_sessions import router as organization_sessions_router
from app.remote_projects import router as remote_projects_router
from app.routers import (
    assistant,
    auth,
    events,
    internal,
    jobs,
    memory,
    notifications,
    open_agents,
    orchestration,
    permissions,
    providers,
    privacy_controls,
    push_devices,
    remote_assist,
    resource_access,
    schedules,
    secrets,
    sessions,
    spaces,
    settings as settings_router,
    sync,
    tasks,
    timeline,
    voice,
    voice_actions,
    work_graph,
    work_preparation,
    workspace_graph,
    worker_relay,
    workers,
    workspace_files,
)

logger = logging.getLogger("agenthub")


def _database_error_payload(error: OperationalError) -> tuple[int, dict[str, str]]:
    message = str(error).lower()
    if "database is locked" in message or "database schema is locked" in message:
        return 503, {"message": "Database is busy, retry shortly", "code": "DB_BUSY"}
    return 500, {"message": "Database operation failed", "code": "DB_OPERATION_FAILED"}


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    engine = create_db_engine(settings.database_url)
    SessionLocal = create_session_local(engine)
    init_database(engine)
    db_url = settings.database_url
    use_separate_bg_engine = (
        db_url.startswith("sqlite")
        and ":memory:" not in db_url
        and "mode=memory" not in db_url
    )
    bg_engine = create_db_engine(db_url) if use_separate_bg_engine else None
    BgSessionLocal = create_session_local(bg_engine) if bg_engine is not None else SessionLocal
    # The scheduler has its own SQLite engine. Both request and background
    # sessions must use this application's lease policy, including overrides.
    SessionLocal.configure(info={"agenthub_settings": settings})
    if BgSessionLocal is not SessionLocal:
        BgSessionLocal.configure(info={"agenthub_settings": settings})
    push_dispatcher = PushDispatchWorker(BgSessionLocal, settings) if settings.expo_push_enabled else None
    file_transfer_cleanup = FileTransferCleanupWorker(
        BgSessionLocal,
        interval_seconds=min(float(settings.file_transfer_cleanup_interval_seconds), 30.0),
        storage_dir=settings.file_transfer_dir,
        legacy_body_ttl_seconds=settings.legacy_file_job_body_ttl_seconds,
    )
    token_usage_recorder = TokenUsageRecorder(
        BgSessionLocal,
        engine=engine,
    )
    remote_assist_hub = remote_assist.RemoteAssistHub()
    mcp_transport = None

    class _BgStateProxy:
        def __getattr__(self, name: str):
            if name == "SessionLocal":
                cur = getattr(app.state, "SessionLocal")
                return app.state.BgSessionLocal if cur is SessionLocal else cur
            return getattr(app.state, name)

        def __setattr__(self, name: str, value) -> None:
            setattr(app.state, name, value)

    class _BgAppProxy:
        def __init__(self) -> None:
            self.state = _BgStateProxy()

        def __getattr__(self, name: str):
            return getattr(app, name)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        from app.assistant_execution import loop as assistant_loop
        from app.assistant_api_execution import loop as assistant_api_loop
        bg_app = _BgAppProxy()
        dispatch_stop = asyncio.Event()
        assistant_task = asyncio.create_task(assistant_loop(bg_app, dispatch_stop))
        assistant_api_task = asyncio.create_task(assistant_api_loop(bg_app, dispatch_stop))
        dispatch_task = asyncio.create_task(work_dispatch_loop(bg_app, dispatch_stop)) if settings.orchestration_v1_scheduler_enabled else None
        if push_dispatcher is not None:
            push_dispatcher.start()
        token_usage_recorder.start()
        file_transfer_cleanup.start()
        try:
            async with AsyncExitStack() as stack:
                if mcp_transport is not None:
                    await stack.enter_async_context(mcp_transport.run())
                yield
        finally:
            dispatch_stop.set()
            await assistant_task
            await assistant_api_task
            if dispatch_task is not None:
                await dispatch_task
            file_transfer_cleanup.stop()
            token_usage_recorder.stop(flush=True)
            remote_assist_hub.shutdown()
            if push_dispatcher is not None:
                push_dispatcher.stop()
            if bg_engine is not None:
                bg_engine.dispose()

    is_production = settings.environment.strip().lower() == "production"
    app = FastAPI(
        title=settings.app_name,
        lifespan=lifespan,
        docs_url=None if is_production else "/docs",
        redoc_url=None if is_production else "/redoc",
        openapi_url=None if is_production else "/openapi.json",
    )
    app.state.settings = settings
    app.state.bootstrap_token = settings.bootstrap_token or generate_token("boot")
    if settings.bootstrap_token is None:
        logger.warning("AgentHub bootstrap token generated for this process: %s", app.state.bootstrap_token)
    app.state.db_engine = engine
    app.state.bg_db_engine = bg_engine
    app.state.SessionLocal = SessionLocal
    app.state.BgSessionLocal = BgSessionLocal
    app.state.push_dispatcher = push_dispatcher
    app.state.file_transfer_cleanup = file_transfer_cleanup
    app.state.token_usage_recorder = token_usage_recorder
    app.state.remote_assist_hub = remote_assist_hub
    ensure_sqlalchemy_commit_wakeup_listener()
    app.state.space_changelog_hub = get_space_changelog_hub()
    if settings.external_mcp_enabled:
        from app.external.transport import build_mcp_transport

        mcp_transport = build_mcp_transport(app)
        app.router.add_route("/mcp", mcp_transport, methods=["GET", "POST", "DELETE"])

    class _SseSafeRateLimitMiddleware(RateLimitMiddleware):
        async def __call__(self, scope, receive, send) -> None:
            if scope.get("type") == "http" and scope.get("path") == "/api/sync/stream":
                await self.app(scope, receive, send)
                return
            await super().__call__(scope, receive, send)

    class _SseSafeGZipMiddleware(GZipMiddleware):
        async def __call__(self, scope, receive, send) -> None:
            if scope.get("type") == "http" and scope.get("path") == "/api/sync/stream":
                await self.app(scope, receive, send)
                return
            await super().__call__(scope, receive, send)

    app.add_middleware(_SseSafeRateLimitMiddleware, settings=settings)
    app.add_middleware(_SseSafeGZipMiddleware, minimum_size=1024)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "X-CSRF-Token",
            "X-AgentHub-Space",
            "X-AgentHub-Runtime-Lease",
            "MCP-Protocol-Version",
        ],
        expose_headers=list(AUTH_PROVENANCE_HEADERS),
    )

    from starlette.middleware.base import BaseHTTPMiddleware

    async def enforce_runtime_fabric_boundary(request: Request, call_next):
        path = request.url.path
        is_orchestration_v1 = path.startswith("/api/orchestration/v1/")
        if is_orchestration_v1:
            if not settings.orchestration_v1_api_enabled:
                return JSONResponse(
                    status_code=404,
                    content={
                        "detail": {
                            "message": "Orchestration V1 is disabled",
                            "code": "ORCHESTRATION_DISABLED",
                        }
                    },
                )
            is_explanation = path.endswith("/assignment-explanations")
            if (
                request.method not in {"GET", "HEAD", "OPTIONS"}
                and not is_explanation
                and not settings.orchestration_v1_writes_enabled
            ):
                return JSONResponse(
                    status_code=404,
                    content={
                        "detail": {
                            "message": "Orchestration V1 writes are disabled",
                            "code": "ORCHESTRATION_WRITES_DISABLED",
                        }
                    },
                )
        is_mutation_recovery = re.fullmatch(r"/api/work-graph/v2/mutations/[^/]+/(status|abandon)", path) is not None
        is_work_graph_v2 = not is_mutation_recovery and path.startswith(
            (
                "/api/work-graph/v2/",
                "/api/internal/work-graph/v2/",
                "/api/worker/work-graph/v2/",
            )
        )
        if is_work_graph_v2:
            if not settings.work_graph_v2_api_enabled:
                return JSONResponse(
                    status_code=404,
                    content={
                        "detail": {
                            "message": "Work Graph V2 is disabled",
                            "code": "WORK_GRAPH_DISABLED",
                        }
                    },
                )
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                content_encoding = request.headers.get("content-encoding", "").strip().lower()
                if content_encoding not in {"", "identity"}:
                    return JSONResponse(
                        status_code=415,
                        content={
                            "detail": {
                                "message": "Work Graph V2 does not accept compressed request bodies",
                                "code": "WORK_GRAPH_CONTENT_ENCODING_UNSUPPORTED",
                            }
                        },
                    )
                max_work_graph_body = settings.work_graph_v2_max_handoff_bytes + 64 * 1024
                content_length = request.headers.get("content-length")
                if (
                    content_length and content_length.isdigit()
                    and int(content_length) > max_work_graph_body
                ):
                    return JSONResponse(
                        status_code=413,
                        content={
                            "detail": {
                                "message": "Work Graph V2 request body exceeds the configured bound",
                                "code": "WORK_GRAPH_REQUEST_TOO_LARGE",
                            }
                        },
                    )
                chunks: list[bytes] = []
                body_bytes = 0
                async for chunk in request.stream():
                    body_bytes += len(chunk)
                    if body_bytes > max_work_graph_body:
                        return JSONResponse(
                            status_code=413,
                            content={
                                "detail": {
                                    "message": "Work Graph V2 request body exceeds the configured bound",
                                    "code": "WORK_GRAPH_REQUEST_TOO_LARGE",
                                }
                            },
                        )
                    chunks.append(chunk)
                request._body = b"".join(chunks)
        if path.startswith(("/api/internal/runtime/v1/", "/api/worker/runtime/v1/")):
            if not settings.runtime_fabric_enabled:
                return JSONResponse(
                    status_code=404,
                    content={
                        "detail": {
                            "message": "Runtime Fabric is disabled",
                            "code": "RUNTIME_FABRIC_DISABLED",
                        }
                    },
                )
            content_encoding = request.headers.get("content-encoding", "").strip().lower()
            if content_encoding not in {"", "identity"}:
                return JSONResponse(
                    status_code=415,
                    content={
                        "detail": {
                            "message": "Runtime Fabric does not accept compressed request bodies",
                            "code": "RUNTIME_CONTENT_ENCODING_UNSUPPORTED",
                        }
                    },
                )
            content_length = request.headers.get("content-length")
            if content_length and content_length.isdigit() and int(content_length) > settings.runtime_fabric_max_batch_bytes:
                return JSONResponse(
                    status_code=413,
                    content={
                        "detail": {
                            "message": "Runtime Fabric request body exceeds the configured bound",
                            "code": "RUNTIME_BATCH_TOO_LARGE",
                        }
                    },
                )
            chunks: list[bytes] = []
            body_bytes = 0
            async for chunk in request.stream():
                body_bytes += len(chunk)
                if body_bytes > settings.runtime_fabric_max_batch_bytes:
                    return JSONResponse(
                        status_code=413,
                        content={
                            "detail": {
                                "message": "Runtime Fabric request body exceeds the configured bound",
                                "code": "RUNTIME_BATCH_TOO_LARGE",
                            }
                        },
                    )
                chunks.append(chunk)
            # Starlette's downstream request consumes the same receive channel.
            # Cache only the already-bounded bytes so validation can read it once.
            request._body = b"".join(chunks)
        response = await call_next(request)
        staged_pat = getattr(request.state, "_authorized_pat_usage", None)
        if staged_pat is not None and response.status_code < 400:
            from app.core.token_usage import record_request_token_usage

            pat_id, seen_at = staged_pat
            record_request_token_usage(request, pat_id, seen_at)
        if path == "/api/sync" or path.startswith((
            "/api/auth/",
            "/api/tokens",
            "/api/invites",
            "/api/voice/stream-auth",
            "/api/remote-assist/",
            "/api/worker/remote-assist",
            "/api/open-agents/",
            "/api/sync/",
        )):
            response.headers["Cache-Control"] = "no-store"
        return response

    _provenance_lower = frozenset(h.lower().encode("latin-1") for h in AUTH_PROVENANCE_HEADERS)

    class _BoundaryWithUnbufferedSseMiddleware:
        def __init__(self, app) -> None:
            self.app = app
            self.base_http = BaseHTTPMiddleware(app, dispatch=enforce_runtime_fabric_boundary)

        async def __call__(self, scope, receive, send) -> None:
            if scope.get("type") != "http":
                await self.base_http(scope, receive, send)
                return

            state = scope.setdefault("state", {})
            path = scope.get("path") or ""
            is_api_http = path == "/api" or path.startswith("/api/")

            def _inject_provenance(raw_headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
                if not is_api_http:
                    return raw_headers
                cleaned = [(k, v) for (k, v) in raw_headers if k.lower() not in _provenance_lower]
                cleaned.extend(compute_auth_provenance_raw_headers(scope))
                return cleaned

            if path == "/api/sync/stream":
                async def _send_with_no_store(message):
                    if message.get("type") == "http.response.start":
                        status = int(message.get("status", 200))
                        staged_pat = state.get("_authorized_pat_usage")
                        if staged_pat is not None and status < 400:
                            from app.core.token_usage import record_request_token_usage

                            req_view = Request(scope)
                            pat_id, seen_at = staged_pat
                            record_request_token_usage(req_view, pat_id, seen_at)
                        raw_headers = list(message.get("headers") or [])
                        strip_headers = (
                            {b"cache-control", b"content-length"}
                            if status == 200
                            else {b"cache-control"}
                        )
                        raw_headers = [
                            (k, v) for (k, v) in raw_headers if k.lower() not in strip_headers
                        ]
                        raw_headers.append((b"cache-control", b"no-store"))
                        raw_headers = _inject_provenance(raw_headers)
                        message = {**message, "headers": raw_headers}
                    await send(message)

                await self.app(scope, receive, _send_with_no_store)
                return

            async def _send_with_provenance(message):
                if is_api_http and message.get("type") == "http.response.start":
                    raw_headers = _inject_provenance(list(message.get("headers") or []))
                    message = {**message, "headers": raw_headers}
                await send(message)

            await self.base_http(scope, receive, _send_with_provenance)

    app.add_middleware(_BoundaryWithUnbufferedSseMiddleware)

    app.include_router(auth.router)
    app.include_router(remote_assist.router)
    app.include_router(external_router)
    app.include_router(privacy_controls.router)
    app.include_router(privacy_deletion_router)
    app.include_router(spaces.router)
    app.include_router(resource_access.router)
    app.include_router(workers.router)
    app.include_router(sessions.router)
    app.include_router(tasks.router)
    app.include_router(work_graph.router)
    app.include_router(work_preparation.router)
    app.include_router(work_graph.worker_router)
    app.include_router(orchestration.router)
    app.include_router(workspace_graph.router)
    app.include_router(workspace_graph.worker_router)
    app.include_router(timeline.router)
    app.include_router(jobs.router)
    app.include_router(workspace_files.router)
    app.include_router(events.router)
    app.include_router(memory.router)
    app.include_router(notifications.router)
    app.include_router(push_devices.router)
    app.include_router(schedules.router)
    app.include_router(secrets.router)
    app.include_router(settings_router.router)
    app.include_router(permissions.router)
    app.include_router(providers.router)
    app.include_router(open_agents.router)
    app.include_router(sync.router)
    app.include_router(voice.router)
    app.include_router(voice_actions.router)
    app.include_router(assistant.router)
    app.include_router(job_receipts_router)
    app.include_router(companions_router)
    app.include_router(session_handoff_router)
    app.include_router(shared_skills_router)
    app.include_router(organization_router)
    app.include_router(organization_runtime_router)
    app.include_router(organization_sessions_router)
    app.include_router(remote_projects_router)
    app.include_router(internal.router)
    app.include_router(worker_relay.router)

    @app.exception_handler(IntegrityError)
    async def handle_mutation_race(request: Request, exc: IntegrityError):
        diagnostic = getattr(exc.orig, "diag", None)
        duplicate_mutation = (
            getattr(diagnostic, "constraint_name", None) == "uq_work_mutation_receipts_space_mutation"
            or str(exc.orig) == "UNIQUE constraint failed: work_mutation_receipts.space_id, work_mutation_receipts.mutation_id"
        )
        if not duplicate_mutation:
            raise exc
        return JSONResponse(status_code=409, headers={"Cache-Control": "no-store"}, content={
            "detail": {"code": "WORK_MUTATION_ID_REUSED", "message": "This request was already resolved; refresh its status"}})

    @app.exception_handler(OperationalError)
    async def handle_operational_error(request: Request, exc: OperationalError):
        status_code, detail = _database_error_payload(exc)
        if status_code >= 500:
            logger.warning("Database operation failed during %s %s: %s", request.method, request.url.path, exc)
        return JSONResponse(status_code=status_code, content={"detail": detail})

    @app.exception_handler(RequestValidationError)
    async def handle_request_validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith("/api/orchestration/v1/"):
            return JSONResponse(
                status_code=422,
                content={
                    "detail": {
                        "message": "Orchestration request is invalid",
                        "code": "ORCHESTRATION_REQUEST_INVALID",
                    }
                },
            )
        if request.url.path.startswith(("/api/internal/runtime/v1/", "/api/worker/runtime/v1/")):
            timezone_required = any(
                "RUNTIME_TIMESTAMP_TIMEZONE_REQUIRED" in str(error.get("msg", ""))
                for error in exc.errors()
            )
            lease_required = any(
                tuple(error.get("loc", ())) == ("header", "X-AgentHub-Runtime-Lease")
                or tuple(error.get("loc", ())) == ("header", "x-agenthub-runtime-lease")
                for error in exc.errors()
            )
            code = (
                "RUNTIME_TIMESTAMP_TIMEZONE_REQUIRED"
                if timezone_required
                else "RUNTIME_LEASE_REQUIRED"
                if lease_required
                else "RUNTIME_REQUEST_INVALID"
            )
            message = (
                "Runtime provenance timestamps require Z or an explicit offset"
                if timezone_required
                else "Runtime writer lease header is required"
                if lease_required
                else "Runtime Fabric request validation failed"
            )
            return JSONResponse(status_code=422, content={"detail": {"message": message, "code": code}})
        from fastapi.exception_handlers import request_validation_exception_handler

        return await request_validation_exception_handler(request, exc)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app
