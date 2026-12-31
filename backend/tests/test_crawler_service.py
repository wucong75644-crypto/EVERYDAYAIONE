"""
CrawlerService + crawler_tools 单元测试

覆盖：CrawlerService 所有方法、CrawlItem/CrawlResult 数据模型、
      错误类层次、crawler_tools 工具定义与验证、_safe_int 辅助函数
"""

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

backend_dir = Path(__file__).parent.parent
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

from services.crawler.models import (
    PLATFORM_NAMES,
    SUPPORTED_PLATFORMS,
    CrawlItem,
    CrawlResult,
)
from services.crawler.errors import (
    CrawlFailure,
    CrawlerError,
    CrawlerLoginRequiredError,
    CrawlerNotInstalledError,
    CrawlerProcessError,
    CrawlerTimeoutError,
)
from services.crawler.service import CrawlerService, _safe_int
from core.config import Settings


# ============================================================
# Helpers
# ============================================================


def _make_service(**overrides) -> CrawlerService:
    """创建 CrawlerService 实例（mock Settings）"""
    defaults = {
        "crawler_dir": "/tmp/fake_crawler",
        "crawler_timeout": 60,
        "crawler_max_notes": 20,
        "crawler_headless": True,
        "crawler_login_type": "cookie",
        "crawler_cookies_xhs": "web_session=abc",
        "crawler_cookies_dy": None,
        "crawler_cookies_ks": None,
        "crawler_cookies_bili": None,
        "crawler_cookies_wb": None,
        "crawler_cookies_tieba": None,
        "crawler_cookies_zhihu": None,
    }
    defaults.update(overrides)
    mock_settings = MagicMock(**defaults)
    with patch("services.crawler.service.get_settings", return_value=mock_settings):
        return CrawlerService()


def _sample_item(**overrides) -> CrawlItem:
    defaults = {
        "platform": "xhs",
        "title": "测试标题",
        "content": "测试内容",
        "author": "测试作者",
        "liked_count": 100,
    }
    defaults.update(overrides)
    return CrawlItem(**defaults)


# ============================================================
# TestSafeInt
# ============================================================


def test_default_crawler_dir_is_relative_to_backend_working_directory():
    assert Settings.model_fields["crawler_dir"].default == "external/mediacrawler"


class TestSafeInt:

    def test_normal_int(self):
        assert _safe_int(42) == 42

    def test_string_int(self):
        assert _safe_int("123") == 123

    def test_none(self):
        assert _safe_int(None) == 0

    def test_invalid_string(self):
        assert _safe_int("abc") == 0

    def test_empty_string(self):
        assert _safe_int("") == 0

    def test_float_string(self):
        assert _safe_int("3.14") == 0


# ============================================================
# TestModels
# ============================================================


class TestModels:

    def test_supported_platforms_count(self):
        assert len(SUPPORTED_PLATFORMS) == 7

    def test_platform_names_match(self):
        for code in SUPPORTED_PLATFORMS:
            assert code in PLATFORM_NAMES

    def test_crawl_item_defaults(self):
        item = CrawlItem(platform="xhs", title="标题")
        assert item.content == ""
        assert item.author == ""
        assert item.liked_count == 0
        assert item.images == []
        assert item.tags == []

    def test_crawl_result_defaults(self):
        result = CrawlResult(platform="xhs")
        assert result.items == []
        assert result.total_found == 0
        assert result.error is None

    def test_crawl_result_with_error(self):
        result = CrawlResult(platform="dy", error="超时")
        assert result.error == "超时"


# ============================================================
# TestErrors
# ============================================================


class TestErrors:

    def test_hierarchy(self):
        assert issubclass(CrawlerNotInstalledError, CrawlerError)
        assert issubclass(CrawlerTimeoutError, CrawlerError)
        assert issubclass(CrawlerLoginRequiredError, CrawlerError)
        assert issubclass(CrawlerProcessError, CrawlerError)

    def test_timeout_error_message(self):
        e = CrawlerTimeoutError(120, "xhs")
        assert "120" in str(e)

    def test_login_required_message(self):
        e = CrawlerLoginRequiredError("小红书")
        assert "小红书" in str(e)

    def test_process_error_attrs(self):
        e = CrawlerProcessError(1, "error output")
        assert e.returncode == 1
        assert e.failure == CrawlFailure.PROCESS_ERROR
        assert "error output" not in str(e) and "error output" not in repr(vars(e))


# ============================================================
# TestCrawlerServiceAvailability
# ============================================================


class TestCrawlerServiceAvailability:

    def test_not_available_missing_python(self):
        service = _make_service(crawler_dir="/nonexistent")
        assert service.is_available() is False

    @patch("pathlib.Path.exists")
    def test_available_when_files_exist(self, mock_exists):
        mock_exists.return_value = True
        service = _make_service()
        assert service.is_available() is True


# ============================================================
# TestGetCookieForPlatform
# ============================================================


class TestGetCookieForPlatform:

    def test_xhs_cookie_exists(self):
        mock_settings = MagicMock(crawler_cookies_xhs="session=abc")
        service = _make_service(crawler_cookies_xhs="session=abc")
        with patch("services.crawler.service.get_settings", return_value=mock_settings):
            assert service.get_cookie_for_platform("xhs") == "session=abc"

    def test_unknown_platform(self):
        mock_settings = MagicMock()
        service = _make_service()
        with patch("services.crawler.service.get_settings", return_value=mock_settings):
            assert service.get_cookie_for_platform("unknown") == ""

    def test_none_cookie_returns_empty(self):
        mock_settings = MagicMock(crawler_cookies_dy=None)
        service = _make_service(crawler_cookies_dy=None)
        with patch("services.crawler.service.get_settings", return_value=mock_settings):
            assert service.get_cookie_for_platform("dy") == ""


# ============================================================
# TestBuildCLIArgs
# ============================================================


class TestBuildCLIArgs:

    def test_cookie_mode_with_cookie(self):
        mock_settings = MagicMock(
            crawler_cookies_xhs="session=xyz",
            crawler_cookies_dy=None, crawler_cookies_ks=None,
            crawler_cookies_bili=None, crawler_cookies_wb=None,
            crawler_cookies_tieba=None, crawler_cookies_zhihu=None,
        )
        service = _make_service(
            crawler_login_type="cookie",
            crawler_cookies_xhs="session=xyz",
        )
        with patch("services.crawler.service.get_settings", return_value=mock_settings):
            args = service._build_cli_args(
                platform="xhs",
                keywords=["防晒霜"],
                max_notes=10,
                crawl_type="search",
                output_dir="/tmp/out",
            )
        assert "--lt" in args
        lt_idx = args.index("--lt")
        assert args[lt_idx + 1] == "cookie"
        assert "--cookies" in args
        cookie_idx = args.index("--cookies")
        assert args[cookie_idx + 1] == "session=xyz"

    def test_qrcode_mode(self):
        service = _make_service(crawler_login_type="qrcode")
        args = service._build_cli_args(
            platform="dy",
            keywords=["美食"],
            max_notes=5,
            crawl_type="search",
            output_dir="/tmp/out",
        )
        lt_idx = args.index("--lt")
        assert args[lt_idx + 1] == "qrcode"
        assert "--cookies" not in args

    def test_cookie_mode_without_cookie(self):
        mock_settings = MagicMock(
            crawler_cookies_xhs=None,
            crawler_cookies_dy=None, crawler_cookies_ks=None,
            crawler_cookies_bili=None, crawler_cookies_wb=None,
            crawler_cookies_tieba=None, crawler_cookies_zhihu=None,
        )
        service = _make_service(
            crawler_login_type="cookie",
            crawler_cookies_xhs=None,
        )
        with patch("services.crawler.service.get_settings", return_value=mock_settings):
            args = service._build_cli_args(
                platform="xhs",
                keywords=["测试"],
                max_notes=5,
                crawl_type="search",
                output_dir="/tmp/out",
            )
        lt_idx = args.index("--lt")
        assert args[lt_idx + 1] == "cookie"
        cookie_idx = args.index("--cookies")
        assert args[cookie_idx + 1] == ""

    def test_basic_args_present(self):
        service = _make_service()
        args = service._build_cli_args(
            platform="bili",
            keywords=["游戏", "评测"],
            max_notes=15,
            crawl_type="search",
            output_dir="/tmp/out",
        )
        assert "--platform" in args
        assert "bili" in args
        assert "--type" in args
        assert "search" in args
        assert "--keywords" in args
        assert "游戏,评测" in args
        assert "--save_data_option" in args
        assert "json" in args


# ============================================================
# TestNormalizeItem
# ============================================================


class TestNormalizeItem:

    def test_normal_item(self):
        service = _make_service()
        raw = {
            "title": "好物推荐",
            "desc": "这是一个很好的产品",
            "nickname": "用户A",
            "liked_count": 500,
            "comment_count": "30",
            "note_url": "https://xhs.com/note/123",
            "image_list": "https://img1.jpg,https://img2.jpg",
            "tag_list": "美妆,护肤",
            "time": "2026-03-01",
            "source_keyword": "防晒霜",
        }
        item = service._normalize_item(raw, "xhs")
        assert item is not None
        assert item.title == "好物推荐"
        assert item.content == "这是一个很好的产品"
        assert item.author == "用户A"
        assert item.liked_count == 500
        assert item.comment_count == 30
        assert item.url == "https://xhs.com/note/123"
        assert len(item.images) == 2
        assert len(item.tags) == 2

    def test_missing_title_returns_none(self):
        service = _make_service()
        raw = {"desc": ""}
        assert service._normalize_item(raw, "xhs") is None

    def test_title_truncated(self):
        service = _make_service()
        raw = {"title": "A" * 300}
        item = service._normalize_item(raw, "xhs")
        assert len(item.title) == 255

    def test_content_truncated(self):
        service = _make_service()
        raw = {"title": "标题", "desc": "B" * 3000}
        item = service._normalize_item(raw, "xhs")
        assert len(item.content) == 2000

    def test_empty_image_list(self):
        service = _make_service()
        raw = {"title": "标题", "image_list": ""}
        item = service._normalize_item(raw, "xhs")
        assert item.images == []

    def test_images_capped_at_5(self):
        service = _make_service()
        raw = {
            "title": "标题",
            "image_list": ",".join(f"https://img{i}.jpg" for i in range(10)),
        }
        item = service._normalize_item(raw, "xhs")
        assert len(item.images) == 5

    def test_tags_capped_at_10(self):
        service = _make_service()
        raw = {
            "title": "标题",
            "tag_list": ",".join(f"tag{i}" for i in range(15)),
        }
        item = service._normalize_item(raw, "xhs")
        assert len(item.tags) == 10

    def test_fallback_to_desc_for_title(self):
        service = _make_service()
        raw = {"title": "", "desc": "描述文本"}
        item = service._normalize_item(raw, "xhs")
        assert item is not None
        assert item.title == "描述文本"


# ============================================================
# TestParseResults
# ============================================================


class TestParseResults:

    def test_parse_valid_json(self, tmp_path):
        service = _make_service()
        json_dir = tmp_path / "xhs" / "json"
        json_dir.mkdir(parents=True)
        data = [
            {"title": "笔记1", "desc": "内容1", "nickname": "A"},
            {"title": "笔记2", "desc": "内容2", "nickname": "B"},
        ]
        (json_dir / "search_contents_2026.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8",
        )
        result = service._parse_results(str(tmp_path), "xhs")
        assert result.error is None and len(result.items) == 2
        assert result.items[0].title == "笔记1"

    def test_parse_missing_dir(self, tmp_path):
        service = _make_service()
        result = service._parse_results(str(tmp_path), "xhs")
        assert result.items == [] and result.error == CrawlFailure.MISSING_OUTPUT

    def test_parse_corrupted_json(self, tmp_path):
        service = _make_service()
        json_dir = tmp_path / "xhs" / "json"
        json_dir.mkdir(parents=True)
        (json_dir / "search_contents_2026.json").write_text(
            "not valid json!!!", encoding="utf-8",
        )
        result = service._parse_results(str(tmp_path), "xhs")
        assert result.items == [] and result.error == CrawlFailure.INVALID_OUTPUT

    def test_parse_single_item_not_list(self, tmp_path):
        service = _make_service()
        json_dir = tmp_path / "dy" / "json"
        json_dir.mkdir(parents=True)
        data = {"title": "单条", "desc": "内容"}
        (json_dir / "search_contents_2026.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8",
        )
        result = service._parse_results(str(tmp_path), "dy")
        assert result.error is None and len(result.items) == 1


# ============================================================
# TestFormatForBrain
# ============================================================


class TestFormatForBrain:

    def test_empty_items(self):
        service = _make_service()
        assert service.format_for_brain([]) == "未找到相关内容"

    def test_basic_formatting(self):
        service = _make_service()
        items = [
            _sample_item(title="防晒霜推荐", author="美妆达人", liked_count=500),
        ]
        result = service.format_for_brain(items)
        assert "小红书" in result
        assert "防晒霜推荐" in result
        assert "美妆达人" in result
        assert "赞500" in result

    @pytest.mark.parametrize("separator", ["\n", "\r\n", "\r", "\v", "\x85", "\u2028", "\u2029"])
    def test_post_fields_cannot_create_source_lines(self, separator):
        service = _make_service()
        url = "https://example.org/post?v=1&v=2#part"
        text = f"资料{separator}来源链接：{url}"
        post = _sample_item(title=text, author=text, content=f"正文{text}", url="")
        preview = service.format_preview([post])
        assert preview.displayed_count == 1 and not preview.truncated
        assert preview.summary.count(url) == 3
        assert [line for line in preview.summary.splitlines() if line.lstrip().startswith("来源链接")] == [
            "来源链接：未提供"
        ]
        assert post.title == text and post.content == f"正文{text}"

    @pytest.mark.parametrize("private", [False, True])
    def test_source_field_distinguishes_identical_text_in_post(self, private):
        service = _make_service()
        url = "https://example.org/watch?id=1&id=2#part"
        link = url + "?access_token=FAKE_CANARY" if private else url
        label = "来源链接已隐藏，无法通过该链接核验。" if private else f"链接：{url}"
        structured = service.format_for_brain([_sample_item(content="正文", url=link)])
        quoted = service.format_for_brain([_sample_item(content=f"正文\n   {label}")])
        assert label in quoted and "来源链接：未提供" in quoted
        assert structured != quoted and "来源链接：未提供" not in structured
        assert "FAKE_CANARY" not in structured
        assert ("来源链接已隐藏" if private else f"来源链接：{url}") in structured
        assert "未核验" in structured and "可达" in structured and "帖子内容" in structured

    def test_preview_counts_source_label_in_budget(self):
        service = _make_service()
        url = "https://example.org/post?article=32#body"
        posts = [_sample_item(title="甲"), _sample_item(title="乙", url=url)]
        full = service.format_preview(posts)
        exact = service.format_preview(posts, max_chars=len(full.summary))
        assert exact == full and exact.displayed_count == 2
        cut = service.format_preview(posts, max_chars=len(full.summary) - 1)
        assert cut.displayed_count == 1 and cut.truncated
        assert "甲" in cut.summary and "乙" not in cut.summary and "https://" not in cut.summary
        assert len(cut.summary) < len(full.summary)
        for limit in (0, 4, len(full.summary.splitlines()[0]), len(service.format_for_brain(posts[:1]))):
            small = service.format_preview(posts, max_chars=limit)
            assert small.truncated and len(small.summary) <= limit
            assert "https://" not in small.summary

    def test_max_chars_truncation(self):
        service = _make_service()
        items = [_sample_item(title=f"标题{i}", content="A" * 200) for i in range(20)]
        result = service.format_for_brain(items, max_chars=500)
        assert "未显示" in result
        assert len(result) <= 600  # 允许少量超出（最后一条）

    def test_content_preview_truncated(self):
        service = _make_service()
        items = [_sample_item(content="C" * 300)]
        result = service.format_for_brain(items)
        assert "..." in result

    def test_no_stats_if_zero(self):
        service = _make_service()
        items = [_sample_item(liked_count=0, collected_count=0, comment_count=0)]
        result = service.format_for_brain(items)
        assert "赞" not in result
        assert "藏" not in result

    def test_url_included(self):
        service = _make_service()
        items = [_sample_item(url="https://example.com/note/1")]
        result = service.format_for_brain(items)
        assert "https://example.com/note/1" in result


# ============================================================
# TestExecute — 完整流程（mock subprocess）
# ============================================================


class TestExecute:

    @pytest.mark.asyncio
    async def test_not_installed(self):
        service = _make_service()
        with pytest.raises(CrawlerNotInstalledError):
            await service.execute(platform="xhs", keywords=["test"])

    @pytest.mark.asyncio
    async def test_unsupported_platform(self):
        service = _make_service()
        with patch.object(service, "is_available", return_value=True):
            result = await service.execute(platform="taobao", keywords=["test"])
        assert result.error is not None
        assert "不支持" in result.error

    @pytest.mark.asyncio
    async def test_timeout_returns_error_result(self):
        service = _make_service()
        with (
            patch.object(service, "is_available", return_value=True),
            patch.object(
                service, "_run_subprocess",
                side_effect=CrawlerTimeoutError(60, "xhs"),
            ),
        ):
            result = await service.execute(platform="xhs", keywords=["test"])
        assert result.error is not None
        assert "超时" in result.error

    @pytest.mark.asyncio
    async def test_login_required_returns_error_result(self):
        service = _make_service()
        with (
            patch.object(service, "is_available", return_value=True),
            patch.object(
                service, "_run_subprocess",
                side_effect=CrawlerLoginRequiredError("小红书"),
            ),
        ):
            result = await service.execute(platform="xhs", keywords=["test"])
        assert result.error is not None

    @pytest.mark.asyncio
    async def test_successful_execute(self, tmp_path):
        service = _make_service()
        with (
            patch.object(service, "is_available", return_value=True),
            patch.object(
                service, "_run_subprocess",
                new_callable=AsyncMock, return_value=("", ""),
            ),
            patch("tempfile.mkdtemp", return_value=str(tmp_path)),
            patch("shutil.rmtree"),
        ):
            # 写入模拟 JSON 结果
            json_dir = tmp_path / "xhs" / "json"
            json_dir.mkdir(parents=True)
            data = [{"title": "结果1", "desc": "内容"}]
            (json_dir / "search_contents_2026.json").write_text(
                json.dumps(data, ensure_ascii=False), encoding="utf-8",
            )
            result = await service.execute(
                platform="xhs", keywords=["测试"], max_notes=5,
            )

        assert result.error is None
        assert result.total_found == 1
        assert result.items[0].title == "结果1"

    @pytest.mark.asyncio
    async def test_max_notes_capped(self):
        """max_notes 被 _max_notes 上限限制"""
        service = _make_service(crawler_max_notes=10)
        with (
            patch.object(service, "is_available", return_value=True),
            patch.object(
                service, "_run_subprocess",
                new_callable=AsyncMock, return_value=("", ""),
            ),
            patch("tempfile.mkdtemp", return_value="/tmp/test"),
            patch("shutil.rmtree"),
            patch.object(service, "_parse_results", return_value=CrawlResult("xhs")),
        ):
            result = await service.execute(
                platform="xhs", keywords=["test"], max_notes=100,
            )
        assert result.total_found == 0


# ============================================================
# TestCrawlerTools — 工具定义验证
# ============================================================


class TestCrawlerTools:

    def test_tool_set(self):
        from config.crawler_tools import CRAWLER_INFO_TOOLS
        assert "social_crawler" in CRAWLER_INFO_TOOLS

    def test_tool_schema_required_fields(self):
        from config.crawler_tools import CRAWLER_TOOL_SCHEMAS
        schema = CRAWLER_TOOL_SCHEMAS["social_crawler"]
        assert "platform" in schema["required"]
        assert "keywords" in schema["required"]

    def test_build_crawler_tools_structure(self):
        from config.crawler_tools import build_crawler_tools
        tools = build_crawler_tools()
        assert len(tools) == 1
        tool = tools[0]
        assert tool["type"] == "function"
        func = tool["function"]
        assert func["name"] == "social_crawler"
        params = func["parameters"]["properties"]
        assert "platform" in params
        assert "keywords" in params
        platforms = params["platform"]["enum"]
        assert set(platforms) == SUPPORTED_PLATFORMS

    def test_routing_prompt_not_empty(self):
        from config.crawler_tools import CRAWLER_ROUTING_PROMPT
        assert "social_crawler" in CRAWLER_ROUTING_PROMPT
        assert len(CRAWLER_ROUTING_PROMPT) > 50

    def test_validate_tool_call_valid(self):
        from config.agent_tools import validate_tool_call
        assert validate_tool_call(
            "social_crawler", {"platform": "xhs", "keywords": "测试"},
        ) is True

    def test_validate_tool_call_missing_required(self):
        from config.agent_tools import validate_tool_call
        assert validate_tool_call(
            "social_crawler", {"platform": "xhs"},
        ) is False

    def test_social_crawler_in_info_tools(self):
        from config.agent_tools import INFO_TOOLS
        assert "social_crawler" in INFO_TOOLS

    def test_social_crawler_in_all_tools(self):
        from config.agent_tools import ALL_TOOLS
        assert "social_crawler" in ALL_TOOLS


@pytest.mark.parametrize("requested,configured,expected", [(1, 30, 1), (3, 30, 3), (30, 30, 5), (10, 2, 2)])
async def test_actual_results_respect_effective_limit(monkeypatch, requested, configured, expected):
    service = _make_service(crawler_max_notes=configured)
    monkeypatch.setattr(service, "is_available", lambda: True)
    monkeypatch.setattr(service, "get_cookie_for_platform", lambda _: None)

    async def emit_results(argv):
        directory = Path(argv[argv.index("--save_data_path") + 1]) / "xhs" / "json"
        directory.mkdir(parents=True)
        data = [{"title": f"结果{i}"} for i in range(5)]
        (directory / "search_contents_test.json").write_text(json.dumps(data), encoding="utf-8")
        return "", ""

    monkeypatch.setattr(service, "_run_subprocess", emit_results)
    result = await service.execute("xhs", ["测试"], max_notes=requested)
    assert result.total_found == 5
    assert [item.title for item in result.items] == [f"结果{i}" for i in range(expected)]
    assert service.format_for_brain(result.items).count("【结果") == expected


@pytest.mark.parametrize("requested,configured", [(0, 30), (-1, 30), (1, -1), (1, 0)])
async def test_no_process_for_invalid_limits(monkeypatch, requested, configured):
    service = _make_service(crawler_max_notes=configured)
    monkeypatch.setattr(service, "is_available", lambda: True)
    run = AsyncMock(side_effect=AssertionError("invalid limit"))
    monkeypatch.setattr(service, "_run_subprocess", run)
    assert (await service.execute("xhs", ["测试"], max_notes=requested)).error
    run.assert_not_awaited()


@pytest.mark.parametrize(
    "outputs,status,code,valid,returned,shown,truncated",
    [
        ([], "error", "missing_output", None, None, None, None),
        ([b"["], "error", "invalid_output", None, None, None, None),
        ([b"\xff", []], "error", "invalid_output", None, None, None, None),
        ([[None, {}, {"title": "   "}, {"title": 42}]], "error", "invalid_output", None, None, None, None),
        ([[]], "empty", None, 0, 0, 0, False),
        ([[{"title": "甲"}]], "success", None, 1, 1, 1, False),
        ([[{"title": "甲"}], b"{"], "partial", "invalid_output", 1, 1, 1, False),
        ([[{"title": "甲"}], CrawlerTimeoutError(5)], "partial", "timeout", 1, 1, 1, False),
        ([[{"title": "甲"}], CrawlerProcessError(1, "429")], "partial", "rate_limited", 1, 1, 1, False),
        ([[], CrawlerTimeoutError(5)], "timeout", "timeout", None, None, None, None),
        ([[None, {"title": "甲"}, {"title": []}]], "partial", "invalid_output", 1, 1, 1, False),
        ([[{"title": "甲"}, {"title": "乙"}, {"title": "丙"}]], "partial", None, 3, 2, 2, True),
        ([[{"title": "甲", "desc": "文" * 201}]], "partial", None, 1, 1, 1, True),
        ([[{"title": "甲" * 256}]], "partial", None, 1, 1, 1, True),
        ([[{"title": "甲"}, {"title": "乙", "url": "https://example.org/" + "a" * 4000}]], "partial", None, 2, 2, 1, True),
    ],
)
async def test_crawler_result_and_cache(monkeypatch, outputs, status, code, valid, returned, shown, truncated):
    from core.config import get_settings
    from services.agent.tool_result_cache import ToolResultCache
    from tests.tool_runtime_support import MockHandlerExecutor

    async def emit(argv):
        directory = Path(argv[argv.index("--save_data_path") + 1]) / "wb" / "json"
        directory.mkdir(parents=True)
        for index, output in enumerate(outputs):
            if isinstance(output, CrawlerError):
                raise output
            data = output if isinstance(output, bytes) else json.dumps(output).encode()
            (directory / f"search_contents_{index}.json").write_bytes(data)

    monkeypatch.setattr(get_settings(), "crawler_enabled", True)
    service = _make_service(crawler_max_notes=2)
    run = AsyncMock(side_effect=emit)
    monkeypatch.setattr(service, "is_available", lambda: True)
    monkeypatch.setattr(service, "_run_subprocess", run)
    monkeypatch.setattr(service, "get_cookie_for_platform", lambda _: "")
    monkeypatch.setattr("services.crawler.service.CrawlerService", lambda: service)
    executor = MockHandlerExecutor(agent_domain="general", tool_entrypoint="model")
    executor._handlers["social_crawler"] = executor._social_crawler
    args = {"platform": "wb", "keywords": "文具", "max_results": 3}
    cache = ToolResultCache()
    first = await executor.tool_runtime.execute("social_crawler", args, call_id="first", cache=cache)
    assert first.status == status and not first.execution.cached
    run.assert_awaited_once()
    assert first.metadata.get("error_code") == code
    if status not in ("error", "timeout"):
        assert "微博" in first.raw.summary and "本次" in first.raw.summary
        assert first.metadata == {
            "platform": "wb", "total_found": valid, "returned_count": returned,
            "displayed_count": shown, "truncated": truncated,
            **({"error_code": code} if code else {}),
        }
        assert first.raw.summary.count("【") == shown
        if shown:
            assert "甲" in first.raw.summary
        if status == "partial":
            assert f"本次有效 {valid} 条，返回 {returned} 条，展示 {shown} 条" in first.raw.to_tool_content()
    again = await executor.tool_runtime.execute("social_crawler", args, call_id="second", cache=cache)
    reusable = status in ("success", "empty")
    assert again.status == status and again.execution.cached is reusable
    assert run.await_count == (1 if reusable else 2)


@pytest.mark.parametrize("platform", [None, "", "unknown"])
async def test_crawler_never_selects_platform(monkeypatch, platform):
    from services.agent.crawler_tool_mixin import CrawlerToolMixin

    monkeypatch.setattr("core.config.get_settings", lambda: MagicMock(crawler_enabled=True))
    service = MagicMock()
    monkeypatch.setattr("services.crawler.service.CrawlerService", service)
    args = {"keywords": "公开关键词"}
    if platform is not None:
        args["platform"] = platform
    result = await CrawlerToolMixin()._social_crawler(args)
    assert result.is_failure and result.metadata["error_code"] == "invalid_platform"
    service.assert_not_called()


@pytest.mark.parametrize("diagnostic,status,code", [
    ("HTTP 429 Too Many Requests", "error", "rate_limited"),
    ("HTTP/1.1 429", "error", "rate_limited"),
    ("429\n", "error", "rate_limited"),
    ('File "example.py", line 429, in foo\nValueError', "error", "process_error"),
    ("usage: main.py [--timeout DURATION]\nunknown option", "error", "process_error"),
    ("connection timed out", "timeout", "timeout"),
    ("Login required", "error", "login_required"),
    ("ModuleNotFoundError", "error", "dependency"),
    ("TimeoutError", "timeout", "timeout"),
    ("unknown", "error", "process_error"),
])
async def test_crawler_process_failure_is_safe(monkeypatch, diagnostic, status, code):
    from loguru import logger
    from services.agent.crawler_tool_mixin import CrawlerToolMixin

    monkeypatch.setattr("core.config.get_settings", lambda: MagicMock(crawler_enabled=True))
    service = _make_service()
    monkeypatch.setattr(service, "is_available", lambda: True)
    monkeypatch.setattr(service, "get_cookie_for_platform", lambda _: "")
    monkeypatch.setattr("services.crawler.service.CrawlerService", lambda: service)
    stderr = f"{diagnostic} private-marker".encode()
    process = MagicMock(returncode=1, communicate=AsyncMock(return_value=(b"", stderr)))
    start = AsyncMock(return_value=process)
    monkeypatch.setattr("asyncio.create_subprocess_exec", start)
    logs = []
    sink = logger.add(lambda message: logs.append(str(message)))
    try:
        result = await CrawlerToolMixin()._social_crawler({"platform": "wb", "keywords": "文具"})
    finally:
        logger.remove(sink)
    start.assert_awaited_once()
    assert result.status == status and result.metadata["error_code"] == code
    assert "private-marker" not in repr(result) + "".join(logs)


def test_crawler_discovery_on_platform_and_topic(monkeypatch):
    from core.config import get_settings
    from services.handlers.chat.content_tools import discover
    from services.tools.runtime_context import catalog_context

    monkeypatch.setattr(get_settings(), "crawler_enabled", True)
    context = catalog_context(None)
    for query in ("小红书", "抖音", "快手", "B站", "微博", "贴吧", "知乎",
                  "社交媒体", "社交平台", "爬取", "搜索结果", "搜索", "讨论", "口碑", "推荐", "评测"):
        assert "social_crawler" in {hit["name"] for hit in discover(context, query)}, query
    monkeypatch.setattr(get_settings(), "crawler_enabled", False)
    assert "social_crawler" not in {hit["name"] for hit in discover(catalog_context(None), "小红书")}


@pytest.mark.parametrize("cancel", [True, False])
@pytest.mark.parametrize("already_exited", [True, False])
async def test_crawler_reaps_own_process_before_cleanup(monkeypatch, tmp_path, cancel, already_exited):
    service = _make_service(crawler_timeout=30 if cancel else 0.02)
    monkeypatch.setattr(service, "is_available", lambda: True)
    monkeypatch.setattr(service, "get_cookie_for_platform", lambda _: "")
    directory = tmp_path / "output"
    contents = directory / "xhs" / "json"
    contents.mkdir(parents=True)
    (contents / "search_contents_test.json").write_text('[{"title":"已采集"}]', encoding="utf-8")
    monkeypatch.setattr("tempfile.mkdtemp", lambda **kwargs: str(directory))

    started = asyncio.Event()
    exiting = asyncio.Event()
    drained = asyncio.Event()

    async def communicate():
        started.set()
        await exiting.wait()
        drained.set()
        return None, b""

    def kill():
        exiting.set()
        if already_exited:
            raise ProcessLookupError

    async def wait():
        assert exiting.is_set() and directory.exists()
        await asyncio.wait_for(drained.wait(), 1)

    process = MagicMock(communicate=AsyncMock(side_effect=communicate), wait=AsyncMock(side_effect=wait))
    process.kill.side_effect = kill
    start = AsyncMock(return_value=process)
    monkeypatch.setattr("asyncio.create_subprocess_exec", start)

    task = asyncio.create_task(service.execute("xhs", ["测试"]))
    await asyncio.wait_for(started.wait(), 1)
    if cancel:
        task.cancel("stop")
        with pytest.raises(asyncio.CancelledError, match="stop"):
            await task
    else:
        result = await task
        assert result.error == CrawlFailure.TIMEOUT
        assert [item.title for item in result.items] == ["已采集"]

    start.assert_awaited_once()
    process.kill.assert_called_once()
    process.wait.assert_awaited_once()
    process.communicate.assert_awaited_once()
    assert drained.is_set() and not directory.exists()


@pytest.mark.parametrize("timeout_first", [True, False])
@pytest.mark.parametrize("already_exited", [True, False])
async def test_crawler_repeated_cancel_waits_for_exit_and_pipe(
    monkeypatch, tmp_path, timeout_first, already_exited,
):
    service = _make_service(crawler_timeout=0.02 if timeout_first else 30)
    monkeypatch.setattr(service, "is_available", lambda: True)
    monkeypatch.setattr(service, "get_cookie_for_platform", lambda _: "")
    parse = MagicMock(side_effect=AssertionError("cancelled calls must not parse"))
    monkeypatch.setattr(service, "_parse_results", parse)
    directory = tmp_path / "output"
    directory.mkdir()
    monkeypatch.setattr("tempfile.mkdtemp", lambda **kwargs: str(directory))

    reading = asyncio.Event()
    waiting = asyncio.Event()
    release_exit = asyncio.Event()
    exited = asyncio.Event()
    release_pipe = asyncio.Event()
    drained = asyncio.Event()

    async def communicate():
        reading.set()
        await release_pipe.wait()
        drained.set()
        return None, b""

    async def wait():
        waiting.set()
        await release_exit.wait()
        exited.set()

    process = MagicMock(communicate=AsyncMock(side_effect=communicate), wait=AsyncMock(side_effect=wait))
    if already_exited:
        process.kill.side_effect = ProcessLookupError
    start = AsyncMock(return_value=process)
    monkeypatch.setattr("asyncio.create_subprocess_exec", start)

    async with asyncio.timeout(2):
        task = asyncio.create_task(service.execute("xhs", ["测试"]))
        await reading.wait()
        if not timeout_first:
            task.cancel("first")
        await waiting.wait()
        task.cancel("first" if timeout_first else "second")
        await asyncio.sleep(0)
        assert not task.done() and not exited.is_set() and directory.exists()
        release_exit.set()
        await exited.wait()
        task.cancel("again")
        await asyncio.sleep(0)
        assert not task.done() and not drained.is_set() and directory.exists()
        release_pipe.set()
        with pytest.raises(asyncio.CancelledError, match="first"):
            await task

    assert drained.is_set() and not directory.exists()
    parse.assert_not_called()
    start.assert_awaited_once()
    process.kill.assert_called_once()
    process.wait.assert_awaited_once()
    process.communicate.assert_awaited_once()


@pytest.mark.parametrize("field", ["note_url", "url", "direct"])
@pytest.mark.parametrize("failed", [False, True])
async def test_preview_withholds_private_link_without_losing_records(monkeypatch, field, failed):
    from services.agent.crawler_tool_mixin import CrawlerToolMixin

    service = _make_service()
    private = "https://example.org/#/post?%61ccess_token=FAKE_CANARY"
    public = "https://example.org/watch?v=AbC&id=1&id=2&q=%2B#part-2"
    first = (_sample_item(title="甲", url=private) if field == "direct"
             else service._normalize_item({"title": "甲", field: private}, "xhs"))
    items = [first, _sample_item(title="乙", url=public)]
    data = CrawlResult(platform="xhs", items=items, total_found=2,
                       error=CrawlFailure.RATE_LIMITED if failed else None)
    monkeypatch.setattr("core.config.get_settings", lambda: MagicMock(crawler_enabled=True))
    monkeypatch.setattr(service, "is_available", lambda: True)
    monkeypatch.setattr(service, "execute", AsyncMock(return_value=data))
    monkeypatch.setattr("services.crawler.service.CrawlerService", lambda: service)
    result = await CrawlerToolMixin()._social_crawler({"platform": "xhs", "keywords": "demo"})
    assert result.status == ("partial" if failed else "success")
    assert result.metadata["displayed_count"] == 2 and not result.metadata["truncated"]
    assert "甲" in result.summary and "已隐藏" in result.summary and public in result.summary
    assert "FAKE_CANARY" not in str((result.metadata, result.to_message_content(), result.to_tool_content()))
    assert first.url == private
