"""Card 18: resource reads must preserve the committed method and its revision."""
import copy

import pytest

from tests.test_skill_assets import attachment, document
from tests.test_skill_on_demand_assets import loaded, request
from tests.test_skill_runtime import state
from tests.test_skill_runtime_actor import actor, batch, call, prepared
from tests.test_skill_storage import storage  # noqa: F401
from services.skills.resource_runtime import READ_SKILL_ASSET


def two_references():
    return document(attachment(loading='on_demand', content='FIRST CONTENT'),
                    attachment('other', loading='on_demand', content='SECOND CONTENT'),
                    body='Read [[asset:guide]] or [[asset:other]].')


@pytest.mark.parametrize('stage', ['load', 'load_assets'])
async def test_exit_during_read_never_revives_a_method(storage, stage):
    skills, source, _ = await loaded(storage)
    io = getattr(source, stage)
    original = io.side_effect

    async def exit_while_reading(*args, **kwargs):
        result = await original(*args, **kwargs)
        assert (await skills.deactivate('{"skill_id":"skill0"}'))['ok']
        return result

    io.side_effect = exit_while_reading
    result = await skills.read_asset(request())
    assert result == {'ok': False, 'code': 'SKILL_NOT_ACTIVE',
                      'instruction': '核对当前已激活方法和该版本声明的skill_id、asset_id。资源失效、变更或无权访问时停止引用，不能猜测路径或沿用旧版本。'}
    assert 'skill0' not in skills.active
    if stage == 'load':
        source.load_assets.assert_not_awaited()


async def test_same_revision_reads_share_one_checkpoint_and_recover(storage):
    skills, source, _ = await loaded(storage, two_references())
    saved = []

    async def checkpoint(point, payload):
        saved.append(copy.deepcopy(payload['skill_runtime']))
        return {'outcome': 'saved'}

    runtime = actor(checkpoint)
    runtime.skill_runtime = skills
    context = prepared()
    h, _ = await batch(runtime, context, [
        call(READ_SKILL_ASSET, request(), 'first'),
        call(READ_SKILL_ASSET, request(asset='other'), 'second'),
        call(READ_SKILL_ASSET, request(), 'repeat'),
    ])
    h._execute_tool_calls.assert_not_awaited()
    assert len(saved) == 1
    assert saved[0]['active'][0]['loaded_asset_ids'] == ['guide', 'other']
    assert 'SKILL_ASSET_ALREADY_LOADED' in str(context.messages)
    assert source.load_assets.await_count == 2
    restored = state(source)
    await restored.initialize(saved[0])
    assert restored.checkpoint() == saved[0]
    for text in ('FIRST CONTENT', 'SECOND CONTENT'):
        assert restored.active['skill0'].rendered.count(text) == 1
