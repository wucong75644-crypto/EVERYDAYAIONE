"""Describe when each visible tool can be used. No checkpoint or dispatch side effects."""

from .content_tools import discover_by_key


def classify(context, key, *, registry, offers, hosted, blocked, restricted, pending_revision):
    """Classify purpose matches against this sampling attempt and current access."""
    if restricted:
        # Pinned requests may describe their actual offer but cannot grow it.
        blocked = set(blocked).union(
            spec.name for spec in registry.specs()
            if spec.name not in offers and spec.name.casefold() not in hosted
        )
    rows = discover_by_key(context, key, blocked, registry=registry, offers=offers)
    candidates = set()
    statuses = set()
    for row in rows:
        name = row['name']
        if name.casefold() in hosted:
            status = 'hosted'
        elif name in offers:
            status = 'ready'
        elif name == 'generate_image' and pending_revision:
            status = 'prerequisite'
        else:
            status = 'check_next_turn'
            candidates.add(name)
        row['status'] = status
        statuses.add(status)
    overall = 'mixed' if len(statuses) > 1 else next(iter(statuses), 'no_match')
    return {'ok': True, 'tools': rows, 'status': overall}, candidates


def definition_version(spec):
    """Identity of a discovery hint, never evidence of live execution permission."""
    from dataclasses import asdict
    from services.task_execution.reducer import digest
    from services.tools.spec import thaw
    return digest([spec.name, spec.source, spec.capability, spec.handler_key, spec.executor_type,
                   spec.domain, spec.exposure.value, spec.risk_level, spec.effects,
                   asdict(spec.policy_rules), asdict(spec.availability),
                   thaw(spec.schema), thaw(spec.schema_variants)])


def restore_names(state, registry):
    """Unversioned receipts remain history; the model may discover the tool again."""
    versions = state.get('candidate_versions')
    if not isinstance(versions, dict):
        return set()
    return {name for name in state.get('names', ())
            if isinstance(name, str) and (spec := registry.get(name)) is not None
            and versions.get(name) == definition_version(spec)}
