"""Local parallelism and cache isolation. No external package source."""
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ci'))
import release_environment as env


class ReleaseEnvironmentTests(unittest.TestCase):
    def test_tool_identity_preserves_values_and_ordered_options(self):
        def key(raw, pip=False):
            return env.fingerprint(dict(data=env.tool_json(raw, Path('/repo'), package_list=pip)))

        self.assertEqual(key('{"offline":true,"audit":false}'), key('{"audit":false, "offline":true}'))
        self.assertNotEqual(key('{"offline":true}'), key('{"offline":false}'))
        self.assertNotEqual(key('{"args":["a","b"]}'), key('{"args":["b","a"]}'))
        self.assertEqual(key('{"dependencies":{"x":{"version":"1","name":"x"}}}'),
                         key('{"dependencies":{"x":{"name":"x","version":"1"}}}'))
        self.assertEqual(key('[{"name":"x","version":"1"},{"name":"y"}]', True),
                         key('[{"name":"y"},{"version":"1","name":"x"}]', True))
        self.assertNotEqual(key('[{"version":"1"}]', True), key('[{"version":"2"}]', True))

    def test_failure_waits_for_sibling(self):
        barrier = threading.Barrier(2, timeout=5)
        finished = threading.Event()

        def phase(side):
            barrier.wait()
            if side == 'frontend':
                raise RuntimeError('frontend failed')
            finished.set()

        with self.assertRaisesRegex(RuntimeError, 'frontend failed'):
            env.parallel(('frontend', 'backend'), phase)
        self.assertTrue(finished.is_set())

    def test_locked_cache_rebuild_and_input_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            builds = []

            def run(args, cwd, check):
                if 'venv' in args:
                    (cwd / 'venv').mkdir()
                elif 'wheel' in args:
                    stage = args[args.index('-w') + 1]
                    stage.mkdir()
                    (stage / 'fixture.whl').write_text('expected')
                    builds.append(stage)
                else:
                    cache = args[args.index('--find-links') + 1]
                    self.assertEqual((cache / 'fixture.whl').read_text(), 'expected')

            def prepare(n):
                directory = root / str(n) / 'backend'
                directory.mkdir(parents=True)
                (directory / 'requirements.txt').write_text('v2' if n == 4 else 'v1')
                env.prepare(directory.parent, root, 'backend', 'python')

            with patch.object(env.platform, 'platform', return_value='fixture'), patch.object(env.subprocess, 'run', run), patch.object(
                    env.subprocess, 'check_output', return_value=b'tool'):
                env.parallel([1, 2], prepare)
                self.assertEqual(len(builds), 1)
                next(root.rglob('fixture.whl')).write_text('corrupt')
                prepare(3)
                prepare(4)
                self.assertEqual(len(builds), 3)
                with self.assertRaises(RuntimeError):
                    env.prepare(root / '1', root, 'backend', 'python')


if __name__ == '__main__':
    unittest.main()
