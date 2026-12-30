"""Host-owned knowledge routing facts, separate from rendered model messages.

Only the validated input snapshot creates an exemption. Checkpoints preserve it
across rendering/replay; real user changes and evidence can only narrow it.
"""
from dataclasses import asdict, dataclass, replace

from .scope_selection import has_knowledge_evidence

CHECKPOINT_KEY = '_knowledge_input_facts'


@dataclass(frozen=True)
class KnowledgeInputFacts:
    conversation_id: str
    input_message_id: str
    org_id: str | None
    question: str
    kinds: tuple[str, ...]
    history_evidence: bool
    changed: bool = False
    knowledge_used: bool = False
    version: int = 1

    @classmethod
    def from_snapshot(cls, snapshot, content):
        if isinstance(content, str):
            import json
            try:
                content = json.loads(content)
            except ValueError:
                return None
        if not isinstance(content, list) or not all(isinstance(p, dict) for p in content):
            return None
        history = list(snapshot.history_messages)
        if snapshot.summary_prompt:
            history.append({'role': 'system', 'content': snapshot.summary_prompt})
        return cls(str(snapshot.anchor.conversation_id), str(snapshot.anchor.input_message_id),
            snapshot.anchor.org_id,
            '\n'.join(p['text'] for p in content if p.get('type') == 'text' and isinstance(p.get('text'), str)),
            tuple(p.get('type', 'unknown') for p in content), has_knowledge_evidence(history))

    def checkpoint(self, *, changed=False, knowledge_used=False):
        value = asdict(replace(self, changed=self.changed or changed,
                              knowledge_used=self.knowledge_used or knowledge_used))
        value['kinds'] = list(self.kinds)
        return value


def restore_facts(payload, anchor):
    """Followups keep the new window nested; never use another input's exemption.

    Old opaque checkpoint fields remain intact. A prior window's real evidence
    remains an obligation even when the new window is otherwise self-contained.
    Missing/unknown schemas intentionally return no exemption.
    """
    if anchor is None or not isinstance(payload, dict):
        return None
    inherited_evidence = False
    inherited_change = False
    current = payload
    for _ in range(32):
        raw = current.get(CHECKPOINT_KEY)
        if (not isinstance(raw, dict) or type(raw.get('version')) is not int or raw['version'] != 1
                or raw.get('conversation_id') != str(anchor.conversation_id)
                or raw.get('org_id') != anchor.org_id
                or not isinstance(raw.get('input_message_id'), str)
                or not isinstance(raw.get('question'), str) or not isinstance(raw.get('kinds'), list)
                or not all(isinstance(k, str) for k in raw['kinds'])
                or any(type(raw.get(k)) is not bool for k in ('history_evidence', 'changed', 'knowledge_used'))):
            # A followup cannot make unknown prior evidence disappear merely
            # because its newly created window has structured facts.
            return None
        inherited_evidence |= raw['history_evidence'] or raw['knowledge_used']
        changes = current.get('_task_user_changes')
        items = changes.get('items', []) if isinstance(changes, dict) else []
        # This ledger is committed before a directive reaches the model. Both
        # pending changes and older amendments keep the conservative boundary.
        inherited_change |= raw['changed'] or bool(items)
        if raw['input_message_id'] == str(anchor.input_message_id):
            return KnowledgeInputFacts(str(anchor.conversation_id), str(anchor.input_message_id),
                anchor.org_id, raw['question'], tuple(raw['kinds']), inherited_evidence,
                changed=inherited_change, knowledge_used=raw['knowledge_used'])
        current = current.get('_task_followup_input_checkpoint')
        if not isinstance(current, dict):
            return None
    return None


def update_checkpoint(payload, current):
    """Keep only source identities across adoption, never a previous tool grant."""
    previous = payload.get(CHECKPOINT_KEY) or {}
    if (payload.get('_task_followup_input_checkpoint')
            and previous.get('conversation_id') == current['conversation_id']
            and previous.get('org_id') == current['org_id']):
        earlier = dict(previous.get('prior_inputs', {}))
        mid = previous.get('input_message_id')
        if mid and mid != current['input_message_id']:
            earlier[mid] = previous.get('knowledge_used') is True
        if earlier:
            current = {**current, 'prior_inputs': earlier}
    payload[CHECKPOINT_KEY] = current


def replay_sources(messages):
    """Only server packets and paired knowledge receipts require a bound snapshot."""
    import json
    from .answer_plan import PREFIX
    from services.tools.definitions.knowledge import build_specs

    names = {spec.name for spec in build_specs()}
    calls = {}
    snapshots = set()
    required = False
    for message in messages:
        role = message.get('role')
        content = message.get('content')
        if role == 'assistant':
            calls = {call['id']: call['function']['name'] for call in message.get('tool_calls') or ()
                     if isinstance(call, dict) and call.get('id') and isinstance(call.get('function'), dict)
                     and call['function'].get('name') in names}
            continue
        if role == 'system' and isinstance(content, str) and content.startswith((PREFIX, '知识画布运行快照：')):
            required = True
            parts = [content.split('：', 1)[1]]
        elif role == 'tool' and message.get('tool_call_id') in calls:
            parts = ([p.get('text') for p in content if isinstance(p, dict) and p.get('type') == 'text']
                     if isinstance(content, list) else [content])
        else:
            continue
        for part in parts:
            try:
                packet = json.loads(part) if isinstance(part, str) else part
            except ValueError:
                continue
            if not isinstance(packet, dict):
                continue
            if packet.get('snapshot_id'):
                snapshots.add(str(packet['snapshot_id']))
            if packet.get('items') or (packet.get('item_handle') and packet.get('source')):
                required = True
    return required or bool(snapshots), snapshots
