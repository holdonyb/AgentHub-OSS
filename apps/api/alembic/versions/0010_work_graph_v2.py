"""additive Work Graph V2 core schema

Revision ID: 0010_work_graph_v2
Revises: 0009_runtime_fabric_v1
Create Date: 2026-08-13
"""

from __future__ import annotations

import hashlib
import json
import re

from alembic import op
import sqlalchemy as sa


revision = "0010_work_graph_v2"
down_revision = "0009_runtime_fabric_v1"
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


def _build_metadata() -> sa.MetaData:
    metadata = sa.MetaData()
    sa.Table("spaces", metadata, sa.Column("space_id", sa.String(64), primary_key=True))

    projects = sa.Table(
        "work_projects", metadata,
        sa.Column("project_id", sa.String(64), primary_key=True), _space_column(),
        sa.Column("name", sa.String(240), nullable=False),
        sa.Column("description_markdown", sa.Text(), nullable=False),
        sa.Column("graph_version", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.String(160), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("archived_at", sa.DateTime(), nullable=True),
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
        _tenant_fk("predecessor_task_revision_id", "work_task_revisions", "task_revision_id", "fk_work_task_revisions_predecessor"),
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
        _tenant_fk("predecessor_run_id", "work_runs", "run_id", "fk_work_runs_predecessor"),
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
        _tenant_fk("step_id", "work_steps", "step_id", "fk_work_execution_links_step"),
        _tenant_fk("predecessor_execution_link_id", "work_execution_links", "execution_link_id", "fk_work_execution_links_predecessor"),
    )
    sa.Index("uq_work_execution_links_space_link", execution_links.c.space_id, execution_links.c.execution_link_id, unique=True)
    sa.Index("uq_work_execution_links_step_attempt", execution_links.c.space_id, execution_links.c.step_id, execution_links.c.attempt_number, unique=True)
    sa.Index("uq_work_execution_links_execution_attempt", execution_links.c.space_id, execution_links.c.execution_id, unique=True, sqlite_where=sa.text("execution_id IS NOT NULL"), postgresql_where=sa.text("execution_id IS NOT NULL"))
    sa.Index("uq_work_execution_links_job_attempt", execution_links.c.space_id, execution_links.c.job_id, execution_links.c.attempt_number, unique=True, sqlite_where=sa.text("job_id IS NOT NULL"), postgresql_where=sa.text("job_id IS NOT NULL"))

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
        _tenant_fk("step_id", "work_steps", "step_id", "fk_work_checkpoints_step"),
        _tenant_fk("predecessor_checkpoint_id", "work_checkpoints", "checkpoint_id", "fk_work_checkpoints_predecessor"),
        _tenant_fk("execution_link_id", "work_execution_links", "execution_link_id", "fk_work_checkpoints_execution_link"),
    )
    sa.Index("uq_work_checkpoints_space_checkpoint", checkpoints.c.space_id, checkpoints.c.checkpoint_id, unique=True)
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
        _tenant_fk("step_id", "work_steps", "step_id", "fk_work_handoffs_step"),
        _tenant_fk("source_checkpoint_id", "work_checkpoints", "checkpoint_id", "fk_work_handoffs_checkpoint"),
        _tenant_fk("execution_link_id", "work_execution_links", "execution_link_id", "fk_work_handoffs_execution_link"),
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
        _tenant_fk("proposal_id", "work_review_decisions", "review_decision_id", "fk_work_review_decisions_proposal"),
        _tenant_fk("predecessor_review_decision_id", "work_review_decisions", "review_decision_id", "fk_work_review_decisions_predecessor"),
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
        _tenant_fk("step_id", "work_steps", "step_id", "fk_work_artifact_evidence_step"),
        _tenant_fk("checkpoint_id", "work_checkpoints", "checkpoint_id", "fk_work_artifact_evidence_checkpoint"),
        _tenant_fk("execution_link_id", "work_execution_links", "execution_link_id", "fk_work_artifact_evidence_execution_link"),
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
        _tenant_fk("predecessor_artifact_verification_id", "work_artifact_verifications", "artifact_verification_id", "fk_work_artifact_verifications_predecessor"),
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
        _tenant_fk("predecessor_adoption_item_id", "work_adoption_items", "adoption_item_id", "fk_work_adoption_items_predecessor"),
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
        sa.CheckConstraint("source_mutation_id IS NOT NULL OR source_audit_id IS NOT NULL", name="ck_work_shadow_comparisons_source_identity"),
        sa.CheckConstraint("classification IN ('match', 'expected_divergence', 'unknown', 'contradiction')", name="ck_work_shadow_comparisons_classification"),
    )
    sa.Index("uq_work_shadow_comparisons_space_comparison", shadow.c.space_id, shadow.c.shadow_comparison_id, unique=True)
    sa.Index("uq_work_shadow_comparisons_observation", shadow.c.space_id, shadow.c.source_mutation_id, shadow.c.source_audit_id, shadow.c.task_id, shadow.c.classifier_version, unique=True)
    sa.Index("ix_work_shadow_comparisons_task_created", shadow.c.space_id, shadow.c.task_id, shadow.c.created_at)

    return metadata


# The schema declaration and its fingerprint algorithm are migration-local. No live
# application metadata is imported, so later ORM changes cannot redefine adoption.
MIGRATION_METADATA = _build_metadata()

# Immutable per-dialect digests of the exact schema declared above. These values
# are intentionally literal rather than derived from application metadata.
EXPECTED_SHAPE_DIGESTS: dict[str, dict[str, str]] = {
    "sqlite": {
        "work_adoption_items": "aad9424959e1ea29c3c65af0fefc55811ff2685150f5779a1a81b234fb6ceaed",
        "work_adoption_runs": "e1ce7f2de27d5dd456a25e29e1cf4e9c0ca91bb1a25f91e986287f201fb51a52",
        "work_artifact_evidence": "c00fe964adc107352f4ba8e9fed9cc6534ee36faae1cdd29262bae621f88f427",
        "work_artifact_verifications": "3d71594e6f8d6d5f910be904aa81d46dad7ff952fc1297f02a0066534a39cd99",
        "work_checkpoints": "e9d9c30eaad6b4355a62ddb2417f1ae84bdc6c1f9d26e82363e4f5598e9901ba",
        "work_execution_links": "f6a497fa4f571df3aac96c967f17bb913c037d45f88b26ade851e3f55f9c5b23",
        "work_handoff_receipts": "06ceed0f52b53e3be4b6e45b061a32dd2eb1c83d2091076642826d9663e19d46",
        "work_handoffs": "3e0317b4377359b4e0ac149de572f1a61990d7318067d7babce25aa46d684e2f",
        "work_mutation_receipts": "32fcf198be976b6a526bbcb2fcbd90edfe1610a0f10388ae7f8133807bbfbff0",
        "work_projects": "8269f1f6299ab5702c622aeebe6b83d1069da06e093c4b0bf7c41492c739b5d4",
        "work_review_decisions": "9d39608bae2bf8dcc9bb165d79f35d3437c919ed0a8ae933ea533e9b80d0d0dd",
        "work_runs": "85d722f36e7308fd3f53f2341f824506025f31f83a7be3219a424221c0bd41e5",
        "work_shadow_comparisons": "2b05e16cc50d7c641aabd21bfd3b8c90a1e28615a50a5b30735ee5be45713e14",
        "work_step_dependencies": "7c1f0ff81b2a824613aba212fc4e5c00f3d204b5aa69c825238a3a5736c0286f",
        "work_steps": "1f6da3f4f1acd14f7ba50ab9883d7e7d000be9754519db7c9eebbbb24dc26cf4",
        "work_task_heads": "d39ccc746aed73a88b2d27e4f50169569d2e448ea5de6f27bb9a34d1922f571e",
        "work_task_relations": "725788cce411b7791a2c6847ef6d011534a0ffe31ddacccde5cb6c80b44b56b1",
        "work_task_revisions": "aad4158ff519d0270b972acfe0b95388d481befbd8d119915849024417e9e218",
    },
    "postgresql": {
        "work_adoption_items": "aa8d4341716f5cd1130fa39dafe0b8df705bb822eb3c707379da46e072b201a3",
        "work_adoption_runs": "4c0b49f6e52dba4e71b37ef4435e295a195174a444750ec641861648baedf9b3",
        "work_artifact_evidence": "c91853f95361ad45058cd4cd67e9c57160552cc90e003b5facda9110fd5d938e",
        "work_artifact_verifications": "4e5eb882d5d7ef60da09254c1cc9c22f4a36c1a6a18bea58e2917dcaaddbc10e",
        "work_checkpoints": "85c047fc5e8d34721754c563380683e4a4ba6b243b6a3ad9a8da487d782e20a8",
        "work_execution_links": "38bd0dba1ce6e75d9af35bc757c89050baef5743506785760d56e5ab634c25f8",
        "work_handoff_receipts": "b127164d1f81b090eaa6d7115129af4bbe81b03b85976c926d9f1b89c08f65d6",
        "work_handoffs": "2e51a72836fb3a7acd94949e783d22739677bc371aca12082e5e43c0ec707016",
        "work_mutation_receipts": "f7ee46bde6cebffd40e028962d91d1188a17ef1d8bd9fd86e25aa52c230fe434",
        "work_projects": "cc0d2b49d8e36f525b70370d125cd4728831e59808a41a59737e4d8c0fb11ec9",
        "work_review_decisions": "a9a109605347fe7521445c0e0b32ff65b1d49f24a62dfb26aeabcec9d3ca3f2e",
        "work_runs": "09454ddae9649fb73c5b1051d3e2aa636fdae4907623f1cc463a4d9fb2ddb4d6",
        "work_shadow_comparisons": "3370a99561286a9be44998810a0321893df65f0cdb4d5d45810c56a80f6156da",
        "work_step_dependencies": "d52c8ba6859733f2f3c42311c6188407c60d6bd5537f27653ecbf8bfcad9de9d",
        "work_steps": "9eba15cd4b7328e632dfa6cdfe17a701cc43b25e73f86ed6eaab86e03b47e7c8",
        "work_task_heads": "352195223b221f1eab966554b328d5b01601fd247fab9b9e5112c9bee1c0f4ff",
        "work_task_relations": "0aeac6f59bf9180b045d90fa7ed763e1921858059966e9eaeef7bd9a25020cbb",
        "work_task_revisions": "bd9416fd83a981c60a36e8778780834b51f302d9f7a3a2d974223641b5080a92",
    },
}


def _normalized_sql(value: object | None) -> str | None:
    if value is None:
        return None
    normalized = str(value).lower().replace('"', "")
    normalized = re.sub(r"::(?:character varying|timestamp without time zone|text|integer|boolean)", "", normalized)
    normalized = "".join(normalized.split())
    normalized = re.sub(r"\(([a-z_][a-z0-9_.]*)\)", r"\1", normalized)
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
        )
        for index in table.indexes
    }
    return {
        "columns": {column.name: (str(column.type.compile(dialect=dialect)).lower(), bool(column.nullable)) for column in table.columns},
        "primary_key": tuple(column.name for column in table.primary_key.columns),
        "foreign_keys": foreign_keys, "checks": checks, "indexes": indexes,
    }


def _database_shape(inspector: sa.Inspector, table_name: str, dialect: sa.Dialect) -> dict[str, object]:
    return {
        "columns": {column["name"]: (str(column["type"].compile(dialect=dialect)).lower(), bool(column["nullable"])) for column in inspector.get_columns(table_name)},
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
            )
            for index in inspector.get_indexes(table_name)
        },
    }


def _compatibility_bootstrap_already_created_schema() -> bool:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())
    unknown = {name for name in existing if name.startswith("work_")} - WORK_GRAPH_TABLES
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
        if expected_digest is None or _shape_digest(actual) != expected_digest:
            raise RuntimeError(f"incompatible Work Graph V2 schema shape: {table_name}")
    return True


def upgrade() -> None:
    if _compatibility_bootstrap_already_created_schema():
        return
    bind = op.get_bind()
    MIGRATION_METADATA.create_all(
        bind=bind,
        tables=[MIGRATION_METADATA.tables[name] for name in sorted(WORK_GRAPH_TABLES)],
        checkfirst=False,
    )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    populated_tables = []
    for table_name in sorted(WORK_GRAPH_TABLES & set(inspector.get_table_names())):
        table = MIGRATION_METADATA.tables[table_name]
        if bind.execute(sa.select(sa.literal(1)).select_from(table).limit(1)).first() is not None:
            populated_tables.append(table_name)
    if populated_tables:
        raise RuntimeError(
            "refuses to downgrade non-empty Work Graph V2 schema; populated tables: "
            + ", ".join(populated_tables)
        )
    # SQLAlchemy's schema dropper reverses dependency order for this complete table set.
    MIGRATION_METADATA.drop_all(
        bind=bind,
        tables=[MIGRATION_METADATA.tables[name] for name in sorted(WORK_GRAPH_TABLES)],
        checkfirst=True,
    )
