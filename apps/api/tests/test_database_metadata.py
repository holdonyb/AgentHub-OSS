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
