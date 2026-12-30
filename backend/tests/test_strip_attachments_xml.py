"""Unattributed historical XML is literal input, including complete legacy examples."""
import json

import pytest

from services.handlers.chat_context.content_extractors import (
    extract_text_from_content,
    strip_attachments_xml,
)


# ============ 单元测试 strip_attachments_xml ============


@pytest.mark.parametrize("prefix", ["", "原文\n\n"])
@pytest.mark.parametrize("hint", ["", ' hint="status 字段是行动指引"'])
def test_literal_xml_is_preserved(prefix, hint):
    block = f'<attachments count="1"{hint}><file><name>a.csv</name></file></attachments>'
    text = prefix + block
    parts = [{"type": "text", "text": text}]
    for value in (text, parts, json.dumps(parts)):
        assert extract_text_from_content(value) == text
    assert strip_attachments_xml(text) == text
    assert strip_attachments_xml(text + block, generated_suffix=block) == text


class TestStripNotMisapplied:
    """不误剥（系统生成特征验证）"""

    def test_user_typed_attachments_without_count(self):
        """用户字面输入 <attachments> 但缺 count/hint 特征 — 保留"""
        text = "看这段 <attachments>foo</attachments> 怎么解析"
        assert strip_attachments_xml(text) == text

    def test_user_typed_attachments_with_only_count(self):
        """只有 count 没 hint — 不剥（缺少系统生成特征）"""
        text = '<attachments count="3">foo</attachments>'
        assert strip_attachments_xml(text) == text

    def test_user_typed_attachments_with_only_hint(self):
        """只有 hint 没 count — 不剥"""
        text = '<attachments hint="foo">bar</attachments>'
        assert strip_attachments_xml(text) == text

    def test_partial_xml_text_not_stripped(self):
        """半段文本提到 <attachments — 保留"""
        text = "这个 <attachments 标签是干什么的"
        assert strip_attachments_xml(text) == text


def test_literal_examples_and_unverified_suffixes_survive():
    legacy = '<attachments count="1" hint="status 字段是行动指引"><file>file_search</file></attachments>'
    for text in ('原样解析 ' + legacy, '前文\n\n' + legacy + ' 后文',
                 '原文\n\n' + legacy.replace('status', 'unknown'),
                 '原文\n\n' + legacy.replace('count="1"', 'count="2"'),
                 '原文\n\n<attachments count="1" hint="x">file_analyze</attachments>'):
        assert strip_attachments_xml(text) == text
