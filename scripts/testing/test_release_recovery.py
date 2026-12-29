"""Recovery cannot erase a live/foreign lock or manufacture successful provenance."""
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
spec=importlib.util.spec_from_file_location('recovery',ROOT/'deploy/recover-release.py')
r=importlib.util.module_from_spec(spec);spec.loader.exec_module(r)

class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.app=Path(self.temp.name)/'app';self.app.mkdir()
        self.lock=Path(str(self.app)+'.release-lock');self.lock.mkdir()
        (self.lock/'owner').write_text('20261229010203-11-22-33\n')
        (self.app/'backend').mkdir();(self.app/'backend/main.py').write_text('verified')
        self.manifest={'backend/main.py':hashlib.sha256(b'verified').hexdigest()}
        self.addCleanup(patch.stopall)
        patch.object(r.os,'geteuid',return_value=0).start()
        self.writers=patch.object(r,'active_writers',return_value=[]).start()
        patch.object(r,'database_snapshot',return_value=[['m.sql','abc']]).start()
        patch.object(r.subprocess,'run',return_value=SimpleNamespace(returncode=0)).start()
        # Keep both real file locks inside this test's private directory.
        def local_guard(name, mode):
            self.assertIn(name, ('/tmp/everydayai-release-recovery.lock',
                                 '/tmp/everydayai-schema-migrations.lock'))
            return open(self.app.parent / Path(name).name, mode)
        patch.object(r, 'open', local_guard, create=True).start()
        (self.app/'deploy').mkdir()
        (self.app/'deploy/release.sh').write_text('synthetic')
        (self.app/'frontend').mkdir()
        (self.app/'frontend/index.html').write_text('synthetic')
        (self.app/'.production-database-identity.json').write_text('{}')
        (self.app/'backend/.env').write_text('TEST_ONLY=1')
        self.identity=('20261229010203-11-22-33','a'*40,'codex/task/canvas')

    def full_switch(self):
        r.checkpoint(*self.identity, self.app)
        request=dict(scope='full',mode='preview',target=self.identity[1],source=self.identity[2],
                     lock=hashlib.sha256(self.identity[0].encode()).hexdigest(),
                     build=r.installed_build(self.app),migrations=[])
        r.begin_mutation(*self.identity,request,self.app)
        processes=dict(api=[11,12],sync=[13],actor=[14],wecom=[15])
        now=int(time.time())
        gate=dict(issued=now,expires=now+55,open=False,generation='isolated',
                  processes=processes,build=request['build'])
        path=self.app.parent/'gate.json'
        path.write_text(json.dumps(gate))
        def receipt(phase, challenge):
            self.assertEqual(challenge['owner'],self.identity[0])
            self.assertEqual(challenge['request'],request)
            return dict(issued=now,expires=now+55,open=False,generation='isolated',
                        approved=True,claims=0,effects=0,processes=processes,challenge=challenge)
        self.pause_calls=patch.object(r,'c2_receipt',side_effect=receipt).start()
        patch.object(r,'service_processes',side_effect=lambda role,unit: processes[role]).start()
        patch.object(r,'process_gate',return_value=path).start()

    def run_recovery(self):
        r.recover('20261229010203-11-22-33','a'*40,'codex/task/canvas',self.manifest,self.app)
    def test_success_archives_lock_and_creates_only_recovery_receipt(self):
        self.full_switch()
        self.run_recovery()
        self.assertEqual([c.args[0] for c in self.pause_calls.call_args_list],
                         ['prepare','verify','verify'])
        self.assertEqual(len({c.args[1]['nonce'] for c in self.pause_calls.call_args_list}),3)
        self.assertFalse(self.lock.exists())
        self.assertFalse((self.app/'.release-provenance').exists())
        receipt=json.loads((self.app/'.release-recovery').read_text())
        self.assertEqual(receipt['status'],'recovered_not_deployed')
        self.assertEqual((Path(receipt['evidence'])/'release-lock/owner').read_text(),'20261229010203-11-22-33\n')
        self.assertTrue((Path(receipt['evidence'])/'files.tar.gz').exists())
        self.assertEqual(receipt['bundle_sha256'],r.fingerprint(Path(receipt['evidence'])/'files.tar.gz'))
        self.assertEqual(receipt['archive_verify']['challenge'],self.pause_calls.call_args.args[1])
    def test_missing_attempt_preserves_lock(self):
        with self.assertRaisesRegex(RuntimeError,'Original attempt changed'):self.run_recovery()
        self.assertTrue(self.lock.exists())
        self.assertFalse((self.app/'.release-recovery').exists())
    def test_live_writer_keeps_lock(self):
        self.writers.return_value=[123]
        with self.assertRaisesRegex(RuntimeError,'writer'):self.run_recovery()
        self.assertTrue(self.lock.exists());self.assertFalse((self.app/'.release-recovery').exists())
    def test_writer_appearing_during_snapshot_keeps_lock(self):
        self.full_switch()
        self.writers.side_effect=[[],[123]]
        with self.assertRaisesRegex(RuntimeError,'Writer appeared'):self.run_recovery()
        self.assertTrue(self.lock.exists())
        self.assertFalse((self.app/'.release-recovery').exists())
    def test_foreign_owner_keeps_lock(self):
        (self.lock/'owner').write_text('new-owner')
        with self.assertRaisesRegex(RuntimeError,'owner changed'):self.run_recovery()
        self.assertTrue(self.lock.exists())
    def test_foreign_attempt_rejected(self):
        (self.lock/'attempt').write_text('commit='+'b'*40+'\nsource=codex/task/other\n')
        with self.assertRaisesRegex(RuntimeError,'recorded attempt'):self.run_recovery()
        self.assertTrue(self.lock.exists())
    def test_source_drift_rejected(self):
        (self.app/'backend/main.py').write_text('unknown')
        with self.assertRaisesRegex(RuntimeError,'differs'):self.run_recovery()
        self.assertTrue(self.lock.exists())
    def test_database_failure_keeps_lock(self):
        with patch.object(r,'database_snapshot',side_effect=RuntimeError('Database identity mismatch')):
            with self.assertRaisesRegex(RuntimeError,'identity'):self.run_recovery()
        self.assertTrue(self.lock.exists())
    def test_unready_service_keeps_lock(self):
        self.full_switch()
        with patch.object(r.subprocess,'run',return_value=SimpleNamespace(returncode=1)):
            with self.assertRaisesRegex(RuntimeError,'not active'):self.run_recovery()
        self.assertTrue(self.lock.exists())
    def test_other_task_provenance_rejected(self):
        (self.app/'.release-provenance').write_text('commit='+'b'*40+'\nsource=codex/task/other\n')
        with self.assertRaisesRegex(RuntimeError,'Another task'):self.run_recovery()
        self.assertTrue(self.lock.exists())
    def pre_mutation(self):
        (self.app/'.release-provenance').write_text('commit='+'b'*40+'\nsource=codex/task/accepted-other\n')
        r.checkpoint(*self.identity, self.app)
        self.manifest=dict(recovery_mode='pre_mutation',previous_commit='b'*40,
            files={**self.manifest,'backend/new.py':None},
            local_log=dict(name='private.log',sha256='c'*64,stages=['preflight','tests_and_build']))
    def test_pre_mutation_preserves_previous_provenance_and_archives_own_lock(self):
        self.pre_mutation();self.run_recovery()
        self.assertFalse(self.lock.exists())
        self.assertIn('b'*40,(self.app/'.release-provenance').read_text())
        receipt=json.loads((self.app/'.release-recovery').read_text())
        self.assertEqual(receipt['manifest']['recovery_mode'],'pre_mutation')
        self.assertEqual(receipt['status'],'recovered_not_deployed')
    def test_pre_mutation_requires_own_recorded_attempt(self):
        self.pre_mutation();(self.lock/'attempt').unlink()
        with self.assertRaisesRegex(RuntimeError,'recorded attempt'):self.run_recovery()
        self.assertTrue(self.lock.exists())
    def test_pre_mutation_rejects_remote_stage_or_changed_production(self):
        self.pre_mutation()
        self.manifest['local_log']['stages'].append('remote_mutation')
        with self.assertRaisesRegex(RuntimeError,'stage evidence'):self.run_recovery()
        self.manifest['local_log']['stages']=['preflight']
        self.manifest['previous_commit']='d'*40
        with self.assertRaisesRegex(RuntimeError,'Production changed'):self.run_recovery()
        self.assertTrue(self.lock.exists())
    def test_pre_mutation_refuses_candidate_files_and_drift(self):
        (self.app/'backend/new.py').write_text('partially synced')
        self.pre_mutation()
        with self.assertRaisesRegex(RuntimeError,'already exists'):self.run_recovery()
        self.assertTrue(self.lock.exists())
        (self.app/'backend/new.py').unlink()
        with self.assertRaisesRegex(RuntimeError,'Baseline changed'):self.run_recovery()
        self.assertTrue(self.lock.exists())
    def test_pre_mutation_refuses_applied_migration(self):
        with patch.object(r,'database_snapshot',return_value=[['backend/migrations/new.sql','abc']]):
            self.pre_mutation()
            self.manifest['files']['backend/migrations/new.sql']=None
            with self.assertRaisesRegex(RuntimeError,'migration was already applied'):self.run_recovery()
        self.assertTrue(self.lock.exists())
    def partial_sync(self):
        (self.lock/'attempt').write_text('commit='+'a'*40+'\nsource=codex/task/canvas\n')
        self.manifest=dict(recovery_mode='partial_sync',baseline_commit='b'*40,
            files={'backend/main.py':hashlib.sha256(b'candidate').hexdigest(), 'backend/new.py':hashlib.sha256(b'new').hexdigest()},
            baseline_files={'backend/main.py':hashlib.sha256(b'verified').hexdigest(), 'backend/new.py':None},
            local_log=dict(sha256='c'*64,stages=['preflight','tests_and_build','remote_mutation','frontend_sync','backend_sync']))
    def assert_partial_held(self):
        # Matching individual files cannot prove a complete switch and ledger.
        before={p.name:p.read_bytes() for p in self.lock.iterdir()}
        with self.assertRaisesRegex(RuntimeError,'Partial installation requires separately reviewed repair'):
            self.run_recovery()
        self.assertEqual({p.name:p.read_bytes() for p in self.lock.iterdir()},before)
        self.assertFalse((self.app/'.release-recovery').exists())
        self.assertFalse((self.app/'.release-provenance').exists())
        self.assertFalse((self.app/'.incident-evidence').exists())
    def test_partial_sync_mixed_known_files_keep_lock(self):
        self.partial_sync()
        observed=r.validate_partial_sync(self.app,self.manifest)
        self.assertIsNone(observed['backend/new.py'])
        self.assertEqual(observed,self.manifest['baseline_files'])
        self.assert_partial_held()
    def test_frontend_only_interruption_uses_the_same_file_and_owner_guards(self):
        self.partial_sync();self.manifest['local_log']['stages'].pop()
        self.assert_partial_held()
    def test_partial_sync_matching_files_still_keep_lock(self):
        self.partial_sync();(self.app/'backend/main.py').write_text('candidate')
        (self.app/'backend/new.py').write_text('new')
        self.assertEqual(r.validate_partial_sync(self.app,self.manifest),self.manifest['files'])
        self.assert_partial_held()
    def test_partial_sync_rejects_unknown_bytes_symlinks_and_missing_existing_file(self):
        self.partial_sync()
        (self.app/'backend/main.py').write_text('foreign')
        with self.assertRaisesRegex(RuntimeError,'differs'):self.run_recovery()
        (self.app/'backend/main.py').unlink()
        with self.assertRaisesRegex(RuntimeError,'missing'):self.run_recovery()
        (self.app/'backend/main.py').symlink_to('/etc/passwd')
        with self.assertRaisesRegex(RuntimeError,'unsafe|missing'):self.run_recovery()
        self.assertTrue(self.lock.exists())
    def test_partial_sync_requires_own_attempt_and_exact_stage(self):
        self.partial_sync();(self.lock/'attempt').unlink()
        with self.assertRaisesRegex(RuntimeError,'recorded attempt'):self.run_recovery()
        self.partial_sync();self.manifest['local_log']['stages'].append('migrations')
        with self.assertRaisesRegex(RuntimeError,'stage evidence'):self.run_recovery()
        self.assertTrue(self.lock.exists())
    def test_symlink_and_path_escape_rejected(self):
        for path in ('backend/../secret','/etc/passwd'):
            with self.assertRaisesRegex(RuntimeError,'Unsafe'):r.validate_manifest(self.app,{path:'a'*64})
        (self.app/'backend/main.py').unlink();(self.app/'backend/main.py').symlink_to('/etc/passwd')
        with self.assertRaisesRegex(RuntimeError,'unsafe|missing'):self.run_recovery()

if __name__=='__main__':unittest.main()
