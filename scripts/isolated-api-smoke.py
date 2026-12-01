"""Host-local HTTP smoke for a disposable current/old database copy.

Requires a systemd PrivateNetwork unit with all capabilities dropped and both
production paths inaccessible. Responses and credentials never leave the unit;
the JSON report contains status codes, counts and durations only.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import socket
import sqlite3
import sys
import threading
import time


def isolation_check():
    if sys.platform != "linux":
        raise RuntimeError("Linux systemd isolation is required")
    # With all capabilities dropped, Linux may deny dereferencing PID 1's
    # namespace. The privileged launcher records its inode before isolation.
    recorded_host = os.environ.get("AGENTHUB_REHEARSAL_HOST_NETNS")
    if recorded_host is not None:
        if not recorded_host.isdecimal() or int(recorded_host) <= 0:
            raise RuntimeError("Invalid host network namespace identity")
        host_network = int(recorded_host)
    else:
        host_network = os.stat("/proc/1/ns/net").st_ino
    if os.stat("/proc/self/ns/net").st_ino == host_network:
        raise RuntimeError("PrivateNetwork is not active")
    status = Path("/proc/self/status").read_text()
    cap = next(line.split(":", 1)[1].strip() for line in status.splitlines() if line.startswith("CapEff:"))
    if int(cap, 16):
        raise RuntimeError("CapabilityBoundingSet must be empty")
    for protected in ("/var/lib/agenthub", "/opt/agenthub"):
        try:
            descriptor = os.open(protected, os.O_RDONLY | os.O_DIRECTORY)
        except (PermissionError, FileNotFoundError):
            continue
        else:
            os.close(descriptor)
            raise RuntimeError("Production paths must be inaccessible")
    return {"private_network": True, "capabilities_empty": True, "production_paths_inaccessible": True}


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--source-database", type=Path, required=True)
    parser.add_argument("--source-sha256", required=True)
    parser.add_argument("--output-parent", type=Path, required=True)
    parser.add_argument("--kind", choices=("current", "rollback"), required=True)
    args = parser.parse_args()
    isolation = isolation_check()
    import resource  # Linux-only measurements, after the platform/isolation guard.
    checkout = args.checkout.resolve(strict=True)
    source = args.source_database.resolve(strict=True)
    if any(Path(str(source) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise RuntimeError("Use a closed standalone rehearsal database")
    if digest(source) != args.source_sha256:
        raise RuntimeError("Source hash mismatch")
    if shutil.disk_usage(args.output_parent.resolve(strict=True)).free < source.stat().st_size * 2 + 512 * 1024 * 1024:
        raise RuntimeError("Insufficient space for smoke copy, WAL and safety margin")
    output = args.output_parent.resolve(strict=True) / "run"
    output.mkdir(mode=0o700)  # Refuse existing directory; never resume a smoke DB.
    database = output / "smoke.db"
    before = time.monotonic()
    source_connection = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
    target_connection = sqlite3.connect(database)
    try:
        source_connection.backup(target_connection)
    finally:
        target_connection.close()
        source_connection.close()
    database.chmod(0o600)
    report = {"status": "in_progress", "kind": args.kind, "isolation": isolation,
              "source_database_sha256": args.source_sha256,
              "restore_seconds": round(time.monotonic() - before, 3),
              "runtime": {"python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version}, "checks": []}
    logging.basicConfig(filename=output / "smoke-private.log", level=logging.WARNING, force=True)
    for name in list(os.environ):
        if name.startswith("AGENTHUB_") or name in {"OPENAI_API_KEY", "ANTHROPIC_API_KEY"}:
            os.environ.pop(name)
    # Match the release's source-local import paths without editable installs
    # whose .pth files could still point into the inaccessible live checkout.
    sys.path[:0] = [str(checkout / "apps/api"), str(checkout / "packages/protocol"),
                   str(checkout / "workers/shared")]
    import httpx
    import uvicorn
    from sqlalchemy import func, select
    from app.core.config import Settings
    from app.core.security import hash_password
    from app.factory import create_app
    from app.models import AgentSession, AgentTimeline, FileTransfer, SpaceMembership, User, utcnow
    server = thread = app = listener = None
    try:
        settings = Settings(_env_file=None, database_url="sqlite+pysqlite:///" + database.as_posix(),
            bootstrap_token=secrets.token_urlsafe(32), worker_registration_token=secrets.token_urlsafe(32),
            cookie_secure=False, rate_limit_enabled=False, environment="isolated-rehearsal",
            file_transfer_dir=str(output / "transfers"), notification_webhook_url="", expo_push_enabled=False,
            openai_api_key="", secret_encryption_key="", work_graph_v2_api_enabled=args.kind == "current",
            work_graph_v2_canonical_writes_enabled=False, orchestration_v1_api_enabled=args.kind == "current",
            orchestration_v1_writes_enabled=False, orchestration_v1_scheduler_enabled=False,
            runtime_fabric_enabled=args.kind == "current", external_mcp_enabled=False)
        started = time.monotonic()
        app = create_app(settings)
        # Reset only the disposable copy's owner password to a random value. The
        # real password is never needed, read, copied into a report or changed.
        password = secrets.token_urlsafe(40)
        with app.state.SessionLocal() as db:
            owners = db.execute(select(User, SpaceMembership).join(SpaceMembership, SpaceMembership.user_id == User.id)
                .where(User.is_active.is_(True), SpaceMembership.role.in_(("owner", "admin")))).all()
            if len(owners) != 1:
                raise RuntimeError("An explicit owner selection procedure is required for this snapshot")
            user, membership = owners[0]
            email, space_id = user.email, membership.space_id
            user.password_hash = hash_password(password)
            db.commit()
            largest = db.execute(select(AgentTimeline.session_id, func.count()).where(AgentTimeline.space_id == space_id)
                .group_by(AgentTimeline.session_id).order_by(func.count().desc()).limit(1)).first()
            transfer = db.execute(select(FileTransfer.transfer_id, FileTransfer.expires_at, FileTransfer.status)
                .where(FileTransfer.space_id == space_id, FileTransfer.created_by == user.id).limit(1)).first()
            session_count = db.scalar(select(func.count()).select_from(AgentSession).where(
                AgentSession.space_id == space_id, AgentSession.archived_at.is_(None)))
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None, access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 120
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("Isolated API startup failed")
            time.sleep(0.1)
        report["startup_seconds"] = round(time.monotonic() - started, 3)
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=120) as client:
            def request(label, method, path, expected=200, **kwargs):
                begin = time.monotonic()
                response = client.request(method, path, **kwargs)
                item = {"check": label, "status_code": response.status_code, "seconds": round(time.monotonic() - begin, 3)}
                item["peak_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                report["checks"].append(item)
                if response.status_code != expected:
                    raise RuntimeError("Isolated API check failed: " + label)
                if args.kind == "current" and item["seconds"] > 15:
                    raise RuntimeError("Isolated API latency budget exceeded: " + label)
                return response
            request("health", "GET", "/healthz")
            auth = request("login", "POST", "/api/auth/login", json={"email": email, "password": password}).json()
            headers = {"X-CSRF-Token": auth["csrf_token"], "X-AgentHub-Space": space_id}
            request("authenticated_owner", "GET", "/api/auth/me", headers=headers)
            for label, path in (("workers", "/api/workers"), ("sessions", "/api/sessions"), ("tasks", "/api/tasks")):
                body = request(label, "GET", path, headers=headers).json()
                report["checks"][-1]["item_count"] = len(body["items"])
                if label == "sessions" and len(body["items"]) != session_count:
                    raise RuntimeError("Personal session visibility did not survive migration")
            if largest:
                body = request("largest_session_timeline", "GET", f"/api/sessions/{largest[0]}/timeline?limit=100", headers=headers).json()
                report["checks"][-1]["item_count"] = len(body["items"])
                report["checks"][-1]["total_timeline_rows"] = largest[1]
            if transfer:
                expected = 410 if transfer[1] <= utcnow() or transfer[2] == "expired" else 403 if args.kind == "current" else 200
                request("legacy_file_transfer_metadata", "GET", f"/api/workspaces/files/transfers/{transfer[0]}", expected, headers=headers)
                report["checks"][-1]["legacy_delegation_policy"] = "expired_or_requires_new_authorization" if args.kind == "current" else "old_behavior"
            if args.kind == "current":
                request("work_projects", "GET", "/api/work-graph/v2/projects", headers=headers)
                # Match actual page startup and background polling. Historical
                # event/job permission scans were invisible to the old smoke.
                for label, path in (
                    ("events", "/api/events"), ("jobs", "/api/jobs"),
                    ("schedules", "/api/schedules"), ("providers", "/api/providers"),
                    ("permissions", "/api/permissions"), ("notifications", "/api/notifications"),
                    ("inbox_sync", "/api/sync/inbox"), ("permission_sync", "/api/sync/permissions"),
                    ("status_sync", "/api/sync/status"), ("settings", "/api/settings"),
                    ("event_slo", "/api/events/slo-source?days=7&limit=5000"),
                ):
                    body = request(label, "GET", path, headers=headers).json()
                    if "items" in body:
                        report["checks"][-1]["item_count"] = len(body["items"])
                if largest:
                    request("largest_session_sync", "GET", f"/api/sync/session/{largest[0]}?limit=100", headers=headers)
                for poll in range(3):
                    request(f"events_poll_{poll}", "GET", "/api/events", headers=headers)
                    request(f"status_poll_{poll}", "GET", "/api/sync/status", headers=headers)
                # Browser startup requests these together. The shared httpx
                # client keeps the isolated test login; no browser state is read.
                startup_paths = ["/api/sessions", "/api/workers", "/api/jobs", "/api/schedules",
                                 "/api/providers", "/api/permissions", "/api/notifications", "/api/events"]
                with ThreadPoolExecutor(max_workers=len(startup_paths)) as pool:
                    futures = [pool.submit(request, f"concurrent_startup_{number}", "GET", path, headers=headers)
                               for number, path in enumerate(startup_paths)]
                    for future in futures:
                        future.result()
                report["peak_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                if report["peak_rss_kib"] > 512 * 1024:
                    raise RuntimeError("Isolated API process memory budget exceeded")
        report["status"] = "isolated_http_smoke_passed"
    except BaseException as exc:
        report["status"] = "failed"
        report["failure_type"] = type(exc).__name__
        logging.exception("Host-local isolated smoke failed")
        raise
    finally:
        if server is not None:
            server.should_exit = True
        if thread is not None:
            thread.join(timeout=30)
        if listener is not None:
            listener.close()
        if app is not None:
            app.state.db_engine.dispose()
        report["server_stopped"] = thread is None or not thread.is_alive()
        if not report["server_stopped"]:
            report["status"] = "server_shutdown_incomplete"
        else:
            connection = sqlite3.connect(database)
            try:
                if connection.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                    raise RuntimeError("Could not seal completed smoke database")
            finally:
                connection.close()
            report["smoke_database_sha256"] = digest(database)
        if digest(source) != args.source_sha256:
            report["status"] = "source_changed"
        (output / "result.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report, indent=2))
    if report["status"] != "isolated_http_smoke_passed":
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # Full diagnostics stay in the protected host-local file. In particular,
        # never forward SQL exception parameters or response bodies to a caller.
        print(json.dumps({"status": "failed", "failure_type": type(error).__name__}))
        raise SystemExit(1) from None
