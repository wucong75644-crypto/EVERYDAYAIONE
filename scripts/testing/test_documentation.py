"""Offline document impact and release diagnostics, with real Git snapshots."""
import contextlib
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts/ci'))
import check_scope
import documentation as docs
import impact


class GuidanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        index = list(docs.references(docs.INDEX, (ROOT / docs.INDEX).read_text()))
        guides, cls.archives = docs.catalog(index)
        cls.guides = {p: list(docs.references(p, (ROOT / p).read_text())) for p in guides
                      if p != 'README.md' or (ROOT / p).is_file()}

    def test_current_entry_points_and_references(self):
        self.assertFalse(docs.missing_routes(self.guides))
        for path, refs in self.guides.items():
            with self.subTest(path=path):
                text = (ROOT / path).read_text()
                for ref in refs:
                    if ref.historical and path != docs.INDEX:
                        continue
                    file = ROOT / ref.target
                    self.assertTrue(file.exists(), (path, ref))
                    if ref.anchor and file.suffix == '.md':
                        self.assertIn(ref.anchor, docs.headings(file.read_text()), (path, ref))
                self.assertNotIn('500/120/15/4', text)
                self.assertNotIn('必须同时更新 `FUNCTION_INDEX.md`', text)

    def test_index_drives_current_guide_selection_and_archive_scope(self):
        for source, guide in [('scripts/cloud/bootstrap/schema.sql', 'docs/development/CLOUD.md'),
                              ('scripts/cloud/native-packages.json', 'docs/development/CLOUD_SCHEMA_BOOTSTRAP.md'),
                              ('frontend/package.json', 'frontend/TESTING.md')]:
            with self.subTest(source=source):
                result = docs.review_locations(self.guides, {}, {source}, set())
                self.assertIn(guide, {row['document'] for row in result})
        self.assertIn('docs/guides/SECURITY_FIXES_2026-01-28.md', self.archives)
        for path, target in [('docs/CURRENT_ISSUES.md', 'backend/scripts/backfill_generated_assets.py'),
                             ('docs/PROJECT_OVERVIEW.md', 'frontend/src/utils/fileCategory.ts')]:
            self.assertTrue(any(r.target == target and r.historical for r in self.guides[path]))
            self.assertNotIn(path, {row['document'] for row in
                                    docs.review_locations(self.guides, {}, {target}, set())})

    def test_repository_ownership_examples(self):
        guides = self.guides
        for source in ['backend/services/tools/policy.py', 'backend/services/model_gateway.py',
                       'backend/services/skills/runtime.py', 'backend/services/scheduler/task_executor.py',
                       'frontend/src/hooks/useTaskStatusSync.ts', 'backend/services/wecom/actor_enqueue.py',
                       'backend/services/prompt_builder/templates/rules.md', 'backend/services/file_executor.py']:
            self.assertTrue((ROOT / source).is_file())
            result = docs.review_locations(guides, {}, {source}, set())
            self.assertIn(docs.ARCHITECTURE, {row['document'] for row in result}, source)
        self.assertFalse(docs.review_locations(guides, {}, {'backend/tests/test_unrelated.py'}, set()))

    def test_runtime_markdown_is_not_a_guide(self):
        for path in ['backend/services/prompt_builder/templates/rules.md',
                     'backend/config/ecommerce_planner_prompts/v5/00-integration-rules.md',
                     'examples/skills/catalog/platform/reference-image-prompts/v5/SKILL.md']:
            self.assertTrue((ROOT / path).is_file(), path)
            self.assertFalse(docs.document(path))
            self.assertFalse(check_scope.documentation(path))


class DocumentImpactTests(unittest.TestCase):
    code = 'backend/services/tools/dispatch.py'
    guide = 'docs/guide.md'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.git('init', '-q', '-b', 'main')
        self.base = self.commit({
            self.code: 'def call(): return 0\n',
            'backend/tests/test_dispatch.py': 'from services.tools.dispatch import call\n',
            docs.ARCHITECTURE: '# 边界\n[工具](../../backend/services/tools/)\n',
            self.guide: '# 当前 用法\n[早期错误](absent.md)\n',
            'docs/README.md': '[入口](guide.md#当前-用法)\n<!-- docs:history -->\n[专题](document/)\n'})

    def git(self, *args):
        return subprocess.check_output(['git', '-c', 'user.name=test', '-c', 'user.email=test@invalid',
                                        *args], cwd=self.root).decode().strip()

    def commit(self, files):
        for name, body in files.items():
            path = self.root / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text(body)
        self.git('add', '-A')
        self.git('commit', '-qm', 'offline snapshot')
        return self.git('rev-parse', 'HEAD')

    def plan(self, files):
        return impact.analyze(self.base, self.commit(files), self.root)

    def test_mapping_remains_advisory_after_edit_or_removal_of_link(self):
        with patch.object(docs, 'referrers', side_effect=AssertionError('unexpected archive search')):
            plan = self.plan({self.code: 'def call(): return 1', 'docs/unrelated.md': 'note'})
        self.assertEqual(plan['advisory']['backend']['suggested_files'], ['tests/test_dispatch.py'])
        self.assertEqual(plan['advisory']['frontend']['scope'], 'none')
        report = plan['documentation']
        self.assertEqual(report['errors'], [])
        item, = report['review']
        self.assertEqual((item['source'], item['document'], item['updated'], item['line']),
                         (self.code, docs.ARCHITECTURE, False, 2))
        changed = self.plan({docs.ARCHITECTURE: '# 边界\n[工具](../../backend/services/tools/)\n新日期'})
        self.assertTrue(changed['documentation']['review'][0]['updated'])
        dropped = self.plan({docs.ARCHITECTURE: '# 边界\n已删除旧条目'})
        self.assertEqual(dropped['documentation']['review'][0]['version'], 'base')
        self.assertEqual(changed['advisory'], dropped['advisory'])
        self.assertEqual(check_scope.fingerprint(changed), changed['fingerprint'])
        with contextlib.redirect_stdout(io.StringIO()):
            docs.show(report)

    def test_unrelated_and_old_breakage_do_not_block(self):
        plan = self.plan({'backend/tests/test_other.py': 'def test_ok(): pass',
                          self.guide: '# 当前 用法\n补充\n[早期错误](absent.md)\n'})
        self.assertEqual(plan['documentation'], {'review': [], 'errors': []})
        self.assertEqual(plan['advisory']['backend']['scope'], 'targeted-backend')

    def test_links_literal_paths_and_code_examples(self):
        plan = self.plan({'docs/nested/中文 名.md': '# 正文',
                          'docs/nested/test.md': (
                              '[有效](%E4%B8%AD%E6%96%87%20%E5%90%8D.md#正文)\n'
                              '[带空格](<中文 名.md>)\n'
                              '[外部](https://example.invalid/path) [邮件](mailto:a@example.invalid)\n'
                              '`[示例](no.md)` `docs/<placeholder>.md`\n'
                              '```md\n[示例](no.md)\n```\n'
                              '~~~\n`backend/missing.py`\n~~~\n'
                              '[引用]: ../gone.md\n'
                              '`backend/missing.py`\n'
                              '[标题](../guide.md#错误)\n')})
        self.assertEqual(plan['ci_shadow']['tier'], 'light')
        self.assertEqual([v['scope'] for v in plan['advisory'].values()], ['none', 'none'])
        report = plan['documentation']
        self.assertEqual([(i['line'], i['target'], i['reason']) for i in report['errors']],
                         [(11, 'docs/gone.md', 'missing-path'), (12, 'backend/missing.py', 'missing-path'),
                          (13, self.guide, 'missing-anchor')])
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(RuntimeError):
            docs.show(report)

    def test_common_markdown_forms_do_not_report_false_positives(self):
        report = self.plan({'docs/topic.md': (
            '摘要\n====\n## [指南](guide.md)\n## 指南\n<a id="jump"></a>\n'
            '[摘要](#摘要) [同名](#指南-1) [锚点](#jump)\n'
            '<!-- [draft](draft.md) -->\n<!--\n[deleted](gone.md)\n-->\n'
            '[^note]: footnote\n    [example](sample.md)\n')})['documentation']
        self.assertFalse(report['errors'])

    def test_proposed_file_in_topic_is_a_review_hint_but_broken_link_is_an_error(self):
        report = self.plan({
            '.agents/skills/check/SKILL.md': '# Check',
            'docs/document/plan.md': ('拟新增 `backend/future.py`\n'
                                      '[实际入口](../../backend/future.py)\n'
                                      '`.agents/skills/check/SKILL.md`\n')
        })['documentation']
        issue, = report['errors']
        hint, = report['review']
        self.assertEqual((issue['line'], issue['reason']), (2, 'missing-path'))
        self.assertEqual((hint['line'], hint['reason']), (1, 'unverified-path'))

    def test_deleted_code_does_not_use_a_dirty_or_untracked_replacement(self):
        self.base = self.commit({'docs/development/help.md': '[入口](../../backend/services/tools/dispatch.py)'})
        self.git('mv', self.code, 'backend/services/tools/dispatch_new.py')
        sha = self.commit({})
        (self.root / self.code).write_text('untracked')
        item, = impact.analyze(self.base, sha, self.root)['documentation']['errors']
        self.assertEqual((item['document'], item['line'], item['moved_to']),
                         ('docs/development/help.md', 1, 'backend/services/tools/dispatch_new.py'))

    def test_removed_heading_breaks_unchanged_index_in_snapshot(self):
        self.base = self.commit({'docs/another.md': '[link](guide.md#当前-用法)'})
        sha = self.commit({self.guide: '# 已改名'})
        (self.root / self.guide).write_text('# 当前 用法')
        report = impact.analyze(self.base, sha, self.root)['documentation']
        self.assertEqual({i['document'] for i in report['errors']}, {'docs/README.md', 'docs/another.md'})
        self.assertEqual({i['reason'] for i in report['errors']}, {'missing-anchor'})

    def test_rename_checks_incoming_links_and_new_relative_location(self):
        self.base = self.commit({self.guide: '# 当前 用法\n[关联](README.md)'})
        self.git('mv', self.guide, 'docs/document/new.md')
        report = self.plan({'docs/other.md': 'unrelated'})['documentation']
        self.assertEqual(len(report['errors']), 2)
        self.assertEqual(report['errors'][0]['moved_to'], 'docs/document/new.md')
        self.assertEqual(report['errors'][1]['target'], 'docs/document/README.md')
        fixed = self.plan({'docs/README.md': '[新入口](document/new.md#当前-用法)',
                           'docs/document/new.md': '# 当前 用法\n[关联](../README.md)'})
        self.assertFalse(fixed['documentation']['errors'])

    def test_delete_last_child_and_retained_history(self):
        self.base = self.commit({'docs/other.md': '`backend/services/tools/dispatch.py`',
                                 'docs/document/past.md': '[旧证据](../../backend/services/tools/dispatch.py)'})
        self.git('rm', self.code)
        plan = self.plan({'docs/README.md': 'changed'})
        report = plan['documentation']
        self.assertEqual({i['document'] for i in report['errors']}, {docs.ARCHITECTURE, 'docs/other.md'})
        self.assertTrue(any(item.get('historical') for item in report['review']))
        self.assertEqual(plan['advisory']['backend']['scope'], 'backend')

    def test_runtime_markdown_stays_in_application_scope(self):
        path = 'backend/services/prompt_builder/templates/rules.md'
        plan = self.plan({path: '[包内](resource.md)'})
        self.assertEqual(plan['ci_shadow']['tier'], 'full')
        self.assertEqual(plan['advisory']['backend']['scope'], 'backend')
        self.assertFalse(plan['documentation']['errors'])

    def test_archive_and_current_sections_of_same_file_diverge(self):
        live = 'docs/guide.md'
        record = 'docs/records/old.md'
        link = '[工具](../backend/services/tools/dispatch.py)'
        self.base = self.commit({
            docs.INDEX: '[指南](guide.md)\n<!-- docs:history -->\n[记录](records/old.md)\n',
            live: link + '\n<!-- docs:history -->\n' + link + '\n<!-- docs:current -->\n' + link,
            record: '`backend/services/tools/dispatch.py`',
        })
        self.git('mv', self.code, 'backend/services/tools/next.py')
        report = self.plan({live: (self.root / live).read_text() + '\n无关更新'})['documentation']
        self.assertEqual([(r['document'], r['line']) for r in report['errors']], [(live, 1), (live, 5)])
        self.assertEqual({(r['document'], r['line']) for r in report['review'] if r.get('historical')},
                         {(live, 3), (record, 1)})
        for row in report['errors']:
            self.assertEqual(row['moved_to'], 'backend/services/tools/next.py')

    def test_inline_commands_labels_and_comment_boundaries(self):
        report = self.plan({'scripts/launch.sh': 'true',
                            'docs/development/how.md': (
                                '在仓库根目录执行 `./scripts/launch.sh`\n'
                                '[`./scripts/display.sh`](../../scripts/launch.sh)\n'
                                '说明 <!-- [旧](gone.md) --> [有效](../../scripts/launch.sh)\n'
                                '`<!--` [断链](gone.md) <!-- [旧](old.md)\n'
                                '`backend/gone.py` --> [断链](after.md)\n'
                                '`./scripts/missing.sh` `../guide.md` `./missing.py`\n'
                                '[`./scripts/launch.sh`](../../scripts/broken.sh)\n'
                            )})['documentation']
        self.assertEqual([(r['line'], r['target']) for r in report['errors']], [
            (4, 'docs/development/gone.md'), (5, 'docs/development/after.md'),
            (6, 'scripts/missing.sh'), (6, 'docs/development/missing.py'), (7, 'scripts/broken.sh')])

    def test_rename_preserves_prior_missing_paths_and_self_links(self):
        name = 'docs/a.md'
        moved = 'docs/b.md'
        self.base = self.commit({name: '# 标题\n[旧](missing.md)\n[自](#标题)\n[原缺](#旧)\n'})
        self.git('mv', name, moved)
        report = self.plan({})
        self.assertEqual(report['changes'][0]['status'], 'R100')
        self.assertFalse(report['documentation']['errors'])
        body = (self.root / moved).read_text().replace('# 标题', '# 新名')
        changed = self.plan({moved: body + '[新增](broken.md)\n'})['documentation']
        self.assertEqual([(r['line'], r['reason']) for r in changed['errors']],
                         [(3, 'missing-anchor'), (5, 'missing-path')])

    def test_required_direct_entry_is_checked_on_actual_candidate(self):
        path = 'AGENTS.md'
        link = f'[正文]({docs.ARCHITECTURE})'
        self.base = self.commit({path: '# 开发\n' + link})
        for replacement in ['无链接', '[误指](docs/guide.md)', f'`{docs.ARCHITECTURE}`',
                            '<!-- ' + link + ' -->', '!' + link, '\\' + link,
                            f'[旧标签]: {docs.ARCHITECTURE}', f'![图片][指南]\n[指南]: {docs.ARCHITECTURE}']:
            report = self.plan({path: replacement})['documentation']
            issue, = report['errors']
            self.assertEqual((issue['reason'], issue['target'], issue['line'], issue['version']),
                             ('missing-entry', docs.ARCHITECTURE, 2, 'base'))
        reference = f'[架构][指南]\n[指南]: {docs.ARCHITECTURE}\n'
        self.assertFalse(self.plan({path: reference})['documentation']['errors'])
        equivalent = '[不同文案](./docs/../' + docs.ARCHITECTURE + ')'
        self.assertFalse(self.plan({path: equivalent})['documentation']['errors'])
        self.git('rm', path)
        lost = self.plan({})['documentation']
        self.assertTrue(any(r['document'] == path and r['reason'] == 'missing-entry' for r in lost['errors']))
        self.git('rm', docs.ARCHITECTURE)
        report = self.plan({path: link})['documentation']
        self.assertTrue(any(r['target'] == docs.ARCHITECTURE for r in report['errors']))

    def test_only_rendered_targets_and_used_definitions_count(self):
        report = self.plan({'docs/help.md': (
            '![图片](gone.png)\n'
            '\\[纯文本](example.md) `[示例](sample.md)`\n'
            '[引用][指南]\n[指南]: missing.md\n')})['documentation']
        self.assertEqual([(i['line'], i['target']) for i in report['errors']],
                         [(1, 'docs/gone.png'), (4, 'docs/missing.md')])

    def test_promoting_history_to_current_body_or_index_rechecks_only_new_scope(self):
        link = '[待查](missing-issue.md)'
        marker = '<!-- docs:history -->'
        topic = 'docs/document/mixed.md'
        self.base = self.commit({self.guide: f'# 当前 用法\n{marker}\n{link}',
                                 topic: f'{link}\n{marker}\n[历史](other.md)'})
        index = (self.root / docs.INDEX).read_text()
        untouched = self.plan({docs.INDEX: index + '无关说明\n',
                               self.guide: f'# 当前 用法\n{marker}\n记录\n{link}'})
        self.assertFalse(untouched['documentation']['errors'])
        promoted = self.plan({self.guide: f'# 当前 用法\n{link}\n{marker}\n',
                              docs.INDEX: '[入口](document/mixed.md)\n' + index})
        errors = promoted['documentation']['errors']
        self.assertEqual([(r['document'], r['line'], r['target']) for r in errors],
                         [(topic, 1, 'docs/document/missing-issue.md'),
                          (self.guide, 2, 'docs/missing-issue.md')])

    def test_move_out_of_archive_checks_existing_broken_reference(self):
        path = 'docs/document/past.md'
        body = '# 旧专题\n' + '可追溯的设计历史。\n' * 6
        self.base = self.commit({path: body + '[原记录](../missing.md)'})
        self.git('mv', path, 'docs/live.md')
        # Same normalized target, different role. Keep enough unchanged text for Git to detect the move.
        report = self.plan({'docs/live.md': body + '[原记录](missing.md)'})
        self.assertTrue(report['changes'][0]['status'].startswith('R'))
        issue, = report['documentation']['errors']
        self.assertEqual((issue['document'], issue['target']), ('docs/live.md', 'docs/missing.md'))

    def test_archive_navigation_still_needs_a_destination(self):
        self.base = self.commit({docs.INDEX: '<!-- docs:history -->\n[历史](guide.md)\n'})
        self.git('rm', self.guide)
        issue, = self.plan({})['documentation']['errors']
        self.assertEqual((issue['document'], issue['target']), (docs.INDEX, self.guide))

    def test_main_guide_added_after_task_diverged_maps_final_source(self):
        self.git('checkout', '-qb', 'task')
        task = self.commit({self.code: 'def call(): return 2\n'})
        earlier = impact.analyze(self.base, task, self.root)['documentation']
        self.assertNotIn(docs.COLLABORATION, {r['document'] for r in earlier['review']})
        self.git('checkout', '-q', 'main')
        main = self.commit({docs.COLLABORATION: f'[处理器](../../{self.code})'})
        self.git('checkout', '-q', 'task')
        self.git('merge', '--no-edit', 'main')
        result = impact.analyze(main, self.git('rev-parse', 'HEAD'), self.root)['documentation']
        item, = (r for r in result['review'] if r['document'] == docs.COLLABORATION)
        self.assertEqual((item['source'], item['updated'], item['line']), (self.code, False, 1))

    def test_new_main_referrer_seen_only_after_sync(self):
        self.git('checkout', '-qb', 'task')
        self.git('rm', self.code)
        task = self.commit({docs.ARCHITECTURE: '# 边界'})
        self.assertFalse(impact.analyze(self.base, task, self.root)['documentation']['errors'])
        self.git('checkout', '-q', 'main')
        main = self.commit({'docs/from-main.md': '[说明](../backend/services/tools/dispatch.py)'})
        self.git('checkout', '-q', 'task')
        self.git('merge', '--no-edit', 'main')
        final = self.git('rev-parse', 'HEAD')
        item, = impact.analyze(main, final, self.root)['documentation']['errors']
        self.assertEqual((item['document'], item['target']), ('docs/from-main.md', self.code))
        with self.assertRaises(subprocess.CalledProcessError):
            impact.analyze(main, task, self.root)


if __name__ == '__main__':
    unittest.main()
