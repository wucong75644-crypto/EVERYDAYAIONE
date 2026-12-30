"""Bind navigation to the persisted input anchor on first run and Actor replay."""
import asyncio
from types import SimpleNamespace
from .chat import KnowledgeRun, repository, unavailable

async def prepare_knowledge_run(handler, anchor, user_id, conversation_id, *, required=False, question=None, self_contained=False, defer_default=False):
    handler._knowledge_run=None
    handler._knowledge_answer_guard=None
    # Only explicit references and real previous tool snapshots restore access.
    # Default candidates are prepared independently and never become a guard.
    from core.config import get_settings
    settings = get_settings()
    default_scope = settings.knowledge_derivation_enabled and settings.knowledge_default_scope_enabled
    if not required and not default_scope:return
    from api.routes.knowledge import enabled
    from services.handlers.context_snapshot import ContextAnchor
    if not isinstance(anchor,ContextAnchor):
        if not required: return
        unavailable('KNOWLEDGE_UNAVAILABLE')
    if not enabled(SimpleNamespace(user_id=user_id,org_id=handler.org_id)):
        if not required: return
        unavailable('KNOWLEDGE_UNAVAILABLE')
    if not getattr(handler,'_personal_context_allowed',True):
        if not required:return
        unavailable()
    run=await asyncio.to_thread(KnowledgeRun.start,repository(handler.db,user_id,handler.org_id),
                                conversation_id=conversation_id,input_message_id=anchor.input_message_id,default_scope=False,question=question,allow_self_contained=False)
    if not run:
        if not required:return
        unavailable('KNOWLEDGE_UNAVAILABLE')
    if not getattr(handler,'_personal_context_allowed',True):unavailable()
    await asyncio.to_thread(run.revalidate)
    if run.snapshot.get('automatic') is True:
        def consumed():
            with run.repo.cursor() as c:
                c.execute('SELECT 1 FROM public.kb_read_receipts WHERE snapshot_id=%s LIMIT 1', (run.id,))
                return c.fetchone() is not None
        # Older releases froze default navigation before the model requested
        # knowledge. Restore handles and usage provenance without an output-review obligation.
        run.knowledge_used = await asyncio.to_thread(consumed)
    handler._knowledge_run=run


async def previous_sources(handler, anchor, user_id, conversation_id, replay, snapshot_ids):
    """Read-only provenance for adopted turns. Never bind their tools to the new turn."""
    from .input_facts import CHECKPOINT_KEY
    from api.routes.knowledge import enabled
    if not replay.get('_task_followup_input_checkpoint') or anchor is None:
        return ()
    history = [replay, *(row['checkpoint'] for row in replay.get('_task_followup_window_history', ()))]
    facts = replay.get(CHECKPOINT_KEY) or {}
    prior = facts.get('prior_inputs', {}) if (facts.get('conversation_id') == str(conversation_id)
            and facts.get('org_id') == handler.org_id) else {}
    earlier = set(prior) - {str(anchor.input_message_id)}
    consumed = {mid for mid in earlier if prior[mid] is True}
    for window in history:
        raw = window.get(CHECKPOINT_KEY) or {}
        mid = raw.get('input_message_id')
        if (mid and mid != str(anchor.input_message_id) and raw.get('conversation_id') == str(conversation_id)
                and raw.get('org_id') == handler.org_id):
            earlier.add(mid)
            if raw.get('knowledge_used') is True:
                consumed.add(mid)
    if not earlier or not (consumed or snapshot_ids):
        return ()
    if (not getattr(handler, '_personal_context_allowed', True)
            or not enabled(SimpleNamespace(user_id=user_id, org_id=handler.org_id))):
        unavailable()
    repo = repository(handler.db, user_id, handler.org_id)

    def restore():
        with repo.cursor(read_only=True) as c:
            c.execute("""SELECT id,input_message_id,snapshot FROM public.kb_read_snapshots
                         WHERE conversation_id=%s AND input_message_id=ANY(%s::uuid[])
                           AND (input_message_id=ANY(%s::uuid[]) OR id=ANY(%s::uuid[]))""",
                      (conversation_id, list(earlier), list(consumed), list(snapshot_ids)))
            rows = c.fetchall()
        if consumed - {str(row['input_message_id']) for row in rows}:
            unavailable('KNOWLEDGE_SNAPSHOT_MISMATCH')
        runs = tuple(KnowledgeRun(repo, row['id'], row['snapshot']) for row in rows)
        for run in runs:
            run.revalidate()
        return runs

    return await asyncio.to_thread(restore)
