import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from app.core.database import create_db_engine
from app.core.timeline_schema import OLD, NEW, downgrade_timeline_scope, upgrade_timeline_scope


def test_timeline_upgrade_preserves_rows_indexes_and_is_repeatable(tmp_path):
    engine = create_db_engine(f"sqlite:///{tmp_path / 'timeline.db'}")
    with engine.begin() as connection:
        connection.execute(text(f"CREATE TABLE agent_timeline (id TEXT PRIMARY KEY, space_id TEXT, session_id TEXT NOT NULL, seq INTEGER NOT NULL, text TEXT, CONSTRAINT {OLD} UNIQUE(session_id,seq))"))
        connection.execute(text("CREATE INDEX ix_timeline_text ON agent_timeline(text)"))
        connection.execute(text("INSERT INTO agent_timeline VALUES ('a','one','same-provider-session',1,'original report')"))
        upgrade_timeline_scope(connection)
        upgrade_timeline_scope(connection)
        assert connection.execute(text("SELECT text FROM agent_timeline WHERE id='a'")).scalar() == 'original report'
        connection.execute(text("INSERT INTO agent_timeline VALUES ('b','two','same-provider-session',1,'other report')"))
        assert 'ix_timeline_text' in {item['name'] for item in inspect(connection).get_indexes('agent_timeline')}
        assert NEW in {item['name'] for item in inspect(connection).get_unique_constraints('agent_timeline')}
    with engine.begin() as connection:
        with pytest.raises(IntegrityError):
            connection.execute(text("INSERT INTO agent_timeline VALUES ('c','one','same-provider-session',1,'duplicate')"))
    with engine.begin() as connection:
        with pytest.raises(RuntimeError, match='multiple Spaces'):
            downgrade_timeline_scope(connection)
        assert connection.execute(text('SELECT count(*) FROM agent_timeline')).scalar() == 2
        connection.execute(text("DELETE FROM agent_timeline WHERE id='b'"))
        downgrade_timeline_scope(connection)
        downgrade_timeline_scope(connection)
        assert OLD in {item['name'] for item in inspect(connection).get_unique_constraints('agent_timeline')}
        assert connection.execute(text("SELECT text FROM agent_timeline WHERE id='a'")).scalar() == 'original report'
    engine.dispose()
