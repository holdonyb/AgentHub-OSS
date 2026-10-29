"""Durable native-subscription manager inference rounds."""
from alembic import op
import sqlalchemy as sa

revision = "0024_assistant_execution"
down_revision = "0023_assistant"
branch_labels = None
depends_on = None


def schema():
    metadata = sa.MetaData()
    sa.Table("assistant_turns", metadata, sa.Column("turn_id", sa.String(64), primary_key=True))
    return sa.Table("assistant_executions", metadata,
        sa.Column("turn_id", sa.String(64), sa.ForeignKey("assistant_turns.turn_id"), primary_key=True),
        sa.Column("route_json", sa.Text(), nullable=False), sa.Column("messages_json", sa.Text(), nullable=False),
        sa.Column("round_number", sa.Integer(), nullable=False), sa.Column("tool_count", sa.Integer(), nullable=False),
        sa.Column("job_id", sa.String(64), nullable=True, index=True),
        sa.Column("deadline", sa.DateTime(), nullable=False), sa.Column("updated_at", sa.DateTime(), nullable=False))


def upgrade():
    table = schema()
    inspector = sa.inspect(op.get_bind())
    if table.name in inspector.get_table_names():
        columns = {c["name"]: c for c in inspector.get_columns(table.name)}
        if set(columns) != set(table.columns.keys()) or any(
                columns[c.name]["nullable"] != c.nullable or not isinstance(columns[c.name]["type"], type(c.type))
                or getattr(columns[c.name]["type"], "length", None) != getattr(c.type, "length", None) for c in table.columns):
            raise RuntimeError("Refused incompatible assistant execution schema")
        if inspector.get_pk_constraint(table.name)["constrained_columns"] != ["turn_id"]:
            raise RuntimeError("Refused incompatible assistant execution identity")
        fks = inspector.get_foreign_keys(table.name)
        if not any(fk["constrained_columns"] == ["turn_id"] and fk["referred_table"] == "assistant_turns"
                   and fk["referred_columns"] == ["turn_id"] for fk in fks):
            raise RuntimeError("Refused incompatible assistant execution ownership")
        if not any(index["column_names"] == ["job_id"] for index in inspector.get_indexes(table.name)):
            op.create_index("ix_assistant_executions_job_id", table.name, ["job_id"])
        return
    table.create(op.get_bind())


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        connection.execute(sa.text("LOCK TABLE assistant_executions IN ACCESS EXCLUSIVE MODE"))
    if connection.execute(sa.text("SELECT 1 FROM assistant_executions LIMIT 1")).first():
        raise RuntimeError("Cannot discard persistent manager inference rounds")
    op.drop_table("assistant_executions")
