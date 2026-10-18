"""Preserve timeline rows while scoping provider sequence identity to a Space."""
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection

OLD = "uq_agent_timeline_session_seq"
NEW = "uq_agent_timeline_space_session_seq"


def upgrade_timeline_scope(connection: Connection) -> None:
    inspector = inspect(connection)
    if not inspector.has_table("agent_timeline"):
        return
    constraints = {item["name"]: tuple(item["column_names"]) for item in inspector.get_unique_constraints("agent_timeline")}
    if NEW in constraints and constraints[NEW] != ("space_id", "session_id", "seq"):
        raise RuntimeError("Incompatible timeline Space constraint")
    if OLD not in constraints:
        if NEW not in constraints:
            raise RuntimeError("Timeline uniqueness is missing; explicit repair is required")
        return
    if constraints[OLD] != ("session_id", "seq"):
        raise RuntimeError("Incompatible legacy timeline constraint")
    with Operations(MigrationContext.configure(connection)).batch_alter_table("agent_timeline") as batch:
        batch.drop_constraint(OLD, type_="unique")
        if NEW not in constraints:
            batch.create_unique_constraint(NEW, ["space_id", "session_id", "seq"])


def downgrade_timeline_scope(connection: Connection) -> None:
    if connection.dialect.name == "sqlite":
        connection.execute(text("UPDATE agent_timeline SET seq = seq WHERE 1 = 0"))
    elif connection.dialect.name == "postgresql":
        connection.exec_driver_sql('LOCK TABLE "agent_timeline" IN ACCESS EXCLUSIVE MODE')
    # Never discard one Space's history to satisfy an older global key.
    if connection.execute(text("SELECT 1 FROM agent_timeline GROUP BY session_id, seq HAVING count(*) > 1 LIMIT 1")).first():
        raise RuntimeError("Cannot downgrade timeline: multiple Spaces share provider sequence identities")
    constraints = {item["name"] for item in inspect(connection).get_unique_constraints("agent_timeline")}
    if NEW not in constraints:
        return
    with Operations(MigrationContext.configure(connection)).batch_alter_table("agent_timeline") as batch:
        batch.drop_constraint(NEW, type_="unique")
        if OLD not in constraints:
            batch.create_unique_constraint(OLD, ["session_id", "seq"])
