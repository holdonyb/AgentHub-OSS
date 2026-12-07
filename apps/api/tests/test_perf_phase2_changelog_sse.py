"""Phase 2 Contract C1 + C2 + C3.1 Server & Dual-Dialect Verification Suite (`P2-API-Sync`).

Covers Gate G2 Rows 1, 2, 3, and 4 on BOTH SQLite 3.39+ and disposable local PostgreSQL 15:
- Row 1: 0 foreign keys on all 4 publication tables (`init_database` & `0030 -> 0031` upgrade),
  42 source triggers exact counts, `job_id` & `notification_id` `before -> after` renames (exact & approx),
  hybrid inline `payload.workspace_root` move (`2` rows) vs cold/heartbeat/silent lock (`0` rows),
  legal `k`-space user deletion (`k` rows, `0` duplicates), `DELETE FROM spaces` (`0` FK error),
  savepoint rollback (`0` rows), negative `has_phase2_changelog_schema` probes (`'D'`, `'R'`,
  `session_replication_role='replica'`, wrong-schema same-named function, wrong `tgtype`, missing stage),
  PostgreSQL commit-order == `seq` order, concurrent user-role fanout vs space delete (`0` deadlocks),
  concurrent publisher flush vs `prune_expired_space_changelog` (`0` deadlocks), and 2nd boot `total_changes == 0`.
- Row 2: pre-0031 frozen read-only SQLite DB + 0031 migrated read-only SQLite DB (`mode=ro` + `PRAGMA query_only=ON`)
  `0` DML with Cookie, first-use PAT, token-hit `/api/sync/inbox`, `/api/sync/stream`, pre-first-SQL snapshot order,
  `Cache-Control: no-store`, `0` held connections during idle/slow-send/disconnected SSE while executing 50 concurrent
  writes (`SQLITE_BUSY == 0`, `p95 <= 50ms`) & `PRAGMA wal_checkpoint(TRUNCATE)`, and `active_waiter_count == 0`.
- Row 3: dual-instance `acl_token` & `MultiFernet` rotation, 4,000-session Owner empty poll `<= 1 KiB` & `>= 50%` p50 drop,
  hidden writes isolation (incl. 0-session restricted member), `WorkerGrant` wall-clock expiry, `inference_only` toggle,
  registered roots & `disabled`/`active` `WorkspaceBinding` root move under stable `worker_id`, subagent parent tombstone/cycle,
  empty-set full revocation `[]` (`omitted == False`), archived-only page, `has_more` forcing `omitted == False`,
  composite tuple pagination & SQLite `SQLITE_STMTSTATUS_VM_STEP <= 100` at 900 & 4,000 sessions, `<= 20` selected job
  hydration in `GET /api/sync/session/{id}`, and constant `248`-char Fernet cursor.
- Row 4: inline 7-way replay matrix (Cases 1-7 incl. empty log with durable `head_seq > 0` and Case 7 cursor `10` vs `11`),
  colon-collision pairs `("a:b","c")` vs `("a","b:c")`, `5,000`-char equal-ends visible `V` / hidden `H` sessions &
  `U+0000` at char 101 SQLite session ID, `5,000`-char container + `5,000`-char hidden/visible source notifications,
  retained source revocation, `recipient_user_id` reassignment interception before old `'delete'`, valid vs stale
  `handoff_authorization` after job delete+prune (`job` & `notif_job`), `py_strip` 29 whitespace codepoints (`"\t"`,
  `"\tV\n"`, `"   "` + fallback), `8,192`-path `session_fork` (`{}` handoff) & `file_read` with 1 disallowed extra dir
  (retained `upsert` 0 frames, `delete`/pruned `resync_required`, narrowing `2` rows), `400 * 1e9` array byte-preserving
  `notif_job_sha256`, compact `49B` `{"handoff_authorization":true,"comment":1e140000}` exact `'job'`/`'notif_job'`,
  full `payload_handoff_truthy` & reader matrix (depth 64 vs 65 vs 1100 vs quoted 1100 `[`, `>4300`-digit int `404`,
  9 non-object top-level JSON values `[]`/`null`/`1`/`"word"`/`true`/`false`/`NaN`/`Infinity`/`-Infinity`, subnormals,
  `Infinity`/`-Infinity`/`NaN` vs `+Infinity`, surrogates, `\u0000`, escaped/duplicate/NUL-suffix keys, mixed-batch
  `created_by IS NULL`/`''`/non-empty watermark counts, `open-connector` precedence), `notif_job_approx_session`,
  `64`-project `notif_org_chunk_sha256` (Case 6 silent vs all-64 readable `resync_required`), all 14 tables `<= 4096B`,
  7d/8d watermark GC boundary, double-restore UUID fence, 6 equal-`head_seq` logical digest mutations, `execution_status_seq == 0`
  double-read & cold-split round-trip digest identity, same-second dual commits, `Last-Event-ID`, `STREAM_DISABLED` `503`,
  `heartbeat`, and `auth_revoked <= 17s`.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import statistics
import subprocess
import threading
import time
from typing import Any
from uuid import uuid4

from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
import httpx
import psycopg
import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import Engine
import uvicorn

from app.core.config import Settings, get_settings
from app.core.database import create_db_engine, create_session_local, init_database, isolated_schema_metadata
from app.core.deps import SESSION_COOKIE, Actor, get_db
from app.core.job_blobs import (
    backfill_cold_job_blobs,
    disable_and_drain_cold_job_split,
    inline_all_cold_job_blobs,
    resolve_job_body,
    set_cold_job_split_mode,
    set_job_bodies,
)
from app.core.json import dumps_json
from app.core.phase2_ddl import (
    PHASE2_TRIGGER_MANIFEST,
    has_phase2_changelog_schema,
    rotate_sync_restore_generation,
    uninstall_phase2_triggers,
)
from app.core.resource_access import (
    _load_job_payload_object_or_deny,
    grant_project_creator,
    grant_worker_creator,
    payload_handoff_truthy_py,
    require_job_access,
)
from app.core.security import hash_password, hash_token
from app.core.space_changelog import (
     BoundedEventStreamResponse,
    CURSOR_STRUCT,
    CURSOR_VERSION,
    compute_canonical_visible_digest,
    compute_scope_set_tag,
    clear_phase2_sync_caches,
    decode_db_text,
    evaluate_stream_cursor_step,
    get_internal_authorized_scope_cache,
    get_space_changelog_hub,
    get_space_digest_cache,
    load_space_acl_state,
    load_sync_snapshot_meta,
    pack_stream_cursor,
    prune_expired_space_changelog,
    sha256_utf8_hex,
    unpack_stream_cursor,
)
from app.factory import create_app
from app.models import (
    AccessToken,
    AgentPermission,
    AgentSession,
    AgentTimeline,
    Job,
    JobBlob,
    NotificationRecord,
    ProjectGrant,
    RepositoryRef,
    SessionToken,
    Space,
    SpaceMembership,
    User,
    Worker,
    WorkerGrant,
    WorkProject,
    WorkspaceBinding,
    new_id,
    utcnow,
)
from app.organization_models import (
    OrganizationObjective,
    OrganizationResponsibility,
    OrganizationSettings,
)
from app.privacy_deletion_models import SessionPrivacyTombstone
from app.core.privacy_controls import MODEL_CONTEXT_KEY, policy_scope
from app.core.settings_store import set_setting
from app.session_handoff import source_guard
from conftest import auth_headers, bootstrap_owner

API_ROOT = Path(__file__).resolve().parents[1]
_WRITE_PREFIXES = ("INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "ALTER", "DROP", "VACUUM")


# ============================================================================
# Disposable PostgreSQL 15 + SQLite 3.39+ Dual-Dialect Test Harness
# ============================================================================


def _pg_pair_usable(initdb_p: Path, pg_ctl_p: Path) -> bool:
    if not (initdb_p.exists() and pg_ctl_p.exists()):
        return False
    try:
        res = subprocess.run(
            [str(pg_ctl_p), "--version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        return res.returncode == 0
    except Exception:
        return False


def _find_pg_binaries() -> tuple[Path, Path] | None:
    win_root = Path(r"C:\Program Files\PostgreSQL")
    if win_root.exists():
        win_candidates = [win_root / "15" / "bin", *sorted(win_root.glob("*/bin"), reverse=True)]
        for cand in win_candidates:
            if _pg_pair_usable(cand / "initdb.exe", cand / "pg_ctl.exe"):
                return cand / "initdb.exe", cand / "pg_ctl.exe"

    initdb_p = shutil.which("initdb")
    pg_ctl_p = shutil.which("pg_ctl")
    if initdb_p and pg_ctl_p and _pg_pair_usable(Path(initdb_p), Path(pg_ctl_p)):
        return Path(initdb_p), Path(pg_ctl_p)

    linux_root = Path("/usr/lib/postgresql")
    if linux_root.exists():
        for cand in sorted(linux_root.glob("*/bin"), reverse=True):
            if _pg_pair_usable(cand / "initdb", cand / "pg_ctl"):
                return cand / "initdb", cand / "pg_ctl"

    return None


def _pick_free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="module")
def pg_admin_info():
    """Yield `(admin_dsn_for_psycopg, base_sqlalchemy_prefix)` backed by env URL or disposable local PG."""
    env_url = (
        os.getenv("AGENTHUB_TEST_POSTGRES_URL")
        or os.getenv("AGENTHUB_POSTGRES_TEST_URL")
        or ""
    ).strip()
    if env_url:
        norm = env_url
        if norm.startswith("postgresql://"):
            norm = "postgresql+psycopg://" + norm[len("postgresql://") :]
        raw_dsn = norm.replace("postgresql+psycopg://", "postgresql://", 1)
        base_prefix = norm.rsplit("/", 1)[0]
        yield raw_dsn, base_prefix
        return

    bins = _find_pg_binaries()
    if bins is None:
        pytest.skip(
            "PostgreSQL binaries not found and AGENTHUB_TEST_POSTGRES_URL / AGENTHUB_POSTGRES_TEST_URL not set"
        )
    initdb_exe, pg_ctl_exe = bins

    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip(
            "PostgreSQL initdb cannot run as root without AGENTHUB_TEST_POSTGRES_URL / AGENTHUB_POSTGRES_TEST_URL"
        )

    temp_base = Path(os.environ.get("TEMP") or "E:/TEMP")
    temp_base.mkdir(parents=True, exist_ok=True)
    cluster_root = temp_base / f"ah_p2_pg15_{uuid4().hex[:10]}"
    pgdata = cluster_root / "data"
    logfile = cluster_root / "postgres.log"
    cluster_root.mkdir(parents=True, exist_ok=True)

    port = _pick_free_tcp_port()
    started = False
    try:
        subprocess.run(
            [
                str(initdb_exe),
                "-D",
                str(pgdata),
                "-U",
                "postgres",
                "-E",
                "UTF8",
                "--no-locale",
                "-A",
                "trust",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=45,
        )
        conf_lines = [
            "listen_addresses = '127.0.0.1'",
            f"port = {port}",
            "max_connections = 64",
            "shared_buffers = 32MB",
            "fsync = off",
            "synchronous_commit = off",
            "full_page_writes = off",
        ]
        if os.name != "nt":
            conf_lines.append("unix_socket_directories = ''")
        with (pgdata / "postgresql.conf").open("a", encoding="utf-8") as fh:
            fh.write("\n" + "\n".join(conf_lines) + "\n")

        # CRITICAL on Windows PG 15: pass DEVNULL on stdout/stderr so pipe inheritance never hangs!
        subprocess.run(
            [str(pg_ctl_exe), "-D", str(pgdata), "-l", str(logfile), "-w", "start"],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=45,
        )
        started = True

        admin_dsn = f"postgresql://postgres@127.0.0.1:{port}/postgres"
        for _ in range(30):
            try:
                with psycopg.connect(admin_dsn, autocommit=True) as conn:
                    conn.execute("SELECT 1")
                break
            except Exception:
                time.sleep(0.1)
        yield admin_dsn, f"postgresql+psycopg://postgres@127.0.0.1:{port}"
    finally:
        if started:
            subprocess.run(
                [str(pg_ctl_exe), "-D", str(pgdata), "-m", "immediate", "-w", "stop"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
        shutil.rmtree(cluster_root, ignore_errors=True)


@contextmanager
def open_disposable_pg_url(pg_admin_info):
    admin_dsn, base_prefix = pg_admin_info
    dbname = f"p2_{uuid4().hex[:12]}"
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{dbname}" ENCODING \'UTF8\' TEMPLATE template0')
    try:
        yield f"{base_prefix}/{dbname}"
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')


@pytest.fixture(params=["sqlite", "postgresql"])
def dual_db(request: pytest.FixtureRequest, tmp_path: Path):
    dialect = request.param
    get_internal_authorized_scope_cache().clear()
    if dialect == "sqlite":
        db_file = tmp_path / f"p2_{uuid4().hex[:8]}.sqlite3"
        url = f"sqlite+pysqlite:///{db_file.as_posix()}"
        engine = create_db_engine(url)
        init_database(engine)
        SessionLocal = create_session_local(engine)
        try:
            yield dialect, url, engine, SessionLocal
        finally:
            engine.dispose()
    else:
        pg_info = request.getfixturevalue("pg_admin_info")
        with open_disposable_pg_url(pg_info) as url:
            engine = create_db_engine(url)
            init_database(engine)
            SessionLocal = create_session_local(engine)
            try:
                yield dialect, url, engine, SessionLocal
            finally:
                engine.dispose()


def _make_actor(db, space_id: str, user_id: str) -> Actor:
    user = db.get(User, user_id)
    space = db.get(Space, space_id)
    mem = db.scalar(
        select(SpaceMembership).where(
            SpaceMembership.space_id == space_id,
            SpaceMembership.user_id == user_id,
        )
    )
    assert user is not None and space is not None and mem is not None
    return Actor(
        actor_type="user",
        actor_id=user.id,
        auth_mode="cookie",
        user=user,
        space_id=space.space_id,
        space_role=mem.role,
        space=space,
        space_membership=mem,
    )


def _fetch_changelog_rows_decoded(db, space_id: str | None = None) -> list[dict[str, Any]]:
    conn = db.connection()
    where_sql = "WHERE space_id = :sp " if space_id is not None else ""
    params = {"sp": space_id} if space_id is not None else {}
    if conn.dialect.name == "sqlite":
        sql = (
            "SELECT seq, CAST(space_id AS BLOB), entity_type, CAST(entity_id AS BLOB), "
            "CAST(session_id AS BLOB), CAST(recipient_user_id AS BLOB), "
            "CAST(worker_id AS BLOB), CAST(aux_scope_id AS BLOB), "
            "scope_kind, CAST(scope_json AS BLOB), op "
            f"FROM space_changelog {where_sql}ORDER BY seq ASC"
        )
    else:
        sql = (
            "SELECT seq, space_id, entity_type, entity_id, session_id, "
            "recipient_user_id, worker_id, aux_scope_id, scope_kind, scope_json, op "
            f"FROM space_changelog {where_sql}ORDER BY seq ASC"
        )
    out = []
    for r in conn.execute(text(sql), params).all():
        sj = decode_db_text(r[9]) or ""
        out.append(
            {
                "seq": int(r[0]),
                "space_id": decode_db_text(r[1]) or "",
                "entity_type": str(r[2]),
                "entity_id": decode_db_text(r[3]) or "",
                "session_id": decode_db_text(r[4]),
                "recipient_user_id": decode_db_text(r[5]),
                "worker_id": decode_db_text(r[6]),
                "aux_scope_id": decode_db_text(r[7]),
                "scope_kind": str(r[8]),
                "scope_json": sj,
                "scope_bytes": len(sj.encode("utf-8", "surrogatepass")),
                "op": str(r[10]),
            }
        )
    return out


def _parse_sse_frames(raw_bytes: bytes) -> list[dict[str, Any]]:
    text_body = raw_bytes.decode("utf-8")
    blocks = [b for b in text_body.split("\n\n") if b.strip()]
    frames = []
    for blk in blocks:
        ev_name = "message"
        ev_id: str | None = None
        data_lines: list[str] = []
        for line in blk.split("\n"):
            if line.startswith("event:"):
                ev_name = line[len("event:") :].strip()
            elif line.startswith("id:"):
                ev_id = line[len("id:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].strip())
        frames.append(
            {
                "event": ev_name,
                "id": ev_id,
                "data": json.loads("\n".join(data_lines)) if data_lines else None,
            }
        )
    return frames


async def _stream_sse_asgi(
    app: Any,
    path_and_query: str,
    headers: dict[str, str],
    *,
    on_frame=None,
    timeout: float = 8.0,
) -> tuple[int, dict[str, str], list[dict[str, Any]]]:
    """Real-time duplex ASGI SSE collector (avoids httpx.ASGITransport full-body buffering!)."""
    path_part, _, query_part = path_and_query.partition("?")
    disconnect_evt = asyncio.Event()
    status_code = 0
    resp_headers: dict[str, str] = {}
    frames: list[dict[str, Any]] = []

    raw_hdrs = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()]

    async def _recv() -> dict[str, Any]:
        await disconnect_evt.wait()
        return {"type": "http.disconnect"}

    async def _send(msg: dict[str, Any]) -> None:
        nonlocal status_code
        if msg.get("type") == "http.response.start":
            status_code = int(msg.get("status", 0))
            for hk, hv in msg.get("headers") or []:
                resp_headers[hk.decode("latin-1").lower()] = hv.decode("latin-1")
        elif msg.get("type") == "http.response.body":
            body_bytes = msg.get("body") or b""
            if body_bytes:
                for fr in _parse_sse_frames(body_bytes):
                    frames.append(fr)
                    if on_frame is not None and on_frame(fr):
                        disconnect_evt.set()
            if not msg.get("more_body", False):
                disconnect_evt.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path_part,
        "raw_path": path_part.encode("ascii"),
        "query_string": query_part.encode("ascii"),
        "headers": raw_hdrs,
        "client": ("127.0.0.1", 51000),
        "server": ("test", 80),
    }
    await asyncio.wait_for(app(scope, _recv, _send), timeout=timeout)
    return status_code, resp_headers, frames


# ============================================================================
# Gate G2 Row 1: 0 FKs, 42 Triggers, Readiness Probes, Renames, Concurrency
# ============================================================================


def _assert_zero_publication_fks(engine: Engine) -> None:
    pub_tables = [
        "space_acl_state",
        "space_changelog",
        "space_pruned_scope_watermarks",
    ]
    with engine.connect() as conn:
        if conn.dialect.name == "sqlite":
            for tbl in pub_tables:
                fks = conn.execute(text(f"PRAGMA foreign_key_list('{tbl}')")).all()
                assert fks == [], f"Expected 0 FKs on {tbl}, got {fks}"
        else:
            pub_tables.append("space_changelog_tx_stage")
            fks = conn.execute(
                text(
                    "SELECT cls.relname, con.conname "
                    "FROM pg_constraint con "
                    "JOIN pg_class cls ON cls.oid = con.conrelid "
                    "JOIN pg_namespace ns ON ns.oid = cls.relnamespace "
                    "WHERE ns.nspname = current_schema() AND con.contype = 'f' "
                    "AND cls.relname IN ('space_acl_state', 'space_changelog', "
                    "'space_pruned_scope_watermarks', 'space_changelog_tx_stage')"
                )
            ).all()
            assert fks == [], f"Expected 0 FKs on PG publication tables, got {fks}"


def test_row1_zero_fks_on_init_and_0030_to_0031_upgrade_plus_second_boot_zero_writes(
    dual_db,
    tmp_path: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dialect, _url, engine, _SessionLocal = dual_db
    assert len(PHASE2_TRIGGER_MANIFEST) == 42
    assert has_phase2_changelog_schema(engine.connect())
    _assert_zero_publication_fks(engine)

    # Second boot must execute 0 writes (`total_changes == 0` on SQLite; unchanged settings/seq on PG)
    if dialect == "sqlite":
        with engine.connect() as conn:
            before_changes = int(conn.execute(text("SELECT total_changes()")).scalar_one())
        # Measure on single connection via init_database idempotent path
        probe_file = tmp_path / "boot_idempotent.sqlite3"
        e2 = create_db_engine(f"sqlite+pysqlite:///{probe_file.as_posix()}")
        try:
            init_database(e2)
            writes_on_second_boot: list[str] = []

            def _track_writes(_c, _cur, stmt, _p, _ctx, _m):
                s = stmt.lstrip().upper()
                if s.startswith(("INSERT", "UPDATE", "DELETE", "REPLACE")):
                    writes_on_second_boot.append(stmt)

            event.listen(e2, "before_cursor_execute", _track_writes)
            init_database(e2)
            event.remove(e2, "before_cursor_execute", _track_writes)
            assert writes_on_second_boot == [], f"Second boot wrote: {writes_on_second_boot}"
            _ = before_changes
        finally:
            e2.dispose()
    else:
        writes_pg: list[str] = []

        def _track_pg(_c, _cur, stmt, _p, _ctx, _m):
            s = stmt.lstrip().upper()
            if s.startswith(("INSERT", "UPDATE", "DELETE")):
                writes_pg.append(stmt)

        event.listen(engine, "before_cursor_execute", _track_pg)
        init_database(engine)
        event.remove(engine, "before_cursor_execute", _track_pg)
        assert writes_pg == []

    # Verify 0030 -> 0031 Alembic upgrade path also yields 0 FKs and 42 live triggers on BOTH dialects
    alembic_cfg = Config(str(API_ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(API_ROOT / "alembic"))
    if dialect == "sqlite":
        mig_file = tmp_path / "mig_0030_0031.sqlite3"
        mig_url = f"sqlite+pysqlite:///{mig_file.as_posix()}"
        monkeypatch.setenv("AGENTHUB_DATABASE_URL", mig_url)
        command.upgrade(alembic_cfg, "head")
        command.downgrade(alembic_cfg, "0030_open_adapters_and_subagents")
        mig_eng = create_db_engine(mig_url)
        try:
            with mig_eng.connect() as c:
                assert not has_phase2_changelog_schema(c)
            command.upgrade(alembic_cfg, "head")
            with mig_eng.connect() as c:
                assert has_phase2_changelog_schema(c)
            _assert_zero_publication_fks(mig_eng)
        finally:
            mig_eng.dispose()
    else:
        pg_info = request.getfixturevalue("pg_admin_info")
        with open_disposable_pg_url(pg_info) as pg_mig_url:
            monkeypatch.setenv("AGENTHUB_DATABASE_URL", pg_mig_url)
            mig_eng = create_db_engine(pg_mig_url)
            try:
                command.upgrade(alembic_cfg, "head")
                command.downgrade(alembic_cfg, "0030_open_adapters_and_subagents")
                with mig_eng.connect() as c:
                    assert not has_phase2_changelog_schema(c)
                command.upgrade(alembic_cfg, "head")
                with mig_eng.connect() as c:
                    assert has_phase2_changelog_schema(c)
                _assert_zero_publication_fks(mig_eng)
            finally:
                mig_eng.dispose()


def test_row1_negative_readiness_probes_both_dialects(dual_db) -> None:
    dialect, _url, engine, _SessionLocal = dual_db
    if dialect == "sqlite":
        with engine.begin() as conn:
            assert has_phase2_changelog_schema(conn) is True
            conn.execute(text("DROP TRIGGER trg_ah_p2_jobs_insert"))
            assert has_phase2_changelog_schema(conn) is False
        with engine.connect() as conn:
            assert has_phase2_changelog_schema(conn) is False
        init_database(engine)
        with engine.connect() as conn:
            assert has_phase2_changelog_schema(conn) is True
            conn.execute(text("DROP TABLE space_pruned_scope_watermarks"))
            assert has_phase2_changelog_schema(conn) is False
        return

    # PostgreSQL negative probe matrix: 'D', 'R', replica role, wrong-schema decoy fn, wrong tgtype, missing stage
    with engine.begin() as conn:
        assert has_phase2_changelog_schema(conn) is True
        sp = conn.begin_nested()
        conn.execute(text("ALTER TABLE jobs DISABLE TRIGGER trg_ah_p2_jobs_insert"))
        assert has_phase2_changelog_schema(conn) is False
        sp.rollback()
        assert has_phase2_changelog_schema(conn) is True

        sp = conn.begin_nested()
        conn.execute(text("ALTER TABLE jobs ENABLE REPLICA TRIGGER trg_ah_p2_jobs_insert"))
        assert has_phase2_changelog_schema(conn) is False
        sp.rollback()

        sp = conn.begin_nested()
        conn.execute(text("SET LOCAL session_replication_role = 'replica'"))
        assert has_phase2_changelog_schema(conn) is False
        sp.rollback()

        # Wrong-schema same-named function (`pronamespace` OID check!)
        sp = conn.begin_nested()
        conn.execute(text("CREATE SCHEMA decoy_p2"))
        conn.execute(
            text(
                "CREATE FUNCTION decoy_p2.fn_ah_p2_jobs() RETURNS trigger LANGUAGE plpgsql "
                "AS $$ BEGIN RETURN NULL; END; $$"
            )
        )
        conn.execute(text("DROP TRIGGER trg_ah_p2_jobs_insert ON jobs"))
        conn.execute(
            text(
                "CREATE TRIGGER trg_ah_p2_jobs_insert AFTER INSERT ON jobs "
                "FOR EACH ROW EXECUTE FUNCTION decoy_p2.fn_ah_p2_jobs()"
            )
        )
        assert has_phase2_changelog_schema(conn) is False
        sp.rollback()

        # Wrong tgtype (statement-level instead of FOR EACH ROW -> tgtype != 5)
        sp = conn.begin_nested()
        conn.execute(text("DROP TRIGGER trg_ah_p2_jobs_insert ON jobs"))
        conn.execute(
            text(
                "CREATE TRIGGER trg_ah_p2_jobs_insert AFTER INSERT ON jobs "
                "FOR EACH STATEMENT EXECUTE FUNCTION fn_ah_p2_jobs()"
            )
        )
        assert has_phase2_changelog_schema(conn) is False
        sp.rollback()

        # Missing stage table
        sp = conn.begin_nested()
        conn.execute(text("DROP TABLE space_changelog_tx_stage CASCADE"))
        assert has_phase2_changelog_schema(conn) is False
        sp.rollback()
        assert has_phase2_changelog_schema(conn) is True


def test_row1_trigger_counts_renames_savepoints_legal_user_delete_and_space_delete(dual_db) -> None:
    _dialect, _url, _engine, SessionLocal = dual_db
    now = datetime(2026, 12, 7, 1, 0, 0)

    with SessionLocal() as db:
        # Unaffiliated User INSERT & DELETE -> 0 changelog rows
        lone_u = User(
            id="usr_lone_0",
            email="lone@example.com",
            password_hash="h",
            role="operator",
            is_active=True,
            created_at=now,
        )
        db.add(lone_u)
        db.commit()
        assert _fetch_changelog_rows_decoded(db) == []
        db.delete(lone_u)
        db.commit()
        assert _fetch_changelog_rows_decoded(db) == []

        # Create k = 3 spaces and 1 user belonging to all 3 spaces
        spaces = [
            Space(space_id=f"spc_r1_{i}", name=f"S{i}", slug=f"s-{i}", created_at=now)
            for i in range(3)
        ]
        u = User(
            id="usr_k3",
            email="k3@example.com",
            password_hash="h",
            role="operator",
            is_active=True,
            created_at=now,
        )
        db.add_all([*spaces, u])
        db.flush()
        for sp in spaces:
            db.add(SpaceMembership(space_id=sp.space_id, user_id=u.id, role="owner", created_at=now))
        db.commit()

        base_count = len(_fetch_changelog_rows_decoded(db))

        # Savepoint rollback -> 0 emitted rows!
        sp_nested = db.begin_nested()
        db.add(
            Worker(
                id="wrk_rb",
                space_id="spc_r1_0",
                worker_id="w_rb",
                machine_name="RB",
                os="linux",
                token_hash="th",
                created_at=now,
                updated_at=now,
            )
        )
        db.flush()
        sp_nested.rollback()
        db.commit()
        assert len(_fetch_changelog_rows_decoded(db)) == base_count

        # User non-ACL update (email) -> 0 rows; User role update across k=3 spaces -> exact 3 'acl' rows!
        db.execute(text("UPDATE users SET email = 'k3-new@example.com' WHERE id = 'usr_k3'"))
        db.commit()
        assert len(_fetch_changelog_rows_decoded(db)) == base_count

        epochs_before = {
            sp.space_id: load_space_acl_state(db, sp.space_id).acl_epoch for sp in spaces
        }
        db.execute(text("UPDATE users SET role = 'admin' WHERE id = 'usr_k3'"))
        db.commit()
        rows_after_role = _fetch_changelog_rows_decoded(db)[base_count:]
        assert [(r["space_id"], r["scope_kind"], r["op"]) for r in rows_after_role] == [
            ("spc_r1_0", "acl", "upsert"),
            ("spc_r1_1", "acl", "upsert"),
            ("spc_r1_2", "acl", "upsert"),
        ]
        for sp in spaces:
            assert load_space_acl_state(db, sp.space_id).acl_epoch == epochs_before[sp.space_id] + 1

        # Legal k-space user delete: DELETE FROM space_memberships THEN DELETE FROM users -> exact k=3 rows, 0 duplicates!
        mark = len(_fetch_changelog_rows_decoded(db))
        db.execute(text("DELETE FROM space_memberships WHERE user_id = 'usr_k3'"))
        db.execute(text("DELETE FROM users WHERE id = 'usr_k3'"))
        db.commit()
        del_rows = _fetch_changelog_rows_decoded(db)[mark:]
        assert [(r["space_id"], r["entity_type"], r["scope_kind"]) for r in del_rows] == [
            ("spc_r1_0", "acl", "acl"),
            ("spc_r1_1", "acl", "acl"),
            ("spc_r1_2", "acl", "acl"),
        ]

        # Seed owner + worker + session in spc_r1_0 to test Job & Notification renames, hybrid root move, & 0-row updates
        u_own = User(
            id="usr_own0",
            email="own0@example.com",
            password_hash="h",
            role="admin",
            is_active=True,
            created_at=now,
        )
        db.add(u_own)
        db.flush()
        db.add(SpaceMembership(space_id="spc_r1_0", user_id=u_own.id, role="owner", created_at=now))
        w = Worker(
            id="wrk_r1_0",
            space_id="spc_r1_0",
            worker_id="w_r1_0",
            machine_name="M",
            os="linux",
            token_hash="th",
            status="online",
            last_heartbeat_at=now,
            created_at=now,
            updated_at=now,
        )
        s = AgentSession(
            id="ses_r1_0",
            space_id="spc_r1_0",
            session_id="sid_r1_0",
            worker_id="w_r1_0",
            backend="codex",
            workspace_root="/repo/a",
            project_name="a",
            runtime_session_ref="r",
            created_at=now,
            updated_at=now,
        )
        db.add_all([w, s])
        db.commit()

        # Worker heartbeat-only update & silent row lock -> 0 changelog rows
        mark = len(_fetch_changelog_rows_decoded(db, "spc_r1_0"))
        db.execute(
            text("UPDATE workers SET last_heartbeat_at = :hb, updated_at = :hb WHERE id = 'wrk_r1_0'"),
            {"hb": now + timedelta(seconds=15)},
        )
        db.execute(text("UPDATE agent_sessions SET id = id WHERE id = 'ses_r1_0'"))
        db.commit()
        assert len(_fetch_changelog_rows_decoded(db, "spc_r1_0")) == mark

        # Exact job INSERT (1), same-domain UPDATE (1), same-PK job_id rename 'before' -> 'after' (2: delete + upsert)
        j_exact = Job(
            id="jrow_exact",
            space_id="spc_r1_0",
            job_id="job_exact_before",
            kind="file_read",
            worker_id="w_r1_0",
            payload_json=json.dumps({"workspace_root": "/repo/a", "path": "x.txt"}),
            created_by=u_own.id,
            created_at=now,
            updated_at=now,
        )
        db.add(j_exact)
        db.commit()
        r_ins = _fetch_changelog_rows_decoded(db, "spc_r1_0")[mark:]
        assert len(r_ins) == 1 and r_ins[0]["scope_kind"] == "job" and r_ins[0]["op"] == "upsert"

        # Pure storage cold/hot rewrite (cold_mask & body_version change, logical_revision & auth identity unchanged) -> 0 rows!
        mark = len(_fetch_changelog_rows_decoded(db, "spc_r1_0"))
        db.execute(
            text("UPDATE jobs SET cold_mask = 2, body_version = body_version + 1 WHERE id = 'jrow_exact'")
        )
        db.commit()
        assert len(_fetch_changelog_rows_decoded(db, "spc_r1_0")) == mark

        # Hybrid inline payload.workspace_root change (/repo/a -> /repo/b) with logical_revision unchanged -> 2 rows!
        db.execute(
            text("UPDATE jobs SET payload_json = :p WHERE id = 'jrow_exact'"),
            {"p": json.dumps({"workspace_root": "/repo/b", "path": "x.txt"})},
        )
        db.commit()
        r_root = _fetch_changelog_rows_decoded(db, "spc_r1_0")[mark:]
        assert [(x["entity_id"], x["op"]) for x in r_root] == [
            ("job_exact_before", "delete"),
            ("job_exact_before", "upsert"),
        ]

        # Same-PK job_id rename 'job_exact_before' -> 'job_exact_after' -> 2 ordered rows!
        mark = len(_fetch_changelog_rows_decoded(db, "spc_r1_0"))
        db.execute(
            text("UPDATE jobs SET job_id = 'job_exact_after' WHERE id = 'jrow_exact'")
        )
        db.commit()
        r_jren = _fetch_changelog_rows_decoded(db, "spc_r1_0")[mark:]
        assert [(x["entity_id"], x["scope_kind"], x["op"]) for x in r_jren] == [
            ("job_exact_before", "job", "delete"),
            ("job_exact_after", "job", "upsert"),
        ]

        # Physically cold-split job (`JobBlob` persisted in `job_blobs` with FK enforcement enabled)
        # PK-preserving `job_id` rename 'job_cold_before' -> 'job_cold_after' -> 0 FK errors, cascades
        # `job_blobs.job_id` to 'job_cold_after', and emits exact ordered ('delete', 'before') + ('upsert', 'after')!
        if _dialect == "sqlite":
            assert int(db.execute(text("PRAGMA foreign_keys")).scalar_one()) == 1
        cold_full_payload = json.dumps(
            {"workspace_root": "/repo/a", "path": "big.txt", "handoff_context": "C" * 6000}
        )
        cold_hot_stub = json.dumps({"workspace_root": "/repo/a", "path": "big.txt"})
        cold_full_result = "R" * 6000
        j_cold_ren = Job(
            id="jrow_cold_ren",
            space_id="spc_r1_0",
            job_id="job_cold_before",
            kind="file_read",
            worker_id="w_r1_0",
            workspace_root="/repo/a",
            payload_json=cold_hot_stub,
            result_text=None,
            cold_mask=3,
            body_version=1,
            logical_revision=1,
            created_by=u_own.id,
            created_at=now,
            updated_at=now,
        )
        db.add(j_cold_ren)
        db.flush()
        db.add(
            JobBlob(
                job_id="job_cold_before",
                space_id="spc_r1_0",
                payload_json=cold_full_payload,
                result_text=cold_full_result,
                error_text=None,
                byte_length=len(cold_full_payload) + len(cold_full_result),
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()
        assert db.get(JobBlob, "job_cold_before") is not None

        mark = len(_fetch_changelog_rows_decoded(db, "spc_r1_0"))
        db.execute(
            text("UPDATE jobs SET job_id = 'job_cold_after' WHERE id = 'jrow_cold_ren'")
        )
        db.commit()
        db.expire_all()

        r_cold_ren = _fetch_changelog_rows_decoded(db, "spc_r1_0")[mark:]
        assert [(x["entity_id"], x["scope_kind"], x["op"]) for x in r_cold_ren] == [
            ("job_cold_before", "job", "delete"),
            ("job_cold_after", "job", "upsert"),
        ]
        blob_ids_after = db.scalars(
            select(JobBlob.job_id).where(JobBlob.space_id == "spc_r1_0")
        ).all()
        assert blob_ids_after == ["job_cold_after"]
        reloaded_cold_job = db.get(Job, "jrow_cold_ren")
        assert reloaded_cold_job is not None and reloaded_cold_job.job_id == "job_cold_after"
        hyd_p, hyd_r, _ = resolve_job_body(db, reloaded_cold_job)
        assert hyd_p == cold_full_payload and hyd_r == cold_full_result

        # Approx job same-PK job_id rename 'job_approx_before' -> 'job_approx_after' -> 2 ordered rows!
        j_approx = Job(
            id="jrow_approx",
            space_id="spc_r1_0",
            job_id="job_approx_before",
            kind="file_read",
            worker_id="w_r1_0",
            workspace_root="/repo/a",
            payload_json='{"path":"x.txt","comment":"a\\u0000b"}',
            created_by=u_own.id,
            created_at=now,
            updated_at=now,
        )
        db.add(j_approx)
        db.commit()
        mark = len(_fetch_changelog_rows_decoded(db, "spc_r1_0"))
        db.execute(
            text("UPDATE jobs SET job_id = 'job_approx_after' WHERE id = 'jrow_approx'")
        )
        db.commit()
        r_jaren = _fetch_changelog_rows_decoded(db, "spc_r1_0")[mark:]
        assert [(x["entity_id"], x["scope_kind"], x["op"]) for x in r_jaren] == [
            ("job_approx_before", "job_approx_root", "delete"),
            ("job_approx_after", "job_approx_root", "upsert"),
        ]

        # Notification exact & approx same-PK notification_id rename 'before' -> 'after' -> 2 ordered rows each!
        n_exact = NotificationRecord(
            id="nrow_exact",
            notification_id="ntf_exact_before",
            space_id="spc_r1_0",
            recipient_user_id=u_own.id,
            transition_key="tk_ex",
            notification_type="completion",
            source_type="job",
            source_id="job_exact_after",
            session_id="sid_r1_0",
            title="T",
            body="B",
            created_at=now,
            updated_at=now,
        )
        n_approx = NotificationRecord(
            id="nrow_approx",
            notification_id="ntf_approx_before",
            space_id="spc_r1_0",
            recipient_user_id=u_own.id,
            transition_key="tk_ap",
            notification_type="completion",
            source_type="job",
            source_id="job_approx_after",
            session_id="sid_r1_0",
            title="T",
            body="B",
            created_at=now,
            updated_at=now,
        )
        db.add_all([n_exact, n_approx])
        db.commit()

        mark = len(_fetch_changelog_rows_decoded(db, "spc_r1_0"))
        db.execute(
            text("UPDATE notification_records SET notification_id = 'ntf_exact_after' WHERE id = 'nrow_exact'")
        )
        db.commit()
        r_nren = _fetch_changelog_rows_decoded(db, "spc_r1_0")[mark:]
        assert [(x["entity_id"], x["scope_kind"], x["op"]) for x in r_nren] == [
            ("ntf_exact_before", "notif_job", "delete"),
            ("ntf_exact_after", "notif_job", "upsert"),
        ]

        mark = len(_fetch_changelog_rows_decoded(db, "spc_r1_0"))
        db.execute(
            text("UPDATE notification_records SET notification_id = 'ntf_approx_after' WHERE id = 'nrow_approx'")
        )
        db.commit()
        r_naren = _fetch_changelog_rows_decoded(db, "spc_r1_0")[mark:]
        assert [(x["entity_id"], x["scope_kind"], x["op"]) for x in r_naren] == [
            ("ntf_approx_before", "notif_job_approx_root", "delete"),
            ("ntf_approx_after", "notif_job_approx_root", "upsert"),
        ]

        # Pre-prune head_seq == MAX(seq); after 100% prune, head_seq > 0 persists; terminal DELETE FROM spaces has 0 FK error!
        all_sp0 = _fetch_changelog_rows_decoded(db, "spc_r1_0")
        st0 = load_space_acl_state(db, "spc_r1_0")
        assert st0.head_seq == max(x["seq"] for x in all_sp0) and st0.head_seq > 0

        prune_expired_space_changelog(db, prune_through_seq=st0.head_seq + 100, now=now)
        assert _fetch_changelog_rows_decoded(db, "spc_r1_0") == []
        st0_after = load_space_acl_state(db, "spc_r1_0")
        assert st0_after.head_seq == st0.head_seq and st0_after.pruned_through_seq >= st0.head_seq

        # Terminal DELETE FROM spaces spc_r1_2 (with published history) succeeds with 0 FK errors
        db.execute(text("DELETE FROM spaces WHERE space_id = 'spc_r1_2'"))
        db.commit()


def test_row1_postgres_commit_order_matches_seq_and_zero_deadlocks(pg_admin_info) -> None:
    now = datetime(2026, 12, 7, 2, 0, 0)
    with open_disposable_pg_url(pg_admin_info) as pg_url:
        engine = create_db_engine(pg_url)
        init_database(engine)
        SessionLocal = create_session_local(engine)
        try:
            with SessionLocal() as db:
                for i in range(4):
                    db.add(Space(space_id=f"spc_pgc_{i}", name=f"C{i}", slug=f"c-{i}", created_at=now))
                u = User(
                    id="usr_pgc",
                    email="pgc@example.com",
                    password_hash="h",
                    role="operator",
                    is_active=True,
                    created_at=now,
                )
                db.add(u)
                db.flush()
                for i in range(4):
                    db.add(SpaceMembership(space_id=f"spc_pgc_{i}", user_id=u.id, role="owner", created_at=now))
                db.commit()

            # 1) TxA inserts into stage FIRST, TxB inserts into stage SECOND, TxB commits FIRST, TxA commits SECOND
            # -> seq(TxB) MUST be strictly less than seq(TxA)!
            tx_a_staged = threading.Event()
            tx_b_committed = threading.Event()
            errors: list[Exception] = []

            def _worker_a():
                try:
                    with SessionLocal() as dba:
                        dba.add(
                            Worker(
                                id="wrk_tx_a",
                                space_id="spc_pgc_0",
                                worker_id="w_tx_a",
                                machine_name="A",
                                os="linux",
                                token_hash="a",
                                created_at=now,
                                updated_at=now,
                            )
                        )
                        dba.flush()
                        tx_a_staged.set()
                        assert tx_b_committed.wait(timeout=10)
                        dba.commit()
                except Exception as exc:
                    errors.append(exc)

            def _worker_b():
                try:
                    assert tx_a_staged.wait(timeout=10)
                    with SessionLocal() as dbb:
                        dbb.add(
                            Worker(
                                id="wrk_tx_b",
                                space_id="spc_pgc_0",
                                worker_id="w_tx_b",
                                machine_name="B",
                                os="linux",
                                token_hash="b",
                                created_at=now,
                                updated_at=now,
                            )
                        )
                        dbb.flush()
                        dbb.commit()
                        tx_b_committed.set()
                except Exception as exc:
                    errors.append(exc)

            ta = threading.Thread(target=_worker_a)
            tb = threading.Thread(target=_worker_b)
            ta.start()
            tb.start()
            ta.join(timeout=15)
            tb.join(timeout=15)
            assert errors == []

            with SessionLocal() as db:
                rows = _fetch_changelog_rows_decoded(db, "spc_pgc_0")
                by_eid = {r["entity_id"]: r["seq"] for r in rows if r["entity_type"] == "worker"}
                assert by_eid["w_tx_b"] < by_eid["w_tx_a"]

            # 2) Concurrent user.role fanout vs space membership+space delete + publisher flushes vs pruner -> 0 deadlocks!
            conc_errors: list[Exception] = []

            def _fanout_loop():
                try:
                    for idx in range(12):
                        with SessionLocal() as dbf:
                            dbf.execute(
                                text("UPDATE users SET role = :r WHERE id = 'usr_pgc'"),
                                {"r": "admin" if idx % 2 == 0 else "operator"},
                            )
                            dbf.commit()
                except Exception as exc:
                    conc_errors.append(exc)

            def _delete_space_s3():
                try:
                    time.sleep(0.02)
                    with SessionLocal() as dbd:
                        dbd.execute(text("DELETE FROM space_memberships WHERE space_id = 'spc_pgc_3'"))
                        dbd.execute(text("DELETE FROM spaces WHERE space_id = 'spc_pgc_3'"))
                        dbd.commit()
                except Exception as exc:
                    conc_errors.append(exc)

            def _writer_and_pruner():
                try:
                    for idx in range(15):
                        with SessionLocal() as dbw:
                            dbw.add(
                                Worker(
                                    id=f"wrk_loop_{idx}",
                                    space_id="spc_pgc_1",
                                    worker_id=f"w_loop_{idx}",
                                    machine_name="L",
                                    os="linux",
                                    token_hash="h",
                                    created_at=now - timedelta(days=10),
                                    updated_at=now - timedelta(days=10),
                                )
                            )
                            dbw.commit()
                            # Backdate changelog row so pruner exercises lock (2147483001, 1) concurrently
                            dbw.execute(
                                text("UPDATE space_changelog SET created_at = :old WHERE entity_id = :eid"),
                                {"old": now - timedelta(days=9), "eid": f"w_loop_{idx}"},
                            )
                            dbw.commit()
                        with SessionLocal() as dbp:
                            prune_expired_space_changelog(dbp, now=now)
                except Exception as exc:
                    conc_errors.append(exc)

            with ThreadPoolExecutor(max_workers=4) as pool:
                futs = [
                    pool.submit(_fanout_loop),
                    pool.submit(_delete_space_s3),
                    pool.submit(_writer_and_pruner),
                ]
                for f in futs:
                    f.result(timeout=30)
            assert conc_errors == [], f"Unexpected PG concurrency errors: {conc_errors}"
        finally:
            engine.dispose()


# ============================================================================
# Gate G2 Row 2: Read-Only Fixtures (`0` DML), Snapshot Order, & Zero Idle Conn
# ============================================================================


def _open_strict_ro_sqlite_engine(db_path: Path) -> Engine:
    ro_uri = f"file:{db_path.as_posix()}?mode=ro"

    def _creator():
        conn = sqlite3.connect(ro_uri, uri=True, check_same_thread=False)
        conn.execute("PRAGMA query_only = ON")
        return conn

    return create_engine("sqlite+pysqlite://", creator=_creator, future=True)


def test_row2_pre0031_and_0031_readonly_zero_dml_and_pre_first_sql_snapshot(
    tmp_path: Path,
) -> None:
    now = utcnow().replace(microsecond=0) - timedelta(minutes=10)
    raw_cookie = "ahs_p2_ro_cookie"
    raw_first_pat = "ahp_p2_ro_first_use_pat"
    raw_used_pat = "ahp_p2_ro_repeat_pat"

    for variant in ("pre0031", "0031"):
        db_file = tmp_path / f"ro_{variant}.sqlite3"
        rw_eng = create_db_engine(f"sqlite+pysqlite:///{db_file.as_posix()}")
        init_database(rw_eng)
        RWLocal = create_session_local(rw_eng)
        with RWLocal() as db:
            sp = Space(space_id="spc_ro_p2", name="RO", slug="ro-p2", created_at=now)
            u = User(
                id="usr_ro_p2",
                email="ro-p2@example.com",
                password_hash=hash_password("Correct Horse Battery Staple 42"),
                role="admin",
                is_active=True,
                created_at=now,
            )
            db.add_all([sp, u])
            db.flush()
            db.add_all(
                [
                    SpaceMembership(space_id=sp.space_id, user_id=u.id, role="owner", created_at=now),
                    SessionToken(
                        id="stk_ro_p2",
                        user_id=u.id,
                        token_hash=hash_token(raw_cookie),
                        csrf_hash=hash_token("csrf_ro_p2"),
                        created_at=now,
                    ),
                    AccessToken(
                        id="atk_first",
                        user_id=u.id,
                        space_id=sp.space_id,
                        name="FirstPAT",
                        token_hash=hash_token(raw_first_pat),
                        last_used_at=None,
                        created_at=now,
                    ),
                    AccessToken(
                        id="atk_used",
                        user_id=u.id,
                        space_id=sp.space_id,
                        name="UsedPAT",
                        token_hash=hash_token(raw_used_pat),
                        last_used_at=now - timedelta(hours=2),
                        created_at=now,
                    ),
                    Worker(
                        id="wrk_ro_p2",
                        space_id=sp.space_id,
                        worker_id="w_ro_p2",
                        machine_name="M",
                        os="linux",
                        token_hash="th",
                        status="online",
                        created_at=now,
                        updated_at=now,
                    ),
                    AgentSession(
                        id="ses_ro_p2",
                        space_id=sp.space_id,
                        session_id="sid_ro_p2",
                        worker_id="w_ro_p2",
                        backend="codex",
                        workspace_root="/ro",
                        project_name="ro",
                        runtime_session_ref="r",
                        created_at=now,
                        updated_at=now,
                    ),
                    Job(
                        id="job_ro_p2",
                        space_id=sp.space_id,
                        job_id="jid_ro_p2",
                        kind="session_input",
                        target_session_id="sid_ro_p2",
                        worker_id="w_ro_p2",
                        payload_json='{"prompt":"hi"}',
                        result_text="ok",
                        created_by=u.id,
                        created_at=now,
                        updated_at=now,
                    ),
                ]
            )
            db.flush()
            w_ro = db.get(Worker, "wrk_ro_p2")
            assert w_ro is not None
            grant_worker_creator(db, w_ro, u.id)
            db.commit()

        if variant == "pre0031":
            with rw_eng.begin() as conn:
                uninstall_phase2_triggers(conn)
                conn.execute(text("DROP TABLE IF EXISTS job_blobs"))
                conn.execute(text("DROP TABLE IF EXISTS space_pruned_scope_watermarks"))
                conn.execute(text("DROP TABLE IF EXISTS space_changelog"))
                conn.execute(text("DROP TABLE IF EXISTS space_acl_state"))
                conn.execute(text("ALTER TABLE jobs DROP COLUMN cold_mask"))
                conn.execute(text("ALTER TABLE jobs DROP COLUMN body_version"))
                conn.execute(text("ALTER TABLE jobs DROP COLUMN logical_revision"))
                conn.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
        else:
            with rw_eng.begin() as conn:
                conn.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
        rw_eng.dispose()

        ro_eng = _open_strict_ro_sqlite_engine(db_file)
        ROLocal = create_session_local(ro_eng)
        app = create_app(
            Settings(
                database_url=f"sqlite+pysqlite:///{(tmp_path / 'unused.db').as_posix()}",
                cookie_secure=False,
                rate_limit_enabled=False,
            )
        )
        # Swap app engine + SessionLocal directly to strict mode=ro engine without running init_database!
        app.state.db_engine.dispose()
        app.state.db_engine = ro_eng
        app.state.SessionLocal = ROLocal

        def _override_ro_db():
            db = ROLocal()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = _override_ro_db

        sql_by_conn: dict[int, list[str]] = {}
        write_sql: list[str] = []

        def _on_exec(conn, _cur, stmt, _params, _ctx, _many):
            clean = stmt.lstrip()
            sql_by_conn.setdefault(id(conn.connection.dbapi_connection), []).append(clean)
            if clean.upper().startswith(_WRITE_PREFIXES):
                write_sql.append(clean)

        event.listen(ro_eng, "before_cursor_execute", _on_exec)
        try:
            with TestClient(app, raise_server_exceptions=True) as tc:
                cookie_hdrs = {
                    "Cookie": f"{SESSION_COOKIE}={raw_cookie}",
                    "X-AgentHub-Space": "spc_ro_p2",
                }
                first_pat_hdrs = {
                    "Authorization": f"Bearer {raw_first_pat}",
                    "X-AgentHub-Space": "spc_ro_p2",
                }
                used_pat_hdrs = {
                    "Authorization": f"Bearer {raw_used_pat}",
                    "X-AgentHub-Space": "spc_ro_p2",
                }

                for auth_hdrs in (cookie_hdrs, first_pat_hdrs, used_pat_hdrs):
                    sql_by_conn.clear()
                    r_inb = tc.get("/api/sync/inbox", headers=auth_hdrs)
                    assert r_inb.status_code == 200
                    assert r_inb.headers.get("cache-control") == "no-store"
                    # Find the connection that served /api/sync/inbox (the one querying session_tokens/access_tokens)
                    req_seqs = [
                        seq
                        for seq in sql_by_conn.values()
                        if any("session_tokens" in s or "access_tokens" in s for s in seq)
                    ]
                    assert req_seqs, f"Expected auth query in {sql_by_conn}"
                    # First SQL statement on request connection MUST be BEGIN (consistent read-only snapshot before auth!)
                    assert req_seqs[0][0].upper() == "BEGIN", f"First SQL was {req_seqs[0][0]!r}"
                    body = r_inb.json()
                    if variant == "pre0031":
                        assert body["acl_token"] == ""
                        assert body["stream_cursor"] == ""
                        assert body["authorized_session_ids_omitted"] is False
                        assert body["authorized_session_ids"] == ["sid_ro_p2"]
                    else:
                        assert body["acl_token"].startswith("at2_") and len(body["acl_token"]) == 44
                        assert len(body["stream_cursor"]) == 248
                        # Token-hit inbox call omits authorized_session_ids with 0 DML!
                        r_hit = tc.get(
                            "/api/sync/inbox",
                            params={"known_acl_token": body["acl_token"]},
                            headers=auth_hdrs,
                        )
                        assert r_hit.status_code == 200
                        assert r_hit.headers.get("cache-control") == "no-store"
                        hit_json = r_hit.json()
                        assert hit_json["authorized_session_ids_omitted"] is True
                        assert hit_json["authorized_session_ids"] is None

                    for sub_path in (
                        "/api/sync/session/sid_ro_p2",
                        "/api/sync/status",
                        "/api/sync/permissions",
                    ):
                        resp = tc.get(sub_path, headers=auth_hdrs)
                        assert resp.status_code == 200
                        assert resp.headers.get("cache-control") == "no-store"

                # Test /api/sync/stream on strict read-only DB
                if variant == "pre0031":
                    r_st = tc.get("/api/sync/stream?space_id=spc_ro_p2", headers=first_pat_hdrs)
                    assert r_st.status_code == 503
                    assert r_st.headers.get("cache-control") == "no-store"
                else:
                    async def _probe_ro_stream():
                        app.state.sync_stream_heartbeat_interval_seconds = 0.08
                        app.state.sync_stream_poll_interval_seconds = 0.04
                        st_code, st_hdrs, st_frames = await _stream_sse_asgi(
                            app,
                            "/api/sync/stream?space_id=spc_ro_p2",
                            first_pat_hdrs,
                            on_frame=lambda fr: fr["event"] == "ready",
                        )
                        assert st_code == 200
                        assert st_hdrs.get("cache-control") == "no-store"
                        assert st_frames and st_frames[0]["event"] == "ready"
                        assert len(st_frames[0]["id"]) == 248

                    asyncio.run(_probe_ro_stream())

                assert write_sql == [], f"Expected 0 DML on {variant} RO DB, got {write_sql}"
        finally:
            event.remove(ro_eng, "before_cursor_execute", _on_exec)
            ro_eng.dispose()


def test_row2_postgres_pre_first_sql_repeatable_read_readonly_snapshot(
    pg_admin_info,
) -> None:
    # Verify on PostgreSQL 15 that the VERY FIRST SQL statement in /api/sync/inbox is
    # `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY`!
    with open_disposable_pg_url(pg_admin_info) as pg_url:
        pg_app = create_app(
            Settings(
                database_url=pg_url,
                bootstrap_token="bootstrap-test-token",
                cookie_secure=False,
                rate_limit_enabled=False,
            )
        )
        try:
            with TestClient(pg_app) as pg_tc:
                own = bootstrap_owner(pg_tc, "pg-snap@example.com")
                hdrs = auth_headers(own)
                pg_by_conn: dict[int, list[str]] = {}

                def _on_pg(c, _cur, stmt, _p, _ctx, _m):
                    pg_by_conn.setdefault(id(c.connection.dbapi_connection), []).append(" ".join(stmt.split()))

                event.listen(pg_app.state.db_engine, "before_cursor_execute", _on_pg)
                res = pg_tc.get("/api/sync/inbox", headers=hdrs)
                event.remove(pg_app.state.db_engine, "before_cursor_execute", _on_pg)
                assert res.status_code == 200
                pg_req_seqs = [
                    seq for seq in pg_by_conn.values() if any("session_tokens" in s for s in seq)
                ]
                assert pg_req_seqs
                assert pg_req_seqs[0][0] == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
        finally:
            pg_app.state.db_engine.dispose()


def test_row2_zero_held_connections_during_idle_slow_and_disconnected_sse_with_50_writes(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "wal_sse_stress.sqlite3"
    app = create_app(
        Settings(
            database_url=f"sqlite+pysqlite:///{db_file.as_posix()}",
            bootstrap_token="bootstrap-test-token",
            cookie_secure=False,
            rate_limit_enabled=False,
        )
    )
    app.state.sync_stream_poll_interval_seconds = 0.25
    app.state.sync_stream_heartbeat_interval_seconds = 5.0
    app.state.sync_stream_send_timeout_seconds = 0.35
    hub = get_space_changelog_hub()

    try:
        with TestClient(app) as tc:
            owner = bootstrap_owner(tc, "sse-wal@example.com")
            hdrs = auth_headers(owner)
            space_id = owner["space"]["space_id"]
            cookie_val = tc.cookies.get(SESSION_COOKIE)
            assert cookie_val
            sse_headers = [
                (b"cookie", f"{SESSION_COOKIE}={cookie_val}".encode()),
            ]

        engine: Engine = app.state.db_engine
        SessionLocal = app.state.SessionLocal

        with SessionLocal() as db:
            db.add(
                Worker(
                    id="wrk_wal_1",
                    space_id=space_id,
                    worker_id="w_wal_1",
                    machine_name="W",
                    os="linux",
                    token_hash="th",
                )
            )
            db.add(
                AgentSession(
                    id="ses_wal_1",
                    space_id=space_id,
                    session_id="sid_wal_1",
                    worker_id="w_wal_1",
                    backend="codex",
                    workspace_root="/wal",
                    project_name="wal",
                    runtime_session_ref="r",
                )
            )
            db.commit()

        async def _run_concurrent_sse_and_writes() -> None:
            idle_ready = asyncio.Event()
            stop_idle = asyncio.Event()
            slow_blocked = asyncio.Event()

            # 1) Active idle SSE client
            async def _idle_sse_client():
                q_in: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

                async def _recv():
                    await stop_idle.wait()
                    return {"type": "http.disconnect"}

                async def _send(msg: dict[str, Any]):
                    if msg.get("type") == "http.response.body" and msg.get("body"):
                        frames = _parse_sse_frames(msg["body"])
                        if any(f["event"] == "ready" for f in frames):
                            idle_ready.set()
                    await q_in.put(msg)

                scope = {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": "GET",
                    "scheme": "http",
                    "path": "/api/sync/stream",
                    "raw_path": b"/api/sync/stream",
                    "query_string": f"space_id={space_id}".encode(),
                    "headers": sse_headers,
                    "client": ("127.0.0.1", 50001),
                    "server": ("test", 80),
                }
                await app(scope, _recv, _send)

            # 2) Slow-sending stalled SSE client (stalls on body send -> cleaned up by send_timeout_seconds!)
            async def _slow_stalled_sse_client():
                never = asyncio.Event()

                async def _recv():
                    await never.wait()
                    return {"type": "http.disconnect"}

                async def _send(msg: dict[str, Any]):
                    if msg.get("type") == "http.response.body":
                        slow_blocked.set()
                        await asyncio.sleep(2.0)  # Exceeds 0.35s send_timeout_seconds!

                scope = {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": "GET",
                    "scheme": "http",
                    "path": "/api/sync/stream",
                    "raw_path": b"/api/sync/stream",
                    "query_string": f"space_id={space_id}".encode(),
                    "headers": sse_headers,
                    "client": ("127.0.0.1", 50002),
                    "server": ("test", 80),
                }
                await app(scope, _recv, _send)

            # 3) Immediately-disconnecting SSE client
            async def _disconnected_sse_client():
                sent_start = False

                async def _recv():
                    nonlocal sent_start
                    if not sent_start:
                        await asyncio.sleep(0.02)
                    return {"type": "http.disconnect"}

                async def _send(msg: dict[str, Any]):
                    nonlocal sent_start
                    if msg.get("type") == "http.response.start":
                        sent_start = True

                scope = {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": "GET",
                    "scheme": "http",
                    "path": "/api/sync/stream",
                    "raw_path": b"/api/sync/stream",
                    "query_string": f"space_id={space_id}".encode(),
                    "headers": sse_headers,
                    "client": ("127.0.0.1", 50003),
                    "server": ("test", 80),
                }
                await app(scope, _recv, _send)

            t_idle = asyncio.create_task(_idle_sse_client())
            t_slow = asyncio.create_task(_slow_stalled_sse_client())
            t_disc = asyncio.create_task(_disconnected_sse_client())

            await asyncio.wait_for(idle_ready.wait(), timeout=5.0)
            await asyncio.wait_for(slow_blocked.wait(), timeout=5.0)
            await asyncio.wait_for(t_disc, timeout=5.0)

            # While idle stream is sleeping AND slow stream is stalled inside send(), checkedout MUST be 0!
            await asyncio.sleep(0.05)
            assert engine.pool.checkedout() == 0

            # Run 50 sequential write transactions from background thread while streams are mounted
            def _do_50_writes_and_checkpoint() -> tuple[int, float, tuple[Any, ...]]:
                busy_errors = 0
                latencies_ms: list[float] = []
                for idx in range(50):
                    t0 = time.perf_counter()
                    try:
                        with SessionLocal() as wdb:
                            wdb.add(
                                AgentTimeline(
                                    space_id=space_id,
                                    session_id="sid_wal_1",
                                    seq=idx + 1,
                                    item_type="assistant_message",
                                    role="assistant",
                                    text=f"msg {idx}",
                                )
                            )
                            wdb.commit()
                    except Exception as exc:
                        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                            busy_errors += 1
                        else:
                            raise
                    latencies_ms.append((time.perf_counter() - t0) * 1000.0)

                latencies_ms.sort()
                p95_idx = min(len(latencies_ms) - 1, int(len(latencies_ms) * 0.95))
                p95_ms = latencies_ms[p95_idx]

                with engine.connect() as cconn:
                    ckpt = tuple(cconn.execute(text("PRAGMA wal_checkpoint(TRUNCATE)")).first() or ())
                return busy_errors, p95_ms, ckpt

            loop = asyncio.get_running_loop()
            busy_cnt, p95_ms, ckpt_row = await loop.run_in_executor(None, _do_50_writes_and_checkpoint)
            assert busy_cnt == 0
            assert p95_ms <= 50.0, f"Write p95 {p95_ms:.2f}ms exceeded 50ms"
            assert len(ckpt_row) == 3 and int(ckpt_row[0]) == 0, f"WAL checkpoint blocked: {ckpt_row}"

            # Stalled slow reader MUST finish and unregister itself via send_timeout_seconds (`0` leaks!)
            await asyncio.wait_for(t_slow, timeout=5.0)
            stop_idle.set()
            await asyncio.wait_for(t_idle, timeout=5.0)
            assert hub.active_waiter_count == 0
            assert engine.pool.checkedout() == 0

        asyncio.run(_run_concurrent_sse_and_writes())
    finally:
        app.state.db_engine.dispose()


def test_row2_early_disconnect_before_first_body_iteration_leaks_zero_waiters(
    tmp_path: Path,
) -> None:
    """Client sending `http.disconnect` during/right after `http.response.start` (before `body_iterator.__anext__()`) must leave 0 waiters and 0 connections."""
    db_file = tmp_path / "sse_early_disc.sqlite3"
    app = create_app(
        Settings(
            database_url=f"sqlite+pysqlite:///{db_file.as_posix()}",
            bootstrap_token="bootstrap-test-token",
            cookie_secure=False,
            rate_limit_enabled=False,
        )
    )
    hub = get_space_changelog_hub()
    engine: Engine = app.state.db_engine

    try:
        with TestClient(app) as tc:
            owner = bootstrap_owner(tc, "sse-early-disc@example.com")
            space_id = owner["space"]["space_id"]
            cookie_val = tc.cookies.get(SESSION_COOKIE)
            assert cookie_val
            sse_headers = [(b"cookie", f"{SESSION_COOKIE}={cookie_val}".encode())]

        assert hub.active_waiter_count == 0
        assert engine.pool.checkedout() == 0

        async def _probe_early_disconnect() -> None:
            # 1) Disconnect immediately on the VERY FIRST `receive()` call while allowing `http.response.start` to complete,
            #    so `disconnected.is_set()` is ALREADY True before `self.body_iterator.__anext__()` is ever called!
            for trial in range(5):
                start_messages: list[dict[str, Any]] = []
                body_messages: list[dict[str, Any]] = []
                start_seen = asyncio.Event()

                async def _recv_immediate_disconnect():
                    await start_seen.wait()
                    return {"type": "http.disconnect"}

                async def _send_capture(msg: dict[str, Any]):
                    if msg.get("type") == "http.response.start":
                        start_messages.append(msg)
                        start_seen.set()
                        # Yield once so `_watch_disconnect` processes `http.disconnect` BEFORE body loop starts!
                        await asyncio.sleep(0)
                        await asyncio.sleep(0)
                    elif msg.get("type") == "http.response.body":
                        body_messages.append(msg)

                scope = {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": "GET",
                    "scheme": "http",
                    "path": "/api/sync/stream",
                    "raw_path": b"/api/sync/stream",
                    "query_string": f"space_id={space_id}".encode(),
                    "headers": sse_headers,
                    "client": ("127.0.0.1", 51000 + trial),
                    "server": ("test", 80),
                }
                await app(scope, _recv_immediate_disconnect, _send_capture)
                assert len(start_messages) == 1
                assert start_messages[0]["status"] == 200
                hdr_names = {k.lower() for k, _ in start_messages[0].get("headers", [])}
                assert b"content-length" not in hdr_names
                assert b"cache-control" in hdr_names
                assert body_messages == [], f"Expected 0 body iterations on early disconnect, got {body_messages}"
                assert hub.active_waiter_count == 0
                assert engine.pool.checkedout() == 0

            # 2) Unauthenticated handshake failure (401) must also return waiter count strictly 0 -> 0
            unauth_statuses: list[int] = []

            async def _recv_unauth():
                return {"type": "http.disconnect"}

            async def _send_unauth(msg: dict[str, Any]):
                if msg.get("type") == "http.response.start":
                    unauth_statuses.append(int(msg["status"]))

            await app(
                {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": "GET",
                    "scheme": "http",
                    "path": "/api/sync/stream",
                    "raw_path": b"/api/sync/stream",
                    "query_string": f"space_id={space_id}".encode(),
                    "headers": [],
                    "client": ("127.0.0.1", 51099),
                    "server": ("test", 80),
                },
                _recv_unauth,
                _send_unauth,
            )
            assert unauth_statuses == [401]
            assert hub.active_waiter_count == 0
            assert engine.pool.checkedout() == 0

        asyncio.run(_probe_early_disconnect())
    finally:
        app.state.db_engine.dispose()


# ============================================================================
# Gate G2 Row 3: Dual-Instance `acl_token`, Scope Invalidation, 4,000-Session
#                Tail Seek VM Steps <= 100, & <= 20 Selected Job Hydration
# ============================================================================


def test_row3_dual_instance_acl_token_4000_sessions_vm_steps_and_scope_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "row3_4000.sqlite3"
    db_url = f"sqlite+pysqlite:///{db_file.as_posix()}"
    key1 = Fernet.generate_key().decode("ascii")
    key2 = Fernet.generate_key().decode("ascii")

    app_a = create_app(
        Settings(
            database_url=db_url,
            bootstrap_token="bootstrap-test-token",
            cookie_secure=False,
            rate_limit_enabled=False,
            sync_signing_key=key1,
        )
    )
    # Instance B has rotated primary key2 + fallback key1 -> verifies Instance A's stream_cursor via MultiFernet!
    app_b = create_app(
        Settings(
            database_url=db_url,
            bootstrap_token="bootstrap-test-token",
            cookie_secure=False,
            rate_limit_enabled=False,
            sync_signing_key=key1,
        )
    )
    app_rotated = create_app(
        Settings(
            database_url=db_url,
            bootstrap_token="bootstrap-test-token",
            cookie_secure=False,
            rate_limit_enabled=False,
            sync_signing_key=f"{key2},{key1}",
        )
    )

    try:
        with TestClient(app_a) as tc_a, TestClient(app_b) as tc_b, TestClient(app_rotated) as tc_rot:
            owner = bootstrap_owner(tc_a, "r3-owner@example.com")
            own_cookie = tc_a.cookies.get(SESSION_COOKIE)
            assert own_cookie
            own_hdrs = {
                **auth_headers(owner),
                "Cookie": f"{SESSION_COOKIE}={own_cookie}",
            }
            space_id = owner["space"]["space_id"]
            owner_uid = owner["user"]["id"]

            now = utcnow().replace(microsecond=0) - timedelta(minutes=10)
            same_ts = now - timedelta(minutes=10)
            grant_expires_at = now + timedelta(hours=2)
            raw_mem_cookie = "ahs_r3_member_900"
            raw_zero_cookie = "ahs_r3_member_zero"

            with app_a.state.SessionLocal() as db:
                w_pub = Worker(
                    id="wrk_r3_pub",
                    space_id=space_id,
                    worker_id="w_r3_pub",
                    machine_name="Pub",
                    os="linux",
                    token_hash="th1",
                    workspace_roots_json='["/work/pub", "/work/alt"]',
                    status="online",
                    created_at=now,
                    updated_at=now,
                )
                w_priv = Worker(
                    id="wrk_r3_priv",
                    space_id=space_id,
                    worker_id="w_r3_priv",
                    machine_name="Priv",
                    os="linux",
                    token_hash="th2",
                    workspace_roots_json='["/work/priv"]',
                    status="online",
                    created_at=now,
                    updated_at=now,
                )
                u_mem = User(
                    id="usr_r3_mem",
                    email="r3-mem@example.com",
                    password_hash="h",
                    role="operator",
                    is_active=True,
                    created_at=now,
                )
                u_zero = User(
                    id="usr_r3_zero",
                    email="r3-zero@example.com",
                    password_hash="h",
                    role="operator",
                    is_active=True,
                    created_at=now,
                )
                db.add_all([w_pub, w_priv, u_mem, u_zero])
                db.flush()
                grant_worker_creator(db, w_pub, owner_uid)
                grant_worker_creator(db, w_priv, owner_uid)
                db.add_all(
                    [
                        SpaceMembership(space_id=space_id, user_id=u_mem.id, role="viewer", created_at=now),
                        SpaceMembership(space_id=space_id, user_id=u_zero.id, role="viewer", created_at=now),
                        SessionToken(
                            id="stk_r3_mem",
                            user_id=u_mem.id,
                            token_hash=hash_token(raw_mem_cookie),
                            csrf_hash=hash_token("c1"),
                            created_at=now,
                        ),
                        SessionToken(
                            id="stk_r3_zero",
                            user_id=u_zero.id,
                            token_hash=hash_token(raw_zero_cookie),
                            csrf_hash=hash_token("c2"),
                            created_at=now,
                        ),
                        WorkerGrant(
                            worker_grant_id="wgr_r3_mem_pub",
                            space_id=space_id,
                            worker_id="w_r3_pub",
                            user_id=u_mem.id,
                            capabilities_json=json.dumps(["worker.read", "session.read", "file.read"]),
                            state="active",
                            version=1,
                            expires_at=grant_expires_at,
                            created_by=owner_uid,
                            created_at=now,
                            updated_at=now,
                        ),
                    ]
                )

                # Bulk-insert 4,000 sessions: first 900 on w_r3_pub (visible to u_mem), remaining 3,100 on w_r3_priv
                # Put 500 sessions on identical timestamp `same_ts` to exercise composite tuple pagination!
                sess_objs = []
                for idx in range(4000):
                    sid = f"sess_r3_bench_{idx:06d}"
                    wid = "w_r3_pub" if idx < 900 else "w_r3_priv"
                    root = "/work/pub" if idx < 900 else "/work/priv"
                    ts = same_ts if idx < 500 else same_ts + timedelta(milliseconds=idx)
                    archived_at = (ts if idx in (10, 11) else None)
                    sess_objs.append(
                        AgentSession(
                            id=f"srow_{idx:04d}",
                            space_id=space_id,
                            session_id=sid,
                            worker_id=wid,
                            backend="codex",
                            workspace_root=root,
                            project_name="p",
                            runtime_session_ref=sid,
                            status="ready",
                            archived_at=archived_at,
                            created_at=ts,
                            updated_at=ts,
                        )
                    )
                db.add_all(sess_objs)
                db.commit()

            mem_hdrs = {
                "Cookie": f"{SESSION_COOKIE}={raw_mem_cookie}",
                "X-AgentHub-Space": space_id,
            }
            zero_hdrs = {
                "Cookie": f"{SESSION_COOKIE}={raw_zero_cookie}",
                "X-AgentHub-Space": space_id,
            }

            # 1) Full composite tuple pagination drain on 4,000 sessions (including 500 same-timestamp ties!)
            seen_active: list[str] = []
            seen_removed: list[str] = []
            cur = ""
            sa = ""
            page_1_stream_cursor = ""
            owner_acl_token = ""
            pages = 0
            while True:
                p_dict: dict[str, Any] = {"limit": 500, "cursor": cur, "session_after": sa}
                # Pass known_acl_token on page 1 when has_more=True -> server MUST set omitted=False!
                if pages == 1 and owner_acl_token:
                    p_dict["known_acl_token"] = owner_acl_token
                res = tc_a.get("/api/sync/inbox", params=p_dict, headers=own_hdrs)
                assert res.status_code == 200
                pj = res.json()
                assert len(pj["stream_cursor"]) == 248
                if pages == 0:
                    page_1_stream_cursor = pj["stream_cursor"]
                    owner_acl_token = pj["acl_token"]
                if pj["has_more"]:
                    # Even when known_acl_token matched on page 1, has_more==True MUST force omitted == False!
                    assert pj["authorized_session_ids_omitted"] is False
                    assert len(pj["authorized_session_ids"]) == 4000
                seen_active.extend(it["session_id"] for it in pj["items"])
                seen_removed.extend(pj["removed_session_ids"])
                cur = pj["cursor"]
                sa = pj["next_session_after"] or ""
                pages += 1
                if not pj["has_more"]:
                    break

            assert len(seen_active) == 3998 and len(set(seen_active)) == 3998
            assert seen_removed == ["sess_r3_bench_000010", "sess_r3_bench_000011"]
            assert len(page_1_stream_cursor) == 248

            # Archived-only view returns exact 2 archived sessions
            r_arch = tc_a.get("/api/sync/inbox?archived=true&limit=500", headers=own_hdrs)
            assert [x["session_id"] for x in r_arch.json()["items"]] == [
                "sess_r3_bench_000010",
                "sess_r3_bench_000011",
            ]

            # 2) Cross-instance verification: Instance B accepts Instance A's acl_token!
            # Measure cold full pull vs steady-state empty tail poll on 4,000-session Owner:
            cold_times = []
            cold_bytes = 0
            for _ in range(5):
                get_internal_authorized_scope_cache().clear()
                t0 = time.perf_counter()
                rc = tc_b.get("/api/sync/inbox", params={"cursor": cur}, headers=own_hdrs)
                cold_times.append((time.perf_counter() - t0) * 1000.0)
                cold_bytes = len(rc.content)
                assert rc.status_code == 200
                assert rc.json()["authorized_session_ids_omitted"] is False

            # Warm Instance B's cache once, then measure 10 empty-poll iterations with known_acl_token
            r_warm = tc_b.get(
                "/api/sync/inbox",
                params={"cursor": cur, "known_acl_token": owner_acl_token},
                headers=own_hdrs,
            )
            assert r_warm.status_code == 200
            warm_json = r_warm.json()
            assert warm_json["acl_token"] == owner_acl_token
            assert warm_json["authorized_session_ids_omitted"] is True
            assert warm_json["authorized_session_ids"] is None
            assert len(r_warm.content) <= 1024
            assert len(r_warm.content) <= cold_bytes * 0.01  # >= 99% payload reduction!

            hot_times = []
            for _ in range(10):
                t0 = time.perf_counter()
                rh = tc_b.get(
                    "/api/sync/inbox",
                    params={"cursor": cur, "known_acl_token": owner_acl_token},
                    headers=own_hdrs,
                )
                hot_times.append((time.perf_counter() - t0) * 1000.0)
                assert rh.status_code == 200
                assert rh.json()["authorized_session_ids_omitted"] is True
                assert len(rh.content) <= 1024

            assert statistics.median(hot_times) <= statistics.median(cold_times) * 0.5, (
                f"Expected >=50% p50 reduction: hot={statistics.median(hot_times):.2f}ms vs cold={statistics.median(cold_times):.2f}ms"
            )

            # MultiFernet rotated instance verifies Instance A's stream_cursor!
            with app_rotated.state.SessionLocal() as db_rot:
                meta_rot = load_sync_snapshot_meta(db_rot, app_rotated.state.settings)
                assert meta_rot.fernet is not None
                unpacked = unpack_stream_cursor(page_1_stream_cursor, fernet=meta_rot.fernet)
                assert unpacked is not None and unpacked.version == CURSOR_VERSION

            # 3) Verify SQLite EQP & SQLITE_STMTSTATUS_VM_STEP <= 100 on empty tail seek at BOTH 4,000 (Owner) and 900 (Member)!
            r_mem_drain = tc_a.get("/api/sync/inbox?limit=1000", headers=mem_hdrs)
            assert r_mem_drain.status_code == 200
            mem_j = r_mem_drain.json()
            assert len(mem_j["authorized_session_ids"]) == 900
            mem_acl_tok = mem_j["acl_token"]
            # Advance member cursor to the global tail `cur`
            r_mem_tail_warm = tc_a.get(
                "/api/sync/inbox",
                params={"cursor": cur, "known_acl_token": mem_acl_tok},
                headers=mem_hdrs,
            )
            assert r_mem_tail_warm.json()["authorized_session_ids_omitted"] is True

            # Check EQP directly
            tail_ts_str = (same_ts + timedelta(milliseconds=3999)).strftime("%Y-%m-%d %H:%M:%S.%f")
            with app_a.state.SessionLocal() as db:
                eqp = db.execute(
                    text(
                        "EXPLAIN QUERY PLAN SELECT session_id FROM agent_sessions "
                        "WHERE space_id = :sp AND (updated_at, session_id) > (:ua, :sa) "
                        "ORDER BY updated_at ASC, session_id ASC LIMIT 201"
                    ),
                    {"sp": space_id, "ua": tail_ts_str, "sa": "sess_r3_bench_003999"},
                ).all()
                eqp_text = " ".join(str(r) for r in eqp)
                assert (
                    "ix_agent_sessions_space_updated_sid" in eqp_text
                    or "ix_agent_sessions_space_updated_session" in eqp_text
                )
                assert "(updated_at,session_id)>(?,?)" in eqp_text.replace(" ", "")

            # Measure exact VDBE VM steps of the tail-seek SELECT statement for BOTH 4,000-row Owner and 900-row Member!
            def _measure_tail_seek_vm_steps(hdrs: dict[str, str], tok: str) -> int:
                captured_delta_steps: list[int] = []

                def _before_exec(conn, _cursor, statement, _params, _ctx, _many):
                    if "FROM agent_sessions" in statement and "(agent_sessions.updated_at" in statement:
                        raw_c = conn.connection.dbapi_connection
                        step_box = [0]

                        def _prog():
                            step_box[0] += 1
                            return 0

                        raw_c.set_progress_handler(_prog, 1)
                        conn.info["_vm_step_box"] = (raw_c, step_box)

                def _after_exec(conn, _cursor, _statement, _params, _ctx, _many):
                    entry = conn.info.pop("_vm_step_box", None)
                    if entry is not None:
                        raw_c, step_box = entry
                        raw_c.set_progress_handler(None, 0)
                        captured_delta_steps.append(step_box[0])

                event.listen(app_a.state.db_engine, "before_cursor_execute", _before_exec)
                event.listen(app_a.state.db_engine, "after_cursor_execute", _after_exec)
                try:
                    resp = tc_a.get(
                        "/api/sync/inbox",
                        params={"cursor": cur, "known_acl_token": tok},
                        headers=hdrs,
                    )
                    assert resp.status_code == 200
                    assert resp.json()["items"] == []
                finally:
                    event.remove(app_a.state.db_engine, "before_cursor_execute", _before_exec)
                    event.remove(app_a.state.db_engine, "after_cursor_execute", _after_exec)
                assert len(captured_delta_steps) == 1
                return captured_delta_steps[0]

            vm_steps_4000 = _measure_tail_seek_vm_steps(own_hdrs, owner_acl_token)
            vm_steps_900 = _measure_tail_seek_vm_steps(mem_hdrs, mem_acl_tok)
            assert vm_steps_4000 <= 100, f"4,000-row tail seek took {vm_steps_4000} VM steps (> 100)"
            assert vm_steps_900 <= 100, f"900-row tail seek took {vm_steps_900} VM steps (> 100)"

            # 4) Hidden write isolation for 0-session restricted member & 900-session member
            r_z0 = tc_a.get("/api/sync/inbox", headers=zero_hdrs).json()
            assert r_z0["authorized_session_ids"] == []
            assert r_z0["authorized_session_ids_omitted"] is False
            z_tok = r_z0["acl_token"]
            with app_a.state.SessionLocal() as db:
                z_actor = _make_actor(db, space_id, "usr_r3_zero")
                z_tag_before = compute_scope_set_tag(db, z_actor, now_utc=now)
                # Hidden session added on w_r3_priv -> 0 effect on u_zero or u_mem acl_token / scope_set_tag!
                db.add(
                    AgentSession(
                        id="srow_hidden_new",
                        space_id=space_id,
                        session_id="sess_hidden_new",
                        worker_id="w_r3_priv",
                        backend="codex",
                        workspace_root="/work/priv",
                        project_name="priv",
                        runtime_session_ref="r",
                        created_at=now,
                        updated_at=now,
                    )
                )
                db.commit()
                z_actor2 = _make_actor(db, space_id, "usr_r3_zero")
                z_tag_after = compute_scope_set_tag(db, z_actor2, now_utc=now)
                assert z_tag_before == z_tag_after

            r_z1 = tc_a.get(f"/api/sync/inbox?known_acl_token={z_tok}", headers=zero_hdrs).json()
            assert r_z1["acl_token"] == z_tok and r_z1["authorized_session_ids_omitted"] is True

            # 5) Disabled WorkspaceBinding root move & registered roots change under stable worker_id -> scope_set_tag MUST change!
            with app_a.state.SessionLocal() as db:
                mem_actor = _make_actor(db, space_id, "usr_r3_mem")
                tag_initial = compute_scope_set_tag(db, mem_actor, now_utc=now)

                # Create inaccessible project + DISABLED WorkspaceBinding on /work/alt
                proj_hidden = WorkProject(
                    project_id="prj_r3_hidden",
                    space_id=space_id,
                    name="HiddenProj",
                    created_by=owner_uid,
                    created_at=now,
                    updated_at=now,
                )
                db.add(proj_hidden)
                db.flush()
                repo_ref = RepositoryRef(
                    repository_ref_id="rep_r3_1",
                    space_id=space_id,
                    project_id="prj_r3_hidden",
                    vcs_kind="git",
                    remote_fingerprint="f" * 64,
                    base_commit="a" * 40,
                    version=1,
                    created_by_actor_class="user",
                    created_by_actor_id=owner_uid,
                    created_at=now,
                )
                db.add(repo_ref)
                db.flush()
                wb = WorkspaceBinding(
                    workspace_binding_id="wb_r3_disabled",
                    space_id=space_id,
                    project_id="prj_r3_hidden",
                    repository_ref_id="rep_r3_1",
                    worker_id="w_r3_pub",
                    workspace_root="/work/alt",
                    workspace_root_key="1" * 64,
                    remote_fingerprint="f" * 64,
                    observed_base_commit="a" * 40,
                    state="disabled",
                    version=1,
                    created_by_actor_class="user",
                    created_by_actor_id=owner_uid,
                    created_at=now,
                    updated_at=now,
                )
                db.add(wb)
                db.commit()

                tag_with_disabled_wb = compute_scope_set_tag(
                    db,
                    _make_actor(db, space_id, "usr_r3_mem"),
                    now_utc=now,
                )
                assert tag_with_disabled_wb != tag_initial

                # Move disabled WorkspaceBinding onto /work/pub -> blocks all 900 sessions on /work/pub (empty-set revocation []!)
                wb.workspace_root = "/work/pub"
                wb.workspace_root_key = "2" * 64
                db.commit()

            r_revoked_empty = tc_a.get(
                f"/api/sync/inbox?known_acl_token={mem_acl_tok}",
                headers=mem_hdrs,
            ).json()
            # Full revocation to [] MUST return authorized_session_ids == [] and omitted == False!
            assert r_revoked_empty["authorized_session_ids_omitted"] is False
            assert r_revoked_empty["authorized_session_ids"] == []
            assert r_revoked_empty["acl_token"] != mem_acl_tok

            # Restore binding back to /work/alt, then test registered roots change, subagent tombstone/cycle, inference_only, & WorkerGrant expiry!
            with app_a.state.SessionLocal() as db:
                db.execute(
                    text("DELETE FROM workspace_bindings WHERE workspace_binding_id = 'wb_r3_disabled'")
                )
                db.commit()
                tag_restored = compute_scope_set_tag(
                    db, _make_actor(db, space_id, "usr_r3_mem"), now_utc=now
                )
                assert tag_restored == tag_initial

                # Registered workspace_roots_json change under stable worker_id
                db.execute(
                    text("UPDATE workers SET workspace_roots_json = :r WHERE id = 'wrk_r3_pub'"),
                    {"r": '["/work/pub"]'},
                )
                db.commit()
                tag_roots_changed = compute_scope_set_tag(
                    db, _make_actor(db, space_id, "usr_r3_mem"), now_utc=now
                )
                assert tag_roots_changed != tag_restored

                # Subagent parent tombstone & cycle exclusion
                db.add(
                    AgentSession(
                        id="srow_sub_child",
                        space_id=space_id,
                        session_id="sess_sub_child",
                        worker_id="w_r3_pub",
                        backend="codex",
                        workspace_root="/work/pub",
                        project_name="p",
                        runtime_session_ref="sub",
                        session_role="subagent",
                        parent_session_id="sess_r3_bench_000000",
                        created_at=now,
                        updated_at=now,
                    )
                )
                db.commit()
                r_with_sub = tc_a.get("/api/sync/inbox", headers=mem_hdrs).json()
                assert "sess_sub_child" in r_with_sub["authorized_session_ids"]

                # Tombstone parent sess_r3_bench_000000 -> BOTH parent and subagent child disappear from authorized_session_ids!
                db.add(
                    SessionPrivacyTombstone(
                        space_id=space_id,
                        session_id="sess_r3_bench_000000",
                        worker_id="w_r3_pub",
                        deleted_by=owner_uid,
                        deleted_at=now,
                        mutation_id="mut_tmb_0000",
                    )
                )
                db.commit()
                r_after_tomb = tc_a.get("/api/sync/inbox", headers=mem_hdrs).json()
                assert "sess_r3_bench_000000" not in r_after_tomb["authorized_session_ids"]
                assert "sess_sub_child" not in r_after_tomb["authorized_session_ids"]

                # Subagent cycle A <-> B -> both excluded!
                db.add_all(
                    [
                        AgentSession(
                            id="srow_cyc_a",
                            space_id=space_id,
                            session_id="sess_cyc_a",
                            worker_id="w_r3_pub",
                            backend="codex",
                            workspace_root="/work/pub",
                            project_name="p",
                            runtime_session_ref="ca",
                            session_role="subagent",
                            parent_session_id="sess_cyc_b",
                            created_at=now,
                            updated_at=now,
                        ),
                        AgentSession(
                            id="srow_cyc_b",
                            space_id=space_id,
                            session_id="sess_cyc_b",
                            worker_id="w_r3_pub",
                            backend="codex",
                            workspace_root="/work/pub",
                            project_name="p",
                            runtime_session_ref="cb",
                            session_role="subagent",
                            parent_session_id="sess_cyc_a",
                            created_at=now,
                            updated_at=now,
                        ),
                    ]
                )
                db.commit()
                r_cyc = tc_a.get("/api/sync/inbox", headers=mem_hdrs).json()
                assert "sess_cyc_a" not in r_cyc["authorized_session_ids"]
                assert "sess_cyc_b" not in r_cyc["authorized_session_ids"]

                # inference_only toggle changes policy_fp -> invalidates acl_token and revokes session.read!
                tok_before_inf = r_cyc["acl_token"]
                monkeypatch.setenv("AGENTHUB_INFERENCE_ONLY_WORKER_IDS", "w_r3_pub")
                get_settings.cache_clear()
                app_a.state.settings.inference_only_worker_ids = frozenset({"w_r3_pub"})
                try:
                    r_inf = tc_a.get(
                        f"/api/sync/inbox?known_acl_token={tok_before_inf}",
                        headers=mem_hdrs,
                    ).json()
                    assert r_inf["authorized_session_ids_omitted"] is False
                    assert r_inf["authorized_session_ids"] == []
                finally:
                    monkeypatch.delenv("AGENTHUB_INFERENCE_ONLY_WORKER_IDS", raising=False)
                    get_settings.cache_clear()
                    app_a.state.settings.inference_only_worker_ids = frozenset()

                # Advancing wall clock past `grant_expires_at` (without mutating the DB row) revokes access to [],
                # while any normal date inside the 2-hour grant window (including simulated 2026-12-08+ dates) returns all 899 sessions!
                r_pre_exp = tc_a.get("/api/sync/inbox", headers=mem_hdrs).json()
                assert len(r_pre_exp["authorized_session_ids"]) == 899
                tok_pre_exp = r_pre_exp["acl_token"]

                with monkeypatch.context() as mp_clock:
                    mp_clock.setattr(
                        "app.routers.sync.utcnow",
                        lambda: grant_expires_at + timedelta(seconds=1),
                    )
                    r_clock_past = tc_a.get(
                        f"/api/sync/inbox?known_acl_token={tok_pre_exp}",
                        headers=mem_hdrs,
                    ).json()
                    assert r_clock_past["authorized_session_ids_omitted"] is False
                    assert r_clock_past["authorized_session_ids"] == []

                # Simulate running on a future calendar date (`now + 5 days`, e.g. `2026-12-08+`) when fixture grant is dynamically anchored to that date
                future_anchor = now + timedelta(days=5)
                db.execute(
                    text("UPDATE worker_grants SET expires_at = :fut WHERE worker_grant_id = 'wgr_r3_mem_pub'"),
                    {"fut": future_anchor + timedelta(hours=2)},
                )
                db.commit()
                with monkeypatch.context() as mp_fut:
                    mp_fut.setattr("app.routers.sync.utcnow", lambda: future_anchor)
                    r_future_ok = tc_a.get("/api/sync/inbox", headers=mem_hdrs).json()
                    assert len(r_future_ok["authorized_session_ids"]) == 899
                    tok_pre_exp = r_future_ok["acl_token"]

                # WorkerGrant DB-side past `expires_at` -> revokes to []!
                db.execute(
                    text("UPDATE worker_grants SET expires_at = :past WHERE worker_grant_id = 'wgr_r3_mem_pub'"),
                    {"past": datetime(2020, 1, 1, 0, 0, 0)},
                )
                db.commit()
                r_exp = tc_a.get(
                    f"/api/sync/inbox?known_acl_token={tok_pre_exp}",
                    headers=mem_hdrs,
                ).json()
                assert r_exp["authorized_session_ids_omitted"] is False
                assert r_exp["authorized_session_ids"] == []
    finally:
        app_a.state.db_engine.dispose()
        app_b.state.db_engine.dispose()
        app_rotated.state.db_engine.dispose()


def test_row3_session_sync_hydrates_at_most_20_selected_cold_jobs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTHUB_JOB_BLOBS_SPLIT_ENABLED", "true")
    get_settings.cache_clear()
    db_file = tmp_path / "sync_20_jobs.sqlite3"
    app = create_app(
        Settings(
            database_url=f"sqlite+pysqlite:///{db_file.as_posix()}",
            bootstrap_token="bootstrap-test-token",
            cookie_secure=False,
            rate_limit_enabled=False,
            job_blobs_split_enabled=True,
        )
    )
    try:
        with TestClient(app) as tc:
            owner = bootstrap_owner(tc, "j20@example.com")
            hdrs = auth_headers(owner)
            space_id = owner["space"]["space_id"]
            uid = owner["user"]["id"]
            now = datetime(2026, 12, 7, 5, 0, 0)

            set_cold_job_split_mode(app.state.db_engine, "enabled")
            with app.state.SessionLocal() as db:
                w = Worker(
                    id="wrk_j20",
                    space_id=space_id,
                    worker_id="w_j20",
                    machine_name="M",
                    os="linux",
                    token_hash="th",
                    status="online",
                    created_at=now,
                    updated_at=now,
                )
                s = AgentSession(
                    id="ses_j20",
                    space_id=space_id,
                    session_id="sid_j20",
                    worker_id="w_j20",
                    backend="codex",
                    workspace_root="/j20",
                    project_name="j20",
                    runtime_session_ref="r",
                    created_at=now,
                    updated_at=now,
                )
                db.add_all([w, s])
                db.flush()
                grant_worker_creator(db, w, uid)

                # Create 55 cold-split jobs (> 4096B result_text & payload_json) on sid_j20
                for idx in range(55):
                    j = Job(
                        id=f"jrow_20_{idx:03d}",
                        space_id=space_id,
                        job_id=f"job_20_{idx:03d}",
                        kind="session_input",
                        target_session_id="sid_j20",
                        worker_id="w_j20",
                        status="succeeded",
                        created_by=uid,
                        created_at=now + timedelta(seconds=idx),
                        updated_at=now + timedelta(seconds=idx),
                    )
                    big_payload = json.dumps({"prompt": f"p-{idx}-" + ("X" * 5000)})
                    big_result = f"res-{idx}-" + ("R" * 5000)
                    set_job_bodies(db, j, payload_json=big_payload, result_text=big_result, error_text=None)
                db.commit()

            blob_queries: list[tuple[str, int]] = []

            def _on_sql(_conn, _cur, stmt, params, _ctx, _many):
                if "job_blobs" in stmt:
                    param_len = len(params) if isinstance(params, (list, tuple, dict)) else 0
                    blob_queries.append((stmt, param_len))

            event.listen(app.state.db_engine, "before_cursor_execute", _on_sql)
            try:
                res = tc.get("/api/sync/session/sid_j20", headers=hdrs)
            finally:
                event.remove(app.state.db_engine, "before_cursor_execute", _on_sql)

            assert res.status_code == 200
            body = res.json()
            assert len(body["jobs"]) == 20
            # Verify ONLY 1 batched job_blobs query with <= 20 IDs was executed (never hydrating all 55 jobs!)
            in_queries = [(s, n) for (s, n) in blob_queries if "FROM job_blobs" in s]
            assert len(in_queries) == 1
            assert in_queries[0][1] == 20
    finally:
        app.state.db_engine.dispose()
        get_settings.cache_clear()


# ============================================================================
# Gate G2 Row 4: Reader Safety, 7-Way Replay, 5,000-Char / NUL IDs, `py_strip`,
#                `400 * 1e9`, Handoff/Depth Matrix, 64-Project Org Chunks,
#                14 Tables <= 4096B, 7d/8d GC, Equal-Head Digest, & SSE Lifecycle
# ============================================================================


def test_row4_reader_safety_depth_64_vs_65_vs_1100_and_non_object_json(dual_db) -> None:
    _dialect, _url, _engine, SessionLocal = dual_db
    now = datetime(2026, 12, 7, 6, 0, 0)

    # Pure unit checks on _load_job_payload_object_or_deny & payload_handoff_truthy_py:
    assert _load_job_payload_object_or_deny(None) == {}
    assert _load_job_payload_object_or_deny("") == {}
    assert payload_handoff_truthy_py(None) is False
    assert payload_handoff_truthy_py("") is False

    # Depth 64 allowed: `{"handoff_authorization":` + 63 `[` + `0` + 63 `]` + `}` -> container depth == 64!
    depth_64 = '{"handoff_authorization":' + ("[" * 63) + "0" + ("]" * 63) + "}"
    assert _load_job_payload_object_or_deny(depth_64)["handoff_authorization"] is not None
    assert payload_handoff_truthy_py(depth_64) is True

    # Depth 65 & Depth 1,100 rejected BEFORE json.loads (0 RecursionError!):
    depth_65 = '{"handoff_authorization":' + ("[" * 64) + "0" + ("]" * 64) + "}"
    depth_1100 = '{"handoff_authorization":' + ("[" * 1099) + "0" + ("]" * 1099) + "}"
    for bad in (depth_65, depth_1100, '{"handoff_authorization":true,"x":"\x00"}', '{"a":' + ("9" * 4500) + "}"):
        assert payload_handoff_truthy_py(bad) is False
        with pytest.raises( Exception ) as exc_info:
            _load_job_payload_object_or_deny(bad)
        assert getattr(exc_info.value, "status_code", None) == 404

    # 1,100 `[` inside a quoted string has container depth == 1 -> ALLOWED!
    quoted_1100 = json.dumps({"handoff_authorization": "[" * 1100})
    assert payload_handoff_truthy_py(quoted_1100) is True
    assert len(_load_job_payload_object_or_deny(quoted_1100)["handoff_authorization"]) == 1100

    # All 9 top-level non-object JSON values + syntax error normalize to `{}` (0 AttributeError!)
    for non_obj in ("[]", "null", "1", '"word"', "true", "false", "NaN", "Infinity", "-Infinity", "{broken"):
        assert _load_job_payload_object_or_deny(non_obj) == {}
        assert payload_handoff_truthy_py(non_obj) is False

    # Verify require_job_access in live DB never raises AttributeError or RecursionError!
    with SessionLocal() as db:
        sp = Space(space_id="spc_rdr", name="R", slug="r", created_at=now)
        u = User(id="usr_rdr", email="r@example.com", password_hash="h", role="admin", is_active=True, created_at=now)
        db.add_all([sp, u])
        db.flush()
        db.add(SpaceMembership(space_id="spc_rdr", user_id="usr_rdr", role="owner", created_at=now))
        w = Worker(id="wrk_rdr", space_id="spc_rdr", worker_id="w_rdr", machine_name="M", os="linux", token_hash="h")
        s = AgentSession(
            id="ses_rdr",
            space_id="spc_rdr",
            session_id="sid_rdr",
            worker_id="w_rdr",
            backend="codex",
            workspace_root="/rdr",
            project_name="p",
            runtime_session_ref="r",
        )
        db.add_all([w, s])
        db.flush()
        grant_worker_creator(db, w, "usr_rdr")
        db.commit()
        actor = _make_actor(db, "spc_rdr", "usr_rdr")

        for idx, non_obj in enumerate(("[]", "null", "1", '"word"', "true", "false", "NaN", "Infinity", "-Infinity")):
            j = Job(
                id=f"jr_nonobj_{idx}",
                space_id="spc_rdr",
                job_id=f"j_nonobj_{idx}",
                kind="session_fork",
                target_session_id="sid_rdr",
                worker_id="w_rdr",
                payload_json=non_obj,
                created_by="someone_else",
            )
            # Normalized to `{}` -> handoff_authorization is falsy -> session_fork with target_session_id succeeds with 0 AttributeError!
            require_job_access(db, actor, j)

        for bad_idx, bad_p in enumerate((depth_65, depth_1100, '{"a":' + ("9" * 4500) + "}")):
            j_bad = Job(
                id=f"jr_bad_{bad_idx}",
                space_id="spc_rdr",
                job_id=f"j_bad_{bad_idx}",
                kind="session_fork",
                target_session_id="sid_rdr",
                worker_id="w_rdr",
                payload_json=bad_p,
                created_by="usr_rdr",
            )
            with pytest.raises(Exception) as exc_info:
                require_job_access(db, actor, j_bad)
            assert getattr(exc_info.value, "status_code", None) == 404


def test_row4_seven_way_replay_matrix_both_dialects(dual_db) -> None:
    """Exhaustive inline 7-way pruning & permission migration matrix (Cases 1..7) on SQLite & PG 15."""
    _dialect, _url, _engine, SessionLocal = dual_db
    now = datetime(2026, 12, 7, 7, 0, 0)
    settings = Settings(organization_enabled=True)

    with SessionLocal() as db:
        sp = Space(space_id="spc_7w", name="7W", slug="7w", created_at=now)
        sp_other = Space(space_id="spc_7w_other", name="Other", slug="7w-other", created_at=now)
        u_own = User(id="u_7w_own", email="own7w@example.com", password_hash="h", role="admin", is_active=True, created_at=now)
        u_mem = User(id="u_7w_mem", email="mem7w@example.com", password_hash="h", role="operator", is_active=True, created_at=now)
        db.add_all([sp, sp_other, u_own, u_mem])
        db.flush()
        db.add_all(
            [
                SpaceMembership(space_id="spc_7w", user_id="u_7w_own", role="owner", created_at=now),
                SpaceMembership(space_id="spc_7w_other", user_id="u_7w_own", role="owner", created_at=now),
                SpaceMembership(space_id="spc_7w", user_id="u_7w_mem", role="viewer", created_at=now),
                Worker(id="w_7w_v", space_id="spc_7w", worker_id="wid_v", machine_name="V", os="linux", token_hash="h"),
                Worker(id="w_7w_h", space_id="spc_7w", worker_id="wid_h", machine_name="H", os="linux", token_hash="h"),
                WorkProject(project_id="prj_7w_h", space_id="spc_7w", name="HiddenP", created_by="u_7w_own"),
                OrganizationObjective(
                    id="obj_7w_h",
                    space_id="spc_7w",
                    title="HiddenObj",
                    description="d",
                    criteria_json="[]",
                    project_ids_json='["prj_7w_h"]',
                    state="active",
                    version=1,
                    content_version=1,
                    created_by="u_7w_own",
                ),
            ]
        )
        db.flush()
        db.add(
            WorkerGrant(
                worker_grant_id="wgr_7w_mem",
                space_id="spc_7w",
                worker_id="wid_v",
                user_id="u_7w_mem",
                capabilities_json=json.dumps(["worker.read", "session.read"]),
                state="active",
                version=1,
                created_by="u_7w_own",
                created_at=now,
                updated_at=now,
            )
        )
        db.add_all(
            [
                AgentSession(
                    id="s_7w_v",
                    space_id="spc_7w",
                    session_id="V",
                    worker_id="wid_v",
                    backend="codex",
                    workspace_root="/v",
                    project_name="v",
                    runtime_session_ref="v",
                ),
                AgentSession(
                    id="s_7w_h",
                    space_id="spc_7w",
                    session_id="H",
                    worker_id="wid_h",
                    backend="codex",
                    workspace_root="/h",
                    project_name="h",
                    runtime_session_ref="h",
                ),
                AgentTimeline(
                    id="tl_7w_del",
                    space_id="spc_7w",
                    session_id="V",
                    seq=1,
                    item_type="assistant_message",
                    role="assistant",
                    text="will delete in case 3",
                ),
                AgentPermission(
                    id="prm_7w_h",
                    permission_id="perm_hidden_src",
                    space_id="spc_7w",
                    session_id="H",
                    worker_id="wid_h",
                    backend="codex",
                    kind="question",
                    title="Hidden",
                    status="pending",
                ),
                AgentPermission(
                    id="prm_7w_mig",
                    permission_id="P",
                    space_id="spc_7w",
                    session_id="V",
                    worker_id="wid_v",
                    backend="codex",
                    kind="question",
                    title="Migrating P",
                    status="pending",
                ),
            ]
        )
        db.commit()

        def _mint_mem_cursor() -> str:
            meta = load_sync_snapshot_meta(db, settings)
            actor = _make_actor(db, "spc_7w", "u_7w_mem")
            step = evaluate_stream_cursor_step(
                db, actor, cursor_token="", meta=meta, now_utc=now, org_enabled=True
            )
            assert step.kind == "ready_fresh" and len(step.cursor_to_emit) == 248
            return step.cursor_to_emit

        def _eval_mem(cur_tok: str):
            meta = load_sync_snapshot_meta(db, settings)
            actor = _make_actor(db, "spc_7w", "u_7w_mem")
            return evaluate_stream_cursor_step(
                db, actor, cursor_token=cur_tok, meta=meta, now_utc=now, org_enabled=True
            )

        # Case 1: pruned_through_seq == cursor_seq, no new visible rows -> Silent (0 business frames)
        cur_c1 = _mint_mem_cursor()
        head_c1 = load_space_acl_state(db, "spc_7w").head_seq
        prune_expired_space_changelog(db, prune_through_seq=head_c1, now=now)
        res_c1 = _eval_mem(cur_c1)
        assert res_c1.kind == "silent" and not res_c1.changes

        # Case 2: hidden session H updated & pruned, no new visible rows -> Silent (0 business frames)
        cur_c2 = _mint_mem_cursor()
        db.execute(text("UPDATE agent_sessions SET last_message = 'h-upd-1' WHERE id = 's_7w_h'"))
        db.commit()
        head_c2 = load_space_acl_state(db, "spc_7w").head_seq
        prune_expired_space_changelog(db, prune_through_seq=head_c2, now=now)
        res_c2 = _eval_mem(cur_c2)
        assert res_c2.kind == "silent" and not res_c2.changes

        # Case 3: visible timeline delete on V pruned (space_changelog 100% empty, head_seq > 0!) -> resync_required!
        cur_c3 = _mint_mem_cursor()
        db.execute(text("DELETE FROM agent_timeline WHERE id = 'tl_7w_del'"))
        db.commit()
        head_c3 = load_space_acl_state(db, "spc_7w").head_seq
        prune_expired_space_changelog(db, prune_through_seq=head_c3, now=now)
        assert _fetch_changelog_rows_decoded(db, "spc_7w") == []
        assert load_space_acl_state(db, "spc_7w").head_seq == head_c3 > 0
        res_c3 = _eval_mem(cur_c3)
        assert res_c3.kind == "resync_required"

        # Case 4: other space consumes seq, our space has retained visible update -> Ordinary update!
        cur_c4 = _mint_mem_cursor()
        db.add(Worker(id="w_other_1", space_id="spc_7w_other", worker_id="wo1", machine_name="O", os="linux", token_hash="h"))
        db.commit()
        db.execute(text("UPDATE agent_sessions SET last_message = 'v-upd-c4' WHERE id = 's_7w_v'"))
        db.commit()
        res_c4 = _eval_mem(cur_c4)
        assert res_c4.kind == "changes" and len(res_c4.changes or []) == 1
        assert res_c4.changes[0]["session_id"] == "V"

        # Case 5: hidden session H pruned + retained visible update on V -> Ordinary update!
        cur_c5 = _mint_mem_cursor()
        db.execute(text("UPDATE agent_sessions SET last_message = 'h-upd-c5' WHERE id = 's_7w_h'"))
        db.commit()
        prune_expired_space_changelog(db, prune_through_seq=load_space_acl_state(db, "spc_7w").head_seq, now=now)
        db.execute(text("UPDATE agent_sessions SET last_message = 'v-upd-c5' WHERE id = 's_7w_v'"))
        db.commit()
        res_c5 = _eval_mem(cur_c5)
        assert res_c5.kind == "changes" and len(res_c5.changes or []) == 1
        assert res_c5.changes[0]["session_id"] == "V"

        # Case 6: BOTH permission notification (hidden source session H) AND org notification (hidden project)
        # addressed to current recipient u_7w_mem are pruned + retained visible update on V -> Ordinary update!
        cur_c6 = _mint_mem_cursor()
        db.add_all(
            [
                NotificationRecord(
                    id="ntf_c6_perm",
                    notification_id="ntf_c6_perm",
                    space_id="spc_7w",
                    recipient_user_id="u_7w_mem",
                    transition_key="tk_c6_p",
                    notification_type="approval",
                    source_type="permission",
                    source_id="perm_hidden_src",
                    session_id="V",
                    title="Hidden Perm Source",
                    body="b",
                    created_at=now,
                    updated_at=now,
                ),
                NotificationRecord(
                    id="ntf_c6_org",
                    notification_id="ntf_c6_org",
                    space_id="spc_7w",
                    recipient_user_id="u_7w_mem",
                    transition_key="tk_c6_o",
                    notification_type="completion",
                    source_type="organization_objective",
                    source_id="obj_7w_h",
                    session_id=None,
                    title="Hidden Org Source",
                    body="b",
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )
        db.commit()
        prune_expired_space_changelog(db, prune_through_seq=load_space_acl_state(db, "spc_7w").head_seq, now=now)
        db.execute(text("UPDATE agent_sessions SET last_message = 'v-upd-c6' WHERE id = 's_7w_v'"))
        db.commit()
        res_c6 = _eval_mem(cur_c6)
        assert res_c6.kind == "changes" and len(res_c6.changes or []) == 1
        assert res_c6.changes[0]["entity_type"] == "session" and res_c6.changes[0]["entity_id"] == "V"

        # Case 7: Pending permission P moves from visible V -> hidden H (old side seq_old -> ['session', V],
        # new side seq_new -> ['session', H]), both pruned!
        # Cursor at seq_before (10) -> resync_required; Cursor at seq_old (11) -> Silent!
        cur_c7_at_10 = _mint_mem_cursor()
        meta = load_sync_snapshot_meta(db, settings)
        actor_mem = _make_actor(db, "spc_7w", "u_7w_mem")
        scope_tag = compute_scope_set_tag(db, actor_mem, policy_fp=meta.policy_fp, org_enabled=True, now_utc=now)

        mark = len(_fetch_changelog_rows_decoded(db, "spc_7w"))
        db.execute(text("UPDATE agent_permissions SET session_id = 'H', worker_id = 'wid_h' WHERE id = 'prm_7w_mig'"))
        db.commit()
        mig_rows = _fetch_changelog_rows_decoded(db, "spc_7w")[mark:]
        assert len(mig_rows) == 2
        seq_11_old_v, seq_12_new_h = mig_rows[0]["seq"], mig_rows[1]["seq"]
        assert mig_rows[0]["session_id"] == "V" and mig_rows[0]["op"] == "delete"
        assert mig_rows[1]["session_id"] == "H" and mig_rows[1]["op"] == "upsert"

        # Pack cursor positioned at seq_11 (intermediate batch cursor flags=0, same stable scope_set_tag)
        cur_c7_at_11 = pack_stream_cursor(
            fernet=meta.fernet,
            db_incarnation=meta.db_incarnation,
            restore_id=meta.restore_id,
            actor_id=actor_mem.actor_id,
            space_id="spc_7w",
            scanned_seq=seq_11_old_v,
            has_head_digest=False,
            scope_set_tag=scope_tag,
        )
        prune_expired_space_changelog(db, prune_through_seq=seq_12_new_h, now=now)

        assert _eval_mem(cur_c7_at_10).kind == "resync_required"
        res_c7_11 = _eval_mem(cur_c7_at_11)
        assert res_c7_11.kind == "silent" and not res_c7_11.changes


def test_row4_long_5000_char_equal_ends_nul_ids_colon_pairs_and_recipient_reassignment(
    dual_db,
) -> None:
    dialect, _url, engine, SessionLocal = dual_db
    now = datetime(2026, 12, 7, 8, 0, 0)
    settings = Settings(organization_enabled=True)

    # On SQLite, also test 65+ char space_id/user_id, 5,000-char worker_id, 5,000-char equal-ends sessions,
    # and U+0000 at char 101 in a 5,000-char session ID!
    # On PostgreSQL, String(64)/String(180) columns enforce VARCHAR limits unless TEXT, so test max 64/180 IDs + colon pairs on PG,
    # AND test 5,000-char equal-ends on SQLite (plus 180-char equal-ends on PG!).
    sp_id = ("spc_" + "s" * 70) if dialect == "sqlite" else ("spc_" + "s" * 58)
    u1_id = ("usr_a_" + "u" * 70) if dialect == "sqlite" else ("usr_a_" + "u" * 56)
    u2_id = ("usr_b_" + "u" * 70) if dialect == "sqlite" else ("usr_b_" + "u" * 56)
    w_vis_id = ("wrk_v_" + "w" * 4994) if dialect == "sqlite" else ("wrk_v_" + "w" * 150)

    if dialect == "sqlite":
        # Identical byte length (5,000), identical first 256 & last 256 chars, differing ONLY in the middle!
        prefix_256 = "P" * 256
        suffix_256 = "S" * 256
        sid_v = prefix_256 + ("A" * 2244) + "V" + ("A" * 2243) + suffix_256
        sid_h = prefix_256 + ("A" * 2244) + "H" + ("A" * 2243) + suffix_256
        assert len(sid_v) == 5000 and len(sid_h) == 5000
        assert sid_v[:256] == sid_h[:256] and sid_v[-256:] == sid_h[-256:]
    else:
        sid_v = ("P" * 70) + "V_MID" + ("S" * 105)
        sid_h = ("P" * 70) + "H_MID" + ("S" * 105)
        assert len(sid_v) == 180 and len(sid_h) == 180

    with SessionLocal() as db:
        db.add_all(
            [
                Space(space_id=sp_id, name="Long", slug="long-sp", created_at=now),
                # Colon-collision user/session test actors
                User(id="a:b", email="ab@example.com", password_hash="h", role="operator", is_active=True, created_at=now),
                User(id="a", email="a@example.com", password_hash="h", role="operator", is_active=True, created_at=now),
                User(id=u1_id, email="u1@example.com", password_hash="h", role="operator", is_active=True, created_at=now),
                User(id=u2_id, email="u2@example.com", password_hash="h", role="operator", is_active=True, created_at=now),
            ]
        )
        db.flush()
        db.add_all(
            [
                SpaceMembership(space_id=sp_id, user_id="a:b", role="viewer", created_at=now),
                SpaceMembership(space_id=sp_id, user_id="a", role="viewer", created_at=now),
                SpaceMembership(space_id=sp_id, user_id=u1_id, role="viewer", created_at=now),
                SpaceMembership(space_id=sp_id, user_id=u2_id, role="viewer", created_at=now),
                Worker(id="wr_long_v", space_id=sp_id, worker_id=w_vis_id, machine_name="M", os="linux", token_hash="h"),
            ]
        )
        db.flush()
        for uid in ("a:b", "a", u1_id, u2_id):
            db.add(
                WorkerGrant(
                    worker_grant_id=f"wg_{sha256_utf8_hex(uid)[:16]}",
                    space_id=sp_id,
                    worker_id=w_vis_id,
                    user_id=uid,
                    capabilities_json=json.dumps(["worker.read", "session.read"]),
                    state="active",
                    version=1,
                    created_by=u1_id,
                    created_at=now,
                    updated_at=now,
                )
            )
        db.add_all(
            [
                AgentSession(id="sc1", space_id=sp_id, session_id="c", worker_id=w_vis_id, backend="codex", workspace_root="/w", project_name="p", runtime_session_ref="c"),
                AgentSession(id="sc2", space_id=sp_id, session_id="b:c", worker_id=w_vis_id, backend="codex", workspace_root="/w", project_name="p", runtime_session_ref="bc"),
                AgentSession(id="sv_long", space_id=sp_id, session_id=sid_v, worker_id=w_vis_id, backend="codex", workspace_root="/w", project_name="p", runtime_session_ref="v"),
                AgentSession(id="sh_long", space_id=sp_id, session_id=sid_h, worker_id=w_vis_id, backend="codex", workspace_root="/w", project_name="p", runtime_session_ref="h"),
                # Tombstone sid_h so sid_h is hidden while sid_v is visible!
                SessionPrivacyTombstone(
                    space_id=sp_id,
                    session_id=sid_h,
                    worker_id=w_vis_id,
                    deleted_by=u1_id,
                    deleted_at=now,
                    mutation_id="mut_tmb_h_long",
                ),
            ]
        )
        db.commit()

        meta = load_sync_snapshot_meta(db, settings)
        act_u1 = _make_actor(db, sp_id, u1_id)
        act_ab = _make_actor(db, sp_id, "a:b")
        act_a = _make_actor(db, sp_id, "a")

        # 1) Colon collision ("a:b", "c") vs ("a", "b:c"): notification for ("a:b", "c") pruned MUST NOT match ("a", "b:c")!
        cur_a = evaluate_stream_cursor_step(db, act_a, cursor_token="", meta=meta, now_utc=now, org_enabled=True).cursor_to_emit
        cur_ab = evaluate_stream_cursor_step(db, act_ab, cursor_token="", meta=meta, now_utc=now, org_enabled=True).cursor_to_emit
        db.add(
            NotificationRecord(
                id="ntf_colon",
                notification_id="ntf_colon",
                space_id=sp_id,
                recipient_user_id="a:b",
                transition_key="tk_col",
                notification_type="completion",
                source_type="session",
                source_id="c",
                session_id="c",
                title="Colon",
                body="b",
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()
        prune_expired_space_changelog(db, prune_through_seq=load_space_acl_state(db, sp_id).head_seq, now=now)
        assert evaluate_stream_cursor_step(db, act_a, cursor_token=cur_a, meta=meta, now_utc=now, org_enabled=True).kind == "silent"
        assert evaluate_stream_cursor_step(db, act_ab, cursor_token=cur_ab, meta=meta, now_utc=now, org_enabled=True).kind == "resync_required"

        # 2) 5,000-char equal-ends hidden H vs visible V in BOTH retained and pruned paths!
        cur_u1 = evaluate_stream_cursor_step(db, act_u1, cursor_token="", meta=meta, now_utc=now, org_enabled=True).cursor_to_emit
        db.add(
            AgentTimeline(
                id="tl_h_5000",
                space_id=sp_id,
                session_id=sid_h,
                seq=1,
                item_type="assistant_message",
                role="assistant",
                text="hidden 5000",
            )
        )
        db.commit()
        # Retained hidden H -> Silent
        assert evaluate_stream_cursor_step(db, act_u1, cursor_token=cur_u1, meta=meta, now_utc=now, org_enabled=True).kind == "silent"
        # Pruned hidden H -> Silent (zero middle-char collision with sid_v!)
        prune_expired_space_changelog(db, prune_through_seq=load_space_acl_state(db, sp_id).head_seq, now=now)
        assert evaluate_stream_cursor_step(db, act_u1, cursor_token=cur_u1, meta=meta, now_utc=now, org_enabled=True).kind == "silent"

        # Positive control on equal-ends visible V -> Ordinary update in retained, resync_required when pruned!
        db.add(
            AgentTimeline(
                id="tl_v_5000",
                space_id=sp_id,
                session_id=sid_v,
                seq=1,
                item_type="assistant_message",
                role="assistant",
                text="visible 5000",
            )
        )
        db.commit()
        step_v_ret = evaluate_stream_cursor_step(db, act_u1, cursor_token=cur_u1, meta=meta, now_utc=now, org_enabled=True)
        assert step_v_ret.kind == "changes" and step_v_ret.changes[0]["session_id"] == sid_v
        prune_expired_space_changelog(db, prune_through_seq=load_space_acl_state(db, sp_id).head_seq, now=now)
        assert evaluate_stream_cursor_step(db, act_u1, cursor_token=cur_u1, meta=meta, now_utc=now, org_enabled=True).kind == "resync_required"

        # 3) 5,000-char visible container V referencing 5,000-char hidden source H -> Silent in BOTH retained & pruned;
        #    positive control referencing visible V -> Ordinary in retained, resync_required when pruned!
        cur_u1 = evaluate_stream_cursor_step(db, act_u1, cursor_token="", meta=meta, now_utc=now, org_enabled=True).cursor_to_emit
        db.add(
            NotificationRecord(
                id="ntf_vh_hidden",
                notification_id="ntf_vh_hidden",
                space_id=sp_id,
                recipient_user_id=u1_id,
                transition_key="tk_vh_h",
                notification_type="completion",
                source_type="session",
                source_id=sid_h,
                session_id=sid_v,
                title="HiddenSrc",
                body="b",
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()
        assert evaluate_stream_cursor_step(db, act_u1, cursor_token=cur_u1, meta=meta, now_utc=now, org_enabled=True).kind == "silent"
        prune_expired_space_changelog(db, prune_through_seq=load_space_acl_state(db, sp_id).head_seq, now=now)
        assert evaluate_stream_cursor_step(db, act_u1, cursor_token=cur_u1, meta=meta, now_utc=now, org_enabled=True).kind == "silent"

        db.add(
            NotificationRecord(
                id="ntf_vv_vis",
                notification_id="ntf_vv_vis",
                space_id=sp_id,
                recipient_user_id=u1_id,
                transition_key="tk_vv_v",
                notification_type="completion",
                source_type="session",
                source_id=sid_v,
                session_id=sid_v,
                title="VisSrc",
                body="b",
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()
        step_vv = evaluate_stream_cursor_step(db, act_u1, cursor_token=cur_u1, meta=meta, now_utc=now, org_enabled=True)
        assert step_vv.kind == "changes" and step_vv.changes[0]["entity_id"] == "ntf_vv_vis"
        prune_expired_space_changelog(db, prune_through_seq=load_space_acl_state(db, sp_id).head_seq, now=now)
        assert evaluate_stream_cursor_step(db, act_u1, cursor_token=cur_u1, meta=meta, now_utc=now, org_enabled=True).kind == "resync_required"

        # 4) Recipient reassignment (u1 -> u2 in same visible container sid_v):
        #    Even when max_events=1 stops BEFORE the old-side 'delete', u1's pending 'upsert' is intercepted by
        #    `live_notif.recipient_user_id == actor.user.id`!
        cur_u1 = evaluate_stream_cursor_step(db, act_u1, cursor_token="", meta=meta, now_utc=now, org_enabled=True).cursor_to_emit
        db.add(
            NotificationRecord(
                id="ntf_reassign",
                notification_id="ntf_reassign",
                space_id=sp_id,
                recipient_user_id=u1_id,
                transition_key="tk_re",
                notification_type="completion",
                source_type="session",
                source_id=sid_v,
                session_id=sid_v,
                title="Reassign",
                body="b",
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()
        # Reassign recipient_user_id u1 -> u2 (emits old 'delete' for u1 + new 'upsert' for u2)
        db.execute(
            text("UPDATE notification_records SET recipient_user_id = :u2 WHERE id = 'ntf_reassign'"),
            {"u2": u2_id},
        )
        db.commit()
        # With max_events=1, batch 1 contains ONLY the initial 'upsert' for u1, BEFORE old-side 'delete'!
        # Live check sees live_notif.recipient_user_id == u2 != u1 -> suppresses initial 'upsert', advances to 'delete'!
        step_re = evaluate_stream_cursor_step(
            db, act_u1, cursor_token=cur_u1, meta=meta, now_utc=now, org_enabled=True, max_events=1
        )
        assert step_re.kind == "changes"
        assert [(c["entity_id"], c["op"]) for c in (step_re.changes or [])] == [("ntf_reassign", "delete")]

        # Container migration for same recipient between two long visible containers emits 2 rows (delete + upsert)!
        sid_v2 = (sid_v[:-10] + "V2_8901234")
        db.add(AgentSession(id="sv2_long", space_id=sp_id, session_id=sid_v2, worker_id=w_vis_id, backend="codex", workspace_root="/w", project_name="p", runtime_session_ref="v2"))
        db.commit()
        mark = len(_fetch_changelog_rows_decoded(db, sp_id))
        db.execute(
            text("UPDATE notification_records SET session_id = :sv2, source_id = :sv2 WHERE id = 'ntf_reassign'"),
            {"sv2": sid_v2},
        )
        db.commit()
        cmig = _fetch_changelog_rows_decoded(db, sp_id)[mark:]
        assert [(x["session_id"], x["op"]) for x in cmig] == [(sid_v, "delete"), (sid_v2, "upsert")]

        # 5) SQLite embedded U+0000 at char 101 in a 5,000-char visible session ID in BOTH retained & pruned paths!
        if dialect == "sqlite":
            sid_nul = ("N" * 100) + "\x00" + ("Z" * 4899)
            assert len(sid_nul) == 5000 and sid_nul[100] == "\x00"
            db.add(
                AgentSession(
                    id="s_nul_101",
                    space_id=sp_id,
                    session_id=sid_nul,
                    worker_id=w_vis_id,
                    backend="codex",
                    workspace_root="/w",
                    project_name="p",
                    runtime_session_ref="nul",
                )
            )
            db.commit()
            act_u1_nul = _make_actor(db, sp_id, u1_id)
            cur_nul = evaluate_stream_cursor_step(db, act_u1_nul, cursor_token="", meta=meta, now_utc=now, org_enabled=True).cursor_to_emit
            db.add(
                AgentTimeline(
                    id="tl_nul_101",
                    space_id=sp_id,
                    session_id=sid_nul,
                    seq=1,
                    item_type="assistant_message",
                    role="assistant",
                    text="with nul sid",
                )
            )
            db.commit()
            st_nul_ret = evaluate_stream_cursor_step(db, act_u1_nul, cursor_token=cur_nul, meta=meta, now_utc=now, org_enabled=True)
            assert st_nul_ret.kind == "changes" and st_nul_ret.changes[0]["session_id"] == sid_nul
            prune_expired_space_changelog(db, prune_through_seq=load_space_acl_state(db, sp_id).head_seq, now=now)
            st_nul_prn = evaluate_stream_cursor_step(db, act_u1_nul, cursor_token=cur_nul, meta=meta, now_utc=now, org_enabled=True)
            assert st_nul_prn.kind == "resync_required"


def test_row4_handoff_pruning_py_strip_8192_extra_dirs_400x1e9_and_64_org_chunks(
    dual_db,
) -> None:
    _dialect, _url, _engine, SessionLocal = dual_db
    now = datetime(2026, 12, 7, 9, 0, 0)
    settings = Settings(organization_enabled=True)

    with SessionLocal() as db:
        sp = Space(space_id="spc_r4m", name="R4M", slug="r4m", created_at=now)
        u_creator = User(id="u_r4_cr", email="cr@example.com", password_hash="h", role="operator", is_active=True, created_at=now)
        u_peer = User(id="u_r4_pr", email="pr@example.com", password_hash="h", role="operator", is_active=True, created_at=now)
        db.add_all([sp, u_creator, u_peer])
        db.flush()
        db.add_all(
            [
                SpaceMembership(space_id="spc_r4m", user_id="u_r4_cr", role="operator", created_at=now),
                SpaceMembership(space_id="spc_r4m", user_id="u_r4_pr", role="viewer", created_at=now),
                Worker(
                    id="w_r4_pub",
                    space_id="spc_r4m",
                    worker_id="wid_r4_pub",
                    machine_name="M",
                    os="linux",
                    token_hash="h",
                    workspace_roots_json='["/public", "/allowed_extra"]',
                ),
                Worker(
                    id="w_r4_hid",
                    space_id="spc_r4m",
                    worker_id="wid_r4_hid",
                    machine_name="MH",
                    os="linux",
                    token_hash="h",
                    workspace_roots_json='["/secret"]',
                ),
            ]
        )
        db.flush()
        for uid, caps in (
            ("u_r4_cr", ["worker.read", "worker.execute", "session.read", "session.control", "file.read"]),
            ("u_r4_pr", ["worker.read", "session.read", "file.read"]),
        ):
            db.add(
                WorkerGrant(
                    worker_grant_id=f"wg_r4_{uid}",
                    space_id="spc_r4m",
                    worker_id="wid_r4_pub",
                    user_id=uid,
                    capabilities_json=json.dumps(caps),
                    state="active",
                    version=1,
                    created_by="u_r4_cr",
                    created_at=now,
                    updated_at=now,
                )
            )
        s_v = AgentSession(
            id="s_r4_v",
            space_id="spc_r4m",
            session_id="V",
            worker_id="wid_r4_pub",
            backend="codex",
            workspace_root="/public",
            project_name="pub",
            runtime_session_ref="v",
        )
        s_h = AgentSession(
            id="s_r4_h",
            space_id="spc_r4m",
            session_id="H",
            worker_id="wid_r4_hid",
            backend="codex",
            workspace_root="/secret",
            project_name="sec",
            runtime_session_ref="h",
        )
        proj_r4 = WorkProject(
            project_id="prj_r4_1",
            space_id="spc_r4m",
            name="P1",
            created_by="u_r4_cr",
            created_at=now,
            updated_at=now,
        )
        obj_r4 = OrganizationObjective(
            id="obj_r4_1",
            space_id="spc_r4m",
            title="Obj1",
            description="d",
            criteria_json="[]",
            project_ids_json='["prj_r4_1"]',
            state="active",
            version=1,
            content_version=1,
            created_by="u_r4_cr",
        )
        db.add_all([s_v, s_h, proj_r4, obj_r4])
        db.flush()
        grant_project_creator(db, proj_r4, "u_r4_cr")
        repo_r4 = RepositoryRef(
            repository_ref_id="rep_r4_1",
            space_id="spc_r4m",
            project_id="prj_r4_1",
            vcs_kind="git",
            remote_fingerprint="4" * 64,
            base_commit="4" * 40,
            version=1,
            created_by_actor_class="user",
            created_by_actor_id="u_r4_cr",
            created_at=now,
        )
        db.add(repo_r4)
        db.flush()
        db.add(
            WorkspaceBinding(
                workspace_binding_id="wb_r4_pub",
                space_id="spc_r4m",
                project_id="prj_r4_1",
                repository_ref_id="rep_r4_1",
                worker_id="wid_r4_pub",
                workspace_root="/public",
                workspace_root_key="5" * 64,
                remote_fingerprint="4" * 64,
                observed_base_commit="4" * 40,
                state="active",
                version=1,
                created_by_actor_class="user",
                created_by_actor_id="u_r4_cr",
                created_at=now,
                updated_at=now,
            )
        )
        # Also grant u_r4_pr project.read + session.read + file.read on prj_r4_1 so /public remains readable to u_r4_pr!
        db.add(
            ProjectGrant(
                project_grant_id="pg_r4_pr_pub",
                space_id="spc_r4m",
                project_id="prj_r4_1",
                user_id="u_r4_pr",
                capabilities_json=json.dumps(["project.read", "session.read", "file.read"]),
                state="active",
                version=1,
                created_by="u_r4_cr",
                created_at=now,
                updated_at=now,
            )
        )
        db.flush()
        act_cr_seed = _make_actor(db, "spc_r4m", "u_r4_cr")
        set_setting(
            db,
            scope_type="model_context_user",
            scope_id=policy_scope(act_cr_seed, "user", "u_r4_cr"),
            key=MODEL_CONTEXT_KEY,
            value={"allow_model_send": True, "version": 1},
        )
        set_setting(
            db,
            scope_type="model_context_project",
            scope_id=policy_scope(act_cr_seed, "project", "prj_r4_1"),
            key=MODEL_CONTEXT_KEY,
            value={"allow_model_send": True, "version": 1},
        )
        db.commit()

        meta = load_sync_snapshot_meta(db, settings)
        act_cr = _make_actor(db, "spc_r4m", "u_r4_cr")
        act_pr = _make_actor(db, "spc_r4m", "u_r4_pr")

        # 1) Valid vs stale handoff_authorization dict after job delete + prune on BOTH 'job' and 'notif_job'!
        valid_ha = {"source": source_guard(db, act_cr, s_v)}
        stale_ha = {"source": {**valid_ha["source"], "stale_version": 9999}}

        cur_cr = evaluate_stream_cursor_step(db, act_cr, cursor_token="", meta=meta, now_utc=now, org_enabled=True).cursor_to_emit
        j_valid_ha = Job(
            id="jr_ha_valid",
            space_id="spc_r4m",
            job_id="job_ha_valid",
            kind="session_fork",
            target_session_id="V",
            worker_id="wid_r4_pub",
            payload_json=dumps_json({"handoff_authorization": valid_ha}),
            created_by="u_r4_cr",
        )
        db.add(j_valid_ha)
        db.flush()
        n_valid_ha = NotificationRecord(
            id="nr_ha_valid",
            notification_id="ntf_ha_valid",
            space_id="spc_r4m",
            recipient_user_id="u_r4_cr",
            transition_key="tk_ha_v",
            notification_type="completion",
            source_type="job",
            source_id="job_ha_valid",
            session_id="V",
            title="T",
            body="B",
        )
        db.add(n_valid_ha)
        db.commit()
        db.delete(n_valid_ha)
        db.flush()
        db.delete(j_valid_ha)
        db.commit()
        prune_expired_space_changelog(db, prune_through_seq=load_space_acl_state(db, "spc_r4m").head_seq, now=now)
        # Valid handoff_authorization -> resync_required for creator (and Silent for non-creator u_r4_pr!)
        assert evaluate_stream_cursor_step(db, act_cr, cursor_token=cur_cr, meta=meta, now_utc=now, org_enabled=True).kind == "resync_required"

        # Stale handoff_authorization -> Silent even for creator! (Delete notification BEFORE deleting source job so both get 'notif_job' & 'job', NOT 'notif_job_none'!)
        cur_cr_stale = evaluate_stream_cursor_step(db, act_cr, cursor_token="", meta=meta, now_utc=now, org_enabled=True).cursor_to_emit
        j_stale_ha = Job(
            id="jr_ha_stale",
            space_id="spc_r4m",
            job_id="job_ha_stale",
            kind="session_fork",
            target_session_id="V",
            worker_id="wid_r4_pub",
            payload_json=dumps_json({"handoff_authorization": stale_ha}),
            created_by="u_r4_cr",
        )
        db.add(j_stale_ha)
        db.flush()
        n_stale_ha = NotificationRecord(
            id="nr_ha_stale",
            notification_id="ntf_ha_stale",
            space_id="spc_r4m",
            recipient_user_id="u_r4_cr",
            transition_key="tk_ha_s",
            notification_type="completion",
            source_type="job",
            source_id="job_ha_stale",
            session_id="V",
            title="T",
            body="B",
        )
        db.add(n_stale_ha)
        db.commit()
        db.delete(n_stale_ha)
        db.flush()
        db.delete(j_stale_ha)
        db.commit()
        prune_expired_space_changelog(db, prune_through_seq=load_space_acl_state(db, "spc_r4m").head_seq, now=now)
        assert evaluate_stream_cursor_step(db, act_cr, cursor_token=cur_cr_stale, meta=meta, now_utc=now, org_enabled=True).kind == "silent"

        # 2) Non-creator readable `handoff_authorization = {}` + 8,192-byte path `session_fork` pruned -> resync_required for u_r4_pr!
        cur_pr = evaluate_stream_cursor_step(db, act_pr, cursor_token="", meta=meta, now_utc=now, org_enabled=True).cursor_to_emit
        j_empty_ha = Job(
            id="jr_ha_empty_8k",
            space_id="spc_r4m",
            job_id="job_ha_empty_8k",
            kind="session_fork",
            target_session_id="V",
            worker_id="wid_r4_pub",
            payload_json=dumps_json({"handoff_authorization": {}, "big_pad": "/public/" + ("p" * 8192)}),
            created_by="u_r4_cr",
        )
        db.add(j_empty_ha)
        db.commit()
        prune_expired_space_changelog(db, prune_through_seq=load_space_acl_state(db, "spc_r4m").head_seq, now=now)
        assert evaluate_stream_cursor_step(db, act_pr, cursor_token=cur_pr, meta=meta, now_utc=now, org_enabled=True).kind == "resync_required"

        # 3) `py_strip` 29 Python Unicode whitespace codepoints parity (`"\t"`, `"\tV\n"`, `"   "` + hidden `payload.session_id` fallback, `\u00a0`, `\u3000`)!
        py_ws_all = "".join(
            chr(cp)
            for cp in (
                0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x1C, 0x1D, 0x1E, 0x1F, 0x20,
                0x85, 0xA0, 0x1680, 0x2000, 0x2001, 0x2002, 0x2003, 0x2004,
                0x2005, 0x2006, 0x2007, 0x2008, 0x2009, 0x200A, 0x2028, 0x2029,
                0x202F, 0x205F, 0x3000,
            )
        )
        cur_pr_ws = evaluate_stream_cursor_step(db, act_pr, cursor_token="", meta=meta, now_utc=now, org_enabled=True).cursor_to_emit
        # Empty `payload.target_session_id = ""` + whitespace-wrapped hidden `payload.session_id` (forced approx via >4096B pad) -> resolves to "H" -> Silent for u_r4_pr!
        j_ws_hid = Job(
            id="jr_ws_hid",
            space_id="spc_r4m",
            job_id="job_ws_hid",
            kind="session_input",
            target_session_id=None,
            worker_id="wid_r4_pub",
            payload_json=dumps_json({"target_session_id": "", "session_id": f"{py_ws_all}H{py_ws_all}", "pad": "x" * 5000}),
            created_by="u_r4_cr",
        )
        db.add(j_ws_hid)
        db.commit()
        assert evaluate_stream_cursor_step(db, act_pr, cursor_token=cur_pr_ws, meta=meta, now_utc=now, org_enabled=True).kind == "silent"
        prune_expired_space_changelog(db, prune_through_seq=load_space_acl_state(db, "spc_r4m").head_seq, now=now)
        assert evaluate_stream_cursor_step(db, act_pr, cursor_token=cur_pr_ws, meta=meta, now_utc=now, org_enabled=True).kind == "silent"

        # `"   "` truthy whitespace `payload.target_session_id` + hidden `payload.session_id = "H"` -> `"   "` wins `or` and strips to `None` (`job_approx_root` on `/secret` -> Silent)!
        j_ws_spaces = Job(
            id="jr_ws_spaces",
            space_id="spc_r4m",
            job_id="job_ws_spaces",
            kind="session_input",
            target_session_id=None,
            worker_id="wid_r4_pub",
            workspace_root="/secret",
            payload_json=dumps_json({"target_session_id": "   ", "session_id": "H", "pad": "x" * 5000}),
            created_by="u_r4_cr",
        )
        db.add(j_ws_spaces)
        db.commit()
        assert evaluate_stream_cursor_step(db, act_pr, cursor_token=cur_pr_ws, meta=meta, now_utc=now, org_enabled=True).kind == "silent"
        prune_expired_space_changelog(db, prune_through_seq=load_space_acl_state(db, "spc_r4m").head_seq, now=now)
        assert evaluate_stream_cursor_step(db, act_pr, cursor_token=cur_pr_ws, meta=meta, now_utc=now, org_enabled=True).kind == "silent"

        # Single tab `"\t"` in `payload.target_session_id` on hidden root `/secret` -> `py_strip("\t") == ""` -> `eff_sid` is None -> Silent!
        j_ws_tab = Job(
            id="jr_ws_tab",
            space_id="spc_r4m",
            job_id="job_ws_tab",
            kind="session_input",
            target_session_id=None,
            worker_id="wid_r4_pub",
            workspace_root="/secret",
            payload_json=dumps_json({"target_session_id": "\t", "pad": "x" * 5000}),
            created_by="u_r4_cr",
        )
        db.add(j_ws_tab)
        db.commit()
        assert evaluate_stream_cursor_step(db, act_pr, cursor_token=cur_pr_ws, meta=meta, now_utc=now, org_enabled=True).kind == "silent"

        # `"\tV\n"` wrapped visible session ID in forced approx -> resolves via `py_strip` to `"V"` -> visible!
        j_ws_vis = Job(
            id="jr_ws_vis",
            space_id="spc_r4m",
            job_id="job_ws_vis",
            kind="session_input",
            target_session_id=None,
            worker_id="wid_r4_pub",
            payload_json=dumps_json({"target_session_id": "\tV\n", "pad": "x" * 5000}),
            created_by="u_r4_cr",
        )
        db.add(j_ws_vis)
        db.commit()
        st_ws_vis = evaluate_stream_cursor_step(db, act_pr, cursor_token=cur_pr_ws, meta=meta, now_utc=now, org_enabled=True)
        assert st_ws_vis.kind == "changes" and st_ws_vis.changes[0]["entity_id"] == "job_ws_vis"

        # 4) Allowed base `/public` + 8,192-path `file_read` with 1 disallowed extra dir `/forbidden`:
        #    - Retained `upsert` -> 0 frames (`kind == "silent"`, live exact re-check blocks leak!)
        #    - Retained `delete` -> bounded `resync_required`
        #    - Narrowing from all-allowed `["/allowed_extra"]` -> `["/allowed_extra", "/forbidden"]` emits old-side approx `'delete'` + new `'upsert'` (2 rows) -> `resync_required`!
        cur_pr_ed = evaluate_stream_cursor_step(db, act_pr, cursor_token="", meta=meta, now_utc=now, org_enabled=True).cursor_to_emit
        j_disallowed = Job(
            id="jr_ed_dis",
            space_id="spc_r4m",
            job_id="job_ed_dis",
            kind="file_read",
            worker_id="wid_r4_pub",
            workspace_root="/public",
            payload_json=dumps_json(
                {
                    "path": "a.txt",
                    "controls": {"extra_workspace_dirs": ["/allowed_extra/" + ("d" * 8192), "/forbidden"]},
                }
            ),
            created_by="u_r4_cr",
        )
        db.add(j_disallowed)
        db.commit()
        # Retained upsert -> 0 frames!
        assert evaluate_stream_cursor_step(db, act_pr, cursor_token=cur_pr_ed, meta=meta, now_utc=now, org_enabled=True).kind == "silent"
        # Retained delete -> bounded resync_required!
        db.delete(j_disallowed)
        db.commit()
        assert evaluate_stream_cursor_step(db, act_pr, cursor_token=cur_pr_ed, meta=meta, now_utc=now, org_enabled=True).kind == "resync_required"

        # Narrowing from all-allowed to containing 1 disallowed extra dir emits 2 rows & triggers resync_required!
        j_narrow = Job(
            id="jr_ed_narrow",
            space_id="spc_r4m",
            job_id="job_ed_narrow",
            kind="file_read",
            worker_id="wid_r4_pub",
            workspace_root="/public",
            payload_json=dumps_json(
                {"path": "a.txt", "controls": {"extra_workspace_dirs": ["/allowed_extra/" + ("e" * 4200)]}}
            ),
            created_by="u_r4_cr",
        )
        db.add(j_narrow)
        db.commit()
        cur_pr_before_narrow = evaluate_stream_cursor_step(db, act_pr, cursor_token="", meta=meta, now_utc=now, org_enabled=True).cursor_to_emit
        mark = len(_fetch_changelog_rows_decoded(db, "spc_r4m"))
        j_narrow.payload_json = dumps_json(
            {"path": "a.txt", "controls": {"extra_workspace_dirs": ["/allowed_extra/" + ("e" * 4200), "/forbidden"]}}
        )
        db.commit()
        narrow_rows = _fetch_changelog_rows_decoded(db, "spc_r4m")[mark:]
        assert [(x["op"], x["scope_kind"]) for x in narrow_rows] == [
            ("delete", "job_approx_root"),
            ("upsert", "job_approx_root"),
        ]
        assert evaluate_stream_cursor_step(db, act_pr, cursor_token=cur_pr_before_narrow, meta=meta, now_utc=now, org_enabled=True).kind == "resync_required"

        # 5) 400 * 1e9 scientific notation array in `notif_job` -> byte-preserving `notif_job_sha256` <= 4096B!
        sci_dirs = '["/public",' + ",".join(["1e9"] * 400) + "]"
        raw_sci_payload = '{"controls":{"extra_workspace_dirs":' + sci_dirs + "}}"
        j_sci = Job(
            id="jr_sci_400",
            space_id="spc_r4m",
            job_id="job_sci_400",
            kind="session_input",
            target_session_id="V",
            worker_id="wid_r4_pub",
            payload_json=raw_sci_payload,
            created_by="u_r4_cr",
        )
        db.add(j_sci)
        db.flush()
        n_sci = NotificationRecord(
            id="nr_sci_400",
            notification_id="ntf_sci_400",
            space_id="spc_r4m",
            recipient_user_id="u_r4_pr",
            transition_key="tk_sci_400",
            notification_type="completion",
            source_type="job",
            source_id="job_sci_400",
            session_id="V",
            title="Sci",
            body="b",
        )
        db.add(n_sci)
        db.commit()
        sci_cl = [r for r in _fetch_changelog_rows_decoded(db, "spc_r4m") if r["entity_id"] == "ntf_sci_400"]
        assert len(sci_cl) == 1 and sci_cl[0]["scope_kind"] == "notif_job" and sci_cl[0]["scope_bytes"] <= 3930
        prune_expired_space_changelog(db, prune_through_seq=load_space_acl_state(db, "spc_r4m").head_seq, now=now)
        wm_sci = db.execute(
            text(
                "SELECT scope_kind, LENGTH(CAST(scope_json AS BLOB)) FROM space_pruned_scope_watermarks "
                "WHERE space_id = 'spc_r4m' AND scope_kind = 'notif_job_sha256'"
            )
            if db.connection().dialect.name == "sqlite"
            else text(
                "SELECT scope_kind, octet_length(scope_json) FROM space_pruned_scope_watermarks "
                "WHERE space_id = 'spc_r4m' AND scope_kind = 'notif_job_sha256'"
            )
        ).all()
        assert len(wm_sci) >= 1 and all(int(r[1]) <= 4096 for r in wm_sci)

        # 6) 64-project organization notification chunking (`notif_org_chunk_sha256`):
        #    - When u_r4_pr has 1 unrelated readable project (and 64 target projects are hidden) -> Case 6 Silent / Ordinary update!
        #    - Positive control: when all 64 target projects are readable by u_r4_cr -> `resync_required`!
        p_unrel = WorkProject(project_id="prj_unrel", space_id="spc_r4m", name="Unrel", created_by="u_r4_cr")
        db.add(p_unrel)
        db.flush()
        db.add(
            ProjectGrant(
                project_grant_id="pg_pr_unrel",
                space_id="spc_r4m",
                project_id="prj_unrel",
                user_id="u_r4_pr",
                capabilities_json=json.dumps(["project.read"]),
                state="active",
                version=1,
                created_by="u_r4_cr",
                created_at=now,
                updated_at=now,
            )
        )
        pids_64 = []
        for pidx in range(64):
            pid = f"prj_64_{pidx:03d}"
            pids_64.append(pid)
            wp = WorkProject(project_id=pid, space_id="spc_r4m", name=pid, created_by="u_r4_cr")
            db.add(wp)
            db.flush()
            grant_project_creator(db, wp, "u_r4_cr")

        obj_64 = OrganizationObjective(
            id="obj_64_projs",
            space_id="spc_r4m",
            title="Obj64",
            description="d",
            criteria_json="[]",
            project_ids_json=json.dumps(pids_64),
            state="active",
            version=1,
            content_version=1,
            created_by="u_r4_cr",
        )
        db.add(obj_64)
        db.commit()

        act_pr = _make_actor(db, "spc_r4m", "u_r4_pr")
        act_cr = _make_actor(db, "spc_r4m", "u_r4_cr")
        cur_pr_64 = evaluate_stream_cursor_step(db, act_pr, cursor_token="", meta=meta, now_utc=now, org_enabled=True).cursor_to_emit
        cur_cr_64 = evaluate_stream_cursor_step(db, act_cr, cursor_token="", meta=meta, now_utc=now, org_enabled=True).cursor_to_emit

        db.add_all(
            [
                NotificationRecord(
                    id="ntf_64_pr",
                    notification_id="ntf_64_pr",
                    space_id="spc_r4m",
                    recipient_user_id="u_r4_pr",
                    transition_key="tk_64_pr",
                    notification_type="completion",
                    source_type="organization_objective",
                    source_id="obj_64_projs",
                    session_id=None,
                    title="64H",
                    body="b",
                ),
                NotificationRecord(
                    id="ntf_64_cr",
                    notification_id="ntf_64_cr",
                    space_id="spc_r4m",
                    recipient_user_id="u_r4_cr",
                    transition_key="tk_64_cr",
                    notification_type="completion",
                    source_type="organization_objective",
                    source_id="obj_64_projs",
                    session_id=None,
                    title="64V",
                    body="b",
                ),
            ]
        )
        db.commit()
        prune_expired_space_changelog(db, prune_through_seq=load_space_acl_state(db, "spc_r4m").head_seq, now=now)
        # Retaining a visible session update "12" after pruning the 64-project hidden org notification -> Case 6 Ordinary update!
        db.execute(text("UPDATE agent_sessions SET last_message = 'after-64-prune' WHERE id = 's_r4_v'"))
        db.commit()

        st_pr_64 = evaluate_stream_cursor_step(db, act_pr, cursor_token=cur_pr_64, meta=meta, now_utc=now, org_enabled=True)
        assert st_pr_64.kind == "changes" and len(st_pr_64.changes or []) == 1 and st_pr_64.changes[0]["session_id"] == "V"
        st_cr_64 = evaluate_stream_cursor_step(db, act_cr, cursor_token=cur_cr_64, meta=meta, now_utc=now, org_enabled=True)
        assert st_cr_64.kind == "resync_required"


def test_row4_full_payload_handoff_truthy_matrix_open_connector_and_mixed_batch_watermarks(
    dual_db,
) -> None:
    """Verify exact & fallback trigger scope selection across all edge payloads + created_by NULL/''/non-empty + open-connector."""
    dialect, _url, _engine, SessionLocal = dual_db
    now = datetime(2026, 12, 7, 10, 0, 0)
    settings = Settings(organization_enabled=False)

    with SessionLocal() as db:
        sp = Space(space_id="spc_hm", name="HM", slug="hm", created_at=now)
        u_cr = User(id="u_hm_cr", email="hmcr@example.com", password_hash="h", role="operator", is_active=True, created_at=now)
        u_rd = User(id="u_hm_rd", email="hmrd@example.com", password_hash="h", role="operator", is_active=True, created_at=now)
        db.add_all([sp, u_cr, u_rd])
        db.flush()
        db.add_all(
            [
                SpaceMembership(space_id="spc_hm", user_id="u_hm_cr", role="operator", created_at=now),
                SpaceMembership(space_id="spc_hm", user_id="u_hm_rd", role="viewer", created_at=now),
                Worker(id="w_hm_1", space_id="spc_hm", worker_id="wid_hm", machine_name="M", os="linux", token_hash="h"),
                Worker(id="w_hm_oc", space_id="spc_hm", worker_id="open-connector", machine_name="OC", os="linux", token_hash="h"),
                AgentSession(
                    id="s_hm_v",
                    space_id="spc_hm",
                    session_id="V",
                    worker_id="wid_hm",
                    backend="codex",
                    workspace_root="/hm",
                    project_name="hm",
                    runtime_session_ref="v",
                ),
            ]
        )
        db.flush()
        for uid in ("u_hm_cr", "u_hm_rd"):
            db.add(
                WorkerGrant(
                    worker_grant_id=f"wg_hm_{uid}",
                    space_id="spc_hm",
                    worker_id="wid_hm",
                    user_id=uid,
                    capabilities_json=json.dumps(["worker.read", "session.read", "file.read"]),
                    state="active",
                    version=1,
                    created_by="u_hm_cr",
                    created_at=now,
                    updated_at=now,
                )
            )
        db.commit()

        # 1) Compact 49B `{"handoff_authorization":true,"comment":1e140000}` (no \u0000) MUST hit Level-1 EXACT `'job'` & `'notif_job'` on BOTH SQLite and PG 15!
        compact_49 = '{"handoff_authorization":true,"comment":1e140000}'
        assert len(compact_49.encode("utf-8")) == 49
        mark = len(_fetch_changelog_rows_decoded(db, "spc_hm"))
        db.add(
            Job(
                id="jr_c49",
                space_id="spc_hm",
                job_id="job_c49",
                kind="session_fork",
                target_session_id="V",
                worker_id="wid_hm",
                payload_json=compact_49,
                created_by="u_hm_cr",
            )
        )
        db.flush()
        db.add(
            NotificationRecord(
                id="nr_c49",
                notification_id="ntf_c49",
                space_id="spc_hm",
                recipient_user_id="u_hm_cr",
                transition_key="tk_c49",
                notification_type="completion",
                source_type="job",
                source_id="job_c49",
                session_id="V",
                title="C49",
                body="b",
            )
        )
        db.commit()
        c49_rows = _fetch_changelog_rows_decoded(db, "spc_hm")[mark:]
        assert [(r["entity_type"], r["scope_kind"]) for r in c49_rows] == [
            ("job", "job"),
            ("notification", "notif_job"),
        ]

        # 2) Short payloads without `\u0000`: valid surrogate pair `"\ud83d\ude00"` & literal `"\\ud800"` -> exact `'job'`/`'notif_job'` on BOTH dialects;
        #    lone surrogate `"\ud800"` -> exact on SQLite (decoded losslessly via CAST AS BLOB + surrogatepass!), creator-approx on PG!
        for tag, doc, exp_pg_job, exp_pg_ntf in (
            ("pair", '{"handoff_authorization":true,"comment":"\\ud83d\\ude00"}', "job", "notif_job"),
            ("litbs", '{"handoff_authorization":true,"comment":"\\\\ud800"}', "job", "notif_job"),
            ("lone", '{"handoff_authorization":true,"comment":"\\ud800"}', "job_approx_creator", "notif_job_approx_creator"),
        ):
            mark = len(_fetch_changelog_rows_decoded(db, "spc_hm"))
            db.add(
                Job(
                    id=f"jr_sur_{tag}",
                    space_id="spc_hm",
                    job_id=f"job_sur_{tag}",
                    kind="session_fork",
                    target_session_id="V",
                    worker_id="wid_hm",
                    payload_json=doc,
                    created_by="u_hm_cr",
                )
            )
            db.flush()
            db.add(
                NotificationRecord(
                    id=f"nr_sur_{tag}",
                    notification_id=f"ntf_sur_{tag}",
                    space_id="spc_hm",
                    recipient_user_id="u_hm_cr",
                    transition_key=f"tk_sur_{tag}",
                    notification_type="completion",
                    source_type="job",
                    source_id=f"job_sur_{tag}",
                    session_id="V",
                    title="S",
                    body="b",
                )
            )
            db.commit()
            s_rows = _fetch_changelog_rows_decoded(db, "spc_hm")[mark:]
            if dialect == "sqlite":
                assert [(r["entity_type"], r["scope_kind"]) for r in s_rows] == [("job", "job"), ("notification", "notif_job")]
            else:
                assert [(r["entity_type"], r["scope_kind"]) for r in s_rows] == [("job", exp_pg_job), ("notification", exp_pg_ntf)]

        # 3) Forced-approx (`"comment":"a\u0000b"`) full `payload_handoff_truthy` matrix across `created_by in (None, "", "u_hm_cr")`!
        forced_cases: list[tuple[str, str, bool]] = [
            ("long_mantissa_neg_exp", '{"handoff_authorization":' + ("1" + "0" * 10000 + "e-99999999999") + ',"comment":"a\\u0000b"}', False),
            ("overlong_int_4500", '{"handoff_authorization":' + ("9" * 4500) + ',"comment":"a\\u0000b"}', False),
            ("depth_64_true", '{"handoff_authorization":' + ("[" * 63) + "0" + ("]" * 63) + ',"comment":"a\\u0000b"}', True),
            ("depth_65_false", '{"handoff_authorization":' + ("[" * 64) + "0" + ("]" * 64) + ',"comment":"a\\u0000b"}', False),
            ("depth_1100_false", '{"handoff_authorization":' + ("[" * 1099) + "0" + ("]" * 1099) + ',"comment":"a\\u0000b"}', False),
            ("quoted_1100_true", '{"handoff_authorization":"' + ("[" * 1100) + '","comment":"a\\u0000b"}', True),
            ("top_arr", "[]", False),
            ("top_null", "null", False),
            ("top_int", "1", False),
            ("top_str", '"word"', False),
            ("top_true", "true", False),
            ("top_false", "false", False),
            ("top_nan", "NaN", False),
            ("top_inf", "Infinity", False),
            ("top_ninf", "-Infinity", False),
            ("sub_zero_1e400", '{"handoff_authorization":1e-400,"comment":"a\\u0000b"}', False),
            ("sub_half_even_false", '{"handoff_authorization":2.47032822920623272e-324,"comment":"a\\u0000b"}', False),
            ("sub_above_half_true", '{"handoff_authorization":2.47032822920623273e-324,"comment":"a\\u0000b"}', True),
            ("huge_exp_true", '{"handoff_authorization":1e140000,"comment":"a\\u0000b"}', True),
            ("bare_inf_true", '{"handoff_authorization":Infinity}', True),
            ("bare_ninf_true", '{"handoff_authorization":-Infinity}', True),
            ("bare_nan_true", '{"handoff_authorization":NaN}', True),
            ("plus_inf_false", '{"handoff_authorization":+Infinity}', False),
            ("str_lone_sur_true", '{"handoff_authorization":"\\ud800","comment":"a\\u0000b"}', True),
            ("str_nul_esc_true", '{"handoff_authorization":"\\u0000"}', True),
            ("lone_sur_comment", '{"handoff_authorization":true,"comment":"a\\u0000b","comment2":"\\ud800"}', True),
            ("esc_key_true", '{"handoff\\u005fauthorization":{"a":1},"comment":"a\\u0000b"}', True),
            ("dup_key_last_empty", '{"handoff_authorization":{"a":1},"handoff_authorization":{},"comment":"a\\u0000b"}', False),
            ("dup_key_last_truthy", '{"handoff_authorization":{},"handoff_authorization":{"a":1},"comment":"a\\u0000b"}', True),
            ("nul_suffix_key_false", '{"handoff_authorization\\u0000suffix":true}', False),
            ("empty_obj_false", '{"comment":"a\\u0000b"}', False),
        ]

        for cname, raw_p, exp_truthy in forced_cases:
            # Verify Python predicate parity on every non-deny-or-deny case:
            if cname not in ("overlong_int_4500", "depth_65_false", "depth_1100_false"):
                assert payload_handoff_truthy_py(raw_p) is exp_truthy, f"Python mismatch on {cname}"
            else:
                assert payload_handoff_truthy_py(raw_p) is False

            for c_idx, creator_val in enumerate((None, "", "u_hm_cr")):
                jid = f"j_{cname}_{c_idx}"
                nid = f"n_{cname}_{c_idx}"
                mark = len(_fetch_changelog_rows_decoded(db, "spc_hm"))
                j_row = Job(
                    id=f"jr_{cname}_{c_idx}",
                    space_id="spc_hm",
                    job_id=jid,
                    kind="session_fork",
                    target_session_id="V",
                    worker_id="wid_hm",
                    payload_json=raw_p,
                    created_by=creator_val,
                )
                db.add(j_row)
                db.flush()
                db.add(
                    NotificationRecord(
                        id=f"nr_{cname}_{c_idx}",
                        notification_id=nid,
                        space_id="spc_hm",
                        recipient_user_id="u_hm_rd",
                        transition_key=f"tk_{cname}_{c_idx}",
                        notification_type="completion",
                        source_type="job",
                        source_id=jid,
                        session_id="V",
                        title="T",
                        body="b",
                    )
                )
                db.commit()
                # Also exercise AFTER UPDATE raw_job_auth_identity comparison on bare Infinity/-Infinity/NaN (0 malformed JSON error on SQLite!)
                if cname in ("bare_inf_true", "bare_ninf_true", "bare_nan_true"):
                    j_row.status = "succeeded"
                    db.commit()

                emitted = _fetch_changelog_rows_decoded(db, "spc_hm")[mark:]
                j_sk = emitted[0]["scope_kind"]
                n_sk = emitted[1]["scope_kind"]
                assert all(r["scope_bytes"] <= 4096 for r in emitted)

                if exp_truthy:
                    if not creator_val:
                        assert j_sk == "notif_none" and n_sk == "notif_none", f"{cname} creator={creator_val!r}: got {(j_sk, n_sk)}"
                    else:
                        assert j_sk == "job_approx_creator" and n_sk == "notif_job_approx_creator", f"{cname}: got {(j_sk, n_sk)}"
                else:
                    assert j_sk == "job_approx_session" and n_sk == "notif_job_approx_session", f"{cname}: got {(j_sk, n_sk)}"

        # 4) Mixed-batch pruning: unmatchable `created_by IS NULL` / `''` rows produce 0 watermarks while visible sibling produces 1 watermark!
        db.execute(text("DELETE FROM space_pruned_scope_watermarks WHERE space_id = 'spc_hm'"))
        db.execute(text("DELETE FROM space_changelog WHERE space_id = 'spc_hm'"))
        db.commit()
        mark = len(_fetch_changelog_rows_decoded(db, "spc_hm"))
        db.add_all(
            [
                Job(
                    id="jr_mix_null",
                    space_id="spc_hm",
                    job_id="job_mix_null",
                    kind="assistant_inference",
                    worker_id="wid_hm",
                    payload_json="{}",
                    created_by=None,
                ),
                Job(
                    id="jr_mix_empty",
                    space_id="spc_hm",
                    job_id="job_mix_empty",
                    kind="assistant_inference",
                    worker_id="wid_hm",
                    payload_json="{}",
                    created_by="",
                ),
                Job(
                    id="jr_mix_vis",
                    space_id="spc_hm",
                    job_id="job_mix_vis",
                    kind="assistant_inference",
                    worker_id="wid_hm",
                    payload_json="{}",
                    created_by="u_hm_cr",
                ),
            ]
        )
        db.commit()
        mix_cl = _fetch_changelog_rows_decoded(db, "spc_hm")[mark:]
        assert [r["scope_kind"] for r in mix_cl] == ["notif_none", "notif_none", "job_inference"]
        res_p = prune_expired_space_changelog(
            db, prune_through_seq=load_space_acl_state(db, "spc_hm").head_seq, now=now
        )
        assert res_p["pruned_rows"] == 3 and res_p["watermarks_upserted"] == 1

        # 5) `open-connector` visible target with `created_by IS NULL` / `''` on BOTH `assistant_inference` and truthy `session_fork`
        #    -> Precedes `created_by` & handoff checks, emitting `'session'` & `'notif_session'` (ordinary in retained, resync_required when pruned)!
        meta = load_sync_snapshot_meta(db, settings)
        act_rd = _make_actor(db, "spc_hm", "u_hm_rd")
        for oc_idx, (oc_kind, oc_creator, oc_p) in enumerate(
            (
                ("assistant_inference", None, "{}"),
                ("assistant_inference", "", "{}"),
                ("session_fork", None, '{"handoff_authorization":{"x":1},"comment":"a\\u0000b"}'),
                ("session_fork", "", '{"handoff_authorization":{"x":1},"comment":"a\\u0000b"}'),
            )
        ):
            cur_rd = evaluate_stream_cursor_step(db, act_rd, cursor_token="", meta=meta, now_utc=now, org_enabled=False).cursor_to_emit
            j_oc = Job(
                id=f"jr_oc_{oc_idx}",
                space_id="spc_hm",
                job_id=f"job_oc_{oc_idx}",
                kind=oc_kind,
                target_session_id="V",
                worker_id="open-connector",
                payload_json=oc_p,
                created_by=oc_creator,
            )
            db.add(j_oc)
            db.flush()
            db.add(
                NotificationRecord(
                    id=f"nr_oc_{oc_idx}",
                    notification_id=f"ntf_oc_{oc_idx}",
                    space_id="spc_hm",
                    recipient_user_id="u_hm_rd",
                    transition_key=f"tk_oc_{oc_idx}",
                    notification_type="completion",
                    source_type="job",
                    source_id=f"job_oc_{oc_idx}",
                    session_id="V",
                    title="OC",
                    body="b",
                )
            )
            db.commit()
            st_oc_ret = evaluate_stream_cursor_step(db, act_rd, cursor_token=cur_rd, meta=meta, now_utc=now, org_enabled=False)
            assert st_oc_ret.kind == "changes" and len(st_oc_ret.changes or []) == 2
            prune_expired_space_changelog(db, prune_through_seq=load_space_acl_state(db, "spc_hm").head_seq, now=now)
            st_oc_prn = evaluate_stream_cursor_step(db, act_rd, cursor_token=cur_rd, meta=meta, now_utc=now, org_enabled=False)
            assert st_oc_prn.kind == "resync_required"

        # 6) Heterogeneous `notif_job_approx_session`: container V vs delegated target session & `file.read` allowed vs `worker.manage` denied!
        cur_rd_het = evaluate_stream_cursor_step(db, act_rd, cursor_token="", meta=meta, now_utc=now, org_enabled=False).cursor_to_emit
        # u_hm_rd is viewer with ["worker.read", "session.read", "file.read"] -> `provider_login` requires `worker.manage` (DENIED!)
        j_prov = Job(
            id="jr_het_prov",
            space_id="spc_hm",
            job_id="job_het_prov",
            kind="provider_login",
            target_session_id="V",
            worker_id="wid_hm",
            payload_json=json.dumps({"pad": "p" * 5000}),
            created_by="u_hm_cr",
        )
        db.add(j_prov)
        db.flush()
        db.add(
            NotificationRecord(
                id="nr_het_prov",
                notification_id="ntf_het_prov",
                space_id="spc_hm",
                recipient_user_id="u_hm_rd",
                transition_key="tk_het_prov",
                notification_type="completion",
                source_type="job",
                source_id="job_het_prov",
                session_id="V",
                title="Prov",
                body="b",
            )
        )
        db.commit()
        # Denied in BOTH retained and pruned paths!
        assert evaluate_stream_cursor_step(db, act_rd, cursor_token=cur_rd_het, meta=meta, now_utc=now, org_enabled=False).kind == "silent"
        prune_expired_space_changelog(db, prune_through_seq=load_space_acl_state(db, "spc_hm").head_seq, now=now)
        assert evaluate_stream_cursor_step(db, act_rd, cursor_token=cur_rd_het, meta=meta, now_utc=now, org_enabled=False).kind == "silent"


def test_row4_gc_7d_8d_boundary_double_restore_6_equal_head_mutations_and_cold_split_digest(
    dual_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTHUB_JOB_BLOBS_SPLIT_ENABLED", "true")
    get_settings.cache_clear()
    dialect, _url, engine, SessionLocal = dual_db
    now = datetime(2026, 12, 7, 11, 0, 0)
    settings = Settings(organization_enabled=False, job_blobs_split_enabled=True)

    with SessionLocal() as db:
        sp = Space(space_id="spc_d4", name="D4", slug="d4", created_at=now)
        u = User(id="u_d4", email="d4@example.com", password_hash="h", role="admin", is_active=True, created_at=now)
        db.add_all([sp, u])
        db.flush()
        db.add(SpaceMembership(space_id="spc_d4", user_id="u_d4", role="owner", created_at=now))
        w = Worker(
            id="w_d4",
            space_id="spc_d4",
            worker_id="wid_d4",
            machine_name="M",
            os="linux",
            token_hash="h",
            worker_version="1.0.0",
            status="online",
        )
        # Session with execution_status_seq == 0 to verify zero-utcnow() double-read digest stability!
        s = AgentSession(
            id="s_d4",
            space_id="spc_d4",
            session_id="sid_d4",
            worker_id="wid_d4",
            backend="codex",
            workspace_root="/d4",
            project_name="d4",
            runtime_session_ref="r",
            status="running",
            execution_status="",
            execution_status_seq=0,
            execution_status_observed_at=None,
            updated_at=now,
        )
        db.add_all([w, s])
        db.flush()
        grant_worker_creator(db, w, "u_d4")
        db.add_all(
            [
                AgentTimeline(
                    id="tl_d4",
                    space_id="spc_d4",
                    session_id="sid_d4",
                    seq=1,
                    item_type="assistant_message",
                    role="assistant",
                    text="initial timeline",
                    created_at=now,
                    updated_at=now,
                ),
                AgentPermission(
                    id="prm_d4",
                    permission_id="perm_d4",
                    space_id="spc_d4",
                    session_id="sid_d4",
                    worker_id="wid_d4",
                    backend="codex",
                    kind="question",
                    title="T",
                    actions_json='{"choices":["yes"]}',
                    status="pending",
                    created_at=now,
                ),
                Job(
                    id="jr_d4",
                    space_id="spc_d4",
                    job_id="job_d4",
                    kind="session_input",
                    target_session_id="sid_d4",
                    worker_id="wid_d4",
                    status="succeeded",
                    payload_json=json.dumps({"prompt": "hello " + ("P" * 5000)}),
                    result_text="result " + ("R" * 5000),
                    error_text="err " + ("E" * 5000),
                    created_by="u_d4",
                    created_at=now,
                    updated_at=now,
                ),
                NotificationRecord(
                    id="nr_d4",
                    notification_id="ntf_d4",
                    space_id="spc_d4",
                    recipient_user_id="u_d4",
                    transition_key="tk_d4",
                    notification_type="completion",
                    source_type="session",
                    source_id="sid_d4",
                    session_id="sid_d4",
                    title="T",
                    body="B",
                    delivered_at=None,
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )
        db.commit()

        actor = _make_actor(db, "spc_d4", "u_d4")

        # 1) `execution_status_seq == 0` double-read digest identity & zero ORM dirtying!
        d1 = compute_canonical_visible_digest(db, actor, now_utc=now)
        assert not db.dirty and not db.new
        time.sleep(0.01)
        d2 = compute_canonical_visible_digest(db, actor, now_utc=now + timedelta(seconds=30))
        assert d1 == d2 and not db.dirty

        # 2) Cold-split round-trip (`cold_mask == 0` -> `cold_mask == 7` -> `cold_mask == 0`) digest 100% byte-identical!
        set_cold_job_split_mode(engine, "enabled")
        moved = backfill_cold_job_blobs(db, batch_size=25)
        assert moved == 1
        d_cold = compute_canonical_visible_digest(db, _make_actor(db, "spc_d4", "u_d4"), now_utc=now)
        assert d_cold == d1

        disable_and_drain_cold_job_split(engine)
        inlined = inline_all_cold_job_blobs(db, batch_size=25)
        assert inlined == 1
        d_inlined = compute_canonical_visible_digest(db, _make_actor(db, "spc_d4", "u_d4"), now_utc=now)
        assert d_inlined == d1

        # 3) Double restore UUID fence (`rotate_sync_restore_generation` twice -> invalidates cursors & wipes cache!)
        meta_before = load_sync_snapshot_meta(db, settings)
        cur_before = evaluate_stream_cursor_step(db, actor, cursor_token="", meta=meta_before, now_utc=now, org_enabled=False).cursor_to_emit
        with engine.begin() as rconn1:
            rid1 = rotate_sync_restore_generation(rconn1)
        meta_r1 = load_sync_snapshot_meta(db, settings)
        assert meta_r1.restore_id == rid1 and rid1 != meta_before.restore_id
        assert evaluate_stream_cursor_step(db, actor, cursor_token=cur_before, meta=meta_r1, now_utc=now, org_enabled=False).kind == "resync_required"

        cur_r1 = evaluate_stream_cursor_step(db, actor, cursor_token="", meta=meta_r1, now_utc=now, org_enabled=False).cursor_to_emit
        with engine.begin() as rconn2:
            rid2 = rotate_sync_restore_generation(rconn2)
        meta_r2 = load_sync_snapshot_meta(db, settings)
        assert rid2 != rid1
        assert evaluate_stream_cursor_step(db, actor, cursor_token=cur_r1, meta=meta_r2, now_utc=now, org_enabled=False).kind == "resync_required"

        # 4) 6 equal-`head_seq` out-of-band mutations (simulated by temporarily dropping/disabling triggers so head_seq stays identical!)
        #    -> Step 2b `head_logical_digest` catches ALL 6 and returns `resync_required`!
        mutations = [
            ("session.backend", "UPDATE agent_sessions SET backend = 'claude' WHERE id = 's_d4'", {}),
            ("worker.worker_version", "UPDATE workers SET worker_version = '2.0.0' WHERE id = 'w_d4'", {}),
            ("job.result_text", "UPDATE jobs SET result_text = 'mutated-res' WHERE id = 'jr_d4'", {}),
            ("notification.delivered_at", "UPDATE notification_records SET delivered_at = :dt WHERE id = 'nr_d4'", {"dt": now}),
            ("timeline.text", "UPDATE agent_timeline SET text = 'mutated-tl' WHERE id = 'tl_d4'", {}),
            ("permission.actions_json", "UPDATE agent_permissions SET actions_json = '{\"choices\":[\"no\"]}' WHERE id = 'prm_d4'", {}),
        ]
        for m_label, m_sql, m_params in mutations:
            meta_m = load_sync_snapshot_meta(db, settings)
            act_m = _make_actor(db, "spc_d4", "u_d4")
            cur_m = evaluate_stream_cursor_step(db, act_m, cursor_token="", meta=meta_m, now_utc=now, org_enabled=False).cursor_to_emit
            head_before_m = load_space_acl_state(db, "spc_d4").head_seq

            with engine.begin() as c_oob:
                if dialect == "sqlite":
                    uninstall_phase2_triggers(c_oob)
                    c_oob.execute(text(m_sql), m_params)
                else:
                    c_oob.execute(text("SET LOCAL session_replication_role = 'replica'"))
                    c_oob.execute(text(m_sql), m_params)
            if dialect == "sqlite":
                init_database(engine)
            db.expire_all()
            assert load_space_acl_state(db, "spc_d4").head_seq == head_before_m
            st_m = evaluate_stream_cursor_step(
                db, _make_actor(db, "spc_d4", "u_d4"), cursor_token=cur_m, meta=meta_m, now_utc=now, org_enabled=False
            )
            assert st_m.kind == "resync_required" and st_m.reason == "head_digest_mismatch", f"Missed equal-head mutation: {m_label}"

        # 5) 7d / 8d watermark GC boundary: exact 8d (`pruned_at == now - 8d`) is RETAINED; strictly `< now - 8d` advances `watermark_gc_floor_seq`!
        prune_expired_space_changelog(db, prune_through_seq=load_space_acl_state(db, "spc_d4").head_seq, now=now - timedelta(days=8))
        # At exact `now` (`pruned_at == now - 8d` == `gc_cutoff`), 0 watermarks are GC-deleted!
        gc_exact = prune_expired_space_changelog(db, now=now)
        assert gc_exact["watermarks_gc_deleted"] == 0
        assert load_space_acl_state(db, "spc_d4").watermark_gc_floor_seq == 0

        # At `now + 1s` (`pruned_at < gc_cutoff`), watermarks expire and advance `watermark_gc_floor_seq > 0`, forcing old cursors to `resync_required`!
        gc_past = prune_expired_space_changelog(db, now=now + timedelta(seconds=1))
        assert gc_past["watermarks_gc_deleted"] >= 1
        assert load_space_acl_state(db, "spc_d4").watermark_gc_floor_seq > 0
    get_settings.cache_clear()


def test_row4_sse_stream_disabled_503_last_event_id_same_second_commits_heartbeat_and_auth_revoked(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "sse_lifecycle.sqlite3"
    app = create_app(
        Settings(
            database_url=f"sqlite+pysqlite:///{db_file.as_posix()}",
            bootstrap_token="bootstrap-test-token",
            cookie_secure=False,
            rate_limit_enabled=False,
            sync_stream_enabled=False,
        )
    )
    try:
        with TestClient(app) as tc:
            owner = bootstrap_owner(tc, "sse-life@example.com")
            hdrs = auth_headers(owner)
            space_id = owner["space"]["space_id"]

            # 1) STREAM_DISABLED -> 503 with Cache-Control: no-store
            r_dis = tc.get(f"/api/sync/stream?space_id={space_id}", headers=hdrs)
            assert r_dis.status_code == 503
            assert r_dis.headers.get("cache-control") == "no-store"
            assert r_dis.json()["detail"]["code"] == "STREAM_DISABLED"

            app.state.settings.sync_stream_enabled = True
            app.state.sync_stream_poll_interval_seconds = 0.05
            app.state.sync_stream_heartbeat_interval_seconds = 0.15

            raw_mem_cookie = "ahs_sse_revoke_me"
            now = datetime(2026, 12, 7, 12, 0, 0)
            with app.state.SessionLocal() as db:
                w = Worker(id="w_sl", space_id=space_id, worker_id="wid_sl", machine_name="M", os="linux", token_hash="h")
                s = AgentSession(
                    id="s_sl",
                    space_id=space_id,
                    session_id="sid_sl",
                    worker_id="wid_sl",
                    backend="codex",
                    workspace_root="/sl",
                    project_name="sl",
                    runtime_session_ref="r",
                    created_at=now,
                    updated_at=now,
                )
                u_rev = User(id="u_sl_rev", email="rev@example.com", password_hash="h", role="operator", is_active=True, created_at=now)
                db.add_all([w, s, u_rev])
                db.flush()
                grant_worker_creator(db, w, owner["user"]["id"])
                db.add_all(
                    [
                        SpaceMembership(id="mem_sl_rev", space_id=space_id, user_id="u_sl_rev", role="viewer", created_at=now),
                        SessionToken(
                            id="stk_sl_rev",
                            user_id="u_sl_rev",
                            token_hash=hash_token(raw_mem_cookie),
                            csrf_hash=hash_token("c"),
                            created_at=now,
                        ),
                        WorkerGrant(
                            worker_grant_id="wg_sl_rev",
                            space_id=space_id,
                            worker_id="wid_sl",
                            user_id="u_sl_rev",
                            capabilities_json=json.dumps(["worker.read", "session.read"]),
                            state="active",
                            version=1,
                            created_by=owner["user"]["id"],
                            created_at=now,
                            updated_at=now,
                        ),
                    ]
                )
                db.commit()

            rev_hdrs = {
                "Cookie": f"{SESSION_COOKIE}={raw_mem_cookie}",
            }
            anchor_cursor = tc.get("/api/sync/inbox", headers={**rev_hdrs, "X-AgentHub-Space": space_id}).json()["stream_cursor"]
            assert len(anchor_cursor) == 248

            owner_cookie_val = tc.cookies.get(SESSION_COOKIE)
            assert owner_cookie_val

            # Same-second dual commits BEFORE reconnecting with Last-Event-ID (and bogus URL cursor to prove Last-Event-ID precedence!)
            with app.state.SessionLocal() as db:
                db.add(
                    AgentTimeline(
                        id="tl_sl_1",
                        space_id=space_id,
                        session_id="sid_sl",
                        seq=1,
                        item_type="user_message",
                        role="user",
                        text="c1",
                        created_at=now,
                        updated_at=now,
                    )
                )
                db.commit()
                db.add(
                    AgentTimeline(
                        id="tl_sl_2",
                        space_id=space_id,
                        session_id="sid_sl",
                        seq=2,
                        item_type="assistant_message",
                        role="assistant",
                        text="c2",
                        created_at=now,
                        updated_at=now,
                    )
                )
                db.commit()

            async def _verify_sse_frames() -> None:
                revoked_at_box: list[float] = []

                def _on_live_frame(frame: dict[str, Any]) -> bool:
                    if frame["event"] == "heartbeat" and not revoked_at_box:
                        assert frame["id"] is None  # Heartbeat MUST NOT carry id:!
                        revoked_at_box.append(time.monotonic())
                        with app.state.SessionLocal() as rdb:
                            rdb.execute(text("DELETE FROM space_memberships WHERE id = 'mem_sl_rev'"))
                            rdb.commit()
                    return False

                st_code, st_hdrs, seen_events = await _stream_sse_asgi(
                    app,
                    f"/api/sync/stream?space_id={space_id}&cursor=INVALID_GARBAGE_CURSOR",
                    {**rev_hdrs, "Last-Event-ID": anchor_cursor},
                    on_frame=_on_live_frame,
                )
                assert st_code == 200
                assert st_hdrs.get("cache-control") == "no-store"

                ev_names = [f["event"] for f in seen_events]
                assert ev_names[0] == "ready" and seen_events[0]["id"] == anchor_cursor
                assert "change" in ev_names
                change_frame = next(f for f in seen_events if f["event"] == "change")
                assert len(change_frame["id"]) == 248
                assert [c["entity_id"] for c in change_frame["data"]["changes"]] == [
                    "tl_sl_1",
                    "tl_sl_2",
                ]
                assert "heartbeat" in ev_names
                assert ev_names[-1] == "auth_revoked"
                assert seen_events[-1]["id"] is None  # auth_revoked MUST NOT carry id:!
                assert revoked_at_box and (time.monotonic() - revoked_at_box[0]) <= 17.0

                # Also verify `resync_required` frame carries NO `id:` line!
                r_code, _r_hdrs, resync_frames = await _stream_sse_asgi(
                    app,
                    f"/api/sync/stream?space_id={space_id}&cursor=CORRUPT_TOKEN",
                    {"Cookie": f"{SESSION_COOKIE}={owner_cookie_val}"},
                )
                assert r_code == 200
                assert len(resync_frames) == 1
                assert resync_frames[0]["event"] == "resync_required"
                assert resync_frames[0]["id"] is None

            asyncio.run(_verify_sse_frames())
    finally:
        app.state.db_engine.dispose()


def test_row4_all_14_source_tables_octet_length_le_4096_and_retained_source_revocation(
    dual_db,
) -> None:
    """Exercise all 14 source tables (incl. 5,000-char escaped workspace_root, 5,000-char payload.target_session_id,
    long IDs, and retained-window notification source revocation) and verify OCTET_LENGTH(scope_json) <= 4096B
    on BOTH space_changelog AND space_pruned_scope_watermarks!
    """
    dialect, _url, _engine, SessionLocal = dual_db
    now = datetime(2026, 12, 7, 13, 0, 0)
    settings = Settings(organization_enabled=False)

    sp_id = ("spc_14_" + "z" * 80) if dialect == "sqlite" else ("spc_14_" + "z" * 50)
    wid_long = ("w14_" + "w" * 4996) if dialect == "sqlite" else ("w14_" + "w" * 150)
    sid_long = ("s14_" + "s" * 4996) if dialect == "sqlite" else ("s14_" + "s" * 170)
    escaped_root_5000 = "/" + ('q"\\q/' * 1000)

    with SessionLocal() as db:
        # 1. spaces + 2. users + 3. space_memberships
        sp = Space(space_id=sp_id, name="S14", slug="s-14", created_at=now)
        u_own = User(id="u14_own", email="u14o@example.com", password_hash="h", role="operator", is_active=True, created_at=now)
        u_mem = User(id="u14_mem", email="u14m@example.com", password_hash="h", role="operator", is_active=True, created_at=now)
        db.add_all([sp, u_own, u_mem])
        db.flush()
        db.add_all(
            [
                SpaceMembership(space_id=sp_id, user_id="u14_own", role="owner", created_at=now),
                SpaceMembership(space_id=sp_id, user_id="u14_mem", role="viewer", created_at=now),
            ]
        )
        # Trigger users AFTER UPDATE across space
        db.execute(text("UPDATE users SET role = 'admin' WHERE id = 'u14_own'"))

        # 4. workers + 5. worker_grants + 6. work_projects + 7. project_grants + 8. workspace_bindings
        w = Worker(
            id="wrk_14_1",
            space_id=sp_id,
            worker_id=wid_long,
            machine_name="M",
            os="linux",
            token_hash="h",
        )
        w2 = Worker(
            id="wrk_14_2",
            space_id=sp_id,
            worker_id="w14_rev",
            machine_name="M2",
            os="linux",
            token_hash="h2",
        )
        wp = WorkProject(project_id="prj_14_1", space_id=sp_id, name="P14", created_by="u14_own")
        db.add_all([w, w2, wp])
        db.flush()
        grant_worker_creator(db, w, "u14_own")
        grant_worker_creator(db, w2, "u14_own")
        grant_project_creator(db, wp, "u14_own")
        db.add_all(
            [
                WorkerGrant(
                    worker_grant_id="wg14_mem_1",
                    space_id=sp_id,
                    worker_id=wid_long,
                    user_id="u14_mem",
                    capabilities_json=json.dumps(["worker.read", "session.read", "file.read"]),
                    state="active",
                    version=1,
                    created_by="u14_own",
                    created_at=now,
                    updated_at=now,
                ),
                WorkerGrant(
                    worker_grant_id="wg14_mem_2",
                    space_id=sp_id,
                    worker_id="w14_rev",
                    user_id="u14_mem",
                    capabilities_json=json.dumps(["worker.read", "session.read", "file.read"]),
                    state="active",
                    version=1,
                    created_by="u14_own",
                    created_at=now,
                    updated_at=now,
                ),
                RepositoryRef(
                    repository_ref_id="rep_14_1",
                    space_id=sp_id,
                    project_id="prj_14_1",
                    vcs_kind="git",
                    remote_fingerprint="1" * 64,
                    base_commit="2" * 40,
                    version=1,
                    created_by_actor_class="user",
                    created_by_actor_id="u14_own",
                    created_at=now,
                ),
            ]
        )
        db.flush()
        db.add(
            WorkspaceBinding(
                workspace_binding_id="wb_14_1",
                space_id=sp_id,
                project_id="prj_14_1",
                repository_ref_id="rep_14_1",
                worker_id=wid_long,
                workspace_root="/w14_bound",
                workspace_root_key="3" * 64,
                remote_fingerprint="1" * 64,
                observed_base_commit="2" * 40,
                state="active",
                version=1,
                created_by_actor_class="user",
                created_by_actor_id="u14_own",
                created_at=now,
                updated_at=now,
            )
        )

        # 9. agent_sessions + 10. agent_timeline + 11. agent_permissions + 12. session_privacy_tombstones
        db.add_all(
            [
                AgentSession(
                    id="ses_14_main",
                    space_id=sp_id,
                    session_id=sid_long,
                    worker_id=wid_long,
                    backend="codex",
                    workspace_root="/pub14",
                    project_name="p14",
                    runtime_session_ref="r",
                ),
                AgentSession(
                    id="ses_14_short",
                    space_id=sp_id,
                    session_id="sid_14_short",
                    worker_id="w14_rev",
                    backend="codex",
                    workspace_root="/rev",
                    project_name="p14",
                    runtime_session_ref="rs",
                ),
                AgentSession(
                    id="ses_14_tomb",
                    space_id=sp_id,
                    session_id="sid_14_tomb",
                    worker_id=wid_long,
                    backend="codex",
                    workspace_root="/pub14",
                    project_name="p14",
                    runtime_session_ref="rt",
                ),
                AgentTimeline(
                    id="tl_14_1",
                    space_id=sp_id,
                    session_id=sid_long,
                    seq=1,
                    item_type="assistant_message",
                    role="assistant",
                    text="hi",
                ),
                AgentPermission(
                    id="prm_14_1",
                    permission_id="perm_14_1",
                    space_id=sp_id,
                    session_id=sid_long,
                    worker_id=wid_long,
                    backend="codex",
                    kind="question",
                    title="Q",
                    status="pending",
                ),
                SessionPrivacyTombstone(
                    space_id=sp_id,
                    session_id="sid_14_tomb",
                    worker_id=wid_long,
                    deleted_by="u14_own",
                    deleted_at=now,
                    mutation_id="mut_14_t",
                ),
            ]
        )
        db.flush()

        # 13. jobs (5,000-char payload.target_session_id AND 5,000-char escaped workspace_root) + 14. notification_records
        j_5k_tsid = Job(
            id="jr_14_tsid",
            space_id=sp_id,
            job_id="job_14_tsid",
            kind="session_input",
            target_session_id=None,
            worker_id=wid_long,
            payload_json=json.dumps({"target_session_id": "T" * 5000}),
            created_by="u14_own",
        )
        j_5k_root = Job(
            id="jr_14_root",
            space_id=sp_id,
            job_id="job_14_root",
            kind="file_read",
            target_session_id=None,
            worker_id=wid_long,
            workspace_root=escaped_root_5000,
            payload_json=json.dumps({"workspace_root": escaped_root_5000}),
            created_by="u14_own",
        )
        j_rev_src = Job(
            id="jr_14_rev",
            space_id=sp_id,
            job_id="job_14_rev",
            kind="file_read",
            target_session_id="sid_14_short",
            worker_id="w14_rev",
            workspace_root="/rev",
            payload_json='{"path":"secret.txt"}',
            created_by="u14_own",
        )
        db.add_all([j_5k_tsid, j_5k_root, j_rev_src])
        db.flush()
        db.add_all(
            [
                NotificationRecord(
                    id="nr_14_tsid",
                    notification_id="ntf_14_tsid",
                    space_id=sp_id,
                    recipient_user_id="u14_mem",
                    transition_key="tk_14_1",
                    notification_type="completion",
                    source_type="job",
                    source_id="job_14_tsid",
                    session_id=sid_long,
                    title="T1",
                    body="B",
                ),
                NotificationRecord(
                    id="nr_14_root",
                    notification_id="ntf_14_root",
                    space_id=sp_id,
                    recipient_user_id="u14_mem",
                    transition_key="tk_14_2",
                    notification_type="completion",
                    source_type="job",
                    source_id="job_14_root",
                    session_id=sid_long,
                    title="T2",
                    body="B",
                ),
            ]
        )
        db.commit()

        # Retained-window source revocation interception:
        # 1) Mint cursor for u14_mem (Wait: if w14_rev is revoked, scope_set_tag changes -> test source revocation where
        #    source job's payload.workspace_root moves to a hidden bound root `/w14_bound` in-place via job update OR
        #    test `_live_notification_visible_to_actor` blocking notification whose source job was updated to require hidden root!)
        meta = load_sync_snapshot_meta(db, settings)
        act_mem = _make_actor(db, sp_id, "u14_mem")
        cur_mem = evaluate_stream_cursor_step(
            db, act_mem, cursor_token="", meta=meta, now_utc=now, org_enabled=False
        ).cursor_to_emit
        db.add(
            NotificationRecord(
                id="nr_14_rev",
                notification_id="ntf_14_rev",
                space_id=sp_id,
                recipient_user_id="u14_mem",
                transition_key="tk_14_rev",
                notification_type="completion",
                source_type="job",
                source_id="job_14_rev",
                session_id="sid_14_short",
                title="RevSrc",
                body="B",
            )
        )
        db.commit()
        # Now move `job_14_rev` onto `wid_long` + `/w14_bound` (which is bound to `prj_14_1` where `u14_mem` has NO ProjectGrant!)
        # `scope_set_tag` of `u14_mem` is UNCHANGED, while `notification_access_allowed` for `ntf_14_rev` is now FALSE!
        j_rev_src.worker_id = wid_long
        j_rev_src.workspace_root = "/w14_bound"
        db.commit()
        step_rev = evaluate_stream_cursor_step(
            db, _make_actor(db, sp_id, "u14_mem"), cursor_token=cur_mem, meta=meta, now_utc=now, org_enabled=False
        )
        # `ntf_14_rev` 'upsert' MUST be silently suppressed (and job_14_rev's old 'delete' on w14_rev IS visible to clear stale job!)
        emitted_ids = [(c["entity_type"], c["entity_id"], c["op"]) for c in (step_rev.changes or [])]
        assert ("notification", "ntf_14_rev", "upsert") not in emitted_ids
        assert ("job", "job_14_rev", "delete") in emitted_ids

        # Verify ALL changelog rows across all 14 source tables satisfy OCTET_LENGTH(scope_json) <= 4096B!
        all_cl = _fetch_changelog_rows_decoded(db, sp_id)
        seen_etypes = {r["entity_type"] for r in all_cl}
        assert {"acl", "session", "timeline", "permission", "tombstone", "worker", "job", "notification"} <= seen_etypes
        for r in all_cl:
            assert r["scope_bytes"] <= 4096, f"Changelog row exceeded 4096B: {r['scope_kind']} ({r['scope_bytes']}B)"

        # Prune 100% and verify ALL watermarks satisfy OCTET_LENGTH(scope_json) <= 4096B!
        prune_expired_space_changelog(
            db, prune_through_seq=load_space_acl_state(db, sp_id).head_seq, now=now
        )
        wm_lens = db.execute(
            text(
                "SELECT scope_kind, LENGTH(CAST(scope_json AS BLOB)) FROM space_pruned_scope_watermarks WHERE space_id = :sp"
                if dialect == "sqlite"
                else "SELECT scope_kind, octet_length(scope_json) FROM space_pruned_scope_watermarks WHERE space_id = :sp"
            ),
            {"sp": sp_id},
        ).all()
        assert len(wm_lens) >= 5
        for wk, wlen in wm_lens:
            assert int(wlen) <= 4096, f"Watermark {wk} exceeded 4096B ({wlen}B)"


def test_row4_real_uvicorn_http11_sse_streams_without_content_length(
    tmp_path: Path,
) -> None:
    """Verify over real TCP loopback `uvicorn.Server` + `http.client.HTTPConnection` that `/api/sync/stream` omits `Content-Length` and streams `ready` + `heartbeat` + `change` frames cleanly."""
    db_file = tmp_path / "real_uvicorn_sse.sqlite3"
    app = create_app(
        Settings(
            database_url=f"sqlite+pysqlite:///{db_file.as_posix()}",
            bootstrap_token="bootstrap-test-token",
            cookie_secure=False,
            rate_limit_enabled=False,
        )
    )
    app.state.sync_stream_poll_interval_seconds = 0.05
    app.state.sync_stream_heartbeat_interval_seconds = 0.15
    hub = get_space_changelog_hub()

    # Also verify older Starlette keyword initialization `cls(app=...)` works on our middleware
    for mw in app.user_middleware:
        if mw.cls.__name__ == "_BoundaryWithUnbufferedSseMiddleware":
            inst = mw.cls(app=app)
            assert inst.app is app

    port = _pick_free_tcp_port()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        access_log=False,
    )
    server = uvicorn.Server(config)
    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()

    try:
        # Wait until real TCP listener is ready
        ready_ok = False
        for _ in range(80):
            try:
                probe = http.client.HTTPConnection("127.0.0.1", port, timeout=1.0)
                probe.request("GET", "/healthz")
                r_health = probe.getresponse()
                r_health.read()
                probe.close()
                if r_health.status == 200:
                    ready_ok = True
                    break
            except Exception:
                time.sleep(0.05)
        assert ready_ok, "Uvicorn loopback server failed to start in time"

        # Bootstrap owner over real HTTP
        boot_conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        boot_body = json.dumps(
            {
                "bootstrap_token": "bootstrap-test-token",
                "email": "uvicorn-sse@example.com",
                "password": "Correct Horse Battery Staple 99",
                "display_name": "Uvicorn Owner",
            }
        )
        boot_conn.request(
            "POST",
            "/api/auth/bootstrap",
            body=boot_body,
            headers={"Content-Type": "application/json"},
        )
        boot_resp = boot_conn.getresponse()
        boot_raw = boot_resp.read()
        assert boot_resp.status == 200, f"Bootstrap failed: {boot_resp.status} {boot_raw!r}"
        set_cookies = boot_resp.msg.get_all("Set-Cookie") or []
        cookie_pair = next(
            part.split(";", 1)[0]
            for hdr in set_cookies
            for part in [hdr]
            if part.startswith(f"{SESSION_COOKIE}=")
        )
        owner_data = json.loads(boot_raw.decode("utf-8"))
        space_id = owner_data["space"]["space_id"]
        owner_uid = owner_data["user"]["id"]
        boot_conn.close()

        with app.state.SessionLocal() as db:
            w_uv = Worker(
                id="wrk_uv_1",
                space_id=space_id,
                worker_id="w_uv_1",
                machine_name="UV",
                os="linux",
                token_hash="th_uv",
            )
            db.add(w_uv)
            db.flush()
            grant_worker_creator(db, w_uv, owner_uid)
            db.add(
                AgentSession(
                    id="ses_uv_1",
                    space_id=space_id,
                    session_id="sid_uv_1",
                    worker_id="w_uv_1",
                    backend="codex",
                    workspace_root="/uv",
                    project_name="uv",
                    runtime_session_ref="ruv",
                )
            )
            db.commit()

        def _read_one_sse_event(resp: http.client.HTTPResponse) -> dict[str, Any]:
            ev_name = "message"
            ev_id: str | None = None
            data_lines: list[str] = []
            while True:
                raw_line = resp.fp.readline()
                if not raw_line:
                    raise EOFError("Unexpected EOF reading SSE frame from Uvicorn")
                line = raw_line.decode("utf-8").rstrip("\r\n")
                if line == "":
                    if data_lines or ev_id is not None or ev_name != "message":
                        raw_data = "\n".join(data_lines)
                        return {
                            "event": ev_name,
                            "id": ev_id,
                            "data": json.loads(raw_data) if raw_data else None,
                        }
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    ev_name = line[len("event:") :].strip()
                elif line.startswith("id:"):
                    ev_id = line[len("id:") :].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[len("data:") :].strip())

        sse_conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        try:
            sse_conn.request(
                "GET",
                f"/api/sync/stream?space_id={space_id}",
                headers={"Cookie": cookie_pair},
            )
            sse_resp = sse_conn.getresponse()
            assert sse_resp.status == 200
            # CRITICAL: Content-Length MUST be absent so Uvicorn/nginx stream chunked/unbounded SSE frames!
            assert sse_resp.getheader("Content-Length") is None
            assert sse_resp.getheader("Cache-Control") == "no-store"
            assert (sse_resp.getheader("Content-Type") or "").startswith("text/event-stream")

            fr_ready = _read_one_sse_event(sse_resp)
            assert fr_ready["event"] == "ready"
            assert isinstance(fr_ready["id"], str) and len(fr_ready["id"]) == 248

            fr_hb = _read_one_sse_event(sse_resp)
            assert fr_hb["event"] == "heartbeat"
            assert fr_hb["id"] is None

            # Trigger a live timeline write and verify `event: change` arrives over TCP
            with app.state.SessionLocal() as db:
                db.add(
                    AgentTimeline(
                        id="tl_uv_1",
                        space_id=space_id,
                        session_id="sid_uv_1",
                        seq=1,
                        item_type="assistant_message",
                        role="assistant",
                        text="hello over real tcp",
                    )
                )
                db.commit()

            seen_change = None
            for _ in range(6):
                nxt = _read_one_sse_event(sse_resp)
                if nxt["event"] == "change":
                    seen_change = nxt
                    break
            assert seen_change is not None
            assert isinstance(seen_change["id"], str) and len(seen_change["id"]) == 248
            assert any(
                c["entity_type"] == "timeline"
                and c["entity_id"] == "tl_uv_1"
                and c["session_id"] == "sid_uv_1"
                for c in seen_change["data"]["changes"]
            )
        finally:
            sse_conn.close()

        # Wait briefly for TCP close propagation and verify 0 leaked waiters & 0 checked-out connections!
        for _ in range(40):
            if hub.active_waiter_count == 0:
                break
            time.sleep(0.05)
        assert hub.active_waiter_count == 0
        assert app.state.db_engine.pool.checkedout() == 0
    finally:
        server.should_exit = True
        server_thread.join(timeout=10.0)
        app.state.db_engine.dispose()


def test_row2_cancel_during_blocked_send_and_anext_joins_all_child_tasks(
    tmp_path: Path,
) -> None:
    """Verify cancelling an active SSE request while blocked in ASGI `send` (through full `create_app()` middleware) or inside `__anext__` joins 100% of child tasks and closes the async generator before returning."""
    db_file = tmp_path / "sse_cancel_join.sqlite3"
    app = create_app(
        Settings(
            database_url=f"sqlite+pysqlite:///{db_file.as_posix()}",
            bootstrap_token="bootstrap-test-token",
            cookie_secure=False,
            rate_limit_enabled=False,
        )
    )
    app.state.sync_stream_send_timeout_seconds = 0.1
    hub = get_space_changelog_hub()
    engine: Engine = app.state.db_engine

    try:
        with TestClient(app) as tc:
            owner = bootstrap_owner(tc, "sse-cancel-join@example.com")
            space_id = owner["space"]["space_id"]
            cookie_val = tc.cookies.get(SESSION_COOKIE)
            assert cookie_val
            sse_headers = [(b"cookie", f"{SESSION_COOKIE}={cookie_val}".encode())]

        async def _verify_cancellations() -> None:
            # 1) Full `create_app()` middleware stack: block on first nonempty `http.response.body` send
            #    with `send_gate` NEVER set, cancel outer `req_task`, await termination, and verify
            #    ZERO lingering child tasks on the event loop!
            baseline_tasks = set(asyncio.all_tasks())
            send_entered = asyncio.Event()
            send_gate = asyncio.Event()  # Intentionally NEVER set before assertions!
            never_disconnect = asyncio.Event()

            async def _recv_never():
                await never_disconnect.wait()
                return {"type": "http.disconnect"}

            async def _blocked_send(msg: dict[str, Any]):
                if msg.get("type") == "http.response.body" and msg.get("body"):
                    send_entered.set()
                    await send_gate.wait()

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/api/sync/stream",
                "raw_path": b"/api/sync/stream",
                "query_string": f"space_id={space_id}".encode(),
                "headers": sse_headers,
                "client": ("127.0.0.1", 52001),
                "server": ("test", 80),
            }
            req_task = asyncio.create_task(app(scope, _recv_never, _blocked_send))
            await asyncio.wait_for(send_entered.wait(), timeout=5.0)
            req_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await req_task

            await asyncio.sleep(0.05)
            leaked_after_send_cancel = [
                t for t in (set(asyncio.all_tasks()) - baseline_tasks) if not t.done()
            ]
            assert hub.active_waiter_count == 0
            assert engine.pool.checkedout() == 0
            assert leaked_after_send_cancel == [], (
                f"Leaked pending tasks after blocked-send cancellation: {leaked_after_send_cancel}"
            )

            # 2) Response-level control: cancel `BoundedEventStreamResponse` while blocked inside `__anext__`,
            #    verifying ZERO pending `async_generator_asend` / watcher tasks AND closed generator (`ag_running is False`, `ag_frame is None`)!
            baseline_tasks_2 = set(asyncio.all_tasks())
            iter_entered = asyncio.Event()
            iter_gate = asyncio.Event()  # Intentionally NEVER set!
            cleanup_calls = 0

            def _on_cleanup() -> None:
                nonlocal cleanup_calls
                cleanup_calls += 1

            async def _blocking_agen():
                iter_entered.set()
                await iter_gate.wait()
                yield b"event: ready\ndata: {}\n\n"

            agen = _blocking_agen()
            resp = BoundedEventStreamResponse(
                agen,
                send_timeout_seconds=0.1,
                on_cleanup=_on_cleanup,
            )

            async def _noop_send(_msg: dict[str, Any]):
                return None

            resp_task = asyncio.create_task(resp(scope, _recv_never, _noop_send))
            await asyncio.wait_for(iter_entered.wait(), timeout=5.0)
            assert agen.ag_running is True
            resp_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await resp_task

            await asyncio.sleep(0.05)
            leaked_after_anext_cancel = [
                t for t in (set(asyncio.all_tasks()) - baseline_tasks_2) if not t.done()
            ]
            assert leaked_after_anext_cancel == [], (
                f"Leaked pending tasks after __anext__ cancellation: {leaked_after_anext_cancel}"
            )
            assert agen.ag_running is False
            assert agen.ag_frame is None
            assert cleanup_calls == 1

            # 3) Natural `send_timeout_seconds` expiry on a permanently blocked `send` (without outer cancel)
            #    must also cancel & join `send_fut` + `watch_task` and leave 0 pending tasks 500 ms later!
            baseline_tasks_3 = set(asyncio.all_tasks())
            timeout_send_gate = asyncio.Event()  # Intentionally NEVER set!

            async def _permanently_blocked_send(msg: dict[str, Any]):
                if msg.get("type") == "http.response.body" and msg.get("body"):
                    await timeout_send_gate.wait()

            await asyncio.wait_for(
                app(scope, _recv_never, _permanently_blocked_send),
                timeout=3.0,
            )
            await asyncio.sleep(0.5)
            leaked_after_timeout = [
                t for t in (set(asyncio.all_tasks()) - baseline_tasks_3) if not t.done()
            ]
            assert hub.active_waiter_count == 0
            assert engine.pool.checkedout() == 0
            assert leaked_after_timeout == [], (
                f"Leaked pending tasks after send_timeout expiry: {leaked_after_timeout}"
            )

        asyncio.run(_verify_cancellations())
    finally:
        app.state.db_engine.dispose()


def test_p21_incremental_space_digest_cache_zero_cold_blob_queries_and_exact_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `_INTERNAL_SCOPE_CACHE` equal-head reuse for `known_acl_token=""` AND `_SPACE_DIGEST_CACHE` `< 25ms` incremental advance with `0` `job_blobs` SQL queries across 3,000 timeline rows + cold `job_blobs`."""
    monkeypatch.setenv("AGENTHUB_JOB_BLOBS_SPLIT_ENABLED", "1")
    get_settings.cache_clear()
    db_file = tmp_path / "p21_inc_digest.sqlite3"
    app = create_app(
        Settings(
            database_url=f"sqlite+pysqlite:///{db_file.as_posix()}",
            bootstrap_token="bootstrap-test-token",
            cookie_secure=False,
            rate_limit_enabled=False,
        )
    )
    clear_phase2_sync_caches()
    try:
        with TestClient(app) as tc:
            owner = bootstrap_owner(tc, "p21-owner@example.com")
            own_hdrs = auth_headers(owner)
            space_id = owner["space"]["space_id"]
            own_uid = owner["user"]["id"]

            now = datetime(2026, 1, 1, 12, 0, 0)
            engine: Engine = app.state.db_engine

            # Seed second admin user (non-creator of file_read job -> exercises d32_creator vs d32_other!)
            raw_adm_pat = "ahp_p21_second_admin_token"
            with app.state.SessionLocal() as db:
                u2 = User(
                    id="u_p21_adm2",
                    email="adm2@example.com",
                    password_hash="h",
                    role="operator",
                    is_active=True,
                    created_at=now,
                )
                db.add(u2)
                db.flush()
                db.add(
                    SpaceMembership(
                        id="sm_p21_adm2",
                        space_id=space_id,
                        user_id=u2.id,
                        role="admin",
                        created_at=now,
                    )
                )
                db.add(
                    AccessToken(
                        id="at_p21_adm2",
                        user_id=u2.id,
                        space_id=space_id,
                        name="adm2",
                        token_hash=hash_token(raw_adm_pat),
                        scopes_json='["*"]',
                        created_at=now,
                    )
                )
                w = Worker(
                    id="w_p21_1",
                    space_id=space_id,
                    worker_id="wid_p21_1",
                    machine_name="M-P21",
                    os="linux",
                    token_hash="h",
                    worker_version="1.0.0",
                    created_at=now,
                    updated_at=now,
                )
                db.add(w)
                db.flush()
                grant_worker_creator(db, w, own_uid)

                # Seed 30 sessions x 100 timeline rows = 3,000 timeline rows (> _INCREMENTAL_DIGEST_MIN_ROWS=2000)
                sessions_batch = []
                tl_batch = []
                for s_idx in range(30):
                    sid = f"sid_p21_{s_idx:04d}"
                    ts_s = now + timedelta(milliseconds=s_idx)
                    sessions_batch.append(
                        AgentSession(
                            id=f"s_p21_{s_idx:04d}",
                            space_id=space_id,
                            session_id=sid,
                            worker_id="wid_p21_1",
                            backend="codex",
                            workspace_root="/repo",
                            project_name="repo",
                            runtime_session_ref=f"ref_{s_idx}",
                            created_at=ts_s,
                            updated_at=ts_s,
                        )
                    )
                    for seq_i in range(1, 101):
                        tl_batch.append(
                            AgentTimeline(
                                id=f"tl_p21_{s_idx:04d}_{seq_i:04d}",
                                space_id=space_id,
                                session_id=sid,
                                seq=seq_i,
                                item_type="assistant_message",
                                role="assistant",
                                text=f"msg {s_idx}:{seq_i} [link](url) items[0]",
                                payload_json='{"source":"codex_app_server"}',
                                created_at=ts_s,
                                updated_at=ts_s,
                            )
                        )
                db.add_all(sessions_batch)
                db.add_all(tl_batch)
                db.flush()

                # Seed 10 large jobs (including file_read created by owner) and split them to cold job_blobs!
                big_chunk = "X" * (128 * 1024)
                for j_idx in range(10):
                    j_kind = "file_read" if j_idx == 0 else "session_input"
                    j_obj = Job(
                        id=f"jr_p21_{j_idx:03d}",
                        space_id=space_id,
                        job_id=f"jid_p21_{j_idx:03d}",
                        kind=j_kind,
                        target_session_id="sid_p21_0000",
                        worker_id="wid_p21_1",
                        backend="codex",
                        workspace_root="/repo",
                        status="succeeded",
                        created_by=own_uid,
                        payload_json=dumps_json(
                            {
                                "target_session_id": "sid_p21_0000",
                                "workspace_root": "/repo",
                                "path": "/repo/secret.txt",
                                "blob": big_chunk,
                            }
                        ),
                        result_text=f"res-{j_idx}-" + big_chunk,
                        error_text=None,
                        created_at=now,
                        updated_at=now,
                    )
                    db.add(j_obj)
                db.commit()

            set_cold_job_split_mode(engine, "enabled")
            with app.state.SessionLocal() as db:
                moved = backfill_cold_job_blobs(db, batch_size=50, max_duration_seconds=5.0)
                assert moved == 10

            adm2_hdrs = {"Authorization": f"Bearer {raw_adm_pat}", "X-AgentHub-Space": space_id}

            # Cold warm-up populates _SPACE_DIGEST_CACHE & _INTERNAL_SCOPE_CACHE
            r_init = tc.get("/api/sync/inbox?limit=100", headers=own_hdrs)
            assert r_init.status_code == 200
            init_json = r_init.json()
            own_acl_tok = init_json["acl_token"]
            tail_cur = init_json["cursor"]
            stream_cur = init_json["stream_cursor"]
            assert len(get_space_digest_cache()._entries) == 1

            @contextmanager
            def _capture_sql():
                statements: list[str] = []

                def _on_before(_conn, _cur, stmt, _params, _ctx, _many):
                    statements.append(stmt)

                event.listen(engine, "before_cursor_execute", _on_before)
                try:
                    yield statements
                finally:
                    event.remove(engine, "before_cursor_execute", _on_before)

            # Warm SQLAlchemy's one-time _session_delta_query(cursor=...) statement compiler cache
            r_cur_warm = tc.get("/api/sync/inbox", params={"cursor": tail_cur}, headers=own_hdrs)
            assert r_cur_warm.status_code == 200

            # 1) Equal-head_seq reuse works for BOTH known_acl_token="" AND known_acl_token="at2_..."!
            with _capture_sql() as sql_no_tok:
                t0 = time.perf_counter()
                r_eq_notok = tc.get(
                    "/api/sync/inbox",
                    params={"cursor": tail_cur},
                    headers=own_hdrs,
                )
                dt_eq_notok_ms = (time.perf_counter() - t0) * 1000.0
            assert r_eq_notok.status_code == 200
            assert r_eq_notok.json()["authorized_session_ids_omitted"] is False
            assert not any("job_blobs" in s for s in sql_no_tok)
            assert not any("agent_timeline" in s for s in sql_no_tok)
            assert dt_eq_notok_ms < 25.0

            with _capture_sql() as sql_with_tok:
                t0 = time.perf_counter()
                r_eq_tok = tc.get(
                    "/api/sync/inbox",
                    params={"cursor": tail_cur, "known_acl_token": own_acl_tok},
                    headers=own_hdrs,
                )
                dt_eq_tok_ms = (time.perf_counter() - t0) * 1000.0
            assert r_eq_tok.status_code == 200
            assert r_eq_tok.json()["authorized_session_ids_omitted"] is True
            assert not any("job_blobs" in s for s in sql_with_tok)
            assert not any("agent_timeline" in s for s in sql_with_tok)
            assert dt_eq_tok_ms < 25.0

            # 2) Insert 1 timeline row -> warm SQLAlchemy's one-time expanding IN() statement compilation cache,
            #    then verify 1-row timeline advances execute 0 job_blobs queries in < 25 ms!
            with app.state.SessionLocal() as db:
                db.add(
                    AgentTimeline(
                        id="tl_p21_inc_warmup",
                        space_id=space_id,
                        session_id="sid_p21_0005",
                        seq=101,
                        item_type="assistant_message",
                        role="assistant",
                        text="incremental warmup",
                        created_at=now + timedelta(milliseconds=500),
                        updated_at=now + timedelta(milliseconds=500),
                    )
                )
                db.commit()
            with _capture_sql() as sql_warmup:
                r_w = tc.get("/api/sync/inbox", params={"cursor": tail_cur}, headers=own_hdrs)
            assert r_w.status_code == 200
            assert not any("job_blobs" in s for s in sql_warmup)

            with app.state.SessionLocal() as db:
                db.add(
                    AgentTimeline(
                        id="tl_p21_inc_1",
                        space_id=space_id,
                        session_id="sid_p21_0005",
                        seq=102,
                        item_type="assistant_message",
                        role="assistant",
                        text="incremental msg 1",
                        created_at=now + timedelta(seconds=1),
                        updated_at=now + timedelta(seconds=1),
                    )
                )
                db.commit()

            with _capture_sql() as sql_inc_notok:
                t0 = time.perf_counter()
                r_inc_notok = tc.get(
                    "/api/sync/inbox",
                    params={"cursor": tail_cur},
                    headers=own_hdrs,
                )
                dt_inc_notok_ms = (time.perf_counter() - t0) * 1000.0
            assert r_inc_notok.status_code == 200
            assert not any("job_blobs" in s for s in sql_inc_notok)
            assert dt_inc_notok_ms < 25.0, f"Incremental inbox (no token) took {dt_inc_notok_ms:.2f}ms"

            with app.state.SessionLocal() as db:
                db.add(
                    AgentTimeline(
                        id="tl_p21_inc_2",
                        space_id=space_id,
                        session_id="sid_p21_0005",
                        seq=103,
                        item_type="assistant_message",
                        role="assistant",
                        text="incremental msg 2",
                        created_at=now + timedelta(seconds=2),
                        updated_at=now + timedelta(seconds=2),
                    )
                )
                db.commit()

            with _capture_sql() as sql_inc_tok:
                t0 = time.perf_counter()
                r_inc_tok = tc.get(
                    "/api/sync/inbox",
                    params={"cursor": tail_cur, "known_acl_token": own_acl_tok},
                    headers=own_hdrs,
                )
                dt_inc_tok_ms = (time.perf_counter() - t0) * 1000.0
            assert r_inc_tok.status_code == 200
            assert not any("job_blobs" in s for s in sql_inc_tok)
            assert dt_inc_tok_ms < 25.0, f"Incremental inbox (with token) took {dt_inc_tok_ms:.2f}ms"

            # 3) evaluate_stream_cursor_step incremental advance: 0 job_blobs queries, < 25 ms, and exact byte parity with cold direct digest!
            with app.state.SessionLocal() as db:
                db.add(
                    AgentTimeline(
                        id="tl_p21_inc_3",
                        space_id=space_id,
                        session_id="sid_p21_0005",
                        seq=104,
                        item_type="assistant_message",
                        role="assistant",
                        text="<proposed_plan>Step A</proposed_plan>",
                        payload_json='{"source":"codex_app_server","reply_mode":"plan"}',
                        created_at=now + timedelta(seconds=3),
                        updated_at=now + timedelta(seconds=3),
                    )
                )
                db.commit()

            with app.state.SessionLocal() as db:
                meta = load_sync_snapshot_meta(db, app.state.settings)
                act_own = _make_actor(db, space_id, own_uid)
                act_adm2 = _make_actor(db, space_id, "u_p21_adm2")
                # Warm one-time SQLAlchemy _member() query compilation before timing steady-state step
                _ = evaluate_stream_cursor_step(
                    db, act_own, cursor_token="", meta=meta, now_utc=now + timedelta(seconds=3), org_enabled=False
                )
                with _capture_sql() as sql_step:
                    t0 = time.perf_counter()
                    step = evaluate_stream_cursor_step(
                        db,
                        act_own,
                        cursor_token=stream_cur,
                        meta=meta,
                        now_utc=now + timedelta(seconds=3),
                        org_enabled=False,
                    )
                    dt_step_ms = (time.perf_counter() - t0) * 1000.0
                assert step.kind == "changes"
                assert not any("job_blobs" in s for s in sql_step)
                assert dt_step_ms < 25.0, f"evaluate_stream_cursor_step took {dt_step_ms:.2f}ms"

                assert meta.fernet is not None
                unpacked_own = unpack_stream_cursor(step.cursor_to_emit, fernet=meta.fernet)
                assert unpacked_own is not None and unpacked_own.has_head_logical_digest
                direct_own = compute_canonical_visible_digest(
                    db, act_own, policy_fp=meta.policy_fp, org_enabled=False, now_utc=now + timedelta(seconds=3)
                )
                assert unpacked_own.head_logical_digest == direct_own

                # Verify non-creator admin actor gets different file_read digest from owner, yet 100% matches its own direct digest!
                step_adm2 = evaluate_stream_cursor_step(
                    db,
                    act_adm2,
                    cursor_token="",
                    meta=meta,
                    now_utc=now + timedelta(seconds=3),
                    org_enabled=False,
                )
                unpacked_adm2 = unpack_stream_cursor(step_adm2.cursor_to_emit, fernet=meta.fernet)
                assert unpacked_adm2 is not None
                direct_adm2 = compute_canonical_visible_digest(
                    db, act_adm2, policy_fp=meta.policy_fp, org_enabled=False, now_utc=now + timedelta(seconds=3)
                )
                assert unpacked_adm2.head_logical_digest == direct_adm2
                assert direct_adm2 != direct_own

            # 4) Verify exact parity across permission plan_exit superseding, worker, job, and notification mutations!
            with app.state.SessionLocal() as db:
                db.add(
                    AgentPermission(
                        id="prm_p21_plan",
                        space_id=space_id,
                        permission_id="perm_p21_plan",
                        session_id="sid_p21_0005",
                        worker_id="wid_p21_1",
                        backend="codex",
                        kind="plan_exit",
                        title="Plan",
                        description="Approve",
                        detail_json=dumps_json(
                            {
                                "source": "codex_plan_exit",
                                "timeline_seq": 104,
                                "plan_text": "<proposed_plan>Step A</proposed_plan>",
                            }
                        ),
                        status="pending",
                        created_at=now + timedelta(seconds=4),
                    )
                )
                db.add(
                    NotificationRecord(
                        id="nr_p21_1",
                        notification_id="ntf_p21_1",
                        space_id=space_id,
                        recipient_user_id=own_uid,
                        transition_key="tk_p21_1",
                        notification_type="approval",
                        source_type="permission",
                        source_id="perm_p21_plan",
                        session_id="sid_p21_0005",
                        title="Approve",
                        body="Body",
                        created_at=now + timedelta(seconds=4),
                        updated_at=now + timedelta(seconds=4),
                    )
                )
                db.commit()

            # Supersede pending plan_exit via user_message timeline item + update worker + reassign notification
            with app.state.SessionLocal() as db:
                db.add(
                    AgentTimeline(
                        id="tl_p21_inc_4",
                        space_id=space_id,
                        session_id="sid_p21_0005",
                        seq=105,
                        item_type="user_message",
                        role="user",
                        text="Proceed now",
                        created_at=now + timedelta(seconds=5),
                        updated_at=now + timedelta(seconds=5),
                    )
                )
                w_live = db.get(Worker, "w_p21_1")
                assert w_live is not None
                w_live.worker_version = "2.1.0"
                n_live = db.get(NotificationRecord, "nr_p21_1")
                assert n_live is not None
                n_live.recipient_user_id = "u_p21_adm2"
                db.commit()

            with app.state.SessionLocal() as db:
                meta = load_sync_snapshot_meta(db, app.state.settings)
                assert meta.fernet is not None
                for uid_chk in (own_uid, "u_p21_adm2"):
                    act_chk = _make_actor(db, space_id, uid_chk)
                    st_chk = evaluate_stream_cursor_step(
                        db,
                        act_chk,
                        cursor_token="",
                        meta=meta,
                        now_utc=now + timedelta(seconds=5),
                        org_enabled=False,
                    )
                    unp_chk = unpack_stream_cursor(st_chk.cursor_to_emit, fernet=meta.fernet)
                    assert unp_chk is not None
                    dir_chk = compute_canonical_visible_digest(
                        db, act_chk, policy_fp=meta.policy_fp, org_enabled=False, now_utc=now + timedelta(seconds=5)
                    )
                    assert unp_chk.head_logical_digest == dir_chk

            # 5) Verify clear_phase2_sync_caches() & rotate_sync_restore_generation() clear _SPACE_DIGEST_CACHE
            assert len(get_space_digest_cache()._entries) == 1
            clear_phase2_sync_caches()
            assert len(get_space_digest_cache()._entries) == 0
    finally:
        clear_phase2_sync_caches()
        app.state.db_engine.dispose()
        get_settings.cache_clear()


def test_g21_r2_f1_over_5000_rows_triggerless_and_timestamp_only_edits(
    dual_db,
) -> None:
    """Gate G2.1 Finding 1 (SQLite + PostgreSQL 15):
    - 1A: Persisted timestamp-only edits (`agent_sessions.updated_at`, `agent_timeline.created_at/updated_at`,
          `agent_permissions.created_at`, `jobs.created_at/updated_at`, `notification_records.created_at/updated_at`)
          with v221 triggers installed emit changelog rows, advance `head_seq`, wake SSE, and keep `cached == direct`!
          Meanwhile `SET updated_at = updated_at` lock touches & worker heartbeats still emit 0 rows.
    - 1B: At `> 5,000` rows (where `_SPACE_DIGEST_CACHE` is active), out-of-band / triggerless mutations
          (`uninstall_phase2_triggers` AND cross-connection raw SQLite `DROP TRIGGER` without Python cache callback,
          plus PostgreSQL `SET LOCAL session_replication_role = 'replica'`) NEVER return `silent` — they return
          `resync_required` with `reason == "head_digest_mismatch"`!
    """
    from app.core.phase2_ddl import _build_sqlite_triggers

    dialect, _url, engine, SessionLocal = dual_db
    clear_phase2_sync_caches()
    now = datetime(2026, 2, 1, 10, 0, 0)
    settings = Settings(organization_enabled=False)

    with SessionLocal() as db:
        sp = Space(space_id="spc_g21_f1", name="G21F1", slug="g21-f1", created_at=now)
        u = User(
            id="u_g21_f1",
            email="g21f1@example.com",
            password_hash="h",
            role="operator",
            is_active=True,
            created_at=now,
        )
        db.add_all([sp, u])
        db.flush()
        db.add(SpaceMembership(space_id="spc_g21_f1", user_id="u_g21_f1", role="owner", created_at=now))
        w = Worker(
            id="w_g21_f1",
            space_id="spc_g21_f1",
            worker_id="wid_g21_f1",
            machine_name="M-F1",
            os="linux",
            token_hash="h",
            worker_version="1.0.0",
            created_at=now,
            updated_at=now,
        )
        db.add(w)
        db.flush()
        grant_worker_creator(db, w, "u_g21_f1")
        db.add(
            AgentSession(
                id="s_g21_f1",
                space_id="spc_g21_f1",
                session_id="sid_g21_f1",
                worker_id="wid_g21_f1",
                backend="codex",
                workspace_root="/repo",
                project_name="repo",
                runtime_session_ref="ref",
                created_at=now,
                updated_at=now,
            )
        )
        db.add(
            AgentPermission(
                id="prm_g21_f1",
                permission_id="perm_g21_f1",
                space_id="spc_g21_f1",
                session_id="sid_g21_f1",
                worker_id="wid_g21_f1",
                backend="codex",
                kind="question",
                title="Q",
                status="pending",
                created_at=now,
            )
        )
        db.add(
            Job(
                id="jr_g21_f1",
                space_id="spc_g21_f1",
                job_id="jid_g21_f1",
                kind="session_input",
                target_session_id="sid_g21_f1",
                worker_id="wid_g21_f1",
                backend="codex",
                workspace_root="/repo",
                status="succeeded",
                created_by="u_g21_f1",
                payload_json='{"prompt":"hi"}',
                result_text="ok",
                created_at=now,
                updated_at=now,
            )
        )
        db.add(
            NotificationRecord(
                id="nr_g21_f1",
                notification_id="ntf_g21_f1",
                space_id="spc_g21_f1",
                recipient_user_id="u_g21_f1",
                transition_key="tk_g21_f1",
                notification_type="completion",
                source_type="session",
                source_id="sid_g21_f1",
                session_id="sid_g21_f1",
                title="Done",
                body="Body",
                created_at=now,
                updated_at=now,
            )
        )
        db.flush()

        # Bulk-insert 5,050 timeline rows so total_entities > 5,000 and _SPACE_DIGEST_CACHE is active!
        tl_rows = [
            {
                "id": f"tl_g21_f1_{i:05d}",
                "space_id": "spc_g21_f1",
                "session_id": "sid_g21_f1",
                "seq": i,
                "item_type": "assistant_message",
                "role": "assistant",
                "text": f"line {i}",
                "tool_call_id": None,
                "tool_name": None,
                "status": "completed",
                "payload_json": '{"source":"codex"}',
                "created_at": now,
                "updated_at": now,
            }
            for i in range(1, 5051)
        ]
        db.connection().execute(AgentTimeline.__table__.insert(), tl_rows)
        db.commit()

    with SessionLocal() as db:
        meta = load_sync_snapshot_meta(db, settings)
        assert meta.fernet is not None

        # Warm _SPACE_DIGEST_CACHE and confirm > 5,000 entities cached
        cur0 = evaluate_stream_cursor_step(
            db, _make_actor(db, "spc_g21_f1", "u_g21_f1"), cursor_token="", meta=meta, now_utc=now, org_enabled=False
        ).cursor_to_emit
        assert len(get_space_digest_cache()._entries) == 1

        # Verify silent lock touch (`SET updated_at = updated_at`) and worker heartbeat still emit 0 rows!
        h_lock = load_space_acl_state(db, "spc_g21_f1").head_seq
        db.execute(text("UPDATE agent_sessions SET updated_at = updated_at WHERE id = 's_g21_f1'"))
        db.execute(
            text("UPDATE workers SET last_heartbeat_at = :hb, updated_at = :hb WHERE id = 'w_g21_f1'"),
            {"hb": now + timedelta(seconds=10)},
        )
        db.commit()
        assert load_space_acl_state(db, "spc_g21_f1").head_seq == h_lock
        st_hb = evaluate_stream_cursor_step(
            db, _make_actor(db, "spc_g21_f1", "u_g21_f1"), cursor_token=cur0, meta=meta, now_utc=now, org_enabled=False
        )
        assert st_hb.kind == "silent"

        # 1A: Timestamp-only updates across all 5 timestamped projection tables MUST fire triggers & stay cached == direct!
        ts_mutations = [
            ("session.updated_at", "UPDATE agent_sessions SET updated_at = :ts WHERE id = 's_g21_f1'", now + timedelta(minutes=1)),
            ("timeline.updated_at", "UPDATE agent_timeline SET updated_at = :ts WHERE id = 'tl_g21_f1_05050'", now + timedelta(minutes=2)),
            ("timeline.created_at", "UPDATE agent_timeline SET created_at = :ts WHERE id = 'tl_g21_f1_05050'", now + timedelta(minutes=3)),
            ("permission.created_at", "UPDATE agent_permissions SET created_at = :ts WHERE id = 'prm_g21_f1'", now + timedelta(minutes=4)),
            ("job.updated_at", "UPDATE jobs SET updated_at = :ts WHERE id = 'jr_g21_f1'", now + timedelta(minutes=5)),
            ("job.created_at", "UPDATE jobs SET created_at = :ts WHERE id = 'jr_g21_f1'", now + timedelta(minutes=6)),
            ("notif.updated_at", "UPDATE notification_records SET updated_at = :ts WHERE id = 'nr_g21_f1'", now + timedelta(minutes=7)),
            ("notif.created_at", "UPDATE notification_records SET created_at = :ts WHERE id = 'nr_g21_f1'", now + timedelta(minutes=8)),
        ]
        cur_prev = cur0
        for label, sql_stmt, ts_val in ts_mutations:
            h_before = load_space_acl_state(db, "spc_g21_f1").head_seq
            db.execute(text(sql_stmt), {"ts": ts_val})
            db.commit()
            db.expire_all()
            h_after = load_space_acl_state(db, "spc_g21_f1").head_seq
            assert h_after > h_before, f"Trigger did not fire for {label}"
            act = _make_actor(db, "spc_g21_f1", "u_g21_f1")
            step_ts = evaluate_stream_cursor_step(
                db, act, cursor_token=cur_prev, meta=meta, now_utc=now, org_enabled=False
            )
            assert step_ts.kind == "changes", f"Expected changes for {label}, got {step_ts.kind}"
            unp_ts = unpack_stream_cursor(step_ts.cursor_to_emit, fernet=meta.fernet)
            assert unp_ts is not None and unp_ts.has_head_logical_digest
            direct_ts = compute_canonical_visible_digest(
                db, act, policy_fp=meta.policy_fp, org_enabled=False, now_utc=now, use_incremental_cache=False
            )
            assert unp_ts.head_logical_digest == direct_ts, f"Cached != direct digest after {label}"
            cur_prev = step_ts.cursor_to_emit

        # 1B: Out-of-band / triggerless equal-head_seq mutations at > 5,000 rows MUST return resync_required(head_digest_mismatch)!
        oob_mutations = [
            ("session.backend", "UPDATE agent_sessions SET backend = 'claude' WHERE id = 's_g21_f1'", {}),
            ("worker.version", "UPDATE workers SET worker_version = '9.9.9' WHERE id = 'w_g21_f1'", {}),
            ("job.result", "UPDATE jobs SET result_text = 'oob-result' WHERE id = 'jr_g21_f1'", {}),
            ("notif.title", "UPDATE notification_records SET title = 'OOB' WHERE id = 'nr_g21_f1'", {}),
            ("timeline.text", "UPDATE agent_timeline SET text = 'oob-tl-5050' WHERE id = 'tl_g21_f1_05050'", {}),
            ("perm.title", "UPDATE agent_permissions SET title = 'OOB-P' WHERE id = 'prm_g21_f1'", {}),
        ]
        for idx_m, (m_label, m_sql, m_params) in enumerate(oob_mutations):
            act_pre = _make_actor(db, "spc_g21_f1", "u_g21_f1")
            cur_oob = evaluate_stream_cursor_step(
                db, act_pre, cursor_token="", meta=meta, now_utc=now, org_enabled=False
            ).cursor_to_emit
            assert len(get_space_digest_cache()._entries) == 1
            head_oob = load_space_acl_state(db, "spc_g21_f1").head_seq
            db.rollback()  # Release read snapshot before out-of-band write

            with engine.begin() as c_oob:
                if dialect == "sqlite":
                    if idx_m % 2 == 0:
                        # Simulate cross-process SQLite trigger drop/recreate WITHOUT calling Python cache callbacks!
                        for spec in PHASE2_TRIGGER_MANIFEST:
                            c_oob.exec_driver_sql(f"DROP TRIGGER IF EXISTS {spec.trigger_name}")
                        c_oob.execute(text(m_sql), m_params)
                        for _tname, create_sql in _build_sqlite_triggers():
                            c_oob.exec_driver_sql(create_sql)
                    else:
                        uninstall_phase2_triggers(c_oob)
                        c_oob.execute(text(m_sql), m_params)
                else:
                    c_oob.execute(text("SET LOCAL session_replication_role = 'replica'"))
                    c_oob.execute(text(m_sql), m_params)

            if dialect == "sqlite" and idx_m % 2 == 1:
                init_database(engine)

            db.expire_all()
            assert load_space_acl_state(db, "spc_g21_f1").head_seq == head_oob
            st_oob = evaluate_stream_cursor_step(
                db, _make_actor(db, "spc_g21_f1", "u_g21_f1"), cursor_token=cur_oob, meta=meta, now_utc=now, org_enabled=False
            )
            assert st_oob.kind == "resync_required" and st_oob.reason == "head_digest_mismatch", (
                f"Missed >5000-row OOB mutation {m_label} on {dialect}: got {st_oob}"
            )
    clear_phase2_sync_caches()


def test_g21_r2_f2_5100_msg_thread_and_4442_sessions_2747_jobs_p95_under_50ms(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gate G2.1 Finding 2A + 2B:
    - 2A: 5,100-message thread (`title` edit + `+1` timeline append, 8 samples) -> `GET /api/sync/inbox`
          p50 & p95 `< 50 ms`, `0` `job_blobs` SQL, and exact digest parity!
    - 2B: 4,442 sessions + 2,747 jobs (incl. 8 cold `job_blobs`), short-thread edit (10 samples) ->
          `GET /api/sync/inbox` p50 & p95 `< 50 ms`, `0` `job_blobs` SQL, and exact digest parity!
    """
    monkeypatch.setenv("AGENTHUB_JOB_BLOBS_SPLIT_ENABLED", "1")
    get_settings.cache_clear()

    # ---- Part 2A: 5,100-message thread (8 samples) ----
    db_2a = tmp_path / "g21_2a_5100_tl.sqlite3"
    app_2a = create_app(
        Settings(
            database_url=f"sqlite+pysqlite:///{db_2a.as_posix()}",
            bootstrap_token="bootstrap-test-token",
            cookie_secure=False,
            rate_limit_enabled=False,
        )
    )
    clear_phase2_sync_caches()
    try:
        with TestClient(app_2a) as tc:
            owner = bootstrap_owner(tc, "g21-2a@example.com")
            hdrs = auth_headers(owner)
            sp_id = owner["space"]["space_id"]
            uid = owner["user"]["id"]
            eng_2a: Engine = app_2a.state.db_engine
            now = datetime(2026, 2, 2, 12, 0, 0)

            with app_2a.state.SessionLocal() as db:
                w = Worker(
                    id="w_2a",
                    space_id=sp_id,
                    worker_id="wid_2a",
                    machine_name="M2A",
                    os="linux",
                    token_hash="h",
                    created_at=now,
                    updated_at=now,
                )
                db.add(w)
                db.flush()
                grant_worker_creator(db, w, uid)
                db.add(
                    AgentSession(
                        id="s_2a_big",
                        space_id=sp_id,
                        session_id="sid_2a_big",
                        worker_id="wid_2a",
                        backend="codex",
                        workspace_root="/repo",
                        project_name="repo",
                        runtime_session_ref="ref",
                        title="Initial Long Thread",
                        created_at=now,
                        updated_at=now,
                    )
                )
                db.flush()
                tl_5100 = [
                    {
                        "id": f"tl_2a_{i:05d}",
                        "space_id": sp_id,
                        "session_id": "sid_2a_big",
                        "seq": i,
                        "item_type": "assistant_message",
                        "role": "assistant",
                        "text": f"long thread turn {i} [ok](u)",
                        "tool_call_id": None,
                        "tool_name": None,
                        "status": "completed",
                        "payload_json": '{"source":"codex_app_server"}',
                        "created_at": now,
                        "updated_at": now,
                    }
                    for i in range(1, 5101)
                ]
                db.connection().execute(AgentTimeline.__table__.insert(), tl_5100)
                big_blob = "B" * (64 * 1024)
                for j_i in range(8):
                    db.add(
                        Job(
                            id=f"jr_2a_{j_i}",
                            space_id=sp_id,
                            job_id=f"jid_2a_{j_i:03d}",
                            kind="session_input",
                            target_session_id="sid_2a_big",
                            worker_id="wid_2a",
                            backend="codex",
                            workspace_root="/repo",
                            status="succeeded",
                            created_by=uid,
                            payload_json=dumps_json({"prompt": "go", "pad": big_blob}),
                            result_text="done-" + big_blob,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                db.commit()

            set_cold_job_split_mode(eng_2a, "enabled")
            with app_2a.state.SessionLocal() as db:
                assert backfill_cold_job_blobs(db, batch_size=50, max_duration_seconds=5.0) == 8

            r_warm = tc.get("/api/sync/inbox?limit=100", headers=hdrs)
            assert r_warm.status_code == 200
            cur_2a = r_warm.json()["cursor"]
            acl_2a = r_warm.json()["acl_token"]
            # Warm delta query statement compiler once
            assert tc.get("/api/sync/inbox", params={"cursor": cur_2a, "known_acl_token": acl_2a}, headers=hdrs).status_code == 200

            blob_sql_2a: list[str] = []

            def _on_sql_2a(_c, _cur, stmt, _p, _ctx, _m):
                if "job_blobs" in stmt.lower():
                    blob_sql_2a.append(stmt)

            event.listen(eng_2a, "before_cursor_execute", _on_sql_2a)
            try:
                samples_2a_ms: list[float] = []
                for step_i in range(1, 9):
                    ts_step = now + timedelta(seconds=step_i)
                    with app_2a.state.SessionLocal() as db:
                        db.execute(
                            text(
                                "UPDATE agent_sessions SET title = :t, last_message = :m, updated_at = :u "
                                "WHERE id = 's_2a_big'"
                            ),
                            {"t": f"Thread Turn {5100 + step_i}", "m": f"msg {step_i}", "u": ts_step},
                        )
                        db.add(
                            AgentTimeline(
                                id=f"tl_2a_app_{step_i:03d}",
                                space_id=sp_id,
                                session_id="sid_2a_big",
                                seq=5100 + step_i,
                                item_type="assistant_message",
                                role="assistant",
                                text=f"appended turn {5100 + step_i}",
                                payload_json='{"source":"codex_app_server"}',
                                created_at=ts_step,
                                updated_at=ts_step,
                            )
                        )
                        db.commit()

                    params_2a: dict[str, Any] = {"cursor": cur_2a}
                    if step_i % 2 == 0:
                        params_2a["known_acl_token"] = acl_2a
                    t0 = time.perf_counter()
                    r_step = tc.get("/api/sync/inbox", params=params_2a, headers=hdrs)
                    samples_2a_ms.append((time.perf_counter() - t0) * 1000.0)
                    assert r_step.status_code == 200
                    body_step = r_step.json()
                    assert len(body_step["items"]) == 1
                    cur_2a = body_step["cursor"]
            finally:
                event.remove(eng_2a, "before_cursor_execute", _on_sql_2a)

            assert blob_sql_2a == [], f"Unexpected job_blobs SQL: {blob_sql_2a}"
            sorted_2a = sorted(samples_2a_ms)
            p50_2a = statistics.median(sorted_2a)
            p95_2a = sorted_2a[min(len(sorted_2a) - 1, int(len(sorted_2a) * 0.95))]
            assert p50_2a < 50.0 and p95_2a < 50.0, f"5,100-msg thread samples={samples_2a_ms} p50={p50_2a:.2f} p95={p95_2a:.2f}"

            with app_2a.state.SessionLocal() as db:
                meta_2a = load_sync_snapshot_meta(db, app_2a.state.settings)
                assert meta_2a.fernet is not None
                unp_2a = unpack_stream_cursor(body_step["stream_cursor"], fernet=meta_2a.fernet)
                assert unp_2a is not None
                direct_2a = compute_canonical_visible_digest(
                    db,
                    _make_actor(db, sp_id, uid),
                    policy_fp=meta_2a.policy_fp,
                    org_enabled=False,
                    now_utc=now + timedelta(seconds=9),
                    use_incremental_cache=False,
                )
                assert unp_2a.head_logical_digest == direct_2a
    finally:
        clear_phase2_sync_caches()
        app_2a.state.db_engine.dispose()

    # ---- Part 2B: 4,442 sessions + 2,747 jobs (8 cold), short-thread edit (10 samples) ----
    db_2b = tmp_path / "g21_2b_4442s_2747j.sqlite3"
    app_2b = create_app(
        Settings(
            database_url=f"sqlite+pysqlite:///{db_2b.as_posix()}",
            bootstrap_token="bootstrap-test-token",
            cookie_secure=False,
            rate_limit_enabled=False,
        )
    )
    clear_phase2_sync_caches()
    try:
        with TestClient(app_2b) as tc:
            owner = bootstrap_owner(tc, "g21-2b@example.com")
            hdrs = auth_headers(owner)
            sp_id = owner["space"]["space_id"]
            uid = owner["user"]["id"]
            eng_2b: Engine = app_2b.state.db_engine
            now = datetime(2026, 2, 2, 14, 0, 0)

            with app_2b.state.SessionLocal() as db:
                w = Worker(
                    id="w_2b",
                    space_id=sp_id,
                    worker_id="wid_2b",
                    machine_name="M2B",
                    os="linux",
                    token_hash="h",
                    created_at=now,
                    updated_at=now,
                )
                db.add(w)
                db.flush()
                grant_worker_creator(db, w, uid)

                sess_4442 = [
                    {
                        "id": f"s_2b_{i:04d}",
                        "space_id": sp_id,
                        "session_id": f"sid_2b_{i:04d}",
                        "worker_id": "wid_2b",
                        "backend": "codex",
                        "workspace_root": "/repo",
                        "project_name": "repo",
                        "namespace": "default",
                        "mode": "chat",
                        "runtime_session_ref": f"r_{i}",
                        "status": "ready",
                        "session_role": "primary",
                        "parent_session_id": None,
                        "subagent_role": None,
                        "execution_status": "ready",
                        "execution_status_source": "runtime",
                        "execution_status_seq": 1,
                        "execution_status_observed_at": now,
                        "attention_status": "none",
                        "attention_reason": "",
                        "attention_revision": 0,
                        "attention_changed_at": None,
                        "title": f"Session {i}",
                        "display_title": f"Session {i}",
                        "custom_title": "",
                        "heuristic_title": "",
                        "llm_title": "",
                        "activity_summary": "idle",
                        "last_message": "ok",
                        "last_activity_at": now,
                        "last_role": "assistant",
                        "controls_json": "{}",
                        "runtime_metadata_json": "{}",
                        "metadata_json": "{}",
                        "archived_at": None,
                        "created_at": now,
                        "updated_at": now,
                    }
                    for i in range(4442)
                ]
                db.connection().execute(AgentSession.__table__.insert(), sess_4442)

                big_cold = "C" * (64 * 1024)
                jobs_2747 = []
                for j_i in range(2747):
                    is_cold_seed = j_i < 8
                    j_kind = "file_read" if j_i % 50 == 0 else "session_input"
                    jobs_2747.append(
                        {
                            "id": f"jr_2b_{j_i:04d}",
                            "space_id": sp_id,
                            "job_id": f"jid_2b_{j_i:04d}",
                            "kind": j_kind,
                            "target_session_id": f"sid_2b_{j_i % 4442:04d}",
                            "worker_id": "wid_2b",
                            "backend": "codex",
                            "workspace_root": "/repo",
                            "namespace": "default",
                            "priority": 100,
                            "status": "succeeded",
                            "payload_json": (
                                dumps_json({"target_session_id": "sid_2b_0000", "blob": big_cold})
                                if is_cold_seed
                                else '{"prompt":"short"}'
                            ),
                            "result_text": ("res-" + big_cold) if is_cold_seed else "ok",
                            "error_text": None,
                            "created_by": uid,
                            "claimed_at": now,
                            "completed_at": now,
                            "body_pruned_at": None,
                            "cold_mask": 0,
                            "body_version": 1,
                            "logical_revision": 1,
                            "created_at": now,
                            "updated_at": now,
                        }
                    )
                db.connection().execute(Job.__table__.insert(), jobs_2747)
                db.commit()

            set_cold_job_split_mode(eng_2b, "enabled")
            with app_2b.state.SessionLocal() as db:
                moved_2b = 0
                for _ in range(60):
                    b_cnt = backfill_cold_job_blobs(db, batch_size=100, max_duration_seconds=5.0)
                    moved_2b += b_cnt
                    if moved_2b >= 8:
                        break
                assert moved_2b == 8

            r_w2b = tc.get("/api/sync/inbox?limit=100", headers=hdrs)
            assert r_w2b.status_code == 200
            # Advance cursor to tail by passing known_acl_token on latest timestamp
            acl_2b = r_w2b.json()["acl_token"]
            cur_2b = f"{now.replace(tzinfo=timezone.utc).isoformat()}|sid_2b_9999"
            assert tc.get("/api/sync/inbox", params={"cursor": cur_2b, "known_acl_token": acl_2b}, headers=hdrs).status_code == 200

            blob_sql_2b: list[str] = []

            def _on_sql_2b(_c, _cur, stmt, _p, _ctx, _m):
                if "job_blobs" in stmt.lower():
                    blob_sql_2b.append(stmt)

            event.listen(eng_2b, "before_cursor_execute", _on_sql_2b)
            try:
                samples_2b_ms: list[float] = []
                for step_i in range(1, 11):
                    ts_step = now + timedelta(seconds=step_i)
                    target_sid = f"sid_2b_{step_i:04d}"
                    with app_2b.state.SessionLocal() as db:
                        db.execute(
                            text(
                                "UPDATE agent_sessions SET title = :t, updated_at = :u "
                                "WHERE space_id = :sp AND session_id = :sid"
                            ),
                            {"t": f"Edited {step_i}", "u": ts_step, "sp": sp_id, "sid": target_sid},
                        )
                        db.add(
                            AgentTimeline(
                                id=f"tl_2b_short_{step_i:03d}",
                                space_id=sp_id,
                                session_id=target_sid,
                                seq=1,
                                item_type="assistant_message",
                                role="assistant",
                                text=f"short msg {step_i}",
                                payload_json="{}",
                                created_at=ts_step,
                                updated_at=ts_step,
                            )
                        )
                        db.commit()

                    params_2b: dict[str, Any] = {"cursor": cur_2b}
                    if step_i % 2 == 0:
                        params_2b["known_acl_token"] = acl_2b
                    t0 = time.perf_counter()
                    r_s2b = tc.get("/api/sync/inbox", params=params_2b, headers=hdrs)
                    samples_2b_ms.append((time.perf_counter() - t0) * 1000.0)
                    assert r_s2b.status_code == 200
                    body_2b = r_s2b.json()
                    assert len(body_2b["items"]) == 1
                    cur_2b = body_2b["cursor"]
            finally:
                event.remove(eng_2b, "before_cursor_execute", _on_sql_2b)

            assert blob_sql_2b == [], f"Unexpected job_blobs SQL in 2B: {blob_sql_2b}"
            sorted_2b = sorted(samples_2b_ms)
            p50_2b = statistics.median(sorted_2b)
            p95_2b = sorted_2b[min(len(sorted_2b) - 1, int(len(sorted_2b) * 0.95))]
            assert p50_2b < 50.0 and p95_2b < 50.0, f"4442s+2747j samples={samples_2b_ms} p50={p50_2b:.2f} p95={p95_2b:.2f}"

            with app_2b.state.SessionLocal() as db:
                meta_2b = load_sync_snapshot_meta(db, app_2b.state.settings)
                assert meta_2b.fernet is not None
                unp_2b = unpack_stream_cursor(body_2b["stream_cursor"], fernet=meta_2b.fernet)
                assert unp_2b is not None
                direct_2b = compute_canonical_visible_digest(
                    db,
                    _make_actor(db, sp_id, uid),
                    policy_fp=meta_2b.policy_fp,
                    org_enabled=False,
                    now_utc=now + timedelta(seconds=15),
                    use_incremental_cache=False,
                )
                assert unp_2b.head_logical_digest == direct_2b
    finally:
        clear_phase2_sync_caches()
        app_2b.state.db_engine.dispose()
        get_settings.cache_clear()


def test_g21_r2_f3_bulk_5109_timeline_updates_and_over_limit_fallback_zero_cold_blobs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gate G2.1 Finding 3:
    - Bulk 5,109 timeline updates in a single transaction execute `0` `job_blobs` SQL in `< 50 ms`!
    - Even when `len(cl_rows) > MAX_INCREMENTAL_CHANGELOG_ROWS` OR `pruned_through_seq > prev.head_seq`,
      cold `job_blobs` are NOT re-hydrated (`0` `job_blobs` SQL) and `cached == direct`!
    """
    import app.core.space_changelog as sc_mod

    monkeypatch.setenv("AGENTHUB_JOB_BLOBS_SPLIT_ENABLED", "1")
    get_settings.cache_clear()
    db_file = tmp_path / "g21_f3_bulk.sqlite3"
    app = create_app(
        Settings(
            database_url=f"sqlite+pysqlite:///{db_file.as_posix()}",
            bootstrap_token="bootstrap-test-token",
            cookie_secure=False,
            rate_limit_enabled=False,
        )
    )
    clear_phase2_sync_caches()
    try:
        with TestClient(app) as tc:
            owner = bootstrap_owner(tc, "g21-f3@example.com")
            hdrs = auth_headers(owner)
            sp_id = owner["space"]["space_id"]
            uid = owner["user"]["id"]
            engine: Engine = app.state.db_engine
            now = datetime(2026, 2, 3, 10, 0, 0)

            with app.state.SessionLocal() as db:
                w = Worker(
                    id="w_f3",
                    space_id=sp_id,
                    worker_id="wid_f3",
                    machine_name="MF3",
                    os="linux",
                    token_hash="h",
                    created_at=now,
                    updated_at=now,
                )
                db.add(w)
                db.flush()
                grant_worker_creator(db, w, uid)
                db.add(
                    AgentSession(
                        id="s_f3",
                        space_id=sp_id,
                        session_id="sid_f3",
                        worker_id="wid_f3",
                        backend="codex",
                        workspace_root="/repo",
                        project_name="repo",
                        runtime_session_ref="r",
                        created_at=now,
                        updated_at=now,
                    )
                )
                db.flush()
                tl_5109 = [
                    {
                        "id": f"tl_f3_{i:05d}",
                        "space_id": sp_id,
                        "session_id": "sid_f3",
                        "seq": i,
                        "item_type": "assistant_message",
                        "role": "assistant",
                        "text": f"msg {i}",
                        "tool_call_id": None,
                        "tool_name": None,
                        "status": "completed",
                        "payload_json": '{"source":"codex_app_server"}',
                        "created_at": now,
                        "updated_at": now,
                    }
                    for i in range(1, 5110)
                ]
                db.connection().execute(AgentTimeline.__table__.insert(), tl_5109)
                big_blob = "Z" * (64 * 1024)
                for j_i in range(8):
                    db.add(
                        Job(
                            id=f"jr_f3_{j_i}",
                            space_id=sp_id,
                            job_id=f"jid_f3_{j_i:03d}",
                            kind="session_input",
                            target_session_id="sid_f3",
                            worker_id="wid_f3",
                            backend="codex",
                            workspace_root="/repo",
                            status="succeeded",
                            created_by=uid,
                            payload_json=dumps_json({"prompt": "p", "blob": big_blob}),
                            result_text="ok-" + big_blob,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                db.commit()

            set_cold_job_split_mode(engine, "enabled")
            with app.state.SessionLocal() as db:
                assert backfill_cold_job_blobs(db, batch_size=50, max_duration_seconds=5.0) == 8

            r_init = tc.get("/api/sync/inbox?limit=100", headers=hdrs)
            assert r_init.status_code == 200
            tail_cur = r_init.json()["cursor"]
            acl_tok = r_init.json()["acl_token"]
            assert tc.get("/api/sync/inbox", params={"cursor": tail_cur, "known_acl_token": acl_tok}, headers=hdrs).status_code == 200

            # 3A: Update all 5,109 timeline rows in 1 transaction -> 0 job_blobs SQL & < 50 ms!
            with app.state.SessionLocal() as db:
                db.execute(
                    text("UPDATE agent_timeline SET text = text || ' [v2]', updated_at = :u WHERE space_id = :sp"),
                    {"u": now + timedelta(seconds=1), "sp": sp_id},
                )
                db.commit()

            blob_sql: list[str] = []

            def _on_sql(_c, _cur, stmt, _p, _ctx, _m):
                if "job_blobs" in stmt.lower():
                    blob_sql.append(stmt)

            event.listen(engine, "before_cursor_execute", _on_sql)
            try:
                t0 = time.perf_counter()
                r_5109 = tc.get(
                    "/api/sync/inbox",
                    params={"cursor": tail_cur, "known_acl_token": acl_tok},
                    headers=hdrs,
                )
                dt_5109_ms = (time.perf_counter() - t0) * 1000.0
                assert r_5109.status_code == 200
                assert blob_sql == [], f"Expected 0 job_blobs SQL after 5,109 timeline updates, got {blob_sql}"
                assert dt_5109_ms < 50.0, f"Expected <50ms after 5,109 timeline updates, got {dt_5109_ms:.2f}ms"

                # 3B: Force > MAX_INCREMENTAL_CHANGELOG_ROWS full-rebuild fallback (and pruned-boundary fallback) -> STILL 0 job_blobs SQL!
                with monkeypatch.context() as mp_sub:
                    mp_sub.setattr(sc_mod, "MAX_INCREMENTAL_CHANGELOG_ROWS", 100)
                    with app.state.SessionLocal() as db:
                        db.execute(
                            text(
                                "UPDATE agent_timeline SET text = text || ' [v3]', updated_at = :u "
                                "WHERE space_id = :sp AND seq <= 250"
                            ),
                            {"u": now + timedelta(seconds=2), "sp": sp_id},
                        )
                        db.commit()
                    r_over = tc.get(
                        "/api/sync/inbox",
                        params={"cursor": tail_cur, "known_acl_token": acl_tok},
                        headers=hdrs,
                    )
                    assert r_over.status_code == 200
                    assert blob_sql == [], f"Expected 0 job_blobs SQL on >MAX_INCREMENTAL fallback, got {blob_sql}"

                # Pruned boundary fallback with 1 job + timeline pruned -> row_version_sig STILL reuses unchanged cold jobs (0 job_blobs SQL)!
                with app.state.SessionLocal() as db:
                    db.execute(
                        text(
                            "UPDATE agent_timeline SET text = 'pruned-v4', updated_at = :u "
                            "WHERE id = 'tl_f3_00001'"
                        ),
                        {"u": now + timedelta(seconds=3)},
                    )
                    db.commit()
                    prune_expired_space_changelog(
                        db,
                        prune_through_seq=load_space_acl_state(db, sp_id).head_seq,
                        now=now + timedelta(seconds=3),
                    )
                r_pruned = tc.get(
                    "/api/sync/inbox",
                    params={"cursor": tail_cur, "known_acl_token": acl_tok},
                    headers=hdrs,
                )
                assert r_pruned.status_code == 200
                assert blob_sql == [], f"Expected 0 job_blobs SQL across pruned boundary, got {blob_sql}"
            finally:
                event.remove(engine, "before_cursor_execute", _on_sql)

            with app.state.SessionLocal() as db:
                meta = load_sync_snapshot_meta(db, app.state.settings)
                assert meta.fernet is not None
                unp = unpack_stream_cursor(r_pruned.json()["stream_cursor"], fernet=meta.fernet)
                assert unp is not None
                direct = compute_canonical_visible_digest(
                    db,
                    _make_actor(db, sp_id, uid),
                    policy_fp=meta.policy_fp,
                    org_enabled=False,
                    now_utc=now + timedelta(seconds=4),
                    use_incremental_cache=False,
                )
                assert unp.head_logical_digest == direct
    finally:
        clear_phase2_sync_caches()
        app.state.db_engine.dispose()
        get_settings.cache_clear()


def test_g21_r2_f4_malformed_deep_and_huge_int_historical_jobs_parity(
    dual_db,
) -> None:
    """Gate G2.1 Finding 4 (SQLite + PostgreSQL 15):
    Historical jobs with `depth > 64` (`65`, `450`, `1500`), `> 4300`-digit ints, and `\\x00` / `\\u0000`
    payloads across normal, `file_read`, `open-connector`, and `assistant_inference` jobs NEVER raise
    `ValueError` / `RecursionError` and preserve 100% `cached == direct` digest parity for both creator & non-creator!
    """
    dialect, _url, _engine, SessionLocal = dual_db
    clear_phase2_sync_caches()
    now = datetime(2026, 2, 4, 10, 0, 0)
    settings = Settings(organization_enabled=False)

    deep_65 = ("{\"a\":" * 65) + "1" + ("}" * 65)
    deep_450 = ("{\"a\":" * 450) + "1" + ("}" * 450)
    deep_1500 = ("{\"a\":" * 1500) + "1" + ("}" * 1500)
    huge_int_5000 = "{\"big\":" + ("9" * 5000) + "}"
    nul_payload = "{\"k\":\"a\x00b\"}" if dialect == "sqlite" else "{\"k\":\"a\\u0000b\"}"

    with SessionLocal() as db:
        sp = Space(space_id="spc_g21_f4", name="G21F4", slug="g21-f4", created_at=now)
        u1 = User(id="u_f4_own", email="f4own@example.com", password_hash="h", role="operator", is_active=True, created_at=now)
        u2 = User(id="u_f4_adm", email="f4adm@example.com", password_hash="h", role="operator", is_active=True, created_at=now)
        db.add_all([sp, u1, u2])
        db.flush()
        db.add_all(
            [
                SpaceMembership(space_id="spc_g21_f4", user_id="u_f4_own", role="owner", created_at=now),
                SpaceMembership(space_id="spc_g21_f4", user_id="u_f4_adm", role="admin", created_at=now),
            ]
        )
        w = Worker(
            id="w_g21_f4",
            space_id="spc_g21_f4",
            worker_id="wid_g21_f4",
            machine_name="MF4",
            os="linux",
            token_hash="h",
            capabilities_json='{"assistant_inference_v1": true}',
            created_at=now,
            updated_at=now,
        )
        db.add(w)
        db.flush()
        grant_worker_creator(db, w, "u_f4_own")
        grant_worker_creator(db, w, "u_f4_adm")

        db.add(
            AgentSession(
                id="s_g21_f4",
                space_id="spc_g21_f4",
                session_id="sid_g21_f4",
                worker_id="wid_g21_f4",
                backend="codex",
                workspace_root="/repo",
                project_name="repo",
                runtime_session_ref="r",
                created_at=now,
                updated_at=now,
            )
        )
        db.flush()

        # > 2,000 timeline rows so _SPACE_DIGEST_CACHE is active!
        tl_2100 = [
            {
                "id": f"tl_f4_{i:04d}",
                "space_id": "spc_g21_f4",
                "session_id": "sid_g21_f4",
                "seq": i,
                "item_type": "assistant_message",
                "role": "assistant",
                "text": f"t {i}",
                "tool_call_id": None,
                "tool_name": None,
                "status": "completed",
                "payload_json": "{}",
                "created_at": now,
                "updated_at": now,
            }
            for i in range(1, 2101)
        ]
        db.connection().execute(AgentTimeline.__table__.insert(), tl_2100)

        payload_cases = [
            ("d65", deep_65),
            ("d450", deep_450),
            ("d1500", deep_1500),
            ("int5000", huge_int_5000),
            ("nul", nul_payload),
        ]
        job_archetypes = [
            ("norm", "session_input", "wid_g21_f4"),
            ("file", "file_read", "wid_g21_f4"),
            ("oconn", "session_input", "open-connector"),
            ("ainf", "assistant_inference", "wid_g21_f4"),
        ]
        for p_tag, p_raw in payload_cases:
            for a_tag, j_kind, j_wid in job_archetypes:
                jid = f"jid_f4_{p_tag}_{a_tag}"
                db.add(
                    Job(
                        id=f"jr_{p_tag}_{a_tag}",
                        space_id="spc_g21_f4",
                        job_id=jid,
                        kind=j_kind,
                        target_session_id="sid_g21_f4",
                        worker_id=j_wid,
                        backend="codex",
                        workspace_root="/repo",
                        status="succeeded",
                        created_by="u_f4_own",
                        payload_json=p_raw,
                        result_text="ok",
                        created_at=now,
                        updated_at=now,
                    )
                )
        db.commit()

    with SessionLocal() as db:
        meta = load_sync_snapshot_meta(db, settings)
        assert meta.fernet is not None
        for uid_check in ("u_f4_own", "u_f4_adm"):
            act = _make_actor(db, "spc_g21_f4", uid_check)
            step = evaluate_stream_cursor_step(
                db, act, cursor_token="", meta=meta, now_utc=now, org_enabled=False
            )
            assert step.kind == "ready_fresh"
            assert len(get_space_digest_cache()._entries) == 1
            unp = unpack_stream_cursor(step.cursor_to_emit, fernet=meta.fernet)
            assert unp is not None
            direct = compute_canonical_visible_digest(
                db, act, policy_fp=meta.policy_fp, org_enabled=False, now_utc=now, use_incremental_cache=False
            )
            assert unp.head_logical_digest == direct, f"Cached != direct on {dialect} for {uid_check}"

        # Also test incremental update of a job into >4300-digit / deep_1500 payload!
        db.execute(
            text("UPDATE jobs SET payload_json = :p, updated_at = :u WHERE id = 'jr_d65_oconn'"),
            {"p": huge_int_5000, "u": now + timedelta(seconds=1)},
        )
        db.commit()
        db.expire_all()
        for uid_check in ("u_f4_own", "u_f4_adm"):
            act = _make_actor(db, "spc_g21_f4", uid_check)
            step2 = evaluate_stream_cursor_step(
                db, act, cursor_token="", meta=meta, now_utc=now + timedelta(seconds=1), org_enabled=False
            )
            unp2 = unpack_stream_cursor(step2.cursor_to_emit, fernet=meta.fernet)
            assert unp2 is not None
            direct2 = compute_canonical_visible_digest(
                db, act, policy_fp=meta.policy_fp, org_enabled=False, now_utc=now + timedelta(seconds=1), use_incremental_cache=False
            )
            assert unp2.head_logical_digest == direct2
    clear_phase2_sync_caches()


def test_g21_r3_v220_to_v221_init_database_boot_upgrade_and_idempotency(
    dual_db,
) -> None:
    """Gate G2.1 Round 3 Fix 1 (SQLite + PostgreSQL 15):
    - Installing genuine base `030b89452f81d57ac00efe1e80e02b2aa5ace465` (`v220`) triggers leaves
      `has_phase2_changelog_schema(conn) == False` and `agent_sessions.updated_at` edits emit 0 rows.
    - Running normal `init_database(engine)` once (Boot 1) upgrades all 42 triggers (and 14 PG functions)
      to `ah_phase2_ddl_v221`, and `agent_sessions.updated_at` edits emit +1 row.
    - Running normal `init_database(engine)` a second time (Boot 2) and `install_phase2_triggers` again
      executes 0 DDL statements and 0 SQLite page writes (`total_changes == 0`).
    """
    import subprocess
    import sys
    import types
    import app.core.phase2_ddl as live_p2_ddl
    from app.core.phase2_ddl import PHASE2_DDL_MARKER, has_phase2_changelog_schema

    dialect, _url, engine, SessionLocal = dual_db
    clear_phase2_sync_caches()
    now = datetime(2026, 2, 5, 10, 0, 0)

    repo_root = Path(__file__).resolve().parents[3]
    try:
        v220_src = subprocess.check_output(
            ["git", "show", "030b89452f81d57ac00efe1e80e02b2aa5ace465:apps/api/app/core/phase2_ddl.py"],
            cwd=str(repo_root),
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        # Shallow CI checkouts (`fetch-depth: 1`) or gitless tarballs do not have base commit `030b8945`;
        # reconstruct genuine v220 DDL (marker `ah_phase2_ddl_v220`, name-only readiness check, and pre-v221 s_view).
        v220_src = Path(live_p2_ddl.__file__).read_text(encoding="utf-8")
        v220_src = v220_src.replace('PHASE2_DDL_MARKER = "ah_phase2_ddl_v221"', 'PHASE2_DDL_MARKER = "ah_phase2_ddl_v220"')
        v220_src = v220_src.replace('if PHASE2_DDL_MARKER not in trig_info[1]:\n                    return False', 'pass')
        v220_src = v220_src.replace('if not bool(meta["has_marker"]):\n                    return False', 'pass')
        v220_src = v220_src.replace(
            '"runtime_metadata_json", "metadata_json", "archived_at", "updated_at",',
            '"runtime_metadata_json", "metadata_json", "archived_at",',
        )
        v220_src = v220_src.replace(
            "OLD.runtime_metadata_json, OLD.metadata_json, OLD.archived_at, OLD.updated_at",
            "OLD.runtime_metadata_json, OLD.metadata_json, OLD.archived_at",
        )
        v220_src = v220_src.replace(
            "NEW.runtime_metadata_json, NEW.metadata_json, NEW.archived_at, NEW.updated_at",
            "NEW.runtime_metadata_json, NEW.metadata_json, NEW.archived_at",
        )
    v220_mod = types.ModuleType("_test_v220_phase2_ddl")
    sys.modules["_test_v220_phase2_ddl"] = v220_mod
    try:
        exec(compile(v220_src, "v220_phase2_ddl.py", "exec"), v220_mod.__dict__)
    finally:
        sys.modules.pop("_test_v220_phase2_ddl", None)
    v220_ns = v220_mod.__dict__
    v220_install = v220_ns["install_phase2_triggers"]

    with engine.begin() as conn:
        uninstall_phase2_triggers(conn)
        v220_install(conn)

    with engine.connect() as rconn:
        # Base v220 triggers are installed, so v220 says True while candidate v221 MUST say False!
        assert v220_ns["has_phase2_changelog_schema"](rconn) is True
        assert has_phase2_changelog_schema(rconn) is False

    with SessionLocal() as db:
        sp = Space(space_id="spc_r3_boot", name="R3Boot", slug="r3-boot", created_at=now)
        w = Worker(
            id="w_r3_boot",
            space_id="spc_r3_boot",
            worker_id="wid_r3_boot",
            machine_name="MBoot",
            os="linux",
            token_hash="h",
            created_at=now,
            updated_at=now,
        )
        s = AgentSession(
            id="s_r3_boot",
            space_id="spc_r3_boot",
            session_id="sid_r3_boot",
            worker_id="wid_r3_boot",
            backend="codex",
            workspace_root="/repo",
            project_name="repo",
            runtime_session_ref="r",
            created_at=now,
            updated_at=now,
        )
        db.add(sp)
        db.flush()
        db.add_all([w, s])
        db.commit()

        # Under genuine v220 triggers, timestamp-only `agent_sessions.updated_at` edit emits 0 rows!
        h_v220_0 = load_space_acl_state(db, "spc_r3_boot").head_seq
        db.execute(
            text("UPDATE agent_sessions SET updated_at = :u WHERE id = 's_r3_boot'"),
            {"u": now + timedelta(seconds=10)},
        )
        db.commit()
        assert load_space_acl_state(db, "spc_r3_boot").head_seq == h_v220_0

    ddl_stmts: list[str] = []

    def _capture_ddl(_c, _cur, stmt, _p, _ctx, _m):
        up = stmt.lstrip().upper()
        if up.startswith(("CREATE ", "DROP ", "ALTER ")):
            ddl_stmts.append(stmt)

    event.listen(engine, "before_cursor_execute", _capture_ddl)
    try:
        # Boot 1: normal `init_database(engine)` MUST upgrade v220 -> v221!
        ddl_stmts.clear()
        init_database(engine)
        assert len(ddl_stmts) >= 42, f"Expected Boot 1 to execute trigger upgrade DDL on {dialect}, got {len(ddl_stmts)}"

        with engine.connect() as rconn:
            assert has_phase2_changelog_schema(rconn) is True
            if dialect == "sqlite":
                v221_cnt = int(
                    rconn.execute(
                        text(
                            "SELECT COUNT(*) FROM sqlite_master "
                            "WHERE type = 'trigger' AND name LIKE 'trg_ah_p2_%' AND sql LIKE :mk"
                        ),
                        {"mk": f"%{PHASE2_DDL_MARKER}%"},
                    ).scalar()
                    or 0
                )
                assert v221_cnt == 42
            else:
                fn_cnt = int(
                    rconn.execute(
                        text(
                            "SELECT COUNT(*) FROM pg_proc p "
                            "JOIN pg_namespace n ON n.oid = p.pronamespace "
                            "WHERE n.nspname = current_schema() AND p.proname LIKE 'fn_ah_p2_%' "
                            "AND POSITION(:mk IN p.prosrc) > 0"
                        ),
                        {"mk": PHASE2_DDL_MARKER},
                    ).scalar()
                    or 0
                )
                assert fn_cnt == 14

        with SessionLocal() as db:
            h_v221_0 = load_space_acl_state(db, "spc_r3_boot").head_seq
            db.execute(
                text("UPDATE agent_sessions SET updated_at = :u WHERE id = 's_r3_boot'"),
                {"u": now + timedelta(seconds=20)},
            )
            db.commit()
            assert load_space_acl_state(db, "spc_r3_boot").head_seq == h_v221_0 + 1

        # Boot 2: normal `init_database(engine)` + direct `install_phase2_triggers` MUST execute 0 DDL & 0 page writes!
        ddl_stmts.clear()
        if dialect == "sqlite":
            with engine.connect() as c_sent:
                sv_before = int(c_sent.exec_driver_sql("PRAGMA schema_version").scalar() or 0)
                dv_before = int(c_sent.exec_driver_sql("PRAGMA data_version").scalar() or 0)
                init_database(engine)
                sv_after = int(c_sent.exec_driver_sql("PRAGMA schema_version").scalar() or 0)
                dv_after = int(c_sent.exec_driver_sql("PRAGMA data_version").scalar() or 0)
                assert sv_after == sv_before and dv_after == dv_before
            with engine.begin() as wconn:
                from app.core.phase2_ddl import install_phase2_triggers

                raw_sq2 = wconn.connection.dbapi_connection
                assert raw_sq2 is not None
                tc_before = raw_sq2.total_changes
                install_phase2_triggers(wconn)
                assert raw_sq2.total_changes == tc_before
        else:
            init_database(engine)
            with engine.begin() as wconn:
                from app.core.phase2_ddl import install_phase2_triggers

                install_phase2_triggers(wconn)
        assert ddl_stmts == [], f"Expected 0 DDL statements on Boot 2 ({dialect}), got {ddl_stmts}"
    finally:
        event.remove(engine, "before_cursor_execute", _capture_ddl)
        clear_phase2_sync_caches()


def test_g21_r3_postgres_mvcc_ordering_a_and_ordering_b_and_unicode_ansi_parity(
    dual_db,
) -> None:
    """Gate G2.1 Round 3 Fixes 2 & 3 (SQLite + PostgreSQL 15):
    - Fix 3 (Unicode decimal digits in `strip_ansi`): timeline text `before[٣١mafter` (U+0663 U+0661)
      and `[१२mhello` (U+0967 U+0968) preserve 100% `cached == direct` digest parity on BOTH dialects!
    - Fix 2 Ordering A (> 5,050 rows):
      * A1: Warm cursor -> unlogged edit on timeline row 303 -> logged title change on visible session ->
            emits `changes` with `emitted_digest == direct_digest`, and immediate replay of emitted cursor is `silent`!
      * A2: Warm cursor -> unlogged edit on timeline row 303 -> logged edit on timeline row 304 (same session) ->
            emits `changes` with `emitted_digest == direct_digest`, and immediate replay is `silent`!
      * A3: Viewer cursor -> unlogged edit on visible timeline row 303 -> logged edit on hidden session ->
            returns `resync_required(reason='head_digest_mismatch')` instead of silently advancing!
    - Fix 2 Ordering B (PostgreSQL `xip_list` snapshot transition at equal `head_seq`, > 5,050 rows):
      * Keep older tx open (`xmin` pinned), warm cursor while `session_replication_role = 'replica'` writer
        is in flight (`xmin:xmax:xid_old,xid_writer`), commit writer (`xmin:xmax:xid_old` — identical `xmin` & `xmax`!),
        then replay cursor at unchanged `head_seq` -> returns `resync_required(reason='head_digest_mismatch')`!
    """
    from app.core.phase2_ddl import _build_sqlite_triggers

    dialect, _url, engine, SessionLocal = dual_db
    clear_phase2_sync_caches()
    now = datetime(2026, 2, 6, 10, 0, 0)
    settings = Settings(organization_enabled=False)

    with SessionLocal() as db:
        sp = Space(space_id="spc_r3_mvcc", name="R3Mvcc", slug="r3-mvcc", created_at=now)
        u_own = User(id="u_r3_own", email="r3own@example.com", password_hash="h", role="operator", is_active=True, created_at=now)
        u_vw = User(id="u_r3_vw", email="r3vw@example.com", password_hash="h", role="operator", is_active=True, created_at=now)
        db.add_all([sp, u_own, u_vw])
        db.flush()
        db.add_all(
            [
                SpaceMembership(space_id="spc_r3_mvcc", user_id="u_r3_own", role="owner", created_at=now),
                SpaceMembership(space_id="spc_r3_mvcc", user_id="u_r3_vw", role="viewer", created_at=now),
            ]
        )
        w_vis = Worker(
            id="w_r3_vis",
            space_id="spc_r3_mvcc",
            worker_id="wid_r3_vis",
            machine_name="MVis",
            os="linux",
            token_hash="h",
            created_at=now,
            updated_at=now,
        )
        w_hid = Worker(
            id="w_r3_hid",
            space_id="spc_r3_mvcc",
            worker_id="wid_r3_hid",
            machine_name="MHid",
            os="linux",
            token_hash="h",
            created_at=now,
            updated_at=now,
        )
        db.add_all([w_vis, w_hid])
        db.flush()
        grant_worker_creator(db, w_vis, "u_r3_own")
        grant_worker_creator(db, w_hid, "u_r3_own")
        db.add(
            WorkerGrant(
                worker_grant_id="wg_r3_vw_vis",
                space_id="spc_r3_mvcc",
                worker_id="wid_r3_vis",
                user_id="u_r3_vw",
                capabilities_json=json.dumps(["worker.read", "session.read"]),
                state="active",
                version=1,
                created_by="u_r3_own",
                created_at=now,
                updated_at=now,
            )
        )
        db.add_all(
            [
                AgentSession(
                    id="s_r3_vis",
                    space_id="spc_r3_mvcc",
                    session_id="sid_r3_vis",
                    worker_id="wid_r3_vis",
                    backend="codex",
                    workspace_root="/repo",
                    project_name="repo",
                    runtime_session_ref="rv",
                    title="Initial Visible",
                    created_at=now,
                    updated_at=now,
                ),
                AgentSession(
                    id="s_r3_hid",
                    space_id="spc_r3_mvcc",
                    session_id="sid_r3_hid",
                    worker_id="wid_r3_hid",
                    backend="codex",
                    workspace_root="/hid",
                    project_name="hid",
                    runtime_session_ref="rh",
                    title="Initial Hidden",
                    created_at=now,
                    updated_at=now,
                ),
                AgentPermission(
                    id="prm_r3_1",
                    permission_id="perm_r3_1",
                    space_id="spc_r3_mvcc",
                    session_id="sid_r3_vis",
                    worker_id="wid_r3_vis",
                    backend="codex",
                    kind="question",
                    title="Q",
                    status="pending",
                    created_at=now,
                ),
                Job(
                    id="jr_r3_1",
                    space_id="spc_r3_mvcc",
                    job_id="jid_r3_1",
                    kind="session_input",
                    target_session_id="sid_r3_vis",
                    worker_id="wid_r3_vis",
                    backend="codex",
                    workspace_root="/repo",
                    status="succeeded",
                    created_by="u_r3_own",
                    payload_json='{"prompt":"hi"}',
                    result_text="ok",
                    created_at=now,
                    updated_at=now,
                ),
                NotificationRecord(
                    id="nr_r3_1",
                    notification_id="ntf_r3_1",
                    space_id="spc_r3_mvcc",
                    recipient_user_id="u_r3_own",
                    transition_key="tk_r3_1",
                    notification_type="completion",
                    source_type="session",
                    source_id="sid_r3_vis",
                    session_id="sid_r3_vis",
                    title="Done",
                    body="B",
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )
        db.flush()
        tl_5050 = [
            {
                "id": f"tl_r3_{i:05d}",
                "space_id": "spc_r3_mvcc",
                "session_id": "sid_r3_vis",
                "seq": i,
                "item_type": "assistant_message",
                "role": "assistant",
                "text": f"row {i}",
                "tool_call_id": None,
                "tool_name": None,
                "status": "completed",
                "payload_json": '{"source":"codex"}',
                "created_at": now,
                "updated_at": now,
            }
            for i in range(1, 5051)
        ]
        db.connection().execute(AgentTimeline.__table__.insert(), tl_5050)
        db.commit()

    def _run_unlogged(sql_stmt: str, params: dict[str, Any]) -> None:
        with engine.begin() as c_un:
            if dialect == "sqlite":
                for spec in PHASE2_TRIGGER_MANIFEST:
                    c_un.exec_driver_sql(f"DROP TRIGGER IF EXISTS {spec.trigger_name}")
                c_un.execute(text(sql_stmt), params)
                for _tn, csql in _build_sqlite_triggers():
                    c_un.exec_driver_sql(csql)
            else:
                c_un.execute(text("SET LOCAL session_replication_role = 'replica'"))
                c_un.execute(text(sql_stmt), params)

    with SessionLocal() as db:
        meta = load_sync_snapshot_meta(db, settings)
        assert meta.fernet is not None

        # ---- 1. Unicode ANSI SGR digits parity (`before[٣١mafter` & `[१२mhello`) ----
        cur_u0 = evaluate_stream_cursor_step(
            db, _make_actor(db, "spc_r3_mvcc", "u_r3_own"), cursor_token="", meta=meta, now_utc=now, org_enabled=False
        ).cursor_to_emit
        db.execute(
            text("UPDATE agent_timeline SET text = :t1 WHERE id = 'tl_r3_00300'"),
            {"t1": "before[\u0663\u0661mafter"},
        )
        db.execute(
            text("UPDATE agent_timeline SET text = :t2 WHERE id = 'tl_r3_00301'"),
            {"t2": "[\u0967\u0968mhello"},
        )
        db.commit()
        db.expire_all()

        act_u = _make_actor(db, "spc_r3_mvcc", "u_r3_own")
        st_u = evaluate_stream_cursor_step(
            db, act_u, cursor_token=cur_u0, meta=meta, now_utc=now, org_enabled=False
        )
        assert st_u.kind == "changes"
        unp_u = unpack_stream_cursor(st_u.cursor_to_emit, fernet=meta.fernet)
        assert unp_u is not None
        direct_u = compute_canonical_visible_digest(
            db, act_u, policy_fp=meta.policy_fp, org_enabled=False, now_utc=now, use_incremental_cache=False
        )
        assert unp_u.head_logical_digest == direct_u, f"Unicode SGR mismatch on incremental ({dialect})"

        # Also verify fresh full-snapshot build (including SQLite _hash_sqlite_timeline_cursor_single_sid / raw cursor)!
        clear_phase2_sync_caches()
        act_u_fresh = _make_actor(db, "spc_r3_mvcc", "u_r3_own")
        st_u_fresh = evaluate_stream_cursor_step(
            db, act_u_fresh, cursor_token="", meta=meta, now_utc=now, org_enabled=False
        )
        unp_u_fresh = unpack_stream_cursor(st_u_fresh.cursor_to_emit, fernet=meta.fernet)
        assert unp_u_fresh is not None and unp_u_fresh.head_logical_digest == direct_u

        # ---- 2. Ordering A1: Unlogged edit on row 303 + logged title edit on visible session ----
        cur_a1 = st_u_fresh.cursor_to_emit
        db.rollback()
        _run_unlogged(
            "UPDATE agent_timeline SET text = :txt WHERE id = 'tl_r3_00303'",
            {"txt": "unlogged-a1-303"},
        )
        with engine.begin() as c_log1:
            c_log1.execute(
                text("UPDATE agent_sessions SET title = 'Logged Title A1', updated_at = :u WHERE id = 's_r3_vis'"),
                {"u": now + timedelta(seconds=5)},
            )
        db.expire_all()
        act_a1 = _make_actor(db, "spc_r3_mvcc", "u_r3_own")
        st_a1 = evaluate_stream_cursor_step(
            db, act_a1, cursor_token=cur_a1, meta=meta, now_utc=now, org_enabled=False
        )
        assert st_a1.kind == "changes"
        unp_a1 = unpack_stream_cursor(st_a1.cursor_to_emit, fernet=meta.fernet)
        assert unp_a1 is not None
        direct_a1 = compute_canonical_visible_digest(
            db, act_a1, policy_fp=meta.policy_fp, org_enabled=False, now_utc=now, use_incremental_cache=False
        )
        assert unp_a1.head_logical_digest == direct_a1, f"Ordering A1 stale digest on {dialect}!"
        # Immediate replay of the emitted cursor MUST return `silent` with matching digest!
        st_a1_replay = evaluate_stream_cursor_step(
            db, _make_actor(db, "spc_r3_mvcc", "u_r3_own"), cursor_token=st_a1.cursor_to_emit, meta=meta, now_utc=now, org_enabled=False
        )
        assert st_a1_replay.kind == "silent"

        # ---- 3. Ordering A2: Unlogged edit on row 303 + logged edit on row 304 (same table & session!) ----
        cur_a2 = st_a1.cursor_to_emit
        db.rollback()
        _run_unlogged(
            "UPDATE agent_timeline SET text = :txt WHERE id = 'tl_r3_00303'",
            {"txt": "unlogged-a2-303"},
        )
        with engine.begin() as c_log2:
            c_log2.execute(
                text("UPDATE agent_timeline SET text = 'logged-a2-304', updated_at = :u WHERE id = 'tl_r3_00304'"),
                {"u": now + timedelta(seconds=6)},
            )
        db.expire_all()
        act_a2 = _make_actor(db, "spc_r3_mvcc", "u_r3_own")
        st_a2 = evaluate_stream_cursor_step(
            db, act_a2, cursor_token=cur_a2, meta=meta, now_utc=now, org_enabled=False
        )
        assert st_a2.kind == "changes"
        unp_a2 = unpack_stream_cursor(st_a2.cursor_to_emit, fernet=meta.fernet)
        assert unp_a2 is not None
        direct_a2 = compute_canonical_visible_digest(
            db, act_a2, policy_fp=meta.policy_fp, org_enabled=False, now_utc=now, use_incremental_cache=False
        )
        assert unp_a2.head_logical_digest == direct_a2, f"Ordering A2 stale digest on {dialect}!"
        assert (
            evaluate_stream_cursor_step(
                db, _make_actor(db, "spc_r3_mvcc", "u_r3_own"), cursor_token=st_a2.cursor_to_emit, meta=meta, now_utc=now, org_enabled=False
            ).kind
            == "silent"
        )

        # ---- 4. Ordering A3: Viewer cursor + unlogged visible edit + logged HIDDEN session edit -> resync_required! ----
        cur_vw = evaluate_stream_cursor_step(
            db, _make_actor(db, "spc_r3_mvcc", "u_r3_vw"), cursor_token="", meta=meta, now_utc=now, org_enabled=False
        ).cursor_to_emit
        db.rollback()
        _run_unlogged(
            "UPDATE agent_timeline SET text = :txt WHERE id = 'tl_r3_00303'",
            {"txt": "unlogged-a3-visible-to-viewer"},
        )
        with engine.begin() as c_log3:
            c_log3.execute(
                text("UPDATE agent_sessions SET title = 'Hidden Edit A3', updated_at = :u WHERE id = 's_r3_hid'"),
                {"u": now + timedelta(seconds=7)},
            )
        db.expire_all()
        st_a3_vw = evaluate_stream_cursor_step(
            db, _make_actor(db, "spc_r3_mvcc", "u_r3_vw"), cursor_token=cur_vw, meta=meta, now_utc=now, org_enabled=False
        )
        assert st_a3_vw.kind == "resync_required" and st_a3_vw.reason == "head_digest_mismatch"

        # ---- 4b. Worker `NULL <-> ''` & delimiter-boundary unlogged edits (both equal-head AND advancing-head!) ----
        db.rollback()
        with engine.begin() as c_wprep:
            c_wprep.execute(text("UPDATE workers SET worker_version = NULL WHERE id = 'w_r3_vis'"))
        db.expire_all()
        cur_w0 = evaluate_stream_cursor_step(
            db, _make_actor(db, "spc_r3_mvcc", "u_r3_own"), cursor_token="", meta=meta, now_utc=now, org_enabled=False
        ).cursor_to_emit
        head_w0 = load_space_acl_state(db, "spc_r3_mvcc").head_seq
        db.rollback()

        # (i) Equal-head unlogged edit changing `worker_version` from SQL `NULL` to `''` MUST return `resync_required`!
        _run_unlogged("UPDATE workers SET worker_version = '' WHERE id = 'w_r3_vis'", {})
        db.expire_all()
        assert load_space_acl_state(db, "spc_r3_mvcc").head_seq == head_w0
        st_w_eq = evaluate_stream_cursor_step(
            db, _make_actor(db, "spc_r3_mvcc", "u_r3_own"), cursor_token=cur_w0, meta=meta, now_utc=now, org_enabled=False
        )
        assert st_w_eq.kind == "resync_required" and st_w_eq.reason == "head_digest_mismatch"

        # (ii) Advancing-head: warm fresh cursor at `''`, unlogged change back to `NULL`, then logged session title edit!
        cur_w1 = evaluate_stream_cursor_step(
            db, _make_actor(db, "spc_r3_mvcc", "u_r3_own"), cursor_token="", meta=meta, now_utc=now, org_enabled=False
        ).cursor_to_emit
        db.rollback()
        _run_unlogged("UPDATE workers SET worker_version = NULL WHERE id = 'w_r3_vis'", {})
        with engine.begin() as c_wlog:
            c_wlog.execute(
                text("UPDATE agent_sessions SET title = 'After Worker NULL', updated_at = :u WHERE id = 's_r3_vis'"),
                {"u": now + timedelta(seconds=8)},
            )
        db.expire_all()
        act_w2 = _make_actor(db, "spc_r3_mvcc", "u_r3_own")
        st_w_adv = evaluate_stream_cursor_step(
            db, act_w2, cursor_token=cur_w1, meta=meta, now_utc=now, org_enabled=False
        )
        assert st_w_adv.kind == "changes"
        unp_w_adv = unpack_stream_cursor(st_w_adv.cursor_to_emit, fernet=meta.fernet)
        assert unp_w_adv is not None
        direct_w_adv = compute_canonical_visible_digest(
            db, act_w2, policy_fp=meta.policy_fp, org_enabled=False, now_utc=now, use_incremental_cache=False
        )
        assert unp_w_adv.head_logical_digest == direct_w_adv
        assert (
            evaluate_stream_cursor_step(
                db, _make_actor(db, "spc_r3_mvcc", "u_r3_own"), cursor_token=st_w_adv.cursor_to_emit, meta=meta, now_utc=now, org_enabled=False
            ).kind
            == "silent"
        )

        # ---- 5. Ordering B (PostgreSQL): Pinned `xmin` & `xmax`, in-flight replica tx leaves `xip_list` ----
        if dialect == "postgresql":
            db.rollback()
            c_anchor = engine.connect()
            tx_anchor = c_anchor.begin()
            c_unlogged = engine.connect()
            tx_unlogged = c_unlogged.begin()
            try:
                # Allocate real XID on c_anchor so snapshot `xmin` stays pinned!
                xid_anchor = int(c_anchor.execute(text("SELECT pg_current_xact_id()::text")).scalar() or 0)
                assert xid_anchor > 0

                # Start in-flight unlogged edit on c_unlogged (allocating xid_unlogged > xid_anchor, uncommitted!)
                c_unlogged.execute(text("SET LOCAL session_replication_role = 'replica'"))
                c_unlogged.execute(
                    text("UPDATE agent_timeline SET text = 'ordering-b-inflight-303' WHERE id = 'tl_r3_00303'")
                )
                xid_unlogged = int(c_unlogged.execute(text("SELECT pg_current_xact_id()::text")).scalar() or 0)
                assert xid_unlogged > xid_anchor

                # Allocate and commit one higher XID on c_bumper so `xmax` is already > xid_unlogged
                # BEFORE cur_b is warmed (producing exact `xid_anchor:xmax:xid_anchor,xid_unlogged` -> `xid_anchor:xmax:xid_anchor`!)
                with engine.begin() as c_bumper:
                    xid_bumper = int(c_bumper.execute(text("SELECT pg_current_xact_id()::text")).scalar() or 0)
                    assert xid_bumper > xid_unlogged

                # Warm cursor on `db` while c_unlogged is still in flight!
                db.rollback()
                snap_before = str(db.execute(text("SELECT pg_current_snapshot()::text")).scalar())
                head_b = load_space_acl_state(db, "spc_r3_mvcc").head_seq
                cur_b = evaluate_stream_cursor_step(
                    db, _make_actor(db, "spc_r3_mvcc", "u_r3_own"), cursor_token="", meta=meta, now_utc=now, org_enabled=False
                ).cursor_to_emit
                db.rollback()

                # Commit c_unlogged while c_anchor remains open -> xmin & xmax stay IDENTICAL, only xip_list shrinks!
                tx_unlogged.commit()

                snap_after = str(db.execute(text("SELECT pg_current_snapshot()::text")).scalar())
                assert snap_before.split(":")[:2] == snap_after.split(":")[:2], (
                    f"Expected identical xmin:xmax, got {snap_before} vs {snap_after}"
                )
                assert snap_before != snap_after
                assert load_space_acl_state(db, "spc_r3_mvcc").head_seq == head_b

                st_b = evaluate_stream_cursor_step(
                    db, _make_actor(db, "spc_r3_mvcc", "u_r3_own"), cursor_token=cur_b, meta=meta, now_utc=now, org_enabled=False
                )
                assert st_b.kind == "resync_required" and st_b.reason == "head_digest_mismatch", (
                    f"Ordering B failed: snap {snap_before} -> {snap_after}, got {st_b}"
                )
            finally:
                if tx_unlogged.is_active:
                    tx_unlogged.rollback()
                c_unlogged.close()
                if tx_anchor.is_active:
                    tx_anchor.rollback()
                c_anchor.close()
    clear_phase2_sync_caches()


def test_g21_r3_small_space_100_msgs_10_cold_jobs_zero_cold_sql(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gate G2.1 Round 3 Fix 4:
    Small space (`1` session, `100` timeline messages, `10` cold `job_blobs`) uses `_SPACE_DIGEST_CACHE`
    so incremental `GET /api/sync/inbox` requests execute **0 `job_blobs` SQL** (verified via both
    SQLAlchemy `before_cursor_execute` AND raw `sqlite3` `set_trace_callback`!) with exact digest parity.
    """
    monkeypatch.setenv("AGENTHUB_JOB_BLOBS_SPLIT_ENABLED", "1")
    get_settings.cache_clear()
    db_file = tmp_path / "g21_r3_small_100tl_10cold.sqlite3"
    app = create_app(
        Settings(
            database_url=f"sqlite+pysqlite:///{db_file.as_posix()}",
            bootstrap_token="bootstrap-test-token",
            cookie_secure=False,
            rate_limit_enabled=False,
        )
    )
    clear_phase2_sync_caches()
    try:
        with TestClient(app) as tc:
            owner = bootstrap_owner(tc, "g21-r3-small@example.com")
            hdrs = auth_headers(owner)
            sp_id = owner["space"]["space_id"]
            uid = owner["user"]["id"]
            eng: Engine = app.state.db_engine
            now = datetime(2026, 2, 7, 10, 0, 0)

            with app.state.SessionLocal() as db:
                w = Worker(
                    id="w_r3_sm",
                    space_id=sp_id,
                    worker_id="wid_r3_sm",
                    machine_name="MSmall",
                    os="linux",
                    token_hash="h",
                    created_at=now,
                    updated_at=now,
                )
                db.add(w)
                db.flush()
                grant_worker_creator(db, w, uid)
                db.add(
                    AgentSession(
                        id="s_r3_sm",
                        space_id=sp_id,
                        session_id="sid_r3_sm",
                        worker_id="wid_r3_sm",
                        backend="codex",
                        workspace_root="/repo",
                        project_name="repo",
                        runtime_session_ref="r",
                        title="Small Thread",
                        created_at=now,
                        updated_at=now,
                    )
                )
                db.flush()
                tl_100 = [
                    {
                        "id": f"tl_r3_sm_{i:04d}",
                        "space_id": sp_id,
                        "session_id": "sid_r3_sm",
                        "seq": i,
                        "item_type": "assistant_message",
                        "role": "assistant",
                        "text": f"short thread turn {i}",
                        "tool_call_id": None,
                        "tool_name": None,
                        "status": "completed",
                        "payload_json": '{"source":"codex_app_server"}',
                        "created_at": now,
                        "updated_at": now,
                    }
                    for i in range(1, 101)
                ]
                db.connection().execute(AgentTimeline.__table__.insert(), tl_100)
                big_blob = "S" * (64 * 1024)
                for j_i in range(10):
                    db.add(
                        Job(
                            id=f"jr_r3_sm_{j_i}",
                            space_id=sp_id,
                            job_id=f"jid_r3_sm_{j_i:03d}",
                            kind="session_input",
                            target_session_id="sid_r3_sm",
                            worker_id="wid_r3_sm",
                            backend="codex",
                            workspace_root="/repo",
                            status="succeeded",
                            created_by=uid,
                            payload_json=dumps_json({"prompt": "go", "pad": big_blob}),
                            result_text="done-" + big_blob,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                db.commit()

            set_cold_job_split_mode(eng, "enabled")
            with app.state.SessionLocal() as db:
                assert backfill_cold_job_blobs(db, batch_size=50, max_duration_seconds=5.0) == 10

            # Initial warm + 2 warmup increments
            r0 = tc.get("/api/sync/inbox?limit=100", headers=hdrs)
            assert r0.status_code == 200
            cur_sm = r0.json()["cursor"]
            acl_sm = r0.json()["acl_token"]
            for warm_i in range(1, 3):
                ts_w = now + timedelta(seconds=warm_i)
                with app.state.SessionLocal() as db:
                    db.execute(
                        text("UPDATE agent_sessions SET title = :t, updated_at = :u WHERE id = 's_r3_sm'"),
                        {"t": f"Warm {warm_i}", "u": ts_w},
                    )
                    db.add(
                        AgentTimeline(
                            id=f"tl_r3_sm_w{warm_i}",
                            space_id=sp_id,
                            session_id="sid_r3_sm",
                            seq=100 + warm_i,
                            item_type="assistant_message",
                            role="assistant",
                            text=f"warm {warm_i}",
                            payload_json="{}",
                            created_at=ts_w,
                            updated_at=ts_w,
                        )
                    )
                    db.commit()
                p_w: dict[str, Any] = {"cursor": cur_sm}
                if warm_i % 2 == 0:
                    p_w["known_acl_token"] = acl_sm
                rw = tc.get("/api/sync/inbox", params=p_w, headers=hdrs)
                assert rw.status_code == 200
                cur_sm = rw.json()["cursor"]

            sa_blob_sql: list[str] = []
            raw_blob_sql: list[str] = []
            in_get = False

            def _on_sa_sql(_c, _cur, stmt, _p, _ctx, _m):
                if in_get and "job_blobs" in stmt.lower():
                    sa_blob_sql.append(stmt)

            def _on_raw_trace(stmt: str) -> None:
                if in_get and "job_blobs" in stmt.lower():
                    raw_blob_sql.append(stmt)

            with eng.connect() as c_hook:
                raw_sqlite_conn = c_hook.connection.dbapi_connection
                assert raw_sqlite_conn is not None
                raw_sqlite_conn.set_trace_callback(_on_raw_trace)

            event.listen(eng, "before_cursor_execute", _on_sa_sql)
            try:
                samples_ms: list[float] = []
                last_body: dict[str, Any] = {}
                for step_i in range(1, 21):
                    ts_s = now + timedelta(seconds=10 + step_i)
                    with app.state.SessionLocal() as db:
                        db.execute(
                            text("UPDATE agent_sessions SET title = :t, updated_at = :u WHERE id = 's_r3_sm'"),
                            {"t": f"Turn {step_i}", "u": ts_s},
                        )
                        db.add(
                            AgentTimeline(
                                id=f"tl_r3_sm_s{step_i:03d}",
                                space_id=sp_id,
                                session_id="sid_r3_sm",
                                seq=102 + step_i,
                                item_type="assistant_message",
                                role="assistant",
                                text=f"turn {step_i}",
                                payload_json="{}",
                                created_at=ts_s,
                                updated_at=ts_s,
                            )
                        )
                        db.commit()

                    params_s: dict[str, Any] = {"cursor": cur_sm}
                    if step_i % 2 == 0:
                        params_s["known_acl_token"] = acl_sm
                    in_get = True
                    t0 = time.perf_counter()
                    rs = tc.get("/api/sync/inbox", params=params_s, headers=hdrs)
                    samples_ms.append((time.perf_counter() - t0) * 1000.0)
                    in_get = False
                    assert rs.status_code == 200
                    last_body = rs.json()
                    assert len(last_body["items"]) == 1
                    cur_sm = last_body["cursor"]
            finally:
                in_get = False
                event.remove(eng, "before_cursor_execute", _on_sa_sql)
                with eng.connect() as c_unhook:
                    if c_unhook.connection.dbapi_connection is not None:
                        c_unhook.connection.dbapi_connection.set_trace_callback(None)

            assert sa_blob_sql == [], f"Expected 0 SQLAlchemy job_blobs SQL, got {sa_blob_sql}"
            assert raw_blob_sql == [], f"Expected 0 raw sqlite3 job_blobs SQL, got {raw_blob_sql}"
            sorted_ms = sorted(samples_ms)
            p50 = statistics.median(sorted_ms)
            p95 = sorted_ms[min(len(sorted_ms) - 1, int(len(sorted_ms) * 0.95))]
            assert p50 < 40.0 and p95 < 50.0, f"Small space samples={samples_ms} p50={p50:.2f} p95={p95:.2f}"

            with app.state.SessionLocal() as db:
                meta = load_sync_snapshot_meta(db, app.state.settings)
                assert meta.fernet is not None
                unp = unpack_stream_cursor(last_body["stream_cursor"], fernet=meta.fernet)
                assert unp is not None
                direct = compute_canonical_visible_digest(
                    db,
                    _make_actor(db, sp_id, uid),
                    policy_fp=meta.policy_fp,
                    org_enabled=False,
                    now_utc=now + timedelta(seconds=40),
                    use_incremental_cache=False,
                )
                assert unp.head_logical_digest == direct
    finally:
        clear_phase2_sync_caches()
        app.state.db_engine.dispose()
        get_settings.cache_clear()


def test_g2_live_r2_verify_viewer_in_snapshot_supports_two_arg_authenticate_actor_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ensure Phase 0 benchmark 2-arg authenticate_actor(request, db) monkeypatch works on /api/sync/inbox while preserving now forwarding."""
    import app.core.deps as deps_mod

    db_file = tmp_path / "bench_compat.db"
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", f"sqlite:///{db_file.as_posix()}")
    monkeypatch.setenv("AGENTHUB_BOOTSTRAP_TOKEN", "bootstrap-test-token")
    get_settings.cache_clear()
    clear_phase2_sync_caches()
    app = create_app()
    try:
        with TestClient(app) as tc:
            owner = bootstrap_owner(tc, "bench-compat-owner@example.com")
            owner_uid = owner["user"]["id"]
            space_id = owner["space"]["space_id"]

            # 1) 2-argument override (exact signature used by bench-perf-baseline.py line 1298)
            orig_auth = deps_mod.authenticate_actor

            def _two_arg_ro_bench_auth(request, db):
                bench_uid = request.headers.get("x-bench-ro-user-id")
                if bench_uid:
                    user = db.get(User, bench_uid)
                    if user and user.is_active:
                        return deps_mod.Actor("user", user.id, "cookie", user=user)
                    return None
                return orig_auth(request, db)

            monkeypatch.setattr(deps_mod, "authenticate_actor", _two_arg_ro_bench_auth)
            bench_headers = {
                "X-Bench-RO-User-Id": owner_uid,
                "X-AgentHub-Space": space_id,
                "Accept-Encoding": "identity",
            }
            r_first = tc.get("/api/sync/inbox", params={"limit": 50}, headers=bench_headers)
            assert r_first.status_code == 200, r_first.text
            body_first = r_first.json()
            assert "items" in body_first and "acl_token" in body_first

            r_known = tc.get(
                "/api/sync/inbox",
                params={"limit": 50, "known_acl_token": body_first["acl_token"]},
                headers=bench_headers,
            )
            assert r_known.status_code == 200, r_known.text

            # 2) Keyword-aware override still receives deterministic `now`
            seen_nows: list[datetime | None] = []

            def _kw_aware_auth(request, db, *, now=None):
                seen_nows.append(now)
                return _two_arg_ro_bench_auth(request, db)

            monkeypatch.setattr(deps_mod, "authenticate_actor", _kw_aware_auth)
            r_kw = tc.get("/api/sync/inbox", params={"limit": 50}, headers=bench_headers)
            assert r_kw.status_code == 200, r_kw.text
            assert len(seen_nows) == 1 and isinstance(seen_nows[0], datetime)

            # 3) Positional-only `now`, `*now` varargs, and `(now, db)` parameter-name collision
            pos_only_calls = 0

            def _pos_only_now_auth(request, db, now=None, /):
                nonlocal pos_only_calls
                pos_only_calls += 1
                assert now is None
                return _two_arg_ro_bench_auth(request, db)

            monkeypatch.setattr(deps_mod, "authenticate_actor", _pos_only_now_auth)
            r_pos_only = tc.get("/api/sync/inbox", params={"limit": 50}, headers=bench_headers)
            assert r_pos_only.status_code == 200, r_pos_only.text
            assert pos_only_calls == 1

            vararg_calls = 0

            def _vararg_now_auth(request, db, *now):
                nonlocal vararg_calls
                vararg_calls += 1
                assert now == ()
                return _two_arg_ro_bench_auth(request, db)

            monkeypatch.setattr(deps_mod, "authenticate_actor", _vararg_now_auth)
            r_vararg = tc.get("/api/sync/inbox", params={"limit": 50}, headers=bench_headers)
            assert r_vararg.status_code == 200, r_vararg.text
            assert vararg_calls == 1

            first_arg_now_calls = 0

            def _first_arg_named_now(now, db):
                nonlocal first_arg_now_calls
                first_arg_now_calls += 1
                return _two_arg_ro_bench_auth(now, db)

            monkeypatch.setattr(deps_mod, "authenticate_actor", _first_arg_named_now)
            r_first_named = tc.get("/api/sync/inbox", params={"limit": 50}, headers=bench_headers)
            assert r_first_named.status_code == 200, r_first_named.text
            assert first_arg_now_calls == 1

            # 4) Opaque slotted two-argument callable whose inspect.signature() raises ValueError
            class _OpaqueTwoArgCallable:
                __slots__ = ("calls",)

                def __init__(self) -> None:
                    self.calls = 0

                @property
                def __signature__(self):
                    raise ValueError("no signature available for opaque 2-arg callable")

                def __call__(self, request, db):
                    self.calls += 1
                    return _two_arg_ro_bench_auth(request, db)

            opaque_two_arg = _OpaqueTwoArgCallable()
            monkeypatch.setattr(deps_mod, "authenticate_actor", opaque_two_arg)
            r_opaque_2 = tc.get("/api/sync/inbox", params={"limit": 50}, headers=bench_headers)
            assert r_opaque_2.status_code == 200, r_opaque_2.text
            assert opaque_two_arg.calls == 1

            # 5) Opaque slotted keyword-aware callable declared via set_authenticate_actor_override
            class _OpaqueKwCallable:
                __slots__ = ("seen_nows",)

                def __init__(self) -> None:
                    self.seen_nows: list[datetime | None] = []

                @property
                def __signature__(self):
                    raise ValueError("no signature available for opaque kw callable")

                def __call__(self, request, db, *, now=None):
                    self.seen_nows.append(now)
                    return _two_arg_ro_bench_auth(request, db)

            opaque_kw = _OpaqueKwCallable()
            try:
                deps_mod.set_authenticate_actor_override(opaque_kw, accepts_now_kwarg=True)
                r_opaque_kw = tc.get("/api/sync/inbox", params={"limit": 50}, headers=bench_headers)
                assert r_opaque_kw.status_code == 200, r_opaque_kw.text
                assert len(opaque_kw.seen_nows) == 1 and isinstance(opaque_kw.seen_nows[0], datetime)
            finally:
                deps_mod.reset_authenticate_actor()

            # 6) Sentinel TypeError raised inside callback body propagates after exactly one call
            sentinel_err = TypeError("sentinel_body_type_error")
            body_err_calls = 0

            def _raising_two_arg(request, db):
                nonlocal body_err_calls
                body_err_calls += 1
                raise sentinel_err

            monkeypatch.setattr(deps_mod, "authenticate_actor", _raising_two_arg)
            with pytest.raises(TypeError) as exc_info:
                tc.get("/api/sync/inbox", params={"limit": 50}, headers=bench_headers)
            assert exc_info.value is sentinel_err
            assert body_err_calls == 1
    finally:
        clear_phase2_sync_caches()
        app.state.db_engine.dispose()
        get_settings.cache_clear()


