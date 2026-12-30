"""Server-owned scheduled revision pins; never resolve latest during execution."""

import asyncio
from dataclasses import replace
from uuid import UUID

from pydantic import Field, TypeAdapter, ValidationError, field_serializer

from services.skills.contracts import Contract, Sha256, SkillError
from services.skills.renderer import MAX_ACTIVE_SKILLS
from services.skills.resolver import SkillCandidate, SkillResolver, skill_tool_ceiling
from services.skills.runtime_source import ActorSkillSource
from services.skills.selection import SkillSelection


class ScheduledSkillPin(Contract):
    candidate: SkillCandidate
    revision_id: UUID
    content_sha256: Sha256
    body_sha256: Sha256
    allowed_tool_names: frozenset[str]

    @field_serializer("allowed_tool_names", when_used="json")
    def serialize_allowed_tools(self, names: frozenset[str]) -> list[str]:
        return sorted(names)


class ScheduledSkillSnapshot(Contract):
    version: int = Field(default=1, ge=1, le=1)
    skills: tuple[ScheduledSkillPin, ...] = Field(default=(), max_length=MAX_ACTIVE_SKILLS)

    @classmethod
    def parse(cls, raw):
        try:
            value = cls.model_validate(raw)
            if len({p.candidate.skill_key for p in value.skills}) != len(value.skills):
                raise ValueError()
            return value
        except (ValidationError, ValueError, TypeError):
            raise SkillError("SKILL_SCHEDULED_SNAPSHOT_INVALID") from None


EMPTY_SNAPSHOT = {"version": 1, "skills": []}


def scheduled_snapshot_matches(saved, expected):
    """Compare pins without rewriting old frozenset order or dropping duplicates."""
    if saved is None or expected is None:
        return saved is expected

    def ordered(snapshot):
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("skills"), list):
            return None
        pins = []
        for pin in snapshot["skills"]:
            names = pin.get("allowed_tool_names") if isinstance(pin, dict) else None
            if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
                return None
            pins.append({**pin, "allowed_tool_names": sorted(names)})
        return {**snapshot, "skills": pins}

    left = ordered(saved)
    return left is not None and left == ordered(expected)


class ScheduledSkillSource(ActorSkillSource):
    def __init__(self, handler, context, settings, snapshot, *, configuring=False):
        super().__init__(handler, context, settings)
        self.snapshot = ScheduledSkillSnapshot.parse(snapshot)
        self.configuring = configuring

    async def discover(self):
        raise SkillError("SKILL_SCHEDULED_DISCOVERY_FORBIDDEN")

    async def load(self, candidate, *, restoring=False):
        pin = next((p for p in self.snapshot.skills if p.candidate == candidate), None)
        if pin is None:
            raise SkillError("SKILL_SCHEDULED_NOT_BOUND")
        revision = await asyncio.to_thread(
            self.repository.assigned_revision, candidate.package_id, candidate.revision,
            restoring=not self.configuring,
        )
        if not revision.reviewed:
            raise SkillError("SKILL_SCHEDULED_REVIEW_REQUIRED")
        if (revision.id != pin.revision_id or revision.content_sha256 != pin.content_sha256
                or revision.body_sha256 != pin.body_sha256):
            raise SkillError("SKILL_SCHEDULED_HASH_MISMATCH")
        # Preflight validates the same scheduled method; tools still run under
        # the stricter preflight ToolPolicy of the host executor.
        validated = await super().load(candidate, restoring=not self.configuring)
        if (validated.content_sha256 != pin.content_sha256 or validated.body_sha256 != pin.body_sha256):
            raise SkillError("SKILL_SCHEDULED_HASH_MISMATCH")
        return validated


def source_for_executor(executor, settings, snapshot, *, configuring=False):
    context = replace(executor.tool_runtime.context(), execution_mode="scheduled")
    return ScheduledSkillSource(executor, context, settings, snapshot, configuring=configuring)


async def _executor(db, owner, org, task_id, allowed=None):
    from services.agent.tool_executor import ToolExecutor
    from services.tools.catalog import request_catalog
    from services.tools.runtime_context import catalog_context
    from services.tools.runtime_context import refresh_context
    context = replace(catalog_context(org), actor_user_id=str(owner), workspace_owner_id=str(owner), execution_mode="scheduled")
    registry = await request_catalog(db, context)
    names = frozenset(s.name for s in registry.specs()) if allowed is None else frozenset(allowed)
    executor = ToolExecutor(
        db=db, user_id=owner, org_id=org, conversation_id=None, task_id=task_id,
        allowed_tool_names=names, execution_mode="scheduled", permission_mode="auto",
        tool_policy_snapshot={"version": 1, "allowed_tools": sorted(names)}, tool_entrypoint="model",
    )
    executor.tool_runtime.bind_catalog(registry)
    trusted = await refresh_context(executor, executor.tool_runtime.context(), registry)
    if trusted.authorization_snapshot.get("access_denied_reason"):
        raise SkillError("SKILL_SCHEDULED_AUTHORIZATION_UNAVAILABLE")
    permitted = frozenset(n for n in names if registry.check_access(n, trusted, policy=executor.tool_runtime.policy).allowed)
    return executor, permitted


def _mapping(executor):
    from services.tools.catalog import build_capability_catalog
    return build_capability_catalog(registry=getattr(executor.tool_runtime, "registry", None))


def _selection_ceiling(metadata, permitted, registry=None):
    """Legacy name-only selections require the whole list at configuration."""
    names = skill_tool_ceiling(metadata, permitted, permitted, registry=registry)
    if (metadata.tool_scope is None and metadata.tool_policy == 'restricted'
            and not metadata.required_capabilities and not metadata.allowed_capabilities
            and not set(metadata.allowed_tool_names) <= names):
        raise SkillError("SKILL_SCHEDULED_TOOL_DENIED")
    return names


def _joint_ceiling(scopes, tools, registry=None):
    """A later restriction can remove an earlier method's required capability."""
    host = ceiling = frozenset(tools)
    for _, names in scopes:
        ceiling &= names
    for metadata, names in scopes:
        if metadata.required_capabilities and ceiling != names:
            skill_tool_ceiling(metadata, host, ceiling, registry=registry)
    return ceiling


async def bind_scheduled_skills(db, *, owner, org, task_id, selections):
    """Only identity/revision is accepted from the caller. Build all authority here."""
    try:
        selected = TypeAdapter(list[SkillSelection]).validate_python(selections)
        if len(selected) > MAX_ACTIVE_SKILLS or len({s.skill_id for s in selected}) != len(selected):
            raise ValueError()
    except (ValueError, TypeError):
        raise SkillError("SKILL_SCHEDULED_SELECTION_INVALID") from None
    if not selected:
        return dict(EMPTY_SNAPSHOT)
    from core.config import get_settings
    settings = get_settings()
    if not settings.skill_runtime_enabled or not settings.skill_catalog_enabled:
        raise SkillError("SKILL_SCHEDULED_RUNTIME_DISABLED")
    executor, permitted = await _executor(db, owner, org, task_id)
    source = ActorSkillSource(executor, executor.tool_runtime.context(), settings)
    pending = []
    for selection in selected:
        candidates = await asyncio.to_thread(source.repository.scheduled_candidates, selection.skill_id, selection.revision)
        candidates = SkillResolver().select(await source._resolution_context(candidates), candidates)
        candidate = next((c for c in candidates if c.skill_key == selection.skill_id
                          and c.revision == selection.revision), None)
        if candidate is None:
            raise SkillError("SKILL_SCHEDULED_SELECTION_UNAVAILABLE")
        revision = await asyncio.to_thread(source.repository.assigned_revision, candidate.package_id, candidate.revision)
        if not revision.reviewed:
            raise SkillError("SKILL_SCHEDULED_REVIEW_REQUIRED")
        pending.append((candidate, revision.id, _selection_ceiling(candidate.catalog_metadata, permitted, _mapping(executor))))
    _joint_ceiling([(candidate.catalog_metadata, names) for candidate, _, names in pending], permitted, _mapping(executor))
    pins = []
    for candidate, revision_id, names in pending:
        validated = await source.load(candidate)
        pins.append(ScheduledSkillPin(
            candidate=candidate, revision_id=revision_id, content_sha256=validated.content_sha256,
            body_sha256=validated.body_sha256, allowed_tool_names=names,
        ))
    from services.skills.coordination import Participant, validate_configuration
    from services.skills.workflow_contracts import contract_for
    validate_configuration([Participant(package_id=str(p.candidate.package_id),
        skill_key=p.candidate.skill_key, revision=p.candidate.revision, body_sha256=p.body_sha256,
        sources=('scheduled',), contract=contract_for(p.candidate, p.body_sha256)) for p in pins])
    return ScheduledSkillSnapshot(skills=tuple(pins)).model_dump(mode="json")


def snapshot_ceiling(snapshot, tools, *, registry=None):
    return _pinned_ceiling(ScheduledSkillSnapshot.parse(snapshot).skills, tools, registry)


def _pinned_ceiling(pins, tools, registry=None):
    scopes = []
    for pin in pins:
        metadata = pin.candidate.catalog_metadata
        names = pin.allowed_tool_names
        scopes.append((metadata, skill_tool_ceiling(metadata, names, names, registry=registry)))
    return _joint_ceiling(scopes, tools, registry)


async def validate_scheduled_skills(db, *, owner, org, task_id, snapshot, policy=None):
    parsed = ScheduledSkillSnapshot.parse(snapshot)
    if not parsed.skills:
        return
    from core.config import get_settings
    settings = get_settings()
    if not settings.skill_runtime_enabled or not settings.skill_catalog_enabled:
        raise SkillError("SKILL_SCHEDULED_RUNTIME_DISABLED")
    allowed = (policy or {}).get("allowed_tools")
    executor, permitted = await _executor(db, owner, org, task_id, allowed)
    ceiling = _pinned_ceiling(parsed.skills, permitted, _mapping(executor))
    if allowed is not None and not set(allowed) <= ceiling:
        raise SkillError("SKILL_SCHEDULED_TOOL_DENIED")
    source = source_for_executor(executor, settings, snapshot)
    for pin in parsed.skills:
        await source.load(pin.candidate)


async def scheduled_skill_options(db, *, owner, org, task_id):
    """Summary-only choices; binding revalidates the exact chosen revision."""
    from core.config import get_settings
    settings = get_settings()
    if not settings.skill_runtime_enabled or not settings.skill_catalog_enabled:
        return []
    executor, permitted = await _executor(db, owner, org, task_id)
    source = ActorSkillSource(executor, executor.tool_runtime.context(), settings)
    options = []
    for candidate in await source.discover():
        revision = await asyncio.to_thread(source.repository.assigned_revision, candidate.package_id, candidate.revision)
        if not revision.reviewed:
            continue
        metadata = candidate.catalog_metadata
        try:
            _selection_ceiling(metadata, permitted, _mapping(executor))
        except SkillError:
            continue
        options.append({'skill_id': candidate.skill_key, 'revision': candidate.revision,
            'name': metadata.name or candidate.skill_key, 'description': candidate.description})
    return options
