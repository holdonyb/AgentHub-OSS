from datetime import timedelta

from sqlalchemy import select

from app.models import AgentSession, AgentTimeline, VoiceActionPreview, utcnow
from test_voice_actions import voice_setup, preview


def _put(setup, target, allowed, version=0):
    client, headers, _ = setup
    return client.put('/api/privacy/v1/model-context/' + target, headers=headers,
                      json={'allow_model_send': allowed, 'expected_version': version})


def _capture(setup, monkeypatch, path='/api/voice/turn'):
    captured = {}
    async def decide(**kwargs):
        captured.update(kwargs['context'])
        return {'spoken_text': 'Ready', 'tool_calls': []}
    monkeypatch.setattr('app.routers.voice.voice_agent.decide', decide)
    client, headers, _ = setup
    if path == '/api/voice/turn':
        result = client.post(path, headers=headers, json={'session_id': 'voice-session', 'utterance': 'Read status'})
    else:
        result = preview(setup)
    assert result.status_code == 200, result.text
    return captured


def test_history_requires_personal_and_project_consent_and_session_not_excluded(voice_setup, monkeypatch):
    client, headers, owner = voice_setup
    with client.app.state.SessionLocal() as db:
        session = db.scalar(select(AgentSession))
        session.title = 'PRIVATE_TITLE_CANARY'
        session.activity_summary = 'PRIVATE_SUMMARY_CANARY'
        db.add(AgentTimeline(space_id=owner['space']['space_id'], session_id='voice-session', seq=1,
            item_type='assistant_message', role='assistant', text='PRIVATE_HISTORY_CANARY', payload_json='{}'))
        db.commit()
    policies = client.get('/api/privacy/v1/model-context', headers=headers)
    assert policies.status_code == 200, policies.text
    assert policies.headers['cache-control'] == 'no-store'
    assert policies.json()['user']['allow_model_send'] is False
    assert policies.json()['projects'][0]['allow_model_send'] is False
    assert 'PRIVATE_' not in str(_capture(voice_setup, monkeypatch))
    assert 'PRIVATE_' not in str(_capture(voice_setup, monkeypatch, '/preview'))
    assert _put(voice_setup, 'user', True).status_code == 200
    assert 'PRIVATE_' not in str(_capture(voice_setup, monkeypatch))
    assert _put(voice_setup, 'projects/voice-project', True).status_code == 200
    assert 'PRIVATE_HISTORY_CANARY' in str(_capture(voice_setup, monkeypatch))
    assert _put(voice_setup, 'sessions/voice-session', False).status_code == 200
    assert 'PRIVATE_' not in str(_capture(voice_setup, monkeypatch))
    assert 'PRIVATE_' not in str(_capture(voice_setup, monkeypatch, '/preview'))


def test_stale_policy_cannot_reenable_content_after_revocation(voice_setup):
    assert _put(voice_setup, 'user', True).status_code == 200
    assert _put(voice_setup, 'user', False, 1).status_code == 200
    stale = _put(voice_setup, 'user', True, 0)
    assert stale.status_code == 409
    client, headers, _ = voice_setup
    assert client.get('/api/privacy/v1/model-context', headers=headers).json()['user'] == {
        'allow_model_send': False, 'version': 2}


def test_unknown_policy_fence_blocks_late_first_write(voice_setup):
    assert _put(voice_setup, 'user', False).status_code == 200
    assert _put(voice_setup, 'user', True).status_code == 409


def test_unbound_workspace_never_sends_stored_context(voice_setup, monkeypatch):
    assert _put(voice_setup, 'user', True).status_code == 200
    assert _put(voice_setup, 'projects/voice-project', True).status_code == 200
    client, _, _ = voice_setup
    with client.app.state.SessionLocal() as db:
        session = db.scalar(select(AgentSession))
        session.workspace_root = 'E:/work/unbound'
        session.title = 'PRIVATE_UNBOUND'
        db.commit()
    assert 'PRIVATE_' not in str(_capture(voice_setup, monkeypatch))


def test_background_cleanup_erases_expired_preview_body_without_new_request(voice_setup):
    client, _, _ = voice_setup
    result = preview(voice_setup)
    assert result.status_code == 200, result.text
    preview_id = result.json()['preview_id']
    with client.app.state.SessionLocal() as db:
        row = db.get(VoiceActionPreview, preview_id)
        assert 'PRIVATE' in row.actions_json
        row.expires_at = utcnow() - timedelta(seconds=1)
        db.commit()
    assert client.app.state.file_transfer_cleanup.run_once() >= 1
    with client.app.state.SessionLocal() as db:
        row = db.get(VoiceActionPreview, preview_id)
        assert row.actions_json == '[]'
        assert row.confirmation_sha256
