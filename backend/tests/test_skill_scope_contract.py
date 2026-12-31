"""Reviewed Skill scopes are explicit ceilings, never grants."""
from datetime import datetime, timezone
import hashlib
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from services.skills.authoring_contracts import CreateSkill, SaveDraft, DraftContent, RevisionContent, new_draft_content, reviewed_document
from services.skills.chat_creation import read_personal_skill_for_edit
from services.skills.contracts import SkillCatalogMetadata, SkillError, SkillPackage
from services.skills.repository import SkillRepository
from services.skills.resolver import skill_tool_ceiling
from tests.test_skill_storage import PACKAGE, DOCUMENT, publication, storage

TOOLS = {'file_search', 'file_delete', 'web_search'}
REQUIRED = ('workspace.file.search',)


@pytest.mark.parametrize('legacy, compact, expected', [
    ({}, '{}', '14a14b07c2b667b6ab8ddf558f2c4da112280ae81efa344214dc74adeb340f67'),
    ({'allowed_tool_names': []}, '{"allowed_tool_names":[]}', '14a14b07c2b667b6ab8ddf558f2c4da112280ae81efa344214dc74adeb340f67'),
    ({'tool_policy': 'platform'}, '{"tool_policy":"platform"}', '69d93fe60790891c96f3f355b98a81a4fdbf2fe806a0f3e41b14677110e2d36e'),
])
def test_pre_scope_revision(legacy, compact, expected):
    metadata = SkillCatalogMetadata(**legacy)
    assert metadata.model_dump_json(exclude_unset=True) == compact
    assert hashlib.sha256(metadata.model_dump_json().encode()).hexdigest() == expected
    assert skill_tool_ceiling(metadata, TOOLS, TOOLS) == (TOOLS if 'tool_policy' in legacy else set())


@pytest.mark.parametrize('scope, ceiling', [
    ({'mode': 'inherit'}, {'file_search', 'web_search'}),
    ({'mode': 'subset', 'names': ['file_search', 'file_delete']}, {'file_search'}),
    ({'mode': 'none'}, set()),
])
def test_reviewed_scope_round_trip(scope, ceiling):
    metadata = SkillCatalogMetadata(tool_scope=scope)
    assert metadata.model_dump(mode='json', exclude_unset=True) == {'tool_scope': scope}
    assert SkillCatalogMetadata.model_validate_json(metadata.model_dump_json()) == metadata
    assert skill_tool_ceiling(metadata, TOOLS, {'file_search', 'web_search', 'foreign'}) == ceiling
    assert not skill_tool_ceiling(metadata, TOOLS, TOOLS, available_tool_names=())
    assert not skill_tool_ceiling(metadata, TOOLS, None)


def test_requirement_is_independent_of_ceiling():
    legacy = SkillCatalogMetadata(required_capabilities=REQUIRED)
    assert skill_tool_ceiling(legacy, TOOLS, TOOLS) == {'file_search'}
    metadata = SkillCatalogMetadata(required_capabilities=REQUIRED, tool_scope={'mode':'inherit'})
    assert skill_tool_ceiling(metadata, iter(TOOLS), TOOLS, available_tool_names=TOOLS) == TOOLS
    with pytest.raises(SkillError, match='REQUIRED_CAPABILITY_UNAVAILABLE'):
        skill_tool_ceiling(metadata, TOOLS, TOOLS, available_tool_names={'web_search'})
    restricted = SkillCatalogMetadata(required_capabilities=REQUIRED, tool_scope={'mode':'subset', 'names':['web_search']})
    with pytest.raises(SkillError, match='REQUIRED_CAPABILITY_UNAVAILABLE'):
        skill_tool_ceiling(restricted, TOOLS, TOOLS)
    unknown = SkillCatalogMetadata(required_capabilities=['unknown.tool'], tool_scope={'mode':'inherit'})
    with pytest.raises(SkillError, match='UNKNOWN_CAPABILITY'):
        skill_tool_ceiling(unknown, TOOLS, TOOLS)


@pytest.mark.parametrize('scope', [
    None, {}, 'inherit', {'mode': 'all'}, {'mode': 'inherit', 'names': []},
    {'mode':'none', 'names':['file_search']}, {'mode':'none', 'unknown':1},
    {'mode':'subset'}, *[{'mode':'subset', 'names':value} for value in (
        [], 'file_search', ['*'], [''], [' x'], ['a','a'], [True], [b'a'], {'a':1}, {'a'})],
])
def test_invalid_scope_has_no_fallback(scope):
    with pytest.raises(ValidationError):
        SkillCatalogMetadata(tool_scope=scope)


@pytest.mark.parametrize('extra', [{'tool_policy':'restricted'}, {'tool_policy':'platform'},
                                    {'allowed_tool_names':[]}, {'allowed_capabilities':[]},
                                    {'required_capabilities':REQUIRED}])
def test_conflicting_declarations(extra):
    with pytest.raises(ValidationError):
        SkillCatalogMetadata(tool_scope={'mode':'none'}, **extra)


def test_details_read_but_unreviewed_publication_refuses_scope(storage, monkeypatch):
    document = DOCUMENT.replace('revision: v1', 'revision: v1\ncatalog:\n  tool_scope:\n    mode: none')
    raw = document.encode()
    validated = storage.validate_bytes(PACKAGE, publication(document), raw)
    draft = RevisionContent(description='用途', body='正文', catalog_metadata=validated.catalog_metadata)
    author = Mock()
    author.list.return_value = [dict(package_id=str(uuid4()), skill_key='report', scope_kind='personal', status='published', available_revision='v1')]
    author.detail.return_value = dict(scope_kind='personal', editable=True, available_revision='v1')
    author.read_revision_for_chat_edit.return_value = dict(revision='v1', content=draft)
    monkeypatch.setattr('services.skills.chat_creation._personal_skill_authoring', lambda *a, **kw: author)
    detail = read_personal_skill_for_edit(None, None, actor_id='usr', org_id=None, conversation_id='conv',
                                          arguments={'skill_key':'report'})
    assert '"tool_scope":{"mode":"none"}' in detail.summary
    repository = Mock()
    repository.get_owned_package.return_value = PACKAGE
    for write in (lambda: SkillRepository.publish_revision(repository, uuid4(), validated),
                  lambda: storage.publish(PACKAGE, publication(document), raw)):
        with pytest.raises(ValueError, match='SKILL_TOOL_SCOPE_READ_ONLY'):
            write()
    assert not list(storage.root.iterdir())


@pytest.mark.parametrize('via_chat', [False, True])
def test_legacy_payload_cannot_overwrite_locked_scope(via_chat):
    from contextlib import nullcontext
    from services.skills.authoring import SkillAuthoring
    from services.skills.chat_creation import content_digest

    author = SkillAuthoring(Mock(), None)
    cursor = Mock()
    author._transaction = Mock(return_value=nullcontext(cursor))
    author._package = Mock(return_value=Mock(skill_key='report'))
    draft = dict(version=1, status='draft', content={'catalog_metadata': {'tool_scope': {'mode': 'none'}}})
    cursor.fetchone.side_effect = ([True, None] if via_chat else []) + [draft]
    legacy = DraftContent(description='用途', body='旧端修改')
    with pytest.raises(SkillError, match='SKILL_TOOL_SCOPE_READ_ONLY'):
        if via_chat:
            author.commit_chat_draft(change_set_id=uuid4(), package_id=uuid4(), skill_key='report',
                                     content=legacy, operation='update', expected_version=1,
                                     content_sha256=content_digest(legacy))
        else:
            author.save(uuid4(), SaveDraft(expected_version=1, content=legacy))
    assert 'FOR UPDATE' in cursor.execute.call_args.args[0]
    assert not any(call.args[0].lstrip().startswith('UPDATE') for call in cursor.execute.call_args_list)


@pytest.mark.parametrize('scope, required', [
    ({'mode': 'none'}, ()),
    ({'mode': 'inherit'}, REQUIRED),
    ({'mode': 'subset', 'names': ['file_search']}, REQUIRED),
])
def test_editor_scope_save_and_approved_release(storage, scope, required):
    from contextlib import nullcontext
    from services.skills.authoring import SkillAuthoring

    request = CreateSkill(skill_key='report', content={
        'description': '用途', 'body': '正文',
        'catalog_metadata': {'tool_scope': scope, 'required_capabilities': required},
    })
    content = new_draft_content(request.content)
    assert content is request.content
    author = SkillAuthoring(Mock(), None)
    cursor = Mock()
    author._transaction = Mock(return_value=nullcontext(cursor))
    package = SkillPackage(**PACKAGE.model_dump(), id=uuid4(), created_at=datetime.now(timezone.utc))
    author._package = Mock(return_value=package)
    author.detail = Mock()
    author._storage = Mock(return_value=storage)
    cursor.fetchone.return_value = dict(version=1, status='draft',
        content={'catalog_metadata': {'tool_scope': {'mode': 'inherit'}}})
    author.save(package.id, SaveDraft(expected_version=1, content=content))
    saved = cursor.execute.call_args.args[1][0].obj
    assert DraftContent.model_validate(saved) == content
    assert not list(storage.root.iterdir())
    release, _ = reviewed_document(package, 'v1', DraftContent.model_validate(saved))
    draft = dict(content=saved, revision='v1', status='in_review', approved_by=uuid4(),
                 approved_sha256='0' * 64)
    with pytest.raises(SkillError, match='SKILL_APPROVAL_REQUIRED'):
        author._review_or_publish(cursor, package, draft, 'publish')
    assert not list(storage.root.iterdir())
    cursor.fetchone.return_value = {'id': uuid4()}
    draft['approved_sha256'] = release.content_sha256
    author._review_or_publish(cursor, package, draft, 'publish')
    validated = storage.validate(package, release)
    assert validated.catalog_metadata == content.catalog_metadata
    assert validated.catalog_metadata.tool_scope.model_dump(mode='json') == scope
    assert validated.catalog_metadata.required_capabilities == required

    # Reopen a published-only package without rewriting the historical revision.
    from services.skills.authoring_contracts import TransitionDraft
    row = dict(release.model_dump(), id=uuid4(), package_id=package.id,
               nas_path=validated.nas_path, summary=validated.summary, status='published',
               catalog_metadata=saved['catalog_metadata'], created_at=datetime.now(timezone.utc))
    cursor.fetchone.side_effect = [None, row, {}]
    author.transition(package.id, TransitionDraft(action='start_draft', expected_version=0))
    cloned = cursor.execute.call_args.args[1][2].obj
    assert DraftContent.model_validate(cloned) == content
    assert storage.validate(package, release) == validated


def test_chat_edit_detail_checks_body_without_opening_assets(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from services.skills.assets import SkillAsset
    from services.skills.authoring import SkillAuthoring

    package_id = uuid4()
    author = Mock(spec=SkillAuthoring)
    cursor = Mock()
    cursor.fetchone.return_value = dict(
        id=uuid4(), package_id=package_id, revision='v1', content_sha256='a'*64,
        body_sha256='b'*64, nas_path='private/SKILL.md', summary='用途',
        created_at=datetime.now(timezone.utc), status='published',
    )
    author._transaction.return_value = nullcontext(cursor)
    author._package.return_value = SimpleNamespace(scope_kind='personal')
    author.list.return_value = [dict(package_id=str(package_id), skill_key='report',
                                     scope_kind='personal', status='published', available_revision='v1')]
    author.detail.return_value = dict(scope_kind='personal', editable=True, available_revision='v1')
    author.read_revision_for_chat_edit = SkillAuthoring.read_revision_for_chat_edit.__get__(author)
    store = author._storage.return_value
    store.read_assets.side_effect = store.read_source.side_effect = AssertionError('unexpected asset read')
    asset = SkillAsset(id='note', name='说明', kind='reference', summary='用途', format='md',
                       loading='on_demand', path='assets/note.md', sha256='c'*64, bytes=42)
    store.validate.return_value = SimpleNamespace(
        body='正文', summary='用途', catalog_metadata=SkillCatalogMetadata(),
        resources=SimpleNamespace(assets=[asset], template_variables={}),
    )
    monkeypatch.setattr('services.skills.chat_creation._personal_skill_authoring', lambda *a, **kw: author)

    def read():
        return read_personal_skill_for_edit(None, None, actor_id='u', org_id=None,
                                            conversation_id='c', arguments={'skill_key': 'report'})

    import json
    summary = read().summary
    assert json.loads(summary.split('\n', 1)[1])['assets'] == [{
        'id': 'note', 'name': '说明', 'kind': 'reference', 'summary': '用途',
        'format': 'md', 'loading': 'on_demand',
    }]
    author._package.assert_called_once_with(cursor, package_id, owned=True)
    assert store.validate.call_args.kwargs['verify_assets'] is False
    assert '未加载或校验' in summary and '"loading":"on_demand"' in summary and '"body":"正文"' in summary
    assert all(value not in summary for value in ('assets/note.md', 'private/', 'c'*64, '"bytes"'))
    author.detail.return_value['available_revision'] = 'v2'
    with pytest.raises(ValueError, match='SKILL_PERSONAL_TARGET_UNAVAILABLE'):
        read()
    assert store.validate.call_count == 1
    author.detail.return_value['available_revision'] = 'v1'
    store.validate.side_effect = SkillError('SKILL_BODY_HASH_MISMATCH')
    with pytest.raises(SkillError, match='SKILL_BODY_HASH_MISMATCH'):
        read()
    store.read_assets.assert_not_called()
    store.read_source.assert_not_called()
    author.read_revision_for_chat_edit = Mock(return_value={'revision': 'v2'})
    with pytest.raises(ValueError, match='SKILL_PERSONAL_TARGET_UNAVAILABLE'):
        read()
