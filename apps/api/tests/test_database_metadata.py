from sqlalchemy import create_mock_engine, inspect

from app import models  # noqa: F401
from app.core import database


def test_api_postgres_bootstrap_does_not_remove_subsequent_sqlite_foreign_keys(tmp_path, monkeypatch):
    original = {constraint: constraint._create_rule
                for table in database.Base.metadata.tables.values()
                for constraint in table.foreign_key_constraints}
    postgres = create_mock_engine("postgresql://", lambda *args, **kwargs: None)
    # These bootstrap repairs need a real database; the regression is the DDL
    # performed by init_database before them, including cyclic ALTER FKs.
    with monkeypatch.context() as patch:
        for name in ("_ensure_compatible_columns", "_ensure_compatible_indexes", "_bootstrap_default_space",
                     "_ensure_timeline_space_constraint", "_bootstrap_pending_notifications"):
            patch.setattr(database, name, lambda engine: None)
        patch.setattr("app.core.resource_access.bootstrap_resource_access", lambda engine: None)
        database.init_database(postgres)
    assert all(constraint._create_rule is rule for constraint, rule in original.items())

    engine = database.create_db_engine(f"sqlite+pysqlite:///{(tmp_path / 'after-postgres.db').as_posix()}")
    try:
        database.init_database(engine)
        inspector = inspect(engine)
        for name in ("work_execution_links", "work_checkpoints", "work_runs", "work_task_heads"):
            expected = {constraint.name for constraint in database.Base.metadata.tables[name].foreign_key_constraints}
            actual = {constraint["name"] for constraint in inspector.get_foreign_keys(name)}
            assert actual == expected, name
    finally:
        engine.dispose()


def test_backfill_subagent_sessions_mock_connection_guard_and_o1_startup_marker(tmp_path):
    from sqlalchemy import event, text

    # 1. MockConnection raises NoInspectionAvailable on inspect(); _backfill_subagent_sessions must not fail
    mock_pg = create_mock_engine("postgresql://", lambda *args, **kwargs: None)
    database._backfill_subagent_sessions(mock_pg)

    # 2. Real SQLite DB: first pass backfills Codex/Claude/OpenCode using index-friendly IN (...) and writes marker;
    #    second pass exits in O(1) without scanning agent_sessions!
    engine = database.create_db_engine(f"sqlite+pysqlite:///{(tmp_path / 'marker-boot.db').as_posix()}")
    try:
        database.init_database(engine)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO spaces (space_id, name, slug, mode, created_at) "
                    "VALUES ('spc_m', 'Marker', 'marker', 'private', CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO agent_sessions ("
                    "id, space_id, session_id, backend, worker_id, workspace_root, project_name, "
                    "namespace, mode, runtime_session_ref, status, session_role, title, display_title, "
                    "heuristic_title, activity_summary, last_message, last_role, controls_json, "
                    "runtime_metadata_json, metadata_json, execution_status, execution_status_source, "
                    "execution_status_seq, attention_status, attention_reason, attention_revision, "
                    "created_at, updated_at"
                    ") VALUES ("
                    "'ses_m1', 'spc_m', 'codex-child-1', 'Codex', 'w1', '/repo', 'repo', "
                    "'default', 'handoff_required', 'codex/codex-child-1', 'ready', 'primary', 'Child', 'Child', "
                    "'Child', '', '', '', '{}', "
                    "'{\"parent_thread_id\":\"codex-parent-1\",\"agent_role\":\"research\"}', '{}', "
                    "'idle', 'legacy', 1, 'none', '', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP"
                    ")"
                )
            )

        executed_sql: list[str] = []

        def _record_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
            executed_sql.append(statement)

        event.listen(engine, "before_cursor_execute", _record_sql)
        try:
            database._backfill_subagent_sessions(engine)
            assert any("backend IN ('codex', 'Codex', 'CODEX')" in s for s in executed_sql)
            assert not any("LOWER(backend)" in s for s in executed_sql)

            with engine.connect() as conn:
                row = conn.execute(
                    text(
                        "SELECT session_role, parent_session_id, subagent_role "
                        "FROM agent_sessions WHERE id = 'ses_m1'"
                    )
                ).mappings().one()
                assert row["session_role"] == "subagent"
                assert row["parent_session_id"] == "codex-parent-1"
                assert row["subagent_role"] == "research"

                marker = conn.execute(
                    text(
                        "SELECT value_json FROM setting_entries "
                        "WHERE scope_type = 'system' AND scope_id = 'global' "
                        "AND key = 'migration:subagent_lineage_backfill_v140'"
                    )
                ).scalar_one()
                assert marker.strip('"') == "done"

            # Second startup call hits O(1) marker and never scans or updates agent_sessions!
            executed_sql.clear()
            database._backfill_subagent_sessions(engine)
            agent_session_queries = [
                s for s in executed_sql if "FROM agent_sessions" in s or "UPDATE agent_sessions" in s
            ]
            assert agent_session_queries == []
        finally:
            event.remove(engine, "before_cursor_execute", _record_sql)
    finally:
        engine.dispose()

