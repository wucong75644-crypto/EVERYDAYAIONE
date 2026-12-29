"""Local fake SSH host for the compatible release tests. No real SSH, PG or services."""
import contextlib
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
APP = Path(os.environ['FAKE_PRODUCTION'])
LOCK = Path(str(APP)+'.release-lock')
MARKER = APP/'.release-provenance'
BIN = '/usr/local/libexec/everydayai-release/'
PYTHON = '/var/www/everydayai/backend/venv/bin/python'
HOST = ['/opt/everydayai-release/venv/bin/python3','-IB']
C1 = '/usr/local/libexec/everydayai-release-compatibility-v1'


def need(ok):
    if not ok:
        raise SystemExit('fixture: invalid release transition at '+str(sys._getframe(1).f_lineno))


def module(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def sha(b):
    return hashlib.sha256(b).hexdigest()


def marker():
    return dict(line.split('=',1) for line in MARKER.read_text().splitlines())


def owner():
    token = (LOCK/'owner').read_text().strip()
    need(re.fullmatch(r'\d{14}-\d+-\d+-\d+',token))
    return token


def journal(token):
    need(re.fullmatch(r'\d{14}-\d+-\d+-\d+',token))
    return APP/('protocol-'+token)


def load(token, phase):
    state = json.loads(journal(token).read_text())
    need(state['events'][-1]==phase and state['owner']==token)
    return state


def record(state, phase):
    state['events'].append(phase)
    journal(state['owner']).write_text(json.dumps(state))


def recovery():
    r = module(ROOT/'deploy/recover-release.py')
    # Substitute only management identity, DB and service probes. The lock,
    # baseline, installed files, receipt and archival use the real implementation.
    r.active_writers = lambda: (APP/'writer-active').exists()
    r.database_snapshot = lambda app: json.loads((app/'ledger').read_text())
    r.guards = contextlib.nullcontext
    r.healthy = lambda: need((APP/'health').read_text()=='ok')
    return r


def checkpoint(args):
    need(len(args)==7 and args[:4]==[PYTHON,'-','--operation','checkpoint'])
    need(sys.stdin.buffer.read()==(ROOT/'deploy/recover-release.py').read_bytes())
    token, target, branch = args[4:]
    need(token==owner() and not journal(token).exists())
    for path in ('backend/fixture.txt','deploy/fixture.txt','frontend/index.html',
                 '.production-database-identity.json','backend/.env','health','ledger'):
        f=APP/path
        f.parent.mkdir(exist_ok=True)
        if not f.exists():
            f.write_text({'ledger':'[]','health':'ok'}.get(path,'fixture'))
    r=recovery()
    with patch.object(r.os,'geteuid',return_value=0):
        r.checkpoint(token,target,branch,APP)
    record(dict(owner=token,target=target,source=branch,events=[]),'checkpoint')


def recover(log):
    token=owner()
    state=json.loads(journal(token).read_text())
    need(state['events'][-1] in ('before','rejected','unsupported'))
    path=Path(log)
    need(path.is_file() and state['target'] in path.name and path.stat().st_mode&0o777==0o600)
    stages=re.findall(r'^DEPLOY_STAGE stage=(\w+)$',path.read_text(),re.M)
    need(stages==['checkpoint'])
    r=recovery()
    proof=dict(recovery_mode='pre_mutation',previous_commit=marker()['commit'],
               files={'backend/fixture.txt':r.fingerprint(APP/'backend/fixture.txt')},
               local_log=dict(sha256=sha(path.read_bytes()),stages=stages))
    with patch.object(r.os,'geteuid',return_value=0):
        r.recover(token,state['target'],state['source'],proof,APP)
    need(not LOCK.exists() and json.loads((APP/'.release-recovery').read_text())['owner']==token)
    record(state,'recovered')


def check_request(q, token, state):
    need(set(q)==set('build full_test reference_skill skills current target mode source environment scope artifact executor lock migrations options'.split()))
    need(q['lock']==sha(token.encode()) and q['mode']=='preview')
    need(q['target']==state['target'] and q['source']==state['source'])
    need(q['current']==(marker()['commit'] if MARKER.exists() else os.environ['TEST_C1_RECOVERED']))
    need(q['skills']=={'chat':None,'reference':None} and q['reference_skill']=='false')
    need(q['full_test'] in ('true','false'))
    need(q['executor']==sha(Path('deploy/deploy.sh').read_bytes()))
    need(q['artifact']==subprocess.check_output(['git','rev-parse',q['target']+'^{tree}'],text=True).strip())
    need(q['environment']==sha(json.dumps([os.environ.get('FAKE_DEST','example.invalid:22'),str(APP)],
                                           separators=(',',':')).encode()))
    for name,digest in q['migrations']:
        need(re.fullmatch(r'backend/migrations/\d{3}_[a-zA-Z0-9_]+\.sql',name) and
             sha(Path(name).read_bytes())==digest)
    if q['scope']!='full' or q['options']!=[i for name,_ in q['migrations'] for i in ('--migration-file',name)]:
        state['request']=q
        record(state,'rejected')
        raise SystemExit('fixture: unsupported scope/options')
    if q['build'] is not None:
        need(q['build']==wire.artifact('full'))


def compatibility():
    token=owner()
    q=json.load(sys.stdin)
    phase='before' if q['build'] is None else 'final'
    state=load(token, 'checkpoint' if phase=='before' else 'before')
    check_request(q,token,state)
    if phase=='final':
        need(dict(q,build=None)==state['request'])
    proof=module(Path(__file__).with_name('release_compatibility_fixture.py')).record(q)
    decision=wire.verify(q,proof,int(time.time()))
    if phase=='final':
        need(decision==state['decision'])
    state.update(request=q,decision=decision)
    record(state,phase)
    print(json.dumps(proof))


def handoff(args):
    need(len(args)==6)
    action,token,decision=args[3:]
    need(token==owner() and action in ('warm','switch','confirm'))
    state=load(token,dict(warm='final',switch='warm',confirm='record')[action])
    q=json.load(sys.stdin)
    need(q==state['request'] and q['lock']==sha(token.encode()) and decision==state['decision'])
    need(q['build']==wire.artifact('full'))
    if q['migrations'] or q['options']:
        record(state,'unsupported')
        raise SystemExit('fixture: incompatible migration')
    if action=='confirm':
        need(marker()['commit']==q['target'] and marker()['source']==q['source'])
    else:
        check_request(q,token,state)
        r=recovery()
        with patch.object(r.os,'geteuid',return_value=0):
            r.unchanged(APP,token,q['target'],q['source'])
    if os.environ.get('FAKE_SSH_FAIL_BEFORE')==action:
        raise SystemExit(90)
    record(state,action)
    print('HANDOFF',action,decision)


def coordination(command):
    args=shlex.split(command)
    need(args[:4]==['bash','-s','--',str(APP)] and len(args)>=6)
    action,token=args[4:6]
    if 'FAKE_SSH_LOG' in os.environ:
        with open(os.environ['FAKE_SSH_LOG'],'a') as f:
            print(action,file=f)
    if os.environ.get('FAKE_SSH_FAIL_BEFORE')==action:
        raise SystemExit(90)
    gate=os.environ.get('FAKE_READ_GATE')
    if action=='read' and gate:
        Path(gate+'.entered').touch()
        deadline=time.monotonic()+15
        while not Path(gate+'.release').exists():
            need(time.monotonic()<deadline)
            time.sleep(.02)
    if action=='record':
        state=load(token,'switch')
        need(args[6:]==[state['target'],'preview',state['source']])
    if action=='release' and journal(token).exists():
        state=load(token,'confirm')
    data=sys.stdin.buffer.read()
    expected=(ROOT/'deploy/release-coordination.sh').read_bytes().split(b"<<'REMOTE_STATE' || command_status=$?\n")[1].split(b'\nREMOTE_STATE\n')[0]+b'\n'
    need(data==expected)
    result=subprocess.run(args,input=data.replace(b'/var/lib/everydayai-release/control',b'"$app_dir/fixture-control"')).returncode
    if result==0 and (action=='record' or action=='release' and journal(token).exists()):
        record(state,action)
    if os.environ.get('FAKE_SSH_FAIL_AFTER')==action:
        raise SystemExit(91)
    raise SystemExit(result)


def main(args):
    need(APP.resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()) and
         APP.parent.name.startswith(('release-coordination-','everydayai-release-lifecycle-test.')) and
         APP.is_dir() and not APP.is_symlink() and not (APP/'fixture-control').exists())
    if len(args)==2 and args[0]=='fixture-recover':
        return recover(args[1])
    if args==[PYTHON,'-']:
        need(sys.stdin.buffer.read()==(ROOT/'deploy/verify-production-database.py').read_bytes())
    elif args[:1]==[PYTHON]:
        checkpoint(args)
    elif args==[C1]:
        compatibility()
    elif args==[C1,'--current']:
        need(not MARKER.exists() and (APP/'.release-recovery').is_file())
        print(os.environ['TEST_C1_RECOVERED'])
    elif args[:3]==HOST+[BIN+'handoff.py']:
        handoff(args)
    elif args[:4]==HOST+[BIN+'maintenance.py','confirmed']:
        need(len(args)==5 and not LOCK.exists())
        state=load(args[-1],'release')
        need(state['events']==['checkpoint','before','final','warm','switch','record','confirm','release'])
        need(marker()['commit']==state['target'])
        record(state,'confirmed')
    else:
        need(len(args)==1)
        coordination(args[0])


if __name__=='__main__':
    wire=module(ROOT/'deploy/release_compatibility.py')
    main(sys.argv[1:])
