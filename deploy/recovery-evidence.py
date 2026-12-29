"""Bind controlled release recovery to Git sources and private execution evidence.

Missing/ambiguous evidence retains the original failed-candidate recovery contract.
This helper never writes production and cannot declare a deployment successful.
"""
import argparse
import base64
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args])


def check_publishers(pid):
    try:
        os.kill(pid,0)
    except ProcessLookupError:
        pass
    else:
        raise RuntimeError('Original local publisher may still be running')
    ancestors={os.getpid()}
    current=os.getppid()
    # Exclude the current recover command, but never another publisher.
    rows=subprocess.check_output(['ps','-axo','pid=,ppid=,args='],text=True).splitlines()
    processes={int(v[0]):(int(v[1]),v[2]) for row in rows if len(v:=row.strip().split(None,2))==3}
    while current in processes and current not in ancestors:
        ancestors.add(current);current=processes[current][0]
    if any(pid not in ancestors and ('bash deploy/deploy.sh' in command or 'bash deploy/release.sh' in command)
           for pid,(_,command) in processes.items()):
        raise RuntimeError('Another local publisher may still be running')


def docs_manifest(repo, main, failed, *, synced=False):
    """Prove the entire diff is documentation before using unchanged source files."""
    paths = git(repo, 'diff', '--name-only', '-z', '--no-renames', main, failed).split(b'\0')[:-1]
    allowed = rb'(AGENTS\.md|docs/development/[A-Za-z0-9_-]+\.md|\.agents/skills/[a-z0-9-]+/SKILL\.md)'
    if not paths or any(not re.fullmatch(allowed, name) for name in paths):
        raise RuntimeError('Only documentation and skill changes may use docs recovery')
    for name in paths:
        old = git(repo, 'ls-tree', main, '--', name.decode())
        new = git(repo, 'ls-tree', failed, '--', name.decode())
        if not new.startswith(b'100644 blob ') or (old and not old.startswith(b'100644 blob ')):
            raise RuntimeError('Unexpected file type or deletion')
    names = ('backend/main.py', 'backend/requirements.txt', 'deploy/release.sh',
             'deploy/release-coordination.sh', 'deploy/recovery-evidence.py', 'deploy/recover-release.py')
    if synced:
        names += ('deploy/deploy.sh',)
    return {name: hashlib.sha256(git(repo, 'show', failed+':'+name)).hexdigest() for name in names}


def before_attempt(repo, owner, failed, previous, previous_source):
    """Explicit legacy recovery only for a uniquely correlated docs-only push."""
    match = re.fullmatch(r'(\d{14})-(\d+)-\d+-\d+', owner)
    if not match or not re.fullmatch('[a-f0-9]{40}', previous):
        raise RuntimeError('Missing owner or previous production commit')
    check_publishers(int(match[2]))
    branch = git(repo, 'symbolic-ref', '--short', 'HEAD').decode().strip()
    for ref in (branch, previous_source):
        if not re.fullmatch(r'codex/task/[A-Za-z0-9_.-]+', ref):
            raise RuntimeError('Missing task identity')
    common = Path(git(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir').decode().strip())
    if any((common/'release-logs').glob('*-'+failed+'-*.log')):
        raise RuntimeError('Executor evidence present; use normal recovery')

    def rev(ref):
        return git(repo, 'rev-parse', '--verify', ref).decode().strip()

    main = rev('refs/remotes/origin/main')
    if (previous_source == branch or rev('HEAD') != failed
            or rev('refs/remotes/origin/'+branch) != failed
            or rev('refs/remotes/origin/'+previous_source) != previous
            or git(repo, 'show', '-s', '--format=%P', failed).decode().strip() != main
            or rev(main+'^{tree}') != rev(previous+'^{tree}')):
        raise RuntimeError('Task or accepted production baseline mismatch')
    subprocess.run(['git', '-C', str(repo), 'merge-base', '--is-ancestor', previous, main], check=True)
    files = docs_manifest(repo, main, failed)

    # Lock id is minted immediately after the push. Never guess a nearby push.
    stamp = datetime.datetime.strptime(match[1], '%Y%m%d%H%M%S').replace(tzinfo=datetime.timezone.utc)
    suffix = '@{'+str(int(stamp.timestamp()))+'} update by push'
    updates = git(repo, 'reflog', 'show', '--all', '--date=unix', '--format=%H %gD %gs').decode().splitlines()
    pushes = [line for line in updates if line.endswith(suffix)]
    if pushes != [failed+' refs/remotes/origin/'+branch+suffix]:
        raise RuntimeError('No unique task push at lock creation')
    return dict(recovery_mode='before_attempt_docs', owner=owner, failed_commit=failed,
                branch=branch, previous_commit=previous, previous_source=previous_source,
                baseline_commit=main, push=pushes[0], files=files)


def evidence(repo, owner, failed, previous, previous_source=None):
    base=git(repo,'merge-base','origin/main',failed).decode().strip()
    paths=git(repo,'diff','--name-only','--diff-filter=AM',base,failed,'--','backend/','deploy/').decode().splitlines()
    candidate={p:hashlib.sha256(git(repo,'show',failed+':'+p)).hexdigest() for p in paths}
    match=re.fullmatch(r'\d{14}-(\d+)-\d+-\d+',owner)
    if not match:
        return candidate
    common=Path(git(repo,'rev-parse','--path-format=absolute','--git-common-dir').decode().strip())
    logs=list((common/'release-logs').glob('*-'+failed+'-'+match[1]+'.log'))
    if len(logs)!=1:
        return candidate
    log=logs[0]
    if not log.is_file() or log.is_symlink() or log.stat().st_uid!=os.getuid() or log.stat().st_mode & 0o077:
        raise RuntimeError('Private release log ownership or permissions invalid')
    raw=log.read_bytes()
    stages=re.findall(rb'^DEPLOY_STAGE stage=([^\r\n ]+)',raw,re.M)
    journaled = stages[:1]==[b'checkpoint']
    if len(stages)>1 and journaled:
        stages=stages[1:]
    if not candidate and stages == [b'preflight', b'tests_and_build', b'remote_mutation', b'frontend_sync',
                                    b'backend_sync', b'database_migrations', b'services_and_readiness']:
        check_publishers(int(match[1]))
        branch = git(repo, 'symbolic-ref', '--short', 'HEAD').decode().strip()
        if previous or not re.fullmatch(r'codex/task/[A-Za-z0-9_.-]+', branch):
            raise RuntimeError('Unexpected production marker or missing task identity')
        if (git(repo, 'rev-parse', 'HEAD', 'refs/remotes/origin/'+branch, 'refs/remotes/origin/main')
                .decode().splitlines() != [failed, failed, base]
                or git(repo, 'show', '-s', '--format=%P', failed).decode().strip() != base):
            raise RuntimeError('Task or main baseline mismatch')
        files = docs_manifest(repo, base, failed, synced=True)
        refs = git(repo, 'ls-remote', '--refs', 'origin', 'refs/heads/main', 'refs/heads/'+branch)
        if set(refs.decode().splitlines()) != {base+'\trefs/heads/main', failed+'\trefs/heads/'+branch}:
            raise RuntimeError('Remote task or main baseline mismatch')
        current = b'--operation checkpoint' in git(repo,'show',failed+':deploy/release.sh')
        if current != journaled:
            raise RuntimeError('Docs checkpoint inconsistent with release version')
        return dict(recovery_mode='synced_docs_v2' if journaled else 'synced_docs', owner=owner, failed_commit=failed,
                    branch=branch, baseline_commit=base, files=files,
                    local_log=dict(name=log.name, sha256=hashlib.sha256(raw).hexdigest(),
                                   stages=[v.decode() for v in stages]))
    partial_sync = stages in ([b'preflight', b'tests_and_build', b'remote_mutation', b'frontend_sync'],
                              [b'preflight', b'tests_and_build', b'remote_mutation', b'frontend_sync', b'backend_sync'])
    if not partial_sync and stages not in ([b'checkpoint'],[b'preflight'],[b'preflight',b'tests_and_build']):
        return candidate  # Later or unknown stages require complete candidate files.
    if partial_sync:
        changed=git(repo,'diff','--name-only',base,failed,'--','backend/migrations/').decode().splitlines()
        deleted=git(repo,'diff','--name-only','--diff-filter=D',base,failed,'--','backend/','deploy/').decode().splitlines()
        if changed or deleted:
            return candidate  # No partial-sync recovery for migration or deletion changes.
    check_publishers(int(match[1]))
    if partial_sync:
        alternatives={}
        for name in paths:
            exists=subprocess.run(['git','-C',str(repo),'cat-file','-e',base+':'+name],capture_output=True).returncode==0
            alternatives[name]=hashlib.sha256(git(repo,'show',base+':'+name)).hexdigest() if exists else None
        return dict(recovery_mode='partial_sync',baseline_commit=base,files=candidate,baseline_files=alternatives,
                    local_log=dict(name=log.name,sha256=hashlib.sha256(raw).hexdigest(),stages=[v.decode() for v in stages]))
    if not re.fullmatch('[a-f0-9]{40}',previous or ''):
        raise RuntimeError('Pre-mutation recovery requires the unchanged production commit')
    ancestry=['git','-C',str(repo),'merge-base','--is-ancestor',previous]
    subprocess.run(ancestry+[failed],check=True)
    main_status=subprocess.run(ancestry+['origin/main']).returncode
    if main_status not in (0,1):
        raise RuntimeError('Unknown main ancestry')
    if main_status:
        branch=git(repo,'symbolic-ref','--short','HEAD').decode().strip()
        if not re.fullmatch(r'codex/task/[A-Za-z0-9_.-]+',branch) or previous_source!=branch:
            raise RuntimeError('Unaccepted baseline belongs to another task')
    baseline={}
    for name in paths:
        exists=subprocess.run(['git','-C',str(repo),'cat-file','-e',previous+':'+name],capture_output=True).returncode==0
        baseline[name]=hashlib.sha256(git(repo,'show',previous+':'+name)).hexdigest() if exists else None
    if not baseline and journaled:
        # A docs or frontend-only change has no changed backend/deploy files.
        # Anchor this early, unchanged-state proof in the previous Git tree.
        # Missing anchors are fatal. The host independently compares the whole
        # deployment (including the frontend), original marker and ledger.
        for name in ('backend/main.py', 'deploy/release.sh', 'deploy/deploy.sh'):
            baseline[name]=hashlib.sha256(git(repo,'show',previous+':'+name)).hexdigest()
    return dict(recovery_mode='pre_mutation',previous_commit=previous,files=baseline,
                previous_source=previous_source if main_status else None,
                local_log=dict(name=log.name,sha256=hashlib.sha256(raw).hexdigest(),
                               stages=[v.decode() for v in stages]))


if __name__=='__main__':
    import sys
    if len(sys.argv)==3 and sys.argv[1]=='--check-publisher':
        task=re.fullmatch(r'\d{14}-(\d+)-\d+-\d+',sys.argv[2])
        if not task:
            raise SystemExit('Invalid publisher identity')
        check_publishers(int(task[1]))
        raise SystemExit(0)
    parser=argparse.ArgumentParser()
    for name in ('repo','owner','failed','previous'):parser.add_argument(name)
    parser.add_argument('--previous-source')
    parser.add_argument('--before-attempt', metavar='PREVIOUS_SOURCE')
    args=parser.parse_args()
    if args.before_attempt is not None:
        result = before_attempt(Path(args.repo), args.owner, args.failed, args.previous, args.before_attempt)
    else:
        result = evidence(Path(args.repo),args.owner,args.failed,args.previous,args.previous_source)
    print(base64.b64encode(json.dumps(result).encode()).decode())
