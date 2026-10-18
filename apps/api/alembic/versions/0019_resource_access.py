"""Durable human Worker grants and execution authorization epochs."""
from alembic import op
import sqlalchemy as sa

revision = "0019_resource_access"
down_revision = "0018_timeline_space_scope"
branch_labels = None
depends_on = None


_COLUMNS = {
    "worker_grants": {"worker_grant_id", "space_id", "worker_id", "user_id", "capabilities_json",
        "state", "version", "expires_at", "created_by", "created_at", "updated_at", "revoked_at"},
    "resource_access_bootstraps": {"space_id", "legacy_owner_id", "created_at"},
    "resource_access_delegations": {"id", "space_id", "resource_type", "resource_id", "actor_id", "context_json", "created_at"},
    "resource_access_receipts": {"id", "space_id", "mutation_id", "actor_id", "request_sha256", "response_json", "created_at"},
}
_UNIQUE_KEYS = {
    "worker_grants": ("space_id", "worker_id", "user_id"),
    "resource_access_delegations": ("space_id", "resource_type", "resource_id"),
    "resource_access_receipts": ("space_id", "mutation_id"),
}


def _adopt_bootstrap() -> bool:
    inspector = sa.inspect(op.get_bind())
    present = set(inspector.get_table_names()) & set(_COLUMNS)
    if not present:
        return False
    if present != set(_COLUMNS):
        raise RuntimeError("refused partial resource access schema")
    for table, columns in _COLUMNS.items():
        actual = {item["name"]: item for item in inspector.get_columns(table)}
        nullable = {"expires_at", "revoked_at"} if table == "worker_grants" else {"legacy_owner_id"} if table == "resource_access_bootstraps" else set()
        if set(actual) != columns or any(bool(item["nullable"]) != (name in nullable) for name, item in actual.items()):
            raise RuntimeError("refused incompatible resource access schema")
        primary = "worker_grant_id" if table == "worker_grants" else "space_id" if table == "resource_access_bootstraps" else "id"
        if inspector.get_pk_constraint(table)["constrained_columns"] != [primary]:
            raise RuntimeError("refused incompatible resource access primary key")
        if table in _UNIQUE_KEYS:
            keys = {tuple(item["column_names"]) for item in inspector.get_unique_constraints(table)}
            keys.update(tuple(item["column_names"]) for item in inspector.get_indexes(table) if item["unique"])
            if _UNIQUE_KEYS[table] not in keys:
                raise RuntimeError("refused incompatible resource access uniqueness")
        foreign_keys = {(tuple(item["constrained_columns"]), item["referred_table"], tuple(item["referred_columns"]))
                        for item in inspector.get_foreign_keys(table)}
        required = {(("space_id",), "spaces", ("space_id",))}
        if table == "worker_grants":
            required |= {(("space_id", "worker_id"), "workers", ("space_id", "worker_id")), (("user_id",), "users", ("id",))}
        else:
            required.add((("legacy_owner_id" if table == "resource_access_bootstraps" else "actor_id",), "users", ("id",)))
        if not required <= foreign_keys:
            raise RuntimeError("refused incompatible resource access foreign keys")
    checks = {item["name"] for item in inspector.get_check_constraints("worker_grants")}
    if not {"ck_worker_grants_version", "ck_worker_grants_state"} <= checks:
        raise RuntimeError("refused incompatible Worker grant constraints")
    return True


def upgrade() -> None:
    if _adopt_bootstrap():
        return
    op.create_table("worker_grants",
        sa.Column("worker_grant_id", sa.String(64), primary_key=True),
        sa.Column("space_id", sa.String(64), sa.ForeignKey("spaces.space_id"), nullable=False),
        sa.Column("worker_id", sa.String(160), nullable=False),
        sa.Column("user_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("capabilities_json", sa.Text(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("created_by", sa.String(160), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("space_id", "worker_id", "user_id", name="uq_worker_grants_subject"),
        sa.ForeignKeyConstraint(["space_id", "worker_id"], ["workers.space_id", "workers.worker_id"], name="fk_worker_grants_worker"),
        sa.CheckConstraint("version >= 1", name="ck_worker_grants_version"),
        sa.CheckConstraint("state IN ('active', 'revoked')", name="ck_worker_grants_state"))
    op.create_index("ix_worker_grants_space_id", "worker_grants", ["space_id"])
    op.create_index("ix_worker_grants_user_id", "worker_grants", ["user_id"])
    op.create_table("resource_access_bootstraps",
        sa.Column("space_id", sa.String(64), sa.ForeignKey("spaces.space_id"), primary_key=True),
        sa.Column("legacy_owner_id", sa.String(64), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False))
    op.create_table("resource_access_delegations",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("space_id", sa.String(64), sa.ForeignKey("spaces.space_id"), nullable=False),
        sa.Column("resource_type", sa.String(32), nullable=False),
        sa.Column("resource_id", sa.String(64), nullable=False),
        sa.Column("actor_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("context_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("space_id", "resource_type", "resource_id", name="uq_resource_access_delegation"))
    op.create_index("ix_resource_access_delegations_space_id", "resource_access_delegations", ["space_id"])
    op.create_table("resource_access_receipts",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("space_id", sa.String(64), sa.ForeignKey("spaces.space_id"), nullable=False),
        sa.Column("mutation_id", sa.String(128), nullable=False),
        sa.Column("actor_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("request_sha256", sa.String(64), nullable=False),
        sa.Column("response_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("space_id", "mutation_id", name="uq_resource_access_receipt"))
    op.create_index("ix_resource_access_receipts_space_id", "resource_access_receipts", ["space_id"])
    # Seed ownership once from live membership during application initialization.


def downgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == "sqlite":
        # SQLite's legacy transaction mode does not begin on SELECT/DDL. Acquire
        # its writer lock before checking emptiness so grants cannot race DROP.
        connection.execute(sa.text("UPDATE spaces SET name = name WHERE 1 = 0"))
    elif connection.dialect.name == "postgresql":
        for table in sorted(_COLUMNS):
            connection.exec_driver_sql(f'LOCK TABLE "{table}" IN ACCESS EXCLUSIVE MODE')
    for table in _COLUMNS:
        if connection.execute(sa.text(f'SELECT 1 FROM "{table}" LIMIT 1')).first():
            raise RuntimeError("refused to discard resource access grants, history or execution fences")
    for table in reversed(list(_COLUMNS)):
        op.drop_table(table)
