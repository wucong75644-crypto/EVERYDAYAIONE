"""Local release test phases. Only a complete run under this policy is reusable."""
import argparse
import fcntl
import json
import os
import platform
import re
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from check_scope import ROOT, fingerprint, git, policy_digest, safe_path, sensitive
from run import finish_phase

COMMANDS = {
    'frontend': ['npm', 'run', 'test:run', '--', '--no-file-parallelism',
                 '--reporter=default', '--reporter=junit', '--outputFile={report}'],
    'backend': ['venv/bin/python', '-m', 'pytest', '--ignore=tests/test_wecom_concurrent_safety.py',
                '--junitxml={report}'],
}
WARM = ('import subprocess,sys; from services.sandbox.functions import build_sandbox_environment; '
        'subprocess.run([sys.executable,"-c","import matplotlib.font_manager"],'
        'env=build_sandbox_environment(),check=True)')


def environment(side):
    env = {k: os.environ[k] for k in ('HOME', 'PATH', 'TMPDIR', 'LANG', 'LC_ALL', 'TZ', 'CI')
           if k in os.environ}
    if side == 'backend':
        tmp = Path(tempfile.gettempdir())
        env.update(DATABASE_URL='postgresql://test', JWT_SECRET_KEY='test', APP_ENV='testing',
                   DASHSCOPE_API_KEY='test', MPLCONFIGDIR=str(tmp / 'everydayai-mpl-cache'),
                   FILE_WORKSPACE_ROOT=str(tmp / 'everydayai-test-workspace'),
                   VIRTUAL_ENV=str(ROOT / side / 'venv'),
                   PATH=str(ROOT / side / 'venv/bin') + os.pathsep + env['PATH'])
    return env


def validate_test_name(scope, name):
    if not safe_path(name) or sensitive(name) or not re.fullmatch(r'[\w./-]+', name):
        raise ValueError('Expected a relative test file')
    if scope == 'backend':
        if (not re.fullmatch(r'tests/(?:[\w.-]+/)*test_[\w.-]+\.py', name)
                or name.startswith('tests/manual/') or '--ignore=' + name in COMMANDS[scope]):
            raise ValueError('Test outside release scope')
    elif not re.search(r'\.(test|spec)\.[jt]sx?$', name):
        raise ValueError('Expected a Vitest file')


def selection(scope, files):
    if not files:
        return {k: v for k, v in COMMANDS.items() if scope in ('full', k)}
    if scope == 'full':
        raise ValueError('Select a single component for file filters')
    directory = ROOT / scope
    for name in files:
        validate_test_name(scope, name)
        path = directory / name
        if (not path.is_file()
                or path.resolve() != path or name != path.relative_to(directory).as_posix()):
            raise ValueError('Expected a relative test file')
    return {scope: COMMANDS[scope] + sorted(set(files))}


def head():
    return git('rev-parse', 'HEAD').decode().strip()


def identity(commands, targeted, commit):
    dirty = bool(git('status', '--porcelain', '--untracked-files=all'))
    if dirty and not targeted:
        raise RuntimeError('Release tests require a clean checkout')
    context = {}
    for side in commands:
        directory = ROOT / side
        if any(p.name not in ('.env.example', '.env.sample') for p in directory.glob('.env*')):
            raise RuntimeError('Local environment overrides are unsupported')
        env = environment(side)

        def output(*args):
            return subprocess.check_output(args, cwd=directory, env=env).decode().strip()

        if side == 'frontend':
            dependencies = output('npm', 'ls', '--all', '--json')
            versions = [output('node', '-v'), output('npm', '-v')]
        else:
            dependencies = output('venv/bin/python', '-m', 'pip', 'list', '--format=json',
                                  '--disable-pip-version-check')
            versions = [output('venv/bin/python', '-VV')]
        context[side] = fingerprint(dict(env={k: v.replace(str(ROOT), '{root}') for k, v in env.items()},
                                         dependencies=dependencies.replace(str(ROOT), '{root}'),
                                         versions=versions))
    if head() != commit:
        raise RuntimeError('Candidate changed during verification')
    return dict(commit=commit, tree=git('rev-parse', commit + '^{tree}').decode().strip(),
                policy=policy_digest(('scripts/ci/release_tests.py', 'deploy/deploy.sh')),
                host=platform.platform(), context=context,
                commands=commands, dirty=dirty)


def execute(side, args, phase):
    directory = ROOT / side
    env = environment(side)
    started = time.monotonic()
    if side == 'backend':
        for key in ('MPLCONFIGDIR', 'FILE_WORKSPACE_ROOT'):
            Path(env[key]).mkdir(exist_ok=True)
        subprocess.run(['venv/bin/python', '-c', WARM], cwd=directory, env=env, check=True)
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / 'results.xml'
        command = [arg.format(report=report) for arg in args]
        code = subprocess.call(command, cwd=directory, env=env)
        finish_phase(phase, code, started)
        phase['status'] = 'failed'
        xml = ET.parse(report)
        cases = list(xml.iter('testcase'))
        if xml.getroot().tag not in ('testsuites', 'testsuite') or any(not c.get('name') for c in cases):
            raise RuntimeError('Invalid JUnit result')
        # Test parameters, captured output and exception messages stay private.
        phase.update(total=len(cases), skipped=sum(c.find('skipped') is not None for c in cases),
                     failed=sum(any(c.find(k) is not None for k in ('failure', 'error')) for c in cases),
                     cases=fingerprint({'ids': [(c.get('classname'), c.get('name')) for c in cases]}))
        if code or phase['failed'] or phase['total'] <= phase['skipped']:
            raise RuntimeError(f'{side} tests failed or no tests executed')
        phase['status'] = 'passed'


def save(path, record):
    record['fingerprint'] = fingerprint(record)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode='w', delete=False) as stream:
        json.dump(record, stream)
    os.replace(stream.name, path)


def matches(record, candidate, scope):
    if not isinstance(record, dict) or record.get('fingerprint') != fingerprint(record):
        return False
    phases = record.get('phases')
    return (record.get('status') == 'passed' and record.get('scope') == scope and not candidate['dirty']
            and record.get('candidate') == candidate and isinstance(phases, list)
            and len(phases) == len(candidate['commands'])
            and all(isinstance(p, dict) and p.get('name') == side and p.get('status') == 'passed'
                    and p.get('exit_code') == p.get('failed') == 0 and re.fullmatch('[0-9a-f]{64}', str(p.get('cases')))
                    and type(p.get('total')) is int and type(p.get('skipped')) is int
                    and p['total'] > p['skipped'] >= 0 for p, side in zip(phases, candidate['commands'])))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('scope', choices=['full', *COMMANDS])
    parser.add_argument('mode', choices=['run', 'reuse'])
    parser.add_argument('--file', action='append', default=[])
    args = parser.parse_args()
    commands = selection(args.scope, args.file)
    scope = 'targeted-' + args.scope if args.file else args.scope
    commit = head()
    state = Path(git('rev-parse', '--path-format=absolute', '--git-common-dir').decode().strip()) / 'release-tests'
    state.mkdir(mode=0o700, exist_ok=True)
    state = state / commit
    state.mkdir(mode=0o700, exist_ok=True)
    key = scope + '-' + fingerprint(commands) if args.file else scope
    path = state / (key + '.json')
    pending = state / 'incomplete'
    with (state / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if head() != commit:
            raise RuntimeError('Candidate changed while waiting for tests')
        previous = None
        # A failed or interrupted attempt invalidates all older passes.
        if pending.exists():
            for old in state.glob('*.json'):
                old.unlink()
        pending.touch()
        if args.mode == 'reuse':
            try:
                previous = json.loads(path.read_bytes())
            except (OSError, ValueError, RecursionError):
                pass
        record = dict(scope=scope, status='running', phases=[], started=time.time())
        save(path, record)
        try:
            candidate = record['candidate'] = identity(commands, bool(args.file), commit)
            if matches(previous, candidate, scope) and head() == commit:
                save(path, previous)
                pending.unlink()
                print('RELEASE_TESTS reused', candidate['commit'])
                return
            for side in commands:
                phase = dict(name=side, status='running')
                record['phases'].append(phase)
                save(path, record)
                execute(side, commands[side], phase)
            if identity(commands, bool(args.file), commit) != candidate:
                raise RuntimeError('Release inputs changed during tests')
        except BaseException:
            for phase in record['phases']:
                if phase['status'] == 'running':
                    phase['status'] = 'failed'
            record['status'] = 'failed'
            save(path, record)
            raise
        record['status'] = 'passed'
        save(path, record)
        pending.unlink()


if __name__ == '__main__':
    main()
