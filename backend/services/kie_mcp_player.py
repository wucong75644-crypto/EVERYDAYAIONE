"""Read-only MCP Apps player; no account credentials or paid actions in the view."""
import json
from pathlib import Path
from urllib.parse import urlsplit
from mcp.server.fastmcp import FastMCP
from mcp import types

PLAYER_URI = 'ui://kie-video/player-v3.html'
PREVIOUS_PLAYER_URI = 'ui://kie-video/player-v2.html'
LEGACY_PLAYER_URI = 'ui://kie-video/player-v1.html'
MEDIA_ORIGIN = 'https://cdn.everydayai.com.cn'
# Only known KIE result hosts, never arbitrary model-supplied origins or wildcard CSP.
PREVIEW_ORIGINS = ('https://tempfile.aiquickdraw.com',)


def player_html():
    from services.kie_mcp_events import watch_origin
    origin = watch_origin()
    return Path(__file__).with_name('kie_mcp_player.html').read_text().replace(
        '__PLAYER_MEDIA_ORIGINS__', json.dumps([MEDIA_ORIGIN, *PREVIEW_ORIGINS])).replace('__PLAYER_WATCH_ORIGINS__', json.dumps([origin] if origin else []))


def playable_urls(urls, *, preview=False):
    result = []
    for value in urls:
        if not isinstance(value, str):
            continue
        try:
            parsed = urlsplit(value)
            if (parsed.scheme == 'https' and parsed.netloc == 'cdn.everydayai.com.cn'
                    and parsed.path.startswith('/personal/') and parsed.path.endswith('.mp4')
                    and not parsed.query and not parsed.fragment):
                result.append(value)
            elif (preview and parsed.scheme == 'https' and 'https://'+parsed.netloc in PREVIEW_ORIGINS
                  and not parsed.username and not parsed.password and parsed.path.endswith('.mp4') and not parsed.fragment):
                result.append(value)
        except ValueError:
            continue
    return result


class PlayerMCP(FastMCP):
    """Small SDK 1.12 adapter for resource metadata, absent in FastMCP decorators."""

    async def list_tools(self):
        tools = await super().list_tools()
        for tool in tools:
            if tool.name in ('report_video_playback','prepare_video_download'):
                tool.meta = {'ui': {'visibility': ['app']}}
            if tool.name == 'get_video_task':
                tool.meta = {'ui': {'visibility': ['model', 'app']}}
            if tool.name in ('create_video', 'show_video'):
                tool.meta = {'ui': {'resourceUri': PLAYER_URI},
                             'openai/ui': {'preferredModelDisplayMode': 'inline'}}
                if tool.name == 'create_video':
                    tool.meta['ui']['visibility'] = ['model']
        return tools

    async def list_resources(self):
        resources = await super().list_resources()
        for resource in resources:
            if str(resource.uri) == PLAYER_URI:
                resource.mimeType = "text/html;profile=mcp-app"
        return resources

    def _setup_handlers(self):
        super()._setup_handlers()
        original_call = self._mcp_server.request_handlers[types.CallToolRequest]

        async def call(request):
            response = await original_call(request)
            result = response.root
            if request.params.name in ('create_video', 'get_video_task', 'show_video') and not result.isError:
                data = result.structuredContent
                if data is None:
                    try:
                        data = json.loads(next(c.text for c in result.content if c.type == 'text'))
                    except (ValueError, StopIteration):
                        data = {}
                if data.get('local_task_id'):
                    from services.kie_mcp_events import watch_descriptor
                    try:
                        watch = watch_descriptor(data['local_task_id'])
                    except (ValueError, TypeError, AttributeError):
                        # Optional live updates must never hide a durable creation receipt.
                        watch = None
                    if watch:
                        result.meta = {**(result.meta or {}), 'kie/task-watch': watch}
                    try:
                        from services.kie_mcp_playback import descriptor
                        kind = ('original' if request.params.name=='create_video' and not data.get('reused') else
                                'redisplay' if request.params.name in ('create_video','show_video') else 'unbound')
                        playback = await descriptor(data['local_task_id'], kind)
                        result.meta = {**(result.meta or {}), 'kie/player-report': playback}
                    except Exception:
                        # Observation failure must never hide creation receipts or block playback.
                        pass
            return response
        self._mcp_server.request_handlers[types.CallToolRequest] = call
        original = self._mcp_server.request_handlers[types.ReadResourceRequest]

        async def read(request):
            if str(request.params.uri) not in (PLAYER_URI, PREVIOUS_PLAYER_URI, LEGACY_PLAYER_URI):
                return await original(request)
            from services.kie_mcp_events import watch_origin
            origin = watch_origin()
            return types.ServerResult(types.ReadResourceResult(contents=[types.TextResourceContents(
                uri=request.params.uri, mimeType='text/html;profile=mcp-app',
                text=player_html(),
                _meta={'ui': {'prefersBorder': False, 'csp': {
                    'resourceDomains': [MEDIA_ORIGIN, *PREVIEW_ORIGINS], 'connectDomains': [origin] if origin else []}}},
            )]))
        self._mcp_server.request_handlers[types.ReadResourceRequest] = read
