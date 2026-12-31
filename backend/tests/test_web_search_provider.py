from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from services.agent.web_search.contracts import SearchProviderError, SearchResponse
from services.agent.web_search.doubao_provider import DoubaoSearchProvider
from services.agent.web_search.service import search_web


def _response(payload: dict, status_code: int = 200):
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = payload
    return response


def _http_client(response):
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.__aexit__.return_value = False
    client.post.return_value = response
    return client


@pytest.mark.asyncio
async def test_doubao_provider_requests_search_and_preserves_citation_evidence():
    answer = "规则从 2026 年 1 月起生效。"
    payload = {
        "status": "completed",
        "output": [
            {"type": "web_search_call", "action": {"queries": ["官方规则"], "query": "规则 生效"}},
            {"type": "message", "content": [{
                "type": "output_text", "text": answer,
                "annotations": [
                    {"type": "url_citation", "start_index": 0, "end_index": len(answer),
                     "title": "官方公告", "site_name": "政府网站",
                     "url": "https://example.gov.cn/rule",
                     "summary": "规则从 2026 年 1 月起生效。", "publish_time": "2026-01-02"},
                    {"type": "url_citation", "start_index": 0, "end_index": len(answer),
                     "title": "重复引用", "url": "https://example.gov.cn/rule"},
                    {"type": "url_citation", "title": "不允许", "url": "javascript:alert(1)"},
                ],
            }]},
        ],
        "usage": {"input_tokens": 50, "output_tokens": 80,
                  "tool_usage": {"web_search": 1, "mcp": 0}},
    }
    client = _http_client(_response(payload))
    provider = DoubaoSearchProvider(api_key="secret", base_url="https://ark.example/api/v3", model="fixture")

    with patch("services.agent.web_search.doubao_provider.httpx.AsyncClient", return_value=client) as factory:
        result = await provider.search("完整问题和条件", timeout=9.0)

    kwargs = factory.call_args.kwargs
    assert kwargs["headers"]["Authorization"] == "Bearer secret"
    assert kwargs["timeout"].read == 9.0
    request = client.post.await_args.kwargs["json"]
    assert request["tools"] == [{"type": "web_search", "sources": ["doubao"]}]
    assert request["thinking"] == {"type": "disabled"}
    assert request["store"] is False
    assert request["input"] == "完整问题和条件"
    assert request["model"] == "fixture"
    assert result.status == "success"
    assert result.search_requests == 1
    assert result.search_queries == ("官方规则", "规则 生效")
    assert len(result.sources) == 1
    assert result.sources[0].citation_spans == ((0, len(answer)),)
    assert result.sources[0].snippet == "规则从 2026 年 1 月起生效。"
    assert result.sources[0].published_at == "2026-01-02"
    assert result.usage["tool_usage"]["web_search"] == 1


@pytest.mark.asyncio
async def test_citation_offsets_are_adjusted_across_multiple_output_blocks():
    first, second = "第一句。", "第二句。"
    client = _http_client(_response({
        "status": "completed",
        "output": [{"type": "message", "content": [
            {"type": "output_text", "text": first, "annotations": [{
                "type": "url_citation", "start_index": 0, "end_index": len(first),
                "title": "来源一", "url": "https://example.com/one",
            }]},
            {"type": "output_text", "text": second, "annotations": [{
                "type": "url_citation", "start_index": 0, "end_index": len(second),
                "title": "来源二", "url": "https://example.com/two",
            }]},
        ]}],
    }))
    provider = DoubaoSearchProvider(api_key="secret", base_url="https://ark.example/api/v3", model="fixture")
    with patch("services.agent.web_search.doubao_provider.httpx.AsyncClient", return_value=client):
        result = await provider.search("查询", timeout=9.0)
    assert result.answer == f"{first}\n\n{second}"
    assert result.sources[0].citation_spans == ((0, len(first)),)
    assert result.sources[1].citation_spans == ((len(first) + 2, len(first) + 2 + len(second)),)


@pytest.mark.asyncio
async def test_doubao_answer_without_source_mapping_is_partial():
    client = _http_client(_response({
        "status": "completed",
        "output": [{"type": "message", "content":[{
            "type": "output_text", "text": "一个没有网页引证的摘要。", "annotations": [],
        }]}],
    }))
    provider = DoubaoSearchProvider(api_key="secret", base_url="https://ark.example/api/v3", model="fixture")
    with patch("services.agent.web_search.doubao_provider.httpx.AsyncClient", return_value=client):
        result = await provider.search("查询", timeout=9.0)
    assert result.status == "partial"
    assert result.status_reason == "no_citations"
    assert not result.sources


@pytest.mark.asyncio
async def test_successful_search_with_no_usable_result_is_empty():
    client = _http_client(_response({
        "status": "completed",
        "output": [{"type": "web_search_call", "action": {"queries": ["rare"]}}],
    }))
    provider = DoubaoSearchProvider(api_key="secret", base_url="https://ark.example/api/v3", model="fixture")
    with patch("services.agent.web_search.doubao_provider.httpx.AsyncClient", return_value=client):
        result = await provider.search("rare", timeout=9.0)
    assert result.status == "empty"
    assert result.search_requests == 1


@pytest.mark.asyncio
async def test_failed_search_call_is_not_misreported_as_empty_even_if_usage_counts_it():
    client = _http_client(_response({
        "status": "completed",
        "output": [{"type": "web_search_call", "status": "failed",
                    "action": {"queries": ["rare"]}}],
        "usage": {"tool_usage": {"web_search": 1}},
    }))
    provider = DoubaoSearchProvider(api_key="secret", base_url="https://ark.example/api/v3", model="fixture")
    with patch("services.agent.web_search.doubao_provider.httpx.AsyncClient", return_value=client):
        with pytest.raises(SearchProviderError, match="没有返回可用内容"):
            await provider.search("rare", timeout=9.0)


@pytest.mark.asyncio
async def test_source_limit_is_reported_as_partial_instead_of_silently_dropping_citations():
    answer = "多来源结论。"
    annotations = [
        {"type": "url_citation", "start_index": 0, "end_index": len(answer),
         "title": f"来源 {index}", "url": f"https://example.com/{index}"}
        for index in range(9)
    ]
    client = _http_client(_response({
        "status": "completed",
        "output": [{"type": "message", "content":[{
            "type": "output_text", "text": answer, "annotations": annotations,
        }]}],
    }))
    provider = DoubaoSearchProvider(api_key="secret", base_url="https://ark.example/api/v3", model="fixture")
    with patch("services.agent.web_search.doubao_provider.httpx.AsyncClient", return_value=client):
        result = await provider.search("查询", timeout=9.0)
    assert len(result.sources) == 8
    assert result.status == "partial"
    assert result.status_reason == "source_limit"
    assert result.sources_truncated


@pytest.mark.asyncio
async def test_incomplete_response_keeps_deliverable_evidence_as_partial():
    answer = "已核实的部分结论。"
    client = _http_client(_response({
        "status": "incomplete",
        "output": [{"type": "message", "content":[{
            "type": "output_text", "text": answer, "annotations": [{
                "type": "url_citation", "start_index": 0, "end_index": len(answer),
                "title": "来源", "url": "https://example.com/source",
            }],
        }]}],
    }))
    provider = DoubaoSearchProvider(api_key="secret", base_url="https://ark.example/api/v3", model="fixture")
    with patch("services.agent.web_search.doubao_provider.httpx.AsyncClient", return_value=client):
        result = await provider.search("查询", timeout=9.0)
    assert result.answer == answer
    assert result.sources
    assert result.status == "partial"
    assert result.status_reason == "response_incomplete"


@pytest.mark.asyncio
@pytest.mark.parametrize(("status_code", "expected"), [
    (401, "API Key 鉴权失败"),
    (403, "搜索服务开通状态及账号权限"),
    (429, "额度不足"),
    (503, "暂时不可用"),
])
async def test_provider_http_failures_are_explicit_and_never_claim_empty(status_code, expected):
    client = _http_client(_response({}, status_code))
    provider = DoubaoSearchProvider(api_key="secret", base_url="https://ark.example/api/v3", model="fixture")
    with patch("services.agent.web_search.doubao_provider.httpx.AsyncClient", return_value=client):
        with pytest.raises(SearchProviderError, match=expected):
            await provider.search("query", timeout=9.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(("code", "expected"), [
    ("PathNotFound", "API 路径不存在"),
    ("ModelNotOpen", "尚未开通当前模型"),
    ("InvalidEndpointOrModel.ModelIDAccessDisabled", "不能通过模型 ID 调用"),
    ("InvalidEndpointOrModel.NotFound", "模型或推理接入点不存在"),
    ("NewProviderCode", "方舟错误码：NewProviderCode"),
    ("unsafe code", "HTTP 404"),
])
async def test_provider_404_exposes_only_safe_actionable_error_code(code, expected):
    client = _http_client(_response({
        "error": {"code": code, "message": "private provider details must stay hidden"},
    }, 404))
    provider = DoubaoSearchProvider(api_key="secret", base_url="https://ark.example/api/v3", model="fixture")
    with patch("services.agent.web_search.doubao_provider.httpx.AsyncClient", return_value=client):
        with pytest.raises(SearchProviderError) as caught:
            await provider.search("query", timeout=9.0)
    assert expected in str(caught.value)
    assert "private provider details" not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(("status_code", "code", "expected", "not_expected"), [
    (401, "AuthenticationError", "WEB_SEARCH_ARK_API_KEY", "开通管理"),
    (403, "AccessDenied", "开通管理 → 应用组件库 → 豆包搜索", "凭证无效"),
    (403, "NewPermissionCode", "账号权限", "凭证无效"),
    (403, "unsafe code", "HTTP 403", "unsafe code"),
])
async def test_authentication_and_search_activation_failures_are_distinguished(
    status_code, code, expected, not_expected,
):
    # The live model-only request succeeds, while web_search returns this 403.
    # Provider messages may contain private details and must never be copied.
    client = _http_client(_response({"error": {
        "code": code,
        "message": "Access denied for web search. private-token-do-not-expose",
    }}, status_code))
    provider = DoubaoSearchProvider(api_key="secret", base_url="https://ark.example/api/v3", model="fixture")
    with patch("services.agent.web_search.doubao_provider.httpx.AsyncClient", return_value=client):
        with pytest.raises(SearchProviderError) as caught:
            await provider.search("query", timeout=9.0)
    message = str(caught.value)
    assert expected in message
    assert not_expected not in message
    assert "private-token-do-not-expose" not in message
    assert f"HTTP {status_code}" in message
    if code != "unsafe code":
        assert code in message
    assert caught.value.retryable is False


@pytest.mark.asyncio
async def test_provider_timeout_keeps_timeout_semantics():
    client = _http_client(None)
    client.post.side_effect = httpx.ReadTimeout("fixture")
    provider = DoubaoSearchProvider(api_key="secret", base_url="https://ark.example/api/v3", model="fixture")
    with patch("services.agent.web_search.doubao_provider.httpx.AsyncClient", return_value=client):
        with pytest.raises(SearchProviderError) as caught:
            await provider.search("query", timeout=2.0)
    assert caught.value.status == "timeout"
    assert caught.value.retryable


@pytest.mark.asyncio
async def test_auto_provider_selects_doubao_when_configured_and_does_not_double_search_on_failure():
    settings = SimpleNamespace(
        web_search_provider="auto", web_search_ark_api_key="configured",
        web_search_ark_base_url="https://ark.example/api/v3", web_search_ark_model="fixture",
    )
    provider = MagicMock()
    provider.search = AsyncMock(side_effect=SearchProviderError("quota exhausted"))
    legacy = AsyncMock()
    with patch("core.config.get_settings", return_value=settings), \
         patch("services.agent.web_search.service.DoubaoSearchProvider", return_value=provider), \
         patch("services.agent.web_search_engine.search_with_grounding", legacy):
        with pytest.raises(SearchProviderError, match="quota exhausted"):
            await search_web("query", timeout=8.0)
    provider.search.assert_awaited_once()
    assert provider.search.await_args.args == ("query",)
    assert 0 < provider.search.await_args.kwargs["timeout"] <= 8.0
    legacy.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_provider_keeps_legacy_path_when_no_ark_key_is_configured():
    settings = SimpleNamespace(
        web_search_provider="auto", web_search_ark_api_key=None,
        web_search_ark_base_url="https://ark.example/api/v3", web_search_ark_model="fixture",
        kie_api_key="configured", dashscope_api_key=None,
    )
    legacy = AsyncMock(return_value={"content": "summary", "sources": [], "search_queries": ["q"]})
    with patch("core.config.get_settings", return_value=settings), \
         patch("services.agent.web_search_engine.search_with_grounding", legacy):
        result = await search_web("query", timeout=8.0)
    assert result.status == "partial"
    assert result.provider == "legacy_grounding"
    legacy.assert_awaited_once_with("query")


@pytest.mark.asyncio
async def test_explicit_doubao_mode_without_key_fails_before_any_provider_call():
    settings = SimpleNamespace(
        web_search_provider="doubao", web_search_ark_api_key=None,
        web_search_ark_base_url="https://ark.example/api/v3", web_search_ark_model="fixture",
    )
    legacy = AsyncMock()
    with patch("core.config.get_settings", return_value=settings), \
         patch("services.agent.web_search_engine.search_with_grounding", legacy):
        with pytest.raises(SearchProviderError, match="WEB_SEARCH_ARK_API_KEY"):
            await search_web("query", timeout=8.0)
    legacy.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("count,truncated", [(8, False), (9, True)])
async def test_legacy_reports_only_valid_source_overflow_without_implying_citations(count, truncated):
    from services.agent.tool_executor import ToolExecutor

    query = "杭州市气象台 2026年4月1日天气"
    settings = SimpleNamespace(web_search_provider="legacy", web_search_ark_api_key=None,
                               kie_api_key="configured", dashscope_api_key=None)
    urls = [f"https://weather.example/{i}" for i in range(1, count + 1)]
    sources = [{"url": "not-a-url"}, None, *(
        {"url": url, "published_at": "2026-04-01"} for url in urls
    )]
    legacy = AsyncMock(return_value={"content": "天气预报", "sources": sources})
    with patch("core.config.get_settings", return_value=settings), \
         patch("services.agent.web_search_engine.search_with_grounding", legacy):
        result = await ToolExecutor._web_search(SimpleNamespace(execution_budget=None), {"query": query})

    legacy.assert_awaited_once_with(query)
    assert result.status == "partial"
    assert result.metadata["status_reason"] == "sources_unmapped"
    assert result.metadata["sources_truncated"] is truncated
    assert [row["url"] for row in result.metadata["sources"]] == urls[:8]
    assert "2026-04-01" in result.summary and "[S8]" in result.summary and "[S9]" not in result.summary
    assert ("超过返回上限" in result.summary) is truncated
    assert "可验证映射" in result.summary and "〔S" not in result.summary


@pytest.mark.asyncio
async def test_legacy_ambiguous_none_is_error_not_empty():
    settings = SimpleNamespace(
        web_search_provider="legacy", web_search_ark_api_key=None,
        web_search_ark_base_url="https://ark.example/api/v3", web_search_ark_model="fixture",
        kie_api_key="configured", dashscope_api_key=None,
    )
    legacy = AsyncMock(return_value=None)
    with patch("core.config.get_settings", return_value=settings), \
         patch("services.agent.web_search_engine.search_with_grounding", legacy):
        with pytest.raises(SearchProviderError, match="没有返回可用结果"):
            await search_web("query", timeout=8.0)


@pytest.mark.asyncio
async def test_legacy_without_credentials_reports_configuration_error_without_request():
    settings = SimpleNamespace(
        web_search_provider="legacy", web_search_ark_api_key=None,
        web_search_ark_base_url="https://ark.example/api/v3", web_search_ark_model="fixture",
        kie_api_key=None, dashscope_api_key=None,
    )
    with patch("core.config.get_settings", return_value=settings), \
         patch("services.agent.web_search_engine.search_with_grounding", new_callable=AsyncMock) as legacy:
        with pytest.raises(SearchProviderError, match="未配置可用的网页搜索凭证"):
            await search_web("query", timeout=8.0)
    legacy.assert_not_awaited()


@pytest.mark.asyncio
async def test_search_provider_concurrency_is_capped_per_process():
    settings = SimpleNamespace(
        web_search_provider="auto", web_search_ark_api_key="configured",
        web_search_ark_base_url="https://ark.example/api/v3", web_search_ark_model="fixture",
    )
    active = 0
    peak = 0

    class SlowProvider:
        async def search(self, query: str, *, timeout: float):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            return SearchResponse(answer=query, status="partial")

    provider = SlowProvider()
    with patch("core.config.get_settings", return_value=settings), \
         patch("services.agent.web_search.service.DoubaoSearchProvider", return_value=provider):
        await asyncio.gather(*(search_web(f"query-{index}", timeout=2.0) for index in range(8)))
    assert peak == 3


@pytest.mark.asyncio
async def test_search_wall_deadline_cancels_provider_and_releases_slot_without_retry():
    settings = SimpleNamespace(
        web_search_provider="doubao", web_search_ark_api_key="configured",
        web_search_ark_base_url="https://ark.example/api/v3", web_search_ark_model="fixture",
    )
    cancelled = asyncio.Event()
    slots = asyncio.Semaphore(1)

    async def stalls_between_network_phases(query, *, timeout):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    provider = MagicMock()
    provider.search = AsyncMock(side_effect=stalls_between_network_phases)
    legacy = AsyncMock()
    with patch("core.config.get_settings", return_value=settings), \
         patch("services.agent.web_search.service._SEARCH_SLOTS", slots), \
         patch("services.agent.web_search.service.DoubaoSearchProvider", return_value=provider), \
         patch("services.agent.web_search_engine.search_with_grounding", legacy):
        with pytest.raises(SearchProviderError) as caught:
            await search_web("slow query", timeout=0.03)
        assert caught.value.status == "timeout"
        assert cancelled.is_set()
        provider.search.assert_awaited_once()
        legacy.assert_not_awaited()

        provider.search.side_effect = None
        provider.search.return_value = SearchResponse(answer="next result", status="partial")
        result = await search_web("next query", timeout=0.2)
        assert result.answer == "next result"


@pytest.mark.asyncio
async def test_queue_wait_consumes_provider_deadline_instead_of_resetting_budget():
    settings = SimpleNamespace(
        web_search_provider="doubao", web_search_ark_api_key="configured",
        web_search_ark_base_url="https://ark.example/api/v3", web_search_ark_model="fixture",
    )
    slots = asyncio.Semaphore(1)
    await slots.acquire()

    async def release_later():
        await asyncio.sleep(0.02)
        slots.release()

    provider = MagicMock()
    provider.search = AsyncMock(return_value=SearchResponse(answer="result", status="partial"))
    release = asyncio.create_task(release_later())
    with patch("core.config.get_settings", return_value=settings), \
         patch("services.agent.web_search.service._SEARCH_SLOTS", slots), \
         patch("services.agent.web_search.service.DoubaoSearchProvider", return_value=provider):
        await search_web("queued query", timeout=0.2)
    await release
    assert 0 < provider.search.await_args.kwargs["timeout"] < 0.19


@pytest.mark.asyncio
async def test_external_cancellation_propagates_and_releases_search_slot():
    settings = SimpleNamespace(
        web_search_provider="doubao", web_search_ark_api_key="configured",
        web_search_ark_base_url="https://ark.example/api/v3", web_search_ark_model="fixture",
    )
    entered = asyncio.Event()
    cancelled = asyncio.Event()
    slots = asyncio.Semaphore(1)

    async def pending(query, *, timeout):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    provider = MagicMock()
    provider.search = AsyncMock(side_effect=pending)
    with patch("core.config.get_settings", return_value=settings), \
         patch("services.agent.web_search.service._SEARCH_SLOTS", slots), \
         patch("services.agent.web_search.service.DoubaoSearchProvider", return_value=provider):
        task = asyncio.create_task(search_web("cancelled query", timeout=0.2))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cancelled.is_set()
        await asyncio.wait_for(slots.acquire(), timeout=0.1)
        slots.release()


@pytest.mark.parametrize("url", [
    "https://user:FAKE_CANARY@example.org/",
    "https://example.org:65536/test",
    "https://example.org:0/test",
    "https://bad host.example/",
    "https://[invalid/",
    "https://example.org/\nunsafe",
    "javascript:alert(1)",
    "https://example.org/?id=1&%61CCESS%5FToken=FAKE_CANARY&id=2",
    "https://example.org/?token=a&token=FAKE_CANARY",
    "https://example.org/?X-Amz-Signature=FAKE_CANARY",
    "https://example.org/?api-key=FAKE_CANARY",
    "https://example.org/?x-oss-credential=FAKE_CANARY",
    "https://example.org/?access_key_secret=FAKE_CANARY",
    "https://example.org/?secret_access_key=FAKE_CANARY",
    "https://example.org/#access_token=FAKE_CANARY",
    "https://example.org/#/view?id=1&xsec_token=FAKE_CANARY",
    "https://example.org/" + "x" * 1024,
])
def test_reject_unsafe_source_links(url):
    from services.agent.source_links import source_link

    assert not source_link(url, max_chars=1024).url


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["legacy", "doubao", "direct"])
@pytest.mark.parametrize("mixed", [False, True])
async def test_withheld_sources_are_partial_and_do_not_shift_citations(path, mixed):
    from services.agent.tool_executor import ToolExecutor
    from services.agent.web_search.contracts import SearchSource
    from services.agent.web_search.service import _search_legacy

    safe = "https://example.org/watch?v=AbC&q=%E4%B8%AD+X&id=3&id=4#chapter-2"
    urls = ["https://example.org/?access_token=FAKE_CANARY"]
    if mixed:
        urls.append(safe)
    answer = "甲乙" if mixed or path == "legacy" else ""
    if path == "legacy":
        payload = {"content": answer, "sources": [{"url": url} for url in urls]}
        with patch("services.agent.web_search_engine.search_with_grounding", AsyncMock(return_value=payload)):
            response = await _search_legacy("query", timeout=2)
    elif path == "doubao":
        annotations = [
            {"type": "url_citation", "url": url, "start_index": i, "end_index": i + 1}
            for i, url in enumerate(urls)
        ]
        client = _http_client(_response({"output": [
            {"type": "web_search_call"},
            {"type": "message", "content": [
                {"type": "output_text", "text": answer, "annotations": annotations},
            ]},
        ]}))
        provider = DoubaoSearchProvider(api_key="fixture", base_url="https://example.org", model="fixture")
        with patch("services.agent.web_search.doubao_provider.httpx.AsyncClient", return_value=client):
            response = await provider.search("query", timeout=2)
        assert response.status == "partial"
    else:
        response = SearchResponse(answer=answer, sources=tuple(
            SearchSource(title="", url=url, citation_spans=((i, i + 1),)) for i, url in enumerate(urls)
        ))
    with patch("services.agent.web_search.service.search_web", AsyncMock(return_value=response)):
        result = await ToolExecutor._web_search(SimpleNamespace(execution_budget=None), {"query": "query"})
    assert result.status == "partial"
    assert result.metadata["sources_withheld"] and not result.metadata["sources_truncated"]
    assert "已隐藏" in result.summary and "没有找到" not in result.summary
    assert "FAKE_CANARY" not in str((result.metadata, result.to_message_content(), result.to_tool_content()))
    rows = result.metadata["sources"]
    if mixed:
        assert len(rows) == 1 and rows[0]["url"] == safe and rows[0]["id"] == "S1"
        assert safe in result.summary and "[S2]" not in result.summary
        if path != "legacy":
            assert "甲乙〔S1〕" in result.summary and rows[0]["citation_spans"] == [[1, 2]]
    else:
        assert not rows and "[S1]" not in result.summary
