"""Single-file Web selection. A locator alone never authorizes execution."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path

from core.config import get_settings
from core.exceptions import AppException
from services.agent.original_file_analysis import read_original
from services.file_executor import FileExecutor
from services.file_resources import FileReferenceCodec, file_version
from services.task_execution.user_control import scope_database
from services.tools.resource_access import relative_path
from services.workspace_coordination import workspace_lock_sync


MODE = 'single_file_v1'
STATUS = '单文件分析已结束，请在授权范围内查看结果。'


def enabled():
    from services.sandbox.single_file_jail import isolation_ready
    s = get_settings()
    return bool(s.single_file_turn_enabled and s.web_chat_uses_actor and s.new_chat_task_protocol == "model_directed"
                and s.file_workspace_enabled and s.sandbox_enabled and isolation_ready())


def root(user, org):
    return Path(FileExecutor(get_settings().file_workspace_root, user, org, create_root=False).workspace_root)


def original(user, org, ref, digest=None):
    path, version = FileReferenceCodec(owner_id=user, org_id=org).decode(ref)
    return read_original(root(user, org), relative_path(path), version, expected_digest=digest)


def select(ctx, path):
    if not enabled():
        raise AppException('SINGLE_FILE_UNAVAILABLE', '单文件模式尚未开放', 409)
    try:
        user, org = ctx.user_id, ctx.org_id
        if relative_path(path) != path:
            raise ValueError("non-canonical path")
        files = FileExecutor(get_settings().file_workspace_root, user, org, create_root=False)
        with workspace_lock_sync(files.workspace_root, write=False):
            version = file_version(Path(files.resolve_safe_path(path)))
            read_original(files.workspace_root, path, version)
            return FileReferenceCodec(owner_id=user, org_id=org).issue(path, version)
    except Exception:
        raise AppException('SINGLE_FILE_INVALID', '请选择本人工作区内有效的 CSV 或 TSV 原件。', 422) from None


def prepare_grant(db, ctx, conversation_id, ref, claim):
    if not enabled() or not claim or not claim.request_id:
        raise AppException('SINGLE_FILE_UNAVAILABLE', '单文件授权暂不可用', 409)
    user, org = ctx.user_id, ctx.org_id
    conversation = (db.table('conversations').select('user_id,org_id,context_revision,scope_type,source')
                    .eq('id', conversation_id).maybe_single().execute())
    row = conversation.data if conversation else None
    if (not row or str(row.get('user_id')) != user or row.get('org_id') != org
            or row.get('scope_type') != 'user' or row.get('source') != 'web'
            or row.get('context_revision') != 0):
        raise AppException('SINGLE_FILE_SCOPE', '请在本人的新空会话中选择原件。', 409)
    authority = 1
    if org:
        record = (db.table('org_member_assignments').select('perm_version').eq('org_id', org)
                  .eq('user_id', user).eq('is_primary', True).maybe_single().execute())
        if not record or not record.data:
            raise AppException('SINGLE_FILE_SCOPE', '无法确认当前工作区权限。', 403)
        authority = record.data['perm_version']
    try:
        with workspace_lock_sync(root(user, org), write=False):
            digest = sha256(original(user, org, ref)).hexdigest()
    except Exception:
        raise AppException('SINGLE_FILE_CHANGED', '原件不可读或版本已变化，请重新选择。', 409) from None
    return dict(request_id=claim.request_id, input_revision=row['context_revision'],
                resource_id=ref, resource_version=digest, workspace_owner_id=user,
                authority_version=authority, expires_at=(datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat())


def call(db, operation, task_id, user, org, **params):
    result = db.rpc(operation, dict(p_task_id=task_id, p_user_id=user, p_org_id=org, **params)).execute()
    return result.data if result and isinstance(result.data, dict) else {}


def access_result(db, ctx, conversation_id, *, revoke=False):
    user, org = ctx.user_id, ctx.org_id
    denied = {'status': 'unavailable'}
    scoped = scope_database(db, user, org)
    found = (db.table('tasks').select('id,org_id').eq('conversation_id', conversation_id)
             .eq('user_id', user).eq('workspace_mode', MODE).maybe_single().execute())
    if not found or not found.data or found.data.get('org_id') != org:
        return denied
    task_id = found.data['id']
    if revoke:
        receipt = call(scoped, 'revoke_single_file_grant_v1', task_id, user, org)
        return {'status': 'revoked'} if receipt.get('outcome') == 'revoked' else denied
    if not enabled():
        return denied
    with workspace_lock_sync(root(user, org), write=False):
        grant = call(scoped, 'read_single_file_grant_v1', task_id, user, org)
        if grant.get('outcome') != 'active' or str(grant.get('conversation_id')) != conversation_id:
            return denied
        try:
            original(user, org, grant['resource_id'], grant['resource_version'])
        except Exception:
            call(scoped, 'revoke_single_file_grant_v1', task_id, user, org)
            return denied
        result = call(scoped, 'read_single_file_result_v1', task_id, user, org)
    if result.get('outcome') == 'available' and isinstance(result.get('result_text'), str):
        return {'status': 'available', 'text': result['result_text']}
    return denied
