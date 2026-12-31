"""
文件操作工具定义

file_search 仅定位文件；file_analyze 单独治理表格并转 staging。
file_search 命中图片时直接返回多模态（FileReadResult type=image）。
restore_file 恢复文件。
"""

from typing import Any, Dict, List, Set

from config.file_call_contract import FILE_ANALYZE_SELECTOR_GUIDANCE, FILE_LISTING_GUIDANCE

FILE_INFO_TOOLS: Set[str] = {
    "file_search",
    "file_analyze",
    "file_delete",
    "restore_file",
}

FILE_TOOL_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "file_search": {
        "required": [],
        "properties": {
            "path": {"type": "string"},
            "keyword": {"type": "string"},
            "file_pattern": {"type": "string"},
            "scope": {"type": "string", "enum": ["current", "workspace"]},
        },
    },
    "restore_file": {
        "required": [],
        "properties": {
            "filename": {"type": "string"},
            "record_id": {"type": "integer"},
        },
    },
    "file_analyze": {
        "required": [],
        "properties": {
            "resource_ref": {"type": "string"},
            "file_id": {"type": "string"},
            "path": {"type": "string"},
            "scope": {"type": "string", "enum": ["current", "workspace"]},
        },
    },
    "file_delete": {
        "required": [],
        "properties": {
            "resource_refs": {"type": "array", "items": {"type": "string"}},
            "file_ids": {"type": "array", "items": {"type": "string"}},
            "files": {
                "type": "array",
                "items": {"type": "string"},
                "description": "要删除的文件名或相对路径列表",
            },
        },
    },
}

def build_file_tools() -> List[Dict[str, Any]]:
    """构建文件操作工具定义（file_search / file_analyze / file_delete / restore_file）"""
    tools = [
        {
            "type": "function",
            "function": {
                "name": "file_search",
                "description": (
                    "在指定范围定位文件或发现候选，返回 resource_ref 和兼容 file_id；不转换文件。只用已声明参数，不支持 max_results。\n"
                    "- 用户给出完整文件名或完整相对路径：通过 path 原样复制，不增删空格或改写标点。\n"
                    "- 按主题找文件时，优先用 keyword 一次检索全部格式，直接筛选返回的匹配项。仅需特定格式时才用 file_pattern（如 *.csv）。结果已覆盖请求时不再逐个扩展名重搜。\n"
                    "- 工作区内仅用 path 列目录时只列一层，根目录为 .。加 keyword 或 file_pattern 会递归查找获准的子目录。\n"
                    "普通聊天默认检索获准工作区，其中包含本轮和历史聊天上传文件。只有用户明确限定本轮附件时才用 scope=current。"
                    "只查文件是否存在、文件数或相对路径时，可直接按命中项回答。结果不完整时注明已查范围。\n"
                    "列表仅定位文件，不能据此判断画面。看图时用 path 原样复制单张图片的工作区相对路径，收到图片后再判断。\n"
                    "多个候选按文件编号与路径区分；新搜索返回的 resource_ref 可直接用作后续工具的文件选择器，"
                    "已有附件 ID 则直接使用 ID，不再拼写文件名。\n"
                    + FILE_LISTING_GUIDANCE
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": (
                                "目录、完整文件名或完整相对路径。完整文件名可定位子目录中的文件；原样复制，不增删空格。"
                                "完整路径必须准确；同名文件需选择完整路径。"
                            ),
                        },
                        "keyword": {
                            "type": "string",
                            "description": "文件名包含的主题词。找某类内容但未指定扩展名时，只传此项即可同时覆盖所有格式，按返回的文件名和类型筛选。",
                        },
                        "file_pattern": {
                            "type": "string",
                            "description": "文件名通配符（如 *.csv、report*），未指定格式时可省略，与 keyword 取交集。仅用户限定具体扩展名或明确的名称模式时填写。泛指表格、图片等类别时省略，避免逐格式搜索。零命中仅表示本次筛选无匹配，不能据此排除其他格式。",
                        },
                        "scope": {
                            "type": "string",
                            "enum": ["current", "workspace"],
                            "description": (
                                "可省略。普通聊天默认 workspace，检索获准工作区及其中的聊天历史附件；"
                                "current 仅本轮附件，只在用户明确限定时使用。定时/预检任务仍受原授权资源范围约束。"
                            ),
                        },
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "file_analyze",
                "description": (
                    "表格分析：读取数据文件（.xlsx/.xls/.csv/.tsv）并整份暂存，生成 Parquet 缓存。分析可能仅覆盖部分数据，以回执标明的范围为准。\n"
                    "自动处理多级表头、合并单元格、表头偏移、特殊行检测，"
                    "内部暂存完整的源文件快照，可登记文件索引。仅在获准处理整份文件时使用。\n\n"
                    "When to use:\n"
                    "- 需要核对表头、字段、行数、样本或表内数据时进行首次治理。attachments 中 status=raw 仅表示尚未处理。\n"
                    "- 仅整区读权下可返回 Parquet 路径。单件授权只返回分析结果，不提供缓存路径。若回执已满足需求，无需另行调用工具。仍需计算且有代码执行权限时，可将回执给出的同版本 Parquet 路径交给 code_execute 用 DuckDB 或 pandas 分析，先核对覆盖范围。\n\n"
                    "When NOT to use:\n"
                    "- 只允许读取表头、指定工作表或单元格时，无法限定读取范围。\n"
                    "- 不支持图片（.png/.jpg/.jpeg/.gif/.webp/.bmp）、PDF、Word、PPT 或普通文本。\n\n"
                    "Returns: 列名、数据类型、行数、样本数据、Parquet 缓存相对路径。\n"
                    "多表分类可能排除汇总表等，按实际合并范围解读。已有同版本、同范围的可用结果时可复用。\n"
                    + FILE_ANALYZE_SELECTOR_GUIDANCE
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "resource_ref": {
                            "type": "string", "description": "file_search 返回的资源引用，原样传入；可自动确定位置，系统仍检查当前动作权限。文件变化后需重新搜索。",
                        },
                        "file_id": {
                            "type": "string",
                            "pattern": "^fid_[a-z0-9]{8}$",
                            "description": "文件 ID（fid_xxx），从历史文件目录或 <attachments> 的 <id> 原样传入。新搜索结果优先使用 resource_ref。",
                        },
                        "path": {
                            "type": "string",
                            "description": "（兼容老协议）文件名或相对路径。与其他选择器同时提供时必须指向同一文件。",
                        },
                        "scope": {
                            "type": "string",
                            "enum": ["current", "workspace"],
                            "description": (
                                "省略时根据已验证资源引用或本轮明确浏览范围定位，无绑定时为 current；显式 current 不扩大。用户指定工作区文件时"
                                "才使用 workspace。"
                            ),
                        },
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "file_delete",
                "description": (
                    "删除工作区文件。优先将 file_search 返回的目标 resource_ref 原样放入 resource_refs 列表。\n"
                    "也可将附件或搜索结果的 file_id 放入 file_ids，或用 files 指定文件名或相对路径。file_ids 与 files 合并去重，若同时传 resource_refs，两边必须指向同一组文件。\n"
                    "须通过权限和确认检查。按回执逐项核对，结果未明时先查原单，不要重复删除。\n"
                    "只有删除记录未过期且备份可用时，才可能恢复。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "resource_refs": {
                            "type": "array", "items": {"type": "string"},
                            "description": "file_search 返回的 resource_ref 列表，优先使用；不得自行编造。",
                        },
                        "file_ids": {
                            "type": "array",
                            "items": {
                                "type": "string",
                                "pattern": "^fid_[a-z0-9]{8}$",
                            },
                            "description": "要删除的 file_id 列表（如 ['fid_a3f2b1c9']）。从 <attachments> 的 <id> 或 file_search 返回的 [fid_xxx] 获取。",
                        },
                        "files": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "（兼容老协议）文件名或相对路径列表。与 file_ids 同时提供时合并；不存在或歧义时整批不执行。",
                        },
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "restore_file",
                "description": (
                    "恢复已删除的文件，用于撤销删除或找回文件。至少提供非空文件名 filename 或正整数删除记录号 record_id，同时提供时须指向同一记录。\n"
                    "范围受限时按名称或路径仅列出获准候选，即使只有一条也须指定 record_id 才能恢复。拥有完整工作区恢复权限时，名称唯一匹配可直接恢复；多条匹配须明确记录号。\n"
                    "仅可恢复未过期且备份可用的记录，原位置已占用时不覆盖。结果未明时先查原单，不要重复恢复。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "record_id": {
                            "type": "integer", "description": "删除记录 ID；同名有多条记录时从候选中选择。",
                        },
                        "filename": {
                            "type": "string",
                            "description": "要恢复的文件名（如 '销售报表.xlsx'）",
                        },
                    },
                    "required": [],
                },
            },
        },
    ]

    from config.file_call_contract import selector_parameters
    for tool in tools:
        function = tool['function']
        function['parameters'] = selector_parameters(function['name'], function['parameters'])
    return tools
