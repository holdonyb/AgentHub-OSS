"""CapsWriter 候选与真实 AgentHub cookie HTTP 的隔离协议验收。

只替代语义规划器，所有登录、ACL、preview、commit、receipt、claim 均为真实 API。
不启动 Tk、ASR、热键、模型，不读取现有语音历史或 DPAPI token。
"""
from __future__ import annotations

import importlib.util
import argparse
import json
from pathlib import Path
import tempfile
import uuid


ROOT = Path(__file__).resolve().parents[2]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


infrastructure = load('real_acceptance_infrastructure', Path(__file__).with_name('real-agent-acceptance.py'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidate', required=True, help='Independent CapsWriter candidate source directory')
    parser.add_argument('--temp-root', default=str(ROOT / '.runtime' / 'acceptance'))
    args = parser.parse_args()
    candidate = Path(args.candidate).expanduser().resolve()
    bridge = load('capswriter_voice_candidate', candidate / 'util/client/agenthub_voice.py')
    import httpx
    from app.core.config import Settings
    from app.factory import create_app
    from app.models import AgentSession, Job, RepositoryRef, ResourceAccessDelegation, WorkerGrant, WorkMutationReceipt, WorkspaceBinding
    from app.routers.voice_actions import voice_agent

    parent = Path(args.temp_root).expanduser().resolve()
    parent.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='capswriter-api-acceptance-', dir=parent))
    workspace = directory / 'synthetic-workspace'
    workspace.mkdir()
    result = {'schema': 'capswriter.api-acceptance.v1', 'status': 'starting', 'checks': [],
              'planner': 'synthetic semantic plan only', 'storage': str(directory)}
    def checked(name):
        result['checks'].append(name)
        infrastructure.save_json(directory / 'result.json', result)
        print(name, flush=True)

    settings = Settings(_env_file=None, database_url=f"sqlite+pysqlite:///{(directory / 'agenthub.db').as_posix()}",
        bootstrap_token='isolated-bootstrap', worker_registration_token='isolated-worker-registration',
        cookie_secure=False, rate_limit_enabled=False, work_graph_v2_api_enabled=True,
        work_graph_v2_canonical_writes_enabled=True, orchestration_v1_scheduler_enabled=False,
        external_mcp_enabled=False, file_transfer_dir=str(directory / 'transfers'),
        notification_webhook_url='', expo_push_enabled=False)
    app = create_app(settings)
    previous_decide = voice_agent.decide
    async def synthetic_decide(**kwargs):
        assert kwargs['source'] == 'capswriter'
        assert kwargs['context']['pending_permissions'] == []
        assert kwargs['context']['latest_timeline'] == []
        assert 'workspace_root' not in json.dumps(kwargs['context'])
        if kwargs['utterance'] == '只读状态':
            return {'tool_calls': [{'name': 'read_session_state', 'arguments': {}}]}
        return {'tool_calls': [{'name': 'send_session_input', 'arguments': {'prompt': kwargs['utterance']}}]}
    voice_agent.decide = synthetic_decide
    transports = []
    try:
        with infrastructure.loopback_api(app) as origin, httpx.Client(base_url=origin, trust_env=False, timeout=20) as api:
            def request(method, path, body=None, headers=None):
                response = api.request(method, path, json=body, headers=headers)
                assert response.status_code == 200, f'{method} {path}: {response.status_code} {response.text[:1000]}'
                return response.json()
            auth = request('POST', '/api/auth/bootstrap', {'bootstrap_token': 'isolated-bootstrap',
                'email': 'capswriter@example.com', 'password': 'Synthetic CapsWriter acceptance 42'})
            space_id, user_id = auth['space']['space_id'], auth['user']['id']
            headers = {'X-CSRF-Token': auth['csrf_token'], 'X-AgentHub-Space': space_id}
            worker = request('POST', '/api/workers/register', {'worker_id': 'capswriter-worker', 'machine_name': 'Synthetic machine',
                'os': 'windows', 'reachable_backends': ['codex'], 'workspace_roots': [workspace.as_posix()], 'capabilities': {'codex': True}},
                headers={'Authorization': 'Bearer isolated-worker-registration'})
            project = request('POST', '/api/work-graph/v2/projects', {'mutation_id': 'capswriter-project', 'name': 'Synthetic project'}, headers)
            project_id = project['project_id']
            # 合成准备环境，仅限该新建数据库；语音 protocol 本身不跑 Worker。
            with app.state.SessionLocal() as db:
                db.add(RepositoryRef(repository_ref_id='capswriter-repository', space_id=space_id, project_id=project_id,
                    remote_fingerprint='a' * 64, base_commit='b' * 40, created_by_actor_class='user', created_by_actor_id=user_id))
                db.flush()
                db.add(WorkspaceBinding(space_id=space_id, workspace_binding_id='capswriter-binding', project_id=project_id,
                    repository_ref_id='capswriter-repository', worker_id='capswriter-worker', workspace_root=workspace.as_posix(),
                    workspace_root_key='c' * 64, remote_fingerprint='a' * 64, observed_base_commit='b' * 40,
                    created_by_actor_class='user', created_by_actor_id=user_id))
                db.add(AgentSession(space_id=space_id, session_id='capswriter-session', worker_id='capswriter-worker', backend='codex',
                    workspace_root=workspace.as_posix(), project_name='Synthetic project', runtime_session_ref='synthetic-provider-only',
                    title='Synthetic session', status='ready'))
                db.commit()

            class LossyTransport(bridge.AgentHubTransport):
                lose_next_commit = False
                drop_before_commit = False
                last_commit = None

                def request(self, method, path, body=None, *, space_id=None):
                    if path.endswith('/commit'):
                        self.last_commit = (method, path, dict(body), space_id)
                        if self.drop_before_commit:
                            self.drop_before_commit = False
                            raise bridge.VoiceConnectionError()
                    response = super().request(method, path, body, space_id=space_id)
                    if path.endswith('/commit') and self.lose_next_commit:
                        self.lose_next_commit = False
                        raise bridge.VoiceConnectionError()
                    return response

            def logged_in():
                transport = LossyTransport(origin)
                transport.login('capswriter@example.com', 'Synthetic CapsWriter acceptance 42')
                transports.append(transport)
                return transport

            def controller(transport, journal_name):
                value = bridge.VoiceController(transport, bridge.RecoveryJournal(directory / journal_name))
                value.select_target(space_id, project_id, 'capswriter-session')
                return value

            def job_count():
                with app.state.SessionLocal() as db:
                    return db.query(Job).count()

            def expect_denied(call):
                try:
                    call()
                except bridge.VoiceConnectionError as error:
                    return error.code
                raise AssertionError('Expected a real API rejection')

            transport = logged_in()
            spaces = transport.request('GET', '/api/spaces')['items']
            projects = transport.request('GET', '/api/work-graph/v2/projects', space_id=space_id)['items']
            sessions = transport.request('GET', '/api/sessions', space_id=space_id)['items']
            assert any(row['space_id'] == space_id for row in spaces)
            assert any(row['project_id'] == project_id for row in projects)
            assert any(row['session_id'] == 'capswriter-session' for row in sessions)
            checked('real cookie login and ACL-filtered target catalogs')

            voice = controller(transport, 'primary-recovery.json')
            read = voice.prepare('只读状态')
            assert not read['requires_confirmation'] and job_count() == 0
            plan = voice.prepare('SYNTHETIC command visible in the confirmation dialog')
            assert plan['requires_confirmation'] and job_count() == 0
            assert 'workspace_root' not in plan['target']
            saved_csrf, transport.csrf = transport.csrf, None
            assert expect_denied(lambda: transport.request('POST', '/api/voice-actions/v1/contexts/csrf-test/invalidate',
                {'target_revision': 1}, space_id=space_id)) == 'CSRF_REQUIRED'
            transport.csrf = saved_csrf
            checked('preview is side-effect free and real CSRF rejects missing token')

            transport.lose_next_commit = True
            expect_denied(lambda: voice.commit_from_button(plan['preview_id']))
            assert job_count() == 1 and len(voice.unresolved()) == 1
            first_commit = transport.last_commit
            receipt = voice.retry_from_button()
            assert transport.last_commit == first_commit and job_count() == 1
            voice.acknowledge_commit(receipt)
            assert not voice.unresolved()
            with app.state.SessionLocal() as db:
                job = db.query(Job).one()
                assert db.query(ResourceAccessDelegation).filter_by(resource_type='job', resource_id=job.job_id).count() == 1
                assert db.query(WorkMutationReceipt).filter_by(mutation_id=receipt['mutation_id']).count() == 1
            checked('lost response exact retry uses real receipt and queues once')

            plan = voice.prepare('SYNTHETIC second command')
            transport.lose_next_commit = True
            expect_denied(lambda: voice.commit_from_button(plan['preview_id']))
            restarted_transport = logged_in()
            restarted = bridge.VoiceController(restarted_transport, bridge.RecoveryJournal(directory / 'primary-recovery.json'))
            metadata = restarted.unresolved()[0]
            assert restarted.pending is None
            recovered = restarted.recover(metadata)
            assert recovered['status'] == 'committed'
            assert restarted.unresolved() == [metadata]
            restarted.acknowledge_recovery(metadata, recovered)
            assert job_count() == 2
            checked('fresh cookie login recovers only metadata after restart')

            changed = controller(transport, 'changed-recovery.json')
            stale = changed.prepare('SYNTHETIC stale target command')
            changed.invalidate_remote(changed.invalidate_local())
            stale_body = {'mutation_id': 'capswriter-voice-' + uuid.uuid4().hex, 'context_id': stale['context_id'],
                'target_revision': stale['target_revision'], 'confirmation_token': stale['confirmation_token']}
            assert expect_denied(lambda: transport.request('POST', f"/api/voice-actions/v1/previews/{stale['preview_id']}/commit",
                stale_body, space_id=space_id)) == 'VOICE_TARGET_CHANGED'
            assert job_count() == 2
            checked('target invalidation fences an actual late HTTP commit')

            abandoned = controller(transport, 'abandoned-recovery.json')
            plan = abandoned.prepare('SYNTHETIC never submitted')
            transport.drop_before_commit = True
            expect_denied(lambda: abandoned.commit_from_button(plan['preview_id']))
            late = transport.last_commit
            metadata = abandoned.unresolved()[0]
            recovered = abandoned.recover(metadata, abandon=True)
            assert recovered['status'] == 'abandoned'
            abandoned.acknowledge_recovery(metadata, recovered)
            assert expect_denied(lambda: transport.request(late[0], late[1], late[2], space_id=late[3])) == 'MUTATION_ABANDONED'
            assert job_count() == 2
            checked('abandon tombstone rejects a delayed body without changing its mutation')

            revoked = controller(transport, 'revoked-recovery.json')
            plan = revoked.prepare('SYNTHETIC revoked command')
            with app.state.SessionLocal() as db:
                grant = db.query(WorkerGrant).one()
                grant.state, grant.version = 'revoked', grant.version + 1
                db.commit()
            expect_denied(lambda: revoked.commit_from_button(plan['preview_id']))
            assert job_count() == 2
            # 恢复同一资源的权限，不应让旧 queued Job 的授权 epoch 复活。
            with app.state.SessionLocal() as db:
                grant = db.query(WorkerGrant).one()
                grant.state, grant.version = 'active', grant.version + 1
                db.commit()
            claim = api.post('/api/worker/jobs/claim', headers={'Authorization': 'Bearer ' + worker['worker_token']})
            assert claim.status_code == 204, claim.text
            with app.state.SessionLocal() as db:
                assert all(job.status == 'failed' for job in db.query(Job))
            checked('current ACL rejects commit and reauthorization cannot revive old job delegation')
            for item in transports:
                item.logout()
            result['status'] = 'passed'
            infrastructure.save_json(directory / 'result.json', result)
    except BaseException as error:
        result.update(status='failed', error_type=type(error).__name__, error=str(error)[:2000])
        infrastructure.save_json(directory / 'result.json', result)
        raise
    finally:
        for item in transports:
            item.clear()
        voice_agent.decide = previous_decide
        app.state.db_engine.dispose()
        print(str(directory / 'result.json'), flush=True)


if __name__ == '__main__':
    main()
