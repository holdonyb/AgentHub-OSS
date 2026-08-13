from __future__ import annotations

import os
import subprocess
import threading
from datetime import datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy import CheckConstraint, ForeignKeyConstraint, inspect, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateIndex, CreateTable

from app import models
from app.core.database import Base, create_db_engine


ROOT = Path(__file__).resolve().parents[3]
API_ROOT = ROOT / "apps" / "api"
WORK_GRAPH_TABLES = {
    "work_projects",
    "work_task_heads",
    "work_task_revisions",
    "work_task_relations",
    "work_runs",
    "work_steps",
    "work_step_dependencies",
    "work_execution_links",
    "work_checkpoints",
    "work_handoffs",
    "work_handoff_receipts",
    "work_review_decisions",
    "work_artifact_evidence",
    "work_artifact_verifications",
    "work_mutation_receipts",
    "work_adoption_runs",
    "work_adoption_items",
    "work_shadow_comparisons",
}

EXPECTED_COLUMNS = {
    "work_projects": {
        "project_id", "space_id", "name", "description_markdown", "version", "graph_version",
        "created_by", "created_at", "updated_at", "archived_at",
    },
    "work_task_heads": {
        "task_head_id", "space_id", "project_id", "task_id", "version",
        "projection_revision", "lifecycle_state", "execution_state", "review_state",
        "attention_state", "current_run_id", "latest_review_decision_id",
        "current_task_revision_id", "compat_source_updated_at", "compat_projected_at",
        "created_at", "updated_at",
    },
    "work_task_revisions": {
        "task_revision_id", "space_id", "task_head_id", "project_id", "task_id",
        "revision_number", "predecessor_task_revision_id", "canonical_title",
        "canonical_brief_markdown", "acceptance_criteria_json", "criterion_schema_version",
        "criterion_digest", "envelope_sha256", "source_classification",
        "created_by_actor_class", "created_by_actor_id", "created_at",
    },
    "work_task_relations": {
        "relation_id", "space_id", "project_id", "source_task_head_id",
        "target_task_head_id", "kind", "created_by", "created_at",
    },
    "work_runs": {
        "run_id", "space_id", "project_id", "task_head_id", "task_id",
        "based_on_task_version", "task_revision_id", "task_revision_digest",
        "criterion_snapshot_digest", "revision", "predecessor_run_id", "version",
        "topology_revision", "state", "activated_at", "terminal_at", "terminal_reason",
        "created_at", "updated_at",
    },
    "work_steps": {
        "step_id", "space_id", "run_id", "key", "kind", "custom_subtype", "title",
        "objective_markdown", "version", "sequence_hint", "execution_state",
        "terminal_reason", "required_capabilities_json", "authority_policy_json",
        "created_at", "updated_at",
    },
    "work_step_dependencies": {
        "step_dependency_id", "space_id", "run_id", "prerequisite_step_id",
        "dependent_step_id", "created_at",
    },
    "work_execution_links": {
        "execution_link_id", "space_id", "run_id", "step_id", "attempt_number",
        "execution_id", "job_id", "session_id", "runtime_id", "runtime_generation",
        "predecessor_execution_link_id", "supersession_reason", "linked_at", "link_reason",
    },
    "work_checkpoints": {
        "checkpoint_id", "space_id", "task_head_id", "run_id", "step_id", "task_version",
        "run_version", "step_version", "predecessor_checkpoint_id", "execution_link_id",
        "execution_id", "runtime_id", "runtime_generation", "summary_markdown", "state_json",
        "payload_schema", "envelope_sha256", "created_at",
    },
    "work_handoffs": {
        "handoff_id", "space_id", "task_head_id", "run_id", "step_id", "task_version",
        "run_version", "step_version", "source_checkpoint_id", "execution_link_id",
        "runtime_id", "runtime_generation", "objective_markdown", "constraints_json",
        "acceptance_criteria_json", "unresolved_risks_json", "artifact_refs_json",
        "checkpoint_refs_json", "workspace_context_json", "requested_role",
        "authority_policy_json", "required_capabilities_json", "receiver_worker_selector",
        "receiver_provider_selector", "receiver_runtime_selector", "envelope_schema",
        "envelope_sha256", "created_at",
    },
    "work_handoff_receipts": {
        "handoff_receipt_id", "space_id", "handoff_id", "receiver_worker_id",
        "receiver_provider", "receiver_runtime_id", "receiver_runtime_generation",
        "mutation_id", "observed_envelope_sha256", "decision", "reason_classification",
        "created_at",
    },
    "work_review_decisions": {
        "review_decision_id", "space_id", "task_head_id", "run_id", "proposal_id",
        "predecessor_review_decision_id", "decision", "task_version", "run_revision",
        "task_revision_id", "task_revision_digest", "criterion_snapshot_digest",
        "artifact_evidence_ids_json", "artifact_set_digest", "note_markdown",
        "reviewer_actor_class", "reviewer_actor_id", "created_at",
    },
    "work_artifact_evidence": {
        "artifact_evidence_id", "space_id", "artifact_id", "task_head_id", "run_id",
        "step_id", "checkpoint_id", "execution_link_id", "execution_id", "runtime_id",
        "runtime_generation", "content_kind", "source_kind", "mime_type", "byte_size",
        "sha256", "captured_at", "hash_verified_at_creation", "criterion_snapshot_digest",
        "criterion_keys_json", "created_at",
    },
    "work_artifact_verifications": {
        "artifact_verification_id", "space_id", "artifact_evidence_id", "artifact_sha256",
        "criterion_snapshot_digest", "criterion_key", "predecessor_artifact_verification_id",
        "sequence", "decision", "verifier_actor_class", "verifier_actor_id",
        "reason_classification", "created_at",
    },
    "work_mutation_receipts": {
        "receipt_id", "space_id", "mutation_id", "actor_class", "actor_id", "operation",
        "request_sha256", "response_json", "response_bytes", "http_status", "target_type",
        "target_id", "target_version", "created_at", "updated_at",
    },
    "work_adoption_runs": {
        "adoption_run_id", "space_id", "project_id", "selection_schema_version",
        "selection_json", "selection_sha256", "classifier_name", "classifier_version",
        "classifier_sha256", "state", "cursor_after_task_id", "selected_count",
        "processed_count", "adopted_count", "no_op_count", "reconciled_count",
        "quarantined_count", "version", "started_at", "updated_at", "completed_at",
    },
    "work_adoption_items": {
        "adoption_item_id", "space_id", "adoption_run_id", "source_task_id",
        "source_updated_at", "source_sha256", "adoption_revision",
        "predecessor_adoption_item_id", "task_head_id", "outcome", "classification_code",
        "created_at",
    },
    "work_shadow_comparisons": {
        "shadow_comparison_id", "space_id", "source_mutation_id", "source_audit_id",
        "task_id", "classifier_name", "classifier_version", "source_status",
        "canonical_status", "source_sha256", "canonical_sha256", "classification",
        "created_at",
    },
}


def _alembic_config(database_url: str, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", database_url)
    return Config(str(API_ROOT / "alembic.ini"))


def _sqlite_url(path: Path) -> str:
    return f"sqlite+pysqlite:///{path.as_posix()}"


def test_sqlite_version_apply_commit_is_limited_to_0011_downgrade_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _sqlite_url(tmp_path / "version-apply-boundary.db")
    config = _alembic_config(database_url, monkeypatch)
    observed: list[tuple[str, tuple[str, ...], bool, bool]] = []
    config.attributes["work_graph_version_apply_probe"] = observed.append

    command.upgrade(config, "head")
    command.downgrade(config, "0008_file_transfers")
    command.upgrade(config, "head")

    assert (
        "0011_work_graph_v2_compat", ("0010_work_graph_v2",), False, True
    ) in observed
    assert (
        "0011_work_graph_v2_compat", ("0010_work_graph_v2",), True, False
    ) in observed
    assert any(up_revision == "0009_runtime_fabric_v1" for up_revision, _, _, _ in observed)
    assert not [
        event for event in observed
        if event[0] == "0009_runtime_fabric_v1" and event[3]
    ]


def test_non_0011_migration_failure_does_not_trigger_sqlite_version_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _sqlite_url(tmp_path / "non-0011-failure-boundary.db")
    config = _alembic_config(database_url, monkeypatch)
    observed: list[tuple[str, tuple[str, ...], bool, bool]] = []
    config.attributes["work_graph_version_apply_probe"] = observed.append
    command.upgrade(config, "head")
    command.downgrade(config, "0008_file_transfers")
    observed.clear()
    failed = False

    def fail_runtime_conversations(_connection, _cursor, statement, _parameters, _context, _executemany):
        nonlocal failed
        if not failed and "create table runtime_conversations" in statement.lower():
            failed = True
            raise RuntimeError("injected runtime fabric create failure")

    sa.event.listen(sa.engine.Engine, "before_cursor_execute", fail_runtime_conversations)
    try:
        with pytest.raises(RuntimeError, match="injected runtime fabric create failure"):
            command.upgrade(config, "0009_runtime_fabric_v1")
    finally:
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", fail_runtime_conversations)

    engine = create_db_engine(database_url)
    try:
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0008_file_transfers"
        assert "runtime_conversations" not in set(inspect(engine).get_table_names())
    finally:
        engine.dispose()
    assert not observed


HISTORICAL_0010_REVISIONS = {
    "dc94": "dc94af9",
    "5762": "5762fe7",
    "c5_fd44": "c5dd44b",
    "b655": "b655f0d",
    "d57": "d57a710",
}


def _create_historical_0010_fixture(engine: sa.Engine, historical_revision: str) -> None:
    """Create an exact, empty historical 0010 shape without importing live ORM metadata."""
    source = subprocess.check_output(
        [
            "git", "show",
            f"{HISTORICAL_0010_REVISIONS[historical_revision]}:apps/api/alembic/versions/0010_work_graph_v2.py",
        ],
        cwd=ROOT,
        text=True,
    )
    namespace: dict[str, object] = {"__name__": f"historical_0010_{historical_revision}"}
    exec(compile(source, f"historical_0010_{historical_revision}.py", "exec"), namespace)
    metadata = namespace["MIGRATION_METADATA"]
    assert isinstance(metadata, sa.MetaData)
    metadata.create_all(bind=engine, tables=[metadata.tables[name] for name in sorted(WORK_GRAPH_TABLES)])


def _fk_shapes(table_name: str) -> set[tuple[tuple[str, ...], str, tuple[str, ...]]]:
    table = Base.metadata.tables[table_name]
    return {
        (
            tuple(constraint.column_keys),
            constraint.referred_table.name,
            tuple(element.target_fullname.rsplit(".", 1)[1] for element in constraint.elements),
        )
        for constraint in table.constraints
        if isinstance(constraint, ForeignKeyConstraint)
    }


def _index_names(table_name: str) -> set[str]:
    return {index.name for index in Base.metadata.tables[table_name].indexes}


def _index_columns(table_name: str, index_name: str) -> tuple[str, ...]:
    index = next(index for index in Base.metadata.tables[table_name].indexes if index.name == index_name)
    return tuple(column.name for column in index.columns)


def _check_sql(table_name: str) -> str:
    table = Base.metadata.tables[table_name]
    return "\n".join(
        str(constraint.sqltext)
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    )


def test_work_graph_models_are_exact_additive_tenant_tables() -> None:
    assert {name for name in Base.metadata.tables if name.startswith("work_")} == WORK_GRAPH_TABLES
    for table_name in WORK_GRAPH_TABLES:
        table = Base.metadata.tables[table_name]
        assert set(table.c.keys()) == EXPECTED_COLUMNS[table_name]
        assert table.c.space_id.nullable is False
        assert "spaces.space_id" in {
            foreign_key.target_fullname for foreign_key in table.c.space_id.foreign_keys
        }
        public_id = next(column.name for column in table.primary_key.columns)
        assert any(
            index.unique and tuple(column.name for column in index.columns) == (
                "space_id", public_id
            )
            for index in table.indexes
        )


def test_new_graph_references_use_tenant_composite_foreign_keys() -> None:
    expected = {
        "work_task_heads": {
            (("space_id", "project_id"), "work_projects", ("space_id", "project_id")),
            (("space_id", "current_task_revision_id"), "work_task_revisions", ("space_id", "task_revision_id")),
            (("space_id", "current_run_id"), "work_runs", ("space_id", "run_id")),
            (("space_id", "latest_review_decision_id"), "work_review_decisions", ("space_id", "review_decision_id")),
        },
        "work_runs": {
            (("space_id", "project_id"), "work_projects", ("space_id", "project_id")),
            (("space_id", "task_head_id"), "work_task_heads", ("space_id", "task_head_id")),
            (("space_id", "task_revision_id"), "work_task_revisions", ("space_id", "task_revision_id")),
            (("space_id", "predecessor_run_id"), "work_runs", ("space_id", "run_id")),
        },
        "work_steps": {
            (("space_id", "run_id"), "work_runs", ("space_id", "run_id")),
        },
        "work_step_dependencies": {
            (("space_id", "run_id"), "work_runs", ("space_id", "run_id")),
            (("space_id", "run_id", "prerequisite_step_id"), "work_steps", ("space_id", "run_id", "step_id")),
            (("space_id", "run_id", "dependent_step_id"), "work_steps", ("space_id", "run_id", "step_id")),
        },
        "work_artifact_verifications": {
            (("space_id", "artifact_evidence_id"), "work_artifact_evidence", ("space_id", "artifact_evidence_id")),
            (("space_id", "predecessor_artifact_verification_id"), "work_artifact_verifications", ("space_id", "artifact_verification_id")),
        },
        "work_execution_links": {
            (("space_id", "run_id", "step_id"), "work_steps", ("space_id", "run_id", "step_id")),
        },
        "work_checkpoints": {
            (("space_id", "run_id", "step_id"), "work_steps", ("space_id", "run_id", "step_id")),
        },
        "work_handoffs": {
            (("space_id", "run_id", "step_id"), "work_steps", ("space_id", "run_id", "step_id")),
        },
        "work_artifact_evidence": {
            (("space_id", "run_id", "step_id"), "work_steps", ("space_id", "run_id", "step_id")),
        },
    }
    for table_name, required in expected.items():
        assert required.issubset(_fk_shapes(table_name))

    for table_name in WORK_GRAPH_TABLES:
        for constrained, referred_table, _referred in _fk_shapes(table_name):
            if referred_table in WORK_GRAPH_TABLES:
                assert constrained[0] == "space_id"
                assert len(constrained) >= 2

    assert Base.metadata.tables["work_task_heads"].c.current_task_revision_id.nullable is False
    assert Base.metadata.tables["work_handoffs"].c.source_checkpoint_id.nullable is False


def test_stable_uniques_partial_indexes_and_checks_are_declared() -> None:
    assert "uq_work_task_heads_space_task" in _index_names("work_task_heads")
    assert "uq_work_task_relations_logical" in _index_names("work_task_relations")
    assert "uq_work_task_relations_parent" in _index_names("work_task_relations")
    assert "uq_work_runs_active_task" in _index_names("work_runs")
    assert "uq_work_steps_run_key" in _index_names("work_steps")
    assert "uq_work_steps_run_step" in _index_names("work_steps")
    assert "uq_work_step_dependencies_edge" in _index_names("work_step_dependencies")
    assert "uq_work_execution_links_step_attempt" in _index_names("work_execution_links")
    assert "uq_work_execution_links_execution_attempt" in _index_names("work_execution_links")
    assert _index_columns(
        "work_execution_links", "uq_work_execution_links_execution_attempt"
    ) == ("space_id", "execution_id")
    assert _index_columns(
        "work_execution_links", "uq_work_execution_links_job"
    ) == ("space_id", "job_id")
    assert "uq_work_artifact_evidence_artifact" in _index_names("work_artifact_evidence")
    assert "uq_work_mutation_receipts_space_mutation" in _index_names("work_mutation_receipts")

    assert "graph_version >= 1" in _check_sql("work_projects")
    assert "version >= 1" in _check_sql("work_projects")
    assert "version >= 1" in _check_sql("work_task_heads")
    assert "projection_revision >= 1" in _check_sql("work_task_heads")
    assert "kind IN ('parent', 'blocks', 'related')" in _check_sql("work_task_relations")
    assert "source_task_head_id <> target_task_head_id" in _check_sql("work_task_relations")
    assert "state IN ('draft', 'active', 'succeeded', 'failed', 'cancelled', 'superseded')" in _check_sql("work_runs")
    assert "kind IN ('plan', 'research', 'implement', 'test', 'review', 'release', 'custom')" in _check_sql("work_steps")
    assert "prerequisite_step_id <> dependent_step_id" in _check_sql("work_step_dependencies")
    assert "execution_id IS NOT NULL OR job_id IS NOT NULL" in _check_sql("work_execution_links")
    assert "runtime_id IS NULL AND runtime_generation IS NULL" in _check_sql("work_execution_links")
    assert "length(envelope_sha256) = 64" in _check_sql("work_task_revisions")
    assert "length(envelope_sha256) = 64" in _check_sql("work_checkpoints")
    assert "length(envelope_sha256) = 64" in _check_sql("work_handoffs")
    assert "length(sha256) = 64" in _check_sql("work_artifact_evidence")
    assert "response_bytes <= 65536" in _check_sql("work_mutation_receipts")
    assert "outcome IN ('adopted', 'no_op', 'reconciled', 'quarantined')" in _check_sql("work_adoption_items")
    assert "classification IN ('match', 'expected_divergence', 'unknown', 'contradiction')" in _check_sql("work_shadow_comparisons")


@pytest.mark.parametrize("path", ["fresh", "upgrade", "bootstrap"])
def test_project_content_version_is_independent_and_defaults_to_one_across_migration_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    database_url = _sqlite_url(tmp_path / f"project-content-version-{path}.db")
    config = _alembic_config(database_url, monkeypatch)
    if path == "fresh":
        command.upgrade(config, "head")
    elif path == "upgrade":
        command.upgrade(config, "0009_runtime_fabric_v1")
        command.upgrade(config, "0010_work_graph_v2")
    else:
        engine = create_db_engine(database_url)
        Base.metadata.create_all(engine)
        engine.dispose()
        command.stamp(config, "0009_runtime_fabric_v1")
        command.upgrade(config, "0010_work_graph_v2")

    project = Base.metadata.tables["work_projects"]
    assert project.c.version.nullable is False
    assert project.c.version.default.arg == 1
    assert "ck_work_projects_version" in {
        constraint.name for constraint in project.constraints if isinstance(constraint, CheckConstraint)
    }

    engine = create_db_engine(database_url)
    try:
        with engine.begin() as connection:
            connection.execute(
                Base.metadata.tables["spaces"].insert().values(
                    space_id="space-content-version", name="Content version", slug=f"content-version-{path}"
                )
            )
            connection.execute(
                project.insert().values(
                    project_id="project-content-version", space_id="space-content-version",
                    name="Content version", description_markdown="", graph_version=1,
                    created_by="operator", created_at=datetime(2026, 8, 13), updated_at=datetime(2026, 8, 13),
                )
            )
        with engine.connect() as connection:
            assert connection.execute(
                sa.select(project.c.version).where(project.c.project_id == "project-content-version")
            ).scalar_one() == 1
    finally:
        engine.dispose()


@pytest.mark.parametrize("historical_revision", sorted(HISTORICAL_0010_REVISIONS))
def test_immutable_0011_rebuilds_each_empty_historical_0010_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, historical_revision: str
) -> None:
    database_url = _sqlite_url(tmp_path / f"historical-{historical_revision}.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    command.downgrade(config, "0010_work_graph_v2")
    bootstrap = create_db_engine(database_url)
    try:
        Base.metadata.drop_all(bootstrap, tables=[Base.metadata.tables[name] for name in WORK_GRAPH_TABLES])
    finally:
        bootstrap.dispose()
    command.stamp(config, "0009_runtime_fabric_v1")
    engine = create_db_engine(database_url)
    try:
        _create_historical_0010_fixture(engine, historical_revision)
    finally:
        engine.dispose()
    command.stamp(config, "0010_work_graph_v2")

    command.upgrade(config, "head")

    engine = create_db_engine(database_url)
    try:
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0011_work_graph_v2_compat"
            assert connection.execute(text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'work_projects'")) .scalar_one().upper().find("DEFAULT 1") >= 0
    finally:
        engine.dispose()


def test_0011_fresh_path_has_database_project_version_default_for_raw_sql(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _sqlite_url(tmp_path / "raw-sql-default.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    try:
        now = datetime(2026, 8, 13)
        with engine.begin() as connection:
            connection.execute(
                Base.metadata.tables["spaces"].insert().values(
                    space_id="space-default", name="Default", slug="default", mode="private"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO work_projects "
                    "(project_id, space_id, name, description_markdown, graph_version, created_by, created_at, updated_at) "
                    "VALUES ('project-default', 'space-default', 'Default', '', 1, 'operator', :now, :now)"
                ),
                {"now": now},
            )
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version FROM work_projects WHERE project_id = 'project-default'")) .scalar_one() == 1
    finally:
        engine.dispose()


def test_0011_empty_downgrade_restores_pre_0011_shape_and_reupgrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _sqlite_url(tmp_path / "0011-empty-downgrade.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    command.downgrade(config, "0010_work_graph_v2")
    engine = create_db_engine(database_url)
    try:
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0010_work_graph_v2"
            ddl = connection.execute(text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'work_projects'")) .scalar_one()
            assert "DEFAULT 1" not in ddl.upper()
    finally:
        engine.dispose()
    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    try:
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0011_work_graph_v2_compat"
    finally:
        engine.dispose()


def test_0011_populated_downgrade_refuses_without_schema_or_version_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _sqlite_url(tmp_path / "0011-populated-refusal.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    try:
        with engine.begin() as connection:
            connection.execute(Base.metadata.tables["spaces"].insert().values(space_id="space-refusal", name="Refusal", slug="refusal", mode="private"))
            connection.execute(
                Base.metadata.tables["work_projects"].insert().values(
                    project_id="project-refusal", space_id="space-refusal", name="Refusal",
                    description_markdown="", graph_version=1, created_by="operator",
                    created_at=datetime(2026, 8, 13), updated_at=datetime(2026, 8, 13),
                )
            )
        with pytest.raises(RuntimeError, match="refuses to downgrade non-empty Work Graph V2 schema"):
            command.downgrade(config, "0010_work_graph_v2")
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0011_work_graph_v2_compat"
            assert connection.execute(text("SELECT count(*) FROM work_projects")).scalar_one() == 1
    finally:
        engine.dispose()


@pytest.mark.parametrize("mutation", ["partial", "unknown", "collation_index"])
def test_0011_rejects_drift_without_dropping_historical_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    database_url = _sqlite_url(tmp_path / f"0011-drift-{mutation}.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    command.downgrade(config, "0010_work_graph_v2")
    engine = create_db_engine(database_url)
    try:
        if mutation == "partial":
            Base.metadata.tables["work_steps"].drop(engine)
        elif mutation == "unknown":
            with engine.begin() as connection:
                connection.execute(text("CREATE TABLE work_manual_shape (id INTEGER PRIMARY KEY)"))
        else:
            with engine.begin() as connection:
                connection.execute(text("DROP INDEX uq_work_task_heads_space_task"))
                connection.execute(text("CREATE UNIQUE INDEX uq_work_task_heads_space_task ON work_task_heads (space_id, task_id COLLATE NOCASE)"))
    finally:
        engine.dispose()
    with pytest.raises(RuntimeError, match="(?:partial|unknown|incompatible) Work Graph V2 schema"):
        command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    try:
        tables = set(inspect(engine).get_table_names())
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0010_work_graph_v2"
        if mutation == "partial":
            assert "work_steps" not in tables
        elif mutation == "unknown":
            assert "work_manual_shape" in tables
        else:
            assert "work_task_heads" in tables
    finally:
        engine.dispose()


def test_shadow_comparison_is_payload_free() -> None:
    forbidden_fragments = ("payload", "body", "content", "brief", "artifact", "path", "workspace")
    columns = Base.metadata.tables["work_shadow_comparisons"].c.keys()
    assert not [name for name in columns if any(fragment in name for fragment in forbidden_fragments)]


def _seed_run(session: Session, *, state: str = "active", run_id: str = "run-a") -> None:
    now = datetime(2026, 8, 13, 0, 0, 0)
    session.add(models.Space(space_id="space-a", name="A", slug="a"))
    session.add(models.Space(space_id="space-b", name="B", slug="b"))
    session.flush()
    session.execute(
        Base.metadata.tables["work_projects"].insert().values(
            project_id="project-a", space_id="space-a", name="Project", description_markdown="",
            graph_version=1, created_by="operator", created_at=now, updated_at=now,
        )
    )
    session.execute(
        Base.metadata.tables["work_task_heads"].insert().values(
            task_head_id="head-a", space_id="space-a", project_id="project-a", task_id="task-a",
            version=1, projection_revision=1, lifecycle_state="active", execution_state="not_started",
            review_state="not_requested", attention_state="none", current_task_revision_id="revision-a",
            created_at=now, updated_at=now,
        )
    )
    session.execute(
        Base.metadata.tables["work_task_revisions"].insert().values(
            task_revision_id="revision-a", space_id="space-a", task_head_id="head-a",
            project_id="project-a", task_id="task-a", revision_number=1,
            canonical_title="Task", canonical_brief_markdown="Brief", acceptance_criteria_json="[]",
            criterion_schema_version=1, criterion_digest="a" * 64, envelope_sha256="b" * 64,
            source_classification="created", created_by_actor_class="operator",
            created_by_actor_id="user-a", created_at=now,
        )
    )
    session.execute(
        Base.metadata.tables["work_task_heads"].update().where(
            Base.metadata.tables["work_task_heads"].c.task_head_id == "head-a"
        ).values(current_task_revision_id="revision-a")
    )
    session.execute(
        Base.metadata.tables["work_runs"].insert().values(
            run_id=run_id, space_id="space-a", project_id="project-a", task_head_id="head-a",
            task_id="task-a", based_on_task_version=1, task_revision_id="revision-a",
            task_revision_digest="b" * 64, criterion_snapshot_digest="a" * 64, revision=1,
            version=1, topology_revision=0, state=state, activated_at=now if state == "active" else None,
            created_at=now, updated_at=now,
        )
    )
    session.commit()


def test_sqlite_rejects_cross_tenant_new_table_links_and_duplicate_active_run(tmp_path: Path) -> None:
    engine = create_db_engine(_sqlite_url(tmp_path / "constraints.db"))
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            _seed_run(session)
            now = datetime(2026, 8, 13, 0, 0, 0)
            with pytest.raises(IntegrityError):
                session.execute(
                    Base.metadata.tables["work_steps"].insert().values(
                        step_id="step-cross", space_id="space-b", run_id="run-a", key="implement",
                        kind="implement", title="Implement", objective_markdown="", version=1,
                        sequence_hint=0, execution_state="not_started", required_capabilities_json="[]",
                        authority_policy_json="{}", created_at=now, updated_at=now,
                    )
                )
                session.commit()
            session.rollback()

            with pytest.raises(IntegrityError):
                session.execute(
                    Base.metadata.tables["work_runs"].insert().values(
                        run_id="run-b", space_id="space-a", project_id="project-a", task_head_id="head-a",
                        task_id="task-a", based_on_task_version=1, task_revision_id="revision-a",
                        task_revision_digest="b" * 64, criterion_snapshot_digest="a" * 64,
                        revision=2, version=1, topology_revision=0, state="active",
                        activated_at=now, created_at=now, updated_at=now,
                    )
                )
                session.commit()
    finally:
        engine.dispose()


def _insert_step(session: Session, *, step_id: str, run_id: str, key: str) -> None:
    now = datetime(2026, 8, 13, 0, 0, 0)
    session.execute(
        Base.metadata.tables["work_steps"].insert().values(
            step_id=step_id, space_id="space-a", run_id=run_id, key=key,
            kind="implement", title="Implement", objective_markdown="", version=1,
            sequence_hint=0, execution_state="not_started", required_capabilities_json="[]",
            authority_policy_json="{}", created_at=now, updated_at=now,
        )
    )


def test_sqlite_rejects_dependency_steps_from_a_different_run(tmp_path: Path) -> None:
    engine = create_db_engine(_sqlite_url(tmp_path / "dependency-run-scope.db"))
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            _seed_run(session)
            now = datetime(2026, 8, 13, 0, 0, 0)
            session.execute(
                Base.metadata.tables["work_runs"].insert().values(
                    run_id="run-b", space_id="space-a", project_id="project-a", task_head_id="head-a",
                    task_id="task-a", based_on_task_version=1, task_revision_id="revision-a",
                    task_revision_digest="b" * 64, criterion_snapshot_digest="a" * 64, revision=2,
                    predecessor_run_id="run-a", version=1, topology_revision=0, state="draft",
                    created_at=now, updated_at=now,
                )
            )
            _insert_step(session, step_id="step-b-prerequisite", run_id="run-b", key="prerequisite")
            _insert_step(session, step_id="step-b-dependent", run_id="run-b", key="dependent")
            session.commit()

            with pytest.raises(IntegrityError):
                session.execute(
                    Base.metadata.tables["work_step_dependencies"].insert().values(
                        step_dependency_id="dependency-cross-run", space_id="space-a", run_id="run-a",
                        prerequisite_step_id="step-b-prerequisite", dependent_step_id="step-b-dependent",
                        created_at=now,
                    )
                )
                session.commit()
            session.rollback()

            session.execute(
                Base.metadata.tables["work_step_dependencies"].insert().values(
                    step_dependency_id="dependency-same-run", space_id="space-a", run_id="run-b",
                    prerequisite_step_id="step-b-prerequisite", dependent_step_id="step-b-dependent",
                    created_at=now,
                )
            )
            session.commit()
    finally:
        engine.dispose()


def _insert_execution_link(
    session: Session, *, execution_link_id: str, run_id: str, step_id: str,
    attempt_number: int, execution_id: str | None = None, job_id: str | None = None,
) -> None:
    now = datetime(2026, 8, 13, 0, 0, 0)
    session.execute(
        Base.metadata.tables["work_execution_links"].insert().values(
            execution_link_id=execution_link_id, space_id="space-a", run_id=run_id,
            step_id=step_id, attempt_number=attempt_number, execution_id=execution_id,
            job_id=job_id, linked_at=now, link_reason="test",
        )
    )


def test_sqlite_rejects_cross_run_step_provenance_and_duplicate_job_link(tmp_path: Path) -> None:
    engine = create_db_engine(_sqlite_url(tmp_path / "run-step-provenance.db"))
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            _seed_run(session)
            now = datetime(2026, 8, 13, 0, 0, 0)
            session.execute(
                Base.metadata.tables["work_runs"].insert().values(
                    run_id="run-b", space_id="space-a", project_id="project-a", task_head_id="head-a",
                    task_id="task-a", based_on_task_version=1, task_revision_id="revision-a",
                    task_revision_digest="b" * 64, criterion_snapshot_digest="a" * 64, revision=2,
                    predecessor_run_id="run-a", version=1, topology_revision=0, state="draft",
                    created_at=now, updated_at=now,
                )
            )
            _insert_step(session, step_id="step-a", run_id="run-a", key="implement-a")
            _insert_step(session, step_id="step-b", run_id="run-b", key="implement-b")
            _insert_execution_link(
                session, execution_link_id="link-a", run_id="run-a", step_id="step-a",
                attempt_number=1, execution_id="execution-a",
            )
            _insert_execution_link(
                session, execution_link_id="link-b", run_id="run-b", step_id="step-b",
                attempt_number=1, execution_id="execution-b",
            )
            session.execute(
                Base.metadata.tables["work_checkpoints"].insert().values(
                    checkpoint_id="checkpoint-a", space_id="space-a", task_head_id="head-a", run_id="run-a",
                    step_id="step-a", task_version=1, run_version=1, step_version=1,
                    execution_link_id="link-a", summary_markdown="", state_json="{}", payload_schema="v1",
                    envelope_sha256="c" * 64, created_at=now,
                )
            )
            session.commit()

            for table_name, values in (
                ("work_execution_links", {
                    "execution_link_id": "link-cross", "attempt_number": 2, "execution_id": "execution-cross",
                    "linked_at": now, "link_reason": "test",
                }),
                ("work_checkpoints", {
                    "checkpoint_id": "checkpoint-cross", "task_head_id": "head-a", "task_version": 1,
                    "run_version": 1, "step_version": 1, "execution_link_id": "link-a",
                    "summary_markdown": "", "state_json": "{}", "payload_schema": "v1",
                    "envelope_sha256": "d" * 64, "created_at": now,
                }),
                ("work_handoffs", {
                    "handoff_id": "handoff-cross", "task_head_id": "head-a", "task_version": 1,
                    "run_version": 1, "step_version": 1, "source_checkpoint_id": "checkpoint-a",
                    "execution_link_id": "link-a", "objective_markdown": "", "constraints_json": "{}",
                    "acceptance_criteria_json": "[]", "unresolved_risks_json": "[]", "artifact_refs_json": "[]",
                    "checkpoint_refs_json": "[]", "workspace_context_json": "{}", "requested_role": "worker",
                    "authority_policy_json": "{}", "required_capabilities_json": "[]", "envelope_schema": "v1",
                    "envelope_sha256": "e" * 64, "created_at": now,
                }),
                ("work_artifact_evidence", {
                    "artifact_evidence_id": "evidence-cross", "artifact_id": "artifact-cross", "task_head_id": "head-a",
                    "execution_link_id": "link-a", "content_kind": "report", "source_kind": "worker",
                    "mime_type": "text/plain", "byte_size": 0, "sha256": "f" * 64, "captured_at": now,
                    "hash_verified_at_creation": True, "criterion_snapshot_digest": "a" * 64,
                    "criterion_keys_json": "[]", "created_at": now,
                }),
            ):
                with pytest.raises(IntegrityError):
                    session.execute(
                        Base.metadata.tables[table_name].insert().values(
                            space_id="space-a", run_id="run-a", step_id="step-b", **values
                        )
                    )
                    session.commit()
                session.rollback()

            _insert_execution_link(
                session, execution_link_id="link-job-a", run_id="run-a", step_id="step-a",
                attempt_number=2, job_id="job-shared",
            )
            session.commit()
            with pytest.raises(IntegrityError):
                _insert_execution_link(
                    session, execution_link_id="link-job-b", run_id="run-b", step_id="step-b",
                    attempt_number=2, job_id="job-shared",
                )
                session.commit()
            session.rollback()

            _insert_execution_link(
                session, execution_link_id="link-b-second", run_id="run-b", step_id="step-b",
                attempt_number=2, execution_id="execution-b-second",
            )
            session.commit()
    finally:
        engine.dispose()


def test_sqlite_binds_evidence_references_to_the_same_run_and_step(tmp_path: Path) -> None:
    engine = create_db_engine(_sqlite_url(tmp_path / "evidence-reference-provenance.db"))
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            _seed_run(session)
            now = datetime(2026, 8, 13)
            session.execute(Base.metadata.tables["work_runs"].insert().values(
                run_id="run-b", space_id="space-a", project_id="project-a", task_head_id="head-a",
                task_id="task-a", based_on_task_version=1, task_revision_id="revision-a",
                task_revision_digest="b" * 64, criterion_snapshot_digest="a" * 64, revision=2,
                predecessor_run_id="run-a", version=1, topology_revision=0, state="draft",
                created_at=now, updated_at=now,
            ))
            _insert_step(session, step_id="step-a", run_id="run-a", key="a")
            _insert_step(session, step_id="step-b", run_id="run-b", key="b")
            _insert_execution_link(session, execution_link_id="link-a", run_id="run-a", step_id="step-a", attempt_number=1, execution_id="execution-a")
            _insert_execution_link(session, execution_link_id="link-b", run_id="run-b", step_id="step-b", attempt_number=1, execution_id="execution-b")
            for checkpoint_id, run_id, step_id, link_id in (
                ("checkpoint-a", "run-a", "step-a", "link-a"),
                ("checkpoint-b", "run-b", "step-b", "link-b"),
            ):
                session.execute(Base.metadata.tables["work_checkpoints"].insert().values(
                    checkpoint_id=checkpoint_id, space_id="space-a", task_head_id="head-a", run_id=run_id,
                    step_id=step_id, task_version=1, run_version=1, step_version=1, execution_link_id=link_id,
                    summary_markdown="", state_json="{}", payload_schema="v1", envelope_sha256="c" * 64,
                    created_at=now,
                ))
            session.commit()

            with pytest.raises(IntegrityError):
                session.execute(Base.metadata.tables["work_checkpoints"].insert().values(
                    checkpoint_id="checkpoint-cross-link", space_id="space-a", task_head_id="head-a", run_id="run-a",
                    step_id="step-a", task_version=1, run_version=1, step_version=1, execution_link_id="link-b",
                    summary_markdown="", state_json="{}", payload_schema="v1", envelope_sha256="d" * 64,
                    created_at=now,
                ))
                session.commit()
            session.rollback()

            handoff_values = {
                "handoff_id": "handoff", "space_id": "space-a", "task_head_id": "head-a", "run_id": "run-a", "step_id": "step-a",
                "task_version": 1, "run_version": 1, "step_version": 1, "objective_markdown": "", "constraints_json": "{}",
                "acceptance_criteria_json": "[]", "unresolved_risks_json": "[]", "artifact_refs_json": "[]", "checkpoint_refs_json": "[]",
                "workspace_context_json": "{}", "requested_role": "worker", "authority_policy_json": "{}", "required_capabilities_json": "[]",
                "envelope_schema": "v1", "envelope_sha256": "e" * 64, "created_at": now,
            }
            session.execute(Base.metadata.tables["work_handoffs"].insert().values(
                **handoff_values, source_checkpoint_id="checkpoint-a", execution_link_id="link-a"
            ))
            evidence_values = {
                "artifact_evidence_id": "evidence", "artifact_id": "artifact", "space_id": "space-a", "task_head_id": "head-a",
                "run_id": "run-a", "step_id": "step-a", "content_kind": "report", "source_kind": "worker", "mime_type": "text/plain",
                "byte_size": 0, "sha256": "f" * 64, "captured_at": now, "hash_verified_at_creation": True,
                "criterion_snapshot_digest": "a" * 64, "criterion_keys_json": "[]", "created_at": now,
            }
            session.execute(Base.metadata.tables["work_artifact_evidence"].insert().values(
                **evidence_values, checkpoint_id="checkpoint-a", execution_link_id="link-a"
            ))
            session.commit()
            for table_name, values in (
                ("work_handoffs", {**handoff_values, "handoff_id": "handoff-cross", "source_checkpoint_id": "checkpoint-b", "execution_link_id": "link-b"}),
                ("work_artifact_evidence", {**evidence_values, "artifact_evidence_id": "evidence-cross", "artifact_id": "artifact-cross", "checkpoint_id": "checkpoint-b", "execution_link_id": "link-b"}),
            ):
                with pytest.raises(IntegrityError):
                    session.execute(Base.metadata.tables[table_name].insert().values(**values))
                    session.commit()
                session.rollback()
    finally:
        engine.dispose()


def test_sqlite_enforces_shadow_identity_xor_and_nullable_idempotency(tmp_path: Path) -> None:
    engine = create_db_engine(_sqlite_url(tmp_path / "shadow-idempotency.db"))
    table = Base.metadata.tables["work_shadow_comparisons"]
    now = datetime(2026, 8, 13)

    def values(identifier: str, **source: str | None) -> dict[str, object]:
        return {
            "shadow_comparison_id": identifier, "space_id": "space-a", "task_id": "task-a",
            "classifier_name": "shadow", "classifier_version": 1, "source_status": "queued",
            "canonical_status": "queued", "source_sha256": "a" * 64, "canonical_sha256": "b" * 64,
            "classification": "match", "created_at": now, **source,
        }

    try:
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            session.add(models.Space(space_id="space-a", name="A", slug="a"))
            session.commit()
            session.execute(table.insert().values(**values("mutation-ok", source_mutation_id="mutation-a", source_audit_id=None)))
            session.execute(table.insert().values(**values("audit-ok", source_mutation_id=None, source_audit_id="audit-a")))
            session.commit()
            for invalid in (
                values("mutation-duplicate", source_mutation_id="mutation-a", source_audit_id=None),
                values("audit-duplicate", source_mutation_id=None, source_audit_id="audit-a"),
                values("neither", source_mutation_id=None, source_audit_id=None),
                values("both", source_mutation_id="mutation-b", source_audit_id="audit-b"),
            ):
                with pytest.raises(IntegrityError):
                    session.execute(table.insert().values(**invalid))
                    session.commit()
                session.rollback()
    finally:
        engine.dispose()


def test_postgresql_ddl_compiles_all_tables_and_partial_indexes() -> None:
    dialect = postgresql.dialect()
    for table_name in WORK_GRAPH_TABLES:
        assert "CREATE TABLE" in str(CreateTable(Base.metadata.tables[table_name]).compile(dialect=dialect))
    indexes = {
        index.name: str(CreateIndex(index).compile(dialect=dialect))
        for table_name in WORK_GRAPH_TABLES
        for index in Base.metadata.tables[table_name].indexes
    }
    assert "WHERE state = 'active'" in indexes["uq_work_runs_active_task"]
    assert "WHERE kind = 'parent'" in indexes["uq_work_task_relations_parent"]
    assert "WHERE execution_id IS NOT NULL" in indexes["uq_work_execution_links_execution_attempt"]
    assert "WHERE job_id IS NOT NULL" in indexes["uq_work_execution_links_job"]


def test_sqlite_ddl_uses_only_322_compatible_constructs(tmp_path: Path) -> None:
    engine = create_db_engine(_sqlite_url(tmp_path / "sqlite-322.db"))
    emitted: list[str] = []
    sa.event.listen(engine, "before_cursor_execute", lambda _c, _u, statement, _p, _x, _m: emitted.append(statement))
    try:
        Base.metadata.create_all(engine)
    finally:
        engine.dispose()
    ddl = "\n".join(statement for statement in emitted if "work_" in statement.lower()).upper()
    assert "CREATE TABLE" in ddl
    for unsupported in (" RETURNING ", " GENERATED ", " NULLS NOT DISTINCT ", " STRICT "):
        assert unsupported not in ddl


def test_migration_fresh_head_repeat_upgrade_and_downgrade_preserve_old_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _sqlite_url(tmp_path / "fresh.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    try:
        inspector = inspect(engine)
        assert WORK_GRAPH_TABLES.issubset(inspector.get_table_names())
        for table_name in WORK_GRAPH_TABLES:
            model_table = Base.metadata.tables[table_name]
            assert {column["name"] for column in inspector.get_columns(table_name)} == set(
                model_table.c.keys()
            )
            assert tuple(inspector.get_pk_constraint(table_name)["constrained_columns"]) == tuple(
                column.name for column in model_table.primary_key.columns
            )
            assert {
                (tuple(fk["constrained_columns"]), fk["referred_table"], tuple(fk["referred_columns"]))
                for fk in inspector.get_foreign_keys(table_name)
            } == _fk_shapes(table_name)
            assert {check["name"] for check in inspector.get_check_constraints(table_name)} == {
                constraint.name
                for constraint in model_table.constraints
                if isinstance(constraint, CheckConstraint)
            }
            assert {index["name"] for index in inspector.get_indexes(table_name)} == _index_names(
                table_name
            )
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0011_work_graph_v2_compat"
    finally:
        engine.dispose()

    command.downgrade(config, "0009_runtime_fabric_v1")
    engine = create_db_engine(database_url)
    try:
        tables = set(inspect(engine).get_table_names())
        assert not (tables & WORK_GRAPH_TABLES)
        assert {"spaces", "agent_tasks", "runtime_conversations"}.issubset(tables)
    finally:
        engine.dispose()


def test_migration_upgrades_0009_to_0010_and_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database_url = _sqlite_url(tmp_path / "versioned.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    command.downgrade(config, "0009_runtime_fabric_v1")
    command.upgrade(config, "0010_work_graph_v2")
    command.downgrade(config, "0009_runtime_fabric_v1")
    engine = create_db_engine(database_url)
    try:
        assert not (WORK_GRAPH_TABLES & set(inspect(engine).get_table_names()))
    finally:
        engine.dispose()


def test_migration_downgrade_refuses_nonempty_work_graph_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _sqlite_url(tmp_path / "nonempty-downgrade.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    try:
        now = datetime(2026, 8, 13, 0, 0, 0)
        with engine.begin() as connection:
            connection.execute(
                Base.metadata.tables["spaces"].insert().values(space_id="space-downgrade", name="D", slug="d")
            )
            connection.execute(
                Base.metadata.tables["work_projects"].insert().values(
                    project_id="project-downgrade", space_id="space-downgrade", name="Project",
                    description_markdown="", graph_version=1, created_by="operator",
                    created_at=now, updated_at=now,
                )
            )
        with pytest.raises(RuntimeError, match="refuses to downgrade non-empty Work Graph V2 schema"):
            command.downgrade(config, "0009_runtime_fabric_v1")
        inspector = inspect(engine)
        assert WORK_GRAPH_TABLES.issubset(inspector.get_table_names())
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0011_work_graph_v2_compat"
    finally:
        engine.dispose()


def test_migration_sqlite_upgrade_create_failure_compensates_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _sqlite_url(tmp_path / "upgrade-create-failure.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    command.downgrade(config, "0009_runtime_fabric_v1")
    failed = False

    def fail_work_steps(_connection, _cursor, statement, _parameters, _context, _executemany):
        nonlocal failed
        if not failed and "create table work_steps" in statement.lower():
            failed = True
            raise RuntimeError("injected create work_steps failure")

    sa.event.listen(sa.engine.Engine, "before_cursor_execute", fail_work_steps)
    try:
        with pytest.raises(RuntimeError, match="injected create work_steps failure"):
            command.upgrade(config, "0010_work_graph_v2")
    finally:
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", fail_work_steps)

    engine = create_db_engine(database_url)
    try:
        tables = set(inspect(engine).get_table_names())
        assert not (tables & WORK_GRAPH_TABLES)
        assert {"spaces", "runtime_conversations"}.issubset(tables)
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0009_runtime_fabric_v1"
    finally:
        engine.dispose()

    command.upgrade(config, "0010_work_graph_v2")
    engine = create_db_engine(database_url)
    try:
        assert WORK_GRAPH_TABLES.issubset(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_migration_rejects_sqlite_index_collation_fingerprint_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _sqlite_url(tmp_path / "collation-fingerprint.db")
    engine = create_db_engine(database_url)
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text("DROP INDEX uq_work_task_heads_space_task"))
        connection.execute(
            text(
                "CREATE UNIQUE INDEX uq_work_task_heads_space_task "
                "ON work_task_heads (space_id, task_id COLLATE NOCASE)"
            )
        )
    engine.dispose()
    config = _alembic_config(database_url, monkeypatch)
    command.stamp(config, "0009_runtime_fabric_v1")
    with pytest.raises(RuntimeError, match="incompatible Work Graph V2 schema shape"):
        command.upgrade(config, "0010_work_graph_v2")


def test_migration_sqlite_downgrade_fences_concurrent_write_and_recovers_drop_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _sqlite_url(tmp_path / "downgrade-fence.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    with engine.begin() as connection:
        connection.execute(Base.metadata.tables["spaces"].insert().values(space_id="space-fence", name="F", slug="f"))
    engine.dispose()
    write_outcomes: list[str] = []
    attempted_write = False
    failed_drop = False

    def race_and_fail(_connection, _cursor, statement, _parameters, _context, _executemany):
        nonlocal attempted_write, failed_drop
        if "drop table" not in statement.lower():
            return
        if not attempted_write:
            attempted_write = True
            competitor = sa.create_engine(database_url, connect_args={"timeout": 0.05})
            try:
                with competitor.connect() as connection:
                    transaction = connection.begin()
                    try:
                        connection.execute(
                            Base.metadata.tables["work_projects"].insert().values(
                                project_id="project-race", space_id="space-fence", name="Race",
                                description_markdown="", graph_version=1, created_by="operator",
                                created_at=datetime(2026, 8, 13), updated_at=datetime(2026, 8, 13),
                            )
                        )
                    except OperationalError:
                        write_outcomes.append("blocked")
                    else:
                        write_outcomes.append("accepted")
                    finally:
                        transaction.rollback()
            finally:
                competitor.dispose()
        if not failed_drop and "drop table work_steps" in statement.lower():
            failed_drop = True
            raise RuntimeError("injected drop work_steps failure")

    sa.event.listen(sa.engine.Engine, "before_cursor_execute", race_and_fail)
    try:
        with pytest.raises(RuntimeError, match="downgrade failed; empty schema restored and retry is safe"):
            command.downgrade(config, "0009_runtime_fabric_v1")
    finally:
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", race_and_fail)
    assert write_outcomes == ["blocked"]
    engine = create_db_engine(database_url)
    try:
        assert WORK_GRAPH_TABLES.issubset(inspect(engine).get_table_names())
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0011_work_graph_v2_compat"
    finally:
        engine.dispose()
    command.downgrade(config, "0009_runtime_fabric_v1")


def test_migration_adopts_exact_orm_bootstrap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database_url = _sqlite_url(tmp_path / "bootstrap.db")
    engine = create_db_engine(database_url)
    Base.metadata.create_all(engine)
    engine.dispose()
    config = _alembic_config(database_url, monkeypatch)
    command.stamp(config, "0009_runtime_fabric_v1")
    command.upgrade(config, "0010_work_graph_v2")
    engine = create_db_engine(database_url)
    try:
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0010_work_graph_v2"
    finally:
        engine.dispose()


def test_migration_rejects_partial_shape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database_url = _sqlite_url(tmp_path / "partial.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    command.downgrade(config, "0009_runtime_fabric_v1")
    engine = create_db_engine(database_url)
    Base.metadata.tables["work_projects"].create(engine)
    engine.dispose()
    with pytest.raises(RuntimeError, match="partial Work Graph V2 schema"):
        command.upgrade(config, "0010_work_graph_v2")


@pytest.mark.parametrize("mutation", ["extra_column", "wrong_index", "unknown_table"])
def test_migration_rejects_unknown_or_incompatible_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    database_url = _sqlite_url(tmp_path / f"bad-{mutation}.db")
    engine = create_db_engine(database_url)
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        if mutation == "extra_column":
            connection.execute(text("ALTER TABLE work_projects ADD COLUMN unexpected TEXT"))
        elif mutation == "wrong_index":
            connection.execute(text("DROP INDEX uq_work_task_heads_space_task"))
            connection.execute(text("CREATE INDEX uq_work_task_heads_space_task ON work_task_heads (space_id)"))
        else:
            connection.execute(text("CREATE TABLE work_unknown_shape (id INTEGER PRIMARY KEY)"))
    engine.dispose()
    config = _alembic_config(database_url, monkeypatch)
    command.stamp(config, "0009_runtime_fabric_v1")
    with pytest.raises(RuntimeError, match="(?:unknown|incompatible) Work Graph V2 schema"):
        command.upgrade(config, "0010_work_graph_v2")


@pytest.mark.skipif(not os.getenv("AGENTHUB_TEST_POSTGRES_URL"), reason="AGENTHUB_TEST_POSTGRES_URL is not set")
def test_postgresql_downgrade_locks_before_final_empty_preflight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = os.environ["AGENTHUB_TEST_POSTGRES_URL"]
    engine = create_db_engine(database_url)
    config = _alembic_config(database_url, monkeypatch)
    worker_start = threading.Event()
    worker_attempted = threading.Event()
    worker_done = threading.Event()
    worker_outcomes: list[str] = []
    locked_tables: list[str] = []

    def clean() -> None:
        Base.metadata.drop_all(engine)
        with engine.begin() as connection:
            connection.execute(text("DROP TABLE IF EXISTS alembic_version"))

    def writer() -> None:
        worker_start.wait(timeout=10)
        writer_engine = create_db_engine(database_url)
        try:
            with writer_engine.connect() as connection:
                transaction = connection.begin()
                try:
                    worker_attempted.set()
                    connection.execute(
                        Base.metadata.tables["work_projects"].insert().values(
                            project_id="project-postgres-race", space_id="space-postgres-fence",
                            name="Race", description_markdown="", graph_version=1,
                            created_by="operator", created_at=datetime(2026, 8, 13),
                            updated_at=datetime(2026, 8, 13),
                        )
                    )
                    transaction.commit()
                    worker_outcomes.append("committed")
                except Exception as exc:
                    transaction.rollback()
                    worker_outcomes.append(type(exc).__name__)
        finally:
            writer_engine.dispose()
            worker_done.set()

    def after_lock(connection, _cursor, statement, _parameters, _context, _executemany):
        if connection.dialect.name != "postgresql" or "LOCK TABLE" not in statement.upper():
            return
        locked_tables.append(statement)
        if len(locked_tables) == len(WORK_GRAPH_TABLES):
            worker_start.set()
            assert worker_attempted.wait(timeout=5), "writer did not attempt after the final maintenance lock"

    worker = threading.Thread(target=writer, daemon=True)
    sa.event.listen(sa.engine.Engine, "after_cursor_execute", after_lock)
    try:
        clean()
        Base.metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(
                Base.metadata.tables["spaces"].insert().values(
                    space_id="space-postgres-fence", name="F", slug="postgres-fence"
                )
            )
        command.stamp(config, "0010_work_graph_v2")
        worker.start()
        command.downgrade(config, "0009_runtime_fabric_v1")
        assert worker_done.wait(timeout=10), "writer did not release after downgrade"
        assert worker_outcomes != ["committed"]
        assert not (WORK_GRAPH_TABLES & set(inspect(engine).get_table_names()))
    finally:
        sa.event.remove(sa.engine.Engine, "after_cursor_execute", after_lock)
        worker_start.set()
        worker.join(timeout=10)
        clean()
        engine.dispose()


@pytest.mark.skipif(not os.getenv("AGENTHUB_TEST_POSTGRES_URL"), reason="AGENTHUB_TEST_POSTGRES_URL is not set")
def test_postgresql_real_migration_matrix_requires_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = os.environ["AGENTHUB_TEST_POSTGRES_URL"]
    assert database_url.startswith("postgresql")
    engine = create_db_engine(database_url)
    config = _alembic_config(database_url, monkeypatch)

    def clean() -> None:
        Base.metadata.drop_all(engine)
        with engine.begin() as connection:
            connection.execute(text("DROP TABLE IF EXISTS alembic_version"))
            connection.execute(text("DROP TABLE IF EXISTS p2a_migration_marker"))

    try:
        # A harmless marker bypasses env.py's empty-database create_all shortcut so
        # the complete real Alembic chain executes on a fresh disposable database.
        clean()
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE p2a_migration_marker (id INTEGER PRIMARY KEY)"))
        command.upgrade(config, "head")
        assert WORK_GRAPH_TABLES.issubset(inspect(engine).get_table_names())
        command.downgrade(config, "0009_runtime_fabric_v1")
        command.upgrade(config, "0010_work_graph_v2")
        command.upgrade(config, "0010_work_graph_v2")
        command.downgrade(config, "0009_runtime_fabric_v1")
        assert not (WORK_GRAPH_TABLES & set(inspect(engine).get_table_names()))

        clean()
        Base.metadata.create_all(engine)
        command.stamp(config, "0009_runtime_fabric_v1")
        command.upgrade(config, "0010_work_graph_v2")
        assert WORK_GRAPH_TABLES.issubset(inspect(engine).get_table_names())

        command.downgrade(config, "0009_runtime_fabric_v1")
        Base.metadata.tables["work_projects"].create(engine)
        with pytest.raises(RuntimeError, match="partial Work Graph V2 schema"):
            command.upgrade(config, "0010_work_graph_v2")

        clean()
        Base.metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE work_projects ADD COLUMN unexpected TEXT"))
        command.stamp(config, "0009_runtime_fabric_v1")
        with pytest.raises(RuntimeError, match="incompatible Work Graph V2 schema shape"):
            command.upgrade(config, "0010_work_graph_v2")

        clean()
        Base.metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(text("DROP INDEX uq_work_task_heads_space_task"))
            connection.execute(text("CREATE INDEX uq_work_task_heads_space_task ON work_task_heads (space_id)"))
        command.stamp(config, "0009_runtime_fabric_v1")
        with pytest.raises(RuntimeError, match="incompatible Work Graph V2 schema shape"):
            command.upgrade(config, "0010_work_graph_v2")
    finally:
        clean()
        engine.dispose()
