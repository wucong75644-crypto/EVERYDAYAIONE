"""The explicitly approved Skill release preserves scope, history and lock ownership."""
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
from uuid import uuid4

import pytest
from core.db_scope import DatabaseAccessKind, DatabaseScope, SET_DATABASE_SCOPE_SQL
from services.skills.contracts import PackageCreate, PublishRevision
from services.skills.repository import SkillRepository
from services.skills.storage import SkillStorage
from tests.test_skill_personal_postgres import environment, postgres_socket  # noqa: F401

ROOT = Path(__file__).parents[2]
spec = importlib.util.spec_from_file_location('reference_prompt_release', ROOT/'deploy/publish-reference-prompts-skill.py')
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)
RAW = (ROOT/'examples/skills/catalog/platform/reference-image-prompts/v5/SKILL.md').read_bytes()


@pytest.fixture
def target(environment, tmp_path, monkeypatch):
    env = environment
    monkeypatch.setattr(release, 'ORG_ID', env.org)
    old = (ROOT/'examples/skills/catalog/platform/reference-image-prompts/v4/SKILL.md').read_bytes().replace(
        b'revision: v4\n', ('revision: '+release.BASE_REVISION+'\n').encode(), 1)
    body = old.split(b'---\n', 2)[2]
    publication = PublishRevision(revision=release.BASE_REVISION, content_sha256=hashlib.sha256(old).hexdigest(),
        body_sha256=hashlib.sha256(body).hexdigest())
    assert publication.body_sha256 == release.BASE_BODY_HASH
    package = PackageCreate(skill_key=release.KEY, source='platform', scope_kind='platform')
    config = env.config.model_copy(update={'skill_runtime_enabled': True, 'chat_image_async_enabled': True})
    validated = SkillStorage(config.skill_storage_root, workspace_root=config.file_workspace_root).publish(package, publication, old)
    other_org = uuid4()
    with env.pool.connection(privileged=True) as c:
        review_migration=(ROOT/'backend/migrations/264_scheduled_skill_snapshots.sql').read_text()
        c.execute('ALTER TABLE skill_revisions ADD COLUMN reviewed BOOLEAN NOT NULL DEFAULT FALSE')
        c.execute(review_migration[review_migration.index('CREATE FUNCTION public.attest_skill_revision_review()'):review_migration.index('ALTER TABLE public.scheduled_tasks\n')])
        c.execute('INSERT INTO organizations(id) VALUES (%s)', (other_org,))
        c.execute('INSERT INTO skill_packages(id,skill_key,source,scope_kind) VALUES (%s,%s,%s,%s)',
                  (release.PACKAGE_ID, release.KEY, 'platform', 'platform'))
        old_id = c.execute('''INSERT INTO skill_revisions(package_id,revision,nas_path,content_sha256,body_sha256,summary,catalog_metadata)
            VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb) RETURNING id''', (release.PACKAGE_ID, release.BASE_REVISION,
            validated.nas_path, publication.content_sha256, publication.body_sha256, validated.summary,
            json.dumps(validated.catalog_metadata.model_dump(mode='json')))).fetchone()[0]
        c.execute('''INSERT INTO skill_assignments(org_id,package_id,revision_id,enabled,priority)
            VALUES (%s,%s,%s,true,9),(%s,%s,%s,false,2)''',
            (env.org, release.PACKAGE_ID, old_id, other_org, release.PACKAGE_ID, old_id))
    from services.skills.authoring_contracts import TransitionDraft
    admin = env.service(user=env.super_admin, owner_scope='platform')
    admin.transition(release.PACKAGE_ID, TransitionDraft(action='start_draft', expected_version=0))
    app = tmp_path/'app';app.mkdir()
    lock = Path(str(app)+'.release-lock');lock.mkdir();(lock/'owner').write_text('local-test')
    backup = tmp_path/'backup';backup.mkdir()
    def apply():
        with env.pool.connection() as c, c.transaction():
            return release.publish(c, config, RAW, 'local-test', app=app, backup_root=backup,
                                   alias=Path(config.skill_storage_root))
    def facts():
        with env.pool.connection(privileged=True) as c:
            versions=c.execute('SELECT revision,status FROM skill_revisions WHERE package_id=%s ORDER BY revision',
                               (release.PACKAGE_ID,)).fetchall()
            grants=c.execute('''SELECT a.org_id,r.revision,a.enabled,a.priority FROM skill_assignments a
                JOIN skill_revisions r ON r.id=a.revision_id WHERE a.package_id=%s ORDER BY a.org_id''',
                (release.PACKAGE_ID,)).fetchall()
            return versions,grants
    return env,config,app,backup,other_org,apply,facts


def test_publish_readback_idempotency_and_old_version_restore_keep_existing_scope(target):
    env,config,app,backup,other_org,apply,facts=target
    first=apply()
    assert first['enabled'] is True and first['source_revision']=='v5'
    actual=first['revision']
    assert actual != 'v5' and apply()['revision']==actual
    with env.pool.connection(privileged=True) as c:
        assert c.execute('SELECT reviewed FROM skill_revisions WHERE package_id=%s AND revision=%s',
            (release.PACKAGE_ID,actual)).fetchone()[0] is True
    detail=env.service(user=env.super_admin, owner_scope='platform').detail(release.PACKAGE_ID)
    assert detail['draft']['status']=='published' and detail['draft']['approved_by']==env.super_admin
    assert detail['draft']['content']['body']==RAW.split(b'---\n',2)[2].decode()
    versions,grants=facts()
    assert set(versions)=={(actual,'published'),(release.BASE_REVISION,'published')}
    assert set(grants)=={(env.org,actual,True,9),(other_org,release.BASE_REVISION,False,2)}
    before=json.loads((backup/'everydayai-reference-prompts-local-test/before.json').read_text())
    assert before['revision']==release.BASE_REVISION
    scope=DatabaseScope(str(env.actor),str(env.org),DatabaseAccessKind.PROJECTION)
    reader=SkillRepository(env.pool,scope)
    assert reader.assigned_revision(release.PACKAGE_ID, release.BASE_REVISION,restoring=True).body_sha256==release.BASE_BODY_HASH
    candidate=next(c for c in reader.catalog_candidates() if c.skill_key==release.KEY)
    from services.skills.workflow_contracts import contract_for
    assert candidate.catalog_metadata.task_stage.restriction_scope=='phase'
    assert contract_for(candidate,first['body_sha256']).claims[0].method=='image.prompt'


    with env.pool.connection(privileged=True) as c:
        c.execute('UPDATE skill_assignments SET priority=0 WHERE org_id=%s AND package_id=%s',
                  (env.org,release.PACKAGE_ID))
    v7=(ROOT/'examples/skills/catalog/platform/reference-image-prompts/v7/SKILL.md').read_bytes()
    def change(direction, expected, raw, guard=lambda: None):
        with env.pool.connection() as c, c.transaction():
            return release.switch(c,config,direction,expected,raw,guard,alias=Path(config.skill_storage_root))
    with env.pool.connection() as c, c.transaction():
        original=release.describe_switch(c,config,'v7')
    assert original['revision']==actual
    with pytest.raises(ValueError,match='SKILL_SOURCE_HASH_MISMATCH'):
        change('v7',original,v7+b' ')
    live=change('v7',original,v7)
    assert live['source_revision']=='v7' and live['v5_revision_id']==original['revision_id']
    assert next(c for c in reader.catalog_candidates() if c.skill_key==release.KEY).catalog_metadata.model_selectable
    with env.pool.connection() as c, c.transaction():
        assert release.describe_switch(c,config,'v5')==live
    with pytest.raises(ValueError,match='SKILL_RELEASE_BASE_CHANGED'):
        change('v5',dict(live, updated_at=original['updated_at']),RAW)
    def expire():
        expire.calls+=1
        if expire.calls==3:
            raise ValueError('expired')
    expire.calls=0
    current=facts()
    with pytest.raises(ValueError,match='expired'):
        change('v5',live,RAW,expire)
    assert facts()==current
    restored=change('v5',live,RAW)
    assert restored['revision_id']==original['revision_id']
    assert facts()[0]==current[0] and len(current[0])==3
    assert set(facts()[1])=={(env.org,actual,True,0),(other_org,release.BASE_REVISION,False,2)}
    current_live=change('v7',restored,v7)
    assert current_live['revision_id']==live['revision_id']
    from services.skills.authoring_contracts import TransitionDraft
    admin=env.service(user=env.super_admin,owner_scope='platform')
    draft=admin.detail(release.PACKAGE_ID)['draft']
    admin.transition(release.PACKAGE_ID,TransitionDraft(action='start_draft',expected_version=draft['version']))
    before=facts()
    with pytest.raises(ValueError,match='SKILL_RELEASE_DRAFT_CHANGED'):
        change('v5',current_live,RAW)
    assert facts()==before
    with env.pool.connection(privileged=True) as c:
        c.execute('UPDATE skill_assignments SET revision_id=%s WHERE org_id=%s AND package_id=%s',
                  (original['revision_id'],env.org,release.PACKAGE_ID))
    with env.pool.connection() as c, c.transaction():
        with pytest.raises(ValueError,match='SKILL_RELEASE_DRAFT_CHANGED'):
            release.describe_switch(c,config,'v7')


def test_unrelated_draft_is_not_overwritten(target):
    env,config,app,backup,other_org,apply,facts=target
    from services.skills.authoring_contracts import DraftContent,SaveDraft
    admin=env.service(user=env.super_admin,owner_scope='platform')
    draft=admin.detail(release.PACKAGE_ID)['draft']
    changed=DraftContent.model_validate(draft['content']).model_copy(update={'body':'Unrelated editing work.'})
    admin.save(release.PACKAGE_ID,SaveDraft(expected_version=draft['version'],content=changed))
    before=facts()
    with pytest.raises(ValueError,match='SKILL_RELEASE_DRAFT_CHANGED'):apply()
    assert facts()==before
    assert admin.detail(release.PACKAGE_ID)['draft']['content']['body']==changed.body


def test_install_never_overwrites_existing_bytes(tmp_path):
    relative='platform/reference-image-prompts/v5/SKILL.md'
    release.install(RAW,tmp_path,tmp_path,relative)
    release.install(RAW,tmp_path,tmp_path,relative)
    with pytest.raises(ValueError,match='SKILL_IMMUTABLE_REVISION_CONFLICT'):
        release.install(b'changed',tmp_path,tmp_path,relative)


def test_changed_base_stops_without_publishing_or_switching(target):
    env,config,app,backup,other_org,apply,facts=target
    from services.skills.authoring_contracts import DraftContent,SaveDraft
    from tests.test_skill_authoring_postgres import publish
    admin=env.service(user=env.super_admin,owner_scope='platform')
    draft=admin.detail(release.PACKAGE_ID)['draft']
    admin.save(release.PACKAGE_ID,SaveDraft(expected_version=draft['version'],
        content=DraftContent.model_validate(draft['content']).model_copy(update={'body':'Another released body.'})))
    detail=publish(admin,release.PACKAGE_ID)
    with env.pool.connection(privileged=True) as c:
        changed=c.execute('SELECT id FROM skill_revisions WHERE package_id=%s AND revision=%s',
            (release.PACKAGE_ID,detail['draft']['revision'])).fetchone()[0]
        c.execute('UPDATE skill_assignments SET revision_id=%s WHERE package_id=%s AND org_id=%s',
                  (changed,release.PACKAGE_ID,env.org))
    before=facts()
    with pytest.raises(ValueError,match='SKILL_RELEASE_BASE_CHANGED'):apply()
    assert facts()==before
    assert not (Path(config.skill_storage_root)/'platform/reference-image-prompts/v5').exists()


def test_discovery_failure_rolls_back_database_and_keeps_immutable_bytes(target,monkeypatch):
    env,config,app,backup,other_org,apply,facts=target
    from services.skills.resolver import SkillResolver
    before=facts()
    monkeypatch.setattr(SkillResolver,'select',lambda *a,**kw:[])
    with pytest.raises(ValueError,match='SKILL_PRODUCTION_DISCOVERY_FAILED'):apply()
    assert facts()==before
    files=list((Path(config.skill_storage_root)/'platform/reference-image-prompts').glob('*/SKILL.md'))
    assert any(p.read_bytes().split(b'---\n',2)[2]==RAW.split(b'---\n',2)[2] for p in files)


@pytest.mark.parametrize('failure',['wrong-owner','candidate-present','source-changed'])
def test_rejects_unowned_release_or_changed_source_without_switching(target,failure):
    env,config,app,backup,other_org,apply,facts=target
    before=facts()
    if failure=='wrong-owner':Path(str(app)+'.release-lock/owner').write_text('another-task')
    elif failure=='candidate-present':(app/'.release-provenance').write_text('existing candidate')
    if failure=='source-changed':
        with env.pool.connection() as c,c.transaction():
            with pytest.raises(ValueError,match='SKILL_SOURCE_HASH_MISMATCH'):
                release.publish(c,config,RAW+b'changed','local-test',app=app,backup_root=backup)
    else:
        with pytest.raises(ValueError,match='SKILL_RELEASE_LOCK_REQUIRED|SKILL_IMMUTABLE_REVISION_CONFLICT'):apply()
    assert facts()==before


@pytest.mark.parametrize('mode',[['--frontend-only'],['--accept-and-close'],['--rollback','0'*40],
    ['--recover-lock','not-owner','--failed-commit','0'*40],['--deploy-main','0'*40]])
def test_activation_requires_a_normal_backend_task_release(mode):
    result=subprocess.run(['bash',str(ROOT/'deploy/release.sh'),'--publish-reference-prompts-skill',*mode],
        cwd=ROOT,capture_output=True,text=True,timeout=10)
    assert result.returncode!=0 and '只用于包含后端的正常任务发布' in result.stdout+result.stderr


async def test_released_v5_uses_real_body_and_hands_saved_items_to_existing_image_compiler():
    from dataclasses import replace
    from schemas.message import TextPart
    from services.skills.selection import SkillSelection
    from services.task_execution import content_objects as co
    from tests.test_skill_runtime import Source, item, state, activate
    from tests.test_content_objects import case,ref,run_content_loop
    from tests.content_execution_fixtures import compile_all_saved_blocks
    from services.adapters.types import StreamChunk
    from tests.test_structured_skill_reply import block
    from tests.semantic_fixtures import semantic_request
    r,p,h,q=case()
    p.adapter.provider = "dashscope"
    p.adapter.model_id = "qwen3.8-flash"
    publication=PublishRevision(revision=release.REVISION,content_sha256=release.CONTENT_HASH,
        body_sha256=hashlib.sha256(RAW.split(b'---\n',2)[2]).hexdigest())
    validated=SkillStorage.validate_bytes(PackageCreate(skill_key=release.KEY,source='platform',scope_kind='platform'),publication,RAW)
    from services.skills.contracts import TaskStageContract
    # The release publisher attaches phase metadata; new revisions must not
    # depend on historical, hash-specific compatibility entries in methods.py.
    metadata=validated.catalog_metadata.model_copy(update={'task_stage':TaskStageContract(
        version=1,output_profile='reference-prompts-v1',restriction_scope='phase')})
    candidate=item(release.KEY,revision=release.REVISION).model_copy(update={
        'package_id':release.PACKAGE_ID,'catalog_metadata':metadata})
    skills=state(Source([candidate],body=validated.body),turn_id=r.turn_id,
        platform_tool_names={'generate_image'},authorized_tool_names={'generate_image'})
    await skills.initialize(selection=SkillSelection(skill_id=release.KEY,revision=release.REVISION))
    assert (await skills.activate_manual(SkillSelection(skill_id=release.KEY,revision=release.REVISION)))['ok']
    r.skill_runtime=skills
    q=semantic_request(replace(q,content=[TextPart(text='写两个方案，不生图')]),'write')
    texts=['晨林小鹿，保留产品结构，禁止水印。','海岸灯塔，保留扣带与文字，禁止变形。']
    samples=[]
    async def model(**kwargs):
        samples.append(kwargs)
        assert not kwargs['tools']
        assert kwargs['response_format']['json_schema']['strict'] is True
        wire = {'shared_blocks': [], 'items': [{'blocks': [block(text)]} for text in texts]}
        yield StreamChunk(content=json.dumps(wire, ensure_ascii=False))
        yield StreamChunk(finish_reason='stop')
    await run_content_loop(r,p,h,q,model)
    row,=co.catalog(r.task_execution_state)
    artifact,_,_=co.load(r.task_execution_state,ref(row))
    assert len(samples)==1 and artifact.image_method.body_sha256==publication.body_sha256
    assert release.KEY in r.skill_runtime.resident
    for index,text in enumerate(texts,1):
        assert compile_all_saved_blocks(r.task_execution_state,'generate_image',{},ref(row,index))[0]['prompt']==text
    h._execute_tool_calls.assert_not_awaited()
