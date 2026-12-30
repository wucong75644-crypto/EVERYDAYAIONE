"""Local release test phases. Reuse verified phases under the same candidate and policy."""
import argparse
import fcntl
import json
import os
import platform
import re
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from contextlib import ExitStack
from pathlib import Path

import documentation
from check_scope import ROOT, candidate_diff, fingerprint, git, policy_digest, safe_path, sensitive, tree_diff
from run import finish_phase
from release_environment import parallel, prepare, tool_json

COMMANDS = {
    'frontend': ['npm', 'run', 'test:run', '--', '--no-file-parallelism',
                 '--reporter=default', '--reporter=junit', '--outputFile={report}'],
    'backend': ['venv/bin/python', '-m', 'pytest', '--ignore=tests/test_wecom_concurrent_safety.py',
                '-o', 'junit_family=xunit1', '--junitxml={report}'],
}
WARM = ('import subprocess,sys; from services.sandbox.functions import build_sandbox_environment; '
        'subprocess.run([sys.executable,"-c","import matplotlib.font_manager"],'
        'env=build_sandbox_environment(),check=True)')


def environment(side, workspace='{workspace}'):
    env = {k: os.environ[k] for k in ('HOME', 'PATH', 'TMPDIR', 'LANG', 'LC_ALL', 'TZ', 'CI')
           if k in os.environ}
    if side == 'backend':
        tmp = Path(workspace)
        env.update(DATABASE_URL='postgresql://test', JWT_SECRET_KEY='test', APP_ENV='testing',
                   PYTHONDONTWRITEBYTECODE='1',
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
    tree = git('rev-parse', 'HEAD^{tree}').decode().strip()
    if commit.startswith('snapshot-'):
        tree = git('write-tree', root=ROOT).decode().strip()
        dirty = bool(git('diff-files', '--name-only', root=ROOT)
                     or git('ls-files', '--others', '--exclude-standard', root=ROOT))
        if dirty:
            raise RuntimeError('Development snapshot changed')
    else:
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
        artifact = directory / ('venv' if side == 'backend' else 'node_modules') / '.release-input'
        context[side] = fingerprint(dict(installation=artifact.read_text() if artifact.exists() else None,
                                         env={k: v.replace(str(ROOT), '{root}') for k, v in env.items()},
                                         dependencies=tool_json(dependencies, ROOT, package_list=side == 'backend'),
                                         versions=versions))
    if head() != commit.removeprefix('snapshot-'):
        raise RuntimeError('Candidate changed during verification')
    return dict(commit=commit, tree=tree,
                policy=policy_digest(('scripts/ci/release_tests.py', 'scripts/ci/impact.py',
                                      'scripts/ci/release_environment.py', 'scripts/ci/documentation.py',
                                      'deploy/deploy.sh', 'deploy/release.sh')),
                host=platform.platform(), context=context,
                commands=commands, dirty=dirty)


class SkippedSelection(RuntimeError):
    """Collected successfully, but at least one selected file had no pass."""


def execute(side, args, phase, *, platform_targets=()):
    directory = ROOT / side
    started = time.monotonic()
    with tempfile.TemporaryDirectory() as tmp:
        env = environment(side, tmp)
        if platform_targets:
            env['EVERYDAYAI_PLATFORM_SKILL_TARGETS'] = json.dumps(platform_targets)
        if side == 'backend':
            for key in ('MPLCONFIGDIR', 'FILE_WORKSPACE_ROOT'):
                Path(env[key]).mkdir()
            subprocess.run(['venv/bin/python', '-c', WARM], cwd=directory, env=env, check=True)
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
        if code or phase['failed'] or not cases:
            raise RuntimeError(f'{side} tests failed or no tests collected')
        collected, covered = set(), set()
        for suite in xml.iter('testsuite'):
            for case in suite.findall('testcase'):
                name = case.get('file') if side == 'backend' else suite.get('name')
                if name:
                    path = str(Path(name))
                    collected.add(path)
                    if case.find('skipped') is None:
                        covered.add(path)
        phase.update(covered=sorted(covered), skipped_files=sorted(collected - covered))
        selected = set(args[len(COMMANDS[side]):])
        if selected - collected:
            raise RuntimeError(f'{side} selected files not collected')
        if selected - covered:
            phase['status'] = 'skipped-files'
            return
        if phase['total'] <= phase['skipped']:
            raise RuntimeError(f'{side} no tests executed')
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
                    and isinstance(p.get('covered'), list)
                    and all(isinstance(name, str) for name in p['covered'])
                    and isinstance(p.get('skipped_files'), list)
                    and all(isinstance(name, str) for name in p['skipped_files'])
                    and len(p['skipped_files']) <= p['skipped']
                    and set(p['covered']).isdisjoint(p['skipped_files'])
                    and set(candidate['commands'][side][len(COMMANDS[side]):]).issubset(p['covered'])
                    and p['total'] > p['skipped'] >= 0 for p, side in zip(phases, candidate['commands'])))


def run_record(state, commit, commands, scope, targeted, reuse=False):
    previous = None
    key = scope + '-' + fingerprint(commands) if targeted else scope
    path = state / (key + '.json')
    if reuse:
        try:
            previous = json.loads(path.read_bytes())
        except (OSError, ValueError, RecursionError):
            pass
    record = dict(scope=scope, status='running', phases=[], started=time.time())
    save(path, record)
    try:
        candidate = record['candidate'] = identity(commands, targeted, commit)
        if matches(previous, candidate, scope) and head() == commit:
            save(path, previous)
            print('RELEASE_TESTS reused', candidate['commit'])
            return
        record['phases'] = [dict(name=side, status='running') for side in commands]
        save(path, record)

        def run_phase(phase):
            side = phase['name']
            print(f'RELEASE_TESTS start side={side}', flush=True)
            execute(side, commands[side], phase)
            print(f"RELEASE_TESTS end side={side} status={phase['status']}", flush=True)

        parallel(record['phases'], run_phase)
        phase = record['phases'][-1]
        side = phase['name']
        if identity(commands, targeted, commit) != candidate:
            raise RuntimeError('Release inputs changed during tests')
    except BaseException:
        for phase in record['phases']:
            if phase['status'] == 'running':
                phase['status'] = 'failed'
        record['status'] = 'failed'
        save(path, record)
        raise
    if targeted and phase['status'] == 'skipped-files':
        record['status'] = 'skipped-files'
        save(path, record)
        raise SkippedSelection(f'{side} selected files entirely skipped')
    record['status'] = 'passed'
    save(path, record)
    return record


def coverage(state, current, side, required):
    covered, skipped = set(), set()
    evidence = []
    # None requires a whole phase. Prefer complete records before accumulating subsets.
    for path in sorted(state.glob('*.json')):
        try:
            record = json.loads(path.read_bytes())
            old = record['candidate']
            scope = record['scope']
            if scope not in ('full', side, 'targeted-' + side):
                continue
            files = old['commands'][side][len(COMMANDS[side]):]
            if bool(files) != scope.startswith('targeted-'):
                continue
            commands = selection('full' if scope == 'full' else side, files)
            # A full record proves two independent phases. Compare this phase's
            # installation, while validating both recorded commands and results.
            context = {k: old['context'][k] for k in commands}
            context[side] = current['context'][side]
            expected = dict(current, commands=commands, context=context)
            if matches(record, expected, scope):
                phase = record['phases'][list(commands).index(side)]
                if required is None:
                    if not files:
                        return covered, skipped, [record['fingerprint']]
                    continue
                remaining = required - covered - skipped
                contribution = remaining.intersection(files or phase['covered'])
                # Only a complete phase can satisfy the original whole-suite
                # standard for collected skips. Never mark those files passed.
                exempt = set() if files else remaining.intersection(phase['skipped_files'])
                if contribution or exempt:
                    evidence.append(record['fingerprint'])
                    covered.update(contribution)
                    skipped.update(exempt)
                    if covered | skipped == required:
                        break
        except (KeyError, TypeError, OSError, ValueError, RecursionError):
            continue
    return covered, skipped, evidence


def likely_skips(state, side, missing):
    """Previous complete suites can increase work, never grant coverage."""
    if not missing:
        return set()
    candidates = []
    for scope in (side, 'full'):
        for path in state.parent.glob('[0-9a-f]' * 40 + '/' + scope + '.json'):
            try:
                candidates.append((path.stat().st_mtime_ns, path))
            except OSError:
                continue
    for _, path in sorted(candidates, reverse=True):
        try:
            record = json.loads(path.read_bytes())
            candidate = record['candidate']
            if (candidate['commit'] == path.parent.name and candidate['commands'] == selection(path.stem, [])
                    and matches(record, candidate, path.stem)):
                phase = next(p for p in record['phases'] if p['name'] == side)
                return missing.intersection(phase['skipped_files'])
        except (KeyError, ValueError, TypeError, OSError, RecursionError, StopIteration):
            continue
    return set()


def emit_plan(message):
    """Publish only the planner's own structured records, without tailing private stdout."""
    print(message, flush=True)
    if os.environ.get('EVERYDAYAI_RELEASE_PLAN_FD') == '3':
        with os.fdopen(3, 'w', encoding='utf-8', closefd=False) as public:
            print(message, file=public, flush=True)


def verify_platform_targets(targets):
    """Always check the selected package revisions, independent of code test evidence."""
    if not targets:
        return
    from impact import PLATFORM_TEST
    args = selection('backend', [PLATFORM_TEST])['backend']
    phase = dict(name='backend', status='running')
    execute('backend', args, phase, platform_targets=targets)
    if phase['status'] != 'passed' or phase['skipped']:
        raise RuntimeError('Platform Skill tests must all execute')
    emit_plan(f"RELEASE_PLAN platform_targets={','.join(targets)} status=passed")


def verified_package_base(state, current, base, locks):
    """Only step over additions of complete packages following a fully tested commit."""
    from impact import only_platform_packages
    child = current['commit']
    if (state / 'needs-full').exists():
        return
    # Protect evidence until both phases finish. Ignore busy ancestors, never wait
    # for another commit's test lock while holding our own.
    for _ in range(32):
        parents = git('show', '-s', '--format=%P', child).decode().split()
        if len(parents) != 1 or parents[0] == base:
            return
        parent = parents[0]
        if not only_platform_packages(parent, child):
            return
        ancestor = state.parent / parent
        if ancestor.exists():
            try:
                lock = locks.enter_context((ancestor / 'lock').open('r'))
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError:
                return
            if any((ancestor / flag).exists() for flag in ('incomplete', 'needs-full')):
                return
            expected = dict(current, commit=parent,
                            tree=git('rev-parse', parent + '^{tree}').decode().strip())
            evidence = [coverage(ancestor, expected, side, None)[2] for side in COMMANDS]
            if all(evidence):
                if git('merge-base', base, parent).decode().strip() != base:
                    return
                if only_platform_packages(parent, current['commit']):
                    return parent, sorted({item for group in evidence for item in group})
                return
        child = parent


def automatic(state, commit, base):
    from impact import PLATFORM_TEST, analyze, platform_targets_from_env

    started = time.monotonic()
    current = identity(COMMANDS, False, commit)
    targets = platform_targets_from_env()
    report = analyze(base, commit, platform_targets=targets)
    if report['tree'] != current['tree'] or report['commit'] != commit:
        raise RuntimeError('Impact candidate mismatch')
    emit_plan(f"RELEASE_PLAN base={base} commit={commit} plan={report['fingerprint']}")
    documentation.show(report['documentation'], emit=emit_plan)
    with ExitStack() as locks:
        packages = report['platform_targets']
        if packages and any(report['advisory'][s]['scope'] == s for s in COMMANDS):
            proof = verified_package_base(state, current, base, locks)
            if proof:
                ancestor, records = proof
                report = analyze(ancestor, commit, platform_targets=packages)
                if report['tree'] != current['tree'] or report['commit'] != commit:
                    raise RuntimeError('Impact candidate mismatch')
                packages = report['platform_targets']
                emit_plan(f"RELEASE_PLAN verified_base={ancestor} plan={report['fingerprint']} "
                          f"records={','.join(records)}")
        verify_platform_targets(packages)
        verify_components(state, current, report, PLATFORM_TEST if packages else None)
    emit_plan(f'RELEASE_PLAN total_seconds={time.monotonic()-started:.2f}')


def verify_components(state, current, report, package_test):
    commit = current['commit']
    recover = (state / 'needs-full').exists()

    def verify(side):
        advice = report['advisory'][side]
        scope = advice['scope']
        files = set(advice['suggested_files'])
        reasons = sorted({r.partition(':')[0] for r in advice['reasons']})
        if side == 'backend' and package_test in files and scope == 'targeted-backend':
            files.remove(package_test)
            if not files:
                scope = 'none'
        if recover:
            scope = side
            reasons.append('prior-attempt-incomplete')
        evidence = []
        missing = set()
        if scope == side:
            _, _, evidence = coverage(state, current, side, None)
            required, reused, run = 'full', 'full' if evidence else 0, 0 if evidence else 'full'
        elif scope == 'targeted-' + side and files and not reasons:
            covered, skipped, evidence = coverage(state, current, side, files)
            missing = files - covered - skipped
            if skipped:
                reasons.append(f'whole-suite-skips={len(skipped)}')
            required, reused, run = len(files), len(covered), len(missing)
        elif scope == 'none' and not files and not reasons:
            required = reused = run = 0
        else:
            raise RuntimeError('Invalid impact advice')
        hints = likely_skips(state, side, missing)
        if hints and hints != missing:
            reasons.append(f'probe-historical-skips={len(hints)}')
        emit_plan(f"RELEASE_PLAN side={side} required={required} reused={reused} run={run} "
                  f"reasons={','.join(reasons) or '-'} records={','.join(evidence) if evidence else '-'}")
        before = time.monotonic()
        if run:
            try:
                if hints and hints != missing:
                    run_record(state, commit, selection(side, hints), scope, True)
                    missing -= hints
                run_record(state, commit, selection(side, missing), scope, bool(missing))
            except SkippedSelection:
                # All matching whole phases have already been considered above.
                emit_plan(f'RELEASE_PLAN side={side} run=full reasons=selected-files-skipped')
                result = run_record(state, commit, selection(side, []), side, False)
                phase = result['phases'][0]
                if missing.difference(phase['covered'], phase['skipped_files']):
                    raise RuntimeError(f'{side} full fallback did not collect selected files')
        if recover and files:
            covered, skipped, _ = coverage(state, current, side, files)
            if files - covered - skipped:
                raise RuntimeError(f'{side} recovery did not collect selected files')
        emit_plan(f'RELEASE_PLAN side={side} seconds={time.monotonic()-before:.2f}')
    parallel(COMMANDS, verify)
    if identity(COMMANDS, False, commit) != current:
        raise RuntimeError('Release inputs changed during selection')


def develop(common, state, parent, commands, scope):
    """Freeze the prospective commit without modifying the developer's index."""
    global ROOT
    source = ROOT
    with tempfile.TemporaryDirectory() as tmp:
        checkout = Path(tmp).resolve() / 'checkout'
        changed = set(git('diff', '--name-only', '--no-renames', '-z', parent).decode().split('\0')[:-1])
        changed.update(git('ls-files', '-z', '--others', '--exclude-standard').decode().split('\0')[:-1])
        for path in changed:
            if (not safe_path(path) or sensitive(path.lower())
                    or path.startswith(('.cursor/', '.codex/', 'worktrees/'))
                    or any(part.startswith('.env') for part in Path(path).parts)
                    or (source / path).is_symlink() or (source / path).is_dir()):
                raise RuntimeError('Unsupported development snapshot path')
        if not changed:
            raise RuntimeError('For a clean commit use run')
        subprocess.run(['git', 'clone', '-q', '--shared', '--no-checkout', source, checkout], check=True)
        env = dict(os.environ, GIT_INDEX_FILE=str(checkout.parent / 'index'),
                   GIT_DIR=str(checkout / '.git'), GIT_WORK_TREE=str(source), GIT_LITERAL_PATHSPECS='1')

        def index(*args):
            return subprocess.check_output(['git', *args], cwd=source, env=env).decode().strip()

        index('read-tree', parent)
        index('add', '-A', '--', *sorted(changed))
        tree = index('write-tree')
        if tree == git('rev-parse', 'HEAD^{tree}').decode().strip():
            raise RuntimeError('For a clean commit use run')
        # Report before commit without turning a documentation warning into test evidence.
        changes, tracked = tree_diff(tree, parent, root=checkout)
        documentation.show(documentation.analyze(checkout, parent, tree, changes, tracked), enforce=False)
        snapshot = state / f'snapshot-{parent}-{tree}'
        snapshot.mkdir(parents=True, mode=0o700, exist_ok=True)
        with (snapshot / 'lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            pending = snapshot / 'incomplete'
            if pending.exists():
                for old in snapshot.glob('*.json'):
                    old.unlink()
            pending.touch()
            git('read-tree', '--reset', '-u', tree, root=checkout)
            ROOT = checkout
            try:
                side = next(iter(commands))
                selection(side, commands[side][len(COMMANDS[side]):])
                prepare(ROOT, common, side, os.environ.get('EVERYDAYAI_PYTHON_BIN', 'python3.12'))
                record = run_record(snapshot, 'snapshot-' + parent, commands, scope, True)
                if record['candidate']['tree'] != tree:
                    raise RuntimeError('Snapshot changed')
                pending.unlink()
                print(f'RELEASE_TESTS snapshot parent={parent} tree={tree}')
            finally:
                ROOT = source


def bind_snapshot(state, commit, interrupted):
    """Consume once, only for the exact first generation child and complete tree."""
    parents = git('show', '-s', '--format=%P', commit).decode().split()
    if len(parents) != 1:
        return
    parent = parents[0]
    tree = git('rev-parse', commit + '^{tree}').decode().strip()
    snapshot = state.parent / f'snapshot-{parent}-{tree}'
    if not snapshot.is_dir():
        return
    with (snapshot / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        pending = snapshot / 'incomplete'
        invalid = interrupted or pending.exists()
        pending.touch()
        for path in snapshot.glob('targeted-*.json'):
            if not invalid:
                try:
                    record = json.loads(path.read_bytes())
                    old = record['candidate']
                    side = record['scope'].removeprefix('targeted-')
                    files = old['commands'][side][len(COMMANDS[side]):]
                    expected = identity(selection(side, files), False, commit)
                    if files and matches(record, dict(expected, commit='snapshot-' + parent),
                                         'targeted-' + side):
                        record['snapshot'] = record['fingerprint']
                        record['candidate'] = expected
                        save(state / ('bound-' + record['snapshot'] + '.json'), record)
                except (KeyError, TypeError, ValueError, OSError, RecursionError):
                    pass
            path.unlink()
        pending.unlink()


def main():
    def interrupt(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupt)
    parser = argparse.ArgumentParser()
    parser.add_argument('scope', choices=['full', *COMMANDS])
    parser.add_argument('mode', choices=['run', 'reuse', 'auto', 'develop', 'prepare'])
    parser.add_argument('--file', action='append', default=[])
    parser.add_argument('--base')
    parser.add_argument('--commit')
    args = parser.parse_args()
    commands = selection(args.scope, args.file)
    scope = 'targeted-' + args.scope if args.file else args.scope
    commit = head()
    if args.mode == 'auto' and (args.scope != 'full' or args.commit != commit):
        parser.error('Automatic selection requires the locked candidate')
    common = Path(git('rev-parse', '--path-format=absolute', '--git-common-dir').decode().strip())
    if args.mode == 'prepare':
        # Explicit release options keep full tests/reuse instead of calling impact.analyze.
        base = os.environ.get('EVERYDAYAI_DOCUMENT_BASE')
        if base:
            if os.environ.get('EVERYDAYAI_RELEASE_COMMIT') != commit:
                raise RuntimeError('Document check requires the locked candidate')
            changes, tracked = candidate_diff(commit, base)
            emit_plan(f'RELEASE_PLAN base={base} commit={commit} mode=prepare')
            documentation.show(documentation.analyze(ROOT, base, commit, changes, tracked), emit=emit_plan)
        parallel(commands, lambda side: prepare(ROOT, common, side, sys.executable))
        return
    state = common / 'release-tests'
    if args.mode == 'develop':
        if not args.file:
            parser.error('Development evidence requires explicit test files')
        develop(common, state, commit, commands, scope)
        return
    state.mkdir(mode=0o700, exist_ok=True)
    state = state / commit
    state.mkdir(mode=0o700, exist_ok=True)
    pending = state / 'incomplete'
    with (state / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if head() != commit:
            raise RuntimeError('Candidate changed while waiting for tests')
        # A failed or interrupted attempt invalidates all older passes.
        interrupted = pending.exists()
        invalid = state / 'needs-full'
        if interrupted:
            invalid.touch()
            for old in state.glob('*.json'):
                old.unlink()
        pending.touch()
        if args.mode == 'auto':
            bind_snapshot(state, commit, interrupted)
            automatic(state, commit, args.base)
        else:
            if os.environ.get('EVERYDAYAI_PLATFORM_SKILL_TARGETS'):
                from impact import platform_targets_from_env
                verify_platform_targets(platform_targets_from_env())
            run_record(state, commit, commands, scope, bool(args.file), args.mode == 'reuse')
        if invalid.exists() and scope == 'full':
            current = identity(COMMANDS, False, commit)
            if all(coverage(state, current, side, None)[2] for side in COMMANDS):
                invalid.unlink()
        pending.unlink()


if __name__ == '__main__':
    main()
