"""Execute the actual deployment orchestration with all IO replaced by local traces."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[2]


class DeployPreflightTests(unittest.TestCase):
    def run_main(self, *, failure='', options=()):
        source = (SOURCE / 'deploy/deploy.sh').read_text()
        # Keep the real functions, phase tracking and main; stub only IO.
        source = source.rsplit('main "$@"', 1)[0]
        stubs = '''
check_config() { RUN_MIGRATIONS=false; DOMAIN=example.invalid; SERVER_USER=test; SERVER_HOST=test; SERVER_PORT=22; }
prepare_dependencies() { if [[ "$FAILURE" == prepare ]]; then exit 42; fi; }
python3() {
    [[ "$1" == scripts/ci/release_tests.py ]] || return 42
    if [[ "$3" == reuse ]]; then echo "$2-$3" >> "$TRACE"; fi
    if [[ "$FAILURE" == tests ]]; then exit 42; fi
}
check_dependencies() { :; }
require_controlled_release() { :; }
validate_release_python() { :; }
test_ssh_connection() { :; }
remote_exec() { cat >/dev/null; }
release_remote_state() { printf '%s\\n' "release_$1" >> "$TRACE"; }
'''
        for name in ['build_frontend', 'build_backend', 'setup_server', 'sync_frontend',
                     'deploy_frontend', 'prepare_scheduled_task_cutover', 'prepare_skill_personal_mount',
                     'sync_backend', 'apply_migrations', 'deploy_backend', 'show_status']:
            stubs += (f'{name}() {{ printf "%s\\n" {name} >> "$TRACE"; '
                      f'if [[ "$FAILURE" == {name} ]]; then exit 42; fi; }}\n')
        with tempfile.TemporaryDirectory() as root:
            trace = Path(root) / 'trace'
            status = Path(root) / 'status'
            process = subprocess.run(['bash', '-s', '--', *options], input=source + stubs + 'main "$@"\n',
                                     cwd=SOURCE, env={**os.environ, 'TRACE': str(trace), 'FAILURE': failure,
                                     'EVERYDAYAI_DEPLOY_STATUS_FILE': str(status)}, text=True,
                                     capture_output=True, timeout=10)
            return process.returncode, trace.read_text().splitlines() if trace.exists() else [], status.read_text().strip()

    def test_prepare_failure_blocks_writes(self):
        self.assertEqual(self.run_main(failure='prepare'), (42, [], 'preflight_failed'))

    def test_reuse_still_builds_and_runs_remote_gates(self):
        code, trace, status = self.run_main(options=('--skip-test',))
        self.assertEqual((code, status), (0, 'completed'))
        self.assertEqual(trace[:4], ['full-reuse', 'build_frontend', 'build_backend', 'release_invalidate'])
        self.assertIn('apply_migrations', trace)
        self.assertIn('deploy_backend', trace)
        code, trace, status = self.run_main(options=('--skip-test',), failure='tests')
        self.assertEqual((code, trace, status), (42, ['full-reuse'], 'preflight_failed'))

    def test_backend_test_failure_precedes_all_production_writes(self):
        code, trace, status = self.run_main(failure='build_backend')
        self.assertEqual(code, 42)
        self.assertEqual(trace, ['build_frontend', 'build_backend'])
        self.assertEqual(status, 'preflight_failed')

    def test_all_builds_pass_before_first_write(self):
        code, trace, status = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(trace[:4], ['build_frontend', 'build_backend', 'release_invalidate', 'sync_frontend'])
        self.assertEqual(status, 'completed')

    def test_remote_stage_failure_remains_uncertain(self):
        code, trace, status = self.run_main(failure='sync_backend')
        self.assertEqual(code, 42)
        self.assertIn('deploy_frontend', trace)
        self.assertEqual(status, 'uncertain')

    def test_readiness_connection_loss_exits_once_with_uncertain_status(self):
        source = (SOURCE / 'deploy/deploy.sh').read_text().rsplit('main "$@"', 1)[0]
        with tempfile.TemporaryDirectory() as root:
            status = Path(root) / 'status'
            script = source + r'''
source deploy/release-coordination.sh
SERVER_USER=test SERVER_HOST=example.invalid SERVER_PORT=22
ssh() { printf '%s\n' "$@"; return 255; }
deploy_phase=remote_mutation
remote_exec bash -s -- check
deploy_phase=completed
'''
            result = subprocess.run(['bash', '-s'], input=script, cwd=SOURCE, text=True,
                                    env={**os.environ, 'EVERYDAYAI_DEPLOY_STATUS_FILE': str(status)},
                                    capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 255)
            self.assertEqual(status.read_text().strip(), 'uncertain')
            args = result.stdout.splitlines()
            self.assertEqual(args.count('ServerAliveInterval=10'), 1)
            self.assertIn('ServerAliveCountMax=3', args)
            self.assertEqual(args[-5:], ['test@example.invalid', 'bash', '-s', '--', 'check'])

    def test_partial_deployment_builds_only_selected_component(self):
        for option, omitted in [('--frontend-only', 'build_backend'), ('--backend-only', 'build_frontend')]:
            with self.subTest(option=option):
                code, trace, status = self.run_main(options=[option])
                self.assertEqual(code, 0)
                self.assertNotIn(omitted, trace)
                self.assertEqual(status, 'completed')


if __name__ == '__main__':
    unittest.main()
