"""Convert bounded MCP read replies into inert tool text with local provenance."""
import hashlib
import json
import re
import time

from services.agent.agent_result import AgentResult
from services.tool_invocation_store import hash_tool_arguments

from .argument_validation import _issues
from .mcp_boundary import MCPError, bounded_json
from .spec import thaw


def _require(ok):
    if not ok:
        raise MCPError("MCP_RESULT_INVALID")


def _origin(binding, context, call_id, arguments_hash):
    from .mcp_grants import personal_read_scope
    _require(personal_read_scope(context, binding) and call_id)
    return dict(org_id=binding.org_id, user_id=binding.user_id, instance_id=binding.instance_id,
                credential_version=binding.credential_version, profile_version=binding.profile_version,
                digest=binding.digest, task_id=context.task_id, conversation_id=context.conversation_id,
                call_id=call_id, arguments_hash=arguments_hash)


def _hash(value):
    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _check_public(value, secrets):
    if isinstance(value, dict):
        for key, item in value.items():
            _require(key.casefold() not in {"emit_payloads", "tool_calls", "role", "authorization",
                     "access_token", "password", "traceback", "stacktrace", "debug", "_meta", "file_ref"})
            _check_public(key, secrets)
            _check_public(item, secrets)
    elif isinstance(value, list):
        for item in value:
            _check_public(item, secrets)
    elif isinstance(value, str):
        _require(not any(secret and secret in value for secret in secrets))
        _require(not re.search(r"(?i)(?:[a-z][a-z0-9+.-]{0,20}://|bearer\s+|\[DATA_REF\]|\x00)", value))


def _reference(item, origin):
    uri = item.get("uri")
    _require(origin["task_id"] and isinstance(uri, str) and
             re.fullmatch(r"(?:urn:|mcp://)[A-Za-z0-9][A-Za-z0-9_./:-]{0,511}", uri))
    if uri.startswith("mcp://"):
        authority = uri[6:].split("/", 1)[0]
        _require(re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", authority)
                 and authority.casefold() != "localhost")
    now = time.time()
    expiry = item.get("expiresAt", now + 3600)
    _require(type(expiry) in (int, float) and expiry > now)
    expires_at = min(expiry, now + 3600)
    return {"ref": "mcp-resource-" + _hash([origin, uri, expires_at]), "expires_at": expires_at}


def _business_error(data, spec, arguments):
    error = data.get("error") if isinstance(data, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    case = spec.error_case(code)
    if not case:
        raise MCPError("MCP_TOOL_ERROR")
    field = error.get("field")
    _require(isinstance(field, str) and field in arguments and field in case["correction"]
             and field in spec.reviewed_tool["input_schema"].get("properties", {}))
    public = {"code": code, "field": field}
    options = error.get("options", [])
    _require(isinstance(options, list))
    # An option must be supported by the reviewed enum or the reviewed correction.
    schema = spec.reviewed_tool["input_schema"]["properties"][field]
    allowed = schema.get("enum", (case["correction"][field],))
    choices = {_hash(thaw(value)) for value in allowed}
    if options and all(_hash(option) in choices for option in options):
        public["options"] = options
    return public


def _state(data):
    # Only protocol pagination facts qualify. Arbitrary empty fields are not evidence.
    if data is None:
        return "success"
    more = data.get("hasMore", False)
    cursor = data.get("nextCursor")
    _require(type(more) is bool and (cursor is None or isinstance(cursor, str)))
    if more or cursor:
        return "partial"
    collections = [data[key] for key in ("rows", "items") if key in data]
    if collections and all(value == [] for value in collections):
        return "empty"
    return "success"


def normalize_read_result(raw, *, spec, context, arguments, redact_values):
    bounded_json(raw)
    _require(isinstance(raw, dict) and type(raw.get("isError", False)) is bool)
    _require(raw.keys() <= {"isError", "structuredContent", "content", "_meta"})
    origin = _origin(spec.managed_read, context, context.call_id, hash_tool_arguments(arguments))
    content = raw.get("content", [])
    data = raw.get("structuredContent")
    _require(isinstance(content, list) and len(content) <= 16)
    _require("structuredContent" not in raw or isinstance(data, dict))
    embedded = None
    texts, refs = [], []
    for item in content:
        _require(isinstance(item, dict))
        if item.get("type") == "resource":
            from .mcp_resource import seal_resource
            _require(not embedded and not raw.get("isError") and item.keys() == {"type", "resource"})
            descriptor, embedded = seal_resource(item["resource"], origin, redact_values)
            refs.append(descriptor)
        elif item.get("type") == "resource_link":
            refs.append(_reference(item, origin))
        else:
            _require(item.get("type") == "text" and isinstance(item.get("text"), str)
                     and len(item["text"].encode()) <= 8192)
            if item["text"].strip():
                texts.append(item["text"])
    payload = {"untrusted_data": True}
    if raw.get("isError"):
        payload["error"] = _business_error(data, spec, arguments)
        status = "error"
    else:
        schema = spec.reviewed_tool["output_schema"]
        if schema is not None:
            _require(data is not None and not _issues(data, thaw(schema), image_hints=False))
        if data is not None:
            _require("error" not in data)
            payload["structuredContent"] = data
        elif texts:
            payload["text"] = texts
        else:
            _require(refs)
        if refs:
            payload["resources"] = refs
        status = _state(data)
        if refs and status == "empty":
            status = "success"
    _check_public(payload, redact_values)
    summary = bounded_json(payload)
    metadata = {"mcp_read": origin, "mcp_result_hash": _hash([origin, status, summary])}
    if embedded:
        # A read may also return ordinary text/rows. Neither a receipt nor
        # a link constitutes the authenticated body of a delivered file.
        _require(status == "success" and len(refs) == 1 and (not data or
                 not data.keys() & {"state", "status", "submission_state", "accepted", "operation_id"}))
        metadata["mcp_embedded"] = embedded
    if status == "error":
        metadata["retryable"] = False
        metadata["mcp_correction"] = payload["error"]
    return AgentResult(summary=summary, status=status, source=spec.name, metadata=metadata,
                       error_message=summary if status == "error" else "")


def verify_read_result(result, *, binding, context, call_id, arguments_hash):
    """Verify after current access and the persistent invocation have been checked."""
    if not isinstance(result, AgentResult) or result.source != binding.name:
        return False
    try:
        origin = _origin(binding, context, call_id, arguments_hash)
        if (result.metadata.get("mcp_read") != origin or
                result.metadata.get("mcp_result_hash") != _hash([origin, result.status, result.summary])):
            return False
        payload = json.loads(result.summary)
        return payload["untrusted_data"] is True and all(
            type(ref["expires_at"]) in (int, float) and ref["expires_at"] > time.time()
            for ref in payload.get("resources", [])
        )
    except (MCPError, KeyError, ValueError, TypeError, AttributeError):
        return False
