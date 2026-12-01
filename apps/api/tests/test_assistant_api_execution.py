import asyncio
from datetime import timedelta
import pytest

from sqlalchemy import select

from app import assistant_api_execution as execution
from app.assistant_execution_models import AssistantExecution
from app.assistant_models import AssistantTurn
from app.models import Job, utcnow
from test_assistant import setup, read, call, reading
from test_voice_actions import voice_setup


@pytest.fixture(autouse=True)
def deterministic_scheduler(monkeypatch):
    async def idle(app, stop):
        await stop.wait()
    monkeypatch.setattr(execution, 'loop', idle)


def submit(setup, **changes):
    client, headers, _, tid = setup
    response = client.post(f'/api/assistant/threads/{tid}/turns', headers={**headers, 'Prefer': 'respond-async'},
        json={'request_key': 'api-async-1', 'text': '请继续完成', **changes})
    assert response.status_code == 200, response.text
    return response.json()['turns'][0]


def test_immediate_receipt_and_restart_resume_without_duplicate_dispatch(setup, monkeypatch):
    seen = []
    async def complete(settings, messages, **kwargs):
        seen.append(messages)
        return {'content': '已提交任务，请等待执行回执。'} if messages[-1]['role'] == 'tool' else call(
            'send_session_input', session_id='voice-session', prompt='改进手机交互')
    monkeypatch.setattr('app.assistant_provider.complete', complete)
    turn = submit(setup, allow_dispatch=True, target_session_id='voice-session')
    assert not seen
    assert turn['status'] == 'processing' and turn['api_progress']['stage'] == 'queued'
    app = setup[0].app
    asyncio.run(execution.process(app, turn['turn_id']))
    detail = read(setup).json()['turns'][0]
    assert detail['api_progress']['round'] == 2, detail
    assert submit(setup, allow_dispatch=True, target_session_id='voice-session')['turn_id'] == turn['turn_id']
    # A new processor picks up the persisted tool response, without redoing it.
    asyncio.run(execution.process(app, turn['turn_id']))
    asyncio.run(execution.process(app, turn['turn_id']))
    assert len(seen) == 2
    assert read(setup).json()['turns'][0]['status'] == 'completed'
    with app.state.SessionLocal() as db:
        assert db.query(Job).count() == 1


def test_cancel_inflight_provider_drops_response_and_stops_request(setup, monkeypatch):
    turn = submit(setup)
    app = setup[0].app
    async def scenario():
        started, cancelled = asyncio.Event(), asyncio.Event()
        async def complete(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        monkeypatch.setattr('app.assistant_provider.complete', complete)
        task = asyncio.create_task(execution.process(app, turn['turn_id']))
        await asyncio.wait_for(started.wait(), 3)
        client, headers, _, tid = setup
        response = await asyncio.to_thread(client.post, f'/api/assistant/threads/{tid}/turns/{turn["turn_id"]}/cancel', headers=headers)
        assert response.status_code == 200
        await asyncio.wait_for(task, 3)
        assert cancelled.is_set()
    asyncio.run(scenario())
    assert read(setup).json()['turns'][0]['status'] == 'cancelled'


def test_lost_provider_response_never_automatically_rebills(setup, monkeypatch):
    turn = submit(setup)
    app = setup[0].app
    assert execution.claim(app, turn['turn_id'])
    assert execution.claim(app, turn['turn_id']) is None
    with app.state.SessionLocal() as db:
        db.get(AssistantExecution, turn['turn_id']).updated_at = utcnow() - timedelta(seconds=121)
        db.commit()
    async def unexpected(*args, **kwargs):
        raise AssertionError('No paid retry after losing a response')
    monkeypatch.setattr('app.assistant_provider.complete', unexpected)
    asyncio.run(execution.process(app, turn['turn_id']))
    assert read(setup).json()['turns'][0]['status'] == 'failed'


def test_revoked_context_blocks_before_provider_call(setup, monkeypatch):
    turn = submit(setup, reading=reading())
    calls = []
    async def unexpected(*args, **kwargs):
        calls.append(True)
        return {'content': 'Should not be sent'}
    monkeypatch.setattr('app.assistant_provider.complete', unexpected)
    client, headers, _, _ = setup
    assert client.put('/api/privacy/v1/model-context/projects/voice-project', headers=headers,
        json={'expected_version': 1, 'allow_model_send': False}).status_code == 200
    asyncio.run(execution.process(client.app, turn['turn_id']))
    assert not calls
    with client.app.state.SessionLocal() as db:
        assert db.get(AssistantTurn, turn['turn_id']).status == 'failed'
