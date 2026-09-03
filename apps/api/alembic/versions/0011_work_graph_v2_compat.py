"""immutable compatibility bridge for historically stamped Work Graph V2 schemas

Revision ID: 0011_work_graph_v2_compat
Revises: 0010_work_graph_v2
Create Date: 2026-08-13
"""

from __future__ import annotations

import hashlib
import json
import re

from alembic import op
import sqlalchemy as sa


revision = "0011_work_graph_v2_compat"
down_revision = "0010_work_graph_v2"
branch_labels = None
depends_on = None


WORK_GRAPH_TABLES = {
    "work_projects", "work_task_heads", "work_task_revisions", "work_task_relations",
    "work_runs", "work_steps", "work_step_dependencies", "work_execution_links",
    "work_checkpoints", "work_handoffs", "work_handoff_receipts", "work_review_decisions",
    "work_artifact_evidence", "work_artifact_verifications", "work_mutation_receipts",
    "work_adoption_runs", "work_adoption_items", "work_shadow_comparisons",
}


def _space_column() -> sa.Column:
    return sa.Column("space_id", sa.String(64), sa.ForeignKey("spaces.space_id"), nullable=False, index=True)


def _tenant_fk(local: str, table: str, remote: str, name: str, *, use_alter: bool = False) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["space_id", local], [f"{table}.space_id", f"{table}.{remote}"],
        name=name, use_alter=use_alter,
    )


def _build_metadata(*, project_version_server_default: bool) -> sa.MetaData:
    metadata = sa.MetaData()
    sa.Table("spaces", metadata, sa.Column("space_id", sa.String(64), primary_key=True))

    projects = sa.Table(
        "work_projects", metadata,
        sa.Column("project_id", sa.String(64), primary_key=True), _space_column(),
        sa.Column("name", sa.String(240), nullable=False),
        sa.Column("description_markdown", sa.Text(), nullable=False),
        sa.Column(
            "version", sa.Integer(), default=1,
            server_default=sa.text("1") if project_version_server_default else None,
            nullable=False,
        ),
        sa.Column("graph_version", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.String(160), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("archived_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint("version >= 1", name="ck_work_projects_version"),
        sa.CheckConstraint("graph_version >= 1", name="ck_work_projects_graph_version"),
    )
    sa.Index("uq_work_projects_space_project", projects.c.space_id, projects.c.project_id, unique=True)

    heads = sa.Table(
        "work_task_heads", metadata,
        sa.Column("task_head_id", sa.String(64), primary_key=True), _space_column(),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("task_id", sa.String(64), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("projection_revision", sa.Integer(), nullable=False),
        sa.Column("lifecycle_state", sa.String(24), nullable=False),
        sa.Column("execution_state", sa.String(24), nullable=False),
        sa.Column("review_state", sa.String(24), nullable=False),
        sa.Column("attention_state", sa.String(24), nullable=False),
        sa.Column("current_run_id", sa.String(64), nullable=True),
        sa.Column("latest_review_decision_id", sa.String(64), nullable=True),
        sa.Column("current_task_revision_id", sa.String(64), nullable=False),
        sa.Column("compat_source_updated_at", sa.DateTime(), nullable=True),
        sa.Column("compat_projected_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("version >= 1", name="ck_work_task_heads_version"),
        sa.CheckConstraint("projection_revision >= 1", name="ck_work_task_heads_projection_revision"),
        sa.CheckConstraint("lifecycle_state IN ('active', 'archived')", name="ck_work_task_heads_lifecycle"),
        sa.CheckConstraint("execution_state IN ('not_started', 'queued', 'running', 'blocked', 'succeeded', 'failed', 'cancelled')", name="ck_work_task_heads_execution"),
        sa.CheckConstraint("review_state IN ('not_requested', 'pending', 'changes_requested', 'accepted', 'rejected')", name="ck_work_task_heads_review"),
        sa.CheckConstraint("attention_state IN ('none', 'blocked', 'approval_required', 'review_required')", name="ck_work_task_heads_attention"),
        _tenant_fk("project_id", "work_projects", "project_id", "fk_work_task_heads_project"),
        sa.ForeignKeyConstraint(
            ["space_id", "current_task_revision_id"],
            ["work_task_revisions.space_id", "work_task_revisions.task_revision_id"],
            name="fk_work_task_heads_current_revision", use_alter=True,
            deferrable=True, initially="DEFERRED",
        ),
        _tenant_fk("current_run_id", "work_runs", "run_id", "fk_work_task_heads_current_run", use_alter=True),
        _tenant_fk("latest_review_decision_id", "work_review_decisions", "review_decision_id", "fk_work_task_heads_latest_review", use_alter=True),
    )
    sa.Index("uq_work_task_heads_space_head", heads.c.space_id, heads.c.task_head_id, unique=True)
    sa.Index("uq_work_task_heads_space_task", heads.c.space_id, heads.c.task_id, unique=True)
    sa.Index("ix_work_task_heads_project", heads.c.space_id, heads.c.project_id)

    task_revisions = sa.Table(
        "work_task_revisions", metadata,
        sa.Column("task_revision_id", sa.String(64), primary_key=True), _space_column(),
        sa.Column("task_head_id", sa.String(64), nullable=False),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("task_id", sa.String(64), nullable=False),
        sa.Column("revision_number", sa.Integer(), nullable=False),
        sa.Column("predecessor_task_revision_id", sa.String(64), nullable=True),
        sa.Column("canonical_title", sa.String(240), nullable=False),
        sa.Column("canonical_brief_markdown", sa.Text(), nullable=False),
        sa.Column("acceptance_criteria_json", sa.Text(), nullable=False),
        sa.Column("criterion_schema_version", sa.Integer(), nullable=False),
        sa.Column("criterion_digest", sa.String(64), nullable=False),
        sa.Column("envelope_sha256", sa.String(64), nullable=False),
        sa.Column("source_classification", sa.String(32), nullable=False),
        sa.Column("created_by_actor_class", sa.String(32), nullable=False),
        sa.Column("created_by_actor_id", sa.String(160), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("revision_number >= 1", name="ck_work_task_revisions_number"),
        sa.CheckConstraint("criterion_schema_version >= 1", name="ck_work_task_revisions_criterion_schema"),
        sa.CheckConstraint("length(criterion_digest) = 64", name="ck_work_task_revisions_criterion_digest"),
        sa.CheckConstraint("length(envelope_sha256) = 64", name="ck_work_task_revisions_envelope_sha256"),
        sa.CheckConstraint("source_classification IN ('created', 'adopted', 'edited', 'reconciled')", name="ck_work_task_revisions_source"),
        _tenant_fk("task_head_id", "work_task_heads", "task_head_id", "fk_work_task_revisions_head"),
        _tenant_fk("project_id", "work_projects", "project_id", "fk_work_task_revisions_project"),
        _tenant_fk("predecessor_task_revision_id", "work_task_revisions", "task_revision_id", "fk_work_task_revisions_predecessor", use_alter=True),
    )
    sa.Index("uq_work_task_revisions_space_revision", task_revisions.c.space_id, task_revisions.c.task_revision_id, unique=True)
    sa.Index("uq_work_task_revisions_head_number", task_revisions.c.space_id, task_revisions.c.task_head_id, task_revisions.c.revision_number, unique=True)

    relations = sa.Table(
        "work_task_relations", metadata,
        sa.Column("relation_id", sa.String(64), primary_key=True), _space_column(),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("source_task_head_id", sa.String(64), nullable=False),
        sa.Column("target_task_head_id", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("created_by", sa.String(160), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("kind IN ('parent', 'blocks', 'related')", name="ck_work_task_relations_kind"),
        sa.CheckConstraint("source_task_head_id <> target_task_head_id", name="ck_work_task_relations_not_self"),
        _tenant_fk("project_id", "work_projects", "project_id", "fk_work_task_relations_project"),
        _tenant_fk("source_task_head_id", "work_task_heads", "task_head_id", "fk_work_task_relations_source"),
        _tenant_fk("target_task_head_id", "work_task_heads", "task_head_id", "fk_work_task_relations_target"),
    )
    sa.Index("uq_work_task_relations_space_relation", relations.c.space_id, relations.c.relation_id, unique=True)
    sa.Index("uq_work_task_relations_logical", relations.c.space_id, relations.c.project_id, relations.c.kind, relations.c.source_task_head_id, relations.c.target_task_head_id, unique=True)
    sa.Index("uq_work_task_relations_parent", relations.c.space_id, relations.c.project_id, relations.c.target_task_head_id, unique=True, sqlite_where=sa.text("kind = 'parent'"), postgresql_where=sa.text("kind = 'parent'"))

    runs = sa.Table(
        "work_runs", metadata,
        sa.Column("run_id", sa.String(64), primary_key=True), _space_column(),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("task_head_id", sa.String(64), nullable=False),
        sa.Column("task_id", sa.String(64), nullable=False),
        sa.Column("based_on_task_version", sa.Integer(), nullable=False),
        sa.Column("task_revision_id", sa.String(64), nullable=False),
        sa.Column("task_revision_digest", sa.String(64), nullable=False),
        sa.Column("criterion_snapshot_digest", sa.String(64), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("predecessor_run_id", sa.String(64), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("topology_revision", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("activated_at", sa.DateTime(), nullable=True),
        sa.Column("terminal_at", sa.DateTime(), nullable=True),
        sa.Column("terminal_reason", sa.String(120), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("based_on_task_version >= 1", name="ck_work_runs_task_version"),
        sa.CheckConstraint("revision >= 1", name="ck_work_runs_revision"),
        sa.CheckConstraint("version >= 1", name="ck_work_runs_version"),
        sa.CheckConstraint("topology_revision >= 0", name="ck_work_runs_topology_revision"),
        sa.CheckConstraint("length(task_revision_digest) = 64", name="ck_work_runs_task_revision_digest"),
        sa.CheckConstraint("length(criterion_snapshot_digest) = 64", name="ck_work_runs_criterion_digest"),
        sa.CheckConstraint("state IN ('draft', 'active', 'succeeded', 'failed', 'cancelled', 'superseded')", name="ck_work_runs_state"),
        _tenant_fk("project_id", "work_projects", "project_id", "fk_work_runs_project"),
        _tenant_fk("task_head_id", "work_task_heads", "task_head_id", "fk_work_runs_head"),
        _tenant_fk("task_revision_id", "work_task_revisions", "task_revision_id", "fk_work_runs_task_revision"),
        _tenant_fk("predecessor_run_id", "work_runs", "run_id", "fk_work_runs_predecessor", use_alter=True),
    )
    sa.Index("uq_work_runs_space_run", runs.c.space_id, runs.c.run_id, unique=True)
    sa.Index("uq_work_runs_task_revision", runs.c.space_id, runs.c.task_head_id, runs.c.revision, unique=True)
    sa.Index("uq_work_runs_active_task", runs.c.space_id, runs.c.task_head_id, unique=True, sqlite_where=sa.text("state = 'active'"), postgresql_where=sa.text("state = 'active'"))

    steps = sa.Table(
        "work_steps", metadata,
        sa.Column("step_id", sa.String(64), primary_key=True), _space_column(),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("key", sa.String(120), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("custom_subtype", sa.String(120), nullable=True),
        sa.Column("title", sa.String(240), nullable=False),
        sa.Column("objective_markdown", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("sequence_hint", sa.Integer(), nullable=False),
        sa.Column("execution_state", sa.String(24), nullable=False),
        sa.Column("terminal_reason", sa.String(120), nullable=True),
        sa.Column("required_capabilities_json", sa.Text(), nullable=False),
        sa.Column("authority_policy_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("version >= 1", name="ck_work_steps_version"),
        sa.CheckConstraint("sequence_hint >= 0", name="ck_work_steps_sequence_hint"),
        sa.CheckConstraint("kind IN ('plan', 'research', 'implement', 'test', 'review', 'release', 'custom')", name="ck_work_steps_kind"),
        sa.CheckConstraint("(kind = 'custom' AND custom_subtype IS NOT NULL) OR (kind <> 'custom' AND custom_subtype IS NULL)", name="ck_work_steps_custom_subtype"),
        sa.CheckConstraint("execution_state IN ('not_started', 'queued', 'running', 'blocked', 'succeeded', 'failed', 'cancelled')", name="ck_work_steps_execution"),
        _tenant_fk("run_id", "work_runs", "run_id", "fk_work_steps_run"),
    )
    sa.Index("uq_work_steps_space_step", steps.c.space_id, steps.c.step_id, unique=True)
    sa.Index("uq_work_steps_run_step", steps.c.space_id, steps.c.run_id, steps.c.step_id, unique=True)
    sa.Index("uq_work_steps_run_key", steps.c.space_id, steps.c.run_id, steps.c.key, unique=True)
    sa.Index("ix_work_steps_run_sequence", steps.c.space_id, steps.c.run_id, steps.c.sequence_hint)

    dependencies = sa.Table(
        "work_step_dependencies", metadata,
        sa.Column("step_dependency_id", sa.String(64), primary_key=True), _space_column(),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("prerequisite_step_id", sa.String(64), nullable=False),
        sa.Column("dependent_step_id", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("prerequisite_step_id <> dependent_step_id", name="ck_work_step_dependencies_not_self"),
        _tenant_fk("run_id", "work_runs", "run_id", "fk_work_step_dependencies_run"),
        sa.ForeignKeyConstraint(
            ["space_id", "run_id", "prerequisite_step_id"],
            ["work_steps.space_id", "work_steps.run_id", "work_steps.step_id"],
            name="fk_work_step_dependencies_prerequisite",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "run_id", "dependent_step_id"],
            ["work_steps.space_id", "work_steps.run_id", "work_steps.step_id"],
            name="fk_work_step_dependencies_dependent",
        ),
    )
    sa.Index("uq_work_step_dependencies_space_dependency", dependencies.c.space_id, dependencies.c.step_dependency_id, unique=True)
    sa.Index("uq_work_step_dependencies_edge", dependencies.c.space_id, dependencies.c.run_id, dependencies.c.prerequisite_step_id, dependencies.c.dependent_step_id, unique=True)

    execution_links = sa.Table(
        "work_execution_links", metadata,
        sa.Column("execution_link_id", sa.String(64), primary_key=True), _space_column(),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("step_id", sa.String(64), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("execution_id", sa.String(64), nullable=True),
        sa.Column("job_id", sa.String(64), nullable=True),
        sa.Column("session_id", sa.String(180), nullable=True),
        sa.Column("runtime_id", sa.String(64), nullable=True),
        sa.Column("runtime_generation", sa.Integer(), nullable=True),
        sa.Column("predecessor_execution_link_id", sa.String(64), nullable=True),
        sa.Column("supersession_reason", sa.String(120), nullable=True),
        sa.Column("linked_at", sa.DateTime(), nullable=False),
        sa.Column("link_reason", sa.String(120), nullable=False),
        sa.CheckConstraint("attempt_number >= 1", name="ck_work_execution_links_attempt"),
        sa.CheckConstraint("execution_id IS NOT NULL OR job_id IS NOT NULL", name="ck_work_execution_links_identity"),
        sa.CheckConstraint("(runtime_id IS NULL AND runtime_generation IS NULL) OR (runtime_id IS NOT NULL AND runtime_generation >= 1)", name="ck_work_execution_links_runtime_identity"),
        _tenant_fk("run_id", "work_runs", "run_id", "fk_work_execution_links_run"),
        sa.ForeignKeyConstraint(
            ["space_id", "run_id", "step_id"],
            ["work_steps.space_id", "work_steps.run_id", "work_steps.step_id"],
            name="fk_work_execution_links_step",
        ),
        _tenant_fk("predecessor_execution_link_id", "work_execution_links", "execution_link_id", "fk_work_execution_links_predecessor", use_alter=True),
    )
    sa.Index("uq_work_execution_links_space_link", execution_links.c.space_id, execution_links.c.execution_link_id, unique=True)
    sa.Index("uq_work_execution_links_run_step_link", execution_links.c.space_id, execution_links.c.run_id, execution_links.c.step_id, execution_links.c.execution_link_id, unique=True)
    sa.Index("uq_work_execution_links_step_attempt", execution_links.c.space_id, execution_links.c.step_id, execution_links.c.attempt_number, unique=True)
    sa.Index("uq_work_execution_links_execution_attempt", execution_links.c.space_id, execution_links.c.execution_id, unique=True, sqlite_where=sa.text("execution_id IS NOT NULL"), postgresql_where=sa.text("execution_id IS NOT NULL"))
    sa.Index("uq_work_execution_links_job", execution_links.c.space_id, execution_links.c.job_id, unique=True, sqlite_where=sa.text("job_id IS NOT NULL"), postgresql_where=sa.text("job_id IS NOT NULL"))

    checkpoints = sa.Table(
        "work_checkpoints", metadata,
        sa.Column("checkpoint_id", sa.String(64), primary_key=True), _space_column(),
        sa.Column("task_head_id", sa.String(64), nullable=False),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("step_id", sa.String(64), nullable=False),
        sa.Column("task_version", sa.Integer(), nullable=False),
        sa.Column("run_version", sa.Integer(), nullable=False),
        sa.Column("step_version", sa.Integer(), nullable=False),
        sa.Column("predecessor_checkpoint_id", sa.String(64), nullable=True),
        sa.Column("execution_link_id", sa.String(64), nullable=True),
        sa.Column("execution_id", sa.String(64), nullable=True),
        sa.Column("runtime_id", sa.String(64), nullable=True),
        sa.Column("runtime_generation", sa.Integer(), nullable=True),
        sa.Column("summary_markdown", sa.Text(), nullable=False),
        sa.Column("state_json", sa.Text(), nullable=False),
        sa.Column("payload_schema", sa.String(120), nullable=False),
        sa.Column("envelope_sha256", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("task_version >= 1 AND run_version >= 1 AND step_version >= 1", name="ck_work_checkpoints_versions"),
        sa.CheckConstraint("execution_link_id IS NOT NULL OR execution_id IS NOT NULL OR runtime_id IS NOT NULL", name="ck_work_checkpoints_producer_identity"),
        sa.CheckConstraint("(runtime_id IS NULL AND runtime_generation IS NULL) OR (runtime_id IS NOT NULL AND runtime_generation >= 1)", name="ck_work_checkpoints_runtime_identity"),
        sa.CheckConstraint("length(envelope_sha256) = 64", name="ck_work_checkpoints_envelope_sha256"),
        _tenant_fk("task_head_id", "work_task_heads", "task_head_id", "fk_work_checkpoints_head"),
        _tenant_fk("run_id", "work_runs", "run_id", "fk_work_checkpoints_run"),
        sa.ForeignKeyConstraint(
            ["space_id", "run_id", "step_id"],
            ["work_steps.space_id", "work_steps.run_id", "work_steps.step_id"],
            name="fk_work_checkpoints_step",
        ),
        _tenant_fk("predecessor_checkpoint_id", "work_checkpoints", "checkpoint_id", "fk_work_checkpoints_predecessor", use_alter=True),
        sa.ForeignKeyConstraint(
            ["space_id", "run_id", "step_id", "execution_link_id"],
            ["work_execution_links.space_id", "work_execution_links.run_id", "work_execution_links.step_id", "work_execution_links.execution_link_id"],
            name="fk_work_checkpoints_execution_link",
        ),
    )
    sa.Index("uq_work_checkpoints_space_checkpoint", checkpoints.c.space_id, checkpoints.c.checkpoint_id, unique=True)
    sa.Index("uq_work_checkpoints_run_step_checkpoint", checkpoints.c.space_id, checkpoints.c.run_id, checkpoints.c.step_id, checkpoints.c.checkpoint_id, unique=True)
    sa.Index("ix_work_checkpoints_step_created", checkpoints.c.space_id, checkpoints.c.step_id, checkpoints.c.created_at)

    handoffs = sa.Table(
        "work_handoffs", metadata,
        sa.Column("handoff_id", sa.String(64), primary_key=True), _space_column(),
        sa.Column("task_head_id", sa.String(64), nullable=False),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("step_id", sa.String(64), nullable=False),
        sa.Column("task_version", sa.Integer(), nullable=False),
        sa.Column("run_version", sa.Integer(), nullable=False),
        sa.Column("step_version", sa.Integer(), nullable=False),
        sa.Column("source_checkpoint_id", sa.String(64), nullable=False),
        sa.Column("execution_link_id", sa.String(64), nullable=True),
        sa.Column("runtime_id", sa.String(64), nullable=True),
        sa.Column("runtime_generation", sa.Integer(), nullable=True),
        sa.Column("objective_markdown", sa.Text(), nullable=False),
        sa.Column("constraints_json", sa.Text(), nullable=False),
        sa.Column("acceptance_criteria_json", sa.Text(), nullable=False),
        sa.Column("unresolved_risks_json", sa.Text(), nullable=False),
        sa.Column("artifact_refs_json", sa.Text(), nullable=False),
        sa.Column("checkpoint_refs_json", sa.Text(), nullable=False),
        sa.Column("workspace_context_json", sa.Text(), nullable=False),
        sa.Column("requested_role", sa.String(120), nullable=False),
        sa.Column("authority_policy_json", sa.Text(), nullable=False),
        sa.Column("required_capabilities_json", sa.Text(), nullable=False),
        sa.Column("receiver_worker_selector", sa.String(160), nullable=True),
        sa.Column("receiver_provider_selector", sa.String(64), nullable=True),
        sa.Column("receiver_runtime_selector", sa.String(160), nullable=True),
        sa.Column("envelope_schema", sa.String(120), nullable=False),
        sa.Column("envelope_sha256", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("task_version >= 1 AND run_version >= 1 AND step_version >= 1", name="ck_work_handoffs_versions"),
        sa.CheckConstraint("execution_link_id IS NOT NULL OR runtime_id IS NOT NULL", name="ck_work_handoffs_producer_identity"),
        sa.CheckConstraint("(runtime_id IS NULL AND runtime_generation IS NULL) OR (runtime_id IS NOT NULL AND runtime_generation >= 1)", name="ck_work_handoffs_runtime_identity"),
        sa.CheckConstraint("length(envelope_sha256) = 64", name="ck_work_handoffs_envelope_sha256"),
        _tenant_fk("task_head_id", "work_task_heads", "task_head_id", "fk_work_handoffs_head"),
        _tenant_fk("run_id", "work_runs", "run_id", "fk_work_handoffs_run"),
        sa.ForeignKeyConstraint(
            ["space_id", "run_id", "step_id"],
            ["work_steps.space_id", "work_steps.run_id", "work_steps.step_id"],
            name="fk_work_handoffs_step",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "run_id", "step_id", "source_checkpoint_id"],
            ["work_checkpoints.space_id", "work_checkpoints.run_id", "work_checkpoints.step_id", "work_checkpoints.checkpoint_id"],
            name="fk_work_handoffs_checkpoint",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "run_id", "step_id", "execution_link_id"],
            ["work_execution_links.space_id", "work_execution_links.run_id", "work_execution_links.step_id", "work_execution_links.execution_link_id"],
            name="fk_work_handoffs_execution_link",
        ),
    )
    sa.Index("uq_work_handoffs_space_handoff", handoffs.c.space_id, handoffs.c.handoff_id, unique=True)
    sa.Index("ix_work_handoffs_step_created", handoffs.c.space_id, handoffs.c.step_id, handoffs.c.created_at)

    handoff_receipts = sa.Table(
        "work_handoff_receipts", metadata,
        sa.Column("handoff_receipt_id", sa.String(64), primary_key=True), _space_column(),
        sa.Column("handoff_id", sa.String(64), nullable=False),
        sa.Column("receiver_worker_id", sa.String(160), nullable=False),
        sa.Column("receiver_provider", sa.String(64), nullable=True),
        sa.Column("receiver_runtime_id", sa.String(64), nullable=True),
        sa.Column("receiver_runtime_generation", sa.Integer(), nullable=True),
        sa.Column("mutation_id", sa.String(128), nullable=False),
        sa.Column("observed_envelope_sha256", sa.String(64), nullable=False),
        sa.Column("decision", sa.String(16), nullable=False),
        sa.Column("reason_classification", sa.String(120), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("receiver_runtime_generation IS NULL OR receiver_runtime_generation >= 1", name="ck_work_handoff_receipts_runtime_generation"),
        sa.CheckConstraint("length(observed_envelope_sha256) = 64", name="ck_work_handoff_receipts_envelope_sha256"),
        sa.CheckConstraint("decision IN ('accepted', 'rejected')", name="ck_work_handoff_receipts_decision"),
        _tenant_fk("handoff_id", "work_handoffs", "handoff_id", "fk_work_handoff_receipts_handoff"),
    )
    sa.Index("uq_work_handoff_receipts_space_receipt", handoff_receipts.c.space_id, handoff_receipts.c.handoff_receipt_id, unique=True)
    sa.Index("uq_work_handoff_receipts_receiver_mutation", handoff_receipts.c.space_id, handoff_receipts.c.handoff_id, handoff_receipts.c.receiver_worker_id, handoff_receipts.c.mutation_id, unique=True)

    review_decisions = sa.Table(
        "work_review_decisions", metadata,
        sa.Column("review_decision_id", sa.String(64), primary_key=True), _space_column(),
        sa.Column("task_head_id", sa.String(64), nullable=False),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("proposal_id", sa.String(64), nullable=True),
        sa.Column("predecessor_review_decision_id", sa.String(64), nullable=True),
        sa.Column("decision", sa.String(32), nullable=False),
        sa.Column("task_version", sa.Integer(), nullable=False),
        sa.Column("run_revision", sa.Integer(), nullable=False),
        sa.Column("task_revision_id", sa.String(64), nullable=False),
        sa.Column("task_revision_digest", sa.String(64), nullable=False),
        sa.Column("criterion_snapshot_digest", sa.String(64), nullable=False),
        sa.Column("artifact_evidence_ids_json", sa.Text(), nullable=False),
        sa.Column("artifact_set_digest", sa.String(64), nullable=False),
        sa.Column("note_markdown", sa.Text(), nullable=False),
        sa.Column("reviewer_actor_class", sa.String(32), nullable=False),
        sa.Column("reviewer_actor_id", sa.String(160), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("decision IN ('propose_completion', 'request_changes', 'accept', 'reject')", name="ck_work_review_decisions_decision"),
        sa.CheckConstraint("task_version >= 1 AND run_revision >= 1", name="ck_work_review_decisions_versions"),
        sa.CheckConstraint("length(task_revision_digest) = 64", name="ck_work_review_decisions_task_digest"),
        sa.CheckConstraint("length(criterion_snapshot_digest) = 64", name="ck_work_review_decisions_criterion_digest"),
        sa.CheckConstraint("length(artifact_set_digest) = 64", name="ck_work_review_decisions_artifact_digest"),
        _tenant_fk("task_head_id", "work_task_heads", "task_head_id", "fk_work_review_decisions_head"),
        _tenant_fk("run_id", "work_runs", "run_id", "fk_work_review_decisions_run"),
        _tenant_fk("proposal_id", "work_review_decisions", "review_decision_id", "fk_work_review_decisions_proposal", use_alter=True),
        _tenant_fk("predecessor_review_decision_id", "work_review_decisions", "review_decision_id", "fk_work_review_decisions_predecessor", use_alter=True),
        _tenant_fk("task_revision_id", "work_task_revisions", "task_revision_id", "fk_work_review_decisions_task_revision"),
    )
    sa.Index("uq_work_review_decisions_space_decision", review_decisions.c.space_id, review_decisions.c.review_decision_id, unique=True)
    sa.Index("ix_work_review_decisions_task_created", review_decisions.c.space_id, review_decisions.c.task_head_id, review_decisions.c.created_at)

    artifact_evidence = sa.Table(
        "work_artifact_evidence", metadata,
        sa.Column("artifact_evidence_id", sa.String(64), primary_key=True), _space_column(),
        sa.Column("artifact_id", sa.String(64), nullable=False),
        sa.Column("task_head_id", sa.String(64), nullable=False),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("step_id", sa.String(64), nullable=False),
        sa.Column("checkpoint_id", sa.String(64), nullable=True),
        sa.Column("execution_link_id", sa.String(64), nullable=True),
        sa.Column("execution_id", sa.String(64), nullable=True),
        sa.Column("runtime_id", sa.String(64), nullable=True),
        sa.Column("runtime_generation", sa.Integer(), nullable=True),
        sa.Column("content_kind", sa.String(64), nullable=False),
        sa.Column("source_kind", sa.String(64), nullable=False),
        sa.Column("mime_type", sa.String(160), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("captured_at", sa.DateTime(), nullable=False),
        sa.Column("hash_verified_at_creation", sa.Boolean(), nullable=False),
        sa.Column("criterion_snapshot_digest", sa.String(64), nullable=False),
        sa.Column("criterion_keys_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("byte_size >= 0", name="ck_work_artifact_evidence_byte_size"),
        sa.CheckConstraint("length(sha256) = 64", name="ck_work_artifact_evidence_sha256"),
        sa.CheckConstraint("length(criterion_snapshot_digest) = 64", name="ck_work_artifact_evidence_criterion_digest"),
        sa.CheckConstraint("execution_link_id IS NOT NULL OR execution_id IS NOT NULL OR runtime_id IS NOT NULL", name="ck_work_artifact_evidence_producer_identity"),
        sa.CheckConstraint("(runtime_id IS NULL AND runtime_generation IS NULL) OR (runtime_id IS NOT NULL AND runtime_generation >= 1)", name="ck_work_artifact_evidence_runtime_identity"),
        _tenant_fk("task_head_id", "work_task_heads", "task_head_id", "fk_work_artifact_evidence_head"),
        _tenant_fk("run_id", "work_runs", "run_id", "fk_work_artifact_evidence_run"),
        sa.ForeignKeyConstraint(
            ["space_id", "run_id", "step_id"],
            ["work_steps.space_id", "work_steps.run_id", "work_steps.step_id"],
            name="fk_work_artifact_evidence_step",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "run_id", "step_id", "checkpoint_id"],
            ["work_checkpoints.space_id", "work_checkpoints.run_id", "work_checkpoints.step_id", "work_checkpoints.checkpoint_id"],
            name="fk_work_artifact_evidence_checkpoint",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "run_id", "step_id", "execution_link_id"],
            ["work_execution_links.space_id", "work_execution_links.run_id", "work_execution_links.step_id", "work_execution_links.execution_link_id"],
            name="fk_work_artifact_evidence_execution_link",
        ),
    )
    sa.Index("uq_work_artifact_evidence_space_evidence", artifact_evidence.c.space_id, artifact_evidence.c.artifact_evidence_id, unique=True)
    sa.Index("uq_work_artifact_evidence_artifact", artifact_evidence.c.space_id, artifact_evidence.c.artifact_id, unique=True)
    sa.Index("ix_work_artifact_evidence_run_created", artifact_evidence.c.space_id, artifact_evidence.c.run_id, artifact_evidence.c.created_at)

    artifact_verifications = sa.Table(
        "work_artifact_verifications", metadata,
        sa.Column("artifact_verification_id", sa.String(64), primary_key=True), _space_column(),
        sa.Column("artifact_evidence_id", sa.String(64), nullable=False),
        sa.Column("artifact_sha256", sa.String(64), nullable=False),
        sa.Column("criterion_snapshot_digest", sa.String(64), nullable=False),
        sa.Column("criterion_key", sa.String(120), nullable=False),
        sa.Column("predecessor_artifact_verification_id", sa.String(64), nullable=True),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("decision", sa.String(32), nullable=False),
        sa.Column("verifier_actor_class", sa.String(32), nullable=False),
        sa.Column("verifier_actor_id", sa.String(160), nullable=False),
        sa.Column("reason_classification", sa.String(120), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("sequence >= 1", name="ck_work_artifact_verifications_sequence"),
        sa.CheckConstraint("length(artifact_sha256) = 64", name="ck_work_artifact_verifications_artifact_sha256"),
        sa.CheckConstraint("length(criterion_snapshot_digest) = 64", name="ck_work_artifact_verifications_criterion_digest"),
        sa.CheckConstraint("decision IN ('criterion_verified', 'rejected')", name="ck_work_artifact_verifications_decision"),
        _tenant_fk("artifact_evidence_id", "work_artifact_evidence", "artifact_evidence_id", "fk_work_artifact_verifications_evidence"),
        _tenant_fk("predecessor_artifact_verification_id", "work_artifact_verifications", "artifact_verification_id", "fk_work_artifact_verifications_predecessor", use_alter=True),
    )
    sa.Index("uq_work_artifact_verifications_space_verification", artifact_verifications.c.space_id, artifact_verifications.c.artifact_verification_id, unique=True)
    sa.Index("uq_work_artifact_verifications_sequence", artifact_verifications.c.space_id, artifact_verifications.c.artifact_evidence_id, artifact_verifications.c.criterion_key, artifact_verifications.c.sequence, unique=True)

    mutation_receipts = sa.Table(
        "work_mutation_receipts", metadata,
        sa.Column("receipt_id", sa.String(64), primary_key=True), _space_column(),
        sa.Column("mutation_id", sa.String(128), nullable=False),
        sa.Column("actor_class", sa.String(32), nullable=False),
        sa.Column("actor_id", sa.String(160), nullable=False),
        sa.Column("operation", sa.String(120), nullable=False),
        sa.Column("request_sha256", sa.String(64), nullable=False),
        sa.Column("response_json", sa.Text(), nullable=False),
        sa.Column("response_bytes", sa.Integer(), nullable=False),
        sa.Column("http_status", sa.Integer(), nullable=False),
        sa.Column("target_type", sa.String(64), nullable=False),
        sa.Column("target_id", sa.String(128), nullable=False),
        sa.Column("target_version", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("length(request_sha256) = 64", name="ck_work_mutation_receipts_request_sha256"),
        sa.CheckConstraint("response_bytes >= 0 AND response_bytes <= 65536", name="ck_work_mutation_receipts_response_bytes"),
        sa.CheckConstraint("http_status >= 100 AND http_status <= 599", name="ck_work_mutation_receipts_http_status"),
        sa.CheckConstraint("target_version IS NULL OR target_version >= 0", name="ck_work_mutation_receipts_target_version"),
    )
    sa.Index("uq_work_mutation_receipts_space_receipt", mutation_receipts.c.space_id, mutation_receipts.c.receipt_id, unique=True)
    sa.Index("uq_work_mutation_receipts_space_mutation", mutation_receipts.c.space_id, mutation_receipts.c.mutation_id, unique=True)
    sa.Index("ix_work_mutation_receipts_target", mutation_receipts.c.space_id, mutation_receipts.c.target_type, mutation_receipts.c.target_id)

    adoption_runs = sa.Table(
        "work_adoption_runs", metadata,
        sa.Column("adoption_run_id", sa.String(64), primary_key=True), _space_column(),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("selection_schema_version", sa.Integer(), nullable=False),
        sa.Column("selection_json", sa.Text(), nullable=False),
        sa.Column("selection_sha256", sa.String(64), nullable=False),
        sa.Column("classifier_name", sa.String(120), nullable=False),
        sa.Column("classifier_version", sa.Integer(), nullable=False),
        sa.Column("classifier_sha256", sa.String(64), nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("cursor_after_task_id", sa.String(64), nullable=True),
        sa.Column("selected_count", sa.Integer(), nullable=False),
        sa.Column("processed_count", sa.Integer(), nullable=False),
        sa.Column("adopted_count", sa.Integer(), nullable=False),
        sa.Column("no_op_count", sa.Integer(), nullable=False),
        sa.Column("reconciled_count", sa.Integer(), nullable=False),
        sa.Column("quarantined_count", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint("selection_schema_version >= 1", name="ck_work_adoption_runs_selection_schema"),
        sa.CheckConstraint("classifier_version >= 1", name="ck_work_adoption_runs_classifier_version"),
        sa.CheckConstraint("version >= 1", name="ck_work_adoption_runs_version"),
        sa.CheckConstraint("length(selection_sha256) = 64", name="ck_work_adoption_runs_selection_sha256"),
        sa.CheckConstraint("length(classifier_sha256) = 64", name="ck_work_adoption_runs_classifier_sha256"),
        sa.CheckConstraint("state IN ('pending', 'running', 'completed', 'failed', 'cancelled')", name="ck_work_adoption_runs_state"),
        sa.CheckConstraint("selected_count >= 0 AND processed_count >= 0 AND adopted_count >= 0 AND no_op_count >= 0 AND reconciled_count >= 0 AND quarantined_count >= 0", name="ck_work_adoption_runs_counters"),
        _tenant_fk("project_id", "work_projects", "project_id", "fk_work_adoption_runs_project"),
    )
    sa.Index("uq_work_adoption_runs_space_run", adoption_runs.c.space_id, adoption_runs.c.adoption_run_id, unique=True)
    sa.Index("ix_work_adoption_runs_state", adoption_runs.c.space_id, adoption_runs.c.state, adoption_runs.c.updated_at)

    adoption_items = sa.Table(
        "work_adoption_items", metadata,
        sa.Column("adoption_item_id", sa.String(64), primary_key=True), _space_column(),
        sa.Column("adoption_run_id", sa.String(64), nullable=False),
        sa.Column("source_task_id", sa.String(64), nullable=False),
        sa.Column("source_updated_at", sa.DateTime(), nullable=False),
        sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column("adoption_revision", sa.Integer(), nullable=False),
        sa.Column("predecessor_adoption_item_id", sa.String(64), nullable=True),
        sa.Column("task_head_id", sa.String(64), nullable=True),
        sa.Column("outcome", sa.String(24), nullable=False),
        sa.Column("classification_code", sa.String(120), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("adoption_revision >= 1", name="ck_work_adoption_items_revision"),
        sa.CheckConstraint("length(source_sha256) = 64", name="ck_work_adoption_items_source_sha256"),
        sa.CheckConstraint("outcome IN ('adopted', 'no_op', 'reconciled', 'quarantined')", name="ck_work_adoption_items_outcome"),
        _tenant_fk("adoption_run_id", "work_adoption_runs", "adoption_run_id", "fk_work_adoption_items_run"),
        _tenant_fk("predecessor_adoption_item_id", "work_adoption_items", "adoption_item_id", "fk_work_adoption_items_predecessor", use_alter=True),
        _tenant_fk("task_head_id", "work_task_heads", "task_head_id", "fk_work_adoption_items_head"),
    )
    sa.Index("uq_work_adoption_items_space_item", adoption_items.c.space_id, adoption_items.c.adoption_item_id, unique=True)
    sa.Index("uq_work_adoption_items_source_revision", adoption_items.c.space_id, adoption_items.c.adoption_run_id, adoption_items.c.source_task_id, adoption_items.c.adoption_revision, unique=True)

    shadow = sa.Table(
        "work_shadow_comparisons", metadata,
        sa.Column("shadow_comparison_id", sa.String(64), primary_key=True), _space_column(),
        sa.Column("source_mutation_id", sa.String(128), nullable=True),
        sa.Column("source_audit_id", sa.String(128), nullable=True),
        sa.Column("task_id", sa.String(64), nullable=False),
        sa.Column("classifier_name", sa.String(120), nullable=False),
        sa.Column("classifier_version", sa.Integer(), nullable=False),
        sa.Column("source_status", sa.String(32), nullable=False),
        sa.Column("canonical_status", sa.String(32), nullable=False),
        sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column("canonical_sha256", sa.String(64), nullable=False),
        sa.Column("classification", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("classifier_version >= 1", name="ck_work_shadow_comparisons_classifier_version"),
        sa.CheckConstraint("length(source_sha256) = 64", name="ck_work_shadow_comparisons_source_sha256"),
        sa.CheckConstraint("length(canonical_sha256) = 64", name="ck_work_shadow_comparisons_canonical_sha256"),
        sa.CheckConstraint("(source_mutation_id IS NOT NULL AND source_audit_id IS NULL) OR (source_mutation_id IS NULL AND source_audit_id IS NOT NULL)", name="ck_work_shadow_comparisons_source_identity"),
        sa.CheckConstraint("classification IN ('match', 'expected_divergence', 'unknown', 'contradiction')", name="ck_work_shadow_comparisons_classification"),
    )
    sa.Index("uq_work_shadow_comparisons_space_comparison", shadow.c.space_id, shadow.c.shadow_comparison_id, unique=True)
    sa.Index("uq_work_shadow_comparisons_mutation_observation", shadow.c.space_id, shadow.c.source_mutation_id, shadow.c.task_id, shadow.c.classifier_version, unique=True, sqlite_where=sa.text("source_mutation_id IS NOT NULL"), postgresql_where=sa.text("source_mutation_id IS NOT NULL"))
    sa.Index("uq_work_shadow_comparisons_audit_observation", shadow.c.space_id, shadow.c.source_audit_id, shadow.c.task_id, shadow.c.classifier_version, unique=True, sqlite_where=sa.text("source_audit_id IS NOT NULL"), postgresql_where=sa.text("source_audit_id IS NOT NULL"))
    sa.Index("ix_work_shadow_comparisons_task_created", shadow.c.space_id, shadow.c.task_id, shadow.c.created_at)

    return metadata


# The schema declaration and its fingerprint algorithm are migration-local. No live
# application metadata is imported, so later ORM changes cannot redefine adoption.
MIGRATION_METADATA = _build_metadata(project_version_server_default=True)
PRE_0011_METADATA = _build_metadata(project_version_server_default=False)

# Structural schema and server-default fingerprints are deliberately separate:
# PostgreSQL reflection adds casts around defaults, while the structural
# fingerprints remain identical to the audited 0010 forms.  Both are required
# for recognition; neither is derived from live application metadata.
HISTORICAL_SCHEMA_DIGESTS = {
    "sqlite": {
        "dc94": "51a22f0d8a9676457d9f3c2cbacfa2c9abb7dc732d956e6929ff8f441247fd8c",
        "5762": "66040753b04df4ff4ec47c6e416a8d71b7981c77067a71d0e91659c676d981ab",
        "c5_fd44": "32cf8fdd316a9c80995c94158f5828e5b293a106c2b8904b619b175d74961783",
        "b655": "c887af34318b2436382d372510b1678f280fdb19cc45a8bfa99fa00e260ab929",
        "d57": "5a14b9d9c9e8d51e1444a4d4c14e79a6257759d8736780d848b8d2efef39320b",
    },
    "postgresql": {
        "dc94": "af46a26c29f7e60f98ec041557783956a81de4b5026da706f42f256a5eaaf476",
        "5762": "b6cf145cea3aaab3e9a9da7ff4874481479cedd19aa061811755e0177dbcb832",
        "c5_fd44": "6b8e75fe98e8a34b2ff50a902079a14398f997c9248e1263555f5335cfcf7c91",
        "b655": "3aca88eae80f40b8f5233b3943803523944a50498f2c26e17590d521d9dd1b23",
        "d57": "86cdc266871be1aa9139e8c4c1852e3df44ba6e4e04ee10ad25c217faeb95d09",
        "real_pg_final": "395025ce0a7f17b1b664836db28bba43057195155e03428f86d6aff5a4840f60",
    },
}
HISTORICAL_DEFAULT_DIGESTS = {
    "sqlite": {
        "dc94": "616f4f71d8167fa839ba1c108ac36d5e810519b3dc6267b5718c96c08d825d84",
        "5762": "616f4f71d8167fa839ba1c108ac36d5e810519b3dc6267b5718c96c08d825d84",
        "c5_fd44": "616f4f71d8167fa839ba1c108ac36d5e810519b3dc6267b5718c96c08d825d84",
        "b655": "616f4f71d8167fa839ba1c108ac36d5e810519b3dc6267b5718c96c08d825d84",
        "d57": "60fc3e26cbd6a740aebab2d385e4b17d9a99968e332db934616fd1570e41cf96",
    },
    "postgresql": {
        "dc94": "616f4f71d8167fa839ba1c108ac36d5e810519b3dc6267b5718c96c08d825d84",
        "5762": "616f4f71d8167fa839ba1c108ac36d5e810519b3dc6267b5718c96c08d825d84",
        "c5_fd44": "616f4f71d8167fa839ba1c108ac36d5e810519b3dc6267b5718c96c08d825d84",
        "b655": "616f4f71d8167fa839ba1c108ac36d5e810519b3dc6267b5718c96c08d825d84",
        "d57": "60fc3e26cbd6a740aebab2d385e4b17d9a99968e332db934616fd1570e41cf96",
        "real_pg_final": "60fc3e26cbd6a740aebab2d385e4b17d9a99968e332db934616fd1570e41cf96",
    },
}
TARGET_SCHEMA_DIGESTS = {
    "sqlite": "5a14b9d9c9e8d51e1444a4d4c14e79a6257759d8736780d848b8d2efef39320b",
    "postgresql": "395025ce0a7f17b1b664836db28bba43057195155e03428f86d6aff5a4840f60",
}
TARGET_DEFAULT_DIGESTS = {
    "sqlite": "cb58d9aa63ff4e186875f03f7f6308aab16b3b503b89eaa4433048e49d8f0e4f",
    "postgresql": "cb58d9aa63ff4e186875f03f7f6308aab16b3b503b89eaa4433048e49d8f0e4f",
}

# Immutable per-dialect digests of the exact schema declared above. These values
# are intentionally literal rather than derived from application metadata.
EXPECTED_SHAPE_DIGESTS: dict[str, dict[str, str]] = {
    "sqlite": {
        "work_adoption_items": "8def986a61ac471d324a79f3c888503b5dd92c34f68b91287fc38395c4037e22",
        "work_adoption_runs": "80ce3fe5cbbeea651763ab9624042c680e271294ec6f1b8473299694e3c0f730",
        "work_artifact_evidence": "f74247cf182d153d6f5bd3d8c45f7d4a1fe3310b303114fdf74dbb5887777a88",
        "work_artifact_verifications": "f778058b80f09c169d74e48b4c6b5a69783213a8d48f552a2fc3dc2d7f4cf7b0",
        "work_checkpoints": "8ce88d7209576bd6d28a6b577c4e2558755d398ff6d6c8fbf4231ee33b010366",
        "work_execution_links": "40e6890cf4e33389aeece5c138653cf1a4192a89a6977a4d825abd04039c2d58",
        "work_handoff_receipts": "2a5bfc763e20b3be642a94b0db51cb107057b7075d7ec1b6d409f067216defa4",
        "work_handoffs": "faea97d2d034d4db744dff561fe552c597b0f5fd38a9600c44ba725b7bde0815",
        "work_mutation_receipts": "c156d4d8ef9368c9681c2415052c2cd9dc1ef9bc0dc03dced79f3abe617ba0b6",
        "work_projects": "13987e1d2c17b593ccc5ce723bee21a319e55130c0bb8b85325433a95c3f84c1",
        "work_review_decisions": "207f6e684ad3d99e77504c79206302160a107073c43dfecdde048c6c1ecea8e9",
        "work_runs": "c0c9de5277b95b366b759352f560d833291e2c1ead92e6e5dbed243bd8a4dcf0",
        "work_shadow_comparisons": "f18422708a80e9580a8016a3f0a54ecf6a2dc50d89b85b8f0b67db8277c42ea1",
        "work_step_dependencies": "fd745a846c460c4c9a16cd0a910bda628899c0d104ae0c9439f9bf9578b51b8b",
        "work_steps": "7929619d4dc01073d262be5ede614ae727588ba9de92809d9567d766862ee812",
        "work_task_heads": "6f4831ed91b226bcaf42106b79127531b39416ba9dc13627758a6bea3ff4f853",
        "work_task_relations": "ed0fe370520018499daf71dff7c8aeae67be6bae2afd1c4b8cf2fe30ed2bf51f",
        "work_task_revisions": "25f726d984a896a355a3b19181695f2d023f2b561c66850a6f8c85af3f50db33",
    },
    "postgresql": {
        "work_adoption_items": "a68e5cc9069aba77ef725d181c2e2b70145120319bc8e62e746e86a7e142dec9",
        "work_adoption_runs": "b68de638b897d2f8b609c1a8a775efc5c62e879a748c33f8f24cd8154a0e2a1f",
        "work_artifact_evidence": "70e275a77469df5bd751335b6007232ae08b9af216f3b68784824e279bfd69df",
        "work_artifact_verifications": "0210a96f032dc353ec88b77d38b22f9f6f815ccd37cd970a508b303e9b1155a7",
        "work_checkpoints": "179083a912bc785016cf4d005006c440e235feab34f0c34e16f2378067420d6a",
        "work_execution_links": "268b28ca18a524bc70d23f078ad2a6c94d3e5d60943cef4535b297f2f8589644",
        "work_handoff_receipts": "f998b3af2f1a6f990931f333e1d93e52a60d6aa1c98140652e8ada6a37f0228f",
        "work_handoffs": "98939163b9ee685b6bec9e5593fd0f580cb3ffa6dbbbf47e81a519a5d4775689",
        "work_mutation_receipts": "2cc396012c257be13a0eaa26328efb8e42a3d4c38882df2c8653527b06f28abb",
        "work_projects": "b99c4dd40032b0252d565b3c178c71e5426f9f054eac84d34b94d3c3c6c19552",
        "work_review_decisions": "7c7c17788292ac0f2e999de8f2f27ac9fdb42ef82e8406c31f11af1bc32290bd",
        "work_runs": "7c9fe492b3c5253e343dd4cb5d80e648d8348b454538d2aa525cac61e49755b3",
        "work_shadow_comparisons": "866fe3fbfd318ca9ea68bb70349252e37875c51ea107c17e3e85dddf786c32f8",
        "work_step_dependencies": "d00c712d5ea00292636cc7373b27451d5602a508e15c13e336481b46fbeba133",
        "work_steps": "bb997b46422792900d8081b7184f07a80c49143aa85ef4f71d6f1b4125e549b1",
        "work_task_heads": "c4895470936f4fb5e3253303ebec367d9d425e0c67aac2bc01d5cb3b9a8208e7",
        "work_task_relations": "b024f9d8ff2dd1a5abab54e37fccfaaf39039685f5d81321081098a2187933a9",
        "work_task_revisions": "bc5792376979f0199e8094cea053d073da1b4a2efc2aa0ba4024f10f3b653014",
    },
}


def _normalized_sql(value: object | None) -> str | None:
    if value is None:
        return None
    normalized = str(value).lower().replace('"', "")
    normalized = re.sub(r"::(?:character varying|timestamp without time zone|text|integer|boolean)", "", normalized)
    normalized = "".join(normalized.split())
    normalized = re.sub(r"\(([a-z_][a-z0-9_.]*)\)", r"\1", normalized)
    normalized = re.sub(
        r"([a-z_][a-z0-9_.]*)=any\(array\[(.*?)\]\[\]\)",
        r"\1in(\2)",
        normalized,
    )
    while normalized.startswith("(") and normalized.endswith(")"):
        depth = 0
        encloses_all = True
        for index, character in enumerate(normalized):
            depth += character == "("
            depth -= character == ")"
            if depth == 0 and index != len(normalized) - 1:
                encloses_all = False
                break
        if not encloses_all or depth != 0:
            break
        normalized = normalized[1:-1]
    return normalized


def _normalized_default_sql(value: object | None) -> str | None:
    """Normalize reflected/default-clause SQL without erasing its value."""
    if value is None:
        return None
    normalized = _normalized_sql(value)
    if normalized is None:
        return None
    # PostgreSQL may expose simple literals as nested parenthesized casts.
    normalized = re.sub(r"::(?:integer|bigint|smallint|numeric|boolean|text|character varying)", "", normalized)
    return _normalized_sql(normalized)


def _canonical_index_sql(value: object | None) -> str | None:
    if value is None:
        return None
    raw = str(value).lower().replace('"', '')
    # Keep the indexed expression, collation/opclass, ordering, and predicate,
    # while discarding dialect-specific CREATE INDEX boilerplate and schema name.
    body = re.sub(
        r"^create\s+(?:unique\s+)?index\s+\S+\s+on\s+(?:\S+\.)?\S+\s+(?:using\s+\S+\s+)?",
        "",
        raw,
    )
    normalized = _normalized_sql(body)
    if normalized is None:
        return None
    return re.sub(r"where\(([^()]*)\)$", r"where\1", normalized)


def _shape_digest(shape: dict[str, object]) -> str:
    def freeze(value: object) -> object:
        if isinstance(value, dict):
            return [[str(key), freeze(item)] for key, item in sorted(value.items())]
        if isinstance(value, (set, frozenset)):
            return sorted((freeze(item) for item in value), key=repr)
        if isinstance(value, (tuple, list)):
            return [freeze(item) for item in value]
        return value
    payload = json.dumps(freeze(shape), separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


def _declared_shape(table: sa.Table, dialect: sa.Dialect) -> dict[str, object]:
    foreign_keys = {
        (tuple(constraint.column_keys), constraint.referred_table.name,
         tuple(element.target_fullname.rsplit(".", 1)[1] for element in constraint.elements))
        for constraint in table.constraints if isinstance(constraint, sa.ForeignKeyConstraint)
    }
    checks = {
        (constraint.name, _normalized_sql(constraint.sqltext))
        for constraint in table.constraints if isinstance(constraint, sa.CheckConstraint)
    }
    indexes = {
        index.name: (
            tuple(column.name for column in index.columns), bool(index.unique),
            _normalized_sql(index.dialect_options[dialect.name].get("where")),
            _canonical_index_sql(str(sa.schema.CreateIndex(index).compile(dialect=dialect))),
        )
        for index in table.indexes
    }
    return {
        "columns": {
            column.name: (
                str(column.type.compile(dialect=dialect)).lower(), bool(column.nullable),
                _normalized_default_sql(column.server_default.arg if column.server_default is not None else None),
            )
            for column in table.columns
        },
        "primary_key": tuple(column.name for column in table.primary_key.columns),
        "foreign_keys": foreign_keys, "checks": checks, "indexes": indexes,
    }


def _database_index_sql(inspector: sa.Inspector, table_name: str, dialect: sa.Dialect) -> dict[str, str | None]:
    bind = inspector.bind
    connection = bind if isinstance(bind, sa.Connection) else bind.connect()
    if dialect.name == "sqlite":
        try:
            rows = connection.execute(
                sa.text("SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = :table_name"),
                {"table_name": table_name},
            )
            return {name: _canonical_index_sql(sql) for name, sql in rows if sql is not None}
        finally:
            if connection is not bind:
                connection.close()
    if dialect.name == "postgresql":
        try:
            rows = connection.execute(
                sa.text(
                    "SELECT indexname, indexdef FROM pg_indexes "
                    "WHERE schemaname = current_schema() AND tablename = :table_name"
                ),
                {"table_name": table_name},
            )
            return {name: _canonical_index_sql(sql) for name, sql in rows}
        finally:
            if connection is not bind:
                connection.close()
    if connection is not bind:
        connection.close()
    return {}


def _database_shape(inspector: sa.Inspector, table_name: str, dialect: sa.Dialect) -> dict[str, object]:
    index_sql = _database_index_sql(inspector, table_name, dialect)
    return {
        "columns": {
            column["name"]: (
                str(column["type"].compile(dialect=dialect)).lower(), bool(column["nullable"]),
                _normalized_default_sql(column.get("default")),
            )
            for column in inspector.get_columns(table_name)
        },
        "primary_key": tuple(inspector.get_pk_constraint(table_name)["constrained_columns"]),
        "foreign_keys": {
            (tuple(fk["constrained_columns"]), fk["referred_table"], tuple(fk["referred_columns"]))
            for fk in inspector.get_foreign_keys(table_name)
        },
        "checks": {(check.get("name"), _normalized_sql(check.get("sqltext"))) for check in inspector.get_check_constraints(table_name)},
        "indexes": {
            index["name"]: (
                tuple(index["column_names"]), bool(index["unique"]),
                _normalized_sql((index.get("dialect_options") or {}).get(f"{dialect.name}_where")),
                index_sql.get(index["name"]),
            )
            for index in inspector.get_indexes(table_name)
        },
    }


def _structural_shape(shape: dict[str, object]) -> dict[str, object]:
    """Exclude defaults only after they have been captured in the full shape."""
    return {
        **shape,
        "columns": {
            name: (column[0], column[1])
            for name, column in shape["columns"].items()  # type: ignore[union-attr]
        },
    }


def _database_default_digest(inspector: sa.Inspector, dialect: sa.Dialect) -> str:
    return _shape_digest({
        name: {
            column["name"]: _normalized_default_sql(column.get("default"))
            for column in inspector.get_columns(name)
        }
        for name in sorted(WORK_GRAPH_TABLES)
    })


_KNOWN_LATER_WORK_TABLES = {"work_run_controls", "work_step_leases"}


def _legacy_0010_upgrade_should_never_run_here() -> bool:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())
    unknown = (
        {name for name in existing if name.startswith("work_")}
        - WORK_GRAPH_TABLES
        - _KNOWN_LATER_WORK_TABLES
    )
    if unknown:
        raise RuntimeError(f"unknown Work Graph V2 schema tables: {', '.join(sorted(unknown))}")
    present = existing & WORK_GRAPH_TABLES
    if not present:
        return False
    if present != WORK_GRAPH_TABLES:
        raise RuntimeError(
            "partial Work Graph V2 schema exists; missing tables: "
            + ", ".join(sorted(WORK_GRAPH_TABLES - present))
        )
    dialect = bind.dialect
    for table_name in sorted(WORK_GRAPH_TABLES):
        actual = _database_shape(inspector, table_name, dialect)
        expected_digest = EXPECTED_SHAPE_DIGESTS.get(dialect.name, {}).get(table_name)
        if expected_digest is None or _shape_digest(_structural_shape(actual)) != expected_digest:
            raise RuntimeError(f"incompatible Work Graph V2 schema shape: {table_name}")
    return True


def _database_schema_digest(bind: sa.Connection) -> str:
    inspector = sa.inspect(bind)
    return _shape_digest({
        name: _shape_digest(_structural_shape(_database_shape(inspector, name, bind.dialect)))
        for name in sorted(WORK_GRAPH_TABLES)
    })


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())
    unknown = (
        {name for name in existing if name.startswith("work_")}
        - WORK_GRAPH_TABLES
        - _KNOWN_LATER_WORK_TABLES
    )
    if unknown:
        raise RuntimeError(f"unknown Work Graph V2 schema tables: {', '.join(sorted(unknown))}")
    present = existing & WORK_GRAPH_TABLES
    if present != WORK_GRAPH_TABLES:
        raise RuntimeError("partial Work Graph V2 schema exists; missing tables: " + ", ".join(sorted(WORK_GRAPH_TABLES - present)))
    # Recognize only audited historical 0010 forms.  The table fingerprint itself
    # detects every semantic hardening, including run-scoped provenance and partial
    # unique indexes.  The only 0011 delta is the work_projects server default.
    actual = {
        name: _shape_digest(_structural_shape(_database_shape(inspector, name, bind.dialect)))
        for name in sorted(WORK_GRAPH_TABLES)
    }
    structural_digest = _shape_digest(actual)
    default_digest = _database_default_digest(inspector, bind.dialect)
    historical = HISTORICAL_SCHEMA_DIGESTS.get(bind.dialect.name, {})
    historical_defaults = HISTORICAL_DEFAULT_DIGESTS.get(bind.dialect.name, {})
    current_final_0010_default = TARGET_DEFAULT_DIGESTS.get(bind.dialect.name)
    if (
        not any(
            structural_digest == schema_digest
            and default_digest == historical_defaults.get(historical_name)
            for historical_name, schema_digest in historical.items()
        )
        # A complete empty schema can also have been created through the live
        # ORM bootstrap before 0011 ran.  Its audited b655/d57/real_pg_final
        # structural forms already carry DEFAULT 1; accept only that exact
        # post-0011 default, never an arbitrary altered default.
        and not any(
            structural_digest == historical.get(historical_name)
            and default_digest == current_final_0010_default
            for historical_name in ("b655", "d57", "real_pg_final")
        )
    ):
        raise RuntimeError(
            f"incompatible Work Graph V2 schema shape: "
            f"structural={structural_digest}, defaults={default_digest}"
        )
    # SQLite schema inspection starts an implicit read transaction. Commit it before
    # taking the exclusive maintenance transaction; no DDL has happened yet.
    if bind.dialect.name == "sqlite" and bind.in_transaction():
        bind.commit()
    if bind.dialect.name == "postgresql":
        for name in sorted(WORK_GRAPH_TABLES):
            bind.exec_driver_sql(f'LOCK TABLE "{name}" IN ACCESS EXCLUSIVE MODE')
    elif bind.dialect.name == "sqlite":
        bind.exec_driver_sql("BEGIN EXCLUSIVE")
    try:
        inspector = sa.inspect(bind)
        actual = {
            name: _shape_digest(_structural_shape(_database_shape(inspector, name, bind.dialect)))
            for name in sorted(WORK_GRAPH_TABLES)
        }
        if (
            _shape_digest(actual) != structural_digest
            or _database_default_digest(inspector, bind.dialect) != default_digest
        ):
            raise RuntimeError("incompatible Work Graph V2 schema shape changed during maintenance fence")
        populated = [name for name in sorted(WORK_GRAPH_TABLES) if bind.execute(sa.select(sa.literal(1)).select_from(PRE_0011_METADATA.tables[name]).limit(1)).first() is not None]
        if populated:
            raise RuntimeError("refuses to rebuild non-empty Work Graph V2 schema; populated tables: " + ", ".join(populated))
        PRE_0011_METADATA.drop_all(bind=bind, tables=[PRE_0011_METADATA.tables[name] for name in sorted(WORK_GRAPH_TABLES)], checkfirst=True)
        MIGRATION_METADATA.create_all(bind=bind, tables=[MIGRATION_METADATA.tables[name] for name in sorted(WORK_GRAPH_TABLES)], checkfirst=False)
    except Exception:
        if bind.in_transaction():
            bind.rollback()
        raise


def downgrade() -> None:
    bind = op.get_bind()
    tables = [MIGRATION_METADATA.tables[name] for name in sorted(WORK_GRAPH_TABLES)]

    inspector = sa.inspect(bind)
    target_digest = TARGET_SCHEMA_DIGESTS.get(bind.dialect.name)
    target_default_digest = TARGET_DEFAULT_DIGESTS.get(bind.dialect.name)
    if (
        target_digest is None
        or target_default_digest is None
        or _database_schema_digest(bind) != target_digest
        or _database_default_digest(inspector, bind.dialect) != target_default_digest
    ):
        raise RuntimeError("incompatible post-0011 Work Graph V2 schema shape")

    def refuse_populated() -> None:
        existing = set(sa.inspect(bind).get_table_names())
        present = existing & WORK_GRAPH_TABLES
        if present != WORK_GRAPH_TABLES:
            raise RuntimeError("refuses to downgrade partial Work Graph V2 schema")
        populated_tables = [
            table_name for table_name in sorted(present)
            if bind.execute(sa.select(sa.literal(1)).select_from(MIGRATION_METADATA.tables[table_name]).limit(1)).first() is not None
        ]
        if populated_tables:
            raise RuntimeError(
                "refuses to downgrade non-empty Work Graph V2 schema; populated tables: "
                + ", ".join(populated_tables)
            )

    if bind.dialect.name == "postgresql":
        # These transaction-scoped locks fence writers before the final emptiness
        # check. They are acquired in a deterministic order and retained until
        # Alembic commits or rolls back this migration transaction.
        for table_name in sorted(WORK_GRAPH_TABLES):
            bind.exec_driver_sql(f'LOCK TABLE "{table_name}" IN ACCESS EXCLUSIVE MODE')
        refuse_populated()
        MIGRATION_METADATA.drop_all(bind=bind, tables=tables, checkfirst=True)
        PRE_0011_METADATA.create_all(bind=bind, tables=[PRE_0011_METADATA.tables[name] for name in sorted(WORK_GRAPH_TABLES)], checkfirst=False)
        return
    if bind.dialect.name != "sqlite":
        refuse_populated()
        MIGRATION_METADATA.drop_all(bind=bind, tables=tables, checkfirst=True)
        PRE_0011_METADATA.create_all(bind=bind, tables=[PRE_0011_METADATA.tables[name] for name in sorted(WORK_GRAPH_TABLES)], checkfirst=False)
        return
    try:
        bind.exec_driver_sql("BEGIN EXCLUSIVE")
    except Exception as exc:
        raise RuntimeError("refuses to downgrade without SQLite exclusive maintenance lock") from exc
    try:
        refuse_populated()
        # SQLAlchemy's schema dropper reverses dependency order for this complete table set.
        MIGRATION_METADATA.drop_all(bind=bind, tables=tables, checkfirst=True)
        PRE_0011_METADATA.create_all(bind=bind, tables=[PRE_0011_METADATA.tables[name] for name in sorted(WORK_GRAPH_TABLES)], checkfirst=False)
    except Exception as exc:
        if bind.in_transaction():
            bind.rollback()
        # SQLite DDL can outlive a failed Alembic transaction. Recreate every missing
        # P2A table before returning so the old version remains fail-closed and retryable.
        try:
            MIGRATION_METADATA.create_all(bind=bind, tables=tables, checkfirst=True)
        except Exception as repair_exc:
            raise RuntimeError("downgrade failed and Work Graph V2 schema repair failed; manual recovery required") from repair_exc
        if isinstance(exc, RuntimeError) and str(exc).startswith("refuses to downgrade"):
            raise
        raise RuntimeError("downgrade failed; empty schema restored and retry is safe") from exc
