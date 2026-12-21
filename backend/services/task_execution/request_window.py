"""One authenticated request decision; workflow values are read-only projections.

Catalog snapshots, native call fingerprints and effect identities remain separate.
"""
import copy
from .contracts import Fact


# Only persisted legacy windows used execution names as delivery values.
# New requests and completion checks use the requested outputs themselves.
_LEGACY_DELIVERIES = {'code_execute': 'file', 'generate_video': 'video',
                      'save_task_text': 'document', 'generate_image': 'image'}


def delivery_kinds(values):
    return [_LEGACY_DELIVERIES.get(value, value) if isinstance(value, str) else value
            for value in values]


class Action(Fact):
    intent: str | None = None
    request_context: dict
    image_count: int | None = None


def input_revision(runtime, request):
    from .reducer import digest
    return digest(_input_parts(runtime, request))


def _input_parts(runtime, request):
    # The persisted digest and the in-process change guard use identical inputs.
    checkpoint = getattr(runtime, 'checkpoint_base', {})
    anchor = getattr(request, 'context_anchor', None)
    changes = getattr(getattr(runtime, 'task_user_changes', None), 'items', ())
    owner = str(getattr(runtime, 'task_id', None) or getattr(request, 'task_id', ''))
    snapshot = checkpoint.get('_request_context_v1') or {}
    parts = [owner, str(getattr(anchor, 'input_message_id', '') or snapshot.get('input_message_id', '')),
             str(getattr(anchor, 'base_revision', '') or '')]
    if not changes:
        return [*parts, []]
    current = [item for item in changes if str(getattr(item, 'owner_task_id', owner)) == owner]
    followup = checkpoint.get('_task_followup') or {}
    original = (checkpoint.get('_task_followup_input_checkpoint') or {}).get('_task_user_changes') or {}
    prior = {item['event_id'] for item in original.get('items', ())}
    synthetic = next((item.event_id for item in current if str(item.event_id) not in prior
        and item.message_sha256 == followup.get('input_sha256')), None)
    return [*parts, [(str(item.event_id), item.message_sha256) for item in current if item.event_id != synthetic]]


def resume_image_action(runtime, request, *, source_owner_task_id, input_message_id):
    """A verified image continuation changes the owner, not the user action."""
    from .request_resolution import KEY, binding, context
    selected = binding(runtime)
    snapshot = context(runtime) or {}
    owner = str(runtime.task_id)
    changes = getattr(getattr(runtime, 'task_user_changes', None), 'items', ())
    if (getattr(runtime, 'task_image_completion', None) is None or not selected or not selected.get('action')
            or selected.get('status') != 'resolved' or not source_owner_task_id or not input_message_id
            or selected.get('execution_task_id') != str(source_owner_task_id)
            or selected.get('input_message_id') != str(input_message_id)
            or snapshot.get('input_message_id') != str(input_message_id)
            or any(str(item.owner_task_id) == owner for item in changes)):
        return
    runtime.checkpoint_base[KEY] = {**selected, 'execution_task_id': owner,
        'input_revision': input_revision(runtime, request),
        'continuation_source': {'owner_task_id': str(source_owner_task_id),
                                'input_revision': selected['input_revision']}}


def action(runtime, request=None, *, revision=None):
    saved = (getattr(runtime, 'checkpoint_base', {}) or {}).get('_request_resolution_v1') or {}
    raw = saved.get('action')
    if raw is None:
        return None  # Older checkpoints use their original projection, not a new decision.
    if request is not None and saved.get('input_revision') != (revision or input_revision(runtime, request)):
        return Action(request_context={})  # A stale decision cannot fall back to an older workflow.
    value = Action.model_validate(raw)
    from .request_resolution import Target
    frame = copy.deepcopy(value.request_context)
    if 'deliveries' in frame:
        frame['deliveries'] = delivery_kinds(frame['deliveries'])
    frame.update(target={k: v for k, v in saved['target'].items() if k in Target.model_fields},
                 focus=saved.get('focus'))
    if saved['target']['kind'] != 'content' and frame.get('confirmation'):
        # Legacy read-only consumers receive the same future conditions as a
        # projection; only confirmation is persisted as their authority.
        frame['media'] = {**frame.get('media', {}), **frame['confirmation']}
    return value.model_copy(update={'request_context': frame})


def projection(runtime, request=None):
    raw = (getattr(runtime, 'workflow_projection', None)
        or (getattr(request, 'params', None) or {}).get('_ecom_workflow') or {})
    value = copy.deepcopy(raw)
    # A snapshot read has no new request to validate against. A prior save
    # may belong to a different window and cannot identify this selection.
    revision = input_revision(runtime, request) if (getattr(runtime, 'checkpoint_base', {}) or {}).get('_request_resolution_v1') else None
    selected = action(runtime, request, revision=revision)
    if selected is not None:
        value.update(intent=selected.intent, request_context=copy.deepcopy(selected.request_context),
                     input_revision=revision)
    elif (context := value.get('request_context')) and context.get('deliveries'):
        context['deliveries'] = delivery_kinds(context['deliveries'])
    if action_limit(runtime, request, revision=revision):
        # Preserve the frozen future target. It is not due in this input.
        value['intent'] = 'other'
        value['request_context'] = {**(value.get('request_context') or {}),
                                    'deliveries': [], 'continue_delivery': False, 'image_plan': None}
    return value


def normalize_media(frame, selected):
    """The selected saved record owns waiting slots; ready execution isn't approval.

    New waiting conditions still use explicit save.confirmation. A route's
    approval of a ready item must never turn into a new saved waiting slot.
    """
    if selected is None:
        if frame.confirmation is None and (frame.media.wait_all or frame.media.wait_for):
            from .item_confirmation import WaitingConditions
            frame.confirmation = WaitingConditions(tool=frame.media.tool, wait_all=frame.media.wait_all,
                wait_for=frame.media.wait_for)
        return frame
    from .item_confirmation import MediaDirective
    indices = set(frame.target.item_indices)
    waiting = {item['item_index'] for item in selected['items'] if item.get('awaiting_confirmation')}
    if set(frame.media.approved) - indices:
        from .contracts import TaskError
        raise TaskError('CONTENT_CONFIRMATION_DIFFERENT_ITEM')
    approved = set(frame.media.approved) & waiting & indices
    values = dict(tool=selected.get('confirmation_tool') if waiting else None,
        wait_for=sorted(waiting & indices), wait_all=False, approved=sorted(approved),
        confirmation_only=frame.media.confirmation_only if approved else False,
        artifact_id=selected['artifact_id'] if approved else None,
        revision=selected['revision'] if approved else None)
    # An explicit mismatched approval is not silently redirected to this draft.
    if approved and (frame.media.artifact_id not in (None, selected['artifact_id'])
            or frame.media.revision not in (None, selected['revision'])
            or frame.media.tool != selected.get('confirmation_tool')):
        from .contracts import TaskError
        raise TaskError('CONTENT_CONFIRMATION_AMBIGUOUS')
    frame.media = MediaDirective.model_validate(values)
    return frame


def capture_projection(runtime, prepared, request):
    workflow = getattr(prepared, 'ecom_workflow', None)
    return (copy.deepcopy(getattr(runtime, 'workflow_projection', None)),
        copy.deepcopy((getattr(request, 'params', None) or {}).get('_ecom_workflow')),
        {name: copy.deepcopy(getattr(workflow, name)) for name in ('value', 'route', '_coordinated', 'ready_execution')
         if workflow is not None and hasattr(workflow, name)})


def restore_projection(runtime, prepared, request, before):
    runtime.workflow_projection, params, fields = before
    if getattr(request, 'params', None) is not None:
        if params is None:
            request.params.pop('_ecom_workflow', None)
        else:
            request.params['_ecom_workflow'] = params
    workflow = getattr(prepared, 'ecom_workflow', None)
    if workflow is not None:
        for name, value in fields.items():
            setattr(workflow, name, value)


def _subject(target):
    # "current" becomes "request" on a subsequent turn. The original message
    # digest, saved revision and item identities must nevertheless be identical.
    return {k: target[k] for k in ('source_message_id', 'source_sha256', 'artifact_id',
            'revision', 'item_indices', 'content_index') if target.get(k) is not None}


def same_target(previous, current):
    return bool(previous and previous.get('input_revision') == current['input_revision']
                and previous.get('execution_task_id') == current['execution_task_id']
                and _subject(previous['target']) == _subject(current['target']))


def repaired_scope(original, correction, pending):
    # Schema repair is not a new user event. An unrelated request stays
    # unrelated, and an unknown relation cannot become a release.
    related = original.get('same_subject')
    initial = original.get('action_limit')
    proposed = correction.get('action_limit')
    baseline = initial or (pending if related is not False else None)
    if proposed == 'resume' and initial != 'resume':
        proposed = None
    if baseline in ('explain', 'partial_read', 'read'):
        if proposed != 'explain' and not (baseline == 'read' and proposed == 'partial_read'):
            proposed = initial
    return dict(same_subject=related, action_limit=proposed)


def previous_limit(snapshot, target):
    """Read only the owner's authenticated history, newest resolution first."""
    subject = _subject(target)
    for row in snapshot['requests']:
        previous = row.get('resolution') or {}
        known = previous.get('action_limit')
        if not known or previous.get('input_message_id') != row['message_id']:
            continue
        source = subject.get('source_message_id')
        previous_subject = known.get('subject') or {}
        if source and source in (row['message_id'], previous_subject.get('source_message_id')):
            # A previous release is evidence only for its original revision.
            # Do not search farther back and resurrect a superseded restriction.
            return known if known.get('stage') or previous_subject != subject else None
    return None


def pending_source(snapshot, row):
    """Only an unresolved stop on the active request can constrain a new action."""
    if not row or not (row.get('resolution') or {}).get('action_limit'):
        return None
    prior = previous_limit(snapshot, dict(source_message_id=row['message_id'], source_sha256=row.get('source_sha256')))
    if prior and prior.get('stage'):
        return prior


def bind_limit(runtime, request, stage, original, *, same_subject=False):
    """Only the original input path may change the user's stop point.

    A router classification supplies semantics, never an actor, version, source
    or approval. A target correction has no access to this transition.
    """
    from .request_resolution import binding, context
    saved = binding(runtime)
    snapshot = context(runtime)
    if not saved or not snapshot:
        return
    prior = saved.get('action_limit')
    linked = not prior and same_subject is not False and saved['target'].get('kind') in {'current', 'ambiguous'}
    if linked:
        from .request_resolution import active_request
        active = active_request(snapshot)
        prior = pending_source(snapshot, next((r for r in snapshot['requests'] if r['message_id'] == active), None))
        if prior:
            # Linking an action to previous material can only restrict it.
            # A release still needs a resolved, versioned original target.
            saved['action_limit'] = prior
    if not stage and not prior:
        return
    owner = str(runtime.task_id)
    actor = str(request.user_id)
    thread = str(request.conversation_id)
    subject = _subject(saved['target'])
    changes = [item for item in getattr(getattr(runtime, 'task_user_changes', None), 'items', ())
               if str(item.owner_task_id) == owner]
    current = next((row for row in snapshot['requests']
                    if row['message_id'] == saved['input_message_id']), None)
    event = changes[-1] if changes else None
    source = str(event.event_id) if event else saved['input_message_id']
    revision = saved['input_revision']
    valid = (current and current.get('source_sha256') and owner == str(request.task_id)
             and str(getattr(request.context_anchor, 'input_message_id', '')) == saved['input_message_id']
             and current.get('task_id', owner) == owner and revision == input_revision(runtime, request)
             and all(item.delivered for item in changes))
    if prior:
        if linked:
            original_subject = prior.get('subject') or {}
            origin = next((row for row in snapshot['requests']
                           if row['message_id'] == original_subject.get('source_message_id')), None)
            origin_target = ((origin or {}).get('resolution') or {}).get('target') or {}
            if (not origin or not origin.get('source_sha256') or not same_subject
                    or saved['status'] != 'resolved'
                    or original_subject != _subject(dict(origin_target, source_sha256=origin['source_sha256']))):
                return
            saved['limit_subject'] = subject = copy.deepcopy(original_subject)
        if (prior.get('actor') != actor or prior.get('thread') != thread
                or prior.get('subject') != subject or not valid):
            return
        # Reprocessing the same source (including after target repair) cannot
        # turn an ordinary supplement into a release.
        fresh = source != prior.get('source') and revision != prior.get('input_revision')
        if stage == 'resume':
            if (not fresh or not prior.get('stage') or not prior.get('source')
                    or not prior.get('input_revision') or not subject.get('source_sha256')
                    or saved['status'] != 'resolved'):
                return
            if event:
                if event.attachments or not event.message.strip():
                    return
            else:
                # The window contains the authenticated excerpt, not a model quote.
                if not all(isinstance(p, dict) and p.get('type') == 'text' for p in original):
                    return
                text = '\n'.join(p.get('text') or '' for p in original)
                if not text.strip() or text[:4000] != current.get('text_excerpt'):
                    return
            stage = None
        elif not stage or not fresh and prior.get('stage'):
            stage = prior.get('stage') if not stage or stage == prior.get('stage') else 'explain'
    elif stage == 'resume':
        return  # No pending restriction. No grant to carry forward.
    if not valid:
        stage = 'explain'
    saved['action_limit'] = dict(stage=stage, actor=actor, thread=thread, subject=subject,
                                 source=source, input_revision=revision)


def restore_limit(runtime):
    """Resolve historical restrictions once when loading an older checkpoint."""
    from .request_resolution import binding, context
    record = binding(runtime)
    snapshot = context(runtime)
    if snapshot and record and record.get('target') and 'action_limit' not in record:
        previous = previous_limit(snapshot, record['target'])
        if previous:
            record['action_limit'] = previous


def action_limit(runtime, request, *, revision=None):
    from .request_resolution import binding
    record = binding(runtime) or {}
    limit = record.get('action_limit')
    changes = getattr(getattr(runtime, 'task_user_changes', None), 'items', ())
    if not limit and not (record.get('action') and changes):
        return None
    if request is None:
        return 'explain'
    revision = revision or input_revision(runtime, request)
    if record.get('input_revision') != revision:
        return 'explain'
    if not limit:
        return None
    if (limit.get('actor') != str(request.user_id) or limit.get('thread') != str(request.conversation_id)
            or limit.get('subject') != (record.get('limit_subject') or _subject(record['target']))
            or record.get('execution_task_id') != str(runtime.task_id)
            or limit.get('input_revision') != revision
            or not limit.get('source') or 'stage' not in limit):
        return 'explain'
    return limit['stage']


def input_guard(runtime):
    """Detect changes to the authenticated input, never cache a permission decision."""
    from .request_resolution import binding
    from .contracts import TaskError
    request = getattr(runtime, '_content_delivery_request', None)
    if request is None or not isinstance(binding(runtime), dict):
        return None

    def sources():
        record = binding(runtime) or {}
        return (_input_parts(runtime, request), request.user_id, request.conversation_id,
                record.get('execution_task_id'), record.get('input_revision'),
                record.get('target'), record.get('limit_subject'), record.get('action_limit'))

    # Snapshot mutable target fields once, including item indices. Identical
    # checkpoint copies are harmless; a same-stage target change is not.
    original = copy.deepcopy(sources())

    def check():
        if original != sources():
            raise TaskError('TASK_USER_INPUT_CHANGED')
    return check
