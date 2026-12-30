from dataclasses import replace
import pytest
from services.task_execution.contracts import TaskError
from services.task_execution.controller import ImportNativeResult
from services.task_execution.native_results import import_result,read_result
from tests.test_task_execution_native_results import execute_case


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["text","data"])
async def test_recheck_original_after_revocation(kind):
    state,ctx,_,_,service,call,_,io,_,row=await execute_case()
    value=ImportNativeResult(expected_revision=state.revision,step_id="query",tool_call_id=call.call_id,kind=kind)
    artifact,_=import_result(state,value,row,owner_task_id=state.root_task_id,context=ctx,registry=service.registry)
    for denied in (None,replace(ctx,authorized_tool_names=frozenset()),replace(ctx,actor_user_id="other",workspace_owner_id="other")):
        with pytest.raises(TaskError):
            read_result(state,artifact,row,context=denied)
    assert read_result(state,artifact,row,context=ctx)["result_status"]=="success"
    io.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "expired", "size", "denied", "filename"])
async def test_replay_file_rechecks_access_lifetime_and_locator(tmp_path,monkeypatch,damage):
    from services.tools.runtime_context import check_result_resources
    from tests.test_task_execution_native_files import exported
    _,ctx,_,_,row,path,io=await exported(tmp_path,monkeypatch)
    payload=row['result']
    check_result_resources(ctx,payload)
    ref=payload['tool_result']['raw']['file_ref']
    if damage=='expired':
        ref['created_at']=1
    if damage=='denied':
        ctx=replace(ctx,resource_access={})
    if damage=='missing':
        path.unlink()
    if damage=='size':
        path.write_text("replacement export")
    if damage=='filename':
        ref['filename']='wrong.csv'
    with pytest.raises(PermissionError):
        check_result_resources(ctx,payload)
    io.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["cancelled","cached","replayed","handler_started","actor","status","metadata","args_hash"])
async def test_persisted_read_does_not_accept_corrupt_producer(damage):
    from services.tools.result_payload import ToolPayloadError
    _,ctx,_,_,service,call,lifecycle,io,_,row=await execute_case()
    extension=row['result']['tool_result']
    if damage=='metadata':
        extension['raw']['metadata']='corrupt'
    elif damage in ('actor','status','args_hash'):
        extension['audit'][{'actor':'actor_user_id'}.get(damage,damage)]='bad'
    else:
        extension['execution'][damage]='false' if damage=='cancelled' else damage!='handler_started'
    with pytest.raises(ToolPayloadError):
        await lifecycle.replay(call,ctx,service.policy.decide(call.name,ctx,call.arguments))
    io.assert_awaited_once()


def test_same_named_digest_and_truncated_history_keep_public_evidence_only():
    from services.handlers.tool_digest import format_tool_digest
    from services.handlers.chat_context.history_outcomes import project_completed_assistant
    text=format_tool_digest({'version':2,'tools':[
        {'name':'query','call_id':'original','state':'empty'},
        {'name':'query','call_id':'second','state':'partial'}],'truncated':True})
    assert all(word in text for word in ('查询为空','original','second','部分完成','已截断'))
    facts={'business_status':'partial','coverage':'partial','source_ref':'a'*32,
           'artifact_ref':'internal/marker','truncated':True,'diagnostics':'SECRET'}
    text=project_completed_assistant([{'type':'tool_step','status':'completed','tool_name':'query',
                                      'tool_call_id':'a','business_facts':facts}])
    assert 'a'*32 in text and 'truncated' in text and 'partial' in text
    assert 'internal/marker' not in text and 'SECRET' not in text


@pytest.mark.asyncio
@pytest.mark.parametrize('empty',[True,False])
async def test_file_search_uses_original_objects_and_scope_not_just_tool(tmp_path,monkeypatch,empty):
    from core.config import get_settings
    from services.agent.agent_result import AgentResult
    from services.file_executor import FileExecutor
    from services.file_resources import FileReferenceCodec,file_version,empty_search_sources
    from services.tools.resource_access import ResourceAccessBoundary,ResourceRule
    from services.tools import ToolCall,ToolResult
    from services.tools.result_payload import encode_result
    from services.tool_invocation_store import hash_tool_arguments
    from pathlib import Path
    monkeypatch.setattr(get_settings(),'file_workspace_root',str(tmp_path))
    state,ctx,_,_,service,_,_,_,_,row=await execute_case()
    spec=service.registry.require('file_search')
    state=state.model_copy(update={'steps':(state.steps[0].model_copy(update={'capability':spec.capability}),)})
    def scoped(folder):
        return ResourceAccessBoundary((ResourceRule(('list',),directories=(folder,)),),'test',True)
    ctx=replace(ctx,resource_access=scoped('A').as_dict(),feature_flags={'file_workspace_enabled':True})
    path=Path(FileExecutor(str(tmp_path),ctx.workspace_owner_id,ctx.org_id).workspace_root)/'A/a.txt'
    path.parent.mkdir()
    path.write_text("source")
    ref=FileReferenceCodec(owner_id=ctx.workspace_owner_id,org_id=ctx.org_id).issue('A/a.txt',file_version(path))
    sources=empty_search_sources(scoped('A')) if empty else {'list':[ref]}
    args={'query':'a','scope':'workspace'}
    call=ToolCall(row['tool_call_id'],spec.name,args)
    raw=AgentResult('SECRET' if empty else 'A/a.txt',status='empty' if empty else 'success',
                    metadata={'workspace_sources':sources,'resource_scope':'workspace'})
    decision=service.policy.decide(call.name,ctx,call.arguments)
    result=ToolResult.wrap(raw,call=call,context=ctx,decision=decision)
    row.update(arguments=args,tool_name=spec.name,args_hash=hash_tool_arguments(args),result=encode_result(result))
    value=ImportNativeResult(expected_revision=state.revision,step_id='query',tool_call_id=call.call_id,kind='text')
    artifact,_=import_result(state,value,row,owner_task_id=state.root_task_id,context=ctx,registry=service.registry)
    original=read_result(state,artifact,row,context=ctx)['text']
    assert ('未找到' in original if empty else 'A/a.txt' in original) and 'SECRET' not in original
    with pytest.raises(TaskError):
        read_result(state,artifact,row,context=replace(ctx,resource_access=scoped('B').as_dict()))
    if not empty:
        path.write_text('new version')
        with pytest.raises(TaskError):
            read_result(state,artifact,row,context=ctx)
