"""Request-local tool definitions. Checkpoint proofs can only narrow a live registry."""
from dataclasses import replace

from services.tools import catalog
from services.tools.mcp_grants import ManagedWrite
from services.tools.mcp_spec import managed_binding
from services.tools.registry import ToolRegistry

_PROOFS = "_managed_call_versions"


async def sample(handler, prepared):
    context = prepared.execution_context
    if context is None:
        return catalog.build_tool_catalog()
    return await catalog.request_catalog(getattr(handler, "db", None), context, frozen=getattr(prepared, "skill_catalog", None))


async def refresh(handler, prepared, context):
    frozen = getattr(prepared, "sampled_catalog", None)
    if frozen is None or context is None:
        return catalog.build_tool_catalog()
    current = await catalog.request_catalog(getattr(handler, "db", None), context, frozen=frozen)
    from services.tools.definitions.media import ImageSpec
    image = current.get('generate_image')
    previous = frozen.get('generate_image')
    if isinstance(image, ImageSpec) and isinstance(previous, ImageSpec):
        limited = image.intersect(previous)
        if limited is not image:
            return ToolRegistry(limited if spec is image else spec for spec in current.specs()
                                if spec is not image or limited is not None)
    return current


def _execution_spec(previous, current):
    # A managed proposal is anchored to its original binding. Its lifecycle
    # checks live authority and owns recovery, even when discovery is down.
    if managed_binding(previous) is not None:
        return previous
    live = current.get(previous.name)
    if type(live) is not type(previous) or managed_binding(live) is not None:
        return None
    if previous.executor_type == "mcp":
        return live if live == previous else None
    # Parameter changes can be compatible. A routing or policy change must
    # never turn the proposal into a different operation or skip its ledger.
    identity = ("source", "executor_type", "handler_key", "capability", "domain",
                "availability", "exposure", "risk_level", "effects", "policy_rules",
                "replay_requirement", "cacheable", "parallelizable")
    if any(getattr(previous, key) != getattr(live, key) for key in identity):
        return None
    from services.tools.definitions.media import ImageSpec
    return live.intersect(previous) if isinstance(live, ImageSpec) else live


def for_execution(sampled):
    current = catalog.build_tool_catalog()
    return ToolRegistry(spec for previous in sampled.specs()
                        if (spec := _execution_spec(previous, current)) is not None)


def after_wait(bound):
    return _execution_spec(bound, catalog.build_tool_catalog())


def _proof(runtime, call, binding):
    from services.task_execution.reducer import digest
    from dataclasses import asdict
    fingerprint = digest(["managed-proposal-v2", runtime.task_id, runtime.turn_id, runtime.conversation_id,
                   call["id"], call["name"], call.get("arguments"), asdict(binding)])
    if isinstance(binding, ManagedWrite):
        return {"fingerprint": fingerprint, "revision": binding.revision}
    return fingerprint


def _matches(runtime, call, binding, proof):
    if isinstance(binding, ManagedWrite):
        # Only recovery of an already dispatched operation can cross a
        # disable/re-enable cycle. 405 rechecks its original evidence.
        revision = proof.get("revision") if isinstance(proof, dict) else None
        if type(revision) is not int or not 0 < revision <= binding.revision:
            return False
        binding = replace(binding, revision=revision)
    return proof == _proof(runtime, call, binding)


def remember(runtime, calls, registry, offer):
    if runtime is None or registry is None or offer is None or not hasattr(runtime, "checkpoint_base"):
        return
    proofs = {call["id"]: _proof(runtime, call, binding) for call in calls
              if call["name"] in offer.functions and
              (binding := managed_binding(registry.get(call["name"])))}
    if proofs:
        runtime.checkpoint_base[_PROOFS] = proofs
    else:
        runtime.checkpoint_base.pop(_PROOFS, None)


async def restore(handler, prepared, runtime, calls):
    # The invocation ledger separately verifies arguments and owns replay.
    # Never rebind an old declaration to a newer tool with the same alias.
    proofs = getattr(runtime, "checkpoint_base", {}).get(_PROOFS)
    if not isinstance(proofs, dict) or not proofs:
        return catalog.build_tool_catalog()
    current = await sample(handler, prepared)

    def matches(spec):
        binding = managed_binding(spec)
        relevant = [call for call in calls if call["name"] == spec.name]
        if binding is None:
            return not any(c["id"] in proofs for c in relevant)
        return relevant and all(_matches(runtime, c, binding, proofs.get(c["id"])) for c in relevant)

    return ToolRegistry(spec for spec in current.specs() if matches(spec))


def image_offer(tool, current, variant):
    """Refresh only catalog-owned details, preserving the host's parameter contract."""
    function = tool.get('function') if isinstance(tool, dict) else None
    if not function or function.get('name') != 'generate_image':
        return tool
    live = current.get('generate_image')
    if not live:
        return None
    parameters = function.get('parameters', {})
    properties = parameters.get('properties', {})
    if not ('mode' in properties and 'prompt' in properties):
        # Saved plans, source-only, and inline editing own independent descriptions.
        return tool
    new = live.to_schema()
    if 'background' not in properties and 'background' in new['function']['parameters']['properties']:
        from services.tools.definitions.media import _schema_generate_image_async
        new = _schema_generate_image_async(allow_background=False)
    if 'background' in properties and 'background' not in new['function']['parameters']['properties']:
        if 'background' in parameters.get('required', ()):
            return None
        properties = {key: item for key, item in properties.items() if key != 'background'}
        parameters = {**parameters, 'properties': properties}
    if variant == 'existing_source':
        from services.task_execution.direct_loop import existing_image_source_schema
        new = existing_image_source_schema(new)
    elif variant == 'task':
        from services.task_execution.dispatch import annotate_task_tools
        new = annotate_task_tools([new], current)[0]
    return {**tool, 'function': {**function, 'parameters': parameters,
                                  'description': new['function']['description']}}
