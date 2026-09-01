from __future__ import annotations

from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import OperationalError

from app.core.config import Settings
from app.core.database import create_db_engine, create_session_local, init_database
from app.core.file_transfer_cleanup import FileTransferCleanupWorker
from app.core.rate_limit import RateLimitMiddleware
from app.core.push_dispatcher import PushDispatchWorker
from app.core.security import generate_token
from app.routers import (
    auth,
    events,
    internal,
    jobs,
    memory,
    notifications,
    orchestration,
    permissions,
    providers,
    push_devices,
    schedules,
    secrets,
    sessions,
    settings as settings_router,
    sync,
    tasks,
    timeline,
    voice,
    work_graph,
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
    push_dispatcher = PushDispatchWorker(SessionLocal, settings) if settings.expo_push_enabled else None
    file_transfer_cleanup = FileTransferCleanupWorker(
        SessionLocal,
        interval_seconds=settings.file_transfer_cleanup_interval_seconds,
        storage_dir=settings.file_transfer_dir,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if push_dispatcher is not None:
            push_dispatcher.start()
        file_transfer_cleanup.start()
        try:
            yield
        finally:
            file_transfer_cleanup.stop()
            if push_dispatcher is not None:
                push_dispatcher.stop()

    app = FastAPI(title=settings.app_name, lifespan=lifespan)
    app.state.settings = settings
    app.state.bootstrap_token = settings.bootstrap_token or generate_token("boot")
    if settings.bootstrap_token is None:
        logger.warning("AgentHub bootstrap token generated for this process: %s", app.state.bootstrap_token)
    app.state.db_engine = engine
    app.state.SessionLocal = SessionLocal
    app.state.push_dispatcher = push_dispatcher
    app.state.file_transfer_cleanup = file_transfer_cleanup

    app.add_middleware(RateLimitMiddleware, settings=settings)
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "X-CSRF-Token",
            "X-AgentHub-Runtime-Lease",
        ],
    )

    @app.middleware("http")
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
        is_work_graph_v2 = path.startswith(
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
        return await call_next(request)

    app.include_router(auth.router)
    app.include_router(workers.router)
    app.include_router(sessions.router)
    app.include_router(tasks.router)
    app.include_router(work_graph.router)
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
    app.include_router(sync.router)
    app.include_router(voice.router)
    app.include_router(internal.router)
    app.include_router(worker_relay.router)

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
