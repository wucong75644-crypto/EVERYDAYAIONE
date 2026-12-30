"""Exercise the lock adapter against temporary storage and actual scoped database roles."""
from hashlib import sha256
from pathlib import Path
import runpy
from shutil import copyfile

import pytest
from services.skills.authoring_contracts import CreateSkill, TransitionDraft
from services.skills.catalog import SkillCatalog
from tests.test_inline_planning_publication import content, PACKAGE, CATALOG
from tests.test_skill_personal_postgres import environment, postgres_socket, MIGRATIONS  # noqa: F401
from tests.test_skill_platform_assignments import reader, resolve, global_skill  # noqa: F401

ROOT = CATALOG.parents[2]
adapter = runpy.run_path(str(ROOT / 'deploy/publish-platform-skill.py'))
SOURCE = CATALOG / 'platform' / PACKAGE.skill_key / 'v4'
HASH = sha256((SOURCE / 'SKILL.md').read_bytes()).hexdigest()


@pytest.mark.parametrize('global_grant', [False, True, 'inherit', 'source-exception', 'target-disabled'])
def test_scoped_review_apply_and_restore(global_skill, tmp_path, global_grant):
    env = global_skill
    with env.pool.connection(privileged=True) as conn:
        sql = (MIGRATIONS / '264_scheduled_skill_snapshots.sql').read_text()
        conn.execute('ALTER TABLE skill_revisions ADD COLUMN reviewed BOOLEAN NOT NULL DEFAULT FALSE')
        conn.execute(sql[sql.index('CREATE FUNCTION public.attest_skill_revision_review()'):
                         sql.index('ALTER TABLE public.scheduled_tasks\n')])
    author = env.author
    prior = content(author, 'v3')
    pid = author.create(CreateSkill(skill_key=PACKAGE.skill_key, content=prior))['package_id']
    detail = author.detail(pid)
    for action in ('submit', 'approve', 'publish'):
        detail = author.transition(pid, TransitionDraft(expected_version=detail['draft']['version'], action=action))
    with env.pool.connection(privileged=True) as conn:
        rid = conn.execute('SELECT id FROM skill_revisions WHERE package_id=%s', (pid,)).fetchone()[0]
    app = tmp_path/'app'
    (app/'deploy').mkdir(parents=True)
    copyfile(ROOT/'deploy/publish-reference-prompts-skill.py', app/'deploy/publish-reference-prompts-skill.py')
    lock = tmp_path/'app.release-lock'
    lock.mkdir()
    (lock/'owner').write_text('local-test')
    cfg = env.config.model_copy(update={'skill_runtime_enabled': True})
    data = adapter['pack'](SOURCE, HASH)
    def run(mode, token='local-test', inherit=None):
        with env.pool.connection() as conn, conn.transaction():
            return adapter['release'](conn, cfg, data, HASH, token, mode, app=app, backups=tmp_path,
                                      alias=Path(cfg.skill_storage_root), inherit_from=inherit)
    with pytest.raises(ValueError, match='LOCK_REQUIRED'):
        run('preflight', 'other')
    with pytest.raises(ValueError, match='EXISTING_ASSIGNMENT_REQUIRED'):
        run('preflight')
    org = SkillCatalog(reader(env, org=env.org, actor=env.other, admin=True), env.config)
    if isinstance(global_grant, str):
        source = 'old-method'
        sid = author.create(CreateSkill(skill_key=source, content=prior))['package_id']
        entry = author.detail(sid)
        for action in ('submit', 'approve', 'publish'):
            entry = author.transition(sid, TransitionDraft(expected_version=entry['draft']['version'], action=action))
        with env.pool.connection(privileged=True) as conn:
            srid = conn.execute('SELECT id FROM skill_revisions WHERE package_id=%s', (sid,)).fetchone()[0]
        author.repository.set_platform_assignment(sid, srid, enabled=True, priority=31)
        if global_grant != 'inherit':
            if global_grant == 'source-exception':
                org.set_assignment(sid, srid, enabled=False)
            else:
                author.repository.set_platform_assignment(pid, rid, enabled=False)
            with pytest.raises(ValueError, match='SCOPE_EXCEPTION'):
                run('preflight', inherit=source)
            return
        run('preflight', inherit=source)
        result = run('apply', inherit=source)
        assert run('verify', inherit=source)['revision'] == result['revision']
        with env.pool.connection(privileged=True) as conn:
            assert conn.execute('SELECT priority,enabled FROM skill_assignments WHERE package_id=%s',
                                (pid,)).fetchall() == [(31, True)]
        assert any(c.revision == result['revision'] for c in resolve(env, reader(env)))
        assert run('restore', inherit=source)['revoked']
        assert [c.package_id for c in resolve(env, reader(env))] == [sid]
        return
    org.set_assignment(pid, rid, enabled=not global_grant, priority=7)
    if global_grant:
        author.repository.set_platform_assignment(pid, rid, enabled=True, priority=11)
    assert run('preflight')['assignments'] == 1
    if not global_grant:
        org.set_assignment(pid, rid, enabled=True, priority=8)
        with pytest.raises(ValueError, match='SCOPE_CHANGED'):
            run('apply')
        org.set_assignment(pid, rid, enabled=True, priority=7)
    (app/'.release-provenance').touch()
    with pytest.raises(ValueError, match='PROVENANCE_PRESENT'):
        run('apply')
    (app/'.release-provenance').unlink()
    result = run('apply')
    assert result == run('apply')
    audience = reader(env, org=None if global_grant else env.org)
    candidate, = resolve(env, audience)
    assert candidate.revision == result['revision']
    assert candidate.catalog_metadata == content(author, 'v4').catalog_metadata
    assert not resolve(env, reader(env, org=env.org if global_grant else None))
    assert run('restore')['revision'] == detail['draft']['revision']
    assert resolve(env, audience)[0].revision == detail['draft']['revision']


def test_reject_unverified_text_asset_and_foreign_identity():
    data = adapter['pack'](SOURCE, HASH)
    with pytest.raises(ValueError, match='SOURCE_HASH_MISMATCH'):
        adapter['unpack'](data, '0' * 64)
    from services.skills.contracts import SkillError
    with pytest.raises(SkillError, match='IDENTITY_MISMATCH'):
        adapter['unpack'](dict(data, key='another-method'), HASH)
    name, = data['assets']
    data['assets'][name] += ' '
    with pytest.raises(SkillError, match='ASSET_HASH_MISMATCH'):
        adapter['unpack'](data, HASH)


def test_batch_rollback_on_late_change_and_final_discovery(global_skill, tmp_path, monkeypatch):
    env = global_skill
    cfg = env.config.model_copy(update={'skill_runtime_enabled': True})
    with env.pool.connection(privileged=True) as conn:
        sql = (MIGRATIONS / '264_scheduled_skill_snapshots.sql').read_text()
        conn.execute('ALTER TABLE skill_revisions ADD COLUMN reviewed BOOLEAN NOT NULL DEFAULT FALSE')
        conn.execute(sql[sql.index('CREATE FUNCTION public.attest_skill_revision_review()'):
                         sql.index('ALTER TABLE public.scheduled_tasks\n')])
    app = tmp_path / 'app'
    (app / 'deploy').mkdir(parents=True)
    copyfile(ROOT / 'deploy/publish-reference-prompts-skill.py', app / 'deploy/publish-reference-prompts-skill.py')
    lock = tmp_path / 'app.release-lock'
    lock.mkdir()
    (lock / 'owner').write_text('batch-test')
    org = SkillCatalog(reader(env, org=env.org, actor=env.other, admin=True), env.config)
    packages, digests, original = [], [], {}
    for key, version in [('ecommerce-image-prompts', 'v5'), ('reference-image-prompts', 'v8')]:
        source = CATALOG / 'platform' / key / version
        digest = sha256((source / 'SKILL.md').read_bytes()).hexdigest()
        packages.append(adapter['pack'](source, digest))
        digests.append(digest)
        detail = env.author.create(CreateSkill(skill_key=key, content=content(env.author, 'v3')))
        pid = detail['package_id']
        detail = env.author.detail(pid)
        for action in ('submit', 'approve', 'publish'):
            detail = env.author.transition(pid, TransitionDraft(expected_version=detail['draft']['version'], action=action))
        with env.pool.connection(privileged=True) as conn:
            rid = conn.execute('SELECT id FROM skill_revisions WHERE package_id=%s', (pid,)).fetchone()[0]
        org.set_assignment(pid, rid, enabled=True, priority=7)
        original[key] = detail['draft']['revision']

    def run(mode, inputs=packages, hashes=digests, inherit=None):
        with env.pool.connection() as conn, conn.transaction():
            return adapter['release_packages'](conn, cfg, inputs, hashes, 'batch-test', mode,
                app=app, backups=tmp_path, alias=Path(cfg.skill_storage_root), inherit_from=inherit)

    def visible():
        return {c.skill_key: c.revision for c in resolve(env, reader(env, org=env.org))}

    with pytest.raises(ValueError, match='DUPLICATE_KEY'):
        run('preflight', packages[:1] * 2)
    with pytest.raises(ValueError, match='INVALID_BATCH'):
        run('preflight', inherit='other-method')
    with pytest.raises(ValueError, match='DIGEST_COUNT'):
        run('preflight', packages[0])
    assert len(run('preflight')['packages']) == 2
    with pytest.raises(ValueError, match='BATCH_CHANGED'):
        run('apply', hashes=[digests[0], '0' * 64])
    org.set_assignment(pid, rid, enabled=True, priority=11)
    with pytest.raises(ValueError, match='SCOPE_CHANGED'):
        run('apply')
    assert visible() == original
    org.set_assignment(pid, rid, enabled=True, priority=7)
    real_release = adapter['release']
    seen = []

    def block_last(conn, settings, data, digest, token, mode, **kwargs):
        seen.append((mode, data['key']))
        result = real_release(conn, settings, data, digest, token, mode, **kwargs)
        if seen[-1] == ('verify', 'reference-image-prompts'):
            raise ValueError('TEST_LATE_FAILURE')
        return result

    with monkeypatch.context() as patch:
        patch.setitem(adapter['release_packages'].__globals__, 'release', block_last)
        with pytest.raises(ValueError, match='TEST_LATE_FAILURE'):
            run('apply')
    assert [mode for mode, key in seen] == ['apply', 'apply', 'verify', 'verify']
    assert visible() == original
    applied = run('apply')['packages']
    assert visible() == {key: item['revision'] for key, item in applied.items()}
    assert all(applied[key]['revision'] != revision for key, revision in original.items())
    assert not resolve(env, reader(env))
    run('restore')
    assert visible() == original
