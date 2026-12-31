"""Trusted production facts and read-only resource checks for tool entrypoints."""

from dataclasses import asdict, replace
from pathlib import Path

from .context import ToolContext
from .spec import freeze, thaw
from services.skills.creation_policy import from_features


def catalog_context(org_id, permission_mode="auto", personal_context_allowed=True):
    """Metadata-only compatibility helpers; never used as an execution grant."""
    from core.config import get_settings
    from services.handlers.chat_image_request import chat_image_acceptance_allowed
    settings = get_settings()
    return ToolContext(
        actor_user_id="catalog", workspace_owner_id="catalog" if personal_context_allowed else "channel",
        org_id=org_id, context_scope="user" if personal_context_allowed else "channel",
        personal_context_allowed=personal_context_allowed, agent_domain="general",
        permission_mode=permission_mode, execution_mode="interactive",
        feature_flags={**{key: getattr(settings, key, False) is True for key in (
            "file_workspace_enabled", "sandbox_enabled", "crawler_enabled", "scheduled_task_direct_enabled",
            "mcp_connectors_enabled", "skill_catalog_enabled", "skill_chat_creation_enabled",
            "skill_org_admin", "agent_reach_enabled", "kb_legacy_search_enabled",
        )}, "chat_image_async_enabled": chat_image_acceptance_allowed(settings, None),
        "ecom_image_planning_enabled": settings.ecom_image_planning_enabled is True},
    )


def _knowledge_flags(flags, run):
    # Temporary suspension must not persist in the host when a new request reopens retrieval.
    if getattr(run, '_retrieval_closed', False) is True:
        return {**flags, 'knowledge_refs_present': False, 'knowledge_auto_discovery': False}
    return flags


def chat_context(handler, *, user_id, conversation_id, task_id, permission_mode,
                 budget=None, cancellation=None):
    from types import SimpleNamespace
    scope = getattr(handler, "execution_scope", None)
    return executor_context(SimpleNamespace(
        db=getattr(handler, "db", None),
        user_id=user_id, workspace_user_id=getattr(handler, "_workspace_user_id", user_id),
        org_id=handler.org_id, conversation_id=conversation_id, task_id=task_id,
        context_scope=getattr(scope, "context_scope", "user"),
        personal_context_allowed=getattr(handler, "_personal_context_allowed", True),
        permission_mode=permission_mode, agent_domain="general", execution_mode="interactive",
        allowed_tool_names=None, tool_policy_snapshot={},
        resource_access_boundary=getattr(handler, "_resource_access_boundary", None),
        resource_manifest=getattr(handler, "_resource_manifest", None),
        web_link_refs=getattr(handler, "_web_link_refs", None),
        knowledge_run=getattr(handler, "_knowledge_run", None),
        execution_budget=budget, cancellation_event=cancellation,
        tool_entrypoint="model", tool_confirmer=True,
    ))


def _request_scope_fields(executor):
    return dict(
        actor_user_id=executor.user_id, workspace_owner_id=executor.workspace_user_id,
        org_id=executor.org_id, conversation_id=executor.conversation_id,
        task_id=executor.task_id,
        context_scope=executor.context_scope,
        personal_context_allowed=executor.personal_context_allowed,
        permission_mode=executor.permission_mode, agent_domain=executor.agent_domain,
        execution_mode=executor.execution_mode, entrypoint=executor.tool_entrypoint,
    )


def request_context(executor, *, call_id=None) -> ToolContext:
    """Request facts only. Connector status is supplied by the scoped reader."""
    from core.config import get_settings
    from services.handlers.chat_image_request import chat_image_acceptance_allowed
    settings = get_settings()
    from .resource_access import resource_boundary
    manifest = executor.resource_manifest
    feature_flags = {name: getattr(settings, name, False) is True for name in (
        "file_workspace_enabled", "sandbox_enabled", "crawler_enabled", "scheduled_task_direct_enabled",
        "mcp_connectors_enabled", "skill_catalog_enabled", "skill_chat_creation_enabled", "chat_image_async_enabled",
        "agent_reach_enabled", "kb_legacy_search_enabled",
    )}
    from types import SimpleNamespace
    from api.routes.knowledge import enabled as knowledge_enabled
    feature_flags['knowledge_auto_discovery'] = bool(
        settings.knowledge_default_scope_enabled and settings.knowledge_derivation_enabled
        and executor.personal_context_allowed and executor.context_scope == 'user'
        and knowledge_enabled(SimpleNamespace(user_id=executor.user_id, org_id=executor.org_id)))
    feature_flags["knowledge_refs_present"] = getattr(executor, "knowledge_run", None) is not None
    feature_flags["skill_org_admin"] = False
    feature_flags["chat_image_async_enabled"] = chat_image_acceptance_allowed(settings, executor.user_id)
    feature_flags["ecom_image_planning_enabled"] = settings.ecom_image_planning_enabled is True
    feature_flags["ecom_workflow_bound"] = getattr(executor, "ecom_workflow_bound", False) is True
    feature_flags["mcp_connector_test_readonly_enabled"] = False
    return ToolContext(
        **_request_scope_fields(executor), call_id=call_id,
        action_limit=getattr(executor, 'action_limit', None),
        check_input=getattr(executor, 'check_input', None),
        authorized_tool_names=executor.allowed_tool_names,
        authorization_snapshot=executor.tool_policy_snapshot,
        feature_flags=_knowledge_flags(feature_flags, getattr(executor, "knowledge_run", None)),
        web_link_refs=getattr(executor, "web_link_refs", None) or {},
        resource_manifest=None if manifest is None else tuple(asdict(a) for a in manifest.assets),
        resource_access=resource_boundary(executor).as_dict(),
        budget=executor.execution_budget, cancellation=executor.cancellation_event,
        scheduled_publish_grant=getattr(executor, "scheduled_publish_grant", None),
        confirmation_available=executor.tool_confirmer is not None,
    )


def request_scope(context):
    return (context.actor_user_id, context.workspace_owner_id, context.org_id,
            context.context_scope, context.conversation_id, context.task_id,
            context.execution_mode, context.agent_domain)


def check_request_binding(executor, original):
    if (any(getattr(original, key) != value for key, value in _request_scope_fields(executor).items())
            or getattr(executor, 'action_limit', None) != original.action_limit
            or executor.execution_budget is not original.budget
            or executor.cancellation_event is not original.cancellation
            or getattr(executor, "scheduled_publish_grant", None) is not original.scheduled_publish_grant):
        raise PermissionError("tool_scope_mismatch")


def check_delivery(executor, bound, name):
    """Only the current call must remain in scope during commit."""
    from .registry import within_authorized_scope
    check_request_binding(executor, bound)
    if (not within_authorized_scope(name, executor.allowed_tool_names)
            or freeze(executor.tool_policy_snapshot) != bound.authorization_snapshot):
        raise PermissionError("tool_scope_mismatch")


def current_request(executor, original):
    """Refresh mutable policy inputs while retaining the original call's bounds."""
    check_request_binding(executor, original)
    current = request_context(executor, call_id=original.call_id)
    allowed = current.authorized_tool_names
    if original.authorized_tool_names is not None:
        allowed = original.authorized_tool_names if allowed is None else original.authorized_tool_names & allowed
    return replace(current, authorized_tool_names=allowed, resource_versions=original.resource_versions)


def executor_context(executor, *, call_id=None) -> ToolContext:
    from .mcp_org import connector_is_enabled
    context = request_context(executor, call_id=call_id)
    db = getattr(executor, "db", None)
    if (context.feature_flags["mcp_connectors_enabled"] and db is not None
            and connector_is_enabled(db, context.org_id, actor_user_id=context.actor_user_id)):
        return replace(context, feature_flags={**context.feature_flags, "mcp_connector_test_readonly_enabled": True})
    return context


async def _read_permissions(db, context, registry, snapshot):
    from services.permissions.checker import PermissionChecker

    codes = {code for spec in registry.specs() for code in spec.policy_rules.required_permissions}
    codes.update(snapshot.get("required_permissions") or ())
    checker = PermissionChecker(db)
    allowed = await checker.check_many(context.actor_user_id, context.org_id, codes)
    snapshot["permissions"] = {code: code in allowed for code in codes}
    if any(snapshot["permissions"].get(code) is not True for code in snapshot.get("required_permissions", ())):
        snapshot["access_denied_reason"] = snapshot.get("access_denied_reason") or "business_permission_required"


def _skill_flags(flags, identity):
    admin, enabled = _identity_flags(identity)
    return {**flags, "skill_org_admin": admin is True,
            "skill_chat_creation_enabled": flags.get("skill_chat_creation_enabled") is True and enabled is True}


def _current_image_flags(flags, context):
    if flags.get("chat_image_async_enabled") is not True:
        return flags
    from core.config import get_settings
    from services.handlers.chat_image_request import chat_image_acceptance_allowed
    return {**flags, "chat_image_async_enabled": chat_image_acceptance_allowed(
        get_settings(), context.actor_user_id)}


async def prepare_initial_context(handler, context: ToolContext, *, registry=None) -> ToolContext:
    """Read one advertisement/lookup batch from the unmerged host context."""
    import asyncio
    from types import SimpleNamespace

    flags = _knowledge_flags(context.feature_flags, getattr(handler, '_knowledge_run', None))
    if context.execution_mode != "interactive":
        return replace(context, feature_flags={**flags, "skill_org_admin": False})
    if registry is None:
        # Compatibility for callers requesting only initial Skill metadata.
        if not (flags.get("skill_catalog_enabled") and flags.get("skill_chat_creation_enabled")):
            return replace(context, feature_flags={**flags, "skill_org_admin": False})
        from .catalog import build_tool_catalog
        registry = build_tool_catalog()
    snapshot = thaw(context.authorization_snapshot)
    try:
        execution_scope = getattr(handler, "execution_scope", None)
        scope = SimpleNamespace(db=handler.db, execution_scope=execution_scope,
                                channel_scope_id=getattr(execution_scope, "channel_scope_id", None))
        identity = await asyncio.to_thread(_check_identity, scope, context)
        await _read_permissions(scope.db, context, registry, snapshot)
    except Exception:
        identity = False, False
        snapshot["access_denied_reason"] = snapshot.get("access_denied_reason") or "identity_or_authorization_unavailable"
    # Recheck host file scope after membership I/O and before projecting
    # previous tool results. A changed scope cannot broaden the old offer.
    if context.resource_access and hasattr(handler, "_resource_access_boundary"):
        from .resource_access import ResourceAccessBoundary, resource_boundary
        try:
            live = resource_boundary(SimpleNamespace(
                resource_access_boundary=getattr(handler, "_resource_access_boundary", None)))
        except (TypeError, ValueError):
            live = ResourceAccessBoundary()
        if freeze(live.as_dict()) != context.resource_access:
            context = replace(context, resource_access=ResourceAccessBoundary().as_dict())
    return replace(context, feature_flags=_skill_flags(_current_image_flags(flags, context), identity), authorization_snapshot=snapshot)


async def refresh_context(executor, context, registry):
    """Recheck the same membership rules as OrgContext, without role invention.

    Scope originates at the authenticated entrypoint. Conversation ownership and
    org membership are read again after waiting; unknown/failed reads fail closed.
    PermissionChecker is used only for existing, explicitly declared codes.
    """
    return await refresh_authorization(executor, context, registry, load_resources=refresh_resources)


async def refresh_resources(executor, context):
    """Resource providers own their connections. Run them outside ledger transactions."""
    import asyncio
    knowledge_run = getattr(executor, "knowledge_run", None)
    if knowledge_run:
        await asyncio.to_thread(knowledge_run.revalidate)
    if executor.resource_manifest_loader is not None:
        executor.resource_manifest = await executor.resource_manifest_loader()
        context = replace(context, resource_manifest=tuple(
            asdict(asset) for asset in executor.resource_manifest.assets
        ))
    return context


def unavailable_authorization(context):
    return replace(context, authorization_snapshot={
        **context.authorization_snapshot, "access_denied_reason": "identity_or_authorization_unavailable",
    }, feature_flags={**context.feature_flags, "mcp_connector_test_readonly_enabled": False})


async def refresh_authorization(executor, context, registry, *, load_resources=None, db=None, latest_request=None):
    """Read current access facts using the caller's scoped database."""
    import asyncio
    snapshot = thaw(context.authorization_snapshot)
    flags = dict(context.feature_flags)
    flags["mcp_connector_test_readonly_enabled"] = False
    identity = False, False
    db = executor.db if db is None else db
    try:
        identity = await asyncio.to_thread(_check_identity, executor, context, db)
        from .mcp_org import connector_is_enabled
        flags["mcp_connector_test_readonly_enabled"] = (
            flags.get("mcp_connectors_enabled") is True
            and await asyncio.to_thread(
                connector_is_enabled, db, context.org_id,
                actor_user_id=context.actor_user_id,
            )
        )
        context = replace(context, feature_flags=flags)
        if load_resources is not None:
            context = await load_resources(executor, context)
        await _read_permissions(db, context, registry, snapshot)
    except Exception:
        return unavailable_authorization(replace(context, feature_flags=_skill_flags(flags, identity)))
    if latest_request is not None:
        # Bind host facts after the last SQL wait. A changed policy snapshot
        # may require other permission codes, so never splice it into old proof.
        original = context
        context = latest_request()

        def bounds(value):
            return {key: item for key, item in value.items() if key != "permissions"}

        if bounds(context.authorization_snapshot) != bounds(original.authorization_snapshot):
            return unavailable_authorization(context)
        flags = {**context.feature_flags, "mcp_connector_test_readonly_enabled":
                 context.feature_flags.get("mcp_connectors_enabled") is True
                 and flags["mcp_connector_test_readonly_enabled"]}
    from .resource_access import resource_boundary
    return replace(
        context,
        authorization_snapshot=snapshot,
        feature_flags=_skill_flags(_current_image_flags(flags, context), identity),
        resource_access=resource_boundary(executor).as_dict(),
    )


def _identity_flags(value):
    # Existing injected identity checkers may return only the admin boolean.
    if isinstance(value, tuple) and len(value) == 2:
        return value
    return value, True


def _check_identity(executor, context, db=None):
    db = executor.db if db is None else db

    def row(table, fields, **filters):
        query = db.table(table).select(fields)
        for key, value in filters.items():
            query = query.eq(key, value)
        response = query.maybe_single().execute()
        data = response.data if response else None
        if not isinstance(data, dict):
            raise PermissionError("identity_unavailable")
        return data

    skill_org_admin = False
    skill_chat_creation_enabled = True
    if context.org_id:
        organization = row("organizations", "status,features", id=context.org_id)
        if organization.get("status") != "active":
            raise PermissionError("organization_inactive")
        skill_chat_creation_enabled = from_features(organization.get("features")).chat_creation_enabled
        member = row("org_members", "status,role", org_id=context.org_id,
                     user_id=context.actor_user_id)
        if member.get("status") != "active":
            raise PermissionError("organization_membership_required")
        skill_org_admin = member.get("role") in {"owner", "admin"}
    if context.entrypoint == "social_ops_scheduled":
        from services.social_ops.publish_worker import ScheduledPublishGrant
        grant = context.scheduled_publish_grant
        if not isinstance(grant, ScheduledPublishGrant) or not grant.valid_scope(context):
            raise PermissionError("scheduled_publish_scope_invalid")
        grant.validate()
    elif context.entrypoint == "social_ops_interactive":
        if (context.execution_mode != "interactive" or not context.org_id
                or context.context_scope != "user" or context.conversation_id is not None
                or context.authorized_tool_names != frozenset({"agent_reach"})):
            raise PermissionError("social_publish_scope_invalid")
        actor = row("users", "status", id=context.actor_user_id)
        # Intent tables FORCE RLS; a raw fluent read has no runtime GUC scope.
        # Use the same scoped transaction and active-member check as the API.
        from services.social_ops.repository import Repository
        from core.db_scope import DatabaseScope, DatabaseAccessKind
        try:
            scope = DatabaseScope(actor_user_id=context.actor_user_id, org_id=context.org_id,
                                  access_kind=DatabaseAccessKind.RUNTIME)
            with Repository(db.pool, scope).cursor() as cursor:
                cursor.execute("SELECT owner_id,org_id,state,approved_by FROM social_publish_intents WHERE id=%s AND org_id=%s",
                               (context.task_id, context.org_id))
                intent = cursor.fetchone() or {}
        except Exception:
            raise PermissionError("social_publish_identity_unavailable") from None
        if (actor.get("status") != "active" or str(intent.get("org_id")) != context.org_id
                or str(intent.get("owner_id")) != context.actor_user_id
                or str(intent.get("approved_by")) != context.actor_user_id
                or intent.get("state") != "dispatching"):
            raise PermissionError("social_publish_confirmation_invalid")
    elif context.execution_mode == "interactive":
        conversation = row("conversations", "user_id,org_id,scope_type,scope_id,source",
                           id=context.conversation_id)
        if conversation.get("org_id") != context.org_id:
            raise PermissionError("conversation_organization_mismatch")
        if context.context_scope == "user":
            if (conversation.get("scope_type") or "user") != "user" or conversation.get("user_id") != context.actor_user_id:
                raise PermissionError("conversation_owner_mismatch")
        else:
            scope = executor.execution_scope
            if (scope is None or scope.workspace_owner_id != context.workspace_owner_id
                    or scope.actor_user_id != context.actor_user_id
                    or conversation.get("scope_type") != "channel"
                    or conversation.get("source") != "wecom" or conversation.get("user_id") is not None
                    or str(conversation.get("scope_id") or "") != executor.channel_scope_id):
                raise PermissionError("channel_scope_mismatch")
    return skill_org_admin, skill_chat_creation_enabled


def resolve_resources(executor, name, arguments):
    """Compatibility facade for the single scoped file target resolver."""
    from .file_calls import resolve_file_call
    operation = resolve_file_call(executor, name, arguments)
    return operation.arguments if operation is not None else thaw(arguments)


async def check_deferred_resources(executor, name, arguments):
    """Compatibility check; production keeps the resolved record through dispatch."""
    from .file_calls import resolve_file_call, resolve_restore_record
    operation = resolve_file_call(executor, name, arguments)
    await resolve_restore_record(operation)


def check_result_resources(context, value):
    """Validate explicit workspace references in old cache/ledger results.

    Result artifacts can be in staging; this is containment validation, not the
    file-tools rule that forbids opening staging as user input. No payload rewrite.
    """
    from core.config import get_settings
    from services.file_executor import FileExecutor
    from services.tools.result_payload import extension_of
    from services.tools.result import ToolResult
    if isinstance(value, ToolResult):
        value = value.raw
    extension = extension_of(value)
    if extension is not None:
        value = extension["raw"] or {}
    payloads = value.get("emit_payloads", []) if isinstance(value, dict) else getattr(value, "emit_payloads", [])
    ref = value.get("file_ref") if isinstance(value, dict) else getattr(value, "file_ref", None)
    paths = [p["workspace_path"] for p in payloads if isinstance(p, dict) and p.get("workspace_path")]
    if ref is not None:
        if isinstance(ref, dict):
            from services.agent.tool_output import FileRef
            ref = FileRef(**ref)
        paths.append(ref.path)
    if not paths:
        return
    files = FileExecutor(get_settings().file_workspace_root, context.workspace_owner_id,
                         context.org_id, create_root=False)
    from .resource_access import ResourceAccessBoundary
    from .spec import thaw
    try:
        boundary = ResourceAccessBoundary.from_dict(thaw(context.resource_access))
    except (KeyError, TypeError, ValueError):
        boundary = ResourceAccessBoundary()
    root = Path(files.workspace_root).resolve()
    for value in paths:
        if not isinstance(value, str) or not value:
            raise PermissionError("replay_resource_reference_invalid: 工具未执行")
        path = Path(value)
        target = path if path.is_absolute() else root / path
        try:
            relative = target.resolve().relative_to(root).as_posix()
        except ValueError:
            from .feedback import ReplayScopeDenied
            raise ReplayScopeDenied("replay_resource_scope_mismatch: 工具未执行") from None
        boundary.require("read", relative)
        if ref is not None and value == ref.path:
            if (not path.is_absolute() or relative != ref.sandbox_ref or Path(ref.filename).name != ref.filename
                    or not ref.is_valid() or target.stat().st_size != ref.size_bytes):
                raise PermissionError("replay_resource_changed")
        if not target.is_file():
            raise PermissionError("replay_resource_unavailable")


async def check_kernel_submission(executor, original):
    """Use the revision proof when available, otherwise verify the bound actor."""
    from functools import partial
    from services.task_execution.requirement_changes import check_submission
    await check_submission(executor, fallback_identity=partial(_check_identity, executor, original))
    check_delivery(executor, original, "code_execute")
