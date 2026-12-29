"""Local first-maintenance handshake. No rollout entrypoint, SSH, real Git or service."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
DEPLOY = HERE.parents[1] / 'deploy'
TARGET = 'b' * 40
TOKEN = 'isolated-order-123'

SIM = """
set -eo pipefail
umask 077
release_lock_token=$EVERYDAYAI_RELEASE_LOCK_TOKEN
SERVER_PORT=22
SERVER_HOST=fixture.invalid
REMOTE_APP_DIR=/fixture
repo_root=$EVERYDAYAI_RELEASE_CALLER
release_source=$EVERYDAYAI_RELEASE_SOURCE
release_mode=preview
commit_sha=$EVERYDAYAI_RELEASE_COMMIT
release_lock_owned=true
release_lock_purpose=$EVERYDAYAI_DELIVERY_PATH
release_remote_state() {
    [[ "$release_lock_token" == isolated-order-123 && ! -e lost ]] || return 1
    case "$1" in
        assert) : ;;
        read) printf '%s\n' "$EVERYDAYAI_RELEASE_ORIGINAL" ;;
        *) return 1 ;;
    esac
}
remote_exec() {
    [[ "$1" == /usr/local/libexec/everydayai-release-compatibility-v1 ]] || return 1
    python3 -IB fixture.py
}
ssh() { exit 99; }
source "$EVERYDAYAI_RELEASE_CALLER/deploy/release-compatibility.sh"
"""
FIXTURE = """
import sys,json
from pathlib import Path
sys.path.insert(0, sys.argv[1] if len(sys.argv)>1 else str(Path.cwd()))
from release_compatibility_fixture import record
req=json.load(sys.stdin)
with open('trace','a') as stream:
    print(json.dumps(req),file=stream)
doc=record(req)
if Path('expired').exists():doc['expires']=doc['issued']
if Path('drift').exists() and req['build']:doc['review']='f'*64
print(json.dumps(doc))
"""


class Order(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=HERE)
        self.addCleanup(temp.cleanup)
        self.root = root = Path(temp.name)
        self.gate = root/'private'
        self.gate.mkdir(mode=0o700)
        for p in ('backend', 'frontend/dist', 'deploy'):
            (root/p).mkdir(parents=True)
            (root/p/'build').write_text('fixture')
        for name in ('release.sh','release-compatibility.sh','release_compatibility.py','deploy.sh','release-coordination.sh','verify-production-database.py'):
            shutil.copyfile(DEPLOY/name,root/'deploy'/name)
        shutil.copyfile(HERE/'release_compatibility_fixture.py',root/'release_compatibility_fixture.py')
        (root/'fixture.py').write_text(FIXTURE)
        (root/'git').write_text("""#!/bin/bash
[[ "$1" != -C ]] || shift 2
case "$1" in
    symbolic-ref) if [[ -e branch ]]; then echo changed; else echo "$EVERYDAYAI_RELEASE_SOURCE"; fi ;;
    rev-parse)
        if [[ "$2" == --abbrev-ref ]]; then
            if [[ -e attached ]]; then echo main; else echo HEAD; fi
        else echo "$EVERYDAYAI_RELEASE_COMMIT"; fi ;;
    -c) [[ ! -e dirty ]] || echo modified ;;
    *) exit 99 ;;
esac
""")
        (root/'git').chmod(0o700)
        self.env = dict(PATH=f'{root}:{Path(sys.executable).parent}:/usr/bin:/bin',
            HOME=str(root), TMPDIR=str(root), LANG='en_US.UTF-8',
            EVERYDAYAI_RELEASE_ORIGINAL='a'*40, EVERYDAYAI_RELEASE_C1_CHAT='',
            EVERYDAYAI_RELEASE_C1_REFERENCE='false', EVERYDAYAI_RELEASE_C1_FULL='true',
            EVERYDAYAI_RELEASE_C1_SKILLS='{"chat":null,"reference":null}',
            EVERYDAYAI_FIRST_DIR=str(self.gate), EVERYDAYAI_RELEASE_SOURCE='codex/task/test',
            EVERYDAYAI_RELEASE_CALLER=str(DEPLOY.parent),EVERYDAYAI_RELEASE_MODE='preview',
            EVERYDAYAI_RELEASE_COMMIT=TARGET, EVERYDAYAI_RELEASE_LOCK_TOKEN=TOKEN,
            EVERYDAYAI_DELIVERY_PATH='prepare')

    def trace(self):
        p = self.root/'trace'
        return [json.loads(s) for s in p.read_text().splitlines()] if p.exists() else []

    def run_sim(self, body):
        return subprocess.run(['/bin/bash','-c',SIM+body],env=self.env,cwd=self.root,
                              capture_output=True,text=True,timeout=10)

    def test_compatible_route(self):
        self.env['EVERYDAYAI_DELIVERY_PATH']='compatible'
        del self.env['EVERYDAYAI_FIRST_DIR']
        result=self.run_sim("""
EVERYDAYAI_RELEASE_DECISION=$(release_compatibility_check before)
release_compatibility_final
""")
        self.assertEqual(result.returncode,0,result.stderr)
        self.assert_pair()

    def assert_pair(self):
        before,final=self.trace()
        self.assertIsNone(before['build'])
        self.assertRegex(final['build'],'^[0-9a-f]{64}$')
        self.assertEqual(before,dict(final,build=None))
        self.assertEqual(before['scope'],'full')
        self.assertEqual(before['lock'],hashlib.sha256(TOKEN.encode()).hexdigest())

    def test_untrusted_executor_not_sent_to_c1(self):
        (self.root/'deploy/deploy.sh').write_text('drift')
        self.assertNotEqual(self.run_sim('release_compatibility_check before').returncode,0)
        self.assertFalse(self.trace())

    def flow(self, case):
        import signal
        for name in ('config.env','deploy/config.env'):
            (self.root/name).write_text('SERVER_HOST=fixture.invalid\n')
            (self.root/name).chmod(0o600)
        self.env['EVERYDAYAI_FIRST_CONFIG']=str(self.root/'config.env')
        fifo=self.gate/'pipe'
        os.mkfifo(fifo,0o600)
        self.send=os.open(fifo,os.O_RDWR)
        self.addCleanup(os.close,self.send)
        rx=os.open(fifo,os.O_RDONLY)
        self.addCleanup(os.close,rx)
        fifo.unlink()
        self.env['EVERYDAYAI_FIRST_PARENT']=str(os.getpid() if case!='parent' else 1)
        pins=self.run_sim('release_first_config && release_first_request before')
        self.assertEqual(pins.returncode,0,pins.stderr)
        self.env['EVERYDAYAI_FIRST_PIN'],self.env['EVERYDAYAI_FIRST_REQUEST']=pins.stdout.splitlines()
        script=SIM+f'exec 9<&{rx}\n'+"""
release_first_gate
release_compatibility_final
echo MUTATION_ALLOWED
"""
        proc=subprocess.Popen(['/bin/bash','-c',script],cwd=self.root,env=self.env,
                              stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,
                              start_new_session=True,pass_fds=(rx,))
        def wait(name):
            deadline=time.monotonic()+6
            while time.monotonic()<deadline:
                p=self.gate/name
                if p.exists() and p.stat().st_size:return p
                if proc.poll() is not None:self.fail(str(proc.communicate()))
                time.sleep(.02)
            self.fail(f'missing {name}')
        try:
            final=wait('final.json')
            self.assertFalse(self.trace())
            self.assertFalse((self.gate/'gated').exists())
            req=json.loads(final.read_bytes())
            self.assertRegex(req['build'],'^[a-f0-9]{64}$')
            self.assertEqual(req['full_test'],'true')
            if case in ('lost','expired','drift','dirty','branch','attached'):(self.root/case).touch()
            if case=='config':(self.root/'config.env').write_text('changed')
            if case=='build':(self.root/'backend/build').write_text('changed')
            if case=='copy':(self.root/'deploy/config.env').write_text('changed')
            digest=hashlib.sha256(final.read_bytes()).hexdigest()
            tmp=self.gate/'pending'
            tmp.write_text(('0'*64 if case=='wrong' else digest)+'\n')
            tmp.chmod(0o644 if case=='public' else 0o600)
            tmp.rename(self.gate/'ready')
            if case in ('wrong','public','config','copy','build','lost','dirty','branch','attached'):
                deadline=time.monotonic()+5
                while not (self.gate/'gated').exists() and proc.poll() is None and time.monotonic()<deadline:
                    time.sleep(.03)
                if (self.gate/'gated').exists():
                    self.assertNotEqual(self.parent().returncode,0)
                else:
                    self.assertIsNotNone(proc.poll())
                    self.assertNotEqual(proc.returncode,0)
                self.assertFalse(self.trace())
                return
            wait('gated')
            self.assertFalse(self.trace())
            result=self.parent()
            if case=='expired':
                self.assertNotEqual(result.returncode,0)
                self.assertEqual(len(self.trace()),1)
                self.assertFalse((self.gate/'decision').exists())
                return
            self.assertEqual(result.returncode,0,result.stderr)
            out,err=proc.communicate(timeout=6)
            if case=='parent':
                self.assertNotEqual(proc.returncode,0)
                self.assertEqual(len(self.trace()),1)
                return
            if case=='drift':
                self.assertNotEqual(proc.returncode,0)
                self.assertNotIn('MUTATION_ALLOWED',out)
            else:
                self.assertEqual(proc.returncode,0,err)
                self.assertIn('MUTATION_ALLOWED',out)
            self.assert_pair()
            self.assertEqual(self.trace()[1],req)
        finally:
            if proc.poll() is None:os.killpg(proc.pid,signal.SIGKILL)
            proc.communicate(timeout=3)

    def parent(self):
        return subprocess.run(['/bin/bash','-c',SIM+f'exec 8>&{self.send}\n'+"""
release_first_before
"""],pass_fds=(self.send,),env=self.env,cwd=self.root,capture_output=True,text=True,timeout=8)

    def test_wrong_branch(self):
        self.flow('branch')

    def test_attached_executor(self):
        self.flow('attached')

    def test_wrong_parent(self):
        self.flow('parent')

    def test_first_pair(self):
        self.flow('ok')

    def test_expired_before(self):
        self.flow('expired')

    def test_changed_c1_facts(self):
        self.flow('drift')

    def test_invalid_ready(self):
        self.flow('wrong')

    def test_public_ready(self):
        self.flow('public')

    def test_lost_lock(self):
        self.flow('lost')

    def test_changed_worktree(self):
        self.flow('dirty')

    def test_changed_build(self):
        self.flow('build')

    def test_changed_configuration(self):
        self.flow('config')

    def test_changed_config_copy(self):
        self.flow('copy')

    def test_timeout_no_approval(self):
        # Accelerate only the isolated subprocess's monotonic clock.
        src=(DEPLOY/'release-compatibility.sh').read_text()
        self.assertIn('wait("ready",900)',src)
        self.assertIn('read -r -t 120 EVERYDAYAI_RELEASE_DECISION <&9',src)
        frag=src[src.index('release_first_io()'):src.index('release_first_recheck()')]
        frag=frag.replace('end=time.monotonic()+seconds',
                          'end=time.monotonic()+seconds; time.monotonic=lambda:end+1')
        for action,expected in (('gate fixture','ready'),):
            result=self.run_sim(frag+'\nrelease_first_io '+action)
            self.assertNotEqual(result.returncode,0)
            self.assertIn('timeout: '+expected,result.stderr)
        self.assertFalse(self.trace())

    def test_controller_contract(self):
        text=(DEPLOY/'release.sh').read_text().split('release_lock_purpose=compatible\n',1)[1]
        expected=['full_test=true','acquire_release_lock ', 'verify_reviewed_release',
                  'verify_local_production','EVERYDAYAI_FIRST_PIN=$(release_first_config)',
                  'EVERYDAYAI_FIRST_REQUEST=$(release_first_request before',
                  'EVERYDAYAI_TEST_BASE=""', 'first_pid=$!', 'release_first_before ', 'wait "$first_pid"']
        indices=[text.index(item) for item in expected]
        self.assertEqual(indices,sorted(indices))
        self.assertEqual(text.count('acquire_release_lock '),1)
        self.assertNotIn('release_owned_lock ', text[:indices[-1]])
        self.assertIn('else\n    EVERYDAYAI_RELEASE_DECISION=$(release_compatibility_check before',text)
        self.assertIn('EVERYDAYAI_RELEASE_LOCK_TOKEN="$release_lock_token"',text[indices[5]:indices[6]])

    def test_executor_order_and_failure(self):
        text=(DEPLOY/'deploy.sh').read_text()
        tests=text[text.index('run_release_tests()'):text.index('build_backend()')]
        fragment=text[text.index('    echo "DEPLOY_STAGE stage=tests_and_build"'):text.index('    case "${EVERYDAYAI_DELIVERY_PATH:?}" in')]
        fragment=fragment.replace('source "${EVERYDAYAI_RELEASE_CALLER:?}/deploy/release-compatibility.sh"','true')
        fragment='main_phase() {\n'+fragment+'\n}\nmain_phase\n'
        stubs="""
EVERYDAYAI_FIRST_PIN=expected; EVERYDAYAI_FIRST_REQUEST=before
release_first_config() { echo expected; }
release_first_request() { echo before; }
log_error() { :; }
SKIP_TEST=false; SKIP_BUILD=false; FRONTEND_ONLY=false; BACKEND_ONLY=false
compatibility_args=()
prepare_dependencies() { echo deps; }
python3() { echo "$2 $3"; [[ "$FAIL" != tests ]]; }
build_frontend() { echo frontend; [[ "$FAIL" != frontend ]]; }
build_backend() { echo backend; [[ "$FAIL" != backend ]]; }
release_first_gate() { echo gate; }
release_compatibility_final() { echo final; }
"""
        for route,fail,expected in [('prepare','','deps full run frontend backend gate final'),
                                     ('compatible','','deps full run frontend backend final'),
                                     ('prepare','frontend','deps full run frontend'),
                                     ('prepare','tests','deps full run'),
                                     ('prepare','backend','deps full run frontend backend')]:
            self.env.update(EVERYDAYAI_DELIVERY_PATH=route,FAIL=fail)
            out=self.run_sim(tests+stubs+fragment)
            self.assertEqual(out.returncode==0,not fail,out.stderr)
            self.assertEqual(out.stdout.split()[2:],expected.split())
        self.env['FAIL']=''
        (self.root/'deploy/cache.pyc').touch()
        out=self.run_sim(tests+stubs+fragment)
        self.assertNotEqual(out.returncode,0)
        self.assertIn('backend',out.stdout)
        self.assertNotIn('gate',out.stdout)
        (self.root/'deploy/cache.pyc').unlink()
        self.env['EVERYDAYAI_TEST_BASE']='a'*40
        self.env['FAIL']=''
        out=self.run_sim(tests+stubs+fragment)
        self.assertNotEqual(out.returncode,0)
        self.assertNotIn('gate',out.stdout)


if __name__=='__main__':
    unittest.main()
