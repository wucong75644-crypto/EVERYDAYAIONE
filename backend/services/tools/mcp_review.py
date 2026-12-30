"""Validate a complete managed discovery for administrator review only.

The projections are untrusted JSON. They never supply handlers, permissions,
prompt roles or executable ToolSpecs. Only the local catalog reserves names.
"""
import hashlib
import json
import re

from .catalog import build_capability_catalog
from .mcp_boundary import MCPError, bounded_json
from .mcp_profiles import ManagedProfile


def _digest(*parts):
    data = json.dumps(parts, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _require(valid):
    if not valid:
        raise ValueError("MCP_REVIEW_FAILED")


# A closed vocabulary. Reject an unsupported constraint rather than stripping
# it from the version an administrator sees. Never resolve external references.
_COMMON = {"type", "description", "title", "enum", "default", "examples"}
_KEYWORDS = {
    "object": {"properties", "required", "additionalProperties"},
    "array": {"items", "minItems", "maxItems"},
    "string": {"minLength", "maxLength"},
    "number": {"minimum", "maximum"},
    "integer": {"minimum", "maximum"},
    "boolean": set(),
    "null": set(),
}


def _schema(schema, *, root=False):
    _require(isinstance(schema, dict))
    kind = schema.get("type")
    _require(isinstance(kind, str) and kind in _KEYWORDS)
    _require(not root or kind == "object")
    _require(schema.keys() <= _COMMON | _KEYWORDS[kind])
    for key in ("description", "title"):
        _require(isinstance(schema.get(key, ""), str))
    _require(isinstance(schema.get("examples", []), list))
    if "enum" in schema:
        choices = schema["enum"]
        _require(isinstance(choices, list) and choices)
        _require(len({_digest(v) for v in choices}) == len(choices))
    if kind == "object":
        fields = schema.get("properties", {})
        required = schema.get("required", [])
        _require(isinstance(fields, dict) and isinstance(required, list))
        _require(all(isinstance(key, str) and key in fields for key in required))
        _require(len(set(required)) == len(required))
        _require(isinstance(schema.get("additionalProperties", True), bool))
        for child in fields.values():
            _schema(child)
    if kind == "array":
        _schema(schema.get("items"))
    for lower, upper in (("minLength", "maxLength"), ("minItems", "maxItems"), ("minimum", "maximum")):
        for key in (lower, upper):
            if key in schema:
                value = schema[key]
                if lower == "minimum":
                    _require(type(value) in (float, int))
                else:
                    _require(type(value) is int and value >= 0)
        if lower in schema and upper in schema:
            _require(schema[lower] <= schema[upper])


def _project(tool, scope, instance_id):
    _require(isinstance(tool, dict) and tool.keys() <= {
        "name", "title", "description", "inputSchema", "outputSchema", "annotations", "examples",
    })
    remote = tool.get("name")
    _require(isinstance(remote, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", remote))
    _schema(tool.get("inputSchema"), root=True)
    if "outputSchema" in tool:
        _schema(tool["outputSchema"], root=True)
    hints = tool.get("annotations", {})
    _require(isinstance(hints, dict) and hints.keys() <= {
        "title", "readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint",
    })
    _require(all(type(v) is (str if k == "title" else bool) for k, v in hints.items()))
    _require(isinstance(tool.get("examples", []), list))
    _require(all(isinstance(tool.get(k, ""), str) for k in ("title", "description")))
    description = "\n".join(tool[k] for k in ("title", "description") if tool.get(k))
    # Identity survives new credentials and edits; approval never does.
    name = "mcp_" + _digest(instance_id, remote)[:40]
    return {
        "name": name, "remote_name": remote, "digest": _digest(scope, name, tool),
        "description": description, "input_schema": tool["inputSchema"],
        "output_schema": tool.get("outputSchema"), "annotations": hints,
        "examples": tool.get("examples", []),
    }


def review_tools(tools: list[dict], *, profile: ManagedProfile, org_id: str, user_id: str,
                 instance_id: str, credential_version: int) -> dict:
    """Return all reviewed candidates or fail without leaking remote material."""
    try:
        _require(isinstance(tools, list))
        _require(all(isinstance(key, str) and key for key in (org_id, user_id, instance_id)))
        _require(type(credential_version) is int and credential_version > 0)
        wire = bounded_json(tools)
        # PostgreSQL jsonb rejects NUL. Do not echo the configured destination
        # or allow bidi controls to disguise names and constraints on screen.
        _require(not re.search(r"\\u0000|[\u202a-\u202e\u2066-\u2069]", wire))
        _require(profile.endpoint not in wire)
        scope = ("review-v1", profile.profile_id, profile.profile_version,
                 org_id, user_id, instance_id, credential_version)
        names = {spec.name for spec in build_capability_catalog().specs()}
        reviewed = []
        for raw in json.loads(wire):
            item = _project(raw, scope, instance_id)
            _require(item["name"] not in names)
            names.add(item["name"])
            reviewed.append(item)
        reviewed.sort(key=lambda item: item["remote_name"])
        return {"tools": reviewed,
                "snapshot_digest": _digest(scope, [item["digest"] for item in reviewed])}
    except (MCPError, TypeError, ValueError):
        raise ValueError("MCP_REVIEW_FAILED") from None
