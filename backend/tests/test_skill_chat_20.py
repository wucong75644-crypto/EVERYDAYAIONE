"""Chat candidates bind trusted resources and retain existing restrictions."""
from uuid import uuid4

import pytest

from services.skills import chat_creation as chat
from services.skills.authoring_contracts import DraftContent
from services.tools.definitions.skills import _schema_prepare_skill_draft
from tests.test_skill_assets import attachment
from tests.test_skill_chat_creation import admin_db, settings, FakePool


def candidate(**kwargs):
    return chat.ChatSkillCandidate(name='report', body='Read [[asset:guide]].', description='draft', **kwargs)


def base():
    return DraftContent(body='before', assets=[attachment(content='private attachment')],
                        template_variables={'org': {'type': 'string', 'source': 'org_id'}},
                        catalog_metadata={'allowed_tool_names': ['file_search'], 'required_permissions': ['read'],
                                          'required_feature_flags': ['audit'], 'actor_user_ids': [uuid4()]})


def test_edit_rechecks_trusted_resources_and_restrictions():
    original = base()
    edited = candidate().draft_content(original)
    assert edited.assets == original.assets
    for key in ('allowed_tool_names', 'required_permissions', 'required_feature_flags', 'actor_user_ids'):
        assert getattr(edited.catalog_metadata, key) == getattr(original.catalog_metadata, key)
    preview = chat.chat_preview(edited)
    assert 'private attachment' not in str(preview)
    assert preview['asset_summaries'][0]['id'] == 'guide'
    assert chat.confirm_chat_edit(original, preview) == edited
    altered = original.model_copy(update={'assets': (attachment(content='changed'),)})
    with pytest.raises(ValueError, match='HASH_MISMATCH'):
        chat.confirm_chat_edit(altered, preview)


def test_chat_scope_is_a_declaration_not_a_grant():
    props = _schema_prepare_skill_draft()['function']['parameters']['properties']
    assert 'tool_scope' in props
    assert 'model_selectable' not in props
    restricted = candidate(tool_scope={'mode': 'subset', 'names': ['file_search']}).draft_content()
    assert restricted.catalog_metadata.tool_scope.names == ('file_search',)
    assert not restricted.catalog_metadata.model_selectable
    assert candidate().draft_content(restricted).catalog_metadata.tool_scope == restricted.catalog_metadata.tool_scope
    for old in [restricted, base()]:
        proposed = candidate(tool_scope={'mode': 'inherit'}).draft_content(old)
        assert proposed.catalog_metadata.tool_scope.mode == 'inherit'
        assert proposed.catalog_metadata.required_permissions == old.catalog_metadata.required_permissions
        assert not proposed.catalog_metadata.model_selectable


def test_clicked_message_hash_cannot_be_overridden():
    db, message_id = admin_db(), uuid4()
    db.pool = FakePool()
    db.rows['messages'] = [{'id': str(message_id), 'role': 'assistant', 'content': 'changed'}]
    with pytest.raises(ValueError, match='SOURCE_MESSAGE_CHANGED'):
        chat.create_proposal(db, settings(), actor_id='actor-1', org_id='org-1',
                             conversation_id='conversation-1', source_message_ids=(message_id,),
                             source_sha256='0' * 64, arguments={'name': 'name', 'description': 'desc',
                             'body': 'body', 'source_message_ids': [str(uuid4())]})
    assert not db.pool.statements


def test_clicked_source_is_distinct_from_model_reference_on_retry(monkeypatch):
    db, message_id = admin_db(), uuid4()
    actor_id, org_id = str(uuid4()), str(uuid4())
    db.pool = FakePool()
    db.rows['conversations'].update(user_id=actor_id, org_id=org_id)
    db.rows['messages'] = [{'id': str(message_id), 'role': 'assistant', 'content': 'selected'}]
    monkeypatch.setattr(chat, 'current_dispatch_call_id', lambda: 'same-call')
    kwargs = dict(actor_id=actor_id, org_id=org_id, conversation_id='conversation-1',
                  arguments={'name': 'name', 'description': 'desc', 'body': 'body',
                             'source_message_ids': [str(message_id)]})
    click = dict(source_message_ids=(message_id,), source_sha256=chat.source_message_digest('selected'))
    first = chat.create_proposal(db, settings(), **kwargs, **click)
    params = db.pool.statements[-1][1]
    assert params[7].obj[0]['selected_by_user'] is True
    assert params[6] == chat.preview_digest(params[5].obj, params[7].obj)
    assert params[6] != chat.preview_digest(params[5].obj)
    assert first.metadata == chat.create_proposal(db, settings(), **kwargs, **click).metadata
    with pytest.raises(ValueError, match='IDEMPOTENCY_CONFLICT'):
        chat.create_proposal(db, settings(), **kwargs)


@pytest.mark.parametrize('field', ['template_variables', 'required_permissions', 'actor_user_ids',
                                    'required_feature_flags', 'asset_manifest_sha256'])
def test_locked_base_rejects_preview_that_no_longer_matches(field):
    original = base()
    preview = chat.chat_preview(candidate().draft_content(original))
    if field == 'template_variables':
        preview[field] = {}
    elif field == 'asset_manifest_sha256':
        del preview[field]
    else:
        preview['catalog_metadata'][field] = []
    with pytest.raises(ValueError, match='HASH_MISMATCH'):
        chat.confirm_chat_edit(original, preview)


@pytest.mark.parametrize('extra', [
    {'tool_scope': None},
    {'catalog_metadata': {'tool_scope': {'mode': 'inherit'}}},
    {'tool_scope': {'mode': 'none'}, 'catalog_metadata': {'model_selectable': True}},
    {'assets': []},
    {'assets': [attachment(content='forged').model_dump(mode='json')]},
    {'template_variables': {'org': {'type': 'string', 'source': 'org_id'}}},
    {'allowed_tool_names': ['file_search']},
])
def test_chat_input_rejects_ambiguous_scope_and_server_owned_fields(extra):
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        candidate(**extra)


def test_internal_preview_still_reloads_trusted_resources():
    original = base()
    draft = candidate().draft_content(original)
    preview = chat.chat_preview(draft)
    assert chat.preview_content(preview).template_variables == original.template_variables
    assert chat.confirm_chat_edit(original, preview) == draft
