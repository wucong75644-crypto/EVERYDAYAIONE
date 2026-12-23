"""工具参数校验网关

架构层统一拦截 LLM 幻觉参数 + 必填缺失，位于 JSON 解析之后、工具执行之前。
适用于所有工具（local / remote / code），不依赖具体工具实现。

设计原则：
- 模型循环以已消费尝试中的公开函数为准，内部调用可传原始工具列表
- 模型入口遵守当轮封闭定义；旧开放定义保留兼容行为
- 必填缺失 → 返回错误信息让模型重试
- generate_image 使用完整当前合同，未知/错误字段拒绝，不清洗；聊天 Actor 限制纠错轮
- 纯函数，无状态，可独立单测
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from loguru import logger


def lookup_schema(
    tool_name: str,
    selected_tools: List[Dict[str, Any]] | Dict[str, dict],
) -> Optional[Dict[str, Any]]:
    """从 selected_tools 中查找工具的 parameters schema。

    模型循环传本次公开函数的名称索引，兼容调用仍可传工具列表。
    [{"type": "function", "function": {"name": "xxx", "parameters": {...}}}]
    """
    if isinstance(selected_tools, dict):
        return selected_tools.get(tool_name, {}).get("parameters")
    for tool_def in selected_tools:
        func_def = tool_def.get("function", {})
        if func_def.get("name") == tool_name:
            return func_def.get("parameters")
    return None


def missing_contract(tool_name: str, reason: str = "TOOL_NOT_OFFERED") -> str:
    if tool_name == "generate_image" and reason == "TOOL_NOT_OFFERED":
        return "IMAGE_TOOL_CONTRACT_UNAVAILABLE：当前轮未提供此工具，不能执行或猜测参数。"
    return reason + "：本轮未提供可用的工具定义，未派发。"


def validate_tool_args(
    tool_name: str,
    args: Dict[str, Any],
    selected_tools: List[Dict[str, Any]] | Dict[str, dict],
    *,
    model_entrypoint: bool = False,
) -> Tuple[Dict[str, Any], Optional[str]]:
    """校验并清洗工具参数。

    Returns:
        (cleaned_args, error_msg)
        - error_msg=None  → 校验通过，使用 cleaned_args 执行
        - error_msg=str   → 校验失败，将 error_msg 回传模型重试
    """
    schema = lookup_schema(tool_name, selected_tools)
    if schema is None and (model_entrypoint or tool_name == "generate_image"):
        return args, missing_contract(tool_name)
    if model_entrypoint and isinstance(selected_tools, dict):
        from services.tools.model_contracts import offered_argument_error
        return args, offered_argument_error(tool_name, args, schema, public=True)
    if tool_name == "generate_image":
        from services.tools.argument_validation import _issues, ToolArgumentValidationError
        issues = _issues(args, schema)
        return args, str(ToolArgumentValidationError(issues, schema)) if issues else None
    from services.tools.model_contracts import REVIEWED_MODEL_TOOLS, model_argument_error, offered_argument_error
    if schema is not None and (tool_name == 'web_search' or model_entrypoint and tool_name in REVIEWED_MODEL_TOOLS):
        return args, model_argument_error(tool_name, args, schema)
    if model_entrypoint and schema is not None and schema.get("additionalProperties") is False:
        # Never coerce or drop fields before a connector's own policy and request validation.
        return args, offered_argument_error(tool_name, args, schema)
    if schema is None:
        # 工具不在 selected_tools 中（动态注入等场景），跳过校验
        return args, None

    properties = schema.get("properties", {})
    required = set(schema.get("required", []))

    # ── 0. 旧参数迁移（向后兼容协议升级）──
    # erp_agent: query → task（通信协议结构化，§2.1）
    if tool_name == "erp_agent" and "query" in args and "task" not in args:
        args = {**args, "task": args.pop("query")}

    # ── 1. 过滤幻觉参数：只保留 schema 中声明的 key ──
    valid_keys = set(properties.keys())
    hallucinated = set(args.keys()) - valid_keys
    if hallucinated:
        logger.warning(
            f"ToolArgsValidator hallucinated params stripped | "
            f"tool={tool_name} | dropped={hallucinated}"
        )
    cleaned = {k: v for k, v in args.items() if k in valid_keys}

    # ── 1.5 类型校验：LLM 常见类型偏差统一修正 ──
    # object: string→dict | integer: string→int | boolean: string→bool
    import json as _json
    for key, prop in properties.items():
        if key not in cleaned:
            continue
        expected_type = prop.get("type")
        value = cleaned[key]

        # object: LLM 双重序列化 → 尝试 json.loads 还原
        if expected_type == "object" and isinstance(value, str):
            try:
                parsed = _json.loads(value)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, dict):
                logger.warning(
                    f"ToolArgsValidator type coerced | tool={tool_name} | "
                    f"param={key} | string→object"
                )
                cleaned[key] = parsed
            else:
                return cleaned, (
                    f"参数 `{key}` 类型错误：期望 object(dict)，"
                    f"收到 string。请传 JSON 对象，例如 {key}={{\"keyword\": \"xxx\"}}"
                )

        # integer: "20" → 20, 20.0 → 20
        elif expected_type == "integer" and not isinstance(value, int):
            if isinstance(value, str):
                try:
                    cleaned[key] = int(value)
                    logger.warning(
                        f"ToolArgsValidator type coerced | tool={tool_name} | "
                        f"param={key} | string→int"
                    )
                except ValueError:
                    return cleaned, (
                        f"参数 `{key}` 类型错误：期望 integer，"
                        f"收到 \"{value}\"。请传整数，例如 {key}=20"
                    )
            elif isinstance(value, float) and value == int(value):
                cleaned[key] = int(value)
            else:
                return cleaned, (
                    f"参数 `{key}` 类型错误：期望 integer，收到 {type(value).__name__}"
                )

        # boolean: "true"/"false" → True/False（最危险：Python 中 "false" 是 truthy）
        elif expected_type == "boolean" and isinstance(value, str):
            lower = value.strip().lower()
            if lower in ("true", "1"):
                cleaned[key] = True
            elif lower in ("false", "0"):
                cleaned[key] = False
            else:
                return cleaned, (
                    f"参数 `{key}` 类型错误：期望 boolean，"
                    f"收到 \"{value}\"。请传 true 或 false"
                )
            logger.warning(
                f"ToolArgsValidator type coerced | tool={tool_name} | "
                f"param={key} | string→bool"
            )

        # array: LLM 双重序列化 → 尝试 json.loads 还原
        elif expected_type == "array" and isinstance(value, str):
            try:
                parsed = _json.loads(value)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, list):
                logger.warning(
                    f"ToolArgsValidator type coerced | tool={tool_name} | "
                    f"param={key} | string→array"
                )
                cleaned[key] = parsed
            else:
                return cleaned, (
                    f"参数 `{key}` 类型错误：期望 array(list)，"
                    f"收到 string。请传 JSON 数组"
                )

    # Mapped calls are assembled and validated against the canonical tool
    # contract before dispatch. Unmapped calls must still satisfy their original
    # required/alternative branches; exposing chat_input cannot erase that gate.
    if 'chat_input' in properties and 'anyOf' in schema and 'chat_input' not in cleaned:
        from services.tools.argument_validation import _issues
        if _issues(cleaned, {'anyOf': schema['anyOf']}):
            return cleaned, '参数校验失败：缺少原工具必填参数；引用聊天内容时提交chat_input输入映射。'

    # ── 2. 必填参数缺失检查 ──
    missing = required - set(cleaned.keys())
    if missing:
        # 构建可用参数提示，帮助模型自行纠正
        param_hints = []
        for key in sorted(missing):
            prop = properties.get(key, {})
            desc = prop.get("description", "")
            enum_vals = prop.get("enum")
            hint = f"  - {key}"
            if desc:
                hint += f": {desc}"
            if enum_vals:
                hint += f" (可选值: {', '.join(str(v) for v in enum_vals)})"
            param_hints.append(hint)

        error_msg = (
            f"参数校验失败 — 缺少必填参数:\n"
            + "\n".join(param_hints)
            + "\n请向用户确认缺失的参数，禁止自行猜测参数值。"
        )
        return cleaned, error_msg

    return cleaned, None
