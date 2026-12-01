"""Persist session-content deletion fences across rediscovery and restart."""
from alembic import op
import sqlalchemy as sa

revision = "0022_session_privacy"
down_revision = "0021_external_mcp"
branch_labels = None
depends_on = None

TABLE = "session_privacy_tombstones"


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if TABLE in inspector.get_table_names():
        columns = {row["name"]: row for row in inspector.get_columns(TABLE)}
        if set(columns) != {"space_id", "session_id", "worker_id", "deleted_by", "deleted_at", "mutation_id"} or any(row["nullable"] for row in columns.values()):
            raise RuntimeError("Refused incompatible privacy deletion schema")
        lengths = {"space_id": 64, "session_id": 180, "worker_id": 160, "deleted_by": 64, "mutation_id": 128}
        if any(not isinstance(columns[key]["type"], sa.String) or columns[key]["type"].length != length
               for key, length in lengths.items()) or not isinstance(columns["deleted_at"]["type"], sa.DateTime):
            raise RuntimeError("Refused incompatible privacy deletion column types")
        if inspector.get_pk_constraint(TABLE)["constrained_columns"] != ["space_id", "session_id"]:
            raise RuntimeError("Refused incompatible privacy deletion primary key")
        foreign = {(tuple(row["constrained_columns"]), row["referred_table"], tuple(row["referred_columns"])) for row in inspector.get_foreign_keys(TABLE)}
        if not {(("space_id",), "spaces", ("space_id",)), (("deleted_by",), "users", ("id",))} <= foreign:
            raise RuntimeError("Refused incompatible privacy deletion foreign keys")
        return
    op.create_table(TABLE,
        sa.Column("space_id", sa.String(64), sa.ForeignKey("spaces.space_id"), primary_key=True),
        sa.Column("session_id", sa.String(180), primary_key=True),
        sa.Column("worker_id", sa.String(160), nullable=False),
        sa.Column("deleted_by", sa.String(64), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("deleted_at", sa.DateTime(), nullable=False),
        sa.Column("mutation_id", sa.String(128), nullable=False))


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name == "sqlite":
        connection.execute(sa.text("UPDATE spaces SET name = name WHERE 1 = 0"))
    elif connection.dialect.name == "postgresql":
        connection.execute(sa.text(f"LOCK TABLE {TABLE} IN ACCESS EXCLUSIVE MODE"))
    if connection.execute(sa.text(f"SELECT 1 FROM {TABLE} LIMIT 1")).first():
        raise RuntimeError("Cannot downgrade while durable privacy deletion fences exist")
    op.drop_table(TABLE)
