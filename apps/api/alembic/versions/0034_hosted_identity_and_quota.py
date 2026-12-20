"""Hosted sign-up, verified accounts and the cloud usage ledger.

Revision ID: 0034_hosted_identity_and_quota
Revises: 0033_cloud_runtime_leases

Additive only: existing tables are untouched, so a self-hosted installation
upgrades without any data change and keeps working with hosted mode off.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0034_hosted_identity_and_quota"
down_revision = "0033_cloud_runtime_leases"
branch_labels = None
depends_on = None


COLUMNS = {
    "hosted_accounts": {"user_id", "space_id", "email_key", "email_verified_at", "requester_hash", "created_at"},
    "hosted_email_challenges": {
        "id", "email", "code_hash", "requester_hash", "delivery", "attempts",
        "expires_at", "consumed_at", "created_at",
    },
    "hosted_usage_ledger": {
        "id", "turn_id", "space_id", "user_id", "profile", "backend", "period",
        "units", "machine_claimed_at", "continuation_encrypted", "created_at",
    },
}
UNIQUE_COLUMNS = {
    "hosted_accounts": [("space_id",), ("email_key",)],
    "hosted_usage_ledger": [("turn_id",)],
}
INDEXES = {
    "hosted_email_challenges": {
        "ix_hosted_email_challenges_email_created": ["email", "created_at"],
        "ix_hosted_email_challenges_requester_created": ["requester_hash", "created_at"],
        "ix_hosted_email_challenges_created_at": ["created_at"],
    },
    "hosted_usage_ledger": {
        "ix_hosted_usage_ledger_member": ["period", "space_id", "user_id"],
        "ix_hosted_usage_ledger_account": ["period", "user_id"],
        "ix_hosted_usage_ledger_claim": ["machine_claimed_at"],
        "ix_hosted_usage_ledger_space_created": ["space_id", "created_at"],
    },
}
DURABLE_TABLES = ("hosted_accounts", "hosted_usage_ledger")


def _create(name: str) -> None:
    if name == "hosted_accounts":
        op.create_table(
            name,
            sa.Column("user_id", sa.String(64), sa.ForeignKey("users.id"), primary_key=True),
            sa.Column("space_id", sa.String(64), sa.ForeignKey("spaces.space_id"), nullable=False),
            sa.Column("email_key", sa.String(320), nullable=False),
            sa.Column("email_verified_at", sa.DateTime(), nullable=True),
            sa.Column("requester_hash", sa.String(64), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("space_id", name="uq_hosted_accounts_space"),
            sa.UniqueConstraint("email_key", name="uq_hosted_accounts_email_key"),
        )
    elif name == "hosted_email_challenges":
        op.create_table(
            name,
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("email", sa.String(320), nullable=False),
            sa.Column("code_hash", sa.String(64), nullable=False),
            sa.Column("requester_hash", sa.String(64), nullable=False),
            sa.Column("delivery", sa.String(16), nullable=False),
            sa.Column("attempts", sa.Integer(), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("consumed_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
    else:
        op.create_table(
            name,
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("turn_id", sa.String(128), nullable=False),
            sa.Column("space_id", sa.String(64), sa.ForeignKey("spaces.space_id"), nullable=False),
            sa.Column("user_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("profile", sa.String(64), nullable=False),
            sa.Column("backend", sa.String(64), nullable=False),
            sa.Column("period", sa.String(16), nullable=False),
            sa.Column("units", sa.Integer(), nullable=False),
            sa.Column("machine_claimed_at", sa.DateTime(), nullable=False),
            sa.Column("continuation_encrypted", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("turn_id", name="uq_hosted_usage_ledger_turn"),
        )


def _adopt(inspector: sa.Inspector, name: str) -> set[str]:
    """Accept a table the application bootstrap already created, or refuse a partial one."""
    missing = COLUMNS[name] - {column["name"] for column in inspector.get_columns(name)}
    if missing:
        raise RuntimeError(f"incomplete hosted schema in {name}: {sorted(missing)}")
    indexes = inspector.get_indexes(name)
    unique = {tuple(item["column_names"]) for item in inspector.get_unique_constraints(name)}
    unique |= {tuple(index["column_names"]) for index in indexes if index.get("unique")}
    for columns in UNIQUE_COLUMNS.get(name, []):
        if columns not in unique:
            raise RuntimeError(f"incomplete hosted schema in {name}: missing unique {list(columns)}")
    return {index["name"] for index in indexes}


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for name in COLUMNS:
        if inspector.has_table(name):
            existing_indexes = _adopt(inspector, name)
        else:
            _create(name)
            existing_indexes = set()
        for index_name, columns in INDEXES.get(name, {}).items():
            if index_name not in existing_indexes:
                op.create_index(index_name, name, columns)


def downgrade() -> None:
    bind = op.get_bind()
    # Fence writers before checking for durable data. On SQLite, a SELECT
    # alone would leave a window for a successful registration before DROP.
    if bind.dialect.name == "sqlite" and not bind.connection.driver_connection.in_transaction:
        bind.exec_driver_sql("BEGIN IMMEDIATE")
    inspector = sa.inspect(bind)
    if bind.dialect.name == "postgresql":
        for name in sorted(COLUMNS):
            if inspector.has_table(name):
                bind.exec_driver_sql(f'LOCK TABLE "{name}" IN ACCESS EXCLUSIVE MODE')
    for name in DURABLE_TABLES:
        if inspector.has_table(name) and bind.execute(sa.text(f"SELECT 1 FROM {name} LIMIT 1")).first():
            raise RuntimeError(
                "refuses to downgrade while hosted accounts or usage records exist; "
                "turn hosted mode off instead of discarding them"
            )
    for name in ("hosted_usage_ledger", "hosted_email_challenges", "hosted_accounts"):
        if inspector.has_table(name):
            op.drop_table(name)
