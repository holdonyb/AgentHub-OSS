from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.models import AgentTask, Event, Job, SpaceMembership, WorkMutationReceipt, WorkProject, WorkTaskHead, WorkTaskRevision
from tests.conftest import auth_headers, bootstrap_owner
from tests.test_work_graph_api import enabled_work_graph_client  # noqa: F401


def setup_contract(client: TestClient):
    auth = bootstrap_owner(client)
    headers = auth_headers(auth)
    project = client.post('/api/work-graph/v2/projects', headers=headers, json={
        'mutation_id': 'project-create', 'name': 'Delivery',
    }).json()
    body = {
        'mutation_id': 'work-create', 'project_id': project['project_id'],
        'expected_version': project['graph_version'], 'title': '修复重复通知',
        'brief_markdown': '每个事件只产生一条通知。',
        'acceptance_criteria': ['每个事件只通知一次', '回归测试通过'],
    }
    return headers, body


def test_create_contract_is_canonical_replayable_and_does_not_dispatch(enabled_work_graph_client):
    client = enabled_work_graph_client
    headers, body = setup_contract(client)
    response = client.post('/api/work-graph/v2/tasks', headers=headers, json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['schema'] == 'work-graph.task-created.v2'
    assert result['version'] == 1
    assert result['graph_version'] == 2
    replay = client.post('/api/work-graph/v2/tasks', headers=headers, json=body)
    assert replay.status_code == 200
    assert replay.json() == result
    detail = client.get(f"/api/work-graph/v2/tasks/{result['task_head_id']}", headers=headers).json()
    assert detail['task']['title'] == body['title']
    assert detail['task']['execution_state'] == 'not_started'
    assert detail['task']['acceptance_criteria'] == [
        {'key': 'criterion-1', 'text': body['acceptance_criteria'][0], 'verification_contract': 'manual_review'},
        {'key': 'criterion-2', 'text': body['acceptance_criteria'][1], 'verification_contract': 'manual_review'},
    ]
    assert detail['runs'] == []
    legacy = client.get(f"/api/tasks/{result['task_id']}", headers=headers).json()['task']
    assert legacy['title'] == body['title']
    assert legacy['status'] == 'draft'
    inbox = client.get('/api/work-graph/v2/inbox?lens=my_work', headers=headers).json()
    assert inbox['items'][0]['task_head_id'] == result['task_head_id']
    with client.app.state.SessionLocal() as db:
        for model in (AgentTask, WorkTaskHead, WorkTaskRevision):
            assert db.scalar(select(func.count()).select_from(model)) == 1
        assert db.scalar(select(func.count()).select_from(Job)) == 0
        assert db.scalar(select(func.count()).select_from(Event).where(Event.event_type == 'work_graph.task.created')) == 1
        revision = db.scalar(select(WorkTaskRevision))
        assert revision.source_classification == 'created'
        assert len(revision.envelope_sha256) == 64


def test_stale_or_changed_replay_leaves_no_partial_contract(enabled_work_graph_client):
    client = enabled_work_graph_client
    headers, body = setup_contract(client)
    assert client.post('/api/work-graph/v2/tasks', headers=headers, json=body).status_code == 200
    for change in ({'title': 'Changed'}, {'mutation_id': 'second-work'}):
        response = client.post('/api/work-graph/v2/tasks', headers=headers, json=body | change)
        assert response.status_code == 409, response.text
    with client.app.state.SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(AgentTask)) == 1
        assert db.scalar(select(func.count()).select_from(WorkTaskRevision)) == 1
        assert db.scalar(select(WorkProject.graph_version)) == 2
        assert db.scalar(select(func.count()).select_from(WorkMutationReceipt)) == 2


@pytest.mark.parametrize('change', [
    {'title': '   '}, {'brief_markdown': '\n'}, {'acceptance_criteria': []},
    {'acceptance_criteria': [' ']}, {'title': '界' * 81},
    {'acceptance_criteria': ['a' * 4097]}, {'acceptance_criteria': ['a'] * 65},
    {'expected_version': 0}, {'submit': True},
])
def test_invalid_contract_is_rejected_without_writes(enabled_work_graph_client, change):
    client = enabled_work_graph_client
    headers, body = setup_contract(client)
    response = client.post('/api/work-graph/v2/tasks', headers=headers, json=body | change)
    assert response.status_code == 422, response.text
    with client.app.state.SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(AgentTask)) == 0
        assert db.scalar(select(WorkProject.graph_version)) == 1


def test_archived_project_cannot_receive_work(enabled_work_graph_client):
    client = enabled_work_graph_client
    headers, body = setup_contract(client)
    response = client.post(f"/api/work-graph/v2/projects/{body['project_id']}/archive", headers=headers,
                           json={'mutation_id': 'archive', 'expected_version': 1})
    assert response.status_code == 200
    response = client.post('/api/work-graph/v2/tasks', headers=headers, json=body)
    assert response.status_code == 422
    assert response.json()['detail']['code'] == 'WORK_GRAPH_PROJECT_ARCHIVED'


def test_create_is_disabled_with_canonical_writes_off(enabled_work_graph_client):
    client = enabled_work_graph_client
    headers, body = setup_contract(client)
    client.app.state.settings.work_graph_v2_canonical_writes_enabled = False
    response = client.post('/api/work-graph/v2/tasks', headers=headers, json=body)
    assert response.status_code == 404
    assert response.json()['detail']['code'] == 'WORK_GRAPH_WRITES_DISABLED'


def test_project_task_limit_rolls_back_graph_reservation(enabled_work_graph_client):
    client = enabled_work_graph_client
    headers, body = setup_contract(client)
    client.app.state.settings.work_graph_v2_max_tasks_per_project = 1
    assert client.post('/api/work-graph/v2/tasks', headers=headers, json=body).status_code == 200
    response = client.post('/api/work-graph/v2/tasks', headers=headers,
                           json=body | {'mutation_id': 'over-limit', 'expected_version': 2})
    assert response.status_code == 413
    with client.app.state.SessionLocal() as db:
        assert db.scalar(select(WorkProject.graph_version)) == 2
        assert db.scalar(select(func.count()).select_from(AgentTask)) == 1


def test_viewer_cannot_create_contract(enabled_work_graph_client):
    client = enabled_work_graph_client
    headers, body = setup_contract(client)
    with client.app.state.SessionLocal() as db:
        membership = db.scalar(select(SpaceMembership))
        membership.role = 'viewer'
        db.commit()
    response = client.post('/api/work-graph/v2/tasks', headers=headers, json=body)
    assert response.status_code == 403
    with client.app.state.SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(AgentTask)) == 0


def test_missing_project_does_not_create_legacy_task(enabled_work_graph_client):
    client = enabled_work_graph_client
    headers, body = setup_contract(client)
    response = client.post('/api/work-graph/v2/tasks', headers=headers, json=body | {'project_id': 'missing'})
    assert response.status_code == 404
    assert response.json()['detail']['code'] == 'WORK_GRAPH_PROJECT_NOT_FOUND'
    with client.app.state.SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(AgentTask)) == 0
