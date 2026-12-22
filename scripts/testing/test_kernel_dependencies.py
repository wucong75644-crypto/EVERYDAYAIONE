"""Offline pytest subprocess regression. Run with backend/venv/bin/python."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


class KernelDependenciesTests(unittest.TestCase):
    def test_real_fixture_scope_and_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests = root / 'tests'
            tests.mkdir()
            source = Path(__file__).resolve().parents[2] / 'backend/tests/kernel_fixtures.py'
            (tests / '__init__.py').touch()
            shutil.copy(source, tests / source.name)
            sandbox = root / 'services/sandbox'
            sandbox.mkdir(parents=True)
            (sandbox / 'functions.py').write_text(
                'def build_sandbox_environment(): return {"FILTERED": "yes"}\n')
            (sandbox / 'sandbox_worker.py').write_text("""
import os
from pathlib import Path
assert os.environ['FILTERED'] == 'yes'
with Path('imports').open('a') as log:
    print(os.getpid(), file=log)
_PANDAS_AVAILABLE = not Path('missing').exists()
_MATPLOTLIB_AVAILABLE = True
""")
            (tests / 'test_example.py').write_text("""
from pathlib import Path
import pytest
from tests.kernel_fixtures import kernel_dependencies

def test_plain(): pass

@pytest.mark.skip
def test_skipped(kernel_dependencies): pass

@pytest.mark.parametrize('n', [1, 2])
def test_uses_worker(kernel_dependencies, n):
    if Path('timeout').exists():
        raise TimeoutError
""")

            (tests / 'test_second.py').write_text('''
from tests.kernel_fixtures import kernel_dependencies

def test_other_module(kernel_dependencies): pass
''')

            def run(*args, code=0):
                result = subprocess.run([sys.executable, '-m', 'pytest', '-q', *args],
                                        cwd=root, capture_output=True, text=True,
                                        env={'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1'})
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                return result.stdout

            imports = root / 'imports'
            run('--collect-only')
            run('-k', 'plain or skipped')
            self.assertFalse(imports.exists())
            run()
            self.assertEqual(len(imports.read_text().splitlines()), 1)
            (root / 'missing').touch()
            failure = run(code=1)
            self.assertIn('CalledProcessError', failure)
            self.assertIn('3 errors', failure)
            self.assertEqual(len(imports.read_text().splitlines()), 2)
            (root / 'missing').unlink()
            (root / 'timeout').touch()
            self.assertIn('TimeoutError', run(code=1))
            self.assertEqual(len(imports.read_text().splitlines()), 3)


if __name__ == '__main__':
    unittest.main()
