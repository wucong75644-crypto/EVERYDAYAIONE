"""A selected assistant reply is reference material, never approval."""
import json
from uuid import UUID

from fastapi import HTTPException


SOURCE = '_skill_draft_source'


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
    current, content = read_reply(db, user_id, org_id, conversation_id, source['message_id'])
    if current != source:
        raise HTTPException(409, '所选回复已更新，请重新选择')
    if replay:
        return messages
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
    idx = next((i for i in reversed(range(len(messages))) if messages[i].get('role') == 'user'), None)
    if idx is None:
        raise HTTPException(422, '缺少当前请求')
    # Assistant URLs must never become user-authorized links, including on replay.
    quote = {'role': 'assistant', 'content': json.dumps({
        'reference_type': 'selected_assistant_reply', 'text': content,
    }, ensure_ascii=False)}
    return [*messages[:idx], quote, *messages[idx:]]
