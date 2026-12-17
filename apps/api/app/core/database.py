from __future__ import annotations

from collections.abc import Iterator
import json
from typing import Any

from sqlalchemy import MetaData, create_engine, event, inspect, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import NoInspectionAvailable
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    pass


def create_db_engine(database_url: str) -> Engine:
    if database_url.startswith("sqlite"):
        connect_args = {"check_same_thread": False, "timeout": 30}
        engine = create_engine(
            database_url,
            connect_args=connect_args,
            future=True,
            hide_parameters=True,
        )

        @event.listens_for(engine, "connect")
        def _configure_sqlite_connection(dbapi_connection, _connection_record) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA temp_store=MEMORY")
            cursor.execute("PRAGMA cache_size=-32000")
            cursor.execute("PRAGMA mmap_size=268435456")
            cursor.close()

        return engine
    return create_engine(database_url, future=True, hide_parameters=True)


def create_session_local(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False, future=True)


def _sqlite_conn_notification_has_autoindex(conn: Connection) -> bool:
    rows = conn.execute(text("PRAGMA index_list('notification_records')")).all()
    for row in rows:
        idx_name = str(row[1])
        is_unique = bool(row[2])
        origin = str(row[3]) if len(row) > 3 else ""
        is_partial = bool(row[4]) if len(row) > 4 else False
        if not is_unique or is_partial or origin != "u":
            continue
        info_rows = conn.execute(text(f"PRAGMA index_info('{idx_name}')")).all()
        cols = tuple(str(r[2]) for r in sorted(info_rows, key=lambda item: int(item[0])))
        if cols == ("space_id", "recipient_user_id", "transition_key"):
            return True
    return False


def _sqlite_notification_has_autoindex(engine: Engine) -> bool:
    if engine.dialect.name != "sqlite":
        return False
    try:
        inspector = inspect(engine)
    except NoInspectionAvailable:
        return False
    if not inspector.has_table("notification_records"):
        return False
    with engine.connect() as conn:
        return _sqlite_conn_notification_has_autoindex(conn)


def isolated_schema_metadata(engine: Engine | None = None) -> MetaData:
    # PostgreSQL ALTER-based FK DDL sets Constraint._create_rule. Never let one
    # engine's DDL mutate the shared ORM definition used by other engines.
    metadata = MetaData()
    for table in Base.metadata.tables.values():
        table.to_metadata(metadata)
    if (
        engine is not None
        and "notification_records" in metadata.tables
        and _sqlite_notification_has_autoindex(engine)
    ):
        notif_table = metadata.tables["notification_records"]
        notif_table.indexes.difference_update(
            {
                idx
                for idx in list(notif_table.indexes)
                if idx.name == "uq_notification_recipient_transition"
            }
        )
    return metadata


def init_database(engine: Engine) -> None:
    from app import models  # noqa: F401

    _ensure_compatible_columns(engine)
    isolated_schema_metadata(engine).create_all(bind=engine)
    _ensure_compatible_indexes(engine)
    _bootstrap_default_space(engine)
    _ensure_timeline_space_constraint(engine)
    _bootstrap_pending_notifications(engine)
    from app.core.resource_access import bootstrap_resource_access
    bootstrap_resource_access(engine)
    _ensure_phase2_ddl_and_settings(engine)


def _ensure_phase2_ddl_and_settings(engine: Engine) -> None:
    if not isinstance(engine, Engine):
        return
    from app.core.phase2_ddl import (
        ensure_sync_system_settings,
        has_phase2_changelog_schema,
        install_phase2_triggers,
    )

    with engine.connect() as read_conn:
        ready = has_phase2_changelog_schema(read_conn)
    if not ready:
        with engine.begin() as write_conn:
            install_phase2_triggers(write_conn)
    ensure_sync_system_settings(engine)


def _ensure_open_agent_profiles_schema(engine: Engine) -> None:
    """Upgrade existing live SQLite agent_profiles tables that still pin legacy providers."""
    if engine.dialect.name != "sqlite":
        return
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import String

    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        row = conn.execute(
            text(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'agent_profiles'"
            )
        ).first()
        sql_text = (row[0] or "").lower() if row is not None else ""
        normalized_profile_sql = " ".join(sql_text.replace('"', "").replace("`", "").split())
        needs_profile_rebuild = bool(
            normalized_profile_sql and "('codex', 'claude', 'opencode')" in normalized_profile_sql
        )
        rt_row = conn.execute(
            text(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'runtime_conversations'"
            )
        ).first()
        rt_sql = (rt_row[0] or "").lower() if rt_row is not None else ""
        normalized_rt_sql = " ".join(rt_sql.replace('"', "").replace("`", "").split())
        needs_runtime_rebuild = bool(normalized_rt_sql and "provider varchar(32)" in normalized_rt_sql)
        if not needs_profile_rebuild and not needs_runtime_rebuild:
            return
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        try:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                ops = Operations(MigrationContext.configure(conn))
                if needs_profile_rebuild:
                    existing_checks = {
                        chk.get("name")
                        for chk in inspect(conn).get_check_constraints("agent_profiles")
                        if chk.get("name")
                    }
                    with ops.batch_alter_table("agent_profiles") as batch:
                        batch.alter_column(
                            "provider",
                            existing_type=String(32),
                            type_=String(64),
                            existing_nullable=False,
                        )
                        if "ck_agent_profiles_provider" in existing_checks:
                            batch.drop_constraint("ck_agent_profiles_provider", type_="check")
                        batch.create_check_constraint(
                            "ck_agent_profiles_provider",
                            "length(trim(provider)) > 0",
                        )
                if needs_runtime_rebuild:
                    with ops.batch_alter_table("runtime_conversations") as batch:
                        batch.alter_column(
                            "provider",
                            existing_type=String(32),
                            type_=String(64),
                            existing_nullable=False,
                        )
                conn.exec_driver_sql("COMMIT")
            except Exception:
                conn.exec_driver_sql("ROLLBACK")
                raise
        finally:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")


def _extract_codex_backfill_lineage(raw_json: str | None) -> tuple[bool, str | None, str | None]:
    if not raw_json or "parent_thread_id" not in raw_json:
        return False, None, None
    try:
        parsed = json.loads(raw_json)
    except (TypeError, ValueError):
        return False, None, None

    found_parent: str | None = None
    found_role: str | None = None
    has_key = False

    def _walk(node: Any) -> None:
        nonlocal found_parent, found_role, has_key
        if isinstance(node, dict):
            if "parent_thread_id" in node:
                val = str(node.get("parent_thread_id") or "").strip()
                if val:
                    has_key = True
                    if not found_parent:
                        found_parent = val
            if not found_role:
                role_val = str(node.get("agent_role") or "").strip()
                if not role_val:
                    nick = str(node.get("agent_nickname") or "").strip()
                    apath = str(node.get("agent_path") or "").strip()
                    leaf = apath.replace("\\", "/").rstrip("/").split("/")[-1].strip() if apath else ""
                    role_val = f"{nick} ({leaf})" if (nick and leaf and nick != leaf) else (nick or leaf)
                if role_val:
                    found_role = role_val[:64]
            for key, child in node.items():
                if key in {"messages", "timeline"}:
                    continue
                if isinstance(child, str) and "parent_thread_id" in child and child.strip().startswith("{"):
                    try:
                        _walk(json.loads(child))
                    except ValueError:
                        pass
                elif isinstance(child, (dict, list)):
                    _walk(child)
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    _walk(item)

    _walk(parsed)
    return has_key, found_parent, found_role


SUBAGENT_BACKFILL_MARKER_KEY = "migration:subagent_lineage_backfill_v140"


def _resolve_backfill_marker_table(
    table_names: set[str],
    inspector: Any,
) -> tuple[str, set[str]] | None:
    for candidate in ("setting_entries", "settings"):
        if candidate not in table_names:
            continue
        cols = {col["name"] for col in inspector.get_columns(candidate)}
        if {"scope_type", "scope_id", "key"}.issubset(cols) and (
            "value_json" in cols or "value" in cols
        ):
            return candidate, cols
    return None


def _is_subagent_backfill_marked_done(
    conn: Connection,
    marker_info: tuple[str, set[str]] | None,
) -> bool:
    if marker_info is None:
        return False
    table_name, cols = marker_info
    val_col = "value_json" if "value_json" in cols else "value"
    row = conn.execute(
        text(
            f"SELECT {val_col} FROM {table_name} "
            "WHERE scope_type = 'system' AND scope_id = 'global' AND key = :key LIMIT 1"
        ),
        {"key": SUBAGENT_BACKFILL_MARKER_KEY},
    ).first()
    return bool(row is not None and str(row[0] or "").strip().strip('"') == "done")


def _write_subagent_backfill_marker(
    conn: Connection,
    marker_info: tuple[str, set[str]] | None,
) -> None:
    if marker_info is None:
        return
    from app.models import new_id, utcnow

    table_name, cols = marker_info
    val_col = "value_json" if "value_json" in cols else "value"
    stored_val = '"done"' if val_col == "value_json" else "done"
    now = utcnow()
    existing = conn.execute(
        text(
            f"SELECT 1 FROM {table_name} "
            "WHERE scope_type = 'system' AND scope_id = 'global' AND key = :key LIMIT 1"
        ),
        {"key": SUBAGENT_BACKFILL_MARKER_KEY},
    ).first()
    if existing is not None:
        set_parts = [f"{val_col} = :val"]
        params: dict[str, Any] = {"key": SUBAGENT_BACKFILL_MARKER_KEY, "val": stored_val}
        if "updated_at" in cols:
            set_parts.append("updated_at = :now")
            params["now"] = now
        conn.execute(
            text(
                f"UPDATE {table_name} SET {', '.join(set_parts)} "
                "WHERE scope_type = 'system' AND scope_id = 'global' AND key = :key"
            ),
            params,
        )
        return

    insert_cols = ["scope_type", "scope_id", "key", val_col]
    insert_vals = [":scope_type", ":scope_id", ":key", ":val"]
    params = {
        "scope_type": "system",
        "scope_id": "global",
        "key": SUBAGENT_BACKFILL_MARKER_KEY,
        "val": stored_val,
    }
    if "id" in cols:
        insert_cols.insert(0, "id")
        insert_vals.insert(0, ":id")
        params["id"] = new_id("set")
    if "created_at" in cols:
        insert_cols.append("created_at")
        insert_vals.append(":now")
        params["now"] = now
    if "updated_at" in cols:
        insert_cols.append("updated_at")
        insert_vals.append(":now")
        params["now"] = now
    conn.execute(
        text(
            f"INSERT INTO {table_name} ({', '.join(insert_cols)}) "
            f"VALUES ({', '.join(insert_vals)})"
        ),
        params,
    )


def _collect_subagent_backfill_updates(
    conn: Connection,
    columns: set[str],
) -> list[tuple[str, dict[str, Any]]]:
    updates: list[tuple[str, dict[str, Any]]] = []
    if {"id", "title", "display_title"}.issubset(columns):
        opencode_rows = conn.execute(
            text(
                "SELECT id FROM agent_sessions "
                "WHERE session_role = 'primary' "
                "AND backend IN ('opencode', 'OpenCode', 'OPENCODE') "
                "AND (LOWER(title) LIKE '%(@% subagent)' OR LOWER(display_title) LIKE '%(@% subagent)')"
            )
        ).mappings().all()
        for row in opencode_rows:
            updates.append(
                (
                    "UPDATE agent_sessions SET session_role = 'subagent' WHERE id = :row_id",
                    {"row_id": row["id"]},
                )
            )
    elif {"title", "display_title"}.issubset(columns):
        has_opencode = conn.execute(
            text(
                "SELECT 1 FROM agent_sessions "
                "WHERE session_role = 'primary' "
                "AND backend IN ('opencode', 'OpenCode', 'OPENCODE') "
                "AND (LOWER(title) LIKE '%(@% subagent)' OR LOWER(display_title) LIKE '%(@% subagent)') "
                "LIMIT 1"
            )
        ).first()
        if has_opencode is not None:
            updates.append(
                (
                    "UPDATE agent_sessions SET session_role = 'subagent' "
                    "WHERE session_role = 'primary' "
                    "AND backend IN ('opencode', 'OpenCode', 'OPENCODE') "
                    "AND (LOWER(title) LIKE '%(@% subagent)' OR LOWER(display_title) LIKE '%(@% subagent)')",
                    {},
                )
            )

    has_parent_col = "parent_session_id" in columns
    has_subrole_col = "subagent_role" in columns

    if {"id", "session_id", "runtime_session_ref"}.issubset(columns):
        select_cols = ["id", "session_id", "runtime_session_ref"]
        if has_parent_col:
            select_cols.append("parent_session_id")
        if has_subrole_col:
            select_cols.append("subagent_role")
        buddy_rows = conn.execute(
            text(
                f"SELECT {', '.join(select_cols)} FROM agent_sessions "
                "WHERE session_role = 'primary' "
                "AND backend IN ("
                "'claude', 'Claude', 'CLAUDE', "
                "'codebuddy', 'CodeBuddy', 'CODEBUDDY', "
                "'workbuddy', 'WorkBuddy', 'WORKBUDDY'"
                ") "
                "AND ("
                "session_id LIKE :sid_pattern "
                "OR LOWER(runtime_session_ref) LIKE :ref_fwd "
                "OR LOWER(runtime_session_ref) LIKE :ref_back"
                ")"
            ),
            {
                "sid_pattern": "%:agent-%",
                "ref_fwd": "%/subagents/agent-%",
                "ref_back": "%\\subagents\\agent-%",
            },
        ).mappings().all()
        for row in buddy_rows:
            sid = str(row["session_id"] or "")
            rt_ref = str(row["runtime_session_ref"] or "")
            extracted_parent: str | None = None
            if ":agent-" in sid:
                extracted_parent = sid.split(":agent-", 1)[0].strip() or None
            else:
                norm_ref = rt_ref.replace("\\", "/")
                idx = norm_ref.lower().rfind("/subagents/agent-")
                if idx > 0:
                    prefix = norm_ref[:idx].rstrip("/")
                    candidate_parent = prefix.rsplit("/", 1)[-1].strip() if prefix else ""
                    if candidate_parent and candidate_parent.lower() not in {
                        "projects",
                        ".claude",
                        ".codebuddy",
                        ".workbuddy",
                    }:
                        extracted_parent = candidate_parent
            if extracted_parent == sid:
                extracted_parent = None
            existing_parent = str(row.get("parent_session_id") or "").strip() if has_parent_col else ""
            existing_role = str(row.get("subagent_role") or "").strip() if has_subrole_col else ""
            assignments = ["session_role = 'subagent'"]
            params: dict[str, Any] = {"row_id": row["id"]}
            if has_parent_col:
                params["parent_id"] = existing_parent or extracted_parent
                assignments.append("parent_session_id = :parent_id")
            if has_subrole_col:
                params["sub_role"] = existing_role or "subagent"
                assignments.append("subagent_role = :sub_role")
            updates.append(
                (f"UPDATE agent_sessions SET {', '.join(assignments)} WHERE id = :row_id", params)
            )

    meta_predicates: list[str] = []
    codex_cols = ["id", "session_id"]
    if "metadata_json" in columns:
        codex_cols.append("metadata_json")
        meta_predicates.append("metadata_json LIKE '%parent_thread_id%'")
    if "runtime_metadata_json" in columns:
        codex_cols.append("runtime_metadata_json")
        meta_predicates.append("runtime_metadata_json LIKE '%parent_thread_id%'")
    if has_parent_col:
        codex_cols.append("parent_session_id")
    if has_subrole_col:
        codex_cols.append("subagent_role")
    if "id" in columns and "session_id" in columns and meta_predicates:
        codex_rows = conn.execute(
            text(
                f"SELECT {', '.join(codex_cols)} FROM agent_sessions "
                "WHERE session_role = 'primary' "
                "AND backend IN ('codex', 'Codex', 'CODEX') "
                f"AND ({' OR '.join(meta_predicates)})"
            )
        ).mappings().all()
        for row in codex_rows:
            sid = str(row["session_id"] or "")
            matched_meta, parent_meta, role_meta = _extract_codex_backfill_lineage(
                row.get("metadata_json")
            )
            matched_rt, parent_rt, role_rt = _extract_codex_backfill_lineage(
                row.get("runtime_metadata_json")
            )
            if not (matched_meta or matched_rt):
                continue
            extracted_parent = parent_meta or parent_rt
            if extracted_parent == sid:
                extracted_parent = None
            extracted_role = role_meta or role_rt or "subagent"
            existing_parent = str(row.get("parent_session_id") or "").strip() if has_parent_col else ""
            existing_role = str(row.get("subagent_role") or "").strip() if has_subrole_col else ""
            assignments = ["session_role = 'subagent'"]
            params = {"row_id": row["id"]}
            if has_parent_col:
                params["parent_id"] = existing_parent or extracted_parent
                assignments.append("parent_session_id = :parent_id")
            if has_subrole_col:
                params["sub_role"] = existing_role or extracted_role
                assignments.append("subagent_role = :sub_role")
            updates.append(
                (f"UPDATE agent_sessions SET {', '.join(assignments)} WHERE id = :row_id", params)
            )
    return updates


def _backfill_subagent_sessions(target: Engine | Connection) -> None:
    try:
        inspector = inspect(target)
    except NoInspectionAvailable:
        return
    table_names = set(inspector.get_table_names())
    if "agent_sessions" not in table_names:
        return
    columns = {column["name"] for column in inspector.get_columns("agent_sessions")}
    if not {"session_role", "backend"}.issubset(columns):
        return
    marker_info = _resolve_backfill_marker_table(table_names, inspector)

    if isinstance(target, Engine):
        with target.connect() as read_conn:
            if _is_subagent_backfill_marked_done(read_conn, marker_info):
                return
            if read_conn.execute(text("SELECT 1 FROM agent_sessions LIMIT 1")).first() is None:
                return
            pending_updates = _collect_subagent_backfill_updates(read_conn, columns)
        if pending_updates or marker_info is not None:
            with target.begin() as write_conn:
                for sql_stmt, stmt_params in pending_updates:
                    write_conn.execute(text(sql_stmt), stmt_params)
                _write_subagent_backfill_marker(write_conn, marker_info)
    else:
        if _is_subagent_backfill_marked_done(target, marker_info):
            return
        pending_updates = _collect_subagent_backfill_updates(target, columns)
        for sql_stmt, stmt_params in pending_updates:
            target.execute(text(sql_stmt), stmt_params)
        _write_subagent_backfill_marker(target, marker_info)


def _ensure_timeline_space_constraint(engine: Engine) -> None:
    from app.core.timeline_schema import upgrade_timeline_scope

    with engine.begin() as connection:
        upgrade_timeline_scope(connection)


def _ensure_compatible_columns(engine: Engine) -> None:
    """Small SQLite-compatible bootstrap migration for existing v1 installs."""
    inspector = inspect(engine)
    table_names = set(inspector.get_table_names())
    if "agent_sessions" not in table_names:
        return
    space_columns = {
        "agent_profiles": {"model_policy_json": "TEXT NOT NULL DEFAULT '{}'"},
        "workers": {
            "space_id": "VARCHAR(64)",
            "connection_mode": "VARCHAR(32) NOT NULL DEFAULT 'private'",
            "transport_state": "VARCHAR(64) NOT NULL DEFAULT 'polling'",
            "worker_version": "VARCHAR(64)",
            "max_concurrent_jobs": "INTEGER NOT NULL DEFAULT 2",
            "job_poll_interval_seconds": "INTEGER NOT NULL DEFAULT 5",
            "heartbeat_interval_seconds": "INTEGER NOT NULL DEFAULT 30",
        },
        "agent_sessions": {"space_id": "VARCHAR(64)"},
        "agent_timeline": {
            "space_id": "VARCHAR(64)",
            "updated_at": "DATETIME",
        },
        "agent_permissions": {"space_id": "VARCHAR(64)"},
        "provider_snapshots": {"space_id": "VARCHAR(64)"},
        "jobs": {
            "space_id": "VARCHAR(64)",
            "body_pruned_at": "DATETIME",
            "cold_mask": "INTEGER NOT NULL DEFAULT 0",
            "body_version": "INTEGER NOT NULL DEFAULT 1",
            "logical_revision": "INTEGER NOT NULL DEFAULT 1",
        },
        "events": {"space_id": "VARCHAR(64)"},
        "memories": {"space_id": "VARCHAR(64)"},
        "schedules": {"space_id": "VARCHAR(64)"},
        "invites": {"space_id": "VARCHAR(64)"},
        "access_tokens": {"space_id": "VARCHAR(64)", "expires_at": "DATETIME"},
        "session_tokens": {"step_up_verified_at": "DATETIME"},
        "remote_assist_tickets": {"grant_id": "VARCHAR(64)", "grant_version": "INTEGER"},
        "agent_task_executions": {"attempt_number": "INTEGER NOT NULL DEFAULT 1"},
    }
    existing = {column["name"] for column in inspector.get_columns("agent_sessions")}
    session_columns = {
        "display_title": "VARCHAR(240) NOT NULL DEFAULT ''",
        "custom_title": "VARCHAR(240)",
        "heuristic_title": "VARCHAR(240) NOT NULL DEFAULT ''",
        "llm_title": "VARCHAR(240)",
        "activity_summary": "TEXT NOT NULL DEFAULT ''",
        "last_activity_at": "DATETIME",
        "last_role": "VARCHAR(32) NOT NULL DEFAULT ''",
        "controls_json": "TEXT NOT NULL DEFAULT '{}'",
        "runtime_metadata_json": "TEXT NOT NULL DEFAULT '{}'",
        "archived_at": "DATETIME",
        "execution_status": "VARCHAR(32) NOT NULL DEFAULT 'unknown'",
        "execution_status_source": "VARCHAR(32) NOT NULL DEFAULT 'legacy'",
        "execution_status_seq": "INTEGER NOT NULL DEFAULT 0",
        "execution_status_observed_at": "DATETIME",
        "attention_status": "VARCHAR(32) NOT NULL DEFAULT 'none'",
        "attention_reason": "VARCHAR(32) NOT NULL DEFAULT ''",
        "attention_revision": "INTEGER NOT NULL DEFAULT 0",
        "attention_changed_at": "DATETIME",
        "session_role": "VARCHAR(16) NOT NULL DEFAULT 'primary'",
        "parent_session_id": "VARCHAR(180)",
        "subagent_role": "VARCHAR(64)",
    }
    if engine.dialect.name == "sqlite":
        with engine.begin() as conn:
            for table_name, columns in space_columns.items():
                if table_name not in table_names:
                    continue
                existing_columns = {column["name"] for column in inspector.get_columns(table_name)}
                for name, ddl in columns.items():
                    if name not in existing_columns:
                        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {name} {ddl}"))
                        existing_columns.add(name)
            for name, ddl in session_columns.items():
                if name not in existing:
                    conn.execute(text(f"ALTER TABLE agent_sessions ADD COLUMN {name} {ddl}"))
                    existing.add(name)
            status_projection = (
                "CASE status "
                "WHEN 'ready' THEN 'idle' "
                "WHEN 'queued' THEN 'queued' "
                "WHEN 'running' THEN 'running' "
                "WHEN 'needs_reply' THEN 'waiting_input' "
                "WHEN 'failed' THEN 'failed' "
                "WHEN 'terminated' THEN 'terminated' "
                "ELSE 'unknown' END"
                if "status" in existing
                else "'unknown'"
            )
            observed_fallbacks = [
                column for column in ("updated_at", "created_at") if column in existing
            ]
            observed_expression = "COALESCE(" + ", ".join(
                ["execution_status_observed_at", *observed_fallbacks, "CURRENT_TIMESTAMP"]
            ) + ")"
            approval_attention_predicate = (
                "status = 'needs_reply' AND COALESCE(attention_revision, 0) = 0"
                if "status" in existing
                else "0"
            )
            exec_backfill_where = (
                "(COALESCE(execution_status_source, '') IN ('', 'legacy') "
                f"AND COALESCE(execution_status, '') != {status_projection}) "
                "OR COALESCE(execution_status, '') IN ('', 'unknown') "
                "OR COALESCE(execution_status_source, '') = '' "
                "OR COALESCE(execution_status_seq, 0) < 1 "
                "OR execution_status_observed_at IS NULL"
            )
            if conn.execute(text(f"SELECT 1 FROM agent_sessions WHERE {exec_backfill_where} LIMIT 1")).first() is not None:
                conn.execute(
                    text(
                        "UPDATE agent_sessions SET "
                        f"execution_status = CASE WHEN COALESCE(execution_status_source, '') IN ('', 'legacy') OR COALESCE(execution_status, '') IN ('', 'unknown') THEN {status_projection} ELSE execution_status END, "
                        "execution_status_source = COALESCE(NULLIF(execution_status_source, ''), 'legacy'), "
                        "execution_status_seq = CASE WHEN COALESCE(execution_status_seq, 0) < 1 THEN 1 ELSE execution_status_seq END, "
                        f"execution_status_observed_at = {observed_expression} "
                        f"WHERE {exec_backfill_where}"
                    )
                )
            if "status" in existing:
                if conn.execute(text(f"SELECT 1 FROM agent_sessions WHERE {approval_attention_predicate} LIMIT 1")).first() is not None:
                    conn.execute(
                        text(
                            "UPDATE agent_sessions SET "
                            "attention_status = 'unseen', "
                            "attention_reason = 'approval', "
                            "attention_revision = 1, "
                            "attention_changed_at = CASE "
                            "WHEN COALESCE(attention_changed_at, '') = '' "
                            f"THEN {observed_expression} ELSE attention_changed_at END "
                            f"WHERE {approval_attention_predicate}"
                        )
                    )
            execution_columns = (
                {column["name"] for column in inspector.get_columns("agent_task_executions")}
                if "agent_task_executions" in table_names
                else set()
            )
            if "agent_task_executions" in table_names and "attempt_number" not in execution_columns:
                execution_columns.add("attempt_number")
            if {"id", "space_id", "task_id", "attempt_number", "created_at"}.issubset(execution_columns):
                attempt_expr = (
                    "SELECT COUNT(*) FROM agent_task_executions AS earlier "
                    "WHERE COALESCE(earlier.space_id, '') = "
                    "COALESCE(agent_task_executions.space_id, '') "
                    "AND earlier.task_id = agent_task_executions.task_id "
                    "AND ("
                    "COALESCE(earlier.created_at, '') < "
                    "COALESCE(agent_task_executions.created_at, '') "
                    "OR ("
                    "COALESCE(earlier.created_at, '') = "
                    "COALESCE(agent_task_executions.created_at, '') "
                    "AND earlier.id <= agent_task_executions.id"
                    ")"
                    ")"
                )
                if conn.execute(
                    text(
                        "SELECT 1 FROM agent_task_executions "
                        f"WHERE COALESCE(attempt_number, 0) != ({attempt_expr}) LIMIT 1"
                    )
                ).first() is not None:
                    conn.execute(
                        text(
                            "UPDATE agent_task_executions "
                            f"SET attempt_number = ({attempt_expr}) "
                            f"WHERE COALESCE(attempt_number, 0) != ({attempt_expr})"
                        )
                    )
            if "agent_timeline" in table_names:
                has_null_timeline_upd = conn.execute(
                    text("SELECT 1 FROM agent_timeline WHERE updated_at IS NULL LIMIT 1")
                ).first()
                if has_null_timeline_upd is not None:
                    conn.execute(
                        text(
                            "UPDATE agent_timeline "
                            "SET updated_at = COALESCE(updated_at, created_at, CURRENT_TIMESTAMP) "
                            "WHERE updated_at IS NULL"
                        )
                    )
    elif (
        "access_tokens" in table_names
        or "session_tokens" in table_names
        or "remote_assist_tickets" in table_names
        or "jobs" in table_names
    ):
        with engine.begin() as conn:
            if "access_tokens" in table_names:
                existing_token_cols = {column["name"] for column in inspector.get_columns("access_tokens")}
                if "expires_at" not in existing_token_cols:
                    conn.execute(text("ALTER TABLE access_tokens ADD COLUMN expires_at TIMESTAMP"))
            if "session_tokens" in table_names:
                existing_session_cols = {column["name"] for column in inspector.get_columns("session_tokens")}
                if "step_up_verified_at" not in existing_session_cols:
                    conn.execute(text("ALTER TABLE session_tokens ADD COLUMN step_up_verified_at TIMESTAMP"))
            if "remote_assist_tickets" in table_names:
                existing_rat_cols = {column["name"] for column in inspector.get_columns("remote_assist_tickets")}
                if "grant_id" not in existing_rat_cols:
                    conn.execute(text("ALTER TABLE remote_assist_tickets ADD COLUMN grant_id VARCHAR(64)"))
                if "grant_version" not in existing_rat_cols:
                    conn.execute(text("ALTER TABLE remote_assist_tickets ADD COLUMN grant_version INTEGER"))
            if "jobs" in table_names:
                existing_job_cols = {column["name"] for column in inspector.get_columns("jobs")}
                if "body_pruned_at" not in existing_job_cols:
                    conn.execute(text("ALTER TABLE jobs ADD COLUMN body_pruned_at TIMESTAMP"))
                if "cold_mask" not in existing_job_cols:
                    conn.execute(text("ALTER TABLE jobs ADD COLUMN cold_mask INTEGER NOT NULL DEFAULT 0"))
                if "body_version" not in existing_job_cols:
                    conn.execute(text("ALTER TABLE jobs ADD COLUMN body_version INTEGER NOT NULL DEFAULT 1"))
                if "logical_revision" not in existing_job_cols:
                    conn.execute(text("ALTER TABLE jobs ADD COLUMN logical_revision INTEGER NOT NULL DEFAULT 1"))
    isolated_schema_metadata(engine).create_all(bind=engine)
    _ensure_open_agent_profiles_schema(engine)
    _backfill_subagent_sessions(engine)


def _ensure_compatible_indexes(engine: Engine) -> None:
    """Add query-shaping indexes that older SQLite installs may be missing."""
    if engine.dialect.name != "sqlite":
        return
    inspector = inspect(engine)
    table_names = set(inspector.get_table_names())
    table_columns = {
        table_name: {column["name"] for column in inspector.get_columns(table_name)}
        for table_name in table_names
    }
    index_statements = {
        "jobs": [
            ("ix_jobs_space_created_at", "CREATE INDEX IF NOT EXISTS ix_jobs_space_created_at ON jobs (space_id, created_at DESC)", {"space_id", "created_at"}),
            ("ix_jobs_space_target_updated_at", "CREATE INDEX IF NOT EXISTS ix_jobs_space_target_updated_at ON jobs (space_id, target_session_id, updated_at DESC)", {"space_id", "target_session_id", "updated_at"}),
            ("ix_jobs_space_status_claimed_at", "CREATE INDEX IF NOT EXISTS ix_jobs_space_status_claimed_at ON jobs (space_id, status, claimed_at)", {"space_id", "status", "claimed_at"}),
            ("ix_jobs_space_worker_created", "CREATE INDEX IF NOT EXISTS ix_jobs_space_worker_created ON jobs (space_id, worker_id, created_at DESC)", {"space_id", "worker_id", "created_at"}),
            ("ix_jobs_file_body_retention", "CREATE INDEX IF NOT EXISTS ix_jobs_file_body_retention ON jobs (kind, body_pruned_at, completed_at)", {"kind", "body_pruned_at", "completed_at"}),
        ],
        "agent_sessions": [
            ("ix_agent_sessions_space_archived_activity", "CREATE INDEX IF NOT EXISTS ix_agent_sessions_space_archived_activity ON agent_sessions (space_id, archived_at, last_activity_at DESC)", {"space_id", "archived_at", "last_activity_at"}),
            ("ix_agent_sessions_space_updated_session", "CREATE INDEX IF NOT EXISTS ix_agent_sessions_space_updated_session ON agent_sessions (space_id, updated_at ASC, session_id ASC)", {"space_id", "updated_at", "session_id"}),
            ("ix_agent_sessions_space_updated_sid", "CREATE INDEX IF NOT EXISTS ix_agent_sessions_space_updated_sid ON agent_sessions (space_id, updated_at ASC, session_id ASC)", {"space_id", "updated_at", "session_id"}),
            ("ix_agent_sessions_session_role", "CREATE INDEX IF NOT EXISTS ix_agent_sessions_session_role ON agent_sessions (session_role)", {"session_role"}),
            ("ix_agent_sessions_parent_session_id", "CREATE INDEX IF NOT EXISTS ix_agent_sessions_parent_session_id ON agent_sessions (parent_session_id)", {"parent_session_id"}),
            ("ix_agent_sessions_space_parent", "CREATE INDEX IF NOT EXISTS ix_agent_sessions_space_parent ON agent_sessions (space_id, parent_session_id)", {"space_id", "parent_session_id"}),
        ],
        "agent_permissions": [
            ("ix_agent_permissions_space_session_status", "CREATE INDEX IF NOT EXISTS ix_agent_permissions_space_session_status ON agent_permissions (space_id, session_id, status)", {"space_id", "session_id", "status"}),
            ("ix_agent_permissions_space_resolved_created", "CREATE INDEX IF NOT EXISTS ix_agent_permissions_space_resolved_created ON agent_permissions (space_id, resolved_at, created_at, permission_id)", {"space_id", "resolved_at", "created_at", "permission_id"}),
        ],
        "organization_assignments": [
            ("ix_org_assignments_space_resp_state", "CREATE INDEX IF NOT EXISTS ix_org_assignments_space_resp_state ON organization_assignments (space_id, responsibility_id, state)", {"space_id", "responsibility_id", "state"}),
        ],
        "organization_decisions": [
            ("ix_org_decisions_space_obj_kind_created", "CREATE INDEX IF NOT EXISTS ix_org_decisions_space_obj_kind_created ON organization_decisions (space_id, objective_id, kind, created_at DESC)", {"space_id", "objective_id", "kind", "created_at"}),
        ],
        "organization_work_links": [
            ("ix_org_work_links_space_obj_created", "CREATE INDEX IF NOT EXISTS ix_org_work_links_space_obj_created ON organization_work_links (space_id, objective_id, created_at ASC)", {"space_id", "objective_id", "created_at"}),
        ],
        "organization_signals": [
            ("ix_org_signals_space_obj_state", "CREATE INDEX IF NOT EXISTS ix_org_signals_space_obj_state ON organization_signals (space_id, objective_id, state)", {"space_id", "objective_id", "state"}),
        ],
        "agent_timeline": [
            ("ix_agent_timeline_space_session_created_seq", "CREATE INDEX IF NOT EXISTS ix_agent_timeline_space_session_created_seq ON agent_timeline (space_id, session_id, created_at DESC, seq DESC)", {"space_id", "session_id", "created_at", "seq"}),
            ("ix_agent_timeline_space_session_updated_id", "CREATE INDEX IF NOT EXISTS ix_agent_timeline_space_session_updated_id ON agent_timeline (space_id, session_id, updated_at ASC, seq ASC)", {"space_id", "session_id", "updated_at", "seq"}),
        ],
        "agent_tasks": [
            ("ix_agent_tasks_space_status_updated", "CREATE INDEX IF NOT EXISTS ix_agent_tasks_space_status_updated ON agent_tasks (space_id, status, updated_at DESC)", {"space_id", "status", "updated_at"}),
        ],
        "agent_artifacts": [
            ("ix_agent_artifacts_space_task_created", "CREATE INDEX IF NOT EXISTS ix_agent_artifacts_space_task_created ON agent_artifacts (space_id, task_id, created_at DESC)", {"space_id", "task_id", "created_at"}),
        ],
        "agent_task_executions": [
            ("uq_agent_task_executions_space_task_attempt", "CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_task_executions_space_task_attempt ON agent_task_executions (space_id, task_id, attempt_number)", {"space_id", "task_id", "attempt_number"}),
            ("ix_agent_task_executions_space_task_updated", "CREATE INDEX IF NOT EXISTS ix_agent_task_executions_space_task_updated ON agent_task_executions (space_id, task_id, updated_at DESC)", {"space_id", "task_id", "updated_at"}),
            ("ix_agent_task_executions_space_job", "CREATE INDEX IF NOT EXISTS ix_agent_task_executions_space_job ON agent_task_executions (space_id, job_id)", {"space_id", "job_id"}),
        ],
        "notification_records": [
            (
                "ix_notification_recipient_created",
                "CREATE INDEX IF NOT EXISTS ix_notification_recipient_created "
                "ON notification_records (space_id, recipient_user_id, created_at DESC)",
                {"space_id", "recipient_user_id", "created_at"},
            ),
        ],
        "notification_deliveries": [
            (
                "uq_notification_delivery_record_device",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_notification_delivery_record_device "
                "ON notification_deliveries (notification_record_id, push_device_id)",
                {"notification_record_id", "push_device_id"},
            ),
            (
                "ix_notification_delivery_dispatch",
                "CREATE INDEX IF NOT EXISTS ix_notification_delivery_dispatch "
                "ON notification_deliveries (status, next_attempt_at, created_at)",
                {"status", "next_attempt_at", "created_at"},
            ),
            (
                "ix_notification_delivery_receipt_dispatch",
                "CREATE INDEX IF NOT EXISTS ix_notification_delivery_receipt_dispatch "
                "ON notification_deliveries (status, receipt_next_attempt_at, ticketed_at)",
                {"status", "receipt_next_attempt_at", "ticketed_at"},
            ),
        ],
    }
    index_statements["events"] = [
        (
            "ix_events_space_created_at",
            "CREATE INDEX IF NOT EXISTS ix_events_space_created_at ON events (space_id, created_at DESC)",
            {"space_id", "created_at"},
        ),
    ]
    with engine.begin() as conn:
        for table_name, statements in index_statements.items():
            if table_name not in table_names:
                continue
            columns = table_columns.get(table_name, set())
            existing_indexes = {
                str(row[1])
                for row in conn.execute(text(f"PRAGMA index_list('{table_name}')")).all()
            }
            for idx_name, statement, required_columns in statements:
                if not required_columns.issubset(columns):
                    continue
                if idx_name not in existing_indexes:
                    conn.execute(text(statement))
                    existing_indexes.add(idx_name)

        # Drop left-prefix redundant ix_events_space_id ONLY after verifying non-partial ix_events_space_created_at exists.
        # Keep ix_events_event_id untouched.
        if "events" in table_names:
            event_idx_rows = conn.execute(text("PRAGMA index_list('events')")).all()
            has_non_partial_space_created = any(
                str(r[1]) == "ix_events_space_created_at" and not (bool(r[4]) if len(r) > 4 else False)
                for r in event_idx_rows
            )
            has_redundant_space_idx = any(str(r[1]) == "ix_events_space_id" for r in event_idx_rows)
            if has_non_partial_space_created and has_redundant_space_idx:
                conn.execute(text("DROP INDEX IF EXISTS ix_events_space_id"))

        # Deduplicate notification_records (space_id, recipient_user_id, transition_key) uniqueness:
        # drop named uq_notification_recipient_transition ONLY when a table-level unique autoindex already covers it;
        # otherwise ensure uq_notification_recipient_transition exists once.
        if "notification_records" in table_names:
            notif_cols = table_columns.get("notification_records", set())
            notif_idx_names = {
                str(r[1]) for r in conn.execute(text("PRAGMA index_list('notification_records')")).all()
            }
            if _sqlite_conn_notification_has_autoindex(conn):
                if "uq_notification_recipient_transition" in notif_idx_names:
                    conn.execute(text("DROP INDEX IF EXISTS uq_notification_recipient_transition"))
            elif (
                {"space_id", "recipient_user_id", "transition_key"}.issubset(notif_cols)
                and "uq_notification_recipient_transition" not in notif_idx_names
            ):
                conn.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_notification_recipient_transition "
                        "ON notification_records (space_id, recipient_user_id, transition_key)"
                    )
                )


def _bootstrap_default_space(engine: Engine) -> None:
    from app.models import AccessToken, AgentArtifact, AgentPermission, AgentSession, AgentTask, AgentTaskExecution, AgentTimeline, Event, Invite, Job, Memory, ProviderSnapshot, Schedule, SettingEntry, Space, SpaceMembership, User, Worker, WorkerEnrollment

    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False, future=True)
    with SessionLocal() as db:
        users = db.query(User).order_by(User.created_at.asc()).all()
        if not users and db.query(Space).count() == 0 and db.query(Worker).count() == 0:
            return
        space = db.query(Space).order_by(Space.created_at.asc()).first()
        migrating_legacy_users = space is None
        if space is None:
            owner = users[0] if users else None
            space_name = f"{owner.email.split('@', 1)[0]} space" if owner is not None else "default space"
            slug = "default"
            suffix = 2
            while db.query(Space.space_id).filter(Space.slug == slug).first() is not None:
                slug = f"default-{suffix}"
                suffix += 1
            space = Space(
                space_id=f"spc_bootstrap_{suffix}" if db.query(Space).count() > 0 else "spc_default",
                name=space_name,
                slug=slug,
                mode="private",
                created_by=owner.id if owner is not None else None,
            )
            db.add(space)
            db.flush()
        # Only pre-Space databases need this one-time membership adoption.
        # Re-running it on normal startup grants team-only users access to the
        # personal default space and resurrects deliberately revoked members.
        for user in users if migrating_legacy_users else []:
            membership = (
                db.query(SpaceMembership)
                .filter(SpaceMembership.space_id == space.space_id, SpaceMembership.user_id == user.id)
                .one_or_none()
            )
            if membership is None:
                db.add(SpaceMembership(space_id=space.space_id, user_id=user.id, role=user.role))
        business_tables = (
            Worker,
            AgentSession,
            AgentTask,
            AgentTaskExecution,
            AgentArtifact,
            AgentTimeline,
            AgentPermission,
            ProviderSnapshot,
            Job,
            Event,
            Memory,
            Schedule,
            Invite,
            AccessToken,
            WorkerEnrollment,
            SettingEntry,
        )
        changed = bool(db.new or db.dirty or db.deleted)
        for model in business_tables:
            if hasattr(model, "space_id"):
                if db.query(model.id).filter(model.space_id.is_(None)).first() is not None:
                    db.query(model).filter(model.space_id.is_(None)).update({"space_id": space.space_id}, synchronize_session=False)
                    changed = True
        if db.query(SpaceMembership.id).filter(SpaceMembership.space_id.is_(None)).first() is not None:
            db.query(SpaceMembership).filter(SpaceMembership.space_id.is_(None)).delete(synchronize_session=False)
            changed = True
        if changed:
            db.commit()


MAX_STARTUP_SUMMARY_REPAIR_BATCHES = 10


def _bootstrap_pending_notifications(engine: Engine) -> None:
    from app.core.notifications import backfill_pending_notification_records
    from app.services import SUMMARY_REPAIR_MAX_BATCH, reconcile_missing_summary_timeline_rows

    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False, future=True)
    with SessionLocal() as db:
        added_notifications = backfill_pending_notification_records(db)
        if added_notifications or db.new or db.dirty or db.deleted:
            db.commit()
        for _ in range(MAX_STARTUP_SUMMARY_REPAIR_BATCHES):
            repaired_summaries = reconcile_missing_summary_timeline_rows(
                db,
                limit=SUMMARY_REPAIR_MAX_BATCH,
            )
            if repaired_summaries or db.new or db.dirty or db.deleted:
                db.commit()
            if repaired_summaries < SUMMARY_REPAIR_MAX_BATCH:
                break


def reset_database(engine: Engine) -> None:
    from app import models  # noqa: F401
    from app.core.phase2_ddl import uninstall_phase2_triggers

    with engine.begin() as conn:
        uninstall_phase2_triggers(conn)
    isolated_schema_metadata().drop_all(bind=engine)
    isolated_schema_metadata(engine).create_all(bind=engine)
    _ensure_open_agent_profiles_schema(engine)
    _bootstrap_default_space(engine)
    _ensure_phase2_ddl_and_settings(engine)


def session_scope(SessionLocal: sessionmaker[Session]) -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
