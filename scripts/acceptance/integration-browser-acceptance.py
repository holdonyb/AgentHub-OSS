"""Opt-in real HTTP/React acceptance with synthetic accounts, data and voice.

Prepare/build Web first, then run serially (never against a running installation):
  E:/.codex/runtimes/robotics-design/Scripts/python.exe -u scripts/acceptance/integration-browser-acceptance.py --run-browser

The API runs in the project Python environment. Chromium has a new disposable
context, fake microphone and no access to existing Chrome profiles. All browser
network traffic is restricted to this harness's random loopback origin. The
voice ASR/planner and completed Work report are explicitly synthetic. Workspace
preparation uses the actual Worker handler on a new owned Git repository; no
provider CLI, real conversation, user history, deployment or migration is run.
"""
import argparse
import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import site
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit

ROOT = Path(__file__).resolve().parents[2]
TEMP_ROOT = Path('E:/Work/.tmp/agenthub-integration-20261018/browser-acceptance')
OWNER_EMAIL = 'browser-owner@example.com'
MEMBER_EMAIL = 'browser-member@example.com'
PASSWORD = 'Synthetic browser acceptance only 2026!'
WORKER = 'browser-synthetic-worker'
PRIMARY = 'browser-session-primary'
SECONDARY = 'browser-session-secondary'
DELETABLE = 'browser-session-deletable'
PROJECT_NAME = 'Browser synthetic project'
WORK_TITLE = 'Browser delivery review'


def save(path: Path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


def git(path: Path, *arguments):
    result = subprocess.run(['git', '-c', 'core.hooksPath=', '-c', 'commit.gpgsign=false', '-C', str(path), *arguments],
        capture_output=True, text=True, encoding='utf-8', timeout=30,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode:
        raise RuntimeError('Synthetic Git operation failed: ' + result.stderr[:500])
    return result.stdout.strip()


def serve_child(args):
    """Private server process; helpers exist only in this disposable harness."""
    directory = Path(args.directory).resolve()
    if directory.parent != TEMP_ROOT.resolve() or not (directory / 'owner.json').is_file():
        raise ValueError('Only a newly owned browser acceptance directory is allowed')
    for source in (ROOT / 'apps/api', ROOT / 'packages/protocol', ROOT / 'workers/shared'):
        sys.path.insert(0, str(source))
    if (ROOT / '.deps').is_dir():
        site.addsitedir(str(ROOT / '.deps'))
    import uvicorn
    from fastapi import HTTPException, Request
    from fastapi.responses import HTMLResponse
    from fastapi.staticfiles import StaticFiles
    from sqlalchemy import select
    from app.core.config import Settings
    from app.factory import create_app
    from app.core.json import dumps_json
    from app.core.security import hash_password, hash_token
    from app.core.resource_access import grant_worker_creator, initialize_space_access
    from app.models import (AgentArtifact, AgentSession, Job, Space, SpaceMembership, User, Worker,
        WorkArtifactEvidence, WorkRun, WorkStep, WorkTaskHead, RuntimeInstance, RuntimeConversation, SessionPrivacyTombstone, utcnow)

    bound = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    bound.bind(('127.0.0.1', 0)); bound.listen(128)
    port = bound.getsockname()[1]
    origin = f'http://127.0.0.1:{port}'
    settings = Settings(_env_file=None, database_url=f"sqlite+pysqlite:///{(directory / 'agenthub.db').as_posix()}",
        bootstrap_token=args.control_token, worker_registration_token=args.control_token,
        cookie_secure=False, rate_limit_enabled=False, external_mcp_enabled=True, external_public_base_url=origin,
        work_graph_enabled=True, work_graph_v2_api_enabled=True, work_graph_v2_canonical_writes_enabled=True,
        orchestration_v1_api_enabled=True, orchestration_v1_writes_enabled=True, orchestration_v1_scheduler_enabled=False,
        runtime_fabric_enabled=True, file_transfer_dir=str(directory / 'transfers'),
        notification_webhook_url='', expo_push_enabled=False, voice_agent_api_key='', openai_api_key='',
        voice_agent_provider='disabled', doubao_asr_api_key='', doubao_asr_access_key='', doubao_asr_app_key='')
    app = create_app(settings)
    from app.routers import voice, voice_actions
    async def synthetic_asr(payload, audio, input_format):
        assert audio, 'The browser must send non-empty MediaRecorder audio'
        diagnostics = voice._voice_diagnostics(payload, input_format=input_format, asr_format=input_format,
            input_bytes=len(audio), prepared_bytes=len(audio))
        return 'Send the synthetic browser instruction', diagnostics
    async def synthetic_plan(**_kwargs):
        return {'tool_calls': [{'name': 'send_session_input', 'arguments': {'prompt': 'SYNTHETIC_BROWSER_VOICE_ACTION'}}]}
    voice._transcribe_with_config = synthetic_asr
    voice.get_settings = lambda: settings
    voice_actions.voice_agent.decide = synthetic_plan
    state = {}

    def authorize_control(request):
        if not secrets.compare_digest(request.headers.get('authorization', ''), 'Bearer ' + args.control_token):
            raise HTTPException(404)

    @app.post('/__acceptance__/seed')
    def seed(request: Request, payload: dict):
        authorize_control(request)
        if state:
            raise HTTPException(409, 'Already seeded')
        space_id, owner_id = payload['space_id'], payload['user_id']
        with app.state.SessionLocal() as db:
            space = db.get(Space, space_id); space.name = 'Browser Alpha'; space.mode = 'team'
            member = User(email=MEMBER_EMAIL, password_hash=hash_password(PASSWORD), role='operator')
            db.add(member); db.flush()
            db.add(SpaceMembership(space_id=space_id, user_id=member.id, role='operator'))
            other = Space(name='Browser Beta', slug='browser-beta', mode='private', created_by=owner_id)
            db.add(other); db.flush()
            db.add(SpaceMembership(space_id=other.space_id, user_id=owner_id, role='owner')); db.flush()
            initialize_space_access(db, other.space_id)
            worker = db.scalar(select(Worker).where(Worker.worker_id == WORKER))
            worker.status = 'online'; worker.last_heartbeat_at = utcnow()
            worker.workspace_roots_json = dumps_json([str(directory / 'workspace')])
            worker.capabilities_json = dumps_json({'work_execution_preparation_v1': True,
                'work_execution_workspace_controls_v1': True, 'work_execution_cancellation_v1': True,
                'work_execution_lease_watchdog_v1': True, 'work_execution_process_containment_v1': True})
            grant_worker_creator(db, worker, owner_id)
            hidden = Worker(space_id=space_id, worker_id='browser-hidden-worker', machine_name='Unshared synthetic machine',
                os='windows', token_hash=hash_token(secrets.token_urlsafe(32)), status='online', last_heartbeat_at=utcnow())
            db.add(hidden); db.flush(); grant_worker_creator(db, hidden, owner_id)
            for sid, title in ((PRIMARY, 'Synthetic voice primary'), (SECONDARY, 'Synthetic voice secondary'), (DELETABLE, 'Synthetic deletable session')):
                db.add(AgentSession(space_id=space_id, session_id=sid, worker_id=WORKER, backend='codex',
                    workspace_root=str(directory / 'workspace'), project_name=PROJECT_NAME,
                    runtime_session_ref='synthetic-' + sid, title=title, status='ready'))
            db.commit()
            state.update(space_id=space_id, user_id=owner_id, member_id=member.id, other_space_id=other.space_id,
                worker_token=payload['worker_token'])
        return {key: value for key, value in state.items() if key != 'worker_token'}

    @app.post('/__acceptance__/prepare')
    def prepare(request: Request):
        authorize_control(request)
        from agenthub_worker.client import AgentHubClient
        from agenthub_worker.runtime_events import RuntimeEventOutbox, RuntimeEventPublisher
        from agenthub_worker.work_preparation import execute_work_preparation
        client = AgentHubClient(origin, WORKER, state['worker_token'])
        client.runtime_event_state_dir = directory / 'runtime-outbox'
        outbox = RuntimeEventOutbox(client.runtime_event_state_dir)
        publisher = RuntimeEventPublisher(client, outbox, worker_id=WORKER)
        client.prepare_runtime = publisher.prepare
        try:
            job = client.claim_job()
            assert job and job['kind'] == 'workspace_prepare' and job['target_session_id'] == PRIMARY
            report = execute_work_preparation(job, client, (directory / 'workspace',))
            client.complete_job(job['job_id'], report)
            return {'job_id': job['job_id'], 'synthetic_workspace': True, 'real_preparation_handler': True}
        finally:
            outbox.close(); client.close()

    @app.post('/__acceptance__/delivery')
    def delivery(request: Request, payload: dict):
        authorize_control(request)
        with app.state.SessionLocal() as db:
            run = db.get(WorkRun, payload['run_id']); head = db.get(WorkTaskHead, run.task_head_id)
            assert run.space_id == state['space_id']
            step = db.scalar(select(WorkStep).where(WorkStep.run_id == run.run_id))
            runtime = db.scalar(select(RuntimeInstance).join(RuntimeConversation,
                RuntimeConversation.conversation_id == RuntimeInstance.conversation_id).where(RuntimeConversation.compat_session_id == PRIMARY))
            assert runtime is not None
            step.execution_state = 'succeeded'; step.version += 1
            head.execution_state = 'succeeded'; head.attention_state = 'review_required'
            report = '# Synthetic browser report\n\nBROWSER_EVIDENCE_MARKER: checked. This report is seeded; no model execution is claimed.'
            artifact = AgentArtifact(space_id=run.space_id, task_id=run.task_id, title='Synthetic report evidence',
                content_markdown=report, mime_type='text/markdown', created_by='agent')
            db.add(artifact); db.flush()
            db.add(WorkArtifactEvidence(space_id=run.space_id, artifact_id=artifact.artifact_id,
                task_head_id=head.task_head_id, run_id=run.run_id, step_id=step.step_id,
                runtime_id=runtime.runtime_id, runtime_generation=runtime.generation, content_kind='report', source_kind='inline',
                mime_type='text/markdown', byte_size=len(report.encode()), sha256=hashlib.sha256(report.encode()).hexdigest(),
                captured_at=utcnow(), hash_verified_at_creation=True, criterion_snapshot_digest=run.criterion_snapshot_digest,
                criterion_keys_json='["criterion-1"]'))
            db.commit()
        return {'synthetic_report': True}

    @app.get('/__acceptance__/state')
    def inspect_state(request: Request):
        authorize_control(request)
        with app.state.SessionLocal() as db:
            deleted = list(db.scalars(select(SessionPrivacyTombstone.session_id).where(SessionPrivacyTombstone.space_id == state['space_id'])))
            return {'voice_jobs': db.query(Job).filter(Job.kind == 'session_input').count(),
                'deleted_sessions': deleted,
                'sessions': [item.session_id for item in db.query(AgentSession).filter(AgentSession.space_id == state['space_id']) if item.session_id not in deleted]}

    @app.get('/__acceptance__/callback')
    def callback():
        return HTMLResponse('<!doctype html><html><title>Synthetic callback</title><body>Authorization returned to the synthetic application.</body></html>')

    app.mount('/', StaticFiles(directory=ROOT / 'apps/web/dist', html=True), name='browser-built-web')
    server = uvicorn.Server(uvicorn.Config(app, log_level='warning', access_log=False, log_config=None))
    thread = threading.Thread(target=lambda: server.run(sockets=[bound]), daemon=True)
    thread.start()
    deadline = time.monotonic() + 45
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError('Disposable API did not start')
        time.sleep(.05)
    save(directory / 'ready.json', {'origin': origin, 'pid': os.getpid(), 'voice': 'synthetic', 'database': 'disposable'})
    try:
        while thread.is_alive() and not (directory / 'stop').exists():
            time.sleep(.2)
    finally:
        server.should_exit = True; thread.join(15); bound.close(); app.state.db_engine.dispose()


@contextmanager
def child_server(args, directory, control_token):
    api_python = Path(args.api_python).resolve()
    if not api_python.is_file():
        raise FileNotFoundError(f'Project Python missing: {api_python}')
    env = {key: value for key, value in os.environ.items() if not key.startswith('AGENTHUB_') and key not in {'OPENAI_API_KEY', 'ANTHROPIC_API_KEY'}}
    with (directory / 'api.log').open('w', encoding='utf-8') as log:
        process = subprocess.Popen([str(api_python), '-u', str(Path(__file__).resolve()), '--serve-child', '--directory', str(directory),
            '--control-token', control_token], cwd=directory, env=env, stdout=log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        try:
            deadline = time.monotonic() + 60
            while not (directory / 'ready.json').is_file():
                if process.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError('Disposable API failed; inspect the owned api.log')
                time.sleep(.1)
            yield json.loads((directory / 'ready.json').read_text())['origin']
        finally:
            (directory / 'stop').touch()
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.terminate(); process.wait(timeout=10)


def run_browser(args, directory, control_token):
    from playwright.sync_api import sync_playwright, expect
    stages = []
    report = {'schema': 'agenthub.browser-acceptance.v1', 'status': 'starting', 'stages': stages,
        'voice_provider': 'synthetic ASR and planner', 'work_execution': 'synthetic terminal report',
        'workspace_preparation': 'real Worker handler on owned synthetic Git', 'existing_chrome_used': False}
    page = None
    def stage(name):
        stages.append({'name': name, 'status': 'passed', 'at': datetime.now(timezone.utc).isoformat()})
        save(directory / 'result.json', report); print(name, flush=True)
        if page:
            page.screenshot(path=str(directory / f'{len(stages):02}-{name}.png'), full_page=True)
    with child_server(args, directory, control_token) as origin, sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=not args.headed, args=['--use-fake-device-for-media-stream',
            '--use-fake-ui-for-media-stream', '--autoplay-policy=no-user-gesture-required'])
        api = playwright.request.new_context(base_url=origin)
        headers = {}
        def request(method, path, body=None, *, wanted=200, extra=None):
            response = api.fetch(path, method=method, data=body, headers={**headers, **(extra or {})})
            assert response.status == wanted, f'{method} {path}: {response.status} {response.text()[:500]}'
            return response.json()
        def control(path, body=None):
            return request('POST' if body is not None or path == 'prepare' else 'GET', '/__acceptance__/' + path, body,
                extra={'Authorization': 'Bearer ' + control_token})
        def mcp_sdk_probe(access_token, project_id, mode):
            payload = {'url': origin + '/mcp', 'access_token': access_token,
                'expected_project_ids': [project_id], 'expect': mode}
            if mode == 'authorized':
                payload['deny_submit_project_id'] = project_id
            try:
                completed = subprocess.run([str(Path(args.api_python).resolve()), '-u',
                    str(Path(__file__).with_name('mcp-sdk-probe.py'))],
                    input=json.dumps(payload), capture_output=True, text=True, encoding='utf-8', timeout=60,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            except subprocess.TimeoutExpired:
                raise AssertionError('Official MCP SDK probe timed out') from None
            # Only the probe's deliberately restricted result is retained. Never
            # log stdin, raw stdout/stderr, token-bearing headers or exception text.
            try:
                result = json.loads(completed.stdout)
            except (TypeError, ValueError):
                raise AssertionError('Official MCP SDK probe returned an invalid result') from None
            assert isinstance(result, dict), 'Official MCP SDK probe returned an invalid result'
            if completed.returncode != 0 or result.get('status') != 'passed':
                code = result.get('code', 'UNKNOWN')
                code = code if isinstance(code, str) and re.fullmatch(r'[A-Z_]{1,80}', code) else 'INVALID_RESULT'
                raise AssertionError(f'Official MCP SDK {mode} probe failed: {code}')
            assert result.get('schema') == 'agenthub.mcp-sdk-probe.v1' and result.get('mode') == mode
            assert result.get('sdk_version') == '1.30.0'
            checks = result.get('checks')
            expected = ({'initialize', 'list_tools', 'call_list_projects', 'exact_project_scope',
                'project_count', 'submit_without_consent_denied'} if mode == 'authorized' else
                {'sdk_initialize_rejected', 'http_status', 'bearer_challenge', 'tool_execution_reached'})
            assert isinstance(checks, dict) and set(checks) == expected
            assert all(type(value) in (bool, int) for value in checks.values())
            safe_result = {'schema': result['schema'], 'mode': mode, 'status': 'passed',
                'sdk_version': result['sdk_version'], 'checks': checks}
            if mode == 'authorized':
                protocol = result.get('protocol_version')
                assert isinstance(protocol, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', protocol)
                assert checks['project_count'] == 1 and all(value is True for key, value in checks.items() if key != 'project_count')
                safe_result['protocol_version'] = protocol
            else:
                assert checks == {'sdk_initialize_rejected': True, 'http_status': 401,
                    'bearer_challenge': True, 'tool_execution_reached': False}
            report.setdefault('official_mcp_sdk', {})[mode] = safe_result
        contexts = []
        def context(viewport=None):
            result = browser.new_context(viewport=viewport or {'width': 1440, 'height': 1000}, locale='en-US',
                permissions=['microphone'], reduced_motion='reduce')
            result.add_init_script("localStorage.setItem('agenthub.locale','en-US'); localStorage.setItem('agenthub.voiceInteractionMode','assistant'); localStorage.setItem('agenthub.voiceInputMode','standard'); if(window.speechSynthesis) window.speechSynthesis.speak=()=>{};")
            result.route('**/*', lambda route: route.continue_() if urlsplit(route.request.url).netloc == urlsplit(origin).netloc or route.request.url.startswith(('data:', 'blob:')) else route.abort())
            result.tracing.start(screenshots=True, snapshots=True, sources=False)
            contexts.append(result); return result
        def login(target, email=OWNER_EMAIL):
            target.get_by_label('Email', exact=True).fill(email)
            target.get_by_label('Password', exact=True).fill(PASSWORD)
            target.get_by_role('button', name='Sign in', exact=True).click()
            target.locator('.login-panel').wait_for(state='hidden')
        def top(name):
            return page.locator('.topbar').get_by_role('button', name=name, exact=True)
        def choose(select, value):
            expect(select).to_be_enabled()
            # Native select_option dispatches change even for the current value;
            # these forms reset dependent selection when their parent changes.
            if select.input_value() != value:
                select.select_option(value)
            expect(select).to_have_value(value)
        def enable_privacy_toggle(toggle, path, *, allow_model_send):
            expect(toggle).not_to_be_checked()
            # Privacy controls display server-confirmed state, not an optimistic
            # checkbox value. Click, validate the write, then await the readback.
            with page.expect_response(lambda response: urlsplit(response.url).path == path and response.request.method == 'PUT') as saved:
                toggle.click()
            assert saved.value.status == 200, saved.value.text()
            assert saved.value.json()['allow_model_send'] is allow_model_send
            expect(toggle).to_be_checked()
            expect(toggle).to_be_enabled()
        def session(title):
            top('Sessions').click()
            page.locator('.session-row').filter(has_text=title).first.click()
        def work():
            top('Work').click()
            page.locator('.work-os-work-card').filter(has_text=WORK_TITLE).click()
            page.get_by_role('tab', name='Evidence', exact=True).click()
        def voice_preview():
            with page.expect_response(lambda response: response.url.endswith('/api/voice-actions/v1/previews') and response.request.method == 'POST') as prepared:
                # The existing composer labels are Chinese in every UI locale.
                page.get_by_role('button', name='语音', exact=True).click()
                page.wait_for_timeout(900)  # synthetic microphone yields a non-empty MediaRecorder chunk
                with page.expect_response(lambda response: response.url.endswith('/api/voice/transcribe') and response.request.method == 'POST') as transcribed:
                    page.get_by_role('button', name='停止', exact=True).click()
                assert transcribed.value.status == 200, transcribed.value.text()
                transcript = transcribed.value.json()
                assert transcript['text'] == 'Send the synthetic browser instruction'
                diagnostics = transcript['diagnostics']
                assert diagnostics['input_bytes'] > 0 and diagnostics['chunk_count'] > 0
                report.setdefault('recorded_audio', []).append({key: diagnostics[key]
                    for key in ('input_format', 'input_bytes', 'duration_ms', 'chunk_count')})
            response = prepared.value
            assert response.status == 200, response.text()
            expect(page.get_by_role('dialog', name='Confirm voice action')).to_be_visible()
            return response.json()
        try:
            auth = request('POST', '/api/auth/bootstrap', {'bootstrap_token': control_token, 'email': OWNER_EMAIL, 'password': PASSWORD})
            headers.update({'X-CSRF-Token': auth['csrf_token'], 'X-AgentHub-Space': auth['space']['space_id']})
            worker = request('POST', '/api/workers/register', {'worker_id': WORKER, 'machine_name': 'Synthetic browser machine',
                'os': 'windows', 'reachable_backends': ['codex'], 'workspace_roots': [str(directory / 'workspace')], 'capabilities': {}},
                extra={'Authorization': 'Bearer ' + control_token})
            fixture = control('seed', {'space_id': auth['space']['space_id'], 'user_id': auth['user']['id'], 'worker_token': worker['worker_token']})
            # Authenticated preferences replace localStorage on login and each
            # Space switch. Seed both synthetic Spaces through the real API.
            for space_id in (fixture['space_id'], fixture['other_space_id']):
                preferences = request('PATCH', '/api/settings/preferences', {'locale': 'en-US'},
                    extra={'X-AgentHub-Space': space_id})
                assert preferences['preferences']['locale'] == 'en-US'
            project = request('POST', '/api/work-graph/v2/projects', {'mutation_id': 'browser-project', 'name': PROJECT_NAME})
            project_id = project['project_id']
            desktop = context(); page = desktop.new_page(); page.set_default_timeout(20000)
            errors = []; page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(origin); login(page)
            expect(top('Privacy settings')).to_be_visible()
            stage('desktop-login')

            page.get_by_label('Switch space', exact=True).click()
            page.get_by_label('Current space', exact=True).select_option(fixture['other_space_id'])
            expect(page.get_by_label('Switch space', exact=True)).to_have_text('Browser Beta')
            assert 'Synthetic voice primary' not in page.locator('body').inner_text()
            page.get_by_label('Switch space', exact=True).click()
            page.get_by_label('Current space', exact=True).select_option(fixture['space_id'])
            expect(page.get_by_label('Switch space', exact=True)).to_have_text('Browser Alpha')
            stage('space-switch-isolation')

            top('Work').click()
            page.get_by_role('button', name='Member resource access', exact=True).click()
            access = page.get_by_role('region', name='Member resource access', exact=True)
            # These labels wrap their selects, so Playwright's label text also
            # includes option text. Match the fixed label prefix, within its panel.
            choose(access.get_by_label(re.compile(r'^Resource type')), 'worker')
            choose(access.get_by_label(re.compile(r'^Resource(?! type)')), WORKER)
            access.get_by_role('button', name='Add member access', exact=True).click()
            form = access.get_by_role('form', name='Confirm member access', exact=True)
            choose(form.get_by_label(re.compile(r'^Member')), fixture['member_id'])
            form.get_by_role('checkbox', name='Read sessions', exact=True).check()
            form.get_by_role('checkbox', name='Grant these permissions to the selected member for this resource.', exact=True).check()
            form.get_by_role('button', name='Confirm access', exact=True).click()
            member_card = access.get_by_role('article', name=MEMBER_EMAIL, exact=True)
            expect(member_card.get_by_text('Access granted', exact=True)).to_be_visible()
            member_api = playwright.request.new_context(base_url=origin)
            member_login = member_api.post('/api/auth/login', data={'email': MEMBER_EMAIL, 'password': PASSWORD}).json()
            member_headers = {'X-CSRF-Token': member_login['csrf_token'], 'X-AgentHub-Space': fixture['space_id']}
            visible = member_api.get('/api/workers', headers=member_headers).json()
            assert 'browser-hidden-worker' not in json.dumps(visible)
            assert WORKER in json.dumps(visible)
            assert member_api.get('/api/resource-access/v1/catalog', headers=member_headers).status == 403
            member_card.get_by_role('button', name='Revoke access', exact=True).click()
            member_card.get_by_role('button', name='Confirm revocation', exact=True).click()
            expect(member_card.get_by_text('Revoked', exact=True)).to_be_visible()
            assert WORKER not in json.dumps(member_api.get('/api/workers', headers=member_headers).json())
            member_api.dispose()
            stage('resource-grant-revoke-and-member-isolation')

            page.get_by_role('button', name='Execution environments', exact=True).click()
            environment = page.get_by_role('region', name='Execution environments', exact=True)
            choose(environment.get_by_label(re.compile(r'^Project')), project_id)
            choose(environment.get_by_label(re.compile(r'^Execution session')), PRIMARY)
            with page.expect_response(lambda response: response.url.endswith('/execution-environments/prepare') and response.request.method == 'POST') as preparing:
                environment.get_by_role('button', name='Prepare environment', exact=True).click()
            assert preparing.value.status == 200, preparing.value.text()
            expect(environment.get_by_text('Waiting for Worker', exact=True)).to_be_visible()
            control('prepare')
            environment.get_by_role('button', name='Refresh environments', exact=True).click()
            expect(environment.get_by_text('Environment ready', exact=True)).to_be_visible()
            stage('execution-environment-prepared')

            project = next(item for item in request('GET', '/api/work-graph/v2/projects')['items'] if item['project_id'] == project_id)
            task = request('POST', '/api/work-graph/v2/tasks', {'mutation_id': 'browser-task', 'project_id': project_id,
                'expected_version': project['graph_version'], 'title': WORK_TITLE, 'brief_markdown': 'Synthetic browser evidence review.',
                'acceptance_criteria': ['The report contains BROWSER_EVIDENCE_MARKER.']})
            run = request('POST', f"/api/work-graph/v2/tasks/{task['task_head_id']}/execution-plan", {'mutation_id': 'browser-plan',
                'expected_task_version': task['version'], 'steps': [{'key': 'report', 'kind': 'research', 'title': 'Synthetic report step',
                    'objective_markdown': 'Synthetic report seed for browser review.', 'required_capabilities': ['read'],
                    'authority_ceiling': 'read_workspace', 'depends_on': []}]})
            control('delivery', {'run_id': run['run_id']})
            page.reload(); work()
            page.get_by_role('button', name=re.compile('Synthetic report evidence')).click()
            expect(page.get_by_label('Evidence content', exact=True)).to_contain_text('BROWSER_EVIDENCE_MARKER')
            intercepted = []
            def lost_reply(route):
                response = route.fetch()
                assert response.status == 200
                intercepted.append(route.request.post_data_json)
                route.abort('failed')
            page.route('**/api/work-graph/v2/evidence/*/verify', lost_reply)
            page.get_by_role('button', name='Verify criterion', exact=True).click()
            expect(page.get_by_role('button', name='Retry same action', exact=True)).to_be_visible()
            assert len(intercepted) == 1
            markers = page.evaluate("JSON.parse(sessionStorage.getItem('agenthub.work-mutations.v1'))")
            assert len(markers) == 1 and not any(key in markers[0] for key in ('body', 'csrfToken', 'note_markdown'))
            page.unroute('**/api/work-graph/v2/evidence/*/verify', lost_reply)
            page.reload()
            page.wait_for_function("!sessionStorage.getItem('agenthub.work-mutations.v1')")
            assert len(intercepted) == 1
            stage('unknown-response-reload-recovers-without-replay')
            work()
            page.get_by_role('button', name='Submit delivery', exact=True).click()
            expect(page.get_by_role('button', name='Accept delivery', exact=True)).to_be_enabled()
            page.get_by_role('button', name='Accept delivery', exact=True).click()
            expect(page.get_by_text('Delivery accepted.', exact=True)).to_be_visible()
            final = request('GET', f"/api/work-graph/v2/tasks/{task['task_head_id']}")
            assert final['task']['review_state'] == 'accepted'
            stage('evidence-proposal-and-human-acceptance')

            session('Synthetic voice primary')
            first = voice_preview()
            assert control('state')['voice_jobs'] == 0
            page.get_by_role('dialog', name='Confirm voice action').get_by_role('button', name='Close', exact=True).click()
            with page.expect_response(lambda response: '/api/voice-actions/v1/contexts/' in response.url and response.url.endswith('/invalidate')) as invalidated:
                session('Synthetic voice secondary')
            assert invalidated.value.status == 200
            stale = request('POST', f"/api/voice-actions/v1/previews/{first['preview_id']}/commit", {
                'mutation_id': 'browser-old-voice', 'context_id': first['context_id'], 'target_revision': first['target_revision'],
                'confirmation_token': first['confirmation_token']}, wanted=409)
            assert stale['detail']['code'] in {'VOICE_TARGET_CHANGED', 'VOICE_PREVIEW_STALE'}
            assert control('state')['voice_jobs'] == 0
            session('Synthetic voice primary'); voice_preview()
            page.get_by_role('button', name='Confirm and submit', exact=True).click()
            expect(page.get_by_role('dialog', name='Confirm voice action')).not_to_be_visible()
            assert control('state')['voice_jobs'] == 1
            stage('synthetic-voice-preview-target-fence-and-explicit-commit')

            top('External connections').click()
            panel = page.get_by_role('dialog', name='External connections')
            panel.get_by_label('Application name', exact=True).fill('Synthetic OAuth desktop')
            callback = origin + '/__acceptance__/callback'
            panel.get_by_label('Callback URLs, one per line', exact=True).fill(callback)
            for label in ('View authorized projects', 'Read tasks and reports delegated by this connection', 'Create and dispatch a read-only task'):
                panel.get_by_role('checkbox', name=label, exact=True).check()
            panel.get_by_role('checkbox', name='I checked the application, callbacks and permitted actions', exact=True).check()
            panel.get_by_role('button', name='Confirm application registration', exact=True).click()
            expect(panel.get_by_label('Client ID', exact=True)).to_be_visible()
            client_id = panel.get_by_label('Client ID', exact=True).input_value()
            panel.get_by_role('button', name='Close', exact=True).click()
            verifier = secrets.token_urlsafe(48)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
            oauth_context = context(); oauth_page = oauth_context.new_page(); oauth_page.set_default_timeout(20000)
            oauth_url = origin + '/oauth/authorize?' + urlencode({'client_id': client_id, 'response_type': 'code',
                'redirect_uri': callback, 'resource': origin + '/mcp', 'scope': 'agenthub:connect offline_access',
                'state': 'synthetic-browser-state', 'code_challenge': challenge, 'code_challenge_method': 'S256'})
            oauth_page.goto(oauth_url)
            assert 'oauth_authorize=' in oauth_page.url
            login(oauth_page)
            # The server-rendered consent page currently has fixed Chinese copy.
            expect(oauth_page.get_by_role('heading', name='授权连接')).to_be_visible()
            assert oauth_page.locator('input[type=checkbox]:checked').count() == 0
            choices = oauth_page.locator(f'input[data-project="{project_id}"]')
            assert choices.count() >= 2
            for action in ('project:read', 'task:read'):
                oauth_page.locator(f'input[data-project="{project_id}"][value="{action}"]').check()
            oauth_page.get_by_role('button', name='允许所选操作', exact=True).click()
            oauth_page.wait_for_url('**/__acceptance__/callback?**')
            params = parse_qs(urlsplit(oauth_page.url).query)
            assert params['state'] == ['synthetic-browser-state']
            token_response = api.post('/oauth/token', form={'client_id': client_id, 'grant_type': 'authorization_code', 'code': params['code'][0],
                'code_verifier': verifier, 'redirect_uri': callback, 'resource': origin + '/mcp'})
            assert token_response.status == 200, token_response.text()
            token = token_response.json()
            assert token.get('access_token') and token.get('refresh_token')
            mcp_sdk_probe(token['access_token'], project_id, 'authorized')
            stage('official-mcp-sdk-authorized-and-consent-scope')
            top('External connections').click()
            panel = page.get_by_role('dialog', name='External connections')
            panel.get_by_role('button', name='Revoke connection', exact=True).click()
            panel.get_by_role('button', name='Confirm revocation', exact=True).click()
            expect(panel.get_by_text('Revoked', exact=True)).to_be_visible()
            mcp_sdk_probe(token['access_token'], project_id, 'revoked')
            denied = api.post('/oauth/token', form={'client_id': client_id, 'grant_type': 'refresh_token',
                'refresh_token': token['refresh_token'], 'resource': origin + '/mcp'})
            assert denied.status == 400
            panel.get_by_role('button', name='Close', exact=True).click()
            stage('external-client-login-resume-consent-token-and-revocation')

            session('Synthetic deletable session')
            top('Privacy settings').click()
            panel = page.get_by_role('dialog', name='Privacy settings')
            allow = panel.get_by_role('checkbox', name='Allow my voice assistant to use session history', exact=True)
            enable_privacy_toggle(allow, '/api/privacy/v1/model-context/user', allow_model_send=True)
            project_toggle = panel.get_by_role('checkbox', name=PROJECT_NAME, exact=True)
            enable_privacy_toggle(project_toggle, f'/api/privacy/v1/model-context/projects/{project_id}', allow_model_send=True)
            exclusion = panel.get_by_role('checkbox', name='Synthetic deletable session', exact=True)
            enable_privacy_toggle(exclusion, f'/api/privacy/v1/model-context/sessions/{DELETABLE}', allow_model_send=False)
            policy = request('GET', '/api/privacy/v1/model-context')
            assert policy['user']['allow_model_send']
            assert next(item for item in policy['projects'] if item['project_id'] == project_id)['allow_model_send']
            assert not next(item for item in policy['sessions'] if item['session_id'] == DELETABLE)['allow_model_send']
            panel.get_by_role('button', name='Delete this session’s server content…', exact=True).click()
            panel.get_by_role('checkbox', name='I understand the server content will be permanently deleted and cannot be restored', exact=True).check()
            panel.get_by_role('button', name='Confirm permanent deletion', exact=True).click()
            expect(panel.get_by_role('checkbox', name='Synthetic deletable session', exact=True)).not_to_be_visible()
            assert DELETABLE not in control('state')['sessions']
            assert DELETABLE in control('state')['deleted_sessions']
            assert DELETABLE not in json.dumps(request('GET', '/api/sessions'))
            panel.get_by_role('button', name='Close', exact=True).click()
            stage('privacy-opt-in-exclusion-and-server-content-deletion')

            mobile = context({'width': 390, 'height': 844}); mobile_page = mobile.new_page(); mobile_page.set_default_timeout(20000)
            mobile_page.goto(origin); login(mobile_page)
            mobile_page.get_by_role('button', name='Switch workspace', exact=True).click()
            mobile_page.get_by_role('menuitem', name=re.compile('^Privacy settings')).click()
            mobile_panel = mobile_page.get_by_role('dialog', name='Privacy settings')
            expect(mobile_panel).to_be_visible()
            rect = mobile_panel.bounding_box()
            assert rect and rect['x'] >= 0 and rect['x'] + rect['width'] <= 391
            mobile_page.screenshot(path=str(directory / 'mobile-privacy.png'), full_page=True)
            mobile_panel.get_by_role('button', name='Close', exact=True).click()
            mobile_page.get_by_role('button', name='Switch workspace', exact=True).click()
            mobile_page.get_by_role('menuitem', name=re.compile('^External connections')).click()
            expect(mobile_page.get_by_role('dialog', name='External connections')).to_be_visible()
            mobile_page.screenshot(path=str(directory / 'mobile-connections.png'), full_page=True)
            stage('mobile-viewport-privacy-and-connections')
            assert not errors, f'Uncaught browser errors: {errors}'
            report.update(status='passed', browser_errors=errors)
        except BaseException as error:
            report.update(status='failed', error_type=type(error).__name__, error=str(error)[:2200])
            if page:
                try:
                    page.screenshot(path=str(directory / 'failure.png'), full_page=True)
                except Exception:
                    pass
            raise
        finally:
            save(directory / 'result.json', report)
            for index, item in enumerate(contexts):
                item.tracing.stop(path=str(directory / f'browser-{index}.zip')); item.close()
            api.dispose(); browser.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-browser', action='store_true')
    parser.add_argument('--headed', action='store_true', help='Opt-in visible test browser; no existing profile')
    parser.add_argument('--api-python', default=str(ROOT / '.venv/Scripts/python.exe'))
    parser.add_argument('--serve-child', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--directory', help=argparse.SUPPRESS)
    parser.add_argument('--control-token', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.serve_child:
        serve_child(args); return
    if not args.run_browser:
        parser.error('Prepared only. Pass --run-browser when the serial validation slot is available.')
    if not (ROOT / 'apps/web/dist/index.html').is_file():
        raise FileNotFoundError('Build apps/web first; this harness tests the actual built React site')
    TEMP_ROOT.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='run-', dir=TEMP_ROOT)).resolve()
    save(directory / 'owner.json', {'schema': 'agenthub.browser-owner.v1', 'created_at': datetime.now(timezone.utc).isoformat(), 'synthetic_only': True})
    workspace = directory / 'workspace'; workspace.mkdir()
    (workspace / 'marker.txt').write_text('SYNTHETIC_BROWSER_WORKSPACE\n', encoding='utf-8')
    git(workspace, 'init'); git(workspace, 'add', 'marker.txt')
    git(workspace, '-c', 'user.name=Browser Acceptance', '-c', 'user.email=browser@example.invalid', 'commit', '-m', 'Synthetic browser workspace')
    git(workspace, 'remote', 'add', 'origin', 'https://example.invalid/agenthub/browser-synthetic.git')
    print(str(directory), flush=True)
    run_browser(args, directory, secrets.token_urlsafe(32))
    print(str(directory / 'result.json'), flush=True)


if __name__ == '__main__':
    main()
