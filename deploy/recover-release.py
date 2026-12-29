"""Explicit, fail-closed recovery on the production management connection.

Invoked only by release.sh --recover-lock with an independently identified failed
commit. Never records successful provenance and never executes a migration.
"""
import argparse
from contextlib import contextmanager
import base64
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile

APP = Path('/var/www/everydayai')


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def check_owner(lock, expected):
    require(not lock.is_symlink() and lock.is_dir(), 'Release lock missing or unsafe')
    owner = lock / 'owner'
    require(not owner.is_symlink() and owner.read_text().strip() == expected,
            'Release owner changed; preserve the lock')


def active_writers():
    writers = []
    for entry in Path('/proc').iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            cmd = (entry / 'cmdline').read_bytes().split(b'\0')
            exe = Path(cmd[0].decode()).name
            arguments = b' '.join(cmd[1:]).decode(errors='replace')
            # Normal application Python workers are not deployment writers.
            if exe in ('rsync', 'pip', 'pip3', 'psql') or (
                    exe in ('bash', 'sh', 'python', 'python3', 'python3.11') and
                    any(x in arguments for x in ('deploy/deploy.sh', 'deploy/release.sh',
                                                 'scheduled-task-drain.py', 'pip install'))):
                writers.append(int(entry.name))
            if (exe in ('bash', 'sh') and (not arguments.strip() or cmd[1:3] == [b'-s', b'--'])) or (exe.startswith('python') and cmd[1:2] == [b'-']):
                writers.append(int(entry.name))
        except (FileNotFoundError, ProcessLookupError, PermissionError, IndexError):
            continue
    return sorted(set(writers))


def validate_manifest(app, manifest, *, allow_absent=False):
    require(bool(manifest), 'Failed candidate source manifest is empty')
    for name, expected in manifest.items():
        path = Path(name)
        require(name.startswith(('backend/', 'deploy/')) and '..' not in path.parts
                and not path.is_absolute() and not any(p.startswith('.env') or p == 'config.env' for p in path.parts), 'Unsafe evidence path')
        target = app / path
        if allow_absent and expected is None:
            require(not target.exists() and not target.is_symlink()
                    and target.parent.resolve().is_relative_to(app.resolve()),
                    'Pre-mutation candidate file already exists: ' + name)
            continue
        require(not target.is_symlink() and target.is_file() and target.resolve().is_relative_to(app.resolve()), 'Failed candidate file missing or unsafe: ' + name)
        require(hashlib.sha256(target.read_bytes()).hexdigest() == expected,
                'Production differs from the identified failed candidate: ' + name)


def validate_partial_sync(app, proof):
    require(re.fullmatch(r'[a-f0-9]{40}', proof.get('baseline_commit', '')), 'Partial-sync baseline missing')
    log = proof.get('local_log', {})
    require(re.fullmatch(r'[a-f0-9]{64}', log.get('sha256', '')) and log.get('stages') in (
            ['preflight','tests_and_build','remote_mutation','frontend_sync'],
            ['preflight','tests_and_build','remote_mutation','frontend_sync','backend_sync']),
            'Partial-sync stage evidence invalid')
    files, baseline = proof['files'], proof.get('baseline_files', {})
    require(bool(files) and files.keys() == baseline.keys(), 'Partial-sync evidence incomplete')
    observed = {}
    for name, candidate in files.items():
        require(isinstance(candidate, str) and re.fullmatch(r'[a-f0-9]{64}', candidate) and
                (baseline[name] is None or isinstance(baseline[name], str) and re.fullmatch(r'[a-f0-9]{64}', baseline[name])),
                'Partial-sync file digest invalid')
        require(not name.startswith('backend/migrations/'), 'Partial-sync migration change prohibited')
        # Validate path safety before inspecting absence or bytes; no symlink is accepted.
        try:
            validate_manifest(app, {name: candidate})
            observed[name] = candidate
        except RuntimeError:
            validate_manifest(app, {name: baseline[name]}, allow_absent=True)
            observed[name] = baseline[name]
    return observed


def database_snapshot(app):
    import psycopg
    from dotenv import dotenv_values
    expected = json.loads((app / '.production-database-identity.json').read_text())
    with psycopg.connect(dotenv_values(app / 'backend/.env')['DATABASE_URL'], connect_timeout=10) as c:
        c.execute('SET TRANSACTION READ ONLY')
        identity = c.execute('SELECT current_database(), oid FROM pg_database WHERE datname=current_database()').fetchone()
        require(identity == (expected['database'], expected['database_oid']), 'Database identity mismatch')
        active = c.execute("SELECT count(*) FROM pg_stat_activity WHERE pid<>pg_backend_pid() "
                           "AND state='active' AND (query ILIKE '%deployment_schema_migrations%' "
                           "OR query ~* '(CREATE|ALTER|DROP)[[:space:]]+(TABLE|FUNCTION|INDEX)')").fetchone()[0]
        require(active == 0, 'Database writer still active')
        ledger = c.execute('SELECT migration_path,checksum FROM public.deployment_schema_migrations ORDER BY migration_path').fetchall()
        c.rollback()
    return ledger


def verify_docs(app, lock, owner, failed, branch, proof):
    """Check the exact interruption point and deployed files under both guards."""
    require(proof.get('owner') == owner and proof.get('branch') == branch
            and proof.get('failed_commit') == failed, 'Recovery identity mismatch')
    require(re.fullmatch(r'\d{14}-\d+-\d+-\d+', owner), 'Invalid original lock')
    names = {'backend/main.py', 'backend/requirements.txt', 'deploy/release.sh',
             'deploy/release-coordination.sh', 'deploy/recovery-evidence.py', 'deploy/recover-release.py'}
    if proof['recovery_mode'] in ('synced_docs','synced_docs_v2'):
        names.add('deploy/deploy.sh')
        log = proof.get('local_log', {})
        pid = owner.split('-')[1]
        require(re.fullmatch('[a-f0-9]{40}', proof.get('baseline_commit', ''))
                and re.fullmatch(r'\d{8}T\d{6}Z-' + failed + '-' + pid + r'\.log', log.get('name', ''))
                and re.fullmatch('[a-f0-9]{64}', log.get('sha256', ''))
                and log.get('stages') == ['preflight', 'tests_and_build', 'remote_mutation', 'frontend_sync',
                                          'backend_sync', 'database_migrations', 'services_and_readiness'],
                'Synced docs stage evidence invalid')
        attempt = lock/'attempt'
        expected = {lock/'owner', attempt}
        if proof['recovery_mode']=='synced_docs_v2':
            expected.update({lock/'baseline', lock/'mutation'})
            candidate(app,owner,failed,branch)
        require(set(lock.iterdir()) == expected
                and attempt.is_file() and not attempt.is_symlink()
                and attempt.read_bytes() == f'commit={failed}\nsource={branch}\n'.encode()
                and not os.path.lexists(app/'.release-provenance') and not os.path.lexists(app/'.release-recovery'),
                'Missing or changed attempt, unexpected lock metadata or production record')
    else:
        verify_before_attempt(app, lock, owner, failed, branch, proof)
    require(set(proof['files']) == names, 'Incomplete production file evidence')
    validate_manifest(app, proof['files'])


def verify_before_attempt(app, lock, owner, failed, branch, proof):
    stamp = datetime.datetime.strptime(owner[:14], '%Y%m%d%H%M%S').replace(tzinfo=datetime.timezone.utc)
    when = int(stamp.timestamp())
    expected_push = f'{failed} refs/remotes/origin/{branch}@{{{when}}} update by push'
    require(proof.get('push') == expected_push, 'Task push does not match original lock')
    require(list(lock.iterdir()) == [lock/'owner'] and not os.path.lexists(app/'.release-recovery'),
            'Attempt, prior recovery or unexpected lock metadata present')
    created = (lock/'owner').stat().st_mtime
    require(when <= created <= when + 60 and lock.stat().st_mtime_ns == (lock/'owner').stat().st_mtime_ns,
            'Lock creation time or contents changed')
    marker = app/'.release-provenance'
    require(marker.is_file() and not marker.is_symlink() and marker.stat().st_mtime < created,
            'Missing or changed previous provenance')
    fields = dict(line.split('=', 1) for line in marker.read_text().splitlines() if '=' in line)
    require(fields.get('mode') == 'preview' and fields.get('commit') == proof['previous_commit']
            and fields.get('source') == proof['previous_source'] and fields.get('source') != branch
            and re.fullmatch('[a-f0-9]{40}', proof['previous_commit'])
            and re.fullmatch('[a-f0-9]{40}', proof['baseline_commit']),
            'Previous production identity mismatch')


# These roots mirror release_compatibility.artifact. Hash the installed tree
# locally, never execute code imported from a possibly partial installation.
def installed_build(app):
    import fnmatch
    roots = [('backend','backend',('venv','__pycache__','*.pyc','.env*','*.log','*.db',
                                  '*.sqlite','*.sqlite3','.pytest_cache','.coverage')),
             ('deploy','deploy',('.env*','config.env')),
             ('frontend','frontend/dist',('node_modules','.env','.env.local'))]
    def walk(folder, logical, patterns):
        require(folder.is_dir() and not folder.is_symlink(), 'Unsafe deployment directory')
        for path in sorted(folder.iterdir()):
            name = logical + '/' + path.name
            if any(fnmatch.fnmatchcase(path.name, p) for p in patterns):
                continue
            if (name == 'backend/external/mediacrawler'
                    or logical == 'backend/scripts' and
                    (path.name.startswith('xl_update_lab.') or path.name == 'xl_update_store.py')):
                continue
            require(not path.is_symlink(), 'Unsafe installed artifact')
            if path.is_dir():
                if logical.split('/')[0] == 'backend' and path.name in ('coverage','tmp','outputs'):
                    continue
                yield from walk(path, name, patterns)
            else:
                yield name, path.stat().st_mode & 0o777, fingerprint(path)
    items = []
    for physical, logical, patterns in roots:
        entries = list(walk(app/physical, logical, patterns))
        require(entries, 'Incomplete deployed artifact')
        items.extend(entries)
    return digest(items)


def fingerprint(path):
    require(path.is_file() and not path.is_symlink(), 'Missing or unsafe baseline file')
    return hashlib.sha256(path.read_bytes()).hexdigest()


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(',',':'), allow_nan=False).encode()).hexdigest()


def unique(pairs):
    result = dict(pairs)
    require(len(result)==len(pairs), 'Ambiguous maintenance metadata')
    return result


def read_record(path):
    fingerprint(path)
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def once(path, body):
    """Publish a complete immutable record without replacing an existing one."""
    import secrets
    temp = path.parent / ('.pending-' + secrets.token_hex(16))
    with os.fdopen(os.open(temp, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600), 'wb') as f:
        f.write(body)
        f.flush()
        os.fsync(f.fileno())
    os.link(temp, path)
    temp.unlink()
    directory = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def baseline(app):
    def optional(name):
        return fingerprint(app/name) if os.path.lexists(app/name) else None
    return dict(marker=optional('.release-provenance'), receipt=optional('.release-recovery'),
                files=installed_build(app), database=fingerprint(app/'.production-database-identity.json'),
                config=fingerprint(app/'backend/.env'), ledger=[list(row) for row in database_snapshot(app)])


def identity(app, owner, failed, branch):
    require(os.geteuid()==0 and re.fullmatch(r'\d{14}-\d+-\d+-\d+', owner)
            and re.fullmatch('[a-f0-9]{40}', failed)
            and re.fullmatch(r'codex/task/[A-Za-z0-9_.-]+', branch), 'Invalid task identity')
    lock = Path(str(app)+'.release-lock')
    check_owner(lock, owner)
    return lock, f'commit={failed}\nsource={branch}\n'.encode()


def original(app, owner, failed, branch):
    lock, expected = identity(app, owner, failed, branch)
    require(not (lock/'attempt').is_symlink() and (lock/'attempt').is_file()
            and (lock/'attempt').read_bytes()==expected, 'Original attempt changed')
    record = read_record(lock/'baseline')
    require(record['owner']==owner and record['commit']==failed and record['source']==branch,
            'Wrong original release')
    return lock, record['snapshot']


def unchanged(app, owner, failed, branch):
    lock, before = original(app, owner, failed, branch)
    require({p.name for p in lock.iterdir()}=={'owner','attempt','baseline'} and
            before==baseline(app), 'Baseline changed or mutation started')


def checkpoint(owner, failed, branch, app=APP):
    lock, body = identity(app, owner, failed, branch)
    if {p.name for p in lock.iterdir()} != {'owner'}:
        unchanged(app, owner, failed, branch)
        return
    require(not active_writers(), 'Deployment writer still active')
    snapshot = baseline(app)
    check_owner(lock, owner)
    once(lock/'baseline', json.dumps(dict(owner=owner,commit=failed,source=branch,
                                           snapshot=snapshot)).encode())
    once(lock/'attempt', body)


def begin_mutation(owner, failed, branch, request, app=APP):
    unchanged(app, owner, failed, branch)
    lock, _ = identity(app, owner, failed, branch)
    require(request['target']==failed and request['mode']=='preview' and request['source']==branch
            and request['lock']==hashlib.sha256(owner.encode()).hexdigest(), 'Unbound change request')
    once(lock/'mutation', json.dumps(request, sort_keys=True).encode())


SERVICES = dict(api='everydayai-backend',sync='everydayai-sync',wecom='everydayai-wecom',
                actor='everydayai-conversation-actor')


def healthy():
    for unit in (*SERVICES.values(), 'nginx'):
        require(subprocess.run(['systemctl','is-active','--quiet',unit]).returncode == 0,
                'Service not active: ' + unit)
    require(subprocess.run(['curl','--fail','--silent','--max-time','10','-o','/dev/null',
                            'http://127.0.0.1:8000/api/health']).returncode == 0, 'Application is not ready')


def candidate(app, owner, failed, branch):
    lock, before = original(app, owner, failed, branch)
    require({p.name for p in lock.iterdir()}=={'owner','attempt','baseline','mutation'}, 'Unrecognized release state')
    request = read_record(lock/'mutation')
    require(request['scope']=='full' and request['target']==failed and request['source']==branch
            and request['mode']=='preview' and request['lock']==hashlib.sha256(owner.encode()).hexdigest()
            and not os.path.lexists(app/'.release-provenance'), 'Paused recovery requires a full interrupted switch')
    require(installed_build(app)==request['build'], 'Installed build differs from approved version')
    require(before['database']==fingerprint(app/'.production-database-identity.json')
            and before['config']==fingerprint(app/'backend/.env'), 'Database or configuration changed')
    expected = dict(before['ledger'])
    for path, checksum in request['migrations']:
        require(re.fullmatch('backend/migrations/[0-9]{3}_[a-zA-Z0-9_]+[.]sql',path)
                and checksum==fingerprint(app/path) and expected.setdefault(path,checksum)==checksum,
                'Invalid migration plan')
    actual = database_snapshot(app)
    require(len(actual)==len(expected) and dict(actual)==expected, 'Incomplete or unexpected migrations')
    return request


def c2_receipt(phase, challenge):
    # Host-owned endpoint independently checks approval, generation, old-process
    # isolation and real consumption counters. No local success fallback.
    raw = subprocess.check_output(['/usr/local/libexec/everydayai-release-maintenance-v1',
                                   'paused-'+phase], input=json.dumps(challenge).encode(), timeout=25)
    return json.loads(raw, object_pairs_hook=unique)


def fresh(proof):
    import time
    require(type(proof['issued']) is int and type(proof['expires']) is int
            and proof['issued'] <= int(time.time()) < proof['expires'] <= proof['issued'] + 60,
            'Stale maintenance proof')


def paused(phase, owner, request):
    import secrets
    challenge = dict(owner=owner, request=request, nonce=secrets.token_hex(24))
    proof = c2_receipt(phase, challenge)
    require(digest(proof['challenge'])==digest(challenge) and proof['approved'] is True
            and re.fullmatch('[A-Za-z0-9_-]{1,128}',proof['generation'])
            and proof['open'] is False and all(type(proof[k]) is int and proof[k]==0
            for k in ('claims','effects')), 'Pause not confirmed')
    fresh(proof)
    return proof


def service_pid(unit):
    pid = int(subprocess.check_output(['systemctl','show','--value','-p','MainPID',unit]))
    require(pid>1, 'No service process')
    return pid


def service_processes(role, unit):
    main = service_pid(unit)
    if role!='api':
        return [main]
    # The installed unit launches uvicorn with two workers. Its supervisor is
    # not an ASGI consumer. Check direct workers in the same control group.
    proc = Path('/proc')/str(main)
    require(b'uvicorn' in (proc/'cmdline').read_bytes(), 'Unexpected API launcher')
    children = (proc/'task'/str(main)/'children').read_text().split()
    workers = []
    for value in children:
        child = Path('/proc')/value
        args = (child/'cmdline').read_bytes()
        if b'multiprocessing.resource_tracker' in args:
            continue
        require(b'multiprocessing.spawn' in args and (child/'cgroup').read_bytes()==(proc/'cgroup').read_bytes(),
                'Unexpected API child')
        workers.append(int(value))
    require(len(workers)==2, 'Incomplete API service')
    return sorted(workers)


def process_gate(pid, generation, build):
    fields = dict(row.split(b'=',1) for row in (Path('/proc')/str(pid)/'environ').read_bytes().split(b'\0') if row.startswith((b'EVERYDAYAI_RELEASE_GATE=', b'EVERYDAYAI_RELEASE_BUILD=', b'EVERYDAYAI_RELEASE_GENERATION=')))
    require(fields.get(b'EVERYDAYAI_RELEASE_GENERATION')==generation.encode()
            and fields.get(b'EVERYDAYAI_RELEASE_BUILD')==build.encode(), 'Process generation mismatch')
    path = Path(os.fsdecode(fields[b'EVERYDAYAI_RELEASE_GATE']))
    require(path==Path('/run/everydayai/release-gate.json') and path.resolve()==path and path.stat().st_uid==0
            and not path.stat().st_mode & 0o022 and path.parent.stat().st_uid==0
            and not path.parent.stat().st_mode & 0o022 and path.stat().st_nlink==1, 'Untrusted gate')
    return path


def verify_paused(owner, request, generation):
    healthy()
    proof = paused('verify', owner, request)
    pids = {role:service_processes(role,unit) for role,unit in SERVICES.items()}
    unique_pids = {pid for values in pids.values() for pid in values}
    require(proof['generation']==generation and len(unique_pids)==5
            and proof['processes']==pids, 'Unexpected service inventory')
    paths = {process_gate(pid,generation,request['build']) for pid in unique_pids}
    require(len(paths)==1, 'Inconsistent gate')
    gate = read_record(paths.pop())
    fresh(gate)
    require(set(gate)=={'issued','expires','open','generation','build','processes'}
            and gate['open'] is False and gate['generation']==generation and gate['build']==request['build']
            and gate['processes']==pids, 'Gate does not match live services')
    fresh(proof)
    return proof


def paused_recovery(owner, failed, branch, app=APP):
    """An explicit paused start never archives, clears a lock or restores admission."""
    with guards():
        request = candidate(app,owner,failed,branch)
        prepare = paused('prepare',owner,request)
        require(not active_writers(), 'Writer appeared during recovery')
        check_owner(Path(str(app)+'.release-lock'),owner)
        fresh(prepare)
        subprocess.run(['systemctl','start',*SERVICES.values()],check=True,timeout=60)
        require(candidate(app,owner,failed,branch)==request, 'Changed during paused start')
        verify_paused(owner,request,prepare['generation'])
        check_owner(Path(str(app)+'.release-lock'),owner)
        require(not active_writers(), 'Writer appeared during recovery')
        print('RELEASE_PAUSE_RESULT status=healthy_paused lock=retained')


@contextmanager
def guards():
    with open('/tmp/everydayai-release-recovery.lock', 'a') as gate, open('/tmp/everydayai-schema-migrations.lock', 'a') as migration:
        fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(migration, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(not active_writers(), 'Deployment writer still active')
        yield


def recover(owner, failed_commit, branch, manifest, app=APP):
    require(os.geteuid() == 0, 'Recovery requires the existing management connection')
    require(re.fullmatch(r'[A-Za-z0-9-]+', owner), 'Invalid owner')
    require(re.fullmatch(r'[a-f0-9]{40}', failed_commit), 'Full failed commit required')
    require(re.fullmatch(r'codex/task/[A-Za-z0-9_.-]+', branch), 'Original task required')
    lock = Path(str(app) + '.release-lock')
    check_owner(lock, owner)
    attempt = lock / 'attempt'
    if attempt.exists():
        require(attempt.is_file() and not attempt.is_symlink(), 'Unsafe recorded attempt')
        fields = dict(line.split('=', 1) for line in attempt.read_text().splitlines() if '=' in line)
        require(fields.get('commit') == failed_commit and fields.get('source') == branch,
                'Failed candidate does not match the recorded attempt')
    # Nonblocking checks: do not wait on a live migration, and keep both handles
    # through the atomic archival of the old lock.
    with guards():
        marker = app / '.release-provenance'
        pre_mutation = manifest.get('recovery_mode') == 'pre_mutation'
        partial_sync = manifest.get('recovery_mode') == 'partial_sync'
        docs = manifest.get('recovery_mode') in ('before_attempt_docs', 'synced_docs', 'synced_docs_v2')
        proof = manifest if pre_mutation or partial_sync or docs else None
        files = proof['files'] if proof else manifest
        if docs:
            verify_docs(app, lock, owner, failed_commit, branch, proof)
        elif pre_mutation:
            require(attempt.exists(), 'Pre-mutation recovery requires the recorded attempt')
            unchanged(app, owner, failed_commit, branch)
            require(re.fullmatch(r'[a-f0-9]{40}', proof.get('previous_commit', '')),
                    'Previous production commit missing')
            local_log = proof.get('local_log', {})
            require(re.fullmatch(r'[a-f0-9]{64}', local_log.get('sha256', ''))
                    and local_log.get('stages') in (['checkpoint'],['preflight'], ['preflight','tests_and_build']),
                    'Pre-mutation stage evidence invalid')
            require(marker.is_file() and not marker.is_symlink(), 'Previous provenance missing')
            fields = dict(line.split('=', 1) for line in marker.read_text().splitlines() if '=' in line)
            require(fields.get('commit') == proof['previous_commit'], 'Production changed since pre-mutation failure')
            if proof.get('previous_source') is not None:
                require(fields.get('source')==proof['previous_source']==branch,
                        'Unaccepted production source differs from original task')
        elif marker.exists():
            fields = dict(line.split('=', 1) for line in marker.read_text().splitlines() if '=' in line)
            require(fields.get('source') == branch, 'Another task has production provenance; do not recover it')
        if partial_sync:
            require(attempt.exists(), 'Partial-sync recovery requires the recorded attempt')
            files = validate_partial_sync(app, proof)
        elif not docs:
            validate_manifest(app, files, allow_absent=pre_mutation)
        ledger = database_snapshot(app)
        if pre_mutation:
            require(not any(path in files and files[path] is None for path, _ in ledger),
                    'Failed candidate migration was already applied')
        switched = manifest.get('recovery_mode')=='synced_docs_v2' or not (pre_mutation or docs)
        if switched:
            require(not partial_sync and files and all(isinstance(v,str) for v in files.values()),
                    'Partial installation requires separately reviewed repair under the existing lock')
            require(not os.path.lexists(app/'.release-recovery'), 'Prior recovery marker needs separate review')
            request = candidate(app,owner,failed_commit,branch)
            prepare = paused('prepare',owner,request)
            initial_verify = verify_paused(owner,request,prepare['generation'])
        else:
            healthy()
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        evidence = app / '.incident-evidence' / ('release-recovery-' + stamp + '-' + owner)
        evidence.mkdir(parents=True, mode=0o700)
        with tarfile.open(evidence / 'files.tar.gz', 'w:gz') as archive:
            for name in files:
                if (app / name).is_file():
                    archive.add(app / name, arcname=name, recursive=False)
            if marker.exists():
                archive.add(marker, arcname='.release-provenance', recursive=False)
            if (app / 'frontend').is_dir():
                archive.add(app / 'frontend', arcname='frontend')
        receipt = dict(owner=owner, failed_commit=failed_commit, source=branch,
                       recovered_at=stamp, manifest=manifest, observed_files=files, migrations=ledger,
                       evidence=str(evidence), status='recovered_not_deployed')
        if switched:
            digest_file = hashlib.sha256()
            with (evidence/'files.tar.gz').open('rb') as bundle:
                for chunk in iter(lambda: bundle.read(1024*1024), b''):
                    digest_file.update(chunk)
                os.fsync(bundle.fileno())
            receipt['bundle_sha256']=digest_file.hexdigest()
        once(evidence/'recovery.json',json.dumps(receipt, indent=2).encode())
        for item in evidence.iterdir():
            item.chmod(0o600)
        check_owner(lock, owner)
        require(not active_writers(), 'Writer appeared during recovery')
        # Receipt is written while the original lock still exists. If rename
        # fails, no next publisher can acquire the old lock.
        if docs:
            verify_docs(app, lock, owner, failed_commit, branch, proof)
        if pre_mutation:
            unchanged(app, owner, failed_commit, branch)
            healthy()
        if switched:
            require(candidate(app,owner,failed_commit,branch)==request, 'Candidate changed before archive')
            final_verify = verify_paused(owner,request,prepare['generation'])
            require(initial_verify['processes']==final_verify['processes']
                    and initial_verify['challenge']['nonce']!=final_verify['challenge']['nonce'],
                    'Changed processes or repeated pause proof')
            receipt['archive_verify']=final_verify
        check_owner(lock, owner)
        require(not active_writers(), 'Writer appeared during recovery')
        if switched:
            fresh(final_verify)
            once(app / '.release-recovery', json.dumps(receipt).encode())
            fresh(final_verify)
        else:
            temporary = app / ('.release-recovery.tmp.' + owner)
            once(temporary, json.dumps(receipt).encode())
            os.replace(temporary, app / '.release-recovery')
        os.rename(lock, evidence / 'release-lock')
        for directory in (app, evidence, lock.parent):
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        print('RELEASE_RECOVERY_RESULT status=success failed_commit=' + failed_commit + ' evidence=' + str(evidence))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--operation',choices=('checkpoint','mutation','paused','recover'),default='recover')
    parser.add_argument('owner'); parser.add_argument('failed_commit'); parser.add_argument('branch'); parser.add_argument('manifest',nargs='?')
    args = parser.parse_args()
    try:
        key = args.owner, args.failed_commit, args.branch
        if args.operation == 'paused':
            paused_recovery(*key)
        elif args.operation == 'recover':
            recover(*key, json.loads(base64.b64decode(args.manifest,validate=True)))
        else:
            with guards():
                if args.operation == 'checkpoint':
                    checkpoint(*key)
                else:
                    begin_mutation(*key, json.loads(base64.b64decode(args.manifest,validate=True)))
    except Exception as error:
        raise SystemExit('RELEASE_RECOVERY_FAILED ' + str(error))
