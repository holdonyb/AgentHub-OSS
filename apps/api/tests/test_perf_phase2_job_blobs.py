"""Phase 2 Contract C3 (job_blobs cold/hot split, drain fence, reverse inlining) and Contract C1.1 (changelog pruning & watermarks) dual-dialect test suite."""

from __future__ import annotations

from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from typing import Any

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import sessionmaker

from app.assistant_execution_models import AssistantExecution
from app.assistant_models import AssistantThread, AssistantTurn
from app.core.config import get_settings
from app.core.database import reset_database
from app.core.file_job_retention import prune_expired_file_job_bodies
from app.core.job_blobs import (
    COLD_MASK_ERROR,
    COLD_MASK_PAYLOAD,
    COLD_MASK_RESULT,
    PG_CHANGELOG_ADVISORY_LOCK,
    PG_COLD_SPLIT_ADVISORY_LOCK,
    UNSET,
    backfill_cold_job_blobs,
    build_hot_job_error_text,
    build_hot_job_payload_json,
    convert_changelog_row_to_watermarks,
    disable_and_drain_cold_job_split,
    erase_derived_inference_jobs_bodies,
    erase_direct_session_jobs_bodies,
    get_cold_job_split_mode,
    inline_all_cold_job_blobs,
    prune_expired_space_changelog,
    resolve_job_body,
    set_cold_job_split_mode,
    set_job_bodies,
    sha256_utf8_hex,
    snapshot_all_jobs_logical_digests,
    tagged_nullable_sha256,
    update_job_bodies,
)
from app.core.job_recovery import recover_stale_running_jobs
from app.core.json import dumps_json, loads_json
from app.core.snapshot_job_retry import schedule_snapshot_job_retry
from app.factory import create_app
from app.job_receipts import receipt as build_job_receipt
from app.models import (
    AgentSession,
    Job,
    JobBlob,
    SessionPrivacyTombstone,
    Space,
    SpaceAclState,
    SpaceChangelog,
    SpacePrunedScopeWatermark,
    User,
    Worker,
    new_id,
    utcnow,
)
from app.privacy_deletion import delete_session_content
from app.services import job_out, job_summary_out
from conftest import auth_headers, bootstrap_owner, create_worker


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _temp_base_dir() -> Path:
    env_tmp = os.environ.get("TEMP") or os.environ.get("TMP")
    if env_tmp:
        preferred = Path(env_tmp)
    elif os.name == "nt" and Path("E:/").exists():
        preferred = Path(r"E:\TEMP")
    else:
        preferred = Path(tempfile.gettempdir())
    preferred.mkdir(parents=True, exist_ok=True)
    return preferred


def _version_sort_key(bin_dir: Path) -> tuple[int, int, str]:
    parent_name = bin_dir.parent.name
    digits = "".join(ch for ch in parent_name if ch.isdigit())
    ver = int(digits) if digits else 0
    return (1 if ver == 15 else 0, ver, str(bin_dir))


def _discover_pg_binaries() -> tuple[Path, Path] | None:
    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() == 0:
        # PostgreSQL `initdb`/`pg_ctl` cannot execute as UID 0; allow clean skip unless env URL is set.
        return None

    exe_suffix = ".exe" if os.name == "nt" else ""
    candidate_dirs: list[Path] = []

    for env_key in ("PG_BIN", "PGBIN"):
        raw_dir = os.environ.get(env_key)
        if raw_dir:
            candidate_dirs.append(Path(raw_dir))

    which_pg_ctl = shutil.which("pg_ctl")
    which_initdb = shutil.which("initdb")
    if which_pg_ctl:
        ctl_path = Path(which_pg_ctl)
        sibling_initdb = ctl_path.parent / f"initdb{exe_suffix}"
        if sibling_initdb.exists():
            return sibling_initdb, ctl_path
        if which_initdb and Path(which_initdb).exists():
            return Path(which_initdb), ctl_path

    if os.name == "nt":
        win_root = Path(r"C:\Program Files\PostgreSQL")
        if win_root.exists():
            candidate_dirs.extend(sorted(win_root.glob("*/bin"), key=_version_sort_key, reverse=True))

    for posix_root_str, pattern in (
        ("/usr/lib/postgresql", "*/bin"),
        ("/usr", "pgsql-*/bin"),
        ("/opt/homebrew/opt", "postgresql*/bin"),
        ("/usr/local/opt", "postgresql*/bin"),
    ):
        posix_root = Path(posix_root_str)
        if posix_root.exists():
            candidate_dirs.extend(sorted(posix_root.glob(pattern), key=_version_sort_key, reverse=True))

    for bin_dir in candidate_dirs:
        initdb_exe = bin_dir / f"initdb{exe_suffix}"
        pg_ctl_exe = bin_dir / f"pg_ctl{exe_suffix}"
        if initdb_exe.exists() and pg_ctl_exe.exists():
            return initdb_exe, pg_ctl_exe
    return None


class _LazyPgProvider:
    """Lazily resolves an external PG test URL or starts a disposable local PG cluster on demand."""

    def __init__(self) -> None:
        self._resolved = False
        self._admin_url: str | None = None
        self._cleanup_dir: Path | None = None
        self._data_dir: Path | None = None
        self._pg_ctl_exe: Path | None = None

    def get_admin_url_or_skip(self) -> str:
        if not self._resolved:
            self._resolved = True
            self._start()
        if not self._admin_url:
            pytest.skip(
                "PostgreSQL test URL/binaries unavailable (set AGENTHUB_TEST_POSTGRES_URL / "
                "AGENTHUB_POSTGRES_TEST_URL or install initdb/pg_ctl)"
            )
        return self._admin_url

    def _start(self) -> None:
        raw_env_url = (
            os.environ.get("AGENTHUB_TEST_POSTGRES_URL")
            or os.environ.get("AGENTHUB_POSTGRES_TEST_URL")
            or ""
        ).strip()
        if raw_env_url:
            parsed = make_url(raw_env_url)
            driver = (
                "postgresql+psycopg"
                if parsed.drivername in {"postgres", "postgresql"}
                else parsed.drivername
            )
            admin_db = parsed.database or "postgres"
            self._admin_url = parsed.set(drivername=driver, database=admin_db).render_as_string(
                hide_password=False
            )
            return

        discovered = _discover_pg_binaries()
        if discovered is None:
            self._admin_url = None
            return

        initdb_exe, pg_ctl_exe = discovered
        port = _find_free_port()
        cluster_dir = Path(tempfile.mkdtemp(prefix="ah_p2_blobs_pg_", dir=str(_temp_base_dir())))
        data_dir = cluster_dir / "data"
        log_file = cluster_dir / "pg.log"
        sock_args = ""
        if os.name != "nt":
            sock_dir = cluster_dir / "sock"
            sock_dir.mkdir(parents=True, exist_ok=True)
            sock_args = f" -k {sock_dir}"
        try:
            subprocess.run(
                [
                    str(initdb_exe),
                    "-D",
                    str(data_dir),
                    "-U",
                    "postgres",
                    "-A",
                    "trust",
                    "-E",
                    "UTF8",
                    "--no-locale",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            subprocess.run(
                [
                    str(pg_ctl_exe),
                    "-D",
                    str(data_dir),
                    "-l",
                    str(log_file),
                    "-o",
                    f"-p {port} -h 127.0.0.1 -N 64{sock_args}",
                    "-w",
                    "start",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            shutil.rmtree(cluster_dir, ignore_errors=True)
            self._admin_url = None
            return

        self._cleanup_dir = cluster_dir
        self._data_dir = data_dir
        self._pg_ctl_exe = pg_ctl_exe
        self._admin_url = f"postgresql+psycopg://postgres@127.0.0.1:{port}/postgres"

    def close(self) -> None:
        if self._data_dir is not None and self._pg_ctl_exe is not None:
            if (self._data_dir / "postmaster.pid").exists():
                subprocess.run(
                    [str(self._pg_ctl_exe), "-D", str(self._data_dir), "-m", "immediate", "-w", "stop"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
        if self._cleanup_dir is not None:
            for _ in range(10):
                shutil.rmtree(self._cleanup_dir, ignore_errors=True)
                if not self._cleanup_dir.exists():
                    break
                time.sleep(0.1)


@pytest.fixture(scope="module")
def pg_cluster_base_url() -> Generator[_LazyPgProvider, None, None]:
    provider = _LazyPgProvider()
    try:
        yield provider
    finally:
        provider.close()


@contextmanager
def _fresh_db_url(
    dialect: str,
    pg_base_url: _LazyPgProvider | str | None,
    tmp_path: Path,
    tag: str,
) -> Generator[str, None, None]:
    if dialect == "sqlite":
        db_file = tmp_path / f"{tag}.db"
        yield f"sqlite+pysqlite:///{db_file.as_posix()}"
        return

    if isinstance(pg_base_url, _LazyPgProvider):
        admin_url_str = pg_base_url.get_admin_url_or_skip()
    elif isinstance(pg_base_url, str) and pg_base_url.strip():
        parsed_in = make_url(pg_base_url)
        admin_url_str = parsed_in.set(database=parsed_in.database or "postgres").render_as_string(
            hide_password=False
        )
    else:
        pytest.skip("PostgreSQL test URL/binaries unavailable")

    admin_url = make_url(admin_url_str)
    db_name = f"ah_p2_{tag}_{new_id('db')[-8:]}".lower()
    target_url_str = admin_url.set(database=db_name).render_as_string(hide_password=False)
    admin_engine = create_engine(admin_url_str, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{db_name}" ENCODING \'UTF8\''))
        try:
            yield target_url_str
        finally:
            with admin_engine.connect() as conn:
                conn.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = :d AND pid <> pg_backend_pid()"
                    ),
                    {"d": db_name},
                )
                conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}"'))
    finally:
        admin_engine.dispose()


@contextmanager
def _app_client(
    db_url: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    split_enabled: bool = True,
    db_split_mode: str = "enabled",
) -> Generator[tuple[TestClient, Engine, sessionmaker], None, None]:
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", db_url)
    monkeypatch.setenv("AGENTHUB_BOOTSTRAP_TOKEN", "bootstrap-test-token")
    monkeypatch.setenv("AGENTHUB_WORKER_REGISTRATION_TOKEN", "worker-register-test-token")
    monkeypatch.setenv("AGENTHUB_COOKIE_SECURE", "false")
    monkeypatch.setenv("AGENTHUB_RATE_LIMIT_ENABLED", "false")
    monkeypatch.setenv("AGENTHUB_TRUSTED_PROXY_IPS", '["testclient"]')
    monkeypatch.setenv("AGENTHUB_FILE_TRANSFER_DIR", str(tmp_path / f"transfers_{new_id('tr')[-6:]}"))
    monkeypatch.setenv("AGENTHUB_JOB_BLOBS_SPLIT_ENABLED", "true" if split_enabled else "false")
    get_settings.cache_clear()

    app = create_app()
    engine: Engine = app.state.db_engine
    reset_database(engine)
    set_cold_job_split_mode(engine, db_split_mode)  # type: ignore[arg-type]
    try:
        with TestClient(app) as test_client:
            yield test_client, engine, app.state.SessionLocal
    finally:
        engine.dispose()
        get_settings.cache_clear()


@contextmanager
def _record_sql(engine: Engine) -> Generator[list[str], None, None]:
    statements: list[str] = []

    def _listener(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _listener)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", _listener)


@pytest.fixture(params=["sqlite", "postgresql"])
def dialect_name(request: pytest.FixtureRequest) -> str:
    return str(request.param)


# ---------------------------------------------------------------------------
# 1. GET /api/jobs 0 job_blobs queries & hot/cold API parity
# ---------------------------------------------------------------------------


def test_list_jobs_executes_zero_job_blobs_queries_and_detail_hydrates(
    dialect_name: str,
    pg_cluster_base_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _fresh_db_url(dialect_name, pg_cluster_base_url, tmp_path, "list_zero") as db_url:
        with _app_client(db_url, monkeypatch, tmp_path, split_enabled=True, db_split_mode="enabled") as (
            client,
            engine,
            session_factory,
        ):
            owner = bootstrap_owner(client)
            headers = auth_headers(owner)
            worker_reg = create_worker(client, worker_id="win-blobs")
            worker_token = worker_reg["worker_token"]
            space_id = owner["space"]["space_id"]
            owner_id = owner["user"]["id"]

            # Seed a session so session_input & file jobs are authorized and listable
            with session_factory() as db:
                sess = AgentSession(
                    space_id=space_id,
                    session_id="sess-hot-list",
                    worker_id="win-blobs",
                    backend="codex",
                    workspace_root="E:/work",
                    project_name="proj",
                    runtime_session_ref="ref-hot-list",
                    title="Hot List Session",
                    display_title="Hot List Session",
                )
                db.add(sess)
                db.commit()

            # Create large file_write job via real API router + 50 cold jobs via Session
            create_resp = client.post(
                "/api/workspaces/files/write",
                headers=headers,
                json={
                    "worker_id": "win-blobs",
                    "workspace_root": "E:/work",
                    "path": "src/huge.txt",
                    "text": "PAYLOAD_BODY_" + ("P" * 6000),
                    "expected_modified_at": "2026-12-07T00:00:00Z",
                },
            )
            assert create_resp.status_code == 200, create_resp.text
            api_job_id = create_resp.json()["job"]["job_id"]

            # Claim and complete via real worker relay endpoint (/api/worker/jobs/claim)
            claim_resp = client.post(
                "/api/worker/jobs/claim",
                headers={"Authorization": f"Bearer {worker_token}"},
                json={"worker_id": "win-blobs"},
            )
            assert claim_resp.status_code == 200, claim_resp.text
            claimed = claim_resp.json()["job"]
            assert claimed["job_id"] == api_job_id
            assert claimed["payload"]["text"] == "PAYLOAD_BODY_" + ("P" * 6000)

            complete_resp = client.post(
                f"/api/worker/jobs/{api_job_id}/complete",
                headers={"Authorization": f"Bearer {worker_token}"},
                json={
                    "worker_id": "win-blobs",
                    "result_text": json.dumps({"path": "src/huge.txt", "content": "RESULT_" + ("R" * 6000)}),
                },
            )
            assert complete_resp.status_code == 200, complete_resp.text

            with session_factory() as db:
                for idx in range(52):
                    j = Job(
                        space_id=space_id,
                        kind="session_input",
                        target_session_id="sess-hot-list",
                        worker_id="win-blobs",
                        backend="codex",
                        workspace_root="E:/work",
                        status="failed" if idx % 2 == 0 else "succeeded",
                        created_by=owner_id,
                    )
                    set_job_bodies(
                        db,
                        j,
                        payload_json=dumps_json(
                            {
                                "prompt": f"Prompt-{idx}",
                                "handoff_context": {"blob": "H" * 6000},
                                "attachments": [
                                    {
                                        "filename": f"att-{idx}.png",
                                        "content_type": "image/png",
                                        "size_bytes": 5120,
                                        "data_base64": "B" * 6000,
                                    }
                                ],
                                "controls": {"extra_workspace_dirs": ["E:/work"]},
                            }
                        ),
                        result_text=("RES_" + ("Y" * 5500)) if idx % 2 == 1 else None,
                        error_text=("ERR_" + ("Z" * 5500)) if idx % 2 == 0 else None,
                    )
                    db.add(j)
                db.commit()

                blob_count = db.scalar(select(JobBlob).limit(1))
                assert blob_count is not None
                sample_receipt_job = db.scalar(
                    select(Job).where(Job.space_id == space_id, Job.kind == "session_input", Job.status == "succeeded")
                )
                assert sample_receipt_job is not None
                rcpt = build_job_receipt(db, sample_receipt_job)
                assert rcpt["stage"] == "result_received"

            # Verify GET /api/jobs executes strictly 0 queries against job_blobs!
            with _record_sql(engine) as list_sql:
                list_resp = client.get("/api/jobs?limit=100", headers=headers)
            assert list_resp.status_code == 200, list_resp.text
            items = list_resp.json()["items"]
            assert len(items) == 53
            job_blobs_sql = [s for s in list_sql if "job_blobs" in s.lower()]
            assert job_blobs_sql == [], f"Expected 0 job_blobs queries on GET /api/jobs, got: {job_blobs_sql}"

            # Check attachment metadata is preserved without data_base64 in list output
            sess_items = [it for it in items if it["kind"] == "session_input"]
            assert sess_items[0]["payload"]["attachments"][0]["filename"].startswith("att-")
            assert "data_base64" not in sess_items[0]["payload"]["attachments"][0]

            # Also verify GET /api/events/slo-source executes 0 queries against job_blobs!
            with _record_sql(engine) as slo_sql:
                slo_resp = client.get("/api/events/slo-source", headers=headers)
            assert slo_resp.status_code == 200, slo_resp.text
            assert [s for s in slo_sql if "job_blobs" in s.lower()] == []

            # Verify GET /api/jobs/{job_id} hydrates full result_text & payload for creator
            detail_resp = client.get(f"/api/jobs/{api_job_id}", headers=headers)
            assert detail_resp.status_code == 200, detail_resp.text
            detail_job = detail_resp.json()["job"]
            assert detail_job["payload"]["text"] == "PAYLOAD_BODY_" + ("P" * 6000)
            assert json.loads(detail_job["result_text"])["content"] == "RESULT_" + ("R" * 6000)


# ---------------------------------------------------------------------------
# 2. All 15/15 Error Preview Sentinel Combinations (3 modes x 5 error shapes)
# ---------------------------------------------------------------------------


def test_all_15_error_preview_sentinel_combinations_match_inline_baseline(
    dialect_name: str,
    pg_cluster_base_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error_shapes: list[tuple[str, str | None]] = [
        ("none", None),
        ("empty", ""),
        ("spaces_4097", " " * 4097),
        ("pure_ansi_5125", "\x1b[31m" * 1025),
        ("multiline_long", "\x1b[33m  First   line \n\t Second line  " + ("W" * 5000)),
    ]
    modes = ["normal_job", "hidden_file_job", "expired_file_job"]

    def _run_suite(split_on: bool, tag: str) -> dict[tuple[str, str], dict[str, Any]]:
        results: dict[tuple[str, str], dict[str, Any]] = {}
        with _fresh_db_url(dialect_name, pg_cluster_base_url, tmp_path, tag) as db_url:
            with _app_client(
                db_url,
                monkeypatch,
                tmp_path,
                split_enabled=split_on,
                db_split_mode="enabled" if split_on else "disabled",
            ) as (client, engine, session_factory):
                owner = bootstrap_owner(client)
                headers = auth_headers(owner)
                create_worker(client, worker_id="win-err")
                space_id = owner["space"]["space_id"]
                owner_id = owner["user"]["id"]
                now = utcnow()
                expired_time = now - timedelta(hours=48)

                created_keys: dict[str, tuple[str, str]] = {}
                with session_factory() as db:
                    for mode in modes:
                        for err_name, err_val in error_shapes:
                            is_file = mode in {"hidden_file_job", "expired_file_job"}
                            is_expired = mode == "expired_file_job"
                            j = Job(
                                space_id=space_id,
                                kind="file_read" if is_file else "provider_check",
                                worker_id="win-err",
                                backend=None if is_file else "codex",
                                workspace_root="E:/work" if is_file else None,
                                status="failed",
                                completed_at=expired_time if is_expired else now,
                                created_by="other-user" if mode == "hidden_file_job" else owner_id,
                            )
                            payload_doc = (
                                dumps_json({"path": "secret.env", "content": "X" * 5000})
                                if is_file
                                else dumps_json(
                                    {
                                        "backend": "codex",
                                        "action": "check",
                                        "attachments": [{"filename": "diag.bin", "data_base64": "B" * 5000}],
                                    }
                                )
                            )
                            set_job_bodies(
                                db,
                                j,
                                payload_json=payload_doc,
                                result_text="R" * 5000,
                                error_text=err_val,
                            )
                            db.add(j)
                            db.flush()
                            if split_on and err_val is not None and len(err_val.encode("utf-8")) > 4096:
                                assert (j.cold_mask & COLD_MASK_ERROR) != 0
                                if err_name in {"spaces_4097", "pure_ansi_5125"}:
                                    assert j.error_text == " "
                            created_keys[j.job_id] = (mode, err_name)
                    db.commit()

                with _record_sql(engine) as sql_log:
                    resp = client.get("/api/jobs?limit=100", headers=headers)
                assert resp.status_code == 200, resp.text
                if split_on:
                    assert [s for s in sql_log if "job_blobs" in s.lower()] == []

                by_id = {item["job_id"]: item for item in resp.json()["items"]}
                assert len(by_id) == 15

                with session_factory() as db:
                    for job_id, key in created_keys.items():
                        row = db.scalar(select(Job).where(Job.job_id == job_id))
                        assert row is not None
                        detail = job_out(row, reader_id=owner_id)
                        summary = by_id[job_id]
                        results[key] = {
                            "list_error_text": summary["error_text"],
                            "list_payload": summary["payload"],
                            "list_result_text": summary["result_text"],
                            "detail_error_text": detail["error_text"],
                            "detail_payload": detail["payload"],
                            "detail_result_text": detail["result_text"],
                        }
        return results

    inline_baseline = _run_suite(False, "err15_inline")
    cold_split_actual = _run_suite(True, "err15_cold")
    assert len(cold_split_actual) == 15
    assert cold_split_actual == inline_baseline


# ---------------------------------------------------------------------------
# 3. logical_revision vs body_version & UNSET vs None
# ---------------------------------------------------------------------------


def test_logical_revision_changelog_semantics_and_unset_vs_none(
    dialect_name: str,
    pg_cluster_base_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _fresh_db_url(dialect_name, pg_cluster_base_url, tmp_path, "logrev") as db_url:
        with _app_client(db_url, monkeypatch, tmp_path, split_enabled=True, db_split_mode="disabled") as (
            _client,
            engine,
            session_factory,
        ):
            # Create job INLINE first with non-compact JSON whitespace on auth-identity keys
            tricky_payload = (
                '{ "target_session_id" : "sess-1" , '
                '"workspace_root" : "E:/work" , '
                '"controls" : { "extra_workspace_dirs" : [ "E:/work/a" , "E:/work/b" ] } , '
                '"work_execution" : { "run_id" : "run-99" , "step_id" : "s1" } , '
                '"handoff_authorization" : { "granted" : true , "level" : 1 } , '
                '"handoff_context" : "' + ("H" * 5500) + '" }'
            )
            fixed_time = datetime(2026, 12, 7, 1, 0, 0)
            with session_factory() as db:
                db.add(Space(space_id="space-logrev", name="LogRev", slug="space-logrev"))
                db.flush()
                j = Job(
                    job_id="job-logrev-1",
                    space_id="space-logrev",
                    kind="session_input",
                    target_session_id="sess-1",
                    worker_id="w-1",
                    workspace_root="E:/work",
                    status="running",
                    created_by="u-1",
                    created_at=fixed_time,
                    updated_at=fixed_time,
                )
                set_job_bodies(db, j, payload_json=tricky_payload, result_text="A" * 5000, error_text=None)
                db.add(j)
                db.commit()
                assert j.cold_mask == 0

            def _job_changelog_count() -> int:
                with session_factory() as s:
                    return int(
                        s.execute(
                            text(
                                "SELECT COUNT(*) FROM space_changelog "
                                "WHERE space_id = 'space-logrev' AND entity_type = 'job' AND entity_id = 'job-logrev-1'"
                            )
                        ).scalar()
                        or 0
                    )

            initial_cl = _job_changelog_count()
            assert initial_cl == 1

            # Enable split and run backfill_cold_job_blobs: MUST emit 0 changelog rows & preserve updated_at!
            set_cold_job_split_mode(engine, "enabled")
            with session_factory() as db:
                moved = backfill_cold_job_blobs(db)
                assert moved == 1

            assert _job_changelog_count() == initial_cl, "Cold backfill must emit 0 changelog rows!"

            with session_factory() as db:
                j = db.scalar(select(Job).where(Job.job_id == "job-logrev-1"))
                assert j is not None
                assert j.cold_mask == (COLD_MASK_PAYLOAD | COLD_MASK_RESULT)
                assert j.result_text is None
                assert j.updated_at.replace(tzinfo=None) == fixed_time
                rev_before = j.logical_revision

                # Business update of already-cold result_text ("A"*5000 -> "B"*5000):
                # hot jobs.result_text remains None and cold_mask remains 3,
                # YET logical_revision MUST increment and emit 1 changelog row!
                changed = update_job_bodies(db, j, result_text="B" * 5000)
                assert changed is True
                assert j.logical_revision == rev_before + 1
                assert j.result_text is None
                db.commit()

            assert _job_changelog_count() == initial_cl + 1, "Updating cold result_text must emit 1 changelog row!"

            # No-op update with identical cold result_text -> 0 changelog rows
            with session_factory() as db:
                j = db.scalar(select(Job).where(Job.job_id == "job-logrev-1"))
                assert j is not None
                assert update_job_bodies(db, j, result_text="B" * 5000) is False
                db.commit()
            assert _job_changelog_count() == initial_cl + 1

            # Partial update (payload_json=UNSET, result_text=UNSET, error_text="E"*5000)
            with session_factory() as db:
                j = db.scalar(select(Job).where(Job.job_id == "job-logrev-1"))
                assert j is not None
                assert update_job_bodies(db, j, payload_json=UNSET, result_text=UNSET, error_text="E" * 5000) is True
                db.commit()
                assert resolve_job_body(db, j) == (tricky_payload, "B" * 5000, "E" * 5000)
                assert j.cold_mask == 7

            # Reverse inline must emit 0 changelog rows!
            cl_before_inline = _job_changelog_count()
            disable_and_drain_cold_job_split(engine)
            with session_factory() as db:
                inlined_cnt = inline_all_cold_job_blobs(db)
                assert inlined_cnt == 1
            assert _job_changelog_count() == cl_before_inline, "Reverse inlining must emit 0 changelog rows!"

            # Re-enable split, set cold bodies, then explicitly pass None to clear cold_mask -> 0 and delete job_blobs
            set_cold_job_split_mode(engine, "enabled")
            with session_factory() as db:
                j = db.scalar(select(Job).where(Job.job_id == "job-logrev-1"))
                assert j is not None
                update_job_bodies(db, j, payload_json="{}", result_text="R" * 5000, error_text="E" * 5000)
                db.commit()
                assert j.cold_mask == (COLD_MASK_RESULT | COLD_MASK_ERROR)
                assert db.get(JobBlob, "job-logrev-1") is not None

                update_job_bodies(db, j, result_text=None, error_text=None)
                db.commit()
                assert j.cold_mask == 0
                assert db.get(JobBlob, "job-logrev-1") is None
                assert resolve_job_body(db, j) == ("{}", None, None)


# ---------------------------------------------------------------------------
# 4. All 48 Combinations of file_job_retention.py (2 x 6 x 4)
# ---------------------------------------------------------------------------


def test_file_job_retention_all_48_combinations_byte_identical_to_inline(
    dialect_name: str,
    pg_cluster_base_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload_cases = [
        ("with_body", dumps_json({"path": "docs/a.md", "text": "\x1b[31m" + ("P" * 5000), "overwrite": True})),
        ("meta_only", dumps_json({"path": "docs/a.md", "max_bytes": 4096})),
    ]
    result_cases: list[tuple[str, str | None]] = [
        ("null", None),
        ("empty", ""),
        ("plain_unstructured", "raw unstructured output " + ("U" * 5000)),
        (
            "dict_with_body_and_ansi_sibling",
            dumps_json({"path": "docs/a.md", "content": "C" * 5000, "ansi_note": "\x1b[32mkeep_raw_ansi"}),
        ),
        (
            "dict_without_body_large",
            dumps_json({"path": "docs/a.md", "entries": [{"name": f"file_{i}.txt"} for i in range(260)]}),
        ),
        ("json_list_unstructured", dumps_json(["list_item_" + ("L" * 5000)])),
    ]
    error_cases: list[tuple[str, str | None]] = [
        ("null", None),
        ("empty", ""),
        ("already_redacted", "Workspace file operation failed"),
        ("raw_long_error", "Permission denied reading secret: " + ("E" * 5000)),
    ]
    assert len(payload_cases) * len(result_cases) * len(error_cases) == 48

    base_created = datetime(2026, 12, 1, 0, 0, 0)
    scrub_now = datetime(2026, 12, 7, 12, 0, 0)

    def _execute_48(split_on: bool, tag: str) -> dict[str, tuple[Any, ...]]:
        out: dict[str, tuple[Any, ...]] = {}
        with _fresh_db_url(dialect_name, pg_cluster_base_url, tmp_path, tag) as db_url:
            with _app_client(
                db_url,
                monkeypatch,
                tmp_path,
                split_enabled=split_on,
                db_split_mode="enabled" if split_on else "disabled",
            ) as (_client, _engine, session_factory):
                with session_factory() as db:
                    db.add(Space(space_id="space-48", name="Ret48", slug="space-48"))
                    db.flush()
                    for p_name, p_val in payload_cases:
                        for r_name, r_val in result_cases:
                            for e_name, e_val in error_cases:
                                key = f"{p_name}__{r_name}__{e_name}"
                                j = Job(
                                    job_id=key,
                                    space_id="space-48",
                                    kind="file_write" if p_name == "with_body" else "file_read",
                                    worker_id="w-48",
                                    workspace_root="E:/work",
                                    status="failed" if e_val else "succeeded",
                                    completed_at=base_created + timedelta(minutes=5),
                                    created_at=base_created,
                                    updated_at=base_created + timedelta(minutes=5),
                                    created_by="u-48",
                                )
                                set_job_bodies(db, j, payload_json=p_val, result_text=r_val, error_text=e_val)
                                db.add(j)
                    db.commit()

                with session_factory() as db:
                    pruned = prune_expired_file_job_bodies(db, ttl_seconds=3600, now=scrub_now, batch_limit=100)
                    db.commit()
                    assert pruned == 48

                    # Second pass must do 0 work
                    assert prune_expired_file_job_bodies(db, ttl_seconds=3600, now=scrub_now, batch_limit=100) == 0

                    blob_remaining = db.scalar(select(JobBlob).limit(1))
                    assert blob_remaining is None

                    rows = db.scalars(select(Job).where(Job.space_id == "space-48").order_by(Job.job_id)).all()
                    assert len(rows) == 48
                    for r in rows:
                        assert r.cold_mask == 0
                        assert r.body_pruned_at is not None
                        out[r.job_id] = (
                            r.payload_json,
                            r.result_text,
                            r.error_text,
                            r.updated_at.replace(tzinfo=None),
                            r.logical_revision,
                            r.body_pruned_at.replace(tzinfo=None),
                        )
                        # Verify no extra sanitize_text was applied to dict_with_body_and_ansi_sibling!
                        if "dict_with_body_and_ansi_sibling" in r.job_id:
                            parsed_res = json.loads(r.result_text or "{}")
                            assert parsed_res["ansi_note"] == "\x1b[32mkeep_raw_ansi"
                            assert parsed_res["body_expired"] is True
                            assert "content" not in parsed_res
        return out

    inline_48 = _execute_48(False, "ret48_inline")
    cold_48 = _execute_48(True, "ret48_cold")
    assert len(cold_48) == 48
    assert cold_48 == inline_48


# ---------------------------------------------------------------------------
# 5. Privacy Deletion, Derived Inference Erase & CAS Interleave Fences
# ---------------------------------------------------------------------------


def test_privacy_deletion_and_concurrent_interleave_zero_resurrection(
    dialect_name: str,
    pg_cluster_base_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _fresh_db_url(dialect_name, pg_cluster_base_url, tmp_path, "privacy") as db_url:
        with _app_client(db_url, monkeypatch, tmp_path, split_enabled=True, db_split_mode="enabled") as (
            _client,
            _engine,
            session_factory,
        ):
            now = utcnow()
            old_claimed = now - timedelta(hours=3)
            with session_factory() as db:
                db.add(User(id="u-priv", email="u-priv@example.com", password_hash="x"))
                db.flush()
                db.add(Space(space_id="sp-priv", name="Priv", slug="sp-priv", created_by="u-priv"))
                db.flush()
                sess = AgentSession(
                    space_id="sp-priv",
                    session_id="sess-del",
                    worker_id="w-priv",
                    backend="codex",
                    workspace_root="E:/work",
                    project_name="proj",
                    runtime_session_ref="ref-priv",
                )
                db.add(sess)
                # Direct cold job 1: snapshot retryable running job
                j_snap = Job(
                    job_id="job-priv-snap",
                    space_id="sp-priv",
                    kind="workspace_snapshot_apply",
                    target_session_id="sess-del",
                    worker_id="w-priv",
                    workspace_root="E:/work",
                    status="running",
                    claimed_at=old_claimed,
                    created_by="u-priv",
                )
                set_job_bodies(
                    db,
                    j_snap,
                    payload_json=dumps_json({"target_session_id": "sess-del", "blob": "S" * 5000}),
                    result_text="R" * 5000,
                    error_text="E" * 5000,
                )
                # Direct cold job 2: expired file job
                j_file = Job(
                    job_id="job-priv-file",
                    space_id="sp-priv",
                    kind="file_write",
                    target_session_id="sess-del",
                    worker_id="w-priv",
                    workspace_root="E:/work",
                    status="failed",
                    completed_at=now - timedelta(hours=48),
                    created_by="u-priv",
                )
                set_job_bodies(
                    db,
                    j_file,
                    payload_json=dumps_json({"path": "secret.txt", "text": "T" * 5000}),
                    error_text="Leak " + ("L" * 5000),
                )
                # Derived assistant_inference job
                thread = AssistantThread(
                    thread_id="th-priv",
                    space_id="sp-priv",
                    actor_id="u-priv",
                    title="Private thread",
                )
                turn = AssistantTurn(
                    turn_id="turn-priv",
                    thread_id="th-priv",
                    request_key="rk-priv",
                    request_sha256="0" * 64,
                    status="processing",
                    text="secret question",
                    lease_token="lt-priv",
                    lease_until=now + timedelta(minutes=5),
                )
                db.add_all([j_snap, j_file, thread])
                db.flush()
                db.add(turn)
                db.flush()
                j_inf = Job(
                    job_id="job-priv-inf",
                    space_id="sp-priv",
                    kind="assistant_inference",
                    worker_id="w-priv",
                    backend="codex",
                    namespace="turn-priv",
                    status="succeeded",
                    created_by="u-priv",
                )
                set_job_bodies(
                    db,
                    j_inf,
                    payload_json=dumps_json({"turn_id": "turn-priv", "messages": [{"content": "M" * 5000}]}),
                    result_text=dumps_json({"message": {"role": "assistant", "content": "A" * 5000}}),
                )
                run = AssistantExecution(
                    turn_id="turn-priv",
                    job_id="job-priv-inf",
                    route_json="{}",
                    messages_json="[]",
                    round_number=1,
                    tool_count=0,
                    deadline=now + timedelta(minutes=10),
                )
                db.add_all([j_inf, run])
                db.commit()

            # Hold stale ORM instances in Session 1 BEFORE privacy deletion commits in Session 2!
            with session_factory() as stale_db:
                stale_snap = stale_db.scalar(select(Job).where(Job.job_id == "job-priv-snap"))
                assert stale_snap is not None
                _ = stale_snap.body_version

                with session_factory() as erase_db:
                    erase_now = utcnow()
                    direct_rows = list(
                        erase_db.scalars(select(Job).where(Job.space_id == "sp-priv", Job.target_session_id == "sess-del"))
                    )
                    for dj in direct_rows:
                        dj.status = "cancelled"
                        dj.completed_at = erase_now
                    erase_direct_session_jobs_bodies(erase_db, direct_rows, at=erase_now)
                    erase_db.add(
                        SessionPrivacyTombstone(
                            space_id="sp-priv",
                            session_id="sess-del",
                            worker_id="w-priv",
                            deleted_by="u-priv",
                            deleted_at=erase_now,
                            mutation_id="mut-priv",
                        )
                    )
                    erased_inf_cnt = erase_derived_inference_jobs_bodies(
                        erase_db,
                        space_id="sp-priv",
                        turn_ids=["turn-priv"],
                    )
                    assert erased_inf_cnt == 1
                    erase_db.delete(erase_db.get(AssistantExecution, "turn-priv"))
                    erase_db.delete(erase_db.get(AssistantTurn, "turn-priv"))
                    erase_db.commit()

                # Stale snapshot retry in Session 1 MUST fail CAS/tombstone guard -> zero resurrection!
                should_retry, attempt = schedule_snapshot_job_retry(
                    stale_snap,
                    error_text="transient network timeout",
                    at=utcnow(),
                    db=stale_db,
                )
                assert (should_retry, attempt) == (False, 0)
                stale_db.rollback()

            # Run recovery, retention, and backfill after erase -> zero resurrection!
            with session_factory() as verify_db:
                recover_stale_running_jobs(verify_db, "w-priv", "sp-priv")
                prune_expired_file_job_bodies(verify_db, ttl_seconds=3600, now=now + timedelta(days=1))
                backfill_cold_job_blobs(verify_db)
                verify_db.commit()

                snap_after = verify_db.scalar(select(Job).where(Job.job_id == "job-priv-snap"))
                file_after = verify_db.scalar(select(Job).where(Job.job_id == "job-priv-file"))
                inf_after = verify_db.scalar(select(Job).where(Job.job_id == "job-priv-inf"))
                assert snap_after is not None and file_after is not None and inf_after is not None

                for direct_job in (snap_after, file_after):
                    assert direct_job.payload_json == "{}"
                    assert direct_job.result_text is None
                    assert direct_job.error_text is None
                    assert direct_job.cold_mask == 0
                    assert verify_db.get(JobBlob, direct_job.job_id) is None

                assert inf_after.payload_json == "{}"
                assert inf_after.result_text is None
                assert inf_after.error_text == "引用来源已删除。"
                assert inf_after.cold_mask == 0
                assert verify_db.get(JobBlob, inf_after.job_id) is None


# ---------------------------------------------------------------------------
# 6. Bounded Backfill, Single Oversized Row Cursor Advance & Unsafe JSON Guard
# ---------------------------------------------------------------------------


def test_bounded_backfill_oversized_row_and_unsafe_payload_inline_guard(
    dialect_name: str,
    pg_cluster_base_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _fresh_db_url(dialect_name, pg_cluster_base_url, tmp_path, "backfill") as db_url:
        with _app_client(db_url, monkeypatch, tmp_path, split_enabled=False, db_split_mode="disabled") as (
            _client,
            engine,
            session_factory,
        ):
            with session_factory() as db:
                db.add(Space(space_id="sp-bf", name="Backfill", slug="sp-bf"))
                db.flush()
                # 30 normal large inline jobs (~6 KiB each)
                for idx in range(30):
                    j = Job(
                        job_id=f"bf-norm-{idx:02d}",
                        space_id="sp-bf",
                        kind="session_input",
                        worker_id="w-bf",
                        status="succeeded",
                        payload_json=dumps_json({"prompt": f"p-{idx}", "handoff_context": "H" * 6000}),
                        result_text="R" * 6000,
                    )
                    db.add(j)

                # 1 single oversized row (200 KiB > max_bytes=32 KiB, <= 128 MiB)
                db.add(
                    Job(
                        job_id="bf-oversized-single",
                        space_id="sp-bf",
                        kind="session_input",
                        worker_id="w-bf",
                        status="succeeded",
                        payload_json="{}",
                        result_text="O" * (200 * 1024),
                    )
                )

                # Unsafe payloads that MUST stay inline (cold_mask & 1 == 0):
                # a) non-JSON payload > 4096B
                # b) JSON with \u0000 escape > 4096B
                # c) JSON exceeding container depth 64 > 4096B
                deep_nested = "[" * 70 + "0" + "]" * 70
                for unsafe_id, unsafe_payload in [
                    ("bf-unsafe-raw", "NOT_JSON_" + ("X" * 5000)),
                    ("bf-unsafe-nul", '{"a":"\\u0000' + ("N" * 5000) + '"}'),
                    ("bf-unsafe-depth", '{"nested":' + deep_nested + ',"pad":"' + ("D" * 5000) + '"}'),
                ]:
                    db.add(
                        Job(
                            job_id=unsafe_id,
                            space_id="sp-bf",
                            kind="session_input",
                            worker_id="w-bf",
                            status="queued",
                            payload_json=unsafe_payload,
                        )
                    )
                db.commit()

            # Enable cold split and backfill with tight batch_size=10 and max_bytes=32 KiB
            monkeypatch.setenv("AGENTHUB_JOB_BLOBS_SPLIT_ENABLED", "true")
            get_settings.cache_clear()
            set_cold_job_split_mode(engine, "enabled")

            total_moved = 0
            loops = 0
            with session_factory() as db:
                while True:
                    loops += 1
                    assert loops <= 25, "Backfill cursor failed to advance past oversized/unsafe rows!"
                    moved_in_pass = backfill_cold_job_blobs(
                        db,
                        batch_size=10,
                        max_bytes=32 * 1024,
                        max_duration_seconds=5.0,
                    )
                    total_moved += moved_in_pass
                    if moved_in_pass == 0:
                        break

                assert total_moved == 31  # 30 normal + 1 oversized single row
                oversized = db.scalar(select(Job).where(Job.job_id == "bf-oversized-single"))
                assert oversized is not None and oversized.cold_mask == COLD_MASK_RESULT
                assert resolve_job_body(db, oversized)[1] == "O" * (200 * 1024)

                for unsafe_id in ("bf-unsafe-raw", "bf-unsafe-nul", "bf-unsafe-depth"):
                    uj = db.scalar(select(Job).where(Job.job_id == unsafe_id))
                    assert uj is not None
                    assert uj.cold_mask == 0
                    assert db.get(JobBlob, unsafe_id) is None


# ---------------------------------------------------------------------------
# 7. PostgreSQL READ COMMITTED Advisory Lock Drain Fence (Paused Slow Writer)
# ---------------------------------------------------------------------------


def test_pg_read_committed_paused_slow_writer_blocks_drain_until_commit(
    pg_cluster_base_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _fresh_db_url("postgresql", pg_cluster_base_url, tmp_path, "drain_fence") as db_url:
        with _app_client(db_url, monkeypatch, tmp_path, split_enabled=True, db_split_mode="enabled") as (
            _client,
            engine,
            session_factory,
        ):
            with session_factory() as db:
                db.add(Space(space_id="sp-drain", name="Drain", slug="sp-drain"))
                db.commit()

            slow_writer_locked = threading.Event()
            allow_slow_commit = threading.Event()
            drain_finished = threading.Event()
            errors: list[BaseException] = []

            def _slow_writer() -> None:
                try:
                    with engine.connect().execution_options(isolation_level="READ COMMITTED") as conn:
                        with conn.begin():
                            k1, k2 = PG_COLD_SPLIT_ADVISORY_LOCK
                            conn.execute(
                                text("SELECT pg_advisory_xact_lock_shared(:k1, :k2)"),
                                {"k1": k1, "k2": k2},
                            )
                            raw_mode = conn.execute(
                                text(
                                    "SELECT value_json FROM setting_entries "
                                    "WHERE scope_type = 'system' AND scope_id = 'global' "
                                    "AND key = 'jobs.cold_split_mode.v1'"
                                )
                            ).scalar()
                            assert json.loads(raw_mode) == "enabled"
                            now = utcnow()
                            conn.execute(
                                text(
                                    "INSERT INTO jobs (id, job_id, space_id, kind, namespace, priority, status, "
                                    "payload_json, result_text, cold_mask, body_version, logical_revision, created_at, updated_at) "
                                    "VALUES ('job_slow_1', 'slow-cold-1', 'sp-drain', 'session_input', 'default', 100, 'succeeded', "
                                    "'{}', NULL, 2, 1, 1, :now, :now)"
                                ),
                                {"now": now},
                            )
                            conn.execute(
                                text(
                                    "INSERT INTO job_blobs (job_id, payload_json, result_text, error_text, created_at, updated_at) "
                                    "VALUES ('slow-cold-1', NULL, :res, NULL, :now, :now)"
                                ),
                                {"res": "S" * 6000, "now": now},
                            )
                            slow_writer_locked.set()
                            assert allow_slow_commit.wait(timeout=10.0)
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)
                    slow_writer_locked.set()

            def _run_drain() -> None:
                try:
                    disable_and_drain_cold_job_split(engine)
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)
                finally:
                    drain_finished.set()

            t_slow = threading.Thread(target=_slow_writer, daemon=True)
            t_drain = threading.Thread(target=_run_drain, daemon=True)
            t_slow.start()
            assert slow_writer_locked.wait(timeout=10.0)
            assert not errors

            t_drain.start()
            # Wait until Tx 1 of disable_and_drain_cold_job_split has committed 'draining'
            deadline = time.monotonic() + 5.0
            observed_draining = False
            while time.monotonic() < deadline:
                if get_cold_job_split_mode(engine) == "draining":
                    observed_draining = True
                    break
                time.sleep(0.02)
            assert observed_draining, "Expected Tx 1 to commit 'draining' while slow writer is paused!"
            assert not drain_finished.wait(timeout=0.25), "Tx 2 must block while slow writer holds shared lock!"

            # Release slow writer -> Tx 2 acquires exclusive lock and commits 'disabled'
            allow_slow_commit.set()
            t_slow.join(timeout=10.0)
            t_drain.join(timeout=10.0)
            assert not errors
            assert drain_finished.is_set()
            assert get_cold_job_split_mode(engine) == "disabled"

            # Subsequent write with >4096B bodies MUST write strictly inline (0 new job_blobs!)
            with session_factory() as db:
                j_after = Job(
                    job_id="after-drain-inline",
                    space_id="sp-drain",
                    kind="session_input",
                    status="succeeded",
                )
                set_job_bodies(db, j_after, payload_json=dumps_json({"p": "X" * 5000}), result_text="Y" * 5000)
                db.add(j_after)
                db.commit()
                assert j_after.cold_mask == 0
                assert db.get(JobBlob, "after-drain-inline") is None


# ---------------------------------------------------------------------------
# 8. Full-Table Tagged Nullable SHA-256 Reverse Downgrade & Real Claim Routes
# ---------------------------------------------------------------------------


def test_full_table_tagged_sha256_reverse_inline_and_both_claim_routes(
    dialect_name: str,
    pg_cluster_base_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert tagged_nullable_sha256(None) == "NULL"
    assert tagged_nullable_sha256("") != tagged_nullable_sha256(None)
    assert tagged_nullable_sha256("").startswith("STR:")

    with _fresh_db_url(dialect_name, pg_cluster_base_url, tmp_path, "downgrade") as db_url:
        with _app_client(db_url, monkeypatch, tmp_path, split_enabled=True, db_split_mode="enabled") as (
            client,
            engine,
            session_factory,
        ):
            owner = bootstrap_owner(client)
            headers = auth_headers(owner)
            worker_reg = create_worker(client, worker_id="win-dg")
            worker_token = worker_reg["worker_token"]

            # Enqueue 2 real cold file_create jobs via API so they have full ResourceAccessDelegation
            queued_ids: list[str] = []
            for idx in range(2):
                r = client.post(
                    "/api/workspaces/files/create",
                    headers=headers,
                    json={
                        "worker_id": "win-dg",
                        "workspace_root": "E:/work",
                        "path": f"downgrade_{idx}.txt",
                        "text": f"DG_{idx}_" + ("Q" * 6000),
                        "overwrite": True,
                    },
                )
                assert r.status_code == 200, r.text
                queued_ids.append(r.json()["job"]["job_id"])

            # Seed jobs across all 5 statuses with mixed inline/cold and NULL vs "" bodies + orphan job_blobs
            statuses = ["queued", "running", "succeeded", "failed", "cancelled"]
            with session_factory() as db:
                for i, st in enumerate(statuses):
                    j_cold = Job(
                        job_id=f"dg-cold-{st}",
                        space_id=owner["space"]["space_id"],
                        kind="provider_login",
                        worker_id="win-dg-other",
                        backend="codex",
                        status=st,
                        created_by=owner["user"]["id"],
                    )
                    set_job_bodies(
                        db,
                        j_cold,
                        payload_json=dumps_json({"backend": "codex", "action": "login", "tools": ["T" * 5000]}),
                        result_text="" if i % 2 == 0 else ("R" * 5200),
                        error_text=None if i % 2 == 0 else ("E" * 5200),
                    )
                    j_inline = Job(
                        job_id=f"dg-inline-{st}",
                        space_id=owner["space"]["space_id"],
                        kind="provider_login",
                        worker_id="win-dg-other",
                        backend="codex",
                        status=st,
                        created_by=owner["user"]["id"],
                    )
                    set_job_bodies(
                        db,
                        j_inline,
                        payload_json=dumps_json({"backend": "codex", "action": "login"}),
                        result_text=None if i % 2 == 0 else "",
                        error_text="" if i % 2 == 0 else None,
                    )
                    db.add_all([j_cold, j_inline])
                    db.flush()

                # Insert an orphan job_blobs row attached to cold_mask == 0 job (Scan B target!)
                db.add(
                    JobBlob(
                        job_id="dg-inline-succeeded",
                        payload_json='{"stale":true}',
                        result_text="stale_orphan",
                        error_text=None,
                    )
                )
                db.commit()

            # Step 1: Drain cold job split
            disable_and_drain_cold_job_split(engine)
            assert get_cold_job_split_mode(engine) == "disabled"

            # Step 2: Snapshot all jobs logical digests across 100% of jobs table
            with session_factory() as db:
                pre_digests = snapshot_all_jobs_logical_digests(db)
                assert len(pre_digests) == 12

                # Step 3: Run inline_all_cold_job_blobs (Scan A + Scan B)
                inlined_total = inline_all_cold_job_blobs(db, batch_size=3, max_bytes=64 * 1024)
                assert inlined_total == 7

                # Step 4: Verify all 4 downgrade invariants before routing to old binary!
                cold_count = int(db.execute(text("SELECT COUNT(*) FROM jobs WHERE cold_mask != 0")).scalar() or 0)
                blob_count = int(db.execute(text("SELECT COUNT(*) FROM job_blobs")).scalar() or 0)
                assert cold_count == 0
                assert blob_count == 0

                post_inline_digests = snapshot_all_jobs_logical_digests(db, direct_inline_only=True)
                assert set(post_inline_digests.keys()) == set(pre_digests.keys())
                assert post_inline_digests == pre_digests

            # Verify both /api/internal/jobs/claim and /api/worker/jobs/claim return full inlined payloads!
            claim_1 = client.post(
                "/api/internal/jobs/claim",
                headers={"Authorization": f"Bearer {worker_token}"},
                json={"worker_id": "win-dg"},
            )
            assert claim_1.status_code == 200, claim_1.text
            assert claim_1.json()["job"]["job_id"] == queued_ids[0]
            assert claim_1.json()["job"]["payload"]["text"] == "DG_0_" + ("Q" * 6000)

            claim_2 = client.post(
                "/api/worker/jobs/claim",
                headers={"Authorization": f"Bearer {worker_token}"},
                json={"worker_id": "win-dg"},
            )
            assert claim_2.status_code == 200, claim_2.text
            assert claim_2.json()["job"]["job_id"] == queued_ids[1]
            assert claim_2.json()["job"]["payload"]["text"] == "DG_1_" + ("Q" * 6000)


# ---------------------------------------------------------------------------
# 9. Contract C1.1 prune_expired_space_changelog & Binary-Safe Watermarks
# ---------------------------------------------------------------------------


def test_prune_expired_space_changelog_watermarks_bounds_boundaries_and_null_guard(
    dialect_name: str,
    pg_cluster_base_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _fresh_db_url(dialect_name, pg_cluster_base_url, tmp_path, "prune_cl") as db_url:
        with _app_client(db_url, monkeypatch, tmp_path, split_enabled=True, db_split_mode="enabled") as (
            _client,
            engine,
            session_factory,
        ):
            now = datetime(2026, 12, 15, 12, 0, 0)
            old_ts = now - timedelta(days=8)  # older than 7d retention -> eligible for pruning

            # 1) 400 x 1e9 scientific-notation floats inside notif_job scope_json (~3900B <= 3930B)
            sci_array = "[" + ",".join(["1e9"] * 400) + "]"
            notif_job_raw = (
                '{"w":"w-1","a":"worker.execute","s":"s-1","r":"E:/work","x":'
                + sci_array
                + "}"
            )
            assert len(notif_job_raw.encode("utf-8")) <= 3930

            # 2) 64 distinct 5,000-char project IDs for notif_org chunking (> 56 threshold)
            long_pids_64 = [f"{'p' * 2500}{idx:04d}{'q' * 2500}" for idx in range(64)]
            short_pids_12 = [f"proj-{idx}" for idx in range(12)]

            # 3) Two 5,000-char session IDs differing ONLY in the middle character
            mid_sid_a = ("s" * 2500) + "A" + ("t" * 2500)
            mid_sid_b = ("s" * 2500) + "B" + ("t" * 2500)

            # 4) Long root ~3800B for job_approx_root & notif_job_approx_root
            long_root_json = json.dumps(["E:/work/" + ("r" * 3750)])
            assert len(long_root_json.encode("utf-8")) <= 3840

            rows_to_insert: list[dict[str, Any]] = [
                {
                    "space_id": "sp-wm",
                    "entity_type": "session",
                    "entity_id": mid_sid_a,
                    "session_id": mid_sid_a,
                    "recipient_user_id": None,
                    "worker_id": None,
                    "aux_scope_id": None,
                    "scope_kind": "session",
                    "scope_json": '["session_col"]',
                    "op": "upsert",
                    "created_at": old_ts,
                },
                {
                    "space_id": "sp-wm",
                    "entity_type": "session",
                    "entity_id": mid_sid_b,
                    "session_id": mid_sid_b,
                    "recipient_user_id": None,
                    "worker_id": None,
                    "aux_scope_id": None,
                    "scope_kind": "session",
                    "scope_json": '["session_col"]',
                    "op": "upsert",
                    "created_at": old_ts,
                },
                {
                    "space_id": "sp-wm",
                    "entity_type": "worker",
                    "entity_id": "w-1",
                    "session_id": None,
                    "recipient_user_id": None,
                    "worker_id": "w-1",
                    "aux_scope_id": None,
                    "scope_kind": "worker",
                    "scope_json": '["worker_col"]',
                    "op": "upsert",
                    "created_at": old_ts,
                },
                {
                    "space_id": "sp-wm",
                    "entity_type": "notification",
                    "entity_id": "n-sess",
                    "session_id": "cont-sid",
                    "recipient_user_id": "u-1",
                    "worker_id": None,
                    "aux_scope_id": "src-sid",
                    "scope_kind": "notif_session",
                    "scope_json": '["notif_session_cols"]',
                    "op": "upsert",
                    "created_at": old_ts,
                },
                {
                    "space_id": "sp-wm",
                    "entity_type": "notification",
                    "entity_id": "n-perm",
                    "session_id": "cont-sid",
                    "recipient_user_id": "u-1",
                    "worker_id": None,
                    "aux_scope_id": "perm-sid",
                    "scope_kind": "notif_perm",
                    "scope_json": '["notif_perm_cols"]',
                    "op": "upsert",
                    "created_at": old_ts,
                },
                {
                    "space_id": "sp-wm",
                    "entity_type": "notification",
                    "entity_id": "n-jnone",
                    "session_id": "cont-sid",
                    "recipient_user_id": "u-1",
                    "worker_id": None,
                    "aux_scope_id": None,
                    "scope_kind": "notif_job_none",
                    "scope_json": '["notif_job_none_cols"]',
                    "op": "upsert",
                    "created_at": old_ts,
                },
                {
                    "space_id": "sp-wm",
                    "entity_type": "notification",
                    "entity_id": "n-jinf",
                    "session_id": "cont-sid",
                    "recipient_user_id": "u-1",
                    "worker_id": "w-inf",
                    "aux_scope_id": "creator-1",
                    "scope_kind": "notif_job_inference",
                    "scope_json": '["notif_job_inference_cols"]',
                    "op": "upsert",
                    "created_at": old_ts,
                },
                {
                    "space_id": "sp-wm",
                    "entity_type": "notification",
                    "entity_id": "n-job-sci",
                    "session_id": "cont-sid",
                    "recipient_user_id": "u-1",
                    "worker_id": "w-1",
                    "aux_scope_id": None,
                    "scope_kind": "notif_job",
                    "scope_json": notif_job_raw,
                    "op": "upsert",
                    "created_at": old_ts,
                },
                {
                    "space_id": "sp-wm",
                    "entity_type": "notification",
                    "entity_id": "n-org-12",
                    "session_id": None,
                    "recipient_user_id": "u-1",
                    "worker_id": None,
                    "aux_scope_id": dumps_json(short_pids_12),
                    "scope_kind": "notif_org",
                    "scope_json": '["notif_org_cols","goal"]',
                    "op": "upsert",
                    "created_at": old_ts,
                },
                {
                    "space_id": "sp-wm",
                    "entity_type": "notification",
                    "entity_id": "n-org-64",
                    "session_id": None,
                    "recipient_user_id": "u-1",
                    "worker_id": None,
                    "aux_scope_id": dumps_json(long_pids_64),
                    "scope_kind": "notif_org",
                    "scope_json": '["notif_org_cols","goal"]',
                    "op": "upsert",
                    "created_at": old_ts,
                },
                {
                    "space_id": "sp-wm",
                    "entity_type": "notification",
                    "entity_id": "n-none",
                    "session_id": None,
                    "recipient_user_id": None,
                    "worker_id": None,
                    "aux_scope_id": None,
                    "scope_kind": "notif_none",
                    "scope_json": '["notif_none"]',
                    "op": "delete",
                    "created_at": old_ts,
                },
                {
                    "space_id": "sp-wm",
                    "entity_type": "job",
                    "entity_id": "j-inf",
                    "session_id": None,
                    "recipient_user_id": None,
                    "worker_id": "w-inf",
                    "aux_scope_id": "creator-1",
                    "scope_kind": "job_inference",
                    "scope_json": '["job_inference_cols"]',
                    "op": "upsert",
                    "created_at": old_ts,
                },
                {
                    "space_id": "sp-wm",
                    "entity_type": "job",
                    "entity_id": "j-exact",
                    "session_id": None,
                    "recipient_user_id": None,
                    "worker_id": "w-1",
                    "aux_scope_id": None,
                    "scope_kind": "job",
                    "scope_json": '{"w":"w-1","a":"worker.execute"}',
                    "op": "upsert",
                    "created_at": old_ts,
                },
                {
                    "space_id": "sp-wm",
                    "entity_type": "acl",
                    "entity_id": "acl-1",
                    "session_id": None,
                    "recipient_user_id": None,
                    "worker_id": None,
                    "aux_scope_id": None,
                    "scope_kind": "acl",
                    "scope_json": '["acl"]',
                    "op": "acl_bump",
                    "created_at": old_ts,
                },
                {
                    "space_id": "sp-wm",
                    "entity_type": "job",
                    "entity_id": "j-app-creator",
                    "session_id": None,
                    "recipient_user_id": None,
                    "worker_id": "w-1",
                    "aux_scope_id": "creator-1",
                    "scope_kind": "job_approx_creator",
                    "scope_json": '["job_approx_creator_cols"]',
                    "op": "upsert",
                    "created_at": old_ts,
                },
                # Mixed-batch NULL creator guard: aux_scope_id=None MUST yield 0 watermarks without throwing!
                {
                    "space_id": "sp-wm",
                    "entity_type": "job",
                    "entity_id": "j-app-null-creator",
                    "session_id": None,
                    "recipient_user_id": None,
                    "worker_id": "w-1",
                    "aux_scope_id": None,
                    "scope_kind": "job_approx_creator",
                    "scope_json": '["job_approx_creator_cols"]',
                    "op": "upsert",
                    "created_at": old_ts,
                },
                {
                    "space_id": "sp-wm",
                    "entity_type": "job",
                    "entity_id": "j-app-sess",
                    "session_id": "eff-sid",
                    "recipient_user_id": None,
                    "worker_id": "w-1",
                    "aux_scope_id": "session.input",
                    "scope_kind": "job_approx_session",
                    "scope_json": '["job_approx_session_cols"]',
                    "op": "upsert",
                    "created_at": old_ts,
                },
                {
                    "space_id": "sp-wm",
                    "entity_type": "job",
                    "entity_id": "j-app-root",
                    "session_id": None,
                    "recipient_user_id": None,
                    "worker_id": "w-1",
                    "aux_scope_id": "file.read",
                    "scope_kind": "job_approx_root",
                    "scope_json": long_root_json,
                    "op": "upsert",
                    "created_at": old_ts,
                },
                {
                    "space_id": "sp-wm",
                    "entity_type": "job",
                    "entity_id": "j-app-worker",
                    "session_id": None,
                    "recipient_user_id": None,
                    "worker_id": "w-1",
                    "aux_scope_id": "worker.execute",
                    "scope_kind": "job_approx_worker",
                    "scope_json": '["job_approx_worker_cols"]',
                    "op": "upsert",
                    "created_at": old_ts,
                },
                {
                    "space_id": "sp-wm",
                    "entity_type": "notification",
                    "entity_id": "nj-app-creator",
                    "session_id": "cont-sid",
                    "recipient_user_id": "u-1",
                    "worker_id": "w-1",
                    "aux_scope_id": "creator-1",
                    "scope_kind": "notif_job_approx_creator",
                    "scope_json": '["notif_job_approx_creator_cols"]',
                    "op": "upsert",
                    "created_at": old_ts,
                },
                {
                    "space_id": "sp-wm",
                    "entity_type": "notification",
                    "entity_id": "nj-app-sess",
                    "session_id": "cont-sid",
                    "recipient_user_id": "u-1",
                    "worker_id": "w-1",
                    "aux_scope_id": "eff-sid",
                    "scope_kind": "notif_job_approx_session",
                    "scope_json": '["notif_job_approx_session_cols","session.input"]',
                    "op": "upsert",
                    "created_at": old_ts,
                },
                {
                    "space_id": "sp-wm",
                    "entity_type": "notification",
                    "entity_id": "nj-app-root",
                    "session_id": "cont-sid",
                    "recipient_user_id": "u-1",
                    "worker_id": "w-1",
                    "aux_scope_id": "file.write",
                    "scope_kind": "notif_job_approx_root",
                    "scope_json": long_root_json,
                    "op": "upsert",
                    "created_at": old_ts,
                },
                {
                    "space_id": "sp-wm",
                    "entity_type": "notification",
                    "entity_id": "nj-app-worker",
                    "session_id": "cont-sid",
                    "recipient_user_id": "u-1",
                    "worker_id": "w-1",
                    "aux_scope_id": "worker.manage",
                    "scope_kind": "notif_job_approx_worker",
                    "scope_json": '["notif_job_approx_worker_cols"]',
                    "op": "upsert",
                    "created_at": old_ts,
                },
            ]

            with session_factory() as db:
                for item in rows_to_insert:
                    db.add(SpaceChangelog(**item))
                db.flush()

                # On SQLite, also test embedded U+0000 in session_id AND raw WTF-8 lone surrogate \ud800!
                if dialect_name == "sqlite":
                    for nul_sid in ("sess\x00alpha", "sess\x00beta"):
                        db.execute(
                            text(
                                "INSERT INTO space_changelog "
                                "(space_id, entity_type, entity_id, session_id, scope_kind, scope_json, op, created_at) "
                                "VALUES ('sp-wm', 'session', :eid, :sid, 'session', '[\"session_col\"]', 'upsert', :ts)"
                            ),
                            {"eid": nul_sid, "sid": nul_sid, "ts": old_ts},
                        )
                    surrogate_json_bytes = '{"w":"w-1","note":"\ud800"}'.encode("utf-8", "surrogatepass")
                    db.execute(
                        text(
                            "INSERT INTO space_changelog "
                            "(space_id, entity_type, entity_id, scope_kind, scope_json, op, created_at) "
                            "VALUES ('sp-wm', 'job', 'j-surrogate', 'job', CAST(:raw_b AS TEXT), 'upsert', :ts)"
                        ),
                        {"raw_b": surrogate_json_bytes, "ts": old_ts},
                    )

                max_seq = int(
                    db.execute(text("SELECT MAX(seq) FROM space_changelog WHERE space_id = 'sp-wm'")).scalar() or 0
                )
                db.add(
                    SpaceAclState(
                        space_id="sp-wm",
                        acl_epoch=3,
                        head_seq=max_seq,
                        pruned_through_seq=0,
                        watermark_gc_floor_seq=0,
                        updated_at=old_ts,
                    )
                )

                # Seed 2 existing watermarks to test exact 8-day GC boundary:
                # 1) Exact boundary (now - 8d): MUST BE KEPT!
                # 2) Strictly older (now - 8d - 1s): MUST BE GC'd and folded into watermark_gc_floor_seq!
                db.add_all(
                    [
                        SpacePrunedScopeWatermark(
                            space_id="sp-wm",
                            scope_kind="session_sha256",
                            scope_key="a" * 64,
                            scope_json='["session_sha256","' + ("a" * 64) + '"]',
                            max_pruned_seq=5,
                            pruned_at=now - timedelta(days=8),
                        ),
                        SpacePrunedScopeWatermark(
                            space_id="sp-wm",
                            scope_kind="session_sha256",
                            scope_key="b" * 64,
                            scope_json='["session_sha256","' + ("b" * 64) + '"]',
                            max_pruned_seq=12,
                            pruned_at=now - timedelta(days=8, seconds=1),
                        ),
                    ]
                )
                db.commit()

            # Execute prune_expired_space_changelog (pruning 100% of expired rows in sp-wm)
            stats = prune_expired_space_changelog(engine, retention_days=7, watermark_gc_days=8, now=now)
            assert stats["pruned_rows"] >= len(rows_to_insert)
            assert stats["watermarks_gc_deleted"] == 1

            with session_factory() as db:
                rem_cl = int(
                    db.execute(text("SELECT COUNT(*) FROM space_changelog WHERE space_id = 'sp-wm'")).scalar() or 0
                )
                assert rem_cl == 0, "All >7d changelog rows must be pruned"

                acl_state = db.get(SpaceAclState, "sp-wm")
                assert acl_state is not None
                assert acl_state.head_seq == max_seq, "head_seq must remain non-zero even when changelog is empty!"
                assert acl_state.pruned_through_seq == max_seq
                assert acl_state.watermark_gc_floor_seq == 12

                # Verify exact 8d boundary kept, <8d deleted
                kept_boundary = db.scalar(
                    select(SpacePrunedScopeWatermark).where(
                        SpacePrunedScopeWatermark.space_id == "sp-wm",
                        SpacePrunedScopeWatermark.scope_key == "a" * 64,
                    )
                )
                deleted_older = db.scalar(
                    select(SpacePrunedScopeWatermark).where(
                        SpacePrunedScopeWatermark.space_id == "sp-wm",
                        SpacePrunedScopeWatermark.scope_key == "b" * 64,
                    )
                )
                assert kept_boundary is not None
                assert deleted_older is None

                # Verify every single stored watermark obeys <= 4096 UTF-8 bytes!
                if dialect_name == "sqlite":
                    wm_rows = db.execute(
                        text(
                            "SELECT scope_kind, scope_key, CAST(scope_json AS BLOB) "
                            "FROM space_pruned_scope_watermarks WHERE space_id = 'sp-wm'"
                        )
                    ).all()
                    decoded_wms = [
                        (r[0], r[1], bytes(r[2]).decode("utf-8", "surrogatepass")) for r in wm_rows
                    ]
                else:
                    wm_rows = db.execute(
                        text(
                            "SELECT scope_kind, scope_key, scope_json "
                            "FROM space_pruned_scope_watermarks WHERE space_id = 'sp-wm'"
                        )
                    ).all()
                    decoded_wms = [(r[0], r[1], r[2]) for r in wm_rows]

                for wm_kind, wm_key, wm_json in decoded_wms:
                    byte_len = len(wm_json.encode("utf-8", "surrogatepass"))
                    assert byte_len <= 4096, f"{wm_kind} exceeded 4096B: {byte_len}"
                    if wm_key not in {"a" * 64}:
                        assert wm_key == sha256_utf8_hex(wm_json)

                # Verify 400 x 1e9 notif_job preserved compact scientific notation (<= 4085B)
                notif_job_wms = [w for w in decoded_wms if w[0] == "notif_job_sha256"]
                assert len(notif_job_wms) == 1
                assert "1e9" in notif_job_wms[0][2]
                assert len(notif_job_wms[0][2].encode("utf-8")) <= 4085

                # Verify 64-project notif_org produced 2 exact chunks of 50 + 14 hashes
                chunk_wms = [w for w in decoded_wms if w[0] == "notif_org_chunk_sha256"]
                assert len(chunk_wms) == 2
                parsed_chunks = sorted((json.loads(w[2]) for w in chunk_wms), key=lambda x: x[2])
                assert parsed_chunks[0][1] == parsed_chunks[1][1]  # same group_id
                assert [parsed_chunks[0][2], parsed_chunks[1][2]] == [0, 1]
                assert parsed_chunks[0][3] == parsed_chunks[1][3] == 2
                assert len(parsed_chunks[0][6]) == 50
                assert len(parsed_chunks[1][6]) == 14

                # Verify 5,000-char middle-differing session IDs produced 2 distinct session_sha256 watermarks
                sess_wm_jsons = {w[2] for w in decoded_wms if w[0] == "session_sha256"}
                assert json.dumps(["session_sha256", sha256_utf8_hex(mid_sid_a)], separators=(",", ":")) in sess_wm_jsons
                assert json.dumps(["session_sha256", sha256_utf8_hex(mid_sid_b)], separators=(",", ":")) in sess_wm_jsons

                if dialect_name == "sqlite":
                    assert (
                        json.dumps(["session_sha256", sha256_utf8_hex("sess\x00alpha")], separators=(",", ":"))
                        in sess_wm_jsons
                    )
                    assert (
                        json.dumps(["session_sha256", sha256_utf8_hex("sess\x00beta")], separators=(",", ":"))
                        in sess_wm_jsons
                    )


def test_pg_prune_changelog_unified_advisory_lock_serializes_with_publisher(
    pg_cluster_base_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _fresh_db_url("postgresql", pg_cluster_base_url, tmp_path, "prune_lock") as db_url:
        with _app_client(db_url, monkeypatch, tmp_path, split_enabled=True, db_split_mode="enabled") as (
            _client,
            engine,
            session_factory,
        ):
            now = utcnow()
            with session_factory() as db:
                db.add(Space(space_id="sp-lock", name="Lock", slug="sp-lock"))
                db.flush()
                for i in range(20):
                    db.add(
                        SpaceChangelog(
                            space_id="sp-lock",
                            entity_type="worker",
                            entity_id=f"w-{i}",
                            worker_id=f"w-{i}",
                            scope_kind="worker",
                            scope_json='["worker_col"]',
                            op="upsert",
                            created_at=now - timedelta(days=10),
                        )
                    )
                db.commit()

            # 1) Hold unified lock (2147483001, 1) on Connection A -> prune_expired_space_changelog MUST block!
            lock_held = threading.Event()
            release_lock = threading.Event()
            prune_done = threading.Event()

            def _holder() -> None:
                with engine.connect().execution_options(isolation_level="READ COMMITTED") as conn:
                    with conn.begin():
                        k1, k2 = PG_CHANGELOG_ADVISORY_LOCK
                        conn.execute(text("SELECT pg_advisory_xact_lock(:k1, :k2)"), {"k1": k1, "k2": k2})
                        lock_held.set()
                        assert release_lock.wait(timeout=10.0)

            def _pruner() -> None:
                prune_expired_space_changelog(engine, retention_days=7, now=now)
                prune_done.set()

            th_hold = threading.Thread(target=_holder, daemon=True)
            th_prune = threading.Thread(target=_pruner, daemon=True)
            th_hold.start()
            assert lock_held.wait(timeout=10.0)
            th_prune.start()
            assert not prune_done.wait(timeout=0.25), "Pruner must block on unified advisory lock (2147483001, 1)!"

            release_lock.set()
            th_hold.join(timeout=10.0)
            th_prune.join(timeout=10.0)
            assert prune_done.is_set()

            # 2) Concurrent trigger flushes + pruner loops -> zero deadlocks & monotonic watermarks
            def _writer_worker(idx: int) -> None:
                for step in range(8):
                    with session_factory() as wdb:
                        w = Worker(
                            space_id="sp-lock",
                            worker_id=f"conc-w-{idx}-{step}",
                            machine_name="Box",
                            os="windows",
                            token_hash=f"th-{idx}-{step}-{new_id('th')}",
                        )
                        wdb.add(w)
                        wdb.commit()

            def _pruner_worker() -> None:
                for _ in range(8):
                    prune_expired_space_changelog(
                        engine,
                        retention_days=0,
                        now=utcnow() + timedelta(days=1),
                        batch_size=10,
                    )

            with ThreadPoolExecutor(max_workers=4) as pool:
                futs = [
                    pool.submit(_writer_worker, 0),
                    pool.submit(_writer_worker, 1),
                    pool.submit(_pruner_worker),
                ]
                for fut in futs:
                    fut.result(timeout=30.0)

            with session_factory() as db:
                st = db.get(SpaceAclState, "sp-lock")
                assert st is not None
                assert 0 < st.pruned_through_seq <= st.head_seq


def test_pre_0031_readonly_sqlite_zero_dml_and_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-0031 SQLite DB lacking job_blobs, cold_mask, body_version, logical_revision, and body_pruned_at
    serves GET /api/jobs, GET /api/jobs/{id}, GET /api/events/slo-source, and prune_expired_file_job_bodies
    with 200 OK and 0 DML under strict mode=ro + PRAGMA query_only=ON.
    """
    import sqlite3
    from contextlib import asynccontextmanager
    from app.core.deps import get_db

    db_file = tmp_path / "pre_0031_ro.db"
    db_url = f"sqlite+pysqlite:///{db_file.as_posix()}"
    with _app_client(db_url, monkeypatch, tmp_path, split_enabled=False, db_split_mode="disabled") as (
        client,
        _engine,
        session_factory,
    ):
        owner = bootstrap_owner(client)
        headers = auth_headers(owner)
        create_worker(client, worker_id="win-pre0031")
        space_id = owner["space"]["space_id"]
        owner_id = owner["user"]["id"]
        raw_cookie = client.cookies.get("agenthub_session")
        assert raw_cookie

        now = utcnow()
        with session_factory() as db:
            j = Job(
                job_id="job-pre0031-exp",
                space_id=space_id,
                kind="file_read",
                worker_id="win-pre0031",
                workspace_root="E:/work",
                status="succeeded",
                payload_json=dumps_json({"path": "secret.txt", "text": "SECRET_P"}),
                result_text=dumps_json({"path": "secret.txt", "content": "SECRET_R"}),
                error_text="Sensitive error",
                completed_at=now - timedelta(days=3),
                created_at=now - timedelta(days=3),
                updated_at=now - timedelta(days=3),
                created_by=owner_id,
            )
            db.add(j)
            db.commit()

    # Strip all Phase 2 (0031) triggers, tables, and columns + body_pruned_at
    raw_conn = sqlite3.connect(db_file)
    try:
        trigs = [
            r[0]
            for r in raw_conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'trg_ah_p2_%'"
            ).fetchall()
        ]
        for trig in trigs:
            raw_conn.execute(f'DROP TRIGGER IF EXISTS "{trig}"')
        raw_conn.executescript(
            """
            DROP TABLE IF EXISTS job_blobs;
            DROP TABLE IF EXISTS space_changelog;
            DROP TABLE IF EXISTS space_pruned_scope_watermarks;
            DROP TABLE IF EXISTS space_acl_state;
            DROP INDEX IF EXISTS ix_jobs_file_body_retention;
            DROP INDEX IF EXISTS ix_jobs_cold_backfill;
            ALTER TABLE jobs DROP COLUMN cold_mask;
            ALTER TABLE jobs DROP COLUMN body_version;
            ALTER TABLE jobs DROP COLUMN logical_revision;
            ALTER TABLE jobs DROP COLUMN body_pruned_at;
            PRAGMA wal_checkpoint(TRUNCATE);
            """
        )
    finally:
        raw_conn.close()

    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_file}{suffix}")
        if sidecar.exists() and sidecar.stat().st_size == 0:
            sidecar.unlink()

    ro_uri = f"file:{db_file.as_posix()}?mode=ro"

    def _ro_creator():
        c = sqlite3.connect(ro_uri, uri=True, check_same_thread=False)
        c.execute("PRAGMA query_only = ON")
        return c

    ro_engine = create_engine("sqlite+pysqlite://", creator=_ro_creator, future=True)
    ROSession = sessionmaker(bind=ro_engine, autoflush=False, autocommit=False, expire_on_commit=False, future=True)
    writes: list[str] = []

    def _check_dml(_c, _cur, stmt, _p, _ctx, _m):
        u = stmt.lstrip().upper()
        if u.startswith(("INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "ALTER", "DROP")):
            writes.append(stmt)

    event.listen(ro_engine, "before_cursor_execute", _check_dml)
    try:
        with ROSession() as ro_db:
            assert prune_expired_file_job_bodies(ro_db, ttl_seconds=60) == 0
            assert prune_expired_space_changelog(ro_db)["pruned_rows"] == 0

        app = create_app()
        app.state.db_engine.dispose()

        @asynccontextmanager
        async def _noop_lifespan(_app):
            yield

        app.router.lifespan_context = _noop_lifespan

        def _override_db():
            d = ROSession()
            try:
                yield d
            finally:
                d.close()

        app.dependency_overrides[get_db] = _override_db
        ro_headers = {"Cookie": f"agenthub_session={raw_cookie}", "X-AgentHub-Space": space_id}
        with TestClient(app, raise_server_exceptions=True) as ro_client:
            r_list = ro_client.get("/api/jobs", headers=ro_headers)
            assert r_list.status_code == 200, r_list.text
            assert r_list.json()["items"][0]["error_text"] == "Workspace file operation failed"

            r_det = ro_client.get("/api/jobs/job-pre0031-exp", headers=ro_headers)
            assert r_det.status_code == 200, r_det.text
            assert r_det.json()["job"]["payload"] == {"path": "secret.txt", "body_expired": True}

            r_slo = ro_client.get("/api/events/slo-source", headers=ro_headers)
            assert r_slo.status_code == 200, r_slo.text
        assert writes == []
    finally:
        ro_engine.dispose()


def test_cold_job_pk_preserving_job_id_rename_cascades_blob_and_emits_ordered_changelog(
    dialect_name: str,
    pg_cluster_base_url: _LazyPgProvider,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end Gate G2 Row 1/Row 5 regression: PK-preserving `UPDATE jobs SET job_id = ... WHERE id = ...`
    on a physically cold-split job (`cold_mask != 0` with persisted `job_blobs` row and FK enforcement ON)
    cascades `job_blobs.job_id`, emits ordered `('delete', old_job_id)` + `('upsert', new_job_id)` in
    `space_changelog`, and preserves full 5,521-char body hydration via `resolve_job_body` and `GET /api/jobs/{new_job_id}`.
    """
    body_text_1 = "A" * 5521
    body_text_2 = "B" * 5521
    assert len(body_text_1) == 5521

    with _fresh_db_url(dialect_name, pg_cluster_base_url, tmp_path, "cold_rename") as db_url:
        with _app_client(db_url, monkeypatch, tmp_path, split_enabled=True, db_split_mode="enabled") as (
            client,
            _engine,
            session_factory,
        ):
            owner = bootstrap_owner(client)
            headers = auth_headers(owner)
            create_worker(client, worker_id="win-rename")
            space_id = owner["space"]["space_id"]

            r1 = client.post(
                "/api/workspaces/files/create",
                headers=headers,
                json={
                    "worker_id": "win-rename",
                    "workspace_root": "E:/work",
                    "path": "rename_target_1.txt",
                    "text": body_text_1,
                    "overwrite": True,
                },
            )
            assert r1.status_code == 200, r1.text
            old_job_id_1 = r1.json()["job"]["job_id"]

            r2 = client.post(
                "/api/workspaces/files/create",
                headers=headers,
                json={
                    "worker_id": "win-rename",
                    "workspace_root": "E:/work",
                    "path": "rename_sibling_2.txt",
                    "text": body_text_2,
                    "overwrite": True,
                },
            )
            assert r2.status_code == 200, r2.text
            old_job_id_2 = r2.json()["job"]["job_id"]

            new_job_id_1 = f"job_renamed_{new_id('rn')[-12:]}"

            with session_factory() as db:
                conn = db.connection()
                if dialect_name == "sqlite":
                    conn.execute(text("PRAGMA foreign_keys = ON"))
                    assert int(conn.execute(text("PRAGMA foreign_keys")).scalar() or 0) == 1
                else:
                    fk_upd = conn.execute(
                        text(
                            "SELECT confupdtype FROM pg_constraint "
                            "WHERE conrelid = to_regclass('job_blobs') AND contype = 'f'"
                        )
                    ).scalar()
                    assert (
                        fk_upd.decode("ascii") if isinstance(fk_upd, (bytes, bytearray)) else str(fk_upd)
                    ) == "c"

                j1 = db.scalar(select(Job).where(Job.space_id == space_id, Job.job_id == old_job_id_1))
                j2 = db.scalar(select(Job).where(Job.space_id == space_id, Job.job_id == old_job_id_2))
                assert j1 is not None and j2 is not None
                assert (j1.cold_mask & COLD_MASK_PAYLOAD) != 0
                assert (j2.cold_mask & COLD_MASK_PAYLOAD) != 0
                assert int(conn.execute(text("SELECT COUNT(*) FROM job_blobs")).scalar() or 0) == 2

                j1_pk = j1.id
                seq_before = int(
                    conn.execute(
                        text("SELECT COALESCE(MAX(seq), 0) FROM space_changelog WHERE space_id = :sp"),
                        {"sp": space_id},
                    ).scalar()
                    or 0
                )

                upd_res = conn.execute(
                    text("UPDATE jobs SET job_id = :new_jid WHERE id = :pk"),
                    {"new_jid": new_job_id_1, "pk": j1_pk},
                )
                assert upd_res.rowcount == 1
                db.commit()

            with session_factory() as db:
                conn = db.connection()
                blob_ids = {
                    str(r[0]) for r in conn.execute(text("SELECT job_id FROM job_blobs")).all()
                }
                assert blob_ids == {new_job_id_1, old_job_id_2}
                assert db.get(JobBlob, old_job_id_1) is None
                assert db.get(JobBlob, new_job_id_1) is not None

                cl_rows = conn.execute(
                    text(
                        "SELECT op, entity_id FROM space_changelog "
                        "WHERE space_id = :sp AND seq > :seq_b AND entity_type = 'job' "
                        "ORDER BY seq ASC"
                    ),
                    {"sp": space_id, "seq_b": seq_before},
                ).all()
                assert [(str(r[0]), str(r[1])) for r in cl_rows] == [
                    ("delete", old_job_id_1),
                    ("upsert", new_job_id_1),
                ]

                renamed_job = db.scalar(
                    select(Job).where(Job.space_id == space_id, Job.job_id == new_job_id_1)
                )
                assert renamed_job is not None
                assert renamed_job.id == j1_pk
                raw_payload_json, _, _ = resolve_job_body(db, renamed_job)
                assert loads_json(raw_payload_json, {})["text"] == body_text_1

            old_get = client.get(f"/api/jobs/{old_job_id_1}", headers=headers)
            assert old_get.status_code == 404

            new_get = client.get(f"/api/jobs/{new_job_id_1}", headers=headers)
            assert new_get.status_code == 200, new_get.text
            assert new_get.json()["job"]["job_id"] == new_job_id_1
            assert new_get.json()["job"]["payload"]["text"] == body_text_1

