"""CDN file actions are local and bounded; neither copy nor download can generate video."""
import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock
from uuid import uuid4, uuid5, NAMESPACE_URL

import pytest
from tests.test_kie_mcp_bridge import bridge
from tests.test_task_execution_video_storage import storage
from services import kie_mcp_download as downloads
from services.handlers.native_video_storage import persist,object_key

DATA=b'\x00\x00\x00\x18ftypmp42'+b'video-content'
LOCAL='91ad863d-9889-4c99-9125-7d645ae2c03a'
URL='https://cdn.everydayai.com.cn/personal/7aaf08f8/videos/generated/agent/test-video.mp4'


def rpc(task=None):
    result={'state':'success','storage_state':'stored','video_urls':[URL],'local_task_id':LOCAL}
    if task:result.update(task)
    return Mock(return_value=result)


def cdn(monkeypatch,data=DATA):
    calls=[]
    class Response(io.BytesIO):
        headers={'Content-Length':str(len(data))}
    def open_request(request,timeout):
        calls.append(request)
        assert request.full_url==URL and not request.has_header('Authorization')
        return Response(data)
    monkeypatch.setattr(bridge.urllib.request,'build_opener',lambda *args:SimpleNamespace(open=open_request))
    return calls


def test_download_and_file_copy_reuse_verified_local_bytes(monkeypatch,tmp_path):
    calls=cdn(monkeypatch);copy=Mock()
    monkeypatch.setattr(bridge,'copy_file_clipboard',copy)
    monkeypatch.setattr(bridge.sys,'platform','darwin')
    lookup=rpc();args={'task_id':LOCAL}
    saved=bridge.local_video_action('download_video_file',args,lookup,cache_root=tmp_path/'cache',downloads_root=tmp_path/'downloads')
    copied=bridge.local_video_action('copy_video_file',args,lookup,cache_root=tmp_path/'cache',downloads_root=tmp_path/'downloads')
    assert saved['downloaded'] and copied['copied_file'] and copied['copied_link'] is False
    assert Path(saved['local_path']).read_bytes()==DATA
    assert saved['sha256']==copied['sha256']==hashlib.sha256(DATA).hexdigest()
    copy.assert_called_once_with(Path(copied['local_path']))
    assert len(calls)==1 and lookup.call_count==2
    assert all(c.args[0]=='get_video_task' for c in lookup.call_args_list)
    assert not saved['generation_submitted'] and not copied['generation_submitted']


@pytest.mark.parametrize('change',[{'storage_state':'pending'}, {'video_urls':['https://evil.example/video.mp4']},
    {'video_urls':[URL+'?token=secret']},{'video_urls':['http://cdn.everydayai.com.cn/personal/test.mp4']}])
def test_invalid_or_temporary_outputs_never_download(monkeypatch,tmp_path,change):
    network=Mock();monkeypatch.setattr(bridge.urllib.request,'build_opener',network)
    with pytest.raises(ValueError):bridge.local_video_action('download_video_file',{'task_id':LOCAL},rpc(change),cache_root=tmp_path)
    network.assert_not_called()


def test_incomplete_download_never_publishes_file(monkeypatch,tmp_path):
    cdn(monkeypatch,b'<html>failure</html>')
    with pytest.raises(ValueError):bridge.local_video_action('download_video_file',{'task_id':LOCAL},rpc(),cache_root=tmp_path/'cache',downloads_root=tmp_path/'out')
    assert not list((tmp_path/'cache').iterdir())
    assert not (tmp_path/'out').exists()


def test_existing_user_file_is_not_overwritten(monkeypatch,tmp_path):
    cdn(monkeypatch);out=tmp_path/'out';out.mkdir()
    existing=out/('kie-video-'+LOCAL+'-1.mp4');existing.write_bytes(DATA+b'user-change')
    with pytest.raises(ValueError,match='not overwritten'):
        bridge.local_video_action('download_video_file',{'task_id':LOCAL},rpc(),cache_root=tmp_path/'cache',downloads_root=out)
    assert existing.read_bytes()==DATA+b'user-change'


@pytest.mark.asyncio
async def test_prepare_repairs_legacy_headers_preserves_bytes_and_receipt(monkeypatch):
    local=uuid4();task,oss,objects=storage()
    task.update(id=str(uuid5(local,'0')),user_id=str(uuid5(NAMESPACE_URL,'everydayai:personal-kie-mcp')))
    output=await persist(oss,task,'https://provider.invalid/video')
    key=object_key(task)
    assert objects[key][1]['Content-Disposition'].startswith('attachment;')
    data,headers=objects[key];headers.pop('Content-Disposition')
    original_hash=output['content_sha256']
    def update(key,new_headers):
        old=objects[key][0]
        objects[key]=(old,{k.lower():v for k,v in new_headers.items()})
    oss.bucket.update_object_meta=Mock(side_effect=update)
    monkeypatch.setattr(downloads,'get_oss_service',lambda:oss)
    row={'id':local,'state':'success','storage_state':'stored','archived_urls':[output['url']]}
    result=await downloads.prepare(row,0)
    assert result['sha256']==original_hash and result['url']==output['url']
    assert objects[key][0]==data and objects[key][1]['content-disposition'].startswith('attachment;')
    await downloads.prepare(row,0)
    oss.bucket.update_object_meta.assert_called_once()
    oss.bucket.put_object.assert_called_once() # Only the fixture's original archive; no duplicate copy.
    oss._downloader.download.assert_awaited_once()


@pytest.mark.asyncio
async def test_prepare_rejects_foreign_archive_without_modifying_metadata(monkeypatch):
    monkeypatch.setattr(downloads,'get_oss_service',lambda:SimpleNamespace(get_url=lambda _:URL))
    with pytest.raises(ValueError,match='owned'):
        await downloads.prepare({'id':uuid4(),'state':'success','storage_state':'stored','archived_urls':['https://evil.example/v.mp4']},0)


def test_local_capabilities_are_bridge_metadata_not_remote_assumptions(monkeypatch):
    monkeypatch.setattr(bridge.sys,'platform','darwin')
    message={'method':'tools/call','params':{'name':'show_video'}}
    reply={'result':{'content':[{'type':'text','text':json.dumps({'local_task_id':LOCAL})}], '_meta':{'existing':'kept'}}}
    adapted=bridge.adapt_file_capabilities(message,reply)
    assert adapted['result']['_meta']['existing']=='kept'
    assert set(adapted['result']['_meta']['kie/local-file-actions']['tools'])=={'copy_video_file','download_video_file'}
    tools=bridge.adapt_tools({'method':'tools/list'},{'result':{'tools':[{'name':'get_video_task'}]}})['result']['tools']
    assert all(t['_meta']['ui']['visibility']==['app'] for t in tools[1:])
