"""Stopping advice must survive replay without narrowing legitimate retrieval."""
import pytest
from services.knowledge_workspace.search_progress import feedback
from tests.test_knowledge_derivation import (derived_db,cleanup_db,resize_db,manual_db,summary_db,geometry_db,groups_db,editing_db,entry_db,rev,directional_db,structure_db,current,visual_db,tools_db,payload,local_db,command,layout_db,before_db,create,toggle,theme_db,rich_db)
from tests.test_knowledge_chat_v3 import start,ref

@pytest.fixture(autouse=True)
def no_provider(monkeypatch):
 from core.config import get_settings
 s=get_settings();monkeypatch.setattr(s,'dashscope_api_key',None);monkeypatch.setattr(s,'knowledge_derivation_enabled',True)


def result(handles=(),cursor=None):return {'items':[{'handle':x} for x in handles],'next_cursor':cursor,'stop_reason':None}


def test_root_misses_stop_but_new_topic_and_other_root_remain_searchable():
 state={}
 assert not feedback(state,'a',None,True,{'query':'未知A'},result())['stop_reason']
 assert feedback(state,'a','root-object',True,{'query':'未知B'},result())['stop_reason']=='no_relevant_evidence'
 assert not feedback(state,'b',None,True,{'query':'未知B'},result())['stop_reason']
 hit=feedback(state,'a',None,True,{'query':'真实规则'},result(['new']))
 assert not hit['stop_reason'] and not state['last_search_empty_stop']


def test_narrow_and_route_misses_do_not_stop_wider_evidence_search():
 state={}
 for query in ['未知A','未知B']:
  assert feedback(state,'a','leaf',False,{'query':query},result())['stop_reason'] is None
  assert feedback(state,'a',None,True,{'query':query,'mode':'route'},result())['stop_reason'] is None
 assert feedback(state,'a',None,True,{'query':'改词'},result(['hit']))['items']


def test_duplicate_hits_advise_no_more_search_but_pagination_is_not_cut_off():
 state={};feedback(state,'r',None,True,{'query':'A'},result(['one']))
 assert feedback(state,'r',None,True,{'query':'B'},result(['one'],'next'))['stop_reason'] is None
 assert feedback(state,'r',None,True,{'query':'B','cursor':'next'},result(['two']))['stop_reason'] is None
 assert feedback(state,'r',None,True,{'query':'C'},result(['one','two']))['stop_reason']=='no_new_evidence'


def test_real_search_feedback_persists_replay_and_keeps_expand_direct_context_and_sources(derived_db):
 from services.knowledge_workspace.chat import KnowledgeRun
 make,_=derived_db;r=make();root=create(r,title='测试目录');branch=create(r,root['container_id'],root['id'],'普通分类');leaf=create(r,root['container_id'],branch['id'],'空节点')
 useful=r.command(command('create_object',{'container_id':root['container_id'],'parent_id':root['id'],'kind':'document','title':'拼多多漏发处理','body':'核对订单与照片后补寄；食品拆封不适用。','position':{'x':300,'y':0}}))['object_id']
 run,mid,cid=start(make,r,[ref(root)]);rh=run.introduction()['roots'][0]['handle'];lh=next(i['handle'] for i in run.snapshot['items'] if i['type']=='object' and i['id']==str(leaf['id']))
 for word in ['未知A','未知B']:
  miss=run.execute('search',{'root_handle':rh,'scope_handle':lh,'query':word});assert miss['stop_reason']=='not_found_in_scope'
 found=run.execute('search',{'root_handle':rh,'scope_handle':lh,'expand':True,'query':'漏发'});assert found['stop_reason']=='not_found_in_scope'
 broad=run.execute('search',{'root_handle':rh,'query':'漏发'});assert broad['items']
 h=next(i['handle'] for i in broad['items'] if ('object='+str(useful)+'&') in i['source']['url'])
 body=run.execute('read',{'root_handle':rh,'item_handles':[h],'context':True})
 assert '食品拆封' in body['items'][0]['body'];assert body['items'][0]['source']['url'] in run.evidence_footer()
 assert run.execute('search',{'root_handle':rh,'query':'独角兽不存在A'})['stop_reason']=='not_found_in_scope'
 replay=KnowledgeRun.start(r,conversation_id=cid,input_message_id=mid)
 assert replay.execute('search',{'root_handle':rh,'query':'独角兽不存在B'})['stop_reason']=='no_relevant_evidence'
 # A miss for one subject never disables a new valid subject in the same turn.
 assert replay.execute('search',{'root_handle':rh,'query':'拼多多漏发处理'})['items']


def test_missing_only_reply_has_short_footer_and_does_not_claim_document_read(derived_db):
 r=derived_db[0]();root=create(r);run,_,_=start(derived_db[0],r,[ref(root)]);rh=run.introduction()['roots'][0]['handle']
 for word in ['未提供甲','未提供乙']:last=run.execute('search',{'root_handle':rh,'query':word})
 assert last['stop_reason']=='no_relevant_evidence'
 assert run.evidence_footer()=='\n\n本次查询范围内未找到相关资料。'


def test_empty_pagination_is_not_a_root_miss_and_route_hit_clears_stale_footer_state():
 state={}
 page=feedback(state,'r',None,True,{'query':'A','cursor':'last'},result())
 assert page['stop_reason']=='no_new_evidence' and not state['last_search_empty_stop']
 assert feedback(state,'r',None,True,{'query':'B'},result())['stop_reason'] is None
 feedback(state,'r',None,True,{'query':'C'},result())
 assert state['last_search_empty_stop']
 feedback(state,'r',None,True,{'query':'有效目录','mode':'route'},result(['route']))
 assert not state['last_search_empty_stop']


def test_context_reads_conditions_and_exception_from_same_source_not_other_attachments(derived_db):
 import asyncio
 from services.knowledge_workspace.derivation import process
 from tests.test_knowledge_derivation import upload
 r=derived_db[0]();n=create(r,title='多媒体售后')
 a=upload(r,n,'拼多多漏发先核对订单与照片后补寄。\n\n期限为签收后7天。\n\n食品拆封不适用，需人工确认。')
 upload(r,n,'其他附件：淘宝退款，绝密不同来源测试。')
 async def sections(sources,*_):
  key=next(x['key'] for x in sources if '食品' in x['text'])
  return {'sections':[{'title':'步骤','text':'拼多多漏发先核对订单与照片后补寄。','source_refs':[key]},{'title':'例外','text':'食品拆封不适用，需人工确认。','source_refs':[key]}],'tags':['漏发']}
 assert asyncio.run(process(r,n['id'],sections))
 run,mid,cid=start(derived_db[0],r,[ref(n)]);rh=run.introduction()['roots'][0]['handle']
 found=run.execute('search',{'root_handle':rh,'query':'漏发'})
 target=next(x for x in found['items'] if x['title'].endswith(' · 步骤'))
 reply=run.execute('read',{'root_handle':rh,'item_handles':[target['handle']],'context':True})
 body=reply['items'][0]['body'];assert all(x in body for x in ['核对订单','7天','食品拆封','人工确认'])
 assert '绝密不同来源测试' not in body
 with r.cursor() as c:
  c.execute('SELECT state FROM kb_retrieval_states WHERE snapshot_id=%s',(run.id,));state=c.fetchone()['state']
 assert state['read_chars']==len(body)
 from services.knowledge_workspace.chat import KnowledgeRun
 replay=KnowledgeRun.start(r,conversation_id=cid,input_message_id=mid)
 # Charges persist across replays; a short read never consumes 12k characters.
 other=next(x for x in found['items'] if x['title'].endswith(' · 例外'))
 second=replay.execute('read',{'root_handle':rh,'item_handles':[other['handle']],'context':True})
 with r.cursor() as c:
  c.execute('SELECT state FROM kb_retrieval_states WHERE snapshot_id=%s',(run.id,));assert c.fetchone()['state']['read_chars']==len(body)+len(second['items'][0]['body'])
 r.file_command(__import__('uuid').uuid4(),'file_remove',{'object_id':str(n['id']),'binding_id':a['binding_id'],'expected_revision':1})
 with pytest.raises(Exception):replay.execute('read',{'root_handle':rh,'item_handles':[target['handle']],'context':True})


def test_long_same_source_context_keeps_cursor_and_does_not_hide_late_exception(derived_db):
 import asyncio
 from services.knowledge_workspace.derivation import process
 from tests.test_knowledge_derivation import upload
 r=derived_db[0]();n=create(r,title='长文件')
 upload(r,n,'\n'.join(f'核对记录{i}：补寄前确认订单数量与照片。' for i in range(500))+'\n\n末尾必要例外：食品拆封必须人工确认。')
 async def summary(sources,*_):
  key=sources[0]['key'];return {'sections':[{'title':'步骤','text':'补寄前核对订单。','source_refs':[key]}],'tags':['补寄']}
 assert asyncio.run(process(r,n['id'],summary))
 run,_,_=start(derived_db[0],r,[ref(n)]);rh=run.introduction()['roots'][0]['handle']
 item=next(i for i in run.snapshot['items'] if i['type']=='generated' and i['title'].endswith(' · 步骤'))
 first=run.execute('read',{'root_handle':rh,'item_handles':[item['handle']],'context':True})['items'][0]
 assert first['next_cursor'] and first['status']=='partial'
 second=run.execute('read',{'root_handle':rh,'item_handles':[item['handle']],'context':True,'cursor':first['next_cursor']})['items'][0]
 assert '末尾必要例外' in second['body'] and not second['next_cursor']


def test_snippet_only_citations_cannot_bypass_fixed_source_url_validation(derived_db):
 r=derived_db[0]();n=create(r,title='来源验证');r.command(command('save_document',{'object_id':n['id'],'expected_revision':1,'body':'核对订单后补寄。'}))
 run,_,_=start(derived_db[0],r,[ref(n)]);rh=run.introduction()['roots'][0]['handle']
 found=run.execute('search',{'root_handle':rh,'query':'补寄'});assert found['items']
 url=found['items'][0]['source']['url'];bad=url+'&chunk=invented'
 normalized=run.normalize_citations('[正确]('+url+') [错误]('+bad+')')
 assert url in normalized and bad not in normalized and '来源未核验' in normalized
 assert '尚未读取' in run.evidence_footer()


def test_optional_routing_signals_are_not_execution_orders():
    from services.knowledge_workspace.answer_plan import message
    from services.knowledge_workspace.navigation import INSTRUCTIONS
    from services.tools.definitions.knowledge import build_specs

    step = {'tool': 'knowledge_read', 'item_handles': ['leaf']}
    packet = message({'reason': 'hierarchical_route', 'path': [], 'scope': 'root',
                      'items': [{'next_step': step}]})['content']
    definition = next(s for s in build_specs() if s.name == 'knowledge_search')
    assert '先outline' not in INSTRUCTIONS
    assert '逐项执行' not in packet and 'knowledge_read' in packet
    assert '可选' in definition.schema['function']['description']
    state = {}
    route = feedback(state, 'root', None, True, {'mode': 'route'}, result(['leaf']))
    assert '目录' in route['search_guidance'] and 'search_progress' not in state
    hit = feedback(state, 'root', None, True, {}, result(['leaf']))
    assert '必须read' not in hit['search_guidance'] and '正文' in hit['search_guidance']


@pytest.mark.parametrize('hierarchical,mode,coverage', [
    (True, 'evidence', 'outline_only'),
    (False, 'route', 'outline_only'),
    (False, 'evidence', 'snippets_only'),
])
def test_search_scope_facts(monkeypatch, hierarchical, mode, coverage):
    from unittest.mock import MagicMock
    from services.knowledge_workspace import chat, navigation

    parent = dict(id='0', handle='scope', type='object', root_handle='root', title='目录')
    item = dict(id='1', parent_id='0', handle='leaf', type='object', root_handle='root', title='样本', revision=3)
    snapshot = dict(refs=[], roots=[{'handle':'root'}], items=[parent, item], links=[])
    if hierarchical:
        snapshot['read_protocol'] = 'hierarchical-v1'
    run = chat.KnowledgeRun(MagicMock(), 'snapshot', snapshot)
    monkeypatch.setattr(chat, 'check_roots', lambda *a, **kw: None)
    monkeypatch.setattr(navigation, 'reveal', lambda *a: None)
    monkeypatch.setattr(navigation, 'pending', lambda *a: [])
    monkeypatch.setattr(run, '_retrieval_charge', lambda *a: None)
    monkeypatch.setattr(run, '_authorize', lambda *a: None)
    monkeypatch.setattr(run, '_receipt', lambda *a: None)
    monkeypatch.setattr(chat, 'record_search_progress', lambda *a: feedback({}, *a[2:]))
    monkeypatch.setattr(run, '_text', lambda *a: '正文样本')
    monkeypatch.setattr(run, '_search_candidates', lambda *a: ([item], 'scope'))
    args = dict(root_handle='root', query='样本', mode=mode, scope_handle='scope')
    hit = run.execute('search', args)
    assert hit['coverage'] == coverage and hit['scope_handle'] == 'scope'
    assert hit['snapshot_id'] == 'snapshot' and hit['items'][0]['revision'] == 3
    assert ('正文样本' in hit['items'][0]['excerpt']) == (coverage == 'snippets_only')
    if hierarchical:
        assert hit['next_step']['item_handles'] == ['leaf']
        assert '可选' in hit['search_guidance'] and '执行next_step' not in str(hit)
    monkeypatch.setattr(run, '_search_candidates', lambda *a: ([], 'scope'))
    miss = run.execute('search', args)
    assert miss['stop_reason'] == 'not_found_in_scope'
    if coverage == 'snippets_only':
        run._semantic_degraded = True
        degraded = run.execute('search', args)
        assert degraded['retrieval_status'] == 'semantic_unavailable'
        assert degraded['stop_reason'] is None


@pytest.mark.asyncio
async def test_route_closure_and_steer_recheck_access(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from core.exceptions import AppException
    from services.knowledge_workspace import answer_plan, chat

    item = {'handle': 'leaf', 'root_handle': 'root'}
    run = chat.KnowledgeRun(MagicMock(), 'snapshot', dict(roots=[{'handle':'root'}], refs=[], items=[item]))
    plan = {'reason':'hierarchical_route', 'items':[{'next_step':{'item_handles':['leaf']}}]}
    prepared = SimpleNamespace(messages=[answer_plan.message(dict(plan, path=[], scope='root'))],
                               knowledge_answer_plan=plan)
    cursor = run.repo.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = {'state': {'directory_navigation': {'plan':plan}}}
    monkeypatch.setattr(chat, 'check_roots', lambda *a, **kw: None)
    monkeypatch.setattr(run, '_authorize', lambda *a: None)
    monkeypatch.setattr(run, '_text', lambda *a: 'abcd')
    cursor.fetchall.return_value = [{'item_handle':'leaf', 'start_offset':2, 'end_offset':4}]
    await answer_plan.refresh_route(prepared, run)
    assert not run._retrieval_closed
    cursor.fetchall.return_value.append({'item_handle':'leaf', 'start_offset':0, 'end_offset':2})
    await answer_plan.refresh_route(prepared, run)
    assert run._retrieval_closed and prepared.messages[-1]['content'].startswith(answer_plan.CHECKPOINT_PREFIX)
    run.repo.cursor.reset_mock()
    with pytest.raises(AppException) as exc:
        run.execute('search', {'root_handle':'root', 'query':'原问题'})
    assert exc.value.code == 'KNOWLEDGE_ANSWER_PHASE'
    run.repo.cursor.assert_not_called()
    answer_plan.invalidate_for_steer(prepared, run)
    assert not run._retrieval_closed
    assert not any(m['content'].startswith(answer_plan.CHECKPOINT_PREFIX) for m in prepared.messages)
    monkeypatch.setattr(run, '_retrieval_charge', lambda *a: None)
    monkeypatch.setattr(chat, 'check_roots', lambda *a, **kw: chat.unavailable())
    with pytest.raises(AppException) as exc:
        run.execute('search', {'root_handle':'root', 'query':'追加问题'})
    assert exc.value.code == 'KNOWLEDGE_NOT_FOUND'


@pytest.mark.asyncio
async def test_search_cursor_public_refusal(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock
    from core.exceptions import AppException
    from services.agent.tool_executor import ToolExecutor
    from services.knowledge_workspace.chat import KnowledgeRun

    run = KnowledgeRun(SimpleNamespace(cursor=lambda: nullcontext(Mock())), 'snap',
                       dict(roots=[{'handle': 'r'}], items=[], refs=[], cursor_key='local'))
    monkeypatch.setattr(run, '_retrieval_charge', lambda *a: None)
    executor = SimpleNamespace(knowledge_run=run, personal_context_allowed=True)
    args = dict(root_handle='r', query='private-query', cursor='private-cursor')
    handle = ToolExecutor._knowledge_handler(executor, 'search')
    result = await handle(args)
    assert result.status == 'error' and result.metadata == {'retryable': False}
    assert result.summary == result.error_message and '省略cursor' in result.summary
    assert 'private' not in str(result) and not getattr(run, 'knowledge_used', False)

    from services.knowledge_workspace.chat import InvalidKnowledgeCursor
    code = 'KNOWLEDGE_INVALID_CURSOR'
    for action, values, error in (
        ('search', args, AppException(code, 'private')),
        ('search', args, InvalidKnowledgeCursor('OTHER', 'private')),
        ('search', {}, InvalidKnowledgeCursor(code, 'private')),
        ('search', {'cursor': ''}, InvalidKnowledgeCursor(code, 'private')),
        ('follow_reference', args, InvalidKnowledgeCursor(code, 'private')),
    ):
        monkeypatch.setattr(run, 'execute', Mock(side_effect=error))
        with pytest.raises(AppException) as caught:
            await ToolExecutor._knowledge_handler(executor, action)(values)
        assert caught.value is error
