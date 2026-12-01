import importlib.util
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
import sqlalchemy as sa


def test_receipt_lookup_avoids_space_history_scan_and_preserves_events(monkeypatch):
    path = Path(__file__).parents[1] / "alembic/versions/0029_job_progress_index.py"
    spec = importlib.util.spec_from_file_location("progress_index_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE events (space_id TEXT, source_type TEXT, source_id TEXT, event_type TEXT, created_at TEXT)")
        connection.exec_driver_sql("CREATE INDEX ix_events_space_created_at ON events (space_id, created_at)")
        connection.exec_driver_sql("INSERT INTO events VALUES ('space', 'worker', 'worker', 'heartbeat', '2026-11-08')")
        connection.exec_driver_sql("INSERT INTO events VALUES ('space', 'job', 'wanted', 'job.progress', '2026-11-08')")
        query = "SELECT * FROM events WHERE space_id=? AND source_type=? AND source_id=? AND event_type=? ORDER BY created_at"
        args = ("space", "job", "wanted", "job.progress")
        original = connection.exec_driver_sql(query, args).all()
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        migration.upgrade()
        plan = connection.exec_driver_sql("EXPLAIN QUERY PLAN " + query, args).all()
        assert any("ix_events_job_progress" in row[-1] for row in plan)
        assert connection.exec_driver_sql(query, args).all() == original
        migration.downgrade()
        assert connection.exec_driver_sql("SELECT COUNT(*) FROM events").scalar_one() == 2
