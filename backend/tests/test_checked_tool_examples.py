"""Read-only, version-bound help. No adapter, file lookup, or connector runs."""
from copy import deepcopy
from dataclasses import replace

import pytest

from services.agent.agent_reach.contracts import READ_ACTIONS, WRITE_ACTIONS, ReachRequest
from services.handlers.chat import content_tools
from services.skills import runtime as skills
from services.task_execution import (
    bootstrap, content_objects, direct_loop, image_history, model_directed,
    request_resolution, requirement_changes,
)
from services.task_execution.controller import CONTROL_INPUTS
from services.tools import ToolRegistry, build_legacy_catalog
from services.tools.model_contracts import offered_argument_error
from tests.test_catalog_usage_24 import lookup
from tests.test_tool_policy import context


@pytest.fixture
def catalog():
    return build_legacy_catalog()


def check_pair(page):
    assert page['example_status'] == 'verified'
    sample = page['examples']
    assert sample['synthetic'] and sample['invalid']['submission_state'] == 'not_dispatched'
    assert not offered_argument_error(page['tool'], sample['valid'], page['parameters'], public=True)
    assert offered_argument_error(page['tool'], sample['invalid']['arguments'], page['parameters'], public=True)
    return sample


@pytest.mark.parametrize('action', sorted(READ_ACTIONS | WRITE_ACTIONS))
def test_reach_action_help(catalog, action):
    ctx = context(feature_flags={'agent_reach_enabled': True})
    page = lookup(catalog, 'agent_reach', action, ctx=ctx)
    example = check_pair(page)
    assert ReachRequest.model_validate(example['valid']).action == action
    with pytest.raises(ValueError):
        ReachRequest.model_validate(example['invalid']['arguments'])
    if action in WRITE_ACTIONS:
        restricted = context(feature_flags={'agent_reach_enabled': True}, action_limit='read')
        assert not lookup(catalog, 'agent_reach', action, ctx=restricted)['ok']


@pytest.mark.parametrize('name', [
    'knowledge_discover', 'knowledge_outline', 'knowledge_search',
    'knowledge_read', 'knowledge_follow_reference', 'social_crawler',
])
def test_examples_respect_version_and_presence(catalog, name):
    ctx = context(feature_flags={'knowledge_auto_discovery': True, 'knowledge_refs_present': True,
                                 'crawler_enabled': True})
    sample = check_pair(lookup(catalog, name, ctx=ctx))
    sample['valid'].clear()
    assert check_pair(lookup(catalog, name, ctx=ctx))['valid']
    assert 'examples' not in lookup(catalog, name, ctx=ctx, offers={})
    changed = ToolRegistry([replace(catalog.require(name), source='changed')])
    assert lookup(changed, name, ctx=ctx)['example_status'] == 'missing'


def controls():
    for entry in (skills.ACTIVATE_SKILL_SCHEMA, skills.DEACTIVATE_SKILL_SCHEMA, skills.READ_SKILL_ASSET_SCHEMA,
                  content_tools.READ_SCHEMA, content_tools.DISCOVERY_SCHEMA, image_history.SCHEMA,
                  direct_loop.RESUME_SCHEMA, model_directed.PLAN_SCHEMA, content_objects.save_schema(None),
                  bootstrap.START_TASK_SCHEMA, requirement_changes.SCHEMA, request_resolution.selection_schema()):
        yield entry['function']
    for name, model in CONTROL_INPUTS.items():
        yield {'name': name, 'parameters': model.model_json_schema()}


@pytest.mark.parametrize('function', controls(), ids=lambda fn: fn['name'])
def test_verified_controls_only_for_live_shape(catalog, function):
    original = deepcopy(function)
    name = function['name']
    offers = {name: function}
    page = lookup(catalog, name, offers=offers)
    check_pair(page)
    assert 'capability' not in page and page['parameters'] == function['parameters']
    for options in (dict(offers={}), dict(offers=offers, blocked={name}), dict(offers=offers, hosted={name})):
        assert not lookup(catalog, name, **options)['ok']
    assert function == original


def test_skill_enum_does_not_select_a_real_candidate(catalog):
    fn = deepcopy(skills.ACTIVATE_SKILL_SCHEMA['function'])
    fn['parameters']['properties']['skill_id']['enum'] = ['live-method']
    page = lookup(catalog, fn['name'], offers={fn['name']: fn})
    assert page['example_status'] == 'missing' and 'examples' not in page


def test_embedded_examples_are_not_native_validation(catalog):
    fn = deepcopy(model_directed.PLAN_SCHEMA['function'])
    fn['parameters']['properties']['steps']['maxItems'] = 0
    fn['parameters']['examples'] = [{'steps': []}]
    page = lookup(catalog, fn['name'], offers={fn['name']: fn})
    assert page['example_status'] == 'embedded' and 'examples' not in page


@pytest.mark.parametrize('revision', [True, False])
@pytest.mark.parametrize('execute', [True, False])
def test_save_example_preserves_live_projection(catalog, revision, execute):
    schema = content_tools.model_tools([content_objects.save_schema(None)], revise_saved=revision,
                                       writing_new=not revision, execution_requested=execute)[0]['function']
    name = schema['name']
    valid = check_pair(lookup(catalog, name, offers={name: schema}))['valid']
    assert valid['continue_execution'] is execute
    assert ('base' in valid) is revision and ('document' in valid) is not revision
    schema['parameters']['examples'] = [{'text': 'live input'}]
    changed = lookup(catalog, name, offers={name: schema})
    assert changed['example_status'] == 'embedded' and 'examples' not in changed


@pytest.mark.parametrize('embedded', [True, False])
def test_response_pair_never_attests_live_delivery_examples(catalog, embedded):
    fn = request_resolution.response_schema()['function']
    name = fn['name']
    params = fn['parameters']
    live = [{'purpose': 'finish_delivery', 'content_sources': [{'artifact_id': 'live-id', 'revision': 7}]}]
    if embedded:
        params['examples'] = live
    page = lookup(catalog, name, offers={name: fn})
    assert page['example_status'] == ('embedded' if embedded else 'missing')
    assert 'examples' not in page
    pair = page['checked_pair']
    sample = check_pair({'tool': name, 'parameters': params, **pair})
    assert sample['valid']['purpose'] == 'clarification' and 'live-id' not in str(pair)
    assert not lookup(catalog, name, offers={})['ok']
    assert not lookup(catalog, name, offers={name: fn}, blocked={name})['ok']
    params['properties']['purpose']['enum'] = ['finish_delivery']
    narrowed = lookup(catalog, name, offers={name: fn})
    assert 'checked_pair' not in narrowed and 'examples' not in narrowed
    if embedded:
        assert narrowed['parameters']['examples'] == live
