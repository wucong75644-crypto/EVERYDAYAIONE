"""Read-only pages over the live discovery projection. No cursor grants access."""
import hmac
import re
from time import time

from core.config import get_settings
from services.task_execution.reducer import digest
from services.tools import ToolPolicy
from . import discovery
from .content_tools import offer_summary, visible_offer

_PAGE = 5
_TTL = 900
_CURSOR = re.compile(r'catalog1\.([1-9][0-9]{0,9})\.([1-9][0-9]{0,11})\.[a-f0-9]{64}')


def category_of(spec):
    """Use each tool's primary catalog group once, with domain for ungrouped entries."""
    return spec.catalog_groups[0] if spec.catalog_groups else spec.domain


def _cursor(version, offset, expires):
    key = hmac.digest(get_settings().jwt_secret_key.encode(), b'tool-catalog-page:v1', 'sha256')
    prefix = f'catalog1.{offset}.{expires}.'
    return prefix + hmac.digest(key, (prefix + version).encode(), 'sha256').hex()


def _invalid(field):
    return {'ok': False, 'mode': 'browse', 'error': f'invalid_{field}', 'field': field}


def browse(context, args, *, scope, registry, offers, hosted, blocked, restricted, pending_revision):
    """Sort by primary group and unique registry name, independent of query ranking and its cap."""
    category = args.get('category')
    blocked = discovery.blocked_names(registry, offers, hosted, blocked, restricted)
    policy = ToolPolicy(registry)
    groups = {}
    versions = []
    for spec in sorted(registry.specs(), key=lambda item: item.name):
        visible = visible_offer(spec, context, registry=registry, policy=policy, blocked=blocked, offers=offers)
        if visible is None:
            continue
        description, actions, _ = visible
        status = discovery.offer_status(spec, offers, hosted, pending_revision)
        groups.setdefault(category_of(spec), []).append({
            'name': spec.name, 'description': offer_summary(description), 'status': status,
            **discovery.capability_fields(spec, status),
        })
        versions.append((spec, actions, description, status))

    rows = sorted(groups) if category is None else groups.get(category, [])
    offset = 0
    now = int(time())
    expires = now + _TTL
    if 'cursor' in args or len(rows) > _PAGE:
        limits = (context.agent_domain, context.execution_mode, context.permission_mode,
                  context.action_limit, context.entrypoint, context.task_id, restricted)
        version = digest([scope, category, limits, [
            (category_of(spec), discovery.definition_version(spec), actions, description, status)
            for spec, actions, description, status in versions
        ]])
    if 'cursor' in args:
        token = args['cursor']
        match = _CURSOR.fullmatch(token)
        if not match:
            return _invalid('cursor')
        offset, expires = map(int, match.groups())
        if (expires <= now or offset >= len(rows) or offset % _PAGE
                or not hmac.compare_digest(token, _cursor(version, offset, expires))):
            return _invalid('cursor')
    if category is not None and not rows:
        return _invalid('category')
    end = offset + _PAGE
    result = {'ok': True, 'mode': 'browse', 'categories' if category is None else 'tools': rows[offset:end]}
    if end < len(rows):
        result['next_cursor'] = _cursor(version, end, expires)
    return result
