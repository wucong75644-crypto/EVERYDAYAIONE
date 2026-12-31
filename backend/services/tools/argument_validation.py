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


def _json_equal(value, expected):
    """Schema equality separates JSON booleans from numbers even inside frozen collections."""
    if isinstance(expected, Mapping):
        return (isinstance(value, Mapping) and value.keys() == expected.keys()
                and all(_json_equal(value[key], item) for key, item in expected.items()))
    if isinstance(expected, (list, tuple)):
        return (isinstance(value, (list, tuple)) and len(value) == len(expected)
                and all(_json_equal(left, right) for left, right in zip(value, expected)))
    return isinstance(value, bool) == isinstance(expected, bool) and value == expected


def _tagged_branch(value, branches):
    """Select diagnostics only when required constants rule out every alternative."""
    if not isinstance(value, Mapping):
        return None
    selected = None
    for branch in branches:
        if not isinstance(branch, Mapping) or branch.get('type') != 'object':
            return None
        fields = branch.get('properties', {})
        tags = {k: fields[k]['const'] for k in branch.get('required', ())
                if isinstance(fields.get(k), Mapping) and 'const' in fields[k]}
        if not tags:
            return None
        if all(k in value and _json_equal(value[k], expected) for k, expected in tags.items()):
            if selected is not None:
                return None
            selected = branch
    return selected


def _issues(value, schema, *, image_hints=True, on_issue=None):
    try:
        return _schema_issues(value, schema, schema, "$", 0, image_hints, on_issue)
    except _InvalidSchemaReference as error:
        if on_issue is not None:
            on_issue(())
        return [{"path": str(error), "reason": "工具合同引用无效"}]


def _schema_issues(value, schema, root, path, depth, image_hints, on_issue=None, location=(), *, tagged=False):
    # Report only failing assertions, never speculative branches of a choice.
    # Consumers can aggregate paths while the public diagnostic list stays bounded.
    def nested(child, definition, child_path=path, *, key=None, probe=False, choice=False):
        report = None if probe else on_issue
        position = location + (key,) if report is not None and key is not None else location
        return _schema_issues(child, definition, root, child_path, depth + 1, image_hints, report, position,
                              tagged=choice)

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
    if "anyOf" in schema:
        branches = schema['anyOf']
        if len(branches) == 1:
            # Projection can leave just one alternative. Surface its actual
            # failing fields, but keep repair eligibility at the parent.
            details = nested(value, branches[0], probe=True)
            if details:
                if on_issue is not None:
                    on_issue(location)
                issues.extend(details)
        elif not any(not nested(value, branch, probe=True) for branch in branches):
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
    if "const" in schema and not _json_equal(value, schema['const']):
        add('值不符合const')
    if "enum" in schema and not any(_json_equal(value, option) for option in schema["enum"]):
        add("可选值为 " + json.dumps(thaw(schema["enum"]), ensure_ascii=False))
    if "oneOf" in schema:
        branches = schema["oneOf"]
        selected = _tagged_branch(value, branches)
        details = []
        count = 0
        for branch in branches:
            failed = nested(value, branch, probe=True, choice=branch is selected)
            if not failed:
                count += 1
            elif branch is selected:
                details = failed
        if count == 0 and details:
            # Only refine the public diagnostic. Never expand a repair scope
            # from a failed branch or let a branch probe authorize a write.
            if on_issue is not None:
                on_issue(location)
            issues.extend(details)
        elif count != 1:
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
                    if tagged and properties and sum(map(len, properties)) <= 120:
                        reason += "；本层仅允许 " + "、".join(properties)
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


def _decode_strict(raw):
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


def _copy_json(value):
    # JSON contains only dict/list containers and immutable scalars. Avoid
    # consuming the recursion limit when a legacy reader accepts a deep value.
    if type(value) not in (dict, list):
        return value
    result = value.copy()
    pending = [(value, result)]
    while pending:
        source, target = pending.pop()
        for key, child in (source.items() if type(source) is dict else enumerate(source)):
            if type(child) in (dict, list):
                target[key] = child.copy()
                pending.append((child, target[key]))
    return result


class ProposalArguments:
    """A single model batch. Never attach this or decoded values to wire calls."""

    def __init__(self, calls):
        self.reset(calls)

    @property
    def bound(self):
        return bool(self._originals)

    def reset(self, calls):
        """Bind only after streamed fragments and transport IDs are finalized."""
        self._results = {}
        self._staged = None
        # Strong references prevent identity reuse. A copied/recovered call misses
        # even with an identical transport ID and identical JSON.
        self._ordinary = {}
        self._originals = {}
        self.bind_calls(calls)

    def bind_calls(self, calls):
        """A host transformation creates fresh parse slots even for identical bytes."""
        self._originals.update({
            id(call): (call, call.get('name'), call.get('id'), call.get('arguments'))
            for call in calls if isinstance(call, dict) and type(call.get('arguments')) is str
            and id(call) not in self._originals
        })

    def bind_staged_copy(self, original, staged):
        """Remember the exact host copy made at staging, never a reloaded ledger."""
        if id(original) in self._originals and staged == original:
            self._staged = original, staged

    def decode_staged(self, staged):
        if self._staged is not None:
            original, saved = self._staged
            if saved is staged and original == staged:
                return self._decode(original, staged['arguments'])
        return _decode_strict(staged['arguments'])

    def _matches(self, call, raw):
        key = id(call)
        original = self._originals.get(key)
        if original is None:
            return False
        _, name, transport_id, text = original
        if (type(raw) is str and type(call.get('arguments')) is str and raw == text
                and call.get('arguments') == text and call.get('name') == name and call.get('id') == transport_id):
            return True
        self._originals.pop(key)
        self._results.pop(key, None)
        self._ordinary.pop(key, None)
        return False

    def _decode(self, call, raw):
        if not self._matches(call, raw):
            return _decode_strict(raw)
        key = id(call)
        if key not in self._results:
            try:
                self._results[key] = _decode_strict(raw)
            except (ValueError, TypeError, RecursionError) as error:
                # Store only constructor data. Re-raising an exception instance
                # would retain every consumer's traceback and mutable context.
                args = ((error.msg, error.doc, error.pos)
                        if isinstance(error, json.JSONDecodeError) else error.args)
                self._results[key] = (type(error), args)
                raise
        result = self._results[key]
        if isinstance(result, tuple):
            error_type, args = result
            raise error_type(*args)
        return _copy_json(result)


def decode_tool_arguments(raw, *, proposal=None, call=None):
    if type(proposal) is ProposalArguments:
        return proposal._decode(call, raw)
    return _decode_strict(raw)


def proposal_input(call, proposal):
    """Read proposal evidence without changing native/replay JSON contracts."""
    if type(proposal) is not ProposalArguments or not proposal._matches(call, call.get('arguments')):
        return json.loads(call['arguments'])
    raw = call['arguments']
    key = id(call)
    if raw and key in proposal._results:
        return proposal._decode(call, raw)
    # Ordinary reads may share a value but can never satisfy a strict decoder.
    if key not in proposal._ordinary:
        proposal._ordinary[key] = json.loads(raw)
    return _copy_json(proposal._ordinary[key])


def batch_fingerprint(calls, *, revision_fences=(), proposal=None):
    """Preserve execution order and opaque invalid input, ignoring transport IDs."""
    normalized = []
    for call in calls:
        name = call.get("name", "")
        raw = call.get("arguments", "")
        try:
            arguments = decode_tool_arguments(raw, proposal=proposal, call=call)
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


def parse_model_image_arguments(spec, raw, *, proposal=None, call=None):
    parameters = spec.to_schema()["function"]["parameters"]
    try:
        value = decode_image_arguments(raw, proposal=proposal, call=call)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ToolArgumentValidationError([{"path": "$", "reason": "参数必须是有效 JSON 对象；字段不能重复、数值必须有限"}], parameters) from exc
    return value


def _complete_root(raw):
    try:
        json.JSONDecoder().raw_decode(raw, len(raw) - len(raw.lstrip(' \t\r\n')))
    except (ValueError, RecursionError):
        return False
    return True


def is_json_truncation(raw: str, error: json.JSONDecodeError) -> bool:
    """Probe syntax only. A partial token must be legal at this exact position."""
    if error.pos == len(raw):
        return True
    tail = raw[error.pos:]
    if tail.startswith('"'):
        escapes = len(raw) - len(raw.rstrip('\\'))
        suffix = '""' if escapes % 2 else '"'
    elif tail in ('-', '.', 'e', 'E', 'e+', 'e-', 'E+', 'E-'):
        suffix = '0'
    elif error.pos and raw[error.pos - 1] == '\\' and re.fullmatch(r'u[0-9a-fA-F]{0,3}', tail):
        suffix = '0' * (5 - len(tail)) + '"'
    else:
        suffix = next((t[len(tail):] for t in ('true', 'false', 'null') if t.startswith(tail)), '')
        if not suffix:
            return False
    probe = raw + suffix
    try:
        _decode_strict(probe)
    except json.JSONDecodeError as exc:
        return exc.pos == len(probe)
    except (ValueError, RecursionError):
        return False
    return True


def object_before_trailing_closers(raw: str, error: json.JSONDecodeError):
    """Return a strictly validated proposal only. Never dispatch this prefix."""
    if not re.fullmatch(r'[}\]][}\]\t\r\n ]*', raw[error.pos:]):
        return None
    try:
        return _decode_strict(raw[:error.pos]) if error.pos else None
    except (ValueError, RecursionError):
        return None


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
    actual = text[position:position + 1]
    if actual in ('}', ']') and _complete_root(raw):
        return {**issue, 'kind': 'unexpected_closing_token', 'actual_token': actual,
                'message': f'根值已经完整，后面出现多余的 {actual}。请核对后重新提交完整参数，保留原文。'}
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
    if stack and actual in ('}', ']'):
        expected = ']' if stack[-1]['array'] else '}'
        if actual != expected:
            diagnostic = {'kind': 'container_not_closed', 'expected_token': expected, 'actual_token': actual,
                'message': f"{stack[-1]['path']} 的{'数组' if stack[-1]['array'] else '对象'}尚未闭合，遇到了 {actual}；应先核对该容器的 {expected}。"}
    return {**issue, 'path': stack[-1]['path'] if stack else '$', **diagnostic}
