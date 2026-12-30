"""Offline snapshot regressions. No application imports or production commands."""
from hashlib import sha256
from importlib.util import find_spec
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ci'))
import impact


class ImpactTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.git('init', '-q')
        self.base = self.commit({'README.md': 'initial'})

    def git(self, *args):
        return subprocess.check_output(['git', '-c', 'user.name=test', '-c', 'user.email=test@invalid',
                                        *args], cwd=self.root).decode().strip()

    def commit(self, files):
        for name, content in files.items():
            p = self.root / name
            p.parent.mkdir(exist_ok=True, parents=True)
            p.write_text(content)
        self.git('add', '.')
        self.git('commit', '-qm', 'fixture')
        return self.git('rev-parse', 'HEAD')

    def plan(self, files):
        return impact.analyze(self.base, self.commit(files), self.root)

    def test_platform_packages_include_unchanged_target_and_each_added_revision(self):
        root = impact.PLATFORM_ROOT
        self.base = self.commit({'backend/' + impact.PLATFORM_TEST: '# candidate tests',
                                 root + 'first/v1/SKILL.md': 'existing'})
        sha = self.commit({root + 'second/v1/SKILL.md': 'new',
                           root + 'second/v1/assets/template-schema.json': '{}',
                           root + 'second/v2/SKILL.md': 'next'})
        self.assertTrue(impact.only_platform_packages(self.base, sha, self.root))
        report = impact.analyze(self.base, sha, self.root, platform_targets=['first/v1', 'second/v2'])
        self.assertEqual(report['platform_targets'], ['first/v1', 'second/v2', 'second/v1'])
        self.assertEqual(report['advisory']['frontend']['scope'], 'none')
        self.assertEqual(report['advisory']['backend']['scope'], 'targeted-backend')
        self.assertEqual(report['advisory']['backend']['files'], [impact.PLATFORM_TEST])
        self.assertFalse(impact.only_platform_packages(sha, sha, self.root))
        unchanged = impact.analyze(sha, sha, self.root, platform_targets=['first/v1'])
        self.assertEqual(unchanged['advisory']['backend']['files'], [impact.PLATFORM_TEST])
        with self.assertRaises(ValueError):
            impact.analyze(sha, sha, self.root, platform_targets=['missing/v1'])

    def test_package_fallbacks_retain_global_checks(self):
        root = impact.PLATFORM_ROOT + 'example/'
        old = self.commit({root + 'v1/SKILL.md': 'original'})
        self.assertEqual(impact.analyze(self.base, old, self.root)['advisory']['backend']['scope'], 'backend')
        with self.assertRaises(RuntimeError):
            impact.analyze(self.base, old, self.root, platform_targets=['example/v1'])
        self.base = self.commit({'backend/' + impact.PLATFORM_TEST: '# candidate tests'})
        for files in ({root + 'v1/SKILL.md': 'edited in place'},
                      {root + 'v1/assets/new.md': 'added to existing'},
                      {root + 'v2/SKILL.md': 'new', root + 'v2/other.py': 'x'},
                      {root + 'v3/assets/partial.md': 'no entry point'},
                      {root + 'v4/SKILL.md': 'new', 'backend/migrations/001_x.sql': 'SELECT 1;'}):
            sha = self.commit(files)
            self.assertFalse(impact.only_platform_packages(self.base, sha, self.root))
            report = impact.analyze(self.base, sha, self.root)
            for side in ('frontend', 'backend'):
                self.assertEqual(report['advisory'][side]['scope'], side)
            self.base = sha
        link = self.root / root / 'v5/SKILL.md'
        link.parent.mkdir()
        link.symlink_to('../v1/SKILL.md')
        sha = self.commit({})
        self.assertFalse(impact.only_platform_packages(self.base, sha, self.root))
        self.assertEqual(impact.analyze(self.base, sha, self.root)['platform_targets'], [])

    def test_explicit_platform_sources_must_match_candidate_bytes(self):
        self.commit({impact.PLATFORM_ROOT + 'example/v1/SKILL.md': 'selected'})
        line = 'example/v1 ' + sha256(b'selected').hexdigest()
        env = 'EVERYDAYAI_PLATFORM_SKILL_TARGETS'
        with patch.object(impact.policy, 'ROOT', self.root.resolve()), patch.dict(os.environ, {env: line}):
            self.assertEqual(impact.platform_targets_from_env(), ('example/v1',))
            for malformed in (line + '\n' + line, '../' + line, 'example/v1 ' + '0' * 64):
                os.environ[env] = malformed
                with self.assertRaises(ValueError):
                    impact.platform_targets_from_env()

    def test_shared_tests_and_history(self):
        self.base = self.commit({
            'backend/tests/test_a.py': 'from .helpers import shared',
            'backend/tests/test_b.py': 'def test_b():\n from tests.test_a import shared',
            'backend/tests/test_other.py': 'raise RuntimeError()',
            'backend/tests/manual/test_bad.py': 'from tests.helpers import shared',
            'backend/tests/test_wecom_concurrent_safety.py': 'from tests.helpers import shared'})
        sha = self.commit({'backend/tests/helpers.py': 'shared=1'})
        self.commit({'backend/tests/test_a.py': ''})
        (self.root/'backend/tests/test_b.py').write_text('')
        r = impact.analyze(self.base, sha, self.root)
        self.assertEqual(r['advisory']['backend']['files'], ['tests/test_a.py', 'tests/test_b.py'])
        self.assertEqual(r['advisory']['frontend']['scope'], 'none')
        self.assertEqual(r['ci_shadow']['frontend'], 'full')
        self.assertEqual(r['ci_shadow']['backend_tests'], [])
        self.assertEqual(impact.compare(r, ['backend/tests/test_a.py::test_x',
            'backend/tests/test_other.py'])['missed'], ['backend/tests/test_other.py'])

    def test_api_model_via_service(self):
        model = 'backend/services/orders/response_contracts.py'
        self.base = self.commit({
            model: 'from pydantic import BaseModel\nclass Receipt(BaseModel): id: int',
            'backend/api/routes/orders.py': 'from services.orders.response_contracts import Receipt as R\n'
                                            '@router.get("/orders", response_model=R)\ndef orders(): pass',
            'backend/tests/test_order.py': 'from services.orders.response_contracts import Receipt'})
        d = self.plan({model: 'from pydantic import BaseModel\nclass Receipt(BaseModel): id: int; amount: int'})
        self.assertEqual(d['advisory']['frontend']['scope'], 'frontend')
        self.assertIn('api-signature:api/routes/orders.py', d['advisory']['backend']['reasons'])

    def test_initialization_and_reexports(self):
        query = 'backend/pkg/query.py'
        plain = 'def read(): return 1'
        effect = 'from . import other\nother.constant = 2\n' + plain
        self.base = self.commit({
            query: plain, 'backend/pkg/__init__.py': 'from .query import read as get',
            'backend/pkg/other.py': 'constant = 1',
            'backend/tests/conftest.py': 'from pkg import other',
            'backend/tests/test_smoke.py': 'from pkg import get',
            'backend/tests/test_other.py': 'from pkg.other import constant'})
        d = self.plan({query: 'def read(): return 2'})['advisory']['backend']
        self.assertEqual((d['scope'], d['files']), ('targeted-backend', ['tests/test_smoke.py']))
        for body in (effect, plain):
            r = self.plan({query: body})
            self.assertEqual(r['advisory']['backend']['scope'], 'backend')
            self.base = r['commit']
        self.base = self.commit({'backend/pkg/__init__.py':
            'from .query import read as get\nfrom . import other\n@other.register\ndef flag(): return get()'})
        self.assertEqual(self.plan({query: 'def read(): return 2'})['advisory']['backend']['scope'], 'backend')

    def check_consumer(self, baseline, change, *, package_failure=False):
        self.base = self.commit(baseline)

        def run(files):
            return subprocess.run([sys.executable, '-B', '-m', 'pytest', '-q', '-p', 'no:cacheprovider', *files],
                                  env=dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD='1', PYTEST_ADDOPTS=''),
                                  cwd=self.root / 'backend', text=True, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT)

        downstream = 'tests/test_downstream.py'
        execute = find_spec('pytest') is not None
        if execute:
            before = run(['tests'])
            self.assertEqual(before.returncode, 0, before.stdout)
        report = self.plan(change)['advisory']
        self.assertEqual(report['frontend']['scope'], 'none')
        d = report['backend']
        if package_failure:
            self.assertIn('package-initialization:pkg/__init__.py', d['reasons'])
            self.assertEqual(d['scope'], 'backend')
        else:
            self.assertEqual(d['scope'], 'targeted-backend')
            self.assertIn(downstream, d['files'])
            self.assertNotIn('tests/test_unrelated.py', d['suggested_files'])

        if execute:
            after = run(['tests'] if d['scope'] == 'backend' else d['suggested_files'])
            self.assertEqual(after.returncode, 1, after.stdout)
            self.assertIn('FAILED ' + downstream, after.stdout)

    def test_facade_dynamic_exports(self):
        binding = 'from pkg.query import read\n'
        cases = [
            ('def __getattr__(name):\n    ' + binding + '    return read', 'custom', 'custom()'),
            (binding + 'def __getattr__(name): return read', 'custom', 'custom()'),
            (binding + 'registry = {}\ndef save(func):\n    registry["handler"] = func\n    return func\n'
             '@save\ndef execute(): return read()', 'registry', 'registry["handler"]()'),
        ]
        for facade, symbol, call in cases:
            with self.subTest(facade=facade):
                self.check_consumer({
                    'backend/pkg/query.py': 'def read(): return 1',
                    'backend/pkg/__init__.py': 'from .query import read',
                    'backend/facade.py': facade,
                    'backend/tests/test_downstream.py': f'from facade import {symbol}\ndef test_result(): assert {call} == 1',
                    'backend/tests/test_smoke.py': binding + 'def test_smoke(): assert read() > 0',
                    'backend/tests/test_unrelated.py': 'def test_unrelated(): pass',
                }, {'backend/pkg/query.py': 'def read(): return 2'})

    def test_removed_package_import(self):
        self.check_consumer({
            'backend/mod.py': 'x = 1\ny = 2',
            'backend/pkg/__init__.py': 'from mod import x',
            'backend/pkg/other.py': 'constant = 1',
            'backend/tests/test_smoke.py': 'from mod import y\ndef test_smoke(): assert y == 2',
            'backend/tests/test_downstream.py': 'def test_result():\n    from pkg.other import constant\n    assert constant == 1',
        }, {'backend/mod.py': 'y = 2'}, package_failure=True)

    def test_removed_import_breaks_other_facade_exports(self):
        self.check_consumer({
            'backend/mod.py': 'x = 1\ny = 2',
            'backend/facade.py': 'from mod import x as alias\nconstant = 1',
            'backend/tests/test_smoke.py': 'from mod import y\ndef test_smoke(): assert y == 2',
            'backend/tests/test_downstream.py': 'def test_result():\n    from facade import constant\n    assert constant == 1',
        }, {'backend/mod.py': 'y = 2'})

    def test_boundaries(self):
        for path in ('backend/api/orders.py', 'backend/services/permission.py',
                     'scripts/ci/check_scope.py', 'shared/types.ts'):
            r = self.plan({path: ''})
            self.assertEqual([v['scope'] for v in r['advisory'].values()], ['frontend', 'backend'])
        with self.assertRaises(RuntimeError):
            self.plan({'backend/.env': ''})

    def test_test_only_and_delete(self):
        r = self.plan({'backend/tests/test_feature.py': 'raise RuntimeError()'})
        self.assertEqual(r['advisory']['backend']['scope'], 'targeted-backend')
        self.base = r['commit']
        self.git('rm', '-q', 'backend/tests/test_feature.py')
        r = self.plan({'README.md': 'delete'})
        self.assertEqual(r['advisory']['backend']['scope'], 'backend')
        self.assertFalse(r['advisory']['backend']['files'])

    def test_dynamic_test_consumer(self):
        self.base = self.commit({
            'backend/tests/__init__.py': '',
            'backend/tests/test_base.py': 'def get(): return 1',
            'backend/tests/test_consumer.py': 'def test_consumer():\n importlib.import_module(path).get()'})
        d = self.plan({'backend/tests/test_base.py': 'def get(): return 2'})['advisory']['backend']
        self.assertEqual(d['scope'], 'targeted-backend')
        self.assertEqual(d['direct'], ['tests/test_base.py'])
        self.assertEqual(d['additional_files'], ['tests/test_consumer.py'])

    def test_dynamic_and_config(self):
        r = self.plan({'backend/tests/test_x.py': '__import__(name)', 'backend/pytest.ini': ''})
        self.assertIn('dynamic-python-reference', r['advisory']['backend']['reasons'])
        self.assertEqual(r['advisory']['frontend']['scope'], 'none')

    @unittest.skipUnless((impact.policy.ROOT / 'frontend/node_modules/vitest').is_dir(),
                         'requires installed Vitest')
    def test_related_and_mapping(self):
        self.base = self.commit({
            'frontend/vitest.config.ts': 'throw Error()',
            'frontend/src/a.test.ts': 'import "@/b"; throw Error()',
            'frontend/src/b.ts': 'import "./c"',
            'frontend/src/unrelated.ts': 'require(name); //' + 'x' * 4500000,
            'backend/tests/test_ip_location_service.py': ''})
        r = self.plan({'frontend/src/c.ts': 'throw Error()',
                       'backend/services/ip_location_service.py': ''})
        self.assertEqual(r['advisory']['frontend']['files'], ['src/a.test.ts'])
        self.assertEqual(r['advisory']['frontend']['scope'], 'targeted-frontend')
        self.assertEqual(r['advisory']['backend']['files'], ['tests/test_ip_location_service.py'])
        self.assertEqual(r['ci_shadow']['backend'], 'full')

    def test_leaf_dynamic_patch_and_unrelated(self):
        self.base = self.commit({
            'backend/tests/test_a.py': 'def test_a():\n import services.leaf',
            'backend/tests/test_b.py': 'monkeypatch.setattr("services.leaf.run", f)',
            'backend/tests/test_c.py': 'importlib.import_module("services.leaf")',
            'backend/tests/test_x.py': 'import other'})
        r = self.plan({'backend/services/leaf.py': 'raise RuntimeError()'})
        d = r['advisory']['backend']
        self.assertEqual(d['scope'], 'targeted-backend')
        self.assertEqual(d['direct'], ['tests/test_a.py', 'tests/test_b.py', 'tests/test_c.py'])
        r = self.plan({'backend/tests/test_unknown.py': 'importlib.import_module(name)'})
        self.assertEqual(r['advisory']['backend']['scope'], 'backend')

    def test_dynamic_precautions_are_not_hits(self):
        self.base = self.commit({
            'backend/tests/test_leaf.py': 'import leaf',
            'backend/loader.py': 'def load(n): return __import__(n)\nalias = load\nLABEL = 1',
            'backend/bridge.py': 'from loader import alias',
            'backend/tests/test_bridge.py': 'import bridge',
            'backend/tests/test_label.py': 'from loader import LABEL',
            'backend/tests/test_plugin.py': 'importlib.import_module(plugin)'})
        report = self.plan({'backend/leaf.py': 'x=1'})
        d = report['advisory']['backend']
        self.assertEqual(d['scope'], 'targeted-backend')
        self.assertEqual(d['files'], ['tests/test_leaf.py'])
        self.assertEqual(d['additional_files'], ['tests/test_bridge.py', 'tests/test_plugin.py'])
        self.assertEqual(len(d['suggested_files']), 3)
        name = 'backend/tests/test_bridge.py'
        self.assertEqual(impact.compare(report, [name])['missed'], [name])
        self.base = self.commit({'backend/unknown.py': 'def run(n): return __import__(n)'})
        r = self.plan({'backend/leaf.py': 'x=2'})
        self.assertIn('uncovered-dynamic-caller:unknown.py', r['advisory']['backend']['reasons'])

    @unittest.skipUnless((impact.policy.ROOT / 'frontend/node_modules/vitest').is_dir(),
                         'requires installed Vitest')
    def test_relative_js_and_computed_import(self):
        self.base = self.commit({
            'frontend/src/a.test.ts': 'import "./palette"',
            'frontend/src/b.test.ts': 'import { shade } from "./palette.js"',
            'frontend/src/palette.ts': 'export const shade = 1'})
        d = self.plan({'frontend/src/palette.ts': 'export const shade = 2'})['advisory']['frontend']
        self.assertEqual(d['direct'], ['src/a.test.ts', 'src/b.test.ts'])
        self.assertEqual(d['scope'], 'targeted-frontend')
        self.base = self.commit({'frontend/src/b.test.ts': 'const x = v => import("./" + v)'})
        d = self.plan({'frontend/src/palette.ts': 'export const shade = 3'})['advisory']['frontend']
        self.assertEqual(d['scope'], 'frontend')
        self.assertIn('uncertain-frontend:src/b.test.ts', d['reasons'])

    @unittest.skipUnless((impact.policy.ROOT / 'frontend/node_modules/vitest').is_dir(),
                         'requires installed Vitest')
    def test_snapshot_loaders(self):
        self.base = self.commit({
            'frontend/src/calc.ts': 'export const amount = 1',
            'frontend/src/ab.test.ts': 'import "./calc.ts"',
            'frontend/src/actual.test.ts': 'import {vi as v} from "vitest"; v.importActual<T>("@/calc")',
            'frontend/src/mock.test.ts': 'const {importMock: load} = vi; load<T>("./calc.js")',
            'frontend/src/require.test.ts': 'require("./calc")',
            'frontend/src/helper.ts': 'const load = vi.importActual; load("./calc")',
            'frontend/src/via.test.ts': 'import "./helper"',
            'frontend/src/other.test.ts': 'vi.importActual("./other")',
            'frontend/src/other.ts': 'export const value = 1',
            'frontend/src/unused.ts': 'require(path); import(name)'})
        d = self.plan({'frontend/src/calc.ts': 'export const amount = 2'})['advisory']['frontend']
        self.assertEqual(d['scope'], 'targeted-frontend')
        self.assertEqual(d['direct'], ['src/ab.test.ts', 'src/actual.test.ts',
                                       'src/mock.test.ts', 'src/require.test.ts'])
        self.assertEqual(d['files'], d['direct'] + ['src/via.test.ts'])
        for source in ('require("./"+name)', 'vi.importMock(path)', 'vi.importActual("./missing")'):
            with self.subTest(source=source):
                self.base = self.commit({'frontend/src/helper.ts': source,
                                         'frontend/src/calc.ts': 'export const amount = 2'})
                d = self.plan({'frontend/src/calc.ts': 'export const amount = 3'})['advisory']['frontend']
                self.assertEqual(d['scope'], 'frontend')
                self.assertIn('uncertain-frontend:src/helper.ts', d['reasons'])
                self.assertIn('src/ab.test.ts', d['files'])

    @unittest.skipUnless((impact.policy.ROOT / 'frontend/node_modules/vitest').is_dir(),
                         'requires installed Vitest')
    def test_cross_component_data(self):
        self.base = self.commit({
            'frontend/src/utils/data.ts': 'import data from "../../../backend/config/format.json"',
            'frontend/src/read.test.ts': 'import "./utils/data"',
            'backend/config/format.json': '{}'})
        d = self.plan({'backend/config/other.json': '{}'})['advisory']
        self.assertEqual(d['frontend']['scope'], 'none')
        d = self.plan({'backend/config/format.json': '{"version":2}'})['advisory']
        self.assertEqual(d['frontend']['scope'], 'frontend')
        self.assertIn('shared-frontend-asset:backend/config/format.json', d['frontend']['reasons'])
        self.assertEqual(d['backend']['scope'], 'backend')

    def test_conftest_does_not_fabricate_hits(self):
        self.base = self.commit({'backend/tests/conftest.py': 'import leaf',
                                 'backend/tests/test_indirect.py': 'import other',
                                 'backend/tests/test_direct.py': 'import leaf'})
        r = self.plan({'backend/leaf.py': 'x = 42'})
        self.assertEqual(r['advisory']['backend']['scope'], 'backend')
        self.assertEqual(impact.compare(r, ['backend/tests/test_indirect.py'])['direct_missed'],
                         ['backend/tests/test_indirect.py'])

    def test_missing_node(self):
        from unittest.mock import patch
        with patch('impact.subprocess.run', wraps=subprocess.run) as run:
            original = run._mock_wraps
            def offline(args, **kwargs):
                if args[0] == 'node':
                    raise FileNotFoundError()
                return original(args, **kwargs)
            run.side_effect = offline
            r = self.plan({'frontend/src/a.ts': ''})
        self.assertIn('vitest-discovery-unavailable', r['advisory']['frontend']['reasons'])

    def test_rename(self):
        self.base = self.commit({'backend/tests/test_old.py': 'import os'})
        self.git('mv', 'backend/tests/test_old.py', 'backend/tests/test_new.py')
        r = self.plan({'README.md': 'rename'})
        self.assertEqual(r['advisory']['backend']['files'], ['tests/test_new.py'])
        self.assertEqual(r['advisory']['backend']['scope'], 'backend')


class HistoryTests(unittest.TestCase):
    @unittest.skipUnless((impact.policy.ROOT / 'frontend/node_modules/vitest').is_dir(),
                         'requires installed Vitest')
    def test_frontend_history_stays_targeted(self):
        for rev, count in [('a07366d4', 4), ('e0842590', 1), ('b5fd600b', 3), ('3f9b13f0', 6)]:
            with self.subTest(rev=rev):
                try:
                    base, sha = [impact.policy.git('rev-parse', '--verify', '--quiet', rev + suffix)
                                 .decode().strip() for suffix in ('^', '^{commit}')]
                except subprocess.CalledProcessError:
                    self.skipTest('history not available in shallow checkout')
                d = impact.analyze(base, sha)['advisory']['frontend']
                self.assertEqual(d['scope'], 'targeted-frontend', d['reasons'])
                self.assertEqual(len(d['files']), count)

    def test_mapped_module_snapshot(self):
        root = impact.policy.ROOT
        sha = '1465a2fdf47b9d57075808ea3444578fff3aca29'
        if subprocess.run(['git', 'cat-file', '-e', sha], cwd=root).returncode:
            self.skipTest('snapshot unavailable')
        reasons, precaution = set(), {}
        hits = impact.backend(root, sha, {'services/ip_location_service.py'}, reasons, precaution)
        self.assertEqual(reasons, set())
        self.assertIn('tests/test_ip_location_service.py', hits)
        self.assertTrue(precaution)
        self.assertTrue(all(precaution.values()))

    def test_historical_deferred_dictionary_exports(self):
        for rev, previous in [('8fcba2e7', 27), ('94fd9cc5', 75)]:
            try:
                base, sha = [impact.policy.git('rev-parse', '--verify', '--quiet', rev + suffix)
                             .decode().strip() for suffix in ('^', '^{commit}')]
            except subprocess.CalledProcessError:
                self.skipTest('history unavailable')
            d = impact.analyze(base, sha)['advisory']['backend']
            self.assertEqual(d['scope'], 'targeted-backend')
            self.assertLessEqual(len(d['suggested_files']), previous)
            self.assertEqual(len(d['additional_files']), 4)

    def test_direct_coverage_before_followup(self):
        commits = []
        for rev in ('3c91407a', 'a813d3ab', '94fd9cc5'):
            try:
                commits.append(impact.policy.git('rev-parse', '--verify', '--quiet',
                                                 rev + '^{commit}').decode().strip())
            except subprocess.CalledProcessError:
                self.skipTest('history not available in shallow checkout')
        base, first, followup = commits
        report = impact.analyze(base, first)
        # Independent file-level counts supplied by the historical failure summary.
        counts = {'test_content_objects_postgres.py': 12, 'test_ecommerce_recovery_postgres.py': 1,
                  'test_image_argument_correction.py': 1}
        failures = ['backend/tests/' + name for name, n in counts.items() for _ in range(n)]
        d = report['advisory']['backend']
        self.assertEqual(impact.compare(report, failures),
                         dict(total=14, missed=[], direct_missed=[]))
        for name in counts:
            self.assertEqual(len(d['evidence']['tests/' + name]), 2)
        self.assertLess(len(d['direct']), len(d['files']))
        self.assertEqual(report['ci_shadow']['backend_tests'], [])
        final = impact.analyze(base, followup)
        self.assertFalse(impact.compare(final, failures)['direct_missed'])
        delta = impact.analyze(first, followup)
        self.assertEqual(len(delta['changes']), 3)
        self.assertEqual(delta['advisory']['backend']['scope'], 'targeted-backend')
        self.assertFalse(impact.compare(delta, failures)['direct_missed'])


if __name__ == "__main__":
    unittest.main()
