"""Chat 流式执行前的上下文、Provider、工具和预算准备。"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from loguru import logger


@dataclass
class PreparedChatStream:
    text_content: str
    messages: list[dict[str, Any]]
    model_gateway: Any
    permission: Any
    permission_mode: str
    core_tools: list[str] | list[dict[str, Any]]
    stream_kwargs: dict[str, Any]
    tool_context: Any
    budget: Any
    execution_context: Any = None
    skill_host_authorized_tool_names: Any = None
    skill_context_applied: bool = False
    skill_host_scope_captured: bool = False
    skill_projected_authorized_tool_names: Any = None
    knowledge_answer_plan: Any = None
    knowledge_answer_only: bool = False
    knowledge_question: str | None = None
    knowledge_input_facts: Any = None
    knowledge_candidates: Any = None
    consumed_attempt: Any = None
    turn_action_limit: str | None = None
    turn_authorization: Any = None
    project_receipts_on_attempt: bool = False
    image_offer_variant: str | None = None
    turn_catalog: Any = None
    sampled_catalog: Any = None
    recovery_receipts: Any = None
    public_reply_contract: bool = False

    @property
    def adapter(self) -> Any:
        """兼容旧的内部 PreparedChatStream 读取方。"""
        return self.model_gateway


def chat_input_text(handler, content):
    """Project only original request parts, before UserLayer adds attachment descriptions.

    The separator matches the authenticated text excerpt in request_resolution.
    Replayed provider messages must never be passed to this function.
    """
    from schemas.message import TextPart

    texts = []
    for part in content:
        if isinstance(part, TextPart):
            texts.append(part.text)
        elif isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
            texts.append(part["text"])
    return "\n".join(texts) if len(texts) > 1 else handler._extract_text_content(content)


async def prepare_chat_stream(
    *,
    handler: Any,
    content: list[Any],
    user_id: str,
    conversation_id: str,
    task_id: str,
    model_id: str,
    model_request_id: str | None = None,
    permission_mode: str,
    needs_google_search: bool,
    params: dict[str, Any],
    context_anchor: Any,
    replay_context: dict[str, Any] | None = None,
    cancellation_event: Any = None,
    retry_context: Any = None,
    on_model_retry: Any = None,
) -> PreparedChatStream:
    """准备一次固定上下文的 Chat 流执行，不读取或写入任务终态。"""
    from services.agent.observability.chat_lifecycle import chat_phase
    chat_phase('context.begin', task_id=task_id)
    started_at = time.monotonic()
    text_content = chat_input_text(handler, content)
    # A handler may serve another request; never inherit its old exemption.
    handler._knowledge_input_facts = None
    permission_mode = _normalize_permission_mode(permission_mode)
    if replay_context is not None:
        from .managed_receipts import checkpoint_copy
        raw_messages = checkpoint_copy(replay_context).get("messages")
        if not isinstance(raw_messages, list) or not all(
            isinstance(message, dict) for message in raw_messages
        ):
            raise RuntimeError("ACTOR_REPLAY_CONTEXT_INVALID")
        # ReplayCheckpoint 已经冻结了完整模型上下文；继续时不能再次从
        # interrupted history 读取，否则会把旧 partial 当成新的上下文。
        from services.task_execution.host_events import project_host_message
        messages = [project_host_message(message) for message in raw_messages]
        from services.handlers.chat_context.attachments import refresh_legacy_attachments
        refresh_legacy_attachments(messages, text_content, handler._extract_workspace_files(content),
                                   getattr(handler, 'org_id', None))
    else:
        messages = await handler._build_llm_messages(
            content,
            user_id,
            conversation_id,
            text_content,
            prefetched_summary=params.get("_prefetched_summary"),
            user_location=params.get("_user_location"),
            permission_mode=permission_mode,
            context_anchor=context_anchor,
        )
    from services.skills.message_source import SOURCE, project_reply
    source = params.get(SOURCE)
    handler._skill_draft_source = None
    if source:
        messages = await asyncio.to_thread(project_reply, handler.db, user_id, handler.org_id,
                                           conversation_id, source, messages, replay=replay_context is not None)
        handler._skill_draft_source = (task_id, source)
    chat_phase('context.history', task_id=task_id)
    from services.agent.agent_reach.web_links import prepare_links
    messages, handler._web_link_refs = prepare_links(
        messages, org_id=handler.org_id, user_id=user_id, conversation_id=conversation_id,
    )
    from services.knowledge_workspace.input_facts import KnowledgeInputFacts, restore_facts
    facts = (restore_facts(replay_context, context_anchor) if replay_context is not None
             else getattr(handler, '_knowledge_input_facts', None))
    if not isinstance(facts, KnowledgeInputFacts):
        facts = None
    knowledge_question = facts.question if facts else text_content
    knowledge_started_at = time.monotonic()
    from services.knowledge_workspace.runtime import prepare_knowledge_run
    required = params.get('_knowledge_refs_required') is True
    previous_runs = ()
    snapshots = set()
    if replay_context is not None:
        from services.knowledge_workspace.input_facts import replay_sources
        retained, snapshots = replay_sources(messages)
        from services.knowledge_workspace.runtime import previous_sources
        previous_runs = await previous_sources(handler, context_anchor, user_id, conversation_id,
                                               replay_context, snapshots)
        snapshots.difference_update(run.id for run in previous_runs)
        required = required or bool(snapshots) or (retained and not previous_runs) or bool(facts and facts.knowledge_used)
    await prepare_knowledge_run(handler, context_anchor, user_id, conversation_id,
        required=required, question=knowledge_question)
    if snapshots and snapshots != {handler._knowledge_run.id}:
        from services.knowledge_workspace.chat import unavailable
        unavailable('KNOWLEDGE_SNAPSHOT_MISMATCH')
    logger.info('Chat knowledge preparation | task={} | active={} | elapsed_ms={} | input_facts={}',
                task_id, getattr(handler, '_knowledge_run', None) is not None,
                round((time.monotonic() - knowledge_started_at) * 1000, 3),
                facts.version if facts else None)
    chat_phase('context.knowledge', task_id=task_id)
    from services.knowledge_workspace.answer_policy import INSTRUCTIONS
    if not any(m.get('role')=='system' and m.get('content')==INSTRUCTIONS for m in messages):
        messages.append({'role':'system','content':INSTRUCTIONS})
    if getattr(handler, '_knowledge_run', None):
        import json
        prefix='知识画布运行快照：'
        messages=[m for m in messages if not (m.get('role')=='system' and str(m.get('content','')).startswith(prefix))]
        messages.insert(0, {'role':'system','content':prefix+json.dumps(handler._knowledge_run.introduction(), ensure_ascii=False)})
    from services.handlers.context_snapshot import ContextAnchor
    if isinstance(context_anchor, ContextAnchor):
        from services.knowledge_workspace.ai_journal import apply_preferences
        messages = await apply_preferences(messages, handler, user_id)
    context_ready_at = time.monotonic()
    if isinstance(context_anchor, ContextAnchor):
        from services.handlers.resource_manifest import build_resource_manifest
        input_content = [part.model_dump(mode="json") if hasattr(part, "model_dump") else part
                         for part in content]

        async def load_resources():
            manifest = await asyncio.to_thread(
                build_resource_manifest, handler.db, task_id=context_anchor.task_id,
                input_message_id=context_anchor.input_message_id,
                conversation_id=context_anchor.conversation_id, turn_id=context_anchor.turn_id,
                org_id=context_anchor.org_id, input_content=input_content,
            )
            run=getattr(handler,'_knowledge_run',None)
            if run:
                from dataclasses import replace
                assets=await asyncio.to_thread(run.materialized_assets)
                manifest=replace(manifest,assets=manifest.assets+assets)
            return manifest

        handler._tool_resource_manifest_loader = load_resources
        if replay_context is not None:
            handler._resource_manifest = await load_resources()
    logger.info(
        f"Pre-stream timing | task={task_id} | memory=0ms | "
        f"context={int((context_ready_at - started_at) * 1000)}ms"
    )

    from services.model_gateway import ModelCallRequest, get_model_gateway
    budget = _prepare_budget()
    retry_policy = handler._build_model_retry_policy(
        params=params, content=content, task_id=task_id,
        conversation_id=conversation_id, user_id=user_id,
        retry_context=retry_context, on_retry=on_model_retry,
    )

    async def prepare_attempt(session, kwargs):
        # 保留工具循环传入的工具列表；Provider 特有搜索工具按每次实际模型添加。
        tools = list(kwargs.get("tools") or [])
        from dataclasses import replace
        from services.task_execution.request_window import effective_limit
        from services.tools.resource_access import FILE_ACTIONS, ResourceAccessBoundary, project_workspace_receipts
        from services.tools import ToolPolicy
        from .turn_catalog import image_offer, refresh

        context = prepared.execution_context
        authorized = context.authorized_tool_names
        issued = getattr(prepared, 'turn_authorization', None)
        context = replace(context, action_limit=effective_limit(
            context.action_limit, getattr(prepared, 'turn_action_limit', None)))
        if issued is not None:
            context = replace(context, authorization_snapshot={
                **issued.authorization_snapshot, **context.authorization_snapshot})
        from services.tools.runtime_context import prepare_initial_context
        initial = prepared.turn_catalog or prepared.sampled_catalog
        registry = await refresh(handler, prepared, context)
        prepared.sampled_catalog = registry
        # A lease or fallback wait can outlive membership even when the host
        # snapshot did not change. Refresh before projecting protected receipts.
        context = await prepare_initial_context(handler, context, registry=registry)
        run = getattr(handler, '_knowledge_run', None)
        if run is not None or previous_runs:
            # A fallback may reuse evidence long after the first model attempt.
            from services.knowledge_workspace.chat import KnowledgeRun, unavailable
            from api.routes.knowledge import enabled
            from types import SimpleNamespace
            if ((isinstance(run, KnowledgeRun) or previous_runs)
                    and not enabled(SimpleNamespace(user_id=user_id, org_id=handler.org_id))):
                unavailable()
            if (not getattr(handler, '_personal_context_allowed', True)
                    or not context.personal_context_allowed
                    or context.authorization_snapshot.get('access_denied_reason')):
                unavailable()
            for bound in (*previous_runs, run):
                if bound is not None:
                    await asyncio.to_thread(bound.revalidate)
        policy = ToolPolicy(registry)

        def eligible(name):
            return ((authorized is None or name in authorized)
                    and registry.check_access(name, context, policy=policy).allowed
                    and (issued is None or registry.check_access(name, issued, policy=policy).allowed))

        if kwargs.get('messages'):
            from services.tools.business_facts import project_messages
            from .managed_receipts import project_attempt
            view = None if context.authorization_snapshot.get('access_denied_reason') else context
            messages = kwargs['messages']
            if any(m.get('role') == 'assistant' and '_workspace_sources' in m for m in messages):
                from services.tools.resource_access import public_receipt
                if not view or not eligible('file_search'):
                    messages = [public_receipt(m) if m.get('role') == 'assistant' else m for m in messages]
                # Revalidating large lists needs filesystem IO, outside the event loop.
                messages, _ = await asyncio.to_thread(project_workspace_receipts, view, messages, [], wire=True)
            else:
                messages, _ = project_workspace_receipts(view, messages, [], wire=True)
            visible = await project_attempt(messages, registry, eligible, view,
                db=getattr(handler, 'db', None), turn_id=getattr(handler, '_actor_turn_id', None),
                runtime=getattr(handler, '_actor_runtime', None))
            kwargs = {**kwargs, 'messages': project_messages(visible)}

        from services.tools.mcp_spec import managed_binding

        def permitted(tool):
            if not isinstance(tool, dict):
                return True
            name = tool.get('function', {}).get('name')
            if not name or registry.get(name) is None:
                # A withdrawn managed definition is not a provider-owned tool.
                return not (name and initial and managed_binding(initial.get(name)))
            if name in FILE_ACTIONS and context.resource_access:
                if not ResourceAccessBoundary.from_dict(context.resource_access).permits(FILE_ACTIONS[name]):
                    return False
            return eligible(name)

        from services.tools.model_contracts import narrow_read_offer

        def project(tool):
            if not permitted(tool):
                return None
            tool = image_offer(tool, registry, prepared.image_offer_variant)
            if tool and context.action_limit == "read":
                return narrow_read_offer(tool, registry, context, policy)
            return tool

        tools = [current for tool in tools if (current := project(tool)) is not None]
        if kwargs.get('messages'):
            from services.handlers.chat_context.attachments import project_derivatives
            can_read = any(FILE_ACTIONS.get(t.get('function', {}).get('name')) == 'read'
                           for t in tools if isinstance(t, dict))
            project_derivatives(kwargs['messages'], view if can_read else None, conversation_id)
        choice = kwargs.get('tool_choice')
        target = choice.get('function', {}).get('name') if isinstance(choice, dict) else None
        missing = target and not any(isinstance(t, dict) and t.get('function', {}).get('name') == target
                                     for t in tools)
        if missing or (not tools and choice == 'required'):
            kwargs = {**kwargs, 'tool_choice': 'auto' if tools else None}
        search_allowed = (kwargs.get("enable_builtin_tools", True)
                          and eligible("web_search"))
        if authorized is None and search_allowed:
            _prepare_provider_tools(session, tools, needs_google_search, session.model_id, task_id)
        if kwargs.get('messages'):
            from services.task_execution.control_hints import project_control_hints

            def candidate_allowed(name):
                from services.tools.model_contracts import offered_description
                from services.tools.spec import Exposure
                spec = registry.get(name)
                return (spec is not None and spec.exposure is Exposure.PUBLIC
                        and permitted({'function': {'name': name}})
                        and offered_description(spec, context, policy) is not None)

            from services.model_tool_offer import defer_tool_projection

            def project_history(messages, visible=None):
                # The gateway supplies the effective definitions after both preparation
                # hooks. Direct callers still need the original permission projection.
                active, selected, hosted = tools, target, None
                if visible is not None:
                    active = [{'function': f} for f in visible.functions.values()]
                    selected = visible.target
                    hosted = frozenset(name.casefold() for name in visible.hosted
                        if not context.authorization_snapshot.get('access_denied_reason')
                        and permitted({'function': {'name': name}}))
                return project_control_hints(messages, active, candidate_allowed=candidate_allowed,
                    hosted=hosted,
                    browse_visible=_browse_visibility(context, registry, policy, permitted, selected, hosted),
                    usage_visible=_usage_visibility(context, registry, permitted, selected,
                                                    prepared.recovery_receipts, hosted))

            if not defer_tool_projection(project_history):
                kwargs['messages'] = project_history(kwargs['messages'])
        from services.chat_quotes import text_quotes, project_quotes
        quotes = text_quotes(content)
        if quotes:
            kwargs["messages"] = project_quotes(
                handler.db, user_id, handler.org_id, conversation_id,
                kwargs["messages"], quotes, allowed=bool(context.personal_context_allowed
                    and not context.authorization_snapshot.get("access_denied_reason")),
            )
        from services.chat_audio import provider_recording, recording
        audio = recording(content)
        if audio is not None:
            kwargs["messages"] = await provider_recording(
                kwargs["messages"], audio, session.model_id, user_id, handler.org_id,
                allowed=bool(context.personal_context_allowed
                             and not context.authorization_snapshot.get("access_denied_reason")),
            )
        # Keep the filtered function available for each retry. The adapter decides
        # whether its hosted implementation can replace it for the actual model.
        return {**kwargs, "tools": tools, "enable_builtin_tools": search_allowed}

    retry_policy.prepare_stream = prepare_attempt

    model_gateway = get_model_gateway().open_chat(
        ModelCallRequest(
            usage_kind="website_chat",
            model_id=model_id,
            org_id=handler.org_id,
            cache_scope=tuple(str(x or "") for x in (handler.org_id, user_id, conversation_id)),
            db=handler.db,
            task_id=task_id,
            request_id=model_request_id,
            cancel_token=cancellation_event,
            budget=budget,
            retry_policy=retry_policy,
        )
    )
    try:
        logger.info(
            f"Stream generate starting | model={model_id} | "
            f"adapter={model_gateway.adapter_name} | task={task_id} | "
            f"setup_total={int((time.monotonic() - started_at) * 1000)}ms"
        )

        from services.tools.runtime_context import chat_context
        execution_context = chat_context(
            handler, user_id=user_id, conversation_id=conversation_id, task_id=task_id,
            permission_mode=permission_mode, budget=budget, cancellation=cancellation_event,
        )
        runtime = getattr(handler, '_actor_runtime', None)
        claim = getattr(runtime, '__dict__', {}).get('web_host_claim')
        if claim is not None:
            from services.task_execution.host_action import bind_limit
            execution_context = await asyncio.to_thread(
                bind_limit, claim=claim, context=execution_context, replay=replay_context is not None,
            )
        # Core candidates and Skill ceilings must survive temporary identity failures.
        # The first live read happens at tool assembly, just like subsequent rounds.
        permission, core_tools = _prepare_permission_and_tools(
            permission_mode,
            handler.org_id,
            getattr(handler, "_personal_context_allowed", True),
            execution_context=execution_context, names_only=True,
        )
        stream_kwargs = {}
        if model_id in {'qwen3.8-flash', 'qwen3.8-max'} and params.get('max_output_tokens') is not None:
            limit = params['max_output_tokens']
            if type(limit) is not int or limit < 1:
                raise ValueError('MODEL_OUTPUT_LIMIT_INVALID')
            stream_kwargs['max_tokens'] = limit
        tool_context = _prepare_request_context(
            handler,
            user_id,
            getattr(handler, "_workspace_user_id", user_id),
            conversation_id,
            task_id,
        )
        prepared = PreparedChatStream(
            public_reply_contract=True,
            knowledge_input_facts=facts,
            knowledge_question=knowledge_question,
            text_content=text_content,
            messages=messages,
            model_gateway=model_gateway,
            permission=permission,
            permission_mode=permission_mode,
            core_tools=core_tools,
            stream_kwargs=stream_kwargs,
            tool_context=tool_context,
            project_receipts_on_attempt=True,
            budget=budget,
            execution_context=execution_context,
        )
        run = getattr(handler, '_knowledge_run', None)
        if replay_context is not None:
            from services.knowledge_workspace.answer_plan import CHECKPOINT_PREFIX, PREFIX
            # A checkpoint note is not proof. Rebuild from this input's saved route
            # and contiguous receipts before resolving any tools.
            messages[:] = [m for m in messages if not (
                m.get('role') == 'system' and str(m.get('content', '')).startswith(CHECKPOINT_PREFIX))]
            if not facts or facts.changed or previous_runs:
                messages[:] = [m for m in messages if not (
                    m.get('role') == 'system' and str(m.get('content', '')).startswith(PREFIX))]
            if run is None:
                messages[:] = [m for m in messages if not (
                    m.get('role') == 'system' and str(m.get('content', '')).startswith('知识画布运行快照：'))]
            elif facts and not facts.changed and run.snapshot.get('read_protocol') == 'hierarchical-v1':
                from services.knowledge_workspace.directory import saved_route
                prepared.knowledge_answer_plan = await asyncio.to_thread(saved_route, run, facts.question)
        chat_phase('context.ready', task_id=task_id)
        from services.knowledge_workspace.candidates import start_preparation
        handler._knowledge_candidates = start_preparation(handler, context_anchor, user_id, conversation_id,
                                                         execution_context=execution_context)
        prepared.knowledge_candidates = handler._knowledge_candidates
        return prepared
    except BaseException:
        await model_gateway.close()
        raise


def _usage_visibility(context, registry, permitted, target, receipts=None, hosted=None):
    """Only replay unchanged public usage. Keep the per-attempt cache local to this projection."""
    current = {}

    def visible(facts, offered, *, query_id=None):
        from .content_tools import CATALOG_READERS
        name = facts.get('tool')
        action = facts.get('action')
        if not isinstance(name, str) or ('action' in facts and not isinstance(action, str)):
            return False
        key = (name, action)
        if key not in current:
            if (context.authorization_snapshot.get('access_denied_reason')
                    or not permitted({'function': {'name': name}})):
                current[key] = None
                return False
            args = {'mode': 'usage', 'tool': name}
            if action is not None:
                args['action'] = action
            # A previous hosted offer or prerequisite is not proof of the next attempt's state.
            current[key] = CATALOG_READERS['usage'](
                context, args, scope=(), registry=registry, offers=offered, hosted=hosted or frozenset(),
                blocked=set(), restricted=bool(target), pending_revision=False)
        if facts.get('mode') == 'recovery':
            from .catalog_recovery import _principal, lookup_proof
            from services.task_execution.reducer import digest
            if (not receipts or receipts.owner[0] != _principal(context) or not (current[key] or {}).get('ok')
                    or not receipts.current(receipts.runtime, receipts.request)):
                return False
            fingerprint, version, lookup = receipts.pages.get(query_id, (None, None, False))
            if fingerprint != digest(facts):
                return False
            if version != current[key]['version']:
                return False
            if not lookup:
                return True
            invocation, original = lookup
            return (invocation not in receipts.repeated and original ==
                    lookup_proof(registry.require(name), receipts.runtime, context, invocation, offered))
        return current[key] == facts

    return visible


def _browse_visibility(context, registry, policy, permitted, target, hosted=None):
    """Recheck only actual historical pages, sharing no grants between attempts."""
    summaries = {}
    categories = None

    def visible(facts, offered):
        nonlocal categories
        from .catalog_browse import category_of
        from .discovery import capability_fields, offer_status
        from .content_tools import offer_summary, visible_offer

        def summary(spec):
            if spec.name not in summaries:
                current = None
                if (not target or spec.name in offered) and permitted({'function': {'name': spec.name}}):
                    current = visible_offer(spec, context, registry=registry, policy=policy,
                                            blocked=(), offers=offered)
                summaries[spec.name] = offer_summary(current[0]) if current else None
            return summaries[spec.name]

        def same_status(spec, status):
            if hosted is None:
                return status != 'ready' or spec.name in offered
            # This projection knows the provider shape, not the saved revision state.
            # Do not reclassify an existing prerequisite as an available tool.
            current = offer_status(spec, offered, hosted, False)
            if current in ('ready', 'hosted'):
                return status == current
            return status in ('available', 'prerequisite')

        groups = facts.get('categories')
        if isinstance(groups, list) and 'tools' not in facts:
            if categories is None:
                categories = {category_of(s) for s in registry.specs() if summary(s) is not None}
            return all(isinstance(group, str) and group in categories for group in groups)
        rows = facts.get('tools')
        return (groups is None and isinstance(rows, list) and all(
            isinstance(row, dict) and isinstance(name := row.get('name'), str)
            and (spec := registry.get(name)) is not None and isinstance(row.get('description'), str)
            and ('capability' not in row or row['capability'] == capability_fields(spec, row.get('status')).get('capability'))
            and summary(spec) == row['description'] and same_status(spec, row.get('status'))
            for row in rows))

    return visible


def _normalize_permission_mode(permission_mode: Any) -> str:
    if permission_mode is True or permission_mode == "true":
        return "plan"
    if permission_mode is False or permission_mode == "false" or not permission_mode:
        return "auto"
    return str(permission_mode)


def _prepare_permission_and_tools(
    permission_mode: str,
    org_id: str | None,
    personal_context_allowed: bool,
    *, execution_context=None, names_only: bool = False,
) -> tuple[Any, list[str] | list[dict[str, Any]]]:
    from services.tools import ToolPolicy, LegacyAdvertisement, build_legacy_catalog
    from services.handlers.permission_mode import PermissionMode

    permission = PermissionMode(mode=permission_mode)
    logger.info(f"Permission mode | mode={permission.mode.value}")
    if execution_context is None:
        from services.tools.runtime_context import catalog_context
        execution_context = catalog_context(org_id, permission.mode.value, personal_context_allowed)
    registry = build_legacy_catalog()
    resolved = registry.resolve(
        execution_context, policy=ToolPolicy(registry), advertisement=LegacyAdvertisement(registry=registry),
    )
    return permission, list(resolved.advertised) if names_only else resolved.advertised_schemas()


_PERSONAL_TOOLS = {
    "get_conversation_context",
    "manage_scheduled_task",
}


def _prepare_provider_tools(
    adapter: Any,
    core_tools: list[dict[str, Any]],
    needs_google_search: bool,
    model_id: str,
    task_id: str,
) -> dict[str, Any]:
    if not (
        needs_google_search
        and getattr(adapter, "supports_google_search", False)
    ):
        return {}
    core_tools.append(adapter.create_google_search_tool())
    logger.info(
        f"Google Search Grounding enabled | model={model_id} | task={task_id}"
    )
    return {}


def _prepare_request_context(
    handler: Any,
    user_id: str,
    workspace_user_id: str,
    conversation_id: str,
    task_id: str,
) -> Any:
    from core.config import get_settings
    from core.workspace import resolve_staging_dir
    from services.agent.observability import set_trace_id
    from services.agent.observability.langfuse_integration import create_trace
    from services.agent.tool_result_envelope import set_staging_dir
    from services.handlers.session_memory import init_session_memory
    from services.handlers.tool_loop_context import ToolLoopContext

    init_session_memory()
    set_trace_id(task_id)
    logger.bind(trace_id=task_id)
    create_trace(
        name="chat_request",
        user_id=user_id,
        session_id=conversation_id,
    )
    settings = get_settings()
    set_staging_dir(
        resolve_staging_dir(
            settings.file_workspace_root,
            workspace_user_id,
            handler.org_id,
            conversation_id,
        )
    )
    return ToolLoopContext(org_id=handler.org_id, agent_domain="general")


def _prepare_budget() -> Any:
    from core.config import get_settings
    from services.agent.execution_budget import ExecutionBudget

    settings = get_settings()
    return ExecutionBudget(
        max_turns=settings.budget_max_turns,
        max_wall_time=settings.budget_max_wall_time,
    )
