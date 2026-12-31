"""One public tool, operation-specific routing and one caller deadline."""
import asyncio
import time
from urllib.parse import parse_qs, urlsplit

import httpx

from .contracts import ReachError, ReachRequest, READ_ACTIONS, platform_for_url
from .network import PublicHTTP
from .pagination import parse_cursor
from .public_adapters import read_web, read_rss, github, exa, youtube, youtube_comments
from .runner import ToolRunner


def platform_enabled(configured: str, platform: str) -> bool:
    return platform in {value.strip() for value in configured.split(',')}


def resolve(request):
    request = request.model_copy()
    if request.platform == 'auto':
        request.platform = platform_for_url(request.url) if request.url else 'exa'
    elif request.url and request.platform not in {'web', 'rss'} and platform_for_url(request.url) != request.platform:
        raise ReachError('INVALID_URL', '目标链接与指定平台不匹配')
    if request.action == 'auto':
        request.action = ('transcript' if request.platform in {'youtube', 'bilibili'} else 'read') if request.url else 'search'
    if request.platform == 'bilibili' and request.action == 'transcript':
        parts = parse_qs(urlsplit(request.url).query, keep_blank_values=True).get('p', [])
        if any(part != '1' for part in parts):
            raise ReachError('UNSUPPORTED_OPERATION', '当前仅支持B站第1分P字幕，请核对视频链接')
    if request.action == 'search' and not request.query.strip():
        raise ReachError('QUERY_REQUIRED', '搜索需要非空 query。请只填写允许对外检索的关键词，不要发送整段任务。')
    supported = {'web': {'read'}, 'rss': {'read'}, 'github': {'search', 'read', 'read_comments'},
                 'youtube': {'search', 'read', 'transcript', 'read_comments'}, 'exa': {'search'},
                 'bilibili': {'search', 'read', 'transcript', 'read_comments'},
                 'xiaohongshu': {'search', 'read', 'read_comments'},
                 'twitter': {'search', 'read', 'read_comments'},
                 'reddit': {'search', 'read', 'read_comments'}}
    if request.cursor and request.action not in {'read', 'transcript', 'read_comments'}:
        raise ReachError('INVALID_CURSOR', '只有读取操作可以使用cursor')
    if request.cursor:
        parse_cursor(request.cursor)
    from .xhs_commerce import commerce_target
    shop_page = request.platform == 'xiaohongshu' and request.action == 'read' and (commerce_target(request.url) or ('',))[0] == 'shop'
    if shop_page and 'max_results' not in request.model_fields_set:
        request.max_results = 10
    if request.page != 1 and not (shop_page or (request.action == 'read_comments' and request.platform in {'bilibili', 'xiaohongshu'})):
        raise ReachError('UNSUPPORTED_OPERATION', '该链接或操作不支持列表翻页，请使用cursor续读文本')
    if request.action not in supported[request.platform]:
        raise ReachError('UNSUPPORTED_OPERATION', '该平台尚未启用此操作')
    if request.action != 'search' and not request.url:
        raise ReachError('INVALID_URL', '读取操作需要目标链接')
    return request


async def execute(request: ReachRequest, settings, *, timeout, connection=None, exa_api_key=None):
    started = time.monotonic()
    return await _execute_resolved(resolve(request), settings, timeout=timeout, connection=connection,
                                   exa_api_key=exa_api_key, started=started)


async def _execute_resolved(request: ReachRequest, settings, *, timeout, connection=None,
                            exa_api_key=None, started=None):
    if started is None:
        started = time.monotonic()
    if not platform_enabled(settings.agent_reach_platforms, request.platform):
        raise ReachError('CONFIG_REQUIRED', '该渠道尚未启用或完成配置')
    http, runner = PublicHTTP(timeout=min(timeout, settings.agent_reach_timeout_seconds)), ToolRunner(settings.agent_reach_bin_dir)

    async def operation():
        if request.platform == 'web':
            return await read_web(request, http)
        if request.platform == 'rss':
            return await read_rss(request, http)
        if request.platform == 'github':
            return await github(request, http)
        if request.platform == 'exa':
            return await exa(request, http, exa_api_key if exa_api_key is not None else settings.agent_reach_exa_api_key)
        if request.platform == 'youtube':
            if request.action == 'read_comments':
                return await youtube_comments(request, http, settings.agent_reach_youtube_api_key, connection)
            return await youtube(request, runner, http)
        if request.platform == 'xiaohongshu':
            from .xhs_adapter import XHSAdapter
            from .login_providers import xhs_origins
            return await XHSAdapter(xhs_origins(settings), connection).read(request)
        from .social_adapters import query_social
        return await query_social(request, runner, connection)

    try:
        result = await asyncio.wait_for(operation(), timeout=max(0, timeout))
    except (asyncio.TimeoutError, httpx.TimeoutException):
        raise ReachError('BUDGET_EXHAUSTED', '查询超过本次工具时间预算', retryable=True) from None
    except (httpx.HTTPError, OSError):
        raise ReachError('NETWORK_ERROR', '渠道网络或执行环境不可用', retryable=True) from None
    except (ValueError, KeyError, TypeError):
        raise ReachError('UPSTREAM_CHANGED', '上游资料格式变化，尚未取得可验证结果') from None
    response = result.to_agent_result(request)
    response.metadata['elapsed_ms'] = int((time.monotonic() - started) * 1000)
    return response
