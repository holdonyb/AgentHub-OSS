"""Disposable Linux companion; accepts only synthetic acceptance operations."""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading


BASE = Path('/home/agenthubtest/acceptance').resolve()


def owned(value):
    root = Path(value).resolve()
    if root.parent != BASE or not root.name.startswith('cross-machine-'):
        raise ValueError('Remote root must be one direct disposable acceptance child')
    return root


def git(root, *args):
    result = subprocess.run(['git', '-c', 'core.hooksPath=', '-c', 'commit.gpgsign=false',
        '-c', 'core.fsmonitor=false', '-C', str(root), *args], capture_output=True, text=True, timeout=40)
    if result.returncode:
        raise RuntimeError('Disposable Git operation failed: ' + result.stderr[:600])
    return result.stdout.strip()


def setup(root, remote_url):
    if (root / 'owner.json').exists():
        raise ValueError('Acceptance directory has already been initialized')
    base = root / 'repositories' / 'repo'
    isolated = root / 'isolated' / 'repo'
    wrong = root / 'wrong' / 'repo'
    files = root / 'files'
    for path in (base.parent, isolated.parent, wrong.parent, files):
        path.mkdir(parents=True, exist_ok=True)
    git(root, 'clone', str(root / 'seed.bundle'), str(base))
    git(base, 'remote', 'set-url', 'origin', remote_url)
    commit = git(base, 'rev-parse', 'HEAD')
    git(base, 'worktree', 'add', '--detach', str(isolated), commit)
    git(root, 'clone', str(root / 'seed.bundle'), str(wrong))
    git(wrong, 'remote', 'set-url', 'origin', remote_url.replace('/synthetic/', '/different/'))
    (files / 'marker.txt').write_text('linux-initial\n', encoding='utf-8')
    result = {'schema': 'agenthub.cross-machine.remote-owner.v1', 'root': str(root),
        'base': str(base), 'isolated': str(isolated), 'wrong': str(wrong), 'files': str(files),
        'base_commit': commit, 'remote_url': remote_url}
    (root / 'owner.json').write_text(json.dumps(result), encoding='utf-8')
    return result


def inspect(root):
    owner = json.loads((root / 'owner.json').read_text(encoding='utf-8'))
    result = {'platform': sys.platform, 'python': sys.version.split()[0], 'repositories': {}, 'files': {}}
    for kind in ('base', 'isolated', 'wrong'):
        path = Path(owner[kind])
        result['repositories'][kind] = {'head': git(path, 'rev-parse', 'HEAD'),
            'status': git(path, 'status', '--porcelain'), 'readme': (path / 'README.md').read_text(encoding='utf-8')}
        untracked = path / 'reports' / 'result.txt'
        if untracked.is_file():
            result['repositories'][kind]['report'] = untracked.read_text(encoding='utf-8')
    for path in sorted((root / 'files').rglob('*')):
        if path.is_file():
            data = path.read_bytes()
            result['files'][path.relative_to(root / 'files').as_posix()] = {
                'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
    return result


def worker(root, *, bootstrap_sudo=False):
    sys.path[:0] = [str(root / 'workers/shared'), str(root / 'packages/protocol')]
    # This opt-in bootstrap moves only itself into an exclusive disposable
    # delegation. It does not modify systemd, controllers, mounts or other PIDs.
    configured = os.environ.get('AGENTHUB_WORK_EXECUTION_CGROUP_ROOT', '')
    cgroup = Path(configured)
    if not configured or not cgroup.is_absolute():
        raise RuntimeError('Cross-machine strict acceptance requires an explicit cgroup delegation')
    cgroup = cgroup.resolve(strict=True)
    if any(path.is_dir() for path in cgroup.iterdir()) or (cgroup / 'cgroup.procs').read_text().strip():
        raise RuntimeError('Acceptance cgroup must be exclusive and empty before companion start')
    (cgroup / 'cgroup.procs').write_text(str(os.getpid()))
    if bootstrap_sudo:
        import pwd
        owner = root.stat()
        if os.geteuid() != 0 or owner.st_uid == 0:
            raise RuntimeError('Sudo bootstrap requires a non-root disposable repository owner')
        account = pwd.getpwuid(owner.st_uid)
        os.setgroups([])
        os.setgid(owner.st_gid)
        os.setuid(owner.st_uid)
        os.environ.update(HOME=account.pw_dir, USER=account.pw_name, LOGNAME=account.pw_name)
    from agenthub_worker.strict_process import strict_process_supported
    if not strict_process_supported():
        raise RuntimeError('Delegated cgroup v2 with cgroup.kill is required before Worker authentication')
    from agenthub_worker.client import AgentHubClient
    from agenthub_worker.runtime import WorkerRuntime

    # Bootstrap credential arrives only over the authenticated SSH stdin pipe.
    # Never store it in source, argv, logs, results, or a reusable config file.
    config = json.loads(sys.stdin.readline())
    os.environ['AGENTHUB_ACCEPTANCE_WORKER_TOKEN'] = config.pop('worker_token')
    token = os.environ.pop('AGENTHUB_ACCEPTANCE_WORKER_TOKEN')
    claims, completions, failures = Counter(), Counter(), Counter()
    counter_lock = threading.Lock()

    class RecordedClient(AgentHubClient):
        def claim_job(self):
            job = super().claim_job()
            if job is not None:
                if job['worker_id'] != config['worker_id']:
                    raise RuntimeError('Worker scope changed')
                with counter_lock:
                    claims[job['job_id']] += 1
            return job

        def complete_job(self, job_id, result_text):
            result = super().complete_job(job_id, result_text)
            with counter_lock:
                completions[job_id] += 1
            return result

        def fail_job(self, job_id, error_text):
            result = super().fail_job(job_id, error_text)
            with counter_lock:
                failures[job_id] += 1
            return result

    runtime = None

    def start():
        nonlocal runtime
        if runtime is not None:
            return
        client = RecordedClient(config['url'], config['worker_id'], token, mode='public_relay')
        runtime = WorkerRuntime(client, config['worker_id'], [Path(path) for path in config['roots']],
            lambda: {'git': True, 'file_transfer_v2': True, 'workspace_snapshot_v1': True},
            lambda roots: config['sessions'], background_jobs=True, max_concurrent_jobs=1,
            heartbeat_interval_seconds=1, job_poll_interval_seconds=1,
            runtime_event_state_dir=root / 'runtime-outbox')
        runtime.run_once()
        runtime.start_heartbeat_poller()
        runtime.start_job_poller()

    def stop():
        nonlocal runtime
        if runtime is not None:
            runtime.shutdown(wait=True)
            runtime = None

    try:
        start()
        print(json.dumps({'id': 'ready', 'ok': True, 'platform': sys.platform}), flush=True)
        for line in sys.stdin:
            request = json.loads(line)
            action = request.get('action')
            try:
                if action == 'pause':
                    stop()
                    result = {'running': False}
                elif action == 'resume':
                    start()
                    result = {'running': True}
                elif action == 'inspect':
                    result = inspect(root)
                elif action == 'stats':
                    with counter_lock:
                        result = {'claims': dict(claims), 'completions': dict(completions), 'failures': dict(failures)}
                elif action == 'shutdown':
                    stop()
                    print(json.dumps({'id': request['id'], 'ok': True, 'result': {'stopped': True}}), flush=True)
                    break
                else:
                    raise ValueError('Unsupported companion action')
                print(json.dumps({'id': request['id'], 'ok': True, 'result': result}), flush=True)
            except Exception as error:
                print(json.dumps({'id': request.get('id'), 'ok': False, 'error_type': type(error).__name__,
                                  'error': str(error)[:1200]}), flush=True)
    finally:
        stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['setup', 'worker', 'inspect'])
    parser.add_argument('--root', required=True)
    parser.add_argument('--remote-url')
    parser.add_argument('--bootstrap-sudo-worker', action='store_true')
    args = parser.parse_args()
    root = owned(args.root)
    if args.mode == 'setup':
        if not args.remote_url or not args.remote_url.startswith('https://example.invalid/synthetic/'):
            parser.error('Only the synthetic repository identity is accepted')
        print(json.dumps(setup(root, args.remote_url)))
    elif args.mode == 'inspect':
        print(json.dumps(inspect(root)))
    else:
        worker(root, bootstrap_sudo=args.bootstrap_sudo_worker)


if __name__ == '__main__':
    main()
