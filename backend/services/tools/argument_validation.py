"""Validate the schema vocabulary used by native model tools.

Image calls retain their dedicated rejection format and correction policy.
"""
from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
import math
import re
from urllib.parse import unquote

from .spec import thaw


class ToolArgumentValidationError(ValueError):
    code = "IMAGE_TOOL_ARGUMENTS_INVALID"

    def __init__(self, issues, schema):
        self.issues = issues[:16]
        self.schema = schema
        super().__init__(json.dumps({
            "code": self.code, "accepted": False, "submission_state": "not_accepted",
            "issues": self.issues,
            "parameters": schema,
            "message": "未创建图片任务，未预扣图片积分。按当前合同修正参数；保留提示词原文、参考图顺序和已确认规格。实际资料不明确时询问用户。",
        }, ensure_ascii=False))


def _local_schema_reference(root, reference):
    if reference == '#':
        return root
    if not reference.startswith('#/'):
        raise ValueError('仅支持工具合同内的本地引用')
    target = root
    for part in unquote(reference[2:]).split('/'):
        token = part.replace('~1', '/').replace('~0', '~')
        target = target[int(token)] if isinstance(target, (list, tuple)) else target[token]
    if not isinstance(target, (Mapping, bool)):
        raise ValueError('引用目标不是 Schema')
    return target


class _InvalidSchemaReference(ValueError):
    pass


def _issues(value, schema, *, image_hints=True, on_issue=None):
    try:
        return _schema_issues(value, schema, schema, "$", 0, image_hints, on_issue)
    except _InvalidSchemaReference as error:
        if on_issue is not None:
            on_issue(())
        return [{"path": str(error), "reason": "工具合同引用无效"}]


def _schema_issues(value, schema, root, path, depth, image_hints, on_issue=None, location=()):
    # Report only failing assertions, never speculative branches of a choice.
    # Consumers can aggregate paths while the public diagnostic list stays bounded.
    def nested(child, definition, child_path=path, *, key=None, probe=False):
        report = None if probe else on_issue
        position = location + (key,) if report is not None and key is not None else location
        return _schema_issues(child, definition, root, child_path, depth + 1, image_hints, report, position)

    issues = []
    def add(reason, field=path, *, key=None):
        if on_issue is not None:
            on_issue(location if key is None else location + (key,))
        if len(issues) < 16:
            issues.append({"path": field, "reason": reason})

    if depth > 24:
        add("结构层级超过限制")
        return issues
    if isinstance(schema, bool):
        if not schema:
            add("不允许该值")
        return issues
    if "$ref" in schema:
        try:
            target = _local_schema_reference(root, schema["$ref"])
        except (ValueError, TypeError, KeyError, IndexError, AttributeError):
            raise _InvalidSchemaReference(path) from None
        issues.extend(nested(value, target))
    expected = schema.get("type")
    matches = {
        "object": isinstance(value, Mapping), "array": isinstance(value, (list, tuple)),
        "string": isinstance(value, str), "integer": type(value) is int,
        "boolean": type(value) is bool, "number": type(value) in (int, float), "null": value is None,
    }
    if expected and not any(matches.get(kind, False) for kind in (expected if isinstance(expected, list) else [expected])):
        add(f"类型必须为 {expected}")
        return issues
    if "anyOf" in schema and not any(not nested(value, branch, probe=True) for branch in schema['anyOf']):
        add('不符合anyOf参数分支')
    if "if" in schema:
        branch = schema.get('then') if not nested(value, schema['if'], probe=True) else schema.get('else')
        if branch is not None:
            issues.extend(nested(value, branch))
    if "allOf" in schema:
        for branch in schema['allOf']:
            issues.extend(nested(value, branch))
    if "not" in schema and not nested(value, schema['not'], probe=True):
        add('命中禁止的参数组合')
    if "const" in schema and value != schema['const']:
        add('值不符合const')
    if "enum" in schema and value not in schema["enum"]:
        add("可选值为 " + json.dumps(schema["enum"], ensure_ascii=False))
    if "oneOf" in schema:
        count = sum(not nested(value, branch, probe=True) for branch in schema["oneOf"])
        if count != 1:
            add("必须且只能选择一种参数形式")
    if isinstance(value, Mapping):
        for bound, violates in (('minProperties', len(value) < schema.get('minProperties', 0)),
                                ('maxProperties', len(value) > schema.get('maxProperties', len(value)))):
            if violates:
                add(f'{bound}={schema[bound]}')
        properties = schema.get("properties", {})
        for key in schema.get("required", ()):
            if key not in value:
                add("缺少必填字段", f"{path}.{key}", key=key)
        for key, required in schema.get("dependentRequired", {}).items():
            if key in value:
                for dependency in required:
                    if dependency not in value:
                        add(f"使用 {key} 时必须填写 {dependency}")
        for key, child in value.items():
            child_path = f"{path}.{str(key)[:80]}"
            if key not in properties:
                if schema.get("additionalProperties") is False:
                    reason = "未知字段"
                    alias = {"format": "output_format", "size": "resolution"}.get(key)
                    if image_hints and path == "$" and alias:
                        reason += f"；请使用 {alias}，实际值须符合该字段定义"
                    if image_hints and path == "$" and key in {"model", "model_name"}:
                        reason += "；生图模型由服务器固定，无需选择"
                    add(reason, child_path, key=key)
            else:
                issues.extend(nested(child, properties[key], child_path, key=key))
    if isinstance(value, (list, tuple)):
        for bound, op in (("maxItems", lambda n: len(value) > n), ("minItems", lambda n: len(value) < n)):
            if bound in schema and op(schema[bound]):
                add(f"{bound}={schema[bound]}")
        if schema.get('uniqueItems'):
            keys = [json.dumps(thaw(child), sort_keys=True, allow_nan=False) for child in value]
            if len(set(keys)) != len(keys):
                add('数组元素必须唯一')
        if "items" in schema:
            for index, child in enumerate(value):
                issues.extend(nested(child, schema["items"], f"{path}[{index}]", key=index))
    if isinstance(value, str):
        for bound, op in (("minLength", lambda n: len(value) < n), ("maxLength", lambda n: len(value) > n)):
            if bound in schema and op(schema[bound]):
                add(f"{bound}={schema[bound]}")
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            add("格式不符合字段 pattern")
    if type(value) in (int, float):
        if type(value) is float and not math.isfinite(value):
            add('数值必须有限')
        if 'minimum' in schema and value < schema['minimum']:
            add(f"最小值为 {schema['minimum']}")
        if 'maximum' in schema and value > schema['maximum']:
            add(f"最大值为 {schema['maximum']}")
    return issues[:16]


def validate_model_image_arguments(spec, arguments):
    schema = spec.to_schema() if spec is not None else None
    parameters = (schema or {}).get("function", {}).get("parameters")
    if not isinstance(parameters, dict) or parameters.get("type") != "object":
        raise ValueError("IMAGE_TOOL_CONTRACT_UNAVAILABLE")
    issues = _issues(thaw(arguments), parameters)
    if issues:
        raise ToolArgumentValidationError(issues, parameters)


def decode_tool_arguments(raw):
    def pairs(items):
        value = dict(items)
        if len(value) != len(items):
            raise ValueError("重复字段")
        return value
    def finite(value):
        if isinstance(value, dict):
            return all(finite(child) for child in value.values())
        if isinstance(value, list):
            return all(finite(child) for child in value)
        return not isinstance(value, float) or math.isfinite(value)
    value = json.loads(raw, object_pairs_hook=pairs) if raw else {}
    if not isinstance(value, dict) or not finite(value):
        raise ValueError("必须是有效 JSON 对象，数值必须有限")
    return value



def batch_fingerprint(calls, *, revision_fences=()):
    """Preserve execution order and opaque invalid input, ignoring transport IDs."""
    normalized = []
    for call in calls:
        name = call.get("name", "")
        raw = call.get("arguments", "")
        try:
            arguments = decode_tool_arguments(raw)
        except (TypeError, ValueError, RecursionError):
            arguments = str(raw)
        else:
            if name in revision_fences:
                arguments.pop("expected_revision", None)
        normalized.append({"name": name, "arguments": arguments})
    # Independent task reads commute. Preserve order for every other batch.
    if normalized and all(item["name"] in revision_fences for item in normalized):
        normalized.sort(key=lambda item: json.dumps(item, sort_keys=True))
    encoded = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8", "surrogatepass")).hexdigest()


# Existing image callers share the same parser without changing their error contract.
decode_image_arguments = decode_tool_arguments


def parse_model_image_arguments(spec, raw):
    parameters = spec.to_schema()["function"]["parameters"]
    try:
        value = decode_image_arguments(raw)
    except (ValueError, TypeError) as exc:
        raise ToolArgumentValidationError([{"path": "$", "reason": "参数必须是有效 JSON 对象；字段不能重复、数值必须有限"}], parameters) from exc
    return value


def argument_syntax_issue(raw, error, *, include_path=True):
    """Keep offsets, never echo the input. Only structured drafts need authored paths."""
    position = getattr(error, 'pos', None) if isinstance(raw, str) else None
    issue = {'path': '$', 'reason': str(error), 'character_offset': position, 'utf8_byte_offset': None}
    if position is None:
        return issue
    text = raw
    try:
        issue['utf8_byte_offset'] = len(text[:position].encode('utf-8'))
    except UnicodeEncodeError:
        # A lone surrogate has a character position but no UTF-8 byte offset.
        return issue
    if not include_path:
        return issue
    stack = []
    key = None
    colon = re.compile(r'\s*:')
    # Tokens inside strings are consumed whole, so braces in authored prose
    # never affect the diagnostic container path.
    for match in re.finditer(r'"(?:\\.|[^"\\])*"|[{}\[\]:,]|[^\s{}\[\]:,]+', text[:position]):
        token = match.group()
        if token in ('{', '['):
            parent = stack[-1] if stack else None
            path = ('$' if parent is None else
                    parent['path'] + (f"[{parent['index']}]" if parent['array'] else '.' + str(key)))
            stack.append({'path': path, 'array': token == '[', 'index': 0})
            key = None
        elif token in ('}', ']'):
            if stack:
                stack.pop()
        elif token == ',':
            if stack and stack[-1]['array']:
                stack[-1]['index'] += 1
            key = None
        elif token.startswith('"') and colon.match(text, match.end(), position):
            key = json.loads(token)
    diagnostic = {}
    actual = text[position:position + 1]
    if stack and actual in ('}', ']'):
        expected = ']' if stack[-1]['array'] else '}'
        if actual != expected:
            diagnostic = {'kind': 'container_not_closed', 'expected_token': expected, 'actual_token': actual,
                'message': f"{stack[-1]['path']} 的{'数组' if stack[-1]['array'] else '对象'}尚未闭合，遇到了 {actual}；应先核对该容器的 {expected}。"}
    return {**issue, 'path': stack[-1]['path'] if stack else '$', **diagnostic}
