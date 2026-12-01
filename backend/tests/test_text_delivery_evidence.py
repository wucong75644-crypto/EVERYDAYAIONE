"""Native and generic receipts share completion evidence, never wire references."""
import copy
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from jsonschema import Draft202012Validator
from services.agent.agent_result import AgentResult
from services.conversation_commands import SafePoint
from services.handlers.chat import native_plan_delivery as native, content_tools
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.handlers.chat.stream_session import StreamTotals
from services.task_execution import content_objects as co
from services.task_execution.delivery_evidence import read
from services.task_execution.contracts import TaskError
from tests.test_model_directed_loop import case
from tests.model_update_fixtures import call
from tests.semantic_fixtures import semantic_request


def confirmed_commit(runtime):
    async def commit():
        await runtime.safe_point(SafePoint.AFTER_TOOL, replay_payload={})
    return commit

def staged(callback=None):
    r,p,h,q = case(callback)
    q = semantic_request(q, 'write')
    result = AgentResult('ready', metadata={'status': 'ready', 'plan_id': str(uuid4()),
        'revision': 3, 'server_plan_owner_task_id': q.task_id,
        'server_plan_text': '# 任意方案\n\n完整正文，禁止改写。'})
    native.stage(r,q,[(call('plan_ecommerce_images', {}, 'native-call'),result,False,'ready')])
    return r,p,h,q


async def test_native_receipt_is_complete_but_publication_waits_for_commit():
    r,p,h,q = staged()
    assert read(r,q,blocks=[]).state == 'complete'
    assert read(r,q,blocks=[]).publication == 'pending'
    blocks=[];sink=CollectingExecutionSink();totals=StreamTotals();saved=[]
    async def commit():
        saved.append(copy.deepcopy(blocks))
        assert not sink.blocks
        assert blocks[-1]['content_incomplete'] is False
        assert r.checkpoint_base[native.KEY]['phase'] == 'committed'
        await confirmed_commit(r)()
    assert await native.deliver(r,q,blocks,sink,totals,commit=commit)
    assert saved == [blocks] and sink.blocks == blocks
    observed = read(r,q,blocks=blocks)
    assert observed.state == 'complete' and observed.publication == 'committed'
    assert observed.generic['saved_sources'] == [] and not co.catalog(r.task_execution_state)
    assert r.checkpoint_base[native.KEY]['source_call_id'] == 'native-call'
    assert r.checkpoint_base[native.KEY]['plan_revision'] == 3


async def test_failed_commit_restores_unpublished_native_text_then_retries_once():
    r,p,h,q=staged();blocks=[];sink=CollectingExecutionSink();totals=StreamTotals()
    original=copy.deepcopy(r.checkpoint_base[native.KEY])
    async def failure(): raise RuntimeError('before durable save')
    with pytest.raises(RuntimeError,match='durable'):
        await native.deliver(r,q,blocks,sink,totals,commit=failure)
    assert blocks == [] and sink.blocks == [] and totals.text == ''
    assert r.checkpoint_base[native.KEY] == original
    await native.deliver(r,q,blocks,sink,totals,commit=confirmed_commit(r))
    assert len(blocks) == 1 and totals.text == original['text']


async def test_committed_text_replays_same_delivery_id_after_publication_failure():
    r,p,h,q=staged();blocks=[];totals=StreamTotals()
    class Disconnected(CollectingExecutionSink):
        async def on_block(self, block): raise RuntimeError('socket closed')
    with pytest.raises(RuntimeError,match='socket'):
        await native.deliver(r,q,blocks,Disconnected(),totals,commit=confirmed_commit(r))
    original=copy.deepcopy(blocks)
    sink=CollectingExecutionSink()
    await native.deliver(r,q,blocks,sink,totals,commit=confirmed_commit(r))
    assert blocks == original == sink.blocks
    assert totals.text == original[0]['text']


async def test_legacy_native_record_promotes_formal_identity_without_copying_text():
    r,p,h,q=staged();value=r.checkpoint_base[native.KEY]
    value.pop('source_call_id');value.pop('plan_revision');value['phase']='committed'
    blocks=[{'type':'text','text':value['text'],'content_delivery_final':True}]
    await native.deliver(r,q,blocks,CollectingExecutionSink(),StreamTotals(),commit=confirmed_commit(r))
    assert len(blocks)==1 and blocks[0]['content_delivery_id']
    assert blocks[0]['content_incomplete'] is False


def test_conflicting_native_sources_remain_unconfirmed_without_overwrite():
    r,p,h,q=staged();original=copy.deepcopy(r.checkpoint_base[native.KEY])
    other=AgentResult('ready',metadata={'status':'ready','plan_id':str(uuid4()),
        'server_plan_owner_task_id':q.task_id,'server_plan_text':'不同计划'})
    native.stage(r,q,[(call('plan_ecommerce_images',{},'second'),other,False,'ready')])
    assert read(r,q).state=='unconfirmed'
    assert r.checkpoint_base[native.KEY]['text']==original['text']


@pytest.mark.parametrize('execution',[False,True])
def test_model_save_examples_match_execution_intent_and_native_parser(execution):
    tool,=content_tools.model_tools([co.save_schema(None)],writing_new=True,
                                   execution_requested=execution)
    schema=tool['function']['parameters'];examples=schema['examples']
    assert {e['delivery_complete'] for e in examples}=={True,False}
    for example in examples:
        assert example['continue_execution'] is execution
        Draft202012Validator(schema).validate(example)
        assert co.SaveContent.model_validate(example).continue_execution is execution
    old=co.SaveContent.model_validate({'text':'旧调用仍兼容'})
    assert old.delivery_complete is True and old.continue_execution is False


@pytest.mark.parametrize('version',[0,1])
async def test_persisted_result_recovery_preserves_text_or_stops_without_model_rewrite(monkeypatch,version):
    from core.config import get_settings
    from services.tool_invocation_store import serialize_tool_result,deserialize_tool_result
    r,p,h,q=case();q=semantic_request(q,'write')
    monkeypatch.setattr(get_settings(),'tool_result_payload_write_version',version)
    raw=AgentResult('方案已保存',metadata={'status':'ready','plan_id':'original',
        'server_plan_owner_task_id':q.task_id,'server_plan_text':'完整原文'},
        emit_payloads=[{'kind':'ecom_plan','status':'ready','plan_id':'original','revision':1}])
    from services.tools.result import ToolResult
    from services.tools.policy import ToolCall, ToolDecision
    wrapped=ToolResult.wrap(raw,call=ToolCall('recovered','plan_ecommerce_images',{}),
        context=p.execution_context,decision=ToolDecision('allow','test','low','read',False,False,('none',),'none'))
    restored=deserialize_tool_result(serialize_tool_result(wrapped))
    native.stage(r,q,[(call('plan_ecommerce_images',{},'recovered'),restored,False,'ready')])
    # The explicit legacy writer drops metadata; no guessed text or new copy.
    if version==1:
        assert read(r,q).state=='complete'
    else:
        assert read(r,q).state=='unconfirmed'
        from services.task_execution.text_delivery import check
        feedback=check(r,q,{'purpose':'explanation'})
        assert feedback['recovery']['tool']=='respond_without_execution'
        assert '重新创作' in feedback['message'] and 'save_task_text' not in feedback['message']
        with pytest.raises(TaskError,match='SOURCE_UNCONFIRMED'):
            await native.deliver(r,q,[],CollectingExecutionSink(),StreamTotals())
    h._execute_tool_calls.assert_not_awaited()


@pytest.mark.parametrize('intent,context,execute',[
    ('write',{},False),
    ('write_then_submit_images',{},True),
    ('write',{'deliveries':['code_execute']},True),
])
async def test_actual_model_adapter_receives_consistent_save_examples(intent,context,execute):
    from tests.test_content_objects import run_content_loop
    r,p,h,q=case();q=semantic_request(q,intent,**context)
    seen=[]
    class Captured(Exception): pass
    async def stream(**kwargs):
        schema=next(t['function']['parameters'] for t in kwargs['tools']
                    if t['function']['name']==co.SAVE)
        seen.append(schema)
        for example in schema['examples']:
            Draft202012Validator(schema).validate(example)
            assert example['continue_execution'] is execute
            assert co.SaveContent.model_validate(example)
        assert (schema['properties']['continue_execution'].get('const') is False)==(not execute)
        raise Captured()
        yield
    with pytest.raises(Captured):
        await run_content_loop(r,p,h,q,stream)
    assert len(seen)==1
    h._execute_tool_calls.assert_not_awaited()


async def test_generic_open_or_unconfirmed_is_not_hidden_by_native_complete():
    from tests.test_delivery_finish import open_case
    from services.task_execution import content_delivery
    r,p,h,q,blocks=await open_case()
    source,_,_,_=staged()
    value=copy.deepcopy(source.checkpoint_base[native.KEY])
    value.update(owner_task_id=q.task_id,input_revision=native.input_revision(r,q))
    r.checkpoint_base[native.KEY]=value
    assert read(r,q).state=='open'
    r.checkpoint_base[content_delivery.KEY]['delivery_complete']=True
    assert read(r,q).state=='unconfirmed' and read(r,q).native_unconfirmed
    r.checkpoint_base[content_delivery.KEY]['phase']='proposed'
    assert read(r,q).state=='unconfirmed'


async def test_unconfirmed_save_outcome_cannot_publish_native_success():
    r,p,h,q=staged(callback=AsyncMock(return_value={'outcome':'not_saved'}))
    blocks=[];sink=CollectingExecutionSink()
    with pytest.raises(RuntimeError):
        await native.deliver(r,q,blocks,sink,StreamTotals(),commit=confirmed_commit(r))
    assert not blocks and not sink.blocks and r.checkpoint_base[native.KEY]['phase']=='pending'


async def test_new_input_during_native_commit_cannot_inherit_old_completion():
    import hashlib
    from uuid import UUID
    from services.task_execution.user_changes import UserChanges, UserChange
    r,p,h,q=staged();blocks=[];sink=CollectingExecutionSink()
    async def commit():
        await confirmed_commit(r)()
        message='增加一个方案，先不要生成图片。'
        r.task_user_changes=UserChanges(root_task_id=r.task_bootstrap.task_id,items=(
            UserChange(event_id=uuid4(),owner_task_id=UUID(r.task_id),message=message,
                message_sha256=hashlib.sha256(message.encode()).hexdigest()),))
    await native.deliver(r,q,blocks,sink,StreamTotals(),commit=commit)
    assert read(r,q,blocks=blocks).state=='missing'
    assert blocks==sink.blocks and blocks[0]['content_incomplete'] is False
    assert r.checkpoint_base[native.KEY]['phase']=='committed'


async def test_preview_cannot_prove_native_publication_but_can_promote_in_place():
    r,p,h,q=staged();value=r.checkpoint_base[native.KEY];value['phase']='committed'
    preview={'type':'text','text':value['text'],'content_delivery_id':native._delivery_id(value),
             'content_incomplete':True,'content_delivery_final':True}
    blocks=[preview]
    assert read(r,q,blocks=blocks).publication=='pending'
    await native.deliver(r,q,blocks,CollectingExecutionSink(),StreamTotals(),commit=confirmed_commit(r))
    assert len(blocks)==1 and read(r,q,blocks=blocks).publication=='committed'
