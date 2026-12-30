"""Describe when each visible tool can be used. No checkpoint or dispatch side effects."""

from .content_tools import discover_by_key


def blocked_names(registry, offers, hosted, blocked, restricted):
    if restricted:
        # Pinned requests may describe their actual offer but cannot grow it.
        blocked = set(blocked).union(
            spec.name for spec in registry.specs()
            if spec.name not in offers and spec.name.casefold() not in hosted
        )
    return blocked


def capability_fields(spec, status):
    """Only stable, locally registered IDs may be copied to Skill requirements."""
    from services.tools.mcp_spec import managed_binding
    if spec.capability and not managed_binding(spec) and status != 'hosted':
        return {'capability': spec.capability}
    return {}


def offer_status(spec, offers, hosted, pending_revision):
    name = spec.name
    if name.casefold() in hosted:
        return 'hosted'
    if name in offers:
        return 'ready'
    if spec.requires_saved_revision and pending_revision:
        return 'prerequisite'
    return 'available'


def _offered_controls(key, registry, offers, hosted, blocked):
    """Search only current control offers. A hit never loads a new tool."""
    from services.skills.runtime import ACTIVATE_SKILL, READ_SKILL_ASSET
    from services.task_execution.content_objects import SAVE
    from services.tools.spec import DiscoveryEntry
    from .catalog_usage import _control_offer
    from .content_tools import READ, LIST_IMAGES, _reviewed_rank, offer_summary
    terms = (
        (SAVE, DiscoveryEntry(actions=('保存', '登记', '存储'), objects=('方案', '稿件', '稿', '提示词'), aliases=('存稿',))),
        (READ, DiscoveryEntry(actions=('读取', '查看'), objects=('会话原文', '对话原文', '稿件'))),
        (LIST_IMAGES, DiscoveryEntry(aliases=('查看历史图片', '查找对话图片', '列出会话图片'))),
        (ACTIVATE_SKILL, DiscoveryEntry(actions=('激活', '启用'), objects=('技能', 'skill'))),
        (READ_SKILL_ASSET, DiscoveryEntry(aliases=('读取技能附件', '读取skill附件', '读取 skill 附件'))),
    )
    for name, entry in terms:
        if name not in offers or name in blocked or name in hosted or registry.get(name):
            continue
        tool = _control_offer(name, offers)
        if tool and _reviewed_rank(entry, key):
            yield {'name': name, 'description': offer_summary(tool.get('description') or name), 'status': 'ready'}


def classify(context, key, *, registry, offers, hosted, blocked, restricted, pending_revision):
    """Classify purpose matches against this sampling attempt and current access."""
    blocked = blocked_names(registry, offers, hosted, blocked, restricted)
    rows = discover_by_key(context, key, blocked, registry=registry, offers=offers)
    candidates = set()
    statuses = set()
    for row in rows:
        name = row['name']
        status = offer_status(registry.require(name), offers, hosted, pending_revision)
        if status == 'available':
            status = 'check_next_turn'
            candidates.add(name)
        row['status'] = status
        statuses.add(status)
    if not rows and not context.authorization_snapshot.get('access_denied_reason'):
        rows = list(_offered_controls(key, registry, offers, hosted, blocked))
        if rows:
            statuses.add('ready')
    overall = 'mixed' if len(statuses) > 1 else next(iter(statuses), 'no_match')
    return {'ok': True, 'tools': rows, 'status': overall}, candidates


def definition_version(spec):
    """Identity of a discovery hint, never evidence of live execution permission."""
    from dataclasses import asdict
    from services.task_execution.reducer import digest
    from services.tools.spec import ToolSpec, thaw
    identity = [spec.name, spec.source, spec.capability, spec.handler_key, spec.executor_type,
                spec.domain, spec.exposure.value, spec.risk_level, spec.effects,
                asdict(spec.policy_rules), asdict(spec.availability),
                thaw(spec.schema), thaw(spec.schema_variants)]
    if spec.discovery:
        identity.append([asdict(entry) for entry in spec.discovery])
    if type(spec) is not ToolSpec:
        identity.extend([type(spec).__module__, type(spec).__qualname__, spec.catalog_revision,
                         spec.requires_saved_revision, spec.lookup_field, spec.lookup_guidance])
    return digest(identity)


def restore_names(state, registry):
    """Unversioned receipts remain history; the model may discover the tool again."""
    versions = state.get('candidate_versions')
    if not isinstance(versions, dict):
        return set()
    return {name for name in state.get('names', ())
            if isinstance(name, str) and (spec := registry.get(name)) is not None
            and versions.get(name) == definition_version(spec)}


def search(query, *, runtime, request, context, registry, offers, blocked, hosted, restricted, pending_revisions):
    """Only a query can nominate candidates. An exact match still needs live authority."""
    from services.task_execution import content_objects
    from services.tools import ToolPolicy
    from .content_tools import discovery_key

    key = discovery_key(query)
    exact_tool = offers.get(key)
    if exact_tool is not None and registry.get(key) is not None:
        from services.tools.model_contracts import narrow_read_offer
        policy = ToolPolicy(registry)
        # A name can survive withdrawal of an action or optional effect.
        # Intersect the live permissions with the sampled wire definition.
        current = (narrow_read_offer({'function': exact_tool}, registry, context, policy)
                   if registry.check_access(key, context, policy=policy).allowed else None)
        exact_tool = current['function'] if current else None
        if exact_tool is None:
            blocked.add(key)
    from services.task_execution.content_revision import pending_reads
    required_reads = pending_reads(runtime, request) if key == content_objects.SAVE else []
    spec = registry.get(key)
    if (spec and spec.requires_saved_revision and pending_revisions and exact_tool is None
            and key not in blocked and not restricted
            and registry.check_access(key, context, policy=ToolPolicy(registry)).allowed):
        from services.task_execution.content_revision import public_fields
        return {'ok': True, 'tools': [], 'status': 'revision_before_execution',
            'message': '当前已选旧稿须先读取并修订保存，再执行成功回执中的新版。',
            'recovery': {'steps': ['read_saved_item', 'save_revision', 'execute_saved_revision'],
                         'items': public_fields(runtime, {'items': pending_revisions})['items']}}, ()
    if required_reads and not getattr(runtime, 'chat_input_facts', None):
        from services.task_execution.control_hints import READ_REQUIRED
        return {'ok': True, 'tools': [], 'status': 'read_before_revision',
            'message': READ_REQUIRED,
            'recovery': {'tool': 'read_conversation_text', 'calls': required_reads}}, ()
    if key in hosted and (registry.get(key) is None or
            registry.check_access(key, context, policy=ToolPolicy(registry)).allowed):
        return {'ok': True, 'tools': [], 'status': 'hosted'}, ()
    if exact_tool is not None:
        return {'ok': True, 'tools': [exact_tool], 'status': 'ready'}, ()
    return classify(context, key, registry=registry, offers=offers, hosted=hosted,
                    blocked=blocked, restricted=restricted, pending_revision=bool(pending_revisions))
