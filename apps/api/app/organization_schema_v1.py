"""Frozen organization schema shared by bootstrap and migration 0028.

Future schema changes belong in a later migration, not in this snapshot.
"""
from datetime import datetime
from uuid import uuid4

import sqlalchemy as sa


def schema(metadata):
    def identity():
        return sa.Column("id", sa.String(64), primary_key=True, default=lambda: "org_" + uuid4().hex)

    def scoped(name, *columns, constraints=()):
        return sa.Table(name, metadata, identity(),
            sa.Column("space_id", sa.String(64), sa.ForeignKey("spaces.space_id"), nullable=False, index=True),
            *columns, *constraints, sa.UniqueConstraint("space_id", "id"),
            sa.Column("created_by", sa.String(64), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False, default=datetime.utcnow))

    def version():
        return sa.Column("version", sa.Integer(), nullable=False, default=1)

    def scope():
        return sa.Column("project_ids_json", sa.Text(), nullable=False)

    def fk(columns, target, keys):
        return sa.ForeignKeyConstraint(["space_id", *columns], [f"{target}.space_id", *[f"{target}.{key}" for key in keys]])

    config = sa.Table("organization_settings", metadata,
        sa.Column("space_id", sa.String(64), sa.ForeignKey("spaces.space_id"), primary_key=True), version(),
        sa.Column("state", sa.String(16), nullable=False, default="paused"),
        sa.Column("purpose", sa.Text(), nullable=False, default=""),
        sa.Column("max_attempts", sa.Integer(), nullable=False, default=100),
        sa.Column("max_concurrency", sa.Integer(), nullable=False, default=4),
        sa.Column("topology_version", sa.Integer(), nullable=False, default=1),
        sa.CheckConstraint("state IN ('running', 'paused')"),
        sa.CheckConstraint("version >= 1 AND max_attempts >= 1 AND max_concurrency >= 1"))
    objectives = scoped("organization_objectives",
        sa.Column("title", sa.String(160), nullable=False), sa.Column("description", sa.Text(), nullable=False),
        sa.Column("criteria_json", sa.Text(), nullable=False), scope(), version(),
        sa.Column("content_version", sa.Integer(), nullable=False, default=1),
        sa.Column("priority", sa.Integer(), nullable=False, default=50),
        sa.Column("state", sa.String(20), nullable=False, default="active"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, default=20),
        sa.Column("max_repairs", sa.Integer(), nullable=False, default=2),
        constraints=(sa.CheckConstraint("version >= 1 AND priority BETWEEN 0 AND 100 AND max_attempts >= 1 AND max_repairs >= 0"),
            sa.CheckConstraint("state IN ('draft', 'active', 'paused', 'needs_review', 'achieved', 'cancelled')")))
    responsibilities = scoped("organization_responsibilities",
        sa.Column("title", sa.String(160), nullable=False), sa.Column("description", sa.Text(), nullable=False),
        scope(), version(), sa.Column("content_version", sa.Integer(), nullable=False, default=1),
        sa.Column("state", sa.String(16), nullable=False, default="active"),
        constraints=(sa.CheckConstraint("version >= 1 AND state IN ('active', 'paused', 'archived')"),))
    assignments = scoped("organization_assignments",
        sa.Column("responsibility_id", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("profile_id", sa.String(64), nullable=True),
        sa.Column("state", sa.String(16), nullable=False, default="pending"),
        sa.Column("checkpoint", sa.Text(), nullable=False, default=""),
        sa.Column("responsibility_version", sa.Integer(), nullable=False),
        sa.Column("authorization_json", sa.Text(), nullable=False, default="{}"),
        constraints=(fk(["responsibility_id"], responsibilities.name, ["id"]),
            fk(["profile_id"], "agent_profiles", ["profile_id"]),
            sa.CheckConstraint("state IN ('pending', 'active', 'ended')")))
    revisions = scoped("organization_revisions",
        sa.Column("entity_id", sa.String(64), nullable=False), sa.Column("entity_kind", sa.String(24), nullable=False),
        version(), sa.Column("content_json", sa.Text(), nullable=False),
        constraints=(sa.UniqueConstraint("space_id", "entity_kind", "entity_id", "version"),))
    mandates = scoped("organization_mandates", sa.Column("objective_id", sa.String(64), nullable=False),
        sa.Column("responsibility_id", sa.String(64), nullable=False), scope(),
        sa.Column("profile_ids_json", sa.Text(), nullable=False), sa.Column("authorization_json", sa.Text(), nullable=False),
        version(), sa.Column("state", sa.String(16), nullable=False, default="active"),
        sa.Column("authority", sa.String(24), nullable=False), sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False), sa.Column("max_concurrency", sa.Integer(), nullable=False),
        sa.Column("timeout_seconds", sa.Integer(), nullable=False),
        constraints=(fk(["objective_id"], objectives.name, ["id"]), fk(["responsibility_id"], responsibilities.name, ["id"]),
            sa.CheckConstraint("version >= 1 AND max_attempts >= 1 AND max_concurrency >= 1 AND timeout_seconds >= 60"),
            sa.CheckConstraint("state IN ('active', 'revoked') AND authority IN ('read_workspace', 'write_workspace')")))
    work = scoped("organization_work_links",
        sa.Column("objective_id", sa.String(64), nullable=False),
        sa.Column("objective_version", sa.Integer(), nullable=False),
        sa.Column("responsibility_id", sa.String(64), nullable=False),
        sa.Column("responsibility_version", sa.Integer(), nullable=False),
        sa.Column("task_head_id", sa.String(64), nullable=False),
        sa.Column("mandate_id", sa.String(64), nullable=True),
        sa.Column("mandate_version", sa.Integer(), nullable=True),
        sa.Column("trigger_key", sa.String(160), nullable=False),
        sa.Column("superseded_by", sa.String(64), nullable=True),
        sa.Column("source_request_sha256", sa.String(64), nullable=False, default=""),
        sa.Column("run_id", sa.String(64), nullable=True),
        constraints=(fk(["objective_id"], objectives.name, ["id"]),
            fk(["responsibility_id"], responsibilities.name, ["id"]),
            fk(["task_head_id"], "work_task_heads", ["task_head_id"]),
            fk(["mandate_id"], mandates.name, ["id"]),
            sa.UniqueConstraint("space_id", "task_head_id"), sa.UniqueConstraint("space_id", "objective_id", "trigger_key")))
    decisions = scoped("organization_decisions", sa.Column("objective_id", sa.String(64), nullable=False),
        sa.Column("objective_version", sa.Integer(), nullable=False), sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("note", sa.Text(), nullable=False), sa.Column("sources_json", sa.Text(), nullable=False),
        constraints=(fk(["objective_id"], objectives.name, ["id"]),))
    dependencies = scoped("organization_work_dependencies",
        sa.Column("upstream_id", sa.String(64), nullable=False), sa.Column("downstream_id", sa.String(64), nullable=False),
        sa.Column("upstream_task_version", sa.Integer(), nullable=False),
        sa.Column("upstream_revision_id", sa.String(64), nullable=False),
        sa.Column("upstream_run_id", sa.String(64), nullable=True),
        sa.Column("state", sa.String(16), nullable=False, default="active"),
        sa.Column("authorization_json", sa.Text(), nullable=False, default="{}"),
        constraints=(fk(["upstream_id"], "work_task_heads", ["task_head_id"]),
            fk(["downstream_id"], "work_task_heads", ["task_head_id"]),
            sa.CheckConstraint("upstream_id <> downstream_id"), sa.UniqueConstraint("space_id", "upstream_id", "downstream_id")))
    reservations = scoped("organization_attempts", sa.Column("mandate_id", sa.String(64), nullable=False),
        sa.Column("objective_id", sa.String(64), nullable=False), sa.Column("lease_id", sa.String(64), nullable=False),
        constraints=(fk(["mandate_id"], mandates.name, ["id"]), fk(["objective_id"], objectives.name, ["id"]),
            fk(["lease_id"], "work_step_leases", ["lease_id"]), sa.UniqueConstraint("space_id", "lease_id")))
    signals = scoped("organization_signals", sa.Column("objective_id", sa.String(64), nullable=False),
        sa.Column("mandate_id", sa.String(64), nullable=True),
        sa.Column("source_key", sa.String(160), nullable=False), sa.Column("source_version", sa.Integer(), nullable=False),
        sa.Column("task_head_id", sa.String(64), nullable=True), sa.Column("state", sa.String(16), nullable=False),
        sa.Column("result_link_id", sa.String(64), nullable=True),
        sa.Column("note", sa.Text(), nullable=False),
        constraints=(fk(["objective_id"], objectives.name, ["id"]),
            fk(["mandate_id"], mandates.name, ["id"]),
            fk(["task_head_id"], "work_task_heads", ["task_head_id"]),
            fk(["result_link_id"], work.name, ["id"]),
            sa.UniqueConstraint("space_id", "objective_id", "source_key", "source_version")))
    return {table.name: table for table in (config, objectives, responsibilities, assignments, revisions, mandates,
        work, decisions, dependencies, reservations, signals)}
