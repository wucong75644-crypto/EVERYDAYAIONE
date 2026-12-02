"""Native formal publication uses the existing fenced checkpoint transaction."""
import copy

import pytest
from services.conversation_commands import SafePoint
from services.handlers.chat import native_plan_delivery as native
from services.handlers.chat.execution_engine import _build_replay_context
from services.handlers.chat.execution_sink import CollectingExecutionSink
from services.handlers.chat.stream_session import StreamTotals
from services.task_execution.contracts import TaskState
from tests.test_delivery_finish_postgres import (
    seeded, loaded, content_db, dispatch_db, controls_db, followup_db,
    continuation_db, native_result_db, children_db, operation_db, task_db,
    composition_db, ecom_db, isolated_db,
)
from tests.test_text_delivery_evidence import staged, confirmed_commit


@pytest.mark.asyncio
async def test_native_original_sql_commit_precedes_publication_and_replays_identity(content_db):
    f,_,r,p,h,q,blocks=await seeded(content_db,request_context=True)
    # Seed only the native source identity: plan-row authorization remains the
    # planner's responsibility, not a claim made by this checkpoint test.
    other,_,_,other_q=staged()
    value=copy.deepcopy(other.checkpoint_base[native.KEY])
    value.update(owner_task_id=q.task_id,input_revision=native.input_revision(r,q))
    r.checkpoint_base[native.KEY]=value
    async def commit():
        await r.safe_point(SafePoint.AFTER_TOOL,replay_payload=_build_replay_context(
            p.messages,blocks,0,next_model_round=1))
    published=[]
    class CheckedSink(CollectingExecutionSink):
        async def on_block(self,block):
            published.append(copy.deepcopy(block))
            cp=loaded(f)
            assert cp[native.KEY]['phase']=='committed'
            assert block in cp['content_blocks']
            await super().on_block(block)
    sink=CheckedSink()
    await native.deliver(r,q,blocks,sink,StreamTotals(),commit=commit)
    cp=loaded(f);formal=copy.deepcopy(blocks[-1])
    assert formal['content_delivery_id'] and formal['content_incomplete'] is False
    assert cp[native.KEY]['plan_revision']==3
    r.checkpoint_base=copy.deepcopy(cp)
    r.task_execution_state=TaskState.model_validate(cp['_task_execution'])
    blocks[:]=copy.deepcopy(cp['content_blocks'])
    await native.deliver(r,q,blocks,sink,StreamTotals(),commit=commit)
    assert len([b for b in blocks if b.get('content_delivery_id')==formal['content_delivery_id']])==1
    assert published==[formal,formal]  # Reconnect sends the same stable identity.
    assert sink.blocks==[formal]  # The collecting sink also upserts this identity.


@pytest.mark.asyncio
@pytest.mark.parametrize('failure',['before_sql','lost_reply'])
async def test_native_sql_failure_never_publishes_and_recovery_uses_original_identity(content_db,failure):
    f,_,r,p,h,q,blocks=await seeded(content_db,request_context=True)
    other,_,_,_=staged()
    value=copy.deepcopy(other.checkpoint_base[native.KEY])
    value.update(owner_task_id=q.task_id,input_revision=native.input_revision(r,q))
    r.checkpoint_base[native.KEY]=value
    initial=copy.deepcopy(blocks)
    original_callback=r._replay_checkpoint_callback
    if failure=='lost_reply':
        async def lose_sql_reply(point,payload):
            await original_callback(point,payload)
            raise RuntimeError('SQL reply lost')
        r._replay_checkpoint_callback=lose_sql_reply
    async def commit():
        if failure=='before_sql': raise RuntimeError('before SQL')
        await r.safe_point(SafePoint.AFTER_TOOL,replay_payload=_build_replay_context(
            p.messages,blocks,0,next_model_round=1))
        raise RuntimeError('SQL reply lost')
    sink=CollectingExecutionSink()
    with pytest.raises(RuntimeError):
        await native.deliver(r,q,blocks,sink,StreamTotals(),commit=commit)
    assert not sink.blocks
    if failure=='before_sql':
        assert blocks==initial and native.KEY not in loaded(f)
        assert r.checkpoint_base[native.KEY]['phase']=='pending'
    else:
        cp=loaded(f)
        assert cp[native.KEY]['phase']=='committed'
        assert cp['content_blocks'][-1]['content_incomplete'] is False
        r.checkpoint_base=copy.deepcopy(cp)
        r._replay_checkpoint_callback=original_callback
        blocks[:]=copy.deepcopy(cp['content_blocks'])
        await native.deliver(r,q,blocks,sink,StreamTotals(),commit=confirmed_commit(r))
        assert len([b for b in blocks if b.get('content_delivery_id')])==1
        assert sink.blocks==[cp['content_blocks'][-1]]
