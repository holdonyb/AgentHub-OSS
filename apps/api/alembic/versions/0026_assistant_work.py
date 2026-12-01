"""Link explicit manager requests to canonical project work."""
from alembic import op
import sqlalchemy as sa

revision = "0026_assistant_work"
down_revision = "0025_companions"
branch_labels = None
depends_on = None


def schema():
    metadata = sa.MetaData()
    for name, key in (("assistant_turns", "turn_id"), ("work_projects", "project_id"), ("work_task_heads", "task_head_id")):
        sa.Table(name, metadata, sa.Column(key, sa.String(64), primary_key=True))
    scopes = sa.Table("assistant_work_scopes", metadata,
        sa.Column("turn_id", sa.String(64), sa.ForeignKey("assistant_turns.turn_id"), primary_key=True),
        sa.Column("context_json", sa.Text(), nullable=False))
    links = sa.Table("assistant_work_links", metadata,
        sa.Column("turn_id", sa.String(64), sa.ForeignKey("assistant_turns.turn_id"), primary_key=True),
        sa.Column("project_id", sa.String(64), sa.ForeignKey("work_projects.project_id"), primary_key=True),
        sa.Column("task_head_id", sa.String(64), sa.ForeignKey("work_task_heads.task_head_id"), nullable=False),
        sa.Column("request_sha256", sa.String(64), nullable=False))
    return scopes, links


def upgrade():
    inspector, tables = sa.inspect(op.get_bind()), schema()
    existing = set(inspector.get_table_names()) & {table.name for table in tables}
    if existing and len(existing) != len(tables):
        raise RuntimeError("Refused partial assistant work schema")
    for table in tables:
        if not existing:
            table.create(op.get_bind())
            continue
        columns = {column["name"]: column for column in inspector.get_columns(table.name)}
        if set(columns) != set(table.columns.keys()) or any(
            columns[c.name]["nullable"] != c.nullable or not isinstance(columns[c.name]["type"], type(c.type))
            or getattr(columns[c.name]["type"], "length", None) != getattr(c.type, "length", None) for c in table.columns):
            raise RuntimeError("Refused incompatible assistant work columns")
        if inspector.get_pk_constraint(table.name)["constrained_columns"] != [c.name for c in table.primary_key]:
            raise RuntimeError("Refused incompatible assistant work identity")
        actual = {(tuple(fk["constrained_columns"]), fk["referred_table"], tuple(fk["referred_columns"])) for fk in inspector.get_foreign_keys(table.name)}
        expected = {(tuple(c.parent.name for c in fk.elements), fk.referred_table.name, tuple(c.column.name for c in fk.elements)) for fk in table.foreign_key_constraints}
        if not expected <= actual:
            raise RuntimeError("Refused incompatible assistant work ownership")


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name == "sqlite":
        connection.execute(sa.text("UPDATE spaces SET name = name WHERE 1 = 0"))
    elif connection.dialect.name == "postgresql":
        connection.execute(sa.text("LOCK TABLE assistant_work_scopes, assistant_work_links IN ACCESS EXCLUSIVE MODE"))
    for table in schema():
        if connection.execute(sa.select(table).limit(1)).first():
            raise RuntimeError("Cannot discard persistent assistant work links")
    for table in reversed(schema()):
        op.drop_table(table.name)
