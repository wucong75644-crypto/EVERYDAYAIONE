"""A tool file remains sealed in the original invocation. A message only has a locator."""
import base64
from dataclasses import replace
import json
import os
import time
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from services.tool_invocation_store import serialize_tool_result
from services.tools import mcp_resource as files
from services.tools.mcp_audit import decorate_result
from services.tools.mcp_read_result import normalize_read_result
from services.tools.result import ToolResult
from tests.test_mcp_request_catalog import entry
from tests.test_tool_execution import context


@pytest.fixture
def receipt(monkeypatch):
    monkeypatch.setenv("CONFIG_KEK_CURRENT_VERSION", "ephemeral")
    monkeypatch.setenv("CONFIG_KEK_KEYRING_JSON", json.dumps({"ephemeral": base64.b64encode(os.urandom(32)).decode()}))
    user, org, task, chat, turn = [str(uuid4()) for _ in range(5)]
    binding, tool = entry("a")
    binding = replace(binding, user_id=user, org_id=org)
    spec = files.managed_spec(binding, tool)
    ctx = context(task_id=task, workspace_owner_id=user, actor_user_id=user, org_id=org, conversation_id=chat,
                  feature_flags={"mcp_connectors_enabled": True})
    raw = dict(content=[dict(type="resource", resource=dict(uri="urn:test:1", mimeType="text/plain",
                                                          text="hidden file", expiresAt=time.time()+100))])
    kwargs = dict(spec=spec, context=ctx, arguments={}, redact_values=("private-secret",))
    result = normalize_read_result(raw, **kwargs)
    call = files.ToolCall("call", spec.name, {})
    decision = files.ToolPolicy(files.ToolRegistry([spec])).decide(spec.name, ctx, {})
    wrapped = decorate_result(ToolResult.wrap(result, context=ctx, decision=decision, call=call), spec)
    data = serialize_tool_result(wrapped)
    locator, = files.result_files(wrapped)
    assert "hidden file" not in str(data) and "urn:test" not in str(data)
    assert "ciphertext" not in result.to_tool_content()
    db = MagicMock()
    db.table().select().eq().eq().eq().single().execute().data = dict(conversation_id=chat, turn_id=turn)
    monkeypatch.setattr(files, "scoped_mcp_database", lambda db, **kw: db)
    monkeypatch.setattr(files, "managed_tools", lambda *a, **kw: [(binding, tool)])
    monkeypatch.setattr(files, "read_access", lambda *a: None)
    row = dict(status="succeeded", args_hash=result.metadata["mcp_read"]["arguments_hash"],
               tool_name=spec.name, result=data)
    monkeypatch.setattr(files.DatabaseToolInvocationStore, "lookup", lambda *a, **kw: row)
    args = dict(db=db, org_id=org, user_id=user, conversation_id=chat, task_id=task, call_id="call", ref=locator["ref"])
    return args, row, kwargs, raw


def test_original_scope_and_live_access(receipt, monkeypatch):
    args, row, _, _ = receipt
    assert files.load_result_file(**args) == b"hidden file"
    for key in ("org_id", "user_id", "conversation_id", "call_id", "task_id", "ref"):
        with pytest.raises(files.MCPError):
            files.load_result_file(**{**args, key: str(uuid4())})
    monkeypatch.setattr(files, "read_access", MagicMock(side_effect=PermissionError))
    with pytest.raises(files.MCPError):
        files.load_result_file(**args)


def test_expired_or_wrong_invocation(receipt, monkeypatch):
    args, row, _, _ = receipt
    original = row["args_hash"]
    row["args_hash"] = "0" * 64
    with pytest.raises(files.MCPError):
        files.load_result_file(**args)
    row["args_hash"] = original
    later = time.time() + 110
    monkeypatch.setattr(time, "time", lambda: later)
    with pytest.raises(files.MCPError):
        files.load_result_file(**args)


def test_no_accepted_link_oversized_or_secret(receipt):
    _, _, kwargs, raw = receipt
    with pytest.raises(files.MCPError):
        normalize_read_result(dict(raw, structuredContent={"state": "accepted"}), **kwargs)
    resource = raw["content"][0]["resource"]
    for invalid in (dict(text="x"*8193), dict(text="private-secret"), dict(uri="https://example.invalid/"),
                    dict(mimeType="text/html"), dict(expiresAt=1), dict(text="")):
        with pytest.raises(files.MCPError):
            normalize_read_result(dict(content=[dict(type="resource", resource=dict(resource, **invalid))]), **kwargs)
