"""tool_digest 单元测试 — build_tool_digest + format_tool_digest + _extract_archive_meta

覆盖场景:
1. 逐次调用与缺证状态
2. 无工具调用 → None
3. 同工具同提示独立保留
4. 大小控制裁剪
5. format_tool_digest 格式化
6. _extract_archive_meta 容错降级

V3.3: 删除 staging 路径正则提取(行业对齐 — 路径由 tool result XML 自带,
不重复在 digest 提取)。
"""

import sys
from pathlib import Path

backend_dir = Path(__file__).parent.parent
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

import json
import pytest
from services.handlers.tool_digest import (
    build_tool_digest,
    format_tool_digest,
)
from services.handlers.context_compressor import (
    _extract_archive_meta,
    compact_stale_tool_results,
)


# ============================================================
# 测试数据工厂
# ============================================================

def _make_assistant_msg(tool_calls):
    """构造 assistant 消息（含 tool_calls）"""
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": tc["id"],
                "type": "function",
                "function": {"name": tc["name"], "arguments": json.dumps(tc.get("args", {}))},
            }
            for tc in tool_calls
        ],
    }


def _make_tool_result(tc_id, content):
    """构造 tool result 消息"""
    return {
        "role": "tool",
        "tool_call_id": tc_id,
        "content": content,
    }


def _make_staged_result(tool_name="erp_agent", hash_str="a1b2c3d4", size=45632):
    """构造已 staging 的大结果"""
    filename = f"tool_result_{tool_name}_{hash_str}.txt"
    return (
        f'<persisted-output>\n'
        f'Output too large ({size} chars). '
        f'Full output saved to: staging/{filename}\n\n'
        f'Preview (first 2000 chars):\n'
        f'商品编码 | 可售库存 | 仓库\n'
        f'A001    | 450     | 上海\n'
        f'B002    | 320     | 北京\n'
        f'...共 500 条记录\n'
        f'</persisted-output>'
    )


# ============================================================
# build_tool_digest 测试
# ============================================================


class TestBuildToolDigest:
    """build_tool_digest 核心逻辑"""

    def test_normal_extraction(self):
        """正常场景：erp_agent + code_execute"""
        messages = [
            {"role": "system", "content": "系统提示"},
            {"role": "user", "content": "查订单"},
            _make_assistant_msg([
                {"id": "tc1", "name": "erp_agent", "args": {"query": "查询最近七天付款订单"}},
            ]),
            _make_tool_result("tc1", "订单汇总：有效 48488 笔，金额 213220.15"),
            _make_assistant_msg([
                {"id": "tc2", "name": "code_execute", "args": {"code": "df.describe()"}},
            ]),
            _make_tool_result("tc2", "统计结果：mean=4.39"),
        ]

        digest = build_tool_digest(messages, "conv-123")
        assert digest is not None
        assert len(digest["tools"]) == 2
        assert digest["tools"][0]["name"] == "erp_agent"
        # Raw result text and call arguments cannot attest to business success.
        assert digest["tools"][0]["state"] == "unknown"
        assert all("hint" not in item for item in digest["tools"])
        # V3.3: 不再有 staged 字段(LLM 自己从 tool result XML 读路径)
        assert "staged" not in digest["tools"][0]

    def test_no_tool_calls(self):
        """无工具调用 → None"""
        messages = [
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "你好！"},
        ]
        assert build_tool_digest(messages, "conv-789") is None

    def test_empty_messages(self):
        """空消息列表 → None"""
        assert build_tool_digest([], "conv-000") is None

    def test_error_result(self):
        """错误结果标记"""
        messages = [
            _make_assistant_msg([
                {"id": "tc1", "name": "erp_agent", "args": {"query": "查订单"}},
            ]),
            _make_tool_result("tc1", "❌ 执行错误: 连接超时"),
        ]

        digest = build_tool_digest(messages, "conv-err")
        assert digest["tools"][0]["state"] == "unknown"

    def test_same_hint_distinct_calls(self):
        """同名工具 + 相同 hint 仍按调用保留"""
        messages = [
            _make_assistant_msg([
                {"id": "tc1", "name": "erp_agent", "args": {"query": "查订单"}},
                {"id": "tc2", "name": "erp_agent", "args": {"query": "查订单"}},
            ]),
            _make_tool_result("tc1", "结果1"),
            _make_tool_result("tc2", "结果2"),
        ]

        digest = build_tool_digest(messages, "conv-dup")
        assert [item["call_id"] for item in digest["tools"]] == ["tc1", "tc2"]

    def test_parallel_tool_calls(self):
        """并行工具调用（同一 assistant 消息多个 tool_calls）"""
        messages = [
            _make_assistant_msg([
                {"id": "tc1", "name": "erp_agent", "args": {"query": "查当前期订单"}},
                {"id": "tc2", "name": "erp_agent", "args": {"query": "查基线期订单"}},
            ]),
            _make_tool_result("tc1", "当前期：48488笔"),
            _make_tool_result("tc2", "基线期：48003笔"),
        ]

        digest = build_tool_digest(messages, "conv-par")
        # 不同 hint → 不去重
        assert len(digest["tools"]) == 2


# ============================================================
# format_tool_digest 测试
# ============================================================


class TestFormatToolDigest:
    """格式化输出"""

    def test_normal_format(self):
        digest = {
            "tools": [
                {"name": "erp_agent", "hint": "查订单", "ok": True},
                {"name": "code_execute", "hint": "df.groupby", "ok": True},
            ],
        }
        result = format_tool_digest(digest)
        assert "[上轮工具执行记录]" in result
        assert "状态未知 erp_agent: 查订单" in result
        assert "状态未知 code_execute" in result
        assert "df.groupby" not in result
        # V3.3: 不再注入 staging 路径
        assert "staging/" not in result

    def test_error_tool_format(self):
        digest = {
            "tools": [{"name": "erp_agent", "hint": "查订单", "ok": False}],
        }
        result = format_tool_digest(digest)
        assert "状态未知 erp_agent" in result

    def test_empty_digest(self):
        assert format_tool_digest({}) == ""
        assert format_tool_digest(None) == ""


# ============================================================
# _extract_archive_meta 测试
# ============================================================


class TestExtractArchiveMeta:
    """归档元数据提取（容错）"""

    def test_staged_result(self):
        """正常 persisted-output 格式"""
        content = _make_staged_result("erp_agent", "abc12345", 45632)
        result = _extract_archive_meta(content, "erp_agent")
        assert "[已归档]" in result
        assert "erp_agent" in result
        assert "45632" in result
        assert "tool_result_erp_agent_abc12345.txt" in result
        assert "商品编码" in result
        assert "500" in result

    def test_non_staged_large_result(self):
        """非 staging 的大结果 → 前 200 字符"""
        content = "x" * 3000
        result = _extract_archive_meta(content, "web_search")
        assert "[已归档]" in result
        assert "web_search" in result
        assert "..." in result

    def test_no_tool_name_fallback(self):
        """无工具名时从文件名提取"""
        content = _make_staged_result("local_stock_query", "def67890")
        result = _extract_archive_meta(content, "")
        assert "local_stock_query" in result

    def test_extract_fields_with_pipe_separator(self):
        """提取 | 分隔的列名"""
        content = _make_staged_result()
        result = _extract_archive_meta(content)
        assert "商品编码" in result

    def test_malformed_content_graceful(self):
        """格式异常时不 crash，降级为前 200 字符"""
        content = "这是一段没有任何标记的超长文本" * 200
        result = _extract_archive_meta(content, "unknown_tool")
        assert "[已归档]" in result
        assert "unknown_tool" in result


# ============================================================
# compact_stale_tool_results 新行为测试
# ============================================================


class TestCompactStaleSmartArchive:
    """归档策略：短结果不压缩，大结果保留元数据"""

    def test_short_results_not_compressed(self):
        """≤2000 字符的短结果不被压缩"""
        messages = [
            _make_assistant_msg([{"id": "tc1", "name": "erp_agent", "args": {}}]),
            _make_tool_result("tc1", "短结果：488字符" * 20),  # ~300 chars
            _make_assistant_msg([{"id": "tc2", "name": "erp_agent", "args": {}}]),
            _make_tool_result("tc2", "短结果：488字符" * 20),
            _make_assistant_msg([{"id": "tc3", "name": "erp_agent", "args": {}}]),
            _make_tool_result("tc3", "最新结果"),
        ]

        compacted = compact_stale_tool_results(messages, keep_turns=1)
        # 前两轮都是短结果，不应被压缩
        assert compacted == 0
        assert "短结果" in messages[1]["content"]
        assert "短结果" in messages[3]["content"]

    def test_large_result_compressed_with_meta(self):
        """>2000 字符的大结果压缩但保留元数据"""
        # 生成 >2000 字符的 staged content（真实场景 preview 约 2000 字符）
        staged_content = _make_staged_result("erp_agent", "abc12345", 45632)
        # 填充 preview 到 >2000 字符
        padding = "\nC003    | 100     | 杭州" * 100
        staged_content = staged_content.replace("...共 500 条记录", padding + "\n...共 500 条记录")
        assert len(staged_content) > 2000, f"staged_content only {len(staged_content)} chars"

        messages = [
            _make_assistant_msg([{"id": "tc1", "name": "erp_agent", "args": {}}]),
            _make_tool_result("tc1", staged_content),
            _make_assistant_msg([{"id": "tc2", "name": "erp_agent", "args": {}}]),
            _make_tool_result("tc2", "最新短结果"),
        ]

        compacted = compact_stale_tool_results(messages, keep_turns=1)
        assert compacted == 1
        archived = messages[1]["content"]
        assert "[已归档]" in archived
        assert "tool_result_erp_agent_abc12345.txt" in archived
        assert "erp_agent" in archived


# ============================================================
# 辅助函数测试
# ============================================================


class TestHelpers:

    @pytest.mark.parametrize("args", ['{"query":"查订单数据"}', '{"code":"df.head(10)"}', 'not json'])
    def test_new_digest_does_not_duplicate_untrusted_arguments(self, args):
        msg = _make_assistant_msg([{"name": "code_execute", "id": "tc1"}])
        msg["tool_calls"][0]["function"]["arguments"] = args
        assert "hint" not in build_tool_digest([msg], "c")["tools"][0]

    def test_format_drops_legacy_staging_hint(self):
        result = format_tool_digest({
            "tools": [{
                "name": "file_analyze",
                "hint": "读取 staging/old.parquet",
                "ok": False,
            }],
        })
        assert "staging/" not in result

    @pytest.mark.parametrize("text", ["❌ 执行错误", "查询超时", "正常结果", "[已归档] xxx", ""])
    def test_text_does_not_override_status(self, text):
        msg = _make_assistant_msg([{"name": "web_search", "id": "tc1"}])
        digest = build_tool_digest([msg, _make_tool_result("tc1", text)], "c")
        assert digest["tools"][0]["state"] == "unknown"

    def test_legacy_claims_are_qualified(self):
        entries = [
            {"name": "erp_agent", "hint": "查订单", "ok": True},
            {"name": "erp_agent", "hint": "查订单", "ok": True, "staged": "new.txt"},
            {"name": "code_execute", "hint": "df.head", "ok": True},
        ]
        text = format_tool_digest({"tools": entries})
        assert text.count("状态未知") == 3
        assert "new.txt" not in text and "df.head" not in text
