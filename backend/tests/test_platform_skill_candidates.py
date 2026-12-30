"""Exercise the actual release package(s) without publishing or using a live account."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import runpy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.skills.discovery_policy import discoverable
from services.skills.resolver import SkillResolver
from services.skills.runtime import skill_budget_options
from services.skills.selection import SkillSelection
from services.tools import build_legacy_catalog
from tests.test_inline_planning_catalog import published
from tests.test_skill_resolver import OTHER_ORG, context
from tests.test_skill_runtime import Source, activate, state

ROOT = Path(__file__).resolve().parents[2]
PACKAGES = ROOT / 'examples/skills/catalog/platform'


def targets():
    raw = os.environ.get('EVERYDAYAI_PLATFORM_SKILL_TARGETS')
    if raw is not None:
        values = json.loads(raw)
        assert isinstance(values, list) and values and all(
            isinstance(t, str) and re.fullmatch(r'[a-z][a-z0-9_-]{0,63}/[A-Za-z0-9][A-Za-z0-9._-]{0,127}', t)
            for t in values)
        return values
    # Unscoped full suites also exercise the newest numbered examples.
    newest = {}
    for path in PACKAGES.glob('*/v*/SKILL.md'):
        key, revision = path.parent.parts[-2:]
        if revision[1:].isdigit() and discoverable(key, 'platform', 'interactive'):
            newest[key] = max(newest.get(key, 0), int(revision[1:]))
    assert newest
    return [f'{key}/v{number}' for key, number in sorted(newest.items())]


TARGETS = targets()


def validate_package(target):
    key, revision = target.split('/')
    package = PACKAGES / target
    assert package.resolve(strict=True) == package
    assert {p.name for p in package.iterdir()} <= {'SKILL.md', 'assets'}
    # Use the existing offline adapter and catalog validator, never the release entry point.
    adapter = runpy.run_path(str(ROOT / 'deploy/publish-platform-skill.py'))
    digest = sha256((package / 'SKILL.md').read_bytes()).hexdigest()
    packed = adapter['pack'](package, digest)
    draft = adapter['unpack'](packed, digest)
    item, skill = published(key, revision)
    metadata = item.catalog_metadata
    assert (draft.body, draft.catalog_metadata) == (skill.body, metadata)
    return item, skill, {a.id: packed['assets'][Path(a.path).name] for a in skill.resources.assets}


@pytest.fixture(scope='module')
def packages():
    return {target: validate_package(target) for target in TARGETS}


@pytest.mark.asyncio
@pytest.mark.parametrize('target', TARGETS)
async def test_platform_candidate(target, packages):
    item, skill, assets = packages[target]
    key, revision, metadata = item.skill_key, item.revision, item.catalog_metadata
    resolver = SkillResolver()
    scopes = [context(task_mode=mode, permissions=metadata.required_permissions,
                      enabled_feature_flags={'skill_catalog_enabled', 'skill_runtime_enabled',
                                             *metadata.required_feature_flags})
              for mode in metadata.task_modes]
    scope = next((s for s in scopes if resolver.select(s, [item]) == [item]), None)
    assert scope is not None, 'No eligible interactive catalog entry'
    assert not resolver.select(scope.model_copy(update={'org_id': OTHER_ORG}), [item])
    assert not resolver.select(scope.model_copy(update={'enabled_feature_flags': frozenset()}), [item])
    if metadata.required_permissions:
        assert not resolver.select(scope.model_copy(update={'permissions': frozenset()}), [item])

    # Several revisions of one key can be added in a branch. Exercise each as
    # the chosen revision alongside the other distinct packages in this batch.
    candidates = {key: item}
    for peer, _, _ in packages.values():
        candidates.setdefault(peer.skill_key, peer)
    visible = resolver.select(scope, candidates.values())
    source = Source(visible)
    source.load = AsyncMock(return_value=skill)
    source.load_assets = AsyncMock(side_effect=lambda c, s, ids: {k: assets[k] for k in ids})
    tools = {tool.name for tool in build_legacy_catalog().specs()}
    values = scope.model_dump(mode='json') | {'is_channel': False}
    runtime = state(source, platform_tool_names=tools, template_context=values,
                    **skill_budget_options(SimpleNamespace()))
    await runtime.initialize()
    expected = [c for c in visible if c.catalog_metadata.model_selectable]
    assert runtime.activation_candidates() == expected
    schema = runtime.activation_schema()
    if expected:
        assert schema['function']['parameters']['properties']['skill_id']['enum'] == sorted(
            c.skill_key for c in expected)
    else:
        assert schema is None
    if metadata.model_selectable:
        result = await runtime.activate(activate(key))
    else:
        selection = SkillSelection(skill_id=key, revision=revision)
        await runtime.initialize(selection=selection)
        result = await runtime.activate_manual(selection)
    assert result['ok'], result
    source.load.assert_awaited_once_with(item)
    assert set(runtime.active) == {key}
    assert runtime.active[key].body_sha256 == skill.body_sha256
    assert runtime.effective_allowed_tool_names <= tools
