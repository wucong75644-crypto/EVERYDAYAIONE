"""Project one live personal write to the standard Actor confirmation window."""
import asyncio
from dataclasses import asdict
import re

from services.tool_invocation_store import hash_tool_arguments
from services.tools.mcp_boundary import MCPError, bounded_json
from services.tools.mcp_grants import personal_read_scope, write_access
from services.tools.policy import ToolPolicy, _digest
from services.tools.spec import thaw


# Refuse credential-bearing inputs instead of asking users to authorize a
# hidden change. Preserve the original arguments only on the execution path.
_CREDENTIAL = re.compile(
    r"password|passwd|passphrase|secret|token|(?:api|access|private)[_-]?key|authorization|cookie|"
    r"credential|signature|session[_-]?id|(?:^|[_-])(?:pwd|auth|jwt|otp|pin|cvv)$|密码|密钥|令牌|验证码", re.I)
_PRIVATE = re.compile(r"connection[_-]?id|account|user[_-]?name|email|phone|mobile|账号|帐号|手机号|邮箱", re.I)
_SECRET_TEXT = re.compile(
    r"\b(?:sk-[a-z0-9_-]{12,}|eyJ[\w-]+\.[\w-]+\.[\w-]+|(?:bearer|basic)\s+\S+)|"
    r"https?://(?:[^/\s?#]*@|[^\s?#]+[?#])|[\u202a-\u202e\u2066-\u2069]", re.I)
_CONTACT = re.compile(r"[\w.+-]{1,128}@[\w.-]{1,253}\.[a-z]{2,}|\b1[3-9]\d{9}\b", re.I)


def _mask(text):
    return "••••" if len(text) < 3 else text[0] + "••••" + text[-1:]


def _display(value, private=False):
    if isinstance(value, dict):
        result = {}
        for name, item in value.items():
            if _CREDENTIAL.search(name) or _SECRET_TEXT.search(name) or _CONTACT.search(name):
                raise MCPError("MCP_ARGUMENTS_INVALID")
            result[name] = _display(item, private or _PRIVATE.search(name))
        return result
    if isinstance(value, list):
        return [_display(item, private) for item in value]
    if isinstance(value, str):
        if _SECRET_TEXT.search(value) or any(_CREDENTIAL.search(k) for k in re.findall(
                r"([\w-]{1,128})[\"']?\s*[:=：]", value)):
            raise MCPError("MCP_ARGUMENTS_INVALID")
        value = _CONTACT.sub(lambda m: _mask(m.group()), value)
    return _mask(str(value)) if private and value is not None else value


async def preview(db, spec, call, context, decision):
    binding = spec.managed_write
    arguments = thaw(call.arguments)
    bounded_json(arguments)
    if (not personal_read_scope(context, binding) or binding.name != call.name
            or context.call_id != call.call_id or decision.outcome != "require_confirmation"
            or decision.confirmation_binding != ToolPolicy._binding(spec, context, _digest(arguments))
            or spec.argument_error(arguments)):
        raise MCPError("MCP_AUTH_FAILED")
    display = _display(arguments)
    profile = await asyncio.to_thread(write_access, db, binding)
    # Use only the operator profile ID and the reviewed, restricted method
    # identifier. Service prose is untrusted and must not supply instructions.
    description = (
        f"向 {profile.profile_id}（实例 {binding.instance_id[:8]}）提交 {binding.remote_name}。"
        f"安装版本 {binding.revision}，动作版本 {binding.digest[:12]}。"
        "目标和参数见下方。确认可能更改外部数据，费用未知，提交后不保证可撤销。"
    )
    return (dict(binding=asdict(binding), call_id=call.call_id, args_hash=hash_tool_arguments(arguments)),
            description, display)
