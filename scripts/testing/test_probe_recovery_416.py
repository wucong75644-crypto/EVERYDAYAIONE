"""Exercise the incident path without a server, DB credentials or service writes."""
import hashlib
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from scripts.testing.test_release_recovery import r, ROOT

FAILED = 'bb3b32c759b56ac3387ad8d21714babca5b98e59'
BRANCH = 'codex/task/20261231135710-phase3-unified-controls'


class Repair416(TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Path(directory.name).resolve()/'app'
        self.lock = self.app.with_name('app.release-lock')
        self.lock.mkdir()
        (self.app/'backend').mkdir(parents=True)
        (self.app/'backend/main.py').write_bytes(b'original')
        self.files = {'backend/main.py': hashlib.sha256(b'original').hexdigest()}
        (self.lock/'owner').write_text('prior\n')
        (self.lock/'attempt').write_text(f'commit={FAILED}\nsource={BRANCH}\n')
        (self.app/'backend/core').mkdir(parents=True)
        (self.app/r.PROBE_416).write_bytes((ROOT/'scripts/testing/fixtures/release_probe_410.sql.fixture').read_bytes())
        (self.app/r.POOL_416).write_bytes((ROOT/r.POOL_416).read_bytes().replace(
            r.AFTER_416[r.PROBE_416].encode(), r.BEFORE_416[r.PROBE_416].encode()))
        for name in r.BEFORE_416:
            (self.app/name).chmod(0o644)
        self.addCleanup(patch.stopall)
        patch.object(r.os, 'geteuid', return_value=0).start()
        patch.object(r,'active_writers', return_value=[]).start()
        patch.object(r,'database_snapshot',return_value=[]).start()
        self.db = patch.object(r,'check_probe_state').start()
        self.cmd = patch.object(r.subprocess,'run',return_value=SimpleNamespace(returncode=0,stdout=b'{"status":"ok"}')).start()
        patch.object(r.subprocess,'check_output',side_effect=lambda cmd: b'0' if 'MainPID' in cmd else b'inactive').start()
        patch.object(r.time,'sleep').start()

    def repair(self):
        return r.repair_probe(self.app,self.lock,'prior',FAILED,BRANCH,self.files,[])

    def test_wrong_attempt_stops_before_services(self):
        (self.lock/'attempt').write_text('changed')
        with self.assertRaises(RuntimeError):
            self.repair()
        self.cmd.assert_not_called()

    def test_probe_rejection_preserves_original(self):
        self.db.side_effect = RuntimeError('rejected')
        with self.assertRaises(RuntimeError):
            self.repair()
        self.cmd.assert_not_called()
        r.validate_manifest(self.app,r.BEFORE_416)

    def test_bad_health_retains_lock(self):
        self.cmd.return_value.stdout = b'{"status":"degraded"}'
        with self.assertRaisesRegex(RuntimeError,'not ready'):
            self.repair()
        self.assertTrue((self.lock/'owner').exists())
        self.assertFalse((self.app/'.release-provenance').exists())

    def test_only_two_reviewed_files_change(self):
        self.assertEqual(self.repair(),{**self.files, **r.AFTER_416})
        for name in r.AFTER_416:
            self.assertEqual((self.app/name).read_bytes(),(ROOT/name).read_bytes())
            saved = self.app/'.incident-evidence/probe-416-prior'/Path(name).name
            self.assertEqual(hashlib.sha256(saved.read_bytes()).hexdigest(),r.BEFORE_416[name])
        self.assertTrue((self.lock/'owner').exists())

    def test_completed_repair_only_starts_missing_units(self):
        self.repair()
        self.cmd.reset_mock()
        with patch.object(r.subprocess, 'check_output', side_effect=lambda cmd:
                          b'active' if cmd[-1] == 'everydayai-backend' else b'failed'):
            self.repair()
        self.assertEqual(self.cmd.call_args_list[0].args[0], ['systemctl','start',*r.UNITS_416[1:]])
        self.assertTrue((self.lock/'owner').exists())

    def test_mixed_repair_aborts_without_service_change(self):
        self.repair()
        self.cmd.reset_mock()
        (self.app/r.PROBE_416).write_bytes(b'changed')
        with self.assertRaises(RuntimeError):
            self.repair()
        self.cmd.assert_not_called()
