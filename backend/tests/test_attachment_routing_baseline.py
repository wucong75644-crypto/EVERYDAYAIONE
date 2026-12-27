"""公共附件投影与工具自身说明分开验证。"""

import pytest

from services.agent.file_path_cache import get_file_cache
from services.handlers.chat_context_mixin import ChatContextMixin
from tests.prompt_builder_test_utils import isolated_parallel_fetch


@pytest.fixture(autouse=True)
def isolate_prompt_builder(monkeypatch):
    from services.prompt_builder.builder import PromptBuilder
    monkeypatch.setattr(PromptBuilder, "_parallel_fetch", isolated_parallel_fetch)

_CONV = "test-attachment-routing-baseline"


def _file(name, mime, *, wp=None, size=None, **extra):
    return {
        "name": name,
        "workspace_path": wp or f"上传/2026-06/{name}",
        "size": size or 1024,
        "mime_type": mime,
        "url": f"https://cdn.example.com/{name}",
        **extra,
    }


# ============================================================
# 1. attachments XML status × action 配对断言
# ============================================================


@pytest.mark.parametrize("name,status", [
    ("image.png", "image"), ("sales.xlsx", "raw"), ("data.csv", "raw"),
    ("report.pdf", "doc"), ("memo.docx", "doc"), ("data.txt", "text"),
    ("unknown.bin", "binary"), ("data.parquet", "parquet"),
])
def test_attachment_facts_without_routes(name, status):
    out = ChatContextMixin._format_attachments([_file(name, "application/octet-stream")])
    assert f"<status>{status}</status>" in out
    assert "<id>fid_" in out and name in out
    for directive in ("<action>", "<read_call", "file_analyze", "file_search", "code_execute", "open("):
        assert directive not in out


class TestAnalyzedDataAttachmentBaseline:
    def test_valid_derivative_path_without_usage_recipe(self, tmp_path):
        source = tmp_path / "report.xlsx"
        source.write_bytes(b"source")
        derivative = tmp_path / "report.parquet"
        derivative.write_bytes(b"isolated")
        cache = get_file_cache(_CONV + "-analyzed")
        cache.register(
            "上传/2026-06/report.xlsx",
            workspace=str(source),
            parquet=str(derivative),
        )
        cache.set_staging_dir(str(tmp_path))
        cache.set_analyzed("report.xlsx", True)

        out = ChatContextMixin._format_attachments(
            [_file(
                "report.xlsx",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )],
            conversation_id=_CONV + "-analyzed",
        )
        assert "<status>analyzed</status>" in out
        assert "<parquet>staging/report.parquet</parquet>" in out
        assert "<action>" not in out and "read_parquet" not in out
        other = ChatContextMixin._format_attachments(
            [_file("report.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                   wp="different/report.xlsx")], conversation_id=_CONV + "-analyzed",
        )
        assert "<status>raw</status>" in other
        assert "<parquet>" not in other


class TestNoDoubleInjection:
    """单一事实来源：同一文件 messages 数组里不应出现两次工具引导"""

    @pytest.fixture
    def chat_handler_db(self):
        from tests.conftest import MockSupabaseClient
        from services.handlers.chat_handler import ChatHandler
        db = MockSupabaseClient()
        db.set_table_data("messages", [])
        handler = ChatHandler(db=db)
        return handler

    @pytest.mark.asyncio
    async def test_xlsx_no_platform_tool_route(
        self, chat_handler_db,
    ):
        """公共附件不推荐具体处理工具"""
        from unittest.mock import AsyncMock, patch
        from schemas.message import FilePart

        content = [
            {"type": "text", "text": "帮我分析"},
            FilePart(
                type="file", url="https://x/a.xlsx", name="账单.xlsx",
                mime_type=(
                    "application/vnd.openxmlformats-officedocument"
                    ".spreadsheetml.sheet"
                ),
                size=2048, workspace_path="上传/2026-06/账单.xlsx",
            ),
        ]
        with patch.object(
            chat_handler_db, "_get_context_summary",
            new_callable=AsyncMock, return_value=None,
        ):
            messages = await chat_handler_db._build_llm_messages(
                content=content, user_id="u1",
                conversation_id="conv-dry-xlsx", text_content="帮我分析",
            )

        # 统计所有 system message 里 "file_analyze" 出现次数
        # 排除 chat_tools.py 主提示词（它在另一个 system message，是工具列表声明，OK）
        system_msgs = [
            m for m in messages if m.get("role") == "system"
        ]
        # 找包含具体文件名的 system message（即 attachments XML 或
        # build_workspace_prompt 输出）
        file_related_systems = [
            str(m.get("content", "")) for m in system_msgs
            if "账单.xlsx" in str(m.get("content", ""))
        ]
        # workspace 注意力锚点不应重复工具指引；具体动作只由 attachments XML 声明。
        assert len(file_related_systems) == 2
        workspace_block = next(s for s in file_related_systems if "<attachments" not in s)
        attachments_block = next(s for s in file_related_systems if "<attachments" in s)
        assert "file_analyze" not in workspace_block
        assert "file_analyze" not in attachments_block and "<read_call" not in attachments_block

    @pytest.mark.asyncio
    async def test_xlsx_file_in_at_most_2_system_messages(
        self, chat_handler_db,
    ):
        """文件名最多出现在 2 条 system message（build_workspace_prompt + attachments XML）。

        F+C' 设计：build_workspace_prompt 是"附件存在锚点"，attachments XML 是"状态+action"，
        两者维度不同，不是 DRY 违规。但仍应控制在 2 条以内，防止其他地方意外重复注入。
        """
        from unittest.mock import AsyncMock, patch
        from schemas.message import FilePart

        content = [
            {"type": "text", "text": "ok"},
            FilePart(
                type="file", url="https://x/a.xlsx",
                name="独特文件名_baseline.xlsx",
                mime_type=(
                    "application/vnd.openxmlformats-officedocument"
                    ".spreadsheetml.sheet"
                ),
                size=2048,
                workspace_path="上传/2026-06/独特文件名_baseline.xlsx",
            ),
        ]
        with patch.object(
            chat_handler_db, "_get_context_summary",
            new_callable=AsyncMock, return_value=None,
        ):
            messages = await chat_handler_db._build_llm_messages(
                content=content, user_id="u1",
                conversation_id="conv-dry-unique", text_content="ok",
            )

        file_mentions = sum(
            1 for m in messages
            if m.get("role") == "system"
            and "独特文件名_baseline.xlsx" in str(m.get("content", ""))
        )
        assert file_mentions <= 2, (
            f"文件名在 {file_mentions} 条 system messages 里出现，期望 ≤ 2 "
            f"(workspace_prompt 锚点 + attachments XML 状态)"
        )


class TestBuildWorkspacePromptStateAware:
    """build_workspace_prompt 状态感知版（F+C' 修复）：声明附件存在 + 状态分类。

    关键约束：不应硬编码工具名（file_analyze/code_execute 等），
    工具调用方式由 attachments XML 的 <action> 字段单一声明（避免冲突）。
    """

    def test_function_exists(self):
        from services.handlers.chat_context.attachments import (
            build_workspace_prompt,
        )
        assert callable(build_workspace_prompt)

    def test_no_hardcoded_tool_names(self, tmp_path):
        """状态感知版禁止硬编码工具名（防止回退到 DRY 违规的旧版）"""
        from services.handlers.chat_context.attachments import (
            build_workspace_prompt,
        )
        from services.agent.file_path_cache import get_file_cache
        conv = "test-no-hardcode"
        cache = get_file_cache(conv)
        source = tmp_path / "report.xlsx"
        source.write_bytes(b"source")
        derivative = tmp_path / "report.parquet"
        derivative.write_bytes(b"isolated")
        cache.register(
            "上传/report.xlsx", workspace=str(source),
            parquet=str(derivative),
        )
        cache.set_staging_dir(str(tmp_path))
        cache.set_analyzed("report.xlsx", True)

        out = build_workspace_prompt(
            [
                {"name": "report.xlsx",
                 "workspace_path": "上传/report.xlsx", "size": 89000},
                {"name": "sales.xlsx",
                 "workspace_path": "上传/sales.xlsx", "size": 156000},
                {"name": "chart.png",
                 "workspace_path": "上传/chart.png", "size": 234000},
                {"name": "合同.pdf",
                 "workspace_path": "上传/合同.pdf", "size": 1200000},
            ],
            conv,
        )
        # 禁止出现工具名硬编码
        for tool_name in ("file_analyze", "file_search", "code_execute",
                          "pd.read_parquet", "duckdb"):
            assert tool_name not in out, (
                f"build_workspace_prompt 不应硬编码工具名 '{tool_name}'，"
                f"工具调用方式应由 attachments XML 的 <action> 单一声明"
            )

    def test_state_aware_for_analyzed_xlsx(self, tmp_path):
        """analyzed xlsx 应标记「已分析」"""
        from services.handlers.chat_context.attachments import (
            build_workspace_prompt,
        )
        from services.agent.file_path_cache import get_file_cache
        conv = "test-state-aware-analyzed"
        source = tmp_path / "report.xlsx"
        source.write_bytes(b"source")
        derivative = tmp_path / "report.parquet"
        derivative.write_bytes(b"isolated")
        cache = get_file_cache(conv)
        cache.register(
            "上传/report.xlsx", workspace=str(source),
            parquet=str(derivative),
        )
        cache.set_staging_dir(str(tmp_path))
        cache.set_analyzed("report.xlsx", True)

        out = build_workspace_prompt(
            [{"name": "report.xlsx",
              "workspace_path": "上传/report.xlsx", "size": 89000}],
            conv,
        )
        assert "已分析" in out
        assert "待治理" not in out

    def test_state_aware_for_raw_xlsx(self):
        """仅标记数据文件"""
        from services.handlers.chat_context.attachments import (
            build_workspace_prompt,
        )
        out = build_workspace_prompt(
            [{"name": "sales.xlsx",
              "workspace_path": "上传/sales.xlsx", "size": 156000}],
            "test-raw-state",
        )
        assert "数据文件" in out and "待治理" not in out
        assert "已分析" not in out


# ============================================================
# 4. 工具 description 行业标准合约（Anthropic）
# ============================================================


class TestFileAnalyzeDescriptionContract:
    """file_analyze description 应符合 Anthropic 四段标准结构"""

    def _get_desc(self):
        from config.file_tools import build_file_tools
        return next(
            t["function"]["description"] for t in build_file_tools()
            if t["function"]["name"] == "file_analyze"
        )

    def test_has_when_to_use_section(self):
        assert "When to use" in self._get_desc(), \
            "description 应含 When to use 段"

    def test_has_when_not_to_use_section(self):
        assert "When NOT to use" in self._get_desc(), \
            "description 应含 When NOT to use 段（Anthropic 标准）"

    def test_explicitly_excludes_image_extensions(self):
        desc = self._get_desc()
        for ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"):
            assert ext in desc, \
                f"description 应显式排除图片扩展名 {ext}"

    def test_mentions_image_visual_injection(self):
        desc = self._get_desc()
        assert "视觉" in desc or "图片" in desc, \
            "description 应说明图片走视觉通道"

    def test_within_anthropic_1024_char_limit(self):
        desc = self._get_desc()
        assert len(desc) <= 1024, \
            f"description {len(desc)} 字符超过 Anthropic 1024 限制"


@pytest.mark.xfail(
    reason="P3 范围：file_search description 加图片多模态说明（B 方案未含）",
    strict=False,
)
class TestFileSearchDescriptionContract:
    """file_search description 应说明图片自动多模态行为"""

    def _get_desc(self):
        from config.file_tools import build_file_tools
        return next(
            t["function"]["description"] for t in build_file_tools()
            if t["function"]["name"] == "file_search"
        )

    def test_mentions_image_multimodal(self):
        desc = self._get_desc()
        assert "图片" in desc, "description 应提及图片"
        assert "多模态" in desc or "视觉" in desc, \
            "description 应说明命中图片返回多模态/视觉通道"


@pytest.mark.xfail(
    reason="额外 finding：erp_execute/local_data/code_execute/erp_agent description 超 1024 字符，留待后续优化",
    strict=False,
)
class TestAllToolDescriptionsContract:
    """所有工具 description 都应符合 Anthropic 限制"""

    def test_all_under_1024_chars(self):
        from config.chat_tools import get_chat_tools
        violations = []
        for t in get_chat_tools(org_id="test-org"):
            desc = t["function"]["description"]
            if len(desc) > 1024:
                violations.append(
                    f"{t['function']['name']}: {len(desc)} chars"
                )
        assert not violations, \
            f"以下工具 description 超过 1024 字符:\n" + "\n".join(violations)


# ============================================================
# 5. system prompt 模态边界
# ============================================================


@pytest.mark.xfail(
    reason="P4 范围：system prompt 加独立「模态感知」段（B 方案未含）",
    strict=False,
)
class TestSystemPromptModalityBoundary:
    """主 Agent system prompt 应有独立的「模态感知」段，
    而不是把图片处理引导藏在 file_search 工具说明里"""

    def _prompt(self):
        from config.chat_tools import TOOL_SYSTEM_PROMPT
        return TOOL_SYSTEM_PROMPT

    def test_has_modality_section_or_image_guidance_centralized(self):
        """要么有独立的「模态感知」段，要么图片处理引导集中在数据来源判断段"""
        prompt = self._prompt()
        # 期望（修复后）：有独立模态段，或在数据来源判断段集中
        has_modality_section = "模态感知" in prompt or "模态边界" in prompt
        has_data_source_image = (
            "## 数据来源判断" in prompt
            and "视觉通道" in prompt.split("## 数据来源判断")[1].split("##")[0]
        )
        assert has_modality_section or has_data_source_image, (
            "图片处理引导应在「模态感知」独立段或「数据来源判断」段集中，"
            "不应藏在 file_search 工具说明里"
        )

    def test_no_image_guidance_buried_in_file_search_only(self):
        """图片视觉注入引导不应只藏在 file_search 工具说明里"""
        prompt = self._prompt()
        if "### file_search" in prompt:
            file_search_section = prompt.split("### file_search")[1].split(
                "### "
            )[0]
            # 如果只在 file_search 段提了视觉注入，没有别处提，就是反模式
            in_file_search = "视觉" in file_search_section
            other_sections = prompt.replace(file_search_section, "")
            in_other = "视觉" in other_sections or "模态" in other_sections
            if in_file_search:
                assert in_other, (
                    "图片视觉注入引导不应只藏在 file_search 段，"
                    "应在更通用的位置（数据来源判断/模态感知）声明"
                )


# ============================================================
# 6. 完整 messages 数组结构（end-to-end 验证）
# ============================================================


class TestE2EImageOnlyScenario:
    """E2E：用户只上传图片说'帮我提取内容'，messages 数组应让 LLM 直接看图"""

    @pytest.fixture
    def chat_handler_db(self):
        from tests.conftest import MockSupabaseClient
        from services.handlers.chat_handler import ChatHandler
        db = MockSupabaseClient()
        db.set_table_data("messages", [])
        handler = ChatHandler(db=db)
        return handler

    @pytest.mark.asyncio
    async def test_image_user_content_has_image_url_block(
        self, chat_handler_db,
    ):
        """图片应通过 image_url block 注入到 user content"""
        from unittest.mock import AsyncMock, patch
        from schemas.message import ImagePart

        content = [
            {"type": "text", "text": "帮我提取一下这个图片的内容"},
            ImagePart(
                type="image", url="https://x/chart.png",
                width=1920, height=1080,
                name="chart.png", mime_type="image/png",
                workspace_path="上传/2026-06/chart.png",
            ),
        ]
        with patch.object(
            chat_handler_db, "_get_context_summary",
            new_callable=AsyncMock, return_value=None,
        ):
            messages = await chat_handler_db._build_llm_messages(
                content=content, user_id="u1",
                conversation_id="conv-img-only",
                text_content="帮我提取一下这个图片的内容",
            )

        user_msg = messages[-1]
        assert user_msg["role"] == "user"
        assert isinstance(user_msg["content"], list), \
            "图片场景 user content 应为 list（多模态）"
        image_parts = [
            p for p in user_msg["content"] if p.get("type") == "image_url"
        ]
        assert len(image_parts) == 1, \
            "应有且仅有 1 个 image_url block"

    @pytest.mark.asyncio
    async def test_image_attachments_xml_visual_state(
        self, chat_handler_db,
    ):
        """图片场景记录视觉状态"""
        from unittest.mock import AsyncMock, patch
        from schemas.message import ImagePart

        content = [
            {"type": "text", "text": "提取内容"},
            ImagePart(
                type="image", url="https://x/chart.png",
                width=1920, height=1080,
                name="chart.png", mime_type="image/png",
                workspace_path="上传/2026-06/chart.png",
            ),
        ]
        with patch.object(
            chat_handler_db, "_get_context_summary",
            new_callable=AsyncMock, return_value=None,
        ):
            messages = await chat_handler_db._build_llm_messages(
                content=content, user_id="u1",
                conversation_id="conv-img-action",
                text_content="提取内容",
            )

        # 找 attachments XML 那条 system message
        att_systems = [
            str(m.get("content", "")) for m in messages
            if m.get("role") == "system"
            and "<attachments" in str(m.get("content", ""))
        ]
        assert len(att_systems) == 1, \
            f"应有 1 条 attachments XML system message，实际 {len(att_systems)}"
        att_xml = att_systems[0]
        assert "<status>image</status>" in att_xml
        assert "<action>" not in att_xml and "<visually_present>" in att_xml
