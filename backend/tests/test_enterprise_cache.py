"""Public prefix admission, independent simulated employees and real isolated Redis."""
import asyncio
import copy
from types import SimpleNamespace

import pytest

from core.config import get_settings
from services.adapters.dashscope.prefix_cache import admit_prefix
from services.adapters.dashscope.responses import chat_messages
from services.enterprise_cache import approval_digest, approved_scope, reserve_public
from services.prompt_builder.layers.static_layer import StaticLayer
from tests.test_xl_cache_policy import isolated  # noqa: F401


ORG = '11111111-1111-1111-1111-111111111111'
MODEL = 'qwen3.8-flash'
PROTOCOL = 'dashscope.chat_completions'


def test_manifest_exact_binding(monkeypatch):
    settings = get_settings()
    text = StaticLayer.render()
    assert approved_scope(ORG, MODEL, PROTOCOL, text, None, None)
    tools = [{'type':'function','function':{'name':'public_lookup'}}]
    entry = (ORG, MODEL, PROTOCOL, text, tools, 'auto')
    assert approved_scope(*entry) is None
    digest = approval_digest(*entry)
    monkeypatch.setattr(settings, 'enterprise_cache_approvals', digest)
    scope = approved_scope(*entry)
    assert scope and ORG not in str(scope) and text not in str(scope)
    for index, change in enumerate(('other', 'kimi-k3', 'kie.messages', text+'private', [], 'none')):
        assert not approved_scope(*entry[:index],change,*entry[index+1:])
    monkeypatch.setattr(settings, 'enterprise_cache_enabled', False)
    assert not approved_scope(*entry)
    assert not approved_scope(ORG, MODEL, PROTOCOL, text, None, None)


@pytest.mark.parametrize('transient', ['https://fixture.invalid/a', 'data:image/png;base64,AA==',
                                        ORG, '员工'+ORG+'标识', '2027-01-01T01:00:00', 'Bearer fixture'])
def test_never_approve_dynamic_content(transient):
    with pytest.raises(ValueError):
        approval_digest(ORG, MODEL, PROTOCOL, transient)


async def test_distinct_employee_receipts_and_single_writer(isolated):
    scope = approved_scope(ORG, MODEL, PROTOCOL, StaticLayer.render(), None, None)
    async def observe(user, request):
        ticket = await reserve_public(scope, user, request)
        assert not ticket.enabled
        await ticket.finish(10000, {'cached_tokens':0})
    for n in range(4):
        await observe('employee-a', str(n))
    await observe('employee-b','3')
    contenders = await asyncio.gather(*(reserve_public(scope,f'emp-{n}',str(n)) for n in range(25)))
    owner, = [ticket for ticket in contenders if ticket.enabled]
    record = str(await isolated.hgetall(owner.key))
    assert all(x not in record for x in ('employee-a','employee-b',ORG,StaticLayer.render(),'observer'))
    await owner.finish(30000, {'cached_tokens':0,'cache_creation_input_tokens':9000})
    next_ticket = await reserve_public(scope, 'employee-c', 'again')
    assert next_ticket.enabled
    await next_ticket.finish(30000, {'cached_tokens':0,'cache_creation_input_tokens':9000})
    assert not (await reserve_public(scope, 'employee-d', 'pause')).enabled
    assert await isolated.hget(owner.key,'pause') == 'repeated_write'


@pytest.mark.parametrize('read', [0, 9216, None])
async def test_website_public_boundary_preserves_private_suffix(isolated, monkeypatch, read):
    for i,user in enumerate(('user-a','user-b','user-c')):
        ctx = SimpleNamespace(model_id=MODEL, cache_scope=(ORG,user,'conversation-'+user),request_id=str(i))
        monkeypatch.setattr('services.model_gateway.get_model_attempt_context',lambda:ctx)
        original = [dict(role='system',content=[
            dict(type='text',text=StaticLayer.render()),
            dict(type='text',text='private-memory-'+user,cache_control={'type':'ephemeral'})]),
            dict(role='user',content='question-'+user)]
        pristine = copy.deepcopy(original)
        body = dict(model=MODEL,messages=chat_messages(original,cache=False))
        ticket = await admit_prefix(body,original,True)
        assert ticket.enabled == (i == 2 and read == 0)
        blocks = body['messages'][0]['content']
        assert ('cache_control' in blocks[0]) == ticket.enabled
        assert blocks[1] == dict(type='text',text='private-memory-'+user)
        assert original == pristine and body['messages'][1] == original[1]
        await ticket.finish(9297,{} if read is None else {'cached_tokens':read})
