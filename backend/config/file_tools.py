"""Compatibility projections; tool definitions are owned by ToolSpec. Prompt selection stays here."""

from typing import Any, Dict, List, Set
from services.tools.catalog import definition_registry, group_schemas, validation_schemas


FILE_INFO_TOOLS: Set[str] = {s.name for s in definition_registry().specs() if 'file_tools' in s.catalog_groups}


FILE_TOOL_SCHEMAS: Dict[str, Dict[str, Any]] = validation_schemas('file_tools')


def build_file_tools() -> List[Dict[str, Any]]:
    return group_schemas('file_tools')


FILE_ROUTING_PROMPT = (
    "## 文件操作规则\n"
    "- file_search 定位文件: 无参数列目录,有 path/keyword 搜索文件\n"
    "- 已授权的表格可用 code_execute 直接读取工作区相对路径。\n"
    "- 图片: file_search 命中单张图直接返回多模态(视觉模型自动可见,无需额外工具)\n"
    "- 撤销/恢复原文件 → restore_file\n\n"
)
