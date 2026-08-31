from __future__ import annotations

from agenthub_protocol import (
    TaskAuthorityBoundary,
    TaskWorkspaceConfig,
    WorkProjectGraphV2,
    WorkTaskDetailV2,
)


def test_protocol_exposes_task_workspace_contract() -> None:
    config = TaskWorkspaceConfig(
        task_id="tsk_0123456789abcdef0123456789abcdef",
        relative_path=".agenthub/tasks/tsk_0123456789abcdef0123456789abcdef",
        title="Protocol task",
        brief_markdown="Exercise the shared contract.",
        template_key="code_review",
        authority_preset="review_only",
        relevant_paths=["packages/protocol"],
        authority=TaskAuthorityBoundary(
            read_paths=["packages/protocol"],
            write_paths=[],
            runtime_controls={"sandbox_mode": "read-only"},
            enforcement={"runtime_controls": "mapped", "command_level": "declared_only"},
        ),
    )

    assert config.template_key == "code_review"
    assert config.authority_preset == "review_only"
    assert config.authority.enforcement["command_level"] == "declared_only"


def test_protocol_exposes_versioned_work_graph_read_contract() -> None:
    graph = WorkProjectGraphV2.model_validate(
        {
            "schema": "work-graph.project-graph.v2",
            "project": {
                "project_id": "prj-1", "name": "AgentHub",
                "description_markdown": "Work OS", "version": 2,
                "graph_version": 7, "archived": False,
            },
            "graph_version": 7,
            "items": [
                {
                    "task_head_id": "wth-1", "task_id": "tsk-1",
                    "project_id": "prj-1", "version": 3,
                    "projection_revision": 5, "lifecycle_state": "active",
                    "execution_state": "succeeded", "review_state": "pending",
                    "attention_state": "review_required",
                    "current_run_id": "wrn-1", "title": "Ship the Work OS",
                }
            ],
            "relations": [
                {
                    "relation_id": "wrl-1", "kind": "blocks",
                    "source_task_head_id": "wth-1",
                    "target_task_head_id": "wth-2",
                }
            ],
            "next_cursor": None,
        }
    )
    detail = WorkTaskDetailV2.model_validate(
        {
            "schema": "work-graph.task-detail.v2",
            "task": {
                **graph.items[0].model_dump(),
                "brief_markdown": "Produce reviewable evidence.",
                "acceptance_criteria": [{"key": "tests-pass", "text": "Tests pass"}],
                "criterion_digest": "a" * 64,
            },
            "runs": [], "steps": [], "dependencies": [], "checkpoints": [],
            "handoffs": [], "evidence": [], "reviews": [],
        }
    )

    assert graph.items[0].execution_state == "succeeded"
    assert graph.relations[0].kind == "blocks"
    assert graph.model_dump(by_alias=True)["schema"] == "work-graph.project-graph.v2"
    assert detail.task.review_state == "pending"
    assert detail.task.criterion_digest == "a" * 64
