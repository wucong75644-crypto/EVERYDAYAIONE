"""Actor checkpoints, real tools and scoped SQL. No provider or remote kernel."""
import asyncio
import copy
import hashlib
from itertools import permutations
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import psycopg
import pytest
from psycopg.types.json import Jsonb

from core.config import get_settings
from core.db_scope import DatabaseAccessKind, DatabaseScope, ScopedDatabaseClient
from core.local_db import AsyncLocalDBClient, LocalDBClient
from services.adapters.types import StreamChunk, ToolCallDelta
from services.agent.web_search.contracts import SearchResponse
from services.conversation_commands import SafePoint
from services.file_executor import FileExecutor
from services.handlers.chat import execution_engine as engine
from services.handlers.image_handler import ImageHandler
from services.task_execution import content_objects as co, direct_loop, user_changes
from services.task_execution.contracts import TaskState
from services.task_execution.operation_store import TaskOperationStore
from services.task_execution.pending_batch import pending_calls
from services.tool_invocation_store import DatabaseToolInvocationStore
from services.tools import build_legacy_catalog
from services.tools.catalog import build_capability_catalog
from services.tools.model_contracts import offered_argument_error
from services.tools.resource_access import resource_boundary
from tests.test_chat_input_facts import fresh_host
from tests.test_content_objects_postgres import exercise_transfer
from tests.test_managed_read_boundary_postgres import read_db
from tests.test_content_objects_postgres import (content_db, dispatch_db, controls_db,
    followup_db, continuation_db, native_result_db, children_db, operation_db, task_db,
    composition_db, ecom_db, isolated_db)
from tests.test_skill_composition_postgres import seed, connect
from tests.test_tool_production_integration import ChatHarness
from tests.tool_runtime_support import sampled_attempt

ARGUMENTS = {
    'file_search': dict(keyword='合同'), 'web_search': dict(query='合同'),
    'knowledge_discover': dict(query='查找合同'),
    'code_execute': dict(code='print(10+20+30)', description='计算总和'),
    'generate_image': dict(draft=dict(title='湖景', body='湖面波光粼粼，远山倒映在湖中。')),
}
ALL_ARGUMENTS = {**ARGUMENTS, 'file_delete':dict(files=['合同.xlsx'])}
INSTRUCTION = dict(file_delete='删除工作区合同.xlsx',file_search='在工作区查找合同文件', web_search='搜索合同',
                   code_execute='计算10+20+30', knowledge_discover='查找合同知识',
                   generate_image='独立生成一张湖景照片')


async def first_turn(db, monkeypatch, chain, order, point):
    task = seed(db)
    control = getattr(chain,'control',None)
    standalone = order=='standalone'
    cuts = []
    bad_overlay = {}
    life=point.split('-') if point.startswith('life-') else None
    change=point.split('-') if point.startswith('change-') else None
    decision=point.split('-')[-1] if point.startswith('steer-') else None
    timing=point.split('-')[1] if decision else None
    cut_capture=bool(timing and timing.startswith('cut'))
    if cut_capture:timing=timing[3:]
    second_cut=bool(timing and timing.startswith('again'))
    if second_cut: timing=timing[5:]
    read_fence=bool(timing and timing.startswith('fence'))
    if read_fence:timing=timing[5:]
    reading=timing in ('read','front','back')
    mutated=[]
    text = ('先保存原版湖景，再读稿改为新版湖景，同时' if order.startswith('local') else
            '保存第一幕，同时' if order not in ('alone','standalone') else '') + chain.instruction
    parts = [dict(type='text', text=text)]
    if point.startswith('edit_second'):
        parts.extend(chain.upload(task))
    with psycopg.connect(db) as c:
        c.execute('UPDATE messages SET content=%s WHERE id=%s', (Jsonb(parts), task['message']))
    with connect(task) as c:
        catalog = c.execute('SELECT read_agent_request_context(%s,%s)',
                            (task['task'], task['token'])).fetchone()[0]
    catalog['image_reference_version'] = 1
    local = order.startswith('local')
    sent = []
    active = None
    async def model(**kwargs):
        print('SAMPLE', len(sent),len(cuts))
        attempt = sampled_attempt(kwargs['tools'], kwargs.get('tool_choice'))
        if life and life[2]=='3' and sent:
            assert 'revise_pending_call' not in [t['function']['name'] for t in kwargs['tools']]
        if reading and (getattr(chain,'decided',False) or decision=='plain' and len(sent)>1):
            yield StreamChunk(attempt_context=attempt,content='结束。',finish_reason='stop')
            return
        if reading and mutated:
            chain.decided=True
            assert '更新安排' in str(kwargs['messages'])
            params={x['function']['name']:x['function']['parameters'] for x in kwargs['tools']}
            current=params['read_conversation_text']['properties']['content_source']['properties']['content_ref']['enum'][0]
            ids=params['revise_pending_call']['properties']['proposal']['enum']
            batch=[]
            offered=next(t['function'] for t in kwargs['tools'] if t['function']['name']=='revise_pending_call')
            entries=json.loads(offered['description'].split('以下为数据：',1)[1])
            tokens={x['tool']:x['proposal'] for x in entries}
            assert len(entries)==len(tokens)==len(sent)-1 and set(tokens.values())==set(ids)
            for name,prior in sent[1:]:
                token=tokens[name]
                data=copy.deepcopy(prior)
                if 'content_source' in data:
                    assert data['content_source']['content_ref']!=current
                    data['content_source']['content_ref']=current
                if decision=='fresh':
                    batch.append((name,data))
                else:
                    args=dict(proposal=token,action=decision if 'content_source' in data else 'keep')
                    if args['action']=='modify':args['changes']=data
                    batch.append(('revise_pending_call',args))
            for name,args in batch:
                assert not offered_argument_error(name,args,params[name])
            yield StreamChunk(attempt_context=attempt,finish_reason='tool_calls',tool_calls=[
                ToolCallDelta(index=i,id=f'decision-{i}',name=n,arguments_delta=json.dumps(a))
                for i,(n,a) in enumerate(batch)])
            return
        if not reading and decision and sent and not getattr(chain,'decided',False):
            chain.decided=True
            functions={t['function']['name']:t['function'] for t in kwargs['tools']}
            if timing in ('tamper','revoke'):
                assert 'revise_pending_call' not in functions
                yield StreamChunk(attempt_context=attempt, content='停止。',finish_reason='stop')
                return
            spec=functions['revise_pending_call']
            assert '更新安排' in str(kwargs['messages'])
            ids=spec['parameters']['properties']['proposal']['enum']
            assert len(ids)==len(sent)-int(order in ('first','last') and timing in ('before','saved'))
            if timing in ('repeat','stale'):
                if len(mutated)==1:
                    chain.prior_token=ids[0]
                    chain.decided=False
                else:
                    assert ids[0]!=chain.prior_token
                    if timing=='stale':
                        ids=[chain.prior_token]
            batch=[]
            for token,mode in zip(ids,decision.split('_')):
                if mode in ('omit','duplicate'): continue
                args=dict(proposal=token,action=mode)
                if mode=='modify':
                    args['changes']={'files':['附件.xlsx']} if chain.name=='file_delete' else {'keyword':'合同.xlsx'}
                assert bool(offered_argument_error('revise_pending_call',args,spec['parameters']))==(timing=='stale' and len(mutated)==2)
                batch.append(('revise_pending_call',args))
            if decision.endswith('_add'):batch.append(('file_search',dict(keyword='合同')))
            if decision=='duplicate': batch=[('revise_pending_call',dict(proposal=ids[0],action=m)) for m in ('keep','cancel')]
            if batch:
                yield StreamChunk(attempt_context=attempt,finish_reason='tool_calls',tool_calls=[
                    ToolCallDelta(index=i,id=f'decision-{i}',name=n,arguments_delta=json.dumps(a))
                    for i,(n,a) in enumerate(batch)])
                return
        if len(sent) >= (3 if local else 1):
            yield StreamChunk(attempt_context=attempt, content='结束。', finish_reason='stop')
            return
        definitions = {t['function']['name']: t['function']['parameters'] for t in kwargs['tools']}
        batch = list(chain.batch)
        if point.startswith('edit_second'):
            from services.task_execution.image_reference_catalog import for_runtime
            handles = for_runtime(active).candidates
            assert len(handles) == 4
            material = dict(reference=dict(image_ref=handles[1]['image_ref']), role='编辑底图', usage='input')
            batch[0] = ('generate_image', dict(draft=dict(title='修改背景', body='只改背景为蓝色',
                                                          materials=[material])))
        if control:
            ctl, idx, invalid = control
            args={'list_conversation_images':dict(limit=2),'read_conversation_text':dict(message_id=task['message']),
                  'find_available_tools':dict(query='合同')}[ctl]
            if invalid: args={'bad': True}
            batch.insert(idx,(ctl,args))
        if local and not sent:
            batch = [(co.SAVE,dict(text='原版湖景。',continue_execution=True))]
        elif local:
            ref=definitions['read_conversation_text']['properties']['content_source']['properties']['content_ref']['enum'][0]
            base=dict(content_ref=ref, revision=1, item_index=1)
            if len(sent)==1:
                batch=[('read_conversation_text',dict(content_source=base))]
                if reading and timing!='read':
                    batch.insert(int(timing=='front'),chain.batch[0])
            else:
                row=co.catalog(active.task_execution_state)[0]
                item=co.load(active.task_execution_state,dict(artifact_id=row['artifact_id'],item_index=1))[2]
                batch.insert(int(order.endswith('last')),(co.SAVE,dict(base=base,updates=[dict(item_index=1,
                    block_ops=[dict(op='replace',block_id=item.blocks[0].id,text='新版湖景。',purpose='input')])])))
        elif order not in ('alone','standalone'):
            batch.insert(int(order == 'last'), (co.SAVE, dict(text='第一幕，湖面波光粼粼，远山倒映在湖中。')))
        for name, args in batch:
            assert bool(offered_argument_error(name,args,definitions[name])) == bool(control and control[0]==name and control[-1])
            print('OFFER',name,hashlib.sha256(json.dumps(definitions[name],sort_keys=True).encode()).hexdigest(),
                  hashlib.sha256(json.dumps(args,sort_keys=True).encode()).hexdigest())
        sent.extend(batch)
        yield StreamChunk(attempt_context=attempt, finish_reason='tool_calls', tool_calls=[
            ToolCallDelta(index=i, id=f'call-{len(sent)}-{i}', name=n, arguments_delta=json.dumps(a))
            for i, (n, a) in enumerate(batch)])

    async def run(saved=None,task=task):
        nonlocal active
        r,p,h,q,_ = fresh_host(text)
        active = r
        r.task_id,r.turn_id,r.conversation_id = task['task'],task['turn'],task['conv']
        r.task_bootstrap = replace(r.task_bootstrap, task_id=UUID(task['task']), conversation_id=UUID(task['conv']),
            actor_user_id=UUID(task['user']), input_message_id=UUID(task['message']),
            execution_identity=r.task_bootstrap.execution_identity.model_copy(update={'workspace_owner_id':task['user']}))
        r.checkpoint_base = saved or {'_request_context_v1':catalog}
        await chain.attach(r,task)
        q = replace(q, user_id=task['user'], conversation_id=task['conv'], task_id=task['task'],
            context_anchor=SimpleNamespace(input_message_id=task['message'],base_revision=catalog['context_revision']),
            replay_context=saved)
        if point.startswith('edit_second'):
            from schemas.message import ImagePart
            q = replace(q, content=[*q.content, *(ImagePart(**part) for part in parts[1:])])
        ctx = replace(p.execution_context, actor_user_id=task['user'], workspace_owner_id=task['user'],
            conversation_id=task['conv'], task_id=task['task'], confirmation_available=True, permission_mode='auto')
        p.execution_context = replace(ctx, resource_access=resource_boundary(ctx).as_dict(),
            feature_flags={**ctx.feature_flags,'chat_image_async_enabled':True,'knowledge_auto_discovery':True,'sandbox_enabled':True,'file_workspace_enabled':True})
        for name,_ in chain.batch:
            if not any(t['function']['name']==name for t in p.core_tools):
                p.core_tools.append(build_legacy_catalog().require(name).to_schema())
        if saved:
            if '_task_execution' in saved:
                r.task_execution_state = TaskState.model_validate(saved['_task_execution'])
                r.committed_task_execution_revision = r.task_execution_state.revision
            r.task_user_changes = user_changes.restore(saved, root_task_id=task['task'], owner_task_id=task['task'])
            if r.task_user_changes:
                r._steer_messages.extend(i.message for i in r.task_user_changes.items if not i.delivered)
            direct_loop.restore_plan(r,saved)
            if life and life[2]=='1':
                p.execution_context=replace(p.execution_context,authorized_tool_names=frozenset())
            if point=='narrow':
                from services.tools.resource_access import ResourceAccessBoundary,ResourceRule
                p.execution_context=replace(p.execution_context,resource_access=ResourceAccessBoundary(
                    (ResourceRule(('read',),paths=('合同.xlsx',)),),'selection',True).as_dict())
            p.messages = copy.deepcopy(saved['messages'])
            if point.startswith('fault') and len(cuts)==1:
                key=point.split('-')[1]
                if bad_overlay: saved["_inline_media_action"]=bad_overlay
                rec=saved['_inline_media_action']
                if key=='1':rec.pop('native_sha256',None)
                if key=='2':rec['owner_task_id']=str(UUID(int=0))
                if key=='3':
                    state=r.task_execution_state
                    r.task_execution_state=state.model_copy(update={'artifacts':tuple(a for a in state.artifacts if 'image.direct.recipe' not in a.validations)})
                if key=='4':rec['native_sha256']='0'*64
                if key=='5':saved.pop('_inline_media_action')
            if point=='missing_record':
                del r.checkpoint_base['_inline_media_action']
            if point in ('bad_digest','prepared_bad_digest'):
                r.checkpoint_base['_inline_media_action']['native_sha256']='0'*64
            if point=='no_proof':
                del r.checkpoint_base['_chat_content_tools']['proposal_digests']
            if point == 'hidden':
                p.core_tools = [t for t in p.core_tools if t['function']['name'] != chain.name]
            if point=='prepared_revoked':
                p.execution_context=replace(p.execution_context,authorized_tool_names=frozenset({'file_search','code_execute'}))
            if point == 'revoked':
                p.execution_context = replace(p.execution_context,authorized_tool_names=frozenset())
            if point == 'explicit':
                p.execution_context = replace(p.execution_context,authorized_tool_names=frozenset({chain.name}))
            if point == 'disabled':
                monkeypatch.setattr(get_settings(),'chat_image_async_enabled',False)
                p.execution_context = replace(p.execution_context,feature_flags={**p.execution_context.feature_flags,'chat_image_async_enabled':False})
        def alter():
            if mutated: return
            mutated.append(point)
            action=int(change[2])
            if action==0:
                r.checkpoint_base['_chat_content_tools'].pop('proposal_digests')
            elif action==1:
                for m in p.messages:
                    for tc in m.get('tool_calls',[]):
                        if tc['function']['name']==chain.name:
                            tc['function']['arguments']=json.dumps(dict(
                                file_search=dict(keyword='另一个合同'),
                                code_execute=dict(code='print(1)',description='另算'),
                                generate_image=dict(draft=dict(title='另一幅',body='重新绘制一片红树林。')))[chain.name])
            elif action==2:
                p.execution_context=replace(p.execution_context,actor_user_id=str(UUID(int=0)),workspace_owner_id=str(UUID(int=0)))
            elif action==3:
                p.execution_context=replace(p.execution_context,authorized_tool_names=frozenset())
            elif action==4:
                proof=r.checkpoint_base['_chat_content_tools']['offered_digests']
                for key in proof: proof[key]='0'*64
            elif action==6:
                from services.tools import catalog
                from services.tools.spec import thaw
                proof=copy.deepcopy(r.checkpoint_base['_chat_content_tools']['proposal_digests'])
                def require_selector(schema):
                    schema.setdefault('properties',{})['selector_v2']={'type':'string'}
                    schema['required']=[*schema.get('required',[]),'selector_v2']
                def narrow(spec):
                    if spec.name!=chain.name:
                        return spec
                    schema=thaw(spec.schema)
                    require_selector(schema['function']['parameters'])
                    legacy=thaw(spec.legacy_validation_schema)
                    if legacy is not None:
                        require_selector(legacy)
                    return replace(spec,schema=schema,legacy_validation_schema=legacy)
                specs=tuple(map(narrow,catalog.build_specs()))
                monkeypatch.setattr(catalog,'build_specs',lambda:specs)
                actual=build_legacy_catalog().require(chain.name).to_schema()['function']['parameters']
                assert offered_argument_error(chain.name,chain.arguments,actual)
                assert proof and proof==r.checkpoint_base['_chat_content_tools']['proposal_digests']
                print('LIVE SCHEMA',point,order,chain.name,actual['required'])
            else:
                from tests.test_task_execution_user_changes_postgres import capture,steer
                with connect(task) as c:
                    box=capture(c,task,steer(c,task,'现在先暂停，保持等待。'))['inbox']
                r.task_user_changes=user_changes.restore({'_task_user_changes':box},root_task_id=task['task'],owner_task_id=task['task'])
                r._steer_messages.extend(i.message for i in r.task_user_changes.items if not i.delivered)
            print('CHANGE',point,chain.name)

        if change and saved: alter()
        async def checkpoint(where,body):
            return await asyncio.to_thread(save_point,where,body)
        def save_point(where,body):
            with connect(task) as c:
                if life: c.execute("SET LOCAL lock_timeout = '4s'")
                if '_task_execution' not in body:
                    result=c.execute('SELECT save_generation_checkpoint(%s,%s,%s,%s)',(
                        task['task'],task['token'],where.value,Jsonb({**body,'safe_point':where.value}))).fetchone()[0]
                if (order=='first' and chain.name=='generate_image' and where==SafePoint.BEFORE_TOOL
                        and body.get('_inline_media_action') and len(body['_task_execution']['artifacts'])==3):
                    old=c.execute('SELECT state FROM agent_task_states WHERE owner_task_id=%s',(task['task'],)).fetchone()[0]
                    if len(old['artifacts'])==1:
                        check_extension(c,old,body['_task_execution'])
                if '_task_execution' in body:
                    if body.get('_inline_media_action') and not cuts and where==SafePoint.BEFORE_TOOL:
                        if point.startswith('db-'):
                            probe_transition(c,task,body,where,int(point[3:]))
                            cuts.append('checked')
                        if point.startswith('fault-3'):
                            bad_overlay.update(body["_inline_media_action"])
                            body=bound_only(body)
                    result = c.execute('SELECT save_agent_task_checkpoint(%s,%s,%s,%s,%s)',(
                        task['task'],task['token'],where.value,Jsonb(body),body['_task_execution_expected_revision'])).fetchone()[0]
            if '_task_execution' in body and result['outcome']!='saved':
                assert point=='race-rotate' and result['outcome'] in ('ownership_lost','lease_lost','lost','stale')
                raise asyncio.CancelledError
            if where==SafePoint.BEFORE_TOOL:
                print('WINDOW',body.get('_request_context_v1',{}).get('context_revision'),
                      body.get('_task_execution',{}).get('revision'),body.get('_chat_content_tools',{}).get('proposal_digests'))
            if life:
                if (not saved and where==SafePoint.BEFORE_TOOL and life[1]=='0'
                        and any(tc['name']==chain.name for tc in pending_calls(body.get('messages',[]))[0])
                        and (chain.name!='generate_image' or body.get('_inline_media_action'))):
                    raise asyncio.CancelledError
                return result
            if change:
                if (where==SafePoint.BEFORE_TOOL and not mutated
                        and any(tc['name']==chain.name for tc in pending_calls(body.get('messages',[]))[0])
                        and (chain.name!='generate_image' or body.get('_inline_media_action'))):
                    if change[1]=='1':raise asyncio.CancelledError
                return result
            if standalone or point.startswith('fault'):
                pending=pending_calls(body.get('messages',[]))[0]
                if where==SafePoint.BEFORE_TOOL and pending:
                    if control:
                        match=any(v['name']==control[0] for v in pending)==(point=='declaration')
                    else: match=standalone or bool(body.get('_inline_media_action')) or bool(cuts) or bool(bad_overlay)
                    if not decision and match and len(cuts)<restarts:
                        cuts.append(where.value)
                        print('CUT',cuts,[v['name'] for v in pending])
                        raise asyncio.CancelledError
                return result
            cut = (where==SafePoint.BEFORE_TOOL and body.get('_inline_media_action') if order=='alone' or point.startswith('prepared')
                   else where==SafePoint.AFTER_TOOL)
            if not decision and not saved and not point.startswith('db-') and point not in ('direct','reserved') and cut and any(tc['name']==chain.name for tc in pending_calls(body['messages'])[0]):
                raise asyncio.CancelledError
            return result
        async def dispatch(calls,*a,**kw):
            return await chain.execute(r,task,calls,*a,**kw)
        if decision:
            original_safe=r.safe_point
            async def interject(where,*args,**kwargs):
                result=await original_safe(where,*args,**kwargs)
                if where==SafePoint.BEFORE_MODEL and mutated and (timing in ('restart','twice') and len(cuts)<restarts or second_cut and not cuts):
                    cuts.append(where.value)
                    raise asyncio.CancelledError
                if where==SafePoint.BEFORE_MODEL and mutated and not getattr(chain,'decided',False):
                    if timing=='tamper':
                        next(iter(r.checkpoint_base['_withdrawn_proposals'].values()))['row']['args']['keyword']='不允许替换'
                    if timing=='revoke':
                        p.execution_context=replace(p.execution_context,authorized_tool_names=frozenset())
                if reading:
                    ready=decision!='plain' and where==(SafePoint.BEFORE_TOOL if read_fence else SafePoint.AFTER_MODEL) and len(sent)>1
                elif timing=='saved':
                    ready=where==SafePoint.AFTER_TOOL and bool(r.checkpoint_base.get('_task_execution',{}).get('results'))
                elif timing=='prepared':
                    ready=where==SafePoint.BEFORE_TOOL and bool(r.checkpoint_base.get('_inline_media_action'))
                else:
                    ready=where==(SafePoint.BEFORE_TOOL if timing=='before' else SafePoint.AFTER_MODEL)
                if ready and len(mutated)<(2 if timing in ('repeat','stale') else 1):
                    from tests.test_task_execution_user_changes_postgres import capture,steer
                    with connect(task) as c:
                        box=capture(c,task,steer(c,task,'更新安排，按新要求处理。'))['inbox']
                    r.task_user_changes=user_changes.restore({'_task_user_changes':box},root_task_id=task['task'],owner_task_id=task['task'])
                    r._steer_messages.extend(i.message for i in r.task_user_changes.items if not i.delivered)
                    mutated.append(point)
                    if cut_capture:
                        with connect(task) as conn:
                            snap=conn.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',(task['task'],)).fetchone()[0]
                            assert snap['_task_user_changes']['items'][-1]['delivered'] is False
                            assert not conn.execute('SELECT status FROM tool_invocations WHERE task_id=%s',(task['task'],)).fetchall()
                            assert pending_calls(snap['messages'])[0]
                            print('CAPTURED',point,where,order,len(pending_calls(snap['messages'])[0]))
                        raise asyncio.CancelledError
                return result
            r.safe_point=interject
        if change and change[1]!='1':
            original_safe=r.safe_point
            async def gated(where,*args,**kwargs):
                result=await original_safe(where,*args,**kwargs)
                if (where==SafePoint.BEFORE_TOOL and not mutated
                        and any(tc['name']==chain.name for tc in pending_calls(p.messages)[0])
                        and (chain.name!='generate_image' or r.checkpoint_base.get('_inline_media_action'))):
                    if change[1]=='2':
                        gate=asyncio.Event()
                        asyncio.get_running_loop().call_soon(gate.set)
                        await gate.wait()
                    alter()
                return result
            r.safe_point=gated
        r._replay_checkpoint_callback = checkpoint
        h.db, h._actor_runtime = chain.db(task), r
        h._execute_tool_calls.side_effect = dispatch
        p.stream_kwargs = {}
        p.adapter.stream_chat = model
        monkeypatch.setattr(engine,'prepare_chat_stream',AsyncMock(return_value=p))
        if change and change[2]=='2':
            from services.task_execution.contracts import TaskError
            with pytest.raises(TaskError,match='REQUEST_CONTEXT_READ_UNCONFIRMED'):
                await engine.execute_chat(handler=h,request=q,runtime=r)
            chain.verify(task,[],p.messages)
            return
        await engine.execute_chat(handler=h,request=q,runtime=r)
        if point=='stop':
            assert str(p.messages).count('保持等待，暂不执行')==1
        assert not pending_calls(p.messages)[0]
        if control:
            replies=[m for m in p.messages if m.get('role')=='tool']
            reply=next(m for m in replies if m['tool_call_id']==next(x['id'] for m in p.messages for x in m.get('tool_calls',[]) if x['function']['name']==control[0]))
            print('CONTROL',control,str(reply['content'])[:200])
            assert bool(json.loads(reply['content']).get('ok'))!=control[-1]
        if reading:
            recs=[m['content'] for m in p.messages if m.get('role')=='tool'][1:]
            if read_fence:
                assert '原版湖景。' not in str(recs[:2]) and '合同.xlsx' not in str(recs[:2])
                recs=recs[2:]
            read,=[json.loads(m) for m in recs if '合同.xlsx' not in str(m)]
            print('READBACK',point,read.get('code'),'原版湖景。' in str(read))
            assert ('原版湖景。' in str(read) and read.get('ok')) if decision!='cancel' else read.get('code')=='PROPOSAL_CANCELLED'
            assert sum('合同.xlsx' in str(m) for m in recs)==int(timing!='read')
            assert max(v['revision'] for v in co.catalog(r.task_execution_state))==1
            chain.verify(task,[],p.messages)
            return
        assert standalone or order=='alone' or max(v['revision'] for v in co.catalog(r.task_execution_state)) == (2 if local else 1)
        chain.verify(task,[],p.messages)

    saved = None
    restarts=0 if decision or point=='direct' or point.startswith('db-') else 2 if point.endswith('-twice') else 1
    if change: restarts=int(change[1]=='1')
    if decision: restarts=2 if second_cut else 1 if cut_capture else {'restart':1,'twice':2}.get(timing,0)
    for _ in range(restarts):
        with pytest.raises(asyncio.CancelledError):
            await run(saved)
        with connect(task) as c:
            if point=='stop' or life and life[2]=='3':
                from tests.test_task_execution_user_changes_postgres import capture, steer
                capture(c,task,steer(c,task,'保持等待，暂不执行'))
            saved = c.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',(task['task'],)).fetchone()[0]
        if life:
            if life[1]=='4':
                with connect(task) as c:
                    row=c.execute('SELECT tool_call_id,status FROM tool_invocations WHERE task_id=%s',(task['task'],)).fetchone()
                    assert row and row[1]=='running'
                    c.execute("UPDATE tool_invocations SET updated_at=now()-interval '1 hour' WHERE task_id=%s",(task['task'],))
                    c.execute("SELECT mark_stale_tool_invocation_uncertain(%s,%s,%s,%s,1)",(task['task'],task['turn'],row[0],task['token']))
                    assert c.execute('SELECT status FROM tool_invocations WHERE task_id=%s',(task['task'],)).fetchone()[0]=='uncertain'
            print('RESTORING',point,chain.name)
            continue
        if point == 'edit_second_changed':
            chain.second.write_bytes(chain.other.read_bytes())
        elif point == 'edit_second_missing':
            chain.second.rename(chain.second.with_suffix('.moved'))
        if decision or change or standalone or point.startswith('fault'): continue
        assert [tc['name'] for tc in pending_calls(saved['messages'])[0]] == [name for name,_ in chain.batch]
        assert bool(saved['_task_execution']['operations']) == (point=='reserved')
    if point.startswith('race-'):
        from services.task_execution.native_results import ManagedInvocationLifecycle
        from uuid import uuid4
        waiting,release=asyncio.Event(),asyncio.Event()
        tokens=[]
        lookup=ManagedInvocationLifecycle.lookup
        async def empty_lookup(self,*a,**kw):
            result=await lookup(self,*a,**kw)
            assert result is None
            tokens.append(self.handler._actor_execution_token)
            if len(tokens)==1:
                waiting.set()
                await asyncio.wait_for(release.wait(),10)
            else:
                release.set()
            return result
        monkeypatch.setattr(ManagedInvocationLifecycle,'lookup',empty_lookup)
        first=asyncio.create_task(run(copy.deepcopy(saved)))
        await asyncio.wait_for(waiting.wait(),10)
        second=task.copy()
        if point=='race-rotate':
            second['token']=str(uuid4())
            with psycopg.connect(db) as conn:
                assert conn.execute('UPDATE tasks SET execution_token=%s WHERE id=%s AND execution_token=%s',
                    (second['token'],task['task'],task['token'])).rowcount==1
        results=await asyncio.gather(first,run(copy.deepcopy(saved),second),return_exceptions=True)
        print('LEASE',point,order,results)
        assert tokens==[task['token'],second['token']]
        assert None in results
        for err in results:
            assert err is None or isinstance(err,asyncio.CancelledError) or isinstance(err,psycopg.Error) and err.sqlstate in ('40001','40P01')
        if point=='race-rotate':
            assert isinstance(results[0],asyncio.CancelledError) and results[1] is None
        with connect(second) as conn:
            assert conn.execute('SELECT status,execution_token=%s FROM tool_invocations WHERE task_id=%s',
                (second['token'],task['task'])).fetchall()==[('succeeded',True)]
            final=conn.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',(task['task'],)).fetchone()[0]
        assert not pending_calls(final['messages'])[0]
        chain.verify(second,[],final['messages'])
    elif life and life[2]=='2':
        # Two fresh runtimes contend for one fenced invocation. Only a
        # revision/lease conflict may terminate the other contender.
        results=await asyncio.gather(run(copy.deepcopy(saved)),run(copy.deepcopy(saved)),return_exceptions=True)
        print('RACE',results)
        assert results.count(None)>=1
        for result in results:
            if result is not None:
                assert isinstance(result,asyncio.CancelledError) or (isinstance(result,psycopg.Error) and result.sqlstate in ('40001','40P01'))
        chain.verify(task,[],[])
    else:
        await run(saved)
    if change: assert mutated==[point]
    if point.startswith("db-"): assert cuts==["checked"]


@pytest.mark.asyncio
@pytest.mark.parametrize('tool,order,point', [
    *(('generate_image', 'alone', point) for point in ('edit_second', 'edit_second_changed', 'edit_second_missing')),
    ('code_execute','first','narrow'),('generate_image','alone','stop'),
    *((tool,'first','stop') for tool in ARGUMENTS),
    *((tool,'first','reserved') for tool in ('code_execute','generate_image')),
    *((tool,order,point) for tool in ARGUMENTS
       for order in ('first','last','local_first','local_last') for point in ('direct','resume')),
    *(('generate_image','alone',point) for point in ('direct','resume','hidden','revoked','disabled','explicit','missing_record','bad_digest','no_proof')),
    *((tool,'patch'+seq+control,point) for tool in ARGUMENTS for seq in ('sq','qs')
       for control in 'n012' for point in ('direct','after_save')),
    *((tool,'patchsqn',point) for tool in ('code_execute','knowledge_discover','generate_image') for point in ('after_save_hidden','after_save_revoked','after_save_stop')),
    *(('knowledge_discover','patchsqn',point) for point in ('after_save_tamper','after_save_no_proof')),
    *(('mix'+''.join(seq),'first',point) for seq in permutations('gfc')
      for point in ('prepared','prepared_revoked','prepared_bad_digest')),
    *(('mix'+''.join(seq),order,point) for seq in permutations('gfc')
      for order in ('first','patchsqn','patchsq0','patchsq2','patchsq4')
      for point in ('direct','resume' if order=='first' else 'after_save')),
])
async def test_execution_continuity(read_db,monkeypatch,tmp_path,tool,order,point):
    await run_tools(read_db, monkeypatch, tmp_path, tool, order, point)


async def run_tools(read_db,monkeypatch,tmp_path,tool,order,point,*,selected=None,control=None,reverse=False,rejected=None):
    names = selected or ([{'g':'generate_image','c':'code_execute','f':'file_search'}[n]
             for n in tool[3:]] if tool.startswith('mix') else [tool])
    settings = get_settings()
    for flag in ('file_workspace_enabled','sandbox_enabled','chat_inline_image_enabled','chat_image_async_enabled',
                 'knowledge_workspace_enabled','knowledge_default_scope_enabled','knowledge_derivation_enabled'):
        monkeypatch.setattr(settings,flag,True)
    for flag in ('knowledge_workspace_user_ids','knowledge_workspace_org_ids'):
        monkeypatch.setattr(settings,flag,'')
    monkeypatch.setattr(settings,'file_workspace_root',str(tmp_path))
    monkeypatch.setattr('services.handlers.chat_tool_mixin.ws_manager.send_to_task_or_user',AsyncMock())
    entered = []
    reservations = []
    life=point.split('-') if point.startswith('life-') else None
    breaks=[]
    def interrupt(stage):
        if life and life[1]==stage and not breaks:
            breaks.append(stage)
            print('BREAK',stage,tool)
            raise asyncio.CancelledError
    from services.tools.dispatcher import ToolDispatcher
    dispatch=ToolDispatcher.dispatch
    starts=[]
    async def witnessed(self,approved):
        if life and approved.call.name==tool:
            interrupt('1')
            interrupt('4')
        try:
            return await dispatch(self,approved)
        finally:
            if approved.state.handler_started:
                starts.append(approved.call.name)
                print('HANDLER',approved.spec.handler_key,approved.call.call_id,approved.decision.outcome)
    monkeypatch.setattr(ToolDispatcher,'dispatch',witnessed)
    approvals=[]
    if tool=='file_delete':
        from pathlib import Path
        from services.agent.file_delete_mixin import FileDeleteMixin
        from unittest.mock import Mock
        bucket=SimpleNamespace(put_object_from_file=Mock(return_value=SimpleNamespace(etag='local-test')),
            get_object_meta=Mock(return_value=SimpleNamespace(etag='local-test')))
        monkeypatch.setattr('services.oss_service.get_oss_service',lambda:SimpleNamespace(bucket=bucket))
        with psycopg.connect(read_db) as c:
            if not c.execute("SELECT to_regclass('public.agent_task_file_deletions')").fetchone()[0]:
                root=Path(__file__).parents[1]/'migrations'
                for number in (354,111,355,356,359):
                    if number==111: c.execute('SET LOCAL ROLE everydayai')
                    c.execute(next(root.glob(f'{number}_*.sql')).read_text())
                    c.execute('RESET ROLE')

        delete=FileDeleteMixin._file_delete
        async def local_delete(self,*a,**kw):
            entered.append('file_delete')
            interrupt('2')
            return await delete(self,*a,**kw)
        monkeypatch.setattr(FileDeleteMixin,'_file_delete',local_delete)
        from services.handlers.chat_tool_mixin import ChatToolMixin
        async def approve(*args,**kwargs):
            approvals.append(kwargs['tool_call_id'])
            print('APPROVAL',kwargs['tool_call_id'],point)
            return not point.startswith('steer-deny-')
        monkeypatch.setattr(ChatToolMixin,'_wait_for_tool_confirmation',staticmethod(approve))

    begin = TaskOperationStore.begin
    async def observed_begin(store,state,**kwargs):
        write = await begin(store,state,**kwargs)
        reservations.append((kwargs['call'].call_id,write.outcome))
        if point=='reserved' and len(reservations)==1:
            assert write.outcome=='execute'
            raise asyncio.CancelledError
        return write
    monkeypatch.setattr(TaskOperationStore,'begin',observed_begin)
    async def search(*a,**kw):
        entered.append('web_search')
        return SearchResponse(answer='合同检索完成')
    original = FileExecutor.file_search_entries
    async def files(owner,**kw):
        entered.append('file_search')
        interrupt('2')
        return await original(owner,**kw)
    native_accept = ImageHandler.accept_chat_image
    async def accept(owner,executor,args):
        entered.append('generate_image')
        interrupt('2')
        return await native_accept(owner,executor,args)
    async def kernel(conv,code,timeout,*,before_dispatch,response_observer):
        await before_dispatch()
        entered.append('code_execute')
        interrupt('2')
        response_observer(dict(status='ok',code_sha256=hashlib.sha256(code.encode()).hexdigest(),request_id='test'))
        return 'ok','60',[]
    from services.knowledge_workspace.chat import KnowledgeRun
    from contextlib import contextmanager
    class TestKnowledge(KnowledgeRun):
        def introduction(self):
            entered.append('knowledge_discover')
            return super().introduction()
    @contextmanager
    def cursor():
        # Only the knowledge repository is local to this fixture.
        from unittest.mock import MagicMock
        source = MagicMock()
        source.fetchone.return_value = {'id':'contracts'}
        source.fetchall.return_value = []
        yield source
    monkeypatch.setattr(FileExecutor,'file_search_entries',files)
    monkeypatch.setattr('services.agent.web_search.service.search_web',search)
    monkeypatch.setattr('services.handlers.image_handler.ImageHandler.accept_chat_image',accept)
    monkeypatch.setattr('services.handlers.media_delivery.send_pending_media',AsyncMock())
    monkeypatch.setattr('services.sandbox.kernel_manager.get_kernel_manager',
        lambda:SimpleNamespace(get_or_create=AsyncMock(return_value=True),execute=kernel))
    monkeypatch.setattr('services.agent.sandbox_tool_mixin.SandboxToolMixin._record_sandbox_metric',lambda *a,**kw:None)
    dsn = psycopg.conninfo.make_conninfo(read_db,user='everydayai')
    client = LocalDBClient(dsn,min_size=1,max_size=4)
    adb = AsyncLocalDBClient(dsn)
    await adb.open()
    async def attach(runtime,task):
        runtime.task_operation_store = TaskOperationStore(adb,task_id=task['task'],execution_token=task['token'],
            turn_id=task['turn'],registry=build_capability_catalog())
    async def execute(runtime,task,calls,*a,**kw):
        if not calls:
            return []
        await attach(runtime,task)
        db = client  # Default ChatGenerationExecutor starts with an unscoped client.
        h = ChatHarness(db,None)
        h._actor_runtime,h._actor_enabled = runtime,True
        h._actor_execution_token,h._actor_turn_id = task['token'],task['turn']
        h._workspace_user_id = task['user']
        h._actor_invocation_store = DatabaseToolInvocationStore(db)
        h._knowledge_run = TestKnowledge(SimpleNamespace(cursor=cursor),task['message'],{
            'refs':[{'root':{'kind':'container','id':'contracts'}}],
            'roots':[{'title':'合同测试资料'}],'items':[]}) if 'knowledge_discover' in names else None
        root = FileExecutor(str(tmp_path),task['user'],None).workspace_root
        from pathlib import Path
        if not life or not (Path(root)/'合同.xlsx').exists() and not entered:
            assert Path(root).is_relative_to(tmp_path)
            (Path(root)/'合同.xlsx').write_text('合同')
            if point.startswith(('steer-deny-','steer-allow-')):
                (Path(root)/'附件.xlsx').write_text('附件')
        result = await h._execute_tool_calls(calls,*a,**kw)
        if life and result:
            if life[2]=='1' and breaks: assert all(err for _,_,err,_ in result)
            print('RETURN',[(a['name'],err,str(getattr(item,'exception',item)),text[:60]) for a,item,err,text in result])
            if not result[0][2]: interrupt('3')
        for call,_,failed,text in result:
            if not failed and call['name']=='file_search':
                assert '合同.xlsx' in text
            if not failed and call['name']=='knowledge_discover':
                assert '合同测试资料' in text
        print('OUTCOME',tool,order,point,[(str(getattr(r,'exception',None)),failed,str(text)[:90]) for _,r,failed,text in result])
        return result
    def verify(task,expected,messages):
        blocked = point.startswith("change-") or point in ('stop','narrow','after_save_hidden','after_save_revoked','after_save_stop','hidden','revoked','disabled','missing_record','bad_digest','no_proof','after_save_tamper','after_save_no_proof')
        with connect(task) as c:
            ledger = c.execute('SELECT tool_name,status,tool_call_id,args_hash FROM tool_invocations WHERE task_id=%s',(task['task'],)).fetchall()
            rows = [(n,status) for n,status,_,_ in ledger]
            record=c.execute('SELECT root_task_id,state FROM agent_task_states WHERE owner_task_id=%s',(task['task'],)).fetchone()
            root=record[0] if record else None
            snapshot = c.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',(task['task'],)).fetchone()[0]
            print('TRACE',json.dumps(dict(role=c.execute('select current_user').fetchone()[0],
                offers=snapshot.get('_chat_content_tools',{}).get('offered_digests'),task=task['task'],root=str(root),tool=tool,order=order,point=point,
                proposals=snapshot.get('_chat_content_tools',{}).get('proposal_digests'),ledger=ledger,reservations=reservations)))
            operations = record[1]['operations'] if record else []
            children = c.execute("SELECT id::text FROM tasks WHERE request_params#>>'{_media_request_v1,origin,parent_task_id}'=%s",(task['task'],)).fetchall()
            fees = c.execute("SELECT status FROM credit_transactions WHERE task_id=ANY(%s::uuid[])",([task['task'],*[i for i, in children]],)).fetchall()
        print('LEDGER',tool,order,point,len(children),fees)
        print('EVIDENCE', json.dumps(dict(dispatch=starts,handlers=entered,operations=[o['status'] for o in operations],
            children=len(children),fees=fees, receipts=[(m.get('tool_call_id'),hashlib.sha256(str(m.get('content')).encode()).hexdigest()[:12])
            for m in messages if m.get('role')=='tool'])))
        assert sorted(starts)==sorted(entered)

        if tool == 'joint' and rejected == 'generate_image':
            assert sorted(entered) == ['code_execute','file_search']
            assert sorted(rows) == [('code_execute','succeeded'),('file_search','succeeded')]
            assert [op['status'] for op in operations] == ['completed']
            assert not children and not fees
            return
        if rejected:
            expected_names = [n for n in names if n != rejected]
            assert sorted(entered) == sorted(expected_names)
            assert sorted(rows) == sorted((n, 'succeeded') for n in expected_names)
            assert not operations and not children and not fees and not reservations
            return

        if point.startswith(('steer-deny-','steer-allow-')):
            from pathlib import Path
            mode=point.split('-')[-1].split('_')[int(order=='first')]
            target='附件.xlsx' if mode=='modify' else '合同.xlsx'
            root=FileExecutor(str(tmp_path),task['user'],None).workspace_root
            present={item.name for item in Path(root).glob('*.xlsx')}
            approved=point.startswith('steer-allow-') and mode!='cancel'
            print('WRITE',mode,approvals,entered,rows,present)
            assert len(approvals)==int(mode!='cancel')
            assert len(entered)==int(approved) and not children and not fees
            if mode!='cancel':
                assert present==({'合同.xlsx','附件.xlsx'}-({target} if approved else set()))
            assert not pending_calls(messages)[0]
            return
        if point.startswith('steer-'):
            if order.startswith('local'):
                assert entered==([] if point.split('-')[1]=='read' else ['file_search'])
                assert rows==[(name,'succeeded') for name in entered] and not fees and not children
                return
            assert chain.decided
            modes=point.split('-')[-1].split('_')
            proposed=list(names)
            if order in ('first','last'):
                proposed.insert(int(order=='last'),co.SAVE)
                assert record and sum(a['source_call_id'] is not None and 'image.direct.recipe' not in a['validations']
                                      for a in record[1]['artifacts'])==1
            if order in ('first','last') and point.split('-')[1].removeprefix('cut') in ('before','saved'):
                proposed.remove(co.SAVE)
            expected=[name for name,mode in zip(proposed,modes) if mode in ('keep','modify') and name!=co.SAVE]
            if modes[-1]=='add':expected.append('file_search')
            if point.split('-')[1] in ('stale','tamper','revoke'):expected=[]
            if 'modify' in modes:
                assert any(json.loads(call['function']['arguments']).get('keyword')=='合同.xlsx'
                           for msg in messages for call in msg.get('tool_calls',[]))
            ids=[msg['tool_call_id'] for msg in messages if msg.get('role')=='tool']
            assert len(ids)==len(set(ids))
            assert all(key not in ids for entry in snapshot.get('_proposal_decisions',[])
                       for key in entry['original'] if point.startswith('steer-sampled'))
            assert len(children)==expected.count('generate_image') and not fees
            assert sorted(entered)==sorted(expected)
            assert sorted(rows)==sorted((n,'succeeded') for n in expected)
            assert not pending_calls(messages)[0]
            print('STEER',point,entered)
            return
        if life:
            stage,revoked=life[1],life[2]=='1'
            expected=int(stage in ('2','3') or stage=='0' and not revoked)
            print('ORIGINAL',point,tool,entered,rows,[op['status'] for op in operations],children)
            assert entered==[tool]*expected
            assert len(rows)==int(stage!='0' or not revoked)
            if stage=='3' or stage=='0' and not revoked: assert rows[0][1]=='succeeded'
            if stage=='4':assert rows[0][1]=='uncertain'
            assert len(children)==int(tool=='generate_image' and stage in ('0','3') and (stage!='0' or not revoked))
            if revoked: assert '搜索结果 | 共' not in str(messages)
            return
        if point=='reserved':
            assert not children and not fees and not entered
            assert [outcome for _,outcome in reservations].count('execute')==1
            assert len(operations)==len(rows)==1
            assert operations[0]['status'] in ('reserved','uncertain')
            assert rows[0][1] in ('running','uncertain')
            return
        active_names=[] if blocked else list(names)
        if point in ('prepared_revoked','prepared_bad_digest') or (point.startswith('fault') and point.split('-')[1]!='0'):
            active_names.remove('generate_image')
            assert [op['status'] for op in operations]==['completed']
        if point in ('edit_second_changed', 'edit_second_missing'):
            code = 'RESOURCE_NOT_FOUND' if point.endswith('missing') else 'TASK_IMAGE_ORIGINAL_RESOURCE_CHANGED'
            assert sum(code in str(m['content']) for m in messages if m.get('role') == 'tool') == 1
            assert not children and not fees and entered == ['file_search']
            assert rows == [('file_search', 'succeeded')]
            return
        if point == 'edit_second':
            (child,), = children
            with connect(task) as c:
                params, = c.execute('SELECT request_params FROM tasks WHERE id=%s', (child,)).fetchone()
            media = params['_media_request_v1']
            ref, = media['references']
            assert media['prompt'] == '只改背景为蓝色'
            assert (ref['message_id'], ref['content_index']) == (task['message'], 2)
            assert ref['workspace_path'] == 'photo2.png'
            assert ref['content_sha256'] == hashlib.sha256(chain.second.read_bytes()).hexdigest()
            assert any(child in str(m['content']) for m in messages if m.get('role') == 'tool')
        assert sorted(rows)==sorted((n,'succeeded') for n in active_names)
        if 'generate_image' in active_names:
            assert sorted(op['status'] for op in operations)==(['accepted','completed'] if len(names)>1 else ['accepted'])
            assert children==[(next(o for o in operations if o['status']=='accepted')['receipt_ref'].removeprefix('task:'),)]
        else:
            assert not children and not fees
        print('PROOF',tool,order,point,entered,rows,[o['status'] for o in operations],str(messages[-1])[:220])
        assert sorted(entered) == sorted(active_names)
        if blocked:
            assert not rows and not operations
        elif tool=='code_execute':
            assert rows==[(tool,'succeeded')]
            assert [o['status'] for o in operations]==['completed']
        elif tool in ('file_search','web_search','knowledge_discover'):
            assert rows==[(tool,'succeeded')]
    chain=SimpleNamespace(decline_image=tool == "joint" and rejected == "generate_image",control=control,reverse=reverse,cut_transfer=point.endswith('_cut'),name=names[0],arguments=ALL_ARGUMENTS[names[0]],instruction='，'.join(INSTRUCTION[n] for n in names),
        batch=[(n,ALL_ARGUMENTS[n]) for n in names],
        db=lambda t:ScopedDatabaseClient(client,DatabaseScope(t['user'],None,DatabaseAccessKind.RUNTIME)),attach=attach,execute=execute,verify=verify)
    try:
        if point.startswith('edit_second'):
            from PIL import Image
            def upload(task):
                files = FileExecutor(str(tmp_path), task['user'], None)
                for index in range(1, 5):
                    name = f'photo{index}.png'
                    path = files.resolve_safe_path(name)
                    Image.new('RGB', (300 + index, 400), 'navy').save(path)
                    if index == 2:
                        chain.second = path
                    elif index == 3:
                        chain.other = path
                    yield dict(type='image', name=name, workspace_path=name, url='https://local.invalid/' + name)
            monkeypatch.setattr(FileExecutor, 'get_cdn_url', lambda _, path: 'https://local.invalid/' + path)
            monkeypatch.setattr('services.assets.asset_identity.configured_asset_hosts', lambda: frozenset({'local.invalid'}))
            if point != 'edit_second':
                chain.batch.append(('file_search', ARGUMENTS['file_search']))
            chain.upload = upload
            chain.instruction = '只将第二张图片的背景改成蓝色。' + ('同时查找合同。' if len(chain.batch) > 1 else '')
        if order=='retain':
            await exercise_transfer(read_db,monkeypatch,'retain/'+point,read_chain=chain)
            assert entered==['file_search']
        elif order.startswith('transfer:'):
            route=order.split(':',1)[1]
            await exercise_transfer(read_db,monkeypatch,route+'/'+point.removesuffix('_cut'),read_chain=chain)
            expected = [name for name in names if name != rejected]
            assert sorted(entered)==([] if 'rpc' in point or 'conflict' in order or 'ambiguous' in order else sorted(expected))
        elif order.startswith('patch'):
            await exercise_transfer(read_db,monkeypatch,order+'/'+point,read_chain=chain)
        else:
            await first_turn(read_db,monkeypatch,chain,order,point)
    finally:
        await adb.close()
        client.close()


def check_extension(connection, old, new):
    def accepted(value):
        return connection.execute("""SELECT agent_task_direct_records_valid(%s),
            agent_task_direct_extension_valid(%s,%s),agent_task_method_extension_valid(%s,%s,NULL)""",
            tuple(Jsonb(x) for x in (value,old,value,old,value))).fetchone()
    assert accepted(new)==(True,True,True)
    start=len(old['artifacts'])
    assert len(new['artifacts'])==start+2
    swapped=copy.deepcopy(new)
    swapped['artifacts'][start:]=reversed(swapped['artifacts'][start:])
    assert accepted(swapped)==(True,True,True)
    for key, index, field, bad in [
        ('artifacts',0,'sha256','0'*64), ('artifacts',start,'source_call_id','missing'),
        ('artifacts',start+1,'step_id','missing'), ('results',-1,'artifact_ids',[]),
        ('artifacts',start+1,'id',new['artifacts'][0]['id']),
        ('call_bindings',-1,'arguments_sha256','1'*64),
        ('call_bindings',-1,'call_id',new['call_bindings'][0]['call_id']),
    ]:
        changed=copy.deepcopy(new)
        changed[key][index][field]=bad
        assert accepted(changed)[1:]==(False,False), (key,field)
    broken=copy.deepcopy(new)
    broken['artifacts'][-1]['source_call_id']='wrong'
    with pytest.raises(psycopg.Error) as rejected, connection.transaction():
        connection.execute('UPDATE agent_task_states SET state=%s,revision=%s WHERE root_task_id=%s',
            (Jsonb(broken),broken['revision'],old['root_task_id']))
    print('DIRECT CHECK',rejected.value.sqlstate,str(rejected.value).splitlines()[0])
    assert 'TASK_DIRECT_RECORD_INVALID' in str(rejected.value)
    print('SQL extension and reordered suffix accepted, corruptions rejected')


@pytest.mark.asyncio
async def test_migration_round_trip(read_db,monkeypatch):
    from pathlib import Path
    from tests.test_content_objects_postgres import test_window_to_media_orders
    await test_window_to_media_orders(read_db,monkeypatch)
    root=Path(__file__).parents[1]/'migrations'
    migrations=['395_agent_followup_evidence','396_agent_task_call_extensions']
    with psycopg.connect(read_db) as db:
        def snapshot():
            return db.execute("""SELECT proname,proacl,pg_get_functiondef(oid) FROM pg_proc
                WHERE pronamespace='public'::regnamespace AND proname IN
                ('adopt_agent_task_followup','read_agent_content_followup','agent_media_decision_items',
                'agent_task_direct_records_valid','agent_task_direct_extension_valid','agent_task_call_shape',
                'guard_agent_task_user_changes','guard_agent_task_execution_policy','save_agent_task_checkpoint')
                ORDER BY proname""").fetchall()
        def records():
            return [db.execute(f"SELECT count(*),md5(string_agg(to_jsonb(t)::text,'' ORDER BY to_jsonb(t)::text)) FROM {table} t").fetchone()
                    for table in ('tasks','agent_task_states','conversation_turn_checkpoints','tool_invocations','credit_transactions')]
        def guards():
            return db.execute("""SELECT tgname,tgenabled,pg_get_triggerdef(t.oid),proacl,pg_get_functiondef(p.oid)
                FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid
                WHERE tgname IN ('task_evidence_guard','task_image_evidence_guard') ORDER BY tgname""").fetchall()
        def signatures():
            return db.execute('''SELECT oid::regprocedure::text, pronargdefaults, proacl, pg_get_functiondef(oid)
                FROM pg_proc WHERE pronamespace='public'::regnamespace AND proname=ANY(%s)
                ORDER BY proname''', ([f'agent_task_direct_{kind}_valid{suffix}'
                    for kind in ('extension', 'records') for suffix in ('', '_before376', '_before377')]
                    + ['agent_task_call_shape', 'guard_agent_call_evidence'],)).fetchall()
        functions = signatures()
        assert len(functions) == 8 and all(row[1] == 0 for row in functions)
        print('FUNCTIONS', [row[0] for row in functions])
        expected=guards()
        assert len(expected)==2 and all(row[1]=='O' for row in expected)
        contract=snapshot()
        facts=records()
        assert len(contract)==9 and facts[1][0]
        for name in reversed(migrations):
            db.execute((root/'rollback'/f'{name}_rollback.sql').read_text())
        assert len(snapshot())==8 and records()==facts and not guards()
        for name in migrations:
            db.execute((root/f'{name}.sql').read_text())
        assert signatures() == functions
        assert snapshot()==contract and records()==facts and guards()==expected
        print('395+396 rollback/reinstall',facts)


@pytest.mark.asyncio
@pytest.mark.parametrize('case',range(1,211),ids=lambda n:f'sel{n:04}')
async def test_chain(read_db,monkeypatch,tmp_path,case):
    f,w,k,c,g='file_search','web_search','knowledge_discover','code_execute','generate_image'
    control=None
    order='standalone'
    if case<=30:
        group,index=divmod(case-1,3)
        selected=([f],[w],[k],[c],[f,w],[w,f],[f,k],[k,f],[f,c],[c,f])[group]
        point=('direct','cut','cut-twice')[index]
    elif case<=102:
        group,index=divmod(case-31,12)
        selected=list(permutations([g,f,c]))[group]
        order='first'
        point=f'fault-{index%6}'+('-twice' if index>=6 else '')
    else:
        group,index=divmod(case-103,6)
        selected=[(f,w,c)[group//2%3]]
        control=(('list_conversation_images','read_conversation_text','find_available_tools')[group//6],
                 group%2,bool(index%2))
        point=('direct','declaration','partial')[index//2]
    await run_tools(read_db,monkeypatch,tmp_path,'chain',order,point,selected=selected,control=control)


@pytest.mark.asyncio
@pytest.mark.parametrize('case',range(211,385),ids=lambda n:f'sel{n:04}')
async def test_joint_calls(read_db,monkeypatch,tmp_path,case):
    # Supply the user decision only for this transfer fixture. The real
    # proposal, grant lookup, input guard and dispatch still run.
    decision = AsyncMock(return_value=True)
    monkeypatch.setattr('services.task_execution.image_batch.request_confirmation', decision)
    reverse=False
    if case<361:
        group,i=divmod(case-211,25)
        seq=''.join(list(permutations('gqs'))[group])
        control,cut=divmod(i,5)
        scenario='combo'+seq+'0123n'[control]
        selected=['generate_image','file_search','code_execute']
        route='stop:rpc' if cut==4 else 'direct'
    else:
        group,cut=divmod(case-361,3)
        reverse=group>=4
        scenario='tworoot11'+('','','ambiguous','conflict')[group%4]
        selected=['generate_image']
        route='read_other' if group%4==1 else 'direct'
        if group%4>=2 and cut:
            # There can be no commit for these rows. Reboot on either
            # side of the real rejection and verify both owners instead.
            cut=4+cut
        if cut==2: cut=3
    prefix=('', 'restartpost-', 'lostref-', '', '', 'restartprecheck-', 'restartrefused-')[cut]
    await run_tools(read_db,monkeypatch,tmp_path,'joint','transfer:'+prefix+scenario,
                    route+('_cut' if cut==3 else ''),selected=selected,reverse=reverse)


@pytest.mark.asyncio
async def test_transfer_declined(read_db, monkeypatch, tmp_path):
    decision = AsyncMock(return_value=False)
    monkeypatch.setattr('services.task_execution.image_batch.request_confirmation', decision)
    await run_tools(read_db, monkeypatch, tmp_path, 'joint', 'transfer:combogqs0',
                    'direct', selected=['generate_image','file_search','code_execute'],
                    rejected='generate_image')
    decision.assert_awaited_once()


def bound_only(body):
    staged=copy.deepcopy(body)
    staged.pop('_inline_media_action')
    state=staged['_task_execution']
    state['artifacts']=[a for a in state['artifacts'] if 'image.direct.recipe' not in a['validations']]
    return staged


def probe_transition(c,task,original,where,index):
    group,mutation=divmod(index,7)
    def submit(body,table):
        state=body['_task_execution']
        if table:
            assert c.execute('UPDATE agent_task_states SET state=%s,revision=%s WHERE owner_task_id=%s',
                (Jsonb(state),state['revision'],task['task'])).rowcount==1
            if mutation==5:
                assert c.execute('UPDATE conversation_turn_checkpoints SET state=%s WHERE task_id=%s',
                                 (Jsonb(body),task['task'])).rowcount==1
        else:
            actual=c.execute('SELECT save_agent_task_checkpoint(%s,%s,%s,%s,%s)',(
                task['task'],task['token'],where.value,Jsonb(body),body['_task_execution_expected_revision'])).fetchone()[0]
            assert actual['outcome']=='saved'
    def read():
        return c.execute('SELECT state FROM agent_task_states WHERE owner_task_id=%s',(task['task'],)).fetchone()[0]
    old=read()
    if mutation==0:
        from services.task_execution import inline_image_action as ia
        failures=[]
        for field in ('valid','item_index','artifact_id','sha256','save_id','turn_id','call_id','native_sha256','missing_recipe'):
            with c.transaction(force_rollback=True):
                candidate=copy.deepcopy(original)
                m=candidate['_inline_media_action']
                if field=='item_index':m['reference'][field]=2
                elif field=='artifact_id':m['reference'][field]='content-'+'0'*32
                elif field=='sha256':m['reference'][field]='d'*64
                elif field=='save_id':m[field]='inline-save-'+'0'*32
                elif field=='turn_id':m[field]=str(UUID(int=0))
                elif field=='call_id':m[field]+='-other'
                elif field=='native_sha256':m[field]='0'*64
                elif field=='missing_recipe':
                    candidate=bound_only(candidate)
                    candidate['_inline_media_action']=m
                try:
                    with c.transaction():
                        submit(candidate,group>=2)
                        if group>=2:
                            assert c.execute('UPDATE conversation_turn_checkpoints SET state=%s WHERE task_id=%s',(Jsonb(candidate),task['task'])).rowcount==1
                        saved=c.execute('SELECT state FROM conversation_turn_checkpoints WHERE task_id=%s',(task['task'],)).fetchone()[0]
                        assert saved['_inline_media_action']==m
                except psycopg.Error as err:
                    assert field!='valid' and err.sqlstate=='22023'
                    assert read()==old
                    print('MARKER REJECT',index,field)
                    continue
                if field!='valid':
                    failures.append(field)
                    continue
                runtime=SimpleNamespace(checkpoint_base=saved,task_id=task['task'],turn_id=task['turn'],
                    task_execution_state=TaskState.model_validate(saved['_task_execution']))
                ia.restore(runtime,ia.read_record(runtime),{'id':m['call_id']},ARGUMENTS['generate_image'])
                print('MARKER RESTORE',index,m['reference'])
        assert not failures
    with c.transaction(force_rollback=True):
        body=copy.deepcopy(original)
        state=body['_task_execution']
        if mutation in (1,2,3,4):
            submit(bound_only(original) if mutation==4 else original,group>=2)
            body['_task_execution_expected_revision']=state['revision']
            state['revision']+=1
        if mutation==1:
            state['results'].append(dict(state['results'][0],step_id='host.call.orphan'))
            with pytest.raises(ValueError):TaskState.model_validate(state)
        elif mutation==2:state['artifacts'][0]['delivery_task_id']=str(UUID(int=0))
        elif mutation in (3,5):body=bound_only(original) if mutation==5 else bound_only(body)
        elif mutation==6:state['artifacts'][-1]['sha256']='0'*64
        if mutation==5: body['_inline_media_action']=original['_inline_media_action']
        if mutation in (0,4):
            TaskState.model_validate(state)
            submit(body,group>=2)
            assert TaskState.model_validate(read())==TaskState.model_validate(state)
        else:
            with pytest.raises(psycopg.Error) as rejected,c.transaction():
                submit(body,group>=2)
            print('REJECT',str(rejected.value).splitlines()[0])
            assert rejected.value.sqlstate in ('42501','22023')
    assert read()==old
    print('DB CHECK',index,c.execute('select current_user').fetchone()[0])


@pytest.mark.asyncio
@pytest.mark.parametrize('case',range(517,545),ids=lambda n:f'sel{n:04}')
async def test_db_chain(read_db,monkeypatch,tmp_path,case):
    if (case-517)//7%2:
        from pathlib import Path
        root=Path(__file__).parents[1]/'migrations'
        with psycopg.connect(read_db) as db:
            for path in (root/'rollback',root):
                db.execute(next(path.glob('396_*.sql')).read_text())
    await run_tools(read_db,monkeypatch,tmp_path,'generate_image','first',f'db-{case-517}')

@pytest.mark.asyncio
@pytest.mark.parametrize('case',range(445,517),ids=lambda n:f'sel{n:04}')
async def test_declaration_change(read_db,monkeypatch,tmp_path,case):
    group,i=divmod(case-445,18)
    kind,order=(('file_search','first'),('file_search','standalone'),
                ('generate_image','alone'),('code_execute','first'))[group]
    await run_tools(read_db,monkeypatch,tmp_path,kind,order,f'change-{i//6}-{i%6}')

@pytest.mark.asyncio
@pytest.mark.parametrize('case',range(385,445),ids=lambda n:f'sel{n:04}')
async def test_original_operation(read_db,monkeypatch,tmp_path,case):
    group,i=divmod(case-385,15)
    kind=('file_search','code_execute','generate_image','file_delete')[group]
    await run_tools(read_db,monkeypatch,tmp_path,kind,'alone' if group==2 else 'first',f'life-{i//3}-{i%3}')


@pytest.mark.asyncio
@pytest.mark.parametrize('tool,decision',[
    ('file_search',mode) for mode in ('keep','cancel','modify','omit','duplicate','cancel_add')
]+[('mixfc','modify_keep'),('mixcf','cancel_modify'),('mixfc','omit_keep')])
async def test_steer_decisions(read_db,monkeypatch,tmp_path,tool,decision):
    await run_tools(read_db,monkeypatch,tmp_path,tool,'standalone','steer-sampled-'+decision)


@pytest.mark.asyncio
@pytest.mark.parametrize('timing',['before','restart','twice'])
@pytest.mark.parametrize('tool,decision',[('file_search','keep'),('file_search','modify'),('mixfc','cancel_keep')])
async def test_steer_fences(read_db,monkeypatch,tmp_path,timing,tool,decision):
    await run_tools(read_db,monkeypatch,tmp_path,tool,'standalone',f'steer-{timing}-{decision}')


@pytest.mark.asyncio
@pytest.mark.parametrize('point',['after_model','after_tool','rpc','captured'])
async def test_steer_handoff(read_db,monkeypatch,tmp_path,point):
    await run_tools(read_db,monkeypatch,tmp_path,'file_search','retain','resume_only:'+point)


@pytest.mark.asyncio
@pytest.mark.parametrize('point',['race-same','race-rotate'])
@pytest.mark.parametrize('order',['standalone','first'])
async def test_empty_lookup_race(read_db,monkeypatch,tmp_path,order,point):
    await run_tools(read_db,monkeypatch,tmp_path,'file_search',order,point)


@pytest.mark.asyncio
@pytest.mark.parametrize('timing',['repeat','stale','tamper','revoke'])
async def test_steer_revalidation(read_db,monkeypatch,tmp_path,timing):
    await run_tools(read_db,monkeypatch,tmp_path,'file_search','standalone',f'steer-{timing}-keep')


@pytest.mark.asyncio
@pytest.mark.parametrize('tool,order,decision',[
    ('generate_image','standalone','keep'),('generate_image','standalone','cancel'),
    ('mixgf','standalone','keep_modify'),('mixfg','standalone','modify_cancel'),
    ('file_search','first','keep_modify'),('file_search','last','modify_keep'),
    ('mixgfc','standalone','cancel_modify_keep'),('mixcfg','standalone','keep_modify_cancel')])
async def test_steer_combinations(read_db,monkeypatch,tmp_path,tool,order,decision):
    await run_tools(read_db,monkeypatch,tmp_path,tool,order,'steer-sampled-'+decision)


@pytest.mark.asyncio
@pytest.mark.parametrize('stage',range(3))
@pytest.mark.parametrize('tool,order',[('file_search','first'),('file_search','standalone'),
                                       ('generate_image','alone'),('code_execute','first')])
async def test_live_definition_change(read_db,monkeypatch,tmp_path,stage,tool,order):
    await run_tools(read_db,monkeypatch,tmp_path,tool,order,f'change-{stage}-6')


@pytest.mark.asyncio
@pytest.mark.parametrize('order',['read','front','back'])
@pytest.mark.parametrize('action',['plain','keep','fresh','modify','cancel'])
async def test_read_reference_continuity(read_db,monkeypatch,tmp_path,order,action):
    await run_tools(read_db,monkeypatch,tmp_path,'file_search','local_first',f'steer-{order}-{action}')


@pytest.mark.asyncio
@pytest.mark.parametrize('cut',['','cut'])
@pytest.mark.parametrize('tool,order,timing,action',[
    *((n,'standalone','before',a) for n,a in [('file_search','keep'),('generate_image','keep'),
        ('generate_image','cancel'),('code_execute','keep'),('mixgf','keep_keep'),
        ('mixfg','keep_cancel'),('mixgfc','cancel_modify_keep')]),
    *(('file_search',order,timing,'keep') for order in ('first','last') for timing in ('before','saved')),
    *((n,'standalone','prepared',a) for n,a in [('generate_image','keep'),('generate_image','cancel'),
        ('mixfg','keep_keep'),('mixgf','cancel_modify')])])
async def test_capture_before_delivery(read_db,monkeypatch,tmp_path,tool,order,timing,action,cut):
    await run_tools(read_db,monkeypatch,tmp_path,tool,order,f'steer-{cut}{timing}-{action}')


@pytest.mark.asyncio
@pytest.mark.parametrize('order',['front','back'])
@pytest.mark.parametrize('action',['keep','modify','cancel','fresh'])
@pytest.mark.parametrize('cut',['','cut'])
async def test_read_at_capture(read_db,monkeypatch,tmp_path,order,action,cut):
    await run_tools(read_db,monkeypatch,tmp_path,'file_search','local_first',f'steer-{cut}fence{order}-{action}')


@pytest.mark.asyncio
@pytest.mark.parametrize('order',['first','last'])
@pytest.mark.parametrize('choice',['keep','modify','cancel'])
@pytest.mark.parametrize('approval',['deny','allow'])
async def test_current_approval(read_db,monkeypatch,tmp_path,order,choice,approval):
    actions='keep_'+choice if order=='first' else choice+'_keep'
    await run_tools(read_db,monkeypatch,tmp_path,'file_delete',order,f'steer-{approval}-{actions}')


@pytest.mark.asyncio
@pytest.mark.parametrize('tool',['file_search','code_execute','generate_image'])
@pytest.mark.parametrize('stage',[1,2,3,4])
async def test_captured_after_reservation(read_db,monkeypatch,tmp_path,tool,stage):
    await run_tools(read_db,monkeypatch,tmp_path,tool,'alone' if tool=='generate_image' else 'first',f'life-{stage}-3')


@pytest.mark.asyncio
@pytest.mark.parametrize('order',['front','back'])
@pytest.mark.parametrize('action',['keep','modify','cancel','fresh'])
async def test_read_two_interruptions(read_db,monkeypatch,tmp_path,order,action):
    await run_tools(read_db,monkeypatch,tmp_path,'file_search','local_first',f'steer-cutagainfence{order}-{action}')


@pytest.mark.parametrize('change',['same','root_task_id','creation_task_id','artifact_id','revision','sha256','item','image','missing'])
def test_proposal_catalog_identity(monkeypatch,change):
    from services.task_execution import image_reference_catalog as images
    from services.task_execution.reference_boundary import proposal_references
    from services.task_execution.contracts import TaskError

    group=dict(artifact_id='native-doc',object_key='object',revision=1,root_task_id='root',
               creation_task_id='author',sha256='a'*64,items=[dict(item_index=1,title='湖景',plan_id='p1')])
    old=images.ImageReferences(dict(input_message_id='a',saved_groups=[group]))
    ref=old.add(dict(message_id='source',content_index=1))
    raw=dict(base=dict(content_ref=old.contents.available()[0],revision=1,item_index=1,plan_id='p1'),
             materials=[dict(reference=dict(image_ref=ref))],canvas_ref=ref)
    frozen=copy.deepcopy(raw)
    monkeypatch.setattr(images,'for_runtime',lambda runtime:runtime)
    proof=proposal_references(old,raw)
    if change in group:
        group[change]=2 if change=='revision' else 'changed'
    if change=='item':
        group['items'][0]['item_index']=2
    new=images.ImageReferences(dict(input_message_id='b',saved_groups=[] if change=='missing' else [group]))
    current=new.add(dict(message_id='other' if change=='image' else 'source',content_index=1))
    if change=='same':
        projected=proposal_references(new,raw,original=proof)
        assert projected['base']==dict(raw['base'],content_ref=new.contents.available()[0])
        assert projected['canvas_ref']==projected['materials'][0]['reference']['image_ref']==current!=ref
        assert 'native-doc' not in str(projected)
    else:
        with pytest.raises(TaskError):
            proposal_references(new,raw,original=proof)
    assert raw==frozen


def test_directory_source_matches_database_encoding(read_db):
    from services.task_execution.request_resolution import verify_source_parts
    from services.task_execution.contracts import TaskError
    parts = [dict(type='text', text='湖景\n' * 1500),
             dict(type='file', name='甲.xlsx', mime_type='application/octet-stream', url='https://invalid/x')]
    with psycopg.connect(read_db) as db:
        sha = db.execute("SELECT encode(sha256(convert_to(%s::jsonb::text,'UTF8')),'hex')", (Jsonb(parts),)).fetchone()[0]
    row = dict(source_sha256=sha, text_excerpt=parts[0]['text'][:4000],
               text_part_indices=[0], text_requires_read=True, images=[])
    verify_source_parts(row,parts)
    for field,value in [('source_sha256','a'*64),('text_excerpt','替换'),('text_part_indices',[1]),('text_requires_read',False)]:
        with pytest.raises(TaskError, match='REQUEST_CONTEXT_READ_UNCONFIRMED'):
            verify_source_parts({**row,field:value},parts)
    with pytest.raises(TaskError, match='REQUEST_CONTEXT_READ_UNCONFIRMED'):
        verify_source_parts(row,[parts[0],dict(parts[1],name='乙.xlsx')])


@pytest.mark.asyncio
@pytest.mark.parametrize('scenario', ['optional', 'removed', 'retarget', 'wait', 'succeeded', 'uncertain'])
async def test_execution_definition_boundary(read_db, monkeypatch, tmp_path, scenario):
    from services.tools import catalog, runtime_context
    from services.tools.spec import thaw

    target = 'generate_image' if scenario == 'removed' else 'file_search'
    original = ChatHarness._execute_tool_calls
    authorize = runtime_context.refresh_authorization
    observed = []
    changed = []
    recovery = scenario in ('succeeded', 'uncertain')

    def change():
        assert not changed
        changed.append(scenario)
        specs = {spec.name: spec for spec in catalog.build_specs()}
        previous = specs.pop(target)
        if scenario == 'retarget':
            specs[target] = replace(previous, handler_key='web_search')
        elif scenario != 'removed':
            schema = thaw(previous.schema)
            parameters = schema['function']['parameters']
            parameters['properties']['revision'] = {'type': 'string'}
            if scenario != 'optional':
                parameters.setdefault('required', []).append('revision')
            specs[target] = replace(previous, schema=schema)
        monkeypatch.setattr(catalog, 'build_specs', lambda: tuple(specs.values()))

    async def during_authorization(*args, **kwargs):
        current = await authorize(*args, **kwargs)
        if kwargs.get('latest_request') and not changed:
            change()
        return current

    async def execute(host, calls, *args, **kwargs):
        matches = [c for c in calls if c['name'] == target]
        if not matches:
            return await original(host, calls, *args, **kwargs)
        call, = matches
        observed.append(call['id'])
        if not recovery or len(observed) == 2:
            if scenario == 'wait':
                monkeypatch.setattr(runtime_context, 'refresh_authorization', during_authorization)
            else:
                change()
        results = await original(host, calls, *args, **kwargs)
        _, item, failed, text = next(row for row in results if row[0]['id'] == call['id'])
        bound = host._tool_executor.tool_runtime.registry.get(target)
        if recovery and len(observed) == 1:
            assert not failed and '合同.xlsx' in text
        elif scenario in ('removed', 'retarget'):
            assert failed and bound is None
        elif scenario == 'wait':
            assert failed and 'MODEL_TOOL_ARGUMENTS_INVALID' in str(item.exception)
            assert 'revision' not in bound.schema['function']['parameters']['properties']
        elif scenario == 'optional':
            assert not failed and 'revision' in bound.schema['function']['parameters']['properties']
        else:
            assert 'revision' in bound.schema['function']['parameters']['required']
            if scenario == 'succeeded':
                assert not failed and '合同.xlsx' in text
            else:
                assert failed and 'ACTOR_TOOL_INVOCATION_UNCERTAIN' in str(item.exception)
        return results

    monkeypatch.setattr(ChatHarness, '_execute_tool_calls', execute)
    if recovery:
        stage = 3 if scenario == 'succeeded' else 4
        await run_tools(read_db, monkeypatch, tmp_path, target, 'first', f'life-{stage}-0')
        assert len(observed) == 2 and observed[0] == observed[1]
    else:
        names = [target, 'file_search'] if scenario == 'removed' else [target, 'web_search']
        await run_tools(read_db, monkeypatch, tmp_path, 'chain', 'standalone', 'direct',
                        selected=names, rejected=None if scenario == 'optional' else target)
        assert len(observed) == 1
    assert changed == [scenario]


@pytest.mark.asyncio
async def test_execution_image_keeps_live_requirements_and_prior_limit(monkeypatch):
    from services.handlers.chat import turn_catalog
    from services.tools import catalog
    from services.tools.registry import ToolRegistry

    image = catalog.build_tool_catalog().require('generate_image')
    old = image.to_schema()
    old['function']['parameters']['properties'].pop('background', None)
    previous = ToolRegistry([replace(image, schema=old)])
    new = image.to_schema()
    parameters = new['function']['parameters']
    parameters['properties'].update(background={'type': 'string'}, revision={'type': 'string'})
    parameters.setdefault('required', []).append('revision')
    monkeypatch.setattr(catalog, 'build_specs', lambda: (replace(image, schema=new),))
    live = turn_catalog.for_execution(previous).require(image.name)
    contract = live.to_schema()['function']['parameters']
    assert 'background' not in contract['properties']
    assert 'revision' in contract['required']
    assert 'transparent' not in live.to_schema()['function']['description']
    parameters['required'].append('background')
    assert turn_catalog.for_execution(previous).get(image.name) is None
    prepared = SimpleNamespace(sampled_catalog=previous)
    refreshed = await turn_catalog.refresh(None, prepared, SimpleNamespace())
    assert refreshed.get(image.name) is None


@pytest.mark.asyncio
async def test_execution_keeps_managed_identity_on_local_name_collision(monkeypatch):
    from services.handlers.chat import turn_catalog
    from services.tools import catalog
    from services.tools.mcp_spec import managed_spec
    from services.tools.registry import ToolRegistry
    from tests.test_mcp_request_catalog import entry

    managed = managed_spec(*entry('sample'))
    registry = ToolRegistry([managed])
    call = dict(id='a', name=managed.name, arguments='{}')
    runtime = SimpleNamespace(task_id='t', turn_id='r', conversation_id='c', checkpoint_base={})
    turn_catalog.remember(runtime, [call], registry, SimpleNamespace(functions={managed.name}))
    local = catalog.build_tool_catalog().require('file_search')
    schema = local.to_schema()
    schema['function']['name'] = managed.name
    local = replace(local, name=managed.name, schema=schema)
    monkeypatch.setattr(catalog, 'build_specs', lambda: (local,))
    assert turn_catalog.for_execution(registry).require(managed.name) is managed
    restored = await turn_catalog.restore(None, SimpleNamespace(execution_context=None), runtime, [call])
    assert restored.get(managed.name) is None


@pytest.mark.asyncio
async def test_execution_rebinds_reused_executor_without_resetting_consumed_ids(monkeypatch):
    from services.agent.tool_executor import ToolExecutor
    from services.tools import catalog
    from services.tools.feedback import DuplicateInvocation, ModelArgumentError

    host = ChatHarness()
    sampled = catalog.build_tool_catalog()
    search = sampled.require('web_search')
    handler = AsyncMock(return_value='合同检索完成')

    def factory(**kwargs):
        executor = ToolExecutor(**kwargs)
        executor._handlers[search.name] = handler
        return executor

    monkeypatch.setattr('services.tool_executor.ToolExecutor', factory)
    monkeypatch.setattr('services.handlers.chat_tool_mixin.ws_manager.send_to_task_or_user', AsyncMock())

    async def run(id_, turn):
        call = dict(id=id_, name=search.name, arguments=json.dumps({'query': '合同'}))
        result, = await host._execute_tool_calls([call], 'task', 'c', 'm', 'u1', turn, sampled_catalog=sampled)
        return result[1].exception

    assert await run('first', 1) is None
    executor = host._tool_executor
    with monkeypatch.context() as patch:
        schema = search.to_schema()
        params = schema['function']['parameters']
        params['properties']['revision'] = {'type': 'string'}
        params.setdefault('required', []).append('revision')
        patch.setattr(catalog, 'build_specs', lambda: (replace(search, schema=schema),))
        assert isinstance(await run('second', 2), ModelArgumentError)
    assert isinstance(await run('first', 3), DuplicateInvocation)
    assert await run('third', 4) is None
    assert host._tool_executor is executor and handler.await_count == 2
