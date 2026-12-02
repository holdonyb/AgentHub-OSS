"""Open adapter providers and primary/subagent session hierarchy.

Revision ID: 0030_open_adapters_and_subagents
Revises: 0029_job_progress_index
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0030_open_adapters_and_subagents"
down_revision = "0029_job_progress_index"
branch_labels = None
depends_on = None


def _agent_profiles_needs_upgrade(inspector: sa.Inspector) -> bool:
    if not inspector.has_table("agent_profiles"):
        return False
    columns = {col["name"]: col for col in inspector.get_columns("agent_profiles")}
    provider_col = columns.get("provider")
    if provider_col is None or getattr(provider_col["type"], "length", None) != 64:
        return True
    checks = {
        chk.get("name"): str(chk.get("sqltext") or "").lower()
        for chk in inspector.get_check_constraints("agent_profiles")
    }
    provider_check = checks.get("ck_agent_profiles_provider", "")
    return "codex" in provider_check or "length" not in provider_check


def _runtime_conversations_needs_upgrade(inspector: sa.Inspector) -> bool:
    if not inspector.has_table("runtime_conversations"):
        return False
    columns = {col["name"]: col for col in inspector.get_columns("runtime_conversations")}
    provider_col = columns.get("provider")
    return provider_col is None or getattr(provider_col["type"], "length", None) != 64


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("agent_sessions"):
        session_columns = {col["name"] for col in inspector.get_columns("agent_sessions")}
        if "session_role" not in session_columns:
            op.add_column(
                "agent_sessions",
                sa.Column(
                    "session_role",
                    sa.String(16),
                    nullable=False,
                    server_default="primary",
                ),
            )
        if "parent_session_id" not in session_columns:
            op.add_column(
                "agent_sessions",
                sa.Column("parent_session_id", sa.String(180), nullable=True),
            )
        if "subagent_role" not in session_columns:
            op.add_column(
                "agent_sessions",
                sa.Column("subagent_role", sa.String(64), nullable=True),
            )

        inspector = sa.inspect(bind)
        session_indexes = {idx["name"] for idx in inspector.get_indexes("agent_sessions")}
        if "ix_agent_sessions_session_role" not in session_indexes:
            op.create_index(
                "ix_agent_sessions_session_role",
                "agent_sessions",
                ["session_role"],
            )
        if "ix_agent_sessions_parent_session_id" not in session_indexes:
            op.create_index(
                "ix_agent_sessions_parent_session_id",
                "agent_sessions",
                ["parent_session_id"],
            )
        if "ix_agent_sessions_space_parent" not in session_indexes:
            op.create_index(
                "ix_agent_sessions_space_parent",
                "agent_sessions",
                ["space_id", "parent_session_id"],
            )

        bind.execute(
            sa.text(
                "UPDATE agent_sessions SET session_role = 'subagent' "
                "WHERE session_role = 'primary' "
                "AND LOWER(backend) = 'opencode' "
                "AND (LOWER(title) LIKE '%(@% subagent)' OR LOWER(display_title) LIKE '%(@% subagent)')"
            )
        )

    inspector = sa.inspect(bind)
    if _agent_profiles_needs_upgrade(inspector):
        existing_checks = {
            chk.get("name")
            for chk in inspector.get_check_constraints("agent_profiles")
            if chk.get("name")
        }
        with op.batch_alter_table("agent_profiles") as batch:
            batch.alter_column(
                "provider",
                existing_type=sa.String(32),
                type_=sa.String(64),
                existing_nullable=False,
            )
            if "ck_agent_profiles_provider" in existing_checks:
                batch.drop_constraint("ck_agent_profiles_provider", type_="check")
            batch.create_check_constraint(
                "ck_agent_profiles_provider",
                "length(trim(provider)) > 0",
            )

    inspector = sa.inspect(bind)
    if _runtime_conversations_needs_upgrade(inspector):
        with op.batch_alter_table("runtime_conversations") as batch:
            batch.alter_column(
                "provider",
                existing_type=sa.String(32),
                type_=sa.String(64),
                existing_nullable=False,
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("runtime_conversations"):
        has_long_provider = bind.execute(
            sa.text("SELECT 1 FROM runtime_conversations WHERE length(provider) > 32 LIMIT 1")
        ).first()
        if has_long_provider:
            raise RuntimeError("Cannot downgrade runtime_conversations: provider exceeds 32 chars")
        with op.batch_alter_table("runtime_conversations") as batch:
            batch.alter_column(
                "provider",
                existing_type=sa.String(64),
                type_=sa.String(32),
                existing_nullable=False,
            )

    inspector = sa.inspect(bind)
    if inspector.has_table("agent_profiles"):
        has_open_provider = bind.execute(
            sa.text(
                "SELECT 1 FROM agent_profiles "
                "WHERE provider NOT IN ('codex', 'claude', 'opencode') LIMIT 1"
            )
        ).first()
        if has_open_provider:
            raise RuntimeError(
                "Cannot downgrade agent_profiles: open adapter profiles are present"
            )
        existing_checks = {
            chk.get("name")
            for chk in inspector.get_check_constraints("agent_profiles")
            if chk.get("name")
        }
        with op.batch_alter_table("agent_profiles") as batch:
            batch.alter_column(
                "provider",
                existing_type=sa.String(64),
                type_=sa.String(32),
                existing_nullable=False,
            )
            if "ck_agent_profiles_provider" in existing_checks:
                batch.drop_constraint("ck_agent_profiles_provider", type_="check")
            batch.create_check_constraint(
                "ck_agent_profiles_provider",
                "provider IN ('codex', 'claude', 'opencode')",
            )

    inspector = sa.inspect(bind)
    if inspector.has_table("agent_sessions"):
        session_indexes = {idx["name"] for idx in inspector.get_indexes("agent_sessions")}
        for idx_name in (
            "ix_agent_sessions_space_parent",
            "ix_agent_sessions_parent_session_id",
            "ix_agent_sessions_session_role",
        ):
            if idx_name in session_indexes:
                op.drop_index(idx_name, table_name="agent_sessions")

        session_columns = {col["name"] for col in inspector.get_columns("agent_sessions")}
        drop_cols = [
            col_name
            for col_name in ("subagent_role", "parent_session_id", "session_role")
            if col_name in session_columns
        ]
        if drop_cols:
            with op.batch_alter_table("agent_sessions") as batch:
                for col_name in drop_cols:
                    batch.drop_column(col_name)
