"""Phase 2 Contract C3 cold/hot job body split, drain fence, reverse inlining, and Contract C1.1 changelog pruning."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
from threading import Lock
import time
from typing import Any, Literal
from uuid import uuid4
from weakref import WeakKeyDictionary

from sqlalchemy import delete, inspect as sa_inspect, select, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.json import dumps_json, loads_json
from app.core.phase2_ddl import (
    JOBS_COLD_SPLIT_MODE_SETTING,
    PG_CHANGELOG_ADVISORY_LOCK,
    PG_COLD_SPLIT_ADVISORY_LOCK,
    ensure_sync_system_settings,
    has_phase2_changelog_schema,
)
from app.models import Job, JobBlob, new_id, utcnow

COLD_MASK_PAYLOAD = 1
COLD_MASK_RESULT = 2
COLD_MASK_ERROR = 4
COLD_SPLIT_THRESHOLD_BYTES = 4096
BACKFILL_SINGLE_ROW_MAX_BYTES = 128 * 1024 * 1024

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\[(?:\d{1,3}(?:;\d{1,3})*)m")
_FILE_BODY_FIELDS = frozenset({"content", "data_base64", "text"})
_BULKY_HOT_STRIP_KEYS = ("handoff_context", "messages", "tools", "task_workspace")
_AUTH_PRESERVE_TOP_KEYS = (
    "target_session_id",
    "session_id",
    "source_session_id",
    "workspace_root",
    "handoff_authorization",
)

_SCHEMA_CACHE_LOCK = Lock()
_JOB_BLOBS_SCHEMA_CACHE: WeakKeyDictionary[Engine, bool] = WeakKeyDictionary()
_BACKFILL_CURSOR_LOCK = Lock()
_BACKFILL_CURSORS: WeakKeyDictionary[Engine, str] = WeakKeyDictionary()


class _UnsetType:
    __slots__ = ()

    def __repr__(self) -> str:
        return "UNSET"


UNSET = _UnsetType()


def sha256_utf8_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def tagged_nullable_sha256(value: str | None) -> str:
    if value is None:
        return "NULL"
    return f"STR:{sha256_utf8_hex(value)}"


def _utf8_byte_len(value: str | None) -> int:
    if not value:
        return 0
    return len(value.encode("utf-8", "surrogatepass"))


def _strip_ansi(value: str) -> str:
    if not value or "[" not in value:
        return value
    return _ANSI_ESCAPE_RE.sub("", value)


def compact_job_error_preview(value: str, limit: int = 400) -> str:
    compacted = " ".join(_strip_ansi(value).split())
    return f"{compacted[: limit - 3]}..." if len(compacted) > limit else compacted


def build_hot_job_error_text(full_error: str | None) -> str | None:
    if full_error is None:
        return None
    preview = compact_job_error_preview(full_error, 400)
    if preview:
        return preview
    return " " if full_error else ""


def _resolve_engine_and_conn(
    db_or_conn: Session | Connection | Engine,
) -> tuple[Engine | None, Connection | None]:
    if isinstance(db_or_conn, Engine):
        return db_or_conn, None
    if isinstance(db_or_conn, Connection):
        return db_or_conn.engine, db_or_conn
    bind = db_or_conn.get_bind()
    if isinstance(bind, Connection):
        return bind.engine, db_or_conn.connection()
    if isinstance(bind, Engine):
        return bind, db_or_conn.connection()
    return None, None


def has_job_blobs_schema(db_or_conn: Session | Connection | Engine) -> bool:
    """Zero-DML dual-dialect probe checking `job_blobs` table and `jobs` Phase 2 columns."""
    engine, conn = _resolve_engine_and_conn(db_or_conn)
    if engine is not None:
        with _SCHEMA_CACHE_LOCK:
            if _JOB_BLOBS_SCHEMA_CACHE.get(engine) is True:
                return True
    try:
        if conn is not None:
            present = _probe_job_blobs_schema_conn(conn)
        elif engine is not None:
            with engine.connect() as read_conn:
                present = _probe_job_blobs_schema_conn(read_conn)
        else:
            present = False
    except Exception:
        present = False
    if present and engine is not None:
        with _SCHEMA_CACHE_LOCK:
            _JOB_BLOBS_SCHEMA_CACHE[engine] = True
    return present


def _probe_job_blobs_schema_conn(conn: Connection) -> bool:
    dialect = conn.dialect.name
    if dialect == "sqlite":
        tbl = conn.execute(
            text("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'job_blobs'")
        ).first()
        if tbl is None:
            return False
        cols = {str(r[1]) for r in conn.execute(text("PRAGMA table_info('jobs')")).all()}
        return {"cold_mask", "body_version", "logical_revision", "body_pruned_at"}.issubset(cols)
    if dialect == "postgresql":
        tbl = conn.execute(
            text(
                "SELECT 1 FROM pg_class cls "
                "JOIN pg_namespace ns ON ns.oid = cls.relnamespace "
                "WHERE ns.nspname = current_schema() AND cls.relname = 'job_blobs' AND cls.relkind = 'r'"
            )
        ).first()
        if tbl is None:
            return False
        cols = {
            str(r[0])
            for r in conn.execute(
                text(
                    "SELECT att.attname FROM pg_attribute att "
                    "JOIN pg_class cls ON cls.oid = att.attrelid "
                    "JOIN pg_namespace ns ON ns.oid = cls.relnamespace "
                    "WHERE ns.nspname = current_schema() AND cls.relname = 'jobs' "
                    "AND att.attnum > 0 AND NOT att.attisdropped"
                )
            ).all()
        }
        return {"cold_mask", "body_version", "logical_revision", "body_pruned_at"}.issubset(cols)
    return False


def _sqlite_conn_is_read_only(conn: Connection) -> bool:
    if conn.dialect.name != "sqlite":
        return False
    try:
        qo = conn.execute(text("PRAGMA query_only")).first()
        if qo is not None and int(qo[0] or 0) == 1:
            return True
    except Exception:
        return True
    return False


# ============================================================================
# Safe JSON scanning & lossless hot payload projection
# ============================================================================

def _reject_non_finite_json_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant rejected: {token}")


def _check_json_container_depth_and_ints(raw: str, *, max_depth: int = 64, max_int_digits: int = 4300) -> bool:
    """Quote-aware scan matching `phase2_ddl.py` container depth <= 64 and integer digits <= 4300."""
    n = len(raw)
    i = 0
    in_str = False
    depth = 0
    check_ints = n > max_int_digits
    num_start = -1
    num_is_float = False

    while i < n:
        ch = raw[i]
        if in_str:
            if ch == "\\":
                if i + 5 < n and raw[i + 1] in ("u", "U"):
                    hex_part = raw[i + 2 : i + 6]
                    if hex_part == "0000":
                        return False
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue

        if check_ints:
            if ch in "0123456789+-.eE":
                if num_start < 0:
                    num_start = i
                    num_is_float = ch in ".eE"
                elif ch in ".eE":
                    num_is_float = True
            elif num_start >= 0:
                if not num_is_float:
                    tok = raw[num_start:i].lstrip("+-")
                    if len(tok) > max_int_digits and tok.isdigit():
                        return False
                num_start = -1
                num_is_float = False

        if ch == '"':
            in_str = True
        elif ch == "{" or ch == "[":
            depth += 1
            if depth > max_depth:
                return False
        elif ch == "}" or ch == "]":
            if depth > 0:
                depth -= 1
        i += 1

    if check_ints and num_start >= 0 and not num_is_float:
        tok = raw[num_start:].lstrip("+-")
        if len(tok) > max_int_digits and tok.isdigit():
            return False
    return not in_str


def _contains_nul_or_surrogate_in_parsed(value: Any) -> bool:
    stack: list[Any] = [value]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            if "\x00" in cur:
                return True
            for ch in cur:
                cp = ord(ch)
                if 0xD800 <= cp <= 0xDFFF:
                    return True
        elif isinstance(cur, dict):
            for k, v in cur.items():
                stack.append(k)
                stack.append(v)
        elif isinstance(cur, list):
            stack.extend(cur)
    return False


def _parse_safe_payload_object(raw_payload_json: str | None) -> dict[str, Any] | None:
    """Returns parsed `dict` iff `raw_payload_json` satisfies BOTH SQLite & PG `payload_json_nul_safe`."""
    if not raw_payload_json or not isinstance(raw_payload_json, str):
        return None
    if "\x00" in raw_payload_json:
        return None
    for ch in raw_payload_json:
        cp = ord(ch)
        if 0xD800 <= cp <= 0xDFFF:
            return None
    if not _check_json_container_depth_and_ints(raw_payload_json):
        return None
    try:
        parsed = json.loads(raw_payload_json, parse_constant=_reject_non_finite_json_constant)
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    if _contains_nul_or_surrogate_in_parsed(parsed):
        return None
    return parsed


def _scan_json_value_end(doc: str, pos: int) -> int:
    """Given index `pos` at the start of a valid JSON value in `doc`, returns the exclusive end index."""
    n = len(doc)
    while pos < n and doc[pos] in " \t\r\n":
        pos += 1
    if pos >= n:
        return n
    first = doc[pos]
    if first == '"':
        i = pos + 1
        while i < n:
            if doc[i] == "\\":
                i += 2
                continue
            if doc[i] == '"':
                return i + 1
            i += 1
        return n
    if first in "{[":
        depth = 0
        in_str = False
        i = pos
        while i < n:
            ch = doc[i]
            if in_str:
                if ch == "\\":
                    i += 2
                    continue
                if ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch in "{[":
                    depth += 1
                elif ch in "}]":
                    depth -= 1
                    if depth == 0:
                        return i + 1
            i += 1
        return n
    i = pos
    while i < n and doc[i] not in " \t\r\n,}]":
        i += 1
    return i


def _extract_object_raw_member_tokens(obj_doc: str) -> tuple[dict[str, str], bool]:
    """Returns `(last_raw_value_by_key, has_duplicate_keys)` for top-level members of a valid JSON object."""
    n = len(obj_doc)
    i = 0
    while i < n and obj_doc[i] in " \t\r\n":
        i += 1
    if i >= n or obj_doc[i] != "{":
        return {}, False
    i += 1
    members: dict[str, str] = {}
    has_dups = False
    while i < n:
        while i < n and obj_doc[i] in " \t\r\n,":
            i += 1
        if i >= n or obj_doc[i] == "}":
            break
        if obj_doc[i] != '"':
            break
        key_end = _scan_json_value_end(obj_doc, i)
        key = json.loads(obj_doc[i:key_end])
        i = key_end
        while i < n and obj_doc[i] in " \t\r\n":
            i += 1
        if i >= n or obj_doc[i] != ":":
            break
        i += 1
        while i < n and obj_doc[i] in " \t\r\n":
            i += 1
        val_start = i
        val_end = _scan_json_value_end(obj_doc, val_start)
        raw_val = obj_doc[val_start:val_end]
        if key in members:
            has_dups = True
        members[key] = raw_val
        i = val_end
    return members, has_dups


def _extract_auth_raw_signature(doc: str) -> tuple[Any, ...]:
    """Computes the exact raw JSON token tuple compared by PG `fn_ah_p2_compute_job_info` & SQLite `j_id_diff_expr`."""
    top_tokens, _ = _extract_object_raw_member_tokens(doc)
    ctrl_raw = top_tokens.get("controls")
    extra_raw = None
    if ctrl_raw is not None and ctrl_raw.lstrip().startswith("{"):
        ctrl_members, _ = _extract_object_raw_member_tokens(ctrl_raw)
        extra_raw = ctrl_members.get("extra_workspace_dirs")

    wexec_raw = top_tokens.get("work_execution")
    has_wexec = bool(wexec_raw is not None and wexec_raw.lstrip().startswith("{"))
    run_raw = None
    if has_wexec and wexec_raw is not None:
        wexec_members, _ = _extract_object_raw_member_tokens(wexec_raw)
        run_raw = wexec_members.get("run_id")

    return (
        top_tokens.get("target_session_id"),
        top_tokens.get("session_id"),
        "source_session_id" in top_tokens,
        top_tokens.get("source_session_id"),
        top_tokens.get("workspace_root"),
        extra_raw,
        run_raw,
        has_wexec,
        "handoff_authorization" in top_tokens,
        top_tokens.get("handoff_authorization"),
    )


def _replace_raw_member_in_compact_object(obj_json: str, key: str, exact_raw_val: str) -> str:
    """Replaces the raw value token of `key` in a compact JSON object while preserving exact token whitespace/escapes."""
    n = len(obj_json)
    i = 0
    while i < n and obj_json[i] in " \t\r\n":
        i += 1
    if i >= n or obj_json[i] != "{":
        return obj_json
    i += 1
    while i < n:
        while i < n and obj_json[i] in " \t\r\n,":
            i += 1
        if i >= n or obj_json[i] == "}":
            break
        if obj_json[i] != '"':
            break
        key_end = _scan_json_value_end(obj_json, i)
        cur_key = json.loads(obj_json[i:key_end])
        i = key_end
        while i < n and obj_json[i] in " \t\r\n":
            i += 1
        if i >= n or obj_json[i] != ":":
            break
        i += 1
        while i < n and obj_json[i] in " \t\r\n":
            i += 1
        val_start = i
        val_end = _scan_json_value_end(obj_json, val_start)
        if cur_key == key:
            return obj_json[:val_start] + exact_raw_val + obj_json[val_end:]
        i = val_end
    return obj_json


def _strip_data_base64_recursive(value: Any) -> Any:
    if isinstance(value, list):
        return [_strip_data_base64_recursive(item) for item in value]
    if isinstance(value, dict):
        return {
            k: _strip_data_base64_recursive(v)
            for k, v in value.items()
            if k != "data_base64"
        }
    return value


def _strip_file_body_fields_without_expired_marker(value: Any) -> tuple[Any, bool]:
    if isinstance(value, list):
        items = []
        any_changed = False
        for item in value:
            sub, ch = _strip_file_body_fields_without_expired_marker(item)
            any_changed = any_changed or ch
            items.append(sub)
        return items, any_changed
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        any_changed = False
        for k, v in value.items():
            if k in _FILE_BODY_FIELDS:
                any_changed = True
                continue
            sub, ch = _strip_file_body_fields_without_expired_marker(v)
            any_changed = any_changed or ch
            out[k] = sub
        return out, any_changed
    return value, False


def build_hot_job_payload_json(kind: str | None, raw_payload_json: str | None) -> str:
    """Builds lossless hot `jobs.payload_json` preserving attachment metadata, file metadata, and exact auth identity."""
    if not raw_payload_json:
        return "{}"
    parsed = _parse_safe_payload_object(raw_payload_json)
    if parsed is None:
        return raw_payload_json

    normalized_kind = (kind or "").strip()
    if normalized_kind.startswith("file_"):
        hot_obj, stripped_file_body = _strip_file_body_fields_without_expired_marker(parsed)
        if stripped_file_body and isinstance(hot_obj, dict) and "body_expired" not in hot_obj:
            hot_obj["_cold_has_file_body"] = True
    else:
        hot_obj = _strip_data_base64_recursive(parsed)
        candidate = dumps_json(hot_obj)
        if _utf8_byte_len(candidate) > COLD_SPLIT_THRESHOLD_BYTES:
            hot_obj = {k: v for k, v in hot_obj.items() if k not in _BULKY_HOT_STRIP_KEYS}

    if not isinstance(hot_obj, dict):
        return "{}"

    hot_json = dumps_json(hot_obj)

    # Preserve exact raw JSON tokens on the 7 auth keys so PG `::json` & SQLite `raw_job_auth_identity`
    # remain 100% identical across inline <-> cold storage transitions (`0` spurious changelog rows!).
    orig_sig = _extract_auth_raw_signature(raw_payload_json)
    hot_sig = _extract_auth_raw_signature(hot_json)
    if orig_sig != hot_sig:
        orig_top, _ = _extract_object_raw_member_tokens(raw_payload_json)
        for k in _AUTH_PRESERVE_TOP_KEYS:
            if k in orig_top:
                hot_json = _replace_raw_member_in_compact_object(hot_json, k, orig_top[k])
        if "controls" in orig_top and orig_top["controls"].lstrip().startswith("{"):
            orig_ctrl, _ = _extract_object_raw_member_tokens(orig_top["controls"])
            if "extra_workspace_dirs" in orig_ctrl:
                hot_top, _ = _extract_object_raw_member_tokens(hot_json)
                if "controls" in hot_top:
                    patched_ctrl = _replace_raw_member_in_compact_object(
                        hot_top["controls"],
                        "extra_workspace_dirs",
                        orig_ctrl["extra_workspace_dirs"],
                    )
                    hot_json = _replace_raw_member_in_compact_object(hot_json, "controls", patched_ctrl)
        if "work_execution" in orig_top and orig_top["work_execution"].lstrip().startswith("{"):
            orig_we, _ = _extract_object_raw_member_tokens(orig_top["work_execution"])
            if "run_id" in orig_we:
                hot_top, _ = _extract_object_raw_member_tokens(hot_json)
                if "work_execution" in hot_top:
                    patched_we = _replace_raw_member_in_compact_object(
                        hot_top["work_execution"],
                        "run_id",
                        orig_we["run_id"],
                    )
                    hot_json = _replace_raw_member_in_compact_object(hot_json, "work_execution", patched_we)
        if _extract_auth_raw_signature(hot_json) != orig_sig:
            return raw_payload_json

    return hot_json or "{}"


def _compute_target_storage(
    *,
    kind: str | None,
    raw_payload_json: str,
    raw_result_text: str | None,
    raw_error_text: str | None,
    split_active: bool,
) -> tuple[str, str | None, str | None, int, str | None, str | None, str | None, int]:
    """Returns `(hot_payload, hot_result, hot_error, cold_mask, blob_payload, blob_result, blob_error, blob_bytes)`."""
    norm_payload = raw_payload_json if raw_payload_json is not None else "{}"
    if not split_active:
        return norm_payload, raw_result_text, raw_error_text, 0, None, None, None, 0

    cold_mask = 0
    hot_payload = norm_payload
    blob_payload: str | None = None

    if _utf8_byte_len(norm_payload) > COLD_SPLIT_THRESHOLD_BYTES:
        if _parse_safe_payload_object(norm_payload) is not None:
            candidate_hot = build_hot_job_payload_json(kind, norm_payload)
            if _extract_auth_raw_signature(candidate_hot) == _extract_auth_raw_signature(norm_payload):
                cold_mask |= COLD_MASK_PAYLOAD
                hot_payload = candidate_hot
                blob_payload = norm_payload

    hot_result = raw_result_text
    blob_result: str | None = None
    if raw_result_text is not None and _utf8_byte_len(raw_result_text) > COLD_SPLIT_THRESHOLD_BYTES:
        cold_mask |= COLD_MASK_RESULT
        hot_result = None
        blob_result = raw_result_text

    hot_error = raw_error_text
    blob_error: str | None = None
    if raw_error_text is not None and _utf8_byte_len(raw_error_text) > COLD_SPLIT_THRESHOLD_BYTES:
        cold_mask |= COLD_MASK_ERROR
        hot_error = build_hot_job_error_text(raw_error_text)
        blob_error = raw_error_text

    blob_bytes = (
        _utf8_byte_len(blob_payload)
        + _utf8_byte_len(blob_result)
        + _utf8_byte_len(blob_error)
    )
    return (
        hot_payload,
        hot_result,
        hot_error,
        cold_mask,
        blob_payload,
        blob_result,
        blob_error,
        blob_bytes,
    )


# ============================================================================
# Cold-split drain lock & mode setting helpers (Section 0.4)
# ============================================================================

def _parse_cold_split_mode_json(raw_json: str | None) -> str:
    if not raw_json:
        return "disabled"
    try:
        parsed = json.loads(raw_json)
    except Exception:
        return "disabled"
    if isinstance(parsed, str) and parsed in ("disabled", "draining", "enabled"):
        return parsed
    return "disabled"


def get_cold_job_split_mode(db_or_conn: Session | Connection | Engine) -> str:
    engine, conn = _resolve_engine_and_conn(db_or_conn)
    if conn is not None:
        row = conn.execute(
            text(
                "SELECT value_json FROM setting_entries "
                "WHERE scope_type = 'system' AND scope_id = 'global' AND key = :k"
            ),
            {"k": JOBS_COLD_SPLIT_MODE_SETTING},
        ).first()
        return _parse_cold_split_mode_json(str(row[0]) if row is not None else None)
    if engine is not None:
        with engine.connect() as read_conn:
            row = read_conn.execute(
                text(
                    "SELECT value_json FROM setting_entries "
                    "WHERE scope_type = 'system' AND scope_id = 'global' AND key = :k"
                ),
                {"k": JOBS_COLD_SPLIT_MODE_SETTING},
            ).first()
            return _parse_cold_split_mode_json(str(row[0]) if row is not None else None)
    return "disabled"


def _upsert_cold_split_mode_on_conn(conn: Connection, mode: str) -> None:
    ensure_sync_system_settings(conn)
    val_json = json.dumps(mode)
    now = utcnow()
    if conn.dialect.name == "sqlite":
        conn.execute(
            text(
                "INSERT INTO setting_entries (id, scope_type, scope_id, key, value_json, created_at, updated_at) "
                "VALUES (:id, 'system', 'global', :key, :val, :now, :now) "
                "ON CONFLICT(scope_type, scope_id, key) DO UPDATE SET "
                "value_json = excluded.value_json, updated_at = excluded.updated_at"
            ),
            {"id": f"set_{uuid4().hex}", "key": JOBS_COLD_SPLIT_MODE_SETTING, "val": val_json, "now": now},
        )
    else:
        conn.execute(
            text(
                "INSERT INTO setting_entries (id, scope_type, scope_id, key, value_json, created_at, updated_at) "
                "VALUES (:id, 'system', 'global', :key, :val, :now, :now) "
                "ON CONFLICT ON CONSTRAINT uq_setting_scope_key DO UPDATE SET "
                "value_json = EXCLUDED.value_json, updated_at = EXCLUDED.updated_at"
            ),
            {"id": f"set_{uuid4().hex}", "key": JOBS_COLD_SPLIT_MODE_SETTING, "val": val_json, "now": now},
        )


def set_cold_job_split_mode(
    db_or_engine: Session | Engine,
    mode: Literal["disabled", "draining", "enabled"],
) -> None:
    if mode not in ("disabled", "draining", "enabled"):
        raise ValueError(f"Unsupported cold split mode: {mode!r}")
    if isinstance(db_or_engine, Engine):
        with db_or_engine.begin() as conn:
            _upsert_cold_split_mode_on_conn(conn, mode)
        return
    conn = db_or_engine.connection()
    _upsert_cold_split_mode_on_conn(conn, mode)
    db_or_engine.commit()


def _acquire_shared_cold_split_fence_and_is_enabled(db: Session) -> bool:
    """Acquires shared drain lock on `READ COMMITTED` PG / SQLite write lock and returns whether cold split is active."""
    if not has_job_blobs_schema(db):
        return False
    conn = db.connection()
    if _sqlite_conn_is_read_only(conn):
        return False

    settings = get_settings()
    dialect = conn.dialect.name
    if dialect == "postgresql":
        # Check transaction isolation BEFORE issuing lock/mode read; never reuse a stale REPEATABLE READ snapshot!
        iso = str(conn.execute(text("SELECT current_setting('transaction_isolation')")).scalar() or "").strip().lower()
        if iso != "read committed":
            if not settings.job_blobs_split_enabled:
                return False
            raise RuntimeError(
                f"Cold job split write requires READ COMMITTED transaction isolation, got {iso!r}"
            )
        k1, k2 = PG_COLD_SPLIT_ADVISORY_LOCK
        conn.execute(
            text("SELECT pg_advisory_xact_lock_shared(CAST(:k1 AS integer), CAST(:k2 AS integer))"),
            {"k1": int(k1), "k2": int(k2)},
        )
        if not settings.job_blobs_split_enabled:
            return False
        # Fresh statement snapshot in READ COMMITTED strictly AFTER shared lock acquisition!
        row = conn.execute(
            text(
                "SELECT value_json FROM setting_entries "
                "WHERE scope_type = 'system' AND scope_id = 'global' AND key = :k"
            ),
            {"k": JOBS_COLD_SPLIT_MODE_SETTING},
        ).first()
        db_mode = _parse_cold_split_mode_json(str(row[0]) if row is not None else None)
        return db_mode == "enabled"

    if dialect == "sqlite":
        if not settings.job_blobs_split_enabled:
            return False
        # Upgrade or start SQLite write lock before reading setting_entries (`setting_entries` has 0 changelog triggers
        # and `WHERE 1 = 0` increments `total_changes` by 0!).
        conn.execute(text("UPDATE setting_entries SET updated_at = updated_at WHERE 1 = 0"))
        row = conn.execute(
            text(
                "SELECT value_json FROM setting_entries "
                "WHERE scope_type = 'system' AND scope_id = 'global' AND key = :k"
            ),
            {"k": JOBS_COLD_SPLIT_MODE_SETTING},
        ).first()
        db_mode = _parse_cold_split_mode_json(str(row[0]) if row is not None else None)
        return db_mode == "enabled"

    return False


def disable_and_drain_cold_job_split(db: Session | Engine) -> None:
    """Two-phase drain barrier (`v2.20` Section 0.4):
    Tx 1 commits `jobs.cold_split_mode.v1 = 'draining'`.
    Tx 2 acquires EXCLUSIVE advisory lock `(2147483002, 1)` on PG (`BEGIN IMMEDIATE` on SQLite),
    blocking until 100% of in-flight `'enabled'` writers commit/rollback, then commits `'disabled'`.
    """
    if isinstance(db, Session):
        if db.in_transaction():
            db.commit()
        bind = db.get_bind()
        engine = bind.engine if isinstance(bind, Connection) else bind
    else:
        engine = db

    assert isinstance(engine, Engine)
    dialect = engine.dialect.name

    if dialect == "postgresql":
        k1, k2 = PG_COLD_SPLIT_ADVISORY_LOCK
        # Tx 1: transition to 'draining' and commit immediately so new writers stop splitting.
        with engine.connect().execution_options(isolation_level="READ COMMITTED") as conn1:
            with conn1.begin():
                _upsert_cold_split_mode_on_conn(conn1, "draining")
        # Tx 2: acquire EXCLUSIVE advisory lock, blocking on any paused/in-flight shared writer, then commit 'disabled'.
        with engine.connect().execution_options(isolation_level="READ COMMITTED") as conn2:
            with conn2.begin():
                conn2.execute(
                    text("SELECT pg_advisory_xact_lock(CAST(:k1 AS integer), CAST(:k2 AS integer))"),
                    {"k1": int(k1), "k2": int(k2)},
                )
                _upsert_cold_split_mode_on_conn(conn2, "disabled")
        return

    if dialect == "sqlite":
        with engine.connect() as conn1:
            raw1 = conn1.connection.dbapi_connection
            if raw1 is not None and raw1.in_transaction:
                conn1.exec_driver_sql("COMMIT")
            conn1.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                _upsert_cold_split_mode_on_conn(conn1, "draining")
                conn1.exec_driver_sql("COMMIT")
            except Exception:
                conn1.exec_driver_sql("ROLLBACK")
                raise

        with engine.connect() as conn2:
            raw2 = conn2.connection.dbapi_connection
            if raw2 is not None and raw2.in_transaction:
                conn2.exec_driver_sql("COMMIT")
            conn2.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                _upsert_cold_split_mode_on_conn(conn2, "disabled")
                conn2.exec_driver_sql("COMMIT")
            except Exception:
                conn2.exec_driver_sql("ROLLBACK")
                raise


# ============================================================================
# Logical body hydration & persistence
# ============================================================================

def _extract_known_cold_mask(job_obj: Any) -> int | None:
    """Returns `int` cold_mask without triggering SQLAlchemy deferred lazy-load queries, or `None` if unknown."""
    if isinstance(job_obj, Job):
        obj_dict = job_obj.__dict__
        if "cold_mask" in obj_dict:
            return int(obj_dict["cold_mask"] or 0)
        return None
    if hasattr(job_obj, "_mapping"):
        mapping = job_obj._mapping
        if "cold_mask" in mapping:
            return int(mapping["cold_mask"] or 0)
        return None
    if hasattr(job_obj, "cold_mask"):
        return int(getattr(job_obj, "cold_mask") or 0)
    return None


def _ensure_job_version_cols_loaded(db: Session, job: Job) -> tuple[int, int, int]:
    """Loads `(cold_mask, body_version, logical_revision)` in at most 1 query without N+1 deferred loads."""
    d = job.__dict__
    if "cold_mask" in d and "body_version" in d and "logical_revision" in d:
        return (
            int(d["cold_mask"] or 0),
            int(d["body_version"] or 1),
            int(d["logical_revision"] or 1),
        )
    state = sa_inspect(job)
    if state.persistent and job.id and has_job_blobs_schema(db):
        row = db.connection().execute(
            text("SELECT cold_mask, body_version, logical_revision FROM jobs WHERE id = :id"),
            {"id": job.id},
        ).first()
        if row is not None:
            cm, bv, lr = int(row[0] or 0), int(row[1] or 1), int(row[2] or 1)
            d["cold_mask"] = cm
            d["body_version"] = bv
            d["logical_revision"] = lr
            return cm, bv, lr
    cm = int(d.get("cold_mask") or 0)
    bv = int(d.get("body_version") or 1)
    lr = int(d.get("logical_revision") or 1)
    d["cold_mask"] = cm
    d["body_version"] = bv
    d["logical_revision"] = lr
    return cm, bv, lr


def _decode_sqlite_blob_or_text(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, (bytes, bytearray, memoryview)):
        return bytes(val).decode("utf-8", "surrogatepass")
    return str(val)


def resolve_job_bodies_batch(
    db: Session,
    jobs: Sequence[Any],
) -> dict[str, tuple[str, str | None, str | None]]:
    """Hydrates logical `(payload_json, result_text, error_text)` for `jobs` in at most ONE `IN` query."""
    if not jobs:
        return {}
    if not has_job_blobs_schema(db):
        return {
            str(j.job_id): (
                j.payload_json if j.payload_json is not None else "{}",
                j.result_text,
                j.error_text,
            )
            for j in jobs
        }

    known_masks: dict[str, int] = {}
    unknown_ids: list[str] = []
    need_blob_ids: list[str] = []

    for j in jobs:
        jid = str(j.job_id)
        mask = _extract_known_cold_mask(j)
        if mask is None:
            unknown_ids.append(jid)
        else:
            known_masks[jid] = mask
            if mask != 0:
                need_blob_ids.append(jid)

    conn = db.connection()
    is_sqlite = conn.dialect.name == "sqlite"
    blobs_by_id: dict[str, tuple[str | None, str | None, str | None]] = {}

    if unknown_ids:
        # Single LEFT JOIN fetches both `jobs.cold_mask` and `job_blobs` columns for unknown-mask items
        # plus any known-cold items in ONE single round-trip!
        lookup_ids = list(dict.fromkeys([*unknown_ids, *need_blob_ids]))
        placeholders = ", ".join(f":id_{idx}" for idx in range(len(lookup_ids)))
        params = {f"id_{idx}": jid for idx, jid in enumerate(lookup_ids)}
        if is_sqlite:
            sql = (
                f"SELECT j.job_id, j.cold_mask, "
                f"CAST(b.payload_json AS BLOB), CAST(b.result_text AS BLOB), CAST(b.error_text AS BLOB) "
                f"FROM jobs j LEFT JOIN job_blobs b ON b.job_id = j.job_id "
                f"WHERE j.job_id IN ({placeholders})"
            )
        else:
            sql = (
                f"SELECT j.job_id, j.cold_mask, b.payload_json, b.result_text, b.error_text "
                f"FROM jobs j LEFT JOIN job_blobs b ON b.job_id = j.job_id "
                f"WHERE j.job_id IN ({placeholders})"
            )
        for row in conn.execute(text(sql), params).all():
            jid = str(row[0])
            cm = int(row[1] or 0)
            known_masks[jid] = cm
            if cm != 0:
                blobs_by_id[jid] = (
                    _decode_sqlite_blob_or_text(row[2]),
                    _decode_sqlite_blob_or_text(row[3]),
                    _decode_sqlite_blob_or_text(row[4]),
                )
        for j in jobs:
            if isinstance(j, Job) and j.job_id in known_masks and "cold_mask" not in j.__dict__:
                j.__dict__["cold_mask"] = known_masks[j.job_id]
    elif need_blob_ids:
        lookup_ids = list(dict.fromkeys(need_blob_ids))
        placeholders = ", ".join(f":id_{idx}" for idx in range(len(lookup_ids)))
        params = {f"id_{idx}": jid for idx, jid in enumerate(lookup_ids)}
        if is_sqlite:
            sql = (
                f"SELECT job_id, CAST(payload_json AS BLOB), CAST(result_text AS BLOB), CAST(error_text AS BLOB) "
                f"FROM job_blobs WHERE job_id IN ({placeholders})"
            )
        else:
            sql = (
                f"SELECT job_id, payload_json, result_text, error_text "
                f"FROM job_blobs WHERE job_id IN ({placeholders})"
            )
        for row in conn.execute(text(sql), params).all():
            blobs_by_id[str(row[0])] = (
                _decode_sqlite_blob_or_text(row[1]),
                _decode_sqlite_blob_or_text(row[2]),
                _decode_sqlite_blob_or_text(row[3]),
            )

    out: dict[str, tuple[str, str | None, str | None]] = {}
    for j in jobs:
        jid = str(j.job_id)
        mask = known_masks.get(jid, 0)
        hot_p = j.payload_json if j.payload_json is not None else "{}"
        hot_r = j.result_text
        hot_e = j.error_text
        if mask == 0:
            out[jid] = (hot_p, hot_r, hot_e)
            continue
        blob_tuple = blobs_by_id.get(jid)
        if blob_tuple is None:
            out[jid] = (hot_p, hot_r, hot_e)
            continue
        bp, br, be = blob_tuple
        full_p = (bp if bp is not None else hot_p) if (mask & COLD_MASK_PAYLOAD) else hot_p
        full_r = br if (mask & COLD_MASK_RESULT) else hot_r
        full_e = be if (mask & COLD_MASK_ERROR) else hot_e
        out[jid] = (full_p, full_r, full_e)
    return out


def resolve_job_body(db: Session, job: Any) -> tuple[str, str | None, str | None]:
    jid = str(job.job_id)
    batch = resolve_job_bodies_batch(db, [job])
    return batch.get(
        jid,
        (
            job.payload_json if job.payload_json is not None else "{}",
            job.result_text,
            job.error_text,
        ),
    )


def resolve_job_payload_json(db: Session, job: Any) -> str:
    mask = _extract_known_cold_mask(job)
    if mask is not None and (mask & COLD_MASK_PAYLOAD) == 0:
        return job.payload_json if job.payload_json is not None else "{}"
    return resolve_job_body(db, job)[0]


def resolve_job_result_text(db: Session, job: Any) -> str | None:
    mask = _extract_known_cold_mask(job)
    if mask is not None and (mask & COLD_MASK_RESULT) == 0:
        return job.result_text
    return resolve_job_body(db, job)[1]


def resolve_job_error_text(db: Session, job: Any) -> str | None:
    mask = _extract_known_cold_mask(job)
    if mask is not None and (mask & COLD_MASK_ERROR) == 0:
        return job.error_text
    return resolve_job_body(db, job)[2]


def _upsert_or_delete_job_blob_on_conn(
    conn: Connection,
    *,
    job_id: str,
    space_id: str | None,
    cold_mask: int,
    blob_payload: str | None,
    blob_result: str | None,
    blob_error: str | None,
    blob_bytes: int,
    delete_if_zero: bool,
) -> None:
    if cold_mask == 0:
        if delete_if_zero:
            conn.execute(text("DELETE FROM job_blobs WHERE job_id = :jid"), {"jid": job_id})
        return

    now = utcnow()
    if conn.dialect.name == "sqlite":
        conn.execute(
            text(
                "INSERT INTO job_blobs "
                "(job_id, space_id, payload_json, result_text, error_text, byte_length, created_at, updated_at) "
                "VALUES ("
                ":jid, :sp, "
                "CASE WHEN :p_is_null THEN NULL ELSE CAST(:p_bytes AS TEXT) END, "
                "CASE WHEN :r_is_null THEN NULL ELSE CAST(:r_bytes AS TEXT) END, "
                "CASE WHEN :e_is_null THEN NULL ELSE CAST(:e_bytes AS TEXT) END, "
                ":blen, :now, :now"
                ") "
                "ON CONFLICT(job_id) DO UPDATE SET "
                "space_id = excluded.space_id, "
                "payload_json = excluded.payload_json, "
                "result_text = excluded.result_text, "
                "error_text = excluded.error_text, "
                "byte_length = excluded.byte_length, "
                "updated_at = excluded.updated_at"
            ),
            {
                "jid": job_id,
                "sp": space_id,
                "p_is_null": 1 if blob_payload is None else 0,
                "p_bytes": b"" if blob_payload is None else blob_payload.encode("utf-8", "surrogatepass"),
                "r_is_null": 1 if blob_result is None else 0,
                "r_bytes": b"" if blob_result is None else blob_result.encode("utf-8", "surrogatepass"),
                "e_is_null": 1 if blob_error is None else 0,
                "e_bytes": b"" if blob_error is None else blob_error.encode("utf-8", "surrogatepass"),
                "blen": int(blob_bytes),
                "now": now,
            },
        )
    else:
        conn.execute(
            text(
                "INSERT INTO job_blobs "
                "(job_id, space_id, payload_json, result_text, error_text, byte_length, created_at, updated_at) "
                "VALUES (:jid, :sp, :p, :r, :e, :blen, :now, :now) "
                "ON CONFLICT (job_id) DO UPDATE SET "
                "space_id = EXCLUDED.space_id, "
                "payload_json = EXCLUDED.payload_json, "
                "result_text = EXCLUDED.result_text, "
                "error_text = EXCLUDED.error_text, "
                "byte_length = EXCLUDED.byte_length, "
                "updated_at = EXCLUDED.updated_at"
            ),
            {
                "jid": job_id,
                "sp": space_id,
                "p": blob_payload,
                "r": blob_result,
                "e": blob_error,
                "blen": int(blob_bytes),
                "now": now,
            },
        )


def set_job_bodies(
    db: Session,
    job: Job,
    *,
    payload_json: str = "{}",
    result_text: str | None = None,
    error_text: str | None = None,
) -> None:
    """Initializes or replaces all three logical job bodies under the READ COMMITTED drain fence."""
    norm_payload = payload_json if payload_json is not None else "{}"
    if not has_job_blobs_schema(db):
        job.payload_json = norm_payload
        job.result_text = result_text
        job.error_text = error_text
        return

    state = sa_inspect(job)
    was_persistent = bool(state.persistent)
    old_cm, old_bv, old_lr = _ensure_job_version_cols_loaded(db, job)

    cur_logical: tuple[str, str | None, str | None] | None = None
    if was_persistent:
        cur_logical = resolve_job_body(db, job)

    split_active = _acquire_shared_cold_split_fence_and_is_enabled(db)
    (
        hot_p,
        hot_r,
        hot_e,
        new_cm,
        blob_p,
        blob_r,
        blob_e,
        blob_bytes,
    ) = _compute_target_storage(
        kind=job.kind,
        raw_payload_json=norm_payload,
        raw_result_text=result_text,
        raw_error_text=error_text,
        split_active=split_active,
    )

    if job.id is None:
        job.id = new_id("job")
    if job.job_id is None:
        job.job_id = new_id("job")

    job.payload_json = hot_p
    job.result_text = hot_r
    job.error_text = hot_e
    job.cold_mask = new_cm

    if was_persistent:
        logical_changed = cur_logical != (norm_payload, result_text, error_text)
        if logical_changed or old_cm != new_cm:
            job.body_version = old_bv + 1
        if logical_changed:
            job.logical_revision = old_lr + 1
    else:
        job.body_version = old_bv
        job.logical_revision = old_lr

    if job not in db:
        db.add(job)
    if new_cm != 0 or was_persistent:
        db.flush([job])
        _upsert_or_delete_job_blob_on_conn(
            db.connection(),
            job_id=job.job_id,
            space_id=job.space_id,
            cold_mask=new_cm,
            blob_payload=blob_p,
            blob_result=blob_r,
            blob_error=blob_e,
            blob_bytes=blob_bytes,
            delete_if_zero=was_persistent,
        )


def update_job_bodies(
    db: Session,
    job: Job,
    *,
    payload_json: str | _UnsetType = UNSET,
    result_text: str | None | _UnsetType = UNSET,
    error_text: str | None | _UnsetType = UNSET,
) -> bool:
    """Partially updates logical job bodies (`UNSET` vs `None`), incrementing `logical_revision` iff logical values changed."""
    if (
        isinstance(payload_json, _UnsetType)
        and isinstance(result_text, _UnsetType)
        and isinstance(error_text, _UnsetType)
    ):
        return False

    if not has_job_blobs_schema(db):
        changed = False
        if not isinstance(payload_json, _UnsetType):
            next_p = payload_json if payload_json is not None else "{}"
            if job.payload_json != next_p:
                changed = True
            job.payload_json = next_p
        if not isinstance(result_text, _UnsetType):
            if job.result_text != result_text:
                changed = True
            job.result_text = result_text
        if not isinstance(error_text, _UnsetType):
            if job.error_text != error_text:
                changed = True
            job.error_text = error_text
        return changed

    state = sa_inspect(job)
    was_persistent = bool(state.persistent)
    old_cm, old_bv, old_lr = _ensure_job_version_cols_loaded(db, job)
    split_active = _acquire_shared_cold_split_fence_and_is_enabled(db)

    cur_p, cur_r, cur_e = (
        resolve_job_body(db, job)
        if was_persistent
        else (
            job.payload_json if job.payload_json is not None else "{}",
            job.result_text,
            job.error_text,
        )
    )

    next_p = cur_p if isinstance(payload_json, _UnsetType) else (payload_json if payload_json is not None else "{}")
    next_r = cur_r if isinstance(result_text, _UnsetType) else result_text
    next_e = cur_e if isinstance(error_text, _UnsetType) else error_text

    logical_changed = (next_p != cur_p) or (next_r != cur_r) or (next_e != cur_e)

    (
        hot_p,
        hot_r,
        hot_e,
        new_cm,
        blob_p,
        blob_r,
        blob_e,
        blob_bytes,
    ) = _compute_target_storage(
        kind=job.kind,
        raw_payload_json=next_p,
        raw_result_text=next_r,
        raw_error_text=next_e,
        split_active=split_active,
    )

    storage_changed = (
        old_cm != new_cm
        or job.payload_json != hot_p
        or job.result_text != hot_r
        or job.error_text != hot_e
    )

    if not logical_changed and not storage_changed:
        return False

    if job.id is None:
        job.id = new_id("job")
    if job.job_id is None:
        job.job_id = new_id("job")

    job.payload_json = hot_p
    job.result_text = hot_r
    job.error_text = hot_e
    job.cold_mask = new_cm
    job.body_version = old_bv + 1
    if logical_changed:
        job.logical_revision = old_lr + 1

    if job not in db:
        db.add(job)
    if new_cm != 0 or was_persistent:
        db.flush([job])
        _upsert_or_delete_job_blob_on_conn(
            db.connection(),
            job_id=job.job_id,
            space_id=job.space_id,
            cold_mask=new_cm,
            blob_payload=blob_p,
            blob_result=blob_r,
            blob_error=blob_e,
            blob_bytes=blob_bytes,
            delete_if_zero=True,
        )
    return logical_changed


# ============================================================================
# Privacy deletion & tombstone/deleted-turn CAS fences (Contract C3.3)
# ============================================================================

def is_job_privacy_erased(
    db: Session,
    job: Any,
    *,
    raw_payload_json: str | None = None,
) -> bool:
    """In-transaction check verifying neither a `SessionPrivacyTombstone` nor a deleted `AssistantTurn` covers `job`."""
    from app.assistant_models import AssistantReference, AssistantThread, AssistantTurn
    from app.privacy_deletion_models import SessionPrivacyTombstone

    space_id = getattr(job, "space_id", None)
    if not space_id:
        return False

    candidate_sids: set[str] = set()
    tsid = getattr(job, "target_session_id", None)
    if isinstance(tsid, str) and tsid.strip():
        candidate_sids.add(tsid.strip())

    payload_str = raw_payload_json if raw_payload_json is not None else getattr(job, "payload_json", None)
    parsed = loads_json(payload_str, {})
    if isinstance(parsed, dict):
        for k in ("target_session_id", "session_id", "source_session_id"):
            val = parsed.get(k)
            if isinstance(val, str) and val.strip():
                candidate_sids.add(val.strip())

    if candidate_sids:
        tomb = db.scalar(
            select(SessionPrivacyTombstone.session_id)
            .where(
                SessionPrivacyTombstone.space_id == space_id,
                SessionPrivacyTombstone.session_id.in_(sorted(candidate_sids)),
            )
            .limit(1)
        )
        if tomb is not None:
            return True

    kind = str(getattr(job, "kind", "") or "")
    if kind == "assistant_inference":
        turn_id = getattr(job, "namespace", None)
        if (not isinstance(turn_id, str) or not turn_id.strip()) and isinstance(parsed, dict):
            raw_tid = parsed.get("turn_id")
            if isinstance(raw_tid, str) and raw_tid.strip():
                turn_id = raw_tid.strip()
        if isinstance(turn_id, str) and turn_id.strip() and turn_id != "default":
            turn = db.get(AssistantTurn, turn_id)
            if turn is None or turn.lease_token == "deleted":
                return True
            ref_tomb = db.scalar(
                select(SessionPrivacyTombstone.session_id)
                .join(
                    AssistantReference,
                    (AssistantReference.resource_type == "session")
                    & (AssistantReference.resource_id == SessionPrivacyTombstone.session_id),
                )
                .join(AssistantTurn, AssistantTurn.turn_id == AssistantReference.turn_id)
                .join(AssistantThread, AssistantThread.thread_id == AssistantTurn.thread_id)
                .where(
                    SessionPrivacyTombstone.space_id == space_id,
                    AssistantThread.space_id == space_id,
                    AssistantReference.turn_id == turn_id,
                )
                .limit(1)
            )
            if ref_tomb is not None:
                return True
    return False


def erase_direct_session_jobs_bodies(
    db: Session,
    jobs: Iterable[Job],
    *,
    at: datetime,
) -> None:
    """Direct session job privacy erase: writes `"{}" / None / None`, clears `cold_mask=0`, bumps versions, deletes `job_blobs`."""
    job_list = list(jobs)
    if not job_list:
        return
    has_schema = has_job_blobs_schema(db)
    job_ids: list[str] = []
    for job in job_list:
        job_ids.append(job.job_id)
        if has_schema:
            _, old_bv, old_lr = _ensure_job_version_cols_loaded(db, job)
            job.cold_mask = 0
            job.body_version = old_bv + 1
            job.logical_revision = old_lr + 1
        job.payload_json = "{}"
        job.result_text = None
        job.error_text = None
        job.updated_at = at
    db.flush()
    if has_schema and job_ids:
        db.execute(delete(JobBlob).where(JobBlob.job_id.in_(job_ids)))


def erase_derived_inference_jobs_bodies(
    db: Session,
    *,
    space_id: str,
    turn_ids: Sequence[str],
) -> int:
    """Derived `assistant_inference` job privacy erase: writes `"{}" / None / "引用来源已删除。"` + deletes `job_blobs`."""
    if not turn_ids:
        return 0
    has_schema = has_job_blobs_schema(db)
    target_job_ids = list(
        db.scalars(
            select(Job.job_id).where(
                Job.space_id == space_id,
                Job.kind == "assistant_inference",
                Job.namespace.in_(list(turn_ids)),
            )
        )
    )
    if not target_job_ids:
        return 0

    if has_schema:
        db.connection().execute(
            text(
                "UPDATE jobs SET "
                "payload_json = '{}', "
                "result_text = NULL, "
                "error_text = :err, "
                "cold_mask = 0, "
                "body_version = body_version + 1, "
                "logical_revision = logical_revision + 1 "
                "WHERE space_id = :sp AND kind = 'assistant_inference' "
                "AND job_id IN ("
                + ", ".join(f":j_{i}" for i in range(len(target_job_ids)))
                + ")"
            ),
            {
                "err": "引用来源已删除。",
                "sp": space_id,
                **{f"j_{i}": jid for i, jid in enumerate(target_job_ids)},
            },
        )
        db.execute(delete(JobBlob).where(JobBlob.job_id.in_(target_job_ids)))
    else:
        db.connection().execute(
            text(
                "UPDATE jobs SET "
                "payload_json = '{}', "
                "result_text = NULL, "
                "error_text = :err "
                "WHERE space_id = :sp AND kind = 'assistant_inference' "
                "AND job_id IN ("
                + ", ".join(f":j_{i}" for i in range(len(target_job_ids)))
                + ")"
            ),
            {
                "err": "引用来源已删除。",
                "sp": space_id,
                **{f"j_{i}": jid for i, jid in enumerate(target_job_ids)},
            },
        )
    return len(target_job_ids)


# ============================================================================
# Bounded Backfill, Full-Table Digests & Reverse Inlining (Section 0.4 & C3.3)
# ============================================================================

def _get_backfill_cursor(engine: Engine | None) -> str:
    if engine is None:
        return ""
    with _BACKFILL_CURSOR_LOCK:
        return _BACKFILL_CURSORS.get(engine, "")


def _set_backfill_cursor(engine: Engine | None, cursor: str) -> None:
    if engine is None:
        return
    with _BACKFILL_CURSOR_LOCK:
        if cursor:
            _BACKFILL_CURSORS[engine] = cursor
        else:
            _BACKFILL_CURSORS.pop(engine, None)


def backfill_cold_job_blobs(
    db: Session,
    *,
    batch_size: int = 25,
    max_bytes: int = 32 * 1024 * 1024,
    max_duration_seconds: float = 0.25,
) -> int:
    """Bounded cold-split backfill (`<= batch_size` rows, `<= max_bytes`, `<= max_duration_seconds`,
    allowing a single `<= 128 MiB` row when batch is empty so cursor always advances).
    Pure storage-tier transition: increments `body_version += 1`, preserves `logical_revision` and `updated_at` (`0` changelog rows!).
    """
    if not get_settings().job_blobs_split_enabled or not has_job_blobs_schema(db):
        return 0

    eff_batch = max(1, int(batch_size))
    eff_max_bytes = max(1, int(max_bytes))
    eff_max_dur = max(0.001, float(max_duration_seconds))

    if db.in_transaction():
        db.commit()

    engine, _ = _resolve_engine_and_conn(db)
    cursor = _get_backfill_cursor(engine)
    started = time.perf_counter()

    if not _acquire_shared_cold_split_fence_and_is_enabled(db):
        db.rollback()
        return 0

    conn = db.connection()
    is_sqlite = conn.dialect.name == "sqlite"

    def _fetch_candidates(after_id: str) -> list[Any]:
        if is_sqlite:
            len_p = "LENGTH(CAST(payload_json AS BLOB))"
            len_r = "COALESCE(LENGTH(CAST(result_text AS BLOB)), 0)"
            len_e = "COALESCE(LENGTH(CAST(error_text AS BLOB)), 0)"
            sel_cols = (
                "id, job_id, space_id, kind, target_session_id, namespace, body_version, "
                "CAST(payload_json AS BLOB) AS p_raw, "
                "CAST(result_text AS BLOB) AS r_raw, "
                "CAST(error_text AS BLOB) AS e_raw"
            )
        else:
            len_p = "octet_length(payload_json)"
            len_r = "COALESCE(octet_length(result_text), 0)"
            len_e = "COALESCE(octet_length(error_text), 0)"
            sel_cols = (
                "id, job_id, space_id, kind, target_session_id, namespace, body_version, "
                "payload_json AS p_raw, result_text AS r_raw, error_text AS e_raw"
            )
        where_after = "AND id > :after_id " if after_id else ""
        sql = (
            f"SELECT {sel_cols} FROM jobs "
            f"WHERE cold_mask = 0 AND body_pruned_at IS NULL "
            f"AND ({len_p} > :thr OR {len_r} > :thr OR {len_e} > :thr) "
            f"{where_after}"
            f"ORDER BY id ASC LIMIT :lim"
        )
        params: dict[str, Any] = {"thr": COLD_SPLIT_THRESHOLD_BYTES, "lim": eff_batch}
        if after_id:
            params["after_id"] = after_id
        return list(conn.execute(text(sql), params).mappings().all())

    rows = _fetch_candidates(cursor)
    if not rows and cursor:
        cursor = ""
        rows = _fetch_candidates("")

    if not rows:
        _set_backfill_cursor(engine, "")
        db.commit()
        return 0

    moved = 0
    accumulated_bytes = 0
    next_cursor = cursor

    for idx, row in enumerate(rows):
        if idx > 0 and (time.perf_counter() - started) >= eff_max_dur:
            break

        row_id = str(row["id"])
        job_id = str(row["job_id"])
        space_id = str(row["space_id"]) if row["space_id"] is not None else None
        kind = str(row["kind"]) if row["kind"] is not None else None
        expected_bv = int(row["body_version"] or 1)

        raw_p = _decode_sqlite_blob_or_text(row["p_raw"]) or "{}"
        raw_r = _decode_sqlite_blob_or_text(row["r_raw"])
        raw_e = _decode_sqlite_blob_or_text(row["e_raw"])

        row_bytes = _utf8_byte_len(raw_p) + _utf8_byte_len(raw_r) + _utf8_byte_len(raw_e)

        if row_bytes > BACKFILL_SINGLE_ROW_MAX_BYTES:
            # Oversized (> 128 MiB): advance cursor past it so subsequent rows never stall.
            next_cursor = row_id
            continue

        if accumulated_bytes > 0 and (accumulated_bytes + row_bytes) > eff_max_bytes:
            # Stop before this row so the next bounded pass processes it as first row.
            break

        # Re-verify privacy tombstone & deleted AssistantTurn inside the same transaction!
        stub = type(
            "_JobStub",
            (),
            {
                "space_id": space_id,
                "kind": kind,
                "target_session_id": row["target_session_id"],
                "namespace": row["namespace"],
                "payload_json": raw_p,
            },
        )()
        if is_job_privacy_erased(db, stub, raw_payload_json=raw_p):
            next_cursor = row_id
            continue

        (
            hot_p,
            hot_r,
            hot_e,
            new_cm,
            blob_p,
            blob_r,
            blob_e,
            blob_bytes,
        ) = _compute_target_storage(
            kind=kind,
            raw_payload_json=raw_p,
            raw_result_text=raw_r,
            raw_error_text=raw_e,
            split_active=True,
        )
        if new_cm == 0:
            next_cursor = row_id
            continue

        if is_sqlite:
            cas = conn.execute(
                text(
                    "UPDATE jobs SET "
                    "payload_json = CAST(:hp AS TEXT), "
                    "result_text = CASE WHEN :hr_null THEN NULL ELSE CAST(:hr AS TEXT) END, "
                    "error_text = CASE WHEN :he_null THEN NULL ELSE CAST(:he AS TEXT) END, "
                    "cold_mask = :cm, "
                    "body_version = body_version + 1 "
                    "WHERE id = :id AND body_version = :bv AND cold_mask = 0 AND body_pruned_at IS NULL"
                ),
                {
                    "hp": hot_p.encode("utf-8", "surrogatepass"),
                    "hr_null": 1 if hot_r is None else 0,
                    "hr": b"" if hot_r is None else hot_r.encode("utf-8", "surrogatepass"),
                    "he_null": 1 if hot_e is None else 0,
                    "he": b"" if hot_e is None else hot_e.encode("utf-8", "surrogatepass"),
                    "cm": new_cm,
                    "id": row_id,
                    "bv": expected_bv,
                },
            )
        else:
            cas = conn.execute(
                text(
                    "UPDATE jobs SET "
                    "payload_json = :hp, "
                    "result_text = :hr, "
                    "error_text = :he, "
                    "cold_mask = :cm, "
                    "body_version = body_version + 1 "
                    "WHERE id = :id AND body_version = :bv AND cold_mask = 0 AND body_pruned_at IS NULL"
                ),
                {
                    "hp": hot_p,
                    "hr": hot_r,
                    "he": hot_e,
                    "cm": new_cm,
                    "id": row_id,
                    "bv": expected_bv,
                },
            )

        if cas.rowcount == 1:
            _upsert_or_delete_job_blob_on_conn(
                conn,
                job_id=job_id,
                space_id=space_id,
                cold_mask=new_cm,
                blob_payload=blob_p,
                blob_result=blob_r,
                blob_error=blob_e,
                blob_bytes=blob_bytes,
                delete_if_zero=False,
            )
            moved += 1
            accumulated_bytes += row_bytes

        next_cursor = row_id
        if accumulated_bytes >= eff_max_bytes:
            break

    _set_backfill_cursor(engine, next_cursor)
    db.commit()
    db.expire_all()
    return moved


def snapshot_all_jobs_logical_digests(
    db: Session,
    *,
    direct_inline_only: bool = False,
) -> dict[str, tuple[str, str, str]]:
    """Unfiltered scan over ALL rows in `jobs`, computing `(tagged_nullable_sha256(p), tagged_nullable_sha256(r), tagged_nullable_sha256(e))`.
    When `direct_inline_only=True`, reads ONLY the three inline columns of `jobs` (used for post-inline verification!).
    """
    conn = db.connection()
    is_sqlite = conn.dialect.name == "sqlite"
    has_schema = has_job_blobs_schema(db) and not direct_inline_only

    out: dict[str, tuple[str, str, str]] = {}
    after_id = ""
    chunk_size = 500

    while True:
        where_after = "WHERE j.id > :after_id " if after_id else ""
        params: dict[str, Any] = {"lim": chunk_size}
        if after_id:
            params["after_id"] = after_id

        if has_schema:
            if is_sqlite:
                sql = (
                    "SELECT j.id, j.job_id, j.cold_mask, "
                    "CAST(j.payload_json AS BLOB), CAST(j.result_text AS BLOB), CAST(j.error_text AS BLOB), "
                    "CAST(b.payload_json AS BLOB), CAST(b.result_text AS BLOB), CAST(b.error_text AS BLOB) "
                    "FROM jobs j LEFT JOIN job_blobs b ON b.job_id = j.job_id "
                    f"{where_after}"
                    "ORDER BY j.id ASC LIMIT :lim"
                )
            else:
                sql = (
                    "SELECT j.id, j.job_id, j.cold_mask, "
                    "j.payload_json, j.result_text, j.error_text, "
                    "b.payload_json, b.result_text, b.error_text "
                    "FROM jobs j LEFT JOIN job_blobs b ON b.job_id = j.job_id "
                    f"{where_after}"
                    "ORDER BY j.id ASC LIMIT :lim"
                )
            rows = conn.execute(text(sql), params).all()
            if not rows:
                break
            for r in rows:
                after_id = str(r[0])
                jid = str(r[1])
                cm = int(r[2] or 0)
                hp = _decode_sqlite_blob_or_text(r[3])
                if hp is None:
                    hp = "{}"
                hr = _decode_sqlite_blob_or_text(r[4])
                he = _decode_sqlite_blob_or_text(r[5])
                bp = _decode_sqlite_blob_or_text(r[6])
                br = _decode_sqlite_blob_or_text(r[7])
                be = _decode_sqlite_blob_or_text(r[8])
                full_p = (bp if bp is not None else hp) if (cm & COLD_MASK_PAYLOAD) else hp
                full_r = br if (cm & COLD_MASK_RESULT) else hr
                full_e = be if (cm & COLD_MASK_ERROR) else he
                out[jid] = (
                    tagged_nullable_sha256(full_p),
                    tagged_nullable_sha256(full_r),
                    tagged_nullable_sha256(full_e),
                )
        else:
            if is_sqlite:
                sql = (
                    "SELECT j.id, j.job_id, "
                    "CAST(j.payload_json AS BLOB), CAST(j.result_text AS BLOB), CAST(j.error_text AS BLOB) "
                    "FROM jobs j "
                    f"{where_after}"
                    "ORDER BY j.id ASC LIMIT :lim"
                )
            else:
                sql = (
                    "SELECT j.id, j.job_id, j.payload_json, j.result_text, j.error_text "
                    "FROM jobs j "
                    f"{where_after}"
                    "ORDER BY j.id ASC LIMIT :lim"
                )
            rows = conn.execute(text(sql), params).all()
            if not rows:
                break
            for r in rows:
                after_id = str(r[0])
                jid = str(r[1])
                hp = _decode_sqlite_blob_or_text(r[2])
                if hp is None:
                    hp = "{}"
                hr = _decode_sqlite_blob_or_text(r[3])
                he = _decode_sqlite_blob_or_text(r[4])
                out[jid] = (
                    tagged_nullable_sha256(hp),
                    tagged_nullable_sha256(hr),
                    tagged_nullable_sha256(he),
                )
        if len(rows) < chunk_size:
            break

    return out


def inline_all_cold_job_blobs(
    db: Session,
    *,
    batch_size: int = 25,
    max_bytes: int = 32 * 1024 * 1024,
) -> int:
    """Two-scan reverse downgrade (`v2.20` Section 0.4):
    Scan A: CAS-inlines 100% of `cold_mask != 0` jobs preserving `logical_revision` and `updated_at` (`0` changelog rows!),
            setting `cold_mask = 0, body_version += 1` and deleting `job_blobs`.
    Scan B: `LEFT JOIN` deletes 100% of orphan `job_blobs` whose parent is missing or has `cold_mask == 0`.
    """
    if not has_job_blobs_schema(db):
        return 0

    eff_batch = max(1, int(batch_size))
    eff_max_bytes = max(1, int(max_bytes))

    if db.in_transaction():
        db.commit()

    inlined_total = 0

    # Scan A: CAS inline all `cold_mask <> 0` rows in bounded batches
    for _pass in range(100_000):
        conn = db.connection()
        is_sqlite = conn.dialect.name == "sqlite"
        if is_sqlite:
            sql = (
                "SELECT j.id, j.job_id, j.cold_mask, j.body_version, "
                "CAST(j.payload_json AS BLOB) AS hp, "
                "CAST(j.result_text AS BLOB) AS hr, "
                "CAST(j.error_text AS BLOB) AS he, "
                "b.job_id AS b_jid, "
                "CAST(b.payload_json AS BLOB) AS bp, "
                "CAST(b.result_text AS BLOB) AS br, "
                "CAST(b.error_text AS BLOB) AS be "
                "FROM jobs j LEFT JOIN job_blobs b ON b.job_id = j.job_id "
                "WHERE j.cold_mask <> 0 "
                "ORDER BY j.id ASC LIMIT :lim"
            )
        else:
            sql = (
                "SELECT j.id, j.job_id, j.cold_mask, j.body_version, "
                "j.payload_json AS hp, j.result_text AS hr, j.error_text AS he, "
                "b.job_id AS b_jid, b.payload_json AS bp, b.result_text AS br, b.error_text AS be "
                "FROM jobs j LEFT JOIN job_blobs b ON b.job_id = j.job_id "
                "WHERE j.cold_mask <> 0 "
                "ORDER BY j.id ASC LIMIT :lim"
            )
        rows = list(conn.execute(text(sql), {"lim": eff_batch}).mappings().all())
        if not rows:
            db.rollback()
            break

        batch_bytes = 0
        for row in rows:
            row_id = str(row["id"])
            jid = str(row["job_id"])
            cm = int(row["cold_mask"] or 0)
            bv = int(row["body_version"] or 1)
            if row["b_jid"] is None:
                db.rollback()
                raise RuntimeError(f"Cannot inline cold job {jid}: missing job_blobs row (cold_mask={cm})")

            hp = _decode_sqlite_blob_or_text(row["hp"]) or "{}"
            hr = _decode_sqlite_blob_or_text(row["hr"])
            he = _decode_sqlite_blob_or_text(row["he"])
            bp = _decode_sqlite_blob_or_text(row["bp"])
            br = _decode_sqlite_blob_or_text(row["br"])
            be = _decode_sqlite_blob_or_text(row["be"])

            full_p = (bp if bp is not None else hp) if (cm & COLD_MASK_PAYLOAD) else hp
            full_r = br if (cm & COLD_MASK_RESULT) else hr
            full_e = be if (cm & COLD_MASK_ERROR) else he

            r_bytes = _utf8_byte_len(full_p) + _utf8_byte_len(full_r) + _utf8_byte_len(full_e)
            if batch_bytes > 0 and (batch_bytes + r_bytes) > eff_max_bytes:
                break

            if is_sqlite:
                cas = conn.execute(
                    text(
                        "UPDATE jobs SET "
                        "payload_json = CAST(:fp AS TEXT), "
                        "result_text = CASE WHEN :fr_null THEN NULL ELSE CAST(:fr AS TEXT) END, "
                        "error_text = CASE WHEN :fe_null THEN NULL ELSE CAST(:fe AS TEXT) END, "
                        "cold_mask = 0, "
                        "body_version = body_version + 1 "
                        "WHERE id = :id AND body_version = :bv AND cold_mask = :cm"
                    ),
                    {
                        "fp": full_p.encode("utf-8", "surrogatepass"),
                        "fr_null": 1 if full_r is None else 0,
                        "fr": b"" if full_r is None else full_r.encode("utf-8", "surrogatepass"),
                        "fe_null": 1 if full_e is None else 0,
                        "fe": b"" if full_e is None else full_e.encode("utf-8", "surrogatepass"),
                        "id": row_id,
                        "bv": bv,
                        "cm": cm,
                    },
                )
            else:
                cas = conn.execute(
                    text(
                        "UPDATE jobs SET "
                        "payload_json = :fp, "
                        "result_text = :fr, "
                        "error_text = :fe, "
                        "cold_mask = 0, "
                        "body_version = body_version + 1 "
                        "WHERE id = :id AND body_version = :bv AND cold_mask = :cm"
                    ),
                    {
                        "fp": full_p,
                        "fr": full_r,
                        "fe": full_e,
                        "id": row_id,
                        "bv": bv,
                        "cm": cm,
                    },
                )

            if cas.rowcount == 1:
                conn.execute(text("DELETE FROM job_blobs WHERE job_id = :jid"), {"jid": jid})
                inlined_total += 1
                batch_bytes += r_bytes
                if batch_bytes >= eff_max_bytes:
                    break

        db.commit()

    # Scan B: LEFT JOIN cleanup of any orphan `job_blobs` rows (missing parent or `cold_mask == 0`)
    orphan_chunk = max(50, eff_batch * 4)
    while True:
        conn = db.connection()
        orphan_ids = [
            str(r[0])
            for r in conn.execute(
                text(
                    "SELECT b.job_id FROM job_blobs b "
                    "LEFT JOIN jobs j ON j.job_id = b.job_id "
                    "WHERE j.job_id IS NULL OR j.cold_mask = 0 "
                    "LIMIT :lim"
                ),
                {"lim": orphan_chunk},
            ).all()
        ]
        if not orphan_ids:
            db.rollback()
            break
        placeholders = ", ".join(f":oid_{i}" for i in range(len(orphan_ids)))
        conn.execute(
            text(f"DELETE FROM job_blobs WHERE job_id IN ({placeholders})"),
            {f"oid_{i}": oid for i, oid in enumerate(orphan_ids)},
        )
        db.commit()

    db.expire_all()
    return inlined_total


# ============================================================================
# Unified-Lock `prune_expired_space_changelog` & Binary-Safe SHA-256 Watermarks
# ============================================================================

def _json_compact(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def convert_changelog_row_to_watermarks(row: Any) -> list[tuple[str, str]]:
    """Deterministically converts a `space_changelog` row into `0..N` bounded `(wm_kind, wm_json)` descriptors (`<= 4096B`).
    Follows every exact & approximate conversion rule in `v2.20` Section C1.1 lines 75–96.
    """
    skind = str(getattr(row, "scope_kind", "") or "")
    sjson = getattr(row, "scope_json", None)
    sid = getattr(row, "session_id", None)
    uid = getattr(row, "recipient_user_id", None)
    wid = getattr(row, "worker_id", None)
    aux = getattr(row, "aux_scope_id", None)

    out: list[tuple[str, str]] = []

    if skind == "notif_none":
        return []

    if skind == "session":
        if not sid:
            return []
        out = [("session_sha256", _json_compact(["session_sha256", sha256_utf8_hex(sid)]))]

    elif skind == "worker":
        if not wid:
            return []
        out = [("worker_sha256", _json_compact(["worker_sha256", sha256_utf8_hex(wid)]))]

    elif skind == "notif_session":
        if not uid or not sid or not aux:
            return []
        out = [
            (
                "notif_session_sha256",
                _json_compact(
                    [
                        "notif_session_sha256",
                        sha256_utf8_hex(uid),
                        sha256_utf8_hex(sid),
                        sha256_utf8_hex(aux),
                    ]
                ),
            )
        ]

    elif skind == "notif_perm":
        if not uid or not sid or not aux:
            return []
        out = [
            (
                "notif_perm_sha256",
                _json_compact(
                    [
                        "notif_perm_sha256",
                        sha256_utf8_hex(uid),
                        sha256_utf8_hex(sid),
                        sha256_utf8_hex(aux),
                    ]
                ),
            )
        ]

    elif skind == "notif_job_none":
        if not uid or not sid:
            return []
        out = [
            (
                "notif_job_none_sha256",
                _json_compact(["notif_job_none_sha256", sha256_utf8_hex(uid), sha256_utf8_hex(sid)]),
            )
        ]

    elif skind == "notif_job_inference":
        if not uid or not sid or not aux or not wid:
            return []
        out = [
            (
                "notif_job_inference_sha256",
                _json_compact(
                    [
                        "notif_job_inference_sha256",
                        sha256_utf8_hex(uid),
                        sha256_utf8_hex(sid),
                        sha256_utf8_hex(aux),
                        sha256_utf8_hex(wid),
                    ]
                ),
            )
        ]

    elif skind == "notif_job":
        if not uid or not sid or not sjson:
            return []
        uid_sha = sha256_utf8_hex(uid)
        sid_sha = sha256_utf8_hex(sid)
        # Byte-preserving splice (NEVER `json.loads + json.dumps`, so `400 * 1e9` stays <= 4085B <= 4096B!)
        wm_json = f'["notif_job_sha256","{uid_sha}","{sid_sha}",{sjson}]'
        if _utf8_byte_len(wm_json) <= 4096:
            out = [("notif_job_sha256", wm_json)]
        else:
            j_desc = loads_json(sjson, {})
            j_wid = j_desc.get("worker_id") if isinstance(j_desc, dict) else None
            if not isinstance(j_wid, str) or not j_wid:
                return []
            j_kind = str(j_desc.get("kind") or "")
            ba = (
                "file.read"
                if j_kind[:5] == "file_"
                else ("worker.manage" if j_kind[:9] == "provider_" else "session.read")
            )
            out = [
                (
                    "notif_job_approx_worker_sha256",
                    _json_compact(
                        [
                            "notif_job_approx_worker_sha256",
                            uid_sha,
                            sid_sha,
                            sha256_utf8_hex(j_wid),
                            ba,
                        ]
                    ),
                )
            ]

    elif skind == "notif_org":
        if not uid or not aux or not sjson:
            return []
        scope_arr = loads_json(sjson, [])
        if not isinstance(scope_arr, list) or len(scope_arr) < 2 or not isinstance(scope_arr[1], str) or not scope_arr[1]:
            return []
        stype = scope_arr[1]
        pids = loads_json(aux, [])
        if not isinstance(pids, list) or not pids or not all(isinstance(p, str) and p for p in pids):
            return []
        uid_sha = sha256_utf8_hex(uid)
        pid_shas = sorted({sha256_utf8_hex(p) for p in pids})
        if len(pid_shas) <= 56:
            out = [("notif_org_sha256", _json_compact(["notif_org_sha256", uid_sha, stype, pid_shas]))]
        else:
            chunks = [pid_shas[i : i + 50] for i in range(0, len(pid_shas), 50)]
            total_chunks = len(chunks)
            group_id = sha256_utf8_hex(_json_compact([uid_sha, stype, pid_shas]))
            out = [
                (
                    "notif_org_chunk_sha256",
                    _json_compact(
                        [
                            "notif_org_chunk_sha256",
                            group_id,
                            chunk_idx,
                            total_chunks,
                            uid_sha,
                            stype,
                            chunk,
                        ]
                    ),
                )
                for chunk_idx, chunk in enumerate(chunks)
            ]

    elif skind == "job_inference":
        if not aux or not wid:
            return []
        out = [
            (
                "job_inference_sha256",
                _json_compact(["job_inference_sha256", sha256_utf8_hex(aux), sha256_utf8_hex(wid)]),
            )
        ]

    elif skind in ("job", "acl"):
        if not sjson:
            return []
        out = [(skind, sjson)]

    elif skind == "job_approx_creator":
        if not aux or not wid:
            return []
        out = [
            (
                "job_approx_creator_sha256",
                _json_compact(["job_approx_creator_sha256", sha256_utf8_hex(aux), sha256_utf8_hex(wid)]),
            )
        ]

    elif skind == "job_approx_session":
        if not sid or not wid or not aux:
            return []
        out = [
            (
                "job_approx_session_sha256",
                _json_compact(
                    [
                        "job_approx_session_sha256",
                        sha256_utf8_hex(sid),
                        sha256_utf8_hex(wid),
                        aux,
                    ]
                ),
            )
        ]

    elif skind == "job_approx_root":
        if not wid or not aux or not sjson or not (sjson.startswith("[") and sjson.endswith("]")):
            return []
        wid_sha = sha256_utf8_hex(wid)
        wm_json = f'["job_approx_root_sha256","{wid_sha}",{_json_compact(aux)},{sjson[1:-1]}]'
        if _utf8_byte_len(wm_json) <= 4096:
            out = [("job_approx_root_sha256", wm_json)]
        else:
            out = [("job_approx_worker_sha256", _json_compact(["job_approx_worker_sha256", wid_sha, aux]))]

    elif skind == "job_approx_worker":
        if not wid or not aux:
            return []
        out = [("job_approx_worker_sha256", _json_compact(["job_approx_worker_sha256", sha256_utf8_hex(wid), aux]))]

    elif skind == "notif_job_approx_creator":
        if not uid or not sid or not aux or not wid:
            return []
        out = [
            (
                "notif_job_approx_creator_sha256",
                _json_compact(
                    [
                        "notif_job_approx_creator_sha256",
                        sha256_utf8_hex(uid),
                        sha256_utf8_hex(sid),
                        sha256_utf8_hex(aux),
                        sha256_utf8_hex(wid),
                    ]
                ),
            )
        ]

    elif skind == "notif_job_approx_session":
        if not uid or not sid or not aux or not wid or not sjson:
            return []
        arr = loads_json(sjson, [])
        if not isinstance(arr, list) or len(arr) < 2 or not isinstance(arr[1], str) or not arr[1]:
            return []
        ba = arr[1]
        out = [
            (
                "notif_job_approx_session_sha256",
                _json_compact(
                    [
                        "notif_job_approx_session_sha256",
                        sha256_utf8_hex(uid),
                        sha256_utf8_hex(sid),
                        sha256_utf8_hex(aux),
                        sha256_utf8_hex(wid),
                        ba,
                    ]
                ),
            )
        ]

    elif skind == "notif_job_approx_root":
        if not uid or not sid or not wid or not aux or not sjson or not (sjson.startswith("[") and sjson.endswith("]")):
            return []
        uid_sha = sha256_utf8_hex(uid)
        csid_sha = sha256_utf8_hex(sid)
        wid_sha = sha256_utf8_hex(wid)
        wm_json = (
            f'["notif_job_approx_root_sha256","{uid_sha}","{csid_sha}","{wid_sha}",'
            f"{_json_compact(aux)},{sjson[1:-1]}]"
        )
        if _utf8_byte_len(wm_json) <= 4096:
            out = [("notif_job_approx_root_sha256", wm_json)]
        else:
            out = [
                (
                    "notif_job_approx_worker_sha256",
                    _json_compact(["notif_job_approx_worker_sha256", uid_sha, csid_sha, wid_sha, aux]),
                )
            ]

    elif skind == "notif_job_approx_worker":
        if not uid or not sid or not wid or not aux:
            return []
        out = [
            (
                "notif_job_approx_worker_sha256",
                _json_compact(
                    [
                        "notif_job_approx_worker_sha256",
                        sha256_utf8_hex(uid),
                        sha256_utf8_hex(sid),
                        sha256_utf8_hex(wid),
                        aux,
                    ]
                ),
            )
        ]

    else:
        return []

    for wm_kind, wm_json in out:
        encoded = wm_json.encode("utf-8", "surrogatepass")
        assert len(encoded) <= 4096, f"Watermark {wm_kind} exceeded 4096B bound ({len(encoded)}B)"
    return out


class _DecodedChangelogRow:
    __slots__ = (
        "seq",
        "space_id",
        "scope_kind",
        "scope_json",
        "session_id",
        "recipient_user_id",
        "worker_id",
        "aux_scope_id",
    )

    def __init__(
        self,
        *,
        seq: int,
        space_id: str,
        scope_kind: str,
        scope_json: str,
        session_id: str | None,
        recipient_user_id: str | None,
        worker_id: str | None,
        aux_scope_id: str | None,
    ) -> None:
        self.seq = seq
        self.space_id = space_id
        self.scope_kind = scope_kind
        self.scope_json = scope_json
        self.session_id = session_id
        self.recipient_user_id = recipient_user_id
        self.worker_id = worker_id
        self.aux_scope_id = aux_scope_id


def _utc_naive(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def prune_expired_space_changelog(
    db: Session | Engine,
    *,
    retention_days: int = 7,
    watermark_gc_days: int = 8,
    batch_size: int = 2000,
    now: datetime | None = None,
    prune_through_seq: int | None = None,
) -> dict[str, Any]:
    """Unified-lock changelog pruning & 8d watermark GC (`v2.20` Section C1.1, lines 68–98):
    - Runs in an independent `READ COMMITTED` transaction touching ZERO business source tables.
    - FIRST statement acquires `SELECT pg_advisory_xact_lock(2147483001, 1)` on PostgreSQL (`BEGIN IMMEDIATE` on SQLite)
      BEFORE reading or modifying `space_changelog`, `space_pruned_scope_watermarks`, or `space_acl_state`.
    - Preserves embedded `U+0000` and WTF-8 lone surrogates on SQLite via `CAST(col AS BLOB)` + `surrogatepass`.
    """
    if isinstance(db, Session):
        if db.in_transaction():
            conn_chk = db.connection()
            if _sqlite_conn_is_read_only(conn_chk):
                db.rollback()
                return {
                    "pruned_rows": 0,
                    "watermarks_upserted": 0,
                    "watermarks_gc_deleted": 0,
                    "pruned_through_seq": 0,
                }
            db.commit()
        bind = db.get_bind()
        engine = bind.engine if isinstance(bind, Connection) else bind
    else:
        engine = db

    if not isinstance(engine, Engine):
        return {
            "pruned_rows": 0,
            "watermarks_upserted": 0,
            "watermarks_gc_deleted": 0,
            "pruned_through_seq": 0,
        }
    with engine.connect() as probe_conn:
        if not has_phase2_changelog_schema(probe_conn):
            return {
                "pruned_rows": 0,
                "watermarks_upserted": 0,
                "watermarks_gc_deleted": 0,
                "pruned_through_seq": 0,
            }

    if engine.dialect.name == "sqlite":
        with engine.connect() as chk:
            if _sqlite_conn_is_read_only(chk):
                return {
                    "pruned_rows": 0,
                    "watermarks_upserted": 0,
                    "watermarks_gc_deleted": 0,
                    "pruned_through_seq": 0,
                }

    ref_now = _utc_naive(now) if now is not None else utcnow()
    cl_cutoff = ref_now - timedelta(days=int(retention_days))
    wm_cutoff = ref_now - timedelta(days=int(watermark_gc_days))
    eff_batch = max(1, int(batch_size))

    def _run_locked_tx(conn: Connection) -> dict[str, Any]:
        is_sqlite = conn.dialect.name == "sqlite"

        # 1. Select candidate changelog rows to prune
        decoded_rows: list[_DecodedChangelogRow] = []
        target_max_seq_by_space: dict[str, int] = {}

        if prune_through_seq is not None:
            p_bound = int(prune_through_seq)
            if is_sqlite:
                raw_rows = conn.execute(
                    text(
                        "SELECT seq, CAST(space_id AS BLOB), scope_kind, CAST(scope_json AS BLOB), "
                        "CAST(session_id AS BLOB), CAST(recipient_user_id AS BLOB), "
                        "CAST(worker_id AS BLOB), CAST(aux_scope_id AS BLOB) "
                        "FROM space_changelog "
                        "WHERE seq <= :p_seq "
                        "ORDER BY seq ASC LIMIT :lim"
                    ),
                    {"p_seq": p_bound, "lim": eff_batch},
                ).all()
            else:
                raw_rows = conn.execute(
                    text(
                        "SELECT seq, space_id, scope_kind, scope_json, "
                        "session_id, recipient_user_id, worker_id, aux_scope_id "
                        "FROM space_changelog "
                        "WHERE seq <= :p_seq "
                        "ORDER BY seq ASC LIMIT :lim"
                    ),
                    {"p_seq": p_bound, "lim": eff_batch},
                ).all()

            for r in raw_rows:
                r_seq = int(r[0])
                r_sp = _decode_sqlite_blob_or_text(r[1]) or ""
                decoded_rows.append(
                    _DecodedChangelogRow(
                        seq=r_seq,
                        space_id=r_sp,
                        scope_kind=str(r[2] or ""),
                        scope_json=_decode_sqlite_blob_or_text(r[3]) or "",
                        session_id=_decode_sqlite_blob_or_text(r[4]),
                        recipient_user_id=_decode_sqlite_blob_or_text(r[5]),
                        worker_id=_decode_sqlite_blob_or_text(r[6]),
                        aux_scope_id=_decode_sqlite_blob_or_text(r[7]),
                    )
                )
                if r_seq > target_max_seq_by_space.get(r_sp, 0):
                    target_max_seq_by_space[r_sp] = r_seq
            # If caller explicitly requested `prune_through_seq`, also advance spaces already in `space_acl_state`
            # whose `head_seq <= p_bound` when all rows `<= p_bound` have been drained.
            if len(raw_rows) < eff_batch and p_bound > 0:
                if is_sqlite:
                    st_rows = conn.execute(
                        text("SELECT CAST(space_id AS BLOB), head_seq FROM space_acl_state")
                    ).all()
                else:
                    st_rows = conn.execute(
                        text("SELECT space_id, head_seq FROM space_acl_state")
                    ).all()
                for st_r in st_rows:
                    st_sp = _decode_sqlite_blob_or_text(st_r[0]) or ""
                    st_head = int(st_r[1] or 0)
                    cand_p = min(p_bound, st_head)
                    if cand_p > target_max_seq_by_space.get(st_sp, 0):
                        target_max_seq_by_space[st_sp] = cand_p
        else:
            # Find per-space contiguous cutoff `MAX(seq) WHERE created_at < cl_cutoff`, then fetch up to `eff_batch` rows
            if is_sqlite:
                exp_spaces = conn.execute(
                    text(
                        "SELECT CAST(space_id AS BLOB), MAX(seq) "
                        "FROM space_changelog "
                        "WHERE created_at < :cl_cutoff "
                        "GROUP BY space_id"
                    ),
                    {"cl_cutoff": cl_cutoff},
                ).all()
            else:
                exp_spaces = conn.execute(
                    text(
                        "SELECT space_id, MAX(seq) "
                        "FROM space_changelog "
                        "WHERE created_at < :cl_cutoff "
                        "GROUP BY space_id"
                    ),
                    {"cl_cutoff": cl_cutoff},
                ).all()

            per_space_cap = {
                (_decode_sqlite_blob_or_text(r[0]) or ""): int(r[1])
                for r in exp_spaces
                if r[1] is not None
            }
            if per_space_cap:
                max_overall_cap = max(per_space_cap.values())
                if is_sqlite:
                    cand_rows = conn.execute(
                        text(
                            "SELECT seq, CAST(space_id AS BLOB), scope_kind, CAST(scope_json AS BLOB), "
                            "CAST(session_id AS BLOB), CAST(recipient_user_id AS BLOB), "
                            "CAST(worker_id AS BLOB), CAST(aux_scope_id AS BLOB) "
                            "FROM space_changelog "
                            "WHERE seq <= :max_cap "
                            "ORDER BY seq ASC LIMIT :lim"
                        ),
                        {"max_cap": max_overall_cap, "lim": eff_batch},
                    ).all()
                else:
                    cand_rows = conn.execute(
                        text(
                            "SELECT seq, space_id, scope_kind, scope_json, "
                            "session_id, recipient_user_id, worker_id, aux_scope_id "
                            "FROM space_changelog "
                            "WHERE seq <= :max_cap "
                            "ORDER BY seq ASC LIMIT :lim"
                        ),
                        {"max_cap": max_overall_cap, "lim": eff_batch},
                    ).all()

                for r in cand_rows:
                    r_seq = int(r[0])
                    r_sp = _decode_sqlite_blob_or_text(r[1]) or ""
                    sp_cap = per_space_cap.get(r_sp)
                    if sp_cap is None or r_seq > sp_cap:
                        continue
                    decoded_rows.append(
                        _DecodedChangelogRow(
                            seq=r_seq,
                            space_id=r_sp,
                            scope_kind=str(r[2] or ""),
                            scope_json=_decode_sqlite_blob_or_text(r[3]) or "",
                            session_id=_decode_sqlite_blob_or_text(r[4]),
                            recipient_user_id=_decode_sqlite_blob_or_text(r[5]),
                            worker_id=_decode_sqlite_blob_or_text(r[6]),
                            aux_scope_id=_decode_sqlite_blob_or_text(r[7]),
                        )
                    )
                    if r_seq > target_max_seq_by_space.get(r_sp, 0):
                        target_max_seq_by_space[r_sp] = r_seq

        # 2. Convert rows into aggregated `(space_id, wm_kind, scope_key) -> (wm_json, max_seq)` watermarks
        aggregated_wms: dict[tuple[str, str, str], tuple[str, int]] = {}
        for drow in decoded_rows:
            for wm_kind, wm_json in convert_changelog_row_to_watermarks(drow):
                scope_key = sha256_utf8_hex(wm_json)
                agg_key = (drow.space_id, wm_kind, scope_key)
                prev = aggregated_wms.get(agg_key)
                if prev is None or drow.seq > prev[1]:
                    aggregated_wms[agg_key] = (wm_json, drow.seq)

        # 3. Upsert watermarks into `space_pruned_scope_watermarks`
        for (sp_id, wm_kind, scope_key), (wm_json, max_seq) in aggregated_wms.items():
            if is_sqlite:
                conn.execute(
                    text(
                        "INSERT INTO space_pruned_scope_watermarks "
                        "(space_id, scope_kind, scope_key, scope_json, max_pruned_seq, pruned_at) "
                        "VALUES (CAST(:sp_b AS TEXT), :sk, :skey, CAST(:sj_b AS TEXT), :mseq, :pat) "
                        "ON CONFLICT(space_id, scope_kind, scope_key) DO UPDATE SET "
                        "max_pruned_seq = MAX(space_pruned_scope_watermarks.max_pruned_seq, excluded.max_pruned_seq), "
                        "scope_json = excluded.scope_json, "
                        "pruned_at = excluded.pruned_at"
                    ),
                    {
                        "sp_b": sp_id.encode("utf-8", "surrogatepass"),
                        "sk": wm_kind,
                        "skey": scope_key,
                        "sj_b": wm_json.encode("utf-8", "surrogatepass"),
                        "mseq": int(max_seq),
                        "pat": ref_now,
                    },
                )
            else:
                conn.execute(
                    text(
                        "INSERT INTO space_pruned_scope_watermarks "
                        "(space_id, scope_kind, scope_key, scope_json, max_pruned_seq, pruned_at) "
                        "VALUES (:sp, :sk, :skey, :sj, :mseq, :pat) "
                        "ON CONFLICT (space_id, scope_kind, scope_key) DO UPDATE SET "
                        "max_pruned_seq = GREATEST(space_pruned_scope_watermarks.max_pruned_seq, EXCLUDED.max_pruned_seq), "
                        "scope_json = EXCLUDED.scope_json, "
                        "pruned_at = EXCLUDED.pruned_at"
                    ),
                    {
                        "sp": sp_id,
                        "sk": wm_kind,
                        "skey": scope_key,
                        "sj": wm_json,
                        "mseq": int(max_seq),
                        "pat": ref_now,
                    },
                )

        # 4. Advance `space_acl_state.pruned_through_seq` (preserving `head_seq`!) and delete pruned `space_changelog` rows
        pruned_rows_count = 0
        for sp_id, p_seq in target_max_seq_by_space.items():
            if p_seq <= 0:
                continue
            if is_sqlite:
                conn.execute(
                    text(
                        "INSERT INTO space_acl_state "
                        "(space_id, acl_epoch, head_seq, pruned_through_seq, watermark_gc_floor_seq, updated_at) "
                        "VALUES (CAST(:sp_b AS TEXT), 1, :pseq, :pseq, 0, :now) "
                        "ON CONFLICT(space_id) DO UPDATE SET "
                        "head_seq = MAX(space_acl_state.head_seq, excluded.head_seq), "
                        "pruned_through_seq = MAX(space_acl_state.pruned_through_seq, :pseq), "
                        "updated_at = :now"
                    ),
                    {
                        "sp_b": sp_id.encode("utf-8", "surrogatepass"),
                        "pseq": int(p_seq),
                        "now": ref_now,
                    },
                )
                del_res = conn.execute(
                    text("DELETE FROM space_changelog WHERE space_id = CAST(:sp_b AS TEXT) AND seq <= :pseq"),
                    {"sp_b": sp_id.encode("utf-8", "surrogatepass"), "pseq": int(p_seq)},
                )
            else:
                conn.execute(
                    text(
                        "INSERT INTO space_acl_state "
                        "(space_id, acl_epoch, head_seq, pruned_through_seq, watermark_gc_floor_seq, updated_at) "
                        "VALUES (:sp, 1, :pseq, :pseq, 0, :now) "
                        "ON CONFLICT (space_id) DO UPDATE SET "
                        "head_seq = GREATEST(space_acl_state.head_seq, EXCLUDED.head_seq), "
                        "pruned_through_seq = GREATEST(space_acl_state.pruned_through_seq, :pseq), "
                        "updated_at = :now"
                    ),
                    {"sp": sp_id, "pseq": int(p_seq), "now": ref_now},
                )
                del_res = conn.execute(
                    text("DELETE FROM space_changelog WHERE space_id = :sp AND seq <= :pseq"),
                    {"sp": sp_id, "pseq": int(p_seq)},
                )
            pruned_rows_count += int(del_res.rowcount or 0)

        # 5. GC watermarks strictly older than `now - timedelta(days=watermark_gc_days)` (`pruned_at < wm_cutoff`;
        #    exact `8d` boundary `pruned_at == wm_cutoff` is RETAINED!) and fold `MAX(max_pruned_seq)` into `watermark_gc_floor_seq`.
        if is_sqlite:
            gc_groups = conn.execute(
                text(
                    "SELECT CAST(space_id AS BLOB), MAX(max_pruned_seq) "
                    "FROM space_pruned_scope_watermarks "
                    "WHERE pruned_at < :wm_cutoff "
                    "GROUP BY space_id"
                ),
                {"wm_cutoff": wm_cutoff},
            ).all()
        else:
            gc_groups = conn.execute(
                text(
                    "SELECT space_id, MAX(max_pruned_seq) "
                    "FROM space_pruned_scope_watermarks "
                    "WHERE pruned_at < :wm_cutoff "
                    "GROUP BY space_id"
                ),
                {"wm_cutoff": wm_cutoff},
            ).all()

        gc_deleted = 0
        if gc_groups:
            for gc_r in gc_groups:
                gc_sp = _decode_sqlite_blob_or_text(gc_r[0]) or ""
                gc_max_seq = int(gc_r[1] or 0)
                if gc_max_seq <= 0:
                    continue
                if is_sqlite:
                    conn.execute(
                        text(
                            "INSERT INTO space_acl_state "
                            "(space_id, acl_epoch, head_seq, pruned_through_seq, watermark_gc_floor_seq, updated_at) "
                            "VALUES (CAST(:sp_b AS TEXT), 1, :gseq, :gseq, :gseq, :now) "
                            "ON CONFLICT(space_id) DO UPDATE SET "
                            "head_seq = MAX(space_acl_state.head_seq, :gseq), "
                            "pruned_through_seq = MAX(space_acl_state.pruned_through_seq, :gseq), "
                            "watermark_gc_floor_seq = MAX(space_acl_state.watermark_gc_floor_seq, :gseq), "
                            "updated_at = :now"
                        ),
                        {
                            "sp_b": gc_sp.encode("utf-8", "surrogatepass"),
                            "gseq": gc_max_seq,
                            "now": ref_now,
                        },
                    )
                else:
                    conn.execute(
                        text(
                            "INSERT INTO space_acl_state "
                            "(space_id, acl_epoch, head_seq, pruned_through_seq, watermark_gc_floor_seq, updated_at) "
                            "VALUES (:sp, 1, :gseq, :gseq, :gseq, :now) "
                            "ON CONFLICT (space_id) DO UPDATE SET "
                            "head_seq = GREATEST(space_acl_state.head_seq, :gseq), "
                            "pruned_through_seq = GREATEST(space_acl_state.pruned_through_seq, :gseq), "
                            "watermark_gc_floor_seq = GREATEST(space_acl_state.watermark_gc_floor_seq, :gseq), "
                            "updated_at = :now"
                        ),
                        {"sp": gc_sp, "gseq": gc_max_seq, "now": ref_now},
                    )
            gc_res = conn.execute(
                text("DELETE FROM space_pruned_scope_watermarks WHERE pruned_at < :wm_cutoff"),
                {"wm_cutoff": wm_cutoff},
            )
            gc_deleted = int(gc_res.rowcount or 0)

        return {
            "pruned_rows": pruned_rows_count,
            "watermarks_upserted": len(aggregated_wms),
            "watermarks_gc_deleted": gc_deleted,
            "pruned_through_seq": max(target_max_seq_by_space.values(), default=0),
        }

    if engine.dialect.name == "postgresql":
        k1, k2 = PG_CHANGELOG_ADVISORY_LOCK
        with engine.connect().execution_options(isolation_level="READ COMMITTED") as pg_conn:
            with pg_conn.begin():
                # FIRST statement in independent READ COMMITTED transaction!
                pg_conn.execute(
                    text("SELECT pg_advisory_xact_lock(CAST(:k1 AS integer), CAST(:k2 AS integer))"),
                    {"k1": int(k1), "k2": int(k2)},
                )
                return _run_locked_tx(pg_conn)

    with engine.connect() as sq_conn:
        raw_sq = sq_conn.connection.dbapi_connection
        if raw_sq is not None and raw_sq.in_transaction:
            sq_conn.exec_driver_sql("COMMIT")
        sq_conn.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            res = _run_locked_tx(sq_conn)
            sq_conn.exec_driver_sql("COMMIT")
            return res
        except Exception:
            sq_conn.exec_driver_sql("ROLLBACK")
            raise
