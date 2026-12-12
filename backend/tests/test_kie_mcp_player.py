from unittest.mock import AsyncMock
import pytest
from mcp import types
from services import kie_video_mcp as service
from services.kie_mcp_player import PLAYER_URI, playable_urls, PREVIEW_ORIGINS, player_html

URL = 'https://cdn.everydayai.com.cn/personal/test/video.mp4'

@pytest.mark.asyncio
async def test_player_protocol_and_readonly_result(monkeypatch):
    query = AsyncMock(return_value={'task_id':'known', 'state':'success', 'video_urls':[URL], 'storage_state':'stored'})
    monkeypatch.setattr(service, 'get_video_task', query)
    tool = next(t for t in await service.mcp.list_tools() if t.name == 'show_video')
    assert tool.meta['ui']['resourceUri'] == PLAYER_URI
    assert tool.annotations.readOnlyHint is True
    result = await service.show_video('known')
    assert result['video_urls'] == [URL]
    query.assert_awaited_once_with('known')
    handler = service.mcp._mcp_server.request_handlers[types.ReadResourceRequest]
    response = await handler(types.ReadResourceRequest(method='resources/read', params=types.ReadResourceRequestParams(uri=PLAYER_URI)))
    resource = response.root.contents[0]
    assert resource.mimeType == 'text/html;profile=mcp-app'
    assert resource.meta['ui']['prefersBorder'] is False
    assert resource.meta['ui']['csp']['resourceDomains'] == ['https://cdn.everydayai.com.cn', *PREVIEW_ORIGINS]
    assert '<video ' in resource.text
    assert 'ui/notifications/tool-result' in resource.text
    assert 'vendor-secret' not in resource.text


def test_player_rejects_external_or_credential_urls():
    assert playable_urls([URL, 'javascript:alert(1)', 'https://cdn.everydayai.com.cn.evil/personal/x.mp4',
                          'https://user@cdn.everydayai.com.cn/personal/x.mp4',
                          URL+'?token=private', 'https://cdn.everydayai.com.cn/other/x.mp4']) == [URL]


def test_temporary_preview_is_allowlisted_and_not_permanent():
    url='https://tempfile.aiquickdraw.com/wan26/result.mp4'
    assert playable_urls([url])==[]
    assert playable_urls([url],preview=True)==[url]
    assert playable_urls(['https://evil.example/result.mp4','https://user:pass@tempfile.aiquickdraw.com/x.mp4',
                          'https://tempfile.aiquickdraw.com.evil/x.mp4'],preview=True)==[]


@pytest.mark.asyncio
async def test_show_previews_before_storage_and_exposes_readonly_refresh(monkeypatch):
    url='https://tempfile.aiquickdraw.com/wan26/result.mp4'
    monkeypatch.setattr(service,'get_video_task',AsyncMock(return_value={'task_id':'vendor','local_task_id':'stable-local',
        'state':'success','video_urls':[url],'storage_state':'retry','archive_recovery':{'attempts':2}}))
    result=await service.show_video('vendor')
    assert result['video_urls']==[url] and result['refresh']['tool']=='get_video_task'
    assert result['refresh']['task_id']=='stable-local' and result['refresh']['enabled']
    assert result['archive_recovery']['attempts']==2
    tools=await service.mcp.list_tools()
    assert next(t for t in tools if t.name=='get_video_task').meta['ui']['visibility']==['model','app']


@pytest.mark.asyncio
async def test_creation_mounts_player_without_allowing_paid_calls_from_app():
    tools=await service.mcp.list_tools()
    create=next(t for t in tools if t.name=='create_video')
    assert create.meta['ui']['resourceUri']==PLAYER_URI
    assert create.meta['ui']['visibility']==['model']
    assert not create.annotations.readOnlyHint
    html=player_html()
    assert 'ui/notifications/tool-input' in html
    assert "name:'get_video_task'" in html and "name:'create_video'" not in html


@pytest.mark.asyncio
async def test_legacy_resource_uri_remains_readable_but_new_tools_use_version_two():
    from services.kie_mcp_player import LEGACY_PLAYER_URI
    tools=await service.mcp.list_tools()
    assert next(t for t in tools if t.name=='create_video').meta['ui']['resourceUri']==PLAYER_URI
    assert PLAYER_URI!=LEGACY_PLAYER_URI
    handler=service.mcp._mcp_server.request_handlers[types.ReadResourceRequest]
    result=await handler(types.ReadResourceRequest(method='resources/read',params=types.ReadResourceRequestParams(uri=LEGACY_PLAYER_URI)))
    assert str(result.root.contents[0].uri)==LEGACY_PLAYER_URI
    assert 'report_video_playback' in result.root.contents[0].text
