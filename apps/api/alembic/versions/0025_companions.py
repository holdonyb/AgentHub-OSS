"""Private companion profiles, conversation bindings and pinned turn context."""
from alembic import op
import sqlalchemy as sa

revision = "0025_companions"
down_revision = "0024_assistant_execution"
branch_labels = None
depends_on = None


def schema():
    metadata = sa.MetaData()
    for name, key in (("spaces", "space_id"), ("users", "id"), ("assistant_threads", "thread_id"), ("assistant_turns", "turn_id")):
        sa.Table(name, metadata, sa.Column(key, sa.String(64), primary_key=True))
    companions = sa.Table("assistant_companions", metadata,
        sa.Column("companion_id", sa.String(64), primary_key=True),
        sa.Column("space_id", sa.String(64), sa.ForeignKey("spaces.space_id"), nullable=False),
        sa.Column("actor_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("instructions", sa.Text(), nullable=False), sa.Column("memory", sa.Text(), nullable=False),
        sa.Column("projects_json", sa.Text(), nullable=False), sa.Column("runtime_json", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False), sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Index("ix_assistant_companion_owner", "space_id", "actor_id"))
    bindings = sa.Table("assistant_thread_companions", metadata,
        sa.Column("thread_id", sa.String(64), sa.ForeignKey("assistant_threads.thread_id"), primary_key=True),
        sa.Column("companion_id", sa.String(64), sa.ForeignKey("assistant_companions.companion_id"), nullable=False))
    snapshots = sa.Table("assistant_context_snapshots", metadata,
        sa.Column("turn_id", sa.String(64), sa.ForeignKey("assistant_turns.turn_id"), primary_key=True),
        sa.Column("companion_id", sa.String(64), sa.ForeignKey("assistant_companions.companion_id"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False), sa.Column("context_json", sa.Text(), nullable=False))
    return companions, bindings, snapshots


def upgrade():
    inspector, tables = sa.inspect(op.get_bind()), schema()
    existing = set(inspector.get_table_names()) & {table.name for table in tables}
    if existing and len(existing) != len(tables):
        raise RuntimeError("Refused partial companion schema")
    for table in tables:
        if not existing:
            table.create(op.get_bind())
            continue
        columns = {column["name"]: column for column in inspector.get_columns(table.name)}
        if set(columns) != set(table.columns.keys()) or any(
            columns[c.name]["nullable"] != c.nullable or not isinstance(columns[c.name]["type"], type(c.type))
            or getattr(columns[c.name]["type"], "length", None) != getattr(c.type, "length", None) for c in table.columns):
            raise RuntimeError("Refused incompatible companion columns")
        if inspector.get_pk_constraint(table.name)["constrained_columns"] != [c.name for c in table.primary_key]:
            raise RuntimeError("Refused incompatible companion identity")
        actual = {(tuple(fk["constrained_columns"]), fk["referred_table"], tuple(fk["referred_columns"])) for fk in inspector.get_foreign_keys(table.name)}
        expected = {(tuple(c.parent.name for c in fk.elements), fk.referred_table.name, tuple(c.column.name for c in fk.elements)) for fk in table.foreign_key_constraints}
        if not expected <= actual:
            raise RuntimeError("Refused incompatible companion ownership")
        names = {index["name"] for index in inspector.get_indexes(table.name)}
        for index in table.indexes:
            if index.name not in names:
                index.create(op.get_bind())


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name == "sqlite":
        connection.execute(sa.text("UPDATE spaces SET name = name WHERE 1 = 0"))
    elif connection.dialect.name == "postgresql":
        connection.execute(sa.text("LOCK TABLE assistant_companions, assistant_thread_companions, assistant_context_snapshots IN ACCESS EXCLUSIVE MODE"))
    for table in schema():
        if connection.execute(sa.select(table).limit(1)).first():
            raise RuntimeError("Cannot discard persistent companion data")
    for table in reversed(schema()):
        op.drop_table(table.name)
