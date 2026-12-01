"""Add actor-scoped voice contexts and private expiring previews."""
from alembic import op
import sqlalchemy as sa

revision = "0020_voice_actions"
down_revision = "0019_resource_access"
branch_labels = None
depends_on = None

_COLUMNS = {
    "voice_action_contexts": {"id", "space_id", "actor_id", "context_id", "target_revision", "session_id", "updated_at"},
    "voice_action_previews": {"preview_id", "space_id", "actor_id", "context_id", "target_revision", "target_json",
        "authorization_json", "actions_json", "confirmation_sha256", "committed_mutation_id", "created_at", "expires_at"},
}


def _adopt_bootstrap() -> bool:
    inspector = sa.inspect(op.get_bind())
    existing = set(inspector.get_table_names()) & set(_COLUMNS)
    if not existing:
        return False
    if existing != set(_COLUMNS):
        raise RuntimeError("refused partial voice action schema")
    for table, expected in _COLUMNS.items():
        columns = {column["name"]: column for column in inspector.get_columns(table)}
        nullable = {"session_id"} if table == "voice_action_contexts" else {"committed_mutation_id"}
        if set(columns) != expected or any(column["nullable"] != (name in nullable) for name, column in columns.items()):
            raise RuntimeError("refused incompatible voice action columns")
        if inspector.get_pk_constraint(table)["constrained_columns"] != (["id"] if table == "voice_action_contexts" else ["preview_id"]):
            raise RuntimeError("refused incompatible voice action primary key")
        foreign_keys = {(tuple(item["constrained_columns"]), item["referred_table"], tuple(item["referred_columns"]))
                        for item in inspector.get_foreign_keys(table)}
        if not {(("space_id",), "spaces", ("space_id",)), (("actor_id",), "users", ("id",))} <= foreign_keys:
            raise RuntimeError("refused incompatible voice action ownership")
        for name, column in columns.items():
            expected_type = sa.Integer if name == "target_revision" else sa.DateTime if name in {"created_at", "updated_at", "expires_at"} else sa.Text if name.endswith("_json") else sa.String
            if not isinstance(column["type"], expected_type):
                raise RuntimeError("refused incompatible voice action column type")
    keys = {tuple(item["column_names"]) for item in inspector.get_unique_constraints("voice_action_contexts")}
    keys.update(tuple(item["column_names"]) for item in inspector.get_indexes("voice_action_contexts") if item["unique"])
    if ("space_id", "actor_id", "context_id") not in keys:
        raise RuntimeError("refused incompatible voice context uniqueness")
    if "ck_voice_context_revision" not in {item["name"] for item in inspector.get_check_constraints("voice_action_contexts")}:
        raise RuntimeError("refused missing voice context revision constraint")
    return True


def upgrade() -> None:
    if _adopt_bootstrap():
        return
    op.create_table("voice_action_contexts",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("space_id", sa.String(64), sa.ForeignKey("spaces.space_id"), nullable=False),
        sa.Column("actor_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("context_id", sa.String(128), nullable=False),
        sa.Column("target_revision", sa.Integer(), nullable=False),
        sa.Column("session_id", sa.String(180), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("space_id", "actor_id", "context_id", name="uq_voice_context_subject"),
        sa.CheckConstraint("target_revision >= 1", name="ck_voice_context_revision"))
    op.create_table("voice_action_previews",
        sa.Column("preview_id", sa.String(64), primary_key=True),
        sa.Column("space_id", sa.String(64), sa.ForeignKey("spaces.space_id"), nullable=False),
        sa.Column("actor_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("context_id", sa.String(128), nullable=False),
        sa.Column("target_revision", sa.Integer(), nullable=False),
        sa.Column("target_json", sa.Text(), nullable=False),
        sa.Column("authorization_json", sa.Text(), nullable=False),
        sa.Column("actions_json", sa.Text(), nullable=False),
        sa.Column("confirmation_sha256", sa.String(64), nullable=False),
        sa.Column("committed_mutation_id", sa.String(128), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False))
    op.create_index("ix_voice_action_previews_space_id", "voice_action_previews", ["space_id"])
    op.create_index("ix_voice_action_previews_expires_at", "voice_action_previews", ["expires_at"])


def downgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == "sqlite":
        connection.execute(sa.text("UPDATE spaces SET name = name WHERE 1 = 0"))
    elif connection.dialect.name == "postgresql":
        for table in sorted([*_COLUMNS, "work_mutation_receipts"]):
            connection.exec_driver_sql(f'LOCK TABLE "{table}" IN ACCESS EXCLUSIVE MODE')
    for table in _COLUMNS:
        if connection.execute(sa.text(f'SELECT 1 FROM "{table}" LIMIT 1')).first():
            raise RuntimeError("refused to discard voice confirmations or target invalidation fences")
    if connection.execute(sa.text("SELECT 1 FROM work_mutation_receipts WHERE operation = 'voice_actions.commit' LIMIT 1")).first():
        raise RuntimeError("refused to discard voice action receipt compatibility")
    op.drop_table("voice_action_previews")
    op.drop_table("voice_action_contexts")
