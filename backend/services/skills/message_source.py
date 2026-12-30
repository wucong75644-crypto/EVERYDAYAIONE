"""A selected assistant reply is reference material, never approval."""
import json
import re
from uuid import UUID

from fastapi import HTTPException


SOURCE = '_skill_draft_source'
REPLACEMENT = 'skill_draft_replacement'


def has_proposal_card(content, proposal_id) -> bool:
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except json.JSONDecodeError:
            return False
    return isinstance(content, list) and any(
        isinstance(part, dict) and part.get('type') == 'skill_proposal'
        and part.get('proposal_id') == str(proposal_id) for part in content
    )


def _proposal(db, user_id, org_id, conversation_id, proposal_id):
    from core.db_scope import DatabaseAccessKind, DatabaseScope
    from services.skills.repository import SkillRepository

    scope = DatabaseScope(actor_user_id=user_id, org_id=org_id,
                          access_kind=DatabaseAccessKind.RUNTIME_ADMIN, request_id='skill-replacement-source')
    with SkillRepository(db.pool, scope, owner_scope='personal')._cursor() as cursor:
        cursor.execute("""SELECT version, content, content_sha256, source_message_refs,
                status, operation, target_package_id, target_revision, target_draft_version,
                decision_reason, result, expires_at > now() AS active
            FROM public.skill_chat_proposals WHERE id = %s::uuid AND actor_user_id = %s::uuid
              AND org_id IS NOT DISTINCT FROM %s::uuid AND conversation_id = %s::uuid""",
            (proposal_id, user_id, org_id, conversation_id))
        return cursor.fetchone()


def read_replacement(db, user_id, org_id, conversation_id, selection, *, replay=False):
    """Rebuild the quoted candidate from its owner and card, never client text."""
    from core.config import get_settings
    from services.skills.chat_creation import preview_digest
    from services.skills.creation_policy import for_organization

    if (not isinstance(selection, dict)
            or set(selection) != {'proposal_id', 'message_id', 'version', 'content_sha256'}
            or type(selection['version']) is not int or selection['version'] < 1
            or not isinstance(selection['content_sha256'], str)
            or not re.fullmatch('[0-9a-f]{64}', selection['content_sha256'])):
        raise HTTPException(422, '请选择有效的候选版本')
    try:
        for key in ('proposal_id', 'message_id'):
            if str(UUID(selection[key])) != selection[key]:
                raise ValueError()
    except (AttributeError, TypeError, ValueError):
        raise HTTPException(422, '请选择有效的候选引用') from None
    source, content = read_reply(db, user_id, org_id, conversation_id, selection['message_id'])
    settings = get_settings()
    if (settings.skill_catalog_enabled is not True or settings.skill_chat_creation_enabled is not True
            or not for_organization(db, org_id).chat_creation_enabled
            or not has_proposal_card(content, selection['proposal_id'])):
        raise HTTPException(403, '无法使用这份候选')
    row = _proposal(db, user_id, org_id, conversation_id, selection['proposal_id'])
    if not row:
        raise HTTPException(404, '无法使用这份候选')
    # Only a checkpoint can resume a completed replacement. The transaction
    # still matches the original call and content before returning the successor.
    receipt = (row['result'] or {}).get('superseded_by')
    recovered = (replay and row['status'] == 'expired' and row['decision_reason'] == 'superseded'
                 and isinstance(receipt, dict) and receipt.get('proposal_id')
                 and receipt.get('version') == row['version']
                 and receipt.get('content_sha256') == row['content_sha256'])
    if (not (recovered or (row['status'] == 'awaiting_confirmation' and row['active']))
            or row['version'] != selection['version'] or row['content_sha256'] != selection['content_sha256']
            or preview_digest(row['content'], row['source_message_refs']) != row['content_sha256']):
        raise HTTPException(409, '候选已变化，请重新选择')
    draft = row['content']
    material = {
        'reference_type': 'selected_skill_draft_replacement',
        'supersedes_change_set_id': selection['proposal_id'],
        'version': row['version'], 'content_sha256': row['content_sha256'],
        'name': draft['catalog_metadata']['name'], 'description': draft['description'], 'body': draft['body'],
    }
    metadata = draft['catalog_metadata']
    for field in ('triggers', 'task_modes', 'required_capabilities', 'tool_scope'):
        if metadata.get(field) is not None:
            material[field] = metadata[field]
    if metadata.get('task_stage'):
        material['workflow_output_profile'] = metadata['task_stage'].get('output_profile')
    if metadata.get('coordination'):
        material['required_skills'] = metadata['coordination'].get('requires', [])
    if row['operation'] == 'update':
        material.update(target_package_id=str(row['target_package_id']),
                        expected_target_revision=row['target_revision'],
                        expected_target_draft_version=row['target_draft_version'])
    return {**source, 'replacement': dict(selection)}, material


def read_reply(db, user_id, org_id, conversation_id, message_id):
    from services.skills.available import _conversation_org
    from services.skills.chat_creation import source_message_digest

    try:
        key = str(UUID(message_id))
    except (AttributeError, TypeError, ValueError):
        raise HTTPException(422, '请选择有效的回复') from None
    if _conversation_org(db, user_id, conversation_id) != org_id:
        raise HTTPException(403, '无法读取这条回复')
    result = (db.table('messages').select('id,role,content').eq('conversation_id', conversation_id)
              .eq('id', key).maybe_single().execute())
    row = result.data if result else None
    if not isinstance(row, dict) or row.get('role') != 'assistant' or str(row.get('id')) != key:
        raise HTTPException(404, '所选回复不可用')
    content = row.get('content')
    return {'message_id': key, 'sha256': source_message_digest(content)}, content


def project_reply(db, user_id, org_id, conversation_id, source, messages, *, replay):
    """Validate again on replay. Only the model view gets the quoted text."""
    if 'replacement' in source:
        current, material = read_replacement(db, user_id, org_id, conversation_id,
                                             source['replacement'], replay=replay)
    else:
        current, content = read_reply(db, user_id, org_id, conversation_id, source['message_id'])
    if current != source:
        raise HTTPException(409, '所选回复已更新，请重新选择')
    if replay:
        return messages
    if 'replacement' in source:
        return _quote(messages, material)
    if isinstance(content, str):
        try:
            parts = json.loads(content)
        except json.JSONDecodeError:
            parts = None
        if isinstance(parts, list):
            content = parts
    if isinstance(content, list):
        content = '\n'.join(p['text'] for p in content if isinstance(p, dict)
                            and p.get('type') == 'text' and isinstance(p.get('text'), str))
    if not isinstance(content, str) or not content.strip():
        raise HTTPException(422, '所选回复没有可整理的文本')
    return _quote(messages, {'reference_type': 'selected_assistant_reply', 'text': content})


def _quote(messages, material):
    idx = next((i for i in reversed(range(len(messages))) if messages[i].get('role') == 'user'), None)
    if idx is None:
        raise HTTPException(422, '缺少当前请求')
    # Assistant URLs must never become user-authorized links, including on replay.
    quote = {'role': 'assistant', 'content': json.dumps(material, ensure_ascii=False)}
    return [*messages[:idx], quote, *messages[idx:]]
