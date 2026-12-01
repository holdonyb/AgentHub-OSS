from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import inspect, text

from app.core.database import create_db_engine, init_database

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def migration(tmp_path, monkeypatch):
    url = "sqlite+pysqlite:///" + (tmp_path / "organization.db").as_posix()
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", url)
    config = Config(str(ROOT / "apps/api/alembic.ini"))
    engine = create_db_engine(url)
    command.upgrade(config, "head")
    command.downgrade(config, "0027_shared_skills")
    yield config, engine
    engine.dispose()


@pytest.mark.parametrize("bootstrap", [False, True])
def test_migration_accepts_fresh_and_already_bootstrapped_database(migration, bootstrap):
    config, engine = migration
    if bootstrap:
        init_database(engine)
    command.upgrade(config, "0028_organization")
    assert "organization_mandates" in inspect(engine).get_table_names()
    with engine.connect() as db:
        assert db.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0028_organization"
    command.upgrade(config, "head")
    if not bootstrap:
        command.downgrade(config, "0027_shared_skills")
        assert "organization_objectives" not in inspect(engine).get_table_names()


def test_partial_bootstrap_is_rejected(migration):
    config, engine = migration
    init_database(engine)
    with engine.begin() as db:
        db.execute(text("DROP TABLE organization_signals"))
    with pytest.raises(RuntimeError, match="partial organization"):
        command.upgrade(config, "head")
