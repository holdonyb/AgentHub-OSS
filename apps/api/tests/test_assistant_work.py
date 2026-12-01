import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.core.json import loads_json
from app.core.resource_access import revalidate_run_control_authorization
from app.models import WorkRunControl, WorkStep, WorkTaskHead, WorkProject
from app.core.resource_access import grant_project_creator
from test_assistant import call
from test_assistant import setup, send, read, tool_then_answer, reading
from test_voice_actions import voice_setup


def enable(setup, monkeypatch):
    settings = setup[0].app.state.settings
    for name in ('work_graph_v2_api_enabled', 'work_graph_v2_canonical_writes_enabled',
        'orchestration_v1_api_enabled', 'orchestration_v1_writes_enabled', 'orchestration_v1_scheduler_enabled'):
        setattr(settings, name, True)
    monkeypatch.setattr('app.assistant_work.get_settings', lambda: settings)


def model(monkeypatch, project_id='voice-project'):
    tool_then_answer(monkeypatch, 'create_project_work', project_id=project_id, title='完成手机交互',
        brief='完成筛选交互并验证手机可用。', acceptance=['窄屏可以筛选任务'])


def test_manager_creates_canonical_run_once_with_explicit_scope(setup, monkeypatch):
    enable(setup, monkeypatch); model(monkeypatch)
    work = {'project_ids': ['voice-project'], 'authority': 'write_workspace'}
    response = send(setup, work=work)
    assert response.status_code == 200, response.text
    turn = response.json()['turns'][0]
    assert turn['status'] == 'completed', turn
    item = turn['work_items'][0]
    assert len(item['steps']) == 3 and item['review_state'] != 'accepted'
    assert item['control_state'] == 'running'
    assert send(setup, work=work).json()['turns'][0]['work_items'] == turn['work_items']
    with setup[0].app.state.SessionLocal() as db:
        assert db.query(WorkTaskHead).count() == 1
        policies = [loads_json(row.authority_policy_json, {}) for row in db.scalars(select(WorkStep).order_by(WorkStep.sequence_hint))]
        assert [item['ceiling'] for item in policies] == ['write_workspace', 'write_workspace', 'read_workspace']


def test_association_or_other_project_is_not_execution_authority(setup, monkeypatch):
    enable(setup, monkeypatch); model(monkeypatch)
    assert send(setup).json()['turns'][0]['work_items'] == []
    model(monkeypatch, 'unselected-project')
    response = send(setup, request_key='new', work={'project_ids': ['voice-project']})
    assert response.json()['turns'][1]['work_items'] == []
    with setup[0].app.state.SessionLocal() as db:
        assert db.query(WorkTaskHead).count() == 0


def test_source_revocation_stops_descendant_orchestration(setup, monkeypatch):
    enable(setup, monkeypatch); model(monkeypatch)
    response = send(setup, reading=reading(), work={'project_ids': ['voice-project']})
    assert response.json()['turns'][0]['status'] == 'completed', response.text
    client, headers, _, _ = setup
    assert client.put('/api/privacy/v1/model-context/sessions/voice-session', headers=headers,
        json={'expected_version': 0, 'allow_model_send': False}).status_code == 200
    with client.app.state.SessionLocal() as db:
        with pytest.raises(HTTPException):
            revalidate_run_control_authorization(db, db.scalar(select(WorkRunControl)))
    assert read(setup).json()['turns'][0]['work_items'] == []


def test_two_projects_share_one_request_with_separate_canonical_runs(setup, monkeypatch):
    enable(setup, monkeypatch)
    client, headers, owner, _ = setup
    with client.app.state.SessionLocal() as db:
        project = WorkProject(project_id='second-project', space_id=owner['space']['space_id'], name='Backend', created_by=owner['user']['id'])
        db.add(project); db.flush(); grant_project_creator(db, project, owner['user']['id']); db.commit()
    assert client.put('/api/privacy/v1/model-context/projects/second-project', headers=headers,
        json={'expected_version': 0, 'allow_model_send': True}).status_code == 200
    async def complete(settings, messages, **kwargs):
        if messages[-1]['role'] == 'tool':
            return {'content': '两项研究已进入项目队列。'}
        first = call('create_project_work', project_id='voice-project', title='前端研究', brief='研究交互', acceptance=['说明当前交互'])
        second = call('create_project_work', project_id='second-project', title='后端研究', brief='研究接口', acceptance=['说明当前接口'])
        second['tool_calls'][0]['id'] = 'second'
        first['tool_calls'].extend(second['tool_calls'])
        return first
    monkeypatch.setattr('app.assistant_provider.complete', complete)
    response = send(setup, work={'project_ids': ['voice-project', 'second-project']})
    turn = response.json()['turns'][0]
    assert turn['status'] == 'completed', turn
    assert {item['project_id'] for item in turn['work_items']} == {'voice-project', 'second-project'}
    with client.app.state.SessionLocal() as db:
        assert db.query(WorkRunControl).count() == 2
        assert all(loads_json(step.authority_policy_json, {})['ceiling'] == 'read_workspace' for step in db.scalars(select(WorkStep)))
