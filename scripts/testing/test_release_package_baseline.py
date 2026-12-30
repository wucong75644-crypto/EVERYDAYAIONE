"""Offline Git fixture for package-only increments and invalidated release evidence."""
from contextlib import ExitStack, redirect_stdout
from functools import partial
import io
import os
from pathlib import Path
import signal
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ci'))
import impact
import release_tests as rt


class PackageBaseline(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.repo = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.git = partial(rt.git, root=self.repo)
        self.git('init', '-q')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('config', 'user.name', 'fixture')
        self.states = self.repo / '.git/release-tests'
        self.calls = []
        self.context = {'backend': 'py', 'frontend': 'node'}
        for obj, name, value in [
                (rt, 'ROOT', self.repo), (rt, 'git', self.git),
                (rt, 'identity', self.identity), (rt, 'execute', self.execute),
                (impact, 'analyze', partial(impact.analyze, root=self.repo)),
                (impact, 'only_platform_packages', partial(impact.only_platform_packages, root=self.repo)),
                (impact.policy, 'ROOT', self.repo)]:
            stack.enter_context(patch.object(obj, name, value))
        stack.enter_context(patch.dict(os.environ, EVERYDAYAI_PLATFORM_SKILL_TARGETS='',
                                       EVERYDAYAI_RELEASE_PLAN_FD=''))
        stack.enter_context(patch.object(impact.policy, 'policy_digest', return_value='policy'))
        stack.enter_context(patch.object(signal, 'signal'))
        self.output = stack.enter_context(redirect_stdout(io.StringIO()))
        self.base = self.commit('backend/' + impact.PLATFORM_TEST)
        self.ancestor = self.commit('shared.txt')

    def identity(self, commands, targeted, commit):
        return dict(commit=commit, tree=self.git('rev-parse', commit + '^{tree}').decode().strip(),
                    commands=commands, policy='p', host='os', dirty=False,
                    context={k: self.context[k] for k in commands})

    def execute(self, side, args, phase, *, platform_targets=()):
        self.calls.append((side, tuple(platform_targets)))
        phase.update(status='passed', exit_code=0, cases='a' * 64, failed=0,
                     total=1, skipped=0, skipped_files=[], covered=[impact.PLATFORM_TEST])

    def commit(self, path):
        file = self.repo / path
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_text(path + '\n')
        self.git('add', '--', path)
        self.git('commit', '-qm', 'fixture')
        return rt.head()

    def add_package(self, target='demo/v1'):
        return self.commit(impact.PLATFORM_ROOT + target + '/SKILL.md')

    def run_tests(self, mode='auto', scope='full'):
        args = ['release_tests.py', scope, mode]
        if mode == 'auto':
            args.extend(['--commit', rt.head(), '--base', self.base])
        self.calls.clear()
        with patch.object(sys, 'argv', args):
            rt.main()

    def test_two_package_commits_over_full_record_keep_main_docs_and_refresh_each_time(self):
        self.run_tests('run')
        self.add_package()
        self.add_package('demo/v2')
        for _ in range(2):
            self.run_tests()
            self.assertEqual(self.calls, [('backend', ('demo/v1', 'demo/v2'))])
            self.assertIn('verified_base=' + self.ancestor, self.output.getvalue())
            self.assertIn('base=' + self.base, self.output.getvalue())

    def test_both_component_records_can_prove_complete_execution(self):
        self.run_tests()
        self.add_package()
        self.run_tests()
        self.assertEqual(self.calls, [('backend', ('demo/v1',))])

    def test_missing_phase_or_changed_context_does_not_shorten(self):
        self.run_tests('run', 'backend')
        self.add_package()
        self.run_tests()
        self.assertCountEqual(self.calls, [('backend', ('demo/v1',)), ('backend', ()), ('frontend', ())])
        self.context['backend'] = 'new'
        self.run_tests()
        self.assertCountEqual(self.calls, [('backend', ('demo/v1',)), ('backend', ())])
        self.add_package('demo/v2')
        self.context['frontend'] = 'new'
        self.run_tests()
        self.assertEqual(len(self.calls), 3)

    def test_intermediate_failure_blocks_older_proof(self):
        self.run_tests('run')
        parent = self.add_package()
        self.run_tests()
        (self.states / parent / 'incomplete').touch()
        self.add_package('demo/v2')
        self.run_tests()
        self.assertEqual(len(self.calls), 3)

    def test_unrelated_commit_is_not_skipped(self):
        self.run_tests('run')
        self.commit('runtime.conf')
        self.add_package()
        self.run_tests()
        self.assertEqual(len(self.calls), 3)

    def test_interrupt_then_single_phase_still_requires_other_phase(self):
        self.base = self.ancestor
        commit = self.add_package()
        self.run_tests('run')
        (self.states / commit / 'incomplete').touch()
        self.run_tests('run', 'frontend')
        self.assertTrue((self.states / commit / 'needs-full').exists())
        self.run_tests()
        self.assertCountEqual(self.calls, [('backend', ('demo/v1',)), ('backend', ())])
        self.assertFalse((self.states / commit / 'needs-full').exists())

    def test_partially_skipped_batch_fails_and_forces_full_recovery(self):
        self.base = self.ancestor
        self.add_package()
        commit = self.add_package('demo/v2')

        def partial_skip(side, args, phase, *, platform_targets):
            phase.update(status='passed', total=2, skipped=1)

        with patch.object(rt, 'execute', partial_skip), self.assertRaisesRegex(RuntimeError, 'must all execute'):
            self.run_tests()
        self.assertTrue((self.states / commit / 'incomplete').exists())
        self.run_tests()
        self.assertCountEqual(self.calls, [('backend', ('demo/v1', 'demo/v2')), ('backend', ()), ('frontend', ())])

    def test_new_explicit_target_checked_even_if_no_code_tests_required(self):
        import hashlib
        self.add_package()
        self.base = self.add_package('demo/v2')
        for target, mode in [('demo/v1', 'run'), ('demo/v2', 'auto')]:
            path = self.repo / impact.PLATFORM_ROOT / target / 'SKILL.md'
            os.environ['EVERYDAYAI_PLATFORM_SKILL_TARGETS'] = target + ' ' + hashlib.sha256(path.read_bytes()).hexdigest()
            self.run_tests(mode)
            self.assertEqual(self.calls[0], ('backend', (target,)))
            self.assertEqual(len(self.calls), 3 if mode == 'run' else 1)


if __name__ == '__main__':
    unittest.main()
