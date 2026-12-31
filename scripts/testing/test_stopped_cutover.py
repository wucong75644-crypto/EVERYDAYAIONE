"""Exercise the stopped migration window without SSH, systemd, or a database."""
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[2]
PATHS = [f'backend/migrations/{s}.sql' for s in """
397_agent_task_video_rejection_evidence 398_agent_task_host_events 399_chat_credit_task_link
400_actor_pause_cycle 401_chat_form_jsonb 402_delivery_evidence 403_mcp_installations
404_mcp_read_material 405_mcp_write 406_chat_image_message_content 407_restore_execution_evidence
408_agent_video_message_content 409_actor_terminal_channel 410_change_set_commit_gate
""".split()]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'deploy' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, psycopg=MagicMock(), dotenv=MagicMock()):
        spec.loader.exec_module(module)
    return module


class WindowTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        m = self.m = load('maintenance-services')
        m.LOCK, m.UNITS, m.CGROUP = base / 'lock', base / 'units', base / 'slice'
        for path in (m.LOCK, m.UNITS, m.CGROUP):
            path.mkdir()
        (base / 'cgroup.controllers').touch()
        (m.LOCK / 'owner').write_text('window')
        (m.LOCK / 'attempt').write_text('commit=' + 'a' * 40 + '\nsource=codex/task/example\n')
        self.actions = []
        self.active = True
        for unit in m.SERVICES:
            (m.CGROUP / unit).mkdir()
            (m.CGROUP / unit / 'cgroup.events').write_text('populated 0\n')
        m.systemctl = self.control
        m.check_connections = MagicMock()
        m.healthy = MagicMock(return_value=True)
        m.pools_ready = MagicMock(return_value=True)
        m.time = MagicMock()
        m.time.monotonic.side_effect = range(90)
        m.signal = MagicMock()

    def control(self, action, *args):
        if action == 'show':
            unit = next(a for a in args if a in self.m.SERVICES)
            path = self.m.guard(unit)
            return '\n'.join([
                'LoadState=loaded', 'KillMode=mixed', 'ControlPID=0', 'NRestarts=0',
                'Result=success', 'InvocationID=' + 'f' * 32,
                'DropInPaths=' + (str(path) if path.exists() else ''),
                'ControlGroup=/system.slice/' + unit if self.active else 'ControlGroup=',
                'ActiveState=active' if self.active else 'ActiveState=inactive',
                'MainPID=11' if self.active else 'MainPID=0',
            ])
        if action != 'daemon-reload':
            self.assertEqual(set(args), set(self.m.SERVICES))
            self.actions.append(action)
            self.active = action == 'start'

    def phase(self, action):
        self.m.main(action, 'window', 'a' * 40)

    def test_one_stop_and_start(self):
        for phase in ('preflight', 'stop', 'stopped', 'start'):
            self.phase(phase)
        self.assertEqual(self.actions, ['stop', 'start'])
        self.assertFalse(any(self.m.guard(u).exists() for u in self.m.SERVICES))
        self.m.check_connections.assert_called_with(stopped=True)
        self.assertGreaterEqual(self.m.pools_ready.call_count, 8)

    def test_wrong_lock_or_commit_never_stops(self):
        for owner, sha in [('other', 'a'), ('window', 'b')]:
            with self.assertRaises(self.m.CutoverError):
                self.m.main('stop', owner, sha * 40)
        self.assertFalse(self.actions)

    def test_timeout_is_safe_only_with_empty_process_tree_and_connections(self):
        self.phase('stop')
        m = self.m
        current = m.state
        overrides = {'ActiveState': 'failed', 'Result': 'timeout'}
        m.state = lambda unit: {**current(unit), **overrides}
        self.phase('stopped')
        for field, bad in [('MainPID', '5'), ('ControlPID', '7'), ('Result', 'exit-code'),
                           ('ActiveState', 'activating'), ('ControlGroup', '/foreign')]:
            with self.subTest(field=field), patch.dict(overrides, {field: bad}):
                with self.assertRaises(m.CutoverError):
                    self.phase('stopped')
        events = m.CGROUP / next(iter(m.SERVICES)) / 'cgroup.events'
        events.write_text('populated 1\n')
        with self.assertRaises(m.CutoverError):
            self.phase('stopped')
        events.write_text('populated 0\n')
        m.check_connections.side_effect = m.CutoverError('residual client')
        with self.assertRaises(m.CutoverError):
            self.phase('stopped')
        self.assertEqual(self.actions, ['stop'])

    def test_worker_residue_blocks_start(self):
        self.phase('stop')
        (self.m.CGROUP / next(iter(self.m.SERVICES)) / 'cgroup.events').write_text('populated 1\n')
        with self.assertRaises(self.m.CutoverError):
            self.phase('start')
        self.assertEqual(self.actions, ['stop'])

    def test_unstable_new_services_stop_with_restart_guards_and_lock(self):
        self.phase('stop')
        self.m.healthy.side_effect = [True, False]
        with self.assertRaises(self.m.CutoverError):
            self.phase('start')
        self.assertEqual(self.actions, ['stop', 'start', 'stop'])
        self.assertEqual((self.m.LOCK / 'owner').read_text(), 'window')
        self.assertTrue(all(self.m.guard(u).exists() for u in self.m.SERVICES))

    def test_two_live_api_workers_and_no_erp_loop(self):
        m = load('maintenance-services')
        m.CGROUP = self.m.CGROUP
        api = 'everydayai-backend.service'
        (m.CGROUP / api / 'cgroup.procs').write_text('11\n12\n')
        logs = 'RELEASE_POOLS_READY role=api pid=11\nRELEASE_POOLS_READY role=api pid=12\n'
        with patch.object(m.subprocess, 'check_output') as journal:
            journal.return_value = logs.replace('pid=12', 'pid=13')
            self.assertFalse(m.pools_ready(api, 'a' * 32))
            journal.return_value = logs
            self.assertTrue(m.pools_ready(api, 'a' * 32))
            journal.return_value = logs + 'ErpSyncOrchestrator started'
            with self.assertRaises(m.CutoverError):
                m.pools_ready(api, 'a' * 32)

    def test_stale_connection_blocks_start(self):
        self.phase('stop')
        self.m.check_connections.side_effect = self.m.CutoverError('residual client')
        with self.assertRaises(self.m.CutoverError):
            self.phase('start')
        self.assertEqual(self.actions, ['stop'])

    def test_http_200_paused_is_not_ready(self):
        m = load('maintenance-services')
        with patch.object(m.http.client, 'HTTPConnection') as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 200
            response.read.side_effect = [
                b'{"status":"ok","service":"EVERYDAYAI API","maintenance":"paused"}',
                b'{"status":"ok","service":"EVERYDAYAI API"}']
            self.assertFalse(m.healthy())
            self.assertTrue(m.healthy())


class BatchTests(unittest.TestCase):
    def historical_root(self):
        """Keep the immutable 397–410 cutover separate from the current startup probe."""
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        for name in PATHS + ['backend/core/release_pool.py']:
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((ROOT / name).read_bytes())
        probe = root / 'backend/core/release_probe.sql'
        probe.write_bytes(Path(__file__).with_name('fixtures').joinpath('release_probe_410.sql.fixture').read_bytes())
        probe.chmod(0o644)
        return root

    def test_current_probe_cannot_approve_historical_batch(self):
        m = load('verify-cutover')
        m.ROOT = self.historical_root()
        name = 'backend/core/release_probe.sql'
        (m.ROOT / name).write_bytes((ROOT / name).read_bytes())
        with patch.dict(sys.modules, psycopg=MagicMock(), dotenv=MagicMock()):
            with self.assertRaisesRegex(ValueError, 'probe identity'):
                m.verify('synced', m.BATCH, PATHS)

    def test_complete_ordered_paths_only(self):
        m = load('verify-cutover')
        self.assertEqual(list(m.batch(ROOT, PATHS)), PATHS)
        for bad in [PATHS[:-1], PATHS[::-1], PATHS[:-1] + PATHS[:1],
                    PATHS[:3] + ['backend/migrations/400_desktop_sessions.sql'] + PATHS[4:]]:
            with self.assertRaises(ValueError):
                m.batch(ROOT, bad)

    def test_synced_probe_identity_permissions_and_links(self):
        m = load('verify-cutover')
        m.ROOT = self.historical_root()
        probe = m.ROOT / 'backend/core/release_probe.sql'
        with patch.dict(sys.modules, psycopg=MagicMock(), dotenv=MagicMock()):
            m.verify('synced', m.BATCH, PATHS)
            for mode in (0o664, 0o646):
                probe.chmod(mode)
                with self.assertRaises(ValueError):
                    m.verify('synced', m.BATCH, PATHS)
            probe.chmod(0o644)
            alias = probe.with_name('alias.sql')
            os.link(probe, alias)
            with self.assertRaises(ValueError):
                m.verify('synced', m.BATCH, PATHS)
            probe.unlink()
            probe.symlink_to(alias.name)
            with self.assertRaises(ValueError):
                m.verify('synced', m.BATCH, PATHS)
            probe.unlink()
            alias.rename(probe)
            probe.write_bytes(b'SELECT true;')
            with self.assertRaises(ValueError):
                m.verify('synced', m.BATCH, PATHS)

    def test_resume_requires_contiguous_verified_ledger_and_matching_database(self):
        m = load('verify-cutover')
        m.ROOT = self.historical_root()
        checks = m.batch(m.ROOT, PATHS)
        pg = MagicMock()
        conn = pg.connect.return_value.__enter__.return_value
        with patch.dict(sys.modules, psycopg=pg, dotenv=MagicMock()):
            def verify(ledger, *results):
                m.ledger = MagicMock(return_value=ledger)
                conn.execute.return_value.fetchone.side_effect = [('example', True), *results]
                m.verify('resume', m.BATCH, PATHS)
            for n in range(len(PATHS)):
                verify({p: checks[p] for p in PATHS[:n]}, (True,), (True,), (True,))
            verify(checks, (True,), ({'ok': True},))
            for bad in [{PATHS[1]: checks[PATHS[1]]}, {PATHS[0]: '0' * 64},
                        {**checks, PATHS[-1]: '0' * 64}]:
                with self.assertRaises(ValueError):
                    verify(bad, (True,), (True,), (True,))
            with self.assertRaises(ValueError):
                verify({}, (False,))
            with self.assertRaises(ValueError):
                verify({PATHS[0]: checks[PATHS[0]]}, (True,), (True,), (False,))
            with self.assertRaises(ValueError):
                verify(checks, (True,), ({'ok': False},))

    def test_partial_ledger_and_probe_failure_stop_cutover(self):
        m = load('verify-cutover')
        m.ROOT = self.historical_root()
        checks = m.batch(m.ROOT, PATHS)
        pg, dotenv = MagicMock(), MagicMock()
        conn = pg.connect.return_value.__enter__.return_value
        with patch.dict(sys.modules, psycopg=pg, dotenv=dotenv):
            for phase, ledger, probe in [('before', {PATHS[0]: checks[PATHS[0]]}, True),
                                         ('after', {}, True), ('after', checks, False)]:
                m.ledger = MagicMock(return_value=ledger)
                conn.execute.return_value.fetchone.side_effect = [('example', True), ({'ok': probe},)]
                with self.assertRaises(ValueError):
                    m.verify(phase, m.BATCH, PATHS)
            conn.execute.return_value.fetchone.side_effect = [('example', True), ({'ok': True},)]
            m.verify('after', m.BATCH, PATHS)


class OrchestrationTests(unittest.TestCase):
    def simulate(self, failure='', options=(), resume=False):
        source = (ROOT / 'deploy/deploy.sh').read_text().rsplit('main "$@"', 1)[0]
        stubs = """
record() { echo "$1" >> "$TRACE"; if [[ "$FAILURE" == "$1" ]]; then exit 42; fi; }
check_config() { RUN_MIGRATIONS=true; }
remote_exec() { :; }
release_remote_state() { if [[ "$1" == resume ]]; then record original_lock; else record "$1"; fi; }
maintenance_services() { record "$1"; }
verify_cutover() { record "$1"; }
"""
        for name in ('require_controlled_release check_dependencies validate_release_python '
                     'test_ssh_connection prepare_dependencies run_release_tests build_frontend '
                     'build_backend sync_frontend deploy_frontend prepare_scheduled_task_cutover '
                     'prepare_skill_personal_mount sync_backend apply_migrations show_status').split():
            stubs += f'{name}() {{ record {name}; }}\n'
        with TemporaryDirectory() as directory:
            trace = Path(directory) / 'trace'
            status = Path(directory) / 'status'
            args = [arg for path in PATHS for arg in ('--migration-file', path)]
            result = subprocess.run(
                ['bash', '-s', '--', *options, *args], input=source + stubs + 'main "$@"\n',
                cwd=ROOT, text=True, capture_output=True, timeout=10,
                env=dict(PATH=os.environ['PATH'], TRACE=str(trace), FAILURE=failure,
                         EVERYDAYAI_RELEASE_MODE='preview', EVERYDAYAI_DEPLOY_STATUS_FILE=str(status),
                         EVERYDAYAI_RESUME_NONCE='a' * 64 if resume else ''))
            return result.returncode, trace.read_text().splitlines(), status.read_text().strip()

    def test_resume_rebuilds_and_verifies_original_lock_before_sync(self):
        code, trace, status = self.simulate(resume=True)
        self.assertEqual((code, status), (0, 'completed'))
        self.assertEqual(trace[trace.index('run_release_tests'):trace.index('sync_frontend')], [
            'run_release_tests', 'build_frontend', 'build_backend', 'assert',
            'original_lock', 'stopped', 'resume', 'original_lock'])
        self.assertFalse({'stop', 'invalidate'} & set(trace))
        self.assertEqual(trace[trace.index('sync_backend'):trace.index('start') + 1], [
            'sync_backend', 'stopped', 'synced', 'apply_migrations', 'after', 'start'])
        for failure in ['original_lock', 'stopped', 'resume']:
            code, trace, status = self.simulate(failure, resume=True)
            self.assertNotEqual(code, 0)
            self.assertFalse({'sync_frontend', 'apply_migrations', 'start'} & set(trace))

    def test_resume_nonce_bound_to_lock_and_absent_marker(self):
        source = (ROOT / 'deploy/release-coordination.sh').read_text()
        body = source.split("<<'REMOTE_STATE'", 1)[1].split('\n', 1)[1].split('\nREMOTE_STATE', 1)[0]
        with TemporaryDirectory() as directory:
            app = Path(directory) / 'app'
            app.mkdir()
            lock = app.with_suffix('.release-lock')
            lock.mkdir()
            (lock / 'owner').write_text('window\n')
            (lock / 'resume').write_text('a' * 64 + '\n')
            def check(owner='window', nonce='a' * 64):
                return subprocess.run(['bash', '-s', '--', str(app), 'resume', owner, nonce],
                                      input=body, capture_output=True, text=True, timeout=5).returncode
            self.assertEqual(check(), 0)
            self.assertNotEqual(check(owner='another'), 0)
            self.assertNotEqual(check(nonce='b' * 64), 0)
            (app / '.release-provenance').touch()
            self.assertNotEqual(check(), 0)

    def test_complete_build_then_one_stopped_migration(self):
        code, trace, status = self.simulate()
        self.assertEqual((code, status), (0, 'completed'))
        self.assertEqual(trace[trace.index('run_release_tests'):trace.index('start') + 1], [
            'run_release_tests', 'build_frontend', 'build_backend', 'assert', 'before', 'preflight',
            'invalidate', 'stop', 'sync_frontend', 'deploy_frontend', 'prepare_scheduled_task_cutover',
            'prepare_skill_personal_mount', 'sync_backend', 'stopped', 'synced', 'apply_migrations',
            'after', 'start'])

    def test_preflight_failures_leave_old_version_running(self):
        for failure in ['run_release_tests', 'build_frontend', 'build_backend', 'before', 'preflight']:
            code, trace, status = self.simulate(failure)
            self.assertEqual((code, status), (42, 'preflight_failed'))
            self.assertFalse({'stop', 'invalidate', 'sync_frontend'} & set(trace))
        for options in [('--skip-test',), ('--backend-only',)]:
            self.assertNotEqual(self.simulate(options=options)[0], 0)

    def test_post_stop_failure_never_starts(self):
        for failure in ['sync_frontend', 'stopped', 'synced', 'apply_migrations', 'after']:
            code, trace, status = self.simulate(failure)
            self.assertEqual((code, status), (42, 'uncertain'))
            self.assertIn('stop', trace)
            self.assertNotIn('start', trace)


if __name__ == '__main__':
    unittest.main()
