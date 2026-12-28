"""Live receipts are ephemeral. A checkpoint references only the original invocation."""
import asyncio
from collections import Counter
import json
import re
import time

from services.task_execution.reducer import digest
from services.task_execution import control_receipts as controls

KEY = '_managed_receipt'
UNAVAILABLE = '原工具回执当前不可用，不能据此确认结果。'
_ALIAS = re.compile(r'mcp_[0-9a-f]{40}')


class _Live(dict):
    """Only the current execution constructs this marker. JSON round trips cannot."""


def declarations(messages):
    # The canonical alias format identifies old unmarked calls for denial only.
    return {call['id']: call['function'] for message in messages if message.get('role') == 'assistant'
            for call in message.get('tool_calls') or () if isinstance(call, dict) and call.get('id')
            and isinstance(call.get('function'), dict)
            and _ALIAS.fullmatch(str(call['function'].get('name')))}


def _seal(context, binding, declaration, message, expiry):
    return digest([context.task_id, context.conversation_id, context.actor_user_id,
                   context.workspace_owner_id, context.org_id, binding.digest, binding.instance_id,
                   binding.credential_version, binding.profile_version, message.get('tool_call_id'),
                   declaration, message.get('content'), expiry])


def mark(messages, results, registry, context):
    if registry is None:
        return
    from services.tools.mcp_spec import managed_binding
    pending = {call['id']: (binding, result) for call, result, _, _ in results
               if (binding := managed_binding(registry.get(call['name'])))}
    if not pending:
        return
    declared = declarations(messages)
    from services.tools.result import ToolResult
    for message in reversed(messages):
        key = message.get('tool_call_id')
        if message.get('role') != 'tool' or key not in pending:
            continue
        binding, result = pending.pop(key)
        if getattr(registry.get(binding.name), 'managed_write', None):
            native = (result.raw.metadata.get('mcp_operation') if isinstance(result, ToolResult)
                      and result.kind == 'agent' else None)
            if native:
                message[KEY] = dict(name=binding.name, version=3, operation_id=native['operation_id'])
                continue
        expiry = None
        if isinstance(result, ToolResult) and result.kind == 'agent' and result.raw.metadata.get('mcp_read'):
            payload = json.loads(result.raw.summary)
            expiry = min((row['expires_at'] for row in payload.get('resources', [])), default=None)
        source = result.audit.get("origin", result.audit) if isinstance(result, ToolResult) else {}
        message[KEY] = _Live(name=binding.name, expiry=expiry, version=2,
                            result_sha256=source.get("result_sha256"),
                            seal=_seal(context, binding, declared.get(key), message, expiry))


def project(messages, registry, eligible, context):
    declared = declarations(messages)
    projected = []
    for message in messages:
        key = message.get('tool_call_id')
        if message.get('role') == 'tool' and (KEY in message or key in declared):
            message = dict(message)
            proof = message.pop(KEY, None)
            proof = proof if isinstance(proof, dict) else {}
            name, expiry = proof.get('name'), proof.get('expiry')
            from services.tools.mcp_spec import managed_binding
            binding = managed_binding(registry.get(name)) if registry is not None and isinstance(name, str) else None
            if not (isinstance(proof, _Live) and binding and eligible(name) and context is not None
                    and (expiry is None or type(expiry) in (int, float) and expiry > time.time())
                    and proof.get('seal') == _seal(context, binding, declared.get(key), message, expiry)):
                message = dict(role="tool", tool_call_id=key, content=UNAVAILABLE)
        if controls.KEY in message:
            message = dict(role="tool", tool_call_id=key, content=controls.UNAVAILABLE)
        projected.append(message)
    return projected


def checkpoint_copy(payload):
    """Keep only a reference to each completed managed result, including archived messages."""
    if not isinstance(payload, dict):
        return payload
    messages = payload.get("messages")
    if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
        messages = []
    derived = controls.protected(messages, payload.get('_task_execution'),
                                 [b for k in ("content_blocks", "result_content") for b in payload.get(k) or ()])
    managed = set(declarations(messages)) | derived
    managed.update(m.get("tool_call_id") for m in messages if KEY in m and m.get("tool_call_id"))
    for field in ("content_blocks", "result_content"):
        for step in payload.get(field) or ():
            if (isinstance(step, dict) and step.get("type") == "tool_step"
                    and _ALIAS.fullmatch(str(step.get("tool_name"))) and step.get("tool_call_id")):
                managed.add(step["tool_call_id"])
    if not managed:
        return payload
    from services.tools.business_facts import restricted_facts
    clean = dict(payload)
    if messages:
        clean["messages"] = []
        for message in messages:
            key = message.get("tool_call_id")
            if message.get("role") == "tool" and key in derived:
                message = controls.reference(message)
            elif message.get("role") == "tool" and key in managed:
                marker = message.get(KEY)
                proof = {}
                if (isinstance(marker, dict) and marker.get("version") == 2
                        and _ALIAS.fullmatch(str(marker.get("name")))
                        and re.fullmatch("[a-f0-9]{64}", str(marker.get("result_sha256")))):
                    proof = dict(version=2, name=marker["name"], result_sha256=marker["result_sha256"])
                elif (isinstance(marker, dict) and marker.get("version") == 3
                      and _ALIAS.fullmatch(str(marker.get("name")))
                      and re.fullmatch("[a-f0-9]{64}", str(marker.get("operation_id")))):
                    proof = dict(version=3, name=marker["name"], operation_id=marker["operation_id"])
                message = {"role": "tool", "tool_call_id": key, "content": UNAVAILABLE, KEY: proof}
            clean["messages"].append(message)
    for field in ("content_blocks", "result_content"):
        if isinstance(payload.get(field), list):
            clean[field] = [
                {**{k: v for k, v in step.items() if k != "output"}, "business_facts": restricted_facts()}
                if isinstance(step, dict) and step.get("type") == "tool_step"
                and step.get("tool_call_id") in managed and ("output" in step or "business_facts" in step) else step
                for step in payload[field]
            ]
    return clean


def _restore(db, turn_id, key, declaration, proof, registry, context):
    from services.tool_invocation_store import DatabaseToolInvocationStore, hash_tool_arguments
    from services.tools import ToolCall, ToolPolicy
    from services.tools.mcp_audit import verify_managed_replay
    from services.tools.mcp_grants import read_access
    from services.tools.mcp_org import scoped_mcp_database
    from services.tools.result_payload import restore_result

    name = declaration["name"]
    spec = registry.get(name)
    binding = spec.managed_read
    if (not turn_id or not context.task_id or not context.conversation_id
            or context.actor_user_id != binding.user_id or context.org_id != binding.org_id
            or proof.get("name") != name or proof.get("version") != 2):
        return
    args = json.loads(declaration["arguments"])
    if not isinstance(args, dict):
        return
    call = ToolCall(key, name, args)
    policy = ToolPolicy(registry)
    if not registry.check_access(name, context, policy=policy).allowed:
        return
    decision = policy.decide(name, context, call.arguments)
    if decision.outcome != "allow":
        return
    scoped = scoped_mcp_database(db, org_id=context.org_id, actor_user_id=context.actor_user_id)
    # UNIQUE(task_id, turn_id, tool_call_id). Read only, never begin or repair an invocation.
    row = DatabaseToolInvocationStore(scoped).lookup(
        task_id=context.task_id, conversation_id=context.conversation_id, turn_id=turn_id, tool_call_id=key,
    )
    expected = hash_tool_arguments(args)
    if (not row or row["status"] != "succeeded" or row["tool_name"] != name
            or row["args_hash"] != expected):
        return
    result = restore_result(row["result"], call=call, context=context, decision=decision)
    if (result.execution.status != "succeeded" or result.exception is not None
            or result.audit["origin"].get("invocation_status") != "succeeded"
            or result.audit["origin"]["result_sha256"] != proof["result_sha256"]
            or not verify_managed_replay(result, spec=spec, context=context, call_id=key, arguments_hash=expected)):
        return
    read_access(db, binding)
    return result


async def _write_status(runtime, context, turn_id, key, declaration, proof, registry):
    from services.task_execution.mcp_writes import _result
    from services.task_execution.mcp_write_proof import is_mcp_write

    name = declaration['name']
    args = json.loads(declaration['arguments'])
    op, = [op for op in runtime.task_execution_state.operations if op.id == proof['operation_id']]
    if (not is_mcp_write(op) or op.tool_name != name or proof['name'] != name or op.invocation_id != key
            or str(op.owner_turn_id) != str(turn_id) or not isinstance(args, dict)
            or digest(args) != op.arguments_sha256):
        return
    current, observed, _ = await controls.write_evidence(runtime, context, op)
    if current == registry.get(name):
        return dict(role='tool', tool_call_id=key, content=_result(op.id, observed).to_message_content())


async def project_attempt(messages, registry, eligible, context, *, db, turn_id, runtime=None):
    """Resolve references from the ledger only for this provider attempt."""
    declared = declarations(messages)
    projected = project(messages, registry, eligible, context)
    derived = controls.protected(messages, getattr(runtime, 'task_execution_state', None))
    control_calls = controls.declarations(messages)
    if not declared and not derived:
        return projected
    calls = Counter(c.get("id") for m in messages if m.get("role") == "assistant"
                    for c in m.get("tool_calls") or () if isinstance(c, dict))
    positions = {c.get("id"): i for i, m in enumerate(messages) if m.get("role") == "assistant"
                 for c in m.get("tool_calls") or () if isinstance(c, dict)}
    receipts = Counter(m.get("tool_call_id") for m in messages if m.get("role") == "tool")
    for index, message in enumerate(messages):
        key = message.get("tool_call_id")
        if message.get("role") == "tool" and key in derived:
            projected[index] = dict(role="tool", tool_call_id=key, content=controls.UNAVAILABLE)
            if (runtime is not None and context is not None and key in control_calls
                    and calls[key] == receipts[key] == 1 and positions[key] < index):
                try:
                    copy = await controls.resolve(runtime, context, message, control_calls[key])
                    if copy is not None:
                        projected[index] = copy
                except Exception:
                    continue
            continue
        if context is None or not turn_id or db is None or message.get("role") != "tool" or key not in declared:
            continue
        proof = message.get(KEY)
        if not isinstance(proof, dict) or isinstance(proof, _Live):
            continue
        if calls[key] != 1 or receipts[key] != 1 or positions[key] >= index or not eligible(declared[key]["name"]):
            continue
        try:
            if proof.get("version") == 3:
                copy = await _write_status(runtime, context, turn_id, key, declared[key], proof, registry)
                if copy is not None:
                    projected[index] = copy
                continue
            result = await asyncio.to_thread(
                _restore, db, turn_id, key, declared[key], proof, registry, context,
            )
            if result is not None:
                projected[index] = dict(role="tool", tool_call_id=key, content=result.model_content("chat"),
                                        _business_facts=result.business_facts())
        except Exception:
            # A missing or revoked item must not discard other tools' receipts.
            continue
    return projected
