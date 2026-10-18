"""Opt-in real Windows API/Worker to disposable GCP Linux Worker acceptance.

Prepares a fresh SQLite API on loopback, synthetic accounts/repositories/files,
and uses SSH reverse forwarding. No pytest fixtures, model calls, production
accounts, existing sessions, or cloud-resource mutations. The companion accepts
its temporary Worker credential over SSH stdin only. Parent owns VM cleanup.

python -u scripts/acceptance/cross-machine-acceptance.py --run-cross-machine \
  --ssh-config /path/to/dedicated/ssh_config \
  --remote-cgroup-root /sys/fs/cgroup/agenthub-acceptance-<id> --remote-sudo-worker
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shlex
import site
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile


ROOT = Path(__file__).resolve().parents[2]
TEMP_ROOT = Path('E:/Work/tmp').resolve()
REMOTE_BASE = '/home/agenthubtest/acceptance'
FLAGS = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
for source in (ROOT / 'apps/api', ROOT / 'packages/protocol', ROOT / 'workers/shared'):
    sys.path.insert(0, str(source))
if (ROOT / '.deps').is_dir():
    site.addsitedir(str(ROOT / '.deps'))


def safe_error(error):
    return re.sub(r'([?&](?:signature|token)=)[^&\s]+', r'\1[redacted]', str(error))[:1600]


def save_json(path, value):
    pending = path.with_suffix(path.suffix + '.tmp')
    pending.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    pending.replace(path)


def command(arguments, *, timeout=90, input_text=None):
    result = subprocess.run(arguments, input=input_text, capture_output=True, text=True, encoding='utf-8',
        timeout=timeout, creationflags=FLAGS)
    if result.returncode:
        raise RuntimeError('Acceptance command failed: ' + safe_error(result.stderr))
    return result.stdout.strip()


def git(root, *args):
    return command(['git', '-c', 'core.hooksPath=', '-c', 'commit.gpgsign=false', '-c', 'core.fsmonitor=false',
                    '-C', str(root), *args], timeout=40)


@contextmanager
def loopback_api(app):
    import uvicorn
    bound = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    bound.bind(('127.0.0.1', 0))
    bound.listen(128)
    port = bound.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port,
        log_level='warning', access_log=False, log_config=None))
    thread = threading.Thread(target=lambda: server.run(sockets=[bound]), daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    try:
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError('Disposable API did not start')
            time.sleep(.05)
        yield f'http://127.0.0.1:{port}', port
    finally:
        server.should_exit = True
        thread.join(15)
        bound.close()
        if thread.is_alive():
            raise RuntimeError('Disposable API did not stop')


def ssh(args, remote_arguments, *, timeout=90):
    remote_command = shlex.join([str(item) for item in remote_arguments])
    return command(['ssh', '-T', '-F', str(Path(args.ssh_config).resolve()), args.ssh_alias, remote_command], timeout=timeout)


def prepare(directory, args):
    repository = directory / 'windows' / 'base' / 'repo'
    source = directory / 'windows' / 'repo'
    files = directory / 'windows' / 'files'
    repository.mkdir(parents=True)
    files.mkdir()
    (repository / 'README.md').write_text('synthetic base\n', encoding='utf-8')
    (files / 'marker.txt').write_text('windows-initial\n', encoding='utf-8')
    git(repository, 'init')
    git(repository, 'add', 'README.md')
    git(repository, '-c', 'user.name=AgentHub Acceptance', '-c', 'user.email=acceptance@example.invalid',
        'commit', '-m', 'Synthetic base')
    remote_url = f'https://example.invalid/synthetic/{directory.name}.git'
    git(repository, 'remote', 'add', 'origin', remote_url)
    bundle = directory / 'seed.bundle'
    git(repository, 'bundle', 'create', str(bundle), '--all')
    base_commit = git(repository, 'rev-parse', 'HEAD')
    # Snapshot capture accepts only a detached linked worktree. Preserve a
    # separate original checkout, just as on the receiving Linux machine.
    git(repository, 'worktree', 'add', '--detach', str(source), base_commit)
    assert (source / '.git').is_file() and git(source, 'branch', '--show-current') == ''
    remote_root = f'{REMOTE_BASE}/{directory.name}'
    archive = directory / 'worker-source.zip'
    transferred = []
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as output:
        for base in (ROOT / 'workers/shared/agenthub_worker', ROOT / 'packages/protocol/agenthub_protocol'):
            for path in sorted(base.rglob('*.py')):
                if path.is_symlink():
                    raise ValueError('Source whitelist contains a symlink')
                name = path.relative_to(ROOT).as_posix()
                output.write(path, name)
                transferred.append({'path': name, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
        for path, name in ((ROOT / 'workers/requirements.txt', 'requirements.txt'),
            (Path(__file__).with_name('cross-machine-companion.py'), 'companion.py'),
            (Path(__file__).with_name('linux-containment-probe.py'), 'linux-containment-probe.py'), (bundle, 'seed.bundle')):
            output.write(path, name)
            transferred.append({'path': name, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
    save_json(directory / 'transfer-manifest.json', {'files': transferred, 'archive_sha256': hashlib.sha256(archive.read_bytes()).hexdigest()})
    # Refuse reuse. All remote writes remain in the new, explicitly named child.
    ssh(args, ['python3', '-c', 'from pathlib import Path; import sys; Path(sys.argv[1]).mkdir(parents=True)', remote_root])
    command(['scp', '-F', str(Path(args.ssh_config).resolve()), str(archive),
             f'{args.ssh_alias}:{remote_root}/worker-source.zip'])
    unpack = """from pathlib import Path
import sys,zipfile
root=Path(sys.argv[1]).resolve()
with zipfile.ZipFile(root/'worker-source.zip') as archive:
 for item in archive.infolist():
  target=(root/item.filename).resolve()
  if not target.is_relative_to(root) or (item.external_attr >> 16) & 0o170000 == 0o120000: raise ValueError('Unsafe source archive')
 archive.extractall(root)
"""
    ssh(args, ['python3', '-c', unpack, remote_root])
    ssh(args, ['python3', '-m', 'venv', f'{remote_root}/venv'])
    ssh(args, [f'{remote_root}/venv/bin/python', '-m', 'pip', 'install', '--disable-pip-version-check',
               '-q', '-r', f'{remote_root}/requirements.txt'], timeout=240)
    remote = json.loads(ssh(args, [f'{remote_root}/venv/bin/python', f'{remote_root}/companion.py',
        'setup', '--root', remote_root, '--remote-url', remote_url]))
    if remote['base_commit'] != base_commit:
        raise AssertionError('Cross-machine Git seed identity changed')
    return source, files, remote


class RemoteWorker:
    def __init__(self, args, directory, remote, port, config):
        self._responses = queue.Queue()
        self._stderr = (directory / 'linux-worker.stderr.log').open('w', encoding='utf-8')
        worker_command = [f"{remote['root']}/venv/bin/python", '-u', f"{remote['root']}/companion.py", 'worker', '--root', remote['root']]
        if args.remote_sudo_worker:
            worker_command.append('--bootstrap-sudo-worker')
        worker_command = ['env', f'AGENTHUB_WORK_EXECUTION_CGROUP_ROOT={args.remote_cgroup_root}', *worker_command]
        if args.remote_sudo_worker:
            worker_command = ['sudo', '-n', '--', *worker_command]
        argv = ['ssh', '-T', '-F', str(Path(args.ssh_config).resolve()),
            '-o', 'ExitOnForwardFailure=yes', '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=2',
            '-R', f'127.0.0.1:{args.remote_port}:127.0.0.1:{port}', args.ssh_alias,
            shlex.join(worker_command)]
        self.process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._stderr,
            text=True, encoding='utf-8', bufsize=1, creationflags=FLAGS)
        threading.Thread(target=self._read, daemon=True).start()
        self.process.stdin.write(json.dumps(config) + '\n')
        self.process.stdin.flush()
        try:
            ready = self._responses.get(timeout=60)
            if ready.get('id') != 'ready' or not ready.get('ok') or ready.get('platform') != 'linux':
                raise RuntimeError('Real Linux Worker failed to start: ' + safe_error(ready))
        except BaseException:
            self.process.terminate()
            self.process.wait(timeout=15)
            self._stderr.close()
            raise

    def _read(self):
        for line in self.process.stdout:
            try:
                self._responses.put(json.loads(line))
            except ValueError:
                self._responses.put({'ok': False, 'error': 'Unexpected remote stdout'})
        self._responses.put({'ok': False, 'error': 'Remote SSH connection closed'})

    def call(self, action, timeout=45):
        request_id = uuid.uuid4().hex
        self.process.stdin.write(json.dumps({'id': request_id, 'action': action}) + '\n')
        self.process.stdin.flush()
        result = self._responses.get(timeout=timeout)
        if result.get('id') != request_id or not result.get('ok'):
            raise RuntimeError('Remote companion failed: ' + safe_error(result))
        return result['result']

    def close(self):
        try:
            if self.process.poll() is None:
                self.call('shutdown')
                self.process.stdin.close()
                self.process.wait(timeout=20)
        finally:
            if self.process.poll() is None:
                self.process.terminate()
                self.process.wait(timeout=10)
            self._stderr.close()


def accept(directory, args, source, windows_files, remote):
    import httpx
    from agenthub_worker.client import AgentHubClient
    from agenthub_worker.runtime import WorkerRuntime
    from app.core.config import Settings
    from app.factory import create_app

    result = {'schema': 'agenthub.cross-machine-acceptance.v1', 'status': 'starting',
        'directory': str(directory), 'remote_root': remote['root'], 'checks': {},
        'scope': 'Real HTTP and product Workers; synthetic Git repositories and content; no model execution'}

    def checkpoint(name, value=True):
        result['checks'][name] = value
        save_json(directory / 'acceptance-result.json', result)
        print(name, flush=True)

    bootstrap_token, register_token = uuid.uuid4().hex, uuid.uuid4().hex
    settings = Settings(_env_file=None, database_url=f"sqlite+pysqlite:///{(directory / 'agenthub.db').as_posix()}",
        bootstrap_token=bootstrap_token, worker_registration_token=register_token, cookie_secure=False,
        rate_limit_enabled=False, notification_webhook_url='', expo_push_enabled=False,
        external_mcp_enabled=False, work_graph_enabled=True, work_graph_v2_api_enabled=True,
        work_graph_v2_canonical_writes_enabled=True, orchestration_v1_api_enabled=True,
        orchestration_v1_writes_enabled=True, orchestration_v1_scheduler_enabled=False,
        runtime_fabric_enabled=True, file_transfer_dir=str(directory / 'transfers'))
    app = create_app(settings)
    runtime = remote_worker = None
    try:
        with loopback_api(app) as (url, port), httpx.Client(base_url=url, timeout=40, trust_env=False) as user:
            headers = {}

            def request(method, path, body=None, *, override=None, expected=200, raw=False, content=None):
                response = user.request(method, path, headers=override if override is not None else headers,
                    json=body if content is None else None, content=content)
                if response.status_code != expected:
                    raise RuntimeError(f'{method} {path.split("?")[0]}: expected {expected}, got {response.status_code}: {safe_error(response.text)}')
                return response if raw else response.json()

            auth = request('POST', '/api/auth/bootstrap', {'bootstrap_token': bootstrap_token,
                'email': 'cross-machine@example.com', 'password': 'Synthetic acceptance ' + uuid.uuid4().hex})
            headers.update({'X-CSRF-Token': auth['csrf_token'], 'X-AgentHub-Space': auth['space']['space_id']})
            suffix = uuid.uuid4().hex[:10]
            win_id, linux_id = 'accept-win-' + suffix, 'accept-linux-' + suffix
            sessions = {'windows': 'synthetic-windows-' + suffix, 'linux': 'synthetic-linux-' + suffix,
                        'wrong': 'synthetic-wrong-' + suffix}
            workers = {}
            for worker_id, platform, roots in ((win_id, 'windows', [source.as_posix(), windows_files.as_posix()]),
                (linux_id, 'linux', [remote['isolated'], remote['wrong'], remote['files']])):
                workers[worker_id] = request('POST', '/api/workers/register', {'worker_id': worker_id,
                    'machine_name': 'Synthetic ' + platform, 'os': platform, 'reachable_backends': ['git'],
                    'workspace_roots': roots, 'capabilities': {'git': True, 'file_transfer_v2': True, 'workspace_snapshot_v1': True}},
                    override={'Authorization': 'Bearer ' + register_token})
                request('PATCH', f'/api/workers/{worker_id}/runtime-settings', {
                    'max_concurrent_jobs': 1, 'heartbeat_interval_seconds': 1, 'job_poll_interval_seconds': 1})

            def discovery(key, worker_id, path):
                # A new synthetic provider identity permits repository/runtime preparation.
                # No provider history exists, and no provider turn is executed.
                return {'session_id': sessions[key], 'backend': 'codex', 'worker_id': worker_id,
                    'workspace_root': path, 'project_name': 'repo', 'runtime_session_ref': sessions[key],
                    'status': 'ready', 'title': 'Synthetic cross-machine repository',
                    'namespace': 'default', 'mode': 'handoff_required',
                    'activity_summary': '', 'last_message': '',
                    'controls': {}, 'metadata': {}, 'runtime_metadata': {}}

            windows_client = AgentHubClient(url, win_id, workers[win_id]['worker_token'], mode='public_relay')
            runtime = WorkerRuntime(windows_client, win_id, [source, windows_files],
                lambda: {'git': True, 'file_transfer_v2': True, 'workspace_snapshot_v1': True},
                lambda roots: [discovery('windows', win_id, source.as_posix())], background_jobs=True,
                max_concurrent_jobs=1, heartbeat_interval_seconds=1, job_poll_interval_seconds=1,
                runtime_event_state_dir=directory / 'windows-runtime-outbox')
            runtime.run_once()
            runtime.start_heartbeat_poller()
            runtime.start_job_poller()
            remote_worker = RemoteWorker(args, directory, remote, port, {
                'url': f'http://127.0.0.1:{args.remote_port}', 'worker_id': linux_id,
                'worker_token': workers[linux_id]['worker_token'],
                'roots': [remote['isolated'], remote['wrong'], remote['files']],
                'sessions': [discovery('linux', linux_id, remote['isolated']), discovery('wrong', linux_id, remote['wrong'])]})
            checkpoint('real_windows_linux_workers_online', {'windows': win_id, 'linux': linux_id})

            def wait_job(job_id, status='succeeded', timeout=None):
                deadline = time.monotonic() + (timeout or args.timeout)
                while True:
                    job = request('GET', f'/api/jobs/{job_id}')['job']
                    if job['status'] in ('succeeded', 'failed', 'cancelled'):
                        if job['status'] != status:
                            raise AssertionError(f"Job {job_id} ended {job['status']}: {safe_error(job.get('error_text'))}")
                        return job
                    if time.monotonic() > deadline:
                        raise TimeoutError(f'Job {job_id} did not reach {status}')
                    time.sleep(.2)

            def file_job(action, worker_id, root, **fields):
                queued = request('POST', '/api/workspaces/files/' + action,
                    {'worker_id': worker_id, 'workspace_root': root, **fields})
                return wait_job(queued['job']['job_id'])

            for worker_id, root in ((win_id, windows_files.as_posix()), (linux_id, remote['files'])):
                listing = json.loads(file_job('list', worker_id, root, path='.')['result_text'])
                read = json.loads(file_job('read', worker_id, root, path='marker.txt')['result_text'])
                assert 'initial' in read['text'] and listing
                previous_stamp = read['modified_at']
                time.sleep(1.05)
                file_job('write', worker_id, root, path='marker.txt', text='changed by real Worker\n', expected_modified_at=previous_stamp)
                rejected = request('POST', '/api/workspaces/files/write', {'worker_id': worker_id,
                    'workspace_root': root, 'path': 'marker.txt', 'text': 'MUST NOT OVERWRITE', 'expected_modified_at': previous_stamp})
                wait_job(rejected['job']['job_id'], 'failed')
                final = json.loads(file_job('read', worker_id, root, path='marker.txt')['result_text'])
                assert final['text'] == 'changed by real Worker\n'
            checkpoint('file_list_read_write_and_stale_write_rejection')

            payload = (b'AgentHub synthetic cross-machine payload\n' * 14000) + bytes(range(256))
            (windows_files / 'source.bin').write_bytes(payload)
            transfer = request('POST', '/api/workspaces/files/transfers', {'worker_id': win_id,
                'workspace_root': windows_files.as_posix(), 'path': 'source.bin'})
            wait_job(transfer['job']['job_id'])
            win_transfer_id = transfer['transfer']['transfer_id']
            downloaded = request('GET', f'/api/workspaces/files/transfers/{win_transfer_id}/content', raw=True).content
            assert downloaded == payload
            upload = request('POST', '/api/workspaces/files/upload-transfers', {'worker_id': linux_id,
                'workspace_root': remote['files'], 'path': '.', 'filename': 'received.bin', 'content_type': 'application/octet-stream'})
            applied = request('PUT', f"/api/workspaces/files/transfers/{upload['transfer']['transfer_id']}/content",
                override={**headers, 'Content-Type': 'application/octet-stream'}, content=downloaded)
            wait_job(applied['job']['job_id'])
            transfer = request('POST', '/api/workspaces/files/transfers', {'worker_id': linux_id,
                'workspace_root': remote['files'], 'path': 'received.bin'})
            wait_job(transfer['job']['job_id'])
            linux_transfer_id = transfer['transfer']['transfer_id']
            full = request('GET', f'/api/workspaces/files/transfers/{linux_transfer_id}/content', raw=True)
            assert full.content == payload
            ranged = request('GET', f'/api/workspaces/files/transfers/{linux_transfer_id}/content',
                override={**headers, 'Range': 'bytes=1024-4095'}, expected=206, raw=True)
            assert ranged.content == payload[1024:4096]
            assert ranged.headers['content-range'] == f'bytes 1024-4095/{len(payload)}'
            ticket = request('POST', f'/api/workspaces/files/transfers/{linux_transfer_id}/download-ticket')
            # Separate no-cookie client proves the bearer ticket transport.
            with httpx.Client(base_url=url, trust_env=False) as anonymous:
                ticket_response = anonymous.get(ticket['download_url'], headers={'Range': 'bytes=0-31'})
                assert ticket_response.status_code == 206 and ticket_response.content == payload[:32]
            observed = remote_worker.call('inspect')['files']['received.bin']
            assert observed == {'size': len(payload), 'sha256': hashlib.sha256(payload).hexdigest()}
            checkpoint('windows_to_linux_streamed_upload_download_range_ticket', observed)

            remote_worker.call('pause')
            queued = request('POST', '/api/workspaces/files/create', {'worker_id': linux_id,
                'workspace_root': remote['files'], 'path': 'offline-once.txt', 'text': 'exactly once\n'})
            offline_job_id = queued['job']['job_id']
            time.sleep(2)
            assert request('GET', f'/api/jobs/{offline_job_id}')['job']['status'] == 'queued'
            remote_worker.call('resume')
            wait_job(offline_job_id)
            time.sleep(1)
            stats = remote_worker.call('stats')
            assert stats['claims'][offline_job_id] == stats['completions'][offline_job_id] == 1
            checkpoint('disconnected_worker_queued_then_reconnected_once', {'job_id': offline_job_id, 'claims': 1, 'completions': 1})

            project = request('POST', '/api/work-graph/v2/projects', {'mutation_id': 'cross-project', 'name': 'Cross-machine acceptance'})
            project_id = project['project_id']
            observations = {}
            for key in ('windows', 'linux'):
                prep = request('POST', f'/api/work-graph/v2/projects/{project_id}/execution-environments/prepare',
                    {'mutation_id': 'cross-prepare-' + key, 'session_id': sessions[key]})
                observations[key] = json.loads(wait_job(prep['job_id'])['result_text'])
            workspace = request('GET', f'/api/work-graph/v2/projects/{project_id}/workspace')
            bindings = workspace['bindings']
            source_binding = next(row for row in bindings if row['worker_id'] == win_id)
            receiver_binding = next(row for row in bindings if row['worker_id'] == linux_id and row['remote_fingerprint'] == source_binding['remote_fingerprint'])
            assert receiver_binding['observed_base_commit'] == remote['base_commit']
            assert len(bindings) == 2
            checkpoint('actual_workspace_preparation_and_repository_binding')
            # The same folder name does not establish repository identity.
            # Preparation must reject it before a binding or handoff exists.
            assert Path(remote['wrong']).name == source.name
            rejected_preparation = request('POST', f'/api/work-graph/v2/projects/{project_id}/execution-environments/prepare',
                {'mutation_id': 'cross-prepare-wrong', 'session_id': sessions['wrong']})
            rejected_job = wait_job(rejected_preparation['job_id'], 'failed')
            assert rejected_job['error_text'] == 'WORKSPACE_REPOSITORY_MISMATCH'
            assert rejected_job['result_text'] is None
            after_rejection = request('GET', f'/api/work-graph/v2/projects/{project_id}/workspace')
            assert {row['workspace_binding_id'] for row in after_rejection['bindings']} == {
                row['workspace_binding_id'] for row in bindings}
            assert len(after_rejection['bindings']) == 2
            assert all(row['remote_fingerprint'] == source_binding['remote_fingerprint']
                       for row in after_rejection['bindings'])
            assert not after_rejection['snapshots']
            checkpoint('same_named_different_repository_rejected', {
                'stage': 'workspace_preparation', 'job_id': rejected_job['job_id'],
                'status': 'failed', 'code': rejected_job['error_text'], 'binding_created': False})
            project = request('GET', f'/api/work-graph/v2/projects/{project_id}')
            task = request('POST', '/api/work-graph/v2/tasks', {'mutation_id': 'cross-task', 'project_id': project_id,
                'expected_version': project['graph_version'], 'title': 'Transfer synthetic repository to Linux worktree',
                'brief_markdown': 'A real file read supplies a source execution; transfer committed, patched and untracked content.',
                'acceptance_criteria': ['Linux isolated worktree matches captured files and original Linux checkout remains unchanged.']})
            head_id = task['task_head_id']
            plan = request('POST', f'/api/work-graph/v2/tasks/{head_id}/execution-plan', {
                'mutation_id': 'cross-plan', 'expected_task_version': task['version'], 'steps': [{'key': 'handoff',
                    'kind': 'research', 'title': 'Read and hand off workspace', 'objective_markdown': 'Read synthetic README then transfer workspace',
                    'required_capabilities': [], 'authority_ceiling': 'read_workspace', 'depends_on': []}]})

            def detail():
                return request('GET', f'/api/work-graph/v2/tasks/{head_id}')

            current = detail()
            source_job = request('POST', '/api/jobs', {'kind': 'file_read', 'worker_id': win_id,
                'workspace_root': source.as_posix(), 'target_session_id': sessions['windows'],
                'payload': {'path': 'README.md', 'task_id': current['task']['task_id']}})
            source_job = wait_job(source_job['job']['job_id'])
            assert json.loads(source_job['result_text'])['text'] == (source / 'README.md').read_bytes().decode('utf-8')
            step = current['steps'][0]
            linked = request('POST', '/api/work-graph/v2/executions/bind', {'mutation_id': 'cross-bind',
                'run_id': plan['run_id'], 'step_id': step['step_id'], 'expected_step_version': step['version'],
                'attempt_number': 1, 'job_id': source_job['job_id'], 'runtime_id': observations['windows']['runtime_id'],
                'runtime_generation': 1, 'link_reason': 'real_file_read_acceptance'})
            worker_headers = {'Authorization': 'Bearer ' + workers[win_id]['worker_token']}

            def producer_context():
                current = detail()
                return {'run_id': plan['run_id'], 'step_id': step['step_id'],
                    'expected_task_version': current['task']['version'],
                    'expected_run_version': next(row for row in current['runs'] if row['run_id'] == plan['run_id'])['version'],
                    'expected_step_version': current['steps'][0]['version'],
                    'execution_link_id': linked['execution_link_id'], 'runtime_id': observations['windows']['runtime_id'], 'runtime_generation': 1}

            checkpoint_result = request('POST', '/api/worker/work-graph/v2/checkpoints', {
                **producer_context(), 'mutation_id': 'cross-checkpoint', 'summary_markdown': 'Actual source file read completed',
                'state': {'job_id': source_job['job_id']}, 'payload_schema': 'acceptance.file-read.v1'}, override=worker_headers)
            handoff_body = {**producer_context(), 'source_checkpoint_id': checkpoint_result['checkpoint_id'],
                'objective_markdown': 'Restore synthetic changes in the isolated Linux worktree', 'constraints': {},
                'acceptance_criteria': [], 'checkpoint_refs': [checkpoint_result['checkpoint_id']],
                'requested_role': 'reviewer', 'authority_policy': {'ceiling': 'read_workspace'},
                'receiver_worker_selector': linux_id, 'envelope_schema': 'work-graph.handoff-envelope.v1',
                'workspace_context': {'workspace_snapshot_required': True,
                    'repository_ref_id': source_binding['repository_ref_id'],
                    'source_workspace_binding_id': source_binding['workspace_binding_id'],
                    'receiver_workspace_binding_id': receiver_binding['workspace_binding_id']}}

            (source / 'README.md').write_text('synthetic committed\n', encoding='utf-8')
            git(source, 'add', 'README.md')
            git(source, '-c', 'user.name=AgentHub Acceptance', '-c', 'user.email=acceptance@example.invalid', 'commit', '-m', 'Synthetic implementation')
            head_commit = git(source, 'rev-parse', 'HEAD')
            (source / 'README.md').write_text('synthetic committed\nsynthetic uncommitted patch\n', encoding='utf-8')
            (source / 'reports').mkdir()
            (source / 'reports/result.txt').write_text('synthetic untracked evidence\n', encoding='utf-8')
            runtime.stop_job_poller()
            handoff = request('POST', '/api/worker/work-graph/v2/handoffs',
                {**handoff_body, 'mutation_id': 'cross-valid-handoff'}, override=worker_headers)
            mismatch = user.post(f'/api/worker/work-graph/v2/projects/{project_id}/file-refs', headers=worker_headers,
                json={'mutation_id': 'cross-hash-conflict', 'repository_ref_id': source_binding['repository_ref_id'],
                    'workspace_binding_id': source_binding['workspace_binding_id'], 'expected_version': source_binding['version'],
                    'relative_path': 'README.md', 'captured_base_commit': remote['base_commit'],
                    'expected_sha256': '0' * 64, 'observed_sha256': hashlib.sha256((source / 'README.md').read_bytes()).hexdigest(),
                    'byte_size': (source / 'README.md').stat().st_size, 'producer_kind': 'worker_capture',
                    'producer_id': win_id})
            assert mismatch.status_code == 409, mismatch.text
            assert mismatch.json()['detail']['code'] == 'WORKSPACE_STALE_DIGEST', mismatch.text
            assert not request('GET', f'/api/work-graph/v2/projects/{project_id}/workspace')['file_refs']
            assert remote_worker.call('inspect')['repositories']['isolated']['readme'] == 'synthetic base\n'
            checkpoint('file_ref_hash_conflict_rejected_without_receiver_write')
            runtime.start_job_poller()
            prepare_id = 'job_' + hashlib.sha256(f"workspace-snapshot:{handoff['handoff_id']}".encode()).hexdigest()[:32]
            prepared = wait_job(prepare_id)
            snapshot_id = json.loads(prepared['result_text'])['snapshot_id']
            apply_id = 'job_' + hashlib.sha256(f'workspace-snapshot-apply:{snapshot_id}'.encode()).hexdigest()[:32]
            wait_job(apply_id)
            final_workspace = request('GET', f'/api/work-graph/v2/projects/{project_id}/workspace')
            assert len(final_workspace['snapshots']) == len(final_workspace['snapshot_receipts']) == 1
            assert final_workspace['snapshot_receipts'][0]['decision'] == 'accepted'
            observed = remote_worker.call('inspect')
            assert observed['repositories']['base']['head'] == remote['base_commit']
            assert observed['repositories']['base']['status'] == ''
            assert observed['repositories']['base']['readme'] == 'synthetic base\n'
            assert observed['repositories']['isolated']['head'] == head_commit
            assert observed['repositories']['isolated']['readme'] == (source / 'README.md').read_text(encoding='utf-8')
            assert observed['repositories']['isolated']['report'] == (source / 'reports/result.txt').read_text(encoding='utf-8')
            windows_base = directory / 'windows' / 'base' / 'repo'
            assert git(windows_base, 'rev-parse', 'HEAD') == remote['base_commit']
            assert git(windows_base, 'status', '--porcelain') == ''
            assert (windows_base / 'README.md').read_text(encoding='utf-8') == 'synthetic base\n'
            save_json(directory / 'workspace-final.json', final_workspace)
            save_json(directory / 'linux-final.json', observed)
            checkpoint('real_snapshot_transfer_to_isolated_linux_worktree', {'snapshot_id': snapshot_id,
                'prepare_job_id': prepare_id, 'apply_job_id': apply_id, 'original_checkout_unchanged': True,
                'windows_original_checkout_unchanged': True})

            # Revoke after snapshot acceptance: old delegation epochs must stay
            # fenced even after an explicit new version grants access again.
            ticket = request('POST', f'/api/workspaces/files/transfers/{linux_transfer_id}/download-ticket')
            remote_worker.call('pause')
            pending = request('POST', '/api/workspaces/files/create', {'worker_id': linux_id,
                'workspace_root': remote['files'], 'path': 'revoked-must-not-exist.txt', 'text': 'MUST NOT WRITE'})
            grant_path = f'/api/resource-access/v1/workers/{linux_id}/grants'
            own_grant = next(row for row in request('GET', grant_path)['items'] if row['user_id'] == auth['user']['id'])
            revoked = request('POST', grant_path, {'mutation_id': 'cross-revoke', 'expected_version': own_grant['version'],
                'user_id': auth['user']['id'], 'state': 'revoked', 'capabilities': own_grant['capabilities']})
            with httpx.Client(base_url=url, trust_env=False) as anonymous:
                denied = anonymous.get(ticket['download_url'])
                assert denied.status_code in (403, 404)
            remote_worker.call('resume')
            # The requester cannot read private Job detail while its grant is
            # revoked. Restore explicitly, then inspect the fenced old request.
            time.sleep(2)
            request('POST', grant_path, {'mutation_id': 'cross-reauthorize', 'expected_version': revoked['version'],
                'user_id': auth['user']['id'], 'state': 'active', 'capabilities': own_grant['capabilities']})
            wait_job(pending['job']['job_id'], 'failed')
            assert 'revoked-must-not-exist.txt' not in remote_worker.call('inspect')['files']
            with httpx.Client(base_url=url, trust_env=False) as anonymous:
                assert anonymous.get(ticket['download_url']).status_code in (403, 404)
            assert 'changed by real Worker' in json.loads(file_job('read', linux_id, remote['files'], path='marker.txt')['result_text'])['text']
            checkpoint('revocation_fences_ticket_and_queued_write_across_reauthorization')
            save_json(directory / 'linux-worker-stats.json', remote_worker.call('stats'))
            result['status'] = 'passed'
            result['completed_at'] = datetime.now(timezone.utc).isoformat()
            save_json(directory / 'acceptance-result.json', result)
    except BaseException as error:
        result.update(status='failed', error_type=type(error).__name__, error=safe_error(error))
        save_json(directory / 'acceptance-result.json', result)
        raise
    finally:
        if remote_worker is not None:
            remote_worker.close()
        if runtime is not None:
            runtime.shutdown(wait=True)
        app.state.db_engine.dispose()
        print(str(directory / 'acceptance-result.json'), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-cross-machine', action='store_true')
    parser.add_argument('--ssh-config', required=True)
    parser.add_argument('--ssh-alias', default='agenthub-acceptance')
    parser.add_argument('--remote-port', type=int, default=18765)
    parser.add_argument('--remote-cgroup-root', required=True,
        help='Existing exclusive delegated cgroup v2 directory; never created or configured by this harness')
    parser.add_argument('--remote-sudo-worker', action='store_true',
        help='Use sudo -n only to join the companion cgroup, then drop to the disposable repository owner')
    parser.add_argument('--timeout', type=int, default=120)
    args = parser.parse_args()
    if not args.run_cross_machine:
        parser.error('Real SSH and HTTP acceptance requires --run-cross-machine')
    if os.name != 'nt' or not Path(args.ssh_config).is_file():
        parser.error('Run from Windows with the dedicated SSH configuration')
    if not 1024 <= args.remote_port <= 65535 or not 30 <= args.timeout <= 600:
        parser.error('Remote port or timeout is outside the bounded acceptance range')
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', args.ssh_alias):
        parser.error('Invalid SSH alias')
    if not args.remote_cgroup_root.startswith('/') or '\\' in args.remote_cgroup_root or any(part in {'.', '..', ''} for part in args.remote_cgroup_root[1:].split('/')):
        parser.error('Remote cgroup root must be an absolute normalized Linux path')
    TEMP_ROOT.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='cross-machine-', dir=TEMP_ROOT)).resolve()
    save_json(directory / 'owner.json', {'schema': 'agenthub.cross-machine.owner.v1',
        'created_at': datetime.now(timezone.utc).isoformat(), 'remote_root': f'{REMOTE_BASE}/{directory.name}'})
    print(str(directory), flush=True)
    try:
        source, files, remote = prepare(directory, args)
        accept(directory, args, source, files, remote)
    except BaseException as error:
        if not (directory / 'acceptance-result.json').exists():
            save_json(directory / 'acceptance-result.json', {'status': 'setup_failed', 'error_type': type(error).__name__, 'error': safe_error(error)})
        raise


if __name__ == '__main__':
    main()
