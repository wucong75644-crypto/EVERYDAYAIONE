"""Controlled recovery for docs-only releases before attempt and after sync."""
import datetime
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'deploy' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


local = load('recovery-evidence')
remote = load('recover-release')
BRANCH = 'codex/task/docs'
OLD = 'codex/task/accepted'
FILES = ('backend/main.py', 'backend/requirements.txt', 'deploy/release.sh',
         'deploy/release-coordination.sh', 'deploy/recovery-evidence.py', 'deploy/recover-release.py')
SYNCED = ('preflight', 'tests_and_build', 'remote_mutation', 'frontend_sync',
          'backend_sync', 'database_migrations', 'services_and_readiness')


class BeforeAttemptTests(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.repo), *args], text=True).strip()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / 'repo'
        self.repo.mkdir()
        self.app = Path(tmp.name) / 'app'
        self.lock = Path(tmp.name) / 'app.release-lock'
        self.lock.mkdir()
        for root in (self.repo, self.app):
            for name in (*FILES, 'deploy/deploy.sh'):
                (root/name).parent.mkdir(exist_ok=True, parents=True)
                (root/name).write_text(name)
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.email', 'test@invalid')
        self.git('config', 'user.name', 'Test')
        self.git('add', '.')
        self.git('commit', '-qm', 'baseline')
        self.previous = self.git('rev-parse', 'HEAD')
        for ref in ('main', OLD):
            self.git('update-ref', 'refs/remotes/origin/' + ref, self.previous)
        self.git('checkout', '-qb', BRANCH)
        (self.repo/'AGENTS.md').write_text('rules')
        self.git('add', 'AGENTS.md')
        self.git('commit', '-qm', 'docs')
        self.failed = self.git('rev-parse', 'HEAD')
        self.git('update-ref', '-m', 'update by push', 'refs/remotes/origin/'+BRANCH, self.failed)
        stamp = int(self.git('reflog', 'show', '--date=unix', '-1', '--format=%gD', 'origin/'+BRANCH).split('@{')[1][:-1])
        self.owner = datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc).strftime('%Y%m%d%H%M%S')+'-99999999-11-22'
        self.marker = self.app/'.release-provenance'
        self.marker.write_text(f'commit={self.previous}\nmode=preview\nsource={OLD}\n')
        (self.lock/'owner').write_text(self.owner+'\n')
        os.utime(self.marker, (stamp - 60, stamp - 60))
        for item in (self.lock, self.lock/'owner'):
            os.utime(item, (stamp + 1, stamp + 1))
        self.addCleanup(patch.stopall)
        patch.object(remote.os, 'geteuid', return_value=0).start()
        patch.object(remote, 'database_snapshot', return_value=[]).start()
        patch.object(remote, 'active_writers', return_value=[]).start()
        patch.object(remote.fcntl, 'flock').start()
        self.publisher_guard = patch.object(local, 'check_publishers').start()

    def proof(self):
        return local.before_attempt(self.repo, self.owner, self.failed, self.previous, OLD)

    def recover(self, proof):
        with patch.object(remote.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)):
            remote.recover(self.owner, self.failed, BRANCH, proof, self.app)

    def synced_attempt(self):
        self.git('remote', 'add', 'origin', str(self.repo))
        self.marker.unlink()
        (self.lock/'attempt').write_text(f'commit={self.failed}\nsource={BRANCH}\n')
        stamp = self.owner[:8] + 'T' + self.owner[8:14] + 'Z'
        self.log = self.repo/'.git/release-logs'/f'{stamp}-{self.failed}-99999999.log'
        self.log.parent.mkdir()
        self.log.write_text(''.join(f'DEPLOY_STAGE stage={stage}\n' for stage in SYNCED))
        self.log.chmod(0o600)

    def synced_proof(self):
        return local.evidence(self.repo, self.owner, self.failed, '')

    def test_docs_readiness_disconnect_archives_lock_but_never_marks_success(self):
        self.synced_attempt()
        proof = self.synced_proof()
        self.recover(proof)
        self.publisher_guard.assert_called_once_with(99999999)
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.lock.exists())
        receipt = json.loads((self.app/'.release-recovery').read_text())
        self.assertEqual(receipt['status'], 'recovered_not_deployed')
        self.assertEqual(receipt['failed_commit'], self.failed)
        self.assertEqual(receipt['source'], BRANCH)
        self.assertEqual(set(receipt['observed_files']), {*FILES, 'deploy/deploy.sh'})
        self.assertEqual(receipt['manifest']['local_log']['sha256'], hashlib.sha256(self.log.read_bytes()).hexdigest())
        self.assertTrue((Path(receipt['evidence'])/'release-lock/attempt').is_file())

    def test_synced_docs_require_complete_private_log_and_stopped_publisher(self):
        self.synced_attempt()
        raw = self.log.read_bytes()
        for content in (b'', raw.replace(b'DEPLOY_STAGE stage=frontend_sync\n', b''),
                        raw + b'DEPLOY_STAGE stage=completed\n'):
            self.log.write_bytes(content)
            with self.assertRaises(RuntimeError):
                self.recover(self.synced_proof())
        self.log.write_bytes(raw)
        self.log.chmod(0o644)
        with self.assertRaisesRegex(RuntimeError, 'permissions'):
            self.synced_proof()
        self.log.chmod(0o600)
        self.publisher_guard.side_effect = RuntimeError('publisher active')
        with self.assertRaisesRegex(RuntimeError, 'publisher active'):
            self.synced_proof()
        self.assertTrue(self.lock.exists())

    def test_synced_docs_reject_remote_drift_and_frontend_changes(self):
        self.synced_attempt()
        self.git('branch', '-f', 'main', self.failed)
        with self.assertRaisesRegex(RuntimeError, 'baseline'):
            self.synced_proof()
        self.git('branch', '-f', 'main', self.previous)
        (self.repo/'frontend').mkdir()
        (self.repo/'frontend/index.html').write_text('app')
        self.git('add', 'frontend')
        self.git('commit', '--amend', '-qm', 'mixed')
        changed = self.git('rev-parse', 'HEAD')
        self.git('update-ref', 'refs/remotes/origin/'+BRANCH, changed)
        self.log.rename(self.log.with_name(self.log.name.replace(self.failed, changed)))
        self.failed = changed
        with self.assertRaisesRegex(RuntimeError, 'Only documentation'):
            self.synced_proof()

    def test_synced_docs_ambiguous_identity_or_file_drift_preserves_lock(self):
        self.synced_attempt()
        proof = self.synced_proof()
        for key, value in [('failed_commit', 'b'*40), ('branch', OLD), ('owner', 'wrong'),
                           ('files', {}), ('baseline_commit', 'bad')]:
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                self.recover({**proof, key:value})
        for key, value in [('stages', list(SYNCED[:-1])), ('name', 'wrong.log'), ('sha256', '')]:
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                self.recover({**proof, 'local_log':{**proof['local_log'], key:value}})
        for path in (self.marker, self.app/'.release-recovery', self.lock/'extra'):
            path.touch()
            with self.assertRaises(RuntimeError):
                self.recover(proof)
            path.unlink()
        (self.app/'deploy/deploy.sh').write_text('drift')
        with self.assertRaisesRegex(RuntimeError, 'differs'):
            self.recover(proof)
        self.assertTrue(self.lock.exists())
        self.assertFalse((self.app/'.release-recovery').exists())

    def test_synced_docs_attempt_required_and_rechecked_before_archiving_lock(self):
        self.synced_attempt()
        proof = self.synced_proof()
        attempt = self.lock/'attempt'
        attempt.rename(self.app/'copy')
        with self.assertRaises(RuntimeError):
            self.recover(proof)
        attempt.symlink_to(self.app/'copy')
        with self.assertRaises(RuntimeError):
            self.recover(proof)
        attempt.unlink()
        (self.app/'copy').rename(attempt)
        def change_attempt(app):
            attempt.write_text(f'commit={self.failed}\nsource={OLD}\n')
            return []
        with patch.object(remote, 'database_snapshot', side_effect=change_attempt), self.assertRaises(RuntimeError):
            self.recover(proof)
        self.assertTrue(self.lock.exists())
        self.assertFalse((self.app/'.release-recovery').exists())

    def test_preserves_accepted_marker_archives_lock_and_binds_receipt(self):
        initial = self.marker.read_bytes()
        self.recover(self.proof())
        self.assertEqual(self.marker.read_bytes(), initial)
        receipt = json.loads((self.app/'.release-recovery').read_text())
        self.assertEqual(receipt['status'], 'recovered_not_deployed')
        self.assertEqual(receipt['failed_commit'], self.failed)
        self.assertEqual(receipt['source'], BRANCH)
        self.assertEqual((Path(receipt['evidence'])/'release-lock/owner').read_text().strip(), self.owner)
        self.assertFalse(self.lock.exists())

    def test_no_automatic_fallback(self):
        self.assertEqual(local.evidence(self.repo, self.owner, self.failed, self.previous), {})
        with self.assertRaisesRegex(RuntimeError, 'Another task'):
            self.recover({})

    def test_unknown_source_or_production_not_accepted(self):
        with self.assertRaises((RuntimeError, subprocess.CalledProcessError)):
            local.before_attempt(self.repo, self.owner, self.failed, self.failed, BRANCH)

    def test_wrong_time_and_ambiguous_push(self):
        with self.assertRaises(RuntimeError):
            local.before_attempt(self.repo, '20260101000000-99999999-11-22', self.failed, self.previous, OLD)
        with patch.dict(os.environ, {'GIT_COMMITTER_DATE':self.git('reflog','show','-1','--date=unix','--format=%gD','origin/'+BRANCH).split('@{')[1][:-1]+' +0000'}):
            self.git('update-ref', '-m', 'update by push', 'refs/remotes/origin/codex/task/other', self.failed)
        with self.assertRaises(RuntimeError):
            self.proof()

    def test_non_doc_change(self):
        (self.repo/'backend/main.py').write_text('changed')
        self.git('commit', '--amend', '-qam', 'code')
        self.failed = self.git('rev-parse', 'HEAD')
        self.git('update-ref', '-m', 'update by push', 'refs/remotes/origin/'+BRANCH, self.failed)
        with self.assertRaisesRegex(RuntimeError, 'Only documentation'):
            self.proof()

    def test_original_publisher_and_remote_writers_block(self):
        proof = self.proof()
        self.publisher_guard.assert_called_once_with(99999999)
        self.publisher_guard.side_effect = RuntimeError('publisher active')
        with self.assertRaisesRegex(RuntimeError, 'publisher active'):
            self.proof()
        remote.active_writers.return_value = [123]
        with self.assertRaisesRegex(RuntimeError, 'writer'):
            self.recover(proof)
        self.assertTrue(self.lock.exists())

    def test_changed_lock_and_missing_marker_block(self):
        proof = self.proof()
        self.marker.unlink()
        with self.assertRaisesRegex(RuntimeError, 'previous provenance'):
            self.recover(proof)
        os.utime(self.lock, (1, 1))
        with self.assertRaisesRegex(RuntimeError, 'Lock creation'):
            self.recover(proof)

    def test_existing_log(self):
        logs = self.repo/'.git/release-logs'
        logs.mkdir()
        (logs/('test-'+self.failed+'-99999999.log')).touch()
        with self.assertRaises(RuntimeError):
            self.proof()

    def test_recorded_attempt_or_receipt_blocks_recovery(self):
        proof = self.proof()
        for path in (self.lock/'attempt', self.app/'.release-recovery'):
            path.write_text(f'commit={self.failed}\nsource={BRANCH}\n')
            with self.assertRaises(RuntimeError):
                self.recover(proof)
            self.assertTrue(self.lock.exists())
            path.unlink()

    def test_drift_or_wrong_binding_keeps_lock(self):
        proof = self.proof()
        for key, value in [('failed_commit', 'b'*40), ('branch', OLD), ('previous_commit', 'c'*40),
                           ('files', {}), ('owner', 'wrong'), ('previous_source', BRANCH)]:
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                self.recover({**proof, key:value})
        (self.app/'deploy/release.sh').write_text('drift')
        with self.assertRaisesRegex(RuntimeError, 'differs'):
            self.recover(proof)
        self.assertTrue(self.lock.exists())

    def test_attempt_appears_during_checks(self):
        proof = self.proof()
        def changed(app):
            (self.lock/'attempt').touch()
            return []
        with patch.object(remote, 'database_snapshot', side_effect=changed), self.assertRaises(RuntimeError):
            self.recover(proof)
        self.assertTrue(self.lock.exists())
        self.assertFalse((self.app/'.release-recovery').exists())
