"""Durable account-private manager conversations and source references."""
from alembic import op
import sqlalchemy as sa

revision = "0023_assistant"
down_revision = "0022_session_privacy"
branch_labels = None
depends_on = None


def schema():
    metadata = sa.MetaData()
    # Referenced baseline tables are placeholders; only the three new tables are emitted.
    sa.Table("spaces", metadata, sa.Column("space_id", sa.String(64), primary_key=True))
    sa.Table("users", metadata, sa.Column("id", sa.String(64), primary_key=True))
    threads = sa.Table("assistant_threads", metadata,
        sa.Column("thread_id", sa.String(64), primary_key=True),
        sa.Column("space_id", sa.String(64), sa.ForeignKey("spaces.space_id"), nullable=False),
        sa.Column("actor_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Index("ix_assistant_threads_owner", "space_id", "actor_id", "updated_at"))
    turns = sa.Table("assistant_turns", metadata,
        sa.Column("turn_id", sa.String(64), primary_key=True),
        sa.Column("thread_id", sa.String(64), sa.ForeignKey("assistant_threads.thread_id"), nullable=False),
        sa.Column("request_key", sa.String(128), nullable=False),
        sa.Column("request_sha256", sa.String(64), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("text", sa.Text(), nullable=False), sa.Column("answer", sa.Text(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True), sa.Column("reading_json", sa.Text(), nullable=False),
        sa.Column("target_json", sa.Text(), nullable=False), sa.Column("tool_log_json", sa.Text(), nullable=False),
        sa.Column("job_id", sa.String(64), nullable=True), sa.Column("lease_token", sa.String(64), nullable=False),
        sa.Column("lease_until", sa.DateTime(), nullable=False), sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False), sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("thread_id", "request_key", name="uq_assistant_turn_request"),
        sa.Index("ix_assistant_turns_thread_created", "thread_id", "created_at"))
    refs = sa.Table("assistant_references", metadata,
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("turn_id", sa.String(64), sa.ForeignKey("assistant_turns.turn_id"), nullable=False, index=True),
        sa.Column("resource_type", sa.String(24), nullable=False),
        sa.Column("resource_id", sa.String(180), nullable=False),
        sa.Column("authorization_json", sa.Text(), nullable=False),
        sa.UniqueConstraint("turn_id", "resource_type", "resource_id", name="uq_assistant_reference"),
        sa.Index("ix_assistant_reference_source", "resource_type", "resource_id"))
    return threads, turns, refs


def upgrade():
    tables = schema()
    inspector = sa.inspect(op.get_bind())
    existing = set(inspector.get_table_names()) & {table.name for table in tables}
    if existing:
        if existing != {table.name for table in tables}:
            raise RuntimeError("Refused partial assistant schema")
        for table in tables:
            actual = {col["name"]: col for col in inspector.get_columns(table.name)}
            if set(actual) != set(table.columns.keys()):
                raise RuntimeError("Refused incompatible assistant columns")
            for col in table.columns:
                observed = actual[col.name]
                if (observed["nullable"] != col.nullable or not isinstance(observed["type"], type(col.type))
                        or getattr(observed["type"], "length", None) != getattr(col.type, "length", None)):
                    raise RuntimeError("Refused incompatible assistant column types")
            if inspector.get_pk_constraint(table.name)["constrained_columns"] != [c.name for c in table.primary_key]:
                raise RuntimeError("Refused incompatible assistant identity")
            actual_keys = {tuple(key["column_names"]) for key in inspector.get_unique_constraints(table.name)}
            expected_keys = {tuple(c.name for c in key.columns) for key in table.constraints if isinstance(key, sa.UniqueConstraint)}
            if not expected_keys <= actual_keys:
                raise RuntimeError("Refused incompatible assistant uniqueness")
            actual_fks = {(tuple(fk["constrained_columns"]), fk["referred_table"], tuple(fk["referred_columns"]))
                          for fk in inspector.get_foreign_keys(table.name)}
            expected_fks = {(tuple(c.parent.name for c in fk.elements), fk.referred_table.name,
                             tuple(c.column.name for c in fk.elements)) for fk in table.foreign_key_constraints}
            if not expected_fks <= actual_fks:
                raise RuntimeError("Refused incompatible assistant ownership")
        return
    for table in tables:
        table.create(op.get_bind())


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name == "sqlite":
        connection.execute(sa.text("UPDATE spaces SET name = name WHERE 1 = 0"))
    elif connection.dialect.name == "postgresql":
        connection.execute(sa.text("LOCK TABLE assistant_threads, assistant_turns, assistant_references IN ACCESS EXCLUSIVE MODE"))
    if connection.execute(sa.text("SELECT 1 FROM assistant_threads LIMIT 1")).first():
        raise RuntimeError("Cannot downgrade while manager conversations exist")
    for name in ("assistant_references", "assistant_turns", "assistant_threads"):
        op.drop_table(name)
