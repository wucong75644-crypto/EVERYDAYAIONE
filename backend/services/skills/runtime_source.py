"""Trusted Actor scope adapter for metadata discovery and explicit pinned reads."""

import asyncio
from types import SimpleNamespace

from core.db_scope import DatabaseAccessKind, DatabaseScope
from services.permissions.checker import PermissionChecker
from services.permissions.permission_points import PERMISSIONS
from services.skills.capability_state import available_capability_names
from services.skills.observability import measure_skill, skill_span
from services.skills.contracts import PublishRevision, SkillError
from services.skills.discovery_policy import discoverable
from services.skills.repository import SkillRepository
from services.skills.binding_repository import SkillBindingRepository
from services.skills.resolver import SkillResolutionContext, SkillResolver, server_planner
from services.skills.storage import SkillStorage
from services.tools.runtime_context import _check_identity


class ActorSkillSource:
    def __init__(self, handler, context, settings, *, task_mode='smart'):
        self.handler, self.context, self.settings = handler, context, settings
        self.task_mode = task_mode
        self.bound_server_planning = getattr(context, 'feature_flags', {}).get('ecom_workflow_bound') is True
        self.repository = SkillRepository(handler.db.pool, DatabaseScope(
            actor_user_id=context.actor_user_id, org_id=context.org_id,
            access_kind=DatabaseAccessKind.PROJECTION,
        ))

    @measure_skill("identity")
    async def _resolution_context(self, candidates):
        context = self.context
        scope = getattr(self.handler, "execution_scope", None)
        identity = SimpleNamespace(
            db=self.handler.db, execution_scope=scope,
            channel_scope_id=getattr(scope, "channel_scope_id", None),
        )
        try:
            await asyncio.to_thread(_check_identity, identity, context)
            response = await asyncio.to_thread(
                lambda: self.handler.db.table("users").select("status")
                .eq("id", context.actor_user_id).maybe_single().execute(),
            )
            if not response or not isinstance(response.data, dict) or response.data.get("status") != "active":
                raise SkillError("SKILL_ACTOR_UNAVAILABLE")
        except Exception:
            raise SkillError("SKILL_IDENTITY_UNAVAILABLE") from None
        checker = PermissionChecker(self.handler.db)
        required = {code for c in candidates for code in c.catalog_metadata.required_permissions}
        with skill_span('permissions', task_id=context.task_id):
            permissions = (await checker.check_many(
                context.actor_user_id, context.org_id, required & PERMISSIONS.keys())
                if context.org_id is not None and required & PERMISSIONS.keys() else frozenset())
        from services.tools.mcp_grants import personal_read_scope
        return SkillResolutionContext(
            actor_user_id=context.actor_user_id, org_id=context.org_id,
            conversation_scope=context.context_scope, agent_domain=context.agent_domain,
            execution_mode=context.execution_mode, task_mode=self.task_mode, permissions=frozenset(permissions),
            enabled_feature_flags=frozenset(
                name for name in type(self.settings).model_fields
                if getattr(self.settings, name) is True
            ),
            available_capabilities=await asyncio.to_thread(
                available_capability_names, self.handler.db, context.org_id,
                self.settings, actor_user_id=context.actor_user_id, personal_scope=personal_read_scope(context),
            ),
        )

    @measure_skill("discovery")
    async def discover(self):
        candidates = await asyncio.to_thread(self.repository.catalog_candidates)
        context = await self._resolution_context(candidates)
        return SkillResolver().select(context, candidates, bound_server_planning=self.bound_server_planning)

    @measure_skill("selection")
    async def discover_selection(self, selection):
        """Resolve only the selected key with the same scope/precedence rules.

        The current catalog revision is returned so stale UI selections still
        fail with the normal version-changed response, never silently upgrade.
        """
        candidates = await asyncio.to_thread(
            self.repository.catalog_candidates, skill_key=selection.skill_id)
        context = await self._resolution_context(candidates)
        return SkillResolver().select(context, candidates, bound_server_planning=self.bound_server_planning)

    @measure_skill("bindings")
    async def session_bindings(self):
        # Scheduled/preflight entrypoints must never inherit session settings.
        if (getattr(self.context, "execution_mode", None) != "interactive" or self.context.context_scope != "user"
                or self.context.agent_domain != "general" or not self.context.conversation_id):
            return []
        await self._resolution_context([])
        repository = SkillBindingRepository(self.handler.db.pool, self.repository.scope)
        rows = await asyncio.to_thread(repository.bindings, self.context.conversation_id)
        candidates = [repository.candidate(row) for row in rows]
        # Incompatible pins remain stored; applicable invalid pins still fail closed.
        return [c for c in candidates if self.task_mode in c.catalog_metadata.task_modes
                and (self.task_mode != 'smart' or self.bound_server_planning or not server_planner(c))
                and discoverable(c.skill_key, c.scope_kind, 'interactive')]

    async def _checked_revision(self, candidate, *, restoring=False):
        context = await self._resolution_context([candidate])
        if not SkillResolver().select(context, [candidate], restoring=restoring,
                                      bound_server_planning=self.bound_server_planning):
            raise SkillError("SKILL_ACCESS_DENIED")

        def check():
            revision = self.repository.assigned_revision(candidate.package_id, candidate.revision, restoring=restoring)
            package = self.repository.get_package(candidate.package_id)
            if (package.skill_key != candidate.skill_key
                    or revision.catalog_metadata != candidate.catalog_metadata):
                raise SkillError("SKILL_PINNED_METADATA_MISMATCH")
            return package, revision

        return await asyncio.to_thread(check)

    async def verify_active(self, candidate, active):
        # Revalidate the current grant and exact pin without loading the body again.
        _, revision = await self._checked_revision(candidate)
        if active.revision != revision.revision or active.body_sha256 != revision.body_sha256:
            raise SkillError("SKILL_PINNED_METADATA_MISMATCH")

    @measure_skill("body")
    async def load(self, candidate, *, restoring: bool = False):
        package, revision = await self._checked_revision(candidate, restoring=restoring)
        def read():
            storage = SkillStorage(self.settings.skill_storage_root,
                                   workspace_root=self.settings.file_workspace_root)
            return storage.validate(package, PublishRevision(
                revision=revision.revision, content_sha256=revision.content_sha256,
                body_sha256=revision.body_sha256,
            ), nas_path=revision.nas_path, verify_assets=False)

        return await asyncio.to_thread(read)

    @measure_skill("assets")
    async def load_assets(self, candidate, validated, asset_ids):
        if candidate.skill_key != validated.skill_key or candidate.revision != validated.revision:
            raise SkillError('SKILL_PINNED_METADATA_MISMATCH')
        storage = SkillStorage(self.settings.skill_storage_root,
                               workspace_root=self.settings.file_workspace_root)
        return await asyncio.to_thread(storage.read_assets, validated, asset_ids)
