"""Personal proposal replacement. The predecessor owns the permanent replay receipt."""
import hashlib
import re
from uuid import UUID

from psycopg.types.json import Jsonb

from services.agent.agent_result import AgentResult
from services.skills.chat_creation import (
    _canonical, _clicked_sources, _new_key, chat_preview, preview_digest, source_message_digest,
)
from services.skills.contracts import MAX_CHAT_SKILL_BODY_CHARS, SkillRevision
from services.skills.creation_policy import from_features


class SelectionRejected(ValueError):
    """Selection rejected before any write, never a failed submission or uncertain replay."""


def selection_feedback():
    message = '本次未提交修改。请从要修改的待确认候选卡重新选择，再发起修改。'
    return AgentResult(status='error', summary=message, error_message=message,
                       metadata={'submission_state': 'not_dispatched', 'accepted': False, 'retryable': False})


def validate_selection(candidate, selection, call_id):
    if (not isinstance(selection, dict)
            or set(selection) != {'proposal_id', 'version', 'content_sha256', 'message_id'}
            or type(selection['version']) is not int or selection['version'] < 1
            or not isinstance(selection['content_sha256'], str)
            or not re.fullmatch('[0-9a-f]{64}', selection['content_sha256'])
            or not isinstance(selection['message_id'], str)
            or not isinstance(call_id, str) or not call_id.strip()
            or candidate.target_skill_name or not candidate.supersedes_change_set_id
            or str(candidate.supersedes_change_set_id) != selection['proposal_id']):
        raise SelectionRejected('SKILL_PROPOSAL_SELECTION_REQUIRED')
    try:
        UUID(selection['message_id'])
    except ValueError as exc:
        raise SelectionRejected('SKILL_PROPOSAL_SELECTION_REQUIRED') from exc


def _hash(data):
    return hashlib.sha256(_canonical(data)).hexdigest()


def _check_access(cursor, actor, org, conversation):
    cursor.execute("""SELECT id FROM public.conversations WHERE id=%s::uuid AND user_id=%s::uuid
        AND org_id IS NOT DISTINCT FROM %s::uuid AND scope_type='user' AND scope_id=user_id::text FOR SHARE""",
                   (conversation, actor, org))
    if not cursor.fetchone():
        raise PermissionError('SKILL_CONVERSATION_UNAVAILABLE')
    features = None
    if org:
        cursor.execute("""SELECT o.features FROM public.organizations o
            JOIN public.org_members m ON m.org_id=o.id WHERE o.id=%s::uuid AND m.user_id=%s::uuid
            AND o.status='active' AND m.status='active' FOR SHARE OF o,m""", (org, actor))
        row = cursor.fetchone()
        if not row:
            raise PermissionError('SKILL_ORG_MEMBERSHIP_REQUIRED')
        features = row['features']
    if not from_features(features).chat_creation_enabled:
        raise PermissionError('SKILL_CHAT_CREATION_DISABLED')


def _check_sources(cursor, conversation, selection, refs, *, rejection):
    from services.skills.message_source import has_proposal_card
    ids = {ref['message_id'] for ref in refs} | {selection['message_id']}
    cursor.execute("""SELECT id,role,content FROM public.messages
        WHERE conversation_id=%s::uuid AND id=ANY(%s::uuid[]) ORDER BY id FOR SHARE""",
                   (conversation, sorted(ids)))
    rows = {str(r['id']): r for r in cursor.fetchall()}
    card = rows.get(selection['message_id'])
    if (not card or card['role'] != 'assistant'
            or not has_proposal_card(card['content'], selection['proposal_id'])):
        raise rejection('SKILL_PROPOSAL_SELECTION_REQUIRED')
    for ref in refs:
        row = rows.get(ref['message_id'])
        if (not row or row['role'] != ref['role']
                or source_message_digest(row['content']) != ref['content_sha256']):
            raise rejection('SKILL_SOURCE_MESSAGE_CHANGED')


def _edit_base(cursor, authoring, candidate, previous):
    package_id = candidate.target_package_id
    package = authoring._package(cursor, package_id, owned=True)
    if package.scope_kind != 'personal' or package.skill_key != previous['skill_key']:
        raise SelectionRejected('SKILL_PROPOSAL_STALE')
    cursor.execute("""SELECT * FROM public.skill_revisions WHERE package_id=%s AND status='published'
        ORDER BY created_at DESC,id DESC LIMIT 1 FOR UPDATE""", (package_id,))
    revision = cursor.fetchone()
    draft = authoring._draft(cursor, package_id)
    if (not revision or revision['revision'] != candidate.expected_target_revision
            or (draft['version'] if draft else 0) != candidate.expected_target_draft_version
            or (draft and draft['status'] != 'published')):
        raise SelectionRejected('SKILL_PROPOSAL_STALE')
    base = authoring._revision_content_for_edit(package, SkillRevision.model_validate(revision))
    if len(base.body) > MAX_CHAT_SKILL_BODY_CHARS:
        raise ValueError('SKILL_CHAT_EDIT_BODY_TOO_LARGE')
    return base


def _result(row, candidate):
    status = row['status']
    record = {'id': str(row['id']), 'name': candidate.name, 'status': status}
    if candidate.target_package_id:
        record['operation'] = 'update'
    return AgentResult(status='success', metadata={'skill_chat_proposal': record},
                       summary=('原候选已被替换，请重新核对并确认新候选。' if status == 'awaiting_confirmation'
                                else f'已找到原换稿记录，候选当前状态为 {status}。'))


def replace_personal(authoring, conversation, candidate, selection, call_id, refs):
    repository = authoring.repository
    actor, org = repository.scope.actor_user_id, repository.scope.org_id
    operation = 'update' if candidate.target_package_id else 'create'
    key = f'skill-authoring:{conversation}:{call_id}'
    with repository._cursor() as cursor:
        # Same order as confirm: actor, proposal, conversation, membership, package.
        cursor.execute("SELECT id FROM public.users WHERE id=%s::uuid AND status='active' FOR SHARE", (actor,))
        if not cursor.fetchone():
            raise PermissionError('SKILL_ACTOR_UNAVAILABLE')
        cursor.execute("""SELECT *, expires_at > clock_timestamp() AS active FROM public.skill_chat_proposals WHERE id=%s::uuid
            AND actor_user_id=%s::uuid AND conversation_id=%s::uuid
            AND org_id IS NOT DISTINCT FROM %s::uuid FOR UPDATE""",
                       (selection['proposal_id'], actor, conversation, org))
        old = cursor.fetchone()
        _check_access(cursor, actor, org, conversation)
        cursor.execute("""SELECT * FROM public.skill_chat_proposals WHERE actor_user_id=%s::uuid
            AND conversation_id=%s::uuid AND idempotency_key=%s""", (actor, conversation, key))
        existing = cursor.fetchone()
        if (not old or old['version'] != selection['version']
                or old['content_sha256'] != selection['content_sha256']
                or preview_digest(old['content'], old['source_message_refs']) != old['content_sha256']
                or old['operation'] != operation or old['target_package_id'] != candidate.target_package_id
                or old['target_revision'] != candidate.expected_target_revision
                or old['target_draft_version'] != candidate.expected_target_draft_version):
            if existing:
                raise ValueError('SKILL_PROPOSAL_IDEMPOTENCY_CONFLICT')
            raise SelectionRejected('SKILL_PROPOSAL_STALE')
        # The rolling recent-message window is not request identity. Verify its frozen rows on replay.
        receipt = dict(version=old['version'], content_sha256=old['content_sha256'],
                       request_sha256=_hash([key, selection, candidate.model_dump(mode='json', exclude_unset=True),
                                             _clicked_sources(refs)]))
        prior_refs = old['source_message_refs']
        if existing:
            frozen = existing['source_message_refs']
            receipt.update(proposal_id=str(existing['id']), source_sha256=_hash([prior_refs, frozen]),
                           preview_sha256=existing['content_sha256'])
            if (old['status'] != 'expired' or old['decision_reason'] != 'superseded'
                    or old['result'].get('superseded_by') != receipt or existing['org_id'] != old['org_id']
                    or preview_digest(existing['content'], frozen) != existing['content_sha256']
                    or any(existing[k] != old[k] for k in (
                        'operation', 'target_package_id', 'target_revision', 'target_draft_version'))):
                raise ValueError('SKILL_PROPOSAL_IDEMPOTENCY_CONFLICT')
            _check_sources(cursor, conversation, selection, prior_refs + frozen, rejection=ValueError)
            return _result(existing, candidate)
        if old['status'] != 'awaiting_confirmation' or not old['active']:
            raise SelectionRejected('SKILL_PROPOSAL_STALE')
        _check_sources(cursor, conversation, selection, prior_refs + refs, rejection=SelectionRejected)
        selected = _clicked_sources(prior_refs)
        selected_ids = {item['message_id'] for item in selected}
        frozen = selected + [ref for ref in refs if ref['message_id'] not in selected_ids]
        base = _edit_base(cursor, authoring, candidate, old) if operation == 'update' else None
        preview = chat_preview(candidate.draft_content(base_content=base))
        digest = preview_digest(preview, frozen)
        cursor.execute("""INSERT INTO public.skill_chat_proposals
            (actor_user_id, conversation_id, org_id, idempotency_key, skill_key, content,
             content_sha256, source_message_refs, source_scope, operation, target_scope,
             target_package_id, target_revision, target_draft_version)
            VALUES (%s::uuid,%s::uuid,%s::uuid,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (actor_user_id, conversation_id, idempotency_key) DO NOTHING
            RETURNING id, version, status""",
                       (actor, conversation, org, key, old['skill_key'] if base else _new_key(),
                        Jsonb(preview), digest, Jsonb(frozen),
                        'selected_assistant_turn' if _clicked_sources(frozen) or candidate.source_message_ids
                        else 'recent_40_messages', operation, 'personal' if base else None,
                        candidate.target_package_id, candidate.expected_target_revision,
                        candidate.expected_target_draft_version))
        new = cursor.fetchone()
        if not new:
            # Same-predecessor retries are serialized by its row lock. Any other winner conflicts.
            raise ValueError('SKILL_PROPOSAL_IDEMPOTENCY_CONFLICT')
        receipt.update(proposal_id=str(new['id']), source_sha256=_hash([prior_refs, frozen]),
                       preview_sha256=digest)
        cursor.execute("""UPDATE public.skill_chat_proposals SET status='expired',
            decision_reason='superseded', decision_at=clock_timestamp(), updated_at=clock_timestamp(),
            result=%s WHERE id=%s AND status='awaiting_confirmation'
            AND expires_at>clock_timestamp() RETURNING id""",
                       (Jsonb({'superseded_by': receipt}), old['id']))
        if not cursor.fetchone():
            raise ValueError('SKILL_PROPOSAL_STALE')
        return _result(new, candidate)
