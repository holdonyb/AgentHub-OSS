"""Phase 2 changelog/watermark schema, 42-trigger manifest, readiness probe, and sync identity fences."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
import json
import threading
from typing import Any
from uuid import uuid4

from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session

from app.core.config import get_settings

PHASE2_DDL_MARKER = "ah_phase2_ddl_v221"

SYNC_SIGNING_KEY_SETTING = "sync.signing_key.v1"
SYNC_DB_INCARNATION_SETTING = "sync.db_incarnation.v1"
SYNC_RESTORE_ID_SETTING = "sync.restore_id.v1"
JOBS_COLD_SPLIT_MODE_SETTING = "jobs.cold_split_mode.v1"

PG_CHANGELOG_ADVISORY_LOCK = (2147483001, 1)
PG_COLD_SPLIT_ADVISORY_LOCK = (2147483002, 1)

HALF_MIN_752 = str(5 ** 1075)
assert len(HALF_MIN_752) == 752

# Exact 29 Python 3.11 str.isspace() Unicode codepoints
PY_WS_CODEPOINTS: tuple[int, ...] = (
    9, 10, 11, 12, 13, 28, 29, 30, 31, 32,
    133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198,
    8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288,
)
SQLITE_PY_WS_EXPR = "char(" + ",".join(str(cp) for cp in PY_WS_CODEPOINTS) + ")"
PG_PY_WS_EXPR = (
    "U&'\\0009\\000A\\000B\\000C\\000D\\001C\\001D\\001E\\001F\\0020"
    "\\0085\\00A0\\1680\\2000\\2001\\2002\\2003\\2004\\2005\\2006"
    "\\2007\\2008\\2009\\200A\\2028\\2029\\202F\\205F\\3000'"
)


@dataclass(frozen=True)
class Phase2TriggerSpec:
    table_name: str
    op_name: str  # 'insert' | 'delete' | 'update'
    expected_tgtype: int  # 5=AFTER INSERT ROW, 9=AFTER DELETE ROW, 17=AFTER UPDATE ROW
    trigger_name: str
    pg_fn_name: str


PHASE2_SOURCE_TABLES: tuple[str, ...] = (
    "agent_sessions",
    "agent_timeline",
    "agent_permissions",
    "workers",
    "jobs",
    "notification_records",
    "spaces",
    "space_memberships",
    "worker_grants",
    "project_grants",
    "workspace_bindings",
    "work_projects",
    "session_privacy_tombstones",
    "users",
)

PHASE2_OP_TGTYPES: tuple[tuple[str, int], ...] = (
    ("insert", 5),
    ("delete", 9),
    ("update", 17),
)

PHASE2_TRIGGER_MANIFEST: tuple[Phase2TriggerSpec, ...] = tuple(
    Phase2TriggerSpec(
        table_name=tbl,
        op_name=op_name,
        expected_tgtype=tgtype,
        trigger_name=f"trg_ah_p2_{tbl}_{op_name}",
        pg_fn_name=f"fn_ah_p2_{tbl}",
    )
    for tbl in PHASE2_SOURCE_TABLES
    for op_name, tgtype in PHASE2_OP_TGTYPES
)
assert len(PHASE2_TRIGGER_MANIFEST) == 42

PG_STAGE_TABLE_NAME = "space_changelog_tx_stage"
PG_STAGE_FLUSH_TRIGGER_NAME = "trg_ah_changelog_stage_flush"
PG_STAGE_FLUSH_FN_NAME = "fn_ah_changelog_stage_flush"

_invalidation_lock = threading.Lock()
_invalidation_callbacks: list[Callable[[], None]] = []


def register_sync_cache_invalidation_callback(callback: Callable[[], None]) -> None:
    with _invalidation_lock:
        if callback not in _invalidation_callbacks:
            _invalidation_callbacks.append(callback)


def notify_local_sync_cache_invalidation() -> None:
    with _invalidation_lock:
        callbacks = list(_invalidation_callbacks)
    for cb in callbacks:
        try:
            cb()
        except Exception:
            pass


def _as_connection(db_or_conn: Session | Connection) -> Connection:
    if isinstance(db_or_conn, Connection):
        return db_or_conn
    return db_or_conn.connection()


def has_phase2_changelog_schema(db_or_conn: Session | Connection) -> bool:
    """Zero-DML dual-dialect readiness probe derived 100% from PHASE2_TRIGGER_MANIFEST."""
    try:
        conn = _as_connection(db_or_conn)
        dialect = conn.dialect.name
        if dialect == "sqlite":
            meta_rows = conn.execute(
                text(
                    "SELECT type, name, tbl_name, sql FROM sqlite_master "
                    "WHERE (type = 'table' AND name IN ('space_acl_state', 'space_changelog', 'space_pruned_scope_watermarks')) "
                    "OR type = 'trigger'"
                )
            ).all()
            live_tables: set[str] = set()
            live_trigs: dict[str, tuple[str, str]] = {}
            for r in meta_rows:
                kind = str(r[0])
                if kind == "table":
                    live_tables.add(str(r[1]))
                elif kind == "trigger":
                    live_trigs[str(r[1])] = (str(r[2]), str(r[3] or ""))
            if live_tables != {
                "space_acl_state",
                "space_changelog",
                "space_pruned_scope_watermarks",
            }:
                return False
            for spec in PHASE2_TRIGGER_MANIFEST:
                trig_info = live_trigs.get(spec.trigger_name)
                if trig_info is None or trig_info[0] != spec.table_name:
                    return False
                if PHASE2_DDL_MARKER not in trig_info[1]:
                    return False
            return True

        if dialect == "postgresql":
            rep_role = conn.execute(text("SELECT current_setting('session_replication_role')")).scalar()
            if str(rep_role or "") != "origin":
                return False
            tbl_rows = conn.execute(
                text(
                    """
                    SELECT cls.relname
                    FROM pg_class cls
                    JOIN pg_namespace ns ON ns.oid = cls.relnamespace
                    WHERE ns.nspname = current_schema()
                      AND cls.relkind = 'r'
                      AND cls.relname IN (
                        'space_acl_state',
                        'space_changelog',
                        'space_pruned_scope_watermarks',
                        'space_changelog_tx_stage'
                      )
                    """
                )
            ).all()
            if {str(r[0]) for r in tbl_rows} != {
                "space_acl_state",
                "space_changelog",
                "space_pruned_scope_watermarks",
                "space_changelog_tx_stage",
            }:
                return False

            trig_rows = conn.execute(
                text(
                    """
                    SELECT
                      tg.tgname,
                      cls.relname AS tbl_name,
                      tg.tgtype::integer AS tgtype,
                      tg.tgenabled::text AS tgenabled,
                      tg.tgisinternal AS tgisinternal,
                      tg.tgconstraint::bigint AS tgconstraint,
                      tg.tgdeferrable AS tgdeferrable,
                      tg.tginitdeferred AS tginitdeferred,
                      fn_ns.nspname AS fn_schema,
                      proc.proname AS fn_name,
                      (tg.tgfoid = to_regproc(format('%I.%I', current_schema(), proc.proname))) AS exact_oid_match,
                      (POSITION(:marker IN proc.prosrc) > 0) AS has_marker
                    FROM pg_trigger tg
                    JOIN pg_class cls ON cls.oid = tg.tgrelid
                    JOIN pg_namespace tbl_ns ON tbl_ns.oid = cls.relnamespace
                    JOIN pg_proc proc ON proc.oid = tg.tgfoid
                    JOIN pg_namespace fn_ns ON fn_ns.oid = proc.pronamespace
                    WHERE tbl_ns.nspname = current_schema()
                    """
                ),
                {"marker": PHASE2_DDL_MARKER},
            ).mappings().all()

            by_name: dict[tuple[str, str], dict[str, Any]] = {}
            for row in trig_rows:
                by_name[(str(row["tbl_name"]), str(row["tgname"]))] = dict(row)

            cur_schema = str(conn.execute(text("SELECT current_schema()")).scalar() or "")
            for spec in PHASE2_TRIGGER_MANIFEST:
                meta = by_name.get((spec.table_name, spec.trigger_name))
                if meta is None:
                    return False
                if bool(meta["tgisinternal"]):
                    return False
                if str(meta["tgenabled"]) not in ("O", "A"):
                    return False
                if int(meta["tgtype"]) != spec.expected_tgtype:
                    return False
                if str(meta["fn_schema"]) != cur_schema:
                    return False
                if str(meta["fn_name"]) != spec.pg_fn_name:
                    return False
                if not bool(meta["exact_oid_match"]):
                    return False
                if not bool(meta["has_marker"]):
                    return False

            flush_meta = by_name.get((PG_STAGE_TABLE_NAME, PG_STAGE_FLUSH_TRIGGER_NAME))
            if flush_meta is None:
                return False
            if str(flush_meta["tgenabled"]) not in ("O", "A"):
                return False
            if int(flush_meta["tgconstraint"] or 0) == 0:
                return False
            if not bool(flush_meta["tgdeferrable"]) or not bool(flush_meta["tginitdeferred"]):
                return False
            if int(flush_meta["tgtype"]) != 5:
                return False
            if str(flush_meta["fn_schema"]) != cur_schema:
                return False
            if str(flush_meta["fn_name"]) != PG_STAGE_FLUSH_FN_NAME:
                return False
            if not bool(flush_meta["exact_oid_match"]):
                return False
            return True

        return False
    except Exception:
        return False


def ensure_sync_system_settings(target: Engine | Connection) -> None:
    """Idempotently persist system-global sync identity & signing keys (0 writes on second boot!)."""
    settings = get_settings()

    def _apply(conn: Connection) -> None:
        if conn.dialect.name == "sqlite":
            has_tbl = conn.execute(
                text("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'setting_entries'")
            ).first()
            if has_tbl is None:
                return
        else:
            has_tbl = conn.execute(
                text(
                    "SELECT 1 FROM pg_class cls JOIN pg_namespace ns ON ns.oid = cls.relnamespace "
                    "WHERE ns.nspname = current_schema() AND cls.relname = 'setting_entries' AND cls.relkind = 'r'"
                )
            ).first()
            if has_tbl is None:
                return

        wanted_keys = [
            SYNC_DB_INCARNATION_SETTING,
            SYNC_RESTORE_ID_SETTING,
            JOBS_COLD_SPLIT_MODE_SETTING,
        ]
        if not (settings.sync_signing_key and settings.sync_signing_key.strip()):
            wanted_keys.append(SYNC_SIGNING_KEY_SETTING)

        rows = conn.execute(
            text(
                "SELECT key, value_json FROM setting_entries "
                "WHERE scope_type = 'system' AND scope_id = 'global' "
                "AND key IN (:k1, :k2, :k3, :k4)"
            ),
            {
                "k1": SYNC_DB_INCARNATION_SETTING,
                "k2": SYNC_RESTORE_ID_SETTING,
                "k3": JOBS_COLD_SPLIT_MODE_SETTING,
                "k4": SYNC_SIGNING_KEY_SETTING,
            },
        ).all()
        existing = {str(r[0]): str(r[1]) for r in rows}

        missing: list[tuple[str, str]] = []
        if SYNC_DB_INCARNATION_SETTING not in existing:
            missing.append((SYNC_DB_INCARNATION_SETTING, json.dumps(uuid4().hex)))
        if SYNC_RESTORE_ID_SETTING not in existing:
            missing.append((SYNC_RESTORE_ID_SETTING, json.dumps(uuid4().hex)))
        if JOBS_COLD_SPLIT_MODE_SETTING not in existing:
            missing.append((JOBS_COLD_SPLIT_MODE_SETTING, json.dumps("disabled")))
        if (
            SYNC_SIGNING_KEY_SETTING in wanted_keys
            and SYNC_SIGNING_KEY_SETTING not in existing
        ):
            missing.append((SYNC_SIGNING_KEY_SETTING, json.dumps(Fernet.generate_key().decode("ascii"))))

        if not missing:
            return

        now = datetime.utcnow()
        for key_name, val_json in missing:
            if conn.dialect.name == "sqlite":
                conn.execute(
                    text(
                        "INSERT OR IGNORE INTO setting_entries "
                        "(id, scope_type, scope_id, key, value_json, created_at, updated_at) "
                        "VALUES (:id, 'system', 'global', :key, :val, :now, :now)"
                    ),
                    {"id": f"set_{uuid4().hex}", "key": key_name, "val": val_json, "now": now},
                )
            else:
                conn.execute(
                    text(
                        "INSERT INTO setting_entries "
                        "(id, scope_type, scope_id, key, value_json, created_at, updated_at) "
                        "VALUES (:id, 'system', 'global', :key, :val, :now, :now) "
                        "ON CONFLICT ON CONSTRAINT uq_setting_scope_key DO NOTHING"
                    ),
                    {"id": f"set_{uuid4().hex}", "key": key_name, "val": val_json, "now": now},
                )

    if isinstance(target, Engine):
        with target.connect() as read_conn:
            # Check in read-only transaction first so second boot opens ZERO write transactions!
            if read_conn.dialect.name == "sqlite":
                has_tbl = read_conn.execute(
                    text("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'setting_entries'")
                ).first()
                if has_tbl is None:
                    return
                need_signing = not (settings.sync_signing_key and settings.sync_signing_key.strip())
                expected_cnt = 4 if need_signing else 3
                rows = read_conn.execute(
                    text(
                        "SELECT key FROM setting_entries "
                        "WHERE scope_type = 'system' AND scope_id = 'global' "
                        "AND key IN (:k1, :k2, :k3, :k4)"
                    ),
                    {
                        "k1": SYNC_DB_INCARNATION_SETTING,
                        "k2": SYNC_RESTORE_ID_SETTING,
                        "k3": JOBS_COLD_SPLIT_MODE_SETTING,
                        "k4": SYNC_SIGNING_KEY_SETTING if need_signing else "__unused__",
                    },
                ).all()
                if len({str(r[0]) for r in rows}) >= expected_cnt:
                    return
        with target.begin() as write_conn:
            _apply(write_conn)
    else:
        _apply(target)


def rotate_sync_restore_generation(db_or_conn: Session | Connection) -> str:
    """Rotate sync.restore_id.v1 to a fresh cryptographic UUIDv4 hex and clear local process caches."""
    new_restore_id = uuid4().hex
    val_json = json.dumps(new_restore_id)
    now = datetime.utcnow()
    conn = _as_connection(db_or_conn)
    ensure_sync_system_settings(conn)
    if conn.dialect.name == "sqlite":
        conn.execute(
            text(
                "INSERT INTO setting_entries (id, scope_type, scope_id, key, value_json, created_at, updated_at) "
                "VALUES (:id, 'system', 'global', :key, :val, :now, :now) "
                "ON CONFLICT(scope_type, scope_id, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at"
            ),
            {"id": f"set_{uuid4().hex}", "key": SYNC_RESTORE_ID_SETTING, "val": val_json, "now": now},
        )
    else:
        conn.execute(
            text(
                "INSERT INTO setting_entries (id, scope_type, scope_id, key, value_json, created_at, updated_at) "
                "VALUES (:id, 'system', 'global', :key, :val, :now, :now) "
                "ON CONFLICT ON CONSTRAINT uq_setting_scope_key DO UPDATE SET value_json = EXCLUDED.value_json, updated_at = EXCLUDED.updated_at"
            ),
            {"id": f"set_{uuid4().hex}", "key": SYNC_RESTORE_ID_SETTING, "val": val_json, "now": now},
        )
    if isinstance(db_or_conn, Session):
        db_or_conn.commit()
    notify_local_sync_cache_invalidation()
    return new_restore_id


# ============================================================================
# SQLite 3.39+ Trigger SQL Builders
# ============================================================================

def _sq_nonempty_space(expr: str) -> str:
    return f"(({expr}) IS NOT NULL AND ({expr}) <> '')"


def _sq_no_nul(expr: str) -> str:
    return f"(({expr}) IS NULL OR CAST(SUBSTR(({expr}), 1) AS BLOB) = CAST(({expr}) AS BLOB))"


def _sq_distinct(cols: tuple[str, ...]) -> str:
    return " OR ".join(f"(OLD.{c} IS NOT NEW.{c})" for c in cols)


def _sq_emit_simple(
    *,
    bump_acl: int,
    sp_expr: str,
    entity_type: str,
    entity_id_expr: str,
    session_expr: str = "NULL",
    recipient_expr: str = "NULL",
    worker_expr: str = "NULL",
    aux_expr: str = "NULL",
    scope_kind_expr: str,
    scope_json_expr: str,
    op_expr: str,
    extra_cond: str = "1",
) -> str:
    cond = f"{_sq_nonempty_space(sp_expr)} AND ({extra_cond})"
    init_epoch = 2 if bump_acl else 1
    bump_inc = 1 if bump_acl else 0
    return f"""
  INSERT INTO space_changelog (
    space_id, entity_type, entity_id, session_id, recipient_user_id, worker_id, aux_scope_id,
    scope_kind, scope_json, op, created_at
  )
  SELECT
    {sp_expr}, '{entity_type}', {entity_id_expr}, {session_expr}, {recipient_expr}, {worker_expr}, {aux_expr},
    {scope_kind_expr}, {scope_json_expr}, {op_expr}, CURRENT_TIMESTAMP
  WHERE {cond};
  INSERT INTO space_acl_state (
    space_id, acl_epoch, head_seq, pruned_through_seq, watermark_gc_floor_seq, updated_at
  )
  SELECT
    {sp_expr},
    {init_epoch},
    (SELECT MAX(c.seq) FROM space_changelog c WHERE c.space_id = ({sp_expr})),
    0,
    0,
    CURRENT_TIMESTAMP
  WHERE {cond}
  ON CONFLICT(space_id) DO UPDATE SET
    acl_epoch = space_acl_state.acl_epoch + {bump_inc},
    head_seq = MAX(space_acl_state.head_seq, excluded.head_seq),
    updated_at = CURRENT_TIMESTAMP;"""


def _sqlite_payload_eval_cte(prefix: str, p_expr: str) -> str:
    """Generates CTEs computing `{prefix}_eval(nul_safe, handoff_truthy, p_target_sid_truthy, p_target_sid_str, p_sid_str, p_root_str, p_source_present, p_source_json, extra_dirs_json, run_id_json, has_work_exec, handoff_present, handoff_json)`."""
    return f"""
    {prefix}_inp(p) AS (SELECT {p_expr}),
    {prefix}_base(ok, n) AS (
      SELECT
        CASE
          WHEN p IS NULL THEN 0
          WHEN CAST(SUBSTR(p, 1) AS BLOB) != CAST(p AS BLOB) THEN 0
          ELSE 1
        END,
        CASE WHEN p IS NULL THEN 0 ELSE LENGTH(p) END
      FROM {prefix}_inp
    ),
    {prefix}_scan(pos, in_str, depth, max_depth, in_num, num_flt, num_digits, over_int, out_buf) AS (
      SELECT 1, 0, 0, 0, 0, 0, 0, 0, ''
      FROM {prefix}_base WHERE ok = 1
      UNION ALL
      SELECT
        CASE
          WHEN s.in_str = 1 THEN
            CASE
              WHEN INSTR(SUBSTR(i.p, s.pos), '"') = 0 AND INSTR(SUBSTR(i.p, s.pos), '\\') = 0 THEN b.n + 1
              WHEN INSTR(SUBSTR(i.p, s.pos), '\\') > 0 AND (INSTR(SUBSTR(i.p, s.pos), '"') = 0 OR INSTR(SUBSTR(i.p, s.pos), '\\') < INSTR(SUBSTR(i.p, s.pos), '"'))
                THEN s.pos + INSTR(SUBSTR(i.p, s.pos), '\\') + 1
              ELSE s.pos + INSTR(SUBSTR(i.p, s.pos), '"')
            END
          ELSE
            CASE
              WHEN SUBSTR(i.p, s.pos, 1) = '-' AND s.in_num = 0 AND SUBSTR(i.p, s.pos, 9) = '-Infinity' THEN s.pos + 9
              WHEN SUBSTR(i.p, s.pos, 1) = 'I' AND SUBSTR(i.p, s.pos, 8) = 'Infinity' THEN s.pos + 8
              WHEN SUBSTR(i.p, s.pos, 1) = 'N' AND SUBSTR(i.p, s.pos, 3) = 'NaN' THEN s.pos + 3
              ELSE s.pos + 1
            END
        END,
        CASE
          WHEN s.in_str = 1 THEN
            CASE
              WHEN INSTR(SUBSTR(i.p, s.pos), '"') = 0 AND INSTR(SUBSTR(i.p, s.pos), '\\') = 0 THEN 1
              WHEN INSTR(SUBSTR(i.p, s.pos), '\\') > 0 AND (INSTR(SUBSTR(i.p, s.pos), '"') = 0 OR INSTR(SUBSTR(i.p, s.pos), '\\') < INSTR(SUBSTR(i.p, s.pos), '"')) THEN 1
              ELSE 0
            END
          ELSE
            CASE WHEN SUBSTR(i.p, s.pos, 1) = '"' THEN 1 ELSE 0 END
        END,
        CASE
          WHEN s.in_str = 1 THEN s.depth
          WHEN SUBSTR(i.p, s.pos, 1) IN ('{{', '[') THEN s.depth + 1
          WHEN SUBSTR(i.p, s.pos, 1) IN ('}}', ']') THEN CASE WHEN s.depth > 0 THEN s.depth - 1 ELSE 0 END
          ELSE s.depth
        END,
        CASE
          WHEN s.in_str = 1 THEN s.max_depth
          WHEN SUBSTR(i.p, s.pos, 1) IN ('{{', '[') AND s.depth + 1 > s.max_depth THEN s.depth + 1
          ELSE s.max_depth
        END,
        CASE
          WHEN s.in_str = 1 THEN 0
          WHEN SUBSTR(i.p, s.pos, 1) = '-' AND s.in_num = 0 AND SUBSTR(i.p, s.pos, 9) = '-Infinity' THEN 0
          WHEN SUBSTR(i.p, s.pos, 1) IN ('0','1','2','3','4','5','6','7','8','9','.','e','E','+','-') THEN 1
          ELSE 0
        END,
        CASE
          WHEN s.in_str = 1 THEN 0
          WHEN SUBSTR(i.p, s.pos, 1) = '-' AND s.in_num = 0 AND SUBSTR(i.p, s.pos, 9) = '-Infinity' THEN 0
          WHEN SUBSTR(i.p, s.pos, 1) IN ('.', 'e', 'E') THEN 1
          WHEN SUBSTR(i.p, s.pos, 1) IN ('0','1','2','3','4','5','6','7','8','9','+','-') THEN CASE WHEN s.in_num = 1 THEN s.num_flt ELSE 0 END
          ELSE 0
        END,
        CASE
          WHEN s.in_str = 1 THEN 0
          WHEN SUBSTR(i.p, s.pos, 1) = '-' AND s.in_num = 0 AND SUBSTR(i.p, s.pos, 9) = '-Infinity' THEN 0
          WHEN SUBSTR(i.p, s.pos, 1) IN ('0','1','2','3','4','5','6','7','8','9') THEN
            CASE
              WHEN s.in_num = 0 THEN 1
              WHEN s.num_flt = 0 THEN s.num_digits + 1
              ELSE s.num_digits
            END
          WHEN SUBSTR(i.p, s.pos, 1) = '-' AND s.in_num = 0 THEN 0
          WHEN SUBSTR(i.p, s.pos, 1) IN ('.','e','E','+','-') THEN s.num_digits
          ELSE 0
        END,
        CASE
          WHEN s.over_int = 1 THEN 1
          WHEN s.in_str = 0 AND s.in_num = 1 AND s.num_flt = 0 AND s.num_digits > 4300
            AND SUBSTR(i.p, s.pos, 1) NOT IN ('0','1','2','3','4','5','6','7','8','9','.','e','E','+','-') THEN 1
          WHEN s.in_str = 0 AND s.pos = b.n
            AND SUBSTR(i.p, s.pos, 1) IN ('0','1','2','3','4','5','6','7','8','9')
            AND (CASE WHEN s.in_num = 1 THEN s.num_flt ELSE 0 END) = 0
            AND (CASE WHEN s.in_num = 0 THEN 1 ELSE s.num_digits + 1 END) > 4300 THEN 1
          ELSE 0
        END,
        CASE
          WHEN s.in_str = 1 THEN
            CASE
              WHEN INSTR(SUBSTR(i.p, s.pos), '"') = 0 AND INSTR(SUBSTR(i.p, s.pos), '\\') = 0 THEN s.out_buf || SUBSTR(i.p, s.pos)
              WHEN INSTR(SUBSTR(i.p, s.pos), '\\') > 0 AND (INSTR(SUBSTR(i.p, s.pos), '"') = 0 OR INSTR(SUBSTR(i.p, s.pos), '\\') < INSTR(SUBSTR(i.p, s.pos), '"')) THEN
                s.out_buf || SUBSTR(i.p, s.pos, INSTR(SUBSTR(i.p, s.pos), '\\') - 1) ||
                CASE
                  WHEN SUBSTR(i.p, s.pos + INSTR(SUBSTR(i.p, s.pos), '\\') - 1, 6) = '\\u0000'
                    AND (s.pos + INSTR(SUBSTR(i.p, s.pos), '\\') + 4 <= b.n) THEN '\\u0001'
                  ELSE SUBSTR(i.p, s.pos + INSTR(SUBSTR(i.p, s.pos), '\\') - 1, 2)
                END
              ELSE s.out_buf || SUBSTR(i.p, s.pos, INSTR(SUBSTR(i.p, s.pos), '"'))
            END
          ELSE
            CASE
              WHEN SUBSTR(i.p, s.pos, 1) = '-' AND s.in_num = 0 AND SUBSTR(i.p, s.pos, 9) = '-Infinity' THEN s.out_buf || 'true'
              WHEN SUBSTR(i.p, s.pos, 1) = 'I' AND SUBSTR(i.p, s.pos, 8) = 'Infinity' THEN s.out_buf || 'true'
              WHEN SUBSTR(i.p, s.pos, 1) = 'N' AND SUBSTR(i.p, s.pos, 3) = 'NaN' THEN s.out_buf || 'true'
              ELSE s.out_buf || SUBSTR(i.p, s.pos, 1)
            END
        END
      FROM {prefix}_scan s, {prefix}_base b, {prefix}_inp i
      WHERE s.pos <= b.n AND s.max_depth <= 64 AND s.over_int = 0
    ),
    {prefix}_final AS (
      SELECT max_depth, over_int, out_buf, pos, n
      FROM {prefix}_scan CROSS JOIN {prefix}_base
      ORDER BY pos DESC LIMIT 1
    ),
    {prefix}_nul_safe(val) AS (
      SELECT CASE
        WHEN (SELECT ok FROM {prefix}_base) = 0 THEN 0
        WHEN COALESCE((SELECT max_depth FROM {prefix}_final), 999) > 64 THEN 0
        WHEN COALESCE((SELECT over_int FROM {prefix}_final), 1) = 1 THEN 0
        WHEN COALESCE((SELECT pos FROM {prefix}_final), 0) <= (SELECT n FROM {prefix}_base) THEN 0
        WHEN json_valid((SELECT p FROM {prefix}_inp)) = 0 THEN 0
        WHEN json_type((SELECT p FROM {prefix}_inp)) != 'object' THEN 0
        WHEN INSTR((SELECT p FROM {prefix}_inp), '\\u0000') > 0 THEN 0
        ELSE 1
      END
    ),
    {prefix}_norm(doc, ok) AS (
      SELECT
        out_buf,
        CASE
          WHEN (SELECT ok FROM {prefix}_base) = 0 THEN 0
          WHEN COALESCE(max_depth, 999) > 64 THEN 0
          WHEN COALESCE(over_int, 1) = 1 THEN 0
          WHEN COALESCE(pos, 0) <= n THEN 0
          WHEN json_valid(out_buf) = 0 THEN 0
          WHEN json_type(out_buf) != 'object' THEN 0
          ELSE 1
        END
      FROM {prefix}_final
    ),
    {prefix}_last_h(rid, jtype, jval) AS (
      SELECT jt.rowid, jt.type, jt.value
      FROM {prefix}_norm nd, json_each(CASE WHEN nd.ok = 1 THEN nd.doc ELSE '{{}}' END) AS jt
      WHERE nd.ok = 1 AND jt.key = 'handoff_authorization'
      ORDER BY jt.rowid DESC LIMIT 1
    ),
    {prefix}_top_tok(tok) AS (
      WITH RECURSIVE ts(pos, in_str, depth, member_idx, after_colon, tok_res) AS (
        SELECT 1, 0, 0, -1, 0, NULL
        FROM {prefix}_norm nd, {prefix}_last_h lm
        WHERE nd.ok = 1 AND lm.jtype = 'real'
        UNION ALL
        SELECT
          CASE
            WHEN ts.in_str = 1 THEN
              CASE
                WHEN INSTR(SUBSTR(nd.doc, ts.pos), '\\') > 0 AND (INSTR(SUBSTR(nd.doc, ts.pos), '"') = 0 OR INSTR(SUBSTR(nd.doc, ts.pos), '\\') < INSTR(SUBSTR(nd.doc, ts.pos), '"'))
                  THEN ts.pos + INSTR(SUBSTR(nd.doc, ts.pos), '\\') + 1
                WHEN INSTR(SUBSTR(nd.doc, ts.pos), '"') > 0 THEN ts.pos + INSTR(SUBSTR(nd.doc, ts.pos), '"')
                ELSE LENGTH(nd.doc) + 1
              END
            WHEN ts.after_colon = 1 AND SUBSTR(nd.doc, ts.pos, 1) IN (' ', char(9), char(10), char(13)) THEN ts.pos + 1
            WHEN ts.after_colon = 1 THEN LENGTH(nd.doc) + 1
            ELSE ts.pos + 1
          END,
          CASE
            WHEN ts.in_str = 1 THEN
              CASE
                WHEN INSTR(SUBSTR(nd.doc, ts.pos), '\\') > 0 AND (INSTR(SUBSTR(nd.doc, ts.pos), '"') = 0 OR INSTR(SUBSTR(nd.doc, ts.pos), '\\') < INSTR(SUBSTR(nd.doc, ts.pos), '"')) THEN 1
                ELSE 0
              END
            ELSE CASE WHEN SUBSTR(nd.doc, ts.pos, 1) = '"' THEN 1 ELSE 0 END
          END,
          CASE
            WHEN ts.in_str = 1 THEN ts.depth
            WHEN SUBSTR(nd.doc, ts.pos, 1) IN ('{{', '[') THEN ts.depth + 1
            WHEN SUBSTR(nd.doc, ts.pos, 1) IN ('}}', ']') THEN ts.depth - 1
            ELSE ts.depth
          END,
          CASE
            WHEN ts.in_str = 0 AND ts.depth = 0 AND SUBSTR(nd.doc, ts.pos, 1) = '{{' THEN 0
            WHEN ts.in_str = 0 AND ts.depth = 1 AND SUBSTR(nd.doc, ts.pos, 1) = ',' THEN ts.member_idx + 1
            ELSE ts.member_idx
          END,
          CASE
            WHEN ts.in_str = 0 AND ts.depth = 1 AND SUBSTR(nd.doc, ts.pos, 1) = ':' AND ts.member_idx = (SELECT rid FROM {prefix}_last_h) THEN 1
            WHEN ts.after_colon = 1 AND SUBSTR(nd.doc, ts.pos, 1) IN (' ', char(9), char(10), char(13)) THEN 1
            ELSE 0
          END,
          CASE
            WHEN ts.in_str = 0 AND ts.after_colon = 1 AND SUBSTR(nd.doc, ts.pos, 1) NOT IN (' ', char(9), char(10), char(13)) THEN
              (
                WITH RECURSIVE tn(k) AS (
                  SELECT ts.pos
                  UNION ALL
                  SELECT k + 1 FROM tn
                  WHERE k <= LENGTH(nd.doc) AND SUBSTR(nd.doc, k, 1) IN ('-', '+', '.', 'e', 'E', '0', '1', '2', '3', '4', '5', '6', '7', '8', '9')
                )
                SELECT SUBSTR(nd.doc, ts.pos, MAX(k) - ts.pos) FROM tn
              )
            ELSE ts.tok_res
          END
        FROM ts, {prefix}_norm nd
        WHERE ts.pos <= LENGTH(nd.doc) AND ts.tok_res IS NULL
      )
      SELECT tok_res FROM ts WHERE tok_res IS NOT NULL LIMIT 1
    ),
    {prefix}_real_truthy(val) AS (
      SELECT CASE
        WHEN tok IS NULL OR tok = '' THEN 0
        ELSE (
          WITH parts AS (
            SELECT LOWER(CASE WHEN SUBSTR(tok, 1, 1) = '-' THEN SUBSTR(tok, 2) ELSE tok END) AS u
          ),
          split_e AS (
            SELECT
              u,
              CASE WHEN INSTR(u, 'e') > 0 THEN SUBSTR(u, 1, INSTR(u, 'e') - 1) ELSE u END AS mant,
              CASE WHEN INSTR(u, 'e') > 0 THEN SUBSTR(u, INSTR(u, 'e') + 1) ELSE '0' END AS exp_s
            FROM parts
          ),
          split_d AS (
            SELECT
              CASE WHEN INSTR(mant, '.') > 0 THEN SUBSTR(mant, 1, INSTR(mant, '.') - 1) ELSE mant END AS ip,
              CASE WHEN INSTR(mant, '.') > 0 THEN SUBSTR(mant, INSTR(mant, '.') + 1) ELSE '' END AS fp,
              exp_s
            FROM split_e
          ),
          norm AS (
            SELECT
              ip,
              ip || fp AS digits,
              LTRIM(ip || fp, '0') AS stripped,
              CASE WHEN SUBSTR(exp_s, 1, 1) = '-' THEN 1 ELSE 0 END AS exp_neg,
              LTRIM(LTRIM(LTRIM(exp_s, '+'), '-'), '0') AS exp_digits
            FROM split_d
          ),
          en AS (
            SELECT
              stripped,
              CASE
                WHEN stripped = '' THEN -999999
                WHEN exp_neg = 0 AND LENGTH(exp_digits) > 12 THEN 999999
                WHEN exp_neg = 1 AND LENGTH(exp_digits) > 12 THEN -999999
                ELSE LENGTH(ip) + (CASE WHEN exp_neg = 1 THEN -1 ELSE 1 END) * CAST(COALESCE(NULLIF(exp_digits, ''), '0') AS INTEGER) - (LENGTH(digits) - LENGTH(stripped))
              END AS e_norm
            FROM norm
          )
          SELECT CASE
            WHEN stripped = '' THEN 0
            WHEN e_norm > -323 THEN 1
            WHEN e_norm < -323 THEN 0
            WHEN RTRIM(stripped, '0') > '{HALF_MIN_752}' THEN 1
            ELSE 0
          END FROM en
        )
      END
      FROM {prefix}_top_tok
    ),
    {prefix}_handoff(val) AS (
      SELECT CASE
        WHEN (SELECT COUNT(*) FROM {prefix}_last_h) = 0 THEN 0
        WHEN (SELECT jtype FROM {prefix}_last_h) IN ('null', 'false') THEN 0
        WHEN (SELECT jtype FROM {prefix}_last_h) = 'true' THEN 1
        WHEN (SELECT jtype FROM {prefix}_last_h) = 'integer' THEN CASE WHEN (SELECT jval FROM {prefix}_last_h) != 0 THEN 1 ELSE 0 END
        WHEN (SELECT jtype FROM {prefix}_last_h) = 'text' THEN CASE WHEN LENGTH(CAST((SELECT jval FROM {prefix}_last_h) AS BLOB)) > 0 THEN 1 ELSE 0 END
        WHEN (SELECT jtype FROM {prefix}_last_h) = 'array' THEN CASE WHEN json_array_length((SELECT jval FROM {prefix}_last_h)) > 0 THEN 1 ELSE 0 END
        WHEN (SELECT jtype FROM {prefix}_last_h) = 'object' THEN CASE WHEN EXISTS(SELECT 1 FROM json_each((SELECT jval FROM {prefix}_last_h))) THEN 1 ELSE 0 END
        WHEN (SELECT jtype FROM {prefix}_last_h) = 'real' THEN COALESCE((SELECT val FROM {prefix}_real_truthy), 0)
        ELSE 0
      END
    ),
    {prefix}_safe_doc(doc, is_safe) AS (
      SELECT
        CASE WHEN ns.val = 1 THEN i.p ELSE '{{}}' END,
        ns.val
      FROM {prefix}_nul_safe ns, {prefix}_inp i
    ),
    {prefix}_m_tsid(jtype, jval) AS (
      SELECT jt.type, jt.value FROM {prefix}_safe_doc sd, json_each(sd.doc) jt
      WHERE sd.is_safe = 1 AND jt.key = 'target_session_id' ORDER BY jt.rowid DESC LIMIT 1
    ),
    {prefix}_m_sid(jtype, jval) AS (
      SELECT jt.type, jt.value FROM {prefix}_safe_doc sd, json_each(sd.doc) jt
      WHERE sd.is_safe = 1 AND jt.key = 'session_id' ORDER BY jt.rowid DESC LIMIT 1
    ),
    {prefix}_m_src(jtype, jval) AS (
      SELECT jt.type, jt.value FROM {prefix}_safe_doc sd, json_each(sd.doc) jt
      WHERE sd.is_safe = 1 AND jt.key = 'source_session_id' ORDER BY jt.rowid DESC LIMIT 1
    ),
    {prefix}_m_root(jtype, jval) AS (
      SELECT jt.type, jt.value FROM {prefix}_safe_doc sd, json_each(sd.doc) jt
      WHERE sd.is_safe = 1 AND jt.key = 'workspace_root' ORDER BY jt.rowid DESC LIMIT 1
    ),
    {prefix}_m_ctrl(jtype, jval) AS (
      SELECT jt.type, jt.value FROM {prefix}_safe_doc sd, json_each(sd.doc) jt
      WHERE sd.is_safe = 1 AND jt.key = 'controls' ORDER BY jt.rowid DESC LIMIT 1
    ),
    {prefix}_m_extra(jtype, jval) AS (
      SELECT jt.type, jt.value FROM {prefix}_m_ctrl mc, json_each(CASE WHEN mc.jtype = 'object' THEN mc.jval ELSE '{{}}' END) jt
      WHERE mc.jtype = 'object' AND jt.key = 'extra_workspace_dirs' ORDER BY jt.rowid DESC LIMIT 1
    ),
    {prefix}_m_wexec(jtype, jval) AS (
      SELECT jt.type, jt.value FROM {prefix}_safe_doc sd, json_each(sd.doc) jt
      WHERE sd.is_safe = 1 AND jt.key = 'work_execution' ORDER BY jt.rowid DESC LIMIT 1
    ),
    {prefix}_m_run(jtype, jval) AS (
      SELECT jt.type, jt.value FROM {prefix}_m_wexec mw, json_each(CASE WHEN mw.jtype = 'object' THEN mw.jval ELSE '{{}}' END) jt
      WHERE mw.jtype = 'object' AND jt.key = 'run_id' ORDER BY jt.rowid DESC LIMIT 1
    ),
    {prefix}_m_hauth(jtype, jval) AS (
      SELECT jt.type, jt.value FROM {prefix}_safe_doc sd, json_each(sd.doc) jt
      WHERE sd.is_safe = 1 AND jt.key = 'handoff_authorization' ORDER BY jt.rowid DESC LIMIT 1
    )"""


def _sq_member_to_json_text(cte_name: str, real_tok_cte: str | None = None) -> str:
    """Serializes a json_each `(jtype, jval)` CTE row to canonical raw JSON text (or `'null'` if absent/null)."""
    real_branch = (
        f"WHEN 'real' THEN COALESCE((SELECT tok FROM {real_tok_cte}), CAST(jval AS TEXT))"
        if real_tok_cte
        else "WHEN 'real' THEN CAST(jval AS TEXT)"
    )
    return f"""COALESCE((
      SELECT CASE jtype
        WHEN 'null' THEN 'null'
        WHEN 'false' THEN 'false'
        WHEN 'true' THEN 'true'
        WHEN 'integer' THEN CAST(jval AS TEXT)
        {real_branch}
        WHEN 'text' THEN json_quote(jval)
        WHEN 'array' THEN jval
        WHEN 'object' THEN jval
        ELSE 'null'
      END FROM {cte_name}
    ), 'null')"""


def _sq_member_is_truthy(cte_name: str) -> str:
    return f"""COALESCE((
      SELECT CASE jtype
        WHEN 'null' THEN 0
        WHEN 'false' THEN 0
        WHEN 'true' THEN 1
        WHEN 'integer' THEN CASE WHEN jval != 0 THEN 1 ELSE 0 END
        WHEN 'real' THEN CASE WHEN jval != 0.0 THEN 1 ELSE 0 END
        WHEN 'text' THEN CASE WHEN LENGTH(CAST(jval AS BLOB)) > 0 THEN 1 ELSE 0 END
        WHEN 'array' THEN CASE WHEN json_array_length(jval) > 0 THEN 1 ELSE 0 END
        WHEN 'object' THEN CASE WHEN EXISTS(SELECT 1 FROM json_each(jval)) THEN 1 ELSE 0 END
        ELSE 0
      END FROM {cte_name}
    ), 0)"""


def _sqlite_job_scope_cte(prefix: str, row_ref: str) -> str:
    """Computes `{prefix}_job_out(sp, eid, sid_col, rec_col, wid_col, aux_col, skind, sjson, ident_blob)` for a job row (`OLD` or `NEW` or joined `j`)."""
    p_expr = f"{row_ref}.payload_json"
    tsid_json = _sq_member_to_json_text(f"{prefix}_m_tsid")
    sid_json = _sq_member_to_json_text(f"{prefix}_m_sid")
    src_json = _sq_member_to_json_text(f"{prefix}_m_src")
    root_json = _sq_member_to_json_text(f"{prefix}_m_root")
    extra_json = _sq_member_to_json_text(f"{prefix}_m_extra")
    run_json = _sq_member_to_json_text(f"{prefix}_m_run")
    hauth_json = _sq_member_to_json_text(f"{prefix}_m_hauth", real_tok_cte=f"{prefix}_top_tok")
    tsid_truthy = _sq_member_is_truthy(f"{prefix}_m_tsid")

    return f"""
    {_sqlite_payload_eval_cte(prefix, p_expr)},
    {prefix}_derived AS (
      SELECT
        (SELECT val FROM {prefix}_nul_safe) AS p_safe,
        (SELECT val FROM {prefix}_handoff) AS p_handoff,
        CASE
          WHEN SUBSTR({row_ref}.kind, 1, 5) = 'file_' THEN 'file.read'
          WHEN SUBSTR({row_ref}.kind, 1, 9) = 'provider_' THEN 'worker.manage'
          ELSE 'session.read'
        END AS base_action,
        CASE
          WHEN {row_ref}.target_session_id IS NOT NULL AND {row_ref}.target_session_id <> '' THEN {row_ref}.target_session_id
          WHEN (SELECT val FROM {prefix}_nul_safe) THEN (
            CASE
              WHEN ({tsid_truthy}) = 1 THEN (
                SELECT CASE WHEN jtype = 'text' AND TRIM(jval, {SQLITE_PY_WS_EXPR}) <> '' THEN TRIM(jval, {SQLITE_PY_WS_EXPR}) ELSE NULL END
                FROM {prefix}_m_tsid
              )
              ELSE (
                SELECT CASE WHEN jtype = 'text' AND TRIM(jval, {SQLITE_PY_WS_EXPR}) <> '' THEN TRIM(jval, {SQLITE_PY_WS_EXPR}) ELSE NULL END
                FROM {prefix}_m_sid
              )
            END
          )
          ELSE NULL
        END AS eff_sid,
        CASE
          WHEN {row_ref}.workspace_root IS NOT NULL AND {row_ref}.workspace_root <> '' THEN {row_ref}.workspace_root
          WHEN (SELECT val FROM {prefix}_nul_safe) THEN (
            SELECT CASE WHEN jtype = 'text' AND TRIM(jval, {SQLITE_PY_WS_EXPR}) <> '' THEN TRIM(jval, {SQLITE_PY_WS_EXPR}) ELSE NULL END
            FROM {prefix}_m_root
          )
          ELSE NULL
        END AS eff_root,
        (
          {_sq_no_nul(f"{row_ref}.job_id")}
          AND {_sq_no_nul(f"{row_ref}.worker_id")}
          AND {_sq_no_nul(f"{row_ref}.kind")}
          AND {_sq_no_nul(f"{row_ref}.created_by")}
          AND {_sq_no_nul(f"{row_ref}.target_session_id")}
          AND {_sq_no_nul(f"{row_ref}.workspace_root")}
          AND ({row_ref}.payload_json IS NULL OR (SELECT val FROM {prefix}_nul_safe))
        ) AS exact_ok,
        CASE
          WHEN ({row_ref}.payload_json IS NULL OR (SELECT val FROM {prefix}_nul_safe))
            AND {_sq_no_nul(f"{row_ref}.job_id")}
            AND {_sq_no_nul(f"{row_ref}.worker_id")}
            AND {_sq_no_nul(f"{row_ref}.kind")}
            AND {_sq_no_nul(f"{row_ref}.created_by")}
            AND {_sq_no_nul(f"{row_ref}.target_session_id")}
            AND {_sq_no_nul(f"{row_ref}.workspace_root")}
          THEN json_object(
            'job_id', {row_ref}.job_id,
            'worker_id', {row_ref}.worker_id,
            'kind', {row_ref}.kind,
            'created_by', {row_ref}.created_by,
            'target_session_id', {row_ref}.target_session_id,
            'workspace_root', {row_ref}.workspace_root,
            'p_target_sid', json({tsid_json}),
            'p_sid', json({sid_json}),
            'p_source_sid_present', json(CASE WHEN EXISTS(SELECT 1 FROM {prefix}_m_src) THEN 'true' ELSE 'false' END),
            'p_source_sid', json({src_json}),
            'p_root', json({root_json}),
            'extra_dirs', json({extra_json}),
            'run_id', json({run_json}),
            'has_work_exec', json(CASE WHEN COALESCE((SELECT jtype FROM {prefix}_m_wexec), '') = 'object' THEN 'true' ELSE 'false' END),
            'handoff_auth_present', json(CASE WHEN EXISTS(SELECT 1 FROM {prefix}_m_hauth) THEN 'true' ELSE 'false' END),
            'handoff_auth', json({hauth_json})
          )
          ELSE NULL
        END AS desc_json,
        ({tsid_json}) AS id_tsid,
        ({sid_json}) AS id_sid,
        CASE WHEN EXISTS(SELECT 1 FROM {prefix}_m_src) THEN 1 ELSE 0 END AS id_src_pres,
        ({src_json}) AS id_src,
        ({root_json}) AS id_root,
        ({extra_json}) AS id_extra,
        ({run_json}) AS id_run,
        CASE WHEN COALESCE((SELECT jtype FROM {prefix}_m_wexec), '') = 'object' THEN 1 ELSE 0 END AS id_has_wexec,
        CASE WHEN EXISTS(SELECT 1 FROM {prefix}_m_hauth) THEN 1 ELSE 0 END AS id_hauth_pres,
        ({hauth_json}) AS id_hauth
    ),
    {prefix}_job_out AS (
      SELECT
        {row_ref}.space_id AS sp,
        {row_ref}.job_id AS eid,
        d.*,
        CASE
          WHEN {row_ref}.worker_id IS NULL OR {row_ref}.worker_id = '' THEN NULL
          WHEN {row_ref}.worker_id = 'open-connector' THEN
            CASE WHEN {row_ref}.target_session_id IS NULL OR {row_ref}.target_session_id = '' THEN NULL ELSE {row_ref}.target_session_id END
          WHEN {row_ref}.kind = 'assistant_inference' THEN NULL
          WHEN {row_ref}.kind = 'session_fork' AND d.p_handoff = 1 AND ({row_ref}.created_by IS NULL OR {row_ref}.created_by = '') THEN NULL
          WHEN d.exact_ok AND d.desc_json IS NOT NULL AND LENGTH(CAST(json_array('job', json(d.desc_json)) AS BLOB)) <= 4096 THEN NULL
          WHEN {row_ref}.kind = 'session_fork' AND d.p_handoff = 1 THEN NULL
          WHEN d.eff_sid IS NOT NULL THEN d.eff_sid
          ELSE NULL
        END AS sid_col,
        NULL AS rec_col,
        CASE
          WHEN {row_ref}.worker_id IS NULL OR {row_ref}.worker_id = '' THEN NULL
          WHEN {row_ref}.worker_id = 'open-connector' THEN NULL
          WHEN {row_ref}.kind = 'assistant_inference' THEN
            CASE WHEN {row_ref}.created_by IS NULL OR {row_ref}.created_by = '' THEN NULL ELSE {row_ref}.worker_id END
          WHEN {row_ref}.kind = 'session_fork' AND d.p_handoff = 1 AND ({row_ref}.created_by IS NULL OR {row_ref}.created_by = '') THEN NULL
          WHEN d.exact_ok AND d.desc_json IS NOT NULL AND LENGTH(CAST(json_array('job', json(d.desc_json)) AS BLOB)) <= 4096 THEN NULL
          ELSE {row_ref}.worker_id
        END AS wid_col,
        CASE
          WHEN {row_ref}.worker_id IS NULL OR {row_ref}.worker_id = '' THEN NULL
          WHEN {row_ref}.worker_id = 'open-connector' THEN NULL
          WHEN {row_ref}.kind = 'assistant_inference' THEN
            CASE WHEN {row_ref}.created_by IS NULL OR {row_ref}.created_by = '' THEN NULL ELSE {row_ref}.created_by END
          WHEN {row_ref}.kind = 'session_fork' AND d.p_handoff = 1 AND ({row_ref}.created_by IS NULL OR {row_ref}.created_by = '') THEN NULL
          WHEN d.exact_ok AND d.desc_json IS NOT NULL AND LENGTH(CAST(json_array('job', json(d.desc_json)) AS BLOB)) <= 4096 THEN NULL
          WHEN {row_ref}.kind = 'session_fork' AND d.p_handoff = 1 THEN {row_ref}.created_by
          ELSE d.base_action
        END AS aux_col,
        CASE
          WHEN {row_ref}.worker_id IS NULL OR {row_ref}.worker_id = '' THEN 'notif_none'
          WHEN {row_ref}.worker_id = 'open-connector' THEN
            CASE WHEN {row_ref}.target_session_id IS NULL OR {row_ref}.target_session_id = '' THEN 'notif_none' ELSE 'session' END
          WHEN {row_ref}.kind = 'assistant_inference' THEN
            CASE WHEN {row_ref}.created_by IS NULL OR {row_ref}.created_by = '' THEN 'notif_none' ELSE 'job_inference' END
          WHEN {row_ref}.kind = 'session_fork' AND d.p_handoff = 1 AND ({row_ref}.created_by IS NULL OR {row_ref}.created_by = '') THEN 'notif_none'
          WHEN d.exact_ok AND d.desc_json IS NOT NULL AND LENGTH(CAST(json_array('job', json(d.desc_json)) AS BLOB)) <= 4096 THEN 'job'
          WHEN {row_ref}.kind = 'session_fork' AND d.p_handoff = 1 THEN 'job_approx_creator'
          WHEN d.eff_sid IS NOT NULL THEN 'job_approx_session'
          WHEN d.eff_root IS NOT NULL AND {_sq_no_nul("d.eff_root")} AND LENGTH(CAST(json_array(d.eff_root) AS BLOB)) <= 3980 THEN 'job_approx_root'
          ELSE 'job_approx_worker'
        END AS skind,
        CASE
          WHEN {row_ref}.worker_id IS NULL OR {row_ref}.worker_id = '' THEN '["notif_none"]'
          WHEN {row_ref}.worker_id = 'open-connector' THEN
            CASE WHEN {row_ref}.target_session_id IS NULL OR {row_ref}.target_session_id = '' THEN '["notif_none"]' ELSE '["session_col"]' END
          WHEN {row_ref}.kind = 'assistant_inference' THEN
            CASE WHEN {row_ref}.created_by IS NULL OR {row_ref}.created_by = '' THEN '["notif_none"]' ELSE '["job_inference_cols"]' END
          WHEN {row_ref}.kind = 'session_fork' AND d.p_handoff = 1 AND ({row_ref}.created_by IS NULL OR {row_ref}.created_by = '') THEN '["notif_none"]'
          WHEN d.exact_ok AND d.desc_json IS NOT NULL AND LENGTH(CAST(json_array('job', json(d.desc_json)) AS BLOB)) <= 4096 THEN json_array('job', json(d.desc_json))
          WHEN {row_ref}.kind = 'session_fork' AND d.p_handoff = 1 THEN '["job_approx_creator_cols"]'
          WHEN d.eff_sid IS NOT NULL THEN '["job_approx_session_cols"]'
          WHEN d.eff_root IS NOT NULL AND {_sq_no_nul("d.eff_root")} AND LENGTH(CAST(json_array(d.eff_root) AS BLOB)) <= 3980 THEN json_array(d.eff_root)
          ELSE '["job_approx_worker_cols"]'
        END AS sjson
      FROM {prefix}_derived d
    )"""


def _sqlite_notif_scope_cte(prefix: str, row_ref: str) -> str:
    """Computes `{prefix}_notif_out(sp, eid, sid_col, rec_col, wid_col, aux_col, skind, sjson, ...)` for `notification_records`."""
    return f"""
    {prefix}_jrow AS (
      SELECT
        j.job_id,
        j.worker_id,
        j.kind,
        j.created_by,
        j.target_session_id,
        j.workspace_root,
        j.payload_json,
        1 AS found
      FROM jobs j
      WHERE {row_ref}.session_id IS NOT NULL
        AND {row_ref}.source_type = 'job'
        AND NULLIF({row_ref}.source_id, '') IS NOT NULL
        AND j.space_id = {row_ref}.space_id
        AND j.job_id = {row_ref}.source_id
      LIMIT 1
    ),
    {prefix}_jpad AS (
      SELECT
        (SELECT job_id FROM {prefix}_jrow) AS job_id,
        (SELECT worker_id FROM {prefix}_jrow) AS worker_id,
        (SELECT kind FROM {prefix}_jrow) AS kind,
        (SELECT created_by FROM {prefix}_jrow) AS created_by,
        (SELECT target_session_id FROM {prefix}_jrow) AS target_session_id,
        (SELECT workspace_root FROM {prefix}_jrow) AS workspace_root,
        (SELECT payload_json FROM {prefix}_jrow) AS payload_json,
        COALESCE((SELECT found FROM {prefix}_jrow), 0) AS found
    ),
    {_sqlite_payload_eval_cte(f"{prefix}j", f"(SELECT payload_json FROM {prefix}_jpad)")},
    {prefix}_jderived AS (
      SELECT
        jp.*,
        (SELECT val FROM {prefix}j_nul_safe) AS p_safe,
        (SELECT val FROM {prefix}j_handoff) AS p_handoff,
        CASE
          WHEN SUBSTR(jp.kind, 1, 5) = 'file_' THEN 'file.read'
          WHEN SUBSTR(jp.kind, 1, 9) = 'provider_' THEN 'worker.manage'
          ELSE 'session.read'
        END AS base_action,
        CASE
          WHEN jp.target_session_id IS NOT NULL AND jp.target_session_id <> '' THEN jp.target_session_id
          WHEN (SELECT val FROM {prefix}j_nul_safe) THEN (
            CASE
              WHEN ({_sq_member_is_truthy(f"{prefix}j_m_tsid")}) = 1 THEN (
                SELECT CASE WHEN jtype = 'text' AND TRIM(jval, {SQLITE_PY_WS_EXPR}) <> '' THEN TRIM(jval, {SQLITE_PY_WS_EXPR}) ELSE NULL END
                FROM {prefix}j_m_tsid
              )
              ELSE (
                SELECT CASE WHEN jtype = 'text' AND TRIM(jval, {SQLITE_PY_WS_EXPR}) <> '' THEN TRIM(jval, {SQLITE_PY_WS_EXPR}) ELSE NULL END
                FROM {prefix}j_m_sid
              )
            END
          )
          ELSE NULL
        END AS eff_sid,
        CASE
          WHEN jp.workspace_root IS NOT NULL AND jp.workspace_root <> '' THEN jp.workspace_root
          WHEN (SELECT val FROM {prefix}j_nul_safe) THEN (
            SELECT CASE WHEN jtype = 'text' AND TRIM(jval, {SQLITE_PY_WS_EXPR}) <> '' THEN TRIM(jval, {SQLITE_PY_WS_EXPR}) ELSE NULL END
            FROM {prefix}j_m_root
          )
          ELSE NULL
        END AS eff_root,
        CASE
          WHEN jp.found = 1
            AND (jp.payload_json IS NULL OR (SELECT val FROM {prefix}j_nul_safe))
            AND {_sq_no_nul("jp.job_id")}
            AND {_sq_no_nul("jp.worker_id")}
            AND {_sq_no_nul("jp.kind")}
            AND {_sq_no_nul("jp.created_by")}
            AND {_sq_no_nul("jp.target_session_id")}
            AND {_sq_no_nul("jp.workspace_root")}
          THEN json_object(
            'job_id', jp.job_id,
            'worker_id', jp.worker_id,
            'kind', jp.kind,
            'created_by', jp.created_by,
            'target_session_id', jp.target_session_id,
            'workspace_root', jp.workspace_root,
            'p_target_sid', json({_sq_member_to_json_text(f"{prefix}j_m_tsid")}),
            'p_sid', json({_sq_member_to_json_text(f"{prefix}j_m_sid")}),
            'p_source_sid_present', json(CASE WHEN EXISTS(SELECT 1 FROM {prefix}j_m_src) THEN 'true' ELSE 'false' END),
            'p_source_sid', json({_sq_member_to_json_text(f"{prefix}j_m_src")}),
            'p_root', json({_sq_member_to_json_text(f"{prefix}j_m_root")}),
            'extra_dirs', json({_sq_member_to_json_text(f"{prefix}j_m_extra")}),
            'run_id', json({_sq_member_to_json_text(f"{prefix}j_m_run")}),
            'has_work_exec', json(CASE WHEN COALESCE((SELECT jtype FROM {prefix}j_m_wexec), '') = 'object' THEN 'true' ELSE 'false' END),
            'handoff_auth_present', json(CASE WHEN EXISTS(SELECT 1 FROM {prefix}j_m_hauth) THEN 'true' ELSE 'false' END),
            'handoff_auth', json({_sq_member_to_json_text(f"{prefix}j_m_hauth", real_tok_cte=f"{prefix}j_top_tok")})
          )
          ELSE NULL
        END AS desc_json,
        ({_sq_member_to_json_text(f"{prefix}j_m_tsid")}) AS id_tsid,
        ({_sq_member_to_json_text(f"{prefix}j_m_sid")}) AS id_sid,
        CASE WHEN EXISTS(SELECT 1 FROM {prefix}j_m_src) THEN 1 ELSE 0 END AS id_src_pres,
        ({_sq_member_to_json_text(f"{prefix}j_m_src")}) AS id_src,
        ({_sq_member_to_json_text(f"{prefix}j_m_root")}) AS id_root,
        ({_sq_member_to_json_text(f"{prefix}j_m_extra")}) AS id_extra,
        ({_sq_member_to_json_text(f"{prefix}j_m_run")}) AS id_run,
        CASE WHEN COALESCE((SELECT jtype FROM {prefix}j_m_wexec), '') = 'object' THEN 1 ELSE 0 END AS id_has_wexec,
        CASE WHEN EXISTS(SELECT 1 FROM {prefix}j_m_hauth) THEN 1 ELSE 0 END AS id_hauth_pres,
        ({_sq_member_to_json_text(f"{prefix}j_m_hauth", real_tok_cte=f"{prefix}j_top_tok")}) AS id_hauth
      FROM {prefix}_jpad jp
    ),
    {prefix}_perm AS (
      SELECT p.session_id AS perm_sid
      FROM agent_permissions p
      WHERE {row_ref}.session_id IS NOT NULL
        AND {row_ref}.source_type = 'permission'
        AND NULLIF({row_ref}.source_id, '') IS NOT NULL
        AND p.space_id = {row_ref}.space_id
        AND p.permission_id = {row_ref}.source_id
      LIMIT 1
    ),
    {prefix}_org AS (
      SELECT CASE
        WHEN {row_ref}.session_id IS NULL AND {row_ref}.source_type = 'organization_objective' AND NULLIF({row_ref}.source_id, '') IS NOT NULL THEN
          (SELECT o.project_ids_json FROM organization_objectives o WHERE o.space_id = {row_ref}.space_id AND o.id = {row_ref}.source_id LIMIT 1)
        WHEN {row_ref}.session_id IS NULL AND {row_ref}.source_type = 'organization_responsibility' AND NULLIF({row_ref}.source_id, '') IS NOT NULL THEN
          (SELECT r.project_ids_json FROM organization_responsibilities r WHERE r.space_id = {row_ref}.space_id AND r.id = {row_ref}.source_id LIMIT 1)
        ELSE NULL
      END AS org_pids
    ),
    {prefix}_org_valid AS (
      SELECT
        org_pids,
        CASE
          WHEN org_pids IS NULL THEN 0
          WHEN CAST(SUBSTR(org_pids, 1) AS BLOB) != CAST(org_pids AS BLOB) THEN 0
          WHEN json_valid(org_pids) = 0 THEN 0
          WHEN json_type(org_pids) != 'array' THEN 0
          WHEN json_array_length(org_pids) = 0 THEN 0
          ELSE 1
        END AS ok
      FROM {prefix}_org
    ),
    {prefix}_notif_out AS (
      SELECT
        {row_ref}.space_id AS sp,
        {row_ref}.notification_id AS eid,
        jd.found AS j_found,
        jd.worker_id AS j_wid,
        jd.kind AS j_kind,
        jd.created_by AS j_creator,
        jd.target_session_id AS j_tsid,
        jd.workspace_root AS j_root,
        jd.p_safe AS j_psafe,
        CASE WHEN jd.p_safe THEN NULL ELSE jd.payload_json END AS j_raw_p,
        jd.id_tsid, jd.id_sid, jd.id_src_pres, jd.id_src, jd.id_root, jd.id_extra, jd.id_run, jd.id_has_wexec, jd.id_hauth_pres, jd.id_hauth,
        (SELECT perm_sid FROM {prefix}_perm) AS perm_sid,
        (SELECT org_pids FROM {prefix}_org_valid) AS org_pids,
        (SELECT ok FROM {prefix}_org_valid) AS org_ok,
        -- Resolved columns
        CASE
          WHEN {row_ref}.recipient_user_id IS NULL OR {row_ref}.recipient_user_id = '' THEN NULL
          WHEN {row_ref}.session_id IS NOT NULL THEN
            CASE
              WHEN {row_ref}.source_type = 'permission' THEN
                CASE WHEN (SELECT perm_sid FROM {prefix}_perm) IS NOT NULL THEN {row_ref}.session_id ELSE NULL END
              WHEN {row_ref}.source_type = 'job' THEN
                CASE
                  WHEN NULLIF({row_ref}.source_id, '') IS NULL OR jd.found = 0 THEN {row_ref}.session_id
                  WHEN jd.worker_id IS NULL OR jd.worker_id = '' THEN NULL
                  WHEN jd.worker_id = 'open-connector' THEN
                    CASE WHEN jd.target_session_id IS NULL OR jd.target_session_id = '' THEN NULL ELSE {row_ref}.session_id END
                  WHEN jd.kind = 'assistant_inference' AND (jd.created_by IS NULL OR jd.created_by = '') THEN NULL
                  WHEN jd.kind = 'session_fork' AND jd.p_handoff = 1 AND (jd.created_by IS NULL OR jd.created_by = '') THEN NULL
                  ELSE {row_ref}.session_id
                END
              ELSE {row_ref}.session_id
            END
          ELSE NULL
        END AS sid_col,
        CASE
          WHEN {row_ref}.recipient_user_id IS NULL OR {row_ref}.recipient_user_id = '' THEN NULL
          WHEN {row_ref}.session_id IS NOT NULL THEN
            CASE
              WHEN {row_ref}.source_type = 'permission' THEN
                CASE WHEN (SELECT perm_sid FROM {prefix}_perm) IS NOT NULL THEN {row_ref}.recipient_user_id ELSE NULL END
              WHEN {row_ref}.source_type = 'job' THEN
                CASE
                  WHEN NULLIF({row_ref}.source_id, '') IS NULL OR jd.found = 0 THEN {row_ref}.recipient_user_id
                  WHEN jd.worker_id IS NULL OR jd.worker_id = '' THEN NULL
                  WHEN jd.worker_id = 'open-connector' THEN
                    CASE WHEN jd.target_session_id IS NULL OR jd.target_session_id = '' THEN NULL ELSE {row_ref}.recipient_user_id END
                  WHEN jd.kind = 'assistant_inference' AND (jd.created_by IS NULL OR jd.created_by = '') THEN NULL
                  WHEN jd.kind = 'session_fork' AND jd.p_handoff = 1 AND (jd.created_by IS NULL OR jd.created_by = '') THEN NULL
                  ELSE {row_ref}.recipient_user_id
                END
              ELSE {row_ref}.recipient_user_id
            END
          WHEN (SELECT ok FROM {prefix}_org_valid) = 1 THEN {row_ref}.recipient_user_id
          ELSE NULL
        END AS rec_col,
        CASE
          WHEN {row_ref}.recipient_user_id IS NULL OR {row_ref}.recipient_user_id = '' THEN NULL
          WHEN {row_ref}.session_id IS NOT NULL AND {row_ref}.source_type = 'job' AND NULLIF({row_ref}.source_id, '') IS NOT NULL AND jd.found = 1 THEN
            CASE
              WHEN jd.worker_id IS NULL OR jd.worker_id = '' OR jd.worker_id = 'open-connector' THEN NULL
              WHEN jd.kind = 'assistant_inference' THEN
                CASE WHEN jd.created_by IS NULL OR jd.created_by = '' THEN NULL ELSE jd.worker_id END
              WHEN jd.kind = 'session_fork' AND jd.p_handoff = 1 AND (jd.created_by IS NULL OR jd.created_by = '') THEN NULL
              WHEN jd.desc_json IS NOT NULL AND LENGTH(CAST(jd.desc_json AS BLOB)) <= 3930 THEN NULL
              ELSE jd.worker_id
            END
          ELSE NULL
        END AS wid_col,
        CASE
          WHEN {row_ref}.recipient_user_id IS NULL OR {row_ref}.recipient_user_id = '' THEN NULL
          WHEN {row_ref}.session_id IS NOT NULL THEN
            CASE
              WHEN {row_ref}.source_type = 'permission' THEN (SELECT perm_sid FROM {prefix}_perm)
              WHEN {row_ref}.source_type = 'job' THEN
                CASE
                  WHEN NULLIF({row_ref}.source_id, '') IS NULL OR jd.found = 0 THEN NULL
                  WHEN jd.worker_id IS NULL OR jd.worker_id = '' THEN NULL
                  WHEN jd.worker_id = 'open-connector' THEN
                    CASE WHEN jd.target_session_id IS NULL OR jd.target_session_id = '' THEN NULL ELSE jd.target_session_id END
                  WHEN jd.kind = 'assistant_inference' THEN
                    CASE WHEN jd.created_by IS NULL OR jd.created_by = '' THEN NULL ELSE jd.created_by END
                  WHEN jd.kind = 'session_fork' AND jd.p_handoff = 1 AND (jd.created_by IS NULL OR jd.created_by = '') THEN NULL
                  WHEN jd.desc_json IS NOT NULL AND LENGTH(CAST(jd.desc_json AS BLOB)) <= 3930 THEN NULL
                  WHEN jd.kind = 'session_fork' AND jd.p_handoff = 1 THEN jd.created_by
                  WHEN jd.eff_sid IS NOT NULL THEN jd.eff_sid
                  ELSE jd.base_action
                END
              WHEN {row_ref}.source_type = 'session' THEN COALESCE(NULLIF({row_ref}.source_id, ''), {row_ref}.session_id)
              ELSE {row_ref}.session_id
            END
          WHEN (SELECT ok FROM {prefix}_org_valid) = 1 THEN (SELECT org_pids FROM {prefix}_org_valid)
          ELSE NULL
        END AS aux_col,
        CASE
          WHEN {row_ref}.recipient_user_id IS NULL OR {row_ref}.recipient_user_id = '' THEN 'notif_none'
          WHEN {row_ref}.session_id IS NOT NULL THEN
            CASE
              WHEN {row_ref}.source_type = 'permission' THEN
                CASE WHEN (SELECT perm_sid FROM {prefix}_perm) IS NOT NULL THEN 'notif_perm' ELSE 'notif_none' END
              WHEN {row_ref}.source_type = 'job' THEN
                CASE
                  WHEN NULLIF({row_ref}.source_id, '') IS NULL OR jd.found = 0 THEN 'notif_job_none'
                  WHEN jd.worker_id IS NULL OR jd.worker_id = '' THEN 'notif_none'
                  WHEN jd.worker_id = 'open-connector' THEN
                    CASE WHEN jd.target_session_id IS NULL OR jd.target_session_id = '' THEN 'notif_none' ELSE 'notif_session' END
                  WHEN jd.kind = 'assistant_inference' THEN
                    CASE WHEN jd.created_by IS NULL OR jd.created_by = '' THEN 'notif_none' ELSE 'notif_job_inference' END
                  WHEN jd.kind = 'session_fork' AND jd.p_handoff = 1 AND (jd.created_by IS NULL OR jd.created_by = '') THEN 'notif_none'
                  WHEN jd.desc_json IS NOT NULL AND LENGTH(CAST(jd.desc_json AS BLOB)) <= 3930 THEN 'notif_job'
                  WHEN jd.kind = 'session_fork' AND jd.p_handoff = 1 THEN 'notif_job_approx_creator'
                  WHEN jd.eff_sid IS NOT NULL THEN 'notif_job_approx_session'
                  WHEN jd.eff_root IS NOT NULL AND {_sq_no_nul("jd.eff_root")} AND LENGTH(CAST(json_array(jd.eff_root) AS BLOB)) <= 3840 THEN 'notif_job_approx_root'
                  ELSE 'notif_job_approx_worker'
                END
              ELSE 'notif_session'
            END
          WHEN (SELECT ok FROM {prefix}_org_valid) = 1 THEN 'notif_org'
          ELSE 'notif_none'
        END AS skind,
        CASE
          WHEN {row_ref}.recipient_user_id IS NULL OR {row_ref}.recipient_user_id = '' THEN '["notif_none"]'
          WHEN {row_ref}.session_id IS NOT NULL THEN
            CASE
              WHEN {row_ref}.source_type = 'permission' THEN
                CASE WHEN (SELECT perm_sid FROM {prefix}_perm) IS NOT NULL THEN '["notif_perm_cols"]' ELSE '["notif_none"]' END
              WHEN {row_ref}.source_type = 'job' THEN
                CASE
                  WHEN NULLIF({row_ref}.source_id, '') IS NULL OR jd.found = 0 THEN '["notif_job_none_cols"]'
                  WHEN jd.worker_id IS NULL OR jd.worker_id = '' THEN '["notif_none"]'
                  WHEN jd.worker_id = 'open-connector' THEN
                    CASE WHEN jd.target_session_id IS NULL OR jd.target_session_id = '' THEN '["notif_none"]' ELSE '["notif_session_cols"]' END
                  WHEN jd.kind = 'assistant_inference' THEN
                    CASE WHEN jd.created_by IS NULL OR jd.created_by = '' THEN '["notif_none"]' ELSE '["notif_job_inference_cols"]' END
                  WHEN jd.kind = 'session_fork' AND jd.p_handoff = 1 AND (jd.created_by IS NULL OR jd.created_by = '') THEN '["notif_none"]'
                  WHEN jd.desc_json IS NOT NULL AND LENGTH(CAST(jd.desc_json AS BLOB)) <= 3930 THEN jd.desc_json
                  WHEN jd.kind = 'session_fork' AND jd.p_handoff = 1 THEN '["notif_job_approx_creator_cols"]'
                  WHEN jd.eff_sid IS NOT NULL THEN json_array('notif_job_approx_session_cols', jd.base_action)
                  WHEN jd.eff_root IS NOT NULL AND {_sq_no_nul("jd.eff_root")} AND LENGTH(CAST(json_array(jd.eff_root) AS BLOB)) <= 3840 THEN json_array(jd.eff_root)
                  ELSE '["notif_job_approx_worker_cols"]'
                END
              ELSE '["notif_session_cols"]'
            END
          WHEN (SELECT ok FROM {prefix}_org_valid) = 1 THEN json_array('notif_org_cols', {row_ref}.source_type)
          ELSE '["notif_none"]'
        END AS sjson
      FROM {prefix}_jderived jd
    )"""


def _build_sqlite_triggers() -> list[tuple[str, str]]:
    """Returns `[(trigger_name, create_trigger_sql), ...]` for all 42 SQLite triggers."""
    out: list[tuple[str, str]] = []

    def add(table_name: str, op_name: str, body: str) -> None:
        tname = f"trg_ah_p2_{table_name}_{op_name}"
        op_kw = op_name.upper()
        sql = f"CREATE TRIGGER {tname} AFTER {op_kw} ON {table_name}\nBEGIN\n  -- {PHASE2_DDL_MARKER}\n{body}\nEND;"
        out.append((tname, sql))

    # 1. agent_sessions
    s_struct = ("space_id", "session_id", "worker_id", "workspace_root", "mode", "session_role", "parent_session_id")
    s_view = (
        "backend", "project_name", "namespace", "runtime_session_ref", "subagent_role",
        "status", "execution_status", "execution_status_source", "execution_status_seq",
        "execution_status_observed_at", "attention_status", "attention_reason",
        "attention_revision", "attention_changed_at", "title", "display_title",
        "custom_title", "heuristic_title", "llm_title", "activity_summary",
        "last_message", "last_activity_at", "last_role", "controls_json",
        "runtime_metadata_json", "metadata_json", "archived_at", "updated_at",
    )
    add(
        "agent_sessions",
        "insert",
        _sq_emit_simple(
            bump_acl=1,
            sp_expr="NEW.space_id",
            entity_type="session",
            entity_id_expr="NEW.session_id",
            session_expr="NEW.session_id",
            scope_kind_expr="'session'",
            scope_json_expr="'[\"session_col\"]'",
            op_expr="'upsert'",
        ),
    )
    add(
        "agent_sessions",
        "delete",
        _sq_emit_simple(
            bump_acl=1,
            sp_expr="OLD.space_id",
            entity_type="session",
            entity_id_expr="OLD.session_id",
            session_expr="OLD.session_id",
            scope_kind_expr="'session'",
            scope_json_expr="'[\"session_col\"]'",
            op_expr="'delete'",
        ),
    )
    s_struct_diff = f"({_sq_distinct(s_struct)})"
    s_id_diff = "((OLD.space_id IS NOT NEW.space_id) OR (OLD.session_id IS NOT NEW.session_id))"
    s_view_diff = f"({_sq_distinct(s_view)})"
    s_view_op = (
        "CASE WHEN OLD.archived_at IS NULL AND NEW.archived_at IS NOT NULL THEN 'archive' "
        "WHEN OLD.archived_at IS NOT NULL AND NEW.archived_at IS NULL THEN 'unarchive' "
        "ELSE 'upsert' END"
    )
    add(
        "agent_sessions",
        "update",
        (
            _sq_emit_simple(
                bump_acl=1,
                sp_expr="OLD.space_id",
                entity_type="session",
                entity_id_expr="OLD.session_id",
                session_expr="OLD.session_id",
                scope_kind_expr="'session'",
                scope_json_expr="'[\"session_col\"]'",
                op_expr="'delete'",
                extra_cond=f"{s_struct_diff} AND {s_id_diff}",
            )
            + _sq_emit_simple(
                bump_acl=1,
                sp_expr="NEW.space_id",
                entity_type="session",
                entity_id_expr="NEW.session_id",
                session_expr="NEW.session_id",
                scope_kind_expr="'session'",
                scope_json_expr="'[\"session_col\"]'",
                op_expr="'upsert'",
                extra_cond=s_struct_diff,
            )
            + _sq_emit_simple(
                bump_acl=0,
                sp_expr="NEW.space_id",
                entity_type="session",
                entity_id_expr="NEW.session_id",
                session_expr="NEW.session_id",
                scope_kind_expr="'session'",
                scope_json_expr="'[\"session_col\"]'",
                op_expr=s_view_op,
                extra_cond=f"(NOT {s_struct_diff}) AND {s_view_diff}",
            )
        ),
    )

    # 2. agent_timeline
    t_cols = (
        "id", "space_id", "session_id", "seq", "item_type", "role", "text",
        "tool_call_id", "tool_name", "status", "payload_json", "created_at", "updated_at",
    )
    t_diff = f"({_sq_distinct(t_cols)})"
    t_id_diff = "((OLD.id IS NOT NEW.id) OR (OLD.space_id IS NOT NEW.space_id) OR (OLD.session_id IS NOT NEW.session_id))"
    add(
        "agent_timeline",
        "insert",
        _sq_emit_simple(
            bump_acl=0,
            sp_expr="NEW.space_id",
            entity_type="timeline",
            entity_id_expr="NEW.id",
            session_expr="NEW.session_id",
            scope_kind_expr="'session'",
            scope_json_expr="'[\"session_col\"]'",
            op_expr="'upsert'",
        ),
    )
    add(
        "agent_timeline",
        "delete",
        _sq_emit_simple(
            bump_acl=0,
            sp_expr="OLD.space_id",
            entity_type="timeline",
            entity_id_expr="OLD.id",
            session_expr="OLD.session_id",
            scope_kind_expr="'session'",
            scope_json_expr="'[\"session_col\"]'",
            op_expr="'delete'",
        ),
    )
    add(
        "agent_timeline",
        "update",
        (
            _sq_emit_simple(
                bump_acl=0,
                sp_expr="OLD.space_id",
                entity_type="timeline",
                entity_id_expr="OLD.id",
                session_expr="OLD.session_id",
                scope_kind_expr="'session'",
                scope_json_expr="'[\"session_col\"]'",
                op_expr="'delete'",
                extra_cond=f"{t_diff} AND {t_id_diff}",
            )
            + _sq_emit_simple(
                bump_acl=0,
                sp_expr="NEW.space_id",
                entity_type="timeline",
                entity_id_expr="NEW.id",
                session_expr="NEW.session_id",
                scope_kind_expr="'session'",
                scope_json_expr="'[\"session_col\"]'",
                op_expr="'upsert'",
                extra_cond=t_diff,
            )
        ),
    )

    # 3. agent_permissions
    p_cols = (
        "space_id", "permission_id", "session_id", "worker_id", "backend", "kind",
        "title", "description", "detail_json", "actions_json", "status", "response_json",
        "created_at", "resolved_at",
    )
    p_diff = f"({_sq_distinct(p_cols)})"
    p_id_diff = "((OLD.space_id IS NOT NEW.space_id) OR (OLD.session_id IS NOT NEW.session_id) OR (OLD.permission_id IS NOT NEW.permission_id))"
    add(
        "agent_permissions",
        "insert",
        _sq_emit_simple(
            bump_acl=0,
            sp_expr="NEW.space_id",
            entity_type="permission",
            entity_id_expr="NEW.permission_id",
            session_expr="NEW.session_id",
            scope_kind_expr="'session'",
            scope_json_expr="'[\"session_col\"]'",
            op_expr="'upsert'",
        ),
    )
    add(
        "agent_permissions",
        "delete",
        _sq_emit_simple(
            bump_acl=0,
            sp_expr="OLD.space_id",
            entity_type="permission",
            entity_id_expr="OLD.permission_id",
            session_expr="OLD.session_id",
            scope_kind_expr="'session'",
            scope_json_expr="'[\"session_col\"]'",
            op_expr="'delete'",
        ),
    )
    add(
        "agent_permissions",
        "update",
        (
            _sq_emit_simple(
                bump_acl=0,
                sp_expr="OLD.space_id",
                entity_type="permission",
                entity_id_expr="OLD.permission_id",
                session_expr="OLD.session_id",
                scope_kind_expr="'session'",
                scope_json_expr="'[\"session_col\"]'",
                op_expr="'delete'",
                extra_cond=f"{p_diff} AND {p_id_diff}",
            )
            + _sq_emit_simple(
                bump_acl=0,
                sp_expr="NEW.space_id",
                entity_type="permission",
                entity_id_expr="NEW.permission_id",
                session_expr="NEW.session_id",
                scope_kind_expr="'session'",
                scope_json_expr="'[\"session_col\"]'",
                op_expr="'upsert'",
                extra_cond=p_diff,
            )
        ),
    )

    # 4. workers
    w_struct = ("space_id", "worker_id", "workspace_roots_json", "capabilities_json")
    w_view = (
        "machine_name", "os", "connection_mode", "transport_state", "worker_version",
        "reachable_backends_json", "status", "max_concurrent_jobs",
        "job_poll_interval_seconds", "heartbeat_interval_seconds",
    )
    w_struct_diff = f"({_sq_distinct(w_struct)})"
    w_id_diff = "((OLD.space_id IS NOT NEW.space_id) OR (OLD.worker_id IS NOT NEW.worker_id))"
    w_view_diff = f"({_sq_distinct(w_view)})"
    add(
        "workers",
        "insert",
        _sq_emit_simple(
            bump_acl=1,
            sp_expr="NEW.space_id",
            entity_type="worker",
            entity_id_expr="NEW.worker_id",
            worker_expr="NEW.worker_id",
            scope_kind_expr="'worker'",
            scope_json_expr="'[\"worker_col\"]'",
            op_expr="'upsert'",
        ),
    )
    add(
        "workers",
        "delete",
        _sq_emit_simple(
            bump_acl=1,
            sp_expr="OLD.space_id",
            entity_type="worker",
            entity_id_expr="OLD.worker_id",
            worker_expr="OLD.worker_id",
            scope_kind_expr="'worker'",
            scope_json_expr="'[\"worker_col\"]'",
            op_expr="'delete'",
        ),
    )
    add(
        "workers",
        "update",
        (
            _sq_emit_simple(
                bump_acl=1,
                sp_expr="OLD.space_id",
                entity_type="worker",
                entity_id_expr="OLD.worker_id",
                worker_expr="OLD.worker_id",
                scope_kind_expr="'worker'",
                scope_json_expr="'[\"worker_col\"]'",
                op_expr="'delete'",
                extra_cond=f"{w_struct_diff} AND {w_id_diff}",
            )
            + _sq_emit_simple(
                bump_acl=1,
                sp_expr="NEW.space_id",
                entity_type="worker",
                entity_id_expr="NEW.worker_id",
                worker_expr="NEW.worker_id",
                scope_kind_expr="'worker'",
                scope_json_expr="'[\"worker_col\"]'",
                op_expr="'upsert'",
                extra_cond=w_struct_diff,
            )
            + _sq_emit_simple(
                bump_acl=0,
                sp_expr="NEW.space_id",
                entity_type="worker",
                entity_id_expr="NEW.worker_id",
                worker_expr="NEW.worker_id",
                scope_kind_expr="'worker'",
                scope_json_expr="'[\"worker_col\"]'",
                op_expr="'upsert'",
                extra_cond=f"(NOT {w_struct_diff}) AND {w_view_diff}",
            )
        ),
    )

    # 5. jobs
    add(
        "jobs",
        "insert",
        f"""
  INSERT INTO space_changelog (
    space_id, entity_type, entity_id, session_id, recipient_user_id, worker_id, aux_scope_id,
    scope_kind, scope_json, op, created_at
  )
  SELECT sp, 'job', eid, sid_col, rec_col, wid_col, aux_col, skind, sjson, 'upsert', CURRENT_TIMESTAMP
  FROM (WITH RECURSIVE {_sqlite_job_scope_cte('nj', 'NEW')} SELECT * FROM nj_job_out)
  WHERE sp IS NOT NULL AND sp <> '';
  INSERT INTO space_acl_state (space_id, acl_epoch, head_seq, pruned_through_seq, watermark_gc_floor_seq, updated_at)
  SELECT NEW.space_id, 1, (SELECT MAX(c.seq) FROM space_changelog c WHERE c.space_id = NEW.space_id), 0, 0, CURRENT_TIMESTAMP
  WHERE NEW.space_id IS NOT NULL AND NEW.space_id <> ''
  ON CONFLICT(space_id) DO UPDATE SET
    head_seq = MAX(space_acl_state.head_seq, excluded.head_seq),
    updated_at = CURRENT_TIMESTAMP;""",
    )
    add(
        "jobs",
        "delete",
        f"""
  INSERT INTO space_changelog (
    space_id, entity_type, entity_id, session_id, recipient_user_id, worker_id, aux_scope_id,
    scope_kind, scope_json, op, created_at
  )
  SELECT sp, 'job', eid, sid_col, rec_col, wid_col, aux_col, skind, sjson, 'delete', CURRENT_TIMESTAMP
  FROM (WITH RECURSIVE {_sqlite_job_scope_cte('oj', 'OLD')} SELECT * FROM oj_job_out)
  WHERE sp IS NOT NULL AND sp <> '';
  INSERT INTO space_acl_state (space_id, acl_epoch, head_seq, pruned_through_seq, watermark_gc_floor_seq, updated_at)
  SELECT OLD.space_id, 1, (SELECT MAX(c.seq) FROM space_changelog c WHERE c.space_id = OLD.space_id), 0, 0, CURRENT_TIMESTAMP
  WHERE OLD.space_id IS NOT NULL AND OLD.space_id <> ''
  ON CONFLICT(space_id) DO UPDATE SET
    head_seq = MAX(space_acl_state.head_seq, excluded.head_seq),
    updated_at = CURRENT_TIMESTAMP;""",
    )
    j_scalar_cols = (
        "space_id", "job_id", "kind", "target_session_id", "worker_id", "backend",
        "workspace_root", "namespace", "priority", "status", "created_by",
        "claimed_at", "completed_at", "body_pruned_at", "created_at", "updated_at",
    )
    j_scalar_diff = _sq_distinct(j_scalar_cols)
    j_id_diff_expr = """(
      (OLD.space_id IS NOT NEW.space_id)
      OR (OLD.job_id IS NOT NEW.job_id)
      OR (OLD.worker_id IS NOT NEW.worker_id)
      OR (OLD.kind IS NOT NEW.kind)
      OR (OLD.created_by IS NOT NEW.created_by)
      OR (OLD.target_session_id IS NOT NEW.target_session_id)
      OR (OLD.workspace_root IS NOT NEW.workspace_root)
      OR (oj.p_safe IS NOT nj.p_safe)
      OR ((CASE WHEN oj.p_safe THEN NULL ELSE OLD.payload_json END) IS NOT (CASE WHEN nj.p_safe THEN NULL ELSE NEW.payload_json END))
      OR (oj.id_tsid IS NOT nj.id_tsid)
      OR (oj.id_sid IS NOT nj.id_sid)
      OR (oj.id_src_pres IS NOT nj.id_src_pres)
      OR (oj.id_src IS NOT nj.id_src)
      OR (oj.id_root IS NOT nj.id_root)
      OR (oj.id_extra IS NOT nj.id_extra)
      OR (oj.id_run IS NOT nj.id_run)
      OR (oj.id_has_wexec IS NOT nj.id_has_wexec)
      OR (oj.id_hauth_pres IS NOT nj.id_hauth_pres)
      OR (oj.id_hauth IS NOT nj.id_hauth)
    )"""
    j_any_change_expr = f"""(
      ({j_scalar_diff})
      OR (OLD.logical_revision IS NOT NEW.logical_revision)
      OR {j_id_diff_expr}
      OR (
        OLD.cold_mask IS NEW.cold_mask
        AND OLD.body_version IS NEW.body_version
        AND (
          (OLD.payload_json IS NOT NEW.payload_json)
          OR (OLD.result_text IS NOT NEW.result_text)
          OR (OLD.error_text IS NOT NEW.error_text)
        )
      )
    )"""
    add(
        "jobs",
        "update",
        f"""
  INSERT INTO space_changelog (
    space_id, entity_type, entity_id, session_id, recipient_user_id, worker_id, aux_scope_id,
    scope_kind, scope_json, op, created_at
  )
  SELECT sp, 'job', eid, sid_col, rec_col, wid_col, aux_col, skind, sjson, op, CURRENT_TIMESTAMP
  FROM (
    WITH RECURSIVE
    {_sqlite_job_scope_cte('oj', 'OLD')},
    {_sqlite_job_scope_cte('nj', 'NEW')},
    emitted(ord, sp, eid, sid_col, rec_col, wid_col, aux_col, skind, sjson, op) AS (
      SELECT 1, oj.sp, oj.eid, oj.sid_col, oj.rec_col, oj.wid_col, oj.aux_col, oj.skind, oj.sjson, 'delete'
      FROM oj_job_out oj, nj_job_out nj
      WHERE {j_any_change_expr} AND {j_id_diff_expr} AND oj.sp IS NOT NULL AND oj.sp <> ''
      UNION ALL
      SELECT 2, nj.sp, nj.eid, nj.sid_col, nj.rec_col, nj.wid_col, nj.aux_col, nj.skind, nj.sjson, 'upsert'
      FROM oj_job_out oj, nj_job_out nj
      WHERE {j_any_change_expr} AND nj.sp IS NOT NULL AND nj.sp <> ''
    )
    SELECT * FROM emitted ORDER BY ord ASC
  );
  INSERT INTO space_acl_state (space_id, acl_epoch, head_seq, pruned_through_seq, watermark_gc_floor_seq, updated_at)
  SELECT sp, 1, (SELECT MAX(c.seq) FROM space_changelog c WHERE c.space_id = sp), 0, 0, CURRENT_TIMESTAMP
  FROM (
    SELECT DISTINCT sp FROM (
      SELECT OLD.space_id AS sp WHERE OLD.space_id IS NOT NULL AND OLD.space_id <> ''
      UNION
      SELECT NEW.space_id AS sp WHERE NEW.space_id IS NOT NULL AND NEW.space_id <> ''
    )
  )
  WHERE changes() > 0 AND (SELECT MAX(c.seq) FROM space_changelog c WHERE c.space_id = sp) IS NOT NULL
  ON CONFLICT(space_id) DO UPDATE SET
    head_seq = MAX(space_acl_state.head_seq, excluded.head_seq),
    updated_at = CURRENT_TIMESTAMP;""",
    )

    # 6. notification_records
    add(
        "notification_records",
        "insert",
        f"""
  INSERT INTO space_changelog (
    space_id, entity_type, entity_id, session_id, recipient_user_id, worker_id, aux_scope_id,
    scope_kind, scope_json, op, created_at
  )
  SELECT sp, 'notification', eid, sid_col, rec_col, wid_col, aux_col, skind, sjson, 'upsert', CURRENT_TIMESTAMP
  FROM (WITH RECURSIVE {_sqlite_notif_scope_cte('nn', 'NEW')} SELECT * FROM nn_notif_out)
  WHERE sp IS NOT NULL AND sp <> '';
  INSERT INTO space_acl_state (space_id, acl_epoch, head_seq, pruned_through_seq, watermark_gc_floor_seq, updated_at)
  SELECT NEW.space_id, 1, (SELECT MAX(c.seq) FROM space_changelog c WHERE c.space_id = NEW.space_id), 0, 0, CURRENT_TIMESTAMP
  WHERE NEW.space_id IS NOT NULL AND NEW.space_id <> ''
  ON CONFLICT(space_id) DO UPDATE SET
    head_seq = MAX(space_acl_state.head_seq, excluded.head_seq),
    updated_at = CURRENT_TIMESTAMP;""",
    )
    add(
        "notification_records",
        "delete",
        f"""
  INSERT INTO space_changelog (
    space_id, entity_type, entity_id, session_id, recipient_user_id, worker_id, aux_scope_id,
    scope_kind, scope_json, op, created_at
  )
  SELECT sp, 'notification', eid, sid_col, rec_col, wid_col, aux_col, skind, sjson, 'delete', CURRENT_TIMESTAMP
  FROM (WITH RECURSIVE {_sqlite_notif_scope_cte('onf', 'OLD')} SELECT * FROM onf_notif_out)
  WHERE sp IS NOT NULL AND sp <> '';
  INSERT INTO space_acl_state (space_id, acl_epoch, head_seq, pruned_through_seq, watermark_gc_floor_seq, updated_at)
  SELECT OLD.space_id, 1, (SELECT MAX(c.seq) FROM space_changelog c WHERE c.space_id = OLD.space_id), 0, 0, CURRENT_TIMESTAMP
  WHERE OLD.space_id IS NOT NULL AND OLD.space_id <> ''
  ON CONFLICT(space_id) DO UPDATE SET
    head_seq = MAX(space_acl_state.head_seq, excluded.head_seq),
    updated_at = CURRENT_TIMESTAMP;""",
    )
    n_outer_15 = (
        "space_id", "notification_id", "recipient_user_id", "session_id", "notification_type",
        "source_type", "source_id", "title", "body", "severity", "status",
        "created_at", "updated_at", "delivered_at", "read_at", "acknowledged_at", "dismissed_at",
    )
    n_outer_diff = _sq_distinct(n_outer_15)
    n_auth_id_diff = """(
      (OLD.space_id IS NOT NEW.space_id)
      OR (OLD.notification_id IS NOT NEW.notification_id)
      OR (OLD.recipient_user_id IS NOT NEW.recipient_user_id)
      OR (OLD.session_id IS NOT NEW.session_id)
      OR (OLD.source_type IS NOT NEW.source_type)
      OR (OLD.source_id IS NOT NEW.source_id)
      OR (onf.perm_sid IS NOT nn.perm_sid)
      OR (onf.org_ok IS NOT nn.org_ok)
      OR (onf.org_pids IS NOT nn.org_pids)
      OR (onf.j_found IS NOT nn.j_found)
      OR (onf.j_wid IS NOT nn.j_wid)
      OR (onf.j_kind IS NOT nn.j_kind)
      OR (onf.j_creator IS NOT nn.j_creator)
      OR (onf.j_tsid IS NOT nn.j_tsid)
      OR (onf.j_root IS NOT nn.j_root)
      OR (onf.j_psafe IS NOT nn.j_psafe)
      OR (onf.j_raw_p IS NOT nn.j_raw_p)
      OR (onf.id_tsid IS NOT nn.id_tsid)
      OR (onf.id_sid IS NOT nn.id_sid)
      OR (onf.id_src_pres IS NOT nn.id_src_pres)
      OR (onf.id_src IS NOT nn.id_src)
      OR (onf.id_root IS NOT nn.id_root)
      OR (onf.id_extra IS NOT nn.id_extra)
      OR (onf.id_run IS NOT nn.id_run)
      OR (onf.id_has_wexec IS NOT nn.id_has_wexec)
      OR (onf.id_hauth_pres IS NOT nn.id_hauth_pres)
      OR (onf.id_hauth IS NOT nn.id_hauth)
    )"""
    add(
        "notification_records",
        "update",
        f"""
  INSERT INTO space_changelog (
    space_id, entity_type, entity_id, session_id, recipient_user_id, worker_id, aux_scope_id,
    scope_kind, scope_json, op, created_at
  )
  SELECT sp, 'notification', eid, sid_col, rec_col, wid_col, aux_col, skind, sjson, op, CURRENT_TIMESTAMP
  FROM (
    WITH RECURSIVE
    {_sqlite_notif_scope_cte('onf', 'OLD')},
    {_sqlite_notif_scope_cte('nn', 'NEW')},
    emitted(ord, sp, eid, sid_col, rec_col, wid_col, aux_col, skind, sjson, op) AS (
      SELECT 1, onf.sp, onf.eid, onf.sid_col, onf.rec_col, onf.wid_col, onf.aux_col, onf.skind, onf.sjson, 'delete'
      FROM onf_notif_out onf, nn_notif_out nn
      WHERE (({n_outer_diff}) OR {n_auth_id_diff}) AND {n_auth_id_diff} AND onf.sp IS NOT NULL AND onf.sp <> ''
      UNION ALL
      SELECT 2, nn.sp, nn.eid, nn.sid_col, nn.rec_col, nn.wid_col, nn.aux_col, nn.skind, nn.sjson, 'upsert'
      FROM onf_notif_out onf, nn_notif_out nn
      WHERE (({n_outer_diff}) OR {n_auth_id_diff}) AND nn.sp IS NOT NULL AND nn.sp <> ''
    )
    SELECT * FROM emitted ORDER BY ord ASC
  );
  INSERT INTO space_acl_state (space_id, acl_epoch, head_seq, pruned_through_seq, watermark_gc_floor_seq, updated_at)
  SELECT sp, 1, (SELECT MAX(c.seq) FROM space_changelog c WHERE c.space_id = sp), 0, 0, CURRENT_TIMESTAMP
  FROM (
    SELECT DISTINCT sp FROM (
      SELECT OLD.space_id AS sp WHERE OLD.space_id IS NOT NULL AND OLD.space_id <> ''
      UNION
      SELECT NEW.space_id AS sp WHERE NEW.space_id IS NOT NULL AND NEW.space_id <> ''
    )
  )
  WHERE changes() > 0 AND (SELECT MAX(c.seq) FROM space_changelog c WHERE c.space_id = sp) IS NOT NULL
  ON CONFLICT(space_id) DO UPDATE SET
    head_seq = MAX(space_acl_state.head_seq, excluded.head_seq),
    updated_at = CURRENT_TIMESTAMP;""",
    )

    # 7. session_privacy_tombstones
    tomb_cols = ("space_id", "session_id", "worker_id", "deleted_by", "deleted_at", "mutation_id")
    tomb_diff = f"({_sq_distinct(tomb_cols)})"
    tomb_id_diff = "((OLD.space_id IS NOT NEW.space_id) OR (OLD.session_id IS NOT NEW.session_id))"
    add(
        "session_privacy_tombstones",
        "insert",
        _sq_emit_simple(
            bump_acl=1,
            sp_expr="NEW.space_id",
            entity_type="tombstone",
            entity_id_expr="NEW.session_id",
            session_expr="NEW.session_id",
            scope_kind_expr="'session'",
            scope_json_expr="'[\"session_col\"]'",
            op_expr="'upsert'",
        ),
    )
    add(
        "session_privacy_tombstones",
        "delete",
        _sq_emit_simple(
            bump_acl=1,
            sp_expr="OLD.space_id",
            entity_type="tombstone",
            entity_id_expr="OLD.session_id",
            session_expr="OLD.session_id",
            scope_kind_expr="'session'",
            scope_json_expr="'[\"session_col\"]'",
            op_expr="'delete'",
        ),
    )
    add(
        "session_privacy_tombstones",
        "update",
        (
            _sq_emit_simple(
                bump_acl=1,
                sp_expr="OLD.space_id",
                entity_type="tombstone",
                entity_id_expr="OLD.session_id",
                session_expr="OLD.session_id",
                scope_kind_expr="'session'",
                scope_json_expr="'[\"session_col\"]'",
                op_expr="'delete'",
                extra_cond=f"{tomb_diff} AND {tomb_id_diff}",
            )
            + _sq_emit_simple(
                bump_acl=1,
                sp_expr="NEW.space_id",
                entity_type="tombstone",
                entity_id_expr="NEW.session_id",
                session_expr="NEW.session_id",
                scope_kind_expr="'session'",
                scope_json_expr="'[\"session_col\"]'",
                op_expr="'upsert'",
                extra_cond=tomb_diff,
            )
        ),
    )

    # 8-13. 6 space-scoped ACL tables
    acl_tables: tuple[tuple[str, str, tuple[str, ...]], ...] = (
        ("spaces", "space_id", ("space_id", "mode", "created_by", "archived_at")),
        ("space_memberships", "id", ("space_id", "user_id", "role")),
        ("worker_grants", "worker_grant_id", ("space_id", "worker_id", "user_id", "capabilities_json", "state", "version", "expires_at", "revoked_at")),
        ("project_grants", "project_grant_id", ("space_id", "project_id", "user_id", "capabilities_json", "version", "state", "revoked_at")),
        ("workspace_bindings", "workspace_binding_id", ("space_id", "project_id", "repository_ref_id", "worker_id", "workspace_root", "workspace_root_key", "state", "version")),
        ("work_projects", "project_id", ("space_id", "project_id", "version", "graph_version", "created_by", "archived_at")),
    )
    for tbl, pk_col, watched in acl_tables:
        w_diff = f"({_sq_distinct(watched)})"
        sp_diff = "(OLD.space_id IS NOT NEW.space_id)"
        add(
            tbl,
            "insert",
            _sq_emit_simple(
                bump_acl=1,
                sp_expr="NEW.space_id",
                entity_type="acl",
                entity_id_expr=f"NEW.{pk_col}",
                scope_kind_expr="'acl'",
                scope_json_expr="'[\"acl\"]'",
                op_expr="'upsert'",
            ),
        )
        add(
            tbl,
            "delete",
            _sq_emit_simple(
                bump_acl=1,
                sp_expr="OLD.space_id",
                entity_type="acl",
                entity_id_expr=f"OLD.{pk_col}",
                scope_kind_expr="'acl'",
                scope_json_expr="'[\"acl\"]'",
                op_expr="'delete'",
            ),
        )
        add(
            tbl,
            "update",
            (
                _sq_emit_simple(
                    bump_acl=1,
                    sp_expr="OLD.space_id",
                    entity_type="acl",
                    entity_id_expr=f"OLD.{pk_col}",
                    scope_kind_expr="'acl'",
                    scope_json_expr="'[\"acl\"]'",
                    op_expr="'delete'",
                    extra_cond=f"{w_diff} AND {sp_diff}",
                )
                + _sq_emit_simple(
                    bump_acl=1,
                    sp_expr="NEW.space_id",
                    entity_type="acl",
                    entity_id_expr=f"NEW.{pk_col}",
                    scope_kind_expr="'acl'",
                    scope_json_expr="'[\"acl\"]'",
                    op_expr="'upsert'",
                    extra_cond=w_diff,
                )
            ),
        )

    # 14. users fan-out across space_memberships
    add(
        "users",
        "insert",
        """
  INSERT INTO space_changelog (
    space_id, entity_type, entity_id, session_id, recipient_user_id, worker_id, aux_scope_id,
    scope_kind, scope_json, op, created_at
  )
  SELECT m.space_id, 'acl', NEW.id, NULL, NULL, NULL, NULL, 'acl', '["acl"]', 'upsert', CURRENT_TIMESTAMP
  FROM (
    SELECT DISTINCT space_id FROM space_memberships
    WHERE user_id = NEW.id AND space_id IS NOT NULL AND space_id <> ''
    ORDER BY space_id ASC
  ) AS m;
  INSERT INTO space_acl_state (space_id, acl_epoch, head_seq, pruned_through_seq, watermark_gc_floor_seq, updated_at)
  SELECT
    m.space_id,
    2,
    (SELECT MAX(c.seq) FROM space_changelog c WHERE c.space_id = m.space_id),
    0,
    0,
    CURRENT_TIMESTAMP
  FROM (
    SELECT DISTINCT space_id FROM space_memberships
    WHERE user_id = NEW.id AND space_id IS NOT NULL AND space_id <> ''
    ORDER BY space_id ASC
  ) AS m
  WHERE 1
  ON CONFLICT(space_id) DO UPDATE SET
    acl_epoch = space_acl_state.acl_epoch + 1,
    head_seq = MAX(space_acl_state.head_seq, excluded.head_seq),
    updated_at = CURRENT_TIMESTAMP;""",
    )
    add(
        "users",
        "delete",
        """
  INSERT INTO space_changelog (
    space_id, entity_type, entity_id, session_id, recipient_user_id, worker_id, aux_scope_id,
    scope_kind, scope_json, op, created_at
  )
  SELECT m.space_id, 'acl', OLD.id, NULL, NULL, NULL, NULL, 'acl', '["acl"]', 'delete', CURRENT_TIMESTAMP
  FROM (
    SELECT DISTINCT space_id FROM space_memberships
    WHERE user_id = OLD.id AND space_id IS NOT NULL AND space_id <> ''
    ORDER BY space_id ASC
  ) AS m;
  INSERT INTO space_acl_state (space_id, acl_epoch, head_seq, pruned_through_seq, watermark_gc_floor_seq, updated_at)
  SELECT
    m.space_id,
    2,
    (SELECT MAX(c.seq) FROM space_changelog c WHERE c.space_id = m.space_id),
    0,
    0,
    CURRENT_TIMESTAMP
  FROM (
    SELECT DISTINCT space_id FROM space_memberships
    WHERE user_id = OLD.id AND space_id IS NOT NULL AND space_id <> ''
    ORDER BY space_id ASC
  ) AS m
  WHERE 1
  ON CONFLICT(space_id) DO UPDATE SET
    acl_epoch = space_acl_state.acl_epoch + 1,
    head_seq = MAX(space_acl_state.head_seq, excluded.head_seq),
    updated_at = CURRENT_TIMESTAMP;""",
    )
    u_diff = "((OLD.is_active IS NOT NEW.is_active) OR (OLD.role IS NOT NEW.role) OR (OLD.id IS NOT NEW.id))"
    add(
        "users",
        "update",
        f"""
  INSERT INTO space_changelog (
    space_id, entity_type, entity_id, session_id, recipient_user_id, worker_id, aux_scope_id,
    scope_kind, scope_json, op, created_at
  )
  SELECT m.space_id, 'acl', NEW.id, NULL, NULL, NULL, NULL, 'acl', '["acl"]', 'upsert', CURRENT_TIMESTAMP
  FROM (
    SELECT DISTINCT space_id FROM space_memberships
    WHERE {u_diff} AND user_id IN (OLD.id, NEW.id) AND space_id IS NOT NULL AND space_id <> ''
    ORDER BY space_id ASC
  ) AS m;
  INSERT INTO space_acl_state (space_id, acl_epoch, head_seq, pruned_through_seq, watermark_gc_floor_seq, updated_at)
  SELECT
    m.space_id,
    2,
    (SELECT MAX(c.seq) FROM space_changelog c WHERE c.space_id = m.space_id),
    0,
    0,
    CURRENT_TIMESTAMP
  FROM (
    SELECT DISTINCT space_id FROM space_memberships
    WHERE {u_diff} AND user_id IN (OLD.id, NEW.id) AND space_id IS NOT NULL AND space_id <> ''
    ORDER BY space_id ASC
  ) AS m
  WHERE 1
  ON CONFLICT(space_id) DO UPDATE SET
    acl_epoch = space_acl_state.acl_epoch + 1,
    head_seq = MAX(space_acl_state.head_seq, excluded.head_seq),
    updated_at = CURRENT_TIMESTAMP;""",
    )

    return out


# ============================================================================
# PostgreSQL 15+ Functions, Staging Table & Deferred Flush Trigger Builders
# ============================================================================

def _build_postgres_ddl_statements() -> list[str]:
    """Returns ordered DDL statements installing PG staging table, helpers, 14 source trigger fns, 42 source triggers, and flush constraint trigger."""
    stmts: list[str] = []

    # 1. Zero-FK transaction staging table
    stmts.append(
        """
        CREATE TABLE IF NOT EXISTS space_changelog_tx_stage (
          stage_seq BIGSERIAL PRIMARY KEY,
          txid BIGINT NOT NULL DEFAULT txid_current(),
          bump_acl BOOLEAN NOT NULL,
          space_id TEXT NOT NULL,
          entity_type VARCHAR(32) NOT NULL,
          entity_id TEXT NOT NULL,
          session_id TEXT NULL,
          recipient_user_id TEXT NULL,
          worker_id TEXT NULL,
          aux_scope_id TEXT NULL,
          scope_kind VARCHAR(36) NOT NULL,
          scope_json TEXT NOT NULL,
          op VARCHAR(24) NOT NULL,
          created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        """
    )
    stmts.append(
        "CREATE INDEX IF NOT EXISTS ix_space_changelog_tx_stage_txid_seq ON space_changelog_tx_stage (txid, stage_seq);"
    )

    # 2. Core helper functions: py_strip, raw_json_num_truthy, scan_json_limits_and_norm, payload_json_nul_safe, payload_handoff_truthy, stage_emit
    stmts.append(
        f"""
        CREATE OR REPLACE FUNCTION fn_ah_p2_py_strip(val TEXT) RETURNS TEXT LANGUAGE sql IMMUTABLE AS $$
          SELECT CASE WHEN val IS NULL THEN NULL ELSE btrim(val, {PG_PY_WS_EXPR}) END;
        $$;
        """
    )

    stmts.append(
        f"""
        CREATE OR REPLACE FUNCTION fn_ah_p2_raw_json_num_truthy(tok TEXT) RETURNS BOOLEAN LANGUAGE plpgsql IMMUTABLE AS $$
        DECLARE
          u TEXT;
          e_pos INT;
          d_pos INT;
          mant TEXT;
          exp_s TEXT;
          ip TEXT;
          fp TEXT;
          digits TEXT;
          stripped TEXT;
          exp_neg BOOLEAN;
          exp_digits TEXT;
          e_norm BIGINT;
          half_min CONSTANT TEXT := '{HALF_MIN_752}';
        BEGIN
          IF tok IS NULL OR btrim(tok) = '' THEN
            RETURN FALSE;
          END IF;
          u := lower(btrim(tok));
          IF left(u, 1) = '-' THEN
            u := substr(u, 2);
          END IF;
          e_pos := strpos(u, 'e');
          d_pos := strpos(u, '.');
          IF e_pos = 0 AND d_pos = 0 THEN
            RETURN ltrim(u, '0') <> '';
          END IF;
          IF e_pos > 0 THEN
            mant := substr(u, 1, e_pos - 1);
            exp_s := substr(u, e_pos + 1);
          ELSE
            mant := u;
            exp_s := '0';
          END IF;
          IF d_pos > 0 THEN
            ip := substr(mant, 1, strpos(mant, '.') - 1);
            fp := substr(mant, strpos(mant, '.') + 1);
          ELSE
            ip := mant;
            fp := '';
          END IF;
          digits := ip || fp;
          stripped := ltrim(digits, '0');
          IF stripped = '' THEN
            RETURN FALSE;
          END IF;
          exp_neg := (left(exp_s, 1) = '-');
          exp_digits := ltrim(ltrim(ltrim(exp_s, '+'), '-'), '0');
          IF (NOT exp_neg) AND length(exp_digits) > 12 THEN
            RETURN TRUE;
          ELSIF exp_neg AND length(exp_digits) > 12 THEN
            RETURN FALSE;
          END IF;
          e_norm := length(ip)
            + (CASE WHEN exp_neg THEN -1 ELSE 1 END) * COALESCE(NULLIF(exp_digits, ''), '0')::BIGINT
            - (length(digits) - length(stripped));
          IF e_norm > -323 THEN
            RETURN TRUE;
          ELSIF e_norm < -323 THEN
            RETURN FALSE;
          ELSE
            RETURN (rtrim(stripped, '0') COLLATE "C") > (half_min COLLATE "C");
          END IF;
        END;
        $$;
        """
    )

    stmts.append(
        r"""
        CREATE OR REPLACE FUNCTION fn_ah_p2_scan_json(
          p TEXT,
          OUT ok_limits BOOLEAN,
          OUT norm_handoff_buf TEXT,
          OUT zero_num_buf TEXT
        ) LANGUAGE plpgsql IMMUTABLE AS $$
        DECLARE
          n INT;
          pos INT := 1;
          q_pos INT;
          str_end INT;
          b_rel INT;
          q_rel INT;
          gap TEXT;
          g_len INT;
          gi INT;
          gch TEXT;
          depth INT := 0;
          m RECORD;
          tok TEXT;
          gap_norm TEXT;
          gap_zero TEXT;
          check_int BOOLEAN;
          out_norm TEXT := '';
          out_zero TEXT := '';
        BEGIN
          ok_limits := FALSE;
          norm_handoff_buf := NULL;
          zero_num_buf := NULL;
          IF p IS NULL THEN
            RETURN;
          END IF;
          n := length(p);
          check_int := (n > 4300);
          WHILE pos <= n LOOP
            q_pos := strpos(substr(p, pos), '"');
            IF q_pos = 0 THEN
              gap := substr(p, pos);
              pos := n + 1;
            ELSE
              gap := substr(p, pos, q_pos - 1);
              pos := pos + q_pos - 1;
            END IF;
            g_len := length(gap);
            IF g_len > 0 THEN
              FOR gi IN 1..g_len LOOP
                gch := substr(gap, gi, 1);
                IF gch = '{' OR gch = '[' THEN
                  depth := depth + 1;
                  IF depth > 64 THEN
                    RETURN;
                  END IF;
                ELSIF gch = '}' OR gch = ']' THEN
                  IF depth > 0 THEN
                    depth := depth - 1;
                  END IF;
                END IF;
              END LOOP;
              IF check_int THEN
                FOR m IN SELECT (regexp_matches(gap, '(-?[0-9]+(?:\.[0-9]+)?(?:[eE][-+]?[0-9]+)?)', 'g'))[1] AS num_tok LOOP
                  tok := m.num_tok;
                  IF strpos(tok, '.') = 0 AND strpos(lower(tok), 'e') = 0 AND length(ltrim(tok, '-')) > 4300 THEN
                    RETURN;
                  END IF;
                END LOOP;
              END IF;
              gap_norm := replace(replace(replace(gap, '-Infinity', 'true'), 'Infinity', 'true'), 'NaN', 'true');
              gap_zero := regexp_replace(gap, '-?[0-9]+(?:\.[0-9]+)?(?:[eE][-+]?[0-9]+)?', '0', 'g');
              out_norm := out_norm || gap_norm;
              out_zero := out_zero || gap_zero;
            END IF;
            IF pos <= n THEN
              out_norm := out_norm || '"';
              out_zero := out_zero || '"';
              str_end := pos + 1;
              LOOP
                IF str_end > n THEN
                  pos := n + 1;
                  EXIT;
                END IF;
                q_rel := strpos(substr(p, str_end), '"');
                b_rel := strpos(substr(p, str_end), '\');
                IF q_rel = 0 AND b_rel = 0 THEN
                  out_norm := out_norm || substr(p, str_end);
                  out_zero := out_zero || substr(p, str_end);
                  pos := n + 1;
                  EXIT;
                ELSIF b_rel > 0 AND (q_rel = 0 OR b_rel < q_rel) THEN
                  out_norm := out_norm || substr(p, str_end, b_rel - 1);
                  out_zero := out_zero || substr(p, str_end, b_rel - 1);
                  tok := substr(p, str_end + b_rel - 1, 6);
                  IF length(tok) = 6 AND (tok = '\u0000' OR tok ~ '^\\u[dD][89aAbBcCdDeEfF][0-9a-fA-F]{2}$') THEN
                    out_norm := out_norm || '\u0001';
                    out_zero := out_zero || tok;
                    str_end := str_end + b_rel + 5;
                  ELSE
                    out_norm := out_norm || substr(p, str_end + b_rel - 1, 2);
                    out_zero := out_zero || substr(p, str_end + b_rel - 1, 2);
                    str_end := str_end + b_rel + 1;
                  END IF;
                ELSE
                  out_norm := out_norm || substr(p, str_end, q_rel);
                  out_zero := out_zero || substr(p, str_end, q_rel);
                  pos := str_end + q_rel;
                  EXIT;
                END IF;
              END LOOP;
            END IF;
          END LOOP;
          ok_limits := TRUE;
          norm_handoff_buf := out_norm;
          zero_num_buf := out_zero;
        END;
        $$;
        """
    )

    stmts.append(
        """
        CREATE OR REPLACE FUNCTION fn_ah_p2_payload_json_nul_safe(p TEXT) RETURNS BOOLEAN LANGUAGE plpgsql IMMUTABLE AS $$
        DECLARE
          sc RECORD;
          j_orig JSON;
        BEGIN
          IF p IS NULL THEN
            RETURN FALSE;
          END IF;
          SELECT * INTO sc FROM fn_ah_p2_scan_json(p);
          IF NOT sc.ok_limits THEN
            RETURN FALSE;
          END IF;
          j_orig := p::json;
          IF json_typeof(j_orig) <> 'object' THEN
            RETURN FALSE;
          END IF;
          PERFORM sc.zero_num_buf::jsonb;
          RETURN TRUE;
        EXCEPTION WHEN OTHERS THEN
          RETURN FALSE;
        END;
        $$;
        """
    )

    stmts.append(
        """
        CREATE OR REPLACE FUNCTION fn_ah_p2_json_is_truthy(v_val JSON) RETURNS BOOLEAN LANGUAGE plpgsql IMMUTABLE AS $$
        DECLARE
          v_type TEXT;
        BEGIN
          IF v_val IS NULL THEN
            RETURN FALSE;
          END IF;
          v_type := json_typeof(v_val);
          IF v_type = 'null' THEN
            RETURN FALSE;
          ELSIF v_type = 'boolean' THEN
            RETURN (v_val#>>'{}')::boolean;
          ELSIF v_type = 'string' THEN
            RETURN (v_val#>>'{}') <> '';
          ELSIF v_type = 'array' THEN
            RETURN json_array_length(v_val) > 0;
          ELSIF v_type = 'object' THEN
            RETURN EXISTS (SELECT 1 FROM json_each(v_val));
          ELSIF v_type = 'number' THEN
            RETURN fn_ah_p2_raw_json_num_truthy(btrim(v_val::text));
          ELSE
            RETURN FALSE;
          END IF;
        END;
        $$;
        """
    )

    stmts.append(
        """
        CREATE OR REPLACE FUNCTION fn_ah_p2_payload_handoff_truthy(p TEXT) RETURNS BOOLEAN LANGUAGE plpgsql IMMUTABLE AS $$
        DECLARE
          sc RECORD;
          j_norm JSON;
          v_val JSON;
        BEGIN
          IF p IS NULL THEN
            RETURN FALSE;
          END IF;
          SELECT * INTO sc FROM fn_ah_p2_scan_json(p);
          IF NOT sc.ok_limits THEN
            RETURN FALSE;
          END IF;
          j_norm := sc.norm_handoff_buf::json;
          IF json_typeof(j_norm) <> 'object' THEN
            RETURN FALSE;
          END IF;
          SELECT e.value INTO v_val
          FROM json_each(j_norm) WITH ORDINALITY AS e(key, value, ord)
          WHERE e.key = 'handoff_authorization'
          ORDER BY e.ord DESC
          LIMIT 1;
          IF NOT FOUND OR v_val IS NULL THEN
            RETURN FALSE;
          END IF;
          RETURN fn_ah_p2_json_is_truthy(v_val);
        EXCEPTION WHEN OTHERS THEN
          RETURN FALSE;
        END;
        $$;
        """
    )

    stmts.append(
        """
        CREATE OR REPLACE FUNCTION fn_ah_p2_stage_emit(
          p_bump_acl BOOLEAN,
          p_space_id TEXT,
          p_entity_type VARCHAR(32),
          p_entity_id TEXT,
          p_session_id TEXT,
          p_recipient_user_id TEXT,
          p_worker_id TEXT,
          p_aux_scope_id TEXT,
          p_scope_kind VARCHAR(36),
          p_scope_json TEXT,
          p_op VARCHAR(24)
        ) RETURNS VOID LANGUAGE plpgsql AS $$
        BEGIN
          IF p_space_id IS NULL OR p_space_id = '' THEN
            RETURN;
          END IF;
          INSERT INTO space_changelog_tx_stage (
            txid, bump_acl, space_id, entity_type, entity_id,
            session_id, recipient_user_id, worker_id, aux_scope_id,
            scope_kind, scope_json, op, created_at
          ) VALUES (
            txid_current(), p_bump_acl, p_space_id, p_entity_type, p_entity_id,
            p_session_id, p_recipient_user_id, p_worker_id, p_aux_scope_id,
            p_scope_kind, p_scope_json, p_op, now()
          );
        END;
        $$;
        """
    )

    # Shared PG helper computing job descriptor, effective session/root, scope tuple, and 18-field raw identity signature (excluding job_id)
    stmts.append(
        """
        CREATE OR REPLACE FUNCTION fn_ah_p2_compute_job_info(
          p_space_id TEXT,
          p_job_id TEXT,
          p_worker_id TEXT,
          p_kind TEXT,
          p_created_by TEXT,
          p_target_session_id TEXT,
          p_workspace_root TEXT,
          p_payload_json TEXT,
          OUT p_safe BOOLEAN,
          OUT p_handoff BOOLEAN,
          OUT base_action TEXT,
          OUT eff_sid TEXT,
          OUT eff_root TEXT,
          OUT desc_json TEXT,
          OUT sid_col TEXT,
          OUT wid_col TEXT,
          OUT aux_col TEXT,
          OUT skind VARCHAR(36),
          OUT sjson TEXT,
          OUT id_sig_no_jobid TEXT
        ) LANGUAGE plpgsql STABLE AS $$
        DECLARE
          j_orig JSON;
          v_tsid JSON;
          v_sid JSON;
          v_src JSON;
          has_src BOOLEAN := FALSE;
          v_root JSON;
          v_ctrl JSON;
          v_extra JSON;
          v_wexec JSON;
          has_wexec BOOLEAN := FALSE;
          v_run JSON;
          v_hauth JSON;
          has_hauth BOOLEAN := FALSE;
          cand_sid JSON;
          cand_exact TEXT;
          cand_r TEXT;
        BEGIN
          p_safe := CASE WHEN p_payload_json IS NULL THEN TRUE ELSE fn_ah_p2_payload_json_nul_safe(p_payload_json) END;
          p_handoff := fn_ah_p2_payload_handoff_truthy(p_payload_json);
          base_action := CASE
            WHEN substr(COALESCE(p_kind, ''), 1, 5) = 'file_' THEN 'file.read'
            WHEN substr(COALESCE(p_kind, ''), 1, 9) = 'provider_' THEN 'worker.manage'
            ELSE 'session.read'
          END;

          IF p_payload_json IS NOT NULL AND p_safe THEN
            j_orig := p_payload_json::json;
            SELECT e.value INTO v_tsid FROM json_each(j_orig) WITH ORDINALITY e(key, value, ord) WHERE e.key = 'target_session_id' ORDER BY e.ord DESC LIMIT 1;
            SELECT e.value INTO v_sid FROM json_each(j_orig) WITH ORDINALITY e(key, value, ord) WHERE e.key = 'session_id' ORDER BY e.ord DESC LIMIT 1;
            SELECT e.value, TRUE INTO v_src, has_src FROM json_each(j_orig) WITH ORDINALITY e(key, value, ord) WHERE e.key = 'source_session_id' ORDER BY e.ord DESC LIMIT 1;
            SELECT e.value INTO v_root FROM json_each(j_orig) WITH ORDINALITY e(key, value, ord) WHERE e.key = 'workspace_root' ORDER BY e.ord DESC LIMIT 1;
            SELECT e.value INTO v_ctrl FROM json_each(j_orig) WITH ORDINALITY e(key, value, ord) WHERE e.key = 'controls' ORDER BY e.ord DESC LIMIT 1;
            IF v_ctrl IS NOT NULL AND json_typeof(v_ctrl) = 'object' THEN
              SELECT e.value INTO v_extra FROM json_each(v_ctrl) WITH ORDINALITY e(key, value, ord) WHERE e.key = 'extra_workspace_dirs' ORDER BY e.ord DESC LIMIT 1;
            END IF;
            SELECT e.value INTO v_wexec FROM json_each(j_orig) WITH ORDINALITY e(key, value, ord) WHERE e.key = 'work_execution' ORDER BY e.ord DESC LIMIT 1;
            IF v_wexec IS NOT NULL AND json_typeof(v_wexec) = 'object' THEN
              has_wexec := TRUE;
              SELECT e.value INTO v_run FROM json_each(v_wexec) WITH ORDINALITY e(key, value, ord) WHERE e.key = 'run_id' ORDER BY e.ord DESC LIMIT 1;
            END IF;
            SELECT e.value, TRUE INTO v_hauth, has_hauth FROM json_each(j_orig) WITH ORDINALITY e(key, value, ord) WHERE e.key = 'handoff_authorization' ORDER BY e.ord DESC LIMIT 1;
          END IF;

          IF p_target_session_id IS NOT NULL AND p_target_session_id <> '' THEN
            eff_sid := p_target_session_id;
          ELSIF p_payload_json IS NOT NULL AND p_safe THEN
            cand_sid := CASE WHEN fn_ah_p2_json_is_truthy(v_tsid) THEN v_tsid ELSE v_sid END;
            IF cand_sid IS NOT NULL AND json_typeof(cand_sid) = 'string' AND fn_ah_p2_py_strip(cand_sid#>>'{}') <> '' THEN
              eff_sid := fn_ah_p2_py_strip(cand_sid#>>'{}');
            END IF;
          END IF;

          IF p_workspace_root IS NOT NULL AND p_workspace_root <> '' THEN
            eff_root := p_workspace_root;
          ELSIF p_payload_json IS NOT NULL AND p_safe THEN
            IF v_root IS NOT NULL AND json_typeof(v_root) = 'string' AND fn_ah_p2_py_strip(v_root#>>'{}') <> '' THEN
              eff_root := fn_ah_p2_py_strip(v_root#>>'{}');
            END IF;
          END IF;

          IF p_safe THEN
            desc_json := json_build_object(
              'job_id', p_job_id,
              'worker_id', p_worker_id,
              'kind', p_kind,
              'created_by', p_created_by,
              'target_session_id', p_target_session_id,
              'workspace_root', p_workspace_root,
              'p_target_sid', v_tsid,
              'p_sid', v_sid,
              'p_source_sid_present', COALESCE(has_src, FALSE),
              'p_source_sid', v_src,
              'p_root', v_root,
              'extra_dirs', v_extra,
              'run_id', v_run,
              'has_work_exec', COALESCE(has_wexec, FALSE),
              'handoff_auth_present', COALESCE(has_hauth, FALSE),
              'handoff_auth', v_hauth
            )::text;
          END IF;

          id_sig_no_jobid := json_build_array(
            p_space_id,
            p_worker_id,
            p_kind,
            p_created_by,
            p_target_session_id,
            p_workspace_root,
            p_safe,
            CASE WHEN p_safe THEN NULL ELSE p_payload_json END,
            v_tsid::text,
            v_sid::text,
            COALESCE(has_src, FALSE),
            v_src::text,
            v_root::text,
            v_extra::text,
            v_run::text,
            COALESCE(has_wexec, FALSE),
            COALESCE(has_hauth, FALSE),
            v_hauth::text
          )::text;

          sid_col := NULL;
          wid_col := NULL;
          aux_col := NULL;

          IF p_worker_id IS NULL OR p_worker_id = '' THEN
            skind := 'notif_none';
            sjson := '["notif_none"]';
          ELSIF p_worker_id = 'open-connector' THEN
            IF p_target_session_id IS NULL OR p_target_session_id = '' THEN
              skind := 'notif_none';
              sjson := '["notif_none"]';
            ELSE
              sid_col := p_target_session_id;
              skind := 'session';
              sjson := '["session_col"]';
            END IF;
          ELSIF p_kind = 'assistant_inference' THEN
            IF p_created_by IS NULL OR p_created_by = '' THEN
              skind := 'notif_none';
              sjson := '["notif_none"]';
            ELSE
              wid_col := p_worker_id;
              aux_col := p_created_by;
              skind := 'job_inference';
              sjson := '["job_inference_cols"]';
            END IF;
          ELSIF p_kind = 'session_fork' AND p_handoff AND (p_created_by IS NULL OR p_created_by = '') THEN
            skind := 'notif_none';
            sjson := '["notif_none"]';
          ELSE
            IF p_safe AND desc_json IS NOT NULL THEN
              cand_exact := json_build_array('job', desc_json::json)::text;
              IF octet_length(cand_exact) <= 4096 THEN
                skind := 'job';
                sjson := cand_exact;
                RETURN;
              END IF;
            END IF;
            IF p_kind = 'session_fork' AND p_handoff THEN
              wid_col := p_worker_id;
              aux_col := p_created_by;
              skind := 'job_approx_creator';
              sjson := '["job_approx_creator_cols"]';
            ELSIF eff_sid IS NOT NULL THEN
              sid_col := eff_sid;
              wid_col := p_worker_id;
              aux_col := base_action;
              skind := 'job_approx_session';
              sjson := '["job_approx_session_cols"]';
            ELSIF eff_root IS NOT NULL THEN
              cand_r := json_build_array(eff_root)::text;
              IF octet_length(cand_r) <= 3980 THEN
                wid_col := p_worker_id;
                aux_col := base_action;
                skind := 'job_approx_root';
                sjson := cand_r;
              ELSE
                wid_col := p_worker_id;
                aux_col := base_action;
                skind := 'job_approx_worker';
                sjson := '["job_approx_worker_cols"]';
              END IF;
            ELSE
              wid_col := p_worker_id;
              aux_col := base_action;
              skind := 'job_approx_worker';
              sjson := '["job_approx_worker_cols"]';
            END IF;
          END IF;
        END;
        $$;
        """
    )

    stmts.append(
        """
        CREATE OR REPLACE FUNCTION fn_ah_p2_compute_notif_info(
          p_space_id TEXT,
          p_notification_id TEXT,
          p_recipient_user_id TEXT,
          p_session_id TEXT,
          p_source_type TEXT,
          p_source_id TEXT,
          OUT sid_col TEXT,
          OUT rec_col TEXT,
          OUT wid_col TEXT,
          OUT aux_col TEXT,
          OUT skind VARCHAR(36),
          OUT sjson TEXT,
          OUT auth_sig TEXT
        ) LANGUAGE plpgsql STABLE AS $$
        DECLARE
          v_perm_sid TEXT := NULL;
          v_org_pids TEXT := NULL;
          v_org_ok BOOLEAN := FALSE;
          j_rec RECORD;
          j_found BOOLEAN := FALSE;
          ji RECORD;
          v_j_id_sig TEXT := NULL;
          cand_nr TEXT;
          j_org JSON;
        BEGIN
          sid_col := NULL;
          rec_col := NULL;
          wid_col := NULL;
          aux_col := NULL;

          IF p_session_id IS NOT NULL AND p_source_type = 'permission' AND NULLIF(p_source_id, '') IS NOT NULL THEN
            SELECT ap.session_id INTO v_perm_sid
            FROM agent_permissions ap
            WHERE ap.space_id = p_space_id AND ap.permission_id = p_source_id
            LIMIT 1;
          ELSIF p_session_id IS NOT NULL AND p_source_type = 'job' AND NULLIF(p_source_id, '') IS NOT NULL THEN
            SELECT j.job_id, j.worker_id, j.kind, j.created_by, j.target_session_id, j.workspace_root, j.payload_json
            INTO j_rec
            FROM jobs j
            WHERE j.space_id = p_space_id AND j.job_id = p_source_id
            LIMIT 1;
            IF FOUND THEN
              j_found := TRUE;
              SELECT * INTO ji FROM fn_ah_p2_compute_job_info(
                p_space_id, j_rec.job_id, j_rec.worker_id, j_rec.kind, j_rec.created_by,
                j_rec.target_session_id, j_rec.workspace_root, j_rec.payload_json
              );
              v_j_id_sig := ji.id_sig_no_jobid;
            END IF;
          ELSIF p_session_id IS NULL AND p_source_type = 'organization_objective' AND NULLIF(p_source_id, '') IS NOT NULL THEN
            SELECT o.project_ids_json INTO v_org_pids
            FROM organization_objectives o
            WHERE o.space_id = p_space_id AND o.id = p_source_id
            LIMIT 1;
          ELSIF p_session_id IS NULL AND p_source_type = 'organization_responsibility' AND NULLIF(p_source_id, '') IS NOT NULL THEN
            SELECT r.project_ids_json INTO v_org_pids
            FROM organization_responsibilities r
            WHERE r.space_id = p_space_id AND r.id = p_source_id
            LIMIT 1;
          END IF;

          IF v_org_pids IS NOT NULL THEN
            BEGIN
              j_org := v_org_pids::json;
              IF json_typeof(j_org) = 'array' AND json_array_length(j_org) > 0 THEN
                v_org_ok := TRUE;
              END IF;
            EXCEPTION WHEN OTHERS THEN
              v_org_ok := FALSE;
            END;
          END IF;

          auth_sig := json_build_array(
            p_space_id,
            p_notification_id,
            p_recipient_user_id,
            p_session_id,
            p_source_type,
            p_source_id,
            v_perm_sid,
            v_org_ok,
            v_org_pids,
            j_found,
            v_j_id_sig
          )::text;

          IF p_recipient_user_id IS NULL OR p_recipient_user_id = '' THEN
            skind := 'notif_none';
            sjson := '["notif_none"]';
            RETURN;
          END IF;

          IF p_session_id IS NOT NULL THEN
            IF p_source_type = 'permission' THEN
              IF v_perm_sid IS NOT NULL THEN
                rec_col := p_recipient_user_id;
                sid_col := p_session_id;
                aux_col := v_perm_sid;
                skind := 'notif_perm';
                sjson := '["notif_perm_cols"]';
              ELSE
                skind := 'notif_none';
                sjson := '["notif_none"]';
              END IF;
            ELSIF p_source_type = 'job' THEN
              IF NULLIF(p_source_id, '') IS NULL OR NOT j_found THEN
                rec_col := p_recipient_user_id;
                sid_col := p_session_id;
                skind := 'notif_job_none';
                sjson := '["notif_job_none_cols"]';
              ELSIF j_rec.worker_id IS NULL OR j_rec.worker_id = '' THEN
                skind := 'notif_none';
                sjson := '["notif_none"]';
              ELSIF j_rec.worker_id = 'open-connector' THEN
                IF j_rec.target_session_id IS NULL OR j_rec.target_session_id = '' THEN
                  skind := 'notif_none';
                  sjson := '["notif_none"]';
                ELSE
                  rec_col := p_recipient_user_id;
                  sid_col := p_session_id;
                  aux_col := j_rec.target_session_id;
                  skind := 'notif_session';
                  sjson := '["notif_session_cols"]';
                END IF;
              ELSIF j_rec.kind = 'assistant_inference' THEN
                IF j_rec.created_by IS NULL OR j_rec.created_by = '' THEN
                  skind := 'notif_none';
                  sjson := '["notif_none"]';
                ELSE
                  rec_col := p_recipient_user_id;
                  sid_col := p_session_id;
                  aux_col := j_rec.created_by;
                  wid_col := j_rec.worker_id;
                  skind := 'notif_job_inference';
                  sjson := '["notif_job_inference_cols"]';
                END IF;
              ELSIF j_rec.kind = 'session_fork' AND ji.p_handoff AND (j_rec.created_by IS NULL OR j_rec.created_by = '') THEN
                skind := 'notif_none';
                sjson := '["notif_none"]';
              ELSIF ji.p_safe AND ji.desc_json IS NOT NULL AND octet_length(ji.desc_json) <= 3930 THEN
                rec_col := p_recipient_user_id;
                sid_col := p_session_id;
                skind := 'notif_job';
                sjson := ji.desc_json;
              ELSIF j_rec.kind = 'session_fork' AND ji.p_handoff THEN
                rec_col := p_recipient_user_id;
                sid_col := p_session_id;
                aux_col := j_rec.created_by;
                wid_col := j_rec.worker_id;
                skind := 'notif_job_approx_creator';
                sjson := '["notif_job_approx_creator_cols"]';
              ELSIF ji.eff_sid IS NOT NULL THEN
                rec_col := p_recipient_user_id;
                sid_col := p_session_id;
                aux_col := ji.eff_sid;
                wid_col := j_rec.worker_id;
                skind := 'notif_job_approx_session';
                sjson := json_build_array('notif_job_approx_session_cols', ji.base_action)::text;
              ELSIF ji.eff_root IS NOT NULL THEN
                cand_nr := json_build_array(ji.eff_root)::text;
                IF octet_length(cand_nr) <= 3840 THEN
                  rec_col := p_recipient_user_id;
                  sid_col := p_session_id;
                  wid_col := j_rec.worker_id;
                  aux_col := ji.base_action;
                  skind := 'notif_job_approx_root';
                  sjson := cand_nr;
                ELSE
                  rec_col := p_recipient_user_id;
                  sid_col := p_session_id;
                  wid_col := j_rec.worker_id;
                  aux_col := ji.base_action;
                  skind := 'notif_job_approx_worker';
                  sjson := '["notif_job_approx_worker_cols"]';
                END IF;
              ELSE
                rec_col := p_recipient_user_id;
                sid_col := p_session_id;
                wid_col := j_rec.worker_id;
                aux_col := ji.base_action;
                skind := 'notif_job_approx_worker';
                sjson := '["notif_job_approx_worker_cols"]';
              END IF;
            ELSE
              rec_col := p_recipient_user_id;
              sid_col := p_session_id;
              aux_col := CASE WHEN p_source_type = 'session' THEN COALESCE(NULLIF(p_source_id, ''), p_session_id) ELSE p_session_id END;
              skind := 'notif_session';
              sjson := '["notif_session_cols"]';
            END IF;
          ELSE
            IF v_org_ok THEN
              rec_col := p_recipient_user_id;
              aux_col := v_org_pids;
              skind := 'notif_org';
              sjson := json_build_array('notif_org_cols', p_source_type)::text;
            ELSE
              skind := 'notif_none';
              sjson := '["notif_none"]';
            END IF;
          END IF;
        END;
        $$;
        """
    )

    # 3. Deferred commit-time stage flush function
    stmts.append(
        """
        CREATE OR REPLACE FUNCTION fn_ah_changelog_stage_flush() RETURNS TRIGGER LANGUAGE plpgsql AS $$
        DECLARE
          rec RECORD;
          v_seq BIGINT;
        BEGIN
          IF NOT EXISTS (SELECT 1 FROM space_changelog_tx_stage WHERE txid = txid_current()) THEN
            RETURN NULL;
          END IF;
          PERFORM pg_advisory_xact_lock(2147483001, 1);
          FOR rec IN
            SELECT * FROM space_changelog_tx_stage
            WHERE txid = txid_current()
            ORDER BY stage_seq ASC
          LOOP
            INSERT INTO space_changelog (
              space_id, entity_type, entity_id, session_id, recipient_user_id, worker_id, aux_scope_id,
              scope_kind, scope_json, op, created_at
            ) VALUES (
              rec.space_id, rec.entity_type, rec.entity_id, rec.session_id, rec.recipient_user_id, rec.worker_id, rec.aux_scope_id,
              rec.scope_kind, rec.scope_json, rec.op, (rec.created_at AT TIME ZONE 'UTC')
            ) RETURNING seq INTO v_seq;

            INSERT INTO space_acl_state (
              space_id, acl_epoch, head_seq, pruned_through_seq, watermark_gc_floor_seq, updated_at
            ) VALUES (
              rec.space_id,
              CASE WHEN rec.bump_acl THEN 2 ELSE 1 END,
              v_seq,
              0,
              0,
              (rec.created_at AT TIME ZONE 'UTC')
            )
            ON CONFLICT (space_id) DO UPDATE SET
              acl_epoch = space_acl_state.acl_epoch + (CASE WHEN rec.bump_acl THEN 1 ELSE 0 END),
              head_seq = GREATEST(space_acl_state.head_seq, EXCLUDED.head_seq),
              updated_at = EXCLUDED.updated_at;
          END LOOP;
          DELETE FROM space_changelog_tx_stage WHERE txid = txid_current();
          RETURN NULL;
        END;
        $$;
        """
    )

    # 4. 14 per-table PG trigger functions
    # 4.1 agent_sessions
    stmts.append(
        f"""
        CREATE OR REPLACE FUNCTION fn_ah_p2_agent_sessions() RETURNS TRIGGER LANGUAGE plpgsql AS $$
        -- {PHASE2_DDL_MARKER}
        DECLARE
          v_op VARCHAR(24);
        BEGIN
          IF TG_OP = 'INSERT' THEN
            PERFORM fn_ah_p2_stage_emit(TRUE, NEW.space_id, 'session', NEW.session_id, NEW.session_id, NULL, NULL, NULL, 'session', '["session_col"]', 'upsert');
            RETURN NEW;
          ELSIF TG_OP = 'DELETE' THEN
            PERFORM fn_ah_p2_stage_emit(TRUE, OLD.space_id, 'session', OLD.session_id, OLD.session_id, NULL, NULL, NULL, 'session', '["session_col"]', 'delete');
            RETURN OLD;
          ELSE
            IF (OLD.space_id, OLD.session_id, OLD.worker_id, OLD.workspace_root, OLD.mode, OLD.session_role, OLD.parent_session_id)
               IS DISTINCT FROM
               (NEW.space_id, NEW.session_id, NEW.worker_id, NEW.workspace_root, NEW.mode, NEW.session_role, NEW.parent_session_id) THEN
              IF (OLD.space_id, OLD.session_id) IS DISTINCT FROM (NEW.space_id, NEW.session_id) THEN
                PERFORM fn_ah_p2_stage_emit(TRUE, OLD.space_id, 'session', OLD.session_id, OLD.session_id, NULL, NULL, NULL, 'session', '["session_col"]', 'delete');
              END IF;
              PERFORM fn_ah_p2_stage_emit(TRUE, NEW.space_id, 'session', NEW.session_id, NEW.session_id, NULL, NULL, NULL, 'session', '["session_col"]', 'upsert');
            ELSIF (
              OLD.backend, OLD.project_name, OLD.namespace, OLD.runtime_session_ref, OLD.subagent_role,
              OLD.status, OLD.execution_status, OLD.execution_status_source, OLD.execution_status_seq,
              OLD.execution_status_observed_at, OLD.attention_status, OLD.attention_reason,
              OLD.attention_revision, OLD.attention_changed_at, OLD.title, OLD.display_title,
              OLD.custom_title, OLD.heuristic_title, OLD.llm_title, OLD.activity_summary,
              OLD.last_message, OLD.last_activity_at, OLD.last_role, OLD.controls_json,
              OLD.runtime_metadata_json, OLD.metadata_json, OLD.archived_at, OLD.updated_at
            ) IS DISTINCT FROM (
              NEW.backend, NEW.project_name, NEW.namespace, NEW.runtime_session_ref, NEW.subagent_role,
              NEW.status, NEW.execution_status, NEW.execution_status_source, NEW.execution_status_seq,
              NEW.execution_status_observed_at, NEW.attention_status, NEW.attention_reason,
              NEW.attention_revision, NEW.attention_changed_at, NEW.title, NEW.display_title,
              NEW.custom_title, NEW.heuristic_title, NEW.llm_title, NEW.activity_summary,
              NEW.last_message, NEW.last_activity_at, NEW.last_role, NEW.controls_json,
              NEW.runtime_metadata_json, NEW.metadata_json, NEW.archived_at, NEW.updated_at
            ) THEN
              v_op := CASE
                WHEN OLD.archived_at IS NULL AND NEW.archived_at IS NOT NULL THEN 'archive'
                WHEN OLD.archived_at IS NOT NULL AND NEW.archived_at IS NULL THEN 'unarchive'
                ELSE 'upsert'
              END;
              PERFORM fn_ah_p2_stage_emit(FALSE, NEW.space_id, 'session', NEW.session_id, NEW.session_id, NULL, NULL, NULL, 'session', '["session_col"]', v_op);
            END IF;
            RETURN NEW;
          END IF;
        END;
        $$;
        """
    )

    # 4.2 agent_timeline
    stmts.append(
        f"""
        CREATE OR REPLACE FUNCTION fn_ah_p2_agent_timeline() RETURNS TRIGGER LANGUAGE plpgsql AS $$
        -- {PHASE2_DDL_MARKER}
        BEGIN
          IF TG_OP = 'INSERT' THEN
            PERFORM fn_ah_p2_stage_emit(FALSE, NEW.space_id, 'timeline', NEW.id, NEW.session_id, NULL, NULL, NULL, 'session', '["session_col"]', 'upsert');
            RETURN NEW;
          ELSIF TG_OP = 'DELETE' THEN
            PERFORM fn_ah_p2_stage_emit(FALSE, OLD.space_id, 'timeline', OLD.id, OLD.session_id, NULL, NULL, NULL, 'session', '["session_col"]', 'delete');
            RETURN OLD;
          ELSE
            IF (
              OLD.id, OLD.space_id, OLD.session_id, OLD.seq, OLD.item_type, OLD.role, OLD.text,
              OLD.tool_call_id, OLD.tool_name, OLD.status, OLD.payload_json, OLD.created_at, OLD.updated_at
            ) IS DISTINCT FROM (
              NEW.id, NEW.space_id, NEW.session_id, NEW.seq, NEW.item_type, NEW.role, NEW.text,
              NEW.tool_call_id, NEW.tool_name, NEW.status, NEW.payload_json, NEW.created_at, NEW.updated_at
            ) THEN
              IF (OLD.id, OLD.space_id, OLD.session_id) IS DISTINCT FROM (NEW.id, NEW.space_id, NEW.session_id) THEN
                PERFORM fn_ah_p2_stage_emit(FALSE, OLD.space_id, 'timeline', OLD.id, OLD.session_id, NULL, NULL, NULL, 'session', '["session_col"]', 'delete');
              END IF;
              PERFORM fn_ah_p2_stage_emit(FALSE, NEW.space_id, 'timeline', NEW.id, NEW.session_id, NULL, NULL, NULL, 'session', '["session_col"]', 'upsert');
            END IF;
            RETURN NEW;
          END IF;
        END;
        $$;
        """
    )

    # 4.3 agent_permissions
    stmts.append(
        f"""
        CREATE OR REPLACE FUNCTION fn_ah_p2_agent_permissions() RETURNS TRIGGER LANGUAGE plpgsql AS $$
        -- {PHASE2_DDL_MARKER}
        BEGIN
          IF TG_OP = 'INSERT' THEN
            PERFORM fn_ah_p2_stage_emit(FALSE, NEW.space_id, 'permission', NEW.permission_id, NEW.session_id, NULL, NULL, NULL, 'session', '["session_col"]', 'upsert');
            RETURN NEW;
          ELSIF TG_OP = 'DELETE' THEN
            PERFORM fn_ah_p2_stage_emit(FALSE, OLD.space_id, 'permission', OLD.permission_id, OLD.session_id, NULL, NULL, NULL, 'session', '["session_col"]', 'delete');
            RETURN OLD;
          ELSE
            IF (
              OLD.space_id, OLD.permission_id, OLD.session_id, OLD.worker_id, OLD.backend, OLD.kind,
              OLD.title, OLD.description, OLD.detail_json, OLD.actions_json, OLD.status, OLD.response_json,
              OLD.created_at, OLD.resolved_at
            ) IS DISTINCT FROM (
              NEW.space_id, NEW.permission_id, NEW.session_id, NEW.worker_id, NEW.backend, NEW.kind,
              NEW.title, NEW.description, NEW.detail_json, NEW.actions_json, NEW.status, NEW.response_json,
              NEW.created_at, NEW.resolved_at
            ) THEN
              IF (OLD.space_id, OLD.session_id, OLD.permission_id) IS DISTINCT FROM (NEW.space_id, NEW.session_id, NEW.permission_id) THEN
                PERFORM fn_ah_p2_stage_emit(FALSE, OLD.space_id, 'permission', OLD.permission_id, OLD.session_id, NULL, NULL, NULL, 'session', '["session_col"]', 'delete');
              END IF;
              PERFORM fn_ah_p2_stage_emit(FALSE, NEW.space_id, 'permission', NEW.permission_id, NEW.session_id, NULL, NULL, NULL, 'session', '["session_col"]', 'upsert');
            END IF;
            RETURN NEW;
          END IF;
        END;
        $$;
        """
    )

    # 4.4 workers
    stmts.append(
        f"""
        CREATE OR REPLACE FUNCTION fn_ah_p2_workers() RETURNS TRIGGER LANGUAGE plpgsql AS $$
        -- {PHASE2_DDL_MARKER}
        BEGIN
          IF TG_OP = 'INSERT' THEN
            PERFORM fn_ah_p2_stage_emit(TRUE, NEW.space_id, 'worker', NEW.worker_id, NULL, NULL, NEW.worker_id, NULL, 'worker', '["worker_col"]', 'upsert');
            RETURN NEW;
          ELSIF TG_OP = 'DELETE' THEN
            PERFORM fn_ah_p2_stage_emit(TRUE, OLD.space_id, 'worker', OLD.worker_id, NULL, NULL, OLD.worker_id, NULL, 'worker', '["worker_col"]', 'delete');
            RETURN OLD;
          ELSE
            IF (OLD.space_id, OLD.worker_id, OLD.workspace_roots_json, OLD.capabilities_json)
               IS DISTINCT FROM
               (NEW.space_id, NEW.worker_id, NEW.workspace_roots_json, NEW.capabilities_json) THEN
              IF (OLD.space_id, OLD.worker_id) IS DISTINCT FROM (NEW.space_id, NEW.worker_id) THEN
                PERFORM fn_ah_p2_stage_emit(TRUE, OLD.space_id, 'worker', OLD.worker_id, NULL, NULL, OLD.worker_id, NULL, 'worker', '["worker_col"]', 'delete');
              END IF;
              PERFORM fn_ah_p2_stage_emit(TRUE, NEW.space_id, 'worker', NEW.worker_id, NULL, NULL, NEW.worker_id, NULL, 'worker', '["worker_col"]', 'upsert');
            ELSIF (
              OLD.machine_name, OLD.os, OLD.connection_mode, OLD.transport_state, OLD.worker_version,
              OLD.reachable_backends_json, OLD.status, OLD.max_concurrent_jobs,
              OLD.job_poll_interval_seconds, OLD.heartbeat_interval_seconds
            ) IS DISTINCT FROM (
              NEW.machine_name, NEW.os, NEW.connection_mode, NEW.transport_state, NEW.worker_version,
              NEW.reachable_backends_json, NEW.status, NEW.max_concurrent_jobs,
              NEW.job_poll_interval_seconds, NEW.heartbeat_interval_seconds
            ) THEN
              PERFORM fn_ah_p2_stage_emit(FALSE, NEW.space_id, 'worker', NEW.worker_id, NULL, NULL, NEW.worker_id, NULL, 'worker', '["worker_col"]', 'upsert');
            END IF;
            RETURN NEW;
          END IF;
        END;
        $$;
        """
    )

    # 4.5 jobs
    stmts.append(
        f"""
        CREATE OR REPLACE FUNCTION fn_ah_p2_jobs() RETURNS TRIGGER LANGUAGE plpgsql AS $$
        -- {PHASE2_DDL_MARKER}
        DECLARE
          oj RECORD;
          nj RECORD;
          id_diff BOOLEAN;
          scalar_diff BOOLEAN;
          inline_body_diff BOOLEAN;
        BEGIN
          IF TG_OP = 'INSERT' THEN
            SELECT * INTO nj FROM fn_ah_p2_compute_job_info(
              NEW.space_id, NEW.job_id, NEW.worker_id, NEW.kind, NEW.created_by,
              NEW.target_session_id, NEW.workspace_root, NEW.payload_json
            );
            PERFORM fn_ah_p2_stage_emit(FALSE, NEW.space_id, 'job', NEW.job_id, nj.sid_col, NULL, nj.wid_col, nj.aux_col, nj.skind, nj.sjson, 'upsert');
            RETURN NEW;
          ELSIF TG_OP = 'DELETE' THEN
            SELECT * INTO oj FROM fn_ah_p2_compute_job_info(
              OLD.space_id, OLD.job_id, OLD.worker_id, OLD.kind, OLD.created_by,
              OLD.target_session_id, OLD.workspace_root, OLD.payload_json
            );
            PERFORM fn_ah_p2_stage_emit(FALSE, OLD.space_id, 'job', OLD.job_id, oj.sid_col, NULL, oj.wid_col, oj.aux_col, oj.skind, oj.sjson, 'delete');
            RETURN OLD;
          ELSE
            SELECT * INTO oj FROM fn_ah_p2_compute_job_info(
              OLD.space_id, OLD.job_id, OLD.worker_id, OLD.kind, OLD.created_by,
              OLD.target_session_id, OLD.workspace_root, OLD.payload_json
            );
            SELECT * INTO nj FROM fn_ah_p2_compute_job_info(
              NEW.space_id, NEW.job_id, NEW.worker_id, NEW.kind, NEW.created_by,
              NEW.target_session_id, NEW.workspace_root, NEW.payload_json
            );
            id_diff := (OLD.job_id IS DISTINCT FROM NEW.job_id) OR (oj.id_sig_no_jobid IS DISTINCT FROM nj.id_sig_no_jobid);
            scalar_diff := (
              OLD.space_id, OLD.job_id, OLD.kind, OLD.target_session_id, OLD.worker_id, OLD.backend,
              OLD.workspace_root, OLD.namespace, OLD.priority, OLD.status, OLD.created_by,
              OLD.claimed_at, OLD.completed_at, OLD.body_pruned_at, OLD.created_at, OLD.updated_at
            ) IS DISTINCT FROM (
              NEW.space_id, NEW.job_id, NEW.kind, NEW.target_session_id, NEW.worker_id, NEW.backend,
              NEW.workspace_root, NEW.namespace, NEW.priority, NEW.status, NEW.created_by,
              NEW.claimed_at, NEW.completed_at, NEW.body_pruned_at, NEW.created_at, NEW.updated_at
            );
            inline_body_diff := (
              OLD.cold_mask = NEW.cold_mask
              AND OLD.body_version = NEW.body_version
              AND (
                OLD.payload_json IS DISTINCT FROM NEW.payload_json
                OR OLD.result_text IS DISTINCT FROM NEW.result_text
                OR OLD.error_text IS DISTINCT FROM NEW.error_text
              )
            );
            IF scalar_diff OR (OLD.logical_revision IS DISTINCT FROM NEW.logical_revision) OR id_diff OR inline_body_diff THEN
              IF id_diff THEN
                PERFORM fn_ah_p2_stage_emit(FALSE, OLD.space_id, 'job', OLD.job_id, oj.sid_col, NULL, oj.wid_col, oj.aux_col, oj.skind, oj.sjson, 'delete');
              END IF;
              PERFORM fn_ah_p2_stage_emit(FALSE, NEW.space_id, 'job', NEW.job_id, nj.sid_col, NULL, nj.wid_col, nj.aux_col, nj.skind, nj.sjson, 'upsert');
            END IF;
            RETURN NEW;
          END IF;
        END;
        $$;
        """
    )

    # 4.6 notification_records
    stmts.append(
        f"""
        CREATE OR REPLACE FUNCTION fn_ah_p2_notification_records() RETURNS TRIGGER LANGUAGE plpgsql AS $$
        -- {PHASE2_DDL_MARKER}
        DECLARE
          onf RECORD;
          nn RECORD;
          outer_diff BOOLEAN;
          id_diff BOOLEAN;
        BEGIN
          IF TG_OP = 'INSERT' THEN
            SELECT * INTO nn FROM fn_ah_p2_compute_notif_info(
              NEW.space_id, NEW.notification_id, NEW.recipient_user_id, NEW.session_id, NEW.source_type, NEW.source_id
            );
            PERFORM fn_ah_p2_stage_emit(FALSE, NEW.space_id, 'notification', NEW.notification_id, nn.sid_col, nn.rec_col, nn.wid_col, nn.aux_col, nn.skind, nn.sjson, 'upsert');
            RETURN NEW;
          ELSIF TG_OP = 'DELETE' THEN
            SELECT * INTO onf FROM fn_ah_p2_compute_notif_info(
              OLD.space_id, OLD.notification_id, OLD.recipient_user_id, OLD.session_id, OLD.source_type, OLD.source_id
            );
            PERFORM fn_ah_p2_stage_emit(FALSE, OLD.space_id, 'notification', OLD.notification_id, onf.sid_col, onf.rec_col, onf.wid_col, onf.aux_col, onf.skind, onf.sjson, 'delete');
            RETURN OLD;
          ELSE
            SELECT * INTO onf FROM fn_ah_p2_compute_notif_info(
              OLD.space_id, OLD.notification_id, OLD.recipient_user_id, OLD.session_id, OLD.source_type, OLD.source_id
            );
            SELECT * INTO nn FROM fn_ah_p2_compute_notif_info(
              NEW.space_id, NEW.notification_id, NEW.recipient_user_id, NEW.session_id, NEW.source_type, NEW.source_id
            );
            outer_diff := (
              OLD.space_id, OLD.notification_id, OLD.recipient_user_id, OLD.session_id, OLD.notification_type,
              OLD.source_type, OLD.source_id, OLD.title, OLD.body, OLD.severity, OLD.status,
              OLD.created_at, OLD.updated_at, OLD.delivered_at, OLD.read_at, OLD.acknowledged_at, OLD.dismissed_at
            ) IS DISTINCT FROM (
              NEW.space_id, NEW.notification_id, NEW.recipient_user_id, NEW.session_id, NEW.notification_type,
              NEW.source_type, NEW.source_id, NEW.title, NEW.body, NEW.severity, NEW.status,
              NEW.created_at, NEW.updated_at, NEW.delivered_at, NEW.read_at, NEW.acknowledged_at, NEW.dismissed_at
            );
            id_diff := (onf.auth_sig IS DISTINCT FROM nn.auth_sig);
            IF outer_diff OR id_diff THEN
              IF id_diff THEN
                PERFORM fn_ah_p2_stage_emit(FALSE, OLD.space_id, 'notification', OLD.notification_id, onf.sid_col, onf.rec_col, onf.wid_col, onf.aux_col, onf.skind, onf.sjson, 'delete');
              END IF;
              PERFORM fn_ah_p2_stage_emit(FALSE, NEW.space_id, 'notification', NEW.notification_id, nn.sid_col, nn.rec_col, nn.wid_col, nn.aux_col, nn.skind, nn.sjson, 'upsert');
            END IF;
            RETURN NEW;
          END IF;
        END;
        $$;
        """
    )

    # 4.7 session_privacy_tombstones
    stmts.append(
        f"""
        CREATE OR REPLACE FUNCTION fn_ah_p2_session_privacy_tombstones() RETURNS TRIGGER LANGUAGE plpgsql AS $$
        -- {PHASE2_DDL_MARKER}
        BEGIN
          IF TG_OP = 'INSERT' THEN
            PERFORM fn_ah_p2_stage_emit(TRUE, NEW.space_id, 'tombstone', NEW.session_id, NEW.session_id, NULL, NULL, NULL, 'session', '["session_col"]', 'upsert');
            RETURN NEW;
          ELSIF TG_OP = 'DELETE' THEN
            PERFORM fn_ah_p2_stage_emit(TRUE, OLD.space_id, 'tombstone', OLD.session_id, OLD.session_id, NULL, NULL, NULL, 'session', '["session_col"]', 'delete');
            RETURN OLD;
          ELSE
            IF (OLD.space_id, OLD.session_id, OLD.worker_id, OLD.deleted_by, OLD.deleted_at, OLD.mutation_id)
               IS DISTINCT FROM
               (NEW.space_id, NEW.session_id, NEW.worker_id, NEW.deleted_by, NEW.deleted_at, NEW.mutation_id) THEN
              IF (OLD.space_id, OLD.session_id) IS DISTINCT FROM (NEW.space_id, NEW.session_id) THEN
                PERFORM fn_ah_p2_stage_emit(TRUE, OLD.space_id, 'tombstone', OLD.session_id, OLD.session_id, NULL, NULL, NULL, 'session', '["session_col"]', 'delete');
              END IF;
              PERFORM fn_ah_p2_stage_emit(TRUE, NEW.space_id, 'tombstone', NEW.session_id, NEW.session_id, NULL, NULL, NULL, 'session', '["session_col"]', 'upsert');
            END IF;
            RETURN NEW;
          END IF;
        END;
        $$;
        """
    )

    # 4.8 - 4.13: 6 space-scoped ACL tables
    pg_acl_tables: tuple[tuple[str, str, tuple[str, ...]], ...] = (
        ("spaces", "space_id", ("space_id", "mode", "created_by", "archived_at")),
        ("space_memberships", "id", ("space_id", "user_id", "role")),
        ("worker_grants", "worker_grant_id", ("space_id", "worker_id", "user_id", "capabilities_json", "state", "version", "expires_at", "revoked_at")),
        ("project_grants", "project_grant_id", ("space_id", "project_id", "user_id", "capabilities_json", "version", "state", "revoked_at")),
        ("workspace_bindings", "workspace_binding_id", ("space_id", "project_id", "repository_ref_id", "worker_id", "workspace_root", "workspace_root_key", "state", "version")),
        ("work_projects", "project_id", ("space_id", "project_id", "version", "graph_version", "created_by", "archived_at")),
    )
    for tbl, pk_col, watched in pg_acl_tables:
        old_tup = ", ".join(f"OLD.{c}" for c in watched)
        new_tup = ", ".join(f"NEW.{c}" for c in watched)
        stmts.append(
            f"""
            CREATE OR REPLACE FUNCTION fn_ah_p2_{tbl}() RETURNS TRIGGER LANGUAGE plpgsql AS $$
            -- {PHASE2_DDL_MARKER}
            BEGIN
              IF TG_OP = 'INSERT' THEN
                PERFORM fn_ah_p2_stage_emit(TRUE, NEW.space_id, 'acl', NEW.{pk_col}, NULL, NULL, NULL, NULL, 'acl', '["acl"]', 'upsert');
                RETURN NEW;
              ELSIF TG_OP = 'DELETE' THEN
                PERFORM fn_ah_p2_stage_emit(TRUE, OLD.space_id, 'acl', OLD.{pk_col}, NULL, NULL, NULL, NULL, 'acl', '["acl"]', 'delete');
                RETURN OLD;
              ELSE
                IF ({old_tup}) IS DISTINCT FROM ({new_tup}) THEN
                  IF OLD.space_id IS DISTINCT FROM NEW.space_id THEN
                    PERFORM fn_ah_p2_stage_emit(TRUE, OLD.space_id, 'acl', OLD.{pk_col}, NULL, NULL, NULL, NULL, 'acl', '["acl"]', 'delete');
                  END IF;
                  PERFORM fn_ah_p2_stage_emit(TRUE, NEW.space_id, 'acl', NEW.{pk_col}, NULL, NULL, NULL, NULL, 'acl', '["acl"]', 'upsert');
                END IF;
                RETURN NEW;
              END IF;
            END;
            $$;
            """
        )

    # 4.14 users fan-out
    stmts.append(
        f"""
        CREATE OR REPLACE FUNCTION fn_ah_p2_users() RETURNS TRIGGER LANGUAGE plpgsql AS $$
        -- {PHASE2_DDL_MARKER}
        DECLARE
          sp TEXT;
        BEGIN
          IF TG_OP = 'INSERT' THEN
            FOR sp IN
              SELECT DISTINCT space_id FROM space_memberships
              WHERE user_id = NEW.id AND space_id IS NOT NULL AND space_id <> ''
              ORDER BY space_id ASC
            LOOP
              PERFORM fn_ah_p2_stage_emit(TRUE, sp, 'acl', NEW.id, NULL, NULL, NULL, NULL, 'acl', '["acl"]', 'upsert');
            END LOOP;
            RETURN NEW;
          ELSIF TG_OP = 'DELETE' THEN
            FOR sp IN
              SELECT DISTINCT space_id FROM space_memberships
              WHERE user_id = OLD.id AND space_id IS NOT NULL AND space_id <> ''
              ORDER BY space_id ASC
            LOOP
              PERFORM fn_ah_p2_stage_emit(TRUE, sp, 'acl', OLD.id, NULL, NULL, NULL, NULL, 'acl', '["acl"]', 'delete');
            END LOOP;
            RETURN OLD;
          ELSE
            IF (OLD.is_active, OLD.role, OLD.id) IS DISTINCT FROM (NEW.is_active, NEW.role, NEW.id) THEN
              FOR sp IN
                SELECT DISTINCT space_id FROM space_memberships
                WHERE user_id IN (OLD.id, NEW.id) AND space_id IS NOT NULL AND space_id <> ''
                ORDER BY space_id ASC
              LOOP
                PERFORM fn_ah_p2_stage_emit(TRUE, sp, 'acl', NEW.id, NULL, NULL, NULL, NULL, 'acl', '["acl"]', 'upsert');
              END LOOP;
            END IF;
            RETURN NEW;
          END IF;
        END;
        $$;
        """
    )

    # 5. Drop & recreate 42 source triggers + 1 deferred flush constraint trigger
    for spec in PHASE2_TRIGGER_MANIFEST:
        op_kw = spec.op_name.upper()
        stmts.append(f"DROP TRIGGER IF EXISTS {spec.trigger_name} ON {spec.table_name};")
        stmts.append(
            f"CREATE TRIGGER {spec.trigger_name} AFTER {op_kw} ON {spec.table_name} "
            f"FOR EACH ROW EXECUTE FUNCTION {spec.pg_fn_name}();"
        )

    stmts.append(f"DROP TRIGGER IF EXISTS {PG_STAGE_FLUSH_TRIGGER_NAME} ON {PG_STAGE_TABLE_NAME};")
    stmts.append(
        f"CREATE CONSTRAINT TRIGGER {PG_STAGE_FLUSH_TRIGGER_NAME} "
        f"AFTER INSERT ON {PG_STAGE_TABLE_NAME} "
        f"DEFERRABLE INITIALLY DEFERRED "
        f"FOR EACH ROW EXECUTE FUNCTION {PG_STAGE_FLUSH_FN_NAME}();"
    )

    return stmts


def _invalidate_sync_caches_lazy() -> None:
    notify_local_sync_cache_invalidation()
    try:
        from app.core.space_changelog import clear_phase2_sync_caches

        clear_phase2_sync_caches()
    except Exception:
        pass


def install_phase2_triggers(connection: Connection) -> None:
    """Idempotently install all 42 Phase 2 source triggers (and PG deferred flush stage) on `connection`."""
    dialect = connection.dialect.name
    if dialect == "sqlite":
        existing_rows = connection.execute(
            text("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'")
        ).all()
        existing_sql = {str(r[0]): str(r[1] or "") for r in existing_rows}
        desired = _build_sqlite_triggers()
        # Idempotent fast path: 0 DDL / 0 page writes on second boot!
        if all(
            tname in existing_sql and PHASE2_DDL_MARKER in existing_sql[tname]
            for tname, _ in desired
        ):
            return
        for tname, create_sql in desired:
            if tname in existing_sql and PHASE2_DDL_MARKER in existing_sql[tname]:
                continue
            connection.exec_driver_sql(f"DROP TRIGGER IF EXISTS {tname}")
            connection.exec_driver_sql(create_sql)
        _invalidate_sync_caches_lazy()
        return

    if dialect == "postgresql":
        if has_phase2_changelog_schema(connection):
            return
        for stmt in _build_postgres_ddl_statements():
            connection.exec_driver_sql(stmt)
        _invalidate_sync_caches_lazy()
        return


def uninstall_phase2_triggers(connection: Connection) -> None:
    """Remove Phase 2 triggers (and PG staging table/functions) during downgrade."""
    dialect = connection.dialect.name
    if dialect == "sqlite":
        for spec in PHASE2_TRIGGER_MANIFEST:
            connection.exec_driver_sql(f"DROP TRIGGER IF EXISTS {spec.trigger_name}")
        _invalidate_sync_caches_lazy()
        return

    if dialect == "postgresql":
        for spec in PHASE2_TRIGGER_MANIFEST:
            connection.exec_driver_sql(f"DROP TRIGGER IF EXISTS {spec.trigger_name} ON {spec.table_name}")
        connection.exec_driver_sql(
            f"DROP TRIGGER IF EXISTS {PG_STAGE_FLUSH_TRIGGER_NAME} ON {PG_STAGE_TABLE_NAME}"
        )
        connection.exec_driver_sql(f"DROP TABLE IF EXISTS {PG_STAGE_TABLE_NAME}")
        for tbl in PHASE2_SOURCE_TABLES:
            connection.exec_driver_sql(f"DROP FUNCTION IF EXISTS fn_ah_p2_{tbl}()")
        for helper_fn in (
            PG_STAGE_FLUSH_FN_NAME,
            "fn_ah_p2_compute_notif_info",
            "fn_ah_p2_compute_job_info",
            "fn_ah_p2_stage_emit",
            "fn_ah_p2_payload_handoff_truthy",
            "fn_ah_p2_json_is_truthy",
            "fn_ah_p2_payload_json_nul_safe",
            "fn_ah_p2_scan_json",
            "fn_ah_p2_raw_json_num_truthy",
            "fn_ah_p2_py_strip",
        ):
            connection.exec_driver_sql(f"DROP FUNCTION IF EXISTS {helper_fn} CASCADE")
        _invalidate_sync_caches_lazy()
